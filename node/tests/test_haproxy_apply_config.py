"""Tests for skipping the HAProxy reload when the panel sends the config that is already loaded.

Runnable with plain stdlib:  python -m unittest discover -s node/tests

Панель шлёт конфиг при любом сохранении правила, даже без правок. Каждый reload
поднимает новый воркер: сбрасываются веса и счётчики, а старый воркер через
hard-stop-after (1 ч) обрывает долгие VPN-сессии. Пропуск допустим, только
когда агент сам загрузил этот конфиг и HAProxy с ним работает.
"""

import logging
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Optional
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.haproxy_config_lines import server_lines  # noqa: E402
from app.services.haproxy_manager import HAProxyManager  # noqa: E402
from app.services.haproxy_quarantine import Quarantine  # noqa: E402
from app.services.haproxy_removed_rows import RemovedRows  # noqa: E402
from tests.test_haproxy_live_apply import (  # noqa: E402
    BASE, LB, RANGED, REFUSED_ADD, RESERVE_NAMED, SRV2, FakeHAProxy,
)
from tests.test_haproxy_quarantine import FakeHAProxy as QuarantineSocket, server  # noqa: E402

CONFIG_A = "global\n    no log\n\nfrontend a\n    bind *:443\n"
CONFIG_B = "global\n    no log\n\nfrontend b\n    bind *:8443\n"
RELOADED = (True, "HAProxy reloaded successfully")
WITH_SRV3 = BASE.replace(SRV2, SRV2 + "    server srv3 10.0.0.3:443 check\n")
WITH_SRV3_AND_SRV4 = WITH_SRV3.replace("srv3 10.0.0.3:443 check\n",
                                       "srv3 10.0.0.3:443 check\n    server srv4 10.0.0.4:443 check\n")
WITHOUT_SRV2 = BASE.replace(SRV2, "")
SWAPPED = WITH_SRV3.replace(SRV2, "")
RELOADED_MESSAGE = "Config applied and reloaded"
UNKNOWN_LOADED = "loaded config unknown"
ADD_SRV3 = f"add server {LB}/srv3 10.0.0.3:443 check"
# Сколько тест ждёт фоновый круг, прежде чем счесть его вставшим на замке
ROUND_WAIT_SEC = 0.2


def server_free(config: str, name: str) -> str:
    """Конфиг без строки server с этим именем."""
    return "".join(line for line in config.splitlines(keepends=True) if f" server {name} " not in line)


