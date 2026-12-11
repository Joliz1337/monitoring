"""Tests for the sweep of server rows removed from the HAProxy config (services/haproxy_removed_rows).

Runnable with plain stdlib:  python -m unittest discover -s node/tests

Удалённый из конфига сервер правка через сокет только ставит в maint: его соединения
доживают. Ошибка здесь двоякая: удалить чужую строку (сервер конфига в автоотключении,
запасную строку, сервер шаблона) или оборвать соединения раньше часа, который давал
hard-stop-after.
"""

import asyncio
import os
import sys
import threading
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Optional
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.models.haproxy import ConfigApplyRequest  # noqa: E402
from app.routers import haproxy as haproxy_router  # noqa: E402
from app.services import haproxy_removed_rows as removed_module  # noqa: E402
from app.services.haproxy_removed_rows import DRAIN_LIMIT_SEC, RemovedRows, get_removed_rows  # noqa: E402
from app.services.haproxy_server_rows import draining_rows  # noqa: E402

LB = "backend_tcp_lb"
GONE = "backend_gone"
CONFIG = f"""global
    stats socket /var/run/haproxy.sock mode 660 level admin
defaults
    mode tcp
frontend tcp_lb
    bind *:443
    default_backend {LB}
backend {LB}
    balance leastconn
    server srv1 10.0.0.1:443 check
    server-template tpl 3 10.0.0.50:443 check
"""
WITH_SRV2 = CONFIG.replace("    server-template", "    server srv2 10.0.0.2:443 check\n    server-template")
SHUTDOWN = f"shutdown sessions server {LB}/srv2"
DELETE = f"del server {LB}/srv2"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeHAProxy:
    """Строки за админ-сокетом: del server и shutdown sessions отвечают, как HAProxy 2.8 и 3.0."""

    def __init__(self):
        self.rows: dict[tuple[str, str], dict] = {}
        self.commands: list[str] = []
        self.reads = 0
        self.broken = False
        # show stat отвечает, а на командах сокет обрывается
        self.commands_fail = False
        # shutdown sessions принят, а соединения на строке остались
        self.sessions_stay = False
        # Команда → ответ HAProxy, который её не выполнил
        self.answers: dict[str, str] = {}

    def add(self, backend: str, name: str, status: str, addr: str = "10.0.0.2:443") -> None:
        self.rows[(backend, name)] = {"name": name, "status": status, "addr": addr, "scur": 0}

    def row(self, backend: str, name: str) -> dict:
        return self.rows[(backend, name)]

    def run(self, command: str) -> str:
        self.commands.append(command)
        if self.broken or self.commands_fail:
            raise OSError("Connection refused")
        if command in self.answers:
            return self.answers[command]
        key = tuple(command.split()[-1].split("/", 1))
        row = self.rows.get(key)
        if row is None:
            return "No such server.\n"
        if command.startswith("shutdown sessions"):
            if not self.sessions_stay:
                row["scur"] = 0
            return ""
        if not row["status"].startswith("MAINT"):
            return "Only servers in maintenance mode can be deleted.\n"
        if row["scur"]:
            return "Server still has connections attached to it, cannot remove it.\n"
        del self.rows[key]
        return "Server deleted.\n"

    def read(self) -> list[dict]:
        self.reads += 1
        if self.broken:
            raise OSError("Connection refused")
        proxies: dict[str, dict] = {}
        for (backend, _name), row in self.rows.items():
            proxies.setdefault(backend, {"name": backend, "servers": []})["servers"].append(dict(row))
        return list(proxies.values())


def relay_rows() -> FakeHAProxy:
    haproxy = FakeHAProxy()
    # srv1 — в конфиге и в MAINT (автоотключение); srv2 — убран из конфига правкой через сокет;
    # srv9 — нет в конфиге, но UP; srv1_rsv_10.0.0.113 — запасная строка в MAINT; tpl2 — сервер шаблона в MAINT
    haproxy.add(LB, "srv1", "MAINT", "10.0.0.1:443")
    haproxy.add(LB, "srv2", "MAINT")
    haproxy.add(LB, "srv9", "UP", "10.0.0.9:443")
    haproxy.add(LB, "srv1_rsv_10.0.0.113", "MAINT", "10.0.0.1:443")
    haproxy.add(LB, "tpl2", "MAINT (resolution)", "10.0.0.50:443")
    return haproxy


