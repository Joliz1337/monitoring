"""HAProxy configuration manager for native systemd HAProxy service"""

import asyncio
import csv
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional
from uuid import uuid4

import psutil
from cryptography import x509
from cryptography.hazmat.primitives import hashes

from app.capabilities import Access, Domain, get_policy
from app.config import get_settings
from app.services import cpu_affinity
from app.services.dest_ban_state import get_dest_ban_state
from app.services.haproxy_dest_ban_config import ACL_FILE_NAME, ACL_NAME, apply_dest_ban, strip_dest_ban
from app.services.haproxy_live_apply import (
    LIVE_MIN_HAPROXY,
    LivePlan,
    LiveRefusal,
    ReloadReason,
    apply_live,
    live_plan_or_refusal,
)
from app.services.host_executor import get_host_executor

logger = logging.getLogger(__name__)

RULES_START_MARKER = "# === RULES START ==="
RULES_END_MARKER = "# === RULES END ==="

MAXCONN_PER_RAM_MB = 10
MAXCONN_MIN = 10000
MAXCONN_MAX = 500000

# Splice-пайп больше системных 64 КБ снижает число syscall на гигабитных
# потоках, но страницы пайпа — память ядра на каждый активный сплайс,
# поэтому размер ступенчатый от RAM, а не константа.
PIPESIZE_RAM_TIERS_MB = ((4096, 262144), (2048, 131072))

# silent-drop без rst-ttl закрывает соединение через TCP_REPAIR: в сеть не уходит
# ни FIN, ни RST, и conntrack ноды держит запись ESTABLISHED весь таймаут (час на
# vpn-профиле). Фильтр SNI бросает так сканеры — сотня в секунду забивала таблицу
# до отказа в новых соединениях. С rst-ttl ядро шлёт RST: conntrack закрывает по
# нему запись, а наружу RST не выпускает правило в mangle OUTPUT — хук conntrack
# в ядре стоит раньше mangle. Для сканера это та же тишина, что и с TCP_REPAIR.
# mangle, а не filter: `ufw reset` из профилей фаервола чистит только filter.
SILENT_DROP_RST_TTL = 1
MIN_HAPROXY_VERSION_RST_TTL = (2, 7)
SILENT_DROP_GUARD_MATCH = f"-p tcp --tcp-flags RST RST -m ttl --ttl-eq {SILENT_DROP_RST_TTL} -j DROP"
XTABLES_LOCK_WAIT_SEC = 5
_SILENT_DROP_WITHOUT_TTL = re.compile(
    r"^([ \t]*(?:tcp-request|http-request|http-response)\s[^#\n]*?\bsilent-drop\b)(?![ \t]+rst-ttl\b)",
    re.MULTILINE,
)
_HAPROXY_VERSION = re.compile(r"version (\d+\.\d+\S*)")
_HAPROXY_BRANCH = re.compile(r"(\d+)\.(\d+)")

OPENSSL_TIMEOUT_SEC = 10
CERTBOT_ISSUE_TIMEOUT_SEC = 120
CERTBOT_RENEW_TIMEOUT_SEC = 300

STATS_SOCKET_TIMEOUT_SEC = 3.0
LOADED_MARK_NAME = "haproxy_loaded.json"
DEST_BAN_VERSION_UNKNOWN = "HAProxy is not installed or its version is unknown"
CONFIG_UNCHANGED_MESSAGE = "Config unchanged, reload skipped"
CONFIG_RELOADED_MESSAGE = "Config applied and reloaded"
STATS_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# Ответ на set ssl cert: открыта новая транзакция или заменено содержимое незавершённой
SSL_CERT_TRANSACTION_OPENED = ("Transaction created", "Transaction updated")
SSL_CERT_COMMITTED = "Success!"
# Строка show ssl cert <путь> об отданном клиентам сертификате: 40 шестнадцатеричных цифр без разделителей
SSL_CERT_FINGERPRINT_LINE = "SHA1 FingerPrint:"
_SSL_CERT_FINGERPRINT = re.compile(rf"^{re.escape(SSL_CERT_FINGERPRINT_LINE)}\s*([0-9A-Fa-f]{{40}})\s*$", re.MULTILINE)


class StatsSocketUnavailableError(OSError):
    """В конфиге нет stats socket или HAProxy его не создал."""

# Срок сертификата меняется раз в месяцы, а get_cert_info вызывается на каждом
# опросе метрик по каждому домену — без кэша это форк openssl на домен раз в
# несколько секунд. Сбрасывается при выпуске/продлении/загрузке/удалении.
CERT_INFO_CACHE_TTL_SEC = 3600.0

# Домен подставляется в путь /etc/letsencrypt/live/<domain>/: пустые метки
# запрещены, поэтому «..» и ведущая точка не пройдут — иначе это запись за
# пределы каталога сертификатов. Конец строки — \Z, а не $: перед завершающим
# переводом строки $ совпадает, и «example.com\n» прошёл бы проверку.
_DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
CERT_DOMAIN_RE = re.compile(rf"^{_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})*\Z")


@dataclass
class BackendServer:
    name: str
    address: str
    port: int
    weight: int = 1
    maxconn: Optional[int] = None
    check: bool = True
    inter: str = "5s"
    fall: int = 3
    rise: int = 2
    send_proxy: bool = False
    send_proxy_v2: bool = False
    backup: bool = False
    slowstart: Optional[str] = None
    disabled: bool = False


@dataclass
class BalancerOptions:
    algorithm: str = "roundrobin"
    algorithm_param: Optional[str] = None
    hash_type: Optional[str] = None
    health_check_type: Optional[str] = None
    httpchk_method: Optional[str] = None
    httpchk_uri: Optional[str] = None
    httpchk_expect: Optional[str] = None
    sticky_type: Optional[str] = None
    cookie_name: Optional[str] = None
    cookie_options: Optional[str] = None
    stick_table_type: Optional[str] = None
    stick_table_size: Optional[str] = None
    stick_table_expire: Optional[str] = None
    retries: int = 3
    redispatch: bool = True
    allbackups: bool = False
    fullconn: Optional[int] = None
    timeout_queue: Optional[str] = None


@dataclass
class HAProxyRule:
    """HAProxy routing rule"""
    name: str
    rule_type: str  # tcp or https
    listen_port: int
    target_ip: str
    target_port: int
    cert_domain: Optional[str] = None
    target_ssl: bool = False
    send_proxy: bool = False
    accept_proxy: bool = False
    use_wildcard: bool = False
    is_balancer: bool = False
    servers: list[BackendServer] = field(default_factory=list)
    balancer_options: Optional[BalancerOptions] = None


@dataclass
class CertbotResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclass
class RebuiltCert:
    """combined.pem после пересборки; rewritten — его байты изменились."""
    path: Path
    rewritten: bool


