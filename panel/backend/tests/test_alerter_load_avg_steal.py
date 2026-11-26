"""Load Average в алертере при steal (app/services/server_alerter.py).

Голый unittest, без PostgreSQL и без сети — подмены из test_alerter_mass_events.

Пока гипервизор хостера держит vCPU, готовые к работе процессы стоят в очереди
и попадают в Load Average. Алерт «Load Average высокий» при этом показывал на
сервер, хотя своя нагрузка порога не достигала: очередь создал хостер.

Запуск из panel/backend:  python -m unittest discover -s tests -p "test_*.py"
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.server_alerter import load_without_steal  # noqa: E402
from test_alerter_mass_events import AlerterTickTestCase, alive, metrics, settings  # noqa: E402

# Два ядра и смещение порога по умолчанию (+1)
THRESHOLD = 3.0


def node_metrics(load_avg: float, steal: float | None) -> dict:
    answer = metrics(load_avg)
    if steal is not None:
        answer["cpu"]["steal_percent"] = steal
    return answer


def load_alerts(checks: int = 1, **overrides):
    return settings(load_avg_enabled=True, load_avg_sustained_checks=checks, **overrides)


class LoadWithoutStealTests(unittest.TestCase):
    def test_steal_share_is_taken_out_of_the_queue(self):
        self.assertAlmostEqual(load_without_steal(4.5, 40.0), 2.7)

    def test_node_without_steal_keeps_the_load_as_is(self):
        self.assertEqual(load_without_steal(4.5, None), 4.5)
        self.assertEqual(load_without_steal(4.5, 0.0), 4.5)

    def test_steal_out_of_range_does_not_flip_the_sign(self):
        self.assertEqual(load_without_steal(4.5, 130.0), 0.0)
        self.assertEqual(load_without_steal(4.5, -3.0), 4.5)


class LoadAverageUnderStealTest(AlerterTickTestCase):
    async def test_queue_made_by_the_hoster_is_not_reported_as_load_average(self):
        srv = alive(1)
        self.node_answered(srv, node_metrics(load_avg=4.5, steal=40.0))

        db = await self.tick([srv], load_alerts())

        self.assertGreater(4.5, THRESHOLD)
        self.assertEqual(db.history, [])
        self.assertEqual(self.telegram.texts, [])

    async def test_own_overload_is_reported_and_names_the_steal_share(self):
        srv = alive(1)
        self.node_answered(srv, node_metrics(load_avg=9.0, steal=40.0))

        db = await self.tick([srv], load_alerts())

        self.assertEqual([row.message for row in db.history], [
            "Load Average high on node-001: 9.00 (threshold 3.0, cores: 2)"
            " — 40% steal is taken by the hoster, about 5.40 without it",
        ])
        self.assertEqual([row.alert_type for row in db.history], ["load_avg_high"])

    async def test_russian_text_names_the_steal_share(self):
        srv = alive(1)
        self.node_answered(srv, node_metrics(load_avg=9.0, steal=40.0))

        db = await self.tick([srv], load_alerts(language="ru"))

        self.assertEqual([row.message for row in db.history], [
            "Load Average высокий на node-001: 9.00 (порог 3.0, ядер: 2)"
            " — steal 40% забирает хостер, без него около 5.40",
        ])

    async def test_background_steal_is_not_mentioned(self):
        srv = alive(1)
        self.node_answered(srv, node_metrics(load_avg=9.0, steal=2.0))

        db = await self.tick([srv], load_alerts())

        self.assertEqual(
            [row.message for row in db.history],
            ["Load Average high on node-001: 9.00 (threshold 3.0, cores: 2)"],
        )

    async def test_node_that_does_not_report_steal_alerts_as_before(self):
        srv = alive(1)
        self.node_answered(srv, node_metrics(load_avg=4.5, steal=None))

        db = await self.tick([srv], load_alerts())

        self.assertEqual(
            [row.message for row in db.history],
            ["Load Average high on node-001: 4.50 (threshold 3.0, cores: 2)"],
        )

    async def test_history_keeps_the_steal_behind_the_alert(self):
        srv = alive(1)
        self.node_answered(srv, node_metrics(load_avg=9.0, steal=40.0))

        db = await self.tick([srv], load_alerts())

        self.assertIn('"steal": 40.0', db.history[0].details)
        self.assertIn('"load_without_steal": 5.4', db.history[0].details)

    async def test_check_explained_by_steal_breaks_the_streak(self):
        srv = alive(1)
        alert_settings = load_alerts(checks=2)
        db = None
        answers = [
            node_metrics(load_avg=9.0, steal=0.0),
            node_metrics(load_avg=4.5, steal=40.0),
            node_metrics(load_avg=9.0, steal=0.0),
        ]

        for answer in answers:
            self.node_answered(srv, answer)
            db = await self.tick([srv], alert_settings, db)

        self.assertEqual(db.history, [])

        self.node_answered(srv, node_metrics(load_avg=9.0, steal=0.0))
        db = await self.tick([srv], alert_settings, db)

        self.assertEqual([row.alert_type for row in db.history], ["load_avg_high"])


if __name__ == "__main__":
    unittest.main()
