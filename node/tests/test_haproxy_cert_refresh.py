"""Tests for putting renewed or uploaded certificates into HAProxy without a reload.

Runnable with plain stdlib:  python -m unittest discover -s node/tests

Каждый reload через hard-stop-after (1 ч) обрывает долгие сессии релея, а обновление
сертификатов раньше заканчивалось reload всегда. Теперь неизменившийся файл HAProxy не
трогает, изменившийся меняется через сокет (set/commit ssl cert), а reload остаётся
там, где без него HAProxy отдавал бы старый сертификат.
"""

import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.haproxy_manager import CertbotResult, HAProxyManager  # noqa: E402

CERT = "-----BEGIN CERTIFICATE-----\nMIIBcert\n-----END CERTIFICATE-----\n"
RENEWED_CERT = "-----BEGIN CERTIFICATE-----\nMIIBrenewed\n-----END CERTIFICATE-----\n"
KEY = "-----BEGIN PRIVATE KEY-----\nMIIBkey\n-----END PRIVATE KEY-----\n"
STATS_SOCKET_CONFIG = "global\n    stats socket /run/haproxy.sock mode 660 level admin\n"
RELOADED = (True, "HAProxy reloaded successfully")


def config_lock_is_held(lock: threading.RLock) -> bool:
    """Замок держит кто-то, кроме потока-пробы: из другого потока он не берётся."""
    acquired = []

    def probe() -> None:
        got = lock.acquire(blocking=False)
        if got:
            lock.release()
        acquired.append(got)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    return not acquired[0]


class RefreshFixture:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.combined = Path(tmp.name) / "live" / "a.example" / "combined.pem"
        self.combined.parent.mkdir(parents=True)
        self.combined.write_text(CERT + KEY)
        self.path = str(self.combined)
        self.listed = f"# filename\n{self.path}\n"
        self.default_replies = {"set ssl cert": f"Transaction created for certificate {self.path}!\n"}
        self.replies: dict[str, str] = {}
        self.commands: list[str] = []
        self.commands_outside_lock: list[str] = []
        self.config = ""
        self.running = True
        self.socket_error: OSError | None = None
        self.failing_command = ""

        manager = HAProxyManager.__new__(HAProxyManager)
        manager._config_change_lock = threading.RLock()
        manager.is_running = lambda: self.running
        manager._read_config = lambda: self.config
        manager.runtime_command = self.runtime_command
        self.manager = manager

    def runtime_command(self, command: str) -> str:
        self.commands.append(command)
        if not config_lock_is_held(self.manager._config_change_lock):
            self.commands_outside_lock.append(command)
        if self.socket_error is not None and command.startswith(self.failing_command):
            raise self.socket_error
        replies = {**self.default_replies, **self.replies}
        return next((reply for verb, reply in replies.items() if command.startswith(verb)), "")


