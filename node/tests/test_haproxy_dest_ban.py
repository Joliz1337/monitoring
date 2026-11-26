"""Тесты исполнителя запрета назначений для HAProxy (services/haproxy_dest_ban).

Запуск из node:  python -m unittest tests.test_haproxy_dest_ban -v

Менеджер HAProxy и хост подменены: сокет записывает команды и отвечает по сценарию,
`ss` на хосте — тоже.
"""

import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.dest_ban import EnforcerStatus  # noqa: E402
from app.services.haproxy_dest_ban import ADD_BATCH, HAProxyDestBan  # noqa: E402
from app.services.haproxy_dest_ban_config import apply_dest_ban  # noqa: E402

LOGGER = "app.services.haproxy_dest_ban"
CLIENT = "203.0.113.5"
PLAIN = (
    "global\n    stats socket /run/haproxy.sock level admin\n"
    "frontend tcp_lb\n    bind *:443\n    default_backend backend_tcp_lb\n"
    "backend backend_tcp_lb\n    server a 10.0.0.1:443 check\n    server b 10.0.0.2:443 check\n"
)


class FakeManager:
    def __init__(self, directory: Path):
        self.dest_ban_acl_path = directory / "torrent-dest-ban.acl"
        self.acl = self.dest_ban_acl_path.as_posix()
        self.config = apply_dest_ban(PLAIN, {"10.0.0.1"}, self.acl)
        self.commands: list[str] = []
        self.replies: dict[str, str] = {}
        self.socket_error: Optional[OSError] = None
        self.running = True
        self.refusal: Optional[str] = None
        self.reapply_result: Optional[tuple[bool, str, bool]] = None
        self.reapplied = 0
        self.settled_depth = 0
        self.unsettled_actions: list[str] = []
        self.pid: Optional[str] = "100"

    def get_config(self) -> str:
        return self.config

    def is_running(self) -> bool:
        return self.running

    def dest_ban_refusal(self) -> Optional[str]:
        return self.refusal

    def reapply_dest_ban(self) -> Optional[tuple[bool, str, bool]]:
        self.reapplied += 1
        return self.reapply_result

    def worker_pid(self) -> Optional[str]:
        if self.socket_error is not None:
            raise self.socket_error
        return self.pid

    @contextmanager
    def config_settled(self):
        self.settled_depth += 1
        try:
            yield
        finally:
            self.settled_depth -= 1

    def runtime_command(self, command: str) -> str:
        if not self.settled_depth:
            self.unsettled_actions.append(command)
        self.commands.append(command)
        if self.socket_error is not None:
            raise self.socket_error
        for prefix, reply in self.replies.items():
            if command.startswith(prefix):
                return reply
        return "New version created: 7\n" if command.startswith("prepare acl") else "\n"


TWO_SOCKETS = "ESTAB 0 0 198.51.100.1:443 203.0.113.5:50001\nESTAB 0 0 198.51.100.1:443 203.0.113.5:50002\n"


class FakeHost:
    """`ss` на хосте: open_sockets — что он показывает по фильтру, closed — что печатает `ss -K`."""

    def __init__(self):
        self.commands: list[str] = []
        self.open_sockets = TWO_SOCKETS
        self.closed = TWO_SOCKETS
        self.success = True

    def execute_sync(self, command: str, timeout: int = 30) -> SimpleNamespace:
        self.commands.append(command)
        stdout = self.closed if " -K " in command else self.open_sockets
        return SimpleNamespace(success=self.success, stdout=stdout, stderr="" if self.success else "boom")


class EnforcerFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.manager = FakeManager(Path(tmp.name))
        self.host = FakeHost()
        self.sweeps_requested = 0
        self.enforcer = HAProxyDestBan(self.manager, self.host, request_sweep=self.request_sweep)

    def request_sweep(self) -> None:
        self.sweeps_requested += 1

    def acl_file(self) -> str:
        return self.manager.dest_ban_acl_path.read_text(encoding="utf-8")


