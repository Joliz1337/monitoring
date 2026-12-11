"""Запрет назначений в конфиге HAProxy: вставка и вырезание, без ввода-вывода.

В правиле-балансировщике, где среди серверов есть и запрещённые, и разрешённые адреса, пойманный
на торренте клиент должен попадать только на разрешённые. Во `frontend` такого правила дописывается
ACL по файлу со списком клиентов и `use_backend` на второй набор — копию основного `backend` без
запрещённых серверов.

Вставка идемпотентна: функция сначала вырезает свои прежние строки и только потом строит новые.
Нода при старте повторно применяет уже подготовленный конфиг, а оператор может вернуть в панель
текст, прочитанный с ноды, — в обоих случаях результат обязан совпасть с прежним.
"""

import ipaddress
from collections.abc import Collection
from dataclasses import dataclass
from typing import Optional

from app.services.haproxy_traffic_watch import CONFIG_SECTIONS

ACL_NAME = "torrent_dest_banned"
ACL_FILE_NAME = "torrent-dest-ban.acl"
# Не начинается с backend_: разбор правил и правка одиночного правила второй набор не задевают
MIRROR_PREFIX = "torrent_ok__"
MARK = "# torrent-dest-ban (auto)"

FRONTEND = "frontend"
BACKEND = "backend"
ADDRESS_FAMILY_PREFIXES = ("ipv4@", "ipv6@")
ACCEPT_PROXY = "accept-proxy"
# Правило с этими строками не делится на два набора: шаблон не раскладывается по адресам, а
# use-server во втором наборе сослался бы на сервер, которого там нет
UNSPLITTABLE = frozenset({"server-template", "use-server"})
# HAProxy требует, чтобы эти значения не повторялись между секциями, — во второй набор они не копируются
UNIQUE_PER_PROXY = frozenset({"id", "guid"})
# server <имя> <адрес> — короче это не строка сервера
MIN_SERVER_WORDS = 3
MAX_PORT = 65535

PortRange = tuple[int, int]


@dataclass(frozen=True)
class GuardedFrontend:
    """Правило со вставкой; ports — порты его bind-строк без accept-proxy."""
    name: str
    backend: str
    ports: tuple[PortRange, ...]


@dataclass(frozen=True)
class _Block:
    kind: str
    name: str
    start: int
    end: int


def normalize_destination(host: str) -> str:
    host = host.strip()
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        return host.lower().removesuffix(".")


def server_host(address: str) -> str:
    """Хост адреса строки server в том же виде, что и адреса списка."""
    for prefix in ADDRESS_FAMILY_PREFIXES:
        address = address.removeprefix(prefix)
    if address.startswith("["):
        return normalize_destination(address[1:].split("]", 1)[0])
    host, separator, _ = address.rpartition(":")
    return normalize_destination(host if separator else address)


def _words(line: str) -> list[str]:
    return line.split("#", 1)[0].split()


def _blocks(lines: list[str]) -> list[_Block]:
    headers = [
        (index, words) for index, line in enumerate(lines)
        if (words := _words(line)) and words[0] in CONFIG_SECTIONS
    ]
    ends = [index for index, _ in headers[1:]] + [len(lines)]
    return [
        _Block(words[0], words[1] if len(words) > 1 else "", start, end)
        for (start, words), end in zip(headers, ends)
    ]


def _content_end(lines: list[str], block: _Block) -> int:
    """Номер строки за последней содержательной строкой секции. Хвостовые пустые строки и
    комментарии к ней не относятся: среди них маркер конца правил, и он обязан остаться последним."""
    for index in range(block.end - 1, block.start, -1):
        if _words(lines[index]):
            return index + 1
    return block.start + 1


def _is_insert(line: str) -> bool:
    if line.strip() == MARK:
        return True
    words = _words(line)
    if len(words) < 2:
        return False
    return (words[0] == "acl" and words[1] == ACL_NAME) or (
        words[0] == "use_backend" and words[1].startswith(MIRROR_PREFIX)
    )


def strip_dest_ban(config: str) -> str:
    lines = config.split("\n")
    dropped = {index for index, line in enumerate(lines) if _is_insert(line)}
    for block in _blocks(lines):
        if block.kind != BACKEND or not block.name.startswith(MIRROR_PREFIX):
            continue
        dropped.update(range(block.start, _content_end(lines, block)))
        # Пустую строку перед вторым набором ставит вставка — без неё текст рос бы с каждым проходом
        if block.start > 0 and not lines[block.start - 1].strip():
            dropped.add(block.start - 1)
    if not dropped:
        return config
    return "\n".join(line for index, line in enumerate(lines) if index not in dropped)


