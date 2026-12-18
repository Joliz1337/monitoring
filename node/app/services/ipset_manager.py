"""IPSet manager for IP/CIDR blocklist management

Works from Docker container by using nsenter to execute commands on host.
Requires container to run with: privileged: true, pid: host

Four block lists (two per direction):
- blocklist_permanent / blocklist_out_permanent: permanent blocks (hash:net)
- blocklist_temp / blocklist_out_temp: temporary blocks with timeout (hash:net)

Two allow lists (one per direction):
- allowlist / allowlist_out: trusted IPs that must always pass (hash:net)

Блокировки действуют на весь сервер, а не только на сам хост: трафик к
опубликованным портам Docker и DNAT-проброс идут через FORWARD и цепочек
INPUT/OUTPUT не видят вовсе.

Incoming (in): mangle/PREROUTING, match src → DROP — до DNAT и до развилки на INPUT
и FORWARD. Режется только то, что начал сам адрес из списка: ответы на запросы
сервера, контейнеров и транзита проходят.
Outgoing (out): filter/OUTPUT (трафик самого хоста) и mangle/FORWARD (транзит),
match dst → DROP.

Белый список исключён внутри каждого DROP-правила, поэтому доверенный IP
проходит, даже если попадает под заблокированный CIDR, и от порядка правил это
не зависит. Отдельный ACCEPT белого списка в позиции 1 цепочек INPUT/OUTPUT
пропускает доверенные адреса мимо UFW.

Закрытый ping — молчаливый DROP входящих echo-request всем, кроме белого списка:
сканер не отличает сервер от выключенного, а панель и соседние ноды пингуют как
раньше. Исключение белого списка — внутри самого правила, поэтому от порядка
правил в INPUT оно не зависит. По IPv6 ping закрыт для всех: белый список — IPv4.

Бан по портам (torrent_port_ban, hash:net,port) — временный бан клиента только
на выбранных портах: на мосту закрывается порт, ведущий на ноду с запретом
торрентов, а остальные порты у клиента работают.
"""

import ipaddress
import json
import logging
import os
import re
import subprocess
import threading
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from app.services.container_detect import running_in_container

logger = logging.getLogger(__name__)

PERSISTENT_FILE = "/var/lib/monitoring/blocklist.json"

# Приватные/служебные диапазоны никогда не попадают в block-сеты: DROP по ним
# убивает loopback, docker-bridge и внутренние сети хостера (инцидент с
# firehol_level1, который включает bogon-диапазоны для бордер-роутеров).
NON_PUBLIC_NETS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
))


# Сеть IPv4: адрес числом и длина префикса
NetworkKey = tuple[int, int]
IPV4_BITS = 32


def _network_key(entry: str) -> Optional[NetworkKey]:
    try:
        network = ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return None
    if network.version != 4:
        return None
    return int(network.network_address), network.prefixlen


def _covered(entry: str, trusted: frozenset[NetworkKey]) -> bool:
    """Лежит ли адрес или сеть целиком в одной из сетей `trusted`. Перебираются надсети записи —
    не больше 33 проверок: проход по белому списку в тысячи записей на каждый адрес занимал секунды."""
    key = _network_key(entry)
    if key is None:
        return False
    address, prefix = key
    for length in range(prefix, -1, -1):
        shift = IPV4_BITS - length
        if ((address >> shift) << shift, length) in trusted:
            return True
    return False


def is_public_range(ip: str) -> bool:
    """True, если IP/CIDR не пересекается с приватными/служебными диапазонами."""
    try:
        net = ipaddress.ip_network(ip, strict=False)
    except ValueError:
        return False
    return not any(net.overlaps(bad) for bad in NON_PUBLIC_NETS)

# Incoming (default)
SET_PERMANENT = "blocklist_permanent"
SET_TEMP = "blocklist_temp"

# Outgoing
SET_OUT_PERMANENT = "blocklist_out_permanent"
SET_OUT_TEMP = "blocklist_out_temp"

# Allow lists (whitelist) — one per direction, always permanent
SET_ALLOW = "allowlist"
SET_ALLOW_OUT = "allowlist_out"

DEFAULT_TIMEOUT = 600  # 10 minutes

# Закрываем только echo-request: остальной ICMP (fragmentation needed и т.п.)
# нужен самой сети — без него PMTU discovery ломается и соединения виснут
PING_RULE_V4 = [
    "INPUT", "-p", "icmp", "--icmp-type", "echo-request",
    "-m", "set", "!", "--match-set", SET_ALLOW, "src", "-j", "DROP",
]
PING_RULE_V6 = ["INPUT", "-p", "ipv6-icmp", "--icmpv6-type", "echo-request", "-j", "DROP"]

SET_PORT_BAN = "torrent_port_ban"
PORT_BAN_PROTOCOLS = ("tcp", "udp")
# Ядро раскладывает диапазон портов на отдельные элементы сета, по одному на порт
# и протокол: 64 порта × tcp/udp дают 128 элементов на IP — maxelem 1 000 000
# хватает на ~7800 одновременно забаненных адресов
MAX_PORT_BAN_PORTS = 64
# raw/PREROUTING видит исходный порт назначения ещё до DNAT, поэтому правило режет
# и локальный HAProxy, и транзитный проброс; белый список исключён в самом правиле
PORT_BAN_RULE = [
    "PREROUTING", "-m", "set", "--match-set", SET_PORT_BAN, "src,dst",
    "-m", "set", "!", "--match-set", SET_ALLOW, "src", "-j", "DROP",
]
_PORT_SPEC_RE = re.compile(r"^(\d{1,5})(?:-(\d{1,5}))?$")

