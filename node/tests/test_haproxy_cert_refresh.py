"""Tests for putting renewed or uploaded certificates into HAProxy without a reload.

Runnable with plain stdlib:  python -m unittest discover -s node/tests

Каждый reload через hard-stop-after (1 ч) обрывает долгие сессии релея, а обновление
сертификатов раньше заканчивалось reload всегда. Теперь неизменившийся файл HAProxy не
трогает, изменившийся меняется через сокет (set/commit ssl cert), а reload остаётся
там, где без него HAProxy отдавал бы старый сертификат. Сертификат, который HAProxy
отдаёт не таким, как на диске, догоняет следующий прогон — по отпечатку из show ssl cert.
"""

import datetime
import hashlib
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.haproxy_manager import CertbotResult, HAProxyManager  # noqa: E402

STATS_SOCKET_CONFIG = "global\n    stats socket /run/haproxy.sock mode 660 level admin\n"
RELOADED = (True, "HAProxy reloaded successfully")
FIRST_CERT_BLOCK = re.compile(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL)


def make_certificate(common_name: str) -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=2)).sign(key, hashes.SHA256()))
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    return cert.public_bytes(serialization.Encoding.PEM).decode(), key_pem.decode()


CERT, KEY = make_certificate("old.example")
RENEWED_CERT, _ = make_certificate("new.example")
UNPARSEABLE_CERT = "-----BEGIN CERTIFICATE-----\nnot a certificate\n-----END CERTIFICATE-----\n"


def fingerprint(pem: str) -> str:
    """SHA1 FingerPrint так, как его печатает show ssl cert <путь> (проверено на 2.8 и 3.0):
    sha1 первого сертификата PEM, 40 заглавных шестнадцатеричных цифр без разделителей."""
    der = ssl.PEM_cert_to_DER_cert(FIRST_CERT_BLOCK.search(pem).group(0))
    return hashlib.sha1(der).hexdigest().upper()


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

    def __init__(self, replies: dict[bytes, bytes], sent: list[bytes]):
        self.replies = replies
        self.sent = sent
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
        sent: list[bytes] = []
        replies = {
            b"show ssl cert": self.listed.encode(),
            b"set ssl cert": b"Transaction created!\n",
            b"commit ssl cert": b"Committing.\nSuccess!\n",
        }
        fake_socket_module = types.SimpleNamespace(
            AF_UNIX=1, SOCK_STREAM=1, socket=lambda *args: FakeStatsSocket(replies, sent))

        with mock.patch("app.services.haproxy_manager.socket", fake_socket_module):
            self.assertTrue(self.manager.refresh_certificate(self.combined))

        self.assertEqual(sent[1], f"set ssl cert {self.path} <<\n{CERT}{KEY}\n".encode())


def command_path(head: str, verb: str) -> str:
    return head.removeprefix(verb).removesuffix(" <<")


class FakeCertificateSocket:
    """HAProxy с сертификатами: путь → отпечаток того, что он сейчас отдаёт под этим путём."""

    def __init__(self):
        self.served: dict[str, str] = {}
        self.pending: dict[str, str] = {}
        self.commands: list[str] = []
        self.refuse_set = False
        self.detail_has_fingerprint = True

    def __call__(self, command: str) -> str:
        self.commands.append(command)
        head, _, payload = command.partition("\n")
        if head == "show ssl cert":
            return "# filename\n" + "".join(f"{path}\n" for path in self.served) + "\n"
        if head.startswith("show ssl cert "):
            return self.detail(command_path(head, "show ssl cert "))
        if head.startswith("set ssl cert "):
            path = command_path(head, "set ssl cert ")
            if self.refuse_set:
                return f"unable to load certificate from file '{path}'.\nCan't update {path}!\n"
            self.pending[path] = payload
            return f"Transaction created for certificate {path}!\n"
        if head.startswith("commit ssl cert "):
            path = command_path(head, "commit ssl cert ")
            self.served[path] = fingerprint(self.pending.pop(path))
            return f"Committing {path}.\nSuccess!\n"
        if head.startswith("abort ssl cert "):
            path = command_path(head, "abort ssl cert ")
            self.pending.pop(path, None)
            return f"Transaction aborted for certificate '{path}'!\n"
        return "Unknown command.\n"

    def detail(self, path: str) -> str:
        lines = [f"Filename: {path}", "Status: Used", "Serial: 01", "Algorithm: EC256"]
        if self.detail_has_fingerprint:
            lines.append(f"SHA1 FingerPrint: {self.served[path]}")
        lines += ["Subject: /CN=a.example", "Issuer: /CN=a.example", "OCSP Response Key: ", "", ""]
        return "\n".join(lines)

    def replaced(self) -> list[Path]:
        return [Path(command_path(c.split("\n")[0], "set ssl cert ")) for c in self.commands
                if c.startswith("set ssl cert ")]

    def read_files(self) -> None:
        for path in self.served:
            self.served[path] = fingerprint(Path(path).read_text())


