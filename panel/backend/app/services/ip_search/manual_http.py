"""HTTP-слой ручных операций «Поиска IP»: получение адреса, список адресов, multiqueue.

Ручная операция выполняется внутри одного запроса панели, а nginx рвёт его на
60-й секунде. Молчащий прокси аккаунта съедал три попытки соединения по 30 секунд,
и вместо причины отказа страница получала 504. Поэтому соединение ждём недолго
и не повторяем; повторы остаются только для ответов облака с кодом ошибки.
"""

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

CONNECT_TIMEOUT_SECONDS = 15
STATUS_RETRIES = 2
RETRY_BACKOFF_FACTOR = 1

TimeoutSpec = float | tuple[float | None, float | None] | None


def cap_connect_timeout(timeout: TimeoutSpec) -> tuple[float, float | None]:
    connect, read = timeout if isinstance(timeout, tuple) else (timeout, timeout)
    if connect is None or connect > CONNECT_TIMEOUT_SECONDS:
        connect = CONNECT_TIMEOUT_SECONDS
    return connect, read


class _FailFastAdapter(HTTPAdapter):
    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        return super().send(
            request, stream=stream, timeout=cap_connect_timeout(timeout),
            verify=verify, cert=cert, proxies=proxies,
        )


def mount_fail_fast(session: requests.Session, retry_statuses: list[int]) -> None:
    retry = Retry(
        total=STATUS_RETRIES, connect=0,
        backoff_factor=RETRY_BACKOFF_FACTOR, status_forcelist=retry_statuses,
    )
    adapter = _FailFastAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)


def connect_timeout_reason(session: requests.Session, cloud: str) -> str:
    if session.proxies:
        return (
            f"прокси аккаунта не дал соединения с {cloud} за {CONNECT_TIMEOUT_SECONDS} с — "
            "проверьте прокси в настройках аккаунта"
        )
    return f"{cloud} не принял соединение за {CONNECT_TIMEOUT_SECONDS} с"
