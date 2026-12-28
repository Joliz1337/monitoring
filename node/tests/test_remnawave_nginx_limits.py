"""Tests for host-specific nginx limit substitution.

Runnable with plain stdlib:  python -m unittest discover -s node/tests

Профиль в панели один на весь флот, поэтому числа, зависящие от размера хоста,
подставляет нода. Проверяем главное: подставляется только помеченное маркером,
подстановка идемпотентна, а ручные правки оператора не затираются.
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.remnawave_nginx_manager import (  # noqa: E402
    AUTO_MARKER,
    FULL_CONFIG_MOUNT,
    compose_mount_target,
    compute_host_limits,
    patch_compose_mount,
    patch_host_limits,
    reduced_upload_buffer,
)

FRAGMENT_COMPOSE = """services:
  remnawave-nginx:
    image: nginx:1.28
    volumes:
      - ./nginx.conf:/etc/nginx/conf.d/default.conf:ro
      - /dev/shm:/dev/shm:rw
"""

FULL_COMPOSE = FRAGMENT_COMPOSE.replace(
    "/etc/nginx/conf.d/default.conf", FULL_CONFIG_MOUNT
)

TEMPLATE = f"""worker_processes auto;
worker_rlimit_nofile 65536;  {AUTO_MARKER}

events {{
    worker_connections 8192;  {AUTO_MARKER}
    multi_accept on;
}}

