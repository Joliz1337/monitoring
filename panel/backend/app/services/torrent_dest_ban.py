"""Запрет назначений блокировщика торрентов: какие адреса запрещены и каким релеям их слать.

В балансере релея за одним портом бывают и серверы, где торренты запрещены, и серверы, где
разрешены. Релей сам находит такие правила и держит для пойманных клиентов второй набор —
только разрешённые серверы. От панели ему нужен список адресов запрещённых серверов.

Запрещённым считается сервер, на котором блокировщик по списку «Где банить» банит весь IP.
Отмечать серверы руками не нужно: адреса берутся из карты «адрес → сервер панели».
"""

import hashlib
import ipaddress
import re
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Server
from app.services.node_capabilities import Capability, server_allows
from app.services.reserved_ports_sync import _version_tuple
from app.services.server_ip_owners import IpOwner
from app.services.torrent_ban_scope import BanScope, is_node_live

MIN_NODE_VERSION_DEST_BAN = "10.36.3"
# Адрес за NAT или плавающий IP может на время пропасть из метрик ноды. Без памяти список
# у релеев менялся бы туда и обратно, а каждая смена состава серверов — работа для HAProxy
ADDRESS_MEMORY_SECONDS = 86400
SECONDS_PER_DAY = 86400
# Нода принимает срок не длиннее 30 суток
MAX_HOLD_DAYS = 30
_HOSTNAME = re.compile(r"[A-Za-z0-9._-]{1,253}")


def hold_seconds(ban_seconds: int, hold_days: Optional[int]) -> int:
    """Сколько релей держит пойманного на серверах без запрета. Клиент при этом работает, поэтому
    срок бывает намного длиннее бана: с равными сроками он после разбана снова попадает на
    запрещённый сервер. Короче бана срок не бывает."""
    return max(ban_seconds, (hold_days or 0) * SECONDS_PER_DAY)


def is_sendable_destination(address: str) -> bool:
    """Примет ли нода такой адрес в списке. Зеркало её проверки: нода отклоняет запрос целиком,
    и один адрес, который ей не подходит, снял бы запрет со всех релеев сразу."""
    host = address.strip().removesuffix(".")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return _HOSTNAME.fullmatch(host) is not None


def node_supports_dest_ban(node_version: Optional[str]) -> bool:
    if not node_version:
        return False
    return _version_tuple(node_version) >= _version_tuple(MIN_NODE_VERSION_DEST_BAN)


def forbidden_server_ids(servers: Iterable, scope: BanScope) -> set[int]:
    """Активные серверы, на которых блокировщик банит весь IP: торренты на них запрещены."""
    forbidden: set[int] = set()
    for server in servers:
        ban = scope.ban_for(server.id, server.folder) if server.is_active else None
        if ban is not None and ban.whole_ip:
            forbidden.add(server.id)
    return forbidden


class AddressMemory:
    """Адреса запрещённых серверов с памятью о пропавших."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        # адрес → (сервер-владелец, когда адрес последний раз был в карте)
        self._seen: dict[str, tuple[int, float]] = {}

    def addresses(self, owners: Mapping[str, IpOwner], forbidden_ids: Collection[int]) -> list[str]:
        now = self._clock()
        for address, owner in owners.items():
            if owner.id in forbidden_ids:
                self._seen[address] = (owner.id, now)
        self._seen = {
            address: (server_id, seen)
            for address, (server_id, seen) in self._seen.items()
            if self._still_forbidden(address, server_id, seen, now, owners, forbidden_ids)
        }
        return sorted(self._seen)

    @staticmethod
    def _still_forbidden(
        address: str, server_id: int, seen: float, now: float,
        owners: Mapping[str, IpOwner], forbidden_ids: Collection[int],
    ) -> bool:
        owner = owners.get(address)
        if owner is not None:
            # Адрес в карте: решает его нынешний владелец, память тут ни при чём
            return owner.id in forbidden_ids
        return server_id in forbidden_ids and now - seen <= ADDRESS_MEMORY_SECONDS


@dataclass(frozen=True)
class RelayPlan:
    targets: list = field(default_factory=list)
    # Могли бы принять запрет, но сейчас молчат: им список доставит очередь
    offline: list = field(default_factory=list)
    outdated: list[str] = field(default_factory=list)


def plan_relays(servers: Iterable, cutoff: datetime) -> RelayPlan:
    """Релеи, которым шлётся запрет назначений. Как блокировщик банит на самом релее, значения
    не имеет: бан всего IP на нём отрезает только пришедших напрямую, а клиентов, пришедших через
    другой релей с PROXY protocol, ядро не видит — для них запрет назначений и работает."""
    plan = RelayPlan()
    for server in servers:
        if not server.is_active or server.active_haproxy_profile_id is None:
            continue
        # haproxy — потому что нода меняет под запрет конфиг HAProxy и без этого права откажется
        if not (server_allows(server, Capability.IPSET, write=True)
                and server_allows(server, Capability.HAPROXY, write=True)):
            continue
        if not node_supports_dest_ban(server.node_version):
            plan.outdated.append(server.name)
        elif is_node_live(server, cutoff):
            plan.targets.append(server)
        else:
            plan.offline.append(server)
    return plan


def destinations_digest(addresses: Sequence[str]) -> str:
    digest = hashlib.sha256()
    for address in addresses:
        digest.update(address.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


async def dest_ban_unsupported_server_ids(db: AsyncSession) -> list[int]:
    """Активные релеи с HAProxy-профилем, чья нода ещё не умеет запрет назначений."""
    rows = (await db.execute(
        select(Server.id, Server.node_version).where(
            Server.is_active == True,  # noqa: E712
            Server.active_haproxy_profile_id.is_not(None),
        )
    )).all()
    return sorted(server_id for server_id, version in rows if not node_supports_dest_ban(version))
