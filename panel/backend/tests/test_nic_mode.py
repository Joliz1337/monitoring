"""«Авто» на странице оптимизаций: какой режим сетевой карты выбирает панель."""

import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.nic_mode import pick_nic_mode  # noqa: E402

INSTALLER = Path(__file__).resolve().parents[3] / "install.sh"

# (число очередей каждой карты, ядра, режим)
CASES = [
    ([1], 4, "rps"),
    ([], 4, "rps"),
    ([2], 4, "hybrid"),
    ([2, 1], 8, "hybrid"),
    ([2], 2, "multiqueue"),
    ([4], 12, "multiqueue"),
    ([4, 1], 12, "multiqueue"),
    ([1, 1], 12, "rps"),
    ([63, 63], 48, "multiqueue"),
]


def nic_info(queues: list[int], cpus: int) -> dict:
    return {
        "cpu_threads": cpus,
        "interfaces": [
            {"name": f"eth{index}", "max_hw_queues": count, "current_hw_queues": 1}
            for index, count in enumerate(queues)
        ],
    }


class PickNicModeTest(unittest.TestCase):
    def test_mode_by_queues_and_cores(self):
        for queues, cpus, expected in CASES:
            with self.subTest(queues=queues, cpus=cpus):
                self.assertEqual(pick_nic_mode(nic_info(queues, cpus)), expected)

    @unittest.skipIf(sys.platform == "win32", "install.sh рассчитан на bash хоста")
    @unittest.skipUnless(shutil.which("bash"), "bash not available")
    def test_installer_picks_the_same_mode(self):
        source = INSTALLER.read_text(encoding="utf-8")
        function = re.search(r"^auto_detect_nic_mode\(\) \{.*?^\}", source, re.S | re.M).group(0)
        for queues, cpus, expected in CASES:
            with self.subTest(queues=queues, cpus=cpus):
                cards = " ".join(f"/net/eth{index}" for index in range(len(queues)))
                # Вместо /sys — список карт, вместо проверок каталогов — «да» на device
                body = function.replace("/sys/class/net/*", cards)
                body = body.replace('[ -d "$dev_path/device" ]', "true")
                body = body.replace('"$(cat "$dev_path/operstate" 2>/dev/null)"', "up")
                counts = " ".join(str(count) for count in queues)
                driver = (
                    f"QUEUES=({counts})\nnproc() {{ echo {cpus}; }}\n"
                    'get_max_hw_queues() { echo "${QUEUES[${1#eth}]}"; }\n'
                    f"{body}\nauto_detect_nic_mode\n"
                )
                result = subprocess.run(["bash", "-c", driver], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.stdout.strip(), expected, result.stderr)


class ApplyAutoTest(unittest.IsolatedAsyncioTestCase):
    """До ноды «auto» не доходит: её API знает только конкретные режимы."""

    async def applied_mode(self, requested: str, queues: list[int]) -> tuple[str, list[str]]:
        try:
            from app.routers import proxy, settings, system
        except ImportError as e:
            raise unittest.SkipTest(f"proxy router requires the panel runtime: {e}")

        calls = []

        async def node(server, endpoint, method="GET", json_data=None, **_):
            calls.append((endpoint, json_data))
            return nic_info(queues, 12) if endpoint.endswith("/nic-info") else {"success": True}

        system.invalidate_node_cache(1)
        server = SimpleNamespace(id=1)
        content = {key: "x" for key in (
            "renderer_content", "common_base_content", "profile_base_content",
            "limits_tmpl_content", "systemd_limits_tmpl_content", "hybrid_tune_content",
        )}
        with mock.patch.object(proxy, "proxy_request", node), \
             mock.patch.object(proxy, "get_server_by_id", mock.AsyncMock(return_value=server)), \
             mock.patch.object(proxy, "require_capability"), \
             mock.patch.object(settings, "cpu_affinity_enabled", mock.AsyncMock(return_value=False)), \
             mock.patch.object(system, "get_node_all_versions", mock.AsyncMock(return_value={"node_version": "99.0.0"})), \
             mock.patch.object(system, "get_optimizations_from_github", mock.AsyncMock(return_value=content)):
            await proxy.apply_node_optimizations(1, {"nic_mode": requested}, db=None, _={})
        endpoints = [endpoint for endpoint, _ in calls]
        return calls[-1][1]["nic_mode"], endpoints

    async def test_auto_is_resolved_by_the_cards_of_the_node(self):
        for queues, expected in (([4, 1], "multiqueue"), ([2], "hybrid"), ([1], "rps")):
            with self.subTest(queues=queues):
                self.assertEqual((await self.applied_mode("auto", queues))[0], expected)

    async def test_manual_choice_is_sent_as_is(self):
        mode, endpoints = await self.applied_mode("hybrid", [4])
        self.assertEqual(mode, "hybrid")
        self.assertEqual(endpoints, ["/api/system/optimizations/apply"])


if __name__ == "__main__":
    unittest.main()