# Пакет идёт от того, кто открыл соединение. Смотрим на направление, а не на
# ESTABLISHED: бан обязан рвать и уже открытые соединения клиента. Вторая строка —
# пакеты вне conntrack (--notrack у SYNPROXY, мусор): направления у них нет.
OPENED_BY_PEER = (
    ("-m", "conntrack", "--ctdir", "ORIGINAL"),
    ("-m", "conntrack", "--ctstate", "INVALID,UNTRACKED"),
)
ANY_PACKET = ((),)

# hooks — (таблица, цепочка), где стоит DROP блок-листа. Входящие: mangle/PREROUTING
# проходит каждый пакет ещё до развилки на INPUT и FORWARD, но уже после conntrack.
# Исходящие: в FORWARD адрес назначения уже после DNAT, а mangle идёт раньше filter,
# где Docker и UFW принимают транзит своими ACCEPT.
# superseded_hooks — где правило ставили агенты 10.36.0–10.36.3: только снимаем.
# legacy_chain — где правило стояло раньше и где остаётся, если хуки недоступны.
_DIR_CONFIG = {
    "in": {
        "match": "src", "perm": SET_PERMANENT, "temp": SET_TEMP,
        "hooks": (("mangle", "PREROUTING"),), "conntrack": OPENED_BY_PEER,
        "superseded_hooks": (("raw", "PREROUTING"),), "legacy_chain": "INPUT",
    },
    "out": {
        "match": "dst", "perm": SET_OUT_PERMANENT, "temp": SET_OUT_TEMP,
        "hooks": (("filter", "OUTPUT"), ("mangle", "FORWARD")), "conntrack": ANY_PACKET,
        "superseded_hooks": (), "legacy_chain": "OUTPUT",
    },
}

# Allow config: chain + match flag + set name per direction
_ALLOW_CONFIG = {
    "in":  {"chain": "INPUT",  "match": "src", "set": SET_ALLOW},
    "out": {"chain": "OUTPUT", "match": "dst", "set": SET_ALLOW_OUT},
}


def block_rule(
    chain: str, set_name: str, match: str, allow_set: str, conntrack: tuple[str, ...] = (),
) -> list[str]:
    return [
        chain, "-m", "set", "--match-set", set_name, match,
        "-m", "set", "!", "--match-set", allow_set, match, *conntrack, "-j", "DROP",
    ]


def legacy_block_rule(chain: str, set_name: str, match: str) -> list[str]:
    return [chain, "-m", "set", "--match-set", set_name, match, "-j", "DROP"]


# Правило вместе с исполнителем iptables своей таблицы; rule начинается с цепочки
HostRule = tuple[Callable[[list[str]], tuple[bool, str, str]], list[str]]


class InvalidPortSpecError(ValueError):
    pass


def normalize_port_specs(specs: list[str]) -> list[str]:
    """«8443», «10000-10100» → отсортированные уникальные записи для ipset."""
    ranges: set[tuple[int, int]] = set()
    for spec in specs:
        match = _PORT_SPEC_RE.match(spec.strip())
        if not match:
            raise InvalidPortSpecError(f"Invalid port: {spec!r}")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if not 1 <= start <= end <= 65535:
            raise InvalidPortSpecError(f"Invalid port range: {spec!r}")
        ranges.add((start, end))
    if not ranges:
        raise InvalidPortSpecError("At least one port is required")
    total = sum(end - start + 1 for start, end in ranges)
    if total > MAX_PORT_BAN_PORTS:
        raise InvalidPortSpecError(f"Too many ports: {total} > {MAX_PORT_BAN_PORTS}")
    return [str(start) if start == end else f"{start}-{end}" for start, end in sorted(ranges)]


@dataclass
class DirectionStatus:
    permanent_count: int
    temp_count: int
    iptables_rules_exist: bool
    allow_count: int = 0


@dataclass
class IpsetStatus:
    """Status of ipset lists for both directions"""
    incoming: DirectionStatus
    outgoing: DirectionStatus
    temp_timeout: int
    ping_blocked: bool = False


