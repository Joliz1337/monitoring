"""Что из правки конфига HAProxy можно применить через админ-сокет, без reload.

Ошибиться можно только в одну сторону: вернуть план, когда конфиги различаются в том, что сокет
выразить не умеет, — тогда HAProxy работал бы не по файлу на диске. `None` (нужен reload) всегда
безопасен, поэтому любое сомнение решается им.
"""

import ipaddress
import re
from dataclasses import dataclass
from typing import Mapping, Optional

from .haproxy_config_lines import DEFAULTS_SECTION, RowKey, Section, ServerLine, parse_sections

# слово → сколько значений за ним идёт; только то, что `add server` принимает на лету
ADDABLE_OPTIONS: Mapping[str, int] = {
    "weight": 1, "maxconn": 1, "check": 0, "inter": 1, "fall": 1, "rise": 1,
    "send-proxy": 0, "send-proxy-v2": 0, "backup": 0, "slowstart": 1, "cookie": 1, "source": 1,
}
STATIC_BALANCE = frozenset({"static-rr", "source", "uri", "hdr", "url_param", "rdp-cookie", "hash"})
# `hash-type consistent` делает динамическими хеш-алгоритмы; static-rr от него не зависит
HASH_BALANCE = STATIC_BALANCE - {"static-rr"}
ORDERED_BALANCE = "first"
BALANCE_KEYWORD = "balance"
HASH_TYPE_KEYWORD = "hash-type"
CONSISTENT_HASH = "consistent"
TEMPLATE_KEYWORD = "server-template"
PREPROCESSOR_PREFIX = "."
NAMED_DEFAULTS_KEYWORD = "from"
MAX_PORT = 65535
# <IPv4>:<порт> или [<IPv6>]:<порт>; всё остальное (домен, ipv4@, смещение порта, диапазон) не число
NUMERIC_ADDRESS = re.compile(r"(?:\[(?P<v6>[^\]]+)\]|(?P<v4>[^:\[\]]+)):(?P<port>[0-9]{1,5})")


@dataclass(frozen=True)
class NewRow:
    backend: str
    name: str
    line: ServerLine


@dataclass(frozen=True)
class Readdress:
    backend: str
    name: str
    ip: str
    port: int


