"""Запасные строки автоотключения: какие нужны, как их поставить и убрать.

Состоянием, замком и файлом владеет `Quarantine` (haproxy_quarantine.py); здесь —
решение по срезу `show stat` и команды admin-сокета для запасных строк.
"""

import logging
from dataclasses import dataclass, field
from typing import Callable, Collection, Mapping, Optional, Sequence

from app.services.haproxy_down_counter import RowKey, Target
from app.services.haproxy_reserve_rows import (
    AddFailure,
    add_failure,
    add_server_command,
    effective_options,
    has_check,
    parse_reserve_row,
    reserve_row_name,
    reserve_rows,
)
from app.services.haproxy_server_rows import DELETED_REPLY, in_maintenance
from app.services.loss_probe import parse_addr

logger = logging.getLogger(__name__)

# Правило, адрес назначения и выходной адрес релея
RefusalKey = tuple[str, Target, str]


@dataclass(frozen=True)
class ReserveRow:
    backend: str
    server: str
    exit_ip: str


@dataclass(frozen=True)
class ReserveSkipped:
    backend: str
    reason: AddFailure


@dataclass(frozen=True)
class Wish:
    target: Target
    exit_ip: str
    # Основная строка из среза show stat: её имя, адрес и вес повторяет запасная
    main: dict

    def refusal_key(self, backend: str) -> RefusalKey:
        return backend, self.target, self.exit_ip


@dataclass(frozen=True)
class WantedRows:
    # Ключ — правило и имя запасной строки
    rows: dict[RowKey, Wish]
    # None — адреса ноды в этом проходе не прочитались
    local_ips: Optional[frozenset[str]]
    # Запасные строки среза, которые этот проход уберёт: клиентов правила они уже не прикрывают
    withdrawn: frozenset[RowKey]
    # Все запасные строки среза (reserve_rows): сервер конфига с похожим именем сюда не входит
    reserve: frozenset[RowKey]
    # Конфиг с диска на этот проход: читается не больше раза и только когда нужен
    config: Callable[[], str]
    # Строки, убранные из конфига наверняка: их нет в этом файле, и HAProxy работает ровно с ним
    removed: Callable[[], frozenset[RowKey]]


@dataclass(frozen=True)
class _Refusal:
    reason: AddFailure
    # Ответ HAProxy или почему нода не попробовала — для журнала
    detail: str


@dataclass
class Placement:
    rows: dict[Target, list[ReserveRow]] = field(default_factory=dict)
    skipped: dict[Target, list[ReserveSkipped]] = field(default_factory=dict)
    # Запасные строки в работе после прохода: их адрес и выходной адрес релея
    in_work: dict[RowKey, tuple[Target, str]] = field(default_factory=dict)
    # Отказы, которые круг раз в 5 с не повторяет
    refused: dict[RefusalKey, AddFailure] = field(default_factory=dict)
    # Зарегистрированы в этом проходе: в срезе show stat, прочитанном до команд, их нет
    added: list[RowKey] = field(default_factory=list)
    # Имя занято строкой на прежнем адресе основной: новая ставится, когда retire() её уберёт
    blocked: dict[RowKey, Wish] = field(default_factory=dict)

    def keep(self, key: RowKey, wish: Wish) -> None:
        self.in_work[key] = (wish.target, wish.exit_ip)
        self.rows.setdefault(wish.target, []).append(ReserveRow(key[0], key[1], wish.exit_ip))

    def skip(self, key: RowKey, wish: Wish, reason: AddFailure) -> None:
        self.skipped.setdefault(wish.target, []).append(ReserveSkipped(key[0], reason))

    def refuse(self, key: RowKey, wish: Wish, reason: AddFailure) -> None:
        self.skip(key, wish, reason)
        self.refused[wish.refusal_key(key[0])] = reason


def _in_work(row: Optional[dict]) -> bool:
    return row is not None and not in_maintenance(row)


def _stale(row: Optional[dict], wish: Wish) -> bool:
    """Основная ушла на другой адрес (сервер задан доменом): запасная ведёт на прежний."""
    return row is not None and row.get("addr") != wish.main.get("addr")