class ClientListTests(EnforcerFixture):
    def test_list_is_replaced_atomically_in_batches(self):
        clients = frozenset(f"203.0.113.{n}" for n in range(1, 251))
        self.enforcer.clients_changed(clients)
        acl = self.manager.acl
        self.assertEqual(self.manager.commands[0], f"prepare acl {acl}")
        self.assertEqual(self.manager.commands[-1], f"commit acl @7 {acl}")
        adds = self.manager.commands[1:-1]
        self.assertEqual([len(batch.split("; ")) for batch in adds], [ADD_BATCH, ADD_BATCH, 50])
        added = {command.removeprefix(f"add acl @7 {acl} ") for batch in adds for command in batch.split("; ")}
        self.assertEqual(added, clients)
        self.assertEqual(self.acl_file().split(), sorted(clients))

    def test_last_client_gone_empties_the_file_and_the_live_list(self):
        self.enforcer.clients_changed(frozenset({CLIENT}))
        self.manager.commands.clear()
        self.enforcer.clients_changed(frozenset())
        self.assertEqual(self.manager.commands, [f"prepare acl {self.manager.acl}", f"commit acl @7 {self.manager.acl}"])
        self.assertEqual(self.acl_file(), "")

    def test_node_without_the_ban_gets_no_empty_file(self):
        self.manager.config = PLAIN
        self.enforcer.clients_changed(frozenset())
        self.assertFalse(self.manager.dest_ban_acl_path.exists())
        self.assertEqual(self.manager.commands, [])

    def test_node_without_the_haproxy_directory_is_left_alone(self):
        self.manager.dest_ban_acl_path = self.manager.dest_ban_acl_path.parent / "absent" / "torrent-dest-ban.acl"
        with self.assertNoLogs(LOGGER, level="WARNING"):
            self.enforcer.clients_changed(frozenset({CLIENT}))
        self.assertFalse(self.manager.dest_ban_acl_path.parent.exists())
        self.manager.commands.clear()
        self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands, [])

    def test_file_is_written_even_when_haproxy_is_stopped(self):
        self.manager.socket_error = OSError("Connection refused")
        self.manager.running = False
        with self.assertNoLogs(LOGGER, level="WARNING"):
            self.enforcer.clients_changed(frozenset({CLIENT}))
        self.assertEqual(self.acl_file(), f"{CLIENT}\n")
        self.manager.commands.clear()
        self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands, [])

    def test_config_without_the_insert_skips_the_socket(self):
        self.manager.config = PLAIN
        self.enforcer.clients_changed(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands, [])
        self.assertEqual(self.acl_file(), f"{CLIENT}\n")

    def test_unknown_acl_is_not_a_debt(self):
        self.manager.replies["prepare acl"] = "Unknown ACL identifier. Please use #<id> or <file>.\n"
        with self.assertNoLogs(LOGGER, level="WARNING"):
            self.enforcer.clients_changed(frozenset({CLIENT}))
        self.manager.commands.clear()
        self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands, [])

    def test_refused_replace_is_retried_and_warned_once(self):
        self.manager.replies["add acl"] = "Out of memory error.\n"
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.enforcer.clients_changed(frozenset({CLIENT}))
            self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn(f"commit acl @7 {self.manager.acl}", self.manager.commands)
        del self.manager.replies["add acl"]
        self.manager.commands.clear()
        self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands[-1], f"commit acl @7 {self.manager.acl}")
        self.manager.commands.clear()
        self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands, [])

    def test_silent_socket_of_a_running_haproxy_is_a_debt(self):
        self.manager.socket_error = TimeoutError("timed out")
        with self.assertLogs(LOGGER, level="WARNING"):
            self.enforcer.clients_changed(frozenset({CLIENT}))
        self.manager.socket_error = None
        self.manager.commands.clear()
        self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands[-1], f"commit acl @7 {self.manager.acl}")

    def test_reloaded_haproxy_gets_the_list_again(self):
        # Reload мог прочитать файл до записи, а команды сокета — уйти прежнему процессу
        self.enforcer.clients_changed(frozenset({CLIENT}))
        self.manager.commands.clear()
        self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands, [])
        self.manager.pid = "200"
        self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands[-1], f"commit acl @7 {self.manager.acl}")
        self.manager.commands.clear()
        self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands, [])

    def test_retry_on_a_node_without_the_insert_asks_haproxy_nothing(self):
        self.manager.config = PLAIN
        self.manager.pid = None
        self.enforcer.retry(frozenset({CLIENT}))
        self.assertEqual(self.manager.commands, [])

    def test_replace_runs_inside_config_settled(self):
        self.enforcer.clients_changed(frozenset({CLIENT}))
        self.assertEqual(self.manager.unsettled_actions, [])
        self.assertEqual(len(self.manager.commands), 3)


