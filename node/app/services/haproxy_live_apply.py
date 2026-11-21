"""Что из правки конфига HAProxy можно применить через админ-сокет, без reload, и само применение.

Ошибиться можно только в одну сторону: вернуть план, когда конфиги различаются в том, что сокет
выразить не умеет, — тогда HAProxy работал бы не по файлу на диске. Отказ (нужен reload) всегда
безопасен, поэтому любое сомнение решается им. Так же и применение: не сошлось — причина отказа,
и вызывающий делает reload по уже записанному и проверенному файлу. Причина отказа — фраза из
ReloadReason: нода называет её в ответе панели, чтобы массовые reload было чем объяснить.
"""

import ipaddress
import re
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Mapping, Optional

from .haproxy_config_lines import DEFAULTS_SECTION, TEMPLATE_KEYWORD, RowKey, Section, ServerLine, parse_sections
from .haproxy_reserve_rows import REGISTERED_REPLY, has_check, parse_reserve_row
from .haproxy_server_rows import in_maintenance
from .loss_probe import parse_addr

# Команды сокета проверены на стенде с HAProxy 2.8 и 3.0; более старые идут через reload
LIVE_MIN_HAPROXY = (2, 8)
# слово → сколько значений за ним идёт; только то, что `add server` принимает на лету
ADDABLE_OPTIONS: Mapping[str, int] = {
    "weight": 1, "maxconn": 1, "check": 0, "inter": 1, "fall": 1, "rise": 1,
    "send-proxy": 0, "send-proxy-v2": 0, "backup": 0, "slowstart": 1, "cookie": 1, "source": 1,
}
STATIC_ROUND_ROBIN = "static-rr"
STATIC_BALANCE = frozenset({STATIC_ROUND_ROBIN, "source", "uri", "hdr", "url_param", "rdp-cookie", "hash"})
# `hash-type consistent` делает динамическими хеш-алгоритмы; static-rr от него не зависит
HASH_BALANCE = STATIC_BALANCE - {STATIC_ROUND_ROBIN}
ORDERED_BALANCE = "first"
BALANCE_KEYWORD = "balance"
HASH_TYPE_KEYWORD = "hash-type"
CONSISTENT_HASH = "consistent"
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


@dataclass(frozen=True)
class LiveRefusal:
    """Почему правка идёт через reload. touched — в HAProxy могла уйти хоть одна команда сокета:
    тогда без reload он работает не с файлом на диске."""
    reason: str
    touched: bool = False


class ReloadReason(str, Enum):
    """Почему правка идёт через reload; {rule}, {server} и {section} — имена из конфига."""
    SECTIONS = "sections added or removed"
    OUTSIDE_SERVERS = "{section} changed outside server lines"
    PREPROCESSOR = "preprocessor directives in the config"
    SERVER_OPTIONS = "options of {rule}/{server} changed"
    NOT_NUMERIC = "{rule}/{server}: address is not numeric"
    NOT_ADDABLE = "new {rule}/{server} has options add server does not take"
    STATIC_RULE = "new {rule}/{server} in a rule balanced statically or by first"
    NAMED_DEFAULTS = "new {rule}/{server} under named defaults"
    SERVER_ORDER = "order of servers changed in {rule}, where it matters"
    ORDERED_TEMPLATE = "server-template in {rule}, where server order matters"
    RANGE_TEMPLATE = "server lines changed in {rule} with a range server-template"
    RESERVE_NAME = "removed {rule}/{server} is named like a reserve row"
    LOADED_UNKNOWN = "loaded config unknown"
    HAPROXY_STOPPED = "HAProxy not running"
    VERSION_UNKNOWN = "HAProxy version unknown"
    OLD_HAPROXY = "HAProxy older than {version}"
    SOCKET_REFUSED = "live apply refused: {detail}"

    def refusal(self, **names: str) -> LiveRefusal:
        return LiveRefusal(self.value.format(**names))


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
            return ipaddress.IPv6Address(match["v6"]).compressed, port
        return str(ipaddress.IPv4Address(match["v4"])), port
    except ValueError:
        return None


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
    # скелет ведущей секции — строки до первого заголовка, у неё самой заголовка нет (она может и не быть пустой)
    return bool(section.skeleton) and NAMED_DEFAULTS_KEYWORD in section.skeleton[0].split()[2:]


