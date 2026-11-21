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
from contextlib import nullcontext, suppress
from enum import Enum
from typing import Callable, ContextManager, Optional

from app.services.haproxy_config_lines import RowKey
from app.services.haproxy_manager import get_haproxy_manager
from app.services.haproxy_server_rows import DELETED_REPLY, HAS_CONNECTIONS_REPLY, draining_rows

logger = logging.getLogger(__name__)

SWEEP_SECONDS = 30
DRAIN_LIMIT_SEC = 3600


class Removal(str, Enum):
    DELETED = "deleted"
    # HAProxy отказал: строка ждёт следующего прохода
    WAITING = "waiting"
    # Конфиг прохода больше не загружен: идёт применение, команды не шлются
    STOPPED = "stopped"


class RemovedRows:
    def __init__(
        self,
        run_command: Callable[[str], str],
        read_proxies: Callable[[], list[dict]],
        read_config: Callable[[], Optional[str]],
        clock: Callable[[], float] = time.monotonic,
        config_settled: Callable[[], ContextManager[None]] = nullcontext,
        settle_reload_debt: Callable[[], None] = lambda: None,
    ):
        self._run_command = run_command
        self._read_proxies = read_proxies
        # Проход целиком внутри: пока менеджер меняет конфиг, команды HAProxy не уходят
        self._config_settled = config_settled
        # Повтор reload, который менеджер остался должен; своего круга у повтора нет, он идёт с этим
        self._settle_reload_debt = settle_reload_debt
        # Конфиг, с которым работает HAProxy; None — неизвестно, и по файлу на диске кандидатов не ищут
        self._read_config = read_config
        self._clock = clock
        # После рестарта агента в HAProxy могут доживать строки, убранные прежним процессом
        self._requested = True
        # Ожидающие строки и когда круг впервые увидел каждую: от этого момента идёт час
        self._first_seen: dict[RowKey, float] = {}
        # Строки, которым соединения закрывали в прошлых проходах
        self._shut_down: set[RowKey] = set()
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
        with self._config_settled():
            # Снимается до чтения конфига: запрос, пришедший во время прохода, достаётся следующему.
            # Незаконченный проход оставляет запрос, чтобы следующий начал с начала
            self._requested = False
            deleted: list[RowKey] = []
            try:
                finished = self._sweep(deleted)
            except OSError as e:
                # Сокет молчит (reload, HAProxy остановлен) или конфиг не читается: строки ждут следующего круга
                if not self._failing:
                    logger.warning("Removed HAProxy rows sweep stopped, will retry: %s", e)
                self._failing = True
                finished = False
            else:
                self._failing = False
            if not finished:
                self._requested = True
            return deleted

    def _sweep(self, deleted: list[RowKey]) -> bool:
        """False — проход не закончен: конфиг, с которым работает HAProxy, неизвестен или сменился."""
        config = self._read_config()
        if config is None:
            return False
        candidates = draining_rows(self._read_proxies(), config)
        now = self._clock()
        # Строка, вернувшаяся в конфиг, забывается: если её снова уберут, час начнётся заново
        self._first_seen = {row: self._first_seen.get(row, now) for row in sorted(candidates)}
        self._shut_down &= candidates
        self._refusals_logged &= candidates
        for row in list(self._first_seen):
            removal = self._remove(row, now, config)
            if removal is Removal.STOPPED:
                return False
            if removal is Removal.DELETED:
                logger.info("HAProxy row %s/%s removed from the config is deleted", row[0], row[1])
                deleted.append(row)
                del self._first_seen[row]
                self._shut_down.discard(row)
                self._refusals_logged.discard(row)
        return True

    def _remove(self, row: RowKey, now: float, config: str) -> Removal:
        target = f"{row[0]}/{row[1]}"
        removal, reply = self._delete(target, config)
        overdue = now - self._first_seen[row] >= DRAIN_LIMIT_SEC
        # Закрывать соединения повод только у отказа из-за них: другой ответ (после reload применения
        # у нового процесса строка снова в работе) значит, что срез устарел, — пересмотр следующим проходом
        if removal is not Removal.WAITING or not overdue or HAS_CONNECTIONS_REPLY not in reply:
            return removal
        if self._command(f"shutdown sessions server {target}", config) is None:
            return Removal.STOPPED
        # shutdown sessions в HAProxy асинхронен: del server сразу за ним обычно ещё получает отказ,
        # и строку удаляет следующий проход. Тревожен только отказ проходом позже
        late = row in self._shut_down
        self._shut_down.add(row)
        removal, reply = self._delete(target, config)
        if removal is Removal.WAITING and late and row not in self._refusals_logged:
            self._refusals_logged.add(row)
            logger.warning("HAProxy row %s/%s outlived the drain limit: its sessions were shut down a pass ago, "
                           "but del server answered %r; retrying every %s s", row[0], row[1], reply, SWEEP_SECONDS)
        return removal

    def _delete(self, target: str, config: str) -> tuple[Removal, str]:
        reply = self._command(f"del server {target}", config)
        if reply is None:
            return Removal.STOPPED, ""
        return (Removal.DELETED if DELETED_REPLY in reply else Removal.WAITING), reply.strip()

    def _command(self, command: str, config: str) -> Optional[str]:
        """Ответ HAProxy; None — команда не ушла: конфиг прохода уже не загружен. Запись нового файла
        стирает знание о загруженном до проверки и reload, поэтому совпадение значит, что применение
        не началось."""
        if self._read_config() != config:
            return None
        return self._run_command(command)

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
            # До прохода: после удавшегося reload загруженный конфиг известен, и проход не откладывается
            try:
                await asyncio.to_thread(self._settle_reload_debt)
            except Exception:
                logger.exception("Owed HAProxy reload retry failed, will retry")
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
        _removed_rows = RemovedRows(manager.runtime_command, manager.read_live_proxies, manager.loaded_config,
                                    config_settled=manager.config_settled,
                                    settle_reload_debt=manager.settle_reload_debt)
    return _removed_rows
