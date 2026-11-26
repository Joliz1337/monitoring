"""Транзакции доп. IP-адресов ноды: apply → проверка связи → подтверждение.

Нода применяет адреса и взводит таймер отката; доказательство того, что связь
не пропала, — панель снова достучалась до ноды. Проверка идёт по НОВОМУ
TCP-соединению (одноразовый клиент без keepalive): живое соединение из пула
могло пережить смену адресов и «доказать» ложное.

Вся цепочка — фоновая задача: apply на ноде может идти до минуты, а nginx
панели режет /api/ на 60 с. HTTP-ответ на apply ждёт задачу не дольше
INLINE_WAIT_SECONDS и отдаёт снимок; дальше UI поллит состояние.

Удаление адреса хостера нода делает поверх его конфига: адрес снимается с
интерфейса и снимается снова, когда конфиг хостера его вернёт. Такой адрес
можно вернуть (`restore`) — нода перестаёт его снимать.

После подтверждения панель сама включает «Ответы через свою карту», если новый
адрес стоит на второй карте без своего шлюза: иначе он молчит, пока оператор
не найдёт переключатель.
"""

import asyncio
import ipaddress
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from app.models import Server
from app.services.http_client import (
    get_node_apply_client,
    get_node_client,
    new_node_probe_client,
    node_auth_headers,
)
from app.services.node_link import get_node_links
from app.services.net_utils import host_to_ip
from app.services.network_addresses import AddressFamily, AddressSpec
from app.services.reserved_ports_sync import _version_tuple

logger = logging.getLogger(__name__)

MIN_NODE_VERSION_NETWORK = "10.29.0"
# Старая нода молча проигнорировала бы поле gateway и поставила адрес без шлюза
MIN_NODE_VERSION_NETWORK_GATEWAY = "10.31.0"
# Старая нода отказывает в удалении адреса, который добавила не панель
MIN_NODE_VERSION_NETWORK_HOSTER_REMOVAL = "10.31.0"
# Старая нода отказывает в адресах на опущенной карте («interface is down»)
MIN_NODE_VERSION_NETWORK_LINK_UP = "10.32.0"
# Ответы через свою карту: служба на хосте ноды, эндпоинт /api/system/network/nic-routing
MIN_NODE_VERSION_NETWORK_NIC_ROUTING = "10.33.0"
ROLLBACK_TIMEOUT_SEC = 120
STATE_TIMEOUT_SECONDS = 10.0
# Не больше proxy_read_timeout у location /api/system/network/ на ноде (тест-инвариант)
APPLY_TIMEOUT_SECONDS = 180.0
CONTROL_TIMEOUT_SECONDS = 20.0
# Проход по картам и `systemctl enable --now` на хосте ноды — секунды; nginx панели режет /api/ на 60 с
NIC_ROUTING_TIMEOUT_SECONDS = 30.0
CONFIRM_POLL_INTERVAL_SEC = 3.0
# apply повторяется, пока соединение с нодой не открывается: запрос не ушёл, повтор
# безопасен. На пути до ноды бывают окна потерь по 10–20 с (VK Cloud: до 40% новых
# соединений с панели не открывались), а установленные соединения при этом живут
APPLY_CONNECT_ATTEMPTS = 6
APPLY_CONNECT_RETRY_DELAY_SEC = 3.0
INLINE_WAIT_SECONDS = 20.0
# Часы ноды и панели расходятся; после дедлайна нода откатывает сама
DEADLINE_GRACE_SECONDS = 15.0
REACHABILITY_TIMEOUT_SECONDS = 3.0
REACHABILITY_MAX_ADDRESSES = 16
FINISHED_TTL_SECONDS = 600

STATE_PATH = "/api/system/network/state"
APPLY_PATH = "/api/system/network/apply"
CONFIRM_PATH = "/api/system/network/confirm"
ROLLBACK_PATH = "/api/system/network/rollback"
NIC_ROUTING_PATH = "/api/system/network/nic-routing"

# Роль карты в отчёте ноды: «Ответы через свою карту» ставят правила только таким
NIC_ROLE_ROUTED = "routed"


