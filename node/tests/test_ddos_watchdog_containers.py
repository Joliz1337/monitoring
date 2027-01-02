"""Сторож анти-DDoS и контейнеры: фильтр DOCKER-USER остаётся в силе, SYN-флуд внутри контейнера виден.

SYNPROXY открывает соединение с контейнером сам, через OUTPUT, и DOCKER-USER такого
клиента не проверяет: закрытый фильтром порт в аварийном режиме открывался всем.
Настоящие функции configs/ddos-watchdog.sh гоняются под bash с подставными командами.
"""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WATCHDOG = Path(__file__).resolve().parents[2] / "configs" / "ddos-watchdog.sh"
CLI_MARKER = "# ── CLI ──"
CONTAINER_PORT = "80"
HOST_PORT = "443"
OLD_DOCKER_STUB = "-A DOCKER-USER -j RETURN\n"
ADMIN_FILTER = "-N DOCKER-USER\n-A DOCKER-USER -i eth0 -p tcp -m conntrack --ctstate NEW --ctorigdstport 80 -j DROP\n"
NOTRACK = "-A PREROUTING -p tcp -m tcp --dport {} --tcp-flags FIN,SYN,RST,ACK SYN -j CT --notrack\n"

STUBS = {
    "ss": 'case "$*" in *-tln*) cat "$STUB_DIR/listeners" ;; esac',
    "iptables": (
        'echo "$*" >> "$STUB_DIR/iptables.log"\n'
        'case "$*" in\n'
        '    "-S DOCKER-USER") cat "$STUB_DIR/docker_user" ;;\n'
        '    "-t raw -S PREROUTING") cat "$STUB_DIR/raw_prerouting" ;;\n'
        '    *"-S ANTIDDOS"*) echo "-A ANTIDDOS -j RETURN" ;;\n'
        'esac'
    ),
    "sysctl": "echo 1",
    "ipset": "",
    "modprobe": "",
    "lsns": 'cat "$STUB_DIR/namespaces"',
}


def listener(port: str, process: str) -> str:
    return f'LISTEN 0 4096 0.0.0.0:{port} 0.0.0.0:* users:(("{process}",pid=10,fd=7))\n'


