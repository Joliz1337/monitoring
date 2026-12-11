"""Строки серверов в срезе show stat: какие в обслуживании и какие доживают после удаления из конфига.

Чистые функции без ввода-вывода. Их делят автоотключение, правка через сокет, круг удаления строк
и слежение за потерями, поэтому сервисов модуль не импортирует: иначе импорты замкнулись бы в круг.
"""

from typing import Iterable, Sequence

from app.services.haproxy_config_lines import SERVER_SECTIONS, RowKey, Section, parse_sections
from app.services.haproxy_reserve_rows import parse_reserve_row

MAINT_STATUS = "MAINT"
DELETED_REPLY = "Server deleted."
# Отказ del server, пока на строке живут соединения: «Server still has connections attached to it, …»
HAS_CONNECTIONS_REPLY = "still has connections attached"


def in_maintenance(row: dict) -> bool:
    return (row.get("status") or "").startswith(MAINT_STATUS)


def _listed(sections: Sequence[Section], server: str) -> bool:
    return any(server in section.servers or section.template_of(server) for section in sections)


def draining_rows(proxies: Iterable[dict], config: str) -> frozenset[RowKey]:
    """Строки, которые доживают после удаления из конфига: в обслуживании, их правило в `config`
    есть, а их самих нет — ни строкой server, ни шаблоном server-template, — и это не запасная
    строка автоотключения. Правила, которого в конфиге нет, это не касается: целиком правило
    убирает только reload, и его строки он уносит сам."""
    stopped = [(proxy["name"], row["name"]) for proxy in proxies for row in proxy.get("servers") or []
               if in_maintenance(row)]
    if not stopped:
        return frozenset()
    rules: dict[str, list[Section]] = {}
    for section in parse_sections(config):
        if section.kind in SERVER_SECTIONS:
            rules.setdefault(section.name, []).append(section)
    # Слот шаблона с диапазоном номеров (`server-template srv 3-5 …`) в обслуживании выглядел бы удалённым,
    # поэтому правило не трогаем. Удаление сервера в таком правиле и так идёт через reload — это вторая линия
    countable = {rule for rule, sections in rules.items()
                 if all(template.counted for section in sections for template in section.templates)}
    # Строки конфига сюда уже не доходят, а сервер конфига с таким именем из HAProxy убирает только reload,
    # поэтому имя запасной строки здесь — всегда запасная строка
    return frozenset(
        (rule, server) for rule, server in stopped
        if rule in countable and not _listed(rules[rule], server) and parse_reserve_row(server) is None
    )
