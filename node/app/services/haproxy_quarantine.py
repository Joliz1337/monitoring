"""Вывод адресов из балансировки HAProxy по списку от панели.

Панель видит, что релей не доходит до адреса (потери, частые падения), и
присылает список таких адресов. Нода переводит их серверы в обслуживание
командой `set server … state maint` через admin-сокет: без reload, новые
клиенты и клиенты из stick-table уходят на другие серверы, а открытые
соединения закрывает `shutdown sessions server` — иначе клиент висел бы на
больном сервере, пока соединение не умрёт само.

Мёртвому серверу панель может назвать запасной выходной адрес релея. Тогда до
отключения основных строк нода добавляет командой `add server` вторую строку
того же сервера с `source` этого адреса: клиенты идут к серверу другой дорогой,
и правило ни на миг не остаётся без него. При возврате запасная строка уходит в
обслуживание без закрытия соединений и удаляется (`del server`), когда они доживут.

Список декларативный и со сроком: чего в нём нет или что панель перестала
подтверждать, нода возвращает в работу сама. Состояние лежит на диске — после
перезапуска агента сервер, переведённый в обслуживание, не должен остаться в
нём навсегда. Источник правды о строках — живой `show stat`: приведение
смотрит на текущий статус, поэтому reload HAProxy (новый воркер со всеми
серверами в работе и без добавленных строк) лечится тем же проходом, что и
обычная отправка панели.
"""

import asyncio
import json
import logging
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from enum import Enum
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Collection, Mapping, Optional, Sequence

from app.config import get_settings
from app.services.haproxy_down_counter import RowKey, Target, get_down_counter
from app.services.haproxy_manager import get_haproxy_manager
from app.services.haproxy_reserve_rows import (
    AddFailure,
    add_failure,
    add_server_command,
    effective_options,
    has_check,
    parse_reserve_row,
    reserve_row_name,
)
from app.services.haproxy_runtime_weights import NO_CHECK_STATUS, PERMISSION_DENIED, SocketPermissionError
from app.services.loss_probe import parse_addr

logger = logging.getLogger(__name__)

RECONCILE_SECONDS = 5
STATE_FILE_NAME = "haproxy_quarantine.json"
MAINT_STATUS = "MAINT"
DELETED_REPLY = "Server deleted."


class SkipReason(str, Enum):
    LAST_SERVER = "last_server"
    SHARE_LIMIT = "share_limit"
    MANUAL_MAINT = "manual_maint"
    ERROR = "error"


@dataclass(frozen=True)
class AppliedRow:
    backend: str
    server: str
    # Соединений на строке в момент отключения; 0 — строка отключена раньше
    sessions: int


@dataclass(frozen=True)
class SkippedBackend:
    backend: str
    reason: SkipReason


@dataclass(frozen=True)
class ReserveRow:
    backend: str
    server: str
    exit_ip: str


@dataclass(frozen=True)
class ReserveSkipped:
    backend: str
    reason: AddFailure


@dataclass
class TargetResult:
    ip: str
    port: int
    # Адрес есть среди серверов HAProxy; False — отключать нечего
    found: bool
    applied: list[AppliedRow] = field(default_factory=list)
    skipped: list[SkippedBackend] = field(default_factory=list)
    reserve: list[ReserveRow] = field(default_factory=list)
    reserve_skipped: list[ReserveSkipped] = field(default_factory=list)


@dataclass(frozen=True)
class _Lease:
    deadline: float
    # Сервер не отвечает на проверку «как клиент»: такой адрес выводится без предохранителей
    dead: bool = False
    # Адрес релея, через который мёртвый сервер ещё отвечает: по нему идёт запасная строка
    exit_ip: Optional[str] = None


@dataclass
class _Plan:
    rows: dict[Target, list[tuple[str, dict]]] = field(default_factory=dict)
    skipped: dict[Target, list[SkippedBackend]] = field(default_factory=dict)
    found: set[Target] = field(default_factory=set)

    def row_keys(self) -> set[RowKey]:
        return {(backend, row["name"]) for rows in self.rows.values() for backend, row in rows}


@dataclass
class _Placement:
    rows: dict[Target, list[ReserveRow]] = field(default_factory=dict)
    skipped: dict[Target, list[ReserveSkipped]] = field(default_factory=dict)
    # Зарегистрированы в этом проходе: в срезе show stat, прочитанном до команд, их нет
    added: list[RowKey] = field(default_factory=list)


