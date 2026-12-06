"""Тесты досрочного разбана (TorrentBlockerService.unban).

Голый unittest: база и сеть подменены. Проверяется, каким серверам уходит разбан, что получает
нода без команды разбана и когда закрывается запись журнала банов.

Запуск из panel/backend:  python -m unittest tests.test_torrent_unban -v
"""

import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    from app.services import torrent_blocker  # noqa: E402
except ImportError as e:  # рантайм панели (sqlalchemy, httpx) не установлен
    raise unittest.SkipTest(f"torrent_blocker requires the panel runtime: {e}")

LOGGER = "app.services.torrent_blocker"
IP = "203.0.113.5"
UNBAN = ("unban", {"ips": [IP]})
BULK_REMOVE = ("bulk-remove", {"ips": [IP], "permanent": False, "direction": "in"})


def server(server_id: int, *, seen_ago: int = 10, caps=None) -> SimpleNamespace:
    return SimpleNamespace(
        id=server_id, name=f"node-{server_id}", url=f"https://10.0.0.{server_id}:9100", is_active=True,
        node_capabilities=caps, last_seen=datetime.now(timezone.utc) - timedelta(seconds=seen_ago),
    )


class FakeNode:
    """Нода отвечает кодом по имени команды; исключение вместо кода — связь оборвалась."""

    def __init__(self, replies: dict):
        self.replies = replies
        self.posts: list[tuple[str, dict]] = []

    async def post(self, url: str, headers=None, json=None, timeout=None) -> SimpleNamespace:
        command = url.rsplit("/", 1)[1]
        self.posts.append((command, json))
        reply = self.replies.get(command, 200)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(status_code=reply)


class UnbanTests(unittest.TestCase):
    def setUp(self):
        self.service = torrent_blocker.TorrentBlockerService()
        self.service._close_ban_records = mock.AsyncMock()
        self.nodes: dict[int, FakeNode] = {}
        for name, fake in (("get_node_client", lambda s: self.nodes[s.id]), ("node_auth_headers", lambda s: {})):
            patcher = mock.patch.object(torrent_blocker, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def unban(self, servers: list, replies: dict[int, dict] | None = None) -> dict:
        self.nodes = {s.id: FakeNode((replies or {}).get(s.id, {})) for s in servers}
        self.service._active_servers = mock.AsyncMock(return_value=servers)
        return asyncio.run(self.service.unban(IP))

    def test_live_node_gets_the_unban_command_and_the_journal_is_closed(self):
        result = self.unban([server(1)])
        self.assertEqual(result, {
            "ip": IP, "total": 1, "lifted": 1, "failed": [], "whole_ip_only": [], "skipped": 0,
        })
        self.assertEqual(self.nodes[1].posts, [UNBAN])
        self.service._close_ban_records.assert_awaited_once_with(IP)

    def test_node_without_the_command_lifts_only_the_whole_ip_ban(self):
        result = self.unban([server(1)], {1: {"unban": 404}})
        self.assertEqual((result["lifted"], result["whole_ip_only"], result["failed"]), (1, ["node-1"], []))
        self.assertEqual(self.nodes[1].posts, [UNBAN, BULK_REMOVE])

    def test_offline_and_closed_nodes_get_nothing(self):
        servers = [server(1, seen_ago=10_000), server(2, caps='{"ipset": "ro"}'), server(3)]
        result = self.unban(servers)
        self.assertEqual((result["total"], result["lifted"], result["skipped"]), (1, 1, 2))
        self.assertEqual((self.nodes[1].posts, self.nodes[2].posts), ([], []))

    def test_journal_stays_when_no_node_lifted_the_ban(self):
        # Иначе адрес пропал бы из таблицы, оставаясь забаненным на всех нодах
        for replies in ({"unban": 500}, {"unban": ConnectionError("")}, {"unban": 404, "bulk-remove": 500}):
            with self.subTest(replies=replies), self.assertLogs(LOGGER, level="WARNING"):
                self.service._close_ban_records.reset_mock()
                result = self.unban([server(1)], {1: replies})
                self.assertEqual((result["lifted"], result["failed"]), (0, ["node-1"]))
                self.service._close_ban_records.assert_not_awaited()

    def test_one_silent_node_does_not_keep_the_address_listed(self):
        with self.assertLogs(LOGGER, level="WARNING"):
            result = self.unban([server(1), server(2)], {2: {"unban": 500}})
        self.assertEqual((result["lifted"], result["failed"]), (1, ["node-2"]))
        self.service._close_ban_records.assert_awaited_once_with(IP)


if __name__ == "__main__":
    unittest.main()
