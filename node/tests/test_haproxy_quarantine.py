"""Tests for taking backend addresses out of HAProxy balancing (services/haproxy_quarantine).

Runnable with plain stdlib:  python -m unittest discover -s node/tests

Панель присылает адреса, до которых релей не доходит, нода переводит их серверы
в обслуживание. Цена ошибки двойная: правило, оставшееся без серверов, отрезает
всех клиентов, а сервер, который забыли вернуть, простаивает навсегда.
"""

import asyncio
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Optional
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services import haproxy_quarantine as quarantine_module  # noqa: E402
from app.services import haproxy_quarantine_reserve as reserve_module  # noqa: E402
from app.services.haproxy_quarantine import Quarantine, ReserveRow, ReserveSkipped, SkipReason  # noqa: E402
from app.services.haproxy_reserve_rows import AddFailure  # noqa: E402
from app.services.haproxy_runtime_weights import SocketPermissionError  # noqa: E402

LB = "backend_tcp_lb"
OTHER = "backend_tcp_other"
A = ("10.0.0.1", 443)
B = ("10.0.0.2", 443)
C = ("10.0.0.3", 443)
TTL = 180
EXIT = "10.0.0.113"
RSV = f"srv1_rsv_{EXIT}"
REGISTERED = "New server registered."
STATIC_REFUSAL = "Backend must use a dynamic load balancing to support dynamic servers."
# Сколько тест ждёт круг, прежде чем счесть его вставшим на замке
ROUND_WAIT_SEC = 0.2


def server(name: str, target: tuple[str, int], status: str = "UP", weight: int = 1,
           backup: bool = False, scur: int = 0) -> dict:
    return {"name": name, "status": status, "weight": weight, "backup": backup,
            "addr": f"{target[0]}:{target[1]}", "scur": scur}


class FakeClock:
    def __init__(self):
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now


class FakeHAProxy:
    """Stats socket с памятью: команды меняют статус строк, как это делает HAProxy."""

    def __init__(self, *proxies: tuple[str, list[dict]]):
        self.proxies = [{"name": name, "servers": servers} for name, servers in proxies]
        self.commands: list[str] = []
        self.replies: dict[str, str] = {}
        # Ответ на add server; по имени правила — для правила, которое строку не принимает
        self.add_reply = REGISTERED
        self.add_replies: dict[str, str] = {}
        self.broken: bool = False
        self.reads = 0

    def read(self) -> list[dict]:
        self.reads += 1
        if self.broken:
            raise OSError("stats socket is gone")
        return [{**proxy, "servers": [dict(row) for row in proxy["servers"]]} for proxy in self.proxies]

    def run(self, command: str) -> str:
        if self.broken:
            raise OSError("stats socket is gone")
        self.commands.append(command)
        if command in self.replies:
            return self.replies[command]
        added = re.fullmatch(r"add server (\S+)/(\S+) (\S+)(.*)", command)
        if added:
            return self.add_server(added[1], added[2], added[3], added[4].split())
        backend, name = re.search(r" (\S+)/(\S+)", command).groups()
        row = self.row(backend, name)
        if row is None:
            return "No such server.\n"
        state = re.fullmatch(r"set server \S+ state (maint|ready)", command)
        if state:
            row["status"] = "MAINT" if state[1] == "maint" else "UP"
        weight = re.fullmatch(r"set server \S+ weight (\d+)", command)
        if weight:
            row["weight"] = int(weight[1])
        if command.startswith("shutdown sessions server "):
            row["scur"] = 0
        if command.startswith("del server "):
            return self.del_server(backend, row)
        return "\n"

    def add_server(self, backend: str, name: str, addr: str, options: list[str]) -> str:
        reply = self.add_replies.get(backend, self.add_reply)
        if reply == REGISTERED:
            ip, port = addr.rsplit(":", 1)
            weight = int(options[options.index("weight") + 1]) if "weight" in options else 1
            row = server(name, (ip, int(port)), status="MAINT", weight=weight)
            self.proxy(backend)["servers"].append({**row, "dynamic": True})
        return reply

    def del_server(self, backend: str, row: dict) -> str:
        if row["scur"] > 0:
            return "Server still has connections attached to it, cannot remove it."
        self.proxy(backend)["servers"].remove(row)
        return "Server deleted."

    def proxy(self, backend: str) -> dict:
        return next(p for p in self.proxies if p["name"] == backend)

    def row(self, backend: str, name: str) -> Optional[dict]:
        return next((s for s in self.proxy(backend)["servers"] if s["name"] == name), None)

    def reload(self) -> None:
        """Новый воркер: строк из add server нет, всё, что переводили командами, снова в работе."""
        for proxy in self.proxies:
            proxy["servers"] = [row for row in proxy["servers"] if not row.get("dynamic")]
            for row in proxy["servers"]:
                if row["status"] == "MAINT" and not row.get("disabled_in_config"):
                    row["status"] = "UP"


class QuarantineTestCase(unittest.TestCase):
    config = ""
    local_ips: tuple[str, ...] = ()
    # Сбой чтения адресов ноды — то, что бросает настоящий сборщик
    addresses_error: Optional[OSError] = None
    config_error: Optional[OSError] = None
    # Агент знает, что HAProxy работает с файлом на диске; False — идёт применение или файл правили
    loaded_known = True

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = Path(self._tmp.name) / "haproxy_quarantine.json"
        self.clock = FakeClock()
        self.maint_rows: list[tuple[str, str]] = []
        self.released: list[tuple[str, int]] = []
        self.config_reads = 0
        self.loaded_reads = 0
        # Вход в config_settled() и выход из него: сколько команд HAProxy к этому моменту ушло
        self.settled: list[tuple[str, int]] = []
        self.own_lock_held_on_enter: list[bool] = []
        self.haproxy = self.make_haproxy()
        self.quarantine = self.make_quarantine()

    def make_haproxy(self) -> FakeHAProxy:
        return FakeHAProxy(
            (LB, [server("srv1", A, scur=7), server("srv2", B, scur=5), server("srv3", C, scur=4)]),
        )

    def make_quarantine(self) -> Quarantine:
        return Quarantine(
            self.haproxy.run, self.haproxy.read, self.state_path, clock=self.clock,
            on_maint=self.maint_rows.append, on_release=self.released.append,
            read_config=self.read_config, loaded_config=self.loaded_config, local_ips=self.node_addresses,
            config_settled=self.config_settled,
        )

    @contextmanager
    def config_settled(self) -> Iterator[None]:
        self.settled.append(("enter", len(self.haproxy.commands)))
        self.own_lock_held_on_enter.append(self.quarantine._lock.locked())
        try:
            yield
        finally:
            self.settled.append(("exit", len(self.haproxy.commands)))

    def read_config(self) -> str:
        self.config_reads += 1
        if self.config_error is not None:
            raise self.config_error
        return self.config

    def loaded_config(self) -> Optional[str]:
        self.loaded_reads += 1
        return self.config if self.loaded_known else None

    def node_addresses(self) -> tuple[str, ...]:
        if self.addresses_error is not None:
            raise self.addresses_error
        return self.local_ips

    def apply(self, *targets, share: int = 50, drop: bool = True, dead=(), exits=None):
        # Без exits — вызов, как до запасных строк: он должен работать по-прежнему
        reserve = {} if exits is None else {"exits": exits}
        return self.quarantine.apply(list(targets), TTL, share, drop, frozenset(dead), **reserve)

    def status(self, name: str, backend: str = LB) -> str:
        return self.haproxy.row(backend, name)["status"]