class DrainingRowsTests(unittest.TestCase):
    def test_only_a_maint_row_missing_from_the_config_drains(self):
        self.assertEqual(draining_rows(relay_rows().read(), CONFIG), frozenset({(LB, "srv2")}))

    def test_name_past_the_template_count_is_not_a_template_server(self):
        haproxy = FakeHAProxy()
        haproxy.add(LB, "tpl5", "MAINT")
        self.assertEqual(draining_rows(haproxy.read(), CONFIG), frozenset({(LB, "tpl5")}))

    def test_server_of_the_config_named_like_a_reserve_row_is_not_draining(self):
        haproxy = FakeHAProxy()
        haproxy.add(LB, "srv2_rsv_10.0.0.113", "MAINT")
        config = CONFIG.replace("    server-template",
                                "    server srv2_rsv_10.0.0.113 10.0.0.2:443\n    server-template")
        self.assertEqual(draining_rows(haproxy.read(), config), frozenset())

    def test_rule_with_a_range_template_has_no_draining_rows(self):
        # Номера шаблона с диапазоном не разбираются: его слот в обслуживании выглядел бы удалённым
        haproxy = FakeHAProxy()
        haproxy.add(LB, "srv2", "MAINT")
        haproxy.add(LB, "tpl4", "MAINT")
        ranged = CONFIG.replace("server-template tpl 3 ", "server-template tpl 3-5 ")
        self.assertEqual(draining_rows(haproxy.read(), ranged), frozenset())
        self.assertEqual(draining_rows(haproxy.read(), CONFIG), frozenset({(LB, "srv2"), (LB, "tpl4")}))

    def test_range_template_leaves_other_rules_alone(self):
        haproxy = FakeHAProxy()
        haproxy.add(LB, "srv2", "MAINT")
        haproxy.add("backend_other", "web3", "MAINT")
        config = CONFIG + "backend backend_other\n    server-template web 2-4 10.0.0.60:443\n"
        self.assertEqual(draining_rows(haproxy.read(), config), frozenset({(LB, "srv2")}))


class RemovedRowsTestCase(unittest.TestCase):
    def setUp(self):
        self.haproxy = relay_rows()
        self.clock = Clock()
        self.config: Optional[str] = CONFIG
        # Вход в config_settled() и выход из него: сколько команд HAProxy к этому моменту ушло
        self.settled: list[tuple[str, int]] = []
        self.rows = RemovedRows(self.haproxy.run, self.haproxy.read, lambda: self.config, self.clock,
                                config_settled=self.config_settled)

    @contextmanager
    def config_settled(self) -> Iterator[None]:
        self.settled.append(("enter", len(self.haproxy.commands)))
        try:
            yield
        finally:
            self.settled.append(("exit", len(self.haproxy.commands)))


class SettledConfigTests(RemovedRowsTestCase):
    """Проход целиком внутри config_settled(): пока менеджер меняет конфиг, круг команд не шлёт."""

    def test_pass_sends_commands_only_inside(self):
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])
        self.assertEqual(self.settled, [("enter", 0), ("exit", 1)])

    def test_failed_pass_leaves_it(self):
        self.haproxy.commands_fail = True
        with self.assertLogs(removed_module.logger, "WARNING"):
            self.assertEqual(self.rows.tick(), [])
        self.assertEqual(self.settled, [("enter", 0), ("exit", 1)])

    def test_idle_round_does_not_wait_for_it(self):
        self.rows.tick()
        self.settled.clear()
        self.assertEqual(self.rows.tick(), [])
        self.assertEqual(self.settled, [])