def link_directory(target: Path, link: Path) -> None:
    """Второе имя того же каталога; Windows без права на симлинки получает junction."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        import _winapi
        _winapi.CreateJunction(str(target), str(link))


class CertificateFilesFixture:
    """Файлы сертификатов и HAProxy с настоящими refresh_certificate и сверкой отпечатков."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.certs_dir = Path(tmp.name) / "live"
        self.haproxy = FakeCertificateSocket()
        self.socket_error_on = ""
        self.commands_outside_lock: list[str] = []
        self.running = True
        self.config = ""
        self.reloads = 0
        self.reload_args: list[bool] = []
        self.reloads_outside_lock = 0
        self.stopped_for_certbot = False
        self.restart_reads_files = True
        self.resumed: list[bool] = []
        self.renewed_by_certbot: list[str] = []

        manager = HAProxyManager.__new__(HAProxyManager)
        manager.certs_dir = self.certs_dir
        manager._cert_info_cache = {}
        manager._config_change_lock = threading.RLock()
        manager._release_port_80 = lambda: (self.stopped_for_certbot, None)
        manager._reclaim_port_80 = self.reclaim_port_80
        manager._run_certbot = self.run_certbot
        manager.is_running = lambda: self.running
        manager._read_config = lambda: self.config
        manager.runtime_command = self.runtime_command
        manager.reload = self.reload
        self.manager = manager
        self.combined = self.add_certificate("a.example")

        patcher = mock.patch("app.services.haproxy_manager.shutil.which", return_value="/usr/bin/certbot")
        patcher.start()
        self.addCleanup(patcher.stop)

    @property
    def refreshed(self) -> list[Path]:
        return self.haproxy.replaced()

    def add_certificate(self, domain: str, fullchain: str = CERT) -> Path:
        cert_dir = self.certs_dir / domain
        cert_dir.mkdir(parents=True)
        (cert_dir / "fullchain.pem").write_text(fullchain)
        (cert_dir / "privkey.pem").write_text(KEY)
        combined = cert_dir / "combined.pem"
        combined.write_text(fullchain + KEY)
        self.haproxy.served[str(combined)] = fingerprint(CERT)
        return combined

    def runtime_command(self, command: str) -> str:
        if not config_lock_is_held(self.manager._config_change_lock):
            self.commands_outside_lock.append(command)
        if self.socket_error_on and command.startswith(self.socket_error_on):
            raise ConnectionResetError("reset by peer")
        return self.haproxy(command)

    async def run_certbot(self, cmd: list[str], timeout_sec: int) -> CertbotResult:
        for domain in self.renewed_by_certbot:
            (self.certs_dir / domain / "fullchain.pem").write_text(RENEWED_CERT)
        return CertbotResult(returncode=0, stdout="", stderr="")

    def reclaim_port_80(self, resume_haproxy: bool) -> None:
        self.resumed.append(resume_haproxy)
        if resume_haproxy and self.restart_reads_files:
            self.haproxy.read_files()

    def reload(self, auto_start: bool = True) -> tuple[bool, str]:
        self.reloads += 1
        self.reload_args.append(auto_start)
        if not config_lock_is_held(self.manager._config_change_lock):
            self.reloads_outside_lock += 1
        self.haproxy.read_files()
        return RELOADED