@dataclass(frozen=True)
class LivePlan:
    add: tuple[NewRow, ...] = ()
    remove: tuple[RowKey, ...] = ()
    readdress: tuple[Readdress, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (self.add or self.remove or self.readdress)

    def summary(self) -> str:
        parts = []
        if self.add:
            parts.append(f"+{len(self.add)} server{_plural(len(self.add))}")
        if self.remove:
            parts.append(f"-{len(self.remove)} server{_plural(len(self.remove))}")
        if self.readdress:
            count = len(self.readdress)
            parts.append(f"{count} {'address' if count == 1 else 'addresses'} changed")
        return ", ".join(parts) or "no functional changes"


def _plural(count: int) -> str:
    return "" if count == 1 else "s"


def _parse_numeric_address(address: str) -> Optional[tuple[str, int]]:
    match = NUMERIC_ADDRESS.fullmatch(address)
    if match is None:
        return None
    port = int(match["port"])
    if not 1 <= port <= MAX_PORT:
        return None
    try:
        if match["v6"] is not None:
            # зона (%eth0) ipaddress принимает, а HAProxy в адресе сервера — нет
            if "%" in match["v6"]:
                return None
            ipaddress.IPv6Address(match["v6"])
            return match["v6"], port
        ipaddress.IPv4Address(match["v4"])
    except ValueError:
        return None
    return match["v4"], port


def _last_directive(skeleton: tuple[str, ...], keyword: str) -> Optional[tuple[str, ...]]:
    found = None
    for line in skeleton[1:]:
        words = line.split()
        if words and words[0] == keyword:
            found = tuple(words[1:])
    return found


def _inherited_directive(keyword: str, section: Section, defaults: Optional[Section]) -> Optional[tuple[str, ...]]:
    own = _last_directive(section.skeleton, keyword)
    if own is not None or defaults is None:
        return own
    return _last_directive(defaults.skeleton, keyword)


def _has_named_defaults_header(section: Section) -> bool:
    # у ведущей секции (до первого заголовка) заголовка нет
    return bool(section.skeleton) and NAMED_DEFAULTS_KEYWORD in section.skeleton[0].split()[2:]


def _is_order_sensitive(section: Section, defaults: Optional[Section]) -> bool:
    """HAProxy нумерует серверы по порядку строк: `first` и статические алгоритмы привязаны к нему,
    а строка, добавленная на лету, всегда получает последний номер. Цепочки именованных defaults
    не разбираем: алгоритм правила с `from` неизвестен, считаем его таким же."""
    if _has_named_defaults_header(section):
        return True
    balance = _inherited_directive(BALANCE_KEYWORD, section, defaults)
    if not balance:
        return False
    algorithm = balance[0].split("(", 1)[0]
    if algorithm == ORDERED_BALANCE:
        return True
    hash_type = _inherited_directive(HASH_TYPE_KEYWORD, section, defaults)
    consistent = bool(hash_type) and hash_type[0] == CONSISTENT_HASH
    if algorithm == "static-rr":
        return True
    return algorithm in HASH_BALANCE and not consistent


def _options_are_addable(options: tuple[str, ...]) -> bool:
    index = 0
    while index < len(options):
        values = ADDABLE_OPTIONS.get(options[index])
        if values is None or index + values >= len(options):
            return False
        index += 1 + values
    return True


def _new_row(backend: str, name: str, line: ServerLine) -> Optional[NewRow]:
    if _parse_numeric_address(line.address) is None or not _options_are_addable(line.options):
        return None
    return NewRow(backend, name, line)


def _same_address(old: str, new: str) -> bool:
    if old == new:
        return True
    parsed = _parse_numeric_address(old)
    return parsed is not None and parsed == _parse_numeric_address(new)


def _readdress(backend: str, name: str, old: ServerLine, new: ServerLine) -> Optional[Readdress]:
    new_address = _parse_numeric_address(new.address)
    if _parse_numeric_address(old.address) is None or new_address is None:
        return None
    return Readdress(backend, name, *new_address)


def _keeps_relative_order(old: Section, new: Section) -> bool:
    return ([name for name in old.servers if name in new.servers]
            == [name for name in new.servers if name in old.servers])


def _has_template(section: Section) -> bool:
    return any(line.split()[0] == TEMPLATE_KEYWORD for line in section.skeleton[1:])


def _plan_section(old: Section, new: Section, defaults: Optional[Section]) -> Optional[LivePlan]:
    order_sensitive = _is_order_sensitive(new, defaults)
    # server-template тоже занимает номера, а порядок строк относительно него здесь не отслеживается
    if order_sensitive and (not _keeps_relative_order(old, new) or _has_template(old) or _has_template(new)):
        return None
    add: list[NewRow] = []
    readdress: list[Readdress] = []
    for name, line in new.servers.items():
        previous = old.servers.get(name)
        if previous is None:
            row = None if order_sensitive else _new_row(new.name, name, line)
            if row is None:
                return None
            add.append(row)
        elif previous.options != line.options:
            return None
        elif not _same_address(previous.address, line.address):
            moved = _readdress(new.name, name, previous, line)
            if moved is None:
                return None
            readdress.append(moved)
    remove = tuple((old.name, name) for name in old.servers if name not in new.servers)
    return LivePlan(tuple(add), remove, tuple(readdress))


def _has_named_defaults(sections: list[Section]) -> bool:
    return any(_has_named_defaults_header(section) for section in sections[1:])


def _has_preprocessor_lines(sections: list[Section]) -> bool:
    return any(line.split()[0].startswith(PREPROCESSOR_PREFIX) for section in sections for line in section.skeleton)


def plan_live_change(loaded: str, new: str) -> Optional[LivePlan]:
    """План правки сокетом или None, если нужен reload."""
    if loaded == new:
        return LivePlan()
    old_sections = parse_sections(loaded)
    new_sections = parse_sections(new)
    # Блоки .if/.elif/.else: сервер внутри блока может не попасть в конфиг, а разбор этого не видит
    if _has_preprocessor_lines(old_sections) or _has_preprocessor_lines(new_sections):
        return None
    if len(old_sections) != len(new_sections):
        return None
    add: list[NewRow] = []
    remove: list[RowKey] = []
    readdress: list[Readdress] = []
    defaults: Optional[Section] = None
    for old_section, new_section in zip(old_sections, new_sections):
        if (old_section.kind, old_section.name, old_section.skeleton) != (
                new_section.kind, new_section.name, new_section.skeleton):
            return None
        if new_section.kind == DEFAULTS_SECTION:
            defaults = new_section
        part = _plan_section(old_section, new_section, defaults)
        if part is None:
            return None
        add.extend(part.add)
        remove.extend(part.remove)
        readdress.extend(part.readdress)
    # Унаследованные опции нового сервера считаются от ближайшего defaults, а `from <имя>` выбирает другой
    if add and _has_named_defaults(new_sections):
        return None
    return LivePlan(tuple(add), tuple(remove), tuple(readdress))
