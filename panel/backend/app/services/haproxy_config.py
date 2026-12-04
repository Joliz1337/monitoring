"""HAProxy configuration generator for the panel.
All config generation logic is here - node just applies the config.
"""

import ipaddress
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Optional


RULES_START_MARKER = "# === RULES START ==="
RULES_END_MARKER = "# === RULES END ==="

VALID_ALGORITHMS = (
    "roundrobin", "static-rr", "leastconn", "source", "uri",
    "url_param", "hdr", "random", "first", "rdp-cookie",
)

# Вес на лету меняют только динамические алгоритмы: static-rr после старта принимает
# лишь 0 и 100%, а у hash-алгоритмов смена веса перекидывает уже распределённых клиентов
DYNAMIC_ALGORITHMS = frozenset({"roundrobin", "leastconn", "random"})

LOAD_WEIGHTS_MARKER = "# load-weights"
LOAD_WEIGHTS_EQUAL = "equal"
_LOAD_WEIGHTS_LINE = re.compile(rf"^\s*{LOAD_WEIGHTS_MARKER}( {LOAD_WEIGHTS_EQUAL})?\s*$", re.MULTILINE)

# Символы, которые HAProxy допускает в имени сервера; пробел разорвал бы строку `server`
_SERVER_NAME = re.compile(r"^[a-zA-Z0-9_.:-]+$")

SNI_FILTER_ACL = "sni_allowed"
SNI_INSPECT_DELAY = "5s"
SNI_DOMAINS_PER_LINE = 10
MAX_SNI_DOMAINS = 100
SNI_WILDCARD_PREFIX = "*."

_SNI_DOMAIN = re.compile(r"^(?=.{1,253}$)[a-z0-9_-]+(\.[a-z0-9_-]+)*$")
_SNI_MARKER = re.compile(r"^\s*# sni-filter \((profile|custom|off)\)\s*$", re.MULTILINE)
_SNI_ACL = re.compile(rf"^\s*acl\s+{SNI_FILTER_ACL}\s+req\.ssl_sni\s+-i\s+(-m\s+end\s+)?(.+)$", re.MULTILINE)

_SECTION_KEYWORDS = frozenset({
    "global", "defaults", "frontend", "backend", "listen", "resolvers", "peers",
    "userlist", "mailers", "program", "http-errors", "ring", "log-forward",
    "cache", "fcgi-app", "crt-store", "traces", "acme",
})

# Строки, значение которых задаёт форма правила. Из старого блока они не переносятся:
# второй bind или server с тем же именем сломал бы конфиг, а старый retries
# перекрыл бы новое значение из формы
_FORM_OWNED_LINE = re.compile(
    r"^(bind|mode|default_backend|server|balance|hash-type|cookie|stick-table|stick\s+on"
    r"|retries|fullconn|timeout\s+queue|http-check\s+expect"
    r"|option\s+(tcp-check|httpchk|redispatch|allbackups)"
    rf"|acl\s+{SNI_FILTER_ACL}|tcp-request\s+content\s+silent-drop\s+unless\s+{SNI_FILTER_ACL}"
    rf"|# sni-filter|{LOAD_WEIGHTS_MARKER})(\s|$)"
)


class SniMode(str, Enum):
    PROFILE = "profile"
    CUSTOM = "custom"
    OFF = "off"


class InvalidSniError(ValueError):
    """SNI нельзя вписать в ACL HAProxy."""


class RuleBlockNotFoundError(Exception):
    """В конфиге нет frontend или backend правила с именами, которые даёт генератор."""

    def __init__(self, rule_name: str):
        super().__init__(f"Rule '{rule_name}' has no matching frontend/backend section in the config")
        self.rule_name = rule_name


def _is_valid_sni(domain: str) -> bool:
    if not domain.startswith(SNI_WILDCARD_PREFIX):
        return bool(_SNI_DOMAIN.match(domain))
    base = domain[len(SNI_WILDCARD_PREFIX):]
    # *.com пропустил бы целую доменную зону
    return "." in base and bool(_SNI_DOMAIN.match(base))


