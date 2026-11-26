"""Запрет назначений: пойманный на торренте клиент не попадает на серверы с запретом торрентов.

Общая основа не знает, чем нода пересылает трафик. Состояние (адреса запрещённых серверов и
пойманные клиенты) одно, а применяют его исполнители — по одному на способ пересылки.
"""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass(frozen=True)
class EnforcerStatus:
    name: str
    active: bool
    # Почему запрет этим способом пересылки не действует; у действующего — None
    reason: Optional[str]
    rules: int


class DestBanEnforcer(Protocol):
    name: str

    def destinations_changed(self) -> bool:
        """Перестроить пересылку под новый список адресов. True — пересылка изменилась, и открытые
        соединения действующих клиентов могут идти на серверы, ставшие запрещёнными."""

    def clients_changed(self, active: frozenset[str]) -> None:
        """Привести список клиентов к `active`."""

    def close_connections(self, clients: Collection[str]) -> int:
        """Закрыть открытые соединения клиентов; ответ — сколько закрыто."""

    def retry(self, active: frozenset[str]) -> None:
        """Повторить то, что в прошлый раз не дошло."""

    def status(self) -> EnforcerStatus: ...
