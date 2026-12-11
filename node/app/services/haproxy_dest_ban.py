"""Исполнитель запрета назначений для HAProxy: список клиентов и закрытие соединений.

Вставку в конфиг держит менеджер HAProxy. Здесь — содержимое списка клиентов: файл, который
HAProxy читает при reload, и замена списка через admin-сокет, которая действует сразу. Истина —
состояние агента: файл и список в HAProxy приводятся к нему.

HAProxy применяет список только к новым соединениям, поэтому открытые соединения клиента
закрываются в ядре хоста: клиент переподключается и попадает уже во второй набор серверов.
"""

import logging
import os
from collections.abc import Callable, Collection, Iterator
from typing import Optional
from uuid import uuid4

from app.services.dest_ban import EnforcerStatus
from app.services.haproxy_dest_ban_config import ACL_NAME, PortRange, guarded_frontends

logger = logging.getLogger(__name__)

# Команды одной пачки уходят одной строкой, а строка CLI HAProxy ограничена tune.bufsize (16 КБ)
ADD_BATCH = 100
CLOSE_BATCH = 50
SS_TIMEOUT_SEC = 20
VERSION_REPLY = "New version created:"
UNKNOWN_ACL_REPLY = "Unknown ACL identifier"


class _ListRefused(Exception):
    pass


def _batches(items: list[str], size: int) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _port_filter(ports: PortRange) -> str:
    low, high = ports
    return f"sport = :{low}" if low == high else f"( sport >= :{low} and sport <= :{high} )"


