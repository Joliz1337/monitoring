"""Последние данные о потерях с каждой ноды — в памяти панели.

Коллектор метрик кладёт сюда блок `loss_probe` и IP интерфейсов ноды при
каждом опросе (раз в ~10 с). Отсюда читают алерт о потерях и страница
«Потери»: им нужны разобранные замеры с отметкой свежести, а не весь ответ
ноды, который иначе пришлось бы обходить по всему парку при каждом обращении.
"""

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Iterable, Mapping, Optional

# Нода, не отвечавшая дольше этого, считается без данных: её старые цифры
# не должны ни открывать, ни закрывать эпизод потерь
STALE_AFTER_SEC = 90.0
# Сколько замолчавшая нода остаётся владельцем своих адресов: за сутки молчания адрес мог
# уйти хостеру и достаться чужому
OWNER_MEMORY_SEC = 24 * 3600.0
# Адрес вне учёта с галочкой «только полные потери»: частичные потери на нём
# известны и не интересны, учитывается только почти полный отказ
TOTAL_LOSS_PCT = 95.0
# Сервер, который подключения принимает, а клиенту не отвечает, не работает целиком
NO_REPLY_LOSS_PCT = 100.0


class TargetMode(str, Enum):
    TRACKED = "tracked"
    TOTAL_ONLY = "total_only"
    HIDDEN = "hidden"


@dataclass(frozen=True)
class ReserveWay:
    """Запасной адрес релея и то, что сервер отвечает с него."""
    ip: str
    # None — проверка с этого адреса не идёт
    answers: Optional[bool]
    checks: int
    loss_pct: float
    rtt_ms: Optional[float]
    samples: int
    # Правило сейчас выходит именно с этого адреса
    active: bool = False
    stalled: Optional[bool] = None


@dataclass(frozen=True)
class LossReading:
    ip: str
    port: int
    loss_pct: float
    rtt_ms: Optional[float]
    samples: int
    # Падений сервера HAProxy за полчаса; None — адреса в HAProxy релея нет или нода старая
    downs: Optional[int] = None
    # Клиенты шлют, а сервер HAProxy не отвечает ни байтом; None — судить не по чему
    stalled: Optional[bool] = None
    # Ответил ли сервер релею на проверку «как клиент»; None — проверка не идёт.
    # При False loss_pct — NO_REPLY_LOSS_PCT, сколько бы подключений ни доходило
    answers: Optional[bool] = None
    # Сколько проверок «как клиент» подряд сервер молчит со своих выходных адресов правила
    silent_checks: int = 0
    # None — ключа в записи нет: список не присылали (учащённой проверки нет, нода старая).
    # () — проверка идёт, а запасных адресов у сервера нет: активный запасной из него пропал
    reserve: Optional[tuple[ReserveWay, ...]] = None

    @property
    def key(self) -> str:
        return f"{self.ip}:{self.port}"


@dataclass(frozen=True)
class ExcludedTarget:
    ip: str
    # None — все порты адреса
    port: Optional[int]
    total_only: bool = False

    @property
    def mode(self) -> TargetMode:
        return TargetMode.TOTAL_ONLY if self.total_only else TargetMode.HIDDEN


@dataclass(frozen=True)
class TargetRules:
    """Как учитывать адрес назначения. Правило на IP:порт сильнее правила на весь IP."""
    ips: Mapping[str, TargetMode] = field(default_factory=dict)
    endpoints: Mapping[tuple[str, int], TargetMode] = field(default_factory=dict)

    def mode(self, reading: LossReading) -> TargetMode:
        return (
            self.endpoints.get((reading.ip, reading.port))
            or self.ips.get(reading.ip)
            or TargetMode.TRACKED
        )


@dataclass(frozen=True)
class RelaySnapshot:
    server_id: int
    name: str
    readings: tuple[LossReading, ...]
    addresses: frozenset[str]
    updated_at: float


