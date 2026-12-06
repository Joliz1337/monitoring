"""Тесты рассылки запрета назначений релеям (app/services/torrent_dest_ban_sender.py).

Голый unittest: база, сеть и очередь подменены. Проверяется, когда список уходит релеям,
что в запросе и кому достаётся долг в очереди.

Запуск из panel/backend:  python -m unittest tests.test_torrent_dest_ban_sender -v
"""

import asyncio
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    from app.services import node_sync_queue  # noqa: E402
    from app.services import torrent_blocker  # noqa: E402
    from app.services import torrent_dest_ban_sender as sender_module  # noqa: E402
    from app.services.node_capabilities import Capability  # noqa: E402
    from app.services.server_ip_owners import IpOwner  # noqa: E402
    from app.services.torrent_dest_ban_sender import (  # noqa: E402
        DestBanSender,
        Inputs,
        RelaySend,
        inactive_reason,
    )
except ImportError as e:  # рантайм панели (sqlalchemy, httpx) не установлен
    raise unittest.SkipTest(f"torrent_dest_ban_sender requires the panel runtime: {e}")

LOGGER = "app.services.torrent_dest_ban_sender"
ACTIVE = {"success": True, "enforcers": [{"name": "haproxy", "active": True, "reason": None, "rules": 1}]}
OLD_HAPROXY = {"success": True, "enforcers": [
    {"name": "haproxy", "active": False, "reason": "HAProxy 2.6 is older than 2.8", "rules": 0},
]}
SYNC = {"ips": [], "destinations": ["10.0.0.1", "10.0.0.10"], "timeout": 1}


def server(server_id: int, *, profile=None, version: str = "10.36.3", seen_ago: int = 10, caps=None) -> SimpleNamespace:
    return SimpleNamespace(
        id=server_id, name=f"node-{server_id}", url=f"https://10.0.0.{server_id}:9100", is_active=True, folder=None,
        active_haproxy_profile_id=profile, node_version=version, node_capabilities=caps,
        last_seen=datetime.now(timezone.utc) - timedelta(seconds=seen_ago),
    )


class FakeSender(DestBanSender):
    def __init__(self, world: "SenderFixture"):
        super().__init__()
        self._world = world

    async def _read_inputs(self) -> Inputs:
        return Inputs(self._world.settings, list(self._world.servers), dict(self._world.owners))

    async def _read_relays(self, server_ids=None) -> list:
        return [s for s in self._world.servers if server_ids is None or s.id in server_ids]

    async def _post(self, relay, payload: dict) -> tuple[int, object]:
        self._world.posts.append((relay.id, payload))
        outcome = self._world.outcomes.get(relay.id, (200, ACTIVE))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class SenderFixture(unittest.TestCase):
    def setUp(self):
        # Сервер 1 — выходная нода с запретом, 2 — исключён из банов (торренты разрешены), 10 — релей
        self.servers = [server(1), server(2), server(10, profile=7)]
        self.owners = {
            "10.0.0.1": IpOwner(1, "node-1"), "10.0.0.2": IpOwner(2, "node-2"), "10.0.0.10": IpOwner(10, "node-10"),
        }
        self.settings = SimpleNamespace(
            enabled=True, dest_ban_enabled=True, server_mode="exclude",
            excluded_servers=json.dumps([{"id": 2, "ports": []}]), included_servers=None,
            excluded_folders=None, included_folders=None,
        )
        self.posts: list[tuple[int, dict]] = []
        self.outcomes: dict[int, object] = {}
        self.sender = FakeSender(self)
        self.enqueue = mock.AsyncMock()
        patcher = mock.patch.object(sender_module, "enqueue", self.enqueue)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sync(self) -> None:
        asyncio.run(self.sender.sync_if_changed())

    def catch(self, ips: list[str], ban_seconds: int = 1800) -> RelaySend:
        async def run() -> RelaySend:
            return await self.sender.send_catch(ips, ban_seconds, asyncio.Semaphore(30))

        return asyncio.run(run())