class ApplyTests(QuarantineTestCase):
    def make_haproxy(self) -> FakeHAProxy:
        return FakeHAProxy(
            (LB, [server("srv1", A, scur=7), server("srv1_o2", A, scur=3),
                  server("srv2", B), server("srv2_o2", B), server("srv3", C), server("srv3_o2", C)]),
            (OTHER, [server("srv1", A, scur=2), server("srv9", ("10.0.0.9", 443))]),
        )

    def test_every_row_of_the_address_goes_to_maintenance_and_loses_its_sessions(self):
        [result] = self.apply(A)
        self.assertEqual(self.haproxy.commands, [
            f"set server {LB}/srv1 state maint", f"shutdown sessions server {LB}/srv1",
            f"set server {LB}/srv1_o2 state maint", f"shutdown sessions server {LB}/srv1_o2",
            f"set server {OTHER}/srv1 state maint", f"shutdown sessions server {OTHER}/srv1",
        ])
        self.assertTrue(result.found)
        self.assertEqual((result.ip, result.port), A)
        self.assertEqual(
            [(row.backend, row.server, row.sessions) for row in result.applied],
            [(LB, "srv1", 7), (LB, "srv1_o2", 3), (OTHER, "srv1", 2)],
        )
        self.assertEqual(result.skipped, [])

    def test_sessions_stay_when_drop_is_off(self):
        self.apply(A, drop=False)
        self.assertEqual(self.haproxy.commands, [
            f"set server {LB}/srv1 state maint", f"set server {LB}/srv1_o2 state maint",
            f"set server {OTHER}/srv1 state maint",
        ])

    def test_repeat_sends_no_commands(self):
        self.apply(A)
        sent = len(self.haproxy.commands)
        [result] = self.apply(A)
        self.assertEqual(len(self.haproxy.commands), sent)
        # Строки уже отключены: адрес применён, но переводить в этот раз некого
        self.assertEqual([row.sessions for row in result.applied], [0, 0, 0])

    def test_address_dropped_from_the_list_returns(self):
        self.apply(A)
        self.haproxy.commands.clear()
        self.assertEqual(self.apply(), [])
        self.assertEqual(self.haproxy.commands, [
            f"set server {LB}/srv1 state ready", f"set server {LB}/srv1_o2 state ready",
            f"set server {OTHER}/srv1 state ready",
        ])
        self.assertEqual(self.released, [A])
        self.assertEqual(self.quarantine.quarantined_rows(), frozenset())

    def test_address_without_servers_is_not_found(self):
        [result] = self.apply(("10.9.9.9", 443))
        self.assertFalse(result.found)
        self.assertEqual((result.applied, result.skipped, self.haproxy.commands), ([], [], []))

    def test_duplicate_addresses_are_one(self):
        results = self.apply(A, A)
        self.assertEqual(len(results), 1)

    def test_callback_names_every_row_switched(self):
        self.apply(A)
        self.assertEqual(self.maint_rows, [(LB, "srv1"), (LB, "srv1_o2"), (OTHER, "srv1")])

    def test_quarantined_rows_are_only_ours(self):
        self.haproxy.row(LB, "srv3")["status"] = "MAINT"
        self.apply(A)
        self.assertEqual(
            self.quarantine.quarantined_rows(), frozenset({(LB, "srv1"), (LB, "srv1_o2"), (OTHER, "srv1")}),
        )

    def test_permission_denied_aborts(self):
        self.haproxy.replies[f"set server {LB}/srv1 state maint"] = "Permission denied\n"
        with self.assertRaises(SocketPermissionError):
            self.apply(A)

    def test_haproxy_refusal_is_reported_for_that_backend(self):
        self.haproxy.replies[f"set server {OTHER}/srv1 state maint"] = "No such server.\n"
        [result] = self.apply(A)
        self.assertEqual([row.backend for row in result.applied], [LB, LB])
        self.assertEqual([(s.backend, s.reason) for s in result.skipped], [(OTHER, SkipReason.ERROR)])
        self.assertNotIn((OTHER, "srv1"), self.quarantine.quarantined_rows())

    def test_pass_without_reserve_rows_does_not_read_the_config(self):
        self.apply(A, dead=(A,))
        self.quarantine.reconcile()
        self.assertEqual(self.config_reads, 0)

    def test_dead_socket_changes_nothing(self):
        self.haproxy.broken = True
        with self.assertRaises(OSError):
            self.apply(A)
        self.haproxy.broken = False
        self.quarantine.reconcile()
        self.assertEqual(self.haproxy.commands, [])


class WideRuleTestCase(QuarantineTestCase):
    def wide(self, count: int) -> list[tuple[str, int]]:
        targets = [(f"10.0.1.{i}", 443) for i in range(1, count + 1)]
        self.haproxy = FakeHAProxy((LB, [server(f"srv{i}", t) for i, t in enumerate(targets, 1)]))
        self.quarantine = self.make_quarantine()
        return targets

    def applied(self, results) -> list[bool]:
        return [bool(r.applied) for r in results]


class ShareLimitTests(WideRuleTestCase):
    def test_half_of_ten(self):
        targets = self.wide(10)
        results = self.apply(*targets[:6])
        self.assertEqual(self.applied(results), [True] * 5 + [False])
        self.assertEqual([(s.backend, s.reason) for s in results[5].skipped], [(LB, SkipReason.SHARE_LIMIT)])
        self.assertEqual(self.status("srv6"), "UP")

    def test_one_of_three(self):
        targets = self.wide(3)
        self.assertEqual(self.applied(self.apply(*targets[:2])), [True, False])

    def test_one_of_two(self):
        targets = self.wide(2)
        self.assertEqual(self.applied(self.apply(targets[0])), [True])

    def test_single_server_rule_is_never_touched(self):
        [target] = self.wide(1)
        [result] = self.apply(target)
        self.assertEqual([s.reason for s in result.skipped], [SkipReason.SHARE_LIMIT])
        self.assertEqual(self.haproxy.commands, [])

    def test_share_is_what_the_panel_sent(self):
        targets = self.wide(10)
        self.assertEqual(self.applied(self.apply(*targets[:4], share=30)), [True, True, True, False])

    def test_copies_of_one_address_count_once(self):
        self.haproxy = FakeHAProxy((LB, [
            server("srv1", A), server("srv1_o2", A), server("srv2", B), server("srv2_o2", B),
        ]))
        self.quarantine = self.make_quarantine()
        [result] = self.apply(A)
        self.assertEqual([row.server for row in result.applied], ["srv1", "srv1_o2"])

    def test_limit_is_per_rule(self):
        self.haproxy = FakeHAProxy(
            (LB, [server("srv1", A), server("srv2", B)]),
            (OTHER, [server("srv1", A)]),
        )
        self.quarantine = self.make_quarantine()
        [result] = self.apply(A)
        self.assertEqual([row.backend for row in result.applied], [LB])
        self.assertEqual([(s.backend, s.reason) for s in result.skipped], [(OTHER, SkipReason.SHARE_LIMIT)])

    def test_earlier_address_wins_the_slot(self):
        self.apply(B, A)
        self.assertEqual((self.status("srv1"), self.status("srv2")), ("UP", "MAINT"))

    def test_slot_freed_by_a_returned_address_goes_to_the_next(self):
        self.apply(A, B)
        self.assertEqual((self.status("srv1"), self.status("srv2")), ("MAINT", "UP"))
        self.apply(B)
        self.assertEqual((self.status("srv1"), self.status("srv2")), ("UP", "MAINT"))