@unittest.skipIf(sys.platform == "win32", "bash-скрипт хоста: на Windows гоняется под WSL")
class WatchdogLibraryCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        library, marker, _ = WATCHDOG.read_text(encoding="utf-8").partition(CLI_MARKER)
        self.assertTrue(marker, "в скрипте не найден CLI-разбор")
        (self.work / "lib.sh").write_text(library.replace("/proc/", f"{self.work}/proc/"), encoding="utf-8")
        for name, body in STUBS.items():
            stub = self.work / name
            stub.write_text(f"#!/bin/bash\n{body}\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)
        for name in ("listeners", "docker_user", "raw_prerouting", "namespaces", "iptables.log"):
            (self.work / name).write_text("")

    def run_bash(self, commands: str) -> str:
        env = {**os.environ, "STUB_DIR": str(self.work), "PATH": f"{self.work}:{os.environ['PATH']}"}
        result = subprocess.run(
            ["bash", "-c", f'source "{self.work}/lib.sh"; RUN_DIR="{self.work}"; {commands}'],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout


class ContainerFilterTest(WatchdogLibraryCase):
    def setUp(self):
        super().setUp()
        (self.work / "listeners").write_text(listener(CONTAINER_PORT, "docker-proxy") + listener(HOST_PORT, "nginx"))

    def emergency_rules(self, docker_user: str) -> list[str]:
        (self.work / "docker_user").write_text(docker_user)
        return self.run_bash("DRYRUN=1; build_chain; build_transit_chain").splitlines()

    @staticmethod
    def ports(rules: list[str], target: str) -> set[str]:
        found = set()
        for rule in rules:
            if target in rule and (match := re.search(r"--dports? (\S+)", rule)):
                found.update(match[1].split(","))
        return found

    def test_container_port_gets_synproxy_without_a_filter(self):
        for docker_user in ("", OLD_DOCKER_STUB):
            rules = self.emergency_rules(docker_user)
            self.assertEqual(self.ports(rules, "-j SYNPROXY"), {CONTAINER_PORT, HOST_PORT}, docker_user)
            self.assertEqual(self.ports(rules, "--notrack"), {CONTAINER_PORT, HOST_PORT}, docker_user)

    def test_filtered_container_port_stays_out_of_synproxy(self):
        rules = self.emergency_rules(ADMIN_FILTER)
        self.assertEqual(self.ports(rules, "-j SYNPROXY"), {HOST_PORT})
        self.assertEqual(self.ports(rules, "--notrack"), {HOST_PORT})
        self.assertEqual(self.ports(rules, "TCPOPTSTRIP"), {HOST_PORT})
        self.assertFalse([r for r in rules if "-A ANTIDDOS_TRUSTED" in r])

    def test_filtered_container_port_keeps_the_rate_limit(self):
        rules = self.emergency_rules(ADMIN_FILTER)
        self.assertTrue([r for r in rules if "-A ANTIDDOS_TRANSIT" in r and "hashlimit" in r])

    def test_only_filtered_containers_means_no_synproxy_at_all(self):
        (self.work / "listeners").write_text(listener(CONTAINER_PORT, "docker-proxy"))
        rules = self.emergency_rules(ADMIN_FILTER)
        self.assertFalse([r for r in rules if "-j SYNPROXY" in r or "--notrack" in r])

    def selfheal_commands(self, docker_user: str) -> list[str]:
        (self.work / "docker_user").write_text(docker_user)
        (self.work / "raw_prerouting").write_text(NOTRACK.format(CONTAINER_PORT) + NOTRACK.format(HOST_PORT))
        self.run_bash("selfheal")
        return (self.work / "iptables.log").read_text().splitlines()

    def test_filter_enabled_under_attack_takes_the_port_out_of_synproxy(self):
        commands = self.selfheal_commands(ADMIN_FILTER)
        self.assertIn(f"-t raw -D PREROUTING -p tcp --dport {CONTAINER_PORT} --syn -j CT --notrack", commands)
        chain = [c for c in commands if c.startswith("-A ANTIDDOS ")]
        self.assertEqual(self.ports(chain, "-j SYNPROXY"), {HOST_PORT})

    def test_selfheal_leaves_an_intact_chain_alone(self):
        self.assertNotIn("-F ANTIDDOS", self.selfheal_commands(""))


class ContainerSyncookiesTest(WatchdogLibraryCase):
    HOST, NGINX = "1", "700"

    def sample(self, *cycles: dict[str, int]) -> str:
        """Причина тревоги после замеров; замер — {pid: SyncookiesSent его сетевого стека}."""
        reason = ""
        for counters in cycles:
            (self.work / "namespaces").write_text("".join(f"40265{pid} {pid}\n" for pid in counters))
            for pid, sent in counters.items():
                netstat = self.work / "proc" / pid / "net" / "netstat"
                netstat.parent.mkdir(parents=True, exist_ok=True)
                netstat.write_text(
                    f"TcpExt: SyncookiesSent SyncookiesRecv\nTcpExt: {sent} 0\nIpExt: InNoRoutes\nIpExt: 0\n"
                )
            reason = self.run_bash('SYNCOOKIE_DELTA=200; sample_signals; echo "$SIG_STRONG $SIG_REASON"').strip()
        return reason

    def test_flood_inside_a_container_is_a_strong_signal(self):
        reason = self.sample({self.HOST: 0, self.NGINX: 50}, {self.HOST: 0, self.NGINX: 12050})
        self.assertEqual(reason, "1 syncookies +12000/cycle (containers +12000)")

    def test_flood_on_the_host_reads_as_before(self):
        reason = self.sample({self.HOST: 5, self.NGINX: 50}, {self.HOST: 905, self.NGINX: 50})
        self.assertEqual(reason, "1 syncookies +900/cycle")

    def test_container_missed_by_one_sample_is_not_a_flood(self):
        reason = self.sample(
            {self.HOST: 0, self.NGINX: 12050}, {self.HOST: 0}, {self.HOST: 0, self.NGINX: 12050},
        )
        self.assertEqual(reason, "0")

    def test_restarted_container_is_not_a_flood(self):
        reason = self.sample({self.HOST: 0, self.NGINX: 12050}, {self.HOST: 0, self.NGINX: 3})
        self.assertEqual(reason, "0")

    def test_counter_file_of_the_previous_version_is_not_a_flood(self):
        (self.work / "syncookies").write_text("7\n")
        self.assertEqual(self.sample({self.HOST: 12050}), "0")


if __name__ == "__main__":
    unittest.main()
