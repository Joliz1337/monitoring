"""Запрет назначений: пойманный на торренте клиент не попадает на серверы с запретом торрентов.

Общая основа не знает, чем нода пересылает трафик. Состояние (адреса запрещённых серверов и
пойманные клиенты) одно, а применяют его исполнители — по одному на способ пересылки.
"""

import asyncio
import logging
import threading
from collections.abc import Callable, Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Optional, Protocol

from app.services.dest_ban_state import DestBanState, get_dest_ban_state

logger = logging.getLogger(__name__)

TICK_SECONDS = 30

# Список адресов → (годные к бану, непонятные, число отброшенных непубличных)
PrepareIps = Callable[[list[str]], tuple[set[str], list[str], int]]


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


@dataclass(frozen=True)
class DestBanReport:
    added: int
    skipped_allowlisted: int
    invalid: tuple[str, ...]
    total_clients: int
    destinations: int
    closed_connections: int
    enforcers: tuple[EnforcerStatus, ...]


class DestBan:
    def __init__(
        self,
        state: DestBanState,
        enforcers: Sequence[DestBanEnforcer],
        prepare_ips: PrepareIps,
        allowlisted: Callable[[Collection[str]], Optional[set[str]]],
    ):
        self._state = state
        self._enforcers = enforcers
        self._prepare_ips = prepare_ips
        self._allowlisted = allowlisted
        # Запрос панели и круг меняют одно состояние и шлют команды одним исполнителям
        self._lock = threading.Lock()
        self._task: Optional[asyncio.Task] = None

    def ban(self, ips: list[str], destinations: list[str], timeout: int) -> DestBanReport:
        """Заменить список адресов запрещённых серверов и добавить пойманных клиентов на `timeout` секунд."""
        valid, invalid, non_public = self._prepare_ips(ips)
        # Адрес из белого списка — нода, панель или вышестоящий релей: пойманный вместо клиента,
        # он увёл бы на разрешённые серверы всех, кто через него ходит
        allowlisted = self._allowlisted(valid) if valid else set()
        if allowlisted is None:
            # Без белого списка релей не отличить от клиента. Список адресов при этом всё равно обновляется
            logger.error("Destination ban: the allowlist is unreadable, %d caught address(es) are not listed "
                         "this time", len(valid))
            allowlisted, clients = set(), set()
        else:
            clients = valid - allowlisted
        with self._lock:
            change = self._state.update(destinations, clients, timeout)
            active = self._state.active_clients()
            closed = 0
            for enforcer in self._enforcers:
                # Список раньше перестройки: reload читает его из файла, и клиент, записанный после
                # reload, остался бы вне списка
                if change.added:
                    enforcer.clients_changed(active)
                rebuilt = change.destinations_changed and enforcer.destinations_changed()
                # После перестройки на запрещённом сервере может сидеть любой действующий клиент
                stale = active if rebuilt else change.added
                if stale:
                    closed += enforcer.close_connections(stale)
            report = self._report(len(clients), len(allowlisted), tuple(invalid), closed)
        if clients or change.destinations_changed:
            logger.info(
                "Destination ban: %d client(s) listed (%d new, %d allowlisted, %d invalid, %d non-public skipped), "
                "%d destination(s), %d connection(s) closed",
                len(clients), len(change.added), len(allowlisted), len(invalid), non_public,
                report.destinations, closed,
            )
        return report

    def release(self, ips: Collection[str]) -> int:
        """Досрочно вернуть клиентов на запрещённые серверы; ответ — сколько их было в списке."""
        with self._lock:
            released = self._state.remove(ips)
            if released:
                active = self._state.active_clients()
                for enforcer in self._enforcers:
                    enforcer.clients_changed(active)
        if released:
            logger.info("Destination ban: %d client(s) released on request", len(released))
        return len(released)

    def report(self) -> DestBanReport:
        with self._lock:
            return self._report(0, 0, (), 0)

    def sync(self) -> None:
        """Привести исполнителей к сохранённому состоянию: пока агент не работал, файл списка
        и HAProxy могли с ним разойтись."""
        with self._lock:
            self._state.expire()
            active = self._state.active_clients()
            for enforcer in self._enforcers:
                enforcer.clients_changed(active)
                enforcer.destinations_changed()

    def tick(self) -> None:
        with self._lock:
            expired = self._state.expire()
            active = self._state.active_clients()
            for enforcer in self._enforcers:
                if expired:
                    enforcer.clients_changed(active)
                # Вставку мог снять сбой, переписать раскатка профиля, а HAProxy — обновить оператор:
                # сама она не вернётся, пока список адресов не сменится
                if enforcer.destinations_changed() and active:
                    enforcer.close_connections(active)
                enforcer.retry(active)
        if expired:
            logger.info("Destination ban: %d client(s) released, %d left", len(expired), len(active))

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _loop(self) -> None:
        try:
            await asyncio.to_thread(self.sync)
        except Exception:
            logger.exception("Destination ban start sync failed, the round will bring the lists in line")
        while True:
            await asyncio.sleep(TICK_SECONDS)
            try:
                await asyncio.to_thread(self.tick)
            except Exception:
                # Круг не должен умереть: без него пойманные клиенты оставались бы в списке без срока
                logger.exception("Destination ban round failed, will retry")

    def _report(self, added: int, skipped_allowlisted: int, invalid: tuple[str, ...], closed: int) -> DestBanReport:
        return DestBanReport(
            added=added,
            skipped_allowlisted=skipped_allowlisted,
            invalid=invalid,
            total_clients=len(self._state.active_clients()),
            destinations=len(self._state.destinations),
            closed_connections=closed,
            enforcers=tuple(enforcer.status() for enforcer in self._enforcers),
        )


_dest_ban: Optional[DestBan] = None


def get_dest_ban() -> DestBan:
    global _dest_ban
    if _dest_ban is None:
        # Импорт здесь: исполнитель сам импортирует этот модуль ради общих типов
        from app.services.haproxy_dest_ban import HAProxyDestBan
        from app.services.haproxy_manager import get_haproxy_manager
        from app.services.haproxy_removed_rows import get_removed_rows
        from app.services.host_executor import get_host_executor
        from app.services.ipset_manager import get_ipset_manager

        ipset = get_ipset_manager()
        haproxy = HAProxyDestBan(get_haproxy_manager(), get_host_executor(), get_removed_rows().request_sweep)
        _dest_ban = DestBan(
            get_dest_ban_state(),
            [haproxy],
            prepare_ips=ipset.prepare_block_ips,
            allowlisted=ipset.allowlisted,
        )
    return _dest_ban