class RefreshCertificateTests(RefreshFixture, unittest.TestCase):
    def test_known_certificate_is_replaced_through_the_socket(self):
        self.replies = {"show ssl cert": self.listed, "commit ssl cert": f"Committing {self.path}.\nSuccess!"}
        self.assertTrue(self.manager.refresh_certificate(self.combined))
        self.assertEqual([c.split("\n")[0] for c in self.commands],
                         ["show ssl cert", f"set ssl cert {self.path} <<", f"commit ssl cert {self.path}"])

    def test_socket_commands_run_inside_settled_config(self):
        self.replies = {"show ssl cert": self.listed, "commit ssl cert": "Success!"}
        self.manager.refresh_certificate(self.combined)
        self.assertEqual(self.commands_outside_lock, [])

    def test_payload_has_no_blank_line_and_ends_with_the_last_pem_line(self):
        # Пустая строка завершает ввод после «<<»: внутри PEM она обрезала бы ключ
        self.combined.write_text(CERT + "\n" + KEY + "\n")
        self.replies = {"show ssl cert": self.listed, "commit ssl cert": "Success!"}
        self.manager.refresh_certificate(self.combined)
        self.assertEqual(self.commands[1], f"set ssl cert {self.path} <<\n" + CERT + KEY.rstrip("\n") + "\n")

    def test_failed_commit_is_aborted_and_asks_for_a_reload(self):
        self.replies = {"show ssl cert": self.listed, "commit ssl cert": "Can't commit"}
        self.assertFalse(self.manager.refresh_certificate(self.combined))
        self.assertEqual(self.commands[-1], f"abort ssl cert {self.path}")

    def test_refused_transaction_is_aborted_without_commit(self):
        self.replies = {"show ssl cert": self.listed,
                        "set ssl cert": "The command is too big for the buffer size.\n"}
        self.assertFalse(self.manager.refresh_certificate(self.combined))
        self.assertEqual([c.split("\n")[0] for c in self.commands],
                         ["show ssl cert", f"set ssl cert {self.path} <<", f"abort ssl cert {self.path}"])

    def test_updated_transaction_is_committed(self):
        self.replies = {"show ssl cert": self.listed,
                        "set ssl cert": f"Transaction updated for certificate {self.path}!\n",
                        "commit ssl cert": "Success!"}
        self.assertTrue(self.manager.refresh_certificate(self.combined))
        self.assertEqual(self.commands[-1], f"commit ssl cert {self.path}")

    def test_unfinished_transaction_line_is_not_a_loaded_certificate(self):
        self.replies = {"show ssl cert": f"# transaction\n*{self.path}\n# filename\n"}
        self.config = "frontend f\n    bind *:443 ssl crt /etc/letsencrypt/live/a.example/combined.pem\n"
        self.assertFalse(self.manager.refresh_certificate(self.combined))
        self.assertEqual(self.commands, ["show ssl cert"])

    def test_longer_path_in_the_list_is_not_this_certificate(self):
        self.replies = {"show ssl cert": f"# filename\n{self.path}.old\n"}
        self.config = "frontend f\n    bind *:443\n"
        self.assertTrue(self.manager.refresh_certificate(self.combined))
        self.assertEqual(self.commands, ["show ssl cert"])

    def test_certificate_haproxy_knows_under_another_path_gets_a_reload(self):
        self.replies = {"show ssl cert": "# filename\n/other/a.example/combined.pem\n"}
        self.config = "frontend f\n    bind *:443 ssl crt /other/a.example/combined.pem\n"
        self.assertFalse(self.manager.refresh_certificate(self.combined))

    def test_unused_certificate_needs_nothing(self):
        self.replies = {"show ssl cert": "# filename\n"}
        self.config = "frontend f\n    bind *:443\n"
        self.assertTrue(self.manager.refresh_certificate(self.combined))
        self.assertEqual(self.commands, ["show ssl cert"])

    def test_stopped_haproxy_needs_nothing(self):
        self.running = False
        self.assertTrue(self.manager.refresh_certificate(self.combined))
        self.assertEqual(self.commands, [])

    def test_socket_failure_asks_for_a_reload(self):
        self.socket_error = ConnectionRefusedError("refused")
        self.assertFalse(self.manager.refresh_certificate(self.combined))
        self.assertEqual(self.commands, ["show ssl cert"])

    def test_socket_timeout_on_commit_asks_for_a_reload(self):
        self.replies = {"show ssl cert": self.listed}
        self.socket_error = TimeoutError("timed out")
        self.failing_command = "commit ssl cert"
        self.assertFalse(self.manager.refresh_certificate(self.combined))

    def test_unreadable_file_asks_for_a_reload(self):
        self.combined.unlink()
        self.assertFalse(self.manager.refresh_certificate(self.combined))
        self.assertEqual(self.commands, [])


class FakeStatsSocket:
    """Сокет HAProxy: на команду отвечает по её началу и закрывает соединение."""
    replies: dict[bytes, bytes] = {}
    sent: list[bytes] = []

    def __init__(self, *args):
        self.reply = b""

    def settimeout(self, timeout: float) -> None:
        pass

    def connect(self, path: str) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)
        self.reply = next((reply for verb, reply in self.replies.items() if data.startswith(verb)), b"")

    def recv(self, size: int) -> bytes:
        reply, self.reply = self.reply, b""
        return reply

    def close(self) -> None:
        pass