class TransactionStatus(str, Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"


class JobPhase(str, Enum):
    APPLYING = "applying"
    CONFIRMING = "confirming"
    DONE = "done"


class NodeNetworkError(Exception):
    """Нода ответила не-200."""

    def __init__(self, status_code: int, detail: Optional[str], body: Any = None):
        super().__init__(detail or f"node responded {status_code}")
        self.status_code = status_code
        self.detail = detail
        self.body = body


class NodeUnreachableError(Exception):
    def __init__(self, reason: str, timeout: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.timeout = timeout


class NodeConnectError(NodeUnreachableError):
    """Соединение с нодой не открылось — запрос до неё точно не ушёл."""


class PendingTransactionError(Exception):
    def __init__(self, transaction: Optional[dict]):
        super().__init__("a transaction is already in progress")
        self.transaction = transaction


class InterfaceNotFoundError(Exception):
    def __init__(self, interface: str):
        super().__init__(interface)
        self.interface = interface


class NothingToApplyError(Exception):
    pass


class ProtectedIpUnknownError(Exception):
    pass


class GatewayConflictError(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class HosterRemovalUnsupportedError(Exception):
    def __init__(self, node_version: Optional[str]):
        super().__init__(f"node {node_version or 'unknown'} cannot remove hoster addresses")
        self.node_version = node_version


class LinkUpUnsupportedError(Exception):
    def __init__(self, node_version: Optional[str]):
        super().__init__(f"node {node_version or 'unknown'} cannot bring a down interface up")
        self.node_version = node_version


@dataclass
class NetworkJob:
    id: str
    server_id: int
    interface: str
    add: list[AddressSpec]
    remove: list[AddressSpec]
    started_at: float
    restore: list[AddressSpec] = field(default_factory=list)
    phase: JobPhase = JobPhase.APPLYING
    status: TransactionStatus = TransactionStatus.PENDING
    transaction_id: Optional[str] = None
    deadline_at: Optional[datetime] = None
    attempts: int = 0
    last_error: Optional[str] = None
    message: Optional[str] = None
    error_log: Optional[str] = None
    rolled_back: bool = False
    warnings: list[str] = field(default_factory=list)
    reachability: Optional[dict[str, bool]] = None
    # «Ответы через свою карту», которые панель включала сама; None — не понадобились
    nic_routing_enabled: Optional[bool] = None
    nic_routing_error: Optional[str] = None
    finished_at: Optional[float] = None
    task: Optional[asyncio.Task] = None

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "phase": self.phase.value,
            "status": self.status.value,
            "transaction_id": self.transaction_id,
            "interface": self.interface,
            "added": [spec.payload() for spec in self.add],
            "removed": [spec.payload() for spec in self.remove],
            "restored": [spec.payload() for spec in self.restore],
            "started_at": _iso(datetime.fromtimestamp(self.started_at, timezone.utc)),
            "deadline_at": _iso(self.deadline_at),
            "attempts": self.attempts,
            "last_error": self.last_error,
            "message": self.message,
            "error_log": self.error_log,
            "rolled_back": self.rolled_back,
            "warnings": list(self.warnings),
            "reachability": dict(self.reachability) if self.reachability is not None else None,
            "nic_routing_enabled": self.nic_routing_enabled,
            "nic_routing_error": self.nic_routing_error,
        }


_jobs: dict[int, NetworkJob] = {}
_locks: dict[int, asyncio.Lock] = {}


# ------------------------------------------------------------ чистые хелперы


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def node_supports_network(node_version: Optional[str]) -> bool:
    if not node_version:
        return False
    return _version_tuple(node_version) >= _version_tuple(MIN_NODE_VERSION_NETWORK)


def node_supports_network_gateway(node_version: Optional[str]) -> bool:
    if not node_version:
        return False
    return _version_tuple(node_version) >= _version_tuple(MIN_NODE_VERSION_NETWORK_GATEWAY)


def node_supports_hoster_removal(node_version: Optional[str]) -> bool:
    if not node_version:
        return False
    return _version_tuple(node_version) >= _version_tuple(MIN_NODE_VERSION_NETWORK_HOSTER_REMOVAL)


def node_supports_link_up(node_version: Optional[str]) -> bool:
    if not node_version:
        return False
    return _version_tuple(node_version) >= _version_tuple(MIN_NODE_VERSION_NETWORK_LINK_UP)


def node_supports_nic_routing(node_version: Optional[str]) -> bool:
    if not node_version:
        return False
    return _version_tuple(node_version) >= _version_tuple(MIN_NODE_VERSION_NETWORK_NIC_ROUTING)


def node_host(server_url: str) -> Optional[str]:
    return urlparse(server_url or "").hostname or None


def node_api_port(server_url: str) -> int:
    parsed = urlparse(server_url or "")
    if parsed.port:
        return parsed.port
    return 443 if parsed.scheme == "https" else 80


def parse_deadline(value: Optional[str], fallback_from: datetime) -> datetime:
    """ISO-дата ноды → aware UTC; naive трактуется как UTC; нет значения — считаем сами."""
    if value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except ValueError:
            pass
    return fallback_from + timedelta(seconds=ROLLBACK_TIMEOUT_SEC)


def deadline_passed(deadline_at: Optional[datetime], now: datetime) -> bool:
    if deadline_at is None:
        return False
    return now > deadline_at + timedelta(seconds=DEADLINE_GRACE_SECONDS)


def missing_on_interface(specs: list[AddressSpec], iface_state: dict) -> list[AddressSpec]:
    present = {(addr.get("address"), addr.get("prefix")) for addr in iface_state.get("addresses") or []}
    return [spec for spec in specs if (spec.address, spec.prefix) not in present]


def present_on_interface(specs: list[AddressSpec], iface_state: dict) -> list[AddressSpec]:
    present = {(addr.get("address"), addr.get("prefix")) for addr in iface_state.get("addresses") or []}
    return [spec for spec in specs if (spec.address, spec.prefix) in present]


def hoster_on_interface(specs: list[AddressSpec], iface_state: dict) -> list[AddressSpec]:
    """Адреса, которые стоят на интерфейсе, но добавлены не панелью."""
    hoster = {
        (addr.get("address"), addr.get("prefix"))
        for addr in iface_state.get("addresses") or []
        if not addr.get("managed")
    }
    return [spec for spec in specs if (spec.address, spec.prefix) in hoster]


def suppressed_on_interface(specs: list[AddressSpec], state: dict, interface: str) -> list[AddressSpec]:
    suppressed = {
        (entry.get("address"), entry.get("prefix"))
        for entry in state.get("suppressed") or []
        if entry.get("interface") == interface
    }
    return [spec for spec in specs if (spec.address, spec.prefix) in suppressed]


def gateway_conflicts(specs: list[AddressSpec], iface_state: dict, default_gateway: dict) -> list[str]:
    """Уже стоящий адрес пропускается молча — но не когда для него просят другой
    шлюз: тихий пропуск выглядел бы как «шлюз задан». Шлюз основного адреса
    нода приравнивает к отсутствию своего шлюза — здесь так же."""
    main = {gateway for gateway in (default_gateway or {}).values() if gateway}
    present = {(addr.get("address"), addr.get("prefix")): addr for addr in iface_state.get("addresses") or []}
    problems: list[str] = []
    for spec in specs:
        addr = present.get((spec.address, spec.prefix))
        if addr is None:
            continue
        wanted = None if spec.gateway in main else spec.gateway
        if not addr.get("managed"):
            if wanted:
                problems.append(f"{spec.cidr} настроен не панелью — задать ему шлюз нельзя")
            continue
        current = addr.get("gateway") or None
        if current != wanted:
            was = f"через шлюз {current}" if current else "без своего шлюза"
            problems.append(f"{spec.cidr} уже добавлен {was} — чтобы сменить шлюз, удалите адрес и добавьте заново")
    return problems


def needs_own_nic_replies(state: dict, interface: str, added: list[AddressSpec]) -> bool:
    """Молчали бы новые адреса без «Ответов через свою карту», пока те выключены.

    Карта с ролью `routed` — не основная и со шлюзом: её адрес отвечает через
    основную карту, и облако такой ответ отбрасывает. Адрес со своим шлюзом
    ведут правила доп. IP, IPv6 служба не трогает."""
    routing = state.get("nic_routing") or {}
    if not routing.get("supported") or routing.get("enabled"):
        return False
    roles = {nic.get("name"): nic.get("role") for nic in routing.get("interfaces") or []}
    if roles.get(interface) != NIC_ROLE_ROUTED:
        return False
    iface_state = next((i for i in state.get("interfaces") or [] if i.get("name") == interface), {})
    with_own_gateway = {addr.get("address") for addr in iface_state.get("addresses") or [] if addr.get("gateway")}
    return any(spec.family == AddressFamily.IPV4 and spec.address not in with_own_gateway for spec in added)


def _status_from(value: Optional[str]) -> Optional[TransactionStatus]:
    try:
        return TransactionStatus(value or "")
    except ValueError:
        return None


# ---------------------------------------------------------------- вызовы ноды


async def _request(client: httpx.AsyncClient, method: str, url: str, *, headers: dict, timeout: float,
                   json_data: Optional[dict] = None) -> dict:
    try:
        response = await client.request(method, url, headers=headers, json=json_data, timeout=timeout)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        raise NodeConnectError(str(exc) or exc.__class__.__name__, timeout=isinstance(exc, httpx.TimeoutException))
    except httpx.TimeoutException as exc:
        raise NodeUnreachableError(f"таймаут: {exc.__class__.__name__}", timeout=True)
    except httpx.RequestError as exc:
        raise NodeUnreachableError(str(exc) or exc.__class__.__name__)
    body: Any = None
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.status_code == 200 and isinstance(body, dict):
        return body
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, (dict, list)):
        detail = str(detail)
    raise NodeNetworkError(response.status_code, detail, body)


async def fetch_state(server: Server, *, fresh_connection: bool = False) -> dict:
    url = f"{server.url}{STATE_PATH}"
    headers = node_auth_headers(server)
    if fresh_connection:
        async with new_node_probe_client(server) as client:
            return await _request(client, "GET", url, headers=headers, timeout=STATE_TIMEOUT_SECONDS)
    return await _request(get_node_client(server), "GET", url, headers=headers, timeout=STATE_TIMEOUT_SECONDS)


LOOPBACK_INTERFACE = "lo"
ADDRESS_FAMILIES = {"ipv4": 4, "ipv6": 6}


def _address_from_metrics(entry: Any) -> Optional[dict]:
    family = entry.get("type") if isinstance(entry, dict) else None
    if family not in ADDRESS_FAMILIES:
        return None
    try:
        address = ipaddress.ip_address(entry.get("address"))
        # Маска в метриках — адресом (255.255.252.0, ffff:ffff::): длина префикса — число её единиц
        netmask = entry.get("netmask")
        prefix = address.max_prefixlen if not netmask else bin(int(ipaddress.ip_address(netmask))).count("1")
    except ValueError:
        return None
    if address.version != ADDRESS_FAMILIES[family] or address.is_loopback or address.is_link_local:
        return None
    return {
        "address": str(address), "prefix": prefix, "family": family, "scope": "global",
        "managed": False, "primary": False, "dynamic": False,
    }


def state_from_metrics(metrics: Optional[dict]) -> Optional[dict]:
    """Интерфейсы и адреса из последнего ответа ноды с метриками — в форме состояния сети.

    Для ноды, которая замолчала раньше, чем панель сохранила её настоящее
    состояние сети. Чего в метриках нет — какой адрес основной, шлюзы, что
    добавила панель — остаётся пустым: в таком виде состояние годится только
    для показа, и помечено `from_metrics`.
    """
    network = metrics.get("network") if isinstance(metrics, dict) else None
    reported = network.get("interfaces") if isinstance(network, dict) else None
    interfaces = [
        {
            "name": interface["name"],
            "is_up": bool(interface.get("is_up")),
            "is_default": False,
            "kind": "physical",
            "addresses": [
                address
                for address in map(_address_from_metrics, interface.get("addresses") or [])
                if address is not None
            ],
        }
        for interface in reported or []
        if isinstance(interface, dict)
        and interface.get("name")
        and interface["name"] != LOOPBACK_INTERFACE
        and not interface.get("is_virtual")
    ]
    if not interfaces:
        return None
    return {
        "supported": True,
        "from_metrics": True,
        "interfaces": interfaces,
        "managed": [],
        "transaction": None,
        "history": [],
    }


async def send_apply(server: Server, payload: dict) -> dict:
    return await _request(get_node_apply_client(server), "POST", f"{server.url}{APPLY_PATH}",
                          headers=node_auth_headers(server), timeout=APPLY_TIMEOUT_SECONDS, json_data=payload)


async def send_confirm(server: Server, transaction_id: str) -> dict:
    return await _request(get_node_client(server), "POST", f"{server.url}{CONFIRM_PATH}",
                          headers=node_auth_headers(server), timeout=CONTROL_TIMEOUT_SECONDS,
                          json_data={"transaction_id": transaction_id})


async def send_rollback(server: Server, transaction_id: str) -> dict:
    return await _request(get_node_apply_client(server), "POST", f"{server.url}{ROLLBACK_PATH}",
                          headers=node_auth_headers(server), timeout=APPLY_TIMEOUT_SECONDS,
                          json_data={"transaction_id": transaction_id})


async def send_nic_routing(server: Server, enabled: bool) -> dict:
    return await _request(get_node_client(server), "POST", f"{server.url}{NIC_ROUTING_PATH}",
                          headers=node_auth_headers(server), timeout=NIC_ROUTING_TIMEOUT_SECONDS,
                          json_data={"enabled": enabled})


async def access_address(server: Server) -> Optional[str]:
    """Адрес, по которому панель ходит на ноду: его нельзя ни удалить, ни снять.
    Пока основной молчит, это запасной адрес связи — на нём держится управление."""
    return get_node_links().host_of(server.id) or await host_to_ip(node_host(server.url) or "")


async def resolve_protected_ip(server: Server) -> str:
    ip = await access_address(server)
    if not ip:
        raise ProtectedIpUnknownError()
    return ip


# ------------------------------------------------------------------- реестр


def active_job(server_id: int) -> Optional[NetworkJob]:
    job = _jobs.get(server_id)
    if job and job.phase != JobPhase.DONE:
        return job
    return None


def job_snapshot(server_id: int) -> Optional[dict]:
    job = _jobs.get(server_id)
    if job is None:
        return None
    if job.phase == JobPhase.DONE and job.finished_at and time.time() - job.finished_at > FINISHED_TTL_SECONDS:
        del _jobs[server_id]
        return None
    return job.snapshot()


def _finish(job: NetworkJob, status: TransactionStatus, *, message: Optional[str] = None,
            rolled_back: bool = False, error_log: Optional[str] = None) -> None:
    job.phase = JobPhase.DONE
    job.status = status
    job.finished_at = time.time()
    if message:
        job.message = message
    job.rolled_back = job.rolled_back or rolled_back
    if error_log:
        job.error_log = error_log


async def start_apply(server: Server, *, interface: str, add: list[AddressSpec],
                      remove: list[AddressSpec], restore: list[AddressSpec]) -> NetworkJob:
    lock = _locks.setdefault(server.id, asyncio.Lock())
    if lock.locked():
        raise PendingTransactionError(None)
    async with lock:
        running = active_job(server.id)
        if running:
            raise PendingTransactionError(running.snapshot())
        state = await fetch_state(server)
        transaction = state.get("transaction") or None
        if transaction and transaction.get("status") in ("pending", "applying"):
            raise PendingTransactionError(transaction)
        iface_state = next((i for i in state.get("interfaces") or [] if i.get("name") == interface), None)
        if iface_state is None:
            raise InterfaceNotFoundError(interface)
        if add and not iface_state.get("is_up", True) and not node_supports_link_up(server.node_version):
            raise LinkUpUnsupportedError(server.node_version)
        conflicts = gateway_conflicts(add, iface_state, state.get("default_gateway") or {})
        if conflicts:
            raise GatewayConflictError(conflicts)
        add = missing_on_interface(add, iface_state)
        remove = present_on_interface(remove, iface_state)
        if hoster_on_interface(remove, iface_state) and not node_supports_hoster_removal(server.node_version):
            raise HosterRemovalUnsupportedError(server.node_version)
        restore = suppressed_on_interface(restore, state, interface)
        if not add and not remove and not restore:
            raise NothingToApplyError()
        protected = await resolve_protected_ip(server)

        job = NetworkJob(
            id=f"{server.id}-{int(time.time())}", server_id=server.id, interface=interface,
            add=add, remove=remove, restore=restore, started_at=time.time(),
        )
        _jobs[server.id] = job
        payload = {
            "interface": interface,
            "add": [spec.payload() for spec in add],
            "remove": [spec.payload() for spec in remove],
            "restore": [spec.payload() for spec in restore],
            "protected": [protected],
            "rollback_timeout_sec": ROLLBACK_TIMEOUT_SEC,
        }
        job.task = asyncio.create_task(_run_job(server, job, payload))
        return job


async def wait_for_job(job: NetworkJob, timeout: float) -> None:
    if job.task is None:
        return
    try:
        await asyncio.wait_for(asyncio.shield(job.task), timeout)
    except asyncio.TimeoutError:
        pass


async def _send_apply_retrying(server: Server, job: NetworkJob, payload: dict) -> dict:
    """apply с повтором, пока соединение не открывается. Попытки и причина видны
    в карточке; после отправки счётчик сбрасывается — дальше он считает пробы связи."""
    for attempt in range(1, APPLY_CONNECT_ATTEMPTS + 1):
        try:
            result = await send_apply(server, payload)
        except NodeConnectError as exc:
            if attempt == APPLY_CONNECT_ATTEMPTS:
                raise
            job.attempts, job.last_error = attempt, exc.reason
            logger.warning("network_apply_connect_retry server_id=%s attempt=%d reason=%s", server.id, attempt, exc.reason)
            await asyncio.sleep(APPLY_CONNECT_RETRY_DELAY_SEC)
            continue
        job.attempts, job.last_error = 0, None
        return result


async def _run_job(server: Server, job: NetworkJob, payload: dict) -> None:
    try:
        try:
            result = await _send_apply_retrying(server, job, payload)
        except NodeConnectError as exc:
            _finish(job, TransactionStatus.FAILED,
                    message=f"не удалось подключиться к ноде за {APPLY_CONNECT_ATTEMPTS} попыток ({exc.reason}) — "
                            "изменения не применялись")
            return
        except NodeUnreachableError as exc:
            # Ответ потерян: apply мог пройти, а связь — оборваться именно из-за
            # смены адресов. Цикл подтверждения найдёт pending-транзакцию сам.
            job.last_error = exc.reason
            job.deadline_at = datetime.now(timezone.utc) + timedelta(seconds=ROLLBACK_TIMEOUT_SEC)
            job.phase = JobPhase.CONFIRMING
        except NodeNetworkError as exc:
            _finish(job, TransactionStatus.FAILED, message=exc.detail or f"нода ответила {exc.status_code}")
            return
        else:
            job.transaction_id = result.get("transaction_id") or None
            job.error_log = result.get("error_log") or None
            job.warnings = [w for w in result.get("warnings") or [] if w]
            if not result.get("success"):
                _finish(job, TransactionStatus.FAILED, message=result.get("message") or "применение не удалось",
                        rolled_back=bool(result.get("rolled_back")))
                return
            job.deadline_at = parse_deadline(result.get("deadline_at"), datetime.now(timezone.utc))
            job.phase = JobPhase.CONFIRMING
        status, message = await _confirm_loop(server, job)
        if status == TransactionStatus.CONFIRMED:
            # Статус виден сразу, а done — после доделок: увидев done, карточка
            # перестаёт опрашивать панель и их итога уже не получит
            job.status = status
            job.reachability = await _reachability(server, job)
            await _enable_own_nic_replies(server, job)
        _finish(job, status, message=message, rolled_back=status == TransactionStatus.ROLLED_BACK)
        logger.info(
            "network_apply_finished server_id=%s status=%s added=%d removed=%d restored=%d attempts=%d",
            server.id, job.status.value, len(job.add), len(job.remove), len(job.restore), job.attempts,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("network apply job crashed for server %s", server.id)
        _finish(job, TransactionStatus.FAILED, message=f"внутренняя ошибка панели: {exc}")
    finally:
        if job.phase != JobPhase.DONE:
            _finish(job, job.status)


async def _confirm_loop(server: Server, job: NetworkJob) -> tuple[TransactionStatus, Optional[str]]:
    """Чем закончилась транзакция на ноде и что нода об этом сказала."""
    while True:
        try:
            state = await fetch_state(server, fresh_connection=True)
        except NodeUnreachableError as exc:
            job.attempts += 1
            job.last_error = exc.reason
            if deadline_passed(job.deadline_at, datetime.now(timezone.utc)):
                return (TransactionStatus.ROLLED_BACK,
                        "Панель не смогла достучаться до ноды до истечения таймера — нода откатила изменения сама")
            await asyncio.sleep(CONFIRM_POLL_INTERVAL_SEC)
            continue
        except NodeNetworkError as exc:
            return TransactionStatus.FAILED, exc.detail or f"нода ответила {exc.status_code}"

        transaction = state.get("transaction") or {}
        if job.transaction_id is None and transaction.get("id"):
            job.transaction_id = transaction["id"]
        if not transaction or transaction.get("id") != job.transaction_id:
            history = state.get("history") or []
            found = next((h for h in history if h.get("id") == job.transaction_id), None)
            if found:
                return _status_from(found.get("status")) or TransactionStatus.FAILED, found.get("message")
            if job.transaction_id is None:
                return TransactionStatus.FAILED, "нода не получила запрос — изменения не применялись"
            return TransactionStatus.FAILED, "нода не сообщила о транзакции"

        status = transaction.get("status")
        if status == "applying":
            await asyncio.sleep(CONFIRM_POLL_INTERVAL_SEC)
            continue
        if status == "pending":
            try:
                result = await send_confirm(server, job.transaction_id)
            except NodeUnreachableError as exc:
                job.attempts += 1
                job.last_error = exc.reason
                await asyncio.sleep(CONFIRM_POLL_INTERVAL_SEC)
                continue
            except NodeNetworkError as exc:
                return TransactionStatus.FAILED, exc.detail or f"нода ответила {exc.status_code}"
            return (_status_from(result.get("status")) or TransactionStatus.CONFIRMED,
                    result.get("message") or "подтверждено")
        return _status_from(status) or TransactionStatus.FAILED, transaction.get("message")


async def _enable_own_nic_replies(server: Server, job: NetworkJob) -> None:
    """Включает «Ответы через свою карту», когда новым адресам без них не ответить.
    Сбой транзакцию не портит: адреса уже закреплены, переключатель остаётся в карточке."""
    if not job.add or not node_supports_nic_routing(server.node_version):
        return
    try:
        state = await fetch_state(server)
        if not needs_own_nic_replies(state, job.interface, job.add):
            return
        result = await send_nic_routing(server, True)
    except (NodeUnreachableError, NodeNetworkError) as exc:
        job.nic_routing_enabled, job.nic_routing_error = False, str(exc)
        logger.warning("network_nic_routing_auto_failed server_id=%s interface=%s reason=%s",
                       server.id, job.interface, exc)
        return
    job.nic_routing_enabled = bool(result.get("enabled"))
    if not job.nic_routing_enabled:
        job.nic_routing_error = result.get("message") or None
    logger.info("network_nic_routing_auto server_id=%s interface=%s enabled=%s",
                server.id, job.interface, job.nic_routing_enabled)


async def rollback(server: Server, transaction_id: str) -> dict:
    job = _jobs.get(server.id)
    if job and job.task and not job.task.done():
        job.task.cancel()
    result = await send_rollback(server, transaction_id)
    if job and job.phase != JobPhase.DONE:
        _finish(job, TransactionStatus.ROLLED_BACK, rolled_back=True,
                message=result.get("message") or "откачено вручную")
    return result


async def cancel_all_jobs() -> None:
    for job in list(_jobs.values()):
        if job.task and not job.task.done():
            job.task.cancel()
    _jobs.clear()


# ------------------------------------------------------------ достижимость


async def _tcp_probe(address: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(address, port), REACHABILITY_TIMEOUT_SECONDS)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


async def check_reachability(addresses: list[str], port: int) -> dict[str, bool]:
    results = await asyncio.gather(*(_tcp_probe(address, port) for address in addresses))
    return dict(zip(addresses, results))


async def _reachability(server: Server, job: NetworkJob) -> Optional[dict[str, bool]]:
    """Информационно: отвечает ли новый адрес на порт ноды. Через SOCKS-прокси
    смысла нет, приватные адреса из панели недостижимы по определению."""
    if getattr(server, "proxy_url", None) or not job.add or len(job.add) > REACHABILITY_MAX_ADDRESSES:
        return None
    public = [spec.address for spec in job.add if ipaddress.ip_address(spec.address).is_global]
    if not public:
        return None
    return await check_reachability(public, node_api_port(server.url))
