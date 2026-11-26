"""Firewall-профиль доезжает до ноды только после белого списка
(app/services/firewall_profile_sync.py).

Запрет входящих пропускает только правила профиля и белый список. Пока списка
на ноде нет, профиль отрезал бы от неё панель и соседние ноды — и довезти
список после этого было бы уже некому.

Голый unittest, без PostgreSQL и без сети: сессия БД, нода и менеджер
блок-листа подменены.
Запуск из panel/backend:  python -m unittest discover -s tests -p "test_*.py"
"""

import os
import sys
import unittest
from types import SimpleNamespace
from typing import Optional
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    from app.services import firewall_profile_sync as fps  # noqa: E402
    from app.services.node_sync_queue import KIND_FIREWALL_PROFILE  # noqa: E402
except ImportError as e:  # рантайм панели (sqlalchemy, asyncpg) не установлен
    raise unittest.SkipTest(f"firewall_profile_sync requires the panel runtime: {e}")

PROFILE_ID = 7
RULES_HASH = "0" * 64


class FakeDb:
    def __init__(self) -> None:
        self.added: list = []
        self.execute = mock.AsyncMock()
        self.commit = mock.AsyncMock()

    async def __aenter__(self) -> "FakeDb":
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    def add(self, row) -> None:
        self.added.append(row)


class AllowlistFirstTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.server = SimpleNamespace(id=1, name="node-1", url="https://node-1:9100", proxy_url=None)
        self.db = FakeDb()
        # Что и в каком порядке ушло на ноду
        self.steps: list[str] = []
        self.allowlist_refusal: Optional[str] = None
        self.enqueue = mock.AsyncMock()
        self.proxy_lockout = mock.AsyncMock(return_value=None)

        node = SimpleNamespace(post=self._apply_profile)
        manager = SimpleNamespace(deliver_allowlist=self._deliver_allowlist)
        for name, replacement in (
            ("async_session_maker", lambda: self.db),
            ("proxy_lockout_message", self.proxy_lockout),
            ("get_node_apply_client", lambda server: node),
            ("node_auth_headers", lambda server: {}),
            ("enqueue", self.enqueue),
            ("get_blocklist_manager", lambda: manager),
        ):
            patcher = mock.patch.object(fps, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _deliver_allowlist(self, server) -> Optional[str]:
        self.steps.append("allowlist")
        return self.allowlist_refusal

    async def _apply_profile(self, url: str, **kwargs) -> SimpleNamespace:
        self.steps.append("profile")
        return SimpleNamespace(
            status_code=200,
            content=b"{}",
            json=lambda: {"success": True, "message": "Profile applied", "rules_hash": RULES_HASH},
        )

    def sync(self, queue_failures: bool = True):
        return fps._sync_single_server(
            self.server, [], "deny", "allow", RULES_HASH, PROFILE_ID,
            force=False, queue_failures=queue_failures,
        )

    async def test_allow_list_reaches_the_node_before_the_profile(self):
        result = await self.sync()
        self.assertEqual(self.steps, ["allowlist", "profile"])
        self.assertTrue(result.success)

    async def test_profile_is_not_sent_without_the_allow_list(self):
        self.allowlist_refusal = "Timeout"
        result = await self.sync()
        self.assertEqual(self.steps, ["allowlist"])
        self.assertFalse(result.success)
        self.assertIn("Timeout", result.message)
        self.assertIn("белый список", result.message.lower())

    async def test_refusal_lands_in_the_profile_log(self):
        self.allowlist_refusal = "HTTP 500"
        await self.sync()
        [entry] = self.db.added
        self.assertEqual((entry.status, entry.server_id, entry.profile_id), ("failed", 1, PROFILE_ID))
        self.assertIn("HTTP 500", entry.message)

    async def test_profile_held_back_is_retried_from_the_queue(self):
        self.allowlist_refusal = "Timeout"
        result = await self.sync()
        self.enqueue.assert_awaited_once_with([1], KIND_FIREWALL_PROFILE, result.message)

    async def test_queue_run_does_not_requeue_itself(self):
        # Очередь повторяет сама: своя постановка долга обнулила бы её выдержку
        self.allowlist_refusal = "Timeout"
        result = await self.sync(queue_failures=False)
        self.assertEqual(self.steps, ["allowlist"])
        self.assertFalse(result.success)
        self.enqueue.assert_not_awaited()

    async def test_profile_refused_for_the_proxy_sends_nothing(self):
        self.proxy_lockout.return_value = "профиль отрезал бы ноду за прокси"
        result = await self.sync()
        self.assertEqual(self.steps, [])
        self.assertFalse(result.success)


if __name__ == "__main__":
    unittest.main()