class PayloadOnTheWireTests(RefreshFixture, unittest.TestCase):
    def test_payload_ends_with_exactly_one_empty_line(self):
        self.combined.write_text(CERT + "\n\n" + KEY + "\n")
        self.config = STATS_SOCKET_CONFIG
        del self.manager.runtime_command
        FakeStatsSocket.sent = []
        FakeStatsSocket.replies = {
            b"show ssl cert": self.listed.encode(),
            b"set ssl cert": b"Transaction created!\n",
            b"commit ssl cert": b"Committing.\nSuccess!\n",
        }
        fake_socket_module = types.SimpleNamespace(AF_UNIX=1, SOCK_STREAM=1, socket=FakeStatsSocket)

        with mock.patch("app.services.haproxy_manager.socket", fake_socket_module):
            self.assertTrue(self.manager.refresh_certificate(self.combined))

        self.assertEqual(FakeStatsSocket.sent[1],
                         f"set ssl cert {self.path} <<\n{CERT}{KEY}\n".encode())


class CertificateFilesFixture:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.certs_dir = Path(tmp.name) / "live"
        self.reloads = 0
        self.reload_args: list[bool] = []
        self.reloads_outside_lock = 0
        self.refreshed: list[Path] = []
        self.refresh_result = True
        self.stopped_for_certbot = False
        self.resumed: list[bool] = []
        self.renewed_by_certbot: list[str] = []

        manager = HAProxyManager.__new__(HAProxyManager)
        manager.certs_dir = self.certs_dir
        manager._cert_info_cache = {}
        manager._config_change_lock = threading.RLock()
        manager._release_port_80 = lambda: (self.stopped_for_certbot, None)
        manager._reclaim_port_80 = self.resumed.append
        manager._run_certbot = self.run_certbot
        manager.refresh_certificate = self.refresh
        manager.reload = self.reload
        self.manager = manager
        self.combined = self.add_certificate("a.example")

        patcher = mock.patch("app.services.haproxy_manager.shutil.which", return_value="/usr/bin/certbot")
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_certificate(self, domain: str) -> Path:
        cert_dir = self.certs_dir / domain
        cert_dir.mkdir(parents=True)
        (cert_dir / "fullchain.pem").write_text(CERT)
        (cert_dir / "privkey.pem").write_text(KEY)
        combined = cert_dir / "combined.pem"
        combined.write_text(CERT + KEY)
        return combined

    async def run_certbot(self, cmd: list[str], timeout_sec: int) -> CertbotResult:
        for domain in self.renewed_by_certbot:
            (self.certs_dir / domain / "fullchain.pem").write_text(RENEWED_CERT)
        return CertbotResult(returncode=0, stdout="", stderr="")

    def refresh(self, combined: Path) -> bool:
        self.refreshed.append(combined)
        return self.refresh_result

    def reload(self, auto_start: bool = True) -> tuple[bool, str]:
        self.reloads += 1
        self.reload_args.append(auto_start)
        if not config_lock_is_held(self.manager._config_change_lock):
            self.reloads_outside_lock += 1
        return RELOADED


class RenewCertificatesTests(CertificateFilesFixture, unittest.IsolatedAsyncioTestCase):
    async def test_renewal_that_changed_nothing_touches_nothing(self):
        result = await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed), (0, []))
        self.assertEqual(result, (True, "Renewal completed. Updated: 1, Failed: 0", ["a.example"]))

    async def test_renewed_certificate_goes_in_without_reload(self):
        self.renewed_by_certbot = ["a.example"]
        result = await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))
        self.assertEqual(result, (True, "Renewal completed. Updated: 1, Failed: 0", ["a.example"]))

    async def test_failed_refresh_reloads_once(self):
        other = self.add_certificate("b.example")
        self.renewed_by_certbot = ["a.example", "b.example"]
        self.refresh_result = False
        await self.manager.renew_certificates()
        self.assertEqual(self.reloads, 1)
        self.assertEqual(self.reload_args, [False])
        self.assertEqual(self.refreshed, [self.combined, other])

    async def test_reload_runs_inside_settled_config(self):
        self.renewed_by_certbot = ["a.example"]
        self.refresh_result = False
        await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.reloads_outside_lock), (1, 0))

    async def test_haproxy_restarted_after_certbot_already_has_the_new_certificate(self):
        self.stopped_for_certbot = True
        self.renewed_by_certbot = ["a.example"]
        result = await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed, self.resumed), (0, [], [True]))
        self.assertEqual(result, (True, "Renewal completed. Updated: 1, Failed: 0", ["a.example"]))