class DeadAddressTests(WideRuleTestCase):
    """Адрес, не отвечающий на проверку «как клиент», не работает наверняка: держать
    его в балансировке ради доли живых незачем. Потери и падения бывают у рабочего
    сервера — для них предел доли остаётся."""

    def test_dead_addresses_go_out_beyond_the_share(self):
        targets = self.wide(10)
        results = self.apply(*targets[:8], dead=targets[:8])
        self.assertEqual(self.applied(results), [True] * 8)
        self.assertEqual([self.status(f"srv{i}") for i in (8, 9)], ["MAINT", "UP"])

    def test_rule_with_every_server_dead_is_emptied(self):
        # Правило без серверов сразу отказывает клиенту. С мёртвым сервером в работе
        # клиент получил бы принятое подключение и ждал ответа до своего таймаута
        targets = self.wide(3)
        results = self.apply(*targets, dead=targets)
        self.assertEqual(self.applied(results), [True, True, True])
        self.assertEqual([self.status(f"srv{i}") for i in (1, 2, 3)], ["MAINT"] * 3)

    def test_single_dead_server_goes_out_too(self):
        [target] = self.wide(1)
        [result] = self.apply(target, dead=[target])
        self.assertEqual((bool(result.applied), result.skipped), (True, []))
        self.assertEqual(self.status("srv1"), "MAINT")

    def test_doubtful_server_is_still_never_the_last_to_go(self):
        # Сервер с потерями может оказаться рабочим: при мёртвых соседях он остаётся
        lossy, dead_one, dead_two = self.wide(3)
        results = self.apply(dead_one, dead_two, lossy, share=100, dead=[dead_one, dead_two])
        self.assertEqual(self.applied(results), [True, True, False])
        self.assertEqual([s.reason for s in results[2].skipped], [SkipReason.LAST_SERVER])
        self.assertEqual(self.status("srv1"), "UP")

    def test_dead_server_stays_out_when_its_neighbours_fall(self):
        # Обычный отключённый сервер при упавших соседях возвращается: он лучше, чем
        # ничего. Мёртвый не возвращается — клиентам от него толку нет
        targets = self.wide(3)
        self.apply(targets[0], dead=[targets[0]])
        for name in ("srv2", "srv3"):
            self.haproxy.row(LB, name)["status"] = "DOWN"
        self.haproxy.commands.clear()
        self.quarantine.reconcile()
        self.assertEqual((self.haproxy.commands, self.status("srv1")), ([], "MAINT"))

    def test_dead_addresses_use_up_the_share_of_the_doubtful(self):
        # Пять мёртвых из десяти уже заняли всю долю: адреса с потерями остаются в работе
        targets = self.wide(10)
        results = self.apply(*targets[:7], dead=targets[:5])
        self.assertEqual(self.applied(results), [True] * 5 + [False, False])
        self.assertEqual([s.reason for s in results[5].skipped], [SkipReason.SHARE_LIMIT])

    def test_doubtful_address_takes_the_share_the_dead_left(self):
        targets = self.wide(10)
        results = self.apply(*targets[:6], dead=targets[:3])
        self.assertEqual(self.applied(results), [True] * 5 + [False])

    def test_dead_addresses_take_their_slots_wherever_they_stand_in_the_list(self):
        # Адрес с потерями впереди списка не должен оставить в работе мёртвый вместо себя
        lossy, dead_one, dead_two = self.wide(3)
        results = self.apply(lossy, dead_one, dead_two, dead=[dead_one, dead_two])
        self.assertEqual(self.applied(results), [False, True, True])
        self.assertEqual([s.reason for s in results[0].skipped], [SkipReason.SHARE_LIMIT])
        self.assertEqual([self.status(f"srv{i}") for i in (1, 2, 3)], ["UP", "MAINT", "MAINT"])

    def test_address_that_is_dead_no_more_falls_back_under_the_share(self):
        targets = self.wide(4)
        self.apply(*targets[:3], dead=targets[:3])
        self.assertEqual([self.status(f"srv{i}") for i in (1, 2, 3)], ["MAINT"] * 3)
        self.apply(*targets[:3])
        self.assertEqual([self.status(f"srv{i}") for i in (1, 2, 3)], ["MAINT", "MAINT", "UP"])


class LastServerTests(QuarantineTestCase):
    def pair(self, neighbour: dict) -> None:
        self.haproxy = FakeHAProxy((LB, [server("srv1", A), neighbour]))
        self.quarantine = self.make_quarantine()

    def assert_guarded(self) -> None:
        [result] = self.apply(A)
        self.assertEqual([(s.backend, s.reason) for s in result.skipped], [(LB, SkipReason.LAST_SERVER)])
        self.assertEqual((result.applied, self.haproxy.commands), ([], []))

    def test_down_neighbour_is_no_cover(self):
        self.pair(server("srv2", B, status="DOWN"))
        self.assert_guarded()

    def test_backup_neighbour_is_no_cover(self):
        self.pair(server("srv2", B, backup=True))
        self.assert_guarded()

    def test_zero_weight_neighbour_is_no_cover(self):
        self.pair(server("srv2", B, weight=0))
        self.assert_guarded()

    def test_neighbour_in_manual_maintenance_is_no_cover(self):
        self.pair(server("srv2", B, status="MAINT"))
        self.assert_guarded()

    def test_unchecked_neighbour_is_cover(self):
        self.pair(server("srv2", B, status="no check"))
        self.assertEqual(self.status("srv1"), "UP")
        self.apply(A)
        self.assertEqual(self.status("srv1"), "MAINT")

    def test_neighbour_failing_later_brings_the_server_back(self):
        self.apply(A)
        for name in ("srv2", "srv3"):
            self.haproxy.row(LB, name)["status"] = "DOWN"
        self.haproxy.commands.clear()
        self.quarantine.reconcile()
        self.assertEqual(self.haproxy.commands, [f"set server {LB}/srv1 state ready"])
        # Адрес остаётся в списке панели: поднимется сосед — отключится снова
        self.haproxy.row(LB, "srv2")["status"] = "UP"
        self.quarantine.reconcile()
        self.assertEqual(self.status("srv1"), "MAINT")


class ManualMaintenanceTests(QuarantineTestCase):
    def test_server_disabled_by_hand_is_left_alone(self):
        self.haproxy.row(LB, "srv1")["status"] = "MAINT"
        [result] = self.apply(A)
        self.assertEqual([(s.backend, s.reason) for s in result.skipped], [(LB, SkipReason.MANUAL_MAINT)])
        self.apply()
        self.assertEqual(self.haproxy.commands, [])
        self.assertEqual(self.status("srv1"), "MAINT")


