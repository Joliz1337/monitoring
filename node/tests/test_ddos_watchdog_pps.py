"""Сторож анти-DDoS считает каждый пакет один раз, даже если он виден на нескольких интерфейсах.

На LACP-сервере пакет есть и на карте, и на bond0, и на VLAN поверх него: сумма по
всем строкам /proc/net/dev давала кратный pps и аварийный режим без атаки.
Настоящая sample_signals из configs/ddos-watchdog.sh гоняется под bash.
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WATCHDOG = Path(__file__).resolve().parents[2] / "configs" / "ddos-watchdog.sh"
CLI_MARKER = "# ── CLI ──"
PACKETS = 1_000_000
PACKET_BYTES = 100

DRIVER = """
source "$1/lib.sh"
RUN_DIR="$1"
PPS_THRESHOLD=150000
INTERVAL=10
for file in before after; do
    cp "$1/$file" "$1/net_dev"
    sample_signals
done
echo "$SIG_REASON"
"""


@unittest.skipIf(sys.platform == "win32", "bash-скрипт хоста: на Windows гоняется под WSL")
class PpsCountTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        library, marker, _ = WATCHDOG.read_text(encoding="utf-8").partition(CLI_MARKER)
        self.assertTrue(marker, "в скрипте не найден CLI-разбор")
        library = library.replace("/proc/net/dev", f"{self.work}/net_dev")
        library = library.replace("/sys/class/net", f"{self.work}/net")
        (self.work / "lib.sh").write_text(library, encoding="utf-8")
        (self.work / "driver.sh").write_text(DRIVER, encoding="utf-8")

    def add(self, name: str, *lower: str) -> None:
        directory = self.work / "net" / name
        directory.mkdir(parents=True)
        for below in lower:
            (directory / f"lower_{below}").symlink_to(self.work / "net" / below)

    def reason(self, packets: dict[str, int]) -> str:
        """Причина тревоги после цикла, за который интерфейсы приняли столько пакетов."""
        header = "Inter-|   Receive\n face |bytes    packets errs\n"
        for file, factor in (("before", 0), ("after", 1)):
            rows = [
                f"{name:>6}: {count * factor * PACKET_BYTES} {count * factor} 0 0 0 0 0 0 0 0\n"
                for name, count in packets.items()
            ]
            (self.work / file).write_text(header + "".join(rows))
        result = subprocess.run(
            ["bash", str(self.work / "driver.sh"), str(self.work)], capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_bond_and_vlan_do_not_multiply_the_packets(self):
        self.add("eno1")
        self.add("eno2")
        self.add("bond0", "eno1", "eno2")
        self.add("bond0.10", "bond0")
        half = PACKETS // 2
        reason = self.reason({"eno1": half, "eno2": half, "bond0": PACKETS, "bond0.10": PACKETS})
        self.assertNotIn("pps", reason)

    def test_flood_through_a_bond_is_still_seen(self):
        self.add("eno1")
        self.add("eno2")
        self.add("bond0", "eno1", "eno2")
        reason = self.reason({"eno1": PACKETS, "eno2": PACKETS, "bond0": 2 * PACKETS})
        self.assertIn("pps 200000 ", reason)

    def test_plain_card_is_counted_as_before(self):
        self.add("eth0")
        self.assertIn("pps 200000 ", self.reason({"eth0": 2 * PACKETS}))


if __name__ == "__main__":
    unittest.main()
