"""Автоотключение адресов назначения на релеях: когда выводить и когда возвращать.

Релей меряет потери до своих бэкендов и считает их падения (loss_registry).
Адрес, до которого релей не доходит, HAProxy держит UP и продолжает слать на
него клиентов. Здесь решается, какие пары «релей → адрес» вывести из
балансировки; исполняет нода (backend_quarantine_runner → её stats socket).

Пара, а не адрес: фильтрация на пути зависит от релея, с другого релея тот же
адрес работает.

- Отключить — одно из трёх: сервер не отвечает клиентам дольше удержания,
  потери не ниже порога дольше удержания, падений за полчаса не меньше порога.
  «Не отвечает» — молчит на проверку релея «как клиент» (`answers`) либо по
  счётчикам трафика HAProxy клиенты ответов не получают (`stalled`). Порог потерь — от половины подключений: сервер, до которого
  теряется их часть, бывает рабочим, и по одному проценту потерь его от
  заблокированного не отличить.
- Решение ещё не отключение: пара `pending`, пока нода не ответила, `disabled`
  — когда применила, `blocked` — когда отказала (последний сервер правила,
  предел доли) или до неё не достучаться. Срок, счёт отключений и сообщение —
  с подтверждения ноды.
- Мёртвый наверняка — сервер молчит на проверку «как клиент»: тут либо
  отвечает, либо нет, а потери и падения бывают и у рабочего. Адрес такой
  пары нода выводит без предохранителей — сверх предела доли и даже
  последним в правиле (`is_dead`). Пара, решённая по другой причине,
  получает эту, когда проверка молчит всё удержание.
- Вернуть — минимальный срок вышел, потери ниже половины порога и сервер не
  молчит всё затишье. Проверка «как клиент» идёт и к отключённому серверу,
  поэтому с ней он возвращается по факту ответа, а не «на пробу».
  Срок растёт с каждым отключением пары за сутки: мигающий адрес не должен
  ходить туда-обратно каждые десять минут.
- Беда релея — он теряет больше половины своих адресов разом: дело в его
  сети, отключать нечего. Проверяется до удержания, а после выхода таймеры
  идут с нуля — иначе оставшиеся плохие адреса отключились бы залпом.
  Падения паузу начинают, но держат, только пока адрес ещё теряет: в окне
  ноды они лежат полчаса и после того, как связь вернулась.
  Пауза начинается сразу, сообщение о ней — только о беде, которая держится.
- Запасной адрес (`exit`) — другой свой адрес релея, с которого молчащий сервер
  отвечает. Мёртвая наверняка пара переводится на него, а не просто отключается:
  тот же эпизод, те же сроки и возврат на основной по ответу сервера. Перевод
  решается и на паузе релея — с основного у него может быть заблокировано всё.
  Что говорит о запасных сам замер (годен, умер, ожил) — backend_quarantine_reserve.

Модуль чистый: без базы и сети, время приходит снаружи.
"""

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Optional

from app.services.backend_quarantine_reserve import CONFIRM_CHECKS, exit_failed, fit_ways, watch_dead_exits
from app.services.loss_alerts import MIN_SAMPLES, RECOVERY_RATIO
from app.services.loss_registry import (
    STALE_AFTER_SEC,
    TOTAL_LOSS_PCT,
    LossReading,
    RelaySnapshot,
    TargetMode,
    TargetRules,
)

TERMS_SEC = (600, 1800, 7200, 21600)
STRIKE_WINDOW_SEC = 86400
MANUAL_HOLD_SEC = 3600
NO_DATA_CLOSE_SEC = 3600
# Один ответ «адреса нет» бывает и сразу после reload — запись закрывает второй подряд
MISSING_ANSWERS_TO_CLOSE = 2
# Столько нода помнит падения сервера (DOWNS_WINDOW_SEC счётчика падений на ноде)
DOWNS_WINDOW_SEC = 1800
RELAY_TROUBLE_MIN_PAIRS = 3
RELAY_TROUBLE_ENTER_SHARE = 0.5
RELAY_TROUBLE_EXIT_SHARE = 0.25
# Отключать релей перестаёт сразу, а пишется об этом, только когда беда держится столько
RELAY_PAUSE_REPORT_SEC = 600
# О релее, который то теряет адреса, то нет, пишется не чаще раза в это время
RELAY_PAUSE_REPEAT_SEC = 21600

PairKey = tuple[int, str]


class Mode(str, Enum):
    OFF = "off"
    OBSERVE = "observe"
    ENFORCE = "enforce"


class PairState(str, Enum):
    PENDING = "pending"
    DISABLED = "disabled"
    BLOCKED = "blocked"
    WOULD_DISABLE = "would_disable"
    # Сейчас не отключена: запись хранит счёт отключений и паузу после ручного возврата
    IDLE = "idle"


class ReasonKind(str, Enum):
    LOSS = "loss"
    DOWNS = "downs"
    STALLED = "stalled"
    NO_REPLY = "no_reply"


class EventKind(str, Enum):
    DISABLED = "disabled"
    # Вместо отключения — на запасной адрес; в эпизоде и смена запасного, и перевод отключённого
    SWITCHED = "switched"
    # Запасной умер, другого годного нет — сервер просто отключён
    EXIT_LOST = "exit_lost"
    RESTORED = "restored"
    CHRONIC = "chronic"
    RELAY_PAUSED = "relay_paused"
    # Состояние адреса целиком, а не пары: отключён почти на всех своих релеях и вернулся (backend_quarantine_dead)
    DEAD = "dead"
    ALIVE = "alive"