class LeaseTests(QuarantineTestCase):
    def test_silent_panel_means_the_server_returns(self):
        self.apply(A)
        self.clock.now += TTL - 1
        self.quarantine.reconcile()
        self.assertEqual(self.status("srv1"), "MAINT")
        self.clock.now += 1
        self.quarantine.reconcile()
        self.assertEqual(self.status("srv1"), "UP")
        self.assertEqual(self.released, [A])

    def test_repeat_extends_the_lease(self):
        self.apply(A)
        self.clock.now += 100
        self.apply(A)
        self.clock.now += 100
        self.quarantine.reconcile()
        self.assertEqual(self.status("srv1"), "MAINT")

    def test_return_is_retried_after_a_dead_socket(self):
        self.apply(A)
        self.clock.now += TTL
        self.haproxy.broken = True
        with self.assertRaises(OSError):
            self.quarantine.reconcile()
        self.haproxy.broken = False
        self.quarantine.reconcile()
        self.assertEqual(self.status("srv1"), "UP")

    def test_idle_manager_does_not_touch_the_socket(self):
        self.quarantine.reconcile()
        self.assertEqual(self.haproxy.reads, 0)

    def test_row_removed_from_config_is_forgotten(self):
        self.apply(A)
        self.haproxy.proxies[0]["servers"] = [s for s in self.haproxy.proxies[0]["servers"] if s["name"] != "srv1"]
        self.haproxy.commands.clear()
        self.apply()
        self.assertEqual(self.haproxy.commands, [])
        self.assertEqual(self.quarantine.quarantined_rows(), frozenset())


class RemovedFromConfigTests(QuarantineTestCase):
    """Сервера, которого автоотключение держит в обслуживании, нет в конфиге на диске: правка через
    сокет его убрала или идёт применение, которое ещё может откатиться. В работу строка не
    возвращается, но остаётся за автоотключением: из HAProxy её уберёт круг удалённых строк или
    reload, а если сервер вернётся в файл, его вернёт следующий круг."""
    config = f"backend {LB}\n    server srv1 10.0.0.1:443\n    server srv2 10.0.0.2:443\n    server srv3 10.0.0.3:443\n"

    def remove_from_the_config(self, name: str):
        self.config = "".join(line for line in self.config.splitlines(keepends=True) if f" {name} " not in line)

    def stored_owned(self) -> list[tuple[str, str]]:
        return [(item["backend"], item["server"])
                for item in json.loads(self.state_path.read_text(encoding="utf-8"))["owned"]]

    def assert_held_in_maintenance(self):
        self.assertEqual(self.haproxy.commands, [])
        self.assertEqual(self.status("srv1"), "MAINT")
        self.assertEqual(self.quarantine.quarantined_rows(), frozenset({(LB, "srv1")}))
        self.assertEqual(self.stored_owned(), [(LB, "srv1")])

    def test_row_dropped_from_the_list_is_held_not_returned(self):
        self.apply(A)
        self.remove_from_the_config("srv1")
        self.haproxy.commands.clear()
        self.apply()
        self.assert_held_in_maintenance()

    def test_row_whose_lease_ran_out_is_held_not_returned(self):
        self.apply(A)
        self.remove_from_the_config("srv1")
        self.haproxy.commands.clear()
        self.clock.now += TTL
        self.quarantine.reconcile()
        self.assert_held_in_maintenance()

    def test_held_row_is_dropped_once_haproxy_deletes_it(self):
        self.apply(A)
        self.remove_from_the_config("srv1")
        self.apply()
        self.haproxy.run(f"del server {LB}/srv1")
        self.quarantine.reconcile()
        self.assertEqual((self.quarantine.quarantined_rows(), self.stored_owned()), (frozenset(), []))

    def test_held_row_returns_once_it_is_back_in_the_config(self):
        # Применение откатилось: сервер снова в файле
        self.apply(A)
        written = self.config
        self.remove_from_the_config("srv1")
        self.apply()
        self.config = written
        self.quarantine.reconcile()
        self.assertEqual(self.haproxy.commands[-1], f"set server {LB}/srv1 state ready")
        self.assertEqual((self.status("srv1"), self.quarantine.quarantined_rows()), ("UP", frozenset()))

    def test_held_row_is_not_returned_whatever_the_loaded_config(self):
        self.apply(A)
        self.remove_from_the_config("srv1")
        self.loaded_known = False
        self.haproxy.commands.clear()
        self.apply()
        self.assert_held_in_maintenance()

    def test_row_still_in_the_config_returns(self):
        self.apply(A)
        self.haproxy.commands.clear()
        self.apply()
        self.assertEqual(self.haproxy.commands, [f"set server {LB}/srv1 state ready"])
        self.assertEqual(self.status("srv1"), "UP")

    def test_unreadable_config_returns_nothing_this_round(self):
        self.apply(A)
        self.haproxy.commands.clear()
        self.config_error = OSError("haproxy.cfg is unreadable")
        with self.assertLogs(quarantine_module.logger, level="WARNING"):
            self.apply()
        self.assertEqual((self.haproxy.commands, self.status("srv1")), ([], "MAINT"))
        self.assertEqual(self.quarantine.quarantined_rows(), frozenset({(LB, "srv1")}))
        self.config_error = None
        self.quarantine.reconcile()
        self.assertEqual(self.status("srv1"), "UP")
        self.assertEqual(self.quarantine.quarantined_rows(), frozenset())

    def test_config_is_read_once_per_round(self):
        self.apply(A, B, share=100)
        self.config_reads = 0
        self.apply()
        self.assertEqual(self.config_reads, 1)
        self.assertEqual((self.status("srv1"), self.status("srv2")), ("UP", "UP"))

    def test_round_that_returns_nothing_does_not_read_the_config(self):
        self.apply(A)
        self.quarantine.reconcile()
        self.apply(A)
        self.assertEqual((self.config_reads, self.loaded_reads), (0, 0))


class SettledConfigTests(QuarantineTestCase):
    """Проход целиком внутри config_settled(): пока менеджер меняет конфиг, круг команд не шлёт."""

    def test_apply_and_reconcile_send_commands_only_inside(self):
        self.apply(A)
        self.clock.now += TTL
        self.quarantine.reconcile()
        self.assertEqual(self.settled, [("enter", 0), ("exit", 2), ("enter", 2), ("exit", 3)])
        self.assertEqual(self.haproxy.commands[-1], f"set server {LB}/srv1 state ready")
        # Порядок замков один на всех: сначала менеджера, потом свой — встречный порядок сцепил бы потоки
        self.assertEqual(self.own_lock_held_on_enter, [False, False])

    def test_idle_round_does_not_enter_it(self):
        self.quarantine.reconcile()
        self.apply(A)
        self.apply()
        self.settled.clear()
        self.quarantine.reconcile()
        self.assertEqual(self.settled, [])

    def test_idle_round_does_not_wait_for_a_config_change(self):
        # Применение держит замок до конца своих таймаутов, а пустой круг занимал бы поток пула
        change = threading.RLock()

        @contextmanager
        def config_settled() -> Iterator[None]:
            with change:
                yield

        idle = Quarantine(self.haproxy.run, self.haproxy.read, self.state_path, clock=self.clock,
                          config_settled=config_settled)
        with change:
            round_ = threading.Thread(target=idle.reconcile, daemon=True)
            round_.start()
            round_.join(ROUND_WAIT_SEC)
            waiting = round_.is_alive()
        round_.join(5)
        self.assertFalse(waiting)

    def test_failed_pass_leaves_it(self):
        self.apply(A)
        self.haproxy.broken = True
        with self.assertRaises(OSError):
            self.quarantine.reconcile()
        with self.assertRaises(OSError):
            self.apply(B)
        self.assertEqual(self.settled[-4:], [("enter", 2), ("exit", 2), ("enter", 2), ("exit", 2)])