http {{
    ssl_session_cache shared:SSL:20m;  {AUTO_MARKER}
    client_body_buffer_size 512k;  {AUTO_MARKER}
    keepalive_timeout 75s;
    keepalive_requests 1000000;

    upstream xhttp_vl {{
        server 127.0.0.1:2081;
        keepalive 64;  {AUTO_MARKER}
        keepalive_requests 100000;
    }}
}}
"""

LIMITS = {
    "worker_rlimit_nofile": 262144,
    "worker_connections": 65536,
    "ssl_session_cache": 40,
    "keepalive": 512,
    "client_body_buffer_size": 2048,
}


class PatchTests(unittest.TestCase):
    def test_substitutes_marked_lines(self):
        result = patch_host_limits(TEMPLATE, LIMITS)
        self.assertIn(f"worker_rlimit_nofile 262144;  {AUTO_MARKER}", result)
        self.assertIn(f"worker_connections 65536;  {AUTO_MARKER}", result)
        self.assertIn(f"ssl_session_cache shared:SSL:40m;  {AUTO_MARKER}", result)
        self.assertIn(f"keepalive 512;  {AUTO_MARKER}", result)
        self.assertIn(f"client_body_buffer_size 2048k;  {AUTO_MARKER}", result)

    def test_keepalive_requests_not_touched(self):
        # keepalive_requests оканчивается на «_…» — под маркерную подстановку
        # keepalive не подпадает ни в http-, ни в upstream-контексте
        result = patch_host_limits(TEMPLATE, LIMITS)
        self.assertIn("keepalive_requests 1000000;", result)
        self.assertIn("keepalive_requests 100000;", result)

    def test_keepalive_timeout_not_touched(self):
        result = patch_host_limits(TEMPLATE, LIMITS)
        self.assertIn("keepalive_timeout 75s;", result)

    def test_idempotent(self):
        once = patch_host_limits(TEMPLATE, LIMITS)
        self.assertEqual(once, patch_host_limits(once, LIMITS))

    def test_untouched_without_marker(self):
        manual = TEMPLATE.replace(f"  {AUTO_MARKER}", "")
        self.assertEqual(patch_host_limits(manual, LIMITS), manual)

    def test_other_directives_intact(self):
        result = patch_host_limits(TEMPLATE, LIMITS)
        self.assertIn("worker_processes auto;", result)
        self.assertIn("keepalive_timeout 75s;", result)
        self.assertIn("multi_accept on;", result)


class ComposeMountTests(unittest.TestCase):
    def test_detects_fragment_mount(self):
        self.assertEqual(
            compose_mount_target(FRAGMENT_COMPOSE), "/etc/nginx/conf.d/default.conf"
        )
        self.assertEqual(compose_mount_target(FULL_COMPOSE), FULL_CONFIG_MOUNT)

    def test_patches_fragment_to_full(self):
        patched = patch_compose_mount(FRAGMENT_COMPOSE)
        self.assertIsNotNone(patched)
        self.assertIn(f"./nginx.conf:{FULL_CONFIG_MOUNT}:ro", patched)
        # Остальные тома и поля compose не задеты
        self.assertIn("- /dev/shm:/dev/shm:rw", patched)
        self.assertIn("image: nginx:1.28", patched)

    def test_full_mount_needs_no_patch(self):
        self.assertIsNone(patch_compose_mount(FULL_COMPOSE))

    def test_compose_without_mount(self):
        self.assertIsNone(patch_compose_mount("services:\n  remnawave-nginx:\n"))


class ComputeTests(unittest.TestCase):
    def test_worker_connections_follow_nofile(self):
        limits = compute_host_limits(compose_nofile=65536)
        # На хосте, где рендерер не оставил фактов, берём потолок из compose
        if limits["worker_rlimit_nofile"] == 65536:
            self.assertEqual(limits["worker_connections"], 16384)

    def test_values_are_sane(self):
        limits = compute_host_limits()
        self.assertGreaterEqual(limits["worker_rlimit_nofile"], 1024)
        self.assertGreaterEqual(limits["worker_connections"], 1024)
        self.assertLessEqual(limits["worker_connections"], 65536)
        self.assertGreaterEqual(limits["ssl_session_cache"], 10)
        self.assertLessEqual(limits["ssl_session_cache"], 100)
        self.assertGreaterEqual(limits["keepalive"], 64)
        self.assertLessEqual(limits["keepalive"], 512)

    def test_keepalive_follows_worker_connections(self):
        limits = compute_host_limits(compose_nofile=65536)
        # keepalive = clamp(worker_connections // 64, 64, 512)
        if limits["worker_connections"] == 16384:
            self.assertEqual(limits["keepalive"], 256)

    def test_upload_buffer_grows_with_ram_only(self):
        # Нода на 3 ГБ с буфером 2 МБ теряла 160 МБ за одну быструю отдачу
        expected = {None: 512, 1950: 512, 2968: 768, 3910: 1024, 7900: 2048, 126615: 2048}
        for mem_mb, buffer_kb in expected.items():
            with self.subTest(mem_mb=mem_mb), mock.patch(
                "app.services.remnawave_nginx_manager._read_mem_mb", return_value=mem_mb
            ):
                self.assertEqual(compute_host_limits()["client_body_buffer_size"], buffer_kb)


class ReducedUploadBufferTests(unittest.TestCase):
    """Панель показывает причину, только когда буфер урезала сама нода из-за памяти."""

    def reduced(self, mem_mb, line):
        with mock.patch("app.services.remnawave_nginx_manager._read_mem_mb", return_value=mem_mb):
            return reduced_upload_buffer(f"http {{\n    {line}\n}}\n")

    def test_small_node_explains_itself(self):
        self.assertEqual(
            self.reduced(2968, f"client_body_buffer_size 768k;  {AUTO_MARKER}"),
            {"buffer_kb": 768, "ram_gb": 3, "full_ram_gb": 8},
        )

    def test_silent_when_there_is_nothing_to_explain(self):
        cases = {
            "полный буфер": (126615, f"client_body_buffer_size 2048k;  {AUTO_MARKER}"),
            "число задал оператор": (2968, "client_body_buffer_size 512k;"),
            "памяти хватает, профиль ещё не применён новым агентом":
                (126615, f"client_body_buffer_size 512k;  {AUTO_MARKER}"),
            "строки нет": (2968, "client_max_body_size 0;"),
        }
        for name, (mem_mb, line) in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.reduced(mem_mb, line))


if __name__ == "__main__":
    unittest.main()