class SyncTests(SenderFixture):
    def test_list_is_pushed_once_until_it_changes(self):
        self.sync()
        self.sync()
        self.assertEqual(self.posts, [(10, SYNC)])
        self.owners["10.0.0.3"] = IpOwner(1, "node-1")
        self.sync()
        self.assertEqual(self.posts[1], (10, {**SYNC, "destinations": ["10.0.0.1", "10.0.0.10", "10.0.0.3"]}))

    def test_switch_off_pushes_an_empty_list(self):
        self.sync()
        self.settings.dest_ban_enabled = False
        self.sync()
        self.assertEqual(self.posts[1], (10, {**SYNC, "destinations": []}))

    def test_disabled_blocker_pushes_an_empty_list(self):
        self.sync()
        self.settings.enabled = False
        self.sync()
        self.assertEqual(self.posts[1], (10, {**SYNC, "destinations": []}))

    def test_missing_settings_mean_an_empty_list(self):
        self.settings = None
        self.sync()
        self.assertEqual(self.posts, [(10, {**SYNC, "destinations": []})])

    def test_first_sync_after_a_panel_restart_goes_out_even_when_empty(self):
        # Панель перезапустили и сразу выключили запрет: у релеев мог остаться прежний список
        self.settings.dest_ban_enabled = False
        self.sync()
        self.sync()
        self.assertEqual(self.posts, [(10, {**SYNC, "destinations": []})])

    def test_failed_and_offline_relays_go_to_the_queue(self):
        self.servers += [server(11, profile=7, seen_ago=3600), server(12, profile=7), server(13, profile=7)]
        self.outcomes = {12: (500, None), 13: TimeoutError("timed out")}
        self.sync()
        self.assertEqual(sorted(relay_id for relay_id, _ in self.posts), [10, 12, 13])
        self.enqueue.assert_awaited_once()
        ids, kind = self.enqueue.await_args.args[:2]
        self.assertEqual((sorted(ids), kind), ([11, 12, 13], node_sync_queue.KIND_TORRENT_DEST_BAN))
        # Список считается разосланным: недошедшее доставит очередь
        self.posts.clear()
        self.sync()
        self.assertEqual(self.posts, [])

    def test_nothing_to_queue_means_no_queue_call(self):
        self.sync()
        self.enqueue.assert_not_awaited()

    def test_outdated_relays_are_named_when_the_list_goes_out(self):
        self.servers.append(server(14, profile=7, version="10.36.2"))
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.sync()
        self.assertIn("node-14", logs.output[0])
        self.assertEqual([relay_id for relay_id, _ in self.posts], [10])

    def test_outdated_relays_are_named_once_and_only_while_the_ban_is_on(self):
        self.servers.append(server(14, profile=7, version="10.36.2"))
        self.settings.dest_ban_enabled = False
        with self.assertNoLogs(LOGGER, level="WARNING"):
            self.sync()
        self.settings.dest_ban_enabled = True
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.sync()
            self.owners["10.0.0.3"] = IpOwner(1, "node-1")
            self.sync()
        self.assertEqual(len(logs.records), 1)

    def test_address_the_node_would_reject_is_left_out_and_named_once(self):
        # Нода отклоняет запрос целиком из-за одного адреса: такой адрес не должен снять запрет со всех релеев
        self.owners["пример.рф"] = IpOwner(1, "node-1")
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.sync()
            self.owners["10.0.0.3"] = IpOwner(1, "node-1")
            self.sync()
        self.assertEqual(self.posts[0], (10, SYNC))
        self.assertEqual(len(logs.records), 1)
        self.assertIn("пример.рф", logs.output[0])

    def test_inactive_enforcer_is_logged_once_with_the_relay_name(self):
        self.outcomes = {10: (200, OLD_HAPROXY)}
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.sync()
            self.catch(["203.0.113.5"])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("node-10", logs.output[0])
        self.assertIn("HAProxy 2.6 is older than 2.8", logs.output[0])
        self.enqueue.assert_not_awaited()


class CatchTests(SenderFixture):
    def test_catch_carries_ips_timeout_and_the_full_list(self):
        result = self.catch(["203.0.113.5"])
        self.assertEqual(self.posts, [(10, {"ips": ["203.0.113.5"], "destinations": ["10.0.0.1", "10.0.0.10"], "timeout": 1800})])
        self.assertEqual(result, RelaySend(sent=1, succeeded=1, applied=1))

    def test_relay_where_the_ban_changed_nothing_is_not_counted_as_applied(self):
        # Ответил 200, но запрет не действует или смешанных правил нет: поимка на этом релее ничего не сделала
        for body in (OLD_HAPROXY, {"success": True, "enforcers": [{"name": "haproxy", "active": True, "rules": 0}]}, None):
            with self.subTest(body=body):
                self.outcomes = {10: (200, body)}
                with self.assertLogs(LOGGER, level="WARNING") if body is OLD_HAPROXY else self.assertNoLogs(LOGGER):
                    self.assertEqual(self.catch(["203.0.113.5"]), RelaySend(sent=1, succeeded=1, applied=0))

    def test_catch_counts_as_the_list_being_pushed(self):
        self.catch(["203.0.113.5"])
        self.posts.clear()
        self.sync()
        self.assertEqual(self.posts, [])

    def test_catch_with_an_empty_list_sends_nothing(self):
        self.settings.dest_ban_enabled = False
        self.assertEqual(self.catch(["203.0.113.5"]), RelaySend(sent=0, succeeded=0))
        self.assertEqual(self.posts, [])

    def test_failed_relay_is_counted_and_queued(self):
        self.outcomes = {10: (502, None)}
        self.assertEqual(self.catch(["203.0.113.5"]), RelaySend(sent=1, succeeded=0))
        self.assertEqual(self.enqueue.await_args.args[:2], ([10], node_sync_queue.KIND_TORRENT_DEST_BAN))


