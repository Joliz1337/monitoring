"""Ручные операции «Поиска IP» через прокси аккаунта, который не отвечает.

Голый unittest, без БД и внешней сети. Прокси изображает настоящий сокет на
127.0.0.1: соединение принимает и молчит — так ведёт себя и мёртвый SOCKS-прокси,
и прокси, который не может дозвониться до облака.

Запуск из panel/backend:  python -m unittest discover -s tests -p "test_*.py"
"""

import os
import socket
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import requests  # noqa: E402

from app.services.ip_search import (  # noqa: E402
    cloudru_adv,
    cloudru_evo,
    manual_http,
    selectel,
    vk,
    yandex,
)

TEST_CONNECT_TIMEOUT_SECONDS = 0.3
CALLER_TIMEOUT_SECONDS = 30
ACCEPT_POLL_SECONDS = 0.05
CLOUD_URL = "https://cloud.invalid/v3/auth/tokens"


class SilentProxy:
    """Принимает соединения и ничего не отвечает; считает, сколько раз к нему пришли."""

    def __init__(self) -> None:
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen()
        # Ждём с таймаутом, а не бесконечно: close() не будит accept() в другом
        # потоке, и выйти до закрытия сокета поток может только сам
        self._listener.settimeout(ACCEPT_POLL_SECONDS)
        self._clients: list[socket.socket] = []
        self._closing = threading.Event()
        self._acceptor = threading.Thread(target=self._accept_until_closed, daemon=True)
        self._acceptor.start()

    @property
    def address(self) -> str:
        host, port = self._listener.getsockname()
        return f"{host}:{port}"

    @property
    def connections(self) -> int:
        return len(self._clients)

    def _accept_until_closed(self) -> None:
        while not self._closing.is_set():
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            self._clients.append(client)

    def close(self) -> None:
        self._closing.set()
        self._acceptor.join()
        self._listener.close()
        for client in self._clients:
            client.close()


class SilentProxyLifetimeTest(unittest.TestCase):
    def test_close_leaves_no_thread_behind(self) -> None:
        """Поток, переживший close(), забирал соединения у сервера следующего теста.

        Номер закрытого дескриптора сразу достаётся новому слушающему сокету, и
        застрявший accept() продолжал ждать уже на нём.
        """
        threads_before = set(threading.enumerate())
        SilentProxy().close()
        self.assertEqual(set(threading.enumerate()) - threads_before, set())


class SilentProxyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.proxy = SilentProxy()
        self.addCleanup(self.proxy.close)
        short_wait = mock.patch.object(
            manual_http, "CONNECT_TIMEOUT_SECONDS", TEST_CONNECT_TIMEOUT_SECONDS
        )
        short_wait.start()
        self.addCleanup(short_wait.stop)

    def provider_sessions(self) -> dict[str, requests.Session]:
        proxy = self.proxy.address
        return {
            "vk": vk._manual_create_session(proxy),
            "yandex": yandex._yc_create_session(proxy),
            "selectel": selectel._selectel_create_session(proxy),
            "cloudru_evo": cloudru_evo._cloud_evo_create_session(proxy),
            "cloudru_adv": cloudru_adv._CloudAdvClient("key", "secret", "project", proxy_str=proxy).session,
        }

    def test_one_connection_then_error_whatever_timeout_the_caller_asked(self) -> None:
        for provider, session in self.provider_sessions().items():
            with self.subTest(provider=provider):
                seen_before = self.proxy.connections
                with self.assertRaises(requests.exceptions.ConnectTimeout):
                    session.post(CLOUD_URL, json={}, timeout=CALLER_TIMEOUT_SECONDS)
                self.assertEqual(self.proxy.connections - seen_before, 1)

    def test_first_step_of_every_provider_blames_the_proxy(self) -> None:
        sessions = self.provider_sessions()
        adv = cloudru_adv._CloudAdvClient("key", "secret", "project", proxy_str=self.proxy.address)
        reasons = {
            "vk": vk._manual_authenticate(sessions["vk"], "user@example.com", "password", "project")[1],
            "yandex": yandex._yc_get_iam_token(sessions["yandex"], "oauth-token")[1],
            "selectel": selectel._selectel_auth(sessions["selectel"], "user", "password", "domain")[1],
            "cloudru_evo": cloudru_evo._cloud_evo_auth(sessions["cloudru_evo"], "key", "secret")[1],
            "cloudru_adv": adv.create_eip("probe")[1],
        }
        for provider, reason in reasons.items():
            with self.subTest(provider=provider):
                self.assertIn("прокси аккаунта не дал соединения", reason)


class ConnectTimeoutReasonTest(unittest.TestCase):
    def test_without_proxy_the_cloud_is_named(self) -> None:
        reason = manual_http.connect_timeout_reason(requests.Session(), "VK Cloud")
        self.assertIn("VK Cloud", reason)
        self.assertNotIn("прокси", reason)


class ConnectCapTest(unittest.TestCase):
    def test_connect_wait_is_capped_and_read_wait_is_kept(self) -> None:
        cap = manual_http.CONNECT_TIMEOUT_SECONDS
        self.assertEqual(manual_http.cap_connect_timeout(30), (cap, 30))
        self.assertEqual(manual_http.cap_connect_timeout(5), (5, 5))
        self.assertEqual(manual_http.cap_connect_timeout((60, 20)), (cap, 20))
        self.assertEqual(manual_http.cap_connect_timeout(None), (cap, None))


if __name__ == "__main__":
    unittest.main()