def _under_named_defaults(section: Section, defaults: Optional[Section]) -> bool:
    return _has_named_defaults_header(section) or (defaults is not None and _has_named_defaults_header(defaults))


def _is_order_sensitive(section: Section, defaults: Optional[Section]) -> bool:
    """HAProxy нумерует серверы по порядку строк: `first` и статические алгоритмы привязаны к нему,
    а строка, добавленная на лету, всегда получает последний номер. Цепочки именованных defaults
    не разбираем: алгоритм правила с `from` (своим или в ближайшем defaults) неизвестен,
    считаем его таким же."""
    if _under_named_defaults(section, defaults):
        return True
    balance = _inherited_directive(BALANCE_KEYWORD, section, defaults)
    if not balance:
        return False
    algorithm = balance[0].split("(", 1)[0]
    if algorithm == ORDERED_BALANCE:
        return True
    hash_type = _inherited_directive(HASH_TYPE_KEYWORD, section, defaults)
    consistent = bool(hash_type) and hash_type[0] == CONSISTENT_HASH
    if algorithm == STATIC_ROUND_ROBIN:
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


def _new_row(section: Section, name: str, line: ServerLine, defaults: Optional[Section],
             order_sensitive: bool) -> NewRow | LiveRefusal:
    names = {"rule": section.name, "server": name}
    if order_sensitive:
        reason = ReloadReason.NAMED_DEFAULTS if _under_named_defaults(section, defaults) else ReloadReason.STATIC_RULE
        return reason.refusal(**names)
    if _parse_numeric_address(line.address) is None:
        return ReloadReason.NOT_NUMERIC.refusal(**names)
    if not _options_are_addable(line.options):
        return ReloadReason.NOT_ADDABLE.refusal(**names)
    return NewRow(section.name, name, line)


def _same_address(old: str, new: str) -> bool:
    if old == new:
        return True
    parsed = _parse_numeric_address(old)
    return parsed is not None and parsed == _parse_numeric_address(new)


def _readdress(backend: str, name: str, old: ServerLine, new: ServerLine) -> Readdress | LiveRefusal:
    new_address = _parse_numeric_address(new.address)
    if _parse_numeric_address(old.address) is None or new_address is None:
        return ReloadReason.NOT_NUMERIC.refusal(rule=backend, server=name)
    return Readdress(backend, name, *new_address)


def _keeps_relative_order(old: Section, new: Section) -> bool:
    return ([name for name in old.servers if name in new.servers]
            == [name for name in new.servers if name in old.servers])


def _has_template(section: Section) -> bool:
    return any(line.split()[0] == TEMPLATE_KEYWORD for line in section.skeleton[1:])


def _has_range_template(section: Section) -> bool:
    return any(not template.counted for template in section.templates)


def _plan_section(old: Section, new: Section, defaults: Optional[Section]) -> LivePlan | LiveRefusal:
    part = _plan_servers(old, new, defaults)
    if isinstance(part, LiveRefusal) or not (_has_range_template(old) or _has_range_template(new)):
        return part
    # Доживающую строку правила с шаблоном-диапазоном никто не отличит от слота шаблона: автоотключение
    # вернуло бы её в работу, поэтому любая правка строк server такого правила, даже порядка, — reload
    if part.is_empty and list(old.servers) == list(new.servers):
        return part
    return ReloadReason.RANGE_TEMPLATE.refusal(rule=new.name)


