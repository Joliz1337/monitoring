"""Скрипты настройки сетевых карт: LACP, смешанные карты, смена режима.

Настоящие configs/*-tune.sh гоняются под bash на поддельном дереве /sys и /proc:
меняются только корни путей, ethtool, nproc, pgrep и sleep — заглушки.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CONFIGS = Path(__file__).resolve().parents[2] / "configs"
ALL_SCRIPTS = ("network-tune.sh", "multiqueue-tune.sh", "hybrid-tune.sh")
CPUS = 12
ALL_CPUS_MASK = "fff"
FLOW_ENTRIES = "32768"

# $STATE/<карта>: "<макс. очередей> <сейчас>". Файл <карта>.dies — после -L карта
# не возвращается в bond.
FAKE_ETHTOOL = """#!/bin/bash
read -r max cur < "$STATE/$2" 2>/dev/null || exit 1
case "$1" in
    -l) printf 'Channel parameters for %s:\\nPre-set maximums:\\nRX:\\t\\tn/a\\nTX:\\t\\tn/a\\nCombined:\\t%s\\n' "$2" "$max"
        printf 'Current hardware settings:\\nRX:\\t\\tn/a\\nTX:\\t\\tn/a\\nCombined:\\t%s\\n' "$cur" ;;
    -L) echo "$2 $4" >> "$STATE/changes"
        echo "$max $4" > "$STATE/$2"
        [ -e "$STATE/$2.dies" ] && echo down > "$NET/$2/bonding_slave/mii_status"
        exit 0 ;;
