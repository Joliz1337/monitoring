"""Рассылка запрета назначений релеям.

Релею нужны две вещи: полный список адресов запрещённых серверов и пойманные клиенты. Список
уходит, когда он изменился, и вместе с каждой поимкой; сверка идёт на каждом витке цикла
блокировщика и сразу после сохранения настроек. Так до релеев доходят и смена настроек, и
новый, удалённый или сменивший адрес сервер — без рассылки на каждом витке.

Что уже разослано, помнит отпечаток списка в памяти процесса. После перезапуска панели список
уходит один раз, в том числе пустой: запрет могли выключить, пока панель не знала, что у релеев.
Нода, получившая тот же список, ничего не меняет.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select

from app.database import async_session
from app.models import Server, TorrentBlockerSettings
from app.services.http_client import get_node_client, node_auth_headers
from app.services.node_sync_queue import KIND_TORRENT_DEST_BAN, enqueue
from app.services.server_ip_owners import IpOwner, load_ip_owners
from app.services.torrent_ban_scope import LIVE_THRESHOLD_SECONDS, BanScope
from app.services.torrent_dest_ban import (
    MIN_NODE_VERSION_DEST_BAN,
    AddressMemory,
    RelayPlan,
    destinations_digest,
    forbidden_server_ids,
    is_sendable_destination,
    plan_relays,
)

logger = logging.getLogger(__name__)

DEST_BAN_PATH = "/api/ipset/dest-ban"
# Срок в запросе без клиентов нода не использует, а схема требует не меньше секунды
SYNC_TIMEOUT_SECONDS = 1
SEND_TIMEOUT_SECONDS = 20.0
# Рассылка списка идёт мимо цикла банов и своего ограничителя у него не берёт
PUSH_CONCURRENCY = 30
QUEUE_REASON = "torrent destination ban list"

@dataclass(frozen=True)
class Inputs:
    settings: Optional[TorrentBlockerSettings]
    # Все серверы панели: id, folder, is_active
    servers: list
    owners: dict[str, IpOwner]


@dataclass(frozen=True)
class RelayAnswer:
    # None — релей запрос принял
    error: Optional[str] = None
    applied: bool = False


# id релея → чем кончился запрос к нему
SendResults = dict[int, RelayAnswer]


@dataclass(frozen=True)
class RelaySend:
    sent: int = 0
    succeeded: int = 0
    # Релеи, где запрет действует и нашлось хотя бы одно смешанное правило. Только они делают
    # поимку применённой: релей, ответивший 200, мог ничего не изменить
    applied: int = 0


def _enforcers(body: Any) -> list[dict]:
    enforcers = body.get("enforcers") if isinstance(body, dict) else None
    if not isinstance(enforcers, list):
        return []
    return [enforcer for enforcer in enforcers if isinstance(enforcer, dict)]


def inactive_reason(body: Any) -> Optional[str]:
    """Почему запрет на релее не действует, по ответу ноды; None — действует или ответ не разобрать."""
    for enforcer in _enforcers(body):
        if enforcer.get("active") is False:
            return str(enforcer.get("reason") or "inactive")
    return None


def ban_applied(body: Any) -> bool:
    return any(
        enforcer.get("active") is True and isinstance(enforcer.get("rules"), int) and enforcer["rules"] > 0
        for enforcer in _enforcers(body)
    )


class DestBanSender:
    def __init__(self):
        self._memory = AddressMemory()
        self._pushed_digest: Optional[str] = None
        # Сверка из цикла и после сохранения настроек не должны разослать один список дважды
        self._sync_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        # О чём уже писали в журнал: иначе одно и то же предупреждение шло бы с каждой рассылкой
        self._inactive_logged: dict[int, str] = {}
        self._outdated_logged: tuple[str, ...] = ()
        self._unsendable_logged: frozenset[str] = frozenset()

    async def destinations(self) -> list[str]:
        """Адреса запрещённых серверов; пусто, если блокировщик или запрет назначений выключены."""
        inputs = await self._read_inputs()
        settings = inputs.settings
        if settings is None or not settings.enabled or not settings.dest_ban_enabled:
            return []
        forbidden = forbidden_server_ids(inputs.servers, BanScope.from_settings(settings))
        addresses = self._memory.addresses(inputs.owners, forbidden)
        sendable = [address for address in addresses if is_sendable_destination(address)]
        self._note_unsendable(frozenset(addresses) - frozenset(sendable))
        return sendable

    async def sync_if_changed(self) -> None:
        async with self._sync_lock:
            addresses = await self.destinations()
            digest = destinations_digest(addresses)
            if digest == self._pushed_digest:
                return
            plan = await self._plan()
            self._note_outdated(plan.outdated if addresses else [])
            results = await self._send(
                plan.targets, [], SYNC_TIMEOUT_SECONDS, addresses, asyncio.Semaphore(PUSH_CONCURRENCY),
            )
            # После рассылки, а не после ответов: недошедшее доставит очередь
            self._pushed_digest = digest
            await self._queue_undelivered(plan, results)
            logger.info(
                "Torrent blocker: destination list of %d address(es) sent to %d relay(s), %d failed, %d offline",
                len(addresses), len(results), sum(1 for answer in results.values() if answer.error),
                len(plan.offline),
            )

    def schedule_sync(self) -> None:
        task = asyncio.create_task(self._sync_logged())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send_catch(self, ips: list[str], ban_seconds: int, sem: asyncio.Semaphore) -> RelaySend:
        addresses = await self.destinations()
        if not addresses:
            return RelaySend()
        plan = await self._plan()
        results = await self._send(plan.targets, ips, ban_seconds, addresses, sem)
        self._pushed_digest = destinations_digest(addresses)
        await self._queue_undelivered(plan, results)
        return RelaySend(
            sent=len(results),
            succeeded=sum(1 for answer in results.values() if answer.error is None),
            applied=sum(1 for answer in results.values() if answer.applied),
        )

    async def push_to_servers(self, server_ids: list[int]) -> dict[int, Optional[str]]:
        """Обработчик очереди: шлёт список, актуальный сейчас, а не на момент записи долга."""
        addresses = await self.destinations()
        relays = await self._read_relays(server_ids)
        # Живость проверила очередь; сервер, переставший быть релеем или закрывший права, долг не исполнит никогда
        plan = plan_relays(relays, datetime.min.replace(tzinfo=timezone.utc))
        results = await self._send(
            plan.targets + plan.offline, [], SYNC_TIMEOUT_SECONDS, addresses, asyncio.Semaphore(PUSH_CONCURRENCY),
        )
        return {server_id: results[server_id].error if server_id in results else None for server_id in server_ids}

    async def _sync_logged(self) -> None:
        try:
            await self.sync_if_changed()
        except Exception as e:
            logger.error("Torrent blocker: destination list sync failed, the next cycle retries: %s", e)

    async def _plan(self) -> RelayPlan:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=LIVE_THRESHOLD_SECONDS)
        return plan_relays(await self._read_relays(), cutoff)

    async def _send(
        self, relays: list, ips: list[str], timeout: int, addresses: list[str], sem: asyncio.Semaphore,
    ) -> SendResults:
        payload = {"ips": ips, "destinations": addresses, "timeout": timeout}

        async def send_one(relay) -> RelayAnswer:
            async with sem:
                try:
                    status, body = await self._post(relay, payload)
                except Exception as e:
                    return RelayAnswer(error=str(e) or type(e).__name__)
            if status != 200:
                return RelayAnswer(error=f"HTTP {status}")
            self._note_inactive(relay, inactive_reason(body))
            return RelayAnswer(applied=ban_applied(body))

        answers = await asyncio.gather(*[send_one(relay) for relay in relays])
        return {relay.id: answer for relay, answer in zip(relays, answers)}

    def _note_outdated(self, names: list[str]) -> None:
        outdated = tuple(sorted(names))
        if outdated and outdated != self._outdated_logged:
            logger.warning(
                "Torrent blocker: destination ban is skipped on relay(s) with a node older than %s: %s",
                MIN_NODE_VERSION_DEST_BAN, ", ".join(outdated),
            )
        self._outdated_logged = outdated

    def _note_unsendable(self, addresses: frozenset[str]) -> None:
        if addresses and addresses != self._unsendable_logged:
            logger.warning(
                "Torrent blocker: server address(es) the nodes do not accept are left out of the destination "
                "ban list, so those servers count as allowed: %s", ", ".join(sorted(addresses)),
            )
        self._unsendable_logged = addresses

    def _note_inactive(self, relay, reason: Optional[str]) -> None:
        if reason is None:
            self._inactive_logged.pop(relay.id, None)
            return
        if self._inactive_logged.get(relay.id) == reason:
            return
        self._inactive_logged[relay.id] = reason
        logger.warning("Torrent blocker: destination ban is not in effect on relay %s: %s", relay.name, reason)

    async def _queue_undelivered(self, plan: RelayPlan, results: SendResults) -> None:
        undelivered = [relay.id for relay in plan.offline]
        undelivered += [relay_id for relay_id, answer in results.items() if answer.error is not None]
        if undelivered:
            await enqueue(undelivered, KIND_TORRENT_DEST_BAN, QUEUE_REASON)

    async def _read_inputs(self) -> Inputs:
        async with async_session() as db:
            settings = (await db.execute(select(TorrentBlockerSettings).limit(1))).scalar_one_or_none()
            if settings is None or not settings.enabled or not settings.dest_ban_enabled:
                return Inputs(settings, [], {})
            servers = (await db.execute(select(Server.id, Server.folder, Server.is_active))).all()
            owners = await load_ip_owners(db)
        return Inputs(settings, list(servers), owners)

    async def _read_relays(self, server_ids: Optional[list[int]] = None) -> list[Server]:
        query = select(Server).where(Server.is_active == True)  # noqa: E712
        if server_ids is not None:
            query = query.where(Server.id.in_(server_ids))
        async with async_session() as db:
            return list((await db.execute(query)).scalars().all())

    async def _post(self, relay, payload: dict) -> tuple[int, Any]:
        response = await get_node_client(relay).post(
            f"{relay.url}{DEST_BAN_PATH}",
            headers=node_auth_headers(relay),
            json=payload,
            timeout=SEND_TIMEOUT_SECONDS,
        )
        if response.status_code != 200:
            return response.status_code, None
        try:
            return 200, response.json()
        except ValueError:
            return 200, None


_sender: Optional[DestBanSender] = None


def get_dest_ban_sender() -> DestBanSender:
    global _sender
    if _sender is None:
        _sender = DestBanSender()
    return _sender