class ReloadTests(QuarantineTestCase):
    def test_new_worker_gets_the_maintenance_again(self):
        self.apply(A)
        self.haproxy.reload()
        self.haproxy.row(LB, "srv1")["scur"] = 2
        self.haproxy.commands.clear()
        self.quarantine.reconcile()
        self.assertEqual(self.haproxy.commands, [
            f"set server {LB}/srv1 state maint", f"shutdown sessions server {LB}/srv1",
        ])

    def test_server_disabled_in_config_survives_our_release(self):
        row = self.haproxy.row(LB, "srv3")
        row["status"], row["disabled_in_config"] = "MAINT", True
        self.apply(A)
        self.haproxy.reload()
        self.quarantine.reconcile()
        self.apply()
        self.assertEqual(self.status("srv3"), "MAINT")
        self.assertNotIn(f"set server {LB}/srv3 state ready", self.haproxy.commands)


class HungSocketTests(QuarantineTestCase):
    def test_stats_page_does_not_wait_for_a_hung_socket(self):
        # quarantined_rows() зовётся из цикла событий агента при каждом запросе статистики
        self.apply(A)
        entered, release = threading.Event(), threading.Event()

        def slow_read() -> list[dict]:
            entered.set()
            release.wait(5)
            return self.haproxy.read()

        hung = Quarantine(self.haproxy.run, slow_read, self.state_path, clock=self.clock)
        worker = threading.Thread(target=hung.reconcile)
        worker.start()
        entered.wait(5)
        started = time.monotonic()
        rows = hung.quarantined_rows()
        waited = time.monotonic() - started
        release.set()
        worker.join(5)
        self.assertEqual(rows, frozenset({(LB, "srv1")}))
        self.assertLess(waited, 1.0)


class BackgroundLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_unexpected_error_does_not_stop_the_rounds(self):
        # Умерший круг — это серверы, которые никто не вернёт по сроку
        with tempfile.TemporaryDirectory() as folder:
            quarantine = Quarantine(lambda command: "\n", lambda: [], Path(folder) / "state.json")
            rounds = []

            def reconcile() -> None:
                rounds.append(len(rounds))
                if len(rounds) == 1:
                    raise ValueError("unexpected")

            quarantine.reconcile = reconcile
            with mock.patch.object(quarantine_module, "RECONCILE_SECONDS", 0.01),                  self.assertLogs(quarantine_module.logger, level="ERROR"):
                await quarantine.start()
                await asyncio.sleep(0.3)
                await quarantine.stop()
        self.assertGreater(len(rounds), 1)


class RestartTests(QuarantineTestCase):
    def test_restarted_agent_still_returns_the_server(self):
        self.apply(A)
        self.quarantine = self.make_quarantine()
        self.assertEqual(self.quarantine.quarantined_rows(), frozenset({(LB, "srv1")}))
        self.clock.now += TTL
        self.quarantine.reconcile()
        self.assertEqual(self.status("srv1"), "UP")

    def test_restarted_agent_keeps_the_panel_settings(self):
        self.apply(A, drop=False)
        self.quarantine = self.make_quarantine()
        self.haproxy.reload()
        self.haproxy.commands.clear()
        self.quarantine.reconcile()
        self.assertEqual(self.haproxy.commands, [f"set server {LB}/srv1 state maint"])

    def test_restarted_agent_remembers_which_addresses_are_dead(self):
        # Из трёх адресов по доле выводится один; оба мёртвых должны остаться вне балансировки
        self.apply(A, B, dead=[A, B])
        self.quarantine = self.make_quarantine()
        self.haproxy.reload()
        self.quarantine.reconcile()
        self.assertEqual((self.status("srv1"), self.status("srv2")), ("MAINT", "MAINT"))

    def test_state_file_of_an_agent_without_dead_marks_is_read(self):
        self.apply(A)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        for lease in state["leases"]:
            lease.pop("dead", None)
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        self.quarantine = self.make_quarantine()
        self.assertEqual(self.quarantine.quarantined_rows(), frozenset({(LB, "srv1")}))
        self.clock.now += TTL
        self.quarantine.reconcile()
        self.assertEqual(self.status("srv1"), "UP")

    def test_restart_does_not_adopt_a_manual_maintenance(self):
        self.haproxy.row(LB, "srv2")["status"] = "MAINT"
        self.apply(A)
        self.quarantine = self.make_quarantine()
        self.assertNotIn((LB, "srv2"), self.quarantine.quarantined_rows())

    def test_broken_state_file_is_an_empty_state(self):
        self.state_path.write_text("{not json", encoding="utf-8")
        with self.assertLogs("app.services.haproxy_quarantine", level="ERROR"):
            quarantine = self.make_quarantine()
        self.assertEqual(quarantine.quarantined_rows(), frozenset())
        quarantine.reconcile()
        self.assertEqual(self.haproxy.reads, 0)

    def test_state_file_of_another_shape_is_an_empty_state(self):
        self.state_path.write_text('{"leases": [{"ip": "10.0.0.1"}], "owned": "x"}', encoding="utf-8")
        with self.assertLogs("app.services.haproxy_quarantine", level="ERROR"):
            quarantine = self.make_quarantine()
        self.assertEqual(quarantine.quarantined_rows(), frozenset())