class RestoreCause(str, Enum):
    CALM = "calm"
    EXEMPT = "exempt"
    MANUAL = "manual"
    GUARD = "guard"
    MODE = "mode"
    # Отключена за молчание на проверку «как клиент», а самой проверки больше нет
    BLIND = "blind"


class NodeFailure(str, Enum):
    UNSUPPORTED = "unsupported"
    DENIED = "denied"
    OFFLINE = "offline"
    ERROR = "error"


NOT_FOUND = "not_found"
SILENT_REASONS = (ReasonKind.STALLED, ReasonKind.NO_REPLY)
WANTED_STATES = (PairState.PENDING, PairState.DISABLED, PairState.BLOCKED)


@dataclass(frozen=True)
class QuarantinePolicy:
    loss_threshold: float = 50.0
    sustained_sec: float = 180
    downs_threshold: int = 3
    calm_sec: float = 600
    chronic_strikes: int = 4
    max_share_pct: int = 50
    drop_sessions: bool = True
    # Вместо отключения переводить сервер на другой адрес того же релея
    reserve_exit: bool = False


@dataclass(frozen=True)
class Exemptions:
    """Что автоматика не трогает: релеи целиком, адреса целиком и отдельные ip:порт."""
    server_ids: frozenset[int] = frozenset()
    ips: frozenset[str] = frozenset()
    endpoints: frozenset[tuple[str, int]] = frozenset()

    def covers(self, relay_id: int, reading: LossReading) -> bool:
        return (
            relay_id in self.server_ids
            or reading.ip in self.ips
            or (reading.ip, reading.port) in self.endpoints
        )


@dataclass
class Pair:
    relay_id: int
    relay_name: str
    target: str
    state: PairState
    reason_kind: ReasonKind
    loss_pct: float
    downs: int
    decided_at: float
    last_data_at: float
    # Подтверждение ноды; держится до конца эпизода, даже если нода на время сняла отключение
    disabled_at: Optional[float] = None
    until: Optional[float] = None
    calm_since: Optional[float] = None
    strikes: list[float] = field(default_factory=list)
    hold_until: Optional[float] = None
    # Почему не отключено: {"error": код}; отключено не во всех правилах: {"partial": код}
    node: dict = field(default_factory=dict)
    missing: int = 0
    sessions: int = 0
    chronic_notified: bool = False
    # Нода уже снимала отключение в этом эпизоде (сосед упал) — второй раз об этом не пишется
    guard_reported: bool = False
    # Запасной адрес, на который пара переведена или переводится
    exit: Optional[str] = None
    # Нода подтвердила запасную строку хотя бы в одном правиле
    exit_active: bool = False
    # О каком адресе уже ушло сообщение «переведён»
    exit_reported: Optional[str] = None
    # Запасной, негодный для пары → с какого момента он снова отвечает (None — не отвечает)
    exit_dead: dict[str, Optional[float]] = field(default_factory=dict)
    # Почему нода не поставила запасную строку
    exit_refused: Optional[str] = None
    # Подтверждённую запасную строку нода сняла сама (адрес убрали с релея): что дальше, решит
    # вердикт основного адреса в следующем замере — списка запасных в нём уже нет
    exit_withdrawn: bool = False

    @property
    def on_reserve(self) -> bool:
        return self.state is PairState.DISABLED and self.exit is not None and self.exit_active

    def to_dict(self) -> dict:
        return {**asdict(self), "state": self.state.value, "reason_kind": self.reason_kind.value}

    @classmethod
    def from_dict(cls, data: dict) -> "Pair":
        return cls(**{**data, "state": PairState(data["state"]), "reason_kind": ReasonKind(data["reason_kind"])})


@dataclass(frozen=True)
class Event:
    kind: EventKind
    relay_id: int
    relay_name: str
    target: str = ""
    reason_kind: Optional[ReasonKind] = None
    loss_pct: float = 0.0
    downs: int = 0
    # Сколько ещё пара пробудет отключённой самое малое
    term_sec: float = 0
    sessions: int = 0
    strikes: int = 0
    cause: Optional[RestoreCause] = None
    observe: bool = False
    # Релеи, на которых адрес отключается постоянно (только CHRONIC)
    relays: tuple[str, ...] = ()
    # Дальше — только DEAD и ALIVE. На скольких релеях из держащих адрес он отключён
    failing: int = 0
    total: int = 0
    reasons: tuple[ReasonKind, ...] = ()
    # Владелец на момент события: упавшую ноду реестр замеров к отправке сводки уже забыл
    owner: Optional[str] = None
    # Больше нуля — после события у ноды-владельца не работают (снова работают) все столько адресов
    node_total: int = 0
    # Запасной адрес пары: куда переведена (SWITCHED), с какого возвращена (RESTORED)
    exit: Optional[str] = None
    # Запасной, о котором сообщалось раньше: SWITCHED со сменой запасного, EXIT_LOST
    prev_exit: Optional[str] = None