class SweepTests(RemovedRowsTestCase):
    def test_idle_removed_row_is_deleted(self):
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])                 # srv2: MAINT, scur 0, в конфиге нет
        self.assertEqual(self.haproxy.commands, [f"del server {LB}/srv2"])

    def test_row_with_connections_waits_without_being_cut(self):
        self.haproxy.row(LB, "srv2")["scur"] = 3
        self.assertEqual(self.rows.tick(), [])
        self.clock.now += DRAIN_LIMIT_SEC - 1
        self.rows.tick()
        self.assertFalse(any(c.startswith("shutdown") for c in self.haproxy.commands))

    def test_connections_are_closed_after_an_hour(self):
        self.haproxy.row(LB, "srv2")["scur"] = 3
        self.rows.tick()
        self.clock.now += DRAIN_LIMIT_SEC
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])
        self.assertIn(f"shutdown sessions server {LB}/srv2", self.haproxy.commands)

    def test_only_maint_rows_missing_from_the_config_are_touched(self):
        # srv1 — в конфиге и в MAINT (автоотключение); srv9 — нет в конфиге, но UP;
        # srv1_rsv_10.0.0.113 — запасная строка в MAINT; tpl2 — сервер шаблона в MAINT
        del self.haproxy.rows[(LB, "srv2")]
        self.rows.tick()
        self.assertEqual(self.haproxy.commands, [])

    def test_nothing_to_do_means_no_socket_reads(self):
        self.rows.tick(); reads = self.haproxy.reads
        self.rows.tick()
        self.assertEqual(self.haproxy.reads, reads)
        self.rows.request_sweep(); self.rows.tick()
        self.assertEqual(self.haproxy.reads, reads + 1)

    def test_socket_failure_keeps_the_row_for_the_next_round(self):
        self.haproxy.broken = True
        with self.assertLogs(removed_module.logger, "WARNING"):
            self.assertEqual(self.rows.tick(), [])
        self.haproxy.broken = False
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])

    def test_waiting_row_is_deleted_once_its_connections_end(self):
        self.haproxy.row(LB, "srv2")["scur"] = 3
        self.rows.tick()
        self.haproxy.row(LB, "srv2")["scur"] = 0
        # Ожидающая строка — сама причина прохода, нового запроса не нужно
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])
        self.assertNotIn(SHUTDOWN, self.haproxy.commands)

    def test_unknown_loaded_config_postpones_the_sweep(self):
        # Между записью файла и откатом после неудачной проверки на диске нет строк, которые
        # HAProxy ещё держит: строку в автоотключении такой проход удалил бы насовсем
        self.config = None
        self.assertEqual(self.rows.tick(), [])
        self.rows.tick()
        self.assertEqual((self.haproxy.reads, self.haproxy.commands), (0, []))
        self.config = CONFIG
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])

    def test_rows_of_a_rule_missing_from_the_config_are_left_alone(self):
        # Правило целиком через сокет не убирается: это reload, и он сам уносит его строки
        self.haproxy.add(GONE, "srv1", "MAINT")
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])
        self.assertEqual(self.haproxy.commands, [DELETE])

    def test_empty_config_has_no_candidates(self):
        self.config = ""
        self.assertEqual(self.rows.tick(), [])
        self.assertEqual(self.haproxy.commands, [])

    def test_row_back_in_the_config_starts_its_hour_anew(self):
        self.haproxy.row(LB, "srv2")["scur"] = 3
        self.rows.tick()
        self.clock.now += DRAIN_LIMIT_SEC - 1
        self.config = WITH_SRV2
        self.rows.tick()
        self.config = CONFIG
        self.rows.request_sweep()
        self.rows.tick()
        self.clock.now += 1
        self.rows.tick()
        self.assertNotIn(SHUTDOWN, self.haproxy.commands)

    def hour_passed_with_sessions(self) -> None:
        self.haproxy.row(LB, "srv2")["scur"] = 3
        self.rows.tick()
        self.clock.now += DRAIN_LIMIT_SEC

    def test_refusal_is_logged_a_pass_after_the_shutdown_and_only_once(self):
        self.hour_passed_with_sessions()
        self.haproxy.sessions_stay = True
        # shutdown sessions в HAProxy асинхронен: отказ del server сразу за ним — не тревога
        with self.assertNoLogs(removed_module.logger, "WARNING"):
            self.assertEqual(self.rows.tick(), [])
        with self.assertLogs(removed_module.logger, "WARNING") as logs:
            self.assertEqual(self.rows.tick(), [])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("Server still has connections attached", logs.output[0])
        with self.assertNoLogs(removed_module.logger, "WARNING"):
            self.assertEqual(self.rows.tick(), [])
        self.assertEqual(self.haproxy.commands.count(SHUTDOWN), 3)
        self.haproxy.sessions_stay = False
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])

    def test_sessions_closed_by_the_next_pass_log_nothing(self):
        self.hour_passed_with_sessions()
        self.haproxy.sessions_stay = True
        with self.assertNoLogs(removed_module.logger, "WARNING"):
            self.rows.tick()
            self.haproxy.sessions_stay = False
            self.assertEqual(self.rows.tick(), [(LB, "srv2")])

    def test_other_refusal_past_the_hour_does_not_shut_sessions(self):
        # Строку вернули в работу руками (или ручной reload): её соединения — не повод
        self.hour_passed_with_sessions()
        self.haproxy.answers[DELETE] = "Only servers in maintenance mode can be deleted.\n"
        with self.assertLogs(removed_module.logger, "WARNING"):
            self.assertEqual(self.rows.tick(), [])
        self.assertNotIn(SHUTDOWN, self.haproxy.commands)
        del self.haproxy.answers[DELETE]
        self.haproxy.row(LB, "srv2")["scur"] = 0
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])

    def test_unexpected_refusal_is_logged_once_per_row(self):
        self.haproxy.answers[DELETE] = "Permission denied\n"
        with self.assertLogs(removed_module.logger, "WARNING") as logs:
            self.assertEqual(self.rows.tick(), [])
        self.assertEqual(len(logs.records), 1)
        self.assertIn(f"{LB}/srv2", logs.output[0])
        self.assertIn("Permission denied", logs.output[0])
        with self.assertNoLogs(removed_module.logger, "WARNING"):
            self.assertEqual(self.rows.tick(), [])
        del self.haproxy.answers[DELETE]
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])

    def test_refusal_while_connections_live_is_not_logged(self):
        self.haproxy.row(LB, "srv2")["scur"] = 3
        with self.assertNoLogs(removed_module.logger, "WARNING"):
            self.assertEqual(self.rows.tick(), [])
            self.assertEqual(self.rows.tick(), [])

    def test_config_is_read_once_per_pass(self):
        # Под замком изменения конфига применение посреди прохода не начнётся: перечитывать незачем
        self.haproxy.add(LB, "srv3", "MAINT", "10.0.0.3:443")
        reads = []

        def read_config() -> str:
            reads.append(True)
            return CONFIG

        self.rows = RemovedRows(self.haproxy.run, self.haproxy.read, read_config, self.clock)
        self.assertEqual(self.rows.tick(), [(LB, "srv2"), (LB, "srv3")])
        self.assertEqual(len(reads), 1)

    def test_request_during_the_config_read_survives_the_pass(self):
        del self.haproxy.rows[(LB, "srv2")]
        asked = []

        def read_config() -> str:
            # Применение закончилось, пока проход читал конфиг: его запрос — следующему проходу
            if not asked:
                asked.append(True)
                self.rows.request_sweep()
            return CONFIG

        self.rows = RemovedRows(self.haproxy.run, self.haproxy.read, read_config, self.clock)
        self.rows.tick()
        reads = self.haproxy.reads
        self.rows.tick()
        self.assertEqual(self.haproxy.reads, reads + 1)

    def test_socket_failure_while_deleting_is_retried_and_logged_once(self):
        self.haproxy.commands_fail = True
        with self.assertLogs(removed_module.logger, "WARNING") as logs:
            self.assertEqual(self.rows.tick(), [])
            self.assertEqual(self.rows.tick(), [])
        self.assertEqual(len(logs.records), 1)
        self.haproxy.commands_fail = False
        self.assertEqual(self.rows.tick(), [(LB, "srv2")])

    def test_unreadable_config_is_a_failed_pass(self):
        def unreadable() -> str:
            raise PermissionError("haproxy.cfg")

        self.rows = RemovedRows(self.haproxy.run, self.haproxy.read, unreadable, self.clock)
        with self.assertLogs(removed_module.logger, "WARNING"):
            self.assertEqual(self.rows.tick(), [])
        self.assertEqual(self.haproxy.reads, 0)


class BackgroundLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_unexpected_error_does_not_stop_the_rounds(self):
        rows = RemovedRows(lambda command: "", lambda: [], lambda: CONFIG)
        rounds = []

        def tick() -> list:
            rounds.append(len(rounds))
            if len(rounds) == 1:
                raise ValueError("unexpected")
            return []

        rows.tick = tick
        with mock.patch.object(removed_module, "SWEEP_SECONDS", 0.01), \
                self.assertLogs(removed_module.logger, level="ERROR"):
            await rows.start()
            await asyncio.sleep(0.3)
            await rows.stop()
        self.assertGreater(len(rounds), 1)

    async def test_owed_reload_is_retried_off_the_event_loop_before_each_pass(self):
        loop_thread = threading.get_ident()
        steps: list[tuple[str, bool]] = []

        def settle_reload_debt() -> None:
            steps.append(("reload debt", threading.get_ident() != loop_thread))

        def tick() -> list:
            steps.append(("pass", threading.get_ident() != loop_thread))
            return []

        rows = RemovedRows(lambda command: "", lambda: [], lambda: CONFIG, settle_reload_debt=settle_reload_debt)
        rows.tick = tick
        with mock.patch.object(removed_module, "SWEEP_SECONDS", 0.01):
            await rows.start()
            await asyncio.sleep(0.1)
            await rows.stop()
        self.assertEqual(steps[:4], [("reload debt", True), ("pass", True)] * 2)

    async def test_failed_reload_retry_does_not_skip_the_pass(self):
        passes = []

        def settle_reload_debt() -> None:
            raise ValueError("unexpected")

        rows = RemovedRows(lambda command: "", lambda: [], lambda: CONFIG, settle_reload_debt=settle_reload_debt)
        rows.tick = lambda: passes.append(True) or []
        with mock.patch.object(removed_module, "SWEEP_SECONDS", 0.01), \
                self.assertLogs(removed_module.logger, level="ERROR"):
            await rows.start()
            await asyncio.sleep(0.1)
            await rows.stop()
        self.assertTrue(passes)