def _default_backend(lines: list[str], block: _Block) -> Optional[tuple[int, str]]:
    """Строка единственного default_backend и его имя; своё use_backend или второй
    default_backend — правило не трогается."""
    found: list[tuple[int, str]] = []
    for index in range(block.start + 1, block.end):
        words = _words(lines[index])
        if not words:
            continue
        if words[0] == "use_backend":
            return None
        if words[0] == "default_backend" and len(words) > 1:
            found.append((index, words[1]))
    return found[0] if len(found) == 1 else None


def _mirror_lines(lines: list[str], block: _Block, destinations: Collection[str]) -> Optional[list[str]]:
    """Строки второго набора; None — правило не смешанное или его серверы заданы шаблоном."""
    kept: list[str] = []
    forbidden = allowed = 0
    for index in range(block.start + 1, _content_end(lines, block)):
        words = _words(lines[index])
        if words and words[0] in UNSPLITTABLE:
            return None
        if words and words[0] in UNIQUE_PER_PROXY:
            continue
        if len(words) >= MIN_SERVER_WORDS and words[0] == "server":
            if server_host(words[2]) in destinations:
                forbidden += 1
                continue
            allowed += 1
        kept.append(lines[index])
    # Комментарии и пустые строки, стоявшие перед убранным последним сервером: вырезание снимает
    # второй набор только до его последней содержательной строки, и этот хвост копился бы
    while kept and not _words(kept[-1]):
        kept.pop()
    return kept if forbidden and allowed else None


def apply_dest_ban(config: str, destinations: Collection[str], acl_file: str) -> str:
    """Конфиг со вставками для смешанных правил; destinations — нормализованные адреса
    запрещённых серверов. Пустой список оставляет конфиг без вставок."""
    base = strip_dest_ban(config)
    if not destinations:
        return base
    lines = base.split("\n")
    blocks = _blocks(lines)
    backends: dict[str, list[_Block]] = {}
    for block in blocks:
        if block.kind == BACKEND:
            backends.setdefault(block.name, []).append(block)

    additions: dict[int, list[str]] = {}
    for block in blocks:
        anchor = _default_backend(lines, block) if block.kind == FRONTEND else None
        if anchor is None:
            continue
        line_index, backend = anchor
        sections = backends.get(backend, [])
        mirror = _mirror_lines(lines, sections[0], destinations) if len(sections) == 1 else None
        if mirror is None:
            continue
        line = lines[line_index]
        indent = line[:len(line) - len(line.lstrip())]
        additions[line_index] = [
            f"{indent}{MARK}",
            f"{indent}acl {ACL_NAME} src -f {acl_file}",
            f"{indent}use_backend {MIRROR_PREFIX}{backend} if {ACL_NAME}",
        ]
        additions[_content_end(lines, sections[0]) - 1] = ["", f"backend {MIRROR_PREFIX}{backend}", *mirror]

    if not additions:
        return base
    result: list[str] = []
    for index, line in enumerate(lines):
        result.append(line)
        result.extend(additions.get(index, ()))
    return "\n".join(result)


def _bind_ports(addresses: str) -> list[PortRange]:
    ports: list[PortRange] = []
    for address in addresses.split(","):
        _, separator, spec = address.rpartition(":")
        low, _, high = spec.partition("-")
        high = high or low
        if not separator or not (low.isdecimal() and high.isdecimal()):
            continue
        if 1 <= int(low) <= int(high) <= MAX_PORT:
            ports.append((int(low), int(high)))
    return ports


def guarded_frontends(config: str) -> list[GuardedFrontend]:
    lines = config.split("\n")
    guarded: list[GuardedFrontend] = []
    for block in _blocks(lines):
        if block.kind != FRONTEND:
            continue
        backend: Optional[str] = None
        ports: list[PortRange] = []
        for index in range(block.start + 1, block.end):
            words = _words(lines[index])
            if len(words) < 2:
                continue
            if words[0] == "use_backend" and words[1].startswith(MIRROR_PREFIX):
                backend = words[1].removeprefix(MIRROR_PREFIX)
            elif words[0] == "bind" and ACCEPT_PROXY not in words[2:]:
                ports.extend(_bind_ports(words[1]))
        if backend is not None:
            guarded.append(GuardedFrontend(block.name, backend, tuple(dict.fromkeys(ports))))
    return guarded