class HAProxyDestBan:
    name = "haproxy"

    def __init__(self, manager, executor, request_sweep: Callable[[], None] = lambda: None):
        self._manager = manager
        self._executor = executor
        self._request_sweep = request_sweep
        # Список в HAProxy отстал от файла — замену надо повторить
        self._list_pending = False
        # Процесс HAProxy, получивший последний список; None — список ему ещё не уходил
        self._listed_pid: Optional[str] = None
        self._config_failing = False
        self._list_failing = False
        self._close_failing = False
        self._destroy_unsupported_logged = False

    def destinations_changed(self) -> bool:
        result = self._manager.reapply_dest_ban()
        if result is None:
            self._config_failing = False
            return False
        success, message, _reloaded = result
        if not success:
            if not self._config_failing:
                logger.error("Destination ban insert was not applied to the HAProxy config, the round retries: %s",
                             message)
            self._config_failing = True
            return False
        self._config_failing = False
        # Серверы, убранные из второго набора через сокет, стоят в MAINT, пока их не удалит круг удалённых строк
        self._request_sweep()
        logger.info("Destination ban insert re-applied to the HAProxy config: %s", message)
        return True

    def clients_changed(self, active: frozenset[str]) -> None:
        # Под замком изменения конфига: reload между записью файла и командами сокета оставил бы
        # новый процесс со старым списком
        with self._manager.config_settled():
            clients = sorted(active)
            path = self._manager.dest_ban_acl_path
            # Нет каталога конфига — на ноде нет HAProxy; а ноде без запрета не нужен и пустой файл
            if not path.parent.is_dir() or (not clients and not path.exists()):
                self._list_pending = False
                return
            try:
                self._write_file(clients)
            except OSError as e:
                logger.error("Failed to write the destination ban client list %s: %s",
                             self._manager.dest_ban_acl_path, e)
                self._list_pending = True
                return
            self._list_pending = not self._replace_live(clients)

    def close_connections(self, clients: Collection[str]) -> int:
        ports = self._guarded_ports()
        if not clients or not ports:
            return 0
        port_filter = " or ".join(_port_filter(port_range) for port_range in ports)
        closed = 0
        for batch in _batches(sorted(clients), CLOSE_BATCH):
            client_filter = " or ".join(f"dst {client}" for client in batch)
            closed += self._close_matching(f"'( {client_filter} ) and ( {port_filter} )'")
        return closed

    def _close_matching(self, socket_filter: str) -> int:
        """Сколько соединений по фильтру закрыто. Сначала просмотр: на ядре без
        CONFIG_INET_DIAG_DESTROY `ss -K` завершается успешно и молча ничего не закрывает — без
        просмотра это не отличить от клиента, у которого открытых соединений нет."""
        if not self._count_sockets(f"ss -H -t {socket_filter}"):
            return 0
        closed = self._count_sockets(f"ss -K -H -t {socket_filter}")
        if closed is None:
            return 0
        if closed == 0 and not self._destroy_unsupported_logged:
            self._destroy_unsupported_logged = True
            logger.warning("The kernel did not close open connections of caught clients (CONFIG_INET_DIAG_DESTROY "
                           "is off?): the ban covers new connections only")
        return closed

    def _count_sockets(self, command: str) -> Optional[int]:
        """Число строк вывода `ss`; None — команда не выполнилась."""
        result = self._executor.execute_sync(command, timeout=SS_TIMEOUT_SEC)
        if not result.success:
            if not self._close_failing:
                logger.warning("Open connections of caught clients were not closed, the ban covers new "
                               "connections only: %s", (result.stderr or result.stdout).strip())
            self._close_failing = True
            return None
        self._close_failing = False
        return sum(1 for line in result.stdout.splitlines() if line.strip())

    def retry(self, active: frozenset[str]) -> None:
        if self._list_pending or self._worker_replaced():
            self.clients_changed(active)

    def _worker_replaced(self) -> bool:
        """HAProxy перезагружен или перезапущен после того, как получил список. Новый процесс читает
        список из файла, но мог прочитать его до записи, пока команды сокета ещё уходили прежнему, —
        тогда пойманный клиент остался бы вне списка до следующей смены."""
        if ACL_NAME not in self._manager.get_config():
            return False
        pid = self._worker_pid()
        return pid is not None and pid != self._listed_pid

    def _worker_pid(self) -> Optional[str]:
        try:
            return self._manager.worker_pid()
        except OSError:
            return None

    def status(self) -> EnforcerStatus:
        reason = self._manager.dest_ban_refusal()
        rules = len(guarded_frontends(self._manager.get_config())) if reason is None else 0
        return EnforcerStatus(self.name, reason is None, reason, rules)

    def _guarded_ports(self) -> list[PortRange]:
        ports = [port_range for frontend in guarded_frontends(self._manager.get_config())
                 for port_range in frontend.ports]
        return list(dict.fromkeys(ports))

    def _write_file(self, clients: list[str]) -> None:
        path = self._manager.dest_ban_acl_path
        tmp_path = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
        try:
            with open(tmp_path, "wb") as tmp:
                tmp.write("".join(f"{client}\n" for client in clients).encode("ascii"))
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def _replace_live(self, clients: list[str]) -> bool:
        """False — список в работающем HAProxy остался прежним, замену надо повторить."""
        if ACL_NAME not in self._manager.get_config():
            return True
        acl = self._manager.dest_ban_acl_path.as_posix()
        # До команд: reload посреди замены оставит здесь прежний процесс, и круг повторит замену новому
        pid = self._worker_pid()
        try:
            reply = self._manager.runtime_command(f"prepare acl {acl}")
            # Конфиг со вставкой HAProxy ещё не загрузил; при загрузке он прочтёт список из файла
            if UNKNOWN_ACL_REPLY in reply:
                self._listed_pid = pid
                return True
            version = self._prepared_version(reply)
            for batch in _batches(clients, ADD_BATCH):
                self._expect_silence(self._manager.runtime_command(
                    "; ".join(f"add acl @{version} {acl} {client}" for client in batch)
                ))
            self._expect_silence(self._manager.runtime_command(f"commit acl @{version} {acl}"))
        except OSError as e:
            # Остановленный HAProxy прочтёт файл при старте
            if not self._manager.is_running():
                return True
            return self._replace_failed(str(e))
        except _ListRefused as e:
            return self._replace_failed(str(e))
        if self._list_failing:
            logger.info("Destination ban client list reached HAProxy")
        self._list_failing = False
        self._listed_pid = pid
        return True

    def _replace_failed(self, detail: str) -> bool:
        if not self._list_failing:
            logger.warning("HAProxy did not take the destination ban client list, it keeps the previous one "
                           "until the retry: %s", detail)
        self._list_failing = True
        return False

    @staticmethod
    def _prepared_version(reply: str) -> str:
        _, found, version = reply.partition(VERSION_REPLY)
        version = version.strip()
        if not found or not version.isdecimal():
            raise _ListRefused(reply.strip() or "empty reply to prepare acl")
        return version

    @staticmethod
    def _expect_silence(reply: str) -> None:
        if reply.strip():
            raise _ListRefused(reply.strip())