class ManagerFixture:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config_path = Path(tmp.name) / "haproxy.cfg"
        self.mark_path = Path(tmp.name) / "haproxy_loaded.json"
        self.running = True
        self.reloads = 0
        self.reload_result = RELOADED
        self.manager = self.make_manager()

    def make_manager(self) -> HAProxyManager:
        manager = HAProxyManager.__new__(HAProxyManager)
        manager._config_change_lock = threading.RLock()
        manager.config_path = self.config_path
        manager._loaded_config = None
        manager._loaded_mark_path = self.mark_path
        manager._reload_owed = manager._owed_reload_failing = False
        manager._prepare_config = lambda content: content
        manager._sync_silent_drop_guard = lambda content: None
        manager.check_config = lambda: (True, "")
        manager.is_running = lambda: self.running
        # Без версии HAProxy правка через сокет не пробуется: эти проверки — про путь через reload
        manager._haproxy_version = lambda: None

        def reload(auto_start: bool = True) -> tuple[bool, str]:
            self.reloads += 1
            return self.reload_result

        manager.reload = reload
        return manager

    def restart_agent(self):
        self.manager = self.make_manager()
        self.manager._recall_loaded()

    def round_in_another_thread(self, run_round, events: list[str]) -> threading.Thread:
        """Фоновый круг в своём потоке; тест ждёт его ROUND_WAIT_SEC — дольше он стоит только на замке."""
        def background() -> None:
            run_round()
            events.append("round")

        # daemon: если регрессия оставит замок занятым, тест упадёт, а не повесит выход интерпретатора
        thread = threading.Thread(target=background, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        thread.join(ROUND_WAIT_SEC)
        return thread

    def settled_round(self) -> None:
        with self.manager.config_settled():
            pass


class ApplyConfigTests(ManagerFixture, unittest.TestCase):
    def test_same_config_is_not_reloaded_twice(self):
        self.assertEqual(self.manager.apply_config(CONFIG_A), (True, f"{RELOADED_MESSAGE} ({UNKNOWN_LOADED})", True))
        success, message, reloaded = self.manager.apply_config(CONFIG_A)
        self.assertEqual((success, reloaded, self.reloads), (True, False, 1))
        self.assertIn("unchanged", message)

    def test_changed_config_reloads(self):
        self.manager.apply_config(CONFIG_A)
        self.manager.apply_config(CONFIG_B)
        self.assertEqual(self.reloads, 2)
        self.assertEqual(self.config_path.read_text(), CONFIG_B)

    def test_file_edited_by_hand_reloads(self):
        self.manager.apply_config(CONFIG_A)
        self.config_path.write_text(CONFIG_B)
        self.manager.apply_config(CONFIG_A)
        self.assertEqual(self.reloads, 2)
        self.assertEqual(self.config_path.read_text(), CONFIG_A)

    def test_stopped_haproxy_goes_through_reload(self):
        self.manager.apply_config(CONFIG_A)
        self.running = False
        self.manager.apply_config(CONFIG_A)
        self.assertEqual(self.reloads, 2)

    def test_after_agent_restart_loaded_config_is_unknown(self):
        self.config_path.write_text(CONFIG_A)
        self.manager.apply_config(CONFIG_A)
        self.assertEqual(self.reloads, 1)

    def test_ensure_started_goes_through_reload(self):
        self.manager.apply_config(CONFIG_A)
        self.manager.apply_config(CONFIG_A, ensure_started=True)
        self.assertEqual(self.reloads, 2)

    def test_failed_reload_is_not_remembered(self):
        self.reload_result = (False, "Reload failed: boom")
        self.assertFalse(self.manager.apply_config(CONFIG_A)[0])
        self.reload_result = RELOADED
        self.manager.apply_config(CONFIG_A)
        self.assertEqual(self.reloads, 2)

    def test_config_saved_without_running_haproxy_is_not_remembered(self):
        self.reload_result = (True, "Config saved (HAProxy not running)")
        self.assertEqual(self.manager.apply_config(CONFIG_A)[2], False)
        self.reload_result = RELOADED
        self.manager.apply_config(CONFIG_A)
        self.assertEqual(self.reloads, 2)

    def test_config_written_by_another_operation_is_not_trusted(self):
        # Локальная правка правил на ноде пишет конфиг и делает свой reload
        self.manager.apply_config(CONFIG_A)
        self.manager._write_config(CONFIG_A)
        self.manager.apply_config(CONFIG_A)
        self.assertEqual(self.reloads, 2)

    def test_agent_restart_does_not_reload_the_loaded_config(self):
        self.manager.apply_config(CONFIG_A)
        self.restart_agent()
        success, message, reloaded = self.manager.apply_config(CONFIG_A)
        self.assertEqual((success, reloaded, self.reloads), (True, False, 1))

    def test_config_changed_while_the_agent_was_down_reloads(self):
        self.manager.apply_config(CONFIG_A)
        self.config_path.write_text(CONFIG_B)
        self.restart_agent()
        self.manager.apply_config(CONFIG_B)
        self.assertEqual(self.reloads, 2)

    def test_config_written_by_another_operation_drops_the_mark(self):
        self.manager.apply_config(CONFIG_A)
        self.manager._write_config(CONFIG_B)
        self.restart_agent()
        self.manager.apply_config(CONFIG_B)
        self.assertEqual(self.reloads, 2)

    def test_failed_reload_leaves_no_mark(self):
        self.reload_result = (False, "boom")
        self.manager.apply_config(CONFIG_A)
        self.assertFalse(self.mark_path.exists())

    def test_unreadable_mark_means_unknown(self):
        self.config_path.write_text(CONFIG_A)
        self.mark_path.write_text("{не json")
        self.restart_agent()
        self.manager.apply_config(CONFIG_A)
        self.assertEqual(self.reloads, 1)

    def test_loaded_config_is_known_only_while_the_file_matches(self):
        self.assertIsNone(self.manager.loaded_config())
        self.manager.apply_config(CONFIG_A)
        self.assertEqual(self.manager.loaded_config(), CONFIG_A)
        self.config_path.write_text(CONFIG_B)
        self.assertIsNone(self.manager.loaded_config())

    def test_loaded_config_is_unknown_while_a_new_file_is_checked(self):
        # Файл уже новый, а HAProxy работает со старым: круг удаления не должен сверяться с файлом
        self.manager.apply_config(CONFIG_A)
        seen = []

        def check_config() -> tuple[bool, str]:
            seen.append(self.manager.loaded_config())
            return False, "bad"

        self.manager.check_config = check_config
        self.manager.apply_config(CONFIG_B)
        self.assertEqual((seen, self.config_path.read_text()), ([None], CONFIG_A))

    def test_config_stays_settled_until_the_reload_is_remembered(self):
        events: list[str] = []
        rounds: list[threading.Thread] = []
        reload, remember = self.manager.reload, self.manager._remember_loaded

        def reload_with_a_round(auto_start: bool = True) -> tuple[bool, str]:
            rounds.append(self.round_in_another_thread(self.settled_round, events))
            events.append("reloaded")
            return reload(auto_start)

        def remember_loaded(content: str) -> None:
            remember(content)
            events.append("remembered")

        self.manager.reload, self.manager._remember_loaded = reload_with_a_round, remember_loaded
        self.assertEqual(self.manager.apply_config(CONFIG_A), (True, f"{RELOADED_MESSAGE} ({UNKNOWN_LOADED})", True))
        rounds[0].join(5)
        self.assertEqual(events, ["reloaded", "remembered", "round"])

    def test_rule_change_keeps_the_config_unsettled_until_its_reload(self):
        self.config_path.write_text(BASE)
        events: list[str] = []
        rounds: list[threading.Thread] = []
        reload = self.manager.reload

        def check_config() -> tuple[bool, str]:
            rounds.append(self.round_in_another_thread(self.settled_round, events))
            events.append("checked")
            return True, ""

        def reload_after_the_check(auto_start: bool = True) -> tuple[bool, str]:
            events.append("reloaded")
            return reload(auto_start)

        self.manager.check_config, self.manager.reload = check_config, reload_after_the_check
        self.assertEqual(self.manager.delete_rule("lb"), (True, "Rule deleted"))
        rounds[0].join(5)
        self.assertEqual(events, ["checked", "reloaded", "round"])


class LiveApplyConfigTests(ManagerFixture, unittest.TestCase):
    """Правка строк server уходит в работающий HAProxy через сокет; любое сомнение — прежний reload."""

    def setUp(self):
        self.haproxy = FakeHAProxy(BASE)
        self.version = (2, 8)
        super().setUp()

    def make_manager(self) -> HAProxyManager:
        manager = super().make_manager()
        manager.runtime_command = self.haproxy.run
        manager.read_live_proxies = self.haproxy.read
        manager._haproxy_version = lambda: self.version
        return manager

    def loaded(self, config: str = BASE):
        self.assertEqual(self.manager.apply_config(config)[2], True)
        self.reloads = 0

    def assert_reloaded_without_commands(self, result: tuple[bool, str, bool], reason: Optional[str]):
        self.assertEqual(result, (True, RELOADED_MESSAGE if reason is None else f"{RELOADED_MESSAGE} ({reason})", True))
        self.assertEqual((self.reloads, self.haproxy.commands), (1, []))

    def test_added_server_goes_in_without_reload(self):
        self.loaded()
        result = self.manager.apply_config(WITH_SRV3)
        self.assertEqual(result, (True, "Config applied without reload: +1 server", False))
        self.assertEqual((self.reloads, self.config_path.read_text()), (0, WITH_SRV3))
        self.assertEqual(self.haproxy.commands, [f"add server {LB}/srv3 10.0.0.3:443 check",
                                                 f"enable health {LB}/srv3", f"set server {LB}/srv3 state ready"])

    def test_comment_only_change_writes_the_file_and_sends_nothing(self):
        self.loaded()
        result = self.manager.apply_config(BASE + "# заметка\n")
        self.assertEqual(result, (True, "Config applied without reload: no functional changes", False))
        self.assertEqual((self.reloads, self.haproxy.commands), (0, []))
        self.assertEqual((self.haproxy.reads, self.config_path.read_text(encoding="utf-8")), (0, BASE + "# заметка\n"))

    def test_live_change_is_remembered(self):
        self.loaded()
        self.manager.apply_config(WITH_SRV3)
        self.assertIn("unchanged", self.manager.apply_config(WITH_SRV3)[1])
        self.restart_agent()
        self.assertEqual(self.manager.apply_config(WITH_SRV3), (True, "Config unchanged, reload skipped", False))
        self.assertEqual(self.reloads, 0)

    def test_second_change_is_planned_from_the_first(self):
        self.loaded()
        self.manager.apply_config(WITH_SRV3)
        self.haproxy.commands.clear()
        self.manager.apply_config(WITH_SRV3_AND_SRV4)
        self.assertEqual([c for c in self.haproxy.commands if c.startswith("add server")],
                         [f"add server {LB}/srv4 10.0.0.4:443 check"])

    def test_removed_and_readdressed_servers_go_live(self):
        self.loaded()
        result = self.manager.apply_config(WITHOUT_SRV2.replace("10.0.0.1:443", "10.0.0.8:443"))
        self.assertEqual(result, (True, "Config applied without reload: -1 server, 1 address changed", False))
        self.assertEqual(self.haproxy.commands, [f"set server {LB}/srv1 addr 10.0.0.8 port 443",
                                                 f"set server {LB}/srv2 state maint"])

    def test_haproxy_refusal_falls_back_to_reload(self):
        self.loaded()
        self.haproxy.add_reply = REFUSED_ADD
        with self.assertLogs("app.services.haproxy_manager", "WARNING") as logs:
            result = self.manager.apply_config(WITH_SRV3)
        reason = f"live apply refused: {ADD_SRV3}: HAProxy answered {REFUSED_ADD!r}"
        self.assertEqual(result, (True, f"{RELOADED_MESSAGE} ({reason})", True))
        self.assertEqual(self.reloads, 1)
        self.assertIn(f"add server {LB}/srv3", logs.output[0])
        self.assertIn(REFUSED_ADD, logs.output[0])

    def test_reused_name_of_a_draining_row_falls_back_to_reload(self):
        self.loaded()
        self.manager.apply_config(WITHOUT_SRV2)
        self.assertEqual(self.haproxy.rows[(LB, "srv2")]["status"], "MAINT")
        self.haproxy.add_reply = "Already exists a server with the same name in backend."
        self.assertEqual(self.manager.apply_config(BASE)[2], True)
        self.assertIn(f"add server {LB}/srv2 10.0.0.2:443 check inter 5s fall 3 rise 2", self.haproxy.commands)
        self.assertEqual(self.reloads, 1)

    def test_rejected_config_keeps_the_loaded_config_known(self):
        self.loaded()
        self.manager.check_config = lambda: (False, "bad")
        self.assertEqual(self.manager.apply_config(WITH_SRV3), (False, "Config validation failed: bad", False))
        self.manager.check_config = lambda: (True, "")
        self.restart_agent()
        self.assertEqual(self.manager.apply_config(BASE), (True, "Config unchanged, reload skipped", False))
        self.assertEqual(self.manager.apply_config(WITH_SRV3), (True, "Config applied without reload: +1 server", False))
        self.assertEqual(self.reloads, 0)

    def test_config_stays_settled_until_the_live_change_is_remembered(self):
        self.loaded()
        events: list[str] = []
        rounds: list[threading.Thread] = []
        run, remember = self.haproxy.run, self.manager._remember_loaded

        def runtime_command(command: str) -> str:
            if not rounds:
                rounds.append(self.round_in_another_thread(self.settled_round, events))
            events.append("command")
            return run(command)

        def remember_loaded(content: str) -> None:
            remember(content)
            events.append("remembered")

        self.manager.runtime_command, self.manager._remember_loaded = runtime_command, remember_loaded
        self.assertEqual(self.manager.apply_config(WITH_SRV3)[1], "Config applied without reload: +1 server")
        rounds[0].join(5)
        self.assertEqual(events, ["command"] * 3 + ["remembered", "round"])

    def test_failed_write_keeps_the_loaded_config_known(self):
        self.loaded()
        replace_config = self.manager._replace_config

        def disk_full(data: bytes) -> None:
            self.manager._replace_config = replace_config
            raise OSError("No space left on device")

        self.manager._replace_config = disk_full
        success, message, reloaded = self.manager.apply_config(WITH_SRV3)
        self.assertEqual((success, reloaded, self.config_path.read_text()), (False, False, BASE))
        self.assertIn("No space left on device", message)
        self.assertEqual(self.manager.loaded_config(), BASE)
        self.assertTrue(self.mark_path.exists())

    def test_rejected_config_with_unknown_loaded_config_stays_unknown(self):
        self.loaded()
        self.manager._write_config(BASE)
        self.manager.check_config = lambda: (False, "bad")
        self.manager.apply_config(WITH_SRV3)
        self.assertEqual((self.manager.loaded_config(), self.mark_path.exists()), (None, False))
        self.manager.check_config = lambda: (True, "")
        self.assert_reloaded_without_commands(self.manager.apply_config(BASE), UNKNOWN_LOADED)

    def test_failed_reload_after_a_refused_live_apply_leaves_the_loaded_config_unknown(self):
        self.loaded()
        self.haproxy.add_reply = REFUSED_ADD
        self.reload_result = (False, "boom")
        self.assertEqual(self.manager.apply_config(WITH_SRV3), (False, "Reload failed: boom", False))
        self.assertEqual(self.config_path.read_text(), BASE)
        self.assertIsNone(self.manager._loaded_config)
        self.assertFalse(self.mark_path.exists())
        self.reload_result = RELOADED
        # HAProxy отказал уже первой команде и ничего не менял: повторять reload незачем
        self.manager.settle_reload_debt()
        self.assertEqual(self.reloads, 1)
        self.haproxy.commands.clear()
        self.assertEqual(self.manager.apply_config(BASE), (True, f"{RELOADED_MESSAGE} ({UNKNOWN_LOADED})", True))
        self.assertEqual(self.haproxy.commands, [])

    def half_sent_change_with_a_failed_reload(self) -> tuple[tuple[bool, str, bool], list[logging.LogRecord]]:
        """Команды «+srv3, −srv2» ушли в сокет, сверка не прочиталась, запасной reload отказал."""
        self.loaded()

        def unreadable() -> list[dict]:
            raise OSError("socket timed out")

        self.manager.read_live_proxies = unreadable
        self.reload_result = (False, "Reload failed: timeout")
        with self.assertLogs("app.services.haproxy_manager", "WARNING") as logs:
            result = self.manager.apply_config(SWAPPED)
        self.manager.read_live_proxies = self.haproxy.read
        self.reloads = 0
        return result, logs.records

    def test_half_sent_change_leaves_a_reload_owed(self):
        result, records = self.half_sent_change_with_a_failed_reload()
        self.assertEqual(result, (False, "Reload failed: Reload failed: timeout", False))
        self.assertEqual(self.haproxy.commands, [f"add server {LB}/srv3 10.0.0.3:443 check", f"enable health {LB}/srv3",
                                                 f"set server {LB}/srv3 state ready", f"set server {LB}/srv2 state maint"])
        self.assertEqual((self.config_path.read_text(), self.manager.loaded_config()), (BASE, None))
        [error] = [record for record in records if record.levelno == logging.ERROR]
        self.assertIn("retries the reload", error.getMessage())
        self.reload_result = RELOADED
        with self.assertLogs("app.services.haproxy_manager", "INFO"):
            self.manager.settle_reload_debt()
        self.assertEqual((self.reloads, self.manager.loaded_config()), (1, BASE))
        self.manager.settle_reload_debt()
        self.assertEqual(self.reloads, 1)
        self.assertEqual(self.manager.apply_config(BASE), (True, "Config unchanged, reload skipped", False))

    def test_failed_retry_keeps_the_reload_owed(self):
        self.half_sent_change_with_a_failed_reload()
        with self.assertLogs("app.services.haproxy_manager", "WARNING"):
            self.manager.settle_reload_debt()
        self.assertIsNone(self.manager.loaded_config())
        self.reload_result = RELOADED
        self.manager.settle_reload_debt()
        self.assertEqual((self.reloads, self.manager.loaded_config()), (2, BASE))

    def test_successful_apply_pays_the_owed_reload(self):
        self.half_sent_change_with_a_failed_reload()
        self.reload_result = RELOADED
        self.assertEqual(self.manager.apply_config(WITH_SRV3)[2], True)
        self.manager.settle_reload_debt()
        self.assertEqual(self.reloads, 1)

    def test_rule_change_pays_the_owed_reload(self):
        self.half_sent_change_with_a_failed_reload()
        self.reload_result = RELOADED
        self.assertEqual(self.manager.delete_rule("lb"), (True, "Rule deleted"))
        self.manager.settle_reload_debt()
        self.assertEqual(self.reloads, 1)

    def test_stopped_haproxy_drops_the_owed_reload(self):
        # Остановленный HAProxy при старте прочитает восстановленный файл сам
        self.half_sent_change_with_a_failed_reload()
        self.reload_result = (True, "Config saved (HAProxy not running)")
        self.manager.settle_reload_debt()
        self.assertIsNone(self.manager.loaded_config())
        self.reload_result = RELOADED
        self.manager.settle_reload_debt()
        self.assertEqual(self.reloads, 1)

    def test_nothing_owed_touches_nothing(self):
        self.loaded()
        untouchable = ("reload", "runtime_command", "read_live_proxies", "_read_config", "check_config", "is_running")
        for name in untouchable:
            setattr(self.manager, name, mock.Mock())
        self.manager._executor = mock.Mock()
        self.manager.settle_reload_debt()
        for name in untouchable + ("_executor",):
            with self.subTest(name):
                self.assertEqual(getattr(self.manager, name).mock_calls, [])

    def test_crash_between_the_file_and_the_socket_means_reload(self):
        self.loaded()
        self.config_path.write_text(WITH_SRV3)
        self.restart_agent()
        self.assert_reloaded_without_commands(self.manager.apply_config(WITH_SRV3), UNKNOWN_LOADED)

    def test_change_that_cannot_go_live_reloads(self):
        self.loaded()
        self.assert_reloaded_without_commands(self.manager.apply_config(BASE.replace("bind *:443", "bind *:8443")),
                                              "frontend tcp_lb changed outside server lines")

    def test_old_haproxy_reloads(self):
        self.loaded()
        self.version = (2, 4)
        self.assert_reloaded_without_commands(self.manager.apply_config(WITH_SRV3), "HAProxy older than 2.8")

    def test_change_without_meaning_skips_the_version_check(self):
        # Сокету слать нечего: на HAProxy старше 2.8 комментарий в конфиге reload не стоит
        self.loaded()
        self.version = (2, 4)
        self.assertEqual(self.manager.apply_config(BASE + "# заметка\n"),
                         (True, "Config applied without reload: no functional changes", False))
        self.assertEqual((self.reloads, self.haproxy.commands), (0, []))

    def test_reason_of_a_reload_goes_to_the_reply_and_to_the_log(self):
        self.loaded()
        with self.assertLogs("app.services.haproxy_manager", "INFO") as logs:
            result = self.manager.apply_config(BASE.replace("bind *:443", "bind *:8443"))
        self.assertEqual(result[1], f"{RELOADED_MESSAGE} (frontend tcp_lb changed outside server lines)")
        self.assertEqual([(record.levelname, record.getMessage()) for record in logs.records],
                         [("INFO", "HAProxy config needs a reload: frontend tcp_lb changed outside server lines")])

    def test_unknown_haproxy_version_reloads(self):
        self.loaded()
        self.version = None
        self.assert_reloaded_without_commands(self.manager.apply_config(WITH_SRV3), "HAProxy version unknown")

    def test_unknown_loaded_config_reloads(self):
        self.loaded()
        self.manager._write_config(BASE)
        self.assert_reloaded_without_commands(self.manager.apply_config(WITH_SRV3), UNKNOWN_LOADED)

    def test_stopped_haproxy_reloads(self):
        self.loaded()
        self.running = False
        self.manager.apply_config(WITH_SRV3)
        self.assertEqual((self.reloads, self.haproxy.commands), (1, []))

    def test_ensure_started_reloads(self):
        self.loaded()
        self.assert_reloaded_without_commands(self.manager.apply_config(WITH_SRV3, ensure_started=True), None)

    def test_reload_after_false_sends_nothing(self):
        self.loaded()
        result = self.manager.apply_config(WITH_SRV3, reload_after=False)
        self.assertEqual(result, (True, "Config applied (reload skipped)", False))
        self.assertEqual((self.reloads, self.haproxy.commands), (0, []))
        self.assertEqual(self.config_path.read_text(), WITH_SRV3)

    def test_invalid_config_is_rolled_back_before_any_command(self):
        self.loaded()
        self.manager.check_config = lambda: (False, "bad")
        self.assertEqual(self.manager.apply_config(WITH_SRV3), (False, "Config validation failed: bad", False))
        self.assertEqual((self.config_path.read_text(), self.haproxy.commands), (BASE, []))


class LiveRemovalUnderQuarantineTests(ManagerFixture, unittest.TestCase):
    """Сквозной путь: сервер, выключенный автоотключением, убран из конфига на лету — в работу он не вернётся."""

    def setUp(self):
        self.socket = QuarantineSocket((LB, [server("srv1", ("10.0.0.1", 443)), server("srv2", ("10.0.0.2", 443))]))
        super().setUp()
        self.quarantine = Quarantine(self.socket.run, self.socket.read, self.config_path.with_name("quarantine.json"),
                                     read_config=self.manager.get_config, loaded_config=self.manager.loaded_config,
                                     config_settled=self.manager.config_settled)

    def make_manager(self) -> HAProxyManager:
        manager = super().make_manager()
        manager.runtime_command = self.socket.run
        manager.read_live_proxies = self.socket.read
        manager._haproxy_version = lambda: (2, 8)
        manager.reload = self.reload_from_the_file
        return manager

    def reload_from_the_file(self, auto_start: bool = True) -> tuple[bool, str]:
        """Новый процесс HAProxy: строки ровно из файла и все в работе."""
        self.reloads += 1
        proxies: dict[str, list[dict]] = {}
        for (backend, name), line in server_lines(self.config_path.read_text()).items():
            ip, port = line.address.rsplit(":", 1)
            proxies.setdefault(backend, []).append(server(name, (ip, int(port))))
        self.socket.proxies = [{"name": backend, "servers": rows} for backend, rows in proxies.items()]
        return self.reload_result

    def assert_removal_reloads_haproxy(self, config: str, name: str):
        """Сервер под автоотключением убран из конфига: строку уносит reload, и в работу ей вернуться некуда."""
        self.manager.apply_config(config)
        self.quarantine.apply([("10.0.0.2", 443)], 180, 50, True)
        self.assertEqual(self.socket.row(LB, name)["status"], "MAINT")
        without = server_free(config, name)
        self.assertEqual(self.manager.apply_config(without)[::2], (True, True))
        self.socket.commands.clear()
        self.quarantine.apply([], 180, 50, True)
        self.quarantine.reconcile()
        self.assertNotIn(f"set server {LB}/{name} state ready", self.socket.commands)
        self.assertIsNone(self.socket.row(LB, name))
        self.assertEqual(self.quarantine.quarantined_rows(), frozenset())
        self.assertEqual(self.manager.loaded_config(), without)

    def test_server_of_a_rule_with_a_range_template_is_removed_through_a_reload(self):
        self.assert_removal_reloads_haproxy(RANGED, "srv2")

    def test_server_named_like_a_reserve_row_is_removed_through_a_reload(self):
        self.assert_removal_reloads_haproxy(BASE.replace("server srv2 ", f"server {RESERVE_NAMED} "), RESERVE_NAMED)

    def test_server_removed_on_the_fly_is_not_returned_by_the_quarantine(self):
        self.manager.apply_config(BASE)
        self.quarantine.apply([("10.0.0.2", 443)], 180, 50, True)
        self.assertEqual(self.manager.apply_config(WITHOUT_SRV2), (True, "Config applied without reload: -1 server", False))
        self.quarantine.apply([], 180, 50, True)
        self.assertNotIn(f"set server {LB}/srv2 state ready", self.socket.commands)
        self.assertEqual(self.socket.row(LB, "srv2")["status"], "MAINT")
        sweep = RemovedRows(self.socket.run, self.socket.read, self.manager.loaded_config)
        self.assertEqual(sweep.tick(), [(LB, "srv2")])
        self.quarantine.reconcile()
        self.assertEqual(self.quarantine.quarantined_rows(), frozenset())

    def test_lease_running_out_while_a_removal_is_validated(self):
        self.manager.apply_config(BASE)
        self.quarantine.apply([("10.0.0.2", 443)], 180, 50, True)

        def check_config() -> tuple[bool, str]:
            # Круг автоотключения посреди применения: на диске уже файл без srv2
            self.quarantine.apply([], 180, 50, True)
            return False, "bad"

        self.manager.check_config = check_config
        self.manager.apply_config(WITHOUT_SRV2)
        self.assertNotIn(f"set server {LB}/srv2 state ready", self.socket.commands)
        self.quarantine.reconcile()
        self.assertEqual(self.socket.row(LB, "srv2")["status"], "UP")

    def test_round_waits_while_a_config_that_brings_the_row_back_is_validated(self):
        # srv2 убран на лету и удерживается в обслуживании; конфиг с ним снова будет отклонён
        self.manager.apply_config(BASE)
        self.quarantine.apply([("10.0.0.2", 443)], 180, 50, True)
        self.manager.apply_config(WITHOUT_SRV2)
        self.quarantine.apply([], 180, 50, True)
        events: list[str] = []
        rounds: list[threading.Thread] = []
        waiting: list[bool] = []

        def check_config() -> tuple[bool, str]:
            # На диске уже файл с srv2: круг, ушедший сейчас, вернул бы его в работу
            rounds.append(self.round_in_another_thread(self.quarantine.reconcile, events))
            waiting.append(rounds[0].is_alive())
            return False, "bad"

        self.manager.check_config = check_config
        self.assertEqual(self.manager.apply_config(BASE), (False, "Config validation failed: bad", False))
        rounds[0].join(5)
        self.assertEqual((waiting, events), ([True], ["round"]))
        self.assertNotIn(f"set server {LB}/srv2 state ready", self.socket.commands)
        self.assertEqual(self.socket.row(LB, "srv2")["status"], "MAINT")
        self.assertIn((LB, "srv2"), self.quarantine.quarantined_rows())
        self.assertEqual(self.manager.loaded_config(), WITHOUT_SRV2)


if __name__ == "__main__":
    unittest.main()