@dataclass
class RelayPause:
    name: str
    since: float
    last_seen: float
    calm_since: Optional[float] = None
    reported: bool = False


def _trigger_loss(mode: TargetMode, policy: QuarantinePolicy) -> float:
    return TOTAL_LOSS_PCT if mode is TargetMode.TOTAL_ONLY else policy.loss_threshold


def _recovery_bound(mode: TargetMode, policy: QuarantinePolicy) -> float:
    # На адресе «только полные потери» частичные потери — норма: возврат уже ниже самого порога
    return TOTAL_LOSS_PCT if mode is TargetMode.TOTAL_ONLY else policy.loss_threshold * RECOVERY_RATIO


def _counts_downs(mode: TargetMode) -> bool:
    return mode is not TargetMode.TOTAL_ONLY


def _silent(reading: LossReading) -> bool:
    """Сервер не отвечает клиентам: молчит на проверку релея «как клиент» либо по
    счётчикам трафика клиенты ответов не получают. Счётчики решают и при пройденной
    проверке: фильтр бывает настроен на настоящий трафик, а её пропускает. Обратный
    спор (проверка молчит, а клиентам отвечают) нода снимает сама — вердикта не шлёт."""
    return reading.answers is False or bool(reading.stalled)


def _fell_often(reading: LossReading, mode: TargetMode, policy: QuarantinePolicy) -> bool:
    return _counts_downs(mode) and (reading.downs or 0) >= policy.downs_threshold


def _is_bad(reading: LossReading, mode: TargetMode, policy: QuarantinePolicy, trust_downs: bool = True) -> bool:
    """Плохая сейчас: хотя бы один повод отключать налицо (удержание ещё не прошло).
    Падения, которым веры нет, — повод, только пока и потери не ушли."""
    if _silent(reading) or reading.loss_pct >= _trigger_loss(mode, policy):
        return True
    return _fell_often(reading, mode, policy) and (trust_downs or reading.loss_pct >= _recovery_bound(mode, policy))


def fit_exits(reading: LossReading, pair: Optional[Pair], mode: TargetMode, policy: QuarantinePolicy) -> list[str]:
    """Годные запасные адреса, лучший первым. Порог потерь — порог возврата пары;
    признанный для пары мёртвым не годен, пока не ответит всё затишье."""
    return fit_ways(reading, pair.exit_dead if pair is not None else {}, _recovery_bound(mode, policy))


@dataclass
class _Observed:
    key: PairKey
    reading: LossReading
    mode: TargetMode