class ReserveExitTests(QuarantineTestCase):
    """LB: srv1 → A, srv2 → B."""
    config = (f"backend {LB}\n    server srv1 10.0.0.1:443 check inter 5s fall 3 rise 2 source 10.0.0.97\n"
              f"    server srv2 10.0.0.2:443 check\n")
    local_ips = ("10.0.0.97", EXIT, "10.0.0.114")

    def make_haproxy(self) -> FakeHAProxy:
        return FakeHAProxy((LB, [server("srv1", A, scur=7), server("srv2", B, scur=5)]))

    def switch(self, **kwargs):
        return self.apply(A, dead=(A,), exits={A: EXIT}, **kwargs)

    def test_reserve_row_is_ready_before_the_main_row_leaves(self):
        result = self.switch()[0]
        self.assertEqual(self.haproxy.commands, [
            f"add server {LB}/{RSV} 10.0.0.1:443 check inter 5s fall 3 rise 2 source {EXIT}",
            f"enable health {LB}/{RSV}",
            f"set server {LB}/{RSV} weight 1",
            f"set server {LB}/{RSV} state ready",
            f"set server {LB}/srv1 state maint",
            f"shutdown sessions server {LB}/srv1",
        ])
        self.assertEqual(result.reserve, [ReserveRow(LB, RSV, EXIT)])
        self.assertEqual(self.quarantine.reserve_exits(), {A: EXIT})

    def test_address_missing_on_the_node_is_not_tried(self):
        self.local_ips = ("10.0.0.97",)
        result = self.switch()[0]
        self.assertEqual(result.reserve_skipped, [ReserveSkipped(LB, AddFailure.NO_ADDRESS)])
        self.assertFalse(any(c.startswith("add server") for c in self.haproxy.commands))
        self.assertEqual(self.status("srv1"), "MAINT")

    def test_haproxy_refusal_is_reported_and_the_server_is_still_disabled(self):
        self.haproxy.add_reply = STATIC_REFUSAL
        with self.assertLogs(reserve_module.logger, level="WARNING"):
            result = self.switch()[0]
        self.assertEqual(result.reserve_skipped, [ReserveSkipped(LB, AddFailure.STATIC_BALANCE)])
        self.assertEqual((result.reserve, self.status("srv1")), ([], "MAINT"))

    def test_refused_row_is_retried_by_the_panel_not_by_the_round(self):
        self.haproxy.add_reply = STATIC_REFUSAL
        with self.assertLogs(reserve_module.logger, level="WARNING"):
            self.switch()
        self.haproxy.commands.clear()
        self.quarantine.reconcile()
        self.assertEqual(self.haproxy.commands, [])
        result = self.switch()[0]
        self.assertTrue(any(c.startswith(f"add server {LB}/{RSV} ") for c in self.haproxy.commands))
        self.assertEqual(result.reserve_skipped, [ReserveSkipped(LB, AddFailure.STATIC_BALANCE)])

    def test_repeated_refusal_is_logged_once(self):
        self.haproxy.add_reply = STATIC_REFUSAL
        with self.assertLogs(reserve_module.logger, level="WARNING") as logs:
            self.switch()
        self.assertEqual(len(logs.records), 1)
        with self.assertNoLogs(reserve_module.logger, level="WARNING"):
            self.quarantine.reconcile()
            self.switch()

    def test_server_missing_from_the_config_on_disk_is_an_error(self):
        self.config = f"backend {LB}\n    server srv2 10.0.0.2:443 check\n"
        with self.assertLogs(reserve_module.logger, level="WARNING"):
            result = self.switch()[0]
        self.assertEqual(result.reserve_skipped, [ReserveSkipped(LB, AddFailure.ERROR)])
        self.assertEqual(self.status("srv1"), "MAINT")

    def test_reserve_row_that_did_not_come_up_is_removed(self):
        self.haproxy.replies[f"set server {LB}/{RSV} state ready"] = "No such server.\n"
        with self.assertLogs(reserve_module.logger, level="WARNING"):
            result = self.switch()[0]
        self.assertEqual((result.reserve, result.reserve_skipped), ([], [ReserveSkipped(LB, AddFailure.ERROR)]))
        self.assertIsNone(self.haproxy.row(LB, RSV))
        self.assertEqual(self.quarantine.reserve_exits(), {})

    def test_weight_of_the_main_row_is_copied(self):
        self.haproxy.row(LB, "srv1")["weight"] = 7
        self.switch()
        self.assertIn(f"set server {LB}/{RSV} weight 7", self.haproxy.commands)

    def test_second_apply_adds_nothing(self):
        self.switch()
        self.haproxy.commands.clear()
        self.switch()
        self.assertEqual(self.haproxy.commands, [])

    def test_return_leaves_sessions_on_the_reserve_row_alone(self):
        self.switch()
        self.haproxy.row(LB, RSV)["scur"] = 2
        self.haproxy.commands.clear()
        self.apply()
        self.assertEqual(self.haproxy.commands, [
            f"set server {LB}/srv1 state ready", f"set server {LB}/{RSV} state maint", f"del server {LB}/{RSV}",
        ])
        self.assertEqual(self.status(RSV), "MAINT")          # del отказал: соединения живы
        self.haproxy.row(LB, RSV)["scur"] = 0
        self.quarantine.reconcile()
        self.assertIsNone(self.haproxy.row(LB, RSV))
        self.assertEqual(self.quarantine.reserve_exits(), {})

    def test_row_waiting_for_deletion_survives_an_agent_restart(self):
        self.switch()
        self.haproxy.row(LB, RSV)["scur"] = 2
        self.apply()
        self.quarantine = self.make_quarantine()
        self.haproxy.row(LB, RSV)["scur"] = 0
        self.quarantine.reconcile()
        self.assertIsNone(self.haproxy.row(LB, RSV))

    def test_changed_exit_closes_sessions_on_the_old_reserve_row(self):
        self.switch()
        self.haproxy.commands.clear()
        self.apply(A, dead=(A,), exits={A: "10.0.0.114"})
        self.assertIn(f"shutdown sessions server {LB}/{RSV}", self.haproxy.commands)
        self.assertEqual(self.status("srv1_rsv_10.0.0.114"), "UP")
        self.assertEqual(self.quarantine.reserve_exits(), {A: "10.0.0.114"})

    def test_withdrawn_exit_closes_the_reserve_row_and_keeps_the_server_disabled(self):
        self.switch()
        self.apply(A, dead=(A,))
        self.assertIn(f"shutdown sessions server {LB}/{RSV}", self.haproxy.commands)
        self.assertEqual(self.status("srv1"), "MAINT")

    def test_server_returned_by_the_guard_keeps_the_sessions_of_its_reserve_row(self):
        # Панель сняла dead и exit, адрес остался в списке (потери): единственный сервер правила
        # предохранитель возвращает, и клиенты на запасной строке доживают сами
        self.haproxy = FakeHAProxy((LB, [server("srv1", A, scur=7)]))
        self.quarantine = self.make_quarantine()
        self.switch()
        self.haproxy.row(LB, RSV)["scur"] = 2
        self.haproxy.commands.clear()
        [result] = self.apply(A)
        self.assertEqual([s.reason for s in result.skipped], [SkipReason.SHARE_LIMIT])
        self.assertNotIn(f"shutdown sessions server {LB}/{RSV}", self.haproxy.commands)
        self.assertEqual((self.status("srv1"), self.status(RSV)), ("UP", "MAINT"))

    def test_reserve_row_follows_the_main_row_to_its_new_address(self):
        # Сервер задан доменом: DNS перевёл основную на другой адрес, и тот тоже мёртв с того же выхода
        moved = ("10.0.0.9", 443)
        self.switch()
        self.haproxy.row(LB, "srv1")["addr"] = "10.0.0.9:443"
        [result] = self.apply(moved, dead=(moved,), exits={moved: EXIT})
        self.assertEqual(result.reserve, [ReserveRow(LB, RSV, EXIT)])
        self.assertEqual((self.haproxy.row(LB, RSV)["addr"], self.status(RSV)), ("10.0.0.9:443", "UP"))
        self.assertEqual(self.quarantine.reserve_exits(), {moved: EXIT})

    def test_unreadable_node_addresses_leave_the_working_reserve_row_alone(self):
        self.switch()
        self.haproxy.row(LB, RSV)["scur"] = 2
        self.haproxy.commands.clear()
        self.addresses_error = OSError("netlink is gone")
        with self.assertLogs(reserve_module.logger, level="WARNING"):
            [result] = self.switch()
        with self.assertNoLogs(reserve_module.logger, level="WARNING"):
            self.quarantine.reconcile()
        self.assertEqual(self.haproxy.commands, [])
        self.assertEqual((result.reserve, result.reserve_skipped), ([ReserveRow(LB, RSV, EXIT)], []))
        self.assertEqual((self.status(RSV), self.haproxy.row(LB, RSV)["scur"]), ("UP", 2))
        self.assertEqual(self.quarantine.reserve_exits(), {A: EXIT})

    def test_unreadable_node_addresses_postpone_a_new_reserve_row(self):
        self.addresses_error = OSError("netlink is gone")
        with self.assertLogs(reserve_module.logger, level="WARNING"):
            [result] = self.switch()
        self.assertEqual(result.reserve_skipped, [ReserveSkipped(LB, AddFailure.ERROR)])
        self.assertFalse(any(c.startswith("add server") for c in self.haproxy.commands))
        self.assertEqual(self.status("srv1"), "MAINT")
        # Это не отказ HAProxy: строку ставит уже круг, а не только следующий запрос панели
        self.addresses_error = None
        self.quarantine.reconcile()
        self.assertEqual(self.status(RSV), "UP")

    def test_empty_list_of_node_addresses_is_an_unread_list(self):
        # Сборщик глотает сбой чтения /proc/net/dev и отдаёт пустой список: у релея с запасной
        # строкой свой адрес есть всегда, так что пустой список — тот же сбой, а не «адреса нет»
        self.switch()
        self.haproxy.row(LB, RSV)["scur"] = 2
        self.haproxy.commands.clear()
        self.local_ips = ()
        with self.assertLogs(reserve_module.logger, level="WARNING"):
            [result] = self.switch()
        with self.assertNoLogs(reserve_module.logger, level="WARNING"):
            self.quarantine.reconcile()
        self.assertEqual(self.haproxy.commands, [])
        self.assertEqual((result.reserve, result.reserve_skipped), ([ReserveRow(LB, RSV, EXIT)], []))
        self.assertEqual((self.status(RSV), self.haproxy.row(LB, RSV)["scur"]), ("UP", 2))

    def test_empty_list_of_node_addresses_postpones_a_new_reserve_row(self):
        self.local_ips = ()
        with self.assertLogs(reserve_module.logger, level="WARNING"):
            [result] = self.switch()
        self.assertEqual(result.reserve_skipped, [ReserveSkipped(LB, AddFailure.ERROR)])
        self.assertFalse(any(c.startswith("add server") for c in self.haproxy.commands))
        self.local_ips = ("10.0.0.97", EXIT)
        self.quarantine.reconcile()
        self.assertEqual(self.status(RSV), "UP")

    def test_reload_brings_the_reserve_row_back(self):
        self.switch()
        self.haproxy.reload()
        self.haproxy.commands.clear()
        self.quarantine.reconcile()
        self.assertEqual((self.status(RSV), self.status("srv1")), ("UP", "MAINT"))

    def test_ttl_expiry_returns_to_the_main_row(self):
        self.switch()
        self.clock.now += TTL + 1
        self.quarantine.reconcile()
        self.assertEqual(self.status("srv1"), "UP")
        self.assertIsNone(self.haproxy.row(LB, RSV))

    def test_reserve_row_is_a_live_server_for_other_addresses(self):
        self.switch()
        result = self.apply(A, B, dead=(A,), exits={A: EXIT}, share=100)[1]
        self.assertEqual(result.skipped, [])                 # не last_server: запасная строка в работе

    def test_reserve_row_leaving_in_this_pass_is_no_cover(self):
        # Запасную строку A убирает этот же проход: вывод B оставил бы правило без серверов
        self.switch()
        result = self.apply(A, B, dead=(A,), share=100)[1]
        self.assertEqual([(s.backend, s.reason) for s in result.skipped], [(LB, SkipReason.LAST_SERVER)])
        self.assertEqual(self.status("srv2"), "UP")

    def test_reserve_row_is_not_disabled_as_a_row_of_its_address(self):
        self.switch()
        self.switch()
        self.assertEqual(self.status(RSV), "UP")

    def test_no_reserve_row_for_a_server_someone_switched_off(self):
        self.haproxy.row(LB, "srv1")["status"] = "MAINT"
        result = self.switch()[0]
        self.assertEqual((result.reserve, result.reserve_skipped), ([], []))
        self.assertFalse(any(c.startswith("add server") for c in self.haproxy.commands))

    def test_reserve_row_of_a_server_removed_from_the_config_is_withdrawn(self):
        self.switch()
        self.haproxy.row(LB, RSV)["scur"] = 2
        self.config = f"backend {LB}\n    server srv2 10.0.0.2:443 check\n"
        self.quarantine.reconcile()
        self.assertIsNone(self.haproxy.row(LB, RSV))
        self.assertEqual(self.quarantine.reserve_exits(), {})
        self.haproxy.commands.clear()
        with self.assertNoLogs(reserve_module.logger, level="WARNING"):
            self.quarantine.reconcile()
            [result] = self.switch()
        self.assertFalse(any(c.startswith("add server") for c in self.haproxy.commands))
        self.assertEqual((result.reserve, result.reserve_skipped), ([], []))
        self.assertEqual(self.status("srv1"), "MAINT")

    def test_reserve_row_stays_while_the_loaded_config_is_unknown(self):
        # Файл без сервера может быть ещё не проверенным применением: снятая строка — это оборванные сессии
        self.switch()
        self.config = f"backend {LB}\n    server srv2 10.0.0.2:443 check\n"
        self.loaded_known = False
        self.haproxy.commands.clear()
        self.quarantine.reconcile()
        self.assertEqual((self.status(RSV), self.haproxy.commands), ("UP", []))
        self.assertEqual(self.quarantine.reserve_exits(), {A: EXIT})
        self.loaded_known = True
        self.quarantine.reconcile()
        self.assertIsNone(self.haproxy.row(LB, RSV))

    def test_unreadable_config_withdraws_nothing(self):
        self.switch()
        self.haproxy.commands.clear()
        self.config_error = OSError("haproxy.cfg is unreadable")
        with self.assertRaises(OSError):
            self.quarantine.reconcile()
        self.assertEqual((self.status(RSV), self.status("srv1"), self.haproxy.commands), ("UP", "MAINT", []))
        self.assertEqual(self.quarantine.reserve_exits(), {A: EXIT})

    def test_round_with_a_refused_reserve_row_does_not_read_the_config(self):
        self.haproxy.add_reply = STATIC_REFUSAL
        with self.assertLogs(reserve_module.logger, level="WARNING"):
            self.switch()
        self.config_reads = 0
        self.quarantine.reconcile()
        self.assertEqual((self.config_reads, self.loaded_reads), (0, 0))

    def test_round_with_a_working_reserve_row_reads_the_config_once(self):
        self.switch()
        self.config_reads = 0
        self.quarantine.reconcile()
        self.assertEqual((self.config_reads, self.loaded_reads), (1, 0))

    def test_reserve_row_goes_when_the_main_row_moved_to_another_address(self):
        self.switch()
        self.haproxy.row(LB, "srv1")["addr"] = "10.0.0.9:443"
        self.quarantine.reconcile()
        self.assertIsNone(self.haproxy.row(LB, RSV))

    def test_reserve_row_leaves_when_its_address_left_the_node(self):
        self.switch()
        self.local_ips = ("10.0.0.97",)
        result = self.switch()[0]
        self.assertEqual(result.reserve_skipped, [ReserveSkipped(LB, AddFailure.NO_ADDRESS)])
        row = self.haproxy.row(LB, RSV)
        self.assertTrue(row is None or row["status"] == "MAINT")
        self.assertEqual(self.quarantine.reserve_exits(), {})

    def test_unknown_reserve_rows_are_cleaned_up(self):
        self.haproxy.run(f"add server {LB}/srv2_rsv_10.0.0.114 10.0.0.2:443")
        self.haproxy.run(f"set server {LB}/srv2_rsv_10.0.0.114 state ready")
        self.switch()
        self.assertIsNone(self.haproxy.row(LB, "srv2_rsv_10.0.0.114"))

    def test_state_survives_an_agent_restart(self):
        self.switch()
        self.quarantine = self.make_quarantine()
        self.assertEqual(self.quarantine.reserve_exits(), {A: EXIT})
        self.haproxy.commands.clear()
        self.quarantine.reconcile()
        self.assertEqual(self.haproxy.commands, [])

    def test_state_file_of_an_older_agent_loads(self):
        # Файл агента до запасных строк: без exit у сроков и без списков reserve и retired
        self.state_path.write_text(json.dumps({
            "max_share_pct": 50, "drop_sessions": True,
            "owned": [{"backend": LB, "server": "srv1", "ip": A[0], "port": A[1]}],
            "leases": [{"ip": A[0], "port": A[1], "deadline": self.clock.now + 60, "dead": True}],
        }), encoding="utf-8")
        with self.assertNoLogs(quarantine_module.logger, level="ERROR"):
            self.quarantine = self.make_quarantine()
        self.assertEqual(self.quarantine.quarantined_rows(), frozenset({(LB, "srv1")}))
        self.assertEqual(self.quarantine.reserve_exits(), {})
        self.quarantine.reconcile()
        self.assertEqual(self.status("srv1"), "MAINT")
        self.assertFalse(any(c.startswith("add server") for c in self.haproxy.commands))


