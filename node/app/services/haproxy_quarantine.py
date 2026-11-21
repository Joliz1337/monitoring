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
Команды запасных строк — в haproxy_quarantine_reserve.py.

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
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Collection, ContextManager, Mapping, Optional, Sequence

from app.config import get_settings
from app.services.haproxy_down_counter import RowKey, Target, get_down_counter
from app.services.haproxy_manager import get_haproxy_manager
from app.services.haproxy_quarantine_reserve import (
    Placement,
    RefusalKey,
    ReserveRow,
    ReserveRows,
    ReserveSkipped,
)
from app.services.haproxy_reserve_rows import AddFailure
from app.services.haproxy_runtime_weights import NO_CHECK_STATUS, PERMISSION_DENIED, SocketPermissionError
from app.services.haproxy_server_rows import draining_rows, in_maintenance
from app.services.loss_probe import parse_addr

logger = logging.getLogger(__name__)

RECONCILE_SECONDS = 5
STATE_FILE_NAME = "haproxy_quarantine.json"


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


def _serves(row: dict) -> bool:
    status = row.get("status") or ""
    alive = status.startswith("UP") or status == NO_CHECK_STATUS
    return alive and not row.get("backup") and (row.get("weight") or 0) > 0


def _serving_left(servers: Sequence[dict], reserve: Collection[str], removed: set[Target]) -> bool:
    # Запасная строка ведёт к выведенному адресу другой дорогой — клиентов правила она обслуживает
    return any(_serves(row) and (row["name"] in reserve or parse_addr(row.get("addr") or "") not in removed)
               for row in servers)


def _refusal(servers: Sequence[dict], reserve: Collection[str], accepted: set[Target], target: Target,
             limit: int) -> Optional[SkipReason]:
    """Почему нельзя вывести адрес, который может оказаться рабочим."""
    if len(accepted) >= limit:
        return SkipReason.SHARE_LIMIT
    if not _serving_left(servers, reserve, accepted | {target}):
        return SkipReason.LAST_SERVER
    return None


def plan_quarantine(proxies: Sequence[dict], targets: Sequence[Target], max_share_pct: int,
                    dead: Collection[Target] = frozenset(),
                    withdrawn: Collection[RowKey] = frozenset(),
                    reserve: Collection[RowKey] = frozenset()) -> _Plan:
    """Какие адреса можно вывести в каждом backend. Адреса идут в порядке
    панели (худшие первыми): слотов меньше, чем желающих, — достаются первым.

    Мёртвые адреса (`dead`) выводятся всегда, без обоих предохранителей: сервер,
    который клиентам не отвечает, бесполезен, сколько бы живых ни осталось.
    Backend, где мертвы все, остаётся без серверов и отказывает клиенту сразу
    (или уходит на backup) — с мёртвым сервером в работе клиент получил бы
    принятое подключение и ждал ответа до своего таймаута. Слоты доли мёртвые
    занимают, причём первыми, где бы ни стояли в списке: чем их больше, тем
    меньше остаётся на адреса с потерями, которые могут оказаться рабочими.

    Запасные строки (`reserve`) адресу не принадлежат: с основными они не выводятся и
    в доле не считаются, а живым сервером правила считаются — кроме тех, что этот проход
    уберёт (`withdrawn`): иначе правило осталось бы без серверов от наших же команд."""
    plan = _Plan()
    targets = sorted(targets, key=lambda target: target not in dead)
    for proxy in proxies:
        servers = proxy.get("servers") or []
        own = {row["name"] for row in servers if (proxy["name"], row["name"]) in reserve}
        cover = [row for row in servers if (proxy["name"], row["name"]) not in withdrawn]
        rows_by_target: dict[Target, list[dict]] = {}
        for row in servers:
            target = parse_addr(row.get("addr") or "")
            if target is not None and row["name"] not in own:
                rows_by_target.setdefault(target, []).append(row)
        limit = len(rows_by_target) * max_share_pct // 100
        accepted: set[Target] = set()
        for target in targets:
            if target not in rows_by_target:
                continue
            plan.found.add(target)
            reason = None if target in dead else _refusal(cover, own, accepted, target, limit)
            if reason is not None:
                plan.skipped.setdefault(target, []).append(SkippedBackend(proxy["name"], reason))
                continue
            accepted.add(target)
            plan.rows.setdefault(target, []).extend((proxy["name"], row) for row in rows_by_target[target])
    return plan


