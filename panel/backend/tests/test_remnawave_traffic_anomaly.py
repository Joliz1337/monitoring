"""Средняя скорость в уведомлении «Трафик превышает лимит» (app/services/xray_stats_collector.py).

Голый unittest, без PostgreSQL и без сети: сессия, бот и момент синхронизации кэша подменены.

Гигабайты за полчаса не говорят, с какой скоростью качал клиент, поэтому рядом с дельтой
стоит средняя скорость. Делится дельта на настоящее окно между двумя синхронизациями кэша:
после сорвавшейся синхронизации она копится за час, и деление на полчаса завысило бы
скорость вдвое.

Запуск из panel/backend:  python -m unittest discover -s tests -p "test_*.py"
"""

import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Optional
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services import xray_stats_collector  # noqa: E402
from app.services.xray_stats_collector import XrayStatsCollector, average_mbit_per_sec  # noqa: E402

GIB = 1024 ** 3
USER_ID = 4217
REPORTED_DELTA_BYTES = int(70.16 * GIB)
SETTINGS = SimpleNamespace(traffic_anomaly_enabled=True, traffic_threshold_gb=40.0, traffic_confirm_count=1)
FIRST_SYNC = datetime(2026, 11, 28, 12, 0, 0)
HALF_HOUR = timedelta(minutes=30)


class UsedTrafficSession:
    """Подмена async_session: в кэше один ACTIVE пользователь с заданным расходом."""

    def __init__(self, used_bytes: int) -> None:
        self._used_bytes = used_bytes

    async def __aenter__(self) -> "UsedTrafficSession":
        return self

    async def __aexit__(self, *exc_info) -> bool:
        return False

    async def execute(self, _statement) -> SimpleNamespace:
        return SimpleNamespace(all=lambda: [(USER_ID, "heavy_user", self._used_bytes)])


class AverageMbitPerSecTest(unittest.TestCase):
    def test_megabit_is_decimal(self):
        self.assertEqual(average_mbit_per_sec(125_000 * 60, 60), 1.0)

    def test_reported_delta_over_half_an_hour(self):
        self.assertAlmostEqual(average_mbit_per_sec(REPORTED_DELTA_BYTES, 1800), 334.8, places=1)


class TrafficAlertSpeedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.collector = XrayStatsCollector()
        # Словарь суточной паузы у коллектора общий на класс: без своего первый тест заглушил бы остальные
        self.collector._anomaly_last_notified = {}
        self.collector._get_bot_credentials = mock.AsyncMock(return_value=("token", "chat"))
        self.collector._get_ignored_user_ids = mock.AsyncMock(return_value=set())
        self.telegram = SimpleNamespace(send_message=mock.AsyncMock())

    def check(self, used_bytes: int, synced_at: Optional[datetime]) -> None:
        self.collector._last_user_cache_update = synced_at
        with mock.patch.object(xray_stats_collector, "async_session", lambda: UsedTrafficSession(used_bytes)), \
                mock.patch("app.services.telegram_bot.get_telegram_bot_service", return_value=self.telegram):
            asyncio.run(self.collector._check_traffic_anomalies(SETTINGS))

    @property
    def alert_text(self) -> str:
        self.telegram.send_message.assert_awaited_once()
        return self.telegram.send_message.await_args.args[2]

    def test_alert_shows_average_speed_next_to_the_delta(self):
        self.check(0, FIRST_SYNC)
        self.check(REPORTED_DELTA_BYTES, FIRST_SYNC + HALF_HOUR)

        self.assertIn("<b>70.16 GB</b> за 30 мин (в среднем ≈335 Мбит/с)\n", self.alert_text)

    def test_failed_sync_makes_the_window_twice_as_long(self):
        self.check(0, FIRST_SYNC)
        self.check(0, FIRST_SYNC)
        self.telegram.send_message.assert_not_awaited()

        self.check(REPORTED_DELTA_BYTES, FIRST_SYNC + 2 * HALF_HOUR)

        self.assertIn("<b>70.16 GB</b> за 60 мин (в среднем ≈167 Мбит/с)\n", self.alert_text)

    def test_slow_sync_counts_towards_the_window(self):
        self.check(0, FIRST_SYNC)
        self.check(REPORTED_DELTA_BYTES, FIRST_SYNC + HALF_HOUR + timedelta(minutes=3))

        self.assertIn("<b>70.16 GB</b> за 33 мин (в среднем ≈304 Мбит/с)\n", self.alert_text)

    def test_unknown_sync_time_falls_back_to_the_cache_interval(self):
        self.check(0, None)
        self.check(REPORTED_DELTA_BYTES, None)

        self.assertIn("<b>70.16 GB</b> за 30 мин (в среднем ≈335 Мбит/с)\n", self.alert_text)


if __name__ == "__main__":
    unittest.main()