class CloseConnectionsTests(EnforcerFixture):
    def test_close_targets_only_guarded_ports(self):
        self.assertEqual(self.enforcer.close_connections({CLIENT}), 2)
        self.assertEqual(self.host.commands, [
            "ss -H -t '( dst 203.0.113.5 ) and ( sport = :443 )'",
            "ss -K -H -t '( dst 203.0.113.5 ) and ( sport = :443 )'",
        ])

    def test_port_ranges_and_several_clients(self):
        self.manager.config = self.manager.config.replace("bind *:443", "bind *:443\n    bind *:9000-9010")
        self.enforcer.close_connections({"203.0.113.6", CLIENT})
        self.assertEqual(self.host.commands[1], (
            "ss -K -H -t '( dst 203.0.113.5 or dst 203.0.113.6 ) and "
            "( sport = :443 or ( sport >= :9000 and sport <= :9010 ) )'"
        ))

    def test_client_without_open_connections_is_not_touched(self):
        self.host.open_sockets = ""
        with self.assertNoLogs(LOGGER, level="WARNING"):
            self.assertEqual(self.enforcer.close_connections({CLIENT}), 0)
        self.assertEqual(self.host.commands, ["ss -H -t '( dst 203.0.113.5 ) and ( sport = :443 )'"])

    def test_kernel_that_cannot_destroy_sockets_is_warned_once(self):
        # Ядро без CONFIG_INET_DIAG_DESTROY: ss -K завершается успешно и ничего не закрывает
        self.host.closed = ""
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.assertEqual(self.enforcer.close_connections({CLIENT}), 0)
            self.assertEqual(self.enforcer.close_connections({CLIENT}), 0)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("CONFIG_INET_DIAG_DESTROY", logs.output[0])

    def test_accept_proxy_only_rule_closes_nothing(self):
        self.manager.config = self.manager.config.replace("bind *:443", "bind *:443 accept-proxy")
        self.assertEqual(self.enforcer.close_connections({CLIENT}), 0)
        self.assertEqual(self.host.commands, [])

    def test_no_clients_runs_nothing(self):
        self.assertEqual(self.enforcer.close_connections(set()), 0)
        self.assertEqual(self.host.commands, [])

    def test_failed_ss_is_warned_once_and_counts_zero(self):
        self.host.success = False
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.assertEqual(self.enforcer.close_connections({CLIENT}), 0)
            self.assertEqual(self.enforcer.close_connections({CLIENT}), 0)
        self.assertEqual(len(logs.records), 1)


class ConfigAndStatusTests(EnforcerFixture):
    def test_destinations_changed_reports_a_changed_config(self):
        self.assertFalse(self.enforcer.destinations_changed())
        for result in ((True, "Config applied and reloaded", True), (True, "Config applied without reload: -1 server", False)):
            with self.subTest(result=result):
                self.manager.reapply_result = result
                self.assertTrue(self.enforcer.destinations_changed())

    def test_failed_reapply_is_logged_once(self):
        self.manager.reapply_result = (False, "Config validation failed: boom", False)
        with self.assertLogs(LOGGER, level="ERROR") as logs:
            self.assertFalse(self.enforcer.destinations_changed())
            self.assertFalse(self.enforcer.destinations_changed())
        self.assertEqual(len(logs.records), 1)

    def test_rebuilt_config_asks_for_a_sweep_of_removed_rows(self):
        # Строки второго набора, убранные через сокет, стоят в MAINT, пока их не удалит круг удалённых строк
        self.enforcer.destinations_changed()
        self.assertEqual(self.sweeps_requested, 0)
        self.manager.reapply_result = (True, "Config applied without reload: -1 server", False)
        self.enforcer.destinations_changed()
        self.assertEqual(self.sweeps_requested, 1)

    def test_status_counts_guarded_rules(self):
        self.assertEqual(self.enforcer.status(), EnforcerStatus("haproxy", True, None, 1))

    def test_status_names_the_refusal(self):
        self.manager.refusal = "HAProxy 2.6 is older than 2.8"
        self.assertEqual(self.enforcer.status(), EnforcerStatus("haproxy", False, "HAProxy 2.6 is older than 2.8", 0))


if __name__ == "__main__":
    unittest.main()