def _optional_bool(value: object) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def _parse_reserve_way(item: object) -> Optional[ReserveWay]:
    if not isinstance(item, dict):
        return None
    try:
        rtt = item.get("rtt_ms")
        return ReserveWay(
            ip=str(item["ip"]),
            answers=_optional_bool(item.get("answers")),
            checks=int(item["checks"]),
            loss_pct=float(item["loss_pct"]),
            rtt_ms=None if rtt is None else float(rtt),
            samples=int(item["samples"]),
            active=item.get("active") is True,
            stalled=_optional_bool(item.get("stalled")),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _parse_reserve(raw: object) -> Optional[tuple[ReserveWay, ...]]:
    if not isinstance(raw, list):
        return None
    ways = (_parse_reserve_way(item) for item in raw)
    return tuple(way for way in ways if way is not None)


def parse_readings(metrics: dict) -> tuple[LossReading, ...]:
    """Блок `loss_probe` метрик ноды; битые записи пропускаются."""
    readings = []
    for entry in metrics.get("loss_probe") or []:
        try:
            rtt = entry.get("rtt_ms")
            downs = entry.get("downs")
            stalled = entry.get("stalled")
            answers = entry.get("answers")
            answers = answers if isinstance(answers, bool) else None
            readings.append(LossReading(
                ip=str(entry["ip"]),
                port=int(entry["port"]),
                loss_pct=NO_REPLY_LOSS_PCT if answers is False else float(entry["loss_pct"]),
                rtt_ms=None if rtt is None else float(rtt),
                samples=int(entry.get("samples", 0)),
                downs=None if downs is None else int(downs),
                stalled=stalled if isinstance(stalled, bool) else None,
                answers=answers,
                silent_checks=int(entry.get("silent_checks") or 0),
                reserve=_parse_reserve(entry.get("reserve")),
            ))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return tuple(readings)


def parse_addresses(metrics: dict) -> frozenset[str]:
    """IPv4 ноды: адреса интерфейсов, включая дополнительные, и адреса, под которыми
    приватные выходят в интернет через NAT облака."""
    found = set()
    for iface in (metrics.get("network") or {}).get("interfaces") or []:
        if not isinstance(iface, dict):
            continue
        for address in iface.get("addresses") or []:
            if isinstance(address, dict) and address.get("type") == "ipv4":
                found.update(
                    str(value) for value in (address.get("address"), address.get("public_address")) if value
                )
    return frozenset(found)


class LossRegistry:
    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._snapshots: dict[int, RelaySnapshot] = {}
        # Серверы вне учёта потерь (loss_exclusions): снимки их храним — нужны их
        # адреса, чтобы спрятать и адреса назначения на них
        self._excluded: frozenset[int] = frozenset()
        self._target_rules = TargetRules()

    def set_excluded(self, server_ids: Iterable[int]) -> None:
        self._excluded = frozenset(server_ids)

    def set_excluded_targets(self, targets: Iterable[ExcludedTarget]) -> None:
        ips: dict[str, TargetMode] = {}
        endpoints: dict[tuple[str, int], TargetMode] = {}
        for target in targets:
            if target.port is None:
                ips[target.ip] = target.mode
            else:
                endpoints[(target.ip, target.port)] = target.mode
        self._target_rules = TargetRules(ips=ips, endpoints=endpoints)

    def update(self, server_id: int, name: str, metrics: dict) -> None:
        self._snapshots[server_id] = RelaySnapshot(
            server_id=server_id,
            name=name,
            readings=parse_readings(metrics),
            addresses=parse_addresses(metrics),
            updated_at=self._clock(),
        )

    def forget(self, server_id: int) -> None:
        self._snapshots.pop(server_id, None)

    def _recent(self, max_age: float) -> list[RelaySnapshot]:
        now = self._clock()
        return [s for s in self._snapshots.values() if now - s.updated_at <= max_age]

    def fresh(self, max_age: float = STALE_AFTER_SEC) -> list[RelaySnapshot]:
        """Релеи, чьи проверки учитываются: свежие и не исключённые."""
        return [s for s in self._recent(max_age) if s.server_id not in self._excluded]

    def owners(self) -> dict[str, str]:
        """IP → имя ноды, на которой он висит. Замолчавшая нода остаётся владельцем своих
        адресов: потери до неё видят все релеи, и подпись нужна именно тогда. Адрес,
        переехавший на другую ноду, достаётся той, что ответила позже."""
        # shortcut: после перезапуска панели лежащая нода владельцем не станет, пока не ответит;
        # поднимать реестр из servers.last_metrics, если это начнёт мешать
        by_answer_time = sorted(self._recent(OWNER_MEMORY_SEC), key=lambda s: s.updated_at)
        return {address: s.name for s in by_answer_time for address in s.addresses}

    def silent_for(self, server_id: int) -> Optional[float]:
        """Сколько секунд нода не отвечает; None — с запуска панели ответа не было."""
        snapshot = self._snapshots.get(server_id)
        return None if snapshot is None else self._clock() - snapshot.updated_at

    def live_addresses(self, except_ids: Iterable[int], max_age: float = STALE_AFTER_SEC) -> frozenset[str]:
        """IP нод на связи, кроме перечисленных."""
        skipped = frozenset(except_ids)
        return frozenset(
            address for s in self._recent(max_age) if s.server_id not in skipped for address in s.addresses
        )

    def target_rules(self, max_age: float = STALE_AFTER_SEC) -> TargetRules:
        """Адреса вне учёта: заданные вручную и все IP исключённых серверов
        (ручное правило на тот же IP сильнее)."""
        server_ips = {
            address: TargetMode.HIDDEN
            for s in self._recent(max_age) if s.server_id in self._excluded for address in s.addresses
        }
        return TargetRules(
            ips={**server_ips, **self._target_rules.ips},
            endpoints=self._target_rules.endpoints,
        )


_registry: Optional[LossRegistry] = None


def get_loss_registry() -> LossRegistry:
    global _registry
    if _registry is None:
        _registry = LossRegistry()
    return _registry