class HAProxyManager:
    """Manages HAProxy configuration via native systemd service"""

    # Пробная проверка конфига со вставкой запрета назначений: (отпечаток проверенного текста,
    # причина отказа) — один и тот же текст HAProxy дважды не проверяет
    _dest_ban_verdict: Optional[tuple[str, Optional[str]]] = None
    # Причина, по которой вставка сейчас не стоит, хотя должна
    _dest_ban_insert_error: Optional[str] = None

    def __init__(self):
        self.settings = get_settings()
        self.config_path = self.settings.haproxy_config
        self.certs_dir = self.settings.haproxy_certs
        self._executor = get_host_executor()
        # Status cache to reduce systemctl calls
        self._status_cache: Optional[dict] = None
        self._status_cache_time: float = 0
        self._status_cache_ttl: float = 5.0  # 5 seconds
        # Кэш live-статистики: гасит наложение fast-цикла панели (5 с)
        # и авто-обновления нескольких открытых вкладок UI
        self._stats_cache: Optional[dict] = None
        self._stats_cache_time: float = 0
        self._stats_cache_ttl: float = 2.0
        self._cert_info_cache: dict[str, tuple[float, dict]] = {}
        # Держится от записи файла до того, как знание о загруженном конфиге устоялось (запомнено
        # или откачено); повторный вход — у apply_config поверх _config_rollback
        self._config_change_lock = threading.RLock()
        # Конфиг, к которому агент сам привёл HAProxy последним reload или правкой через сокет
        self._loaded_config: Optional[str] = None
        self._loaded_mark_path = Path(self.settings.traffic_db_path).parent / LOADED_MARK_NAME
        # Долг reload: часть правки ушла в сокет, а запасной reload не прошёл — HAProxy работает не с
        # восстановленным файлом, пока reload не удастся. Только в памяти: после рестарта агента
        # загруженное и так неизвестно, и первое применение перезагрузит HAProxy
        self._reload_owed = False
        self._owed_reload_failing = False
        self._recall_loaded()

    @contextmanager
    def config_settled(self) -> Iterator[None]:
        """Внутри блока изменение конфига не идёт: файл на диске, HAProxy и знание о загруженном
        конфиге не в середине правки. Фоновые круги, которые по файлу шлют команды HAProxy,
        проходят целиком внутри него; чтение конфига и сокета этот замок не берёт."""
        with self._config_change_lock:
            yield

    def _remember_loaded(self, content: str) -> None:
        self._loaded_config = content
        try:
            self._replace_mark(json.dumps({"sha256": self._sha256(content)}).encode('utf-8'))
        except OSError as e:
            logger.warning("Failed to write the loaded HAProxy config mark: %s", e)

    def _forget_loaded(self) -> None:
        self._loaded_config = None
        try:
            self._loaded_mark_path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Failed to delete the loaded HAProxy config mark: %s", e)

    def _recall_loaded(self) -> None:
        """После рестарта агента HAProxy продолжает работать с конфигом, который
        агент загрузил раньше: отметка с хешем это подтверждает, пока файл не менялся."""
        try:
            mark = json.loads(self._loaded_mark_path.read_text(encoding='utf-8'))
            content = self._read_config()
            if mark["sha256"] == self._sha256(content):
                self._loaded_config = content
        except (OSError, ValueError, KeyError, TypeError):
            return

    @staticmethod
    def _sha256(content: str) -> str:
        return hashlib.sha256(content.encode('utf-8')).hexdigest()

    def _replace_mark(self, data: bytes) -> None:
        self._loaded_mark_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._loaded_mark_path.with_name(f"{self._loaded_mark_path.name}.{uuid4().hex}.tmp")
        try:
            with open(tmp_path, 'wb') as tmp:
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self._loaded_mark_path)
        finally:
            tmp_path.unlink(missing_ok=True)

    @staticmethod
    def _is_domain(target: str) -> bool:
        try:
            ipaddress.ip_address(target)
            return False
        except ValueError:
            return True
    
    @classmethod
    def _patch_dns_resolvers(cls, content: str) -> str:
        """Add/update resolver params on server lines with domain targets"""
        resolver_suffix = " resolvers mydns resolve-prefer ipv4 init-addr none"
        
        def patch_server_line(match: re.Match) -> str:
            line = match.group(0)
            server_match = re.search(r'server\s+\S+\s+(\S+):\d+', line)
            if not server_match:
                return line
            target = server_match.group(1)
            if not cls._is_domain(target):
                return line
            if "resolvers " in line:
                return line
            # Insert resolver params right after host:port (before other options like send-proxy, check, ssl)
            host_port_end = server_match.end()
            return line[:host_port_end] + resolver_suffix + line[host_port_end:]
        
        return re.sub(r'^    server .+$', patch_server_line, content, flags=re.MULTILINE)
    
    def _read_config(self) -> str:
        """Read HAProxy config file"""
        if self.config_path.exists():
            return self.config_path.read_text(encoding='utf-8', errors='replace')
        return ""
    
    @staticmethod
    def _normalize_config(content: str) -> str:
        content = content.encode('utf-8', errors='replace').decode('utf-8')
        return content if content.endswith('\n') else content + '\n'

    def _write_config(self, content: str):
        """Write HAProxy config file"""
        # Кто бы ни переписал файл, загружен ли он в HAProxy — агенту уже неизвестно
        self._forget_loaded()
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._replace_config(self._normalize_config(content).encode('utf-8'))

    def _replace_config(self, data: bytes) -> None:
        """Конфиг целиком или никак: запись во временный файл рядом и rename.

        Запись поверх файла при сбое питания или падении агента оставляла конфиг
        обрезанным — HAProxy не поднимался после перезагрузки, а читающие в этот
        момент видели пустой файл."""
        tmp_path = self.config_path.with_name(f"{self.config_path.name}.{uuid4().hex}.tmp")
        try:
            with open(tmp_path, 'wb') as tmp:
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
            if self.config_path.exists():
                shutil.copymode(self.config_path, tmp_path)
            os.replace(tmp_path, self.config_path)
        finally:
            tmp_path.unlink(missing_ok=True)

    @contextmanager
    def _config_rollback(self) -> Iterator[Callable[[], None]]:
        """Снимок конфига на время правки; отдаёт функцию отката и удаляет снимок
        на выходе.

        Имя снимка уникально: с общим haproxy.cfg.bak откат одной операции
        подхватывал снимок другой, шедшей параллельно, и возвращал конфиг к
        чужому состоянию. Вся правка идёт под замком изменения конфига: файл
        на диске может откатиться, и фоновым кругам по нему действовать нельзя."""
        with self._config_change_lock:
            backup_path: Optional[Path] = None
            if self.config_path.exists():
                backup_path = self.config_path.with_name(f"{self.config_path.name}.{uuid4().hex}.bak")
                shutil.copy(self.config_path, backup_path)

            def rollback() -> None:
                if backup_path and backup_path.exists():
                    self._replace_config(backup_path.read_bytes())

            try:
                yield rollback
            finally:
                if backup_path:
                    backup_path.unlink(missing_ok=True)

    def _read_nofile_limit(self) -> int:
        """HAProxy's real RLIMIT_NOFILE ceiling, from the tuning facts file.

        NOT /proc/sys/fs/nr_open, which is what this used to read: nr_open is the
        ceiling on what a process *may* set, not what haproxy.service actually
        gets. HAProxy is a native systemd unit whose limit comes from
        DefaultLimitNOFILE (and now from the LimitNOFILE drop-in the renderer
        writes). With nr_open=2097152 and a unit limit of 65536, the old formula
        returned up to 500000 and HAProxy — which runs with strict-limits by
        default since 2.5 — simply refused to start.
        """
        for path in (
            Path("/opt/monitoring/configs/tuning-facts.env"),
            Path("/host/opt/monitoring/configs/tuning-facts.env"),
        ):
            try:
                for line in path.read_text().splitlines():
                    if line.startswith("NOFILE_LIMIT="):
                        value = int(line.split("=", 1)[1].strip())
                        if value > 0:
                            return value
            except (OSError, ValueError):
                continue

        # No facts file (optimizations never applied): fall back to the value the
        # process itself is allowed, which is at least honest about the ceiling.
        try:
            return int(Path("/proc/sys/fs/nr_open").read_text().strip())
        except (OSError, ValueError):
            return 1048576

    def _compute_maxconn(self) -> int:
        """Потолок соединений от RAM хоста: ~40 КБ на соединение в худшем случае
        (2 буфера по 16 КБ + структуры сессии), 10 соединений на МБ RAM — HAProxy
        займёт не больше ~40% памяти. Дополнительно ограничен реальным
        RLIMIT_NOFILE процесса (~3 fd на соединение с запасом): при maxconn выше
        fd-лимита strict-limits не даст HAProxy стартовать."""
        ram_mb = psutil.virtual_memory().total // (1024 * 1024)
        nofile = self._read_nofile_limit()
        fd_based = (nofile - 1024) // 3
        return max(MAXCONN_MIN, min(ram_mb * MAXCONN_PER_RAM_MB, fd_based, MAXCONN_MAX))

    def _ensure_global_maxconn(self, content: str) -> str:
        """Вставляет рассчитанный maxconn в секцию global, если он не задан явно.

        Конфиг из панельного профиля один на много серверов с разной RAM,
        поэтому потолок соединений вычисляется на ноде при применении."""
        return self._ensure_global_setting(content, "maxconn", f"maxconn {self._compute_maxconn()}")

    def _compute_pipesize(self) -> Optional[int]:
        """Размер пайпа для splice по RAM хоста; None — оставить системный (64 КБ).

        Ниже 2 ГБ увеличение не оправдано: каждая страница пайпа — невытесняемая
        память ядра, а профит от экономии syscall заметен только на потоках,
        которых на таком хосте не бывает."""
        ram_mb = psutil.virtual_memory().total // (1024 * 1024)
        for min_ram_mb, pipesize in PIPESIZE_RAM_TIERS_MB:
            if ram_mb >= min_ram_mb:
                return pipesize
        return None

    def _ensure_global_pipesize(self, content: str) -> str:
        """Вставляет tune.pipesize по RAM хоста, если он не задан явно —
        по той же причине, что и maxconn: профиль один на разные машины."""
        pipesize = self._compute_pipesize()
        if pipesize is None:
            return content
        return self._ensure_global_setting(content, r"tune\.pipesize", f"tune.pipesize {pipesize}")

    @staticmethod
    def _ensure_global_setting(content: str, key_re: str, line: str) -> str:
        """Вставляет строку в начало секции global, если ключ ещё не задан."""
        global_match = re.search(r'^global[ \t]*\n((?:[ \t]+\S.*\n?)*)', content, re.MULTILINE)
        if not global_match:
            return content
        if re.search(rf'^[ \t]+{key_re}\b', global_match.group(1), re.MULTILINE):
            return content
        insert_pos = global_match.start(1)
        return content[:insert_pos] + f"    {line}\n" + content[insert_pos:]

    def installed_version(self) -> Optional[str]:
        """Версия из `haproxy -v` целиком, например 2.8.16-0ubuntu0.24.04.3."""
        result = self._executor.execute_sync("haproxy -v", timeout=10)
        match = _HAPROXY_VERSION.search(result.stdout or "") if result.success else None
        return match.group(1) if match else None

    def _haproxy_version(self) -> Optional[tuple[int, int]]:
        match = _HAPROXY_BRANCH.match(self.installed_version() or "")
        return (int(match.group(1)), int(match.group(2))) if match else None

    def _add_silent_drop_rst_ttl(self, content: str) -> str:
        """Дописывает rst-ttl к silent-drop, если здешний HAProxy его понимает.

        Профиль один на серверы с разными версиями HAProxy, а с rst-ttl конфиг
        на версии до 2.7 не прошёл бы проверку — поэтому решает нода."""
        if not _SILENT_DROP_WITHOUT_TTL.search(content):
            return content
        version = self._haproxy_version()
        if version is None or version < MIN_HAPROXY_VERSION_RST_TTL:
            logger.warning(
                "HAProxy %s has no silent-drop rst-ttl: dropped connections stay in conntrack until timeout",
                ".".join(map(str, version)) if version else "(version unknown)",
            )
            return content
        return _SILENT_DROP_WITHOUT_TTL.sub(rf"\1 rst-ttl {SILENT_DROP_RST_TTL}", content)

    def _sync_silent_drop_guard(self, content: str) -> None:
        """Правило в mangle OUTPUT стоит, пока в конфиге есть silent-drop с rst-ttl."""
        needed = f"silent-drop rst-ttl {SILENT_DROP_RST_TTL}" in content
        iptables = f"iptables -w {XTABLES_LOCK_WAIT_SEC} -t mangle"
        exists = self._executor.execute_sync(f"{iptables} -C OUTPUT {SILENT_DROP_GUARD_MATCH}", timeout=10).success
        if needed == exists:
            return
        verb = "-I" if needed else "-D"
        result = self._executor.execute_sync(f"{iptables} {verb} OUTPUT {SILENT_DROP_GUARD_MATCH}", timeout=10)
        if result.success:
            logger.info("Silent-drop RST guard %s", "installed" if needed else "removed")
        else:
            logger.error("Silent-drop RST guard %s failed: %s", verb, result.stderr or result.stdout)

    def restore_silent_drop_guard(self) -> None:
        """Старт агента: правило в mangle не переживает перезагрузку, а конфиг,
        записанный до обновления ноды, получает rst-ttl без пересинхронизации из панели."""
        current = self._read_config()
        hardened = self._add_silent_drop_rst_ttl(current)
        if hardened == current:
            self._sync_silent_drop_guard(current)
            return
        success, message, _ = self.apply_config(hardened)
        log = logger.info if success else logger.error
        log("Silent-drop rst-ttl applied to existing config: %s", message)

    def _generate_base_config(self) -> str:
        """Generate base HAProxy config for high-speed TCP relay"""
        pipesize = self._compute_pipesize()
        pipesize_line = f"\n    tune.pipesize {pipesize}" if pipesize else ""
        return f"""global
    stats socket /var/run/haproxy.sock mode 660 level admin expose-fd listeners
    no log
    maxconn {self._compute_maxconn()}
    tune.bufsize 16384
    tune.maxpollevents 1024{pipesize_line}
    hard-stop-after 1h
    # cpu-affinity (auto)

defaults
    mode tcp
    timeout connect 5s
    timeout client 30m
    timeout server 30m
    timeout tunnel 1h
    timeout client-fin 5s
    timeout server-fin 5s
    option dontlognull
    option redispatch
    option contstats
    option tcp-smart-accept
    option splice-request
    option splice-response
    option clitcpka
    clitcpka-idle 60s
    clitcpka-intvl 10s
    clitcpka-cnt 3
    option srvtcpka
    srvtcpka-idle 60s
    srvtcpka-intvl 10s
    srvtcpka-cnt 3

resolvers mydns
    nameserver dns1 1.1.1.1:53
    nameserver dns2 8.8.8.8:53
    resolve_retries 3
    timeout resolve 1s
    timeout retry 1s
    hold valid 60s
    hold nx 10s
    hold other 10s

{RULES_START_MARKER}
{RULES_END_MARKER}
"""
    
    def init_config(self) -> tuple[bool, str]:
        """Initialize base HAProxy config if not exists"""
        if not self.config_path.exists():
            with self._config_change_lock:
                self.config_path.parent.mkdir(parents=True, exist_ok=True)
                self._write_config(self._generate_base_config())
            logger.info("HAProxy config initialized")
            return True, "Config initialized"
        return True, "Config already exists"
    
    def full_init(self) -> tuple[bool, str]:
        """Full initialization: create HAProxy config if needed"""
        if self.config_path.exists():
            return True, "Config already exists"
        return self.init_config()
    
    def check_config(self) -> tuple[bool, str]:
        """Validate HAProxy configuration using haproxy -c"""
        if not self.config_path.exists():
            return False, "Config file not found"
        
        # Use host executor to run haproxy check on host
        result = self._executor.execute_sync(
            f"haproxy -c -f {self.config_path}",
            timeout=30
        )
        
        if result.success:
            return True, "Configuration valid"
        
        # Parse error message
        error_msg = result.stderr.strip() if result.stderr else result.stdout.strip()
        if not error_msg:
            error_msg = "Configuration check failed"
        
        return False, error_msg
    
    def is_running(self) -> bool:
        """Check if HAProxy service is running"""
        result = self._executor.execute_sync(
            "systemctl is-active haproxy",
            timeout=10
        )
        return result.success and result.stdout.strip() == "active"
    
    def is_installed(self) -> bool:
        """Check if HAProxy is installed on the system"""
        result = self._executor.execute_sync(
            "command -v haproxy",
            timeout=10
        )
        return result.success and len(result.stdout.strip()) > 0
    
    def is_enabled(self) -> bool:
        """Check if HAProxy service is enabled for autostart"""
        result = self._executor.execute_sync(
            "systemctl is-enabled haproxy",
            timeout=10
        )
        return result.success and result.stdout.strip() == "enabled"
    
    def get_status(self) -> dict:
        """Get HAProxy service status with caching"""
        current_time = time.time()
        
        # Return cached status if still valid
        if current_time - self._status_cache_time < self._status_cache_ttl and self._status_cache:
            return self._status_cache
        
        is_installed = self.is_installed()
        is_running = self.is_running() if is_installed else False
        is_enabled = self.is_enabled() if is_installed else False
        is_valid, config_msg = self.check_config() if is_installed else (False, "HAProxy not installed")
        config_exists = self.config_path.exists()
        
        status_output = ""
        service_logs = ""
        
        if is_installed:
            # Get systemctl status
            status_result = self._executor.execute_sync(
                "systemctl status haproxy --no-pager -l",
                timeout=10
            )
            status_output = status_result.stdout if status_result.stdout else status_result.stderr
            
            # Get recent logs if not running
            if not is_running:
                logs_result = self._executor.execute_sync(
                    "journalctl -u haproxy -n 20 --no-pager",
                    timeout=10
                )
                service_logs = logs_result.stdout if logs_result.success else ""
        else:
            status_output = "HAProxy is not installed. Install with: apt install haproxy"
        
        result = {
            "running": is_running,
            "enabled": is_enabled,  # autostart on boot
            "installed": is_installed,
            "config_valid": is_valid,
            "config_exists": config_exists,
            "config_message": config_msg,
            "config_path": str(self.config_path),
            "status_output": status_output,
            "service_logs": service_logs
        }
        
        # Cache the result
        self._status_cache = result
        self._status_cache_time = current_time

        return result

    def get_stats(self) -> dict:
        """Live stats from the HAProxy stats socket (show stat), read-only"""
        current_time = time.time()
        if current_time - self._stats_cache_time < self._stats_cache_ttl and self._stats_cache:
            return self._stats_cache

        result = self._collect_stats()
        self._stats_cache = result
        self._stats_cache_time = current_time
        return result

    def _collect_stats(self) -> dict:
        socket_path = self._stats_socket_path_from_config()
        if not socket_path:
            return self._stats_unavailable(
                "socket_not_configured",
                "No 'stats socket' line in haproxy.cfg",
            )

        csv_text = None
        connected_path = ""
        for candidate in self._stats_socket_candidates(socket_path):
            try:
                csv_text = self._query_stats_socket("show stat", candidate)
                connected_path = candidate
                break
            except (FileNotFoundError, NotADirectoryError, ConnectionRefusedError):
                continue
            except socket.timeout:
                return self._stats_unavailable("timeout", "Stats socket did not respond in time")
            except OSError as e:
                return self._stats_unavailable("error", str(e))

        if csv_text is None:
            if not self.is_running():
                return self._stats_unavailable("haproxy_stopped", "HAProxy is not running")
            return self._stats_unavailable(
                "socket_unavailable",
                "Stats socket is configured but absent — HAProxy needs a restart to create it",
            )

        result = {
            "available": True,
            "proxies": self._parse_show_stat(csv_text),
        }
        # Версия/аптайм — приятная шапка, но не повод ронять весь ответ
        try:
            result.update(self._parse_show_info(self._query_stats_socket("show info", connected_path)))
        except OSError:
            pass
        return result

    def runtime_command(self, command: str) -> str:
        """Команда CLI HAProxy через stats socket; ответ — как его дал HAProxy."""
        socket_path = self._stats_socket_path_from_config()
        if not socket_path:
            raise StatsSocketUnavailableError("No 'stats socket' line in haproxy.cfg")
        for candidate in self._stats_socket_candidates(socket_path):
            try:
                return self._query_stats_socket(command, candidate)
            except (FileNotFoundError, NotADirectoryError, ConnectionRefusedError):
                continue
        raise StatsSocketUnavailableError("Stats socket is configured but absent — HAProxy needs a restart to create it")

    def read_live_proxies(self) -> list[dict]:
        """Срез show stat мимо кэша get_stats: после смены весов нужен текущий."""
        reply = self.runtime_command("show stat")
        # Ответ без заголовка — сбой чтения, а не конфиг без серверов
        if not reply.lstrip().startswith("#"):
            raise StatsSocketUnavailableError("HAProxy did not answer 'show stat'")
        return self._parse_show_stat(reply)

    def worker_pid(self) -> Optional[str]:
        """Pid воркера, ответившего на сокете: после reload он другой."""
        match = re.search(r"^Pid:\s*(\d+)", self.runtime_command("show info"), re.MULTILINE)
        return match.group(1) if match else None

    def _stats_socket_path_from_config(self) -> Optional[str]:
        match = re.search(r'^\s*stats socket\s+(\S+)', self._read_config(), re.MULTILINE)
        return match.group(1) if match else None

    @staticmethod
    def _stats_socket_candidates(path: str) -> list[str]:
        # Контейнер агента работает с pid: host + privileged, поэтому сокет хоста
        # доступен через /proc/1/root без bind-mount (mount на inode сокета
        # ломался бы при рестарте haproxy: unlink+recreate). /var/run — absolute-симлинк
        # на /run и под /proc/1/root может разрезолвиться в корень контейнера,
        # поэтому первым идёт честный /run-путь.
        run_path = path.replace("/var/run/", "/run/", 1)
        candidates = [f"/proc/1/root{run_path}", f"/proc/1/root{path}", path]
        return list(dict.fromkeys(candidates))

    @staticmethod
    def _query_stats_socket(command: str, socket_path: str) -> str:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(STATS_SOCKET_TIMEOUT_SEC)
        try:
            sock.connect(socket_path)
            sock.sendall(command.encode() + b"\n")
            chunks = []
            total = 0
            # HAProxy закрывает соединение после ответа — читаем до EOF
            while total < STATS_MAX_RESPONSE_BYTES:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            return b"".join(chunks).decode('utf-8', errors='replace')
        finally:
            sock.close()

    @staticmethod
    def _stat_int(value: Optional[str]) -> Optional[int]:
        if not value:
            return None
        try:
            return int(value)
        except ValueError:
            return None

    @classmethod
    def _parse_show_stat(cls, csv_text: str) -> list[dict]:
        lines = [line for line in csv_text.splitlines() if line.strip()]
        if not lines or not lines[0].startswith("#"):
            return []
        lines[0] = lines[0].lstrip("#").strip()

        def as_int(value: Optional[str]) -> int:
            return cls._stat_int(value) or 0

        proxies: dict[str, dict] = {}
        for row in csv.DictReader(lines):
            pxname = row.get("pxname")
            svname = row.get("svname")
            if not pxname or not svname:
                continue

            kind = {"FRONTEND": "frontend", "BACKEND": "backend"}.get(svname, "server")
            entry = {
                "name": svname,
                "kind": kind,
                "status": row.get("status") or "",
                "check_status": row.get("check_status") or None,
                "addr": (row.get("addr") or None) if kind == "server" else None,
                "scur": as_int(row.get("scur")),
                "smax": as_int(row.get("smax")),
                "slim": cls._stat_int(row.get("slim")),
                "stot": as_int(row.get("stot")),
                "rate": as_int(row.get("rate")),
                "rate_max": as_int(row.get("rate_max")),
                "bin": as_int(row.get("bin")),
                "bout": as_int(row.get("bout")),
                "econ": cls._stat_int(row.get("econ")),
                "eresp": cls._stat_int(row.get("eresp")),
                "weight": cls._stat_int(row.get("weight")),
                "backup": row.get("bck") == "1",
                "lastchg": cls._stat_int(row.get("lastchg")),
                "downtime": cls._stat_int(row.get("downtime")),
                "chkdown": cls._stat_int(row.get("chkdown")),
            }

            proxy = proxies.setdefault(pxname, {
                "name": pxname, "mode": None,
                "frontend": None, "backend": None, "servers": [],
            })
            if row.get("mode"):
                proxy["mode"] = row["mode"]
            if kind == "frontend":
                proxy["frontend"] = entry
            elif kind == "backend":
                proxy["backend"] = entry
            else:
                proxy["servers"].append(entry)

        return list(proxies.values())

    @classmethod
    def _parse_show_info(cls, text: str) -> dict:
        info = {}
        for line in text.splitlines():
            key, sep, value = line.partition(":")
            if sep:
                info[key.strip()] = value.strip()
        return {
            "haproxy_version": info.get("Version") or None,
            "uptime_sec": cls._stat_int(info.get("Uptime_sec")),
            "curr_conns": cls._stat_int(info.get("CurrConns")),
        }

    @staticmethod
    def _stats_unavailable(reason: str, message: str) -> dict:
        return {"available": False, "reason": reason, "message": message, "proxies": []}

    def get_logs(self, tail: int = 100) -> str:
        """Get HAProxy service logs via journalctl"""
        result = self._executor.execute_sync(
            f"journalctl -u haproxy -n {tail} --no-pager",
            timeout=30
        )
        
        if result.success:
            return result.stdout
        return f"Failed to get logs: {result.stderr or result.error}"
    
    def reload(self, auto_start: bool = True) -> tuple[bool, str]:
        """Reload HAProxy configuration via systemctl
        
        Args:
            auto_start: If True, start service if stopped. If False, skip reload silently.
        
        Returns: (success, message)
        """
        is_valid, config_error = self.check_config()
        if not is_valid:
            return False, f"Config error: {config_error}"
        
        if not self.is_installed():
            return False, "HAProxy is not installed"
        
        if not self.is_running():
            if auto_start:
                # Start service if not running
                return self.start_haproxy()
            # Service not running - config saved, no reload needed
            return True, "Config saved (HAProxy not running)"
        
        # Reload running service
        result = self._executor.execute_sync(
            "systemctl reload haproxy",
            timeout=30
        )
        
        # Invalidate status cache
        self._status_cache = None
        
        if result.success:
            logger.info("HAProxy reloaded via systemctl")
            return True, "HAProxy reloaded successfully"
        
        error_msg = result.stderr or result.stdout or "Reload failed"
        logger.error(f"HAProxy reload failed: {error_msg}")
        return False, f"Reload failed: {error_msg}"
    
    def restart(self) -> tuple[bool, str]:
        """Restart HAProxy service via systemctl"""
        if not self.is_installed():
            return False, "HAProxy is not installed"
        
        result = self._executor.execute_sync(
            "systemctl restart haproxy",
            timeout=30
        )
        
        # Invalidate status cache
        self._status_cache = None
        
        if result.success:
            logger.info("HAProxy restarted via systemctl")
            return True, "HAProxy restarted successfully"
        
        error_msg = result.stderr or result.stdout or "Restart failed"
        logger.error(f"HAProxy restart failed: {error_msg}")
        return False, f"Restart failed: {error_msg}"
    
    def start_haproxy(self) -> tuple[bool, str]:
        """Start HAProxy service via systemctl and enable autostart"""
        if not self.is_installed():
            return False, "HAProxy is not installed. Install with: apt install haproxy"
        
        if self.is_running():
            # Ensure autostart is enabled even if already running
            self._executor.execute_sync("systemctl enable haproxy", timeout=10)
            return True, "HAProxy is already running"
        
        # Check config before starting
        if not self.config_path.exists():
            return False, f"HAProxy config not found at {self.config_path}. Create config first."
        
        is_valid, config_error = self.check_config()
        if not is_valid:
            return False, f"Config validation failed: {config_error}"
        
        result = self._executor.execute_sync(
            "systemctl start haproxy",
            timeout=30
        )
        
        # Invalidate status cache
        self._status_cache = None
        
        if result.success:
            # Verify it actually started
            time.sleep(0.5)
            if self.is_running():
                # Enable autostart on boot
                enable_result = self._executor.execute_sync(
                    "systemctl enable haproxy",
                    timeout=10
                )
                if enable_result.success:
                    logger.info("HAProxy started and enabled for autostart")
                    return True, "HAProxy started successfully (autostart enabled)"
                else:
                    logger.warning(f"HAProxy started but failed to enable autostart: {enable_result.stderr}")
                    return True, "HAProxy started (warning: autostart not enabled)"
            else:
                # Get logs to understand why it failed
                logs = self.get_logs(tail=20)
                logger.error(f"HAProxy failed to start. Logs: {logs}")
                return False, "HAProxy failed to start. Check logs for details."
        
        error_msg = result.stderr or result.stdout or "Start failed"
        logger.error(f"HAProxy start failed: {error_msg}")
        return False, f"Failed to start: {error_msg}"
    
    def stop_haproxy(self) -> tuple[bool, str]:
        """Stop HAProxy service via systemctl and disable autostart"""
        if not self.is_installed():
            return True, "HAProxy is not installed"
        
        if not self.is_running():
            self._executor.execute_sync("systemctl disable haproxy", timeout=10)
            return True, "HAProxy is already stopped"
        
        result = self._executor.execute_sync(
            "systemctl stop haproxy",
            timeout=30
        )
        
        self._status_cache = None
        
        if result.success:
            disable_result = self._executor.execute_sync(
                "systemctl disable haproxy",
                timeout=10
            )
            if disable_result.success:
                logger.info("HAProxy stopped and disabled autostart")
                return True, "HAProxy stopped successfully (autostart disabled)"
            else:
                logger.warning(f"HAProxy stopped but failed to disable autostart: {disable_result.stderr}")
                return True, "HAProxy stopped (warning: autostart still enabled)"
        
        error_msg = result.stderr or result.stdout or "Stop failed"
        logger.error(f"HAProxy stop failed: {error_msg}")
        return False, f"Failed to stop: {error_msg}"
    
    def _temporary_stop(self) -> tuple[bool, str]:
        """Stop HAProxy without changing autostart state (for cert operations)"""
        if not self.is_installed():
            return True, "HAProxy is not installed"
        
        if not self.is_running():
            return True, "HAProxy is already stopped"
        
        result = self._executor.execute_sync(
            "systemctl stop haproxy",
            timeout=30
        )
        
        self._status_cache = None
        
        if result.success:
            logger.info("HAProxy temporarily stopped (autostart unchanged)")
            return True, "HAProxy stopped temporarily"
        
        error_msg = result.stderr or result.stdout or "Stop failed"
        logger.error(f"HAProxy temporary stop failed: {error_msg}")
        return False, f"Failed to stop: {error_msg}"
    
    def _temporary_start(self) -> tuple[bool, str]:
        """Start HAProxy without changing autostart state (for cert operations)"""
        if not self.is_installed():
            return False, "HAProxy is not installed"
        
        if self.is_running():
            return True, "HAProxy is already running"
        
        if not self.config_path.exists():
            return False, f"HAProxy config not found at {self.config_path}"
        
        is_valid, config_error = self.check_config()
        if not is_valid:
            return False, f"Config validation failed: {config_error}"
        
        result = self._executor.execute_sync(
            "systemctl start haproxy",
            timeout=30
        )
        
        self._status_cache = None
        
        if result.success:
            time.sleep(0.5)
            if self.is_running():
                logger.info("HAProxy temporarily started (autostart unchanged)")
                return True, "HAProxy started"
            else:
                return False, "HAProxy failed to start"
        
        error_msg = result.stderr or result.stdout or "Start failed"
        logger.error(f"HAProxy temporary start failed: {error_msg}")
        return False, f"Failed to start: {error_msg}"
    
    @staticmethod
    def _parse_server_opt(opts: str, name: str, cast=str, default=None):
        m = re.search(rf'{name}\s+(\S+)', opts)
        return cast(m.group(1)) if m else default

    def _parse_server_line(self, line: str) -> BackendServer | None:
        m = re.match(r'\s*server\s+(\S+)\s+(\S+):(\d+)(.*)', line)
        if not m:
            return None
        srv_name, addr, port, opts = m.groups()
        return BackendServer(
            name=srv_name, address=addr, port=int(port),
            weight=self._parse_server_opt(opts, "weight", int, 1),
            maxconn=self._parse_server_opt(opts, "maxconn", int, None),
            check="check" in opts.split(),
            inter=self._parse_server_opt(opts, "inter", str, "5s"),
            fall=self._parse_server_opt(opts, "fall", int, 3),
            rise=self._parse_server_opt(opts, "rise", int, 2),
            send_proxy="send-proxy-v2" not in opts and "send-proxy" in opts,
            send_proxy_v2="send-proxy-v2" in opts,
            backup="backup" in opts.split(),
            slowstart=self._parse_server_opt(opts, "slowstart", str, None),
            disabled="disabled" in opts.split(),
        )

    def _parse_balancer_options(self, block: str) -> BalancerOptions:
        opts = BalancerOptions()
        bal_m = re.search(r'balance\s+(\S+?)(?:\((\S+?)\))?(?:\s|$)', block)
        if bal_m:
            opts.algorithm = bal_m.group(1)
            opts.algorithm_param = bal_m.group(2)
        ht_m = re.search(r'hash-type\s+(\S+)', block)
        if ht_m:
            opts.hash_type = ht_m.group(1)
        if re.search(r'option\s+tcp-check', block):
            opts.health_check_type = "tcp-check"
        hc_m = re.search(r'option\s+httpchk\s+(\S+)\s+(\S+)', block)
        if hc_m:
            opts.health_check_type = "httpchk"
            opts.httpchk_method = hc_m.group(1)
            opts.httpchk_uri = hc_m.group(2)
        exp_m = re.search(r'http-check\s+expect\s+(.+)', block)
        if exp_m:
            opts.httpchk_expect = exp_m.group(1).strip()
        cookie_m = re.search(r'^\s+cookie\s+(\S+)\s+(.+)', block, re.MULTILINE)
        if cookie_m:
            opts.sticky_type = "cookie"
            opts.cookie_name = cookie_m.group(1)
            opts.cookie_options = cookie_m.group(2).strip()
        st_m = re.search(r'stick-table\s+type\s+(\S+)\s+size\s+(\S+)\s+expire\s+(\S+)', block)
        if st_m:
            opts.sticky_type = "stick-table"
            opts.stick_table_type = st_m.group(1)
            opts.stick_table_size = st_m.group(2)
            opts.stick_table_expire = st_m.group(3)
        opts.redispatch = bool(re.search(r'option\s+redispatch', block))
        opts.allbackups = bool(re.search(r'option\s+allbackups', block))
        ret_m = re.search(r'retries\s+(\d+)', block)
        if ret_m:
            opts.retries = int(ret_m.group(1))
        fc_m = re.search(r'fullconn\s+(\d+)', block)
        if fc_m:
            opts.fullconn = int(fc_m.group(1))
        tq_m = re.search(r'timeout\s+queue\s+(\S+)', block)
        if tq_m:
            opts.timeout_queue = tq_m.group(1)
        return opts

    def parse_rules(self) -> list[HAProxyRule]:
        """Parse rules from config"""
        content = self._read_config()
        if not content:
            return []

        rules = []

        frontend_pattern = re.compile(
            r'^frontend\s+(tcp|https)_(\S+)\s*\n(.*?)(?=^frontend|^backend|\Z)',
            re.MULTILINE | re.DOTALL
        )
        backend_pattern = re.compile(
            r'^backend\s+backend_(tcp|https)_(\S+)\s*\n(.*?)(?=^frontend|^backend|\Z)',
            re.MULTILINE | re.DOTALL
        )

        frontends = {}
        for match in frontend_pattern.finditer(content):
            rule_type, name, block = match.groups()
            # Панель может привязать правило к IP сервера: `bind 1.1.1.1:443,1.1.1.2:443`
            port_match = re.search(r'^\s*bind\s+[^\s:,]*:(\d+)', block, re.MULTILINE)
            cert_match = re.search(r'ssl\s+crt\s+/etc/letsencrypt/live/([^/]+)/combined\.pem', block) if rule_type == "https" else None
            bind_line_match = re.search(r'^\s*bind\s+.+$', block, re.MULTILINE)
            accept_proxy = bool(bind_line_match and 'accept-proxy' in bind_line_match.group(0))

            frontends[name] = {
                "type": rule_type,
                "port": int(port_match.group(1)) if port_match else 0,
                "cert_domain": cert_match.group(1) if cert_match else None,
                "accept_proxy": accept_proxy,
            }

        for match in backend_pattern.finditer(content):
            rule_type, name, block = match.groups()
            if name not in frontends:
                continue

            fe = frontends[name]
            server_lines = re.findall(r'^\s*server\s+.+', block, re.MULTILINE)
            has_balance = bool(re.search(r'^\s*balance\s+', block, re.MULTILINE))

            if len(server_lines) > 1 or has_balance:
                servers = []
                for line in server_lines:
                    srv = self._parse_server_line(line)
                    if srv:
                        servers.append(srv)
                balancer_options = self._parse_balancer_options(block)
                rules.append(HAProxyRule(
                    name=name, rule_type=fe["type"], listen_port=fe["port"],
                    target_ip=servers[0].address if servers else "",
                    target_port=servers[0].port if servers else 0,
                    cert_domain=fe["cert_domain"],
                    accept_proxy=fe["accept_proxy"],
                    is_balancer=True, servers=servers, balancer_options=balancer_options,
                ))
            else:
                server_match = re.search(r'server\s+\S+\s+(\S+):(\d+)', block)
                if server_match:
                    target_ssl = bool(re.search(r'server\s+\S+\s+\S+:\d+\s+ssl', block))
                    send_proxy = bool(re.search(r'send-proxy', block))
                    rules.append(HAProxyRule(
                        name=name, rule_type=fe["type"], listen_port=fe["port"],
                        target_ip=server_match.group(1),
                        target_port=int(server_match.group(2)),
                        cert_domain=fe["cert_domain"],
                        target_ssl=target_ssl, send_proxy=send_proxy,
                        accept_proxy=fe["accept_proxy"],
                    ))

        return rules
    
    def rule_exists(self, name: str) -> bool:
        """Check if rule with name exists"""
        return any(r.name == name for r in self.parse_rules())
    
    def get_rule(self, name: str) -> Optional[HAProxyRule]:
        """Get rule by name"""
        for rule in self.parse_rules():
            if rule.name == name:
                return rule
        return None
    
    @staticmethod
    def _extract_parent_domain(domain: str) -> str:
        """Extract parent domain: sub.example.com -> example.com"""
        parts = domain.split('.')
        if len(parts) <= 2:
            return domain
        return '.'.join(parts[1:])

    def _resolve_cert_domain(self, cert_domain: str, use_wildcard: bool) -> str:
        """Resolve actual cert domain, checking wildcard parent if needed."""
        if use_wildcard:
            return self._extract_parent_domain(cert_domain)
        return cert_domain

    def _get_cert_path(self, domain: str) -> Path:
        """Get path to combined certificate for domain"""
        # Try to find actual cert directory (may have -0001 suffix)
        cert_dir = self._find_cert_dir(domain)
        if cert_dir:
            return cert_dir / "combined.pem"
        return self.certs_dir / domain / "combined.pem"
    
    def _create_combined_cert(self, domain: str) -> Optional[Path]:
        """Create combined cert for HAProxy in /etc/letsencrypt/live/{domain}/"""
        # Find actual cert directory (may have -0001 suffix)
        cert_dir = self._find_cert_dir(domain)
        if not cert_dir:
            cert_dir = self.certs_dir / domain
        
        fullchain = cert_dir / "fullchain.pem"
        privkey = cert_dir / "privkey.pem"
        
        if not fullchain.exists():
            logger.warning(f"Certificate fullchain.pem not found for {domain} at {fullchain}")
            return None
        
        if not privkey.exists():
            logger.warning(f"Certificate privkey.pem not found for {domain} at {privkey}")
            return None
        
        try:
            combined = cert_dir / "combined.pem"
            content = fullchain.read_text() + privkey.read_text()
            combined.write_text(content)
            combined.chmod(0o600)
            self._invalidate_cert_info(cert_dir)
            logger.info(f"Created/updated combined cert for {domain} at {combined}")
            return combined
        except Exception as e:
            logger.error(f"Failed to create combined cert for {domain}: {e}")
            return None

    def _rebuild_combined_cert(self, domain: str) -> Optional[RebuiltCert]:
        before = self._file_bytes(self._get_cert_path(domain))
        combined = self._create_combined_cert(domain)
        if combined is None:
            return None
        return RebuiltCert(combined, self._file_bytes(combined) != before)

    @staticmethod
    def _file_bytes(path: Path) -> Optional[bytes]:
        try:
            return path.read_bytes()
        except OSError:
            return None

    def refresh_certificate(self, combined: Path) -> bool:
        """Изменившийся на диске сертификат — в работающий HAProxy без reload. True — reload
        из-за этого файла не нужен; False — без reload HAProxy отдавал бы старый сертификат."""
        if not self.is_running():
            return True
        try:
            pem_lines = [line for line in combined.read_text(encoding='utf-8').splitlines() if line.strip()]
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("Cannot read certificate %s for HAProxy: %s", combined, e)
            return False

        path = str(combined)
        try:
            with self.config_settled():
                if path not in self._listed_ssl_certs():
                    # Путь в конфиге панели начинается со своего каталога сертификатов, поэтому
                    # сверяется хвост: HAProxy держит файл под другим путём — помочь может только reload
                    referenced = f"/{combined.parent.name}/{combined.name}" in self._read_config()
                    if referenced:
                        logger.info("HAProxy does not list certificate %s the config refers to, "
                                    "falling back to reload", path)
                    return not referenced
                refusal = self._replace_ssl_cert(path, pem_lines)
                if refusal is not None:
                    self.runtime_command(f"abort ssl cert {path}")
                    logger.warning("HAProxy refused certificate %s, falling back to reload: %s",
                                   path, refusal.strip())
                    return False
        except OSError as e:
            logger.warning("HAProxy socket failed while replacing certificate %s: %s", path, e)
            return False
        logger.info("Certificate %s replaced in HAProxy without reload", path)
        return True

    def _listed_ssl_certs(self) -> set[str]:
        # Строка «*путь» — незавершённая транзакция, а не загруженный файл
        return {line.strip() for line in self.runtime_command("show ssl cert").splitlines()}

    def _replace_ssl_cert(self, path: str, pem_lines: list[str]) -> Optional[str]:
        """set + commit ssl cert; ответ HAProxy, если он отказал, иначе None."""
        # Ввод после «<<» кончается первой пустой строкой, поэтому внутри PEM их нет, а
        # завершающую даёт перевод строки, который _query_stats_socket ставит после команды
        payload = "\n".join(pem_lines)
        reply = self.runtime_command(f"set ssl cert {path} <<\n{payload}\n")
        if not any(marker in reply for marker in SSL_CERT_TRANSACTION_OPENED):
            return reply
        reply = self.runtime_command(f"commit ssl cert {path}")
        return None if SSL_CERT_COMMITTED in reply else reply

    def _load_certificates(self, rebuilt: list[RebuiltCert], haproxy_restarted: bool = False) -> None:
        """Пересобранные сертификаты — в работающий HAProxy: изменившиеся файлы и те, что он отдаёт
        не такими, как на диске, идут через сокет, а не принятые им — одним reload.

        Сверка с отданным догоняет то, что пропускает сравнение байтов одного прогона: прошлый отказ
        с несработавшим reload, сбой агента между записью и загрузкой, второе имя того же каталога,
        ручной старт HAProxy, пока он стоял под certbot."""
        if not rebuilt or not self.is_running():
            return
        # Поднятый после certbot HAProxy прочитал новые файлы сам: по байтам грузить нечего
        changed = [] if haproxy_restarted else [cert.path for cert in rebuilt if cert.rewritten]
        # Reload не подхватит чужой непроверенный конфиг, транзакция сертификата не попадёт на reload
        with self.config_settled():
            stale = self._stale_certificates([cert.path for cert in rebuilt if cert.path not in changed])
            # Сначала все через сокет: не пройди reload, принятые уже работают
            refused = [combined for combined in changed + stale if not self.refresh_certificate(combined)]
            if not refused:
                return
            success, message = self._reload_from_file(auto_start=False)
            if not success:
                logger.error("HAProxy still serves old certificates %s: %s",
                             ", ".join(map(str, refused)), message)

    def _stale_certificates(self, files: list[Path]) -> list[Path]:
        """Файлы, под чьим путём HAProxy отдаёт другой сертификат; список путей — один на прогон."""
        if not files:
            return []
        try:
            listed = self._listed_ssl_certs()
        except OSError as e:
            logger.warning("HAProxy socket failed while listing certificates: %s", e)
            return []
        return [combined for combined in files if str(combined) in listed and self._serves_stale(combined)]

    def _serves_stale(self, combined: Path) -> bool:
        # При сомнении — не устарел: главный признак остаётся смена байтов, а неожиданный формат
        # ответа или файла не должен оборачиваться reload на каждом прогоне
        on_disk = self._file_fingerprint(combined)
        if on_disk is None:
            return False
        path = str(combined)
        try:
            match = _SSL_CERT_FINGERPRINT.search(self.runtime_command(f"show ssl cert {path}"))
        except OSError as e:
            logger.warning("HAProxy socket failed while checking certificate %s: %s", path, e)
            return False
        if match is None or match.group(1).lower() == on_disk:
            return False
        logger.info("HAProxy serves another certificate than %s holds", path)
        return True

    @staticmethod
    def _file_fingerprint(combined: Path) -> Optional[str]:
        # Первый сертификат файла HAProxy отдаёт клиентам, его отпечаток и печатает show ssl cert <путь>
        try:
            return x509.load_pem_x509_certificate(combined.read_bytes()).fingerprint(hashes.SHA1()).hex()
        except (OSError, ValueError):
            return None

    def add_rule(self, rule: HAProxyRule) -> tuple[bool, str]:
        """Add new rule to config"""
        if self.rule_exists(rule.name):
            return False, f"Rule '{rule.name}' already exists"
        
        if not re.match(r'^[a-zA-Z0-9_-]+$', rule.name):
            return False, "Invalid rule name (use a-z, A-Z, 0-9, -, _)"
        
        if not 1 <= rule.listen_port <= 65535:
            return False, "Invalid listen port"
        
        if not 1 <= rule.target_port <= 65535:
            return False, "Invalid target port"
        
        with self._config_rollback() as rollback:
            content = self._read_config()

            if not content:
                # No config exists - initialize with base config
                self.init_config()
                content = self._read_config()
            elif RULES_START_MARKER not in content:
                # Config exists but doesn't have our markers - add them at the end
                logger.info("Adding rule markers to existing config")
                content = content.rstrip() + f"\n\n{RULES_START_MARKER}\n{RULES_END_MARKER}\n"
                self._write_config(content)

            # Ensure resolvers section exists for domain targets
            if self._is_domain(rule.target_ip) and 'resolvers mydns' not in content:
                resolvers_block = (
                    "\nresolvers mydns\n"
                    "    nameserver dns1 1.1.1.1:53\n"
                    "    nameserver dns2 8.8.8.8:53\n"
                    "    resolve_retries 3\n"
                    "    timeout resolve 1s\n"
                    "    timeout retry 1s\n"
                    "    hold valid 60s\n"
                    "    hold nx 10s\n"
                    "    hold other 10s\n"
                )
                content = content.replace(RULES_START_MARKER, resolvers_block + "\n" + RULES_START_MARKER)
                self._write_config(content)

            frontend_name = f"{rule.rule_type}_{rule.name}"
            backend_name = f"backend_{rule.rule_type}_{rule.name}"

            resolver_opts = " resolvers mydns resolve-prefer ipv4 init-addr none" if self._is_domain(rule.target_ip) else ""
            accept_proxy_opt = " accept-proxy" if rule.accept_proxy else ""

            if rule.rule_type == "tcp":
                server_opts = ""
                if rule.send_proxy:
                    server_opts += " send-proxy check-send-proxy"
                server_opts += " check inter 5s fall 3 rise 2"

                new_block = f"""
frontend {frontend_name}
    bind *:{rule.listen_port}{accept_proxy_opt}
    mode tcp
    default_backend {backend_name}

backend {backend_name}
    mode tcp
    option tcp-check
    server srv1 {rule.target_ip}:{rule.target_port}{resolver_opts}{server_opts}
"""
            else:
                if not rule.cert_domain:
                    rollback()
                    return False, "Certificate domain required for HTTPS"

                resolved_domain = self._resolve_cert_domain(rule.cert_domain, rule.use_wildcard)

                cert_path = self._get_cert_path(resolved_domain)
                if not cert_path.exists():
                    created = self._create_combined_cert(resolved_domain)
                    if not created:
                        rollback()
                        if rule.use_wildcard:
                            return False, f"Wildcard certificate for {resolved_domain} not found (looked in {self.certs_dir / resolved_domain})"
                        return False, f"Certificate for {rule.cert_domain} not found"
                    cert_path = created

                server_line = f"server srv1 {rule.target_ip}:{rule.target_port}"
                if rule.target_ssl:
                    server_line += f" ssl verify none sni str({rule.target_ip})"
                server_line += resolver_opts

                new_block = f"""
frontend {frontend_name}
    bind *:{rule.listen_port} ssl crt {cert_path}{accept_proxy_opt}
    mode http
    default_backend {backend_name}

backend {backend_name}
    mode http
    http-request set-header Host {rule.target_ip}
    http-request set-header X-Forwarded-Proto https
    http-request set-header X-Forwarded-For %[src]
    {server_line}
"""

            content = content.replace(RULES_END_MARKER, new_block + RULES_END_MARKER)
            self._write_config(self._with_dest_ban(content))

            is_valid, error = self.check_config()
            if not is_valid:
                rollback()
                return False, f"Config validation failed: {error}"

            # Reload with auto_start=False - don't fail if service not running
            success, reload_msg = self._reload_from_file(auto_start=False)
            if not success:
                rollback()
                return False, f"Reload failed: {reload_msg}"

        # Return message based on reload result
        if self._left_stopped(reload_msg):
            return True, f"Rule created ({reload_msg})"
        return True, "Rule created"

    def delete_rule(self, name: str) -> tuple[bool, str]:
        """Delete rule from config"""
        rule = self.get_rule(name)
        if not rule:
            return False, f"Rule '{name}' not found"

        with self._config_rollback() as rollback:
            content = self._read_config()

            frontend_name = f"{rule.rule_type}_{name}"
            backend_name = f"backend_{rule.rule_type}_{name}"

            content = re.sub(
                rf'^frontend\s+{re.escape(frontend_name)}\s*\n.*?(?=^frontend|^backend|{re.escape(RULES_END_MARKER)})',
                '', content, flags=re.MULTILINE | re.DOTALL
            )
            content = re.sub(
                rf'^backend\s+{re.escape(backend_name)}\s*\n.*?(?=^frontend|^backend|{re.escape(RULES_END_MARKER)})',
                '', content, flags=re.MULTILINE | re.DOTALL
            )
            content = re.sub(r'\n{3,}', '\n\n', content)

            # Второй набор удалённого правила остался бы в файле секцией без хозяина
            self._write_config(self._with_dest_ban(content))

            is_valid, error = self.check_config()
            if not is_valid:
                rollback()
                return False, f"Config validation failed: {error}"

            # Reload with auto_start=False - don't fail if service not running
            success, reload_msg = self._reload_from_file(auto_start=False)
            if not success:
                rollback()
                return False, f"Reload failed: {reload_msg}"

        # Return message based on reload result
        if self._left_stopped(reload_msg):
            return True, f"Rule deleted ({reload_msg})"
        return True, "Rule deleted"
    
    def update_rule(self, name: str, updates: dict) -> tuple[bool, str]:
        """Update rule fields. Recreates rule block if type changes."""
        rule = self.get_rule(name)
        if not rule:
            return False, f"Rule '{name}' not found"
        
        new_type = updates.get("rule_type", rule.rule_type)
        new_cert_domain = updates.get("cert_domain", rule.cert_domain)
        new_target_ssl = updates.get("target_ssl", rule.target_ssl)
        new_send_proxy = updates.get("send_proxy", rule.send_proxy)
        new_accept_proxy = updates.get("accept_proxy", rule.accept_proxy)
        new_use_wildcard = updates.get("use_wildcard", rule.use_wildcard)

        type_changed = new_type != rule.rule_type
        cert_changed = new_cert_domain != rule.cert_domain
        ssl_changed = new_target_ssl != rule.target_ssl
        proxy_changed = new_send_proxy != rule.send_proxy
        accept_proxy_changed = new_accept_proxy != rule.accept_proxy
        wildcard_changed = new_use_wildcard != rule.use_wildcard

        if type_changed or cert_changed or ssl_changed or proxy_changed or accept_proxy_changed or wildcard_changed:
            if new_type == "https" and not new_cert_domain:
                return False, "Certificate domain required for HTTPS rules"

            new_rule = HAProxyRule(
                name=name,
                rule_type=new_type,
                listen_port=updates.get("listen_port", rule.listen_port),
                target_ip=updates.get("target_ip", rule.target_ip),
                target_port=updates.get("target_port", rule.target_port),
                cert_domain=new_cert_domain if new_type == "https" else None,
                target_ssl=new_target_ssl,
                send_proxy=new_send_proxy,
                accept_proxy=new_accept_proxy,
                use_wildcard=new_use_wildcard,
            )
            
            # Delete old rule and add new one
            success, msg = self.delete_rule(name)
            if not success:
                return False, f"Failed to delete old rule: {msg}"
            
            success, msg = self.add_rule(new_rule)
            if not success:
                return False, f"Failed to create new rule: {msg}"
            
            return True, f"Rule recreated with new type: {new_type}"
        
        # Simple field updates (no type change) - use regex replacement
        with self._config_rollback() as rollback:
            content = self._read_config()

            frontend_name = f"{rule.rule_type}_{name}"
            backend_name = f"backend_{rule.rule_type}_{name}"

            if "listen_port" in updates:
                port = updates["listen_port"]
                if not 1 <= port <= 65535:
                    return False, "Invalid listen port"
                content = re.sub(
                    rf'(frontend\s+{re.escape(frontend_name)}.*?bind\s+\*:)\d+',
                    rf'\g<1>{port}', content, flags=re.DOTALL
                )

            if "target_ip" in updates:
                ip = updates["target_ip"]
                content = re.sub(
                    rf'(backend\s+{re.escape(backend_name)}.*?server\s+\S+\s+)\S+:(\d+)',
                    rf'\g<1>{ip}:\2', content, flags=re.DOTALL
                )

            if "target_port" in updates:
                port = updates["target_port"]
                if not 1 <= port <= 65535:
                    return False, "Invalid target port"
                content = re.sub(
                    rf'(backend\s+{re.escape(backend_name)}.*?server\s+\S+\s+\S+:)\d+',
                    rf'\g<1>{port}', content, flags=re.DOTALL
                )

            # Нормализация: send-proxy без check-send-proxy
            if new_send_proxy:
                lines = content.split('\n')
                for i, line in enumerate(lines):
                    if 'send-proxy' in line and 'check-send-proxy' not in line:
                        lines[i] = line.replace('send-proxy', 'send-proxy check-send-proxy')
                content = '\n'.join(lines)

            self._write_config(self._with_dest_ban(content))

            is_valid, error = self.check_config()
            if not is_valid:
                rollback()
                return False, f"Config validation failed: {error}"

            # Reload with auto_start=False - don't fail if service not running
            success, reload_msg = self._reload_from_file(auto_start=False)
            if not success:
                rollback()
                return False, f"Reload failed: {reload_msg}"

        # Return message based on reload result
        if self._left_stopped(reload_msg):
            return True, f"Rule updated ({reload_msg})"
        return True, "Rule updated"
    
    def get_config(self) -> str:
        """Get full config content"""
        return self._read_config()
    
    def apply_config(self, config_content: str, reload_after: bool = True, ensure_started: bool = False) -> tuple[bool, str, bool]:
        """Apply HAProxy config from panel.

        Args:
            config_content: Full config content
            reload_after: Whether to reload HAProxy after applying
            ensure_started: Start HAProxy if stopped (enable autostart) instead of leaving it down

        Returns: (success, message, reloaded)
        """
        try:
            config_content = self._prepare_config(config_content)
        except Exception as e:
            return False, f"Failed to write config: {e}", False

        # Панель шлёт конфиг при любом сохранении правила, даже без правок. Reload
        # поднял бы новый воркер — сбросил веса и счётчики, а старый через
        # hard-stop-after оборвал бы долгие VPN-сессии
        if not ensure_started and self._is_loaded(config_content):
            self._sync_silent_drop_guard(config_content)
            return True, CONFIG_UNCHANGED_MESSAGE, False

        # Фоновые круги шлют команды HAProxy по файлу на диске, а он до конца правки может
        # откатиться: круг, прошедший в этом окне, менял бы HAProxy в обход отката
        with self._config_change_lock:
            return self._change_config(config_content, reload_after, ensure_started)

    def _change_config(self, config_content: str, reload_after: bool, ensure_started: bool) -> tuple[bool, str, bool]:
        """Запись, проверка и применение нового конфига; ответ — как у apply_config."""
        # До записи: запись стирает знание о загруженном конфиге, а план и откат считаются от него
        loaded = self.loaded_config()
        live_plan = self._live_plan(loaded, config_content) if reload_after and not ensure_started else None

        with self._config_rollback() as rollback:
            try:
                self._write_config(config_content)
            except Exception as e:
                self._roll_back_untouched(rollback, loaded)
                return False, f"Failed to write config: {e}", False

            # Validate config
            is_valid, error = self.check_config()
            if not is_valid:
                self._roll_back_untouched(rollback, loaded)
                return False, f"Config validation failed: {error}", False

            # До reload: иначе новые воркеры успели бы выпустить RST наружу
            self._sync_silent_drop_guard(config_content)

            if not reload_after:
                return True, "Config applied (reload skipped)", False

            if isinstance(live_plan, LivePlan):
                refusal = self._apply_live(live_plan)
                if refusal is None:
                    self._remember_loaded(config_content)
                    return True, f"Config applied without reload: {live_plan.summary()}", False
            else:
                refusal = live_plan
                if refusal is not None:
                    logger.info("HAProxy config needs a reload: %s", refusal.reason)

            # ensure_started=True поднимает остановленный сервис (start + enable),
            # иначе только reload работающего, а остановленный остаётся лежать
            success, reload_msg = self._reload_from_file(auto_start=ensure_started)
            if not success:
                # Откат и тут: файл мог пройти haproxy -c, но не подняться
                rollback()
                if refusal is not None and refusal.touched:
                    self._owe_reload(refusal.reason, reload_msg)
                return False, f"Reload failed: {reload_msg}", False

        if self._left_stopped(reload_msg):
            return True, f"Config applied ({reload_msg})", False
        self._remember_loaded(config_content)
        # Причина — в журнал синхронизации панели: без неё массовые reload на релеях нечем объяснить
        if refusal is None:
            return True, CONFIG_RELOADED_MESSAGE, True
        return True, f"{CONFIG_RELOADED_MESSAGE} ({refusal.reason})", True

    def _prepare_config(self, content: str) -> str:
        """Конфиг панели с поправками под этот сервер — ровно то, что ляжет на диск."""
        # Первым: остальные поправки (resolvers у доменов) достаются и строкам второго набора
        content = self._with_dest_ban(content)
        content = self._patch_dns_resolvers(content)
        content = self._ensure_global_maxconn(content)
        content = self._ensure_global_pipesize(content)
        content = cpu_affinity.apply(content, psutil.cpu_count() or 1)
        return self._normalize_config(self._add_silent_drop_rst_ttl(content))

    @property
    def dest_ban_acl_path(self) -> Path:
        """Список пойманных клиентов для ACL запрета назначений: лежит рядом с конфигом."""
        return self.config_path.with_name(ACL_FILE_NAME)

    def dest_ban_refusal(self) -> Optional[str]:
        """Почему запрет назначений на этой ноде не действует; None — действует."""
        return self._dest_ban_node_refusal() or self._dest_ban_insert_error

    def _dest_ban_node_refusal(self) -> Optional[str]:
        policy = get_policy()
        # Запрет приходит через раздел ipset; без этой проверки он менял бы конфиг в обход закрытого haproxy
        if not policy.unrestricted and policy.grants.get(Domain.HAPROXY, Access.NONE) is not Access.WRITE:
            return "HAProxy changes are closed by NODE_CAPABILITIES"
        version = self._haproxy_version()
        if version is None:
            return DEST_BAN_VERSION_UNKNOWN
        if version < LIVE_MIN_HAPROXY:
            return (f"HAProxy {'.'.join(map(str, version))} is older than "
                    f"{'.'.join(map(str, LIVE_MIN_HAPROXY))}")
        return None

    def _dest_ban_destinations(self) -> Optional[frozenset[str]]:
        """Адреса для вставки. Пусто — вставок быть не должно. None — сейчас этого не узнать, и
        конфиг остаётся как есть: `haproxy -v`, не ответивший один раз, — не «HAProxy старый»,
        и вставку из-за такого сбоя не снимают."""
        destinations = get_dest_ban_state().destinations
        # Нода без списка версию HAProxy не спрашивает: таких большинство, а это вызов на хост
        if not destinations:
            return frozenset()
        reason = self._dest_ban_node_refusal()
        if reason is None:
            return destinations
        return None if reason == DEST_BAN_VERSION_UNKNOWN else frozenset()

    def _with_dest_ban(self, content: str) -> str:
        """Конфиг со вставками запрета назначений; без списка адресов прежние вставки вырезаются."""
        destinations = self._dest_ban_destinations()
        if destinations is not None:
            content = self._dest_ban_checked_insert(
                apply_dest_ban(content, destinations, self.dest_ban_acl_path.as_posix())
            )
        if ACL_NAME in content and not self.dest_ban_acl_path.exists():
            # HAProxy не загрузит конфиг со ссылкой на отсутствующий файл; адреса в него пишет исполнитель
            self.dest_ban_acl_path.parent.mkdir(parents=True, exist_ok=True)
            self.dest_ban_acl_path.touch()
        return content

    def _dest_ban_checked_insert(self, candidate: str) -> str:
        """Конфиг со вставкой, если HAProxy его принимает; иначе — без вставки. Профили принимают
        сырой текст, и строка, которую нельзя повторить во второй секции, сделала бы рабочий
        конфиг непроходящим проверку: встала бы раскатка профиля, а оператор увидел бы ошибку
        в строках, которых не писал."""
        if ACL_NAME not in candidate:
            self._dest_ban_insert_error = None
            return candidate
        digest = self._sha256(candidate)
        if self._dest_ban_verdict is None or self._dest_ban_verdict[0] != digest:
            self._dest_ban_verdict = (digest, self._dest_ban_insert_fault(candidate))
        self._dest_ban_insert_error = self._dest_ban_verdict[1]
        return candidate if self._dest_ban_insert_error is None else strip_dest_ban(candidate)

    def _dest_ban_insert_fault(self, candidate: str) -> Optional[str]:
        valid, error = self._config_text_valid(candidate)
        # Конфиг, который HAProxy не принимает и без вставки, — ошибка в самом конфиге: её покажет обычная проверка
        if valid or not self._config_text_valid(strip_dest_ban(candidate))[0]:
            return None
        logger.error("Destination ban insert makes the HAProxy config invalid, the config is used without it: %s", error)
        return f"HAProxy rejected the config with the insert: {error.splitlines()[0] if error else 'no details'}"

    def _config_text_valid(self, text: str) -> tuple[bool, str]:
        """Проверка текста конфига HAProxy в файле рядом с рабочим, сам рабочий не трогается."""
        probe = self.config_path.with_name(f"{self.config_path.name}.{uuid4().hex}.check")
        try:
            probe.write_bytes(self._normalize_config(text).encode('utf-8'))
            result = self._executor.execute_sync(f"haproxy -c -f {probe}", timeout=30)
        except OSError as e:
            # Не смогли проверить — не повод считать вставку виноватой
            logger.warning("Failed to probe the HAProxy config with the destination ban insert: %s", e)
            return True, ""
        finally:
            probe.unlink(missing_ok=True)
        return result.success, (result.stderr or result.stdout or "").strip()

    def reapply_dest_ban(self) -> Optional[tuple[bool, str, bool]]:
        """Привести конфиг на диске к текущему списку адресов запрета назначений; ответ — как у
        apply_config. None — вставки и так на месте: apply_config при неизвестном загруженном
        конфиге перезагрузил бы HAProxy впустую, а на ноде без конфига создал бы пустой."""
        with self._config_change_lock:
            current = self._read_config()
            if not current or self._with_dest_ban(current) == current:
                return None
            return self.apply_config(current)

    def loaded_config(self) -> Optional[str]:
        """Конфиг, с которым работает HAProxy: его загрузил сам агент, и файл на диске с тех
        пор тот же. None — неизвестно: в том числе пока новый файл записан, а проверен или
        применён ещё нет. После рестарта агента загруженное подтверждает отметка на диске."""
        loaded = self._loaded_config
        if loaded is None or loaded != self._read_config():
            return None
        return loaded

    def _is_loaded(self, content: str) -> bool:
        """С этим конфигом HAProxy уже работает и сервис запущен; иначе первое применение идёт через reload."""
        return content == self.loaded_config() and self.is_running()

    def _roll_back_untouched(self, rollback: Callable[[], None], loaded: Optional[str]) -> None:
        """Откат до reload и команд сокета: HAProxy не трогали ни мы, ни фоновые круги (они ждут
        замка изменения конфига), и вернувшийся файл — тот, с которым он работает. Без этого
        один отклонённый конфиг стоил бы reload при следующем сохранении."""
        rollback()
        if loaded is not None and self._read_config() == loaded:
            self._remember_loaded(loaded)

    def _live_plan(self, loaded: Optional[str], content: str) -> LivePlan | LiveRefusal:
        """План правки через сокет или причина reload. План есть, только когда HAProxy
        работает ровно с файлом на диске (`loaded`): от другого конфига разница считалась бы неверно."""
        if loaded is None:
            return ReloadReason.LOADED_UNKNOWN.refusal()
        plan = live_plan_or_refusal(loaded, content)
        if isinstance(plan, LiveRefusal):
            return plan
        if not self.is_running():
            return ReloadReason.HAPROXY_STOPPED.refusal()
        # Пустой план сокету ничего не шлёт: правка без смысла не стоит reload и на старом HAProxy
        if plan.is_empty:
            return plan
        version = self._haproxy_version()
        if version is None:
            return ReloadReason.VERSION_UNKNOWN.refusal()
        if version < LIVE_MIN_HAPROXY:
            return ReloadReason.OLD_HAPROXY.refusal(version=".".join(map(str, LIVE_MIN_HAPROXY)))
        return plan

    def _apply_live(self, plan: LivePlan) -> Optional[LiveRefusal]:
        refusal = apply_live(plan, self.runtime_command, self.read_live_proxies)
        if refusal is not None:
            logger.warning("HAProxy live apply refused, falling back to reload: %s", refusal.reason)
            return LiveRefusal(ReloadReason.SOCKET_REFUSED.value.format(detail=refusal.reason), refusal.touched)
        logger.info("HAProxy config applied without reload: %s", plan.summary())
        return None

    @staticmethod
    def _left_stopped(reload_message: str) -> bool:
        """reload лишь сохранил конфиг: HAProxy остановлен и прочитает файл при старте."""
        return "not running" in reload_message or "stopped" in reload_message

    def _reload_from_file(self, auto_start: bool) -> tuple[bool, str]:
        """reload под замком изменения конфига: удавшийся привёл HAProxy к файлу на диске и снял долг reload."""
        success, message = self.reload(auto_start=auto_start)
        if success:
            self._reload_owed = self._owed_reload_failing = False
        return success, message

    def _owe_reload(self, live_reason: str, reload_message: str) -> None:
        self._reload_owed, self._owed_reload_failing = True, False
        logger.error("HAProxy may run servers that are not in its config: the change was partly sent through the "
                     "stats socket (%s) and the fallback reload failed (%s). The config file is restored; the agent "
                     "retries the reload until it succeeds", live_reason, reload_message)

    def settle_reload_debt(self) -> None:
        """Повтор reload, оставшегося долгом: HAProxy должен работать с восстановленным файлом, а не с
        частью команд сокета. Долга нет — ни файла, ни сокета, ни systemctl."""
        if not self._reload_owed:
            return
        with self.config_settled():
            # Пока ждали замка, долг мог снять reload применения
            if not self._reload_owed:
                return
            success, message = self._reload_from_file(auto_start=False)
            if not success:
                if not self._owed_reload_failing:
                    logger.warning("Owed HAProxy reload failed again, will retry: %s", message)
                self._owed_reload_failing = True
                return
            if self._left_stopped(message):
                logger.info("HAProxy is stopped: the owed reload is dropped, it reads the restored config at start")
                return
            self._remember_loaded(self._read_config())
            logger.info("Owed HAProxy reload done: HAProxy runs the restored config")
    
    def get_available_certs(self) -> list[str]:
        """Get list of available certificates from /etc/letsencrypt/live/"""
        certs = []
        
        if self.certs_dir.exists():
            for d in self.certs_dir.iterdir():
                # Handle both directories and symlinks to directories
                if d.name == "README":
                    continue
                if d.is_dir() or (d.is_symlink() and d.resolve().is_dir()):
                    if (d / "fullchain.pem").exists() and (d / "privkey.pem").exists():
                        certs.append(d.name)
        
        return sorted(certs)
    
    def _invalidate_cert_info(self, cert_dir: Path) -> None:
        self._cert_info_cache.pop(str(cert_dir / "fullchain.pem"), None)

    def get_cert_info(self, domain: str) -> Optional[dict]:
        """Get certificate information including expiry date and file paths"""
        # Find actual cert directory (handles suffixes like -0001)
        cert_dir = self._find_cert_dir(domain)
        if not cert_dir:
            cert_dir = self.certs_dir / domain

        cert_file = cert_dir / "fullchain.pem"

        if not cert_file.exists():
            self._invalidate_cert_info(cert_dir)
            return None

        cached_at, cached_info = self._cert_info_cache.get(str(cert_file), (0.0, {}))
        if cached_info and time.time() - cached_at < CERT_INFO_CACHE_TTL_SEC:
            # Каталог мог быть найден по имени с суффиксом (-0001), а спрашивали
            # про базовый домен — отвечаем тем именем, о котором спросили
            return {**cached_info, "domain": domain}

        try:
            result = subprocess.run(
                ["openssl", "x509", "-enddate", "-noout", "-in", str(cert_file)],
                capture_output=True, text=True, timeout=OPENSSL_TIMEOUT_SEC
            )
            if result.returncode == 0:
                date_str = result.stdout.strip().split("=")[1]
                expiry = datetime.strptime(date_str, "%b %d %H:%M:%S %Y %Z")
                days_left = (expiry - datetime.now()).days

                combined = cert_dir / "combined.pem"

                files = {
                    "pem": str(combined) if combined.exists() else None,
                    "key": str(cert_dir / "privkey.pem") if (cert_dir / "privkey.pem").exists() else None,
                    "cert": str(cert_dir / "cert.pem") if (cert_dir / "cert.pem").exists() else None,
                    "fullchain": str(cert_file),
                    "chain": str(cert_dir / "chain.pem") if (cert_dir / "chain.pem").exists() else None,
                }

                info = {
                    "domain": domain,
                    "expiry_date": expiry.isoformat(),
                    "days_left": days_left,
                    "expired": days_left < 0,
                    "combined_exists": combined.exists(),
                    "cert_path": str(cert_dir),
                    "files": files
                }
                self._cert_info_cache[str(cert_file)] = (time.time(), info)
                return info
        except Exception as e:
            logger.error(f"Error getting cert info for {domain}: {e}")

        return None

    def _find_cert_dir(self, domain: str) -> Optional[Path]:
        """Find certificate directory for domain (handles -0001 suffixes and symlinks)"""
        # First try exact match
        exact = self.certs_dir / domain
        if exact.exists() and (exact / "fullchain.pem").exists():
            return exact
        
        # Look for directories with suffixes like domain-0001, domain-0002
        if self.certs_dir.exists():
            for d in sorted(self.certs_dir.iterdir(), reverse=True):
                # Handle both directories and symlinks
                is_dir = d.is_dir() or (d.is_symlink() and d.resolve().is_dir())
                if is_dir and d.name.startswith(domain):
                    if (d / "fullchain.pem").exists():
                        return d
        
        return None
    
    async def _run_certbot(self, cmd: list[str], timeout_sec: int) -> CertbotResult:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )

        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            return CertbotResult(returncode=-1, stdout="", stderr="", timed_out=True)

        return CertbotResult(
            returncode=process.returncode,
            stdout=stdout.decode('utf-8', errors='replace') if stdout else "",
            stderr=stderr.decode('utf-8', errors='replace') if stderr else "",
        )

    def _release_port_80(self) -> tuple[bool, Optional[str]]:
        """Освободить 80-й порт под проверку certbot: открыть его в firewall и
        остановить HAProxy, но только если какое-то правило действительно этот
        порт слушает — безусловная остановка рвала бы установленные туннели на
        всех остальных портах на всё время выпуска сертификата.

        Возвращает (нужно ли поднимать HAProxy обратно, ошибку остановки)."""
        from app.services.firewall_manager import get_firewall_manager

        port_opened, fw_msg, _ = get_firewall_manager().add_rule(80, "tcp")
        if port_opened:
            logger.info("Firewall: port 80 opened for certbot")
        else:
            logger.warning(f"Could not open port 80: {fw_msg}")

        if not self.is_running():
            return False, None

        if not any(r.listen_port == 80 for r in self.parse_rules()):
            return False, None

        stopped, msg = self._temporary_stop()
        if not stopped:
            return False, msg

        logger.info("Stopped HAProxy for certbot (a rule binds port 80)")
        return True, None

    def _reclaim_port_80(self, resume_haproxy: bool) -> None:
        if not resume_haproxy:
            return

        started, msg = self._temporary_start()
        if started:
            logger.info("HAProxy restarted after certbot")
        else:
            logger.error(f"Failed to restart HAProxy: {msg}")

    async def generate_certificate(
        self,
        domain: str,
        email: str = None,
        method: str = "standalone"
    ) -> tuple[bool, str, Optional[str]]:
        """Generate Let's Encrypt certificate using certbot (async)

        Returns: (success, message, error_log)
        """
        if not shutil.which("certbot"):
            return False, "certbot not installed in container", None

        # Build certbot command
        cmd = ["certbot", "certonly", "--non-interactive", "--agree-tos"]

        if email:
            cmd.extend(["--email", email])
        else:
            cmd.append("--register-unsafely-without-email")

        if method == "standalone":
            resume_haproxy, stop_error = await asyncio.to_thread(self._release_port_80)
            if stop_error:
                return False, f"Failed to stop HAProxy: {stop_error}", None

            cmd.extend(["--standalone", "-d", domain])
            error_log = None
            rebuilt: list[RebuiltCert] = []

            try:
                result = await self._run_certbot(cmd, CERTBOT_ISSUE_TIMEOUT_SEC)

                if result.timed_out:
                    message = f"Certificate generation timed out ({CERTBOT_ISSUE_TIMEOUT_SEC}s)"
                    error_log = f"Command: {' '.join(cmd)}\n\nError: Timeout"
                    success = False
                elif result.returncode == 0:
                    # Find the actual cert directory (may have -0001 suffix)
                    cert_dir = await asyncio.to_thread(self._find_cert_dir, domain)
                    if cert_dir:
                        # certonly продлевает на месте сертификат, которому подошёл срок, — файл может быть в работе
                        rebuilt_cert = await asyncio.to_thread(self._rebuild_combined_cert, cert_dir.name)
                        if rebuilt_cert:
                            rebuilt.append(rebuilt_cert)
                        message = f"Certificate for {domain} generated successfully"
                        logger.info(message)
                        success = True
                    else:
                        message = "Certificate created but directory not found"
                        error_log = f"Looked in: {self.certs_dir}"
                        success = False
                else:
                    message = result.stderr or result.stdout or "Unknown error"
                    error_log = (
                        f"Command: {' '.join(cmd)}\n\nExit code: {result.returncode}\n\n"
                        f"Stdout:\n{result.stdout}\n\nStderr:\n{result.stderr}"
                    )
                    logger.error(f"Certbot failed: {message}")
                    success = False

            except Exception as e:
                message = str(e)
                error_log = f"Command: {' '.join(cmd)}\n\nException: {str(e)}"
                success = False
            finally:
                await asyncio.to_thread(self._reclaim_port_80, resume_haproxy)

            await asyncio.to_thread(self._load_certificates, rebuilt, resume_haproxy)
            return success, message, error_log

        elif method == "webroot":
            webroot_path = "/var/www/html"
            cmd.extend(["--webroot", "-w", webroot_path, "-d", domain])

            try:
                result = await self._run_certbot(cmd, CERTBOT_ISSUE_TIMEOUT_SEC)

                if result.timed_out:
                    return (
                        False,
                        f"Certificate generation timed out ({CERTBOT_ISSUE_TIMEOUT_SEC}s)",
                        f"Command: {' '.join(cmd)}\n\nError: Timeout",
                    )

                if result.returncode == 0:
                    cert_dir = await asyncio.to_thread(self._find_cert_dir, domain)
                    if cert_dir:
                        rebuilt_cert = await asyncio.to_thread(self._rebuild_combined_cert, cert_dir.name)
                        if rebuilt_cert:
                            await asyncio.to_thread(self._load_certificates, [rebuilt_cert])
                    return True, f"Certificate for {domain} generated successfully", None

                error_log = (
                    f"Command: {' '.join(cmd)}\n\nExit code: {result.returncode}\n\n"
                    f"Stdout:\n{result.stdout}\n\nStderr:\n{result.stderr}"
                )
                return False, result.stderr or result.stdout or "Unknown error", error_log

            except Exception as e:
                error_log = f"Command: {' '.join(cmd)}\n\nException: {str(e)}"
                return False, str(e), error_log

        else:
            return False, f"Unknown method: {method}. Use 'standalone' or 'webroot'", None

    async def renew_certificates(self) -> tuple[bool, str, list[str]]:
        """Renew all Let's Encrypt certificates (async)"""
        if not shutil.which("certbot"):
            return False, "certbot not installed", []

        logger.info("Starting renewal of all certificates")

        resume_haproxy, stop_error = await asyncio.to_thread(self._release_port_80)
        if stop_error:
            logger.warning(f"Could not stop HAProxy: {stop_error}")

        renewed = []
        # Отдельно от renewed: файлы, переписанные до сбоя, HAProxy тоже должен получить
        rebuilt: list[RebuiltCert] = []
        try:
            logger.info("Running certbot renew --non-interactive")

            result = await self._run_certbot(
                ["certbot", "renew", "--non-interactive"], CERTBOT_RENEW_TIMEOUT_SEC
            )

            if result.timed_out:
                logger.error("Certificate renewal timed out")
                return False, f"Renewal timed out ({CERTBOT_RENEW_TIMEOUT_SEC}s)", []

            logger.info(f"Certbot finished with exit code {result.returncode}")
            if result.stdout:
                logger.debug(f"Certbot stdout: {result.stdout[:500]}")
            if result.stderr:
                logger.debug(f"Certbot stderr: {result.stderr[:500]}")

            failed = []

            # Update combined certs for ALL available certificates
            available_certs = await asyncio.to_thread(self.get_available_certs)
            logger.info(f"Updating combined certificates for {len(available_certs)} domains: {available_certs}")

            for domain in available_certs:
                logger.info(f"Processing certificate for {domain}")
                rebuilt_cert = await asyncio.to_thread(self._rebuild_combined_cert, domain)
                if rebuilt_cert:
                    renewed.append(domain)
                    rebuilt.append(rebuilt_cert)
                else:
                    failed.append(domain)
                    logger.warning(f"Failed to update combined cert for {domain}")

            if result.returncode == 0:
                message = f"Renewal completed. Updated: {len(renewed)}, Failed: {len(failed)}"
                success = True
                logger.info(f"Renewal completed, updated {len(renewed)} certificates, failed {len(failed)}")
            else:
                message = result.stderr or result.stdout or "Renewal failed"
                success = False
                logger.error(f"Renewal failed: {message[:200]}")

        except Exception as e:
            message = str(e)
            success = False
            renewed = []
            logger.exception("Exception during certificate renewal")
        finally:
            await asyncio.to_thread(self._reclaim_port_80, resume_haproxy)

        await asyncio.to_thread(self._load_certificates, rebuilt, resume_haproxy)
        return success, message, renewed

    async def renew_certificate(self, domain: str) -> tuple[bool, str, Optional[str]]:
        """
        Renew specific Let's Encrypt certificate (async)
        
        Args:
            domain: Domain name to renew
        
        Returns: (success, message, output_log)
        """
        if not shutil.which("certbot"):
            return False, "certbot not installed", None

        # Check if certificate exists
        cert_dir = await asyncio.to_thread(self._find_cert_dir, domain)
        if not cert_dir:
            return False, f"Certificate for {domain} not found", None

        logger.info(f"Starting certificate renewal for {domain} (cert_dir: {cert_dir.name})")

        resume_haproxy, stop_error = await asyncio.to_thread(self._release_port_80)
        if stop_error:
            logger.warning(f"Could not stop HAProxy: {stop_error}")

        output_log = ""
        rebuilt: list[RebuiltCert] = []
        try:
            # Use certonly --standalone like during generation (more reliable than renew)
            # This explicitly uses standalone authenticator and doesn't depend on renewal config
            cmd = [
                "certbot", "certonly",
                "--standalone",
                "--non-interactive",
                "--agree-tos",
                "--register-unsafely-without-email",
                "--force-renewal",
                "-d", domain
            ]
            
            logger.info(f"Running certbot command: {' '.join(cmd)}")

            result = await self._run_certbot(cmd, CERTBOT_RENEW_TIMEOUT_SEC)

            if result.timed_out:
                logger.error(f"Certificate renewal timed out for {domain}")
                return (
                    False,
                    f"Certificate renewal timed out ({CERTBOT_RENEW_TIMEOUT_SEC}s)",
                    f"Command: {' '.join(cmd)}\n\nError: Timeout",
                )

            output_log = (
                f"Command: {' '.join(cmd)}\n\nExit code: {result.returncode}\n\n"
                f"Stdout:\n{result.stdout}\n\nStderr:\n{result.stderr}"
            )

            logger.info(f"Certbot finished with exit code {result.returncode}")
            if result.stdout:
                logger.debug(f"Certbot stdout: {result.stdout[:500]}")
            if result.stderr:
                logger.debug(f"Certbot stderr: {result.stderr[:500]}")

            if result.returncode == 0:
                # Find the cert directory (may have suffix like -0001) and update combined cert
                renewed_cert_dir = await asyncio.to_thread(self._find_cert_dir, domain)
                if renewed_cert_dir:
                    rebuilt_cert = await asyncio.to_thread(self._rebuild_combined_cert, renewed_cert_dir.name)
                    if rebuilt_cert:
                        rebuilt.append(rebuilt_cert)
                    message = f"Certificate for {domain} renewed successfully"
                    success = True
                    logger.info(message)
                else:
                    message = f"Certificate renewed but directory not found for {domain}"
                    success = False
                    logger.error(message)
            else:
                message = result.stderr or result.stdout or "Renewal failed"
                success = False
                logger.error(f"Certificate renewal failed for {domain}: {message[:200]}")

        except Exception as e:
            message = str(e)
            output_log = f"Exception: {str(e)}"
            success = False
            logger.exception(f"Exception during certificate renewal for {domain}")
        finally:
            await asyncio.to_thread(self._reclaim_port_80, resume_haproxy)

        await asyncio.to_thread(self._load_certificates, rebuilt, resume_haproxy)
        return success, message, output_log
    
    def get_all_certs_info(self) -> list[dict]:
        """Get information about all available certificates"""
        certs_info = []
        
        for domain in self.get_available_certs():
            info = self.get_cert_info(domain)
            if info:
                certs_info.append(info)
        
        # Sort by days_left (closest to expiry first)
        certs_info.sort(key=lambda x: x.get("days_left", 999999))
        
        return certs_info
    
    def delete_certificate(self, domain: str) -> tuple[bool, str]:
        """Delete certificate files for a domain"""
        deleted_files = []
        errors = []
        
        # Check if certificate is used in any HAProxy rule
        rules = self.parse_rules()
        # Check both exact match and with suffix
        using_rules = [r.name for r in rules if r.cert_domain and (
            r.cert_domain == domain or 
            r.cert_domain.startswith(domain + "-") or
            domain.startswith(r.cert_domain + "-")
        )]
        if using_rules:
            return False, f"Certificate is used by rules: {', '.join(using_rules)}. Delete rules first."
        
        # Find actual cert directory (handles suffixes like -0001)
        cert_dir = self._find_cert_dir(domain)
        if not cert_dir:
            cert_dir = self.certs_dir / domain
        
        if not cert_dir.exists():
            return False, f"Certificate for {domain} not found"
        
        try:
            # Delete certificate files
            for cert_file in ["fullchain.pem", "privkey.pem", "cert.pem", "chain.pem", "combined.pem"]:
                f = cert_dir / cert_file
                if f.exists():
                    f.unlink()
                    deleted_files.append(str(f))
            
            # Try to remove the directory
            if cert_dir.exists() and not any(cert_dir.iterdir()):
                cert_dir.rmdir()
                deleted_files.append(str(cert_dir))

            self._invalidate_cert_info(cert_dir)
            logger.info(f"Deleted certificate for {domain}")
        except PermissionError:
            errors.append(f"No permission to delete: {cert_dir}")
        except Exception as e:
            errors.append(str(e))
        
        if not deleted_files and not errors:
            return False, f"Certificate for {domain} not found"
        
        if errors:
            return len(deleted_files) > 0, f"Partial delete. Deleted: {len(deleted_files)} files. Errors: {'; '.join(errors)}"
        
        return True, f"Certificate for {domain} deleted successfully ({len(deleted_files)} files)"
    
    def upload_certificate(
        self, 
        domain: str, 
        cert_content: str, 
        key_content: str
    ) -> tuple[bool, str]:
        """Upload custom certificate to /etc/letsencrypt/live/{domain}/"""

        if not CERT_DOMAIN_RE.match(domain):
            return False, "Invalid domain name"

        if not cert_content or not key_content:
            return False, "Certificate and key content required"
        
        if "-----BEGIN CERTIFICATE-----" not in cert_content:
            return False, "Invalid certificate format (missing BEGIN CERTIFICATE)"
        
        if "-----BEGIN" not in key_content or "PRIVATE KEY" not in key_content:
            return False, "Invalid key format (missing PRIVATE KEY)"
        
        cert_dir = self.certs_dir / domain
        cert_dir.mkdir(parents=True, exist_ok=True)
        
        fullchain_file = cert_dir / "fullchain.pem"
        privkey_file = cert_dir / "privkey.pem"
        combined_file = cert_dir / "combined.pem"
        combined_before = self._file_bytes(combined_file)

        try:
            # Validate certificate before saving
            with tempfile.NamedTemporaryFile(mode='w', suffix='.pem', delete=False) as tmp:
                tmp.write(cert_content)
                tmp_path = tmp.name

            try:
                result = subprocess.run(
                    ["openssl", "x509", "-noout", "-in", tmp_path],
                    capture_output=True, text=True, timeout=OPENSSL_TIMEOUT_SEC
                )
            finally:
                Path(tmp_path).unlink(missing_ok=True)

            if result.returncode != 0:
                return False, "Invalid certificate: OpenSSL validation failed"

            # Save certificate (as fullchain)
            fullchain_file.write_text(cert_content.strip() + "\n")
            fullchain_file.chmod(0o644)

            # Save private key
            privkey_file.write_text(key_content.strip() + "\n")
            privkey_file.chmod(0o600)

            # Create combined .pem for HAProxy
            combined_content = cert_content.strip() + "\n" + key_content.strip() + "\n"
            combined_file.write_text(combined_content)
            combined_file.chmod(0o600)

            self._invalidate_cert_info(cert_dir)
            logger.info(f"Uploaded certificate for {domain}")
        except Exception as e:
            # Cleanup on error
            fullchain_file.unlink(missing_ok=True)
            privkey_file.unlink(missing_ok=True)
            combined_file.unlink(missing_ok=True)
            if cert_dir.exists() and not any(cert_dir.iterdir()):
                cert_dir.rmdir()
            logger.error(f"Failed to upload certificate: {e}")
            return False, f"Failed to upload: {e}"

        self._load_certificates([RebuiltCert(combined_file, self._file_bytes(combined_file) != combined_before)])
        return True, f"Certificate for {domain} uploaded successfully"


# Singleton instance
_manager: Optional[HAProxyManager] = None


def get_haproxy_manager() -> HAProxyManager:
    """Get or create HAProxy manager instance"""
    global _manager
    if _manager is None:
        _manager = HAProxyManager()
    return _manager