class ReserveRows:
    def __init__(
        self,
        reply: Callable[[str], str],
        command: Callable[[str], Optional[str]],
        local_ips: Callable[[], Collection[str]],
    ):
        self._reply = reply
        self._command = command
        self._local_ips = local_ips
        self._local_ips_failing = False

    def wanted(self, live: Mapping[RowKey, dict], exits: Mapping[Target, str], owned: Collection[RowKey],
               config: Callable[[], str], removed: Callable[[], frozenset[RowKey]]) -> WantedRows:
        """По запасной строке на правило каждого адреса из `exits`. Основная — первая
        строка адреса, которую не выключил человек (обслуживание из `owned` наше) и которая
        наверняка не убрана из конфига (`removed`): такой сервер доживает соединения, и его
        запасная строка снимается. Файл без сервера, пока загруженный конфиг неизвестен, может
        оказаться откатываемым применением — снятая строка оборвала бы сессии зря."""
        reserve = reserve_rows(live, config)
        rows: dict[RowKey, Wish] = {}
        covered: set[tuple[str, Target]] = set()
        for (backend, name), row in live.items():
            target = parse_addr(row.get("addr") or "")
            if target not in exits or (backend, name) in reserve or (backend, target) in covered:
                continue
            if in_maintenance(row) and (backend, name) not in owned:
                continue
            key = (backend, reserve_row_name(name, exits[target]))
            # Есть запасная строка — конфиг уже прочитан (reserve_rows). Нет — новую не поставит _attempt:
            # так круг без запасных строк конфиг по-прежнему не читает
            if key in reserve and in_maintenance(row) and (backend, name) in removed():
                continue
            covered.add((backend, target))
            rows[key] = Wish(target, exits[target], row)
        local_ips = self._read_local_ips() if rows else frozenset()
        # Адреса не прочитались — нужные строки остаются как есть, из какого бы адреса ни шли
        staying = {key for key, wish in rows.items()
                   if local_ips is None or (wish.exit_ip in local_ips and not _stale(live.get(key), wish))}
        withdrawn = frozenset(key for key in reserve if key not in staying)
        return WantedRows(rows, local_ips, withdrawn, reserve, config, removed)

    def _read_local_ips(self) -> Optional[frozenset[str]]:
        """Пустой список — тоже сбой чтения: сборщик глотает ошибку /proc/net/dev и отдаёт [],
        а у релея, которому панель назвала запасной адрес, свой адрес есть всегда."""
        try:
            local_ips = frozenset(self._local_ips())
        except OSError as e:
            return self._unreadable(str(e))
        if not local_ips:
            return self._unreadable("no addresses were read")
        self._local_ips_failing = False
        return local_ips

    def _unreadable(self, problem: str) -> None:
        if not self._local_ips_failing:
            logger.warning("Quarantine: local addresses are unreadable, reserve rows are kept as they are: %s", problem)
        self._local_ips_failing = True

    def place(self, live: Mapping[RowKey, dict], wanted: WantedRows,
              refused: Mapping[RefusalKey, AddFailure], retry: bool) -> Placement:
        """Запасные строки — до того, как основные уйдут в обслуживание. Отказ HAProxy
        повторяет только новый запрос панели (`retry`), а не круг раз в 5 с: ответ
        не изменится, пока не изменится конфиг, а панель узнает причину и так."""
        placement = Placement()
        for key, wish in wanted.rows.items():
            row = live.get(key)
            known = refused.get(wish.refusal_key(key[0]))
            if row is not None and key not in wanted.reserve:
                # Имя занял сервер из конфига: своей строки под ним не поставить, а его не трогаем
                placement.skip(key, wish, AddFailure.ERROR)
            elif wanted.local_ips is None:
                # Сбой чтения адресов — не повод снимать работающую строку; новая подождёт круга
                if _in_work(row):
                    placement.keep(key, wish)
                else:
                    placement.skip(key, wish, AddFailure.ERROR)
            elif wish.exit_ip not in wanted.local_ips:
                placement.skip(key, wish, AddFailure.NO_ADDRESS)
            elif _stale(row, wish):
                placement.blocked[key] = wish
            elif _in_work(row):
                placement.keep(key, wish)
            elif known is not None and not retry:
                placement.refuse(key, wish, known)
            else:
                # Конфиг с диска нужен только для add server — после reload, а не каждый круг
                self._attempt(key, wish, row, wanted, placement, known)
        return placement

    def place_blocked(self, placement: Placement, retired: Collection[RowKey], wanted: WantedRows) -> None:
        """Строки, чьё имя занимала строка на прежнем адресе основной, — после её уборки."""
        for key, wish in placement.blocked.items():
            if key in retired:
                # Прежнюю ещё держат соединения: имя освободится в одном из следующих кругов
                placement.skip(key, wish, AddFailure.ERROR)
            else:
                self._attempt(key, wish, None, wanted, placement, None)

    def _attempt(self, key: RowKey, wish: Wish, row: Optional[dict], wanted: WantedRows,
                 placement: Placement, known: Optional[AddFailure]) -> None:
        # Сервер убран из конфига и доживает в обслуживании: запасная строка ему не ставится. Конфиг
        # здесь читается и так: строка есть — его прочитал reserve_rows, нет — add server берёт из него опции
        if (key[0], wish.main["name"]) in wanted.removed():
            return
        refusal = self._set_up(key, wish, row, wanted.config, placement.added)
        if refusal is None:
            placement.keep(key, wish)
            return
        if known is None:
            logger.warning("Quarantine: reserve row %s/%s is not set up (%s): %s",
                           key[0], key[1], refusal.reason.value, refusal.detail)
        placement.refuse(key, wish, refusal.reason)

    def _set_up(self, key: RowKey, wish: Wish, row: Optional[dict], config: Callable[[], str],
                added: list[RowKey]) -> Optional[_Refusal]:
        backend, server = key
        if row is None:
            refusal = self._add(key, wish, config(), added)
            if refusal is not None:
                return refusal
        # Вес — как у основной сейчас, а не из конфига: веса по нагрузке ставятся ей через сокет
        for command in (f"set server {backend}/{server} weight {wish.main.get('weight') or 0}",
                        f"set server {backend}/{server} state ready"):
            error = self._command(command)
            if error is not None:
                return _Refusal(AddFailure.ERROR, error)
        return None

    def _add(self, key: RowKey, wish: Wish, config: str, added: list[RowKey]) -> Optional[_Refusal]:
        backend, server = key
        main = wish.main["name"]
        options = effective_options(config, backend, main)
        if options is None:
            return _Refusal(AddFailure.ERROR, f"{backend}/{main} is not in the config on disk")
        reply = self._reply(add_server_command(backend, main, wish.main["addr"], options, wish.exit_ip))
        reason = add_failure(reply)
        if reason is not None:
            return _Refusal(reason, reply)
        added.append(key)
        # Добавленная строка встаёт без проверок, даже если в команде есть check
        error = self._command(f"enable health {backend}/{server}") if has_check(options) else None
        return None if error is None else _Refusal(AddFailure.ERROR, error)

    def retire(self, live: Mapping[RowKey, dict], reserve: Collection[RowKey], keep: Collection[RowKey],
               added: Sequence[RowKey], still_out: Collection[RowKey], drop_sessions: bool) -> set[RowKey]:
        """Запасные строки не в работе — в том числе чужие состоянию (файл потерян) и те,
        чья основная пропала или ушла на другой адрес, — в обслуживание и del server.
        `reserve` — запасные строки среза, `still_out` — основные строки, выведенные после
        этого прохода. Возвращает строки, на которых ещё живут соединения: их удаляет
        следующий круг."""
        retired: set[RowKey] = set()
        for key in [key for key in live if key in reserve] + list(added):
            if key in keep:
                continue
            row = live.get(key)
            # Строка, добавленная в этом проходе, ещё в обслуживании
            if row is not None and not in_maintenance(row):
                self._switch_off(key, still_out, drop_sessions)
            if DELETED_REPLY not in self._reply(f"del server {key[0]}/{key[1]}"):
                retired.add(key)
        return retired

    def _switch_off(self, key: RowKey, still_out: Collection[RowKey], drop_sessions: bool) -> None:
        backend, server = key
        if self._command(f"set server {backend}/{server} state maint") is not None:
            return
        # Основная остаётся выведенной, а этот путь панель сменила или убрала — клиенты
        # переподключатся по новому. Вернувшемуся серверу соединения доживают сами
        main = parse_reserve_row(server)
        if drop_sessions and main is not None and (backend, main[0]) in still_out:
            self._command(f"shutdown sessions server {backend}/{server}")
