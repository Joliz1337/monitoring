"""Серверы, убранные из конфига HAProxy правкой через сокет: дослуживают и убираются.

Правка без reload переводит удалённый сервер в обслуживание (`set server … state maint`):
новых клиентов он не получает, а открытые соединения доживают. Этот круг удаляет такие
строки командой `del server`, когда соединений на них не осталось, а через DRAIN_LIMIT_SEC
закрывает оставшиеся (`shutdown sessions server`) — тот же час, что после reload давал
старому процессу `hard-stop-after`.

Состояния на диске нет: кандидат — строка в обслуживании, которой нет в конфиге, с которым
работает HAProxy, и которая не запасная строка автоотключения и не сервер шаблона. Перезапуск
агента теряет только отсчёт часа. Пока убирать нечего, сокет не читается.
"""

import asyncio
import logging
import time
from contextlib import suppress
from typing import Callable, Optional

from app.services.haproxy_config_lines import RowKey
from app.services.haproxy_manager import get_haproxy_manager
from app.services.haproxy_server_rows import DELETED_REPLY, draining_rows

logger = logging.getLogger(__name__)

SWEEP_SECONDS = 30
DRAIN_LIMIT_SEC = 3600


class RemovedRows:
    def __init__(
        self,
        run_command: Callable[[str], str],
        read_proxies: Callable[[], list[dict]],
        read_config: Callable[[], Optional[str]],
        clock: Callable[[], float] = time.monotonic,
    ):
        self._run_command = run_command
        self._read_proxies = read_proxies
        # Конфиг, с которым работает HAProxy; None — неизвестно, и по файлу на диске кандидатов не ищут
        self._read_config = read_config
        self._clock = clock
        # После рестарта агента в HAProxy могут доживать строки, убранные прежним процессом
        self._requested = True
        # Ожидающие строки и когда круг впервые увидел каждую: от этого момента идёт час
        self._first_seen: dict[RowKey, float] = {}
        # Отказ после закрытия соединений — в журнал раз на строку, а не каждый круг
        self._refusals_logged: set[RowKey] = set()
        self._failing = False
        self._task: Optional[asyncio.Task] = None

    def request_sweep(self) -> None:
        self._requested = True

    def tick(self) -> list[RowKey]:
        """Строки, удалённые за проход. Прохода нет, пока его не запросили и ничего не ждёт удаления."""
        if not (self._requested or self._first_seen):
            return []
        deleted: list[RowKey] = []
        try:
            self._sweep(deleted)
        except OSError as e:
            # Сокет молчит (reload, HAProxy остановлен) или конфиг не читается: строки ждут следующего круга
            if not self._failing:
                logger.warning("Removed HAProxy rows sweep stopped, will retry: %s", e)
            self._failing = True
            return deleted
        self._failing = False
        return deleted

    def _sweep(self, deleted: list[RowKey]) -> None:
        config = self._read_config()
        if config is None:
            return
        # Снимается до чтения среза: запрос, пришедший позже, достаётся следующему проходу
        requested, self._requested = self._requested, False
        try:
            proxies = self._read_proxies()
        except OSError:
            if requested:
                self._requested = True
            raise
        candidates = draining_rows(proxies, config)
        now = self._clock()
        # Строка, вернувшаяся в конфиг, забывается: если её снова уберут, час начнётся заново
        self._first_seen = {row: self._first_seen.get(row, now) for row in sorted(candidates)}
        self._refusals_logged &= candidates
        for row in list(self._first_seen):
            if self._remove(row, now):
                logger.info("HAProxy row %s/%s removed from the config is deleted", row[0], row[1])
                deleted.append(row)
                del self._first_seen[row]
                self._refusals_logged.discard(row)

    def _remove(self, row: RowKey, now: float) -> bool:
        if self._delete(row) is None:
            return True
        if now - self._first_seen[row] < DRAIN_LIMIT_SEC:
            return False
        self._run_command(f"shutdown sessions server {row[0]}/{row[1]}")
        refusal = self._delete(row)
        if refusal is None:
            return True
        if row not in self._refusals_logged:
            self._refusals_logged.add(row)
            logger.warning("HAProxy row %s/%s outlived the drain limit: its sessions were shut down, "
                           "but del server answered %r; retrying every %s s", row[0], row[1], refusal, SWEEP_SECONDS)
        return False

    def _delete(self, row: RowKey) -> Optional[str]:
        """None — строка удалена; иначе ответ HAProxy, почему нет."""
        reply = self._run_command(f"del server {row[0]}/{row[1]}")
        return None if DELETED_REPLY in reply else reply.strip()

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
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            try:
                await asyncio.to_thread(self.tick)
            except Exception:
                # Круг не должен умереть: без него удалённые серверы держались бы в HAProxy до reload
                logger.exception("Removed HAProxy rows sweep failed, will retry")


_removed_rows: Optional[RemovedRows] = None


def get_removed_rows() -> RemovedRows:
    global _removed_rows
    if _removed_rows is None:
        manager = get_haproxy_manager()
        _removed_rows = RemovedRows(manager.runtime_command, manager.read_live_proxies, manager.loaded_config)
    return _removed_rows