def _plan_servers(old: Section, new: Section, defaults: Optional[Section]) -> LivePlan | LiveRefusal:
    order_sensitive = _is_order_sensitive(new, defaults)
    if order_sensitive and not _keeps_relative_order(old, new):
        return ReloadReason.SERVER_ORDER.refusal(rule=new.name)
    # server-template тоже занимает номера, а порядок строк относительно него здесь не отслеживается
    if order_sensitive and (_has_template(old) or _has_template(new)):
        return ReloadReason.ORDERED_TEMPLATE.refusal(rule=new.name)
    add: list[NewRow] = []
    readdress: list[Readdress] = []
    for name, line in new.servers.items():
        previous = old.servers.get(name)
        if previous is None:
            row = _new_row(new, name, line, defaults, order_sensitive)
            if isinstance(row, LiveRefusal):
                return row
            add.append(row)
        elif previous.options != line.options:
            return ReloadReason.SERVER_OPTIONS.refusal(rule=new.name, server=name)
        elif not _same_address(previous.address, line.address):
            moved = _readdress(new.name, name, previous, line)
            if isinstance(moved, LiveRefusal):
                return moved
            readdress.append(moved)
    remove = tuple((old.name, name) for name in old.servers if name not in new.servers)
    # Сервер конфига с именем по образцу запасной строки, убранный из файла, все части ноды сочли бы
    # запасной строкой автоотключения: доживать в HAProxy ему нельзя
    named = next((name for _rule, name in remove if parse_reserve_row(name) is not None), None)
    if named is not None:
        return ReloadReason.RESERVE_NAME.refusal(rule=old.name, server=named)
    return LivePlan(tuple(add), remove, tuple(readdress))


def _has_named_defaults(sections: list[Section]) -> bool:
    return any(_has_named_defaults_header(section) for section in sections[1:])


def _has_preprocessor_lines(sections: list[Section]) -> bool:
    return any(line.split()[0].startswith(PREPROCESSOR_PREFIX) for section in sections for line in section.skeleton)


def _section_label(section: Section) -> str:
    # У строк до первого заголовка секции ни вида, ни имени нет
    return " ".join(part for part in (section.kind, section.name) if part) or "the lines before the first section"


def live_plan_or_refusal(loaded: str, new: str) -> LivePlan | LiveRefusal:
    """План правки сокетом или причина, по которой нужен reload; конфиги разбираются один раз."""
    if loaded == new:
        return LivePlan()
    old_sections = parse_sections(loaded)
    new_sections = parse_sections(new)
    # Блоки .if/.elif/.else: сервер внутри блока может не попасть в конфиг, а разбор этого не видит
    if _has_preprocessor_lines(old_sections) or _has_preprocessor_lines(new_sections):
        return ReloadReason.PREPROCESSOR.refusal()
    if len(old_sections) != len(new_sections):
        return ReloadReason.SECTIONS.refusal()
    add: list[NewRow] = []
    remove: list[RowKey] = []
    readdress: list[Readdress] = []
    defaults: Optional[Section] = None
    for old_section, new_section in zip(old_sections, new_sections):
        if (old_section.kind, old_section.name, old_section.skeleton) != (
                new_section.kind, new_section.name, new_section.skeleton):
            return ReloadReason.OUTSIDE_SERVERS.refusal(section=_section_label(new_section))
        if new_section.kind == DEFAULTS_SECTION:
            defaults = new_section
        part = _plan_section(old_section, new_section, defaults)
        if isinstance(part, LiveRefusal):
            return part
        add.extend(part.add)
        remove.extend(part.remove)
        readdress.extend(part.readdress)
    # Унаследованные опции нового сервера считаются от ближайшего defaults, а `from <имя>` выбирает другой
    if add and _has_named_defaults(new_sections):
        return ReloadReason.NAMED_DEFAULTS.refusal(rule=add[0].backend, server=add[0].name)
    return LivePlan(tuple(add), tuple(remove), tuple(readdress))


def plan_live_change(loaded: str, new: str) -> Optional[LivePlan]:
    """План правки сокетом или None, если нужен reload."""
    plan = live_plan_or_refusal(loaded, new)
    return plan if isinstance(plan, LivePlan) else None


# Принят ли ответ на команду. None — у set server addr: он отвечает текстом и на успех, итог
# проверит сверка по show stat. Остальные команды, кроме add server, на успех молчат
ReplyCheck = Optional[Callable[[str], bool]]


