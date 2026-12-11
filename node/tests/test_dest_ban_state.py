"""Тесты состояния запрета назначений (services/dest_ban_state).

Запуск из node:  python -m unittest tests.test_dest_ban_state -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.dest_ban_state import DestBanState  # noqa: E402

CLIENT = "203.0.113.5"
OTHER = "203.0.113.6"
DESTINATION = "10.0.0.1"
LOGGER = "app.services.dest_ban_state"


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class DestBanStateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "torrent_dest_ban.json"
        self.clock = Clock()
        self.state = DestBanState(self.path, self.clock)

    def test_update_reports_new_clients_and_changed_destinations(self):
        change = self.state.update({DESTINATION}, {CLIENT}, 600)
        self.assertEqual((change.destinations_changed, change.added), (True, frozenset({CLIENT})))
        change = self.state.update({DESTINATION}, {CLIENT}, 600)
        self.assertEqual((change.destinations_changed, change.added), (False, frozenset()))
        self.assertEqual(self.state.destinations, frozenset({DESTINATION}))
        self.assertEqual(self.state.active_clients(), frozenset({CLIENT}))

    def test_repeated_ban_extends_and_never_shortens(self):
        self.state.update({DESTINATION}, {CLIENT}, 600)
        self.state.update({DESTINATION}, {CLIENT}, 60)
        self.clock.now += 599
        self.assertEqual(self.state.active_clients(), frozenset({CLIENT}))
        self.state.update({DESTINATION}, {CLIENT}, 600)
        self.clock.now += 599
        self.assertEqual(self.state.active_clients(), frozenset({CLIENT}))

    def test_expired_client_is_dropped_and_counts_as_new_again(self):
        self.state.update({DESTINATION}, {CLIENT, OTHER}, 600)
        self.state.update({DESTINATION}, {OTHER}, 3600)
        self.clock.now += 601
        self.assertEqual(self.state.active_clients(), frozenset({OTHER}))
        self.assertEqual(self.state.expire(), frozenset({CLIENT}))
        self.assertEqual(self.state.expire(), frozenset())
        change = self.state.update({DESTINATION}, {CLIENT}, 600)
        self.assertEqual(change.added, frozenset({CLIENT}))

    def test_removed_client_leaves_before_its_term_and_the_file_follows(self):
        self.state.update({DESTINATION}, {CLIENT, OTHER}, 600)
        self.assertEqual(self.state.remove({CLIENT, "198.51.100.9"}), frozenset({CLIENT}))
        self.assertEqual(self.state.active_clients(), frozenset({OTHER}))
        self.assertEqual(DestBanState(self.path, self.clock).active_clients(), frozenset({OTHER}))

    def test_client_past_its_term_is_new_even_before_the_sweep(self):
        self.state.update({DESTINATION}, {CLIENT}, 600)
        self.clock.now += 601
        self.assertEqual(self.state.update({DESTINATION}, {CLIENT}, 600).added, frozenset({CLIENT}))

    def test_empty_ips_only_replace_destinations(self):
        self.state.update({DESTINATION}, {CLIENT}, 600)
        change = self.state.update({"10.0.0.2"}, set(), 1)
        self.assertEqual((change.destinations_changed, change.added), (True, frozenset()))
        self.assertEqual(self.state.destinations, frozenset({"10.0.0.2"}))
        self.assertEqual(self.state.active_clients(), frozenset({CLIENT}))

    def test_state_survives_restart(self):
        self.state.update({DESTINATION}, {CLIENT}, 600)
        restarted = DestBanState(self.path, self.clock)
        self.assertEqual(restarted.destinations, frozenset({DESTINATION}))
        self.assertEqual(restarted.active_clients(), frozenset({CLIENT}))
        self.clock.now += 601
        self.assertEqual(restarted.active_clients(), frozenset())

    def test_file_keeps_the_term_as_epoch_seconds(self):
        self.state.update({DESTINATION}, {CLIENT}, 600)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {
            "destinations": [DESTINATION],
            "clients": {CLIENT: 1_000_600.0},
        })

    def test_missing_file_means_empty_state_without_a_warning(self):
        with self.assertNoLogs(LOGGER, level="WARNING"):
            state = DestBanState(self.path, self.clock)
        self.assertEqual((state.destinations, state.active_clients()), (frozenset(), frozenset()))

    def test_broken_file_means_empty_state(self):
        for content in ("not json", "[]", '{"clients": 5}', '{"destinations": 5, "clients": {}}',
                        '{"destinations": [], "clients": {"203.0.113.5": "soon"}}'):
            with self.subTest(content=content):
                self.path.write_text(content, encoding="utf-8")
                with self.assertLogs(LOGGER, level="WARNING"):
                    state = DestBanState(self.path, self.clock)
                self.assertEqual((state.destinations, state.active_clients()), (frozenset(), frozenset()))

    def test_expire_without_expired_clients_does_not_write(self):
        self.state.update({DESTINATION}, {CLIENT}, 600)
        self.path.unlink()
        self.assertEqual(self.state.expire(), frozenset())
        self.assertFalse(self.path.exists())

    def test_unchanged_sync_does_not_write(self):
        self.state.update({DESTINATION}, set(), 1)
        self.path.unlink()
        self.state.update({DESTINATION}, set(), 1)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