class ServerNamedLikeAReserveRowTests(QuarantineTestCase):
    """В конфиге сервер с именем по образцу запасной строки — это обычный сервер правила, а не наш."""
    LOOKALIKE = "srv2_rsv_10.0.0.50"
    config = (f"backend {LB}\n    server srv1 10.0.0.1:443 check\n    server {LOOKALIKE} 10.0.0.2:443 check\n"
              f"    server srv3 10.0.0.3:443 check\n")
    local_ips = (EXIT,)

    def make_haproxy(self) -> FakeHAProxy:
        return FakeHAProxy((LB, [server("srv1", A), server(self.LOOKALIKE, B), server("srv3", C)]))

    def touched(self, name: str) -> list[str]:
        return [command for command in self.haproxy.commands if f"/{name}" in command]

    def test_it_is_never_removed_as_an_unknown_reserve_row(self):
        self.apply(A, dead=(A,), exits={A: EXIT})
        self.quarantine.reconcile()
        self.assertEqual((self.status(self.LOOKALIKE), self.touched(self.LOOKALIKE)), ("UP", []))

    def test_it_is_disabled_as_a_server_of_its_address(self):
        [result] = self.apply(B, dead=(B,))
        self.assertEqual([row.server for row in result.applied], [self.LOOKALIKE])
        self.assertEqual(self.status(self.LOOKALIKE), "MAINT")

    def test_its_name_is_not_taken_for_a_reserve_row(self):
        # Запасная строка srv2 через 10.0.0.50 звалась бы так же, как сервер из конфига
        self.haproxy = FakeHAProxy((LB, [server("srv1", A), server("srv2", B), server(self.LOOKALIKE, C)]))
        self.quarantine = self.make_quarantine()
        self.config = (f"backend {LB}\n    server srv1 10.0.0.1:443\n    server srv2 10.0.0.2:443\n"
                       f"    server {self.LOOKALIKE} 10.0.0.3:443\n")
        self.local_ips = ("10.0.0.50",)
        [result] = self.apply(B, dead=(B,), exits={B: "10.0.0.50"})
        self.assertEqual(result.reserve_skipped, [ReserveSkipped(LB, AddFailure.ERROR)])
        self.assertEqual((self.status(self.LOOKALIKE), self.touched(self.LOOKALIKE)), ("UP", []))
        self.assertEqual(self.status("srv2"), "MAINT")