@dataclass
class QuarantineTracker:
    pairs: dict[PairKey, Pair] = field(default_factory=dict)
    # Пара → с какого момента потери дают повод отключать
    _above: dict[PairKey, float] = field(default_factory=dict)
    # Пара → с какого момента сервер не отвечает клиентам (по проверке или по счётчикам);
    # у уже решённой пары — с какого момента молчит проверка «как клиент» (_note_dead)
    _stalled: dict[PairKey, float] = field(default_factory=dict)
    # Пара → с какого момента молчит проверка «как клиент». Свой счёт перевода на запасной:
    # беда релея его не сбрасывает, иначе на паузе перевод не набрал бы удержания никогда
    _silent_since: dict[PairKey, float] = field(default_factory=dict)
    _pauses: dict[int, RelayPause] = field(default_factory=dict)
    # Релей → когда о его беде писали в последний раз
    _pause_reported_at: dict[int, float] = field(default_factory=dict)
    # Релей → до какого момента его падения не повод отключать: пока у релея не было
    # сети, HAProxy ронял все серверы, и эти падения лежат в окне ноды ещё полчаса
    _downs_ignored_until: dict[int, float] = field(default_factory=dict)
    # Адрес → релеи, чей замер учтён в последнем evaluate(): только они могли бы его отключить,
    # и только по ним считается, на какой доле релеев адрес не работает
    voters: dict[str, set[int]] = field(default_factory=dict)

    def evaluate(self, snapshots: list[RelaySnapshot], rules: TargetRules, exempt: Exemptions,
                 policy: QuarantinePolicy, mode: Mode, now: float) -> list[Event]:
        events: list[Event] = []
        seen: set[PairKey] = set()
        voters: dict[str, set[int]] = {}
        # Без правил и исключений каждый адрес учитывается как обычный — на парке в
        # тысячи релеев это десятки тысяч сэкономленных проверок за цикл
        plain = not (rules.ips or rules.endpoints or exempt.server_ids or exempt.ips or exempt.endpoints)
        for snapshot in snapshots:
            touched = []
            considered: list[str] = []
            for reading in snapshot.readings:
                key = (snapshot.server_id, reading.key)
                target_mode = TargetMode.TRACKED if plain else rules.mode(reading)
                if not plain and (target_mode is TargetMode.HIDDEN or exempt.covers(snapshot.server_id, reading)):
                    self._forget_timers(key)
                    events += self._release(key, RestoreCause.EXEMPT)
                    continue
                # downs=None — адреса нет в HAProxy релея (цель DNAT) или нода старая: отключать нечем
                if reading.downs is None or reading.samples < MIN_SAMPLES:
                    continue
                considered.append(key[1])
                # Здоровому адресу без записи считать нечего — таких почти все; его
                # таймеры, если шли, уберёт _close_silent
                if key in self.pairs or _is_bad(reading, target_mode, policy):
                    touched.append(_Observed(key, reading, target_mode))
            paused = self._relay_paused(snapshot, touched, len(considered), policy, now, events)
            if not paused:
                # Релей на паузе новых отключений не решает — и о том, умер ли адрес, не судит
                for target in considered:
                    voters.setdefault(target, set()).add(snapshot.server_id)
            for item in touched:
                seen.add(item.key)
                events += self._step(item, snapshot.name, policy, mode, paused, now)
        self._close_silent(seen, now)
        self._forget_old(now)
        self.voters = voters
        return events + self._chronic(policy, mode)

    def desired(self) -> dict[int, list[str]]:
        """Релей → адреса, которые он должен держать отключёнными; худшие первыми —
        нода раздаёт слоты доли в этом порядке. Сервер без ответов бесполезен
        целиком, при любых потерях до него; мёртвые наверняка идут раньше всех —
        они выводятся и сверх доли, а слоты при этом занимают."""
        wanted: dict[int, list[Pair]] = {}
        for pair in self.pairs.values():
            if pair.state in WANTED_STATES:
                wanted.setdefault(pair.relay_id, []).append(pair)
        return {
            relay_id: [pair.target for pair in sorted(pairs, key=lambda p: (
                p.reason_kind is not ReasonKind.NO_REPLY, p.reason_kind not in SILENT_REASONS, -p.loss_pct, p.target,
            ))]
            for relay_id, pairs in wanted.items()
        }

    def is_dead(self, relay_id: int, target: str) -> bool:
        """Сервер не отвечает релею на проверку «как клиент» — не работает наверняка.
        Такой адрес нода выводит без предохранителей: сверх предела доли и даже
        последним в правиле — правило без серверов отказывает клиенту сразу, а с
        мёртвым сервером клиент ждал бы до таймаута. Потери, падения и счётчики
        трафика такой уверенности не дают — сервер с ними бывает рабочим."""
        pair = self.pairs.get((relay_id, target))
        return pair is not None and pair.state in WANTED_STATES and pair.reason_kind is ReasonKind.NO_REPLY

    def exit_for(self, relay_id: int, target: str) -> Optional[str]:
        """Запасной адрес, через который нода должна вести мёртвый сервер вместо отключения."""
        pair = self.pairs.get((relay_id, target))
        return pair.exit if pair is not None and pair.state in WANTED_STATES else None

    def reserve_pairs(self) -> frozenset[PairKey]:
        """Пары, которые сейчас работают через запасной адрес: потерей они не считаются."""
        # Снимок списком: алерт читает, пока расчёт цикла идёт в другом потоке
        return frozenset(key for key, pair in list(self.pairs.items()) if pair.on_reserve)

    def apply_node_results(self, relay_id: int, results: list[dict] | NodeFailure,
                           policy: QuarantinePolicy, now: float) -> list[Event]:
        wanted = [pair for pair in self.pairs.values() if pair.relay_id == relay_id and pair.state in WANTED_STATES]
        if isinstance(results, NodeFailure):
            # Уже отключённые остаются: нода держит их до срока и сама вернёт, если панель до неё не дойдёт
            for pair in wanted:
                if pair.state is not PairState.DISABLED:
                    pair.state, pair.node = PairState.BLOCKED, {"error": results.value}
            return []
        answers = {f"{item.get('ip')}:{item.get('port')}": item for item in results}
        events: list[Event] = []
        for pair in wanted:
            answer = answers.get(pair.target)
            if answer is not None:
                events += self._apply_answer(pair, answer, now)
        return events + self._chronic(policy, Mode.ENFORCE)

    def release(self, relay_id: int, target: str, now: float) -> list[Event]:
        """Ручной возврат: пара какое-то время не отключается заново, иначе
        следующий же цикл вернул бы её обратно."""
        key = (relay_id, target)
        pair = self.pairs.get(key)
        if pair is None or pair.state is PairState.IDLE:
            return []
        events = self._release(key, RestoreCause.MANUAL)
        pair.hold_until = now + MANUAL_HOLD_SEC
        self._forget_timers(key)
        return events

    def clear(self, now: float, cause: RestoreCause) -> list[Event]:
        """Режим сменили: всё отключённое возвращается, счёт отключений остаётся."""
        events: list[Event] = []
        for key in list(self.pairs):
            events += [event for event in self._release(key, cause) if not event.observe]
        self._above.clear()
        self._stalled.clear()
        self._silent_since.clear()
        self._pauses.clear()
        self._pause_reported_at.clear()
        self._downs_ignored_until.clear()
        self._forget_old(now)
        return events

    def paused_relays(self) -> dict[int, RelayPause]:
        return dict(self._pauses)

    def chronic_targets(self, now: float, policy: QuarantinePolicy) -> dict[str, int]:
        """Адрес → наибольшее число отключений одной его пары за сутки."""
        edge = now - STRIKE_WINDOW_SEC
        chronic: dict[str, int] = {}
        # Снимок списком: страницу читают, пока расчёт цикла идёт в другом потоке
        for pair in list(self.pairs.values()):
            recent = sum(1 for moment in pair.strikes if moment > edge)
            if recent >= policy.chronic_strikes:
                chronic[pair.target] = max(chronic.get(pair.target, 0), recent)
        return chronic

    def _relay_paused(self, snapshot: RelaySnapshot, touched: list[_Observed], considered: int,
                      policy: QuarantinePolicy, now: float, events: list[Event]) -> bool:
        """considered — все учитываемые пары релея; плохие бывают только среди touched."""
        pause = self._pauses.get(snapshot.server_id)
        trust_downs = pause is None and self._downs_trusted(snapshot.server_id, now)
        bad = sum(1 for item in touched if self._counts_as_bad(item, policy, trust_downs))
        if pause is None:
            if bad < RELAY_TROUBLE_MIN_PAIRS or bad <= considered * RELAY_TROUBLE_ENTER_SHARE:
                return False
            self._pauses[snapshot.server_id] = RelayPause(snapshot.name, now, now)
        else:
            pause.last_seen = now
            if bad > considered * RELAY_TROUBLE_EXIT_SHARE:
                pause.calm_since = None
                if self._pause_worth_reporting(snapshot.server_id, pause, now):
                    pause.reported = True
                    self._pause_reported_at[snapshot.server_id] = now
                    events.append(Event(EventKind.RELAY_PAUSED, snapshot.server_id, snapshot.name))
            else:
                pause.calm_since = pause.calm_since if pause.calm_since is not None else now
                if now - pause.calm_since >= policy.sustained_sec:
                    del self._pauses[snapshot.server_id]
                    self._downs_ignored_until[snapshot.server_id] = now + DOWNS_WINDOW_SEC
                    return False
        for item in touched:
            self._forget_timers(item.key)
        return True

    def _pause_worth_reporting(self, relay_id: int, pause: RelayPause, now: float) -> bool:
        if pause.reported or now - pause.since < RELAY_PAUSE_REPORT_SEC:
            return False
        reported_at = self._pause_reported_at.get(relay_id)
        return reported_at is None or now - reported_at >= RELAY_PAUSE_REPEAT_SEC

    def _forget_timers(self, key: PairKey) -> None:
        self._above.pop(key, None)
        self._stalled.pop(key, None)

    def _downs_trusted(self, relay_id: int, now: float) -> bool:
        return now >= self._downs_ignored_until.get(relay_id, 0.0)

    def _counts_as_bad(self, item: _Observed, policy: QuarantinePolicy, trust_downs: bool) -> bool:
        pair = self.pairs.get(item.key)
        # Сервер на запасном работает, а молчащий с годным запасным туда уйдёт: релей до него
        # доходит, и с заблокированного основного адреса переводить и нужно на паузе
        if pair is not None and pair.on_reserve:
            return False
        if _is_bad(item.reading, item.mode, policy, trust_downs):
            reserved = policy.reserve_exit and item.reading.answers is False
            return not (reserved and fit_exits(item.reading, pair, item.mode, policy))
        if pair is None or pair.state is not PairState.DISABLED:
            return False
        # Отключённый за молчание трафика не получает, и вердикта о нём больше нет:
        # без счёта его за плохого релей с молчащими адресами отключал бы их по очереди
        return pair.reason_kind is ReasonKind.STALLED or item.reading.loss_pct >= _recovery_bound(item.mode, policy)

    def _step(self, item: _Observed, relay_name: str, policy: QuarantinePolicy, mode: Mode,
              paused: bool, now: float) -> list[Event]:
        pair = self.pairs.get(item.key)
        if item.reading.answers is False:
            self._silent_since.setdefault(item.key, now)
        else:
            self._silent_since.pop(item.key, None)
        if pair is not None:
            if now - pair.last_data_at > STALE_AFTER_SEC:
                # Что было, пока данных не было, неизвестно: затишье считается заново
                pair.calm_since = None
                pair.exit_dead = dict.fromkeys(pair.exit_dead)
            pair.last_data_at = now
            pair.relay_name = relay_name
            if paused and pair.state in (PairState.PENDING, PairState.BLOCKED) and pair.exit is None:
                # Ещё не отключённое при беде релея не отключается: решение примется заново после неё.
                # Переводимое на запасной остаётся — перевод на паузе и нужен
                self._idle(pair)
        if pair is None or pair.state is PairState.IDLE:
            return self._step_idle(item, pair, relay_name, policy, mode, paused, now)
        return self._step_active(item, pair, policy, now)

    def _step_idle(self, item: _Observed, pair: Optional[Pair], relay_name: str, policy: QuarantinePolicy,
                   mode: Mode, paused: bool, now: float) -> list[Event]:
        if pair is not None and pair.hold_until is not None and now < pair.hold_until:
            self._forget_timers(item.key)
            self._silent_since.pop(item.key, None)
            return []
        if paused:
            # На паузе решается только перевод: обычное отключение отложено до её конца
            self._forget_timers(item.key)
            exits = self._switch_exits(item, pair, policy, now)
            if not exits:
                return []
            reason = ReasonKind.NO_REPLY
        else:
            reason = self._reason(item, policy, now)
            if reason is None:
                return []
            self._forget_timers(item.key)
            exits = self._switch_exits(item, pair, policy, now) if reason is ReasonKind.NO_REPLY else []
        if pair is None:
            pair = Pair(
                relay_id=item.key[0], relay_name=relay_name, target=item.key[1], state=PairState.PENDING,
                reason_kind=reason, loss_pct=item.reading.loss_pct, downs=item.reading.downs or 0,
                decided_at=now, last_data_at=now,
            )
            self.pairs[item.key] = pair
        else:
            pair.state, pair.reason_kind = PairState.PENDING, reason
            pair.loss_pct, pair.downs, pair.decided_at = item.reading.loss_pct, item.reading.downs or 0, now
            pair.calm_since, pair.node, pair.missing = None, {}, 0
        pair.exit = exits[0] if exits else None
        if mode is not Mode.OBSERVE:
            return []
        pair.state, pair.disabled_at = PairState.WOULD_DISABLE, now
        self._strike(pair, now)
        pair.exit_reported = pair.exit
        kind = EventKind.DISABLED if pair.exit is None else EventKind.SWITCHED
        return [self._event(kind, pair, observe=True, exit_ip=pair.exit)]

    def _switch_exits(self, item: _Observed, pair: Optional[Pair], policy: QuarantinePolicy,
                      now: float) -> list[str]:
        """Куда перевести мёртвый сервер: он молчит с выходных адресов правила всё удержание и
        не меньше CONFIRM_CHECKS проверок подряд. Обычное отключение этих условий не ждёт."""
        reading = item.reading
        if not policy.reserve_exit or reading.answers is not False or reading.silent_checks < CONFIRM_CHECKS:
            return []
        since = self._silent_since.get(item.key)
        if since is None or now - since < policy.sustained_sec:
            return []
        return fit_exits(reading, pair, item.mode, policy)

    def _reason(self, item: _Observed, policy: QuarantinePolicy, now: float) -> Optional[ReasonKind]:
        reading = item.reading
        lossy = reading.loss_pct >= _trigger_loss(item.mode, policy)
        # Оба таймера идут каждый цикл, какой бы повод ни сработал первым
        silent_long = self._held(self._stalled, item.key, _silent(reading), policy, now)
        loss_long = self._held(self._above, item.key, lossy, policy, now)
        if silent_long:
            return ReasonKind.NO_REPLY if reading.answers is False else ReasonKind.STALLED
        if loss_long:
            return ReasonKind.LOSS
        if self._downs_trusted(item.key[0], now) and _fell_often(reading, item.mode, policy):
            return ReasonKind.DOWNS
        return None

    @staticmethod
    def _held(since: dict[PairKey, float], key: PairKey, holds: bool, policy: QuarantinePolicy, now: float) -> bool:
        """Повод держится дольше удержания; перерыв начинает счёт заново."""
        if not holds:
            since.pop(key, None)
            return False
        return now - since.setdefault(key, now) >= policy.sustained_sec

    def _note_dead(self, item: _Observed, pair: Pair, policy: QuarantinePolicy, now: float) -> None:
        """Пара решена по потерям, падениям или счётчикам, а сервер с тех пор молчит на
        проверку «как клиент» всё удержание: причина становится этой, определённой. С
        ней нода выводит адрес без предохранителей, а возврат идёт по ответу сервера.
        При беде релея таймер каждый цикл сбрасывается — молчание проверки ко всем
        адресам сразу о сервере ничего не говорит."""
        if pair.reason_kind is ReasonKind.NO_REPLY:
            return
        if self._held(self._stalled, item.key, item.reading.answers is False, policy, now):
            pair.reason_kind = ReasonKind.NO_REPLY
            self._stalled.pop(item.key, None)

    def _step_active(self, item: _Observed, pair: Pair, policy: QuarantinePolicy, now: float) -> list[Event]:
        self._note_dead(item, pair, policy, now)
        reading = item.reading
        gone = pair.exit is not None and (pair.exit_withdrawn or exit_failed(reading, pair.exit))
        if gone and reading.answers is True:
            # Запасной умер, ушёл из замера (адрес убрали с релея, он стал выходным адресом
            # правила) или его строку сняла нода, а с выходных адресов сервер отвечает: держать
            # отвечающий сервер отключённым до затишья нельзя
            return self._restore(pair, RestoreCause.CALM, now)
        watch_dead_exits(pair.exit_dead, reading, policy.calm_sec, now)
        events = self._follow_exit(item, pair, policy, now)
        # Молчащий сервер затишья не начинает: по счётчикам — пока он в работе (нода
        # отказала, режим наблюдения), по проверке «как клиент» — и отключённый
        quiet = reading.loss_pct < _recovery_bound(item.mode, policy) and not _silent(reading)
        if pair.state is PairState.WOULD_DISABLE and _counts_downs(item.mode):
            # В наблюдении сервер не в обслуживании — его падения видны и держат пару в списке
            quiet = quiet and (reading.downs or 0) < policy.downs_threshold
        if not quiet:
            pair.calm_since = None
            return events
        if pair.calm_since is None:
            pair.calm_since = now
        if now - pair.calm_since < policy.calm_sec:
            return events
        if pair.state is PairState.DISABLED and pair.until is not None and now < pair.until:
            return events
        # Отключённая за молчание на проверку возвращается по её ответу. Пропала сама
        # проверка (её выключили) — возврат по сроку, и сообщение говорит об этом
        verified = pair.reason_kind is not ReasonKind.NO_REPLY or reading.answers is True
        return events + self._restore(pair, RestoreCause.CALM if verified else RestoreCause.BLIND, now)

    def _restore(self, pair: Pair, cause: RestoreCause, now: float) -> list[Event]:
        events = self._release((pair.relay_id, pair.target), cause)
        # Нода обнуляет падения адреса при возврате, но замер, снятый до него, реестр
        # считает свежим ещё STALE_AFTER_SEC: по нему пара отключилась бы заново
        pair.hold_until = now + STALE_AFTER_SEC
        return events

    def _follow_exit(self, item: _Observed, pair: Pair, policy: QuarantinePolicy, now: float) -> list[Event]:
        """Запасной умер — следующий годный (выключатель выключен — никакой) или обычное
        отключение. Пока текущий работает, на другой пара не переходит, даже на лучший:
        переключение — это обрыв соединений. Пара без запасного переводится, когда
        условия перевода выполнились позже решения, по какой бы причине она ни была решена."""
        # Строку сняла нода, а вердикта основного адреса нет: ждать его — вдруг сервер отвечает
        withdrawn = pair.exit_withdrawn and item.reading.answers is not None
        if pair.exit is not None and (withdrawn or exit_failed(item.reading, pair.exit)):
            pair.exit_dead[pair.exit] = None
            fit = fit_exits(item.reading, pair, item.mode, policy) if policy.reserve_exit else []
            pair.exit, pair.exit_active, pair.exit_withdrawn = (fit[0] if fit else None), False, False
        elif pair.exit is None:
            fit = self._switch_exits(item, pair, policy, now)
            if fit:
                # Молчание всё удержание по счёту, который пауза не сбрасывает, — мёртв наверняка.
                # На паузе _note_dead этого не увидит: его таймер она стирает каждый цикл
                pair.exit, pair.exit_active, pair.reason_kind = fit[0], False, ReasonKind.NO_REPLY
                self._stalled.pop(item.key, None)
        return self._exit_news(pair, now)

    def _exit_news(self, pair: Pair, now: float) -> list[Event]:
        """Перевод и потеря запасного внутри эпизода: счёт и срок не меняются, сообщение —
        одно на каждый переход. О переводе — когда его подтвердила нода, в наблюдении — сразу."""
        observe = pair.state is PairState.WOULD_DISABLE
        shown = pair.exit if pair.on_reserve or observe else None
        left = max(0.0, pair.until - now) if pair.until is not None else 0.0
        if shown is not None and shown != pair.exit_reported:
            event = self._event(EventKind.SWITCHED, pair, term_sec=left, observe=observe, exit_ip=shown,
                                prev_exit=pair.exit_reported, sessions=0)
            pair.exit_reported = shown
            return [event]
        if pair.exit is None and pair.exit_reported is not None:
            event = self._event(EventKind.EXIT_LOST, pair, term_sec=left, observe=observe,
                                prev_exit=pair.exit_reported, sessions=0)
            pair.exit_reported = None
            return [event]
        return []

    def _apply_answer(self, pair: Pair, answer: dict, now: float) -> list[Event]:
        applied = answer.get("applied") or []
        skipped = answer.get("skipped") or []
        if applied:
            pair.missing = 0
            pair.node = {"partial": str(skipped[0].get("reason"))} if skipped else {}
            pair.state = PairState.DISABLED
            self._confirm_exit(pair, answer)
            if pair.disabled_at is not None:
                # Тот же эпизод: нода сняла отключение (сосед упал) и поставила снова —
                # мигающий сосед не должен слать сообщение и растить счёт каждую минуту.
                # Сообщается только переход на запасной и с него
                return self._exit_news(pair, now)
            pair.disabled_at = now
            self._strike(pair, now)
            pair.until = now + TERMS_SEC[min(len(pair.strikes), len(TERMS_SEC)) - 1]
            pair.sessions = sum(int(row.get("sessions") or 0) for row in applied)
            pair.exit_reported = pair.exit if pair.on_reserve else None
            kind = EventKind.DISABLED if pair.exit_reported is None else EventKind.SWITCHED
            return [self._event(kind, pair, term_sec=pair.until - now, exit_ip=pair.exit_reported)]
        if not answer.get("found"):
            pair.missing += 1
            if pair.missing >= MISSING_ANSWERS_TO_CLOSE:
                self._idle(pair)
            elif pair.state is not PairState.DISABLED:
                pair.state, pair.node = PairState.BLOCKED, {"error": NOT_FOUND}
            return []
        pair.missing = 0
        reason = str(skipped[0].get("reason")) if skipped else NodeFailure.ERROR.value
        events = []
        if pair.state is PairState.DISABLED and not pair.guard_reported:
            # Нода сняла отключение сама: сервер остался последним живым в правиле
            events.append(self._event(EventKind.RESTORED, pair, cause=RestoreCause.GUARD))
            pair.guard_reported = True
        pair.state, pair.node = PairState.BLOCKED, {"error": reason}
        return events

    @staticmethod
    def _confirm_exit(pair: Pair, answer: dict) -> None:
        """Нода поставила запасную строку хотя бы в одном правиле — пара на запасном. Ни в
        одном — адрес для пары негоден на тех же условиях, что умерший: повтор не раньше,
        чем он ответит всё затишье; сервер тем временем просто отключён. Строка стояла и
        пропала — решает следующий замер: основной отвечает — пара сразу возвращается."""
        if pair.exit is None:
            return
        refused = answer.get("reserve_skipped") or []
        reason = str(refused[0].get("reason")) if refused else None
        if answer.get("reserve"):
            pair.exit_active, pair.exit_withdrawn, pair.exit_refused = True, False, reason
            return
        # Нода старой версии о запасной строке не знает и ничего о ней не отвечает
        pair.exit_refused = reason or NodeFailure.UNSUPPORTED.value
        if pair.exit_active or pair.exit_withdrawn:
            # Учащённая проверка кончилась вместе со строкой: замер о пропаже запасного не скажет
            pair.exit_active, pair.exit_withdrawn = False, True
            return
        pair.exit_dead[pair.exit] = None
        pair.exit, pair.exit_active = None, False

    def _release(self, key: PairKey, cause: RestoreCause) -> list[Event]:
        pair = self.pairs.get(key)
        if pair is None or pair.state is PairState.IDLE:
            return []
        reported = pair.state in (PairState.DISABLED, PairState.WOULD_DISABLE)
        event = self._event(EventKind.RESTORED, pair, cause=cause, observe=pair.state is PairState.WOULD_DISABLE,
                            exit_ip=pair.exit_reported)
        self._idle(pair)
        return [event] if reported else []

    def _idle(self, pair: Pair) -> None:
        pair.state = PairState.IDLE
        pair.disabled_at = pair.until = pair.calm_since = None
        pair.node, pair.missing, pair.guard_reported = {}, 0, False
        pair.exit = pair.exit_reported = pair.exit_refused = None
        pair.exit_active, pair.exit_withdrawn, pair.exit_dead = False, False, {}
        # Таймеры обычного решения у закрытой записи сбрасываются: замеченное до закрытия молчание
        # новому отключению удержание не сокращает. Счёт молчания для перевода (_silent_since)
        # остаётся намеренно: закрытая паузой пара переводится, как только он наберётся
        self._forget_timers((pair.relay_id, pair.target))

    def _close_silent(self, seen: set[PairKey], now: float) -> None:
        """Без данных час — запись закрывается молча: что с адресом, неизвестно, а
        держать его отключённым вслепую нельзя. Удержание без данных тоже не идёт."""
        for key, pair in self.pairs.items():
            if key not in seen and pair.state is not PairState.IDLE and now - pair.last_data_at > NO_DATA_CLOSE_SEC:
                self._idle(pair)
        self._above = {key: since for key, since in self._above.items() if key in seen}
        self._stalled = {key: since for key, since in self._stalled.items() if key in seen}
        self._silent_since = {key: since for key, since in self._silent_since.items() if key in seen}
        self._pauses = {
            relay_id: pause for relay_id, pause in self._pauses.items()
            if now - pause.last_seen <= NO_DATA_CLOSE_SEC
        }
        self._downs_ignored_until = {
            relay_id: until for relay_id, until in self._downs_ignored_until.items() if until > now
        }
        self._pause_reported_at = {
            relay_id: moment for relay_id, moment in self._pause_reported_at.items()
            if now - moment < RELAY_PAUSE_REPEAT_SEC
        }

    def _forget_old(self, now: float) -> None:
        edge = now - STRIKE_WINDOW_SEC
        for key, pair in list(self.pairs.items()):
            pair.strikes = [moment for moment in pair.strikes if moment > edge]
            held = pair.hold_until is not None and now < pair.hold_until
            if pair.state is PairState.IDLE and not pair.strikes and not held:
                del self.pairs[key]

    def _chronic(self, policy: QuarantinePolicy, mode: Mode) -> list[Event]:
        """Адрес, пара которого отключается снова и снова, — одно сообщение на адрес."""
        by_target: dict[str, list[Pair]] = {}
        for pair in self.pairs.values():
            if len(pair.strikes) >= policy.chronic_strikes:
                by_target.setdefault(pair.target, []).append(pair)
            else:
                pair.chronic_notified = False
        events = []
        for target, pairs in sorted(by_target.items()):
            known = any(pair.chronic_notified for pair in pairs)
            for pair in pairs:
                pair.chronic_notified = True
            if known:
                continue
            worst = max(pairs, key=lambda p: len(p.strikes))
            events.append(Event(
                EventKind.CHRONIC, worst.relay_id, worst.relay_name, target,
                strikes=len(worst.strikes), observe=mode is Mode.OBSERVE,
                relays=tuple(sorted(pair.relay_name for pair in pairs)),
            ))
        return events

    @staticmethod
    def _strike(pair: Pair, now: float) -> None:
        pair.strikes = [moment for moment in pair.strikes if moment > now - STRIKE_WINDOW_SEC] + [now]

    @staticmethod
    def _event(kind: EventKind, pair: Pair, term_sec: float = 0, cause: Optional[RestoreCause] = None,
               observe: bool = False, exit_ip: Optional[str] = None, prev_exit: Optional[str] = None,
               sessions: Optional[int] = None) -> Event:
        return Event(
            kind, pair.relay_id, pair.relay_name, pair.target, pair.reason_kind, pair.loss_pct, pair.downs,
            term_sec=term_sec, sessions=pair.sessions if sessions is None else sessions, strikes=len(pair.strikes),
            cause=cause, observe=observe, exit=exit_ip, prev_exit=prev_exit,
        )
