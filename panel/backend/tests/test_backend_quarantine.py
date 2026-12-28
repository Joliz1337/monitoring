"""Tests for the decision to take a backend address out of balancing on a relay.

Runnable with plain stdlib:  python -m unittest discover -s panel/backend/tests

Автоотключение меняет трафик клиентов без участия человека. Ложное отключение
снимает здоровый сервер, пропущенное оставляет клиентов на больном, а мигание
«отключил — вернул» засыпает и релеи командами, и Telegram сообщениями.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.backend_quarantine import (  # noqa: E402
    DOWNS_WINDOW_SEC,
    RELAY_PAUSE_REPEAT_SEC,
    RELAY_PAUSE_REPORT_SEC,
    Event,
    EventKind,
    Exemptions,
    Mode,
    NodeFailure,
    Pair,
    PairState,
    QuarantinePolicy,
    QuarantineTracker,
    ReasonKind,
    RestoreCause,
)
from app.services.loss_alerts import MIN_SAMPLES  # noqa: E402
from app.services.loss_registry import (  # noqa: E402
    STALE_AFTER_SEC,
    ExcludedTarget,
    LossReading,
    LossRegistry,
    RelaySnapshot,
    ReserveWay,
    TargetRules,
    parse_readings,
)

POLICY = QuarantinePolicy()
RELAY = 1
IP = "10.0.0.5"
TARGET = f"{IP}:443"
NO_RULES = TargetRules()
NO_EXEMPT = Exemptions()
CYCLE_SEC = 60.0
EXIT = "10.0.0.113"
RESERVE_POLICY = QuarantinePolicy(reserve_exit=True)


def reading(loss: float = 0.0, downs: int | None = 0, ip: str = IP, port: int = 443, samples: int = 60,
            stalled: bool | None = None, answers: bool | None = None, silent_checks: int = 0,
            reserve: tuple[ReserveWay, ...] | None = None) -> LossReading:
    return LossReading(ip, port, loss, 40.0, samples, downs, stalled, answers, silent_checks, reserve)


def way(ip: str = EXIT, answers: bool | None = True, checks: int = 3, loss: float = 0.0, rtt: float | None = 40.0,
        samples: int = 10, active: bool = False, stalled: bool | None = None) -> ReserveWay:
    return ReserveWay(ip, answers, checks, loss, rtt, samples, active, stalled)


def silent(*ways: ReserveWay, checks: int = 3, ip: str = IP) -> LossReading:
    """Сервер молчит с выходных адресов правила; без запасных — замер вовсе без их списка."""
    return reading(ip=ip, answers=False, silent_checks=checks, reserve=tuple(ways) or None)


def snap(*readings: LossReading, relay_id: int = RELAY) -> RelaySnapshot:
    return RelaySnapshot(relay_id, f"relay{relay_id}", tuple(readings), frozenset(), 0.0)


def node_answer(target: str = TARGET, sessions: tuple[int, ...] = (5,), skipped: tuple[str, ...] = (),
                found: bool = True, reserve: tuple[str, ...] = (), reserve_skipped: tuple[str, ...] = ()) -> list[dict]:
    ip, _, port = target.rpartition(":")
    return [{
        "ip": ip, "port": int(port), "found": found,
        "applied": [{"backend": "backend_tcp_lb", "server": f"srv{i}", "sessions": n} for i, n in enumerate(sessions)],
        "skipped": [{"backend": "backend_tcp_lb", "reason": reason} for reason in skipped],
        "reserve": [{"backend": "backend_tcp_lb", "server": f"srv1_rsv_{exit_ip}", "exit": exit_ip}
                    for exit_ip in reserve],
        "reserve_skipped": [{"backend": "backend_tcp_lb", "reason": reason} for reason in reserve_skipped],
    }]


def kinds(events: list[Event]) -> list[EventKind]:
    return [event.kind for event in events]


class TrackerTestCase(unittest.TestCase):
    mode = Mode.ENFORCE

    def setUp(self):
        self.tracker = QuarantineTracker()
        self.now = 1_700_000_000.0

    def step(self, *snapshots: RelaySnapshot, advance: float = 0.0, rules: TargetRules = NO_RULES,
             exempt: Exemptions = NO_EXEMPT, policy: QuarantinePolicy = POLICY) -> list[Event]:
        """Те же замеры приходят всё время `advance`, раз в минуту, как при живом
        сборе: пропуск данных дольше 90 с модуль считает разрывом."""
        events: list[Event] = []
        remaining = advance
        while remaining > CYCLE_SEC:
            self.now += CYCLE_SEC
            remaining -= CYCLE_SEC
            events += self.tracker.evaluate(list(snapshots), rules, exempt, policy, self.mode, self.now)
        self.now += remaining
        return events + self.tracker.evaluate(list(snapshots), rules, exempt, policy, self.mode, self.now)

    def answer(self, results, relay_id: int = RELAY, advance: float = 0.0) -> list[Event]:
        self.now += advance
        return self.tracker.apply_node_results(relay_id, results, POLICY, self.now)

    def state(self, relay_id: int = RELAY, target: str = TARGET) -> PairState | None:
        pair = self.tracker.pairs.get((relay_id, target))
        return pair.state if pair else None

    def disable(self, relay_id: int = RELAY, ip: str = IP) -> list[Event]:
        """Падения дают решение сразу; ответ ноды его подтверждает."""
        pair = self.tracker.pairs.get((relay_id, f"{ip}:443"))
        if pair is not None and pair.hold_until is not None and self.now < pair.hold_until:
            # Только что возвращённую пару модуль какое-то время не рассматривает
            self.step(snap(reading(0.0, ip=ip), relay_id=relay_id), advance=pair.hold_until - self.now)
        self.step(snap(reading(downs=3, ip=ip), relay_id=relay_id))
        return self.answer(node_answer(f"{ip}:443"), relay_id)


class LossTriggerTests(TrackerTestCase):
    def test_big_loss_must_hold_for_the_whole_sustain_time(self):
        self.step(snap(reading(60.0)))
        self.step(snap(reading(60.0)), advance=170)
        self.assertIsNone(self.state())
        self.step(snap(reading(60.0)), advance=10)
        self.assertEqual(self.state(), PairState.PENDING)

    def test_decision_alone_is_silent(self):
        self.step(snap(reading(60.0)))
        self.assertEqual(self.step(snap(reading(60.0)), advance=180), [])

    def test_half_of_the_connections_lost_is_a_big_loss(self):
        self.step(snap(reading(50.0)))
        self.step(snap(reading(50.0)), advance=180)
        self.assertEqual(self.state(), PairState.PENDING)

    def test_threshold_set_above_half_still_rules(self):
        strict = QuarantinePolicy(loss_threshold=70.0)
        self.step(snap(reading(60.0, downs=2)), policy=strict)
        self.step(snap(reading(60.0, downs=2)), advance=600, policy=strict)
        self.assertIsNone(self.state())
        self.step(snap(reading(70.0)), advance=60, policy=strict)
        self.step(snap(reading(70.0)), advance=180, policy=strict)
        self.assertEqual(self.state(), PairState.PENDING)

    def test_moderate_loss_alone_never_decides(self):
        # Сервер теряет на пути часть подключений и при этом работает: падений
        # нет, ответы идут. Отключать такой — снимать рабочий сервер
        for _ in range(5):
            self.step(snap(reading(49.9, stalled=False)), advance=600)
        self.assertIsNone(self.state())

    def test_moderate_loss_of_a_server_that_fell_never_decides(self):
        # Сбой проверки у сервера с потерями на пути — не повод: потери сами не
        # уйдут, и его сняло бы насовсем. Мигающий сервер ловит порог падений
        for _ in range(5):
            self.step(snap(reading(49.9, downs=2)), advance=600)
        self.assertIsNone(self.state())

    def test_dip_restarts_the_sustain_time(self):
        self.step(snap(reading(60.0)))
        self.step(snap(reading(4.0)), advance=100)
        self.step(snap(reading(60.0)), advance=10)
        self.step(snap(reading(60.0)), advance=170)
        self.assertIsNone(self.state())
        self.step(snap(reading(60.0)), advance=10)
        self.assertEqual(self.state(), PairState.PENDING)

    def test_reason_remembers_the_numbers(self):
        self.step(snap(reading(60.0, downs=1)))
        self.step(snap(reading(60.0, downs=1)), advance=180)
        pair = self.tracker.pairs[(RELAY, TARGET)]
        self.assertEqual((pair.reason_kind, pair.loss_pct, pair.downs), (ReasonKind.LOSS, 60.0, 1))


class StalledTriggerTests(TrackerTestCase):
    """«Данные не идут»: клиенты шлют, сервер не отвечает — потерь при этом может не быть вовсе."""

    def decide(self) -> None:
        self.step(snap(reading(stalled=True)))
        self.step(snap(reading(stalled=True)), advance=180)

    def test_silent_server_is_disabled_without_any_loss(self):
        self.step(snap(reading(0.0, stalled=True)))
        self.step(snap(reading(0.0, stalled=True)), advance=170)
        self.assertIsNone(self.state())
        self.step(snap(reading(0.0, stalled=True)), advance=10)
        self.assertEqual(self.state(), PairState.PENDING)
        self.assertEqual(self.tracker.pairs[(RELAY, TARGET)].reason_kind, ReasonKind.STALLED)

    def test_break_restarts_the_sustain_time(self):
        for verdict in (False, None):
            with self.subTest(verdict=verdict):
                self.setUp()
                self.step(snap(reading(stalled=True)))
                self.step(snap(reading(stalled=verdict)), advance=100)
                self.step(snap(reading(stalled=True)), advance=10)
                self.step(snap(reading(stalled=True)), advance=170)
                self.assertIsNone(self.state())
                self.step(snap(reading(stalled=True)), advance=10)
                self.assertEqual(self.state(), PairState.PENDING)

    def test_unknown_verdict_is_not_a_reason(self):
        self.step(snap(reading(stalled=None)), advance=3600)
        self.assertIsNone(self.state())

    def test_silence_is_the_reason_whatever_the_loss(self):
        for loss in (15.0, 60.0):
            with self.subTest(loss=loss):
                self.setUp()
                self.step(snap(reading(loss, stalled=True)))
                self.step(snap(reading(loss, stalled=True)), advance=180)
                self.assertEqual(self.tracker.pairs[(RELAY, TARGET)].reason_kind, ReasonKind.STALLED)

    def test_server_still_silent_stays_wanted(self):
        # Нода отказала (последний сервер правила): сервер в работе и по-прежнему молчит
        self.decide()
        self.answer(node_answer(sessions=(), skipped=("last_server",)))
        self.step(snap(reading(stalled=True)), advance=3600)
        self.assertEqual(self.tracker.desired(), {RELAY: [TARGET]})
        # Затишье не начиналось: запись та же, а не вернувшаяся и решённая заново
        self.assertEqual(self.state(), PairState.BLOCKED)

    def test_next_episode_needs_its_own_sustain_time(self):
        self.decide()
        self.answer(node_answer())
        self.step(snap(reading(stalled=None)), advance=1)
        self.step(snap(reading(stalled=None)), advance=600)
        self.assertEqual(self.state(), PairState.IDLE)
        # Вернулся и снова молчит: удержание идёт с начала, а не с прошлого эпизода
        self.step(snap(reading(stalled=True)), advance=100)
        self.assertEqual(self.tracker.desired(), {})

    def test_returns_after_term_and_calm(self):
        self.decide()
        self.answer(node_answer())
        # Отключённый сервер трафика не получает: судить ноде больше не по чему
        self.step(snap(reading(stalled=None)), advance=1)
        self.assertEqual(kinds(self.step(snap(reading(stalled=None)), advance=600)), [EventKind.RESTORED])


class DownsTriggerTests(TrackerTestCase):
    def test_enough_downs_decide_at_once(self):
        self.step(snap(reading(0.0, downs=3)))
        self.assertEqual(self.state(), PairState.PENDING)
        self.assertEqual(self.tracker.pairs[(RELAY, TARGET)].reason_kind, ReasonKind.DOWNS)

    def test_two_downs_are_not_enough(self):
        self.step(snap(reading(0.0, downs=2)))
        self.assertIsNone(self.state())

    def test_address_outside_haproxy_is_never_considered(self):
        # downs=None — цель DNAT или нода старой версии: вывести её из балансировки нечем
        self.step(snap(reading(100.0, downs=None)))
        self.step(snap(reading(100.0, downs=None)), advance=600)
        self.assertIsNone(self.state())

    def test_short_window_is_never_considered(self):
        self.step(snap(reading(100.0, downs=9, samples=29)))
        self.step(snap(reading(100.0, downs=9, samples=29)), advance=600)
        self.assertIsNone(self.state())


class ConfirmationTests(TrackerTestCase):
    def test_node_answer_turns_decision_into_disabled(self):
        self.step(snap(reading(downs=3)))
        [event] = self.answer(node_answer(sessions=(7, 3)))
        self.assertEqual(self.state(), PairState.DISABLED)
        self.assertEqual((event.kind, event.relay_id, event.relay_name, event.target),
                         (EventKind.DISABLED, RELAY, "relay1", TARGET))
        self.assertEqual((event.term_sec, event.sessions, event.strikes, event.observe), (600, 10, 1, False))
        self.assertEqual((event.reason_kind, event.downs), (ReasonKind.DOWNS, 3))

    def test_repeated_answers_are_silent(self):
        self.disable()
        self.assertEqual(self.answer(node_answer(sessions=(0,)), advance=60), [])

    def test_terms_grow_with_every_disable_within_a_day(self):
        terms = []
        for _ in range(5):
            event = self.disable()[0]
            terms.append(event.term_sec)
            self.step(snap(reading(0.0)), advance=event.term_sec)
            self.step(snap(reading(0.0)), advance=POLICY.calm_sec)
            self.assertEqual(self.state(), PairState.IDLE)
        self.assertEqual(terms, [600, 1800, 7200, 21600, 21600])

    def test_disables_older_than_a_day_do_not_count(self):
        self.disable()
        self.step(snap(reading(0.0)), advance=600)
        self.step(snap(reading(0.0)), advance=600)
        self.step(snap(reading(0.0)), advance=86400)
        [event] = self.disable()
        self.assertEqual((event.term_sec, event.strikes), (600, 1))


class BlockedTests(TrackerTestCase):
    def test_refusal_blocks_without_event_or_strike(self):
        self.step(snap(reading(downs=3)))
        self.assertEqual(self.answer(node_answer(sessions=(), skipped=("last_server",))), [])
        pair = self.tracker.pairs[(RELAY, TARGET)]
        self.assertEqual((pair.state, pair.strikes, pair.node), (PairState.BLOCKED, [], {"error": "last_server"}))

    def test_blocked_pair_stays_wanted_and_applies_later(self):
        self.step(snap(reading(downs=3)))
        self.answer(node_answer(sessions=(), skipped=("share_limit",)))
        self.assertEqual(self.tracker.desired(), {RELAY: [TARGET]})
        [event] = self.answer(node_answer(), advance=60)
        self.assertEqual((event.kind, self.state()), (EventKind.DISABLED, PairState.DISABLED))

    def test_unreachable_node_blocks_with_its_code(self):
        self.step(snap(reading(downs=3)))
        self.assertEqual(self.answer(NodeFailure.UNSUPPORTED), [])
        self.assertEqual(self.tracker.pairs[(RELAY, TARGET)].node, {"error": "unsupported"})
        self.assertEqual(self.state(), PairState.BLOCKED)

    def test_unreachable_node_keeps_a_disabled_pair_disabled(self):
        self.disable()
        self.answer(NodeFailure.OFFLINE, advance=60)
        self.assertEqual(self.state(), PairState.DISABLED)

    def test_blocked_pair_is_dropped_when_the_cause_is_gone(self):
        self.step(snap(reading(downs=3)))
        self.answer(node_answer(sessions=(), skipped=("last_server",)))
        self.step(snap(reading(0.0)), advance=60)
        self.assertEqual(self.step(snap(reading(0.0)), advance=POLICY.calm_sec), [])
        self.assertEqual(self.tracker.desired(), {})

    def test_node_releasing_the_last_server_is_reported(self):
        self.disable()
        [event] = self.answer(node_answer(sessions=(), skipped=("last_server",)), advance=60)
        self.assertEqual((event.kind, event.cause), (EventKind.RESTORED, RestoreCause.GUARD))
        self.assertEqual(self.state(), PairState.BLOCKED)

    def test_reapplying_after_the_guard_is_the_same_disable(self):
        self.disable()
        self.answer(node_answer(sessions=(), skipped=("last_server",)), advance=60)
        self.assertEqual(self.answer(node_answer(), advance=60), [])
        pair = self.tracker.pairs[(RELAY, TARGET)]
        self.assertEqual((pair.state, len(pair.strikes)), (PairState.DISABLED, 1))
        # Срок считается от первого отключения, а не начинается заново
        self.assertEqual(pair.until, pair.disabled_at + 600)

    def test_flapping_neighbour_is_reported_once(self):
        # Сосед мигает: нода то снимает отключение, то ставит снова — каждую минуту
        self.disable()
        events = []
        for _ in range(5):
            events += self.answer(node_answer(sessions=(), skipped=("last_server",)), advance=60)
            events += self.answer(node_answer(), advance=60)
        self.assertEqual([(e.kind, e.cause) for e in events], [(EventKind.RESTORED, RestoreCause.GUARD)])

    def test_next_episode_reports_the_guard_again(self):
        self.disable()
        self.answer(node_answer(sessions=(), skipped=("last_server",)), advance=60)
        self.answer(node_answer(), advance=60)
        self.step(snap(reading(0.0)), advance=1)
        self.step(snap(reading(0.0)), advance=600)
        self.disable()
        events = self.answer(node_answer(sessions=(), skipped=("last_server",)), advance=60)
        self.assertEqual(kinds(events), [EventKind.RESTORED])

    def test_partial_refusal_is_remembered_on_a_disabled_pair(self):
        self.step(snap(reading(downs=3)))
        self.answer(node_answer(sessions=(4,), skipped=("share_limit",)))
        pair = self.tracker.pairs[(RELAY, TARGET)]
        self.assertEqual((pair.state, pair.node), (PairState.DISABLED, {"partial": "share_limit"}))


class VanishedAddressTests(TrackerTestCase):
    def test_one_not_found_answer_is_not_the_end(self):
        self.disable()
        self.answer(node_answer(sessions=(), found=False), advance=60)
        self.assertEqual(self.state(), PairState.DISABLED)

    def test_two_not_found_answers_close_the_record_silently(self):
        self.disable()
        self.answer(node_answer(sessions=(), found=False), advance=60)
        self.assertEqual(self.answer(node_answer(sessions=(), found=False), advance=60), [])
        self.assertEqual(self.tracker.desired(), {})

    def test_found_answer_between_resets_the_count(self):
        self.disable()
        self.answer(node_answer(sessions=(), found=False), advance=60)
        self.answer(node_answer(sessions=(0,)), advance=60)
        self.answer(node_answer(sessions=(), found=False), advance=60)
        self.assertEqual(self.state(), PairState.DISABLED)

    def test_pending_pair_of_a_missing_address_shows_why(self):
        self.step(snap(reading(downs=3)))
        self.answer(node_answer(sessions=(), found=False))
        pair = self.tracker.pairs[(RELAY, TARGET)]
        self.assertEqual((pair.state, pair.node), (PairState.BLOCKED, {"error": "not_found"}))


class ReturnTests(TrackerTestCase):
    def test_returns_after_term_and_calm(self):
        self.disable()
        self.assertEqual(self.step(snap(reading(4.0)), advance=1), [])
        [event] = self.step(snap(reading(4.0)), advance=600)
        self.assertEqual((event.kind, event.cause, event.observe), (EventKind.RESTORED, RestoreCause.CALM, False))
        self.assertEqual(self.state(), PairState.IDLE)
        self.assertEqual(self.tracker.desired(), {})

    def test_term_holds_even_through_a_long_calm(self):
        self.disable()
        self.disable_again_after_return()
        # Второе отключение — на 30 минут: десять минут затишья его не снимают
        self.step(snap(reading(0.0)), advance=1)
        self.assertEqual(self.step(snap(reading(0.0)), advance=900), [])
        self.assertEqual(self.state(), PairState.DISABLED)

    def disable_again_after_return(self) -> None:
        self.step(snap(reading(0.0)), advance=600)
        self.step(snap(reading(0.0)), advance=600)
        self.disable()

    def test_spike_restarts_the_calm(self):
        self.disable()
        self.step(snap(reading(4.0)), advance=600)
        self.step(snap(reading(30.0)), advance=500)
        self.assertEqual(self.step(snap(reading(4.0)), advance=10), [])
        self.assertEqual(self.step(snap(reading(4.0)), advance=590), [])
        self.assertEqual(kinds(self.step(snap(reading(4.0)), advance=10)), [EventKind.RESTORED])

    def test_calm_is_half_the_threshold(self):
        self.disable()
        self.step(snap(reading(25.0)), advance=600)
        self.assertEqual(self.step(snap(reading(25.0)), advance=600), [])
        self.assertEqual(self.state(), PairState.DISABLED)

    def test_stale_reading_right_after_return_does_not_disable_again(self):
        # Нода обнуляет падения при возврате, но замер, снятый до него, панель ещё считает свежим 90 с
        self.disable()
        self.step(snap(reading(0.0, downs=3)), advance=1)
        self.assertEqual(kinds(self.step(snap(reading(0.0, downs=3)), advance=600)), [EventKind.RESTORED])
        self.step(snap(reading(0.0, downs=3)), advance=89)
        self.assertEqual(self.tracker.desired(), {})
        # Падения держатся и после этого — сервер и правда снова падает
        self.step(snap(reading(0.0, downs=3)), advance=2)
        self.assertEqual(self.tracker.desired(), {RELAY: [TARGET]})

    def test_downs_do_not_hold_a_disabled_server(self):
        # В обслуживании HAProxy сервер не проверяет: счётчик падений там молчит
        self.disable()
        self.step(snap(reading(0.0, downs=3)), advance=600)
        self.assertEqual(kinds(self.step(snap(reading(0.0, downs=3)), advance=600)), [EventKind.RESTORED])


class ExemptionTests(TrackerTestCase):
    def loss_for(self, **kwargs) -> PairState | None:
        self.step(snap(reading(50.0, downs=9)), **kwargs)
        self.step(snap(reading(50.0, downs=9)), advance=600, **kwargs)
        return self.state()

    def test_exempt_endpoint(self):
        self.assertIsNone(self.loss_for(exempt=Exemptions(endpoints=frozenset({(IP, 443)}))))

    def test_exempt_ip_covers_every_port(self):
        self.assertIsNone(self.loss_for(exempt=Exemptions(ips=frozenset({IP}))))

    def test_exempt_endpoint_leaves_other_ports(self):
        self.assertEqual(self.loss_for(exempt=Exemptions(endpoints=frozenset({(IP, 8443)}))), PairState.PENDING)

    def test_exempt_relay(self):
        self.assertIsNone(self.loss_for(exempt=Exemptions(server_ids=frozenset({RELAY}))))

    def test_hidden_address(self):
        registry = LossRegistry()
        registry.set_excluded_targets([ExcludedTarget(IP, None)])
        self.assertIsNone(self.loss_for(rules=registry.target_rules()))

    def test_exemption_restarts_the_sustain_time(self):
        self.step(snap(reading(stalled=True)))
        self.step(snap(reading(stalled=True)), advance=100, exempt=Exemptions(ips=frozenset({IP})))
        self.step(snap(reading(stalled=True)), advance=100)
        self.assertIsNone(self.state())

    def test_exempting_a_disabled_address_returns_it_at_once(self):
        self.disable()
        [event] = self.step(snap(reading(50.0)), advance=10, exempt=Exemptions(ips=frozenset({IP})))
        self.assertEqual((event.kind, event.cause), (EventKind.RESTORED, RestoreCause.EXEMPT))
        self.assertEqual(self.tracker.desired(), {})


class TotalOnlyTests(TrackerTestCase):
    def setUp(self):
        super().setUp()
        registry = LossRegistry()
        registry.set_excluded_targets([ExcludedTarget(IP, None, total_only=True)])
        self.rules = registry.target_rules()

    def test_partial_loss_and_downs_are_the_norm_there(self):
        self.step(snap(reading(60.0, downs=9)), rules=self.rules)
        self.step(snap(reading(60.0, downs=9)), advance=600, rules=self.rules)
        self.assertIsNone(self.state())

    def test_total_loss_disables_after_the_sustain_time(self):
        self.step(snap(reading(96.0)), rules=self.rules)
        self.step(snap(reading(96.0)), advance=180, rules=self.rules)
        self.assertEqual(self.state(), PairState.PENDING)

    def test_partial_loss_and_downs_stay_the_norm_for_an_address_disabled_before(self):
        # У адреса осталась запись о прошлом отключении: его замеры разбираются каждый
        # цикл, и правило «только полные потери» должно действовать и на этом пути
        self.step(snap(reading(96.0)), rules=self.rules)
        self.step(snap(reading(96.0)), advance=180, rules=self.rules)
        self.answer(node_answer())
        self.step(snap(reading(60.0, downs=9)), advance=600, rules=self.rules)
        self.step(snap(reading(60.0, downs=9)), advance=600, rules=self.rules)
        self.assertEqual(self.state(), PairState.IDLE)
        self.step(snap(reading(60.0, downs=9)), advance=600, rules=self.rules)
        self.assertEqual(self.tracker.desired(), {})

    def test_server_that_stopped_answering_is_disabled_there_too(self):
        self.step(snap(reading(60.0, stalled=True)), rules=self.rules)
        self.step(snap(reading(60.0, stalled=True)), advance=180, rules=self.rules)
        self.assertEqual(self.state(), PairState.PENDING)

    def test_returns_once_loss_is_below_total(self):
        self.step(snap(reading(96.0)), rules=self.rules)
        self.step(snap(reading(96.0)), advance=180, rules=self.rules)
        self.answer(node_answer())
        self.step(snap(reading(90.0)), advance=600, rules=self.rules)
        self.assertEqual(kinds(self.step(snap(reading(90.0)), advance=600, rules=self.rules)), [EventKind.RESTORED])


class RelayTroubleTests(TrackerTestCase):
    def fleet(self, bad: int, total: int = 6, loss: float = 60.0) -> RelaySnapshot:
        return snap(*(reading(loss if i < bad else 0.0, ip=f"10.0.0.{i + 1}") for i in range(total)))

    @staticmethod
    def silent_fleet(silent: int, total: int = 6) -> RelaySnapshot:
        return snap(*(reading(stalled=i < silent, ip=f"10.0.0.{i + 1}") for i in range(total)))

    def test_relay_losing_most_addresses_disables_nothing(self):
        self.assertEqual(self.step(self.fleet(4)), [])
        self.assertEqual(list(self.tracker.paused_relays()), [RELAY])
        [paused] = self.step(self.fleet(4), advance=RELAY_PAUSE_REPORT_SEC)
        self.assertEqual((paused.kind, paused.relay_id, paused.relay_name), (EventKind.RELAY_PAUSED, RELAY, "relay1"))
        self.assertEqual(self.step(self.fleet(4), advance=600), [])
        self.assertEqual(self.tracker.desired(), {})
        self.assertEqual(list(self.tracker.paused_relays()), [RELAY])

    def test_short_trouble_pauses_the_relay_without_a_message(self):
        self.assertEqual(self.step(self.fleet(4)), [])
        self.assertEqual(self.step(self.fleet(4), advance=RELAY_PAUSE_REPORT_SEC - 10), [])
        # Срок сообщения истекает уже в затишье: беда кончилась, писать не о чем
        self.assertEqual(self.step(self.fleet(0), advance=60), [])
        self.assertEqual(list(self.tracker.paused_relays()), [RELAY])
        self.assertEqual(self.step(self.fleet(0), advance=POLICY.sustained_sec), [])
        self.assertEqual(self.tracker.paused_relays(), {})

    def test_relay_in_and_out_of_trouble_is_reported_once_per_repeat_time(self):
        self.step(self.fleet(4))
        self.assertEqual(kinds(self.step(self.fleet(4), advance=RELAY_PAUSE_REPORT_SEC)), [EventKind.RELAY_PAUSED])
        reported_at = self.now
        self.step(self.fleet(0), advance=600)
        self.assertEqual(self.tracker.paused_relays(), {})
        until_repeat = reported_at + RELAY_PAUSE_REPEAT_SEC - self.now
        self.assertEqual(self.step(self.fleet(4), advance=until_repeat - 10), [])
        # Новая беда дожила до срока повтора — о ней пишется, и снова один раз
        self.assertEqual(kinds(self.step(self.fleet(4), advance=10)), [EventKind.RELAY_PAUSED])
        self.assertEqual(self.step(self.fleet(4), advance=RELAY_PAUSE_REPEAT_SEC), [])

    def test_relay_with_most_servers_silent_disables_nothing(self):
        self.step(self.silent_fleet(4))
        self.assertEqual(kinds(self.step(self.silent_fleet(4), advance=RELAY_PAUSE_REPORT_SEC)),
                         [EventKind.RELAY_PAUSED])
        self.assertEqual(self.tracker.desired(), {})

    def test_moderate_loss_on_every_address_is_neither_trouble_nor_a_reason(self):
        # Шесть адресов свежего сервера теряли по 15 % и работали: ни паузы, ни отключений
        self.assertEqual(self.step(self.fleet(6, loss=15.0)), [])
        self.assertEqual(self.step(self.fleet(6, loss=15.0), advance=600), [])
        self.assertEqual((self.tracker.paused_relays(), self.tracker.desired()), ({}, {}))

    def test_pause_begins_before_the_first_pair_could_be_disabled(self):
        # Падения дают решение сразу: без проверки «беды» раньше удержания их отключило бы первым же циклом
        self.step(snap(*(reading(downs=5, ip=f"10.0.0.{i + 1}") for i in range(4))))
        self.assertEqual(self.tracker.desired(), {})

    def test_half_is_not_most(self):
        self.step(self.fleet(3))
        self.step(self.fleet(3), advance=180)
        self.assertEqual(len(self.tracker.desired()[RELAY]), 3)

    def test_two_bad_of_three_is_not_relay_trouble(self):
        self.step(self.fleet(2, total=3))
        self.step(self.fleet(2, total=3), advance=180)
        self.assertEqual(len(self.tracker.desired()[RELAY]), 2)

    def test_leaving_the_pause_does_not_disable_in_a_volley(self):
        self.step(self.fleet(4))
        self.step(self.fleet(4), advance=600)
        # Плохим остался один адрес: пауза держится ещё удержание, затем таймеры идут с нуля
        self.step(self.fleet(1), advance=10)
        self.step(self.fleet(1), advance=179)
        self.assertEqual(list(self.tracker.paused_relays()), [RELAY])
        self.step(self.fleet(1), advance=1)
        self.assertEqual(self.tracker.paused_relays(), {})
        self.assertEqual(self.tracker.desired(), {})
        self.step(self.fleet(1), advance=179)
        self.assertEqual(self.tracker.desired(), {})
        self.step(self.fleet(1), advance=1)
        self.assertEqual(self.tracker.desired(), {RELAY: ["10.0.0.1:443"]})

    def test_time_gathered_before_the_pause_does_not_count_after_it(self):
        calm = [reading(0.0, ip=f"10.0.0.{i}") for i in range(2, 7)]
        trouble = [reading(60.0, ip=f"10.0.0.{i}") for i in range(2, 5)] + calm[3:]
        for bad in (reading(60.0, ip="10.0.0.1"), reading(stalled=True, ip="10.0.0.1")):
            with self.subTest(reading=bad):
                self.setUp()
                self.step(snap(bad, *calm))
                self.step(snap(bad, *calm), advance=120)
                self.step(snap(bad, *trouble), advance=10)
                self.assertEqual(list(self.tracker.paused_relays()), [RELAY])
                self.step(snap(bad, *calm), advance=10)
                self.step(snap(bad, *calm), advance=180)
                # Беда кончилась: адрес плох уже шестую минуту, но удержание идёт с её конца
                self.assertEqual((self.tracker.paused_relays(), self.tracker.desired()), ({}, {}))
                self.step(snap(bad, *calm), advance=179)
                self.assertEqual(self.tracker.desired(), {})
                self.step(snap(bad, *calm), advance=1)
                self.assertEqual(self.tracker.desired(), {RELAY: ["10.0.0.1:443"]})

    def test_leaving_the_pause_restarts_the_silence_time_too(self):
        self.step(self.silent_fleet(4))
        self.step(self.silent_fleet(4), advance=600)
        self.step(self.silent_fleet(1), advance=10)
        self.step(self.silent_fleet(1), advance=180)
        self.assertEqual((self.tracker.paused_relays(), self.tracker.desired()), ({}, {}))
        self.step(self.silent_fleet(1), advance=179)
        self.assertEqual(self.tracker.desired(), {})
        self.step(self.silent_fleet(1), advance=1)
        self.assertEqual(self.tracker.desired(), {RELAY: ["10.0.0.1:443"]})

    def test_downs_gathered_during_the_pause_do_not_disable_after_it(self):
        # Пока у релея не было сети, HAProxy ронял все серверы: падения лежат в окне ещё полчаса
        trouble = snap(*(reading(40.0, downs=6, ip=f"10.0.0.{i + 1}") for i in range(6)))
        self.step(trouble)
        self.step(trouble, advance=300)
        after = snap(*(reading(0.0, downs=6 if i == 0 else 0, ip=f"10.0.0.{i + 1}") for i in range(6)))
        self.step(after, advance=10)
        self.step(after, advance=180)
        self.assertEqual(self.tracker.paused_relays(), {})
        self.assertEqual(self.tracker.desired(), {})
        self.step(after, advance=1790)
        self.assertEqual(self.tracker.desired(), {})
        # Окно падений ноды прошло: такие падения уже новые
        self.step(after, advance=20)
        self.assertEqual(self.tracker.desired(), {RELAY: ["10.0.0.1:443"]})

    def test_old_downs_do_not_hold_the_pause_of_a_healthy_relay(self):
        # Мосту трижды сменили IP: каждый раз HAProxy ронял все серверы, а падения
        # остаются в окне ноды ещё полчаса после того, как связь вернулась
        def fleet(loss: float) -> RelaySnapshot:
            return snap(*(reading(loss, downs=3, ip=f"10.0.0.{i + 1}") for i in range(6)))

        self.step(fleet(97.0))
        self.step(fleet(97.0), advance=120)
        self.step(fleet(0.0), advance=10)
        self.assertEqual(self.step(fleet(0.0), advance=179), [])
        self.assertEqual(list(self.tracker.paused_relays()), [RELAY])
        self.step(fleet(0.0), advance=1)
        self.assertEqual(self.tracker.paused_relays(), {})
        # Те же падения не начинают паузу заново и сами никого не отключают
        self.assertEqual(self.step(fleet(0.0), advance=DOWNS_WINDOW_SEC - 10), [])
        self.assertEqual((self.tracker.paused_relays(), self.tracker.desired()), ({}, {}))

    def test_fresh_downs_of_most_servers_pause_the_relay_again(self):
        flapping = snap(*(reading(downs=3, ip=f"10.0.0.{i + 1}") for i in range(6)))
        self.step(flapping)
        self.step(flapping, advance=10)
        self.assertEqual(list(self.tracker.paused_relays()), [RELAY])
        self.step(flapping, advance=POLICY.sustained_sec)
        self.assertEqual(self.tracker.paused_relays(), {})
        # Окно прошло, а падений столько же — они новые: снова пауза, а не залп отключений
        self.step(flapping, advance=DOWNS_WINDOW_SEC)
        self.assertEqual((list(self.tracker.paused_relays()), self.tracker.desired()), ([RELAY], {}))

    def test_loss_still_disables_while_old_downs_are_ignored(self):
        trouble = snap(*(reading(40.0, downs=6, ip=f"10.0.0.{i + 1}") for i in range(6)))
        self.step(trouble)
        after = snap(*(reading(60.0 if i == 0 else 0.0, downs=0, ip=f"10.0.0.{i + 1}") for i in range(6)))
        self.step(after, advance=10)
        self.step(after, advance=180)
        self.step(after, advance=180)
        self.assertEqual(self.tracker.desired(), {RELAY: ["10.0.0.1:443"]})

    def test_pending_and_blocked_pairs_do_not_apply_during_the_pause(self):
        calm = [reading(0.0, ip=f"10.0.0.{i}") for i in range(2, 7)]
        self.step(snap(reading(downs=3, ip="10.0.0.1"), *calm))
        self.answer(node_answer("10.0.0.1:443", sessions=(), skipped=("share_limit",)))
        self.assertEqual(self.tracker.desired(), {RELAY: ["10.0.0.1:443"]})
        self.step(self.fleet(4), advance=10)
        self.assertEqual(self.tracker.desired(), {})

    def test_quarter_bad_is_still_calm_enough_to_leave(self):
        self.step(self.fleet(5, total=8))
        self.step(self.fleet(2, total=8), advance=10)
        self.step(self.fleet(2, total=8), advance=180)
        self.assertEqual(self.tracker.paused_relays(), {})

    def test_relapse_keeps_the_pause(self):
        self.step(self.fleet(4))
        self.step(self.fleet(1), advance=10)
        self.step(self.fleet(4), advance=100)
        self.step(self.fleet(1), advance=100)
        self.assertEqual(list(self.tracker.paused_relays()), [RELAY])

    def test_already_disabled_pairs_follow_the_usual_return(self):
        self.disable(ip="10.0.0.1")
        self.step(self.fleet(4), advance=10)
        self.assertEqual(self.tracker.desired(), {RELAY: ["10.0.0.1:443"]})

    def test_disabled_pairs_still_lossy_count_as_bad(self):
        # Два адреса отключены и ещё теряют 30 % (ниже порога, выше половины), третий плохой сейчас
        for ip in ("10.0.0.1", "10.0.0.2"):
            self.disable(ip=ip)
        lossy = [reading(30.0, ip="10.0.0.1"), reading(30.0, ip="10.0.0.2"), reading(60.0, ip="10.0.0.3"),
                 reading(0.0, ip="10.0.0.4"), reading(0.0, ip="10.0.0.5")]
        self.step(snap(*lossy), advance=10)
        self.assertEqual(list(self.tracker.paused_relays()), [RELAY])

    def test_servers_disabled_for_silence_keep_counting_as_bad(self):
        # Молчат все адреса релея, но вердикт сначала есть у половины: отключённые
        # трафика не получают, и без счёта их за плохие вторая половина ушла бы следом
        self.step(self.silent_fleet(3))
        self.step(self.silent_fleet(3), advance=180)
        first = [f"10.0.0.{i}:443" for i in (1, 2, 3)]
        self.answer([answer for target in first for answer in node_answer(target)])
        rest = snap(*(reading(stalled=None if i < 3 else True, ip=f"10.0.0.{i + 1}") for i in range(6)))
        self.step(rest, advance=60)
        self.assertEqual(list(self.tracker.paused_relays()), [RELAY])
        self.step(rest, advance=300)
        self.assertEqual(sorted(self.tracker.desired()[RELAY]), first)

    def test_other_relays_are_not_paused(self):
        self.step(self.fleet(4), snap(reading(downs=3), relay_id=2))
        self.assertEqual(self.tracker.desired(), {2: [TARGET]})


class NoDataTests(TrackerTestCase):
    def test_silent_relay_changes_nothing(self):
        self.disable()
        self.assertEqual(self.step(advance=600), [])
        self.assertEqual(self.state(), PairState.DISABLED)

    def test_gap_in_data_restarts_the_calm(self):
        self.disable()
        self.step(snap(reading(0.0)), advance=600)
        self.step(advance=100)
        self.assertEqual(self.step(snap(reading(0.0)), advance=500), [])
        self.assertEqual(kinds(self.step(snap(reading(0.0)), advance=600)), [EventKind.RESTORED])

    def test_an_hour_without_data_closes_the_record_silently(self):
        self.disable()
        self.assertEqual(self.step(advance=3600), [])
        self.assertEqual(self.state(), PairState.DISABLED)
        self.assertEqual(self.step(advance=1), [])
        self.assertEqual(self.tracker.desired(), {})

    def test_address_missing_from_readings_is_no_data_not_a_removal(self):
        self.disable()
        self.assertEqual(self.step(snap(reading(0.0, ip="10.0.0.9")), advance=60), [])
        self.assertEqual(self.state(), PairState.DISABLED)

    def test_sustain_time_does_not_survive_a_gap(self):
        for bad in (reading(60.0), reading(stalled=True)):
            with self.subTest(reading=bad):
                self.setUp()
                self.step(snap(bad))
                self.step(advance=100)
                self.step(snap(bad), advance=80)
                self.assertIsNone(self.state())


class ManualReleaseTests(TrackerTestCase):
    def test_release_reports_and_pauses_the_pair_for_an_hour(self):
        self.disable()
        self.now += 10
        [event] = self.tracker.release(RELAY, TARGET, self.now)
        self.assertEqual((event.kind, event.cause), (EventKind.RESTORED, RestoreCause.MANUAL))
        self.assertEqual(self.tracker.desired(), {})
        self.step(snap(reading(50.0, downs=9)), advance=3599)
        self.assertEqual(self.tracker.desired(), {})
        self.step(snap(reading(50.0, downs=9)), advance=1)
        self.assertEqual(self.tracker.desired(), {RELAY: [TARGET]})

    def test_release_of_an_unknown_pair_is_nothing(self):
        self.assertEqual(self.tracker.release(RELAY, TARGET, self.now), [])

    def test_release_of_a_pending_pair_is_silent_but_holds(self):
        self.step(snap(reading(downs=3)))
        self.assertEqual(self.tracker.release(RELAY, TARGET, self.now), [])
        self.step(snap(reading(downs=3)), advance=10)
        self.assertEqual(self.tracker.desired(), {})


class ChronicTests(TrackerTestCase):
    def cycle(self) -> list[Event]:
        events = self.disable()
        term = events[0].term_sec
        self.step(snap(reading(0.0)), advance=1)
        self.step(snap(reading(0.0)), advance=max(term, POLICY.calm_sec))
        return events

    def test_fourth_disable_of_a_pair_marks_the_address(self):
        for _ in range(3):
            self.assertEqual(kinds(self.cycle()), [EventKind.DISABLED])
        events = self.disable()
        self.assertEqual(kinds(events), [EventKind.DISABLED, EventKind.CHRONIC])
        chronic = events[1]
        self.assertEqual((chronic.target, chronic.strikes, chronic.relays), (TARGET, 4, ("relay1",)))
        self.assertEqual(self.tracker.chronic_targets(self.now, POLICY), {TARGET: 4})

    def test_address_is_reported_once(self):
        for _ in range(4):
            self.cycle()
        self.assertEqual(kinds(self.disable()), [EventKind.DISABLED])

    def test_backend_down_everywhere_is_not_a_chronic_address(self):
        events = []
        for relay_id in range(1, 6):
            events += self.disable(relay_id=relay_id)
        self.assertEqual(kinds(events), [EventKind.DISABLED] * 5)
        self.assertEqual(self.tracker.chronic_targets(self.now, POLICY), {})


class ObserveModeTests(TrackerTestCase):
    mode = Mode.OBSERVE

    def test_decision_is_reported_and_nothing_is_wanted(self):
        [event] = self.step(snap(reading(downs=3)))
        self.assertEqual((event.kind, event.observe, event.term_sec), (EventKind.DISABLED, True, 0))
        self.assertEqual(self.state(), PairState.WOULD_DISABLE)
        self.assertEqual(self.tracker.desired(), {})

    def test_stays_listed_while_the_cause_holds(self):
        self.step(snap(reading(downs=3)))
        self.assertEqual(self.step(snap(reading(downs=3)), advance=3600), [])
        self.assertEqual(self.state(), PairState.WOULD_DISABLE)

    def test_leaves_the_list_after_calm(self):
        self.step(snap(reading(downs=3)))
        self.step(snap(reading(0.0, downs=2)), advance=10)
        [event] = self.step(snap(reading(0.0, downs=2)), advance=600)
        self.assertEqual((event.kind, event.observe, event.cause), (EventKind.RESTORED, True, RestoreCause.CALM))

    def test_entries_count_towards_chronic(self):
        for _ in range(3):
            self.step(snap(reading(downs=3)), advance=100)
            self.step(snap(reading(0.0, downs=0)), advance=10)
            self.step(snap(reading(0.0, downs=0)), advance=600)
        self.assertEqual(kinds(self.step(snap(reading(downs=3)), advance=100)), [EventKind.DISABLED, EventKind.CHRONIC])

    def test_silent_server_stays_listed_until_it_answers_again(self):
        self.step(snap(reading(stalled=True)))
        [event] = self.step(snap(reading(stalled=True)), advance=180)
        self.assertEqual((event.kind, event.observe, event.reason_kind), (EventKind.DISABLED, True, ReasonKind.STALLED))
        self.assertEqual(self.step(snap(reading(stalled=True)), advance=3600), [])
        self.step(snap(reading(stalled=False)), advance=10)
        [event] = self.step(snap(reading(stalled=False)), advance=600)
        self.assertEqual((event.kind, event.observe), (EventKind.RESTORED, True))


class ClearTests(TrackerTestCase):
    def test_only_disabled_pairs_are_reported(self):
        self.disable(ip="10.0.0.1")
        self.step(snap(reading(downs=3, ip="10.0.0.2")), advance=1)
        events = self.tracker.clear(self.now, RestoreCause.MODE)
        self.assertEqual([(e.kind, e.cause, e.target) for e in events],
                         [(EventKind.RESTORED, RestoreCause.MODE, "10.0.0.1:443")])
        self.assertEqual(self.tracker.desired(), {})

    def test_clear_ends_a_relay_pause(self):
        self.step(snap(*(reading(60.0, ip=f"10.0.0.{i}") for i in range(1, 5))))
        self.tracker.clear(self.now, RestoreCause.MODE)
        self.assertEqual(self.tracker.paused_relays(), {})

    def test_clear_restarts_the_sustain_times(self):
        for bad in (reading(60.0), reading(stalled=True)):
            with self.subTest(reading=bad):
                self.setUp()
                self.step(snap(bad))
                self.step(snap(bad), advance=170)
                self.tracker.clear(self.now, RestoreCause.MODE)
                self.step(snap(bad), advance=10)
                self.assertIsNone(self.state())


class DesiredOrderTests(TrackerTestCase):
    CALM = [reading(0.0, ip=f"10.0.0.{i}") for i in range(3, 7)]

    def decided(self, *bad: LossReading) -> dict[int, list[str]]:
        self.step(snap(*bad, *self.CALM))
        self.step(snap(*bad, *self.CALM), advance=180)
        return self.tracker.desired()

    def test_worst_loss_goes_first(self):
        self.assertEqual(
            self.decided(reading(60.0, ip="10.0.0.1"), reading(90.0, ip="10.0.0.2")),
            {RELAY: ["10.0.0.2:443", "10.0.0.1:443"]},
        )

    def test_server_without_replies_goes_before_any_loss(self):
        # Слотов доли на ноде может не хватить на всех: молчащий сервер бесполезен целиком
        self.assertEqual(
            self.decided(reading(90.0, ip="10.0.0.1"), reading(0.0, ip="10.0.0.2", stalled=True)),
            {RELAY: ["10.0.0.2:443", "10.0.0.1:443"]},
        )


class StorageTests(TrackerTestCase):
    def test_pair_survives_a_round_trip(self):
        self.disable()
        pair = self.tracker.pairs[(RELAY, TARGET)]
        self.assertEqual(Pair.from_dict(pair.to_dict()), pair)

    def test_stored_pair_is_plain_json(self):
        self.disable()
        stored = self.tracker.pairs[(RELAY, TARGET)].to_dict()
        self.assertEqual((stored["state"], stored["reason_kind"]), ("disabled", "downs"))

    def test_restored_tracker_keeps_terms(self):
        self.disable()
        restored = QuarantineTracker()
        restored.pairs = {key: Pair.from_dict(pair.to_dict()) for key, pair in self.tracker.pairs.items()}
        self.tracker = restored
        self.step(snap(reading(0.0)), advance=1)
        self.assertEqual(kinds(self.step(snap(reading(0.0)), advance=600)), [EventKind.RESTORED])


class ClientProbeTests(TrackerTestCase):
    """Проверка «как клиент»: релей сам начинает с сервером TLS-рукопожатие. Она идёт
    и к отключённому серверу, поэтому возвращать можно по факту, а не по таймеру."""

    SILENT = dict(answers=False)
    ANSWERS = dict(answers=True)

    def decide(self) -> None:
        self.step(snap(reading(3.0, **self.SILENT)))
        self.step(snap(reading(3.0, **self.SILENT)), advance=180)

    def test_server_silent_to_the_probe_is_disabled_whatever_the_loss(self):
        self.step(snap(reading(3.0, **self.SILENT)))
        self.step(snap(reading(3.0, **self.SILENT)), advance=170)
        self.assertIsNone(self.state())
        self.step(snap(reading(3.0, **self.SILENT)), advance=10)
        self.assertEqual(self.state(), PairState.PENDING)
        self.assertEqual(self.tracker.pairs[(RELAY, TARGET)].reason_kind, ReasonKind.NO_REPLY)

    def test_counters_still_decide_when_the_probe_answers(self):
        # Фильтр режет только настоящий трафик клиентов, а проверку пропускает:
        # клиенты ответов не получают — счётчики это видят
        self.step(snap(reading(stalled=True, **self.ANSWERS)))
        self.step(snap(reading(stalled=True, **self.ANSWERS)), advance=180)
        self.assertEqual(self.tracker.pairs[(RELAY, TARGET)].reason_kind, ReasonKind.STALLED)

    def test_pair_returns_unverified_when_the_probe_is_gone(self):
        # Проверку выключили: ждать ответа не от кого. Пара возвращается по сроку и не
        # утверждает, что сервер отвечает
        self.decide()
        self.answer(node_answer())
        self.step(snap(reading(3.0, answers=None)), advance=1)
        [event] = self.step(snap(reading(3.0, answers=None)), advance=600)
        self.assertEqual((event.kind, event.cause), (EventKind.RESTORED, RestoreCause.BLIND))

    def test_counters_decide_where_the_probe_gives_nothing(self):
        self.step(snap(reading(stalled=True, answers=None)))
        self.step(snap(reading(stalled=True, answers=None)), advance=180)
        self.assertEqual(self.tracker.pairs[(RELAY, TARGET)].reason_kind, ReasonKind.STALLED)

    def test_silent_server_stays_out_with_no_trial_returns(self):
        self.decide()
        self.answer(node_answer())
        self.assertEqual(self.step(snap(reading(3.0, **self.SILENT)), advance=6 * 3600), [])
        pair = self.tracker.pairs[(RELAY, TARGET)]
        self.assertEqual((pair.state, len(pair.strikes)), (PairState.DISABLED, 1))

    def test_returns_once_the_probe_answers_through_the_calm(self):
        self.decide()
        self.answer(node_answer())
        self.step(snap(reading(3.0, **self.SILENT)), advance=3600)
        self.assertEqual(self.step(snap(reading(3.0, **self.ANSWERS)), advance=599), [])
        [event] = self.step(snap(reading(3.0, **self.ANSWERS)), advance=61)
        self.assertEqual((event.kind, event.cause, event.reason_kind),
                         (EventKind.RESTORED, RestoreCause.CALM, ReasonKind.NO_REPLY))

    def test_one_silent_probe_restarts_the_calm(self):
        self.decide()
        self.answer(node_answer())
        self.step(snap(reading(3.0, **self.ANSWERS)), advance=500)
        self.step(snap(reading(3.0, **self.SILENT)), advance=1)
        self.assertEqual(self.step(snap(reading(3.0, **self.ANSWERS)), advance=590), [])
        self.assertEqual(self.state(), PairState.DISABLED)

    def test_relay_with_most_servers_silent_to_the_probe_disables_nothing(self):
        fleet = snap(*(reading(answers=i >= 4, ip=f"10.0.0.{i + 1}") for i in range(6)))
        self.step(fleet)
        self.assertEqual(kinds(self.step(fleet, advance=RELAY_PAUSE_REPORT_SEC)), [EventKind.RELAY_PAUSED])
        self.assertEqual(self.tracker.desired(), {})

    def test_silent_server_goes_first_in_the_list_for_the_node(self):
        calm = [reading(0.0, ip=f"10.0.0.{i}") for i in range(3, 7)]
        bad = [reading(90.0, ip="10.0.0.1"), reading(3.0, ip="10.0.0.2", **self.SILENT)]
        self.step(snap(*bad, *calm))
        self.step(snap(*bad, *calm), advance=180)
        self.assertEqual(self.tracker.desired(), {RELAY: ["10.0.0.2:443", "10.0.0.1:443"]})


class DeadAddressTests(TrackerTestCase):
    """Сервер, молчащий на проверку «как клиент», не работает наверняка — потери и
    падения бывают и у рабочего. Такой адрес нода выводит и сверх предела доли
    серверов правила, поэтому пометку нельзя ни раздать зря, ни потерять."""

    SILENT = dict(answers=False)

    def refused_for_the_share(self) -> None:
        self.step(snap(reading(downs=3)))
        self.answer(node_answer(sessions=(), skipped=("share_limit",)))

    def test_server_silent_to_the_probe_is_dead(self):
        self.step(snap(reading(3.0, **self.SILENT)))
        self.step(snap(reading(3.0, **self.SILENT)), advance=180)
        self.assertTrue(self.tracker.is_dead(RELAY, TARGET))

    def test_loss_falls_and_silent_counters_leave_doubt(self):
        for bad in (reading(60.0), reading(downs=3), reading(stalled=True)):
            with self.subTest(reading=bad):
                self.setUp()
                self.step(snap(bad))
                self.step(snap(bad), advance=180)
                self.assertEqual(self.state(), PairState.PENDING)
                self.assertFalse(self.tracker.is_dead(RELAY, TARGET))

    def test_returned_pair_is_dead_no_more(self):
        self.step(snap(reading(3.0, **self.SILENT)))
        self.step(snap(reading(3.0, **self.SILENT)), advance=180)
        self.answer(node_answer())
        self.tracker.release(RELAY, TARGET, self.now)
        self.assertFalse(self.tracker.is_dead(RELAY, TARGET))

    def test_pair_decided_by_falls_becomes_dead_once_the_probe_stays_silent(self):
        # Сервер сначала мигал, а потом перестал отвечать совсем: предел доли, из-за
        # которого релей его не отключил, больше не причина держать его в работе
        self.refused_for_the_share()
        silent = snap(reading(downs=3, **self.SILENT))
        self.step(silent)
        self.step(silent, advance=170)
        self.assertFalse(self.tracker.is_dead(RELAY, TARGET))
        self.step(silent, advance=10)
        self.assertTrue(self.tracker.is_dead(RELAY, TARGET))
        pair = self.tracker.pairs[(RELAY, TARGET)]
        self.assertEqual((pair.reason_kind, pair.state), (ReasonKind.NO_REPLY, PairState.BLOCKED))

    def test_one_reply_restarts_the_wait(self):
        self.refused_for_the_share()
        silent, answering = snap(reading(downs=3, **self.SILENT)), snap(reading(downs=3, answers=True))
        self.step(silent)
        self.step(silent, advance=100)
        self.step(answering, advance=10)
        self.step(silent, advance=10)
        self.step(silent, advance=170)
        self.assertFalse(self.tracker.is_dead(RELAY, TARGET))
        self.step(silent, advance=10)
        self.assertTrue(self.tracker.is_dead(RELAY, TARGET))

    def test_pair_closed_by_the_node_starts_its_wait_anew(self):
        # Нода дважды ответила, что адреса у неё нет, — запись закрыта. Молчание
        # проверки, замеченное до этого, новому решению удержание не сокращает
        self.step(snap(reading(60.0)))
        self.step(snap(reading(60.0)), advance=180)
        silent = snap(reading(60.0, **self.SILENT))
        self.step(silent)
        for _ in range(2):
            self.answer(node_answer(sessions=(), found=False))
        self.step(silent, advance=180)
        self.assertNotEqual(self.state(), PairState.PENDING)
        self.step(silent, advance=60)
        self.assertEqual(self.state(), PairState.PENDING)

    def test_pair_turned_dead_returns_by_the_reply_of_the_server(self):
        self.refused_for_the_share()
        silent = snap(reading(downs=3, **self.SILENT))
        self.step(silent)
        self.step(silent, advance=180)
        self.answer(node_answer())
        self.step(silent, advance=3600)
        self.assertEqual(self.state(), PairState.DISABLED)
        answering = snap(reading(answers=True))
        self.step(answering, advance=1)
        [event] = self.step(answering, advance=600)
        self.assertEqual((event.kind, event.cause, event.reason_kind),
                         (EventKind.RESTORED, RestoreCause.CALM, ReasonKind.NO_REPLY))

    def test_relay_in_trouble_proves_nothing_about_its_servers(self):
        # У релея пропала сеть: проверка молчит ко всем его адресам сразу
        self.disable()
        trouble = snap(
            reading(downs=3, **self.SILENT),
            *(reading(ip=f"10.0.0.{i}", **self.SILENT) for i in range(6, 10)),
        )
        self.step(trouble)
        self.step(trouble, advance=600)
        self.assertFalse(self.tracker.is_dead(RELAY, TARGET))

    def test_dead_addresses_go_first_in_the_list_for_the_node(self):
        # Мёртвые занимают слоты доли первыми: сомнительным достаётся то, что осталось
        calm = [reading(0.0, ip=f"10.0.0.{i}") for i in range(3, 7)]
        bad = [reading(90.0, ip="10.0.0.1", stalled=True), reading(3.0, ip="10.0.0.2", **self.SILENT)]
        self.step(snap(*bad, *calm))
        self.step(snap(*bad, *calm), advance=180)
        self.assertEqual(self.tracker.desired(), {RELAY: ["10.0.0.2:443", "10.0.0.1:443"]})


class ClientProbeObserveTests(TrackerTestCase):
    mode = Mode.OBSERVE

    def test_silent_server_is_listed_until_it_answers(self):
        self.step(snap(reading(answers=False)))
        [event] = self.step(snap(reading(answers=False)), advance=180)
        self.assertEqual((event.kind, event.observe, event.reason_kind), (EventKind.DISABLED, True, ReasonKind.NO_REPLY))
        self.assertEqual(self.step(snap(reading(answers=False)), advance=3600), [])
        self.step(snap(reading(answers=True)), advance=10)
        [event] = self.step(snap(reading(answers=True)), advance=600)
        self.assertEqual((event.kind, event.observe), (EventKind.RESTORED, True))


class ReserveExitTests(TrackerTestCase):
    def step(self, *snapshots, **kwargs):
        return super().step(*snapshots, **{"policy": RESERVE_POLICY, **kwargs})

    def hold(self, *ways, **fields):
        self.step(snap(silent(*ways, **fields)))
        return self.step(snap(silent(*ways, **fields)), advance=POLICY.sustained_sec)

    def pair(self) -> Pair:
        return self.tracker.pairs[(RELAY, TARGET)]

    def switch(self) -> list[Event]:
        self.hold(way())
        return self.answer(node_answer(reserve=(EXIT,)))

    def test_dead_server_with_a_working_reserve_gets_an_exit(self):
        self.hold(way())
        self.assertEqual((self.state(), self.pair().exit), (PairState.PENDING, EXIT))
        self.assertEqual(self.tracker.exit_for(RELAY, TARGET), EXIT)
        self.assertTrue(self.tracker.is_dead(RELAY, TARGET))

    def test_switch_needs_three_silent_checks(self):
        self.hold(way(), checks=2)
        self.assertEqual((self.state(), self.pair().exit), (PairState.PENDING, None))

    def test_reserve_must_answer_thrice_have_ten_samples_and_low_loss(self):
        for bad in (way(checks=2), way(samples=9), way(loss=25.0), way(answers=None), way(stalled=True)):
            with self.subTest(bad=bad):
                self.setUp()
                self.hold(bad)
                self.assertIsNone(self.pair().exit)
        self.setUp()
        self.hold(way(loss=24.9))
        self.assertEqual(self.pair().exit, EXIT)

    def test_best_reserve_is_least_loss_then_least_delay(self):
        self.hold(way(EXIT, loss=5.0), way("10.0.0.114", rtt=80.0), way("10.0.0.115", rtt=20.0))
        self.assertEqual(self.pair().exit, "10.0.0.115")

    def test_switch_is_reported_when_the_node_confirms(self):
        events = self.switch()
        self.assertEqual([(e.kind, e.exit, e.prev_exit, e.term_sec) for e in events],
                         [(EventKind.SWITCHED, EXIT, None, 600)])
        self.assertTrue(self.pair().on_reserve)
        self.assertEqual((self.state(), len(self.pair().strikes)), (PairState.DISABLED, 1))
        self.assertEqual(self.tracker.reserve_pairs(), frozenset({(RELAY, TARGET)}))

    def test_partial_reserve_counts_as_switched(self):
        self.hold(way())
        events = self.answer(node_answer(reserve=(EXIT,), reserve_skipped=("static_balance",)))
        self.assertEqual([e.kind for e in events], [EventKind.SWITCHED])
        self.assertTrue(self.pair().on_reserve)

    def test_node_refusal_leaves_the_server_disabled(self):
        self.hold(way())
        events = self.answer(node_answer(reserve_skipped=("static_balance",)))
        self.assertEqual([e.kind for e in events], [EventKind.DISABLED])
        self.assertEqual((self.pair().exit, self.pair().exit_refused), (None, "static_balance"))
        self.step(snap(silent(way())))                              # отсюда запасной отвечает подряд
        self.step(snap(silent(way())), advance=POLICY.calm_sec - 60)
        self.assertIsNone(self.pair().exit)                         # тот же адрес раньше затишья не пробуется
        self.step(snap(silent(way())), advance=60)
        self.assertEqual(self.pair().exit, EXIT)

    def test_reserve_found_later_switches_within_the_same_episode(self):
        self.hold()
        self.answer(node_answer())
        until = self.pair().until
        self.step(snap(silent(way())))
        self.assertEqual(self.pair().exit, EXIT)
        events = self.answer(node_answer(reserve=(EXIT,)))
        self.assertEqual([e.kind for e in events], [EventKind.SWITCHED])
        self.assertEqual((len(self.pair().strikes), self.pair().until), (1, until))

    def test_dead_reserve_moves_to_the_next_one(self):
        self.switch()
        self.step(snap(silent(way(answers=False), way("10.0.0.114"))))
        self.assertEqual(self.pair().exit, "10.0.0.114")
        events = self.answer(node_answer(reserve=("10.0.0.114",)))
        self.assertEqual([(e.kind, e.exit, e.prev_exit) for e in events], [(EventKind.SWITCHED, "10.0.0.114", EXIT)])
        self.assertEqual(len(self.pair().strikes), 1)

    def test_dead_reserve_without_another_disables_the_server(self):
        self.switch()
        events = self.step(snap(silent(way(answers=False))))
        self.assertEqual([(e.kind, e.prev_exit) for e in events], [(EventKind.EXIT_LOST, EXIT)])
        self.assertEqual((self.state(), self.pair().exit, self.pair().on_reserve), (PairState.DISABLED, None, False))

    def test_reserve_that_stopped_serving_clients_is_dead(self):
        self.switch()
        events = self.step(snap(silent(way(active=True, stalled=True))))
        self.assertEqual([e.kind for e in events], [EventKind.EXIT_LOST])

    def test_dead_reserve_waits_for_the_calm_time_before_reuse(self):
        self.switch()
        self.step(snap(silent(way(answers=False))))
        self.step(snap(silent(way())))                              # отсюда запасной отвечает подряд
        self.step(snap(silent(way())), advance=POLICY.calm_sec - 60)
        self.assertIsNone(self.pair().exit)
        self.step(snap(silent(way())), advance=60)
        self.assertEqual(self.pair().exit, EXIT)

    def test_working_reserve_is_kept_when_another_gets_better(self):
        self.switch()
        self.step(snap(silent(way(loss=10.0, active=True), way("10.0.0.114"))))
        self.assertEqual(self.pair().exit, EXIT)

    def test_reading_without_the_reserve_list_changes_nothing(self):
        self.switch()
        self.assertEqual(self.step(snap(silent())), [])
        self.assertTrue(self.pair().on_reserve)

    def test_reserve_gone_while_main_answers_returns_at_once(self):
        self.switch()
        events = self.step(snap(reading(answers=True, reserve=(way("10.0.0.114"),))))
        self.assertEqual([(e.kind, e.cause, e.exit) for e in events], [(EventKind.RESTORED, RestoreCause.CALM, EXIT)])
        self.assertEqual(self.state(), PairState.IDLE)

    def test_empty_reserve_list_while_main_answers_returns_at_once(self):
        # Список пришёл, а запасных в нём нет вовсе: адрес пропал так же, как из непустого
        self.switch()
        events = self.step(snap(reading(answers=True, reserve=())))
        self.assertEqual([(e.kind, e.cause, e.exit) for e in events], [(EventKind.RESTORED, RestoreCause.CALM, EXIT)])

    def test_answering_main_without_the_reserve_list_waits_for_the_calm_time(self):
        self.switch()
        self.assertEqual(self.step(snap(reading(answers=True))), [])
        self.assertTrue(self.pair().on_reserve)

    def take_the_reserve_row_away(self) -> list[Event]:
        """Адрес убрали с релея: нода сама сняла запасную строку, а молчащего списка в замере уже нет —
        учащённая проверка кончилась вместе со строкой. Панель узнаёт об этом из ответа ноды."""
        self.switch()
        return self.answer(node_answer(reserve_skipped=("no_address",)), advance=60)

    def test_reserve_row_taken_away_by_the_node_while_main_answers_returns_at_once(self):
        self.assertEqual(self.take_the_reserve_row_away(), [])       # не «запасной тоже не отвечает»
        self.assertFalse(self.pair().on_reserve)
        events = self.step(snap(reading(answers=True)), advance=10)
        self.assertEqual([(e.kind, e.cause, e.exit) for e in events], [(EventKind.RESTORED, RestoreCause.CALM, EXIT)])
        self.assertEqual((self.state(), self.pair().hold_until), (PairState.IDLE, self.now + STALE_AFTER_SEC))

    def test_reserve_row_taken_away_by_the_node_while_main_is_silent_leaves_the_server_disabled(self):
        self.take_the_reserve_row_away()
        events = self.step(snap(silent()), advance=10)
        self.assertEqual([(e.kind, e.prev_exit) for e in events], [(EventKind.EXIT_LOST, EXIT)])
        self.assertEqual((self.state(), self.pair().exit, self.pair().exit_refused),
                         (PairState.DISABLED, None, "no_address"))
        self.assertEqual(self.step(snap(reading(answers=True)), advance=10), [])   # дальше — по затишью

    def test_reserve_row_taken_away_by_the_node_moves_a_silent_server_to_the_next_reserve(self):
        self.take_the_reserve_row_away()
        self.step(snap(silent(way("10.0.0.114"))), advance=10)
        self.assertEqual(self.pair().exit, "10.0.0.114")
        events = self.answer(node_answer(reserve=("10.0.0.114",)))
        self.assertEqual([(e.kind, e.exit, e.prev_exit) for e in events], [(EventKind.SWITCHED, "10.0.0.114", EXIT)])

    def test_reserve_row_taken_away_by_the_node_waits_for_a_verdict_of_the_main_address(self):
        self.take_the_reserve_row_away()
        self.assertEqual(self.step(snap(reading()), advance=10), [])  # проверка «как клиент» вердикта не дала
        self.answer(node_answer(reserve_skipped=("no_address",)), advance=50)
        events = self.step(snap(reading(answers=True)), advance=10)
        self.assertEqual([(e.kind, e.cause, e.exit) for e in events], [(EventKind.RESTORED, RestoreCause.CALM, EXIT)])

    def test_reserve_row_that_came_back_puts_the_pair_on_the_reserve_again(self):
        self.take_the_reserve_row_away()
        self.assertEqual(self.answer(node_answer(reserve=(EXIT,)), advance=60), [])
        self.assertTrue(self.pair().on_reserve)
        self.assertEqual(self.step(snap(reading(answers=True)), advance=10), [])

    def test_dead_reserve_while_main_answers_returns_at_once(self):
        for dead in (way(answers=False, active=True), way(active=True, stalled=True)):
            with self.subTest(dead=dead):
                self.setUp()
                self.switch()
                events = self.step(snap(reading(answers=True, reserve=(dead,))))
                self.assertEqual([(e.kind, e.cause, e.exit) for e in events],
                                 [(EventKind.RESTORED, RestoreCause.CALM, EXIT)])
                self.assertEqual((self.state(), self.pair().hold_until), (PairState.IDLE, self.now + STALE_AFTER_SEC))

    def test_return_to_the_main_address_follows_the_calm_rules(self):
        self.switch()
        back = snap(reading(answers=True, reserve=(way(active=True),)))
        self.step(back)                                             # отсюда основной отвечает подряд
        self.assertEqual(self.step(back, advance=POLICY.calm_sec - 60), [])
        events = self.step(back, advance=60)
        self.assertEqual([(e.kind, e.cause, e.exit) for e in events], [(EventKind.RESTORED, RestoreCause.CALM, EXIT)])
        self.assertIsNone(self.pair().exit)

    def test_one_silence_restarts_the_calm_count(self):
        self.switch()
        back = snap(reading(answers=True, reserve=(way(active=True),)))
        self.step(back)
        self.step(back, advance=POLICY.calm_sec - 60)
        self.step(snap(silent(way(active=True))))
        self.step(back)
        self.assertEqual(self.step(back, advance=POLICY.calm_sec - 60), [])
        self.assertTrue(self.pair().on_reserve)

    def test_exempt_server_leaves_the_reserve(self):
        self.switch()
        events = self.step(snap(silent(way(active=True))), exempt=Exemptions(ips=frozenset({IP})))
        self.assertEqual([(e.cause, e.exit) for e in events], [(RestoreCause.EXEMPT, EXIT)])

    def test_manual_release_returns_to_the_main_address(self):
        self.switch()
        events = self.tracker.release(RELAY, TARGET, self.now)
        self.assertEqual([(e.cause, e.exit) for e in events], [(RestoreCause.MANUAL, EXIT)])
        self.assertIsNone(self.tracker.exit_for(RELAY, TARGET))

    def test_switched_off_makes_no_new_switch_and_keeps_the_current_one(self):
        self.switch()
        off = snap(silent(way(active=True)), silent(way(), ip="10.0.0.6"))
        self.step(off, policy=POLICY)
        self.step(off, advance=POLICY.sustained_sec, policy=POLICY)
        self.assertEqual(self.pair().exit, EXIT)
        self.assertIsNone(self.tracker.pairs[(RELAY, "10.0.0.6:443")].exit)

    def test_stored_pair_keeps_its_exit_and_an_older_one_still_loads(self):
        self.switch()
        self.assertEqual(Pair.from_dict(self.pair().to_dict()), self.pair())
        old = {k: v for k, v in self.pair().to_dict().items() if not k.startswith("exit")}
        self.assertIsNone(Pair.from_dict(old).exit)

    def test_healthy_fleet_of_two_thousand_relays_creates_no_work(self):
        fleet = [snap(*(reading(ip=f"10.1.{n // 250}.{n % 250}") for n in range(30)), relay_id=r) for r in range(2000)]
        self.assertEqual(self.step(*fleet), [])
        self.assertEqual(self.tracker.pairs, {})

    def test_older_node_silent_about_the_reserve_counts_as_a_refusal(self):
        self.hold(way())
        older = [{k: v for k, v in row.items() if not k.startswith("reserve")} for row in node_answer()]
        self.assertEqual(kinds(self.answer(older)), [EventKind.DISABLED])
        self.assertEqual((self.pair().exit, self.pair().exit_refused), (None, "unsupported"))

    def test_refused_replacement_reports_the_lost_reserve(self):
        # Пользователь знает о переводе на первый запасной: сервер теперь просто отключён
        self.switch()
        self.step(snap(silent(way(answers=False), way("10.0.0.114"))))
        events = self.answer(node_answer(reserve_skipped=("no_address",)))
        self.assertEqual([(e.kind, e.prev_exit) for e in events], [(EventKind.EXIT_LOST, EXIT)])
        self.assertEqual((self.pair().exit, self.pair().exit_refused), (None, "no_address"))

    def test_reserve_lost_before_the_node_confirmed_it_is_not_reported(self):
        self.hold(way())
        self.assertEqual(self.step(snap(silent(way(answers=False)))), [])
        self.assertIsNone(self.pair().exit)
        self.assertEqual(kinds(self.answer(node_answer())), [EventKind.DISABLED])

    def test_full_placement_clears_an_earlier_partial_refusal(self):
        self.hold(way())
        self.answer(node_answer(reserve=(EXIT,), reserve_skipped=("static_balance",)))
        self.assertEqual(self.pair().exit_refused, "static_balance")
        self.assertEqual(self.answer(node_answer(reserve=(EXIT,)), advance=60), [])
        self.assertIsNone(self.pair().exit_refused)

    def test_return_forgets_everything_about_the_reserve(self):
        self.switch()
        self.step(snap(silent(way(answers=False), way("10.0.0.114"))))
        self.answer(node_answer(reserve=("10.0.0.114",), reserve_skipped=("static_balance",)))
        self.tracker.release(RELAY, TARGET, self.now)
        pair = self.pair()
        self.assertEqual((pair.exit, pair.exit_active, pair.exit_reported, pair.exit_dead, pair.exit_refused),
                         (None, False, None, {}, None))

    def test_gap_in_data_restarts_the_wait_of_a_dead_reserve(self):
        self.switch()
        self.step(snap(silent(way(answers=False))))
        self.step(snap(silent(way())))
        self.step(snap(silent(way())), advance=POLICY.calm_sec - 120)
        self.step(advance=120)
        self.step(snap(silent(way())))
        self.assertEqual(self.pair().exit_dead, {EXIT: self.now})


class ReserveExitRelayTroubleTests(TrackerTestCase):
    IPS = [f"10.0.0.{n}" for n in range(5, 9)]

    def step(self, *snapshots, **kwargs):
        return super().step(*snapshots, **{"policy": RESERVE_POLICY, **kwargs})

    def relay(self, *ways, checks=3):
        return snap(*(silent(*ways, checks=checks, ip=ip) for ip in self.IPS))

    def test_blocked_exit_address_moves_every_server_while_the_relay_is_paused(self):
        self.step(self.relay(way(checks=1)))                      # запасной ещё не подтверждён
        self.step(self.relay(way()), advance=POLICY.sustained_sec)
        self.assertIn(RELAY, self.tracker.paused_relays())
        self.assertEqual({self.tracker.exit_for(RELAY, f"{ip}:443") for ip in self.IPS}, {EXIT})
        self.step(self.relay(way()))                              # пауза не закрывает пару, ждущую ноду
        self.assertEqual(self.state(RELAY, f"{self.IPS[0]}:443"), PairState.PENDING)

    def test_pause_still_holds_servers_that_have_no_reserve(self):
        self.step(self.relay())
        self.step(self.relay(), advance=POLICY.sustained_sec)
        self.assertEqual(self.tracker.pairs, {})

    def test_servers_on_the_reserve_do_not_pause_the_relay(self):
        self.step(self.relay(way()))
        self.step(self.relay(way()), advance=POLICY.sustained_sec)
        for ip in self.IPS:
            self.answer(node_answer(target=f"{ip}:443", reserve=(EXIT,)))
        self.step(self.relay(way(active=True)), advance=POLICY.sustained_sec)
        self.assertEqual(self.tracker.paused_relays(), {})

    def test_servers_on_the_reserve_stay_out_of_the_bad_share_without_a_fit_reserve(self):
        # Сервер уже на запасном: потери до запасного или пропавший из замера список его не делают плохим
        for ways in ((), (way(loss=30.0, active=True),)):
            with self.subTest(ways=ways):
                self.setUp()
                self.step(self.relay(way()))
                self.step(self.relay(way()), advance=POLICY.sustained_sec)
                for ip in self.IPS:
                    self.answer(node_answer(target=f"{ip}:443", reserve=(EXIT,)))
                self.step(self.relay(*ways), advance=POLICY.sustained_sec)
                self.assertEqual(self.tracker.paused_relays(), {})
                self.assertEqual(len(self.tracker.reserve_pairs()), len(self.IPS))

    def test_pair_disabled_for_loss_is_switched_during_the_pause(self):
        others = [f"10.0.0.{n}" for n in range(6, 10)]
        lossy = snap(reading(60.0), *(reading(ip=ip) for ip in others))
        self.step(lossy)
        self.step(lossy, advance=POLICY.sustained_sec)
        self.answer(node_answer())
        trouble = snap(silent(way()), *(silent(ip=ip) for ip in others[:3]), reading(ip=others[3]))
        self.step(trouble)
        self.step(trouble, advance=POLICY.sustained_sec)
        self.assertIn(RELAY, self.tracker.paused_relays())
        pair = self.tracker.pairs[(RELAY, TARGET)]
        self.assertEqual((pair.exit, pair.reason_kind), (EXIT, ReasonKind.NO_REPLY))

    def test_pause_keeps_a_pair_waiting_for_the_node_with_its_exit(self):
        target = f"{self.IPS[0]}:443"
        self.step(self.relay(way(checks=1)))
        self.step(self.relay(way()), advance=POLICY.sustained_sec)
        self.answer(NodeFailure.OFFLINE)
        self.step(self.relay(), advance=60)                       # в замере нет списка запасных
        self.assertIn(RELAY, self.tracker.paused_relays())
        self.assertEqual((self.state(RELAY, target), self.tracker.exit_for(RELAY, target)), (PairState.BLOCKED, EXIT))

    def test_reserve_data_after_switching_off_does_not_hide_relay_trouble(self):
        # Нода ещё досылает запасные по прежней просьбе, а переводить уже нельзя: беда — как раньше
        self.step(self.relay(way()), policy=POLICY)
        self.assertIn(RELAY, self.tracker.paused_relays())


class ReserveExitObserveTests(TrackerTestCase):
    mode = Mode.OBSERVE

    def test_observe_only_says_it_would_switch(self):
        self.step(snap(silent(way())), policy=RESERVE_POLICY)
        events = self.step(snap(silent(way())), advance=POLICY.sustained_sec, policy=RESERVE_POLICY)
        self.assertEqual([(e.kind, e.exit, e.observe) for e in events], [(EventKind.SWITCHED, EXIT, True)])
        self.assertEqual(self.state(), PairState.WOULD_DISABLE)


class RegistryDownsTests(unittest.TestCase):
    def test_probe_verdict_is_parsed_and_a_silent_server_counts_as_lost(self):
        def entry(**extra) -> dict:
            return {"ip": IP, "port": 443, "loss_pct": 3.0, "rtt_ms": 40.0, "samples": 60, **extra}

        readings = parse_readings({"loss_probe": [
            entry(answers=True), entry(answers=False), entry(answers=None), entry(), entry(answers="no"),
        ]})
        self.assertEqual([r.answers for r in readings], [True, False, None, None, None])
        # Подключения доходят, а сервер клиенту не отвечает: для алерта и страницы он не работает
        self.assertEqual([r.loss_pct for r in readings], [3.0, 100.0, 3.0, 3.0, 3.0])
    def test_downs_are_parsed_from_node_metrics(self):
        metrics = {"loss_probe": [
            {"ip": IP, "port": 443, "loss_pct": 1.0, "rtt_ms": 40.0, "samples": 60, "downs": 4},
            {"ip": "10.0.0.6", "port": 443, "loss_pct": 1.0, "rtt_ms": 40.0, "samples": 60, "downs": None},
            {"ip": "10.0.0.7", "port": 443, "loss_pct": 1.0, "rtt_ms": 40.0, "samples": 60},
        ]}
        self.assertEqual([r.downs for r in parse_readings(metrics)], [4, None, None])

    def test_stalled_is_parsed_from_node_metrics(self):
        def entry(**extra) -> dict:
            return {"ip": IP, "port": 443, "loss_pct": 1.0, "rtt_ms": 40.0, "samples": 60, **extra}

        # Нода старой версии поля не шлёт; не булево значение — не вердикт
        metrics = {"loss_probe": [
            entry(stalled=True), entry(stalled=False), entry(stalled=None), entry(), entry(stalled="yes"),
        ]}
        self.assertEqual([r.stalled for r in parse_readings(metrics)], [True, False, None, None, None])


class VoterTests(TrackerTestCase):
    """Кто вправе голосовать за «адрес умер»: только релей, который сам мог бы его отключить."""

    def test_voters_are_relays_that_considered_the_target(self):
        self.step(
            snap(reading(), relay_id=1),
            snap(reading(), relay_id=2),
            # Цель DNAT: в HAProxy релея адреса нет, отключить его нечем
            snap(reading(downs=None), relay_id=3),
            snap(reading(samples=MIN_SAMPLES - 1), relay_id=4),
            exempt=Exemptions(server_ids=frozenset({2})),
        )
        self.assertEqual(self.tracker.voters, {TARGET: {1}})

    def test_paused_relay_does_not_vote(self):
        ips = [f"10.0.1.{index}" for index in range(4)]
        self.step(
            snap(*(reading(loss=80.0, ip=ip) for ip in ips), relay_id=1),
            snap(*(reading(ip=ip) for ip in ips), relay_id=2),
        )
        self.assertIn(1, self.tracker.paused_relays())
        self.assertEqual({relay for relays in self.tracker.voters.values() for relay in relays}, {2})

    def test_voters_follow_the_latest_cycle(self):
        self.step(snap(reading()))
        self.step(snap(reading(ip="10.0.0.6")))
        self.assertEqual(self.tracker.voters, {"10.0.0.6:443": {RELAY}})


if __name__ == "__main__":
    unittest.main()
