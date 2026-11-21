"""Разбор конфига HAProxy на секции и строки серверов, без ввода-вывода.

«Скелет» секции — все её строки, кроме строк `server` правил (backend/listen): по нему нода
решает, совпадает ли загруженный конфиг с новым по смыслу, а строки серверов сравнивает отдельно.
"""

from dataclasses import dataclass, field
from typing import Mapping, Optional

from .haproxy_down_counter import RowKey
from .haproxy_traffic_watch import CONFIG_SECTIONS

__all__ = [
    "RowKey", "ServerLine", "Section", "Template", "parse_sections", "server_lines", "template_lines",
    "template_member", "template_has_server",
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
class Template:
    """Строка server-template: HAProxy создаёт по ней серверы `<префикс><номер>`."""
    prefix: str
    count: str
    line: ServerLine

    def creates(self, server: str) -> bool:
        return template_has_server(self.prefix, self.count, server)


@dataclass(frozen=True)
class Section:
    kind: str
    name: str
    skeleton: tuple[str, ...]
    servers: Mapping[str, ServerLine]
    templates: tuple[Template, ...] = ()

    def template_of(self, server: str) -> Optional[Template]:
        """Шаблон секции, по которому HAProxy создаёт сервер `server`; нет такого — None."""
        return next((template for template in self.templates if template.creates(server)), None)


@dataclass
class _SectionBuilder:
    kind: str
    name: str
    skeleton: list[str] = field(default_factory=list)
    servers: dict[str, ServerLine] = field(default_factory=dict)
    templates: list[Template] = field(default_factory=list)

    def build(self) -> Section:
        return Section(self.kind, self.name, tuple(self.skeleton), self.servers, tuple(self.templates))


def _is_opaque(text: str) -> bool:
    return any(char in OPAQUE_MARKS or not (" " <= char <= "~" or char == TAB) for char in text)


def template_has_server(prefix: str, count: str, server: str) -> bool:
    number = server[len(prefix):]
    return (server.startswith(prefix) and count.isdigit() and number.isdigit()
            and 1 <= int(number) <= int(count))


def parse_sections(config: str) -> list[Section]:
    """Секции по порядку; строки server-template — в секции своего правила."""
    builders = [_SectionBuilder("", "")]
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
            current.templates.append(Template(words[1], words[2],
                                              ServerLine(words[3], tuple(words[4:]), tuple(inherited))))
        current.skeleton.append(kept)
    return [builder.build() for builder in builders]


def server_lines(config: str) -> dict[RowKey, ServerLine]:
    lines: dict[RowKey, ServerLine] = {}
    for section in parse_sections(config):
        for name, line in section.servers.items():
            lines.setdefault((section.name, name), line)
    return lines


def template_lines(config: str) -> dict[RowKey, ServerLine]:
    lines: dict[RowKey, ServerLine] = {}
    for section in parse_sections(config):
        for template in section.templates:
            lines.setdefault((section.name, template.prefix), template.line)
    return lines


def template_member(config: str, rule: str, server: str) -> Optional[ServerLine]:
    """Строка server-template, по которой HAProxy создаёт сервер `<префикс><n>`; нет такой — None."""
    for section in parse_sections(config):
        template = section.template_of(server) if section.name == rule else None
        if template is not None:
            return template.line
    return None