class SingletonTests(unittest.IsolatedAsyncioTestCase):
    """Боевая сборка подключает круг к менеджеру HAProxy: к его замку, к конфигу, с которым HAProxy
    работает, и к повтору reload, оставшегося долгом."""

    def setUp(self):
        self.haproxy = relay_rows()
        self.settled: list[tuple[str, int]] = []
        self.manager = mock.Mock(runtime_command=self.haproxy.run, read_live_proxies=self.haproxy.read,
                                 loaded_config=mock.Mock(return_value=CONFIG), config_settled=self.config_settled)
        for patch in (mock.patch.object(removed_module, "_removed_rows", None),
                      mock.patch.object(removed_module, "get_haproxy_manager", return_value=self.manager)):
            patch.start()
            self.addCleanup(patch.stop)

    @contextmanager
    def config_settled(self) -> Iterator[None]:
        self.settled.append(("enter", len(self.haproxy.commands)))
        try:
            yield
        finally:
            self.settled.append(("exit", len(self.haproxy.commands)))

    def test_sweep_runs_inside_the_config_lock_against_the_config_haproxy_is_known_to_run(self):
        self.assertEqual(get_removed_rows().tick(), [(LB, "srv2")])
        self.assertEqual(self.settled, [("enter", 0), ("exit", 1)])
        self.manager.loaded_config.assert_called_once_with()

    async def test_loop_retries_the_reload_owed_by_the_manager(self):
        with mock.patch.object(removed_module, "SWEEP_SECONDS", 0.01):
            rows = get_removed_rows()
            await rows.start()
            await asyncio.sleep(0.1)
            await rows.stop()
        self.manager.settle_reload_debt.assert_called_with()


class ApplyRouteTests(unittest.TestCase):
    def apply(self, result: tuple[bool, str, bool]) -> mock.Mock:
        manager = mock.Mock(apply_config=mock.Mock(return_value=result))
        removed = mock.Mock()
        with mock.patch.object(haproxy_router, "get_haproxy_manager", return_value=manager), \
                mock.patch.object(haproxy_router, "get_loss_probe"), \
                mock.patch.object(haproxy_router, "get_removed_rows", return_value=removed):
            asyncio.run(haproxy_router.apply_config(ConfigApplyRequest(config_content=CONFIG)))
        return removed

    def test_successful_apply_requests_a_sweep(self):
        removed = self.apply((True, "Config applied without reload: -1 server", False))
        removed.request_sweep.assert_called_once_with()

    def test_failed_apply_requests_nothing(self):
        removed = self.apply((False, "Config validation failed: bad", False))
        removed.request_sweep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