class QueueHandlerTests(SenderFixture):
    def push(self, server_ids: list[int]) -> dict:
        return asyncio.run(self.sender.push_to_servers(server_ids))

    def test_queue_handler_sends_the_current_list(self):
        self.sync()
        self.posts.clear()
        # Долг записан при старом списке, а к доставке настройки уже другие
        self.settings.excluded_servers = json.dumps([{"id": 1, "ports": []}, {"id": 2, "ports": []}])
        self.assertEqual(self.push([10]), {10: None})
        self.assertEqual(self.posts, [(10, {**SYNC, "destinations": ["10.0.0.10"]})])

    def test_queue_handler_reports_a_failure(self):
        self.outcomes = {10: (500, None)}
        self.assertEqual(self.push([10]), {10: "HTTP 500"})
        self.enqueue.assert_not_awaited()

    def test_queue_handler_closes_debts_of_servers_that_cannot_take_the_ban(self):
        self.servers += [server(14, profile=7, version="10.36.2"), server(15, profile=7, caps='{"haproxy": "ro"}')]
        self.assertEqual(self.push([1, 14, 15, 99]), {1: None, 14: None, 15: None, 99: None})
        self.assertEqual(self.posts, [])


class InactiveReasonTest(unittest.TestCase):
    def test_reason_of_the_inactive_enforcer(self):
        self.assertIsNone(inactive_reason(ACTIVE))
        self.assertEqual(inactive_reason(OLD_HAPROXY), "HAProxy 2.6 is older than 2.8")

    def test_unexpected_body_is_not_a_reason(self):
        for body in (None, [], {"enforcers": "x"}, {"enforcers": [1]}, {}):
            with self.subTest(body=body):
                self.assertIsNone(inactive_reason(body))


class QueueKindTest(unittest.TestCase):
    def test_dest_ban_kind_has_a_handler_and_needs_ipset(self):
        kind = node_sync_queue.KIND_TORRENT_DEST_BAN
        self.assertIs(node_sync_queue.KIND_CAPABILITIES[kind], Capability.IPSET)
        handler = node_sync_queue.NodeSyncQueue()._handlers()[kind]
        self.assertEqual(handler, sender_module.get_dest_ban_sender().push_to_servers)