def _in_maintenance(row: dict) -> bool:
    return (row.get("status") or "").startswith(MAINT_STATUS)


def _is_reserve(row: dict) -> bool:
    return parse_reserve_row(row.get("name") or "") is not None


def _serves(row: dict) -> bool:
    status = row.get("status") or ""
    alive = status.startswith("UP") or status == NO_CHECK_STATUS
    return alive and not row.get("backup") and (row.get("weight") or 0) > 0


def _serving_left(servers: Sequence[dict], removed: set[Target]) -> bool:
    # Запасная строка ведёт к выведенному адресу другой дорогой — клиентов правила она обслуживает
    return any(_serves(row) and (_is_reserve(row) or parse_addr(row.get("addr") or "") not in removed)
               for row in servers)


def _refusal(servers: Sequence[dict], accepted: set[Target], target: Target, limit: int) -> Optional[SkipReason]:
    """Почему нельзя вывести адрес, который может оказаться рабочим."""
    if len(accepted) >= limit:
        return SkipReason.SHARE_LIMIT
    if not _serving_left(servers, accepted | {target}):
        return SkipReason.LAST_SERVER
    return None


def plan_quarantine(proxies: Sequence[dict], targets: Sequence[Target], max_share_pct: int,
                    dead: Collection[Target] = frozenset()) -> _Plan:
    """Какие адреса можно вывести в каждом backend. Адреса идут в порядке
    панели (худшие первыми): слотов меньше, чем желающих, — достаются первым.

    Мёртвые адреса (`dead`) выводятся всегда, без обоих предохранителей: сервер,
    который клиентам не отвечает, бесполезен, сколько бы живых ни осталось.
    Backend, где мертвы все, остаётся без серверов и отказывает клиенту сразу
    (или уходит на backup) — с мёртвым сервером в работе клиент получил бы
    принятое подключение и ждал ответа до своего таймаута. Слоты доли мёртвые
    занимают, причём первыми, где бы ни стояли в списке: чем их больше, тем
    меньше остаётся на адреса с потерями, которые могут оказаться рабочими.

    Запасные строки адресу не принадлежат: с основными они не выводятся и в доле
    не считаются."""
    plan = _Plan()
    targets = sorted(targets, key=lambda target: target not in dead)
    for proxy in proxies:
        servers = proxy.get("servers") or []
        rows_by_target: dict[Target, list[dict]] = {}
        for row in servers:
            target = parse_addr(row.get("addr") or "")
            if target is not None and not _is_reserve(row):
                rows_by_target.setdefault(target, []).append(row)
        limit = len(rows_by_target) * max_share_pct // 100
        accepted: set[Target] = set()
        for target in targets:
            if target not in rows_by_target:
                continue
            plan.found.add(target)
            reason = None if target in dead else _refusal(servers, accepted, target, limit)
            if reason is not None:
                plan.skipped.setdefault(target, []).append(SkippedBackend(proxy["name"], reason))
                continue
            accepted.add(target)
            plan.rows.setdefault(target, []).extend((proxy["name"], row) for row in rows_by_target[target])
    return plan


def _stored_lease(item: dict) -> _Lease:
    # Файл агента до пометок поля dead не знает: его адреса — в пределах доли; до запасных строк — поля exit
    exit_ip = item.get("exit")
    return _Lease(float(item["deadline"]), bool(item.get("dead")), None if exit_ip is None else str(exit_ip))


