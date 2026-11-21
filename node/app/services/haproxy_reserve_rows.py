"""Имя запасной строки HAProxy, команда `add server` для неё и какие строки — запасные.

Когда backend-сервер перестаёт отвечать с обычного адреса релея, нода добавляет
через админ-сокет вторую строку с тем же адресом и другим `source`. Здесь только
чистые функции: разбор конфига и сборка текста команды, без ввода-вывода; конфиг
читает вызывающий. Что строка запасная, все части ноды узнают у `reserve_rows()`.
"""

import ipaddress
from enum import Enum
from typing import Callable, Collection, Iterable, Optional, Sequence

from .haproxy_down_counter import RowKey
from .haproxy_traffic_watch import CONFIG_SECTIONS

RESERVE_MARK = "_rsv_"
SERVER_SECTIONS = ("backend", "listen")
REGISTERED_REPLY = "New server registered."

# Опции, которые динамическая строка не принимает или которые принадлежат только основной строке
DROPPED_WITH_VALUE = frozenset({
    "resolvers", "resolve-prefer", "resolve-opts", "resolve-net", "init-addr", "track", "id",
})
DROPPED_FLAGS = frozenset({"disabled", "enabled"})
SOURCE_OPTION = "source"
SOURCE_EXTRAS = frozenset({"usesrc", "interface"})
COOKIE_OPTION = "cookie"
CHECK_OPTION = "check"


class AddFailure(str, Enum):
    NO_ADDRESS = "no_address"
    STATIC_BALANCE = "static_balance"
    UNSUPPORTED = "unsupported"
    ERROR = "error"


def reserve_row_name(server: str, exit_ip: str) -> str:
    return f"{server}{RESERVE_MARK}{exit_ip}"


def parse_reserve_row(name: str) -> Optional[tuple[str, str]]:
    server, mark, exit_ip = name.rpartition(RESERVE_MARK)
    if not mark or not server:
        return None
    try:
        ipaddress.IPv4Address(exit_ip)
    except ValueError:
        return None
    return server, exit_ip


def _template_has_server(prefix: str, count: str, server: str) -> bool:
    number = server[len(prefix):]
    return (server.startswith(prefix) and count.isdigit() and number.isdigit()
            and 1 <= int(number) <= int(count))


def _configured_rows(config: str, rows: Collection[RowKey]) -> set[RowKey]:
    """Какие из строк заданы в конфиге на диске — строкой server или шаблоном server-template."""
    names: dict[str, set[str]] = {}
    for backend, server in rows:
        names.setdefault(backend, set()).add(server)
    found: set[RowKey] = set()
    kind = section = ""
    for line in config.splitlines():
        words = line.split("#", 1)[0].split()
        if not words:
            continue
        keyword = words[0]
        if keyword in CONFIG_SECTIONS:
            kind, section = keyword, (words[1] if len(words) > 1 else "")
            continue
        wanted = names.get(section, ()) if kind in SERVER_SECTIONS else ()
        if keyword == "server" and len(words) >= 3 and words[1] in wanted:
            found.add((section, words[1]))
        elif keyword == "server-template" and len(words) >= 4:
            found.update((section, server) for server in wanted if _template_has_server(words[1], words[2], server))
    return found


def reserve_rows(rows: Iterable[RowKey], read_config: Callable[[], str]) -> frozenset[RowKey]:
    """Запасные строки среди строк HAProxy: имя по образцу запасной, а в конфиге на диске такой
    строки нет. Сервер, которого человек так назвал в конфиге, — обычный сервер правила: его не
    снимают как чужую запасную строку и не путают с нашей. Конфиг читается, только если такое имя
    нашлось: у релея без запасных строк его нет ни у одной."""
    named = [row for row in rows if parse_reserve_row(row[1]) is not None]
    if not named:
        return frozenset()
    return frozenset(named) - _configured_rows(read_config(), named)


def effective_options(config: str, backend: str, server: str) -> Optional[list[str]]:
    """Опции строки с учётом default-server: из `defaults` он действует на все секции за ней,
    из backend/listen — только на строки ниже себя. Нет такой строки — None."""
    kind = section = ""
    from_defaults: list[str] = []
    inherited: list[str] = []
    for line in config.splitlines():
        words = line.split("#", 1)[0].split()
        if not words:
            continue
        keyword = words[0]
        if keyword in CONFIG_SECTIONS:
            kind, section = keyword, (words[1] if len(words) > 1 else "")
            if kind == "defaults":
                from_defaults = []
            inherited = list(from_defaults)
        elif keyword == "default-server":
            inherited = inherited + words[1:]
            if kind == "defaults":
                from_defaults = inherited
        elif kind not in SERVER_SECTIONS or section != backend:
            continue
        elif keyword == "server" and len(words) >= 3 and words[1] == server:
            return inherited + words[3:]
        elif (keyword == "server-template" and len(words) >= 4
              and _template_has_server(words[1], words[2], server)):
            return inherited + words[4:]
    return None


def has_check(options: Sequence[str]) -> bool:
    return CHECK_OPTION in options


def add_server_command(backend: str, server: str, addr: str, options: Sequence[str], exit_ip: str) -> str:
    row = reserve_row_name(server, exit_ip)
    kept: list[str] = []
    index = 0
    while index < len(options):
        option = options[index]
        index += 1
        if option in DROPPED_FLAGS:
            continue
        if option in DROPPED_WITH_VALUE:
            index += 1
        elif option == SOURCE_OPTION:
            index += 1
            while index < len(options) and options[index] in SOURCE_EXTRAS:
                index += 2
        elif option == COOKIE_OPTION:
            kept += [option, row]
            index += 1
        else:
            kept.append(option)
    return " ".join(["add server", f"{backend}/{row}", addr, *kept, SOURCE_OPTION, exit_ip])


def add_failure(reply: str) -> Optional[AddFailure]:
    if REGISTERED_REPLY in reply:
        return None
    if "dynamic load balancing" in reply:
        return AddFailure.STATIC_BALANCE
    if "Unknown command" in reply or "experimental" in reply:
        return AddFailure.UNSUPPORTED
    return AddFailure.ERROR
