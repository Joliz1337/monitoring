"""Строки серверов в срезе show stat: какие в обслуживании и какие доживают после удаления из конфига.

Чистые функции без ввода-вывода. Их делят автоотключение, правка через сокет, круг удаления строк
и слежение за потерями, поэтому сервисов модуль не импортирует: иначе импорты замкнулись бы в круг.
"""

from typing import Iterable

from app.services.haproxy_config_lines import SERVER_SECTIONS, RowKey, parse_sections, server_lines, template_rows
from app.services.haproxy_reserve_rows import reserve_rows

MAINT_STATUS = "MAINT"
DELETED_REPLY = "Server deleted."


def in_maintenance(row: dict) -> bool:
    return (row.get("status") or "").startswith(MAINT_STATUS)


def draining_rows(proxies: Iterable[dict], config: str) -> frozenset[RowKey]:
    """Строки, которые доживают после удаления из конфига: в обслуживании, их правило в `config`
    есть, а их самих нет — ни строкой server, ни шаблоном server-template, — и это не запасная
    строка автоотключения. Правила, которого в конфиге нет, это не касается: целиком правило
    убирает только reload, и его строки он уносит сам."""
    stopped = [(proxy["name"], row["name"]) for proxy in proxies for row in proxy.get("servers") or []
               if in_maintenance(row)]
    if not stopped:
        return frozenset()
    rules = {section.name for section in parse_sections(config) if section.kind in SERVER_SECTIONS}
    configured = server_lines(config)
    unlisted = [row for row in stopped if row[0] in rules and row not in configured]
    if not unlisted:
        return frozenset()
    removed = set(unlisted) - template_rows(config, unlisted)
    return frozenset(removed - reserve_rows(removed, lambda: config))