def _wildcard_base(domain: str) -> Optional[str]:
    return domain[len(SNI_WILDCARD_PREFIX):] if domain.startswith(SNI_WILDCARD_PREFIX) else None


def _sni_acl_lines(patterns: list[str], match_flags: str) -> list[str]:
    # Одноимённые acl объединяются по ИЛИ — длинный список не упирается в лимит длины строки
    return [
        f"    acl {SNI_FILTER_ACL} req.ssl_sni -i{match_flags} {' '.join(patterns[start:start + SNI_DOMAINS_PER_LINE])}"
        for start in range(0, len(patterns), SNI_DOMAINS_PER_LINE)
    ]


def normalize_sni_domains(values: Iterable[str]) -> tuple[str, ...]:
    """`*.example.com` — сам example.com и поддомены любой глубины; отдельная
    запись example.com рядом с ним лишняя и убирается."""
    result: list[str] = []
    for raw in values:
        domain = raw.strip().lower().rstrip(".")
        if not domain:
            continue
        if not _is_valid_sni(domain):
            raise InvalidSniError(f"Invalid SNI: {raw.strip()}")
        if domain not in result:
            result.append(domain)
    wildcard_bases = {base for base in map(_wildcard_base, result) if base}
    result = [domain for domain in result if domain not in wildcard_bases]
    if len(result) > MAX_SNI_DOMAINS:
        raise InvalidSniError(f"Too many SNI values (max {MAX_SNI_DOMAINS})")
    return tuple(result)


def _is_section_boundary(line: str) -> bool:
    stripped = line.strip()
    if stripped in (RULES_START_MARKER, RULES_END_MARKER):
        return True
    words = stripped.split(maxsplit=1)
    return bool(words) and words[0] in _SECTION_KEYWORDS


def _section_span(lines: list[str], kind: str, name: str) -> Optional[tuple[int, int]]:
    """Строки секции от заголовка до следующей секции. Пустые строки и комментарии
    без отступа в хвосте остаются снаружи: это разделитель или подпись того, что идёт следом."""
    for start, line in enumerate(lines):
        if line.split()[:2] != [kind, name]:
            continue
        end = start + 1
        while end < len(lines) and not _is_section_boundary(lines[end]):
            end += 1
        while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
            end -= 1
        return start, end
    return None


def rule_backend_name(rule: "HAProxyRule") -> str:
    return f"backend_{rule.rule_type}_{rule.name}"


def _rule_section_names(rule: "HAProxyRule") -> tuple[tuple[str, str], tuple[str, str]]:
    return ("frontend", f"{rule.rule_type}_{rule.name}"), ("backend", rule_backend_name(rule))


def _position_after(lines: list[str], stripped: str) -> int:
    return next((i + 1 for i, line in enumerate(lines) if line.strip() == stripped), len(lines))


