"""Оплата за период в «Канале Cloud.ru» (app/services/ip_search/cloudru_bandwidth.py):
ВМ по ядрам привязанного сервера и НДС один раз на итог.

Голый unittest, без БД и сети.
Запуск из panel/backend:  python -m unittest tests.test_cloudru_bandwidth_usage
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.ip_search import cloudru_bandwidth as bw  # noqa: E402

PERIOD_START = datetime(2026, 11, 1, tzinfo=timezone.utc)
MONTH_HOURS = 720


def constant_size(mbps: int, hours: float = MONTH_HOURS) -> list[bw.SizeSegment]:
    return [bw.SizeSegment(mbps, PERIOD_START, PERIOD_START + timedelta(hours=hours))]


class VmCostTest(unittest.TestCase):
    def test_vm_costs_cores_times_hours(self):
        usage = bw.summarize_usage(constant_size(1000), shared=False, eip_count=1, vcpus=8)
        self.assertAlmostEqual(usage.vm_cost, 8 * MONTH_HOURS * bw.VCPU_PRICE_PER_HOUR)
        self.assertAlmostEqual(usage.cost, usage.bandwidth_cost + usage.eip_cost + usage.vm_cost)

    def test_record_without_server_has_no_vm(self):
        self.assertEqual(bw.summarize_usage(constant_size(1000), shared=False, eip_count=1).vm_cost, 0)

    def test_server_with_two_addresses_is_paid_once(self):
        # Основной и выходной адрес одного сервера: ядра — у записи, покрывшей больше часов
        vcpus = bw.assign_vcpus({1: [10], 2: [10], 3: []}, {1: 100.0, 2: 720.0, 3: 720.0}, {10: 8})
        self.assertEqual(vcpus, {1: 0, 2: 8, 3: 0})

    def test_equal_coverage_goes_to_first_record(self):
        self.assertEqual(bw.assign_vcpus({1: [10], 2: [10]}, {1: 720.0, 2: 720.0}, {10: 8}), {1: 8, 2: 0})

    def test_shared_bandwidth_sums_its_servers(self):
        vcpus = bw.assign_vcpus({1: [10, 11], 2: [11]}, {1: 720.0, 2: 720.0}, {10: 8, 11: 4})
        self.assertEqual(vcpus, {1: 12, 2: 0})

    def test_server_without_metrics_adds_no_cores(self):
        self.assertEqual(bw.assign_vcpus({1: [10]}, {1: 720.0}, {}), {1: 0})


class VatTest(unittest.TestCase):
    def test_vat_is_added_once_to_the_grand_total(self):
        total = bw._usage_total([
            bw.summarize_usage(constant_size(1000), shared=False, eip_count=1, vcpus=8),
            bw.summarize_usage(constant_size(300), shared=False, eip_count=1),
        ])
        # полоса 15 822 + 4 734, адреса 2 × 122,40, ВМ 8 × 720 × 1,31
        self.assertAlmostEqual(total["bandwidth_rub"], 20556.0, places=2)
        self.assertAlmostEqual(total["eip_rub"], 244.8, places=2)
        self.assertAlmostEqual(total["vm_rub"], 7545.6, places=2)
        self.assertAlmostEqual(total["total_rub"], 28346.4, places=2)
        self.assertAlmostEqual(total["vat_rub"], 6236.21, places=2)
        self.assertAlmostEqual(total["payable_rub"], 34582.61, places=2)
        self.assertEqual(total["vcpus"], 8)

    def test_uncovered_record_adds_nothing(self):
        total = bw._usage_total([bw.summarize_usage([], shared=False, eip_count=1, vcpus=8)])
        self.assertEqual((total["vcpus"], total["total_rub"], total["payable_rub"]), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()