class RenewCertificateTests(CertificateFilesFixture, unittest.IsolatedAsyncioTestCase):
    async def test_renewed_certificate_goes_in_without_reload(self):
        self.renewed_by_certbot = ["a.example"]
        success, message, _ = await self.manager.renew_certificate("a.example")
        self.assertEqual((success, message), (True, "Certificate for a.example renewed successfully"))
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))

    async def test_refused_certificate_reloads_once(self):
        self.renewed_by_certbot = ["a.example"]
        self.refresh_result = False
        await self.manager.renew_certificate("a.example")
        self.assertEqual((self.reloads, self.reload_args, self.reloads_outside_lock), (1, [False], 0))

    async def test_renewal_that_changed_nothing_touches_nothing(self):
        await self.manager.renew_certificate("a.example")
        self.assertEqual((self.reloads, self.refreshed), (0, []))

    async def test_haproxy_restarted_after_certbot_already_has_the_new_certificate(self):
        self.stopped_for_certbot = True
        self.renewed_by_certbot = ["a.example"]
        success, _, _ = await self.manager.renew_certificate("a.example")
        self.assertTrue(success)
        self.assertEqual((self.reloads, self.refreshed, self.resumed), (0, [], [True]))


class GenerateCertificateTests(CertificateFilesFixture, unittest.IsolatedAsyncioTestCase):
    async def test_certificate_renewed_in_place_goes_in_without_reload(self):
        # certbot certonly продлевает существующий сертификат на месте, если срок подошёл
        self.renewed_by_certbot = ["a.example"]
        result = await self.manager.generate_certificate("a.example", method="webroot")
        self.assertEqual(result, (True, "Certificate for a.example generated successfully", None))
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))

    async def test_refused_certificate_reloads_once(self):
        self.renewed_by_certbot = ["a.example"]
        self.refresh_result = False
        await self.manager.generate_certificate("a.example")
        self.assertEqual((self.reloads, self.reloads_outside_lock), (1, 0))

    async def test_certificate_not_yet_due_touches_nothing(self):
        await self.manager.generate_certificate("a.example")
        self.assertEqual((self.reloads, self.refreshed), (0, []))

    async def test_haproxy_restarted_after_certbot_already_has_the_new_certificate(self):
        self.stopped_for_certbot = True
        self.renewed_by_certbot = ["a.example"]
        success, _, _ = await self.manager.generate_certificate("a.example")
        self.assertTrue(success)
        self.assertEqual((self.reloads, self.refreshed, self.resumed), (0, [], [True]))


class UploadCertificateTests(CertificateFilesFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        valid = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        patcher = mock.patch("app.services.haproxy_manager.subprocess.run", return_value=valid)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_uploaded_certificate_goes_in_without_reload(self):
        result = self.manager.upload_certificate("a.example", RENEWED_CERT, KEY)
        self.assertEqual(result, (True, "Certificate for a.example uploaded successfully"))
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))

    def test_same_certificate_uploaded_again_touches_nothing(self):
        self.manager.upload_certificate("a.example", CERT, KEY)
        self.assertEqual((self.reloads, self.refreshed), (0, []))

    def test_refused_certificate_reloads_once(self):
        self.refresh_result = False
        self.manager.upload_certificate("a.example", RENEWED_CERT, KEY)
        self.assertEqual((self.reloads, self.reload_args, self.reloads_outside_lock), (1, [False], 0))


if __name__ == "__main__":
    unittest.main()
