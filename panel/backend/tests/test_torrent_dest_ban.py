"""Тесты расчёта запрета назначений (app/services/torrent_dest_ban.py).

Голый unittest, без PostgreSQL и без сети: какие серверы запрещены, какие адреса уходят
релеям, как долго помнится пропавший адрес, каким релеям список шлётся.

Запуск из panel/backend:  python -m unittest tests.test_torrent_dest_ban -v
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
    from sqlalchemy.dialects import postgresql  # noqa: E402

    from app.services.server_ip_owners import IpOwner  # noqa: E402
    from app.services.torrent_ban_scope import BanScope, ServerList, ServerMode, ServerRule  # noqa: E402
    from app.services.torrent_dest_ban import (  # noqa: E402
        ADDRESS_MEMORY_SECONDS,
        MAX_HOLD_DAYS,
        MIN_NODE_VERSION_DEST_BAN,
        AddressMemory,
        dest_ban_unsupported_server_ids,
        destinations_digest,
        forbidden_server_ids,
        hold_seconds,
        is_sendable_destination,
        node_supports_dest_ban,
        plan_relays,
    )
except ImportError as e:  # рантайм панели (sqlalchemy, httpx) не установлен
    raise unittest.SkipTest(f"torrent_dest_ban requires the panel runtime: {e}")

BRIDGES = "Мосты"
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
CUTOFF = NOW - timedelta(seconds=300)


def server(server_id: int, *, active: bool = True, folder=None, profile=7, version: str = "10.36.3",
           seen_ago: int = 10, caps=None) -> SimpleNamespace:
    return SimpleNamespace(
        id=server_id, name=f"node-{server_id}", is_active=active, folder=folder,
        active_haproxy_profile_id=profile, node_version=version,
        last_seen=NOW - timedelta(seconds=seen_ago), node_capabilities=caps,
    )


def rules(servers: dict, folders: dict | None = None) -> ServerList:
    return ServerList({server_id: ServerRule(ports) for server_id, ports in servers.items()}, folders or {})


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class ForbiddenServersTest(unittest.TestCase):
    SERVERS = [server(1), server(2), server(3)]

    def test_exclude_mode_forbids_unlisted_and_skips_port_only_servers(self):
        scope = BanScope(mode=ServerMode.EXCLUDE, excluded=rules({2: (), 3: ("8443",)}))
        self.assertEqual(forbidden_server_ids(self.SERVERS, scope), {1})

    def test_include_mode_forbids_only_listed_without_ports(self):
        scope = BanScope(mode=ServerMode.INCLUDE, included=rules({1: (), 2: ("8443",)}))
        self.assertEqual(forbidden_server_ids(self.SERVERS, scope), {1})

    def test_folder_ports_make_a_listed_server_port_only(self):
        scope = BanScope(mode=ServerMode.INCLUDE, included=rules({1: (), 2: ()}, {BRIDGES: ("8443",)}))
        self.assertEqual(forbidden_server_ids([server(1, folder=BRIDGES), server(2)], scope), {2})

    def test_inactive_server_is_never_forbidden(self):
        self.assertEqual(forbidden_server_ids([server(1, active=False), server(2)], BanScope()), {2})


class AddressMemoryTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.memory = AddressMemory(self.clock)
        self.owners = {
            "10.0.0.1": IpOwner(1, "node-1"),
            "node1.example.com": IpOwner(1, "node-1"),
            "10.0.0.2": IpOwner(2, "node-2"),
        }

    def test_addresses_of_forbidden_servers_only(self):
        self.assertEqual(self.memory.addresses(self.owners, {1}), ["10.0.0.1", "node1.example.com"])
        self.assertEqual(self.memory.addresses(self.owners, set()), [])

    def test_vanished_address_is_kept_for_a_day(self):
        self.memory.addresses(self.owners, {1})
        del self.owners["10.0.0.1"]
        self.clock.now += ADDRESS_MEMORY_SECONDS - 1
        self.assertEqual(self.memory.addresses(self.owners, {1}), ["10.0.0.1", "node1.example.com"])
        self.clock.now += 2
        self.assertEqual(self.memory.addresses(self.owners, {1}), ["node1.example.com"])

    def test_address_seen_again_starts_its_day_over(self):
        self.memory.addresses(self.owners, {1})
        self.clock.now += ADDRESS_MEMORY_SECONDS - 1
        self.memory.addresses(self.owners, {1})
        del self.owners["10.0.0.1"]
        self.clock.now += ADDRESS_MEMORY_SECONDS - 1
        self.assertIn("10.0.0.1", self.memory.addresses(self.owners, {1}))

    def test_address_goes_at_once_when_its_server_is_allowed(self):
        self.memory.addresses(self.owners, {1})
        del self.owners["10.0.0.1"]
        self.assertEqual(self.memory.addresses(self.owners, set()), [])
        # Сервер снова запрещён: пропавший адрес из памяти уже стёрт
        self.assertEqual(self.memory.addresses(self.owners, {1}), ["node1.example.com"])

    def test_address_taken_over_by_an_allowed_server_goes_at_once(self):
        self.memory.addresses(self.owners, {1})
        self.owners["10.0.0.1"] = IpOwner(2, "node-2")
        self.assertEqual(self.memory.addresses(self.owners, {1}), ["node1.example.com"])

    def test_address_taken_over_by_another_forbidden_server_stays(self):
        self.memory.addresses(self.owners, {1, 2})
        self.owners["10.0.0.1"] = IpOwner(2, "node-2")
        self.assertEqual(self.memory.addresses(self.owners, {2}), ["10.0.0.1", "10.0.0.2"])


class PlanRelaysTest(unittest.TestCase):
    def test_relay_needs_profile_liveness_rights_and_version(self):
        plan = plan_relays([
            server(1),
            server(2, profile=None),
            server(3, seen_ago=3600),
            server(4, caps='{"ipset": "ro"}'),
            server(5, caps='{"ipset": "rw", "haproxy": "ro"}'),
            server(6, version="10.36.2"),
            server(7, active=False),
            server(8, version=None),
        ], CUTOFF)
        self.assertEqual([s.id for s in plan.targets], [1])
        self.assertEqual([s.id for s in plan.offline], [3])
        self.assertEqual(plan.outdated, ["node-6", "node-8"])

    def test_how_the_blocker_bans_on_the_relay_itself_does_not_matter(self):
        # plan_relays не получает область бана вовсе: релей с баном всего IP тоже получает запрет назначений
        self.assertEqual([s.id for s in plan_relays([server(1)], CUTOFF).targets], [1])

    def test_relay_never_seen_is_offline(self):
        never_seen = server(1)
        never_seen.last_seen = None
        self.assertEqual([s.id for s in plan_relays([never_seen], CUTOFF).offline], [1])


class GateAndDigestTest(unittest.TestCase):
    def test_version_gate(self):
        self.assertEqual(MIN_NODE_VERSION_DEST_BAN, "10.36.3")
        self.assertTrue(node_supports_dest_ban("10.36.3"))
        self.assertTrue(node_supports_dest_ban("10.40.0"))
        self.assertFalse(node_supports_dest_ban("10.36.2"))
        self.assertFalse(node_supports_dest_ban(None))

    def test_digest_changes_with_the_list_only(self):
        self.assertEqual(destinations_digest(["10.0.0.1", "10.0.0.2"]), destinations_digest(["10.0.0.1", "10.0.0.2"]))
        self.assertNotEqual(destinations_digest(["10.0.0.1"]), destinations_digest(["10.0.0.1", "10.0.0.2"]))
        self.assertNotEqual(destinations_digest([]), destinations_digest([""]))


class SendableDestinationTest(unittest.TestCase):
    """Зеркало проверки ноды: адрес, который она отклонит, отклонил бы весь список разом."""

    def test_addresses_the_node_accepts(self):
        for address in ("10.0.0.1", "2001:db8::1", "node_1.example.com", "node1.example.com.", "Node.Example.com"):
            with self.subTest(address=address):
                self.assertTrue(is_sendable_destination(address))

    def test_addresses_the_node_would_reject(self):
        for address in ("", "пример.рф", "has space", "a" * 254, "semi;colon"):
            with self.subTest(address=address):
                self.assertFalse(is_sendable_destination(address))


class UnsupportedRelaysTest(unittest.TestCase):
    def test_active_relays_on_an_old_node(self):
        statements = []

        class Db:
            async def execute(self, statement):
                statements.append(str(statement.compile(dialect=postgresql.dialect())))
                return SimpleNamespace(all=lambda: [(5, "10.36.2"), (3, None), (4, "10.36.3")])

        self.assertEqual(asyncio.run(dest_ban_unsupported_server_ids(Db())), [3, 5])
        self.assertIn("active_haproxy_profile_id IS NOT NULL", statements[0])
        self.assertIn("is_active", statements[0])


class HoldSecondsTest(unittest.TestCase):
    BAN = 1800

    def test_without_days_the_hold_lasts_as_long_as_the_ban(self):
        # NULL — строка настроек, созданная до миграции
        for days in (0, None):
            self.assertEqual(hold_seconds(self.BAN, days), self.BAN)

    def test_days_outlast_a_short_ban(self):
        self.assertEqual(hold_seconds(self.BAN, 7), 7 * 86400)

    def test_hold_is_never_shorter_than_the_ban(self):
        three_days = 3 * 86400
        self.assertEqual(hold_seconds(three_days, 1), three_days)

    def test_longest_hold_fits_the_node_limit(self):
        self.assertEqual(hold_seconds(self.BAN, MAX_HOLD_DAYS), 2592000)


class SettingsSchemaTest(unittest.TestCase):
    def setUp(self):
        try:
            from app.routers import torrent_blocker as router
        except ImportError as e:
            self.skipTest(f"torrent_blocker router requires the panel runtime: {e}")
        self.router = router

    @staticmethod
    def stored(dest_ban_enabled, folder_auto_add=True, dest_ban_days=0) -> SimpleNamespace:
        return SimpleNamespace(
            enabled=True, poll_interval_minutes=5, ban_duration_minutes=30, server_mode="exclude",
            excluded_servers=None, included_servers=None, excluded_folders=None, included_folders=None,
            dest_ban_enabled=dest_ban_enabled, dest_ban_days=dest_ban_days, folder_auto_add=folder_auto_add,
            webhook_enabled=False, webhook_url=None, webhook_secret=None, webhook_delay_seconds=60,
        )

    def test_hold_days_are_zero_until_set(self):
        self.assertEqual(self.router.DEFAULTS["dest_ban_days"], 0)
        # Строка настроек, созданная до миграции: в колонке NULL
        for stored, shown in ((7, 7), (None, 0), (0, 0)):
            self.assertEqual(self.router._settings_to_dict(self.stored(True, dest_ban_days=stored))["dest_ban_days"],
                             shown)
        self.assertIsNone(self.router.UpdateSettings().dest_ban_days)

    def test_hold_days_stay_within_the_node_limit(self):
        self.assertEqual(self.router.UpdateSettings(dest_ban_days=MAX_HOLD_DAYS).dest_ban_days, MAX_HOLD_DAYS)
        for days in (-1, MAX_HOLD_DAYS + 1):
            with self.assertRaises(ValueError):
                self.router.UpdateSettings(dest_ban_days=days)

    def test_folder_auto_add_is_on_until_switched_off(self):
        self.assertIs(self.router.DEFAULTS["folder_auto_add"], True)
        # Строка настроек, созданная до миграции: в колонке NULL
        for stored, shown in ((True, True), (None, True), (False, False)):
            self.assertIs(self.router._settings_to_dict(self.stored(False, stored))["folder_auto_add"], shown)
        self.assertIs(self.router.UpdateSettings(folder_auto_add=False).folder_auto_add, False)
        self.assertIsNone(self.router.UpdateSettings().folder_auto_add)

    def test_defaults_keep_the_switch_off(self):
        self.assertIs(self.router.DEFAULTS["dest_ban_enabled"], False)

    def test_settings_dict_carries_the_switch(self):
        self.assertIs(self.router._settings_to_dict(self.stored(True))["dest_ban_enabled"], True)
        # Строка настроек, созданная до миграции: в колонке NULL
        self.assertIs(self.router._settings_to_dict(self.stored(None))["dest_ban_enabled"], False)

    def test_update_schema_accepts_the_switch(self):
        self.assertIs(self.router.UpdateSettings(dest_ban_enabled=True).dest_ban_enabled, True)
        self.assertIsNone(self.router.UpdateSettings().dest_ban_enabled)

    def test_response_names_the_gate_and_the_outdated_relays(self):
        with mock.patch.object(self.router, "port_ban_unsupported_server_ids", mock.AsyncMock(return_value=[])), \
                mock.patch.object(self.router, "dest_ban_unsupported_server_ids", mock.AsyncMock(return_value=[4])):
            body = asyncio.run(self.router._settings_response(object(), None))
        self.assertEqual(
            (body["dest_ban_enabled"], body["dest_ban_min_node_version"], body["dest_ban_unsupported_server_ids"]),
            (False, "10.36.3", [4]),
        )

    def test_model_column_is_off_by_default(self):
        from app.models import TorrentBlockerSettings
        self.assertIs(TorrentBlockerSettings.__table__.c.dest_ban_enabled.default.arg, False)


class MigrationTest(unittest.TestCase):
    class Conn:
        def __init__(self, columns: list[str]):
            self.columns = columns
            self.statements: list[str] = []

        async def execute(self, statement):
            self.statements.append(str(statement))
            return SimpleNamespace(fetchall=lambda: [(column,) for column in self.columns])

    def migrate(self, columns: list[str], migration: str = "_migrate_torrent_blocker_dest_ban") -> list[str]:
        try:
            from app import database
        except ImportError as e:
            self.skipTest(f"database requires the panel runtime: {e}")
        conn = self.Conn(columns)
        asyncio.run(getattr(database, migration)(conn))
        return [statement for statement in conn.statements if "ALTER" in statement]

    def test_folder_auto_add_column_is_added_switched_on(self):
        self.assertEqual(self.migrate(["id", "enabled"], "_migrate_torrent_blocker_folder_auto_add"), [
            'ALTER TABLE torrent_blocker_settings ADD COLUMN "folder_auto_add" BOOLEAN DEFAULT TRUE',
        ])
        self.assertEqual(self.migrate(["id", "folder_auto_add"], "_migrate_torrent_blocker_folder_auto_add"), [])

    def test_hold_days_column_is_added_as_zero(self):
        self.assertEqual(self.migrate(["id", "enabled"], "_migrate_torrent_blocker_dest_ban_days"), [
            'ALTER TABLE torrent_blocker_settings ADD COLUMN "dest_ban_days" INTEGER DEFAULT 0',
        ])
        self.assertEqual(self.migrate(["id", "dest_ban_days"], "_migrate_torrent_blocker_dest_ban_days"), [])

    def test_column_is_added_once(self):
        self.assertEqual(self.migrate(["id", "enabled"]), [
            'ALTER TABLE torrent_blocker_settings ADD COLUMN "dest_ban_enabled" BOOLEAN DEFAULT FALSE',
        ])
        self.assertEqual(self.migrate(["id", "enabled", "dest_ban_enabled"]), [])

    def test_missing_table_is_left_to_create_all(self):
        self.assertEqual(self.migrate([]), [])


if __name__ == "__main__":
    unittest.main()