esac
"""


@unittest.skipIf(sys.platform == "win32", "bash-скрипт хоста: на Windows гоняется под WSL")
@unittest.skipUnless(shutil.which("bash"), "bash not available")
class NicTuneCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.net = self.root / "net"
        self.irq = self.root / "irq"
        self.state = self.root / "state"
        self.bin = self.root / "bin"
        for directory in (self.net, self.irq, self.state, self.bin):
            directory.mkdir()
        self.next_irq = 100
        self.stub("ethtool", FAKE_ETHTOOL)
        self.stub("nproc", f"#!/bin/sh\necho {CPUS}\n")
        self.stub("pgrep", "#!/bin/sh\nexit 1\n")
        self.stub("sleep", "#!/bin/sh\nexit 0\n")

    def stub(self, name: str, text: str) -> None:
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def add_card(self, name: str, queues: int, max_queues: int | None = None, vectors: int | None = None) -> None:
        """Карта с числом очередей; без max_queues её драйвер не знает `ethtool -l`."""
        card = self.net / name
        (card / "device/msi_irqs").mkdir(parents=True)
        (card / "operstate").write_text("up\n")
        (card / "carrier").write_text("1\n")
        for index in range(queues):
            for kind, files in (("rx", ("rps_cpus", "rps_flow_cnt")), ("tx", ("xps_cpus",))):
                (card / f"queues/{kind}-{index}").mkdir(parents=True)
                for file in files:
                    (card / f"queues/{kind}-{index}/{file}").write_text("0\n")
        for _ in range(vectors or queues):
            (card / f"device/msi_irqs/{self.next_irq}").touch()
            (self.irq / str(self.next_irq)).mkdir()
            (self.irq / f"{self.next_irq}/smp_affinity").write_text(ALL_CPUS_MASK)
            self.next_irq += 1
        if max_queues is not None:
            (self.state / name).write_text(f"{max_queues} {queues}\n")

    def enslave(self, *cards: str) -> None:
        """Порты LACP: собраны в агрегатор 1, состояние 61 — как на живом сервере."""
        bond = self.net / "bond0"
        (bond / "bonding").mkdir(parents=True)
        (bond / "bonding/slaves").write_text(" ".join(cards) + "\n")
        (bond / "bonding/ad_aggregator").write_text("1\n")
        for name in cards:
            port = self.net / name / "bonding_slave"
            port.mkdir()
            (port / "mii_status").write_text("up\n")
            (port / "ad_actor_oper_port_state").write_text("61\n")
            (port / "ad_aggregator_id").write_text("1\n")
            (self.net / name / "master").symlink_to(bond)

    def run_script(self, name: str) -> str:
        text = (CONFIGS / name).read_text(encoding="utf-8")
        text = text.replace("/sys/class/net", str(self.net)).replace("/proc/irq", str(self.irq))
        script = self.root / name
        script.write_text(text)
        result = subprocess.run(
            ["bash", str(script)], capture_output=True, text=True, timeout=60,
            env={
                **os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                "STATE": str(self.state), "NET": str(self.net),
                "RPS_SOCK_FLOW_ENTRIES": FLOW_ENTRIES, "FLOW_LIMIT_CPU_BITMAP": ALL_CPUS_MASK,
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout + result.stderr

    def configured(self, script: str) -> str:
        return self.run_script(script).split("Configured interfaces:")[1]

    def rps(self, card: str) -> set[str]:
        return {f.read_text().strip() for f in (self.net / card / "queues").glob("rx-*/rps_cpus")}

    def irq_cpus(self, card: str) -> list[int]:
        return [
            int((self.irq / irq.name / "smp_affinity").read_text().strip(), 16).bit_length() - 1
            for irq in (self.net / card / "device/msi_irqs").iterdir()
        ]

    def channel_changes(self) -> list[str]:
        log = self.state / "changes"
        return log.read_text().splitlines() if log.exists() else []


class BondPortsTest(NicTuneCase):
    """Пара с живого сервера: igb на 4 очереди (5 векторов) и e1000e на одну."""

    def setUp(self):
        super().setUp()
        self.add_card("eno2", queues=4, max_queues=4, vectors=5)
        self.add_card("eno1", queues=1)
        self.enslave("eno2", "eno1")

    def test_every_mode_tunes_both_cards(self):
        for script in ALL_SCRIPTS:
            with self.subTest(script=script):
                summary = self.configured(script)
                self.assertIn("- eno1", summary)
                self.assertIn("- eno2", summary)
                self.assertNotIn("bond0", summary)

    def test_cards_do_not_share_cores(self):
        for script in ALL_SCRIPTS:
            with self.subTest(script=script):
                self.run_script(script)
                cpus = self.irq_cpus("eno1") + self.irq_cpus("eno2")
                self.assertEqual(sorted(cpus), [0, 1, 2, 3, 4, 5])

    def test_multiqueue_gives_rps_to_the_single_queue_card_only(self):
        self.run_script("multiqueue-tune.sh")
        self.assertEqual(self.rps("eno1"), {ALL_CPUS_MASK})
        self.assertEqual((self.net / "eno1/queues/rx-0/rps_flow_cnt").read_text().strip(), FLOW_ENTRIES)
        self.assertEqual(self.rps("eno2"), {"0"})

    def test_hybrid_spreads_each_card_by_its_own_queues(self):
        self.run_script("hybrid-tune.sh")
        self.assertEqual(self.rps("eno1"), {ALL_CPUS_MASK})
        self.assertEqual(self.rps("eno2"), {"ff0"})

    def test_port_without_link_yet_is_tuned(self):
        (self.net / "eno1/operstate").write_text("down\n")
        (self.net / "eno1/carrier").write_text("0\n")
        self.run_script("multiqueue-tune.sh")
        self.assertEqual(self.rps("eno1"), {ALL_CPUS_MASK})

    def test_cards_already_at_their_maximum_are_not_restarted(self):
        self.run_script("multiqueue-tune.sh")
        self.run_script("hybrid-tune.sh")
        self.assertEqual(self.channel_changes(), [])


class BondChannelChangeTest(NicTuneCase):
    """Смена числа очередей роняет линк — в bond нельзя уронить все порты сразу."""

    PORTS = ("ens1", "ens2", "ens3")

    def setUp(self):
        super().setUp()
        for name in self.PORTS:
            self.add_card(name, queues=2, max_queues=8)
        self.enslave(*self.PORTS)

    def reset(self) -> None:
        (self.state / "changes").unlink(missing_ok=True)
        for name in self.PORTS:
            (self.state / name).write_text("8 2\n")
            (self.net / name / "bonding_slave/mii_status").write_text("up\n")

    def test_every_card_is_raised_when_each_comes_back(self):
        for script in ("multiqueue-tune.sh", "hybrid-tune.sh"):
            with self.subTest(script=script):
                self.reset()
                self.run_script(script)
                self.assertEqual(self.channel_changes(), ["ens1 8", "ens2 8", "ens3 8"])

    def test_a_card_that_did_not_come_back_stops_the_rest(self):
        (self.state / "ens1.dies").touch()
        for script in ("multiqueue-tune.sh", "hybrid-tune.sh"):
            with self.subTest(script=script):
                self.reset()
                self.assertIn("has not come back", self.run_script(script))
                self.assertEqual(self.channel_changes(), ["ens1 8"])

    def test_a_port_outside_the_active_aggregator_has_not_come_back(self):
        (self.net / "ens1/bonding_slave/ad_aggregator_id").write_text("2\n")
        self.run_script("multiqueue-tune.sh")
        self.assertEqual(self.channel_changes(), ["ens1 8"])

    def test_active_backup_bond_has_no_lacp_state(self):
        for name in self.PORTS:
            (self.net / name / "bonding_slave/ad_actor_oper_port_state").write_text("N/A\n")
        self.run_script("multiqueue-tune.sh")
        self.assertEqual(len(self.channel_changes()), 3)


class StandaloneCardsTest(NicTuneCase):
    def test_channels_are_capped_by_the_cores(self):
        self.add_card("eth0", queues=8, max_queues=63)
        self.run_script("multiqueue-tune.sh")
        self.assertEqual(self.channel_changes(), [f"eth0 {CPUS}"])

    def test_more_channels_than_cores_are_left_alone(self):
        self.add_card("eth0", queues=16, max_queues=63)
        self.run_script("multiqueue-tune.sh")
        self.assertEqual(self.channel_changes(), [])

    def test_a_mask_left_by_the_previous_mode_is_cleared(self):
        self.add_card("eth0", queues=12, max_queues=12)
        for script in ("multiqueue-tune.sh", "hybrid-tune.sh"):
            with self.subTest(script=script):
                self.run_script("network-tune.sh")
                self.assertEqual(self.rps("eth0"), {ALL_CPUS_MASK})
                self.run_script(script)
                self.assertEqual(self.rps("eth0"), {"0"})

    def test_hybrid_counts_real_queues_when_the_card_refuses_more(self):
        self.add_card("eth0", queues=1, max_queues=2)
        self.stub("ethtool", FAKE_ETHTOOL.replace("-L) echo", "-L) exit 1; echo"))
        self.run_script("hybrid-tune.sh")
        self.assertEqual(self.rps("eth0"), {ALL_CPUS_MASK})

    def test_bridge_port_and_card_without_link_are_skipped(self):
        self.add_card("eth0", queues=4, max_queues=4)
        (self.net / "vmbr0/bridge").mkdir(parents=True)
        (self.net / "eth0/master").symlink_to(self.net / "vmbr0")
        self.add_card("eth1", queues=4, max_queues=4)
        (self.net / "eth1/carrier").write_text("0\n")
        for script in ALL_SCRIPTS:
            with self.subTest(script=script):
                self.assertNotIn("- eth", self.configured(script))


if __name__ == "__main__":
    unittest.main()
