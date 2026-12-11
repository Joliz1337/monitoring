"""Состояние запрета назначений: адреса запрещённых серверов и пойманные клиенты.

Лежит в файле на томе состояния ноды. Сроки клиентов переживают пересоздание контейнера, а
список адресов нужен менеджеру HAProxy раньше первого запроса панели: при старте нода повторно
применяет свой конфиг и без списка вырезала бы из него вставки.

От способа пересылки состояние не зависит — его читают все исполнители.
"""

import json
import logging
import os
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from uuid import uuid4

from app.config import get_settings

logger = logging.getLogger(__name__)

STATE_FILE_NAME = "torrent_dest_ban.json"


@dataclass(frozen=True)
class StateChange:
    destinations_changed: bool
    # Клиенты, которых не было среди действующих: их открытые соединения ещё идут на запрещённые серверы
    added: frozenset[str]


def _parse(data: object) -> tuple[frozenset[str], dict[str, float]]:
    if not isinstance(data, dict):
        raise ValueError("not an object")
    destinations, clients = data.get("destinations"), data.get("clients")
    if not isinstance(destinations, list) or not all(isinstance(item, str) for item in destinations):
        raise ValueError("destinations is not a list of strings")
    if not isinstance(clients, dict):
        raise ValueError("clients is not an object")
    return frozenset(destinations), {str(ip): float(until) for ip, until in clients.items()}


class DestBanState:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._destinations: frozenset[str] = frozenset()
        # Срок — в секундах эпохи: монотонные часы не переживают перезапуск агента
        self._clients: dict[str, float] = {}
        self._load()

    @property
    def destinations(self) -> frozenset[str]:
        return self._destinations

    def active_clients(self) -> frozenset[str]:
        now = self._clock()
        with self._lock:
            return frozenset(ip for ip, until in self._clients.items() if until > now)

    def update(self, destinations: Collection[str], ips: Collection[str], timeout: int) -> StateChange:
        """Список адресов заменяется целиком, клиенты добавляются; повторный бан срок продлевает,
        но не укорачивает."""
        now = self._clock()
        until = now + timeout
        replaced = frozenset(destinations)
        with self._lock:
            destinations_changed = replaced != self._destinations
            added = frozenset(ip for ip in ips if self._clients.get(ip, 0.0) <= now)
            self._destinations = replaced
            for ip in ips:
                self._clients[ip] = max(until, self._clients.get(ip, 0.0))
            if destinations_changed or ips:
                self._save()
        return StateChange(destinations_changed, added)

    def remove(self, ips: Collection[str]) -> frozenset[str]:
        """Убрать клиентов до срока; ответ — кто из них был в списке."""
        with self._lock:
            removed = frozenset(ip for ip in ips if self._clients.pop(ip, None) is not None)
            if removed:
                self._save()
        return removed

    def expire(self) -> frozenset[str]:
        now = self._clock()
        with self._lock:
            expired = frozenset(ip for ip, until in self._clients.items() if until <= now)
            for ip in expired:
                del self._clients[ip]
            if expired:
                self._save()
        return expired

    def _load(self) -> None:
        try:
            self._destinations, self._clients = _parse(json.loads(self._path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError) as e:
            # Запрет вернётся со следующим запросом панели; падать из-за битого файла нельзя
            logger.warning("Destination ban state is unreadable, starting empty: %s", e)

    def _save(self) -> None:
        payload = json.dumps({"destinations": sorted(self._destinations), "clients": self._clients})
        tmp_path = self._path.with_name(f"{self._path.name}.{uuid4().hex}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "wb") as tmp:
                tmp.write(payload.encode("utf-8"))
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self._path)
        except OSError as e:
            logger.error("Failed to save the destination ban state, it lives until the agent restarts: %s", e)
        finally:
            tmp_path.unlink(missing_ok=True)


_state: Optional[DestBanState] = None
_state_lock = threading.Lock()


def get_dest_ban_state() -> DestBanState:
    global _state
    # Замок: менеджер HAProxy и сервис запрета спрашивают состояние из разных потоков, а два
    # экземпляра на одном файле разошлись бы после первой же записи
    with _state_lock:
        if _state is None:
            _state = DestBanState(Path(get_settings().traffic_db_path).parent / STATE_FILE_NAME)
        return _state
