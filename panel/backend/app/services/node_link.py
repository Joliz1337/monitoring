"""Запасные адреса связи: по какому адресу панель ходит к ноде, пока основной молчит.

Зачем. В URL сервера один адрес, а у сервера их бывает несколько: доп. адреса,
вторая карта, адрес за NAT облака. Хостер снимает или глушит основной (null-route
под атакой) — сервер работает, а панель видит его лежащим и не может им управлять.

Откуда адреса. Вписанные оператором серверу и названные самой нодой в последнем
ответе: публичные IPv4 её карт и адреса, под которыми приватные выходят через NAT.
Нода на персональном сертификате может принадлежать другому владельцу — её ответу
не верим, остаются только вписанные адреса. Legacy-ноде запасной адрес не положен
вовсе: её сертификат не проверяется, и ключ API ушёл бы тому, кому адрес достался.

Чья это машина. Сертификат у нод парка общий, поэтому TLS не отличит ноду от
соседки, к которой переехал адрес, — настройки одного сервера ушли бы другому.
Ответ принимается, только если его прислала та же машина, что и последний ответ,
полученный при нынешнем URL сервера (см. same_machine и own_answer).

Как. Основной адрес недоступен PRIMARY_FAILURES_BEFORE_RESERVE опросов подряд —
в фоне начинается поиск: запасные адреса опрашиваются пачкой, первый, по которому
ответила своя машина, становится адресом связи. Поиск идёт мимо опроса метрик:
внутри него он не уложился бы в срок опроса и держал бы его слот. Со следующего
опроса на адрес связи уходят все запросы панели к ноде (подмена — в транспорте
клиентов, см. http_client), а основной проверяется отдельным запросом и
возвращается после PRIMARY_CHECKS_TO_RETURN удачных проверок подряд. Состояние
живёт в памяти: после перезапуска панель находит запасной адрес заново.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.services.net_utils import host_to_ip
from app.services.node_ips import public_interface_ipv4

if TYPE_CHECKING:
    from app.models import Server

logger = logging.getLogger(__name__)

# Один потерянный опрос — обычная потеря пакета, а не повод менять адрес
PRIMARY_FAILURES_BEFORE_RESERVE = 2
# У релея бывают сотни адресов: пачка за раунд, следующая — в следующем раунде
CANDIDATES_PER_ROUND = 3
ROUND_SECONDS = 6.0
# Упал хостер с сотнями нод — их раунды идут очередью, а не все разом: каждый
# держит до CANDIDATES_PER_ROUND соединений до ROUND_SECONDS
SEARCH_CONCURRENCY = 100
# Сервер, который лежит целиком, не должен собирать таймауты запасных адресов
# каждый цикл: пауза между раундами растёт от первой до последней
RETRY_BASE_SECONDS = 30.0
RETRY_MAX_SECONDS = 600.0
# Домен из URL, который не резолвится, — сам причина молчания основного адреса:
# ждать резолвер дольше незачем
PRIMARY_RESOLVE_SECONDS = 2.0
PRIMARY_CHECK_SECONDS = 60.0
PRIMARY_CHECK_TIMEOUT = 10.0
# Одна удачная проверка ожившего адреса ещё не значит, что он держит связь
PRIMARY_CHECKS_TO_RETURN = 2
PRIMARY_CHECK_CONCURRENCY = 50
# Адрес, по которому ответила чужая машина, не опрашивается заново каждый раунд
FOREIGN_BLOCK_SECONDS = 3600.0
# Аптайм ноды и часы панели расходятся на секунды; запас — на долгий ответ
REBOOT_SLACK_SECONDS = 120.0

RESERVE_LINK_SETTING = "reserve_link_enabled"
MAX_LINK_ADDRESSES = 8
FOREIGN_MACHINE_ERROR = "Reserve address answers as another server"
# Пометки сборщика в принятом ответе ноды: при каком URL сервера и когда он получен
ANSWER_URL_KEY = "polled_url"
ANSWER_TIME_KEY = "collected_at"

_SEPARATOR = re.compile(r"[\s,;]+")
# Не приметы машины: адрес петли и MAC, с которым lxc-net поднимает lxcbr0 на любом хосте
_SHARED_MACS = ("", "00:00:00:00:00:00", "00:16:3e:00:00:00")
_MAX_PORT = 65535


@dataclass(frozen=True)
class LinkAddress:
    """Запасной адрес связи; без порта — порт из URL сервера."""
    host: str
    port: Optional[int] = None

    def __str__(self) -> str:
        return self.host if self.port is None else f"{self.host}:{self.port}"


@dataclass
class NodeAnswer:
    """Итог одного запроса метрик у ноды."""
    metrics: Optional[dict] = None
    error: Optional[dict] = None
    # До ноды не достучались по этому адресу — в отличие от её собственного отказа
    unreachable: bool = False


@dataclass(frozen=True)
class LinkState:
    address: str
    since: datetime


Ask = Callable[[Optional[str]], Awaitable[NodeAnswer]]
RouteKey = tuple[str, str, Optional[int]]


def _parse_entry(entry: str) -> LinkAddress:
    host, _, port = entry.partition(":")
    try:
        address = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        raise ValueError(f"Not an IPv4 address: {entry}") from None
    if address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified:
        raise ValueError(f"Disallowed address: {entry}")
    if not port:
        return LinkAddress(str(address))
    if not port.isdigit() or not 1 <= int(port) <= _MAX_PORT:
        raise ValueError(f"Invalid port: {entry}")
    return LinkAddress(str(address), int(port))


def clean_link_addresses(raw: Optional[str]) -> Optional[str]:
    """Ввод оператора — «ip» или «ip:порт» через запятую, пробел или с новой строки —
    в строку для базы. Пустой ввод → None, ошибка в адресе → ValueError."""
    entries = [entry for entry in _SEPARATOR.split(raw or "") if entry]
    addresses = list(dict.fromkeys(_parse_entry(entry) for entry in entries))
    if len(addresses) > MAX_LINK_ADDRESSES:
        raise ValueError(f"No more than {MAX_LINK_ADDRESSES} reserve addresses")
    return ", ".join(map(str, addresses)) or None


def parse_link_addresses(saved: Optional[str]) -> list[LinkAddress]:
    """Адреса из строки, сохранённой clean_link_addresses."""
    addresses = []
    for entry in _SEPARATOR.split(saved or ""):
        if not entry:
            continue
        try:
            addresses.append(_parse_entry(entry))
        except ValueError:
            # Строка попала в базу мимо проверки (восстановленный бэкап, ручная правка)
            logger.warning("Reserve address %r is not usable, skipped", entry)
    return addresses


def own_answer(server: "Server", known: Optional[dict]) -> Optional[dict]:
    """Последний ответ ноды, если он получен при нынешнем URL сервера.

    URL сменили — за ним может стоять другая машина: ни адресам, ни приметам
    прежней верить нельзя, пока новая не ответит по своему адресу."""
    if isinstance(known, dict) and known.get(ANSWER_URL_KEY) == server.url:
        return known
    return None


def named_by_node(server: "Server", known: Optional[dict]) -> list[LinkAddress]:
    """Адреса, которые нода назвала сама. У ноды на персональном сертификате — никаких."""
    if getattr(server, "dedicated_cert", False):
        return []
    return [LinkAddress(address) for address in public_interface_ipv4(known)]


def _url_port(url: str) -> Optional[int]:
    try:
        return urlsplit(url).port
    except ValueError:
        return None


async def resolve_primary_ip(server_url: str) -> Optional[str]:
    """IP основного адреса — чтобы не пробовать его же как запасной. None, если
    домен из URL не удалось разрешить за PRIMARY_RESOLVE_SECONDS."""
    host = urlsplit(server_url).hostname or ""
    try:
        return await asyncio.wait_for(host_to_ip(host), PRIMARY_RESOLVE_SECONDS)
    except asyncio.TimeoutError:
        return None


def link_candidates(server: "Server", known: Optional[dict], primary_ip: Optional[str]) -> list[LinkAddress]:
    """Запасные адреса сервера по порядку: вписанные оператором, затем названные нодой."""
    primary_port = _url_port(server.url)
    manual = parse_link_addresses(getattr(server, "reserve_link_addresses", None))
    return [
        address
        for address in dict.fromkeys([*manual, *named_by_node(server, known)])
        if not (address.host == primary_ip and address.port in (None, primary_port))
    ]


def _interfaces(metrics: Optional[dict]) -> list[dict]:
    network = metrics.get("network") if isinstance(metrics, dict) else None
    interfaces = network.get("interfaces") if isinstance(network, dict) else None
    return [interface for interface in interfaces or [] if isinstance(interface, dict)]


def machine_macs(metrics: Optional[dict]) -> frozenset[str]:
    """MAC физических карт из ответа ноды: у мостов и veth они случайные."""
    return frozenset(
        interface["mac"].lower()
        for interface in _interfaces(metrics)
        if not interface.get("is_virtual")
        and isinstance(interface.get("mac"), str)
        and interface["mac"].lower() not in _SHARED_MACS
    )


def _own_ipv4(metrics: Optional[dict]) -> frozenset[str]:
    """IPv4, которые стоят на картах самой машины (в отличие от адресов за NAT)."""
    return frozenset(
        entry["address"]
        for interface in _interfaces(metrics)
        for entry in interface.get("addresses") or []
        if isinstance(entry, dict) and entry.get("type") == "ipv4" and isinstance(entry.get("address"), str)
    )


def _system_text(metrics: Optional[dict], field: str) -> Optional[str]:
    system = metrics.get("system") if isinstance(metrics, dict) else None
    value = system.get(field) if isinstance(system, dict) else None
    return value if isinstance(value, str) and value else None


def _booted_after_last_answer(known: dict, answer: dict, now: float) -> bool:
    """Загрузилась ли машина позже, чем панель последний раз слышала сервер.

    Сервер перезагрузили — он поднялся после своего последнего ответа. Другая
    машина с тем же MAC работала и раньше: её аптайм уходит глубже этого момента."""
    system = answer.get("system")
    uptime = system.get("uptime_seconds") if isinstance(system, dict) else None
    heard_at = known.get(ANSWER_TIME_KEY)
    if isinstance(uptime, bool) or not isinstance(uptime, (int, float)):
        return False
    if isinstance(heard_at, bool) or not isinstance(heard_at, (int, float)):
        return False
    return now - uptime >= heard_at - REBOOT_SLACK_SECONDS


def same_machine(known: Optional[dict], answer: dict, now: float) -> bool:
    """Та же ли машина прислала ответ, что и последний принятый.

    Нужен MAC хотя бы одной общей физической карты и одно из двух: тот же boot_id
    либо загрузка позже последнего принятого ответа (сервер перезагрузили). Одного
    MAC мало: он бывает одинаковым у разных машин (выводится из внутреннего адреса
    в GCP, задан заранее у мостов LXC). У машины без MAC (venet в OpenVZ) остаются
    boot_id и имя хоста: boot_id общий у контейнеров одного хоста.
    Машину, о которой ничего не известно, узнать нельзя — запасной адрес ей не достанется."""
    known_boot = _system_text(known, "boot_id")
    same_boot = known_boot is not None and known_boot == _system_text(answer, "boot_id")
    known_macs = machine_macs(known)
    if not known_macs:
        known_host = _system_text(known, "hostname")
        return same_boot and known_host is not None and known_host == _system_text(answer, "hostname")
    if known_macs.isdisjoint(machine_macs(answer)):
        return False
    return same_boot or _booted_after_last_answer(known, answer, now)


def _with_address(server_url: str, address: LinkAddress) -> str:
    parts = urlsplit(server_url)
    port = address.port or _url_port(server_url)
    netloc = address.host if port is None else f"{address.host}:{port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", "")).rstrip("/")


def _route_key(url: httpx.URL) -> RouteKey:
    return url.scheme, url.host, url.port


@dataclass
class _Link:
    server_name: str
    address: LinkAddress
    base_url: str
    route_key: RouteKey
    since: datetime
    # Адрес стоит на карте самой машины: её sshd отвечает и на нём
    direct: bool
    next_primary_check: float
    primary_answers: int = 0
    checking: bool = False
    foreign_primary_reported: bool = False


@dataclass
class _Search:
    """Сервер, чей основной адрес молчит, а запасной ещё не найден."""
    failed_rounds: int = 0
    next_round_at: float = 0.0
    cursor: int = 0
    task: Optional[asyncio.Task] = None


class NodeLinks:
    def __init__(
        self, clock: Callable[[], float] = time.monotonic, wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._clock = clock
        self._wall_clock = wall_clock
        self._enabled = False
        self._links: dict[int, _Link] = {}
        # Тот же набор, но по адресу из URL: по нему транспорт клиента узнаёт свой запрос
        self._routes: dict[RouteKey, _Link] = {}
        self._searches: dict[int, _Search] = {}
        # Адрес, который уже выручал сервер, пробуется первым
        self._proven: dict[int, LinkAddress] = {}
        self._foreign: dict[tuple[int, LinkAddress], float] = {}
        # Серверы, чей последний опрос дошёл до ноды по основному адресу
        self._on_primary: set[int] = set()
        self._tasks: set[asyncio.Task] = set()
        self._search_limit = asyncio.Semaphore(SEARCH_CONCURRENCY)
        self._check_limit = asyncio.Semaphore(PRIMARY_CHECK_CONCURRENCY)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        if enabled == self._enabled:
            return
        self._enabled = enabled
        logger.info("Reserve links are turned %s", "on" if enabled else "off")
        if enabled:
            return
        for server_id in list(self._links):
            self._close(server_id, "reserve links are turned off")
        for server_id in list(self._searches):
            self._drop_search(server_id)

    def serves(self, server: "Server") -> bool:
        return self._enabled and bool(getattr(server, "pki_enabled", False))

    def has_link(self, server_id: int) -> bool:
        return server_id in self._links

    def state_of(self, server_id: int) -> Optional[LinkState]:
        link = self._links.get(server_id)
        return LinkState(str(link.address), link.since) if link else None

    def host_of(self, server_id: int) -> Optional[str]:
        link = self._links.get(server_id)
        return link.address.host if link else None

    def ssh_host_of(self, server_id: int) -> Optional[str]:
        """Адрес связи, годный и для SSH. Своя машина проверена на порту API: адрес
        за NAT и вписанный вход на 22-м порту могут вести на шлюз или чужой сервер."""
        link = self._links.get(server_id)
        return link.address.host if link and link.direct else None

    def on_primary(self, server_id: int) -> bool:
        """Дошёл ли последний опрос до ноды по её основному адресу."""
        return server_id in self._on_primary

    def base_url(self, server: "Server") -> str:
        """Адрес, по которому сейчас идёт связь с нодой."""
        if not self._links:
            return server.url
        link = self._links.get(server.id)
        return link.base_url if link else server.url

    def redirect(self, url: httpx.URL) -> Optional[httpx.URL]:
        """Куда на самом деле уходит запрос по адресу из URL сервера; None — туда же."""
        if not self._routes:
            return None
        link = self._routes.get(_route_key(url))
        if link is None:
            return None
        return url.copy_with(host=link.address.host, port=link.address.port or url.port)

    def forget(self, server_id: int) -> None:
        """Сервер удалён, выключен или сменил адрес: всё, что о нём выяснено, устарело."""
        self._close(server_id, "the server was changed")
        self._drop_search(server_id)
        self._proven.pop(server_id, None)
        self._on_primary.discard(server_id)
        for key in [key for key in self._foreign if key[0] == server_id]:
            del self._foreign[key]

    def reset(self) -> None:
        """Всё выясненное о парке устарело разом: база восстановлена из бэкапа,
        у серверов другие адреса и другие номера."""
        for server_id in list(self._links):
            self._close(server_id, "the server list was replaced")
        for server_id in list(self._searches):
            self._drop_search(server_id)
        self._proven.clear()
        self._foreign.clear()
        self._on_primary.clear()

    async def wait_idle(self) -> None:
        """Дождаться идущих поисков и проверок основного адреса."""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def stop(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def poll(self, server: "Server", *, known: Optional[dict], failed_polls: int, ask: Ask) -> NodeAnswer:
        """Опрос ноды по адресу, через который с ней сейчас идёт связь.

        `ask(None)` спрашивает ноду по текущему адресу связи, `ask(base_url)` — ровно
        по названному. `known` — последний принятый ответ ноды, `failed_polls` —
        сколько опросов подряд уже сорвалось. Поиск запасного адреса и проверка
        основного идут в фоне и на следующих опросах меняют адрес связи."""
        known = own_answer(server, known)
        link = self._links.get(server.id)
        if link is not None and self.serves(server):
            return await self._poll_reserve(server, link, known, ask)
        if link is not None:
            self._close(server.id, "the server no longer qualifies")

        answer = await ask(None)
        if not answer.unreachable:
            self._on_primary.add(server.id)
            self._drop_search(server.id)
            return answer
        self._on_primary.discard(server.id)
        if self.serves(server) and known is not None and failed_polls + 1 >= PRIMARY_FAILURES_BEFORE_RESERVE:
            self._start_search(server, known, ask)
        return answer

    async def _poll_reserve(self, server: "Server", link: _Link, known: Optional[dict], ask: Ask) -> NodeAnswer:
        answer = await ask(None)
        if answer.metrics is not None and not same_machine(known, answer.metrics, self._wall_clock()):
            # Адрес увели у сервера, пока связь шла через него
            self._block_foreign(server, link.address)
            self._close(server.id, "another machine answers at it")
            return NodeAnswer(error={"message": FOREIGN_MACHINE_ERROR, "code": 502})
        if answer.unreachable:
            self._close(server.id, "it stopped answering")
            return answer
        if known is not None:
            self._schedule_primary_check(server, link, known, ask)
        return answer

    def _start_search(self, server: "Server", known: dict, ask: Ask) -> None:
        search = self._searches.setdefault(server.id, _Search())
        if search.task is not None or self._clock() < search.next_round_at:
            return
        search.task = self._spawn(self._run_round(server, known, ask, search))

    def _drop_search(self, server_id: int) -> None:
        search = self._searches.pop(server_id, None)
        if search is not None and search.task is not None:
            search.task.cancel()

    def _spawn(self, work: Awaitable[None]) -> asyncio.Task:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _run_round(self, server: "Server", known: dict, ask: Ask, search: _Search) -> None:
        try:
            async with self._search_limit:
                candidates = link_candidates(server, known, await resolve_primary_ip(server.url))
                batch = self._next_batch(server.id, search, candidates)
                address = await self._first_answer(server, known, batch, ask) if batch else None
            # Пока шёл раунд, сервер могли удалить, сменить или вернуть на основной адрес
            if self._searches.get(server.id) is not search or not self.serves(server):
                return
            if address is None:
                search.failed_rounds += 1
                pause = min(RETRY_BASE_SECONDS * 2 ** (search.failed_rounds - 1), RETRY_MAX_SECONDS)
                search.next_round_at = self._clock() + pause
                return
            del self._searches[server.id]
            self._open(server, address, known)
        except Exception as error:  # noqa: BLE001 — фоновая задача: о сбое узнают только из лога
            logger.error("Reserve address search for %s failed: %s", server.name, error, exc_info=True)
        finally:
            search.task = None

    def _next_batch(self, server_id: int, search: _Search, candidates: list[LinkAddress]) -> list[LinkAddress]:
        now = self._clock()
        usable = [
            address for address in candidates
            if self._foreign.get((server_id, address), 0.0) <= now
        ]
        proven = self._proven.get(server_id)
        if proven in usable:
            usable.remove(proven)
            usable.insert(0, proven)
        if not usable:
            return []
        start = search.cursor % len(usable)
        batch = (usable[start:] + usable[:start])[:CANDIDATES_PER_ROUND]
        search.cursor = start + len(batch)
        return batch

    async def _first_answer(
        self, server: "Server", known: dict, batch: list[LinkAddress], ask: Ask,
    ) -> Optional[LinkAddress]:
        """Первый адрес из пачки, по которому ответила та же машина. Сам ответ не
        нужен: ноду по найденному адресу спросит следующий опрос."""
        addresses = {
            asyncio.ensure_future(ask(_with_address(server.url, address))): address
            for address in batch
        }
        pending = set(addresses)
        deadline = self._clock() + ROUND_SECONDS
        try:
            while pending:
                done, pending = await asyncio.wait(
                    pending, timeout=max(0.0, deadline - self._clock()), return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    return None
                for task in done:
                    answer = task.result()
                    if answer.metrics is None:
                        continue
                    if same_machine(known, answer.metrics, self._wall_clock()):
                        return addresses[task]
                    self._block_foreign(server, addresses[task])
            return None
        finally:
            for task in pending:
                task.cancel()

    def _block_foreign(self, server: "Server", address: LinkAddress) -> None:
        self._foreign[(server.id, address)] = self._clock() + FOREIGN_BLOCK_SECONDS
        logger.warning(
            "Reserve address %s of %s is answered by another machine, skipped for %d min",
            address, server.name, FOREIGN_BLOCK_SECONDS // 60,
        )

    def _open(self, server: "Server", address: LinkAddress, known: dict) -> None:
        link = _Link(
            server_name=server.name,
            address=address,
            base_url=_with_address(server.url, address),
            route_key=_route_key(httpx.URL(server.url)),
            since=datetime.now(timezone.utc),
            direct=address.port is None and address.host in _own_ipv4(known),
            next_primary_check=self._clock() + PRIMARY_CHECK_SECONDS,
        )
        self._links[server.id] = link
        self._routes[link.route_key] = link
        self._on_primary.discard(server.id)
        logger.warning(
            "Reserve link opened: %s does not answer at %s, the panel reaches it at %s",
            server.name, urlsplit(server.url).netloc, address,
        )

    def _close(self, server_id: int, reason: str) -> None:
        link = self._links.pop(server_id, None)
        if link is None:
            return
        if self._routes.get(link.route_key) is link:
            # Запись сервера с тем же URL держит свою связь: подмена остаётся за ней
            twin = next((other for other in self._links.values() if other.route_key == link.route_key), None)
            if twin is None:
                del self._routes[link.route_key]
            else:
                self._routes[link.route_key] = twin
        self._proven[server_id] = link.address
        logger.info("Reserve link of %s at %s closed: %s", link.server_name, link.address, reason)

    def _schedule_primary_check(self, server: "Server", link: _Link, known: dict, ask: Ask) -> None:
        # Новая проверка не ставится, пока идёт прежняя: при сотнях связей очередь росла бы без конца
        if link.checking or self._clock() < link.next_primary_check:
            return
        link.checking = True
        self._spawn(self._check_primary(server, link, known, ask))

    async def _check_primary(self, server: "Server", link: _Link, known: dict, ask: Ask) -> None:
        try:
            async with self._check_limit:
                answer = await asyncio.wait_for(ask(server.url), PRIMARY_CHECK_TIMEOUT)
        except asyncio.TimeoutError:
            answer = NodeAnswer(unreachable=True)
        finally:
            link.checking = False
            link.next_primary_check = self._clock() + PRIMARY_CHECK_SECONDS
        if self._links.get(server.id) is not link:
            return
        if answer.metrics is None:
            link.primary_answers = 0
            return
        if not same_machine(known, answer.metrics, self._wall_clock()):
            # Основной адрес отдали другой машине: возвращаться на него нельзя
            link.primary_answers = 0
            if not link.foreign_primary_reported:
                link.foreign_primary_reported = True
                logger.warning(
                    "Own address of %s is answered by another machine: the link stays at %s",
                    server.name, link.address,
                )
            return
        link.primary_answers += 1
        if link.primary_answers >= PRIMARY_CHECKS_TO_RETURN:
            self._close(server.id, "its own address answers again")


_node_links = NodeLinks()


def get_node_links() -> NodeLinks:
    return _node_links