class RenewCertificatesTests(CertificateFilesFixture, unittest.IsolatedAsyncioTestCase):
    async def test_renewal_that_changed_nothing_touches_nothing(self):
        result = await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed), (0, []))
        self.assertEqual(result, (True, "Renewal completed. Updated: 1, Failed: 0", ["a.example"]))

    async def test_quiet_run_sends_only_the_checks(self):
        await self.manager.renew_certificates()
        self.assertEqual(self.haproxy.commands, ["show ssl cert", f"show ssl cert {self.combined}"])

    async def test_renewed_certificate_goes_in_without_reload(self):
        self.renewed_by_certbot = ["a.example"]
        result = await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))
        self.assertEqual(self.haproxy.served[str(self.combined)], fingerprint(RENEWED_CERT))
        self.assertEqual(result, (True, "Renewal completed. Updated: 1, Failed: 0", ["a.example"]))

    async def test_failed_refresh_reloads_once(self):
        other = self.add_certificate("b.example")
        self.renewed_by_certbot = ["a.example", "b.example"]
        self.haproxy.refuse_set = True
        await self.manager.renew_certificates()
        self.assertEqual(self.reloads, 1)
        self.assertEqual(self.reload_args, [False])
        self.assertEqual(self.refreshed, [self.combined, other])

    async def test_socket_commands_and_reload_run_inside_settled_config(self):
        self.add_certificate("b.example")
        self.renewed_by_certbot = ["a.example"]
        self.haproxy.refuse_set = True
        await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.reloads_outside_lock, self.commands_outside_lock), (1, 0, []))

    async def test_haproxy_restarted_after_certbot_already_has_the_new_certificate(self):
        self.stopped_for_certbot = True
        self.renewed_by_certbot = ["a.example"]
        result = await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed, self.resumed), (0, [], [True]))
        self.assertEqual(self.haproxy.commands, ["show ssl cert", f"show ssl cert {self.combined}"])
        self.assertEqual(result, (True, "Renewal completed. Updated: 1, Failed: 0", ["a.example"]))

    async def test_certificate_served_older_than_the_file_is_refreshed(self):
        # Прошлый прогон: HAProxy отказал, а reload не прошёл, или агент упал между записью и загрузкой
        self.haproxy.served[str(self.combined)] = fingerprint(RENEWED_CERT)
        result = await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))
        self.assertEqual(self.haproxy.served[str(self.combined)], fingerprint(CERT))
        self.assertEqual(result, (True, "Renewal completed. Updated: 1, Failed: 0", ["a.example"]))

    async def test_restarted_haproxy_that_read_the_old_file_is_refreshed(self):
        # Ручной старт HAProxy между выходом certbot и записью combined.pem
        self.stopped_for_certbot = True
        self.restart_reads_files = False
        self.renewed_by_certbot = ["a.example"]
        await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))

    async def test_detail_without_a_fingerprint_line_changes_nothing(self):
        self.haproxy.served[str(self.combined)] = fingerprint(RENEWED_CERT)
        self.haproxy.detail_has_fingerprint = False
        await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed), (0, []))

    async def test_file_whose_certificate_cannot_be_parsed_is_not_stale(self):
        broken = self.add_certificate("b.example", fullchain=UNPARSEABLE_CERT)
        await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed), (0, []))
        self.assertNotIn(f"show ssl cert {broken}", self.haproxy.commands)

    async def test_socket_failure_during_the_check_changes_nothing(self):
        self.haproxy.served[str(self.combined)] = fingerprint(RENEWED_CERT)
        self.socket_error_on = f"show ssl cert {self.combined}"
        with self.assertLogs("app.services.haproxy_manager", "WARNING"):
            await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed), (0, []))

    async def test_stopped_haproxy_gets_no_commands(self):
        self.running = False
        self.renewed_by_certbot = ["a.example"]
        await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.haproxy.commands), (0, []))

    async def test_second_name_of_the_same_directory_is_refreshed(self):
        # Под первым по сортировке именем байты изменились, под вторым — уже нет
        second = self.certs_dir / "b.example"
        link_directory(self.certs_dir / "a.example", second)
        self.haproxy.served = {str(second / "combined.pem"): fingerprint(CERT)}
        self.config = "frontend f\n    bind *:443 ssl crt /etc/letsencrypt/live/b.example/combined.pem\n"
        self.renewed_by_certbot = ["a.example"]
        await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.refreshed), (0, [second / "combined.pem"]))

    async def test_refused_stale_certificate_reloads_once(self):
        self.haproxy.served[str(self.combined)] = fingerprint(RENEWED_CERT)
        self.haproxy.refuse_set = True
        await self.manager.renew_certificates()
        self.assertEqual((self.reloads, self.reload_args, self.refreshed), (1, [False], [self.combined]))

    async def test_files_rewritten_before_a_failure_still_reach_haproxy(self):
        self.add_certificate("b.example")
        self.renewed_by_certbot = ["a.example"]
        rebuild = self.manager._create_combined_cert

        def rebuild_until_b(domain: str):
            if domain == "b.example":
                raise RuntimeError("disk gone")
            return rebuild(domain)

        self.manager._create_combined_cert = rebuild_until_b
        result = await self.manager.renew_certificates()
        self.assertEqual(result, (False, "disk gone", []))
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))


class RenewCertificateTests(CertificateFilesFixture, unittest.IsolatedAsyncioTestCase):
    async def test_renewed_certificate_goes_in_without_reload(self):
        self.renewed_by_certbot = ["a.example"]
        success, message, _ = await self.manager.renew_certificate("a.example")
        self.assertEqual((success, message), (True, "Certificate for a.example renewed successfully"))
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))

    async def test_refused_certificate_reloads_once(self):
        self.renewed_by_certbot = ["a.example"]
        self.haproxy.refuse_set = True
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

    async def test_certificate_served_older_than_the_file_is_refreshed(self):
        self.haproxy.served[str(self.combined)] = fingerprint(RENEWED_CERT)
        await self.manager.renew_certificate("a.example")
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))


class GenerateCertificateTests(CertificateFilesFixture, unittest.IsolatedAsyncioTestCase):
    async def test_certificate_renewed_in_place_goes_in_without_reload(self):
        # certbot certonly продлевает существующий сертификат на месте, если срок подошёл
        self.renewed_by_certbot = ["a.example"]
        result = await self.manager.generate_certificate("a.example", method="webroot")
        self.assertEqual(result, (True, "Certificate for a.example generated successfully", None))
        self.assertEqual((self.reloads, self.refreshed), (0, [self.combined]))

    async def test_refused_certificate_reloads_once(self):
        self.renewed_by_certbot = ["a.example"]
        self.haproxy.refuse_set = True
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
        self.haproxy.refuse_set = True
        self.manager.upload_certificate("a.example", RENEWED_CERT, KEY)
        self.assertEqual((self.reloads, self.reload_args, self.reloads_outside_lock), (1, [False], 0))


if __name__ == "__main__":
    unittest.main()