class Quarantine:
    def __init__(
        self,
        run_command: Callable[[str], str],
        read_proxies: Callable[[], list[dict]],
        state_path: Path,
        clock: Callable[[], float] = time.time,
        on_maint: Callable[[RowKey], None] = lambda _row: None,
        on_release: Callable[[Target], None] = lambda _target: None,
        read_config: Callable[[], str] = lambda: "",
        local_ips: Callable[[], Collection[str]] = tuple,
    ):
        self._run_command = run_command
        self._read_proxies = read_proxies
        self._read_config = read_config
        self._local_ips = local_ips
        self._state_path = state_path
        self._clock = clock
        self._on_maint = on_maint
        self._on_release = on_release
        # Адрес → срок и пометка панели; порядок — порядок её списка
        self._leases: dict[Target, _Lease] = {}
        # Строки, которые перевёл в обслуживание этот менеджер, и их адрес
        self._owned: dict[RowKey, Target] = {}
        self._owned_view: frozenset[RowKey] = frozenset()
        # Запасные строки в работе: их адрес и выходной адрес релея
        self._reserve: dict[RowKey, tuple[Target, str]] = {}
        self._reserve_view: Mapping[Target, str] = MappingProxyType({})
        # Запасные строки в обслуживании, на которых ещё живут соединения: del server — каждый круг
        self._retired: set[RowKey] = set()
        self._max_share_pct = 0
        self._drop_sessions = False
        self._saved: Optional[str] = None
        self._failing = False
        # apply и фоновый круг идут из тред-пула одновременно
        self._lock = threading.Lock()
        self._task: Optional[asyncio.Task] = None
        self._load()

    def apply(self, targets: Sequence[Target], ttl_seconds: int, max_share_pct: int,
              drop_sessions: bool, dead: Collection[Target] = frozenset(),
              exits: Mapping[Target, str] = MappingProxyType({})) -> list[TargetResult]:
        """Полный список отключённых адресов релея; срез show stat читается до
        любых изменений — мёртвый сокет не должен менять сроки."""
        with self._lock:
            proxies = self._read_proxies()
            now = self._clock()
            self._leases = {target: _Lease(now + ttl_seconds, target in dead, exits.get(target))
                            for target in dict.fromkeys(targets)}
            self._max_share_pct = max_share_pct
            self._drop_sessions = drop_sessions
            return self._enforce(proxies, now)

    def reconcile(self) -> None:
        """Истёкшие сроки — вернуть; действующие — привести HAProxy к ним: после
        reload отключить заново, при упавшем соседе вернуть последний сервер."""
        with self._lock:
            if not (self._leases or self._owned or self._reserve or self._retired):
                return
            self._enforce(self._read_proxies(), self._clock())

    def quarantined_rows(self) -> frozenset[RowKey]:
        """Снимок без замка: зовётся из цикла событий на каждый запрос статистики,
        а замок на время зависшего сокета держит фоновый круг."""
        return self._owned_view

    def reserve_exits(self) -> Mapping[Target, str]:
        """Адрес → запасной адрес релея, чья строка сейчас в работе; снимок без замка, как quarantined_rows()."""
        return self._reserve_view

    def _enforce(self, proxies: Sequence[dict], now: float) -> list[TargetResult]:
        self._leases = {target: lease for target, lease in self._leases.items() if lease.deadline > now}
        dead = {target for target, lease in self._leases.items() if lease.dead}
        live = {(proxy["name"], row["name"]): row for proxy in proxies for row in proxy.get("servers") or []}
        try:
            plan = plan_quarantine(proxies, list(self._leases), self._max_share_pct, dead)
            self._return_rows(live, plan.row_keys())
            placement = self._place_reserve_rows(live, plan)
            results = self._disable_rows(plan, placement)
            self._retire_reserve_rows(live, placement.added)
            return results
        finally:
            self._publish()
            self._save()

    def _return_rows(self, live: Mapping[RowKey, dict], wanted: set[RowKey]) -> None:
        returned: set[Target] = set()
        for row in [row for row in self._owned if row not in wanted]:
            if row in live:
                # Ответ с ошибкой — сервера больше нет, держать его за собой незачем
                self._command(f"set server {row[0]}/{row[1]} state ready")
            returned.add(self._owned.pop(row))
        still_out = set(self._owned.values())
        for target in sorted(returned):
            if target not in self._leases and target not in still_out:
                self._on_release(target)

    def _place_reserve_rows(self, live: Mapping[RowKey, dict], plan: _Plan) -> _Placement:
        """Запасная строка на каждое правило мёртвого адреса с выходным адресом —
        до того, как основные уйдут в обслуживание."""
        placement = _Placement()
        wanted = {target: lease.exit_ip for target, lease in self._leases.items() if lease.dead and lease.exit_ip}
        local_ips = set(self._local_ips()) if wanted else set()
        # Конфиг с диска нужен только для add server — после reload, а не каждый круг
        config = cache(self._read_config)
        for target, exit_ip in wanted.items():
            for backend, main in self._main_rows(plan.rows.get(target, [])):
                key = (backend, reserve_row_name(main["name"], exit_ip))
                failure = (self._place_reserve_row(key, main, exit_ip, live.get(key), config, placement.added)
                           if exit_ip in local_ips else AddFailure.NO_ADDRESS)
                if failure is None:
                    placement.rows.setdefault(target, []).append(ReserveRow(backend, key[1], exit_ip))
                else:
                    placement.skipped.setdefault(target, []).append(ReserveSkipped(backend, failure))
        self._reserve = {(row.backend, row.server): (target, row.exit_ip)
                         for target, rows in placement.rows.items() for row in rows}
        return placement

    def _main_rows(self, rows: Sequence[tuple[str, dict]]) -> list[tuple[str, dict]]:
        """По строке адреса на правило — первая, которую не выключил человек: её повторяет запасная."""
        mains: dict[str, dict] = {}
        for backend, row in rows:
            if not _in_maintenance(row) or (backend, row["name"]) in self._owned:
                mains.setdefault(backend, row)
        return list(mains.items())

    def _place_reserve_row(self, key: RowKey, main: dict, exit_ip: str, row: Optional[dict],
                           config: Callable[[], str], added: list[RowKey]) -> Optional[AddFailure]:
        """None — запасная строка в работе."""
        backend, server = key
        if row is not None and not _in_maintenance(row):
            return None
        if row is None:
            failure = self._add_reserve_row(key, main, exit_ip, config(), added)
            if failure is not None:
                return failure
        # Вес — как у основной сейчас, а не из конфига: веса по нагрузке ставятся ей через сокет
        if self._command(f"set server {backend}/{server} weight {main.get('weight') or 0}") is not None:
            return AddFailure.ERROR
        if self._command(f"set server {backend}/{server} state ready") is not None:
            return AddFailure.ERROR
        return None

    def _add_reserve_row(self, key: RowKey, main: dict, exit_ip: str, config: str,
                         added: list[RowKey]) -> Optional[AddFailure]:
        backend, server = key
        options = effective_options(config, backend, main["name"])
        if options is None:
            logger.warning("Quarantine: %s/%s is not in the config on disk, no reserve row", backend, main["name"])
            return AddFailure.ERROR
        failure = add_failure(self._reply(add_server_command(backend, main["name"], main["addr"], options, exit_ip)))
        if failure is not None:
            return failure
        added.append(key)
        # Добавленная строка встаёт без проверок, даже если в команде есть check
        if has_check(options) and self._command(f"enable health {backend}/{server}") is not None:
            return AddFailure.ERROR
        return None

    def _disable_rows(self, plan: _Plan, placement: _Placement) -> list[TargetResult]:
        results = []
        for target in self._leases:
            result = TargetResult(target[0], target[1], target in plan.found,
                                  skipped=list(plan.skipped.get(target, [])),
                                  reserve=placement.rows.get(target, []),
                                  reserve_skipped=placement.skipped.get(target, []))
            for backend, row in plan.rows.get(target, []):
                key = (backend, row["name"])
                outcome = self._disable_row(key, row, target)
                if isinstance(outcome, AppliedRow):
                    result.applied.append(outcome)
                elif SkippedBackend(backend, outcome) not in result.skipped:
                    result.skipped.append(SkippedBackend(backend, outcome))
            results.append(result)
        return results

    def _disable_row(self, key: RowKey, row: dict, target: Target) -> AppliedRow | SkipReason:
        backend, server = key
        if _in_maintenance(row):
            # Чужое обслуживание (disabled в конфиге, ручной disable server) не наше:
            # ни отключать повторно, ни возвращать его потом нельзя
            return AppliedRow(backend, server, 0) if key in self._owned else SkipReason.MANUAL_MAINT
        if self._command(f"set server {backend}/{server} state maint") is not None:
            return SkipReason.ERROR
        self._owned[key] = target
        self._on_maint(key)
        if self._drop_sessions:
            self._command(f"shutdown sessions server {backend}/{server}")
        return AppliedRow(backend, server, row.get("scur") or 0)

    def _retire_reserve_rows(self, live: Mapping[RowKey, dict], added: Sequence[RowKey]) -> None:
        """Запасные строки не в работе — в том числе чужие этому состоянию (файл потерян)
        и те, чья основная пропала или ушла на другой адрес, — в обслуживание и del server."""
        present = [key for key, row in live.items() if _is_reserve(row)] + list(added)
        self._retired = set()
        for key in present:
            if key in self._reserve:
                continue
            row = live.get(key)
            # Строка, добавленная в этом проходе, ещё в обслуживании
            if row is not None and not _in_maintenance(row):
                self._switch_off_reserve_row(key, row)
            # Отказ — на строке ещё есть соединения: следующий круг попробует снова
            if DELETED_REPLY not in self._reply(f"del server {key[0]}/{key[1]}"):
                self._retired.add(key)

    def _switch_off_reserve_row(self, key: RowKey, row: dict) -> None:
        backend, server = key
        if self._command(f"set server {backend}/{server} state maint") is not None:
            return
        # Сервер остаётся выведенным, а этот путь панель сменила или убрала — клиенты
        # переподключатся по новому. У вернувшегося сервера соединения доживают сами
        if self._drop_sessions and parse_addr(row.get("addr") or "") in self._leases:
            self._command(f"shutdown sessions server {backend}/{server}")

    def _reply(self, command: str) -> str:
        """Ответ HAProxy как есть: add server и del server отвечают текстом и на успех."""
        reply = self._run_command(command).strip()
        if PERMISSION_DENIED in reply:
            raise SocketPermissionError(reply)
        return reply

    def _command(self, command: str) -> Optional[str]:
        """None — успех; иначе текст ошибки HAProxy."""
        return self._reply(command) or None

    def _publish(self) -> None:
        self._owned_view = frozenset(self._owned)
        self._reserve_view = MappingProxyType(dict(self._reserve.values()))

    def _serialized(self) -> str:
        return json.dumps({
            "max_share_pct": self._max_share_pct,
            "drop_sessions": self._drop_sessions,
            "leases": [{"ip": ip, "port": port, "deadline": lease.deadline, "dead": lease.dead, "exit": lease.exit_ip}
                       for (ip, port), lease in self._leases.items()],
            "owned": [{"backend": backend, "server": server, "ip": ip, "port": port}
                      for (backend, server), (ip, port) in self._owned.items()],
            "reserve": [{"backend": backend, "server": server, "ip": ip, "port": port, "exit": exit_ip}
                        for (backend, server), ((ip, port), exit_ip) in self._reserve.items()],
        })

    def _save(self) -> None:
        state = self._serialized()
        if state == self._saved:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(state, encoding="utf-8")
            tmp.replace(self._state_path)
            self._saved = state
        except OSError as e:
            logger.error("Cannot save quarantine state %s: %s", self._state_path, e)

    def _load(self) -> None:
        if not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            leases = {(str(item["ip"]), int(item["port"])): _stored_lease(item) for item in data["leases"]}
            owned = {(str(item["backend"]), str(item["server"])): (str(item["ip"]), int(item["port"]))
                     for item in data["owned"]}
            # Файл агента до запасных строк их списка не знает
            reserve = {(str(item["backend"]), str(item["server"])): ((str(item["ip"]), int(item["port"])),
                                                                      str(item["exit"]))
                       for item in data.get("reserve", [])}
            max_share_pct, drop_sessions = int(data["max_share_pct"]), bool(data["drop_sessions"])
        except (OSError, ValueError, KeyError, TypeError) as e:
            logger.error("Quarantine state %s is unreadable, starting clean: %s", self._state_path, e)
            return
        self._leases, self._owned, self._reserve = leases, owned, reserve
        self._publish()
        self._max_share_pct, self._drop_sessions = max_share_pct, drop_sessions
        self._saved = self._serialized()

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(RECONCILE_SECONDS)
            try:
                await asyncio.to_thread(self.reconcile)
            except (OSError, SocketPermissionError) as e:
                # Сокет молчит (reload, HAProxy остановлен): сроки ждут следующего круга
                if not self._failing:
                    logger.warning("Quarantine round skipped, will retry: %s", e)
                self._failing = True
                continue
            except Exception:
                # Круг не должен умереть: без него серверы некому вернуть по сроку
                logger.exception("Quarantine round failed, will retry")
                continue
            self._failing = False


def _local_addresses() -> Collection[str]:
    from app.services.metrics_collector import get_collector

    try:
        return get_collector().accounted_ipv4_addresses()
    except OSError as e:
        # Без адресов запасная строка не ставится: панель получит no_address
        logger.warning("Quarantine: local addresses are unreadable: %s", e)
        return ()


_quarantine: Optional[Quarantine] = None


def get_quarantine() -> Quarantine:
    global _quarantine
    if _quarantine is None:
        manager = get_haproxy_manager()
        counter = get_down_counter()
        _quarantine = Quarantine(
            manager.runtime_command,
            manager.read_live_proxies,
            Path(get_settings().traffic_db_path).parent / STATE_FILE_NAME,
            on_maint=counter.skip_next,
            on_release=counter.reset,
            read_config=manager.get_config,
            local_ips=_local_addresses,
        )
    return _quarantine