def _with_reserve(result: TargetResult, placement: Placement) -> TargetResult:
    target = (result.ip, result.port)
    return replace(result, reserve=placement.rows.get(target, []), reserve_skipped=placement.skipped.get(target, []))


class _RoundConfig:
    """Конфиг с диска на один проход: читается не больше раза и только когда нужен. Сбой
    чтения тоже на весь проход — повторно в этом проходе файл не читается."""

    def __init__(self, read_config: Callable[[], str], loaded_config: Callable[[], Optional[str]],
                 proxies: Sequence[dict]):
        self._read_config = read_config
        self._loaded_config = loaded_config
        self._proxies = proxies
        self._text: Optional[str] = None
        self._error: Optional[OSError] = None
        self._draining: Optional[frozenset[RowKey]] = None
        self._removed: Optional[frozenset[RowKey]] = None

    def __call__(self) -> str:
        if self._text is None and self._error is None:
            try:
                self._text = self._read_config()
            except OSError as e:
                self._error = e
        if self._error is not None:
            raise self._error
        return self._text

    def draining(self) -> frozenset[RowKey]:
        """Строки, которых нет в файле на диске, — в том числе пока он ещё проверяется."""
        if self._draining is None:
            self._draining = draining_rows(self._proxies, self())
        return self._draining

    def removed(self) -> frozenset[RowKey]:
        """Строки, убранные из конфига наверняка: HAProxy работает ровно с этим файлом. Загруженный
        конфиг спрашивается, только когда строки без файла есть."""
        if self._removed is None:
            draining = self.draining()
            self._removed = draining if draining and self._loaded_config() == self() else frozenset()
        return self._removed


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
        loaded_config: Optional[Callable[[], Optional[str]]] = None,
        config_settled: Callable[[], ContextManager[None]] = nullcontext,
    ):
        self._run_command = run_command
        self._read_proxies = read_proxies
        # Проход целиком внутри: пока менеджер меняет конфиг, файл на диске ещё может откатиться
        self._config_settled = config_settled
        self._read_config = read_config
        # Конфиг, с которым работает HAProxy (None — неизвестно); не задан — HAProxy работает с файлом на диске
        self._loaded_config = loaded_config or read_config
        self._config_failing = False
        self._reserve_rows = ReserveRows(self._reply, self._command, local_ips)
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
        # Отказы в запасной строке: повторяет их только apply(), не круг
        self._refused: dict[RefusalKey, AddFailure] = {}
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
        # Замки всюду в одном порядке: сначала изменения конфига, потом свой
        with self._config_settled(), self._lock:
            proxies = self._read_proxies()
            now = self._clock()
            self._leases = {target: _Lease(now + ttl_seconds, target in dead, exits.get(target))
                            for target in dict.fromkeys(targets)}
            self._max_share_pct = max_share_pct
            self._drop_sessions = drop_sessions
            return self._enforce(proxies, now, retry_refused=True)

    def reconcile(self) -> None:
        """Истёкшие сроки — вернуть; действующие — привести HAProxy к ним: после
        reload отключить заново, при упавшем соседе вернуть последний сервер."""
        # Пустой круг не ждёт применения конфига: оно держит замок до своих таймаутов, а круг занимал бы
        # поток пула. Свой замок здесь отпускается до замка менеджера — порядок всюду «менеджер, потом свой»
        with self._lock:
            if self._idle():
                return
        with self._config_settled(), self._lock:
            if self._idle():
                return
            self._enforce(self._read_proxies(), self._clock(), retry_refused=False)

    def _idle(self) -> bool:
        return not (self._leases or self._owned or self._reserve or self._retired)

    def quarantined_rows(self) -> frozenset[RowKey]:
        """Снимок без замка: зовётся из цикла событий на каждый запрос статистики,
        а замок на время зависшего сокета держит фоновый круг."""
        return self._owned_view

    def reserve_exits(self) -> Mapping[Target, str]:
        """Адрес → запасной адрес релея, чья строка сейчас в работе; снимок без замка, как quarantined_rows()."""
        return self._reserve_view

    def _enforce(self, proxies: Sequence[dict], now: float, retry_refused: bool) -> list[TargetResult]:
        self._leases = {target: lease for target, lease in self._leases.items() if lease.deadline > now}
        dead = {target for target, lease in self._leases.items() if lease.dead}
        exits = {target: lease.exit_ip for target, lease in self._leases.items() if lease.dead and lease.exit_ip}
        live = {(proxy["name"], row["name"]): row for proxy in proxies for row in proxy.get("servers") or []}
        config = _RoundConfig(self._read_config, self._loaded_config, proxies)
        try:
            wanted = self._reserve_rows.wanted(live, exits, self._owned, config, config.removed)
            plan = plan_quarantine(proxies, list(self._leases), self._max_share_pct, dead, wanted.withdrawn,
                                   wanted.reserve)
            self._return_rows(live, plan.row_keys(), config.draining)
            placement = self._reserve_rows.place(live, wanted, self._refused, retry_refused)
            results = self._disable_rows(plan)
            # Выведенные основные — уже после предохранителей этого прохода: вернувшемуся
            # серверу соединения на запасной строке не рвут
            retired = self._reserve_rows.retire(live, wanted.reserve, placement.in_work, placement.added,
                                                set(self._owned), self._drop_sessions)
            self._reserve_rows.place_blocked(placement, retired, wanted)
            self._reserve, self._refused, self._retired = placement.in_work, placement.refused, retired
            return [_with_reserve(result, placement) for result in results]
        finally:
            self._publish()
            self._save()

    def _return_rows(self, live: Mapping[RowKey, dict], wanted: set[RowKey],
                     draining: Callable[[], frozenset[RowKey]]) -> None:
        returned: set[Target] = set()
        for row in [row for row in self._owned if row not in wanted]:
            if row in live and not self._release(row, live[row], draining):
                continue
            returned.add(self._owned.pop(row))
        still_out = set(self._owned.values())
        for target in sorted(returned):
            if target not in self._leases and target not in still_out:
                self._on_release(target)

    def _release(self, key: RowKey, row: dict, draining: Callable[[], frozenset[RowKey]]) -> bool:
        """Вернуть строку в работу; False — строка остаётся за нами, нетронутой, до следующего круга.

        Строку, которой нет в конфиге на диске, не возвращают, что бы ни знал агент о загруженном:
        её убрала правка через сокет, и в работу она не должна вернуться, или идёт применение, которое
        ещё может откатиться. Поэтому её и не забывают: из HAProxy её уберёт круг удалённых строк или
        reload, а вернувшуюся в файл вернёт следующий круг. Конфиг читается, только когда возвращать
        строку из обслуживания."""
        if in_maintenance(row):
            try:
                removed = key in draining()
            except OSError as e:
                if not self._config_failing:
                    logger.warning("Quarantine: HAProxy config is unreadable, rows stay in maintenance: %s", e)
                self._config_failing = True
                return False
            self._config_failing = False
            if removed:
                return False
        # Ответ с ошибкой — сервера больше нет, держать его за собой незачем
        self._command(f"set server {key[0]}/{key[1]} state ready")
        return True

    def _disable_rows(self, plan: _Plan) -> list[TargetResult]:
        results = []
        for target in self._leases:
            result = TargetResult(target[0], target[1], target in plan.found,
                                  skipped=list(plan.skipped.get(target, [])))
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
        if in_maintenance(row):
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
            "retired": [{"backend": backend, "server": server} for backend, server in sorted(self._retired)],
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
            # Файл агента до запасных строк их списков не знает
            reserve = {(str(item["backend"]), str(item["server"])): ((str(item["ip"]), int(item["port"])),
                                                                      str(item["exit"]))
                       for item in data.get("reserve", [])}
            retired = {(str(item["backend"]), str(item["server"])) for item in data.get("retired", [])}
            max_share_pct, drop_sessions = int(data["max_share_pct"]), bool(data["drop_sessions"])
        except (OSError, ValueError, KeyError, TypeError) as e:
            logger.error("Quarantine state %s is unreadable, starting clean: %s", self._state_path, e)
            return
        self._leases, self._owned, self._reserve, self._retired = leases, owned, reserve, retired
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
    """OSError не глушится: сбой чтения — не «адреса нет», работающие запасные строки остаются.
    Пустой список ReserveRows считает тем же сбоем."""
    from app.services.metrics_collector import get_collector

    return get_collector().accounted_ipv4_addresses()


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
            loaded_config=manager.loaded_config,
            config_settled=manager.config_settled,
        )
    return _quarantine