class IpsetManager:
    """Manages ipset blocklists via nsenter (for Docker with pid: host)"""
    
    def __init__(self):
        self._use_nsenter = running_in_container()
        self._temp_timeout = DEFAULT_TIMEOUT
        self._block_ping = False
        self._initialized = False
        # Мутации сетов сериализуются: эндпоинты выполняются в threadpool,
        # параллельные sync с панели не должны перемешивать diff-ы.
        self._mutate_lock = threading.Lock()
        # Белый список входящих на момент последнего удачного чтения (см. allowlisted)
        self._trusted_snapshot: Optional[frozenset[NetworkKey]] = None
    
    def _run_cmd(self, cmd: list[str], timeout: int = 30) -> tuple[bool, str, str]:
        if self._use_nsenter:
            cmd = ["nsenter", "-t", "1", "-m", "-u", "-n", "-i", "--"] + cmd
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return result.returncode == 0, result.stdout.strip(), result.stderr.strip()
        except FileNotFoundError:
            return False, "", "Command not found"
        except subprocess.TimeoutExpired:
            return False, "", "Command timed out"
        except Exception as e:
            return False, "", str(e)
    
    def _run_ipset(self, args: list[str]) -> tuple[bool, str, str]:
        return self._run_cmd(["ipset"] + args)

    def _run_ipset_restore(self, lines: list[str], timeout: int = 180) -> tuple[bool, str, str]:
        """Применить пачку add/del одним процессом `ipset restore`.

        Per-IP вызовы ipset (2 subprocess на запись) на списках в десятки тысяч
        записей блокируют API ноды на десятки минут; restore применяет весь diff
        за доли секунды. `-exist` — уже существующие/отсутствующие записи не ошибка.
        """
        if not lines:
            return True, "", ""
        cmd = ["ipset", "-exist", "restore"]
        if self._use_nsenter:
            cmd = ["nsenter", "-t", "1", "-m", "-u", "-n", "-i", "--"] + cmd
        try:
            result = subprocess.run(
                cmd, input="\n".join(lines) + "\n",
                capture_output=True, text=True, timeout=timeout,
            )
            return result.returncode == 0, result.stdout.strip(), result.stderr.strip()
        except subprocess.TimeoutExpired:
            return False, "", "ipset restore timed out"
        except Exception as e:
            return False, "", str(e)

    def _set_count(self, set_name: str) -> int:
        """Число записей из заголовка `ipset list -t` — не выгружает весь сет."""
        success, stdout, _ = self._run_ipset(["list", set_name, "-t"])
        if not success:
            return 0
        for line in stdout.split('\n'):
            if line.startswith('Number of entries:'):
                try:
                    return int(line.split(':', 1)[1].strip())
                except ValueError:
                    return 0
        return 0

    def _run_iptables(self, args: list[str]) -> tuple[bool, str, str]:
        return self._run_cmd(["iptables"] + args)

    def _run_ip6tables(self, args: list[str]) -> tuple[bool, str, str]:
        return self._run_cmd(["ip6tables"] + args)

    # ── helpers to resolve direction → set names / chain ──

    def _get_dir_cfg(self, direction: str) -> dict:
        return _DIR_CONFIG.get(direction, _DIR_CONFIG["in"])

    def _resolve_set(self, permanent: bool, direction: str = "in") -> str:
        cfg = self._get_dir_cfg(direction)
        return cfg["perm"] if permanent else cfg["temp"]

    def _get_allow_cfg(self, direction: str) -> dict:
        return _ALLOW_CONFIG.get(direction, _ALLOW_CONFIG["in"])
    
    # ── IP validation ──
    
    def _validate_ip_cidr(self, ip: str) -> bool:
        ip = ip.strip()
        if not ip:
            return False
        cidr_pattern = r'^(\d{1,3}\.){3}\d{1,3}(/\d{1,2})?$'
        if not re.match(cidr_pattern, ip):
            return False
        parts = ip.split('/')[0].split('.')
        for part in parts:
            if int(part) > 255:
                return False
        if '/' in ip:
            prefix = int(ip.split('/')[1])
            if prefix < 0 or prefix > 32:
                return False
        return True
    
    def _normalize_ip(self, ip: str) -> str:
        ip = ip.strip()
        if ip.endswith('/32'):
            ip = ip[:-3]
        return ip
    
    # ── ipset operations ──
    
    def _set_exists(self, set_name: str) -> bool:
        success, _, _ = self._run_ipset(["list", set_name])
        return success
    
    def _create_set(self, set_name: str, with_timeout: bool = False) -> tuple[bool, str]:
        if self._set_exists(set_name):
            return True, f"Set {set_name} already exists"
        args = ["create", set_name, "hash:net", "family", "inet", "hashsize", "4096", "maxelem", "1000000"]
        if with_timeout:
            args.extend(["timeout", str(self._temp_timeout)])
        success, stdout, stderr = self._run_ipset(args)
        if success:
            logger.info(f"Created ipset: {set_name}")
            return True, f"Set {set_name} created"
        logger.error(f"Failed to create ipset {set_name}: {stderr}")
        return False, f"Failed to create set: {stderr}"
    
    # ── iptables rules (direction-aware) ──

    def _iptables_in(self, table: str) -> Callable[[list[str]], tuple[bool, str, str]]:
        if table == "filter":
            return self._run_iptables
        return lambda args: self._run_iptables(["-t", table] + args)

    def _rules_on_hooks(
        self, hooks: tuple[tuple[str, str], ...], conntrack_variants: tuple[tuple[str, ...], ...],
        set_name: str, direction: str,
    ) -> list[HostRule]:
        match = self._get_dir_cfg(direction)["match"]
        allow_set = self._get_allow_cfg(direction)["set"]
        return [
            (self._iptables_in(table), block_rule(chain, set_name, match, allow_set, conntrack))
            for table, chain in hooks for conntrack in conntrack_variants
        ]

    def _hook_block_rules(self, set_name: str, direction: str) -> list[HostRule]:
        cfg = self._get_dir_cfg(direction)
        return self._rules_on_hooks(cfg["hooks"], cfg["conntrack"], set_name, direction)

    def _superseded_block_rules(self, set_name: str, direction: str) -> list[HostRule]:
        hooks = self._get_dir_cfg(direction)["superseded_hooks"]
        return self._rules_on_hooks(hooks, ANY_PACKET, set_name, direction)

    def _legacy_block_rules(self, set_name: str, direction: str) -> list[HostRule]:
        cfg = self._get_dir_cfg(direction)
        return [(self._run_iptables, legacy_block_rule(cfg["legacy_chain"], set_name, cfg["match"]))]

    def _sync_rules(self, rules: list[HostRule], present: bool) -> tuple[bool, str]:
        for run, rule in rules:
            ok, stderr = self._sync_rule(run, rule, present)
            if not ok:
                return False, stderr
        return True, ""

    @staticmethod
    def _rules_exist(rules: list[HostRule]) -> bool:
        return all(run(["-C"] + rule)[0] for run, rule in rules)

    def _block_rules_exist(self, set_name: str, direction: str = "in") -> bool:
        return (
            self._rules_exist(self._hook_block_rules(set_name, direction))
            or self._rules_exist(self._legacy_block_rules(set_name, direction))
        )

    def _install_block_rules(self, set_name: str, direction: str = "in") -> tuple[bool, str]:
        """Поставить DROP по сету на всех хуках направления.

        Сет белого списка к этому моменту обязан существовать: правило ссылается
        на него, и без сета ядро правило не примет. Если хук недоступен (в ядре
        хоста нет таблицы mangle), правило остаётся на прежнем месте: хост
        защищён, как раньше, но транзит — нет, и ответы от адресов из списка
        оно тоже режет.
        """
        hook_rules = self._hook_block_rules(set_name, direction)
        superseded_rules = self._superseded_block_rules(set_name, direction)
        legacy_rules = self._legacy_block_rules(set_name, direction)
        legacy_chain = self._get_dir_cfg(direction)["legacy_chain"]

        ok, hooks_error = self._sync_rules(hook_rules, present=True)
        if ok:
            ok, stderr = self._sync_rules(superseded_rules + legacy_rules, present=False)
            if not ok:
                logger.warning(f"Stale rule of the previous agent for {set_name} not removed: {stderr}")
            logger.info(f"Block rules for {set_name} in place ({direction})")
            return True, f"Rules for {set_name} added"

        logger.error(
            f"Block rules for {set_name} not installed ({hooks_error}) — "
            f"falling back to {legacy_chain}, transit traffic stays unfiltered"
        )
        ok, stderr = self._sync_rules(legacy_rules, present=True)
        self._sync_rules(hook_rules + superseded_rules, present=False)
        if not ok:
            return False, f"Failed to add rule: {stderr}"
        return True, f"Rule for {set_name} added to {legacy_chain} only"

    def _remove_block_rules(self, set_name: str, direction: str = "in") -> tuple[bool, str]:
        """Снять DROP по сету отовсюду: пока на сет ссылается хоть одно правило,
        ядро не даст его уничтожить."""
        rules = (
            self._hook_block_rules(set_name, direction)
            + self._superseded_block_rules(set_name, direction)
            + self._legacy_block_rules(set_name, direction)
        )
        ok, stderr = self._sync_rules(rules, present=False)
        if not ok:
            return False, f"Failed to remove rule: {stderr}"
        return True, f"Rules for {set_name} removed"

    # ── allowlist ACCEPT (мимо UFW и запасного DROP в INPUT/OUTPUT) ──

    def _ensure_allow_rule_priority(self, direction: str = "in") -> None:
        """Гарантирует, что ACCEPT белого списка стоит первым в цепочке.

        Удаляет существующее правило (если есть) и вставляет в позицию 1. DROP
        блок-листа исключает белый список сам, а этот ACCEPT проводит доверенные
        адреса мимо UFW и мимо запасного DROP в INPUT/OUTPUT (тот исключения не
        несёт). Вызывается после операций, способных поставить запасной DROP
        выше (init_sets, set_timeout)."""
        chain, rule = self._allow_accept_rule(direction)
        # idempotent: снимаем дубликаты, затем ставим единственное правило на верх
        while self._run_iptables(["-C", chain] + rule)[0]:
            self._run_iptables(["-D", chain] + rule)
        success, _, stderr = self._run_iptables(["-I", chain, "1"] + rule)
        if success:
            logger.info(f"Allowlist ACCEPT rule on top of {chain} ({direction})")
        else:
            logger.error(f"Failed to add allowlist ACCEPT rule ({direction}): {stderr}")

    def _allow_accept_rule(self, direction: str) -> tuple[str, list[str]]:
        cfg = self._get_allow_cfg(direction)
        return cfg["chain"], ["-m", "set", "--match-set", cfg["set"], cfg["match"], "-j", "ACCEPT"]

    def _restore_allow_rule(self, direction: str) -> None:
        """Вернуть ACCEPT белого списка, если его сняли в обход агента.

        `iptables -F` или чужой скрипт оставляют набор без правила: он перестаёт
        на что-либо влиять, а панель по-прежнему считает список доставленным.
        Правило на месте не трогаем: снять и поставить заново — на миг
        пропустить доверенный адрес мимо него, прямо под запрет UFW."""
        chain, rule = self._allow_accept_rule(direction)
        if self._run_iptables(["-C", chain] + rule)[0]:
            return
        logger.warning(f"Allowlist ACCEPT rule is missing in {chain} — putting it back")
        self._ensure_allow_rule_priority(direction)

    # ── ping (ICMP echo-request) ──

    @staticmethod
    def _sync_rule(run, rule: list[str], present: bool) -> tuple[bool, str]:
        """Идемпотентно поставить или снять правило; rule начинается с имени цепочки."""
        check = ["-C"] + rule
        if present:
            if run(check)[0]:
                return True, ""
            ok, _, stderr = run(["-I", rule[0], "1"] + rule[1:])
            return ok, stderr
        # Снимаем все копии: оставшийся дубль держал бы ping закрытым
        while run(check)[0]:
            ok, _, stderr = run(["-D"] + rule)
            if not ok:
                return False, stderr
        return True, ""

    def _apply_ping_rules(self, block: bool) -> tuple[bool, str]:
        ok, message = self._sync_rule(self._run_iptables, PING_RULE_V4, block)
        if not ok:
            return False, message
        # IPv6 — по возможности: на хосте с выключенным IPv6 ip6tables может
        # отказать, и из-за этого ping по IPv4 не должен остаться открытым
        ok6, message6 = self._sync_rule(self._run_ip6tables, PING_RULE_V6, block)
        if not ok6:
            logger.warning(f"IPv6 ping rule not applied: {message6}")
        return True, "Ping blocked" if block else "Ping allowed"

    def set_ping_block(self, block: bool) -> tuple[bool, str]:
        with self._mutate_lock:
            ok, message = self._apply_ping_rules(block)
            if not ok:
                logger.error(f"Failed to {'block' if block else 'allow'} ping: {message}")
                return False, message
            if block != self._block_ping:
                self._block_ping = block
                self._save_config()
                logger.info(f"Ping {'blocked' if block else 'allowed'} (except allowlist)")
        return True, message

    # ── бан по портам ──

    def _ensure_port_ban(self) -> tuple[bool, str]:
        """Сет и правило бана по портам: после ребута хоста их нет, ставятся заново.

        `-exist create` вместо проверки через `ipset list`: листинг сета в сотни
        тысяч записей занимает секунды на каждый бан. Таймаут сета — константа:
        при других параметрах `-exist create` отказывает, а каждая запись всё
        равно несёт свой таймаут бана.
        """
        ok, _, stderr = self._run_ipset([
            "-exist", "create", SET_PORT_BAN, "hash:net,port", "family", "inet",
            "hashsize", "4096", "maxelem", "1000000", "timeout", str(DEFAULT_TIMEOUT),
        ])
        if not ok:
            return False, f"Failed to create {SET_PORT_BAN}: {stderr}"
        return self._sync_rule(self._iptables_in("raw"), PORT_BAN_RULE, present=True)

    def port_ban(self, ips: list[str], ports: list[str], timeout: int) -> tuple[int, int, list[str]]:
        """Временный бан IP только на портах `ports` (вывод normalize_port_specs), TCP и UDP."""
        normalized, invalid, skipped_non_public = self.prepare_block_ips(ips)
        errors = [f"{ip}: Invalid IP/CIDR" for ip in invalid]
        if skipped_non_public:
            errors.append(f"Refused to block {skipped_non_public} non-public range(s)")

        with self._mutate_lock:
            ok, message = self._ensure_port_ban()
            if not ok:
                logger.error(f"Port ban unavailable: {message}")
                return 0, len(ips), errors + [message]
            lines = [
                f"add {SET_PORT_BAN} {ip},{protocol}:{port} timeout {timeout}"
                for ip in sorted(normalized)
                for protocol in PORT_BAN_PROTOCOLS
                for port in ports
            ]
            success, _, stderr = self._run_ipset_restore(lines)
            if not success:
                logger.error(f"port_ban restore failed: {stderr}")
                return 0, len(ips), errors + [f"ipset restore: {stderr}"]

        logger.info(f"Port-banned {len(normalized)} entries on ports {','.join(ports)}")
        return len(normalized), len(invalid) + skipped_non_public, errors

    def lift_temp_bans(self, addresses: Collection[str]) -> tuple[bool, str]:
        """Досрочно снять временный бан входящих с адресов: и весь IP, и все его порты."""
        with self._mutate_lock:
            lines = [f"del {SET_TEMP} {address}" for address in sorted(addresses)]
            # Порты бана нода не хранит — записи адреса находит листинг сета. Сета нет, пока
            # на ноде не было ни одного бана по портам
            if self._set_exists(SET_PORT_BAN):
                entries = self._list_members(SET_PORT_BAN)
                if entries is None:
                    return False, f"Cannot read current contents of {SET_PORT_BAN}"
                lines += [
                    f"del {SET_PORT_BAN} {entry}"
                    for entry in entries if entry.split(",", 1)[0] in addresses
                ]
            success, _, stderr = self._run_ipset_restore(lines)
            if not success:
                logger.error(f"lift_temp_bans restore failed: {stderr}")
                return False, f"ipset restore: {stderr}"

        logger.info(f"Lifted temp bans of {len(addresses)} address(es), {len(lines)} entries")
        return True, f"Lifted bans of {len(addresses)} address(es)"

    # ── init ──
    
    def init_sets(self) -> tuple[bool, str]:
        if self._initialized:
            return True, "Already initialized"
        
        self._run_cmd(["mkdir", "-p", "/var/lib/monitoring"])
        self._load_config()
        
        # Сначала все сеты: DROP блок-листа ссылается и на белый список
        for direction, cfg in _DIR_CONFIG.items():
            for set_name, with_timeout, label in (
                (cfg["perm"], False, "permanent"),
                (cfg["temp"], True, "temp"),
                (self._get_allow_cfg(direction)["set"], False, "allow"),
            ):
                success, msg = self._create_set(set_name, with_timeout=with_timeout)
                if not success:
                    return False, f"Failed to create {direction} {label} set: {msg}"

        for direction, cfg in _DIR_CONFIG.items():
            for set_name, label in ((cfg["perm"], "permanent"), (cfg["temp"], "temp")):
                success, msg = self._install_block_rules(set_name, direction)
                if not success:
                    return False, f"Failed to add iptables rule for {direction} {label}: {msg}"
            self._ensure_allow_rule_priority(direction)

        # Правило ping ссылается на allowlist — ставится после создания сета.
        # После ребута хоста его в INPUT нет, восстанавливаем по сохранённому флагу
        success, msg = self._apply_ping_rules(self._block_ping)
        if not success:
            logger.error(f"Failed to restore ping rule: {msg}")

        # Тоже ссылается на allowlist; без него бан по портам поставит каждый бан сам
        success, msg = self._ensure_port_ban()
        if not success:
            logger.error(f"Failed to set up port ban: {msg}")

        # Белый список — первым: после ребута хоста UFW уже поднят со своим
        # запретом, и до этой строки панель и соседние ноды до ноды не достают.
        # Блок-лист на сотни тысяч адресов грузится секундами — ждать его им незачем
        self._load_allow_ips()
        self._load_permanent_ips()

        self._initialized = True
        logger.info("IpsetManager initialized successfully (in + out, block + allow)")
        return True, "Initialized successfully"
    
    # ── persistence ──
    
    def _load_config(self):
        try:
            if not os.path.exists(PERSISTENT_FILE):
                return
            with open(PERSISTENT_FILE, 'r') as f:
                data = json.load(f)
                self._temp_timeout = data.get('temp_timeout', DEFAULT_TIMEOUT)
                self._block_ping = bool(data.get('block_ping', False))
        except Exception as e:
            logger.warning(f"Failed to load config: {e}")
    
    def _save_config(self):
        """Сохранить снимок сетов на диск — из него список восстанавливается после ребута.

        Сет, который не удалось прочитать, отменяет запись целиком: частичный
        снимок стёр бы блокировки, которые ipset прямо сейчас держит.
        """
        sources = {
            'in_permanent': self._resolve_set(True, "in"),
            'out_permanent': self._resolve_set(True, "out"),
            'in_allow': self._get_allow_cfg("in")["set"],
            'out_allow': self._get_allow_cfg("out")["set"],
        }
        data: dict = {'temp_timeout': self._temp_timeout, 'block_ping': self._block_ping}
        for key, set_name in sources.items():
            members = self._list_members(set_name)
            if members is None:
                logger.error(f"Skipped saving blocklist: {set_name} is unreadable")
                return
            data[key] = members

        try:
            Path(PERSISTENT_FILE).parent.mkdir(parents=True, exist_ok=True)
            # Через временный файл: обрыв на середине записи оставлял бы битый
            # JSON, а он читается только при старте — поломка всплыла бы ребутом
            tmp_path = f"{PERSISTENT_FILE}.tmp"
            with open(tmp_path, 'w') as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, PERSISTENT_FILE)
            logger.debug("Saved config to file")
        except Exception as e:
            logger.error(f"Failed to save config: {e}")
    
    def _load_permanent_ips(self):
        try:
            if not os.path.exists(PERSISTENT_FILE):
                return
            with open(PERSISTENT_FILE, 'r') as f:
                data = json.load(f)
            
            # Backward compat: old format has 'permanent' key (all incoming)
            if 'permanent' in data and 'in_permanent' not in data:
                data['in_permanent'] = data['permanent']
            
            for direction, key in [("in", "in_permanent"), ("out", "out_permanent")]:
                ips = data.get(key, [])
                if not ips:
                    continue
                set_name = self._resolve_set(permanent=True, direction=direction)
                valid, _, skipped = self.prepare_block_ips(ips)
                success, _, stderr = self._run_ipset_restore(
                    [f"add {set_name} {ip}" for ip in sorted(valid)]
                )
                if success:
                    logger.info(f"Loaded {len(valid)} {direction} permanent IPs from file"
                                + (f" (skipped {skipped} non-public)" if skipped else ""))
                else:
                    logger.error(f"Failed to load {direction} permanent IPs: {stderr}")
        except Exception as e:
            logger.warning(f"Failed to load permanent IPs: {e}")

    def _load_allow_ips(self):
        try:
            if not os.path.exists(PERSISTENT_FILE):
                return
            with open(PERSISTENT_FILE, 'r') as f:
                data = json.load(f)

            for direction, key in [("in", "in_allow"), ("out", "out_allow")]:
                ips = data.get(key, [])
                if not ips:
                    continue
                set_name = self._get_allow_cfg(direction)["set"]
                valid = sorted({
                    self._normalize_ip(ip) for ip in ips
                    if self._validate_ip_cidr(self._normalize_ip(ip))
                })
                success, _, stderr = self._run_ipset_restore(
                    [f"add {set_name} {ip}" for ip in valid]
                )
                if success:
                    logger.info(f"Loaded {len(valid)} {direction} allow IPs from file")
                else:
                    logger.error(f"Failed to load {direction} allow IPs: {stderr}")
        except Exception as e:
            logger.warning(f"Failed to load allow IPs: {e}")
    
    # ── core operations ──
    
    def _ip_in_set(self, ip: str, set_name: str) -> bool:
        success, _, _ = self._run_ipset(["test", set_name, ip])
        return success
    
    def add_ip(self, ip: str, permanent: bool = True, direction: str = "in", save: bool = True, timeout: int | None = None) -> tuple[bool, str]:
        ip = self._normalize_ip(ip)
        if not self._validate_ip_cidr(ip):
            return False, f"Invalid IP/CIDR: {ip}"
        if not is_public_range(ip):
            return False, f"Refused to block non-public range: {ip}"

        set_name = self._resolve_set(permanent, direction)

        with self._mutate_lock:
            if self._ip_in_set(ip, set_name):
                return True, f"{ip} already in {set_name}"

            args = ["add", set_name, ip]
            if not permanent:
                effective_timeout = timeout if timeout is not None else self._temp_timeout
                args.extend(["timeout", str(effective_timeout)])

            success, stdout, stderr = self._run_ipset(args)
            if success:
                logger.info(f"Added {ip} to {set_name}")
                if permanent and save:
                    self._save_config()
                return True, f"Added {ip} to {set_name}"
            if "already added" in stderr.lower() or "already in set" in stderr.lower():
                return True, f"{ip} already in {set_name}"
            logger.error(f"Failed to add {ip} to {set_name}: {stderr}")
            return False, f"Failed to add: {stderr}"

    def remove_ip(self, ip: str, permanent: bool = True, direction: str = "in") -> tuple[bool, str]:
        ip = self._normalize_ip(ip)
        if not self._validate_ip_cidr(ip):
            return False, f"Invalid IP/CIDR: {ip}"

        set_name = self._resolve_set(permanent, direction)

        with self._mutate_lock:
            success, stdout, stderr = self._run_ipset(["del", set_name, ip])

            if success:
                logger.info(f"Removed {ip} from {set_name}")
                if permanent:
                    self._save_config()
                return True, f"Removed {ip} from {set_name}"
            if "not in set" in stderr.lower() or "element is missing" in stderr.lower():
                return True, f"{ip} was not in {set_name}"
            logger.error(f"Failed to remove {ip} from {set_name}: {stderr}")
            return False, f"Failed to remove: {stderr}"
    
    def _list_members(self, set_name: str) -> Optional[list[str]]:
        """Содержимое сета, либо None если прочитать не удалось.

        Разница принципиальна: `ipset list` на сете в сотни тысяч записей
        упирается в таймаут, а «пусто» вместо «не смог» затирало сохранённый
        блок-лист на диске и подсовывало синку пустую базу для diff-а.
        """
        success, stdout, stderr = self._run_ipset(["list", set_name])
        if not success:
            logger.error(f"Failed to list {set_name}: {stderr}")
            return None

        ips = []
        in_members = False
        for line in stdout.split('\n'):
            line = line.strip()
            if line.startswith('Members:'):
                in_members = True
                continue
            if in_members and line:
                parts = line.split()
                if parts:
                    ips.append(parts[0])
        return ips

    def list_ips(self, permanent: bool = True, direction: str = "in") -> list[str]:
        return self._list_members(self._resolve_set(permanent, direction)) or []
    
    def clear_set(self, permanent: bool = True, direction: str = "in") -> tuple[bool, str]:
        set_name = self._resolve_set(permanent, direction)
        with self._mutate_lock:
            success, stdout, stderr = self._run_ipset(["flush", set_name])
            if success:
                logger.info(f"Cleared {set_name}")
                if permanent:
                    self._save_config()
                return True, f"Cleared {set_name}"
            logger.error(f"Failed to clear {set_name}: {stderr}")
            return False, f"Failed to clear: {stderr}"

    def set_timeout(self, seconds: int) -> tuple[bool, str]:
        if seconds < 1 or seconds > 86400 * 30:
            return False, "Invalid timeout (1 - 2592000 seconds)"

        old_timeout = self._temp_timeout

        # Под общим локом: между destroy и повторным add-ом iptables-правила
        # временные блокировки не действуют, и параллельный синк в этот момент
        # работал бы по уже уничтоженному сету
        with self._mutate_lock:
            self._temp_timeout = seconds

            # Recreate temp sets for both directions
            for direction, cfg in _DIR_CONFIG.items():
                temp_set = cfg["temp"]
                self._remove_block_rules(temp_set, direction)
                self._run_ipset(["destroy", temp_set])

                success, msg = self._create_set(temp_set, with_timeout=True)
                if not success:
                    self._temp_timeout = old_timeout
                    self._create_set(temp_set, with_timeout=True)
                    self._install_block_rules(temp_set, direction)
                    self._ensure_allow_rule_priority(direction)
                    return False, f"Failed to recreate {direction} temp set: {msg}"

                success, msg = self._install_block_rules(temp_set, direction)
                if not success:
                    return False, f"Failed to re-add iptables rule for {direction} temp: {msg}"

                # Запасной DROP (если хуки недоступны) встаёт в позицию 1 —
                # вернуть ACCEPT белого списка выше него
                self._ensure_allow_rule_priority(direction)

            self._save_config()
        logger.info(f"Changed temp timeout to {seconds}s")
        return True, f"Timeout changed to {seconds} seconds"
    
    def prepare_block_ips(self, ips: list[str]) -> tuple[set[str], list[str], int]:
        """Нормализовать входные записи для block-сета.

        Возвращает (валидные, невалидные, число отброшенных приватных)."""
        normalized: set[str] = set()
        invalid: list[str] = []
        skipped_non_public = 0
        for ip in ips:
            ip = self._normalize_ip(ip)
            if not self._validate_ip_cidr(ip):
                invalid.append(ip)
            elif not is_public_range(ip):
                skipped_non_public += 1
            else:
                normalized.add(ip)
        return normalized, invalid, skipped_non_public

    def allowlisted(self, ips: Collection[str]) -> Optional[set[str]]:
        """Записи из `ips`, целиком лежащие в белом списке входящих. None — белый список неизвестен:
        сет не прочитался сейчас и ни разу не был прочитан раньше."""
        trusted = self._trusted_networks()
        if trusted is None:
            return None
        return {ip for ip in ips if _covered(ip, trusted)}

    def _trusted_networks(self) -> Optional[frozenset[NetworkKey]]:
        members = self._list_members(self._get_allow_cfg("in")["set"])
        if members is None:
            # Сбой чтения — не «белый список пуст»: отвечает последний прочитанный
            return self._trusted_snapshot
        keys = (_network_key(member) for member in members)
        self._trusted_snapshot = frozenset(key for key in keys if key is not None)
        return self._trusted_snapshot

    def bulk_add(self, ips: list[str], permanent: bool = True, direction: str = "in", timeout: int | None = None) -> tuple[int, int, list[str]]:
        set_name = self._resolve_set(permanent, direction)
        normalized, invalid, skipped_non_public = self.prepare_block_ips(ips)

        errors = [f"{ip}: Invalid IP/CIDR" for ip in invalid]
        if skipped_non_public:
            errors.append(f"Refused to block {skipped_non_public} non-public range(s)")

        suffix = ""
        if not permanent:
            effective_timeout = timeout if timeout is not None else self._temp_timeout
            suffix = f" timeout {effective_timeout}"

        with self._mutate_lock:
            lines = [f"add {set_name} {ip}{suffix}" for ip in sorted(normalized)]
            success, _, stderr = self._run_ipset_restore(lines)
            if not success:
                logger.error(f"bulk_add restore failed for {set_name}: {stderr}")
                return 0, len(ips), errors + [f"ipset restore: {stderr}"]
            if permanent and normalized:
                self._save_config()

        fail_count = len(invalid) + skipped_non_public
        logger.info(f"Bulk-added {len(normalized)} entries to {set_name}")
        return len(normalized), fail_count, errors

    def bulk_remove(self, ips: list[str], permanent: bool = True, direction: str = "in") -> tuple[int, int, list[str]]:
        set_name = self._resolve_set(permanent, direction)

        normalized: set[str] = set()
        invalid: list[str] = []
        for ip in ips:
            ip = self._normalize_ip(ip)
            if self._validate_ip_cidr(ip):
                normalized.add(ip)
            else:
                invalid.append(ip)

        errors = [f"{ip}: Invalid IP/CIDR" for ip in invalid]

        with self._mutate_lock:
            lines = [f"del {set_name} {ip}" for ip in sorted(normalized)]
            success, _, stderr = self._run_ipset_restore(lines)
            if not success:
                logger.error(f"bulk_remove restore failed for {set_name}: {stderr}")
                return 0, len(ips), errors + [f"ipset restore: {stderr}"]
            if permanent and normalized:
                self._save_config()

        logger.info(f"Bulk-removed {len(normalized)} entries from {set_name}")
        return len(normalized), len(invalid), errors

    def sync(self, ips: list[str], permanent: bool = True, direction: str = "in") -> tuple[bool, str, dict]:
        set_name = self._resolve_set(permanent, direction)
        new_ips, invalid_ips, skipped_non_public = self.prepare_block_ips(ips)

        with self._mutate_lock:
            members = self._list_members(set_name)
            if members is None:
                # Пустая база дала бы to_remove = ∅ и молча разошлась бы с панелью
                return False, f"Cannot read current contents of {set_name}", {}
            current_ips = set(members)

            to_add = new_ips - current_ips
            to_remove = current_ips - new_ips

            lines = [f"del {set_name} {ip}" for ip in sorted(to_remove)]
            lines += [f"add {set_name} {ip}" for ip in sorted(to_add)]
            success, _, stderr = self._run_ipset_restore(lines)
            if not success:
                logger.error(f"sync restore failed for {set_name}: {stderr}")
                return False, f"ipset restore failed: {stderr}", {}

            if permanent:
                self._save_config()

        result = {
            'total': len(new_ips),
            'added': len(to_add),
            'removed': len(to_remove),
            'invalid': invalid_ips,
            'skipped_non_public': skipped_non_public,
        }
        if skipped_non_public:
            logger.warning(f"Sync {set_name}: refused {skipped_non_public} non-public range(s)")
        logger.info(f"Synced {set_name}: added {len(to_add)}, removed {len(to_remove)}")
        return True, f"Synced {set_name}", result

    # ── allow list operations (always permanent, no timeout) ──

    def sync_allow(self, ips: list[str], direction: str = "in") -> tuple[bool, str, dict]:
        set_name = self._get_allow_cfg(direction)["set"]

        normalized_ips = set()
        invalid_ips = []
        for ip in ips:
            ip = self._normalize_ip(ip)
            if self._validate_ip_cidr(ip):
                normalized_ips.add(ip)
            else:
                invalid_ips.append(ip)

        with self._mutate_lock:
            self._restore_allow_rule(direction)

            members = self._list_members(set_name)
            if members is None:
                return False, f"Cannot read current contents of {set_name}", {}
            current_ips = set(members)
            to_add = normalized_ips - current_ips
            to_remove = current_ips - normalized_ips

            lines = [f"del {set_name} {ip}" for ip in sorted(to_remove)]
            lines += [f"add {set_name} {ip}" for ip in sorted(to_add)]
            success, _, stderr = self._run_ipset_restore(lines)
            if not success:
                logger.error(f"sync_allow restore failed for {set_name}: {stderr}")
                return False, f"ipset restore failed: {stderr}", {}

            self._save_config()

        result = {
            'total': len(normalized_ips),
            'added': len(to_add),
            'removed': len(to_remove),
            'invalid': invalid_ips,
        }
        logger.info(f"Synced {set_name}: added {len(to_add)}, removed {len(to_remove)}")
        return True, f"Synced {set_name}", result

    def get_status(self) -> IpsetStatus:
        def _dir_status(direction: str) -> DirectionStatus:
            cfg = self._get_dir_cfg(direction)
            return DirectionStatus(
                permanent_count=self._set_count(cfg["perm"]),
                temp_count=self._set_count(cfg["temp"]),
                iptables_rules_exist=(
                    self._block_rules_exist(cfg["perm"], direction)
                    and self._block_rules_exist(cfg["temp"], direction)
                ),
                allow_count=self._set_count(self._get_allow_cfg(direction)["set"]),
            )
        
        return IpsetStatus(
            incoming=_dir_status("in"),
            outgoing=_dir_status("out"),
            temp_timeout=self._temp_timeout,
            ping_blocked=self._run_iptables(["-C"] + PING_RULE_V4)[0],
        )


# Singleton instance
_manager: Optional[IpsetManager] = None


def get_ipset_manager() -> IpsetManager:
    global _manager
    if _manager is None:
        _manager = IpsetManager()
    return _manager
