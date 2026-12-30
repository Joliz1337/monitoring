"""Раскатка нескольких wildcard-сертификатов на один сервер.

У каждого сертификата свои пути и своя reload-команда. Вместе они раскатываются так,
чтобы служба перечитывала файлы один раз, а сломанный сертификат не задерживал остальные.
"""

import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.models import ServerWildcardCertificate, WildcardCertificate  # noqa: E402
from app.services.wildcard_ssl import WildcardSSLManager, target_files  # noqa: E402

NGINX = "systemctl reload nginx"
HAPROXY = "systemctl reload haproxy"
SERVER = SimpleNamespace(id=1, name="node-1")


def item(cert_id: int, reload_cmd: str = NGINX, **link) -> tuple:
    base_domain = f"{'abc'[cert_id - 1]}.example"
    return (
        ServerWildcardCertificate(server_id=1, certificate_id=cert_id, reload_cmd=reload_cmd, **link),
        WildcardCertificate(
            id=cert_id, domain=f"*.{base_domain}", base_domain=base_domain, fullchain_pem=f"CHAIN {base_domain}",
        ),
    )


class DeployToNodeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = WildcardSSLManager()
        self.pushed: list[tuple[int, str]] = []
        self.remembered: list[int] = []
        self.failing_cert_id: int | None = None

        async def push(server, link, cert, reload_command):
            self.pushed.append((cert.id, reload_command))
            if cert.id == self.failing_cert_id:
                return False, "Reload command failed", None
            return True, "Certificate deployed successfully", None

        async def remember(server_id, cert_id, fingerprint):
            self.remembered.append(cert_id)

        self.manager._push_certificate = push
        self.manager._remember_deployed = remember

    async def test_reload_runs_once_after_last_certificate(self):
        result = await self.manager.deploy_to_node(SERVER, [item(1), item(2)])
        self.assertTrue(result["success"])
        self.assertEqual(self.pushed, [(1, ""), (2, NGINX)])
        self.assertEqual(result["message"], "Deployed *.a.example, *.b.example")

    async def test_every_distinct_command_runs(self):
        await self.manager.deploy_to_node(SERVER, [item(1), item(2, HAPROXY), item(3)])
        self.assertEqual(self.pushed, [(1, ""), (2, HAPROXY), (3, NGINX)])

    async def test_broken_certificate_does_not_hold_the_others(self):
        self.failing_cert_id = 1
        result = await self.manager.deploy_to_node(SERVER, [item(1), item(2)])
        self.assertFalse(result["success"])
        self.assertEqual(result["failed_certificate_ids"], [1])
        self.assertEqual(result["message"], "*.a.example: Reload command failed")
        self.assertEqual(self.pushed, [(1, ""), (1, NGINX), (2, NGINX)])
        self.assertEqual(self.remembered, [2])

    async def test_failure_without_a_reason_is_still_a_failure(self):
        # httpx.ConnectTimeout приходит с пустым текстом
        async def push(server, link, cert, reload_command):
            return False, "", None

        self.manager._push_certificate = push
        result = await self.manager.deploy_to_node(SERVER, [item(1)])
        self.assertFalse(result["success"])
        self.assertEqual(self.remembered, [])


class TargetFilesTests(unittest.TestCase):
    def test_own_folder_per_domain(self):
        self.assertFalse(target_files(*item(1)) & target_files(*item(2)))

    def test_custom_path_may_point_into_the_folder_of_another_certificate(self):
        custom = item(
            2, custom_path_enabled=True,
            custom_fullchain_path=" /etc/letsencrypt/live//a.example/fullchain.pem",
            custom_privkey_path="/etc/ssl/b.key",
        )
        self.assertEqual(
            target_files(*item(1)) & target_files(*custom), {"/etc/letsencrypt/live/a.example/fullchain.pem"},
        )

    def test_custom_mode_without_both_paths_uses_folders(self):
        half = item(1, custom_path_enabled=True, custom_fullchain_path="/etc/pve/local/pveproxy-ssl.pem")
        self.assertEqual(target_files(*half), target_files(*item(1)))


if __name__ == "__main__":
    unittest.main()
