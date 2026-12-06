"""«Принудительно» firewall-профиля хранится в самом профиле.

Раскатку запускает не только кнопка: правка правил, привязка сервера, очередь
отложенной синхронизации и авто-восстановление идут без участия оператора.
Флаг, живший в запросе кнопки, до них не доезжал — профиль без allow на порт
API нода принимала только из-под руки, а фоновые раскатки получали отказ.

Голый unittest, без PostgreSQL и без сети.
Запуск из panel/backend:  python -m unittest discover -s tests -p "test_*.py"
"""

import inspect
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    from app.models import FirewallProfile  # noqa: E402
    from app.routers import firewall_profiles  # noqa: E402
    from app.services import firewall_profile_sync as fps  # noqa: E402
except ImportError as e:  # рантайм панели (sqlalchemy, asyncpg) не установлен
    raise unittest.SkipTest(f"firewall profiles require the panel runtime: {e}")

PROFILE_ID = 7


def stored_profile(force_apply: bool) -> FirewallProfile:
    return FirewallProfile(
        id=PROFILE_ID, name="edge", description=None, rules_json="[]",
        default_incoming="deny", default_outgoing="allow", position=0, force_apply=force_apply,
    )


class StoredFlagReachesNodesTest(unittest.IsolatedAsyncioTestCase):
    async def force_sent_to_node(self, force_apply: bool) -> list[bool]:
        sent: list[bool] = []

        async def apply(server, rules, default_in, default_out, rules_hash, profile_id, force, queue_failures):
            sent.append(force)
            return fps.SyncResult(server.id, server.name, True, "applied")

        server = SimpleNamespace(id=1, name="node-1")
        linked = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [server]))
        db = SimpleNamespace(execute=mock.AsyncMock(return_value=linked), commit=mock.AsyncMock())

        with mock.patch.object(fps, "server_allows", lambda *_a, **_k: True), \
                mock.patch.object(fps, "is_server_online", lambda _server: True), \
                mock.patch.object(fps, "_sync_single_server", apply):
            # Так раскатку зовёт очередь отложенной синхронизации — без оператора
            await fps.sync_profile_to_servers(stored_profile(force_apply), db, queue_failures=False)
        return sent

    async def test_background_rollout_carries_the_stored_flag(self):
        self.assertEqual(await self.force_sent_to_node(True), [True])
        self.assertEqual(await self.force_sent_to_node(False), [False])

    def test_no_rollout_entry_point_takes_its_own_flag(self):
        for entry in (
            fps.sync_profile_to_servers, firewall_profiles._roll_out_profile,
            firewall_profiles._bg_sync_profile, firewall_profiles.sync_all, firewall_profiles.sync_one,
        ):
            with self.subTest(entry=entry.__name__):
                self.assertNotIn("force", inspect.signature(entry).parameters)


class ProfileKeepsTheFlagTest(unittest.IsolatedAsyncioTestCase):
    async def test_switch_is_saved_and_starts_no_rollout(self):
        profile = stored_profile(False)
        db = SimpleNamespace(commit=mock.AsyncMock(), refresh=mock.AsyncMock())
        background = mock.Mock()

        with mock.patch.object(firewall_profiles, "_get_profile", mock.AsyncMock(return_value=profile)), \
                mock.patch.object(firewall_profiles, "_linked_ssh_ports", mock.AsyncMock(return_value=[])):
            body = await firewall_profiles.update_profile(
                PROFILE_ID, firewall_profiles.ProfileUpdate(force_apply=True), background, db=db, _=None,
            )

        self.assertTrue(profile.force_apply)
        self.assertTrue(body["force_apply"])
        # Правила не менялись: `ufw reset` на каждой ноде ради галочки не нужен
        background.add_task.assert_not_called()

    async def test_other_edits_leave_the_flag_alone(self):
        profile = stored_profile(True)
        db = SimpleNamespace(commit=mock.AsyncMock(), refresh=mock.AsyncMock())

        with mock.patch.object(firewall_profiles, "_get_profile", mock.AsyncMock(return_value=profile)), \
                mock.patch.object(firewall_profiles, "_linked_ssh_ports", mock.AsyncMock(return_value=[])):
            await firewall_profiles.update_profile(
                PROFILE_ID, firewall_profiles.ProfileUpdate(description="edge nodes"), mock.Mock(), db=db, _=None,
            )

        self.assertTrue(profile.force_apply)

    async def test_clone_copies_the_flag(self):
        added: list[FirewallProfile] = []
        no_name_clash = SimpleNamespace(scalar_one_or_none=lambda: None)
        last_position = SimpleNamespace(scalar=lambda: 3)
        db = SimpleNamespace(
            execute=mock.AsyncMock(side_effect=[no_name_clash, last_position]),
            add=added.append, commit=mock.AsyncMock(), refresh=mock.AsyncMock(),
        )

        with mock.patch.object(firewall_profiles, "_get_profile", mock.AsyncMock(return_value=stored_profile(True))):
            body = await firewall_profiles.clone_profile(
                PROFILE_ID, firewall_profiles.CloneRequest(), db=db, _=None,
            )

        self.assertTrue(added[0].force_apply)
        self.assertTrue(body["force_apply"])

    def test_profile_created_before_the_column_reads_as_off(self):
        profile = FirewallProfile(
            id=PROFILE_ID, name="edge", rules_json="[]", default_incoming="deny", default_outgoing="allow",
        )
        self.assertIs(firewall_profiles._profile_to_dict(profile)["force_apply"], False)


if __name__ == "__main__":
    unittest.main()