class BlockerCycleTests(unittest.TestCase):
    """Цикл блокировщика: список сверяется на каждом витке, поимка уходит и релеям."""

    def setUp(self):
        self.dest_ban_days = 0
        self.service = torrent_blocker.TorrentBlockerService()
        self.sender = SimpleNamespace(
            sync_if_changed=mock.AsyncMock(),
            send_catch=mock.AsyncMock(return_value=RelaySend(sent=2, succeeded=1, applied=1)),
        )
        patcher = mock.patch.object(torrent_blocker, "get_dest_ban_sender", lambda: self.sender)
        patcher.start()
        self.addCleanup(patcher.stop)

    def settings(self, enabled: bool) -> SimpleNamespace:
        return SimpleNamespace(
            enabled=enabled, poll_interval_minutes=5, ban_duration_minutes=30, server_mode="exclude",
            excluded_servers=None, included_servers=None, excluded_folders=None, included_folders=None,
            dest_ban_days=self.dest_ban_days, webhook_enabled=False, webhook_url=None,
        )

    def test_disabled_blocker_still_compares_the_list(self):
        self.service._get_settings = mock.AsyncMock(return_value=self.settings(False))
        self.service._poll_cycle = mock.AsyncMock()
        self.assertEqual(asyncio.run(self.service._iteration()), 300)
        self.sender.sync_if_changed.assert_awaited_once()
        self.service._poll_cycle.assert_not_awaited()

    def test_list_is_compared_before_the_cycle(self):
        order: list[str] = []
        self.sender.sync_if_changed.side_effect = lambda: order.append("sync")
        self.service._get_settings = mock.AsyncMock(return_value=self.settings(True))
        self.service._poll_cycle = mock.AsyncMock(side_effect=lambda: order.append("cycle"))
        self.assertEqual(asyncio.run(self.service._iteration()), 300)
        self.assertEqual(order, ["sync", "cycle"])

    def test_failed_list_sync_does_not_cancel_the_cycle(self):
        self.sender.sync_if_changed.side_effect = RuntimeError("boom")
        self.service._get_settings = mock.AsyncMock(return_value=self.settings(True))
        self.service._poll_cycle = mock.AsyncMock()
        with self.assertLogs("app.services.torrent_blocker", level="ERROR"):
            asyncio.run(self.service._iteration())
        self.service._poll_cycle.assert_awaited_once()

    def run_cycle(self, node_results: dict) -> tuple:
        record = {"report": {"actionReport": {"ip": "203.0.113.5"}, "xrayReport": {}}, "user": {}, "node": {}}
        api = SimpleNamespace(
            get_torrent_blocker_reports=mock.AsyncMock(return_value={"records": [record], "total": 1}),
            truncate_torrent_blocker_reports=mock.AsyncMock(), close=mock.AsyncMock(),
        )
        self.service._get_settings = mock.AsyncMock(return_value=self.settings(True))
        self.service._get_remnawave_api = mock.AsyncMock(return_value=api)
        self.service._send_to_nodes = mock.AsyncMock(return_value=node_results)
        self.service._record_bans = mock.AsyncMock()
        self.service._update_status = mock.AsyncMock()
        asyncio.run(self.service._poll_cycle())
        return self.service._update_status.await_args.args, api

    def test_catch_goes_to_relays_and_into_the_status(self):
        (status, message, _reports, banned), api = self.run_cycle({5: {"success": True, "added": 1}})
        self.assertEqual((status, banned), ("success", 1))
        self.assertEqual(message, "Banned 1 IPs on 1/1 nodes; dest-ban relays 1/2")
        ips, ban_seconds, _sem = self.sender.send_catch.await_args.args
        self.assertEqual((ips, ban_seconds), (["203.0.113.5"], 1800))
        api.truncate_torrent_blocker_reports.assert_awaited_once()

    def test_relays_hold_the_caught_longer_than_the_nodes_ban_them(self):
        self.dest_ban_days = 7
        self.run_cycle({5: {"success": True, "added": 1}})
        _ips, relay_timeout, _sem = self.sender.send_catch.await_args.args
        _ips, node_timeout, _scope, _sem = self.service._send_to_nodes.await_args.args
        self.assertEqual((relay_timeout, node_timeout), (7 * 86400, 1800))

    def test_relay_alone_makes_the_cycle_a_success(self):
        (status, message, _reports, _banned), api = self.run_cycle({})
        self.assertEqual((status, message), ("success", "Banned 1 IPs on 0/0 nodes; dest-ban relays 1/2"))
        self.service._record_bans.assert_awaited_once()
        api.truncate_torrent_blocker_reports.assert_awaited_once()

    def test_relay_that_changed_nothing_does_not_clear_the_reports(self):
        # Ноды с баном не ответили, а релеи приняли запрос, но запрет на них ничего не изменил:
        # стёртые отчёты Remnawave уже не дали бы повторить бан на нодах
        self.sender.send_catch.return_value = RelaySend(sent=2, succeeded=2, applied=0)
        (status, message, _reports, _banned), api = self.run_cycle({})
        self.assertEqual((status, message), ("error", "Banned 1 IPs on 0/0 nodes; dest-ban relays 2/2"))
        self.service._record_bans.assert_not_awaited()
        api.truncate_torrent_blocker_reports.assert_not_awaited()

    def test_failed_relay_send_does_not_lose_the_node_bans(self):
        self.sender.send_catch.side_effect = RuntimeError("boom")
        with self.assertLogs("app.services.torrent_blocker", level="ERROR"):
            (status, message, _reports, _banned), _api = self.run_cycle({5: {"success": True, "added": 1}})
        self.assertEqual((status, message), ("success", "Banned 1 IPs on 1/1 nodes"))

    def test_no_relays_keeps_the_status_line_as_before(self):
        self.sender.send_catch.return_value = RelaySend(sent=0, succeeded=0)
        (status, message, _reports, _banned), _api = self.run_cycle({5: {"success": True, "added": 1}})
        self.assertEqual((status, message), ("success", "Banned 1 IPs on 1/1 nodes"))


if __name__ == "__main__":
    unittest.main()