def _registered(reply: str) -> bool:
    return REGISTERED_REPLY in reply


def _silent(reply: str) -> bool:
    return not reply.strip()


def _target(backend: str, name: str) -> str:
    return f"{backend}/{name}"


def _steps(plan: LivePlan) -> list[tuple[str, ReplyCheck]]:
    # Смена адреса не трогает состояние: строка в maint (автоотключение, человек) там и остаётся
    steps: list[tuple[str, ReplyCheck]] = [
        (f"set server {_target(move.backend, move.name)} addr {move.ip} port {move.port}", None)
        for move in plan.readdress
    ]
    for row in plan.add:
        target = _target(row.backend, row.name)
        # default-server на добавленную строку не действует, поэтому унаследованные опции — в команде
        steps.append((" ".join(["add server", target, row.line.address, *row.line.options]), _registered))
        # Добавленная строка встаёт без проверок, даже если в команде есть check
        if has_check(row.line.options):
            steps.append((f"enable health {target}", _silent))
        steps.append((f"set server {target} state ready", _silent))
    steps.extend((f"set server {_target(*key)} state maint", _silent) for key in plan.remove)
    return steps


def _live_rows(proxies: list[dict]) -> dict[RowKey, dict]:
    return {(proxy["name"], row["name"]): row for proxy in proxies for row in proxy["servers"]}


def _mismatch(plan: LivePlan, live: Mapping[RowKey, dict]) -> Optional[str]:
    for move in plan.readdress:
        row = live.get((move.backend, move.name))
        shown = row.get("addr") if row else None
        # HAProxy печатает IPv6 по-своему ([2001:db8::1]:443), сравниваются адрес и порт, а не текст
        if parse_addr(shown or "") != (str(ipaddress.ip_address(move.ip)), move.port):
            return (f"show stat: {_target(move.backend, move.name)} is at {shown or 'no such row'}, "
                    f"expected {move.ip} port {move.port}")
    for new in plan.add:
        row = live.get((new.backend, new.name))
        if row is None:
            return f"show stat: added {_target(new.backend, new.name)} is missing"
        status = row.get("status") or ""
        # Строку CSV, обрезанную лимитом ответа сокета, видно по пустому статусу или пустому addr:
        # колонка addr идёт после status, без неё статус мог оборваться посреди слова («MAI»)
        if not status or not row.get("addr") or in_maintenance(row):
            return f"show stat: added {_target(new.backend, new.name)} is not in work ({status or 'no status'})"
    for key in plan.remove:
        row = live.get(key)
        if row is not None and not in_maintenance(row):
            return f"show stat: removed {_target(*key)} is still {row['status']}"
    return None


def apply_live(plan: LivePlan, run_command: Callable[[str], str],
               read_proxies: Callable[[], list[dict]]) -> Optional[LiveRefusal]:
    """Выполняет план через админ-сокет и сверяет итог по свежему show stat.

    None — применено; иначе причина отказа с командой или строкой, на которой не сошлось. После
    первого сбоя команды не идут: вызывающий всё равно делает reload, и тот приведёт HAProxy к файлу."""
    if plan.is_empty:
        return None
    for sent, (command, accepted) in enumerate(_steps(plan)):
        try:
            reply = run_command(command)
        except OSError as e:
            # Ответ не пришёл — команда могла и выполниться
            return LiveRefusal(f"{command}: stats socket failed: {e}", touched=True)
        if accepted is not None and not accepted(reply):
            # Отказанную команду HAProxy не выполнил: в нём только то, что прошло до неё
            return LiveRefusal(f"{command}: HAProxy answered {reply.strip()!r}", touched=sent > 0)
    try:
        proxies = read_proxies()
    except OSError as e:
        return LiveRefusal(f"show stat after the changes: stats socket failed: {e}", touched=True)
    mismatch = _mismatch(plan, _live_rows(proxies))
    return None if mismatch is None else LiveRefusal(mismatch, touched=True)