class ReserveExitTwoRulesTests(QuarantineTestCase):
    """Сервер в двух правилах: LB строку принимает, OTHER (balance source) — нет."""
    config = (f"backend {LB}\n    server srv1 10.0.0.1:443 check\n"
              f"backend {OTHER}\n    server srv1 10.0.0.1:443 check\n")
    local_ips = (EXIT,)
    make_haproxy = ApplyTests.make_haproxy

    def test_reserve_row_in_one_rule_and_refusal_in_another(self):
        self.haproxy.add_replies = {OTHER: STATIC_REFUSAL}
        with self.assertLogs(reserve_module.logger, level="WARNING"):
            result = self.apply(A, dead=(A,), exits={A: EXIT})[0]
        self.assertEqual(result.reserve, [ReserveRow(LB, RSV, EXIT)])
        self.assertEqual(result.reserve_skipped, [ReserveSkipped(OTHER, AddFailure.STATIC_BALANCE)])
        self.assertEqual((self.status("srv1", OTHER), self.status(RSV)), ("MAINT", "UP"))


class SingletonTests(unittest.TestCase):
    """Боевая сборка подключает автоотключение к менеджеру HAProxy: без его замка круг шёл бы по файлу,
    который применение ещё может откатить, а без знания о загруженном конфиге — по файлу, а не по HAProxy."""

    def test_round_runs_inside_the_config_lock_and_asks_what_haproxy_runs(self):
        # srv3 убран из конфига и доживает: запасная строка srv1 ставится, только когда HAProxy работает с этим файлом
        haproxy = FakeHAProxy((LB, [server("srv1", A), server("srv2", B), server("srv3", C, status="MAINT")]))
        config = f"backend {LB}\n    server srv1 10.0.0.1:443 check\n    server srv2 10.0.0.2:443 check\n"
        settled: list[tuple[str, int]] = []

        @contextmanager
        def config_settled() -> Iterator[None]:
            settled.append(("enter", len(haproxy.commands)))
            try:
                yield
            finally:
                settled.append(("exit", len(haproxy.commands)))

        manager = mock.Mock(runtime_command=haproxy.run, read_live_proxies=haproxy.read,
                            get_config=mock.Mock(return_value=config), loaded_config=mock.Mock(return_value=config),
                            config_settled=config_settled)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(quarantine_module, "_quarantine", None), \
                mock.patch.object(quarantine_module, "get_haproxy_manager", return_value=manager), \
                mock.patch.object(quarantine_module, "get_down_counter"), \
                mock.patch.object(quarantine_module, "get_settings",
                                  return_value=mock.Mock(traffic_db_path=str(Path(tmp) / "traffic.db"))), \
                mock.patch.object(quarantine_module, "_local_addresses", return_value=(EXIT,)):
            quarantine_module.get_quarantine().apply([A], TTL, 50, True, frozenset({A}), {A: EXIT})
        self.assertIn(f"add server {LB}/{RSV} 10.0.0.1:443 check source {EXIT}", haproxy.commands)
        self.assertEqual(settled, [("enter", 0), ("exit", len(haproxy.commands))])
        manager.loaded_config.assert_called_with()


if __name__ == "__main__":
    unittest.main()
