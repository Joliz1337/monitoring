"""scripts/fix-warp.sh: чинит автозапуск и память WARP и не трогает то, что уже в порядке.

Скрипт гоняется настоящим bash, пути к файлам хоста переписаны во временный каталог,
systemctl, warp-cli, journalctl и sleep — заглушки: вызовы systemctl пишутся в журнал,
состояние служб и соединения лежит файлами.

Запуск из node/ (на Windows — под WSL):  python -m unittest tests.test_fix_warp
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
INSTALLER = (REPO / "install.sh").read_text(encoding="utf-8")
SCRIPT = (REPO / "scripts" / "fix-warp.sh").read_text(encoding="utf-8")

UNIT = "etc/systemd/system/warp-auto.service"
NETWORK_FIX = "usr/local/bin/warp-fix-network.sh"
MEMORY_LIMIT = "etc/systemd/system/warp-svc.service.d/memory-limit.conf"

FAKE_SYSTEMCTL = """#!/bin/sh
[ "$1" = is-active ] && { [ -f "$FAKE/active" ]; exit $?; }
echo "$*" >> "$FAKE/calls"
[ "$*" = "restart warp-auto" ] && [ ! -f "$FAKE/broken" ] && touch "$FAKE/active" "$FAKE/connected"
exit 0
"""
FAKE_WARP_CLI = """#!/bin/sh
[ -f "$FAKE/connected" ] && echo "Status update: Connected" || echo "Status update: Disconnected"
"""


def heredoc(source: str, marker: str) -> str:
    return re.search(rf"<< '{marker}'[^\n]*\n(.*?)^{marker}$", source, re.S | re.M).group(1)


class SameFilesAsInstallerTest(unittest.TestCase):
    def test_texts_match(self):
        for marker in ("FIXSCRIPT", "SYSTEMD", "OVERRIDE"):
            with self.subTest(marker=marker):
                self.assertEqual(heredoc(SCRIPT, marker), heredoc(INSTALLER, marker))


@unittest.skipIf(sys.platform == "win32", "bash-скрипт хоста: на Windows гоняется под WSL")
@unittest.skipUnless(shutil.which("bash"), "bash not available")
class FixWarpTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.stub("systemctl", FAKE_SYSTEMCTL)
        self.stub("warp-cli", FAKE_WARP_CLI)
        self.stub("journalctl", "#!/bin/sh\necho journal\n")
        self.stub("sleep", "#!/bin/sh\nexit 0\n")
        # Системный PATH урезан: настоящего warp-cli в нём быть не должно
        self.env = {"PATH": f"{self.bin}:/usr/bin:/bin", "FAKE": str(self.root), "LC_ALL": "C.UTF-8"}
        text = SCRIPT
        for path in (UNIT, NETWORK_FIX, MEMORY_LIMIT):
            text = text.replace(f"=/{path}\n", f"={self.root}/{path}\n", 1)
        self.script = self.root / "fix-warp.sh"
        self.script.write_text(text, encoding="utf-8")

    def stub(self, name: str, text: str) -> None:
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def installed(self, memory: str | None = None) -> None:
        """Сервер, который установщик настроил до исправления."""
        files = {
            UNIT: "[Service]\nExecStart=/usr/bin/warp-cli connect\nExecStop=/usr/bin/warp-cli disconnect\n",
            NETWORK_FIX: "#!/bin/bash\n",
            MEMORY_LIMIT: memory,
        }
        for path, text in files.items():
            if text is not None:
                file = self.root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text)

    def text(self, path: str) -> str:
        return (self.root / path).read_text()

    def run_script(self) -> tuple[int, str, list[str]]:
        calls = self.root / "calls"
        calls.unlink(missing_ok=True)
        result = subprocess.run(["bash", str(self.script)], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(result.stderr, "")
        return result.returncode, result.stdout, calls.read_text().splitlines() if calls.exists() else []

    def test_server_without_warp_is_skipped(self):
        (self.bin / "warp-cli").unlink()
        self.installed()
        code, output, calls = self.run_script()
        self.assertEqual((code, calls), (0, []))
        self.assertIn("не установлен", output)

    def test_warp_installed_by_hand_is_skipped(self):
        code, output, calls = self.run_script()
        self.assertEqual((code, calls), (0, []))
        self.assertIn("не установщиком", output)
        self.assertFalse((self.root / MEMORY_LIMIT).exists())

    def test_old_server_is_fixed_once(self):
        self.installed(memory="[Service]\nMemoryMax=1G\nRestart=always\nRestartSec=5\n")
        code, output, calls = self.run_script()
        self.assertEqual(code, 0, output)
        self.assertIn("ИСПРАВЛЕНО: автозапуск, память", output)
        self.assertEqual(self.text(UNIT), heredoc(INSTALLER, "SYSTEMD"))
        self.assertEqual(self.text(NETWORK_FIX), heredoc(INSTALLER, "FIXSCRIPT"))
        self.assertTrue(os.access(self.root / NETWORK_FIX, os.X_OK))
        self.assertIn("restart warp-svc", calls)

        code, output, calls = self.run_script()
        self.assertEqual((code, calls), (0, []))
        self.assertIn("ничего не менял", output)

    def test_daemon_is_not_restarted_when_only_the_unit_is_old(self):
        self.installed(memory=heredoc(INSTALLER, "OVERRIDE"))
        _, output, calls = self.run_script()
        self.assertIn("ИСПРАВЛЕНО: автозапуск", output)
        self.assertNotIn("restart warp-svc", calls)

    def test_own_memory_limit_is_kept(self):
        self.installed(memory="[Service]\nMemoryMax=3G")
        self.run_script()
        self.assertEqual(self.text(MEMORY_LIMIT), "[Service]\nMemoryMax=3G\n[Service]\nMemorySwapMax=0\n")

    def test_missing_memory_limit_is_created(self):
        self.installed()
        self.run_script()
        self.assertEqual(self.text(MEMORY_LIMIT), heredoc(INSTALLER, "OVERRIDE"))

    def test_failure_is_reported(self):
        self.installed()
        (self.root / "broken").touch()
        code, output, _ = self.run_script()
        self.assertEqual(code, 1)
        self.assertIn("ОШИБКА", output)
        self.assertIn("Disconnected", output)


if __name__ == "__main__":
    unittest.main()
