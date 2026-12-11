"""Где блокировщик торрентов банит IP: режим выбора серверов и бан по портам.

Режим exclude — бан на всех нодах, кроме списка; include — только на нодах из
списка. У сервера в списке могут быть порты: тогда клиенту на нём закрываются
только они (мост, где порт ведёт на ноду с запретом торрентов), остальное работает.
Порты можно задать и папке — их получают серверы этой папки из списка, у которых
нет своей настройки; своя настройка сервера главнее папки.
"""

import json
import logging
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Server, TorrentBlockerSettings
from app.services.reserved_ports_sync import _version_tuple

logger = logging.getLogger(__name__)

MIN_NODE_VERSION_PORT_BAN = "10.35.0"
# Нода считается живой, если сборщик метрик видел её не дольше этого окна назад.
# Сборщик опрашивает ноды каждые ~10с (макс 300с), 300с — заведомо живой запас.
LIVE_THRESHOLD_SECONDS = 300
# Тот же лимит, что у ноды: ядро раскладывает диапазон на отдельные элементы сета
MAX_PORT_BAN_PORTS = 64
# Колонки настроек со списками серверов обоих режимов
LIST_COLUMNS = ("excluded_servers", "included_servers")
_PORT_SPEC_RE = re.compile(r"^(\d{1,5})(?:-(\d{1,5}))?$")

Ports = tuple[str, ...]


class ServerMode(str, Enum):
    EXCLUDE = "exclude"
    INCLUDE = "include"


class InvalidPortSpecError(ValueError):
    pass


@dataclass(frozen=True)
class NodeBan:
    ports: Ports = ()

    @property
    def whole_ip(self) -> bool:
        return not self.ports


@dataclass(frozen=True)
class ServerRule:
    ports: Ports = ()
    # Способ режима по умолчанию, выбранный самому серверу вопреки портам его папки
    override: bool = False

    @property
    def own(self) -> bool:
        return self.override or bool(self.ports)


ServerRules = dict[int, ServerRule]
FolderRules = dict[str, Ports]


@dataclass(frozen=True)
class ServerList:
    """Список одного режима: серверы и порты их папок."""
    servers: ServerRules = field(default_factory=dict)
    folders: FolderRules = field(default_factory=dict)

    def ports_for(self, server_id: int, folder: Optional[str]) -> Optional[Ports]:
        """None — сервера нет в списке; пустые порты — способ режима по умолчанию."""
        rule = self.servers.get(server_id)
        if rule is None:
            return None
        if rule.own or not folder:
            return rule.ports
        return self.folders.get(folder, ())


@dataclass(frozen=True)
class BanScope:
    mode: ServerMode = ServerMode.EXCLUDE
    excluded: ServerList = field(default_factory=ServerList)
    included: ServerList = field(default_factory=ServerList)

    def ban_for(self, server_id: int, folder: Optional[str]) -> Optional[NodeBan]:
        """None — на этой ноде не банить; пустые порты — бан всего IP."""
        if self.mode == ServerMode.INCLUDE:
            ports = self.included.ports_for(server_id, folder)
            return None if ports is None else NodeBan(ports)
        ports = self.excluded.ports_for(server_id, folder)
        if ports is None:
            return NodeBan()
        return NodeBan(ports) if ports else None

    @classmethod
    def from_settings(cls, settings: TorrentBlockerSettings) -> "BanScope":
        return cls(
            mode=parse_mode(settings.server_mode),
            excluded=ServerList(
                parse_server_rules(settings.excluded_servers),
                parse_folder_rules(settings.excluded_folders),
            ),
            included=ServerList(
                parse_server_rules(settings.included_servers),
                parse_folder_rules(settings.included_folders),
            ),
        )


def parse_mode(raw: Optional[str]) -> ServerMode:
    try:
        return ServerMode(raw or ServerMode.EXCLUDE.value)
    except ValueError:
        logger.error(f"Unknown torrent blocker server mode {raw!r}, using exclude")
        return ServerMode.EXCLUDE


def normalize_port_specs(specs: list[str]) -> list[str]:
    """«8443», «10000-10100» → отсортированные уникальные записи."""
    ranges: set[tuple[int, int]] = set()
    for spec in specs:
        match = _PORT_SPEC_RE.match(str(spec).strip())
        if not match:
            raise InvalidPortSpecError(f"Invalid port: {spec!r}")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if not 1 <= start <= end <= 65535:
            raise InvalidPortSpecError(f"Invalid port range: {spec!r}")
        ranges.add((start, end))
    total = sum(end - start + 1 for start, end in ranges)
    if total > MAX_PORT_BAN_PORTS:
        raise InvalidPortSpecError(f"Too many ports: {total} > {MAX_PORT_BAN_PORTS}")
    return [str(start) if start == end else f"{start}-{end}" for start, end in sorted(ranges)]