def _merge_own_lines(old_section: list[str], template_section: list[str], new_section: list[str]) -> list[str]:
    """Переносит в пересобранную секцию строки, которых шаблон не дал бы правилу
    в прежнем виде, — то, что вписали руками. Строка встаёт за той же строкой
    шаблона, за которой стояла (порядок tcp-request значим), а если такой строки
    в новой секции нет — в конец."""
    template = {line.strip() for line in template_section}
    merged = list(new_section)
    insert_at = 1
    for line in old_section[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped in template or _FORM_OWNED_LINE.match(stripped):
            insert_at = _position_after(merged, stripped)
            continue
        merged.insert(insert_at, line)
        insert_at += 1
    return merged


@dataclass(frozen=True)
class ProfileOptions:
    """Настройки профиля, которые генератор вписывает в каждое правило."""
    sni_filter_enabled: bool = False
    sni_filter_domains: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "ProfileOptions":
        if not isinstance(data, dict):
            return cls()
        domains = data.get("sni_filter_domains")
        return cls(
            sni_filter_enabled=bool(data.get("sni_filter_enabled", False)),
            sni_filter_domains=tuple(d for d in domains if isinstance(d, str)) if isinstance(domains, list) else (),
        )

    def to_dict(self) -> dict:
        return {
            "sni_filter_enabled": self.sni_filter_enabled,
            "sni_filter_domains": list(self.sni_filter_domains),
        }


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

    load_weights: bool = False
    # Доля новых клиентов у серверов одна, канал — только потолок, а не мера доли
    load_weights_equal: bool = False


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
    sni_mode: SniMode = SniMode.PROFILE
    sni_domains: tuple[str, ...] = ()


class HAProxyConfigGenerator:
    """Generates HAProxy configuration on the panel side"""
    
    def __init__(self, cpu_cores: int = 1, ram_mb: int = 1024, ulimit: int = 1024):
        # Kept for API compatibility but not used
        self.cpu_cores = cpu_cores
        self.ram_mb = ram_mb
        self.ulimit = ulimit
    
    def generate_base_config(self) -> str:
        """Generate base HAProxy config for high-speed TCP proxying.

        Без maxconn и tune.pipesize в global: профиль применяется на серверы с
        разной RAM, поэтому потолок соединений и размер splice-пайпа вычисляет и
        подставляет нода при применении (HAProxyManager._ensure_global_maxconn /
        _ensure_global_pipesize). По той же причине число ядер задано маркером
        `# cpu-affinity (auto)`, а не готовым cpu-map: какие ядра заняты
        прерываниями сетевой карты, знает только сама нода."""
        return f"""global
    stats socket /var/run/haproxy.sock mode 660 level admin expose-fd listeners
    no log
    tune.bufsize 16384
    tune.maxpollevents 1024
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
    
    @staticmethod
    def _is_domain(target: str) -> bool:
        try:
            ipaddress.ip_address(target)
            return False
        except ValueError:
            return True
    
    def _build_server_line(self, srv: BackendServer, opts: BalancerOptions | None = None,
                           rule_type: str = "tcp") -> str:
        line = f"    server {srv.name} {srv.address}:{srv.port}"
        if srv.weight != 1:
            line += f" weight {srv.weight}"
        if srv.maxconn:
            line += f" maxconn {srv.maxconn}"
        if self._is_domain(srv.address):
            line += " resolvers mydns resolve-prefer ipv4 init-addr none"
        if rule_type == "https" and srv.send_proxy is False and srv.send_proxy_v2 is False:
            pass  # без proxy protocol по умолчанию для https
        if srv.send_proxy and not srv.send_proxy_v2:
            line += " send-proxy"
        if srv.send_proxy_v2:
            line += " send-proxy-v2"
        if srv.check:
            line += f" check inter {srv.inter} fall {srv.fall} rise {srv.rise}"
        if srv.backup:
            line += " backup"
        if srv.slowstart:
            line += f" slowstart {srv.slowstart}"
        if opts and opts.sticky_type == "cookie":
            line += f" cookie {srv.name}"
        if srv.disabled:
            line += " disabled"
        return line

    @staticmethod
    def _sni_filter_lines(rule: HAProxyRule, options: ProfileOptions) -> str:
        """Фильтр по SNI для frontend TCP-правила.

        req.ssl_sni читает ClientHello из сырого потока, поэтому фильтр возможен
        только там, где TLS не терминирует сам HAProxy. Пока ClientHello не
        дочитан, выборка «может измениться» и правило ждёт до inspect-delay.
        Чужой SNI, ClientHello без SNI, не-TLS поток и молчащее соединение
        бросаются через silent-drop, а не reject: клиент не получает ни FIN,
        ни RST и видит зависшее соединение, как будто за портом ничего нет.
        Маркер режима нужен, чтобы при разборе конфига отличить свой список
        правила от общего списка профиля."""
        if rule.rule_type != "tcp":
            return ""
        if rule.sni_mode == SniMode.OFF:
            return f"    # sni-filter ({SniMode.OFF.value})\n"
        if rule.sni_mode == SniMode.CUSTOM:
            domains = rule.sni_domains
        else:
            domains = options.sni_filter_domains if options.sni_filter_enabled else ()
        if not domains:
            return ""

        wildcard_bases = [base for base in map(_wildcard_base, domains) if base]
        # *.example.com: сам домен — точным совпадением, поддомены — по окончанию
        # с точкой, иначе прошёл бы и evilexample.com
        exact = list(dict.fromkeys([d for d in domains if not _wildcard_base(d)] + wildcard_bases))
        suffixes = [f".{base}" for base in wildcard_bases]

        lines = [
            f"    # sni-filter ({rule.sni_mode.value})",
            f"    tcp-request inspect-delay {SNI_INSPECT_DELAY}",
        ]
        lines += _sni_acl_lines(exact, "")
        lines += _sni_acl_lines(suffixes, " -m end")
        lines.append(f"    tcp-request content silent-drop unless {SNI_FILTER_ACL}")
        return "\n".join(lines) + "\n"

    def _generate_balancer_block(self, rule: HAProxyRule, options: ProfileOptions, certs_base_path: str) -> str:
        opts = rule.balancer_options or BalancerOptions()
        mode = "tcp" if rule.rule_type == "tcp" else "http"
        frontend_name = f"{rule.rule_type}_{rule.name}"
        backend_name = f"backend_{rule.rule_type}_{rule.name}"

        # Frontend
        accept_proxy_opt = " accept-proxy" if rule.accept_proxy else ""
        if rule.rule_type == "tcp":
            frontend = f"""
frontend {frontend_name}
    bind *:{rule.listen_port}{accept_proxy_opt}
    mode tcp
{self._sni_filter_lines(rule, options)}    default_backend {backend_name}
"""
        else:
            cert_domain = rule.cert_domain
            if rule.use_wildcard and cert_domain:
                parts = cert_domain.split('.')
                if len(parts) > 2:
                    cert_domain = '.'.join(parts[1:])
            cert_path = f"{certs_base_path}/{cert_domain}/combined.pem"
            frontend = f"""
frontend {frontend_name}
    bind *:{rule.listen_port} ssl crt {cert_path}{accept_proxy_opt}
    mode http
    default_backend {backend_name}
"""

        # Backend
        lines = [f"backend {backend_name}"]
        lines.append(f"    mode {mode}")

        # Алгоритм балансировки
        alg = opts.algorithm or "roundrobin"
        if alg == "random" and opts.algorithm_param:
            lines.append(f"    balance random({opts.algorithm_param})")
        elif alg in ("url_param", "hdr", "rdp-cookie") and opts.algorithm_param:
            lines.append(f"    balance {alg}({opts.algorithm_param})")
        else:
            lines.append(f"    balance {alg}")

        if opts.load_weights:
            equal = f" {LOAD_WEIGHTS_EQUAL}" if opts.load_weights_equal else ""
            lines.append(f"    {LOAD_WEIGHTS_MARKER}{equal}")

        if opts.hash_type and alg in ("source", "uri", "url_param", "hdr"):
            lines.append(f"    hash-type {opts.hash_type}")

        # Health checks
        if opts.health_check_type == "tcp-check":
            lines.append("    option tcp-check")
        elif opts.health_check_type == "httpchk":
            method = opts.httpchk_method or "GET"
            uri = opts.httpchk_uri or "/"
            lines.append(f"    option httpchk {method} {uri}")
            if opts.httpchk_expect:
                lines.append(f"    http-check expect {opts.httpchk_expect}")

        # Sticky sessions
        if opts.sticky_type == "cookie":
            cookie_name = opts.cookie_name or "SERVERID"
            cookie_opts = opts.cookie_options or "insert indirect nocache"
            lines.append(f"    cookie {cookie_name} {cookie_opts}")
        elif opts.sticky_type == "stick-table":
            st_type = opts.stick_table_type or "ip"
            st_size = opts.stick_table_size or "200k"
            st_expire = opts.stick_table_expire or "30m"
            lines.append(f"    stick-table type {st_type} size {st_size} expire {st_expire}")
            lines.append("    stick on src")

        # Надёжность
        if opts.redispatch:
            lines.append("    option redispatch")
        if opts.retries != 3:
            lines.append(f"    retries {opts.retries}")
        if opts.allbackups:
            lines.append("    option allbackups")
        if opts.fullconn:
            lines.append(f"    fullconn {opts.fullconn}")
        if opts.timeout_queue:
            lines.append(f"    timeout queue {opts.timeout_queue}")

        # HTTP заголовки для HTTPS
        if rule.rule_type == "https":
            lines.append("    http-request set-header X-Forwarded-Proto https")
            lines.append("    http-request set-header X-Forwarded-For %[src]")

        # Серверы
        for srv in rule.servers:
            lines.append(self._build_server_line(srv, opts, rule.rule_type))

        return frontend + "\n".join(lines) + "\n"

    def generate_rule_block(self, rule: HAProxyRule, options: ProfileOptions,
                            certs_base_path: str = "/etc/letsencrypt/live") -> str:
        """Generate frontend/backend block for a rule"""
        if rule.is_balancer and rule.servers:
            return self._generate_balancer_block(rule, options, certs_base_path)

        frontend_name = f"{rule.rule_type}_{rule.name}"
        backend_name = f"backend_{rule.rule_type}_{rule.name}"
        resolver_opts = " resolvers mydns resolve-prefer ipv4 init-addr none" if self._is_domain(rule.target_ip) else ""
        accept_proxy_opt = " accept-proxy" if rule.accept_proxy else ""

        if rule.rule_type == "tcp":
            server_opts = ""
            if rule.send_proxy:
                server_opts += " send-proxy-v2"
            server_opts += " check inter 5s fall 3 rise 2"

            return f"""
frontend {frontend_name}
    bind *:{rule.listen_port}{accept_proxy_opt}
    mode tcp
{self._sni_filter_lines(rule, options)}    default_backend {backend_name}

backend {backend_name}
    mode tcp
    option tcp-check
    server srv1 {rule.target_ip}:{rule.target_port}{resolver_opts}{server_opts}
"""
        else:
            cert_domain = rule.cert_domain
            if rule.use_wildcard and cert_domain:
                parts = cert_domain.split('.')
                if len(parts) > 2:
                    cert_domain = '.'.join(parts[1:])
            cert_path = f"{certs_base_path}/{cert_domain}/combined.pem"
            server_line = f"server srv1 {rule.target_ip}:{rule.target_port}"
            if rule.target_ssl:
                server_line += f" ssl verify none sni str({rule.target_ip})"
            server_line += resolver_opts

            return f"""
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
    
    def generate_full_config(self, rules: list[HAProxyRule], options: ProfileOptions,
                             certs_base_path: str = "/etc/letsencrypt/live") -> str:
        """Generate full HAProxy config with all rules"""
        config = self.generate_base_config()

        rules_content = ""
        for rule in rules:
            rules_content += self.generate_rule_block(rule, options, certs_base_path)
        
        if rules_content:
            config = config.replace(
                RULES_END_MARKER,
                rules_content.rstrip() + '\n' + RULES_END_MARKER
            )

        return config

    # Правка правил через форму меняет только блоки самих правил: global, defaults,
    # чужие секции и остальные правила остаются такими, как их написали руками
    def add_rule_to_config(self, config: str, rule: HAProxyRule, options: ProfileOptions) -> str:
        block = self.generate_rule_block(rule, options).strip("\n").split("\n")
        lines = config.split("\n")
        end = next((i for i, line in enumerate(lines) if line.strip() == RULES_END_MARKER), None)
        if end is None:
            return config.rstrip("\n") + "\n\n" + "\n".join(block) + "\n"
        lines[end:end] = [""] + block
        return "\n".join(lines)

    def replace_rule_in_config(self, config: str, old_rule: HAProxyRule, new_rule: HAProxyRule,
                               old_options: ProfileOptions, new_options: ProfileOptions) -> str:
        """Секция, чей шаблон не изменился, остаётся байт-в-байт; изменившаяся
        собирается заново, и свои строки из неё (например `timeout server 2h`
        поверх defaults) переезжают в новую."""
        lines = config.split("\n")
        spans = self._rule_spans(lines, old_rule)
        templates = self._rule_sections(old_rule, old_options)
        fresh = self._rule_sections(new_rule, new_options)
        for (start, end), template, section in sorted(zip(spans, templates, fresh), key=lambda item: item[0], reverse=True):
            if template != section:
                lines[start:end] = _merge_own_lines(lines[start:end], template, section)
        return "\n".join(lines)

    def remove_rule_from_config(self, config: str, rule: HAProxyRule) -> str:
        lines = config.split("\n")
        for start, end in sorted(self._rule_spans(lines, rule), reverse=True):
            if start > 0 and not lines[start - 1].strip():
                start -= 1
            del lines[start:end]
        return "\n".join(lines)

    def apply_options(self, config: str, old_options: ProfileOptions, new_options: ProfileOptions) -> str:
        for rule in self.parse_rules_from_config(config):
            config = self.replace_rule_in_config(config, rule, rule, old_options, new_options)
        return config

    def _rule_sections(self, rule: HAProxyRule, options: ProfileOptions) -> list[list[str]]:
        lines = self.generate_rule_block(rule, options).split("\n")
        return [lines[start:end] for start, end in self._rule_spans(lines, rule)]

    @staticmethod
    def _rule_spans(lines: list[str], rule: HAProxyRule) -> list[tuple[int, int]]:
        spans = []
        for kind, name in _rule_section_names(rule):
            span = _section_span(lines, kind, name)
            if span is None:
                raise RuleBlockNotFoundError(rule.name)
            spans.append(span)
        return spans

    def validate_rule(self, rule: HAProxyRule) -> tuple[bool, str]:
        """Validate a rule before adding"""
        if not re.match(r'^[a-zA-Z0-9_-]+$', rule.name):
            return False, "Invalid rule name (use a-z, A-Z, 0-9, -, _)"

        if not 1 <= rule.listen_port <= 65535:
            return False, "Invalid listen port (1-65535)"

        if rule.rule_type not in ('tcp', 'https'):
            return False, "Invalid rule type (tcp or https)"

        if rule.rule_type == 'https' and not rule.cert_domain:
            return False, "Certificate domain required for HTTPS rules"

        if rule.is_balancer:
            if not rule.servers:
                return False, "At least one server required for load balancer"
            seen_names: set[str] = set()
            for srv in rule.servers:
                if not _SERVER_NAME.match(srv.name):
                    return False, f"Invalid server name '{srv.name}' (use a-z, A-Z, 0-9, -, _, ., :)"
                if srv.name in seen_names:
                    return False, f"Server name '{srv.name}' is used twice in the balancer"
                seen_names.add(srv.name)
                if not srv.address:
                    return False, f"Server '{srv.name}': address is required"
                if not 1 <= srv.port <= 65535:
                    return False, f"Server '{srv.name}': invalid port (1-65535)"
                if not 1 <= srv.weight <= 256:
                    return False, f"Server '{srv.name}': invalid weight (1-256)"
            opts = rule.balancer_options
            if opts:
                alg = opts.algorithm or "roundrobin"
                if alg not in VALID_ALGORITHMS:
                    return False, f"Invalid balance algorithm: {alg}"
                if opts.load_weights and alg not in DYNAMIC_ALGORITHMS:
                    return False, "Load-based weights need roundrobin, leastconn or random"
        else:
            if not 1 <= rule.target_port <= 65535:
                return False, "Invalid target port (1-65535)"

        if rule.sni_mode == SniMode.CUSTOM and not rule.sni_domains:
            return False, "At least one SNI is required for the rule's own SNI list"

        return True, "Valid"

    @staticmethod
    def validate_options(options: ProfileOptions) -> tuple[bool, str]:
        if options.sni_filter_enabled and not options.sni_filter_domains:
            return False, "At least one SNI is required to enable the SNI filter"
        return True, "Valid"

    @staticmethod
    def _parse_sni_filter(block: str) -> tuple[SniMode, tuple[str, ...]]:
        """Без маркера правило берёт общий список профиля."""
        marker = _SNI_MARKER.search(block)
        mode = SniMode(marker.group(1)) if marker else SniMode.PROFILE
        if mode != SniMode.CUSTOM:
            return mode, ()
        exact: list[str] = []
        wildcards: list[str] = []
        for suffix_match, patterns in _SNI_ACL.findall(block):
            for pattern in patterns.split():
                if suffix_match:
                    wildcards.append(f"*{pattern}")
                else:
                    exact.append(pattern)
        # Точный домен, вписанный за *.домен, — часть той же записи, а не отдельная
        bases = {wildcard[len(SNI_WILDCARD_PREFIX):] for wildcard in wildcards}
        return mode, tuple(d for d in exact if d not in bases) + tuple(wildcards)
    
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

        # balance algorithm
        bal_m = re.search(r'balance\s+(\S+?)(?:\((\S+?)\))?(?:\s|$)', block)
        if bal_m:
            opts.algorithm = bal_m.group(1)
            opts.algorithm_param = bal_m.group(2)

        marker = _LOAD_WEIGHTS_LINE.search(block)
        opts.load_weights = marker is not None
        opts.load_weights_equal = bool(marker and marker.group(1))

        ht_m = re.search(r'hash-type\s+(\S+)', block)
        if ht_m:
            opts.hash_type = ht_m.group(1)

        # health checks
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

        # sticky sessions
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

        # reliability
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

    def parse_rules_from_config(self, config: str) -> list[HAProxyRule]:
        """Parse rules from existing config"""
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
        for match in frontend_pattern.finditer(config):
            rule_type, name, block = match.groups()
            port_match = re.search(r'bind\s+\*:(\d+)', block)
            cert_match = re.search(r'ssl\s+crt\s+/etc/letsencrypt/live/([^/]+)/combined\.pem', block) if rule_type == "https" else None
            bind_line_match = re.search(r'^\s*bind\s+.+$', block, re.MULTILINE)
            accept_proxy = bool(bind_line_match and 'accept-proxy' in bind_line_match.group(0))
            sni_mode, sni_domains = self._parse_sni_filter(block)

            frontends[name] = {
                "type": rule_type,
                "port": int(port_match.group(1)) if port_match else 0,
                "cert_domain": cert_match.group(1) if cert_match else None,
                "accept_proxy": accept_proxy,
                "sni_mode": sni_mode,
                "sni_domains": sni_domains,
            }

        for match in backend_pattern.finditer(config):
            rule_type, name, block = match.groups()
            if name not in frontends:
                continue

            fe = frontends[name]
            server_lines = re.findall(r'^\s*server\s+.+', block, re.MULTILINE)
            has_balance = bool(re.search(r'^\s*balance\s+', block, re.MULTILINE))

            if len(server_lines) > 1 or has_balance:
                # Балансировщик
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
                    sni_mode=fe["sni_mode"], sni_domains=fe["sni_domains"],
                ))
            else:
                # Одиночный сервер (текущая логика)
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
                        sni_mode=fe["sni_mode"], sni_domains=fe["sni_domains"],
                    ))

        return rules


def get_config_generator(cpu_cores: int = 1, ram_mb: int = 1024, ulimit: int = 1024) -> HAProxyConfigGenerator:
    """Create a config generator with system params"""
    return HAProxyConfigGenerator(cpu_cores, ram_mb, ulimit)
