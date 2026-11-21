"""Разбор конфига HAProxy на секции и строки серверов, без ввода-вывода.

«Скелет» секции — все её строки, кроме строк `server` правил (backend/listen): по нему нода
решает, совпадает ли загруженный конфиг с новым по смыслу, а строки серверов сравнивает отдельно.
"""

from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional

from .haproxy_down_counter import RowKey
from .haproxy_traffic_watch import CONFIG_SECTIONS

__all__ = [
    "RowKey", "ServerLine", "Section", "parse_sections", "server_lines", "template_lines",
    "template_member", "template_rows", "template_has_server",
]

SERVER_SECTIONS = ("backend", "listen")
SERVER_KEYWORD = "server"
TEMPLATE_KEYWORD = "server-template"
DEFAULT_SERVER_KEYWORD = "default-server"
DEFAULTS_SECTION = "defaults"
# server <имя> <адрес> и server-template <префикс> <число> <адрес> — короче это уже не строка сервера
MIN_SERVER_WORDS = 3
MIN_TEMPLATE_WORDS = 4
# Строка с кавычкой, обратной косой чертой или символом вне печатного ASCII не нормализуется:
# `#` и пробелы внутри кавычек значимы, а str.split() считает разделителем NBSP и прочие
# юникод-пробелы, которые HAProxy разделителем не считает. Правка такой строки обязана менять скелет
OPAQUE_MARKS = frozenset('"\'\\')
TAB = "\t"
BLANK_EDGES = " \t\r"


@dataclass(frozen=True)
class ServerLine:
    address: str
    own: tuple[str, ...]
    inherited: tuple[str, ...]

    @property
    def options(self) -> tuple[str, ...]:
        return self.inherited + self.own


@dataclass(frozen=True)
class Section:
    kind: str
    name: str
    skeleton: tuple[str, ...]
    servers: Mapping[str, ServerLine]


@dataclass
class _SectionBuilder:
    kind: str
    name: str
    skeleton: list[str] = field(default_factory=list)
    servers: dict[str, ServerLine] = field(default_factory=dict)

    def build(self) -> Section:
        return Section(self.kind, self.name, tuple(self.skeleton), self.servers)


def _is_opaque(text: str) -> bool:
    return any(char in OPAQUE_MARKS or not (" " <= char <= "~" or char == TAB) for char in text)


def template_has_server(prefix: str, count: str, server: str) -> bool:
    number = server[len(prefix):]
    return (server.startswith(prefix) and count.isdigit() and number.isdigit()
            and 1 <= int(number) <= int(count))


def _parse(config: str) -> tuple[list[Section], list[tuple[str, str, str, ServerLine]]]:
    """Секции по порядку и server-template как (правило, префикс, число, строка)."""
    builders = [_SectionBuilder("", "")]
    templates: list[tuple[str, str, str, ServerLine]] = []
    from_defaults: list[str] = []
    inherited: list[str] = []
    for raw in config.split("\n"):
        text = raw.strip(BLANK_EDGES)
        if not text or text.startswith("#"):
            continue
        words = text.split("#", 1)[0].split()
        if not words:
            continue
        opaque = _is_opaque(text)
        kept = text if opaque else " ".join(words)
        keyword = words[0]
        current = builders[-1]
        if keyword in CONFIG_SECTIONS:
            builders.append(_SectionBuilder(keyword, words[1] if len(words) > 1 else "", [kept]))
            if keyword == DEFAULTS_SECTION:
                from_defaults = []
            inherited = list(from_defaults)
            continue
        if keyword == DEFAULT_SERVER_KEYWORD:
            inherited = inherited + words[1:]
            if current.kind == DEFAULTS_SECTION:
                from_defaults = inherited
        elif current.kind in SERVER_SECTIONS and keyword == SERVER_KEYWORD and len(words) >= MIN_SERVER_WORDS:
            # Повторное имя в секции: первая строка остаётся в servers, повтор виден в скелете
            if opaque or words[1] in current.servers:
                current.skeleton.append(kept)
            current.servers.setdefault(words[1], ServerLine(words[2], tuple(words[3:]), tuple(inherited)))
            continue
        elif current.kind in SERVER_SECTIONS and keyword == TEMPLATE_KEYWORD and len(words) >= MIN_TEMPLATE_WORDS:
            templates.append((current.name, words[1], words[2],
                              ServerLine(words[3], tuple(words[4:]), tuple(inherited))))
        current.skeleton.append(kept)
    return [builder.build() for builder in builders], templates


def parse_sections(config: str) -> list[Section]:
    return _parse(config)[0]


def server_lines(config: str) -> dict[RowKey, ServerLine]:
    lines: dict[RowKey, ServerLine] = {}
    for section in parse_sections(config):
        for name, line in section.servers.items():
            lines.setdefault((section.name, name), line)
    return lines


def template_lines(config: str) -> dict[RowKey, ServerLine]:
    lines: dict[RowKey, ServerLine] = {}
    for rule, prefix, _count, line in _parse(config)[1]:
        lines.setdefault((rule, prefix), line)
    return lines


def template_member(config: str, rule: str, server: str) -> Optional[ServerLine]:
    """Строка server-template, по которой HAProxy создаёт сервер `<префикс><n>`; нет такой — None."""
    for template_rule, prefix, count, line in _parse(config)[1]:
        if template_rule == rule and template_has_server(prefix, count, server):
            return line
    return None


def template_rows(config: str, rows: Iterable[RowKey]) -> frozenset[RowKey]:
    """Какие из строк HAProxy создаёт по server-template своего правила; конфиг разбирается один раз."""
    templates = _parse(config)[1]
    return frozenset(
        (rule, server) for rule, server in rows
        if any(template_rule == rule and template_has_server(prefix, count, server)
               for template_rule, prefix, count, _line in templates)
    )