def _load_list(raw: Optional[str]) -> list:
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError as e:
        logger.error(f"Invalid torrent blocker list, ignoring it: {e}")
        return []
    return items if isinstance(items, list) else []


def parse_server_rules(raw: Optional[str]) -> ServerRules:
    """JSON `[{"id": 5, "ports": ["8443"], "override": false}]`; битые записи пропускаются."""
    rules: ServerRules = {}
    for item in _load_list(raw):
        try:
            ports = tuple(normalize_port_specs(item.get("ports") or []))
            rules[int(item["id"])] = ServerRule(ports, bool(item.get("override")))
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            logger.error(f"Skipping invalid torrent blocker server entry {item!r}: {e}")
    return rules


def parse_folder_rules(raw: Optional[str]) -> FolderRules:
    """JSON `[{"name": "Мосты", "ports": ["8443"]}]`; папка без портов — правила нет."""
    rules: FolderRules = {}
    for item in _load_list(raw):
        try:
            name = item["name"]
            ports = tuple(normalize_port_specs(item.get("ports") or []))
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            logger.error(f"Skipping invalid torrent blocker folder entry {item!r}: {e}")
            continue
        if isinstance(name, str) and name and ports:
            rules[name] = ports
    return rules


def server_rules_to_list(rules: ServerRules) -> list[dict]:
    return [
        {"id": server_id, "ports": list(rule.ports), "override": rule.own}
        for server_id, rule in rules.items()
    ]


def folder_rules_to_list(rules: FolderRules) -> list[dict]:
    return [{"name": name, "ports": list(ports)} for name, ports in rules.items()]


def dump_server_rules(rules: ServerRules) -> str:
    return json.dumps(server_rules_to_list(rules))


def dump_folder_rules(rules: FolderRules) -> str:
    return json.dumps(folder_rules_to_list(rules))


def enroll_newcomers(rules: ServerRules, newcomers: Iterable[int], siblings: Collection[int]) -> bool:
    """Дописать в список серверы, пришедшие в папку, если она стоит в нём целиком — то есть
    в списке все её прежние серверы. Своей настройки новичок не получает и берёт порты папки.
    Ответ — изменился ли список."""
    if not siblings or any(server_id not in rules for server_id in siblings):
        return False
    added = [server_id for server_id in newcomers if server_id not in rules]
    for server_id in added:
        rules[server_id] = ServerRule()
    return bool(added)


def is_node_live(server, cutoff: datetime) -> bool:
    """Сборщик метрик видел ноду не раньше `cutoff`."""
    last_seen = server.last_seen
    if not last_seen:
        return False
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    return last_seen >= cutoff


def node_supports_port_ban(node_version: Optional[str]) -> bool:
    if not node_version:
        return False
    return _version_tuple(node_version) >= _version_tuple(MIN_NODE_VERSION_PORT_BAN)


async def enroll_folder_newcomers(db: AsyncSession, folder: Optional[str], newcomer_ids: Collection[int]) -> None:
    """Серверы, созданные в папке или перенесённые в неё, — в списки «Где банить», где эта
    папка стоит целиком. Оба списка: к приходу нового сервера готов и невыбранный режим."""
    if not folder or not newcomer_ids:
        return
    settings = (await db.execute(select(TorrentBlockerSettings).limit(1))).scalar_one_or_none()
    # NULL в колонке — строка настроек старше выключателя, а по умолчанию он включён
    if settings is None or settings.folder_auto_add is False:
        return
    siblings = set((await db.execute(
        select(Server.id).where(Server.folder == folder, Server.id.not_in(newcomer_ids))
    )).scalars().all())
    changed = False
    for column in LIST_COLUMNS:
        rules = parse_server_rules(getattr(settings, column))
        if enroll_newcomers(rules, newcomer_ids, siblings):
            setattr(settings, column, dump_server_rules(rules))
            changed = True
    if changed:
        await db.commit()
        logger.info(f"Torrent blocker: server(s) {sorted(newcomer_ids)} joined the ban lists with folder {folder!r}")


async def port_ban_unsupported_server_ids(db: AsyncSession) -> list[int]:
    """Активные серверы, чья нода ещё не умеет банить по портам."""
    rows = (await db.execute(
        select(Server.id, Server.node_version).where(Server.is_active == True)  # noqa: E712
    )).all()
    return sorted(server_id for server_id, version in rows if not node_supports_port_ban(version))
