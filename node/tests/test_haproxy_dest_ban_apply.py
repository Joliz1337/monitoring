"""Тесты вставки запрета назначений при записи конфига менеджером HAProxy.

Запуск из node:  python -m unittest tests.test_haproxy_dest_ban_apply -v

Вставку держит сам менеджер: она появляется при применении конфига панели и при правке
одиночного правила, переживает рестарт агента и не появляется, когда запрет действовать не может.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.capabilities import UNRESTRICTED, Access, CapabilityPolicy, Domain  # noqa: E402
from app.services import haproxy_manager as hm  # noqa: E402
from app.services.dest_ban_state import DestBanState  # noqa: E402
from app.services.haproxy_manager import HAProxyManager, HAProxyRule  # noqa: E402
from tests.test_haproxy_apply_config import ManagerFixture  # noqa: E402
from tests.test_haproxy_live_apply import BASE, LB, SRV3, FakeHAProxy  # noqa: E402

MIXED = (
    "global\n    stats socket /run/haproxy.sock level admin\n\n# === RULES START ===\n\n"
    "frontend tcp_lb\n    bind *:443\n    mode tcp\n    default_backend backend_tcp_lb\n\n"
    "backend backend_tcp_lb\n    mode tcp\n    balance roundrobin\n"
    "    server a 10.0.0.1:443 check\n    server b 10.0.0.2:443 check\n"
    "# === RULES END ===\n"
)
USE_MIRROR = "use_backend torrent_ok__backend_tcp_lb if torrent_dest_banned"
MIRROR_HEAD = "backend torrent_ok__backend_tcp_lb\n"
UNCHANGED = (True, "Config unchanged, reload skipped", False)
FORBIDDEN_A = frozenset({"10.0.0.1"})


class DestBanFixture(ManagerFixture):
    def setUp(self):
        # None — версию HAProxy сейчас не узнать, список адресов к конфигу не применяется
        self.destinations: frozenset[str] | None = frozenset()
        # Тексты, которые менеджер отдавал на пробную проверку: была ли в них вставка
        self.probed: list[bool] = []
        self.insert_breaks_config = False
        self.haproxy_rejects_everything = False
        super().setUp()

    def make_manager(self) -> HAProxyManager:
        manager = super().make_manager()
        manager._prepare_config = manager._with_dest_ban
        manager._dest_ban_destinations = lambda: self.destinations
        manager._config_text_valid = self.config_text_valid
        return manager

    def config_text_valid(self, text: str) -> tuple[bool, str]:
        has_insert = "torrent_ok__" in text
        self.probed.append(has_insert)
        if self.haproxy_rejects_everything or (has_insert and self.insert_breaks_config):
            return False, "[ALERT] config : proxy 'torrent_ok__backend_tcp_lb' reuses same custom id\nFatal errors found"
        return True, ""

    def file(self) -> str:
        return self.config_path.read_text(encoding="utf-8")

    def reapply(self) -> tuple[bool, str, bool]:
        return self.manager.apply_config(self.manager.get_config())


class DestBanApplyTests(DestBanFixture, unittest.TestCase):
    def test_first_mixed_rule_is_a_reload(self):
        self.manager.apply_config(MIXED)
        self.destinations = FORBIDDEN_A
        success, _message, reloaded = self.reapply()
        self.assertEqual((success, reloaded, self.reloads), (True, True, 2))
        self.assertIn(f"    acl torrent_dest_banned src -f {self.manager.dest_ban_acl_path.as_posix()}\n", self.file())
        self.assertIn(f"    {USE_MIRROR}\n", self.file())
        self.assertEqual(self.file().split(MIRROR_HEAD)[1],
                         "    mode tcp\n    balance roundrobin\n    server b 10.0.0.2:443 check\n# === RULES END ===\n")

    def test_same_list_does_not_reload_again(self):
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(MIXED)
        self.assertEqual(self.reapply(), UNCHANGED)
        self.assertEqual(self.manager.apply_config(MIXED), UNCHANGED)
        self.assertEqual(self.reloads, 1)

    def test_emptied_list_removes_the_insert(self):
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(MIXED)
        self.destinations = frozenset()
        self.assertEqual(self.reapply()[2], True)
        self.assertEqual(self.file(), MIXED)

    def test_config_without_a_list_is_written_untouched_and_makes_no_acl_file(self):
        self.manager.apply_config(MIXED)
        self.assertEqual(self.file(), MIXED)
        self.assertFalse(self.manager.dest_ban_acl_path.exists())

    def test_acl_file_exists_before_the_config_is_checked(self):
        seen: list[bool] = []
        self.manager.check_config = lambda: (seen.append(self.manager.dest_ban_acl_path.exists()) or True, "")
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(MIXED)
        self.assertEqual(seen, [True])

    def test_missing_acl_file_is_recreated(self):
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(MIXED)
        self.manager.dest_ban_acl_path.unlink()
        self.manager.apply_config(MIXED + "# заметка\n")
        self.assertEqual(self.manager.dest_ban_acl_path.read_text(encoding="utf-8"), "")

    def test_reapply_applies_a_changed_list(self):
        self.manager.apply_config(MIXED)
        self.destinations = FORBIDDEN_A
        success, _message, reloaded = self.manager.reapply_dest_ban()
        self.assertEqual((success, reloaded), (True, True))
        self.assertIn(USE_MIRROR, self.file())
        self.assertIsNone(self.manager.reapply_dest_ban())

    def test_reapply_without_a_text_change_leaves_haproxy_alone(self):
        # Файл правили руками, загруженный конфиг неизвестен: apply_config перезагрузил бы HAProxy
        self.config_path.write_text(MIXED, encoding="utf-8")
        self.assertIsNone(self.manager.reapply_dest_ban())
        self.assertEqual(self.reloads, 0)

    def test_reapply_without_a_config_file_writes_nothing(self):
        self.destinations = FORBIDDEN_A
        self.assertIsNone(self.manager.reapply_dest_ban())
        self.assertFalse(self.config_path.exists())

    def test_existing_acl_file_is_not_emptied(self):
        self.manager.dest_ban_acl_path.write_text("203.0.113.5\n", encoding="utf-8")
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(MIXED)
        self.assertEqual(self.manager.dest_ban_acl_path.read_text(encoding="utf-8"), "203.0.113.5\n")


class UnknownVersionTests(DestBanFixture, unittest.TestCase):
    """`haproxy -v` один раз не ответил — это не «HAProxy старый»: вставку из-за сбоя не снимают."""

    def test_existing_insert_survives(self):
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(MIXED)
        with_insert = self.file()
        self.destinations = None
        self.assertEqual(self.reapply(), UNCHANGED)
        self.assertIsNone(self.manager.reapply_dest_ban())
        self.assertEqual((self.file(), self.reloads), (with_insert, 1))

    def test_missing_insert_comes_back_once_the_version_is_known(self):
        self.destinations = None
        self.manager.apply_config(MIXED)
        self.assertEqual(self.file(), MIXED)
        self.destinations = FORBIDDEN_A
        success, _message, reloaded = self.manager.reapply_dest_ban()
        self.assertEqual((success, reloaded), (True, True))
        self.assertIn(USE_MIRROR, self.file())

    def test_acl_file_of_a_kept_insert_is_recreated(self):
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(MIXED)
        self.manager.dest_ban_acl_path.unlink()
        self.destinations = None
        self.manager.reapply_dest_ban()
        self.assertTrue(self.manager.dest_ban_acl_path.exists())


class InsertValidationTests(DestBanFixture, unittest.TestCase):
    """Вставка не должна делать рабочий конфиг непроходящим проверку: иначе встала бы раскатка профиля."""

    def make_manager(self) -> HAProxyManager:
        manager = super().make_manager()
        manager._haproxy_version = lambda: (2, 8)
        return manager

    def test_insert_rejected_by_haproxy_is_left_out_and_reported(self):
        self.destinations = FORBIDDEN_A
        self.insert_breaks_config = True
        with self.assertLogs("app.services.haproxy_manager", level="ERROR") as logs:
            self.assertTrue(self.manager.apply_config(MIXED)[0])
            self.assertEqual(self.manager.apply_config(MIXED), UNCHANGED)
        self.assertEqual(self.file(), MIXED)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.manager.dest_ban_refusal(),
                         "HAProxy rejected the config with the insert: "
                         "[ALERT] config : proxy 'torrent_ok__backend_tcp_lb' reuses same custom id")
        # Пробная проверка идёт один раз на текст: со вставкой и, после отказа, без неё
        self.assertEqual(self.probed, [True, False])

    def test_accepted_insert_is_probed_once_per_text(self):
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(MIXED)
        self.manager.apply_config(MIXED)
        self.manager.reapply_dest_ban()
        self.assertEqual(self.probed, [True])
        self.assertIsNone(self.manager.dest_ban_refusal())

    def test_broken_config_is_not_blamed_on_the_insert(self):
        self.destinations = FORBIDDEN_A
        self.haproxy_rejects_everything = True
        self.manager.apply_config(MIXED)
        self.assertIn(USE_MIRROR, self.file())
        self.assertIsNone(self.manager.dest_ban_refusal())

    def test_insert_is_tried_again_when_the_config_changes(self):
        self.destinations = FORBIDDEN_A
        self.insert_breaks_config = True
        with self.assertLogs("app.services.haproxy_manager", level="ERROR"):
            self.manager.apply_config(MIXED)
        self.insert_breaks_config = False
        self.manager.apply_config(MIXED + "# правка\n")
        self.assertIn(USE_MIRROR, self.file())
        self.assertIsNone(self.manager.dest_ban_refusal())

    def test_rejection_is_forgotten_when_the_list_is_emptied_and_checked_again_when_it_returns(self):
        self.destinations = FORBIDDEN_A
        self.insert_breaks_config = True
        with self.assertLogs("app.services.haproxy_manager", level="ERROR"):
            self.manager.apply_config(MIXED)
        self.destinations = frozenset()
        self.manager.apply_config(MIXED)
        self.assertIsNone(self.manager.dest_ban_refusal())
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(MIXED)
        self.assertEqual(self.file(), MIXED)
        self.assertIsNotNone(self.manager.dest_ban_refusal())


class RuleEditTests(DestBanFixture, unittest.TestCase):
    """Правка одиночного правила пишет файл мимо подготовки конфига панели."""

    def setUp(self):
        super().setUp()
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(MIXED)

    def test_deleting_a_rule_removes_its_mirror(self):
        self.assertEqual(self.manager.delete_rule("lb"), (True, "Rule deleted"))
        self.assertNotIn("torrent_ok__", self.file())
        self.assertNotIn("tcp_lb", self.file())

    def test_adding_a_rule_keeps_the_mirror_of_another(self):
        before = self.file()
        rule = HAProxyRule(name="one", rule_type="tcp", listen_port=8443, target_ip="10.0.0.9", target_port=443)
        self.assertEqual(self.manager.add_rule(rule), (True, "Rule created"))
        self.assertEqual(self.file().count(MIRROR_HEAD), 1)
        self.assertEqual(self.file().count(USE_MIRROR), 1)
        self.assertIn("frontend tcp_one\n", self.file())
        self.assertTrue(self.file().startswith(before.removesuffix("# === RULES END ===\n")), self.file())

    def test_updating_a_rule_rebuilds_the_mirror(self):
        self.assertEqual(self.manager.update_rule("lb", {"target_ip": "10.0.0.7"}), (True, "Rule updated"))
        # Запрещённый адрес из правила ушёл — правило больше не смешанное
        self.assertNotIn("torrent_ok__", self.file())
        self.assertIn("    server a 10.0.0.7:443 check\n", self.file())


class DestBanGateTests(ManagerFixture, unittest.TestCase):
    """Настоящий отбор списка адресов: файл состояния, версия HAProxy, права ноды."""

    def setUp(self):
        self.version: tuple[int, int] | None = (2, 8)
        self.policy = UNRESTRICTED
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        self.state_path = Path(state_dir.name) / "torrent_dest_ban.json"
        self.state = DestBanState(self.state_path)
        for name, value in (("get_dest_ban_state", lambda: self.state), ("get_policy", lambda: self.policy)):
            patcher = mock.patch.object(hm, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()

    def make_manager(self) -> HAProxyManager:
        manager = super().make_manager()
        manager._prepare_config = manager._with_dest_ban
        manager._haproxy_version = lambda: self.version
        manager._config_text_valid = lambda text: (True, "")
        return manager

    def file(self) -> str:
        return self.config_path.read_text(encoding="utf-8")

    def test_unknown_haproxy_version_keeps_the_insert_it_finds(self):
        self.state.update(FORBIDDEN_A, set(), 1)
        self.manager.apply_config(MIXED)
        with_insert = self.file()
        self.version = None
        self.assertEqual(self.manager.apply_config(with_insert), UNCHANGED)
        self.assertEqual((self.file(), self.reloads), (with_insert, 1))

    def test_list_from_the_state_reaches_the_config(self):
        self.state.update(FORBIDDEN_A, set(), 1)
        self.manager.apply_config(MIXED)
        self.assertIn(USE_MIRROR, self.file())
        self.assertIsNone(self.manager.dest_ban_refusal())

    def test_restart_keeps_the_insert(self):
        self.state.update(FORBIDDEN_A, set(), 1)
        self.manager.apply_config(MIXED)
        before = self.file()
        # Новый процесс агента: состояние читается с диска раньше первого применения конфига
        self.state = DestBanState(self.state_path)
        self.restart_agent()
        self.assertEqual(self.manager.apply_config(self.manager.get_config()), UNCHANGED)
        self.assertEqual((self.file(), self.reloads), (before, 1))

    def test_old_haproxy_gets_no_insert(self):
        self.version = (2, 6)
        self.state.update(FORBIDDEN_A, set(), 1)
        self.manager.apply_config(MIXED)
        self.assertEqual(self.file(), MIXED)
        self.assertEqual(self.manager.dest_ban_refusal(), "HAProxy 2.6 is older than 2.8")

    def test_unknown_haproxy_version_gets_no_insert(self):
        self.version = None
        self.state.update(FORBIDDEN_A, set(), 1)
        self.manager.apply_config(MIXED)
        self.assertEqual(self.file(), MIXED)
        self.assertEqual(self.manager.dest_ban_refusal(), "HAProxy is not installed or its version is unknown")

    def test_closed_haproxy_capability_gets_no_insert(self):
        self.policy = CapabilityPolicy(
            grants={Domain.HAPROXY: Access.READ, Domain.IPSET: Access.WRITE}, unknown_tokens=(), unrestricted=False,
        )
        self.state.update(FORBIDDEN_A, set(), 1)
        self.manager.apply_config(MIXED)
        self.assertEqual(self.file(), MIXED)
        self.assertEqual(self.manager.dest_ban_refusal(), "HAProxy changes are closed by NODE_CAPABILITIES")

    def test_empty_list_never_asks_the_haproxy_version(self):
        def version() -> tuple[int, int]:
            raise AssertionError("haproxy -v must not run for a node without the list")

        self.manager._haproxy_version = version
        self.manager.apply_config(MIXED)
        self.assertEqual(self.file(), MIXED)


class LiveDestBanTests(DestBanFixture, unittest.TestCase):
    """Смена состава запрещённых серверов меняет только строки server второго набора."""

    def setUp(self):
        self.haproxy = FakeHAProxy(BASE)
        super().setUp()

    def make_manager(self) -> HAProxyManager:
        manager = super().make_manager()
        manager.runtime_command = self.haproxy.run
        manager.read_live_proxies = self.haproxy.read
        manager._haproxy_version = lambda: (2, 8)
        return manager

    def test_changed_set_of_forbidden_servers_goes_without_reload(self):
        self.destinations = FORBIDDEN_A
        self.manager.apply_config(BASE + SRV3)
        self.haproxy.rows = FakeHAProxy(self.file()).rows
        self.destinations = frozenset({"10.0.0.1", "10.0.0.2"})
        success, message, reloaded = self.reapply()
        self.assertEqual((success, reloaded, self.reloads), (True, False, 1), message)
        self.assertTrue(message.startswith("Config applied without reload"), message)
        self.assertTrue(any(f"torrent_ok__{LB}/srv2" in command for command in self.haproxy.commands),
                        self.haproxy.commands)
        self.assertNotIn("srv2", self.file().split(f"backend torrent_ok__{LB}\n")[1])


if __name__ == "__main__":
    unittest.main()
