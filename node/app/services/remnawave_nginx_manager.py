"""Управление nginx Remnawave-установки на хосте.

Установка живёт в каталоге на хосте (по умолчанию /opt/remnawave):
docker-compose.yml (сервисы remnawave-nginx + remnanode), nginx.conf, ssl/.
Файл nginx.conf смонтирован в контейнер remnawave-nginx как single-file
bind-mount, поэтому любые записи и откаты выполняются строго in-place
(write_host_file с in_place пишет через `> path`, сохраняя inode) — замена файла через
mv/rename создала бы новый inode, и контейнер продолжил бы видеть старый файл.

Правила парсит только панель: нода принимает готовый отрендеренный конфиг
и отвечает за транзакцию backup → write → validate → rollback → reload.
"""

import asyncio
import hashlib
import logging
import re
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.services.host_executor import get_host_executor
from app.services.host_files import read_host_file_exact, write_host_file

logger = logging.getLogger(__name__)

NGINX_CONTAINER = "remnawave-nginx"
DEFAULT_INSTALL_PATH = "/opt/remnawave"
# Стабильная ветка nginx — та же, что ставит install.sh. Ветка, с которой nginx
# ушёл, исправлений безопасности не получает: менять вместе с install.sh и
# scripts/update-remnawave-nginx.sh
FALLBACK_NGINX_IMAGE = "nginx:1.30"
BACKUP_SUFFIX = ".bak"
CANDIDATE_SUFFIX = ".candidate"

# Путь приходит от панели и подставляется в shell-команды nsenter —
# допускаем только безопасный абсолютный путь без спецсимволов.
_SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
_MOUNT_TARGET_RE = re.compile(
    r"""^\s*-\s*['"]?\./nginx\.conf:([^\s'"#]+)""", re.MULTILINE
)
_COMPOSE_NOFILE_RE = re.compile(r"^\s*soft:\s*(\d+)\s*$", re.MULTILINE)
_COMPOSE_MOUNT_RE = re.compile(
    r"""^(?P<head>[ \t]*-[ \t]*['"]?\./nginx\.conf:)(?P<target>[^\s'":#]+)""", re.MULTILINE
)
_SSL_FILE_RE = re.compile(
    r"^[ \t]*ssl_certificate(?:_key)?[ \t]+([^;\s]+)[ \t]*;", re.MULTILINE
)
_VOLUME_LINE_RE = re.compile(
    r"""^[ \t]*-[ \t]*['"]?((?:/|\./)[^:\s'"]*):(/[^:\s'"]+)""", re.MULTILINE
)

# live/-пути letsencrypt — симлинки в ../../archive: узкий маунт каталога
# домена дал бы контейнеру битые ссылки, поэтому монтируется весь корень
LETSENCRYPT_ROOT = "/etc/letsencrypt"

CERT_HINT = (
    "Подсказка: nginx ищет сертификат внутри контейнера remnawave-nginx, а не на хосте. "
    "Если файл на хосте есть — каталог не примонтирован в контейнер; нода добавляет "
    "volume в docker-compose.yml автоматически, но контейнер, созданный до этого, "
    "нужно пересоздать: docker compose up -d --force-recreate remnawave-nginx"
)

# Профиль панели — полный nginx.conf. Установки из install.sh монтируют
# nginx.conf фрагментом http-контекста, туда полный конфиг не подходит
# (http внутри http), поэтому монтирование переводится на главный конфиг.
FULL_CONFIG_MOUNT = "/etc/nginx/nginx.conf"

# `restart: always` из compose поднимает остановленный вручную контейнер после
# перезапуска Docker или сервера. `unless-stopped` отличается только этим:
# остановленное вручную остаётся остановленным
STOPPED_RESTART_POLICY = "unless-stopped"

# Строки, помеченные этим маркером, панель заполняет безопасными дефолтами,
# а нода пересчитывает под конкретный хост при каждом применении. Убрал
# маркер — значение считается заданным вручную и не трогается.
AUTO_MARKER = "# auto: node"
# keepalive перечислен последним и требует пробел после имени: keepalive_requests
# и keepalive_timeout заканчиваются на «_…», под `keepalive[ \t]+` не подпадают
_AUTO_LINE_RE = re.compile(
    r"^(?P<head>[ \t]*(?P<directive>worker_rlimit_nofile|worker_connections|ssl_session_cache"
    r"|client_body_buffer_size|keepalive)[ \t]+)"
    r"(?P<value>[^;]+);(?P<tail>[ \t]*" + re.escape(AUTO_MARKER) + r".*)$",
    re.MULTILINE,
)

TUNING_FACTS_PATHS = (
    Path("/opt/monitoring/configs/tuning-facts.env"),
    Path("/host/opt/monitoring/configs/tuning-facts.env"),
)
MEMINFO_PATHS = (Path("/host/proc/meminfo"), Path("/proc/meminfo"))

DEFAULT_NOFILE = 65536
# 2 дескриптора на проксируемое соединение (клиент + апстрим) плюс запас
FD_PER_CONNECTION = 4
WORKER_CONNECTIONS_MIN = 1024
WORKER_CONNECTIONS_MAX = 65536
SSL_CACHE_MB_MIN = 10
SSL_CACHE_MB_MAX = 100
# ~1 МБ кэша TLS-сессий на каждые 100 МБ RAM хоста
SSL_CACHE_RAM_DIVISOR = 100
# Пул keepalive к XHTTP-инбаунду: при packet-by-packet аплоаде 64 не покрывают
# крупную ноду, и запросы начинают открывать новые коннекты к 127.0.0.1 с
# TIME_WAIT на loopback. Считаем от worker_connections, потолок 512
UPSTREAM_KEEPALIVE_MIN = 64
UPSTREAM_KEEPALIVE_MAX = 512
UPSTREAM_KEEPALIVE_DIVISOR = 64
# Буфер тела — это и окно приёма HTTP/2-потока: при 70 мс пути 512 КБ дают
# 55 Мбит/с отдачи на соединение, 2 МБ — 175. Но быстрая отдача копится и в Xray
# за nginx: на ноде с 3 ГБ и буфером 2 МБ один клиент занимал лишние 160 МБ
BODY_BUFFER_KB_MIN = 512
BODY_BUFFER_KB_MAX = 2048
BODY_BUFFER_KB_PER_RAM_GB = 256

_DOCKER_TIMEOUT = 30
_RELOAD_TIMEOUT = 30
_RESTART_TIMEOUT = 90
_COMPOSE_UP_TIMEOUT = 100
_STOP_TIMEOUT = 30
_VALIDATE_TIMEOUT = 60
# nginx с занятым портом или битым рантаймом падает в первую секунду после
# старта; столько контейнер должен прожить, чтобы считаться поднявшимся
_STARTUP_GRACE_SEC = 3.0
_STARTUP_POLL_SEC = 0.5
_STARTUP_LOG_LINES = "30"


class InvalidInstallPathError(ValueError):
    def __init__(self, path: str):
        self.path = path
        super().__init__(f"Недопустимый путь установки Remnawave: {path!r}")


@dataclass
class DockerResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def success(self) -> bool:
        return self.exit_code == 0

    @property
    def output(self) -> str:
        return (self.stdout + self.stderr).strip()


@dataclass
class RunState:
    """Контейнер в данный момент; контейнера нет — пустые поля и ноль рестартов."""
    container_id: str
    status: str
    restarts: int


def validate_install_path(path: str) -> str:
    path = path.rstrip("/") or "/"
    if not _SAFE_PATH_RE.match(path) or path == "/":
        raise InvalidInstallPathError(path)
    return path


def config_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _read_fact(name: str) -> Optional[int]:
    """Значение из tuning-facts.env, записанного рендерером системного тюнинга."""
    prefix = f"{name}="
    for path in TUNING_FACTS_PATHS:
        try:
            for line in path.read_text().splitlines():
                if line.startswith(prefix):
                    value = int(line.split("=", 1)[1].strip())
                    if value > 0:
                        return value
        except (OSError, ValueError):
            continue
    return None


def _read_mem_mb() -> Optional[int]:
    for path in MEMINFO_PATHS:
        try:
            for line in path.read_text().splitlines():
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
        except (OSError, ValueError, IndexError):
            continue
    return None


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


def _ram_gb(mem_mb: Optional[int]) -> int:
    """MemTotal всегда меньше купленного: на «4 ГБ» ядро показывает 3910 МБ."""
    return round((mem_mb or 1024) / 1024)


def compute_host_limits(compose_nofile: Optional[int] = None) -> dict:
    """Лимиты nginx под конкретный хост.

    Профиль в панели один на весь флот, а потолок дескрипторов у контейнера
    задаётся ulimits из compose (их считает рендерер системного тюнинга по
    RAM хоста). Просить у nginx больше этого потолка бессмысленно: setrlimit
    вернёт EPERM, и воркер молча останется со старым лимитом.
    """
    nofile = _read_fact("DOCKER_NOFILE") or _read_fact("NOFILE_LIMIT") \
        or compose_nofile or DEFAULT_NOFILE
    mem_mb = _read_mem_mb() or 1024
    worker_connections = _clamp(
        nofile // FD_PER_CONNECTION, WORKER_CONNECTIONS_MIN, WORKER_CONNECTIONS_MAX
    )
    return {
        "worker_rlimit_nofile": nofile,
        "worker_connections": worker_connections,
        "ssl_session_cache": _clamp(
            mem_mb // SSL_CACHE_RAM_DIVISOR, SSL_CACHE_MB_MIN, SSL_CACHE_MB_MAX
        ),
        "keepalive": _clamp(
            worker_connections // UPSTREAM_KEEPALIVE_DIVISOR,
            UPSTREAM_KEEPALIVE_MIN, UPSTREAM_KEEPALIVE_MAX,
        ),
        "client_body_buffer_size": _clamp(
            _ram_gb(mem_mb) * BODY_BUFFER_KB_PER_RAM_GB, BODY_BUFFER_KB_MIN, BODY_BUFFER_KB_MAX
        ),
    }


def compose_mount_target(compose: str) -> Optional[str]:
    match = _COMPOSE_MOUNT_RE.search(compose)
    return match.group("target") if match else None


def patch_compose_mount(compose: str) -> Optional[str]:
    """Переводит монтирование nginx.conf на главный конфиг.

    None — если менять нечего (уже полный конфиг или строки монтирования нет).
    """
    match = _COMPOSE_MOUNT_RE.search(compose)
    if not match or match.group("target") == FULL_CONFIG_MOUNT:
        return None
    return compose[: match.start("target")] + FULL_CONFIG_MOUNT + compose[match.end("target"):]


def config_cert_files(content: str) -> list[str]:
    """Пути ssl_certificate/ssl_certificate_key из конфига (без дублей)."""
    files: list[str] = []
    for match in _SSL_FILE_RE.finditer(content):
        path = match.group(1)
        if _SAFE_PATH_RE.match(path) and path not in files:
            files.append(path)
    return files


def cert_mount_dir(cert_file: str) -> str:
    if cert_file.startswith(LETSENCRYPT_ROOT + "/"):
        return LETSENCRYPT_ROOT
    return cert_file.rsplit("/", 1)[0] or "/"


def is_covered_by_mounts(path: str, mount_targets: list[str]) -> bool:
    return any(
        path == target or path.startswith(target.rstrip("/") + "/")
        for target in mount_targets
        if target and target != "/"
    )


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def nginx_service_block(compose: str) -> str:
    """Текст сервиса remnawave-nginx внутри compose.

    Тома других сервисов для nginx не существуют: install.sh отдаёт
    `/etc/letsencrypt` сервису remnanode, и поиск по всему файлу считал
    сертификаты примонтированными, хотя контейнер nginx их не видел. Сервис
    находится от строки монтирования ./nginx.conf — единственной, однозначно
    принадлежащей ему: вверх до ключа сервиса (первая строка с отступом меньше,
    чем у `volumes:`), вниз до следующего ключа того же уровня. Без якоря —
    весь файл, как раньше.
    """
    match = _COMPOSE_MOUNT_RE.search(compose)
    if not match:
        return compose
    lines = compose.splitlines(keepends=True)
    anchor = compose.count("\n", 0, match.start())

    volumes_indent = None
    for index in range(anchor, -1, -1):
        if lines[index].strip() == "volumes:":
            volumes_indent = _indent_of(lines[index])
            break
    if volumes_indent is None:
        return compose

    start = 0
    for index in range(anchor, -1, -1):
        if lines[index].strip() and _indent_of(lines[index]) < volumes_indent:
            start = index
            break
    service_indent = _indent_of(lines[start])

    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].strip() and _indent_of(lines[index]) <= service_indent:
            end = index
            break
    return "".join(lines[start:end])


def compose_mount_targets(compose: str) -> list[str]:
    return [dst for _, dst in _VOLUME_LINE_RE.findall(nginx_service_block(compose))]


def missing_cert_mounts(compose: str, cert_files: list[str]) -> list[str]:
    """Каталоги сертификатов, не покрытые ни одним volume в compose."""
    targets = compose_mount_targets(compose)
    dirs: list[str] = []
    for cert_file in cert_files:
        if is_covered_by_mounts(cert_file, targets):
            continue
        mount_dir = cert_mount_dir(cert_file)
        if mount_dir != "/" and mount_dir not in dirs:
            dirs.append(mount_dir)
    return dirs


def patch_compose_volumes(compose: str, dirs: list[str]) -> Optional[str]:
    """Дописывает bind-mount'ы каталогов сертификатов в volumes nginx-сервиса.

    Точка вставки — строка монтирования ./nginx.conf: единственная, однозначно
    принадлежащая сервису remnawave-nginx (у remnanode её нет).
    """
    if not dirs:
        return None
    match = _COMPOSE_MOUNT_RE.search(compose)
    if not match:
        return None
    indent = re.match(r"[ \t]*", match.group("head")).group(0)
    line_end = compose.find("\n", match.start())
    if line_end == -1:
        line_end = len(compose)
    inserted = "".join(f"\n{indent}- {d}:{d}:ro" for d in dirs)
    return compose[:line_end] + inserted + compose[line_end:]


def host_path_for_cert(cert_file: str, compose: str, install_path: str) -> str:
    """Путь файла на хосте: путь из конфига — это путь в контейнере nginx, и если
    его покрывает volume этого сервиса, файл на хосте лежит в источнике маунта."""
    for src, dst in _VOLUME_LINE_RE.findall(nginx_service_block(compose or "")):
        target = dst.rstrip("/")
        if cert_file == target or cert_file.startswith(target + "/"):
            if src.startswith("./"):
                src = f"{install_path}/{src[2:]}"
            return src.rstrip("/") + cert_file[len(target):]
    return cert_file


def explain_validation_error(output: str) -> str:
    if "cannot load certificate" in output or "BIO_new_file" in output:
        return f"{output}\n{CERT_HINT}"
    return output


def patch_host_limits(content: str, limits: dict) -> str:
    """Подставляет вычисленные лимиты в строки с маркером `# auto: node`."""
    def replace(match: re.Match) -> str:
        directive = match.group("directive")
        if directive == "ssl_session_cache":
            value = f"shared:SSL:{limits['ssl_session_cache']}m"
        elif directive == "client_body_buffer_size":
            value = f"{limits[directive]}k"
        else:
            value = str(limits[directive])
        return f"{match.group('head')}{value};{match.group('tail')}"

    return _AUTO_LINE_RE.sub(replace, content)


def reduced_upload_buffer(content: str) -> Optional[dict]:
    """Буфер приёма, урезанный нодой из-за нехватки памяти, — панель показывает
    причину. None — урезать не пришлось или число задал оператор."""
    ram_gb = _ram_gb(_read_mem_mb())
    full_ram_gb = BODY_BUFFER_KB_MAX // BODY_BUFFER_KB_PER_RAM_GB
    if ram_gb >= full_ram_gb:
        return None
    for match in _AUTO_LINE_RE.finditer(content):
        value = match.group("value")
        if match.group("directive") == "client_body_buffer_size" and value.endswith("k"):
            return {"buffer_kb": int(value[:-1]), "ram_gb": ram_gb, "full_ram_gb": full_ram_gb}
    return None


async def _docker(*args: str, timeout: int = _DOCKER_TIMEOUT,
                  stdin_data: Optional[str] = None) -> DockerResult:
    """Docker CLI напрямую из контейнера агента (сокет смонтирован)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", *args,
            stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(stdin_data.encode("utf-8") if stdin_data is not None else None),
            timeout=timeout,
        )
        return DockerResult(proc.returncode or 0, stdout.decode(errors="replace"), stderr.decode(errors="replace"))
    except asyncio.TimeoutError:
        return DockerResult(124, "", f"docker {' '.join(args[:2])}: timeout {timeout}s")
    except Exception as e:
        return DockerResult(1, "", str(e))


class RemnawaveNginxManager:
    def __init__(self):
        # Одновременные apply от панели ломали бы транзакцию backup/rollback
        self._apply_lock = asyncio.Lock()

    @staticmethod
    def _conf_path(path: str) -> str:
        return f"{path}/nginx.conf"

    async def container_status(self) -> dict:
        result = await _docker(
            "inspect", "-f", "{{.State.Running}}|{{.Config.Image}}", NGINX_CONTAINER,
            timeout=10,
        )
        if not result.success:
            return {"exists": False, "running": False, "image": None}
        running, _, image = result.stdout.strip().partition("|")
        return {"exists": True, "running": running.lower() == "true", "image": image or None}

    async def discover(self, path: str) -> dict:
        path = validate_install_path(path)
        executor = get_host_executor()
        probe = await executor.execute(
            f"[ -d {path} ] && echo dir; "
            f"[ -f {path}/docker-compose.yml ] && echo compose; "
            f"[ -f {path}/nginx.conf ] && echo conf; "
            f"[ -d {path}/ssl ] && echo ssl; true",
            timeout=10, shell="bash",
        )
        flags = set(probe.stdout.split()) if probe.success else set()

        compose_present = "compose" in flags
        nginx_conf_present = "conf" in flags

        mount_target = None
        compose_has_nginx = False
        if compose_present:
            compose = await read_host_file_exact(f"{path}/docker-compose.yml")
            if compose:
                compose_has_nginx = NGINX_CONTAINER in compose
                match = _MOUNT_TARGET_RE.search(compose)
                if match:
                    mount_target = match.group(1).split(":")[0]

        config_hash = None
        if nginx_conf_present:
            content = await read_host_file_exact(self._conf_path(path))
            if content is not None:
                config_hash = config_sha256(content)

        return {
            "found": compose_present and nginx_conf_present and compose_has_nginx,
            "path": path,
            "dir_present": "dir" in flags,
            "compose_present": compose_present,
            "nginx_conf_present": nginx_conf_present,
            "ssl_dir_present": "ssl" in flags,
            "mount_target": mount_target,
            "container": await self.container_status(),
            "config_hash": config_hash,
        }

    async def get_config(self, path: str) -> dict:
        path = validate_install_path(path)
        content = await read_host_file_exact(self._conf_path(path))
        if content is None:
            return {"exists": False, "content": None, "hash": None}
        return {"exists": True, "content": content, "hash": config_sha256(content)}

    async def status(self, path: str) -> dict:
        """Лёгкий статус для live-поллинга панели."""
        path = validate_install_path(path)
        content = await read_host_file_exact(self._conf_path(path))
        return {
            "container": await self.container_status(),
            "config_hash": config_sha256(content) if content is not None else None,
            "reduced_upload_buffer": reduced_upload_buffer(content or ""),
        }

    async def logs(self, tail: int = 100) -> str:
        result = await _docker("logs", "--tail", str(tail), NGINX_CONTAINER, timeout=15)
        return result.output

    async def _compose_nofile(self, path: str) -> Optional[int]:
        compose = await read_host_file_exact(f"{path}/docker-compose.yml")
        if not compose:
            return None
        match = _COMPOSE_NOFILE_RE.search(compose)
        return int(match.group(1)) if match else None

    async def apply_host_limits(self, path: str, content: str) -> str:
        """Пересчитывает помеченные `# auto: node` лимиты под этот хост."""
        if AUTO_MARKER not in content:
            return content
        limits = compute_host_limits(await self._compose_nofile(path))
        return patch_host_limits(content, limits)

    async def missing_certs_on_host(self, path: str, content: str) -> list[str]:
        """Файлы сертификатов из конфига, которых нет на хосте (хостовые пути)."""
        cert_files = config_cert_files(content)
        if not cert_files:
            return []
        compose = await read_host_file_exact(f"{path}/docker-compose.yml") or ""
        host_files = [host_path_for_cert(f, compose, path) for f in cert_files]
        checks = "; ".join(
            f"[ -e {shlex.quote(f)} ] || echo {shlex.quote(f)}" for f in host_files
        )
        result = await get_host_executor().execute(checks, timeout=10, shell="bash")
        if not result.success:
            return []
        reported = set(result.stdout.split())
        return [f for f in host_files if f in reported]

    @staticmethod
    def _missing_certs_message(missing: list[str]) -> str:
        return (
            "Сертификат не найден на хосте: " + ", ".join(missing) +
            ". Выпустите сертификат (например certbot'ом) или исправьте пути "
            "в опциях профиля; для битого симлинка letsencrypt проверьте каталог archive"
        )

    async def validate_content(self, path: str, content: str,
                               force_one_off: bool = False) -> tuple[bool, str]:
        """Проверка кандидата nginx -t без записи в рабочий файл.

        Сначала — существование сертификатов на хосте: ошибка «файла нет»
        человеко-читаема и не зависит от того, примонтирован ли каталог.
        В живом контейнере кандидат кладётся в /tmp через stdin (docker cp
        недоступен: путь хоста не существует в ФС контейнера агента).
        Без живого контейнера (или при force_one_off, когда живому не хватает
        маунтов) — одноразовый контейнер с каталогами сертификатов.
        """
        path = validate_install_path(path)
        content = await self.apply_host_limits(path, content)

        missing = await self.missing_certs_on_host(path, content)
        if missing:
            return False, self._missing_certs_message(missing)

        container = await self.container_status()
        if container["running"] and not force_one_off:
            candidate = f"/tmp/nginx.conf{CANDIDATE_SUFFIX}"
            upload = await _docker(
                "exec", "-i", NGINX_CONTAINER, "sh", "-c", f"cat > {candidate}",
                stdin_data=content,
            )
            if not upload.success:
                return False, f"Не удалось загрузить кандидата в контейнер: {upload.output}"
            check = await _docker(
                "exec", NGINX_CONTAINER, "nginx", "-t", "-c", candidate,
                timeout=_VALIDATE_TIMEOUT,
            )
            await _docker("exec", NGINX_CONTAINER, "rm", "-f", candidate)
            if check.success:
                return True, check.output
            return False, explain_validation_error(check.output)

        image = container["image"] or FALLBACK_NGINX_IMAGE
        mounts = [
            "-v", f"{LETSENCRYPT_ROOT}:{LETSENCRYPT_ROOT}:ro",
            "-v", f"{path}/ssl:/etc/nginx/ssl:ro",
        ]
        covered = [LETSENCRYPT_ROOT, "/etc/nginx/ssl"]
        for cert_file in config_cert_files(content):
            if is_covered_by_mounts(cert_file, covered):
                continue
            mount_dir = cert_mount_dir(cert_file)
            if mount_dir != "/":
                covered.append(mount_dir)
                mounts += ["-v", f"{mount_dir}:{mount_dir}:ro"]
        check = await _docker(
            "run", "--rm", "-i", *mounts,
            "--entrypoint", "sh", image,
            "-c", "cat > /tmp/candidate.conf && nginx -t -c /tmp/candidate.conf",
            timeout=_VALIDATE_TIMEOUT, stdin_data=content,
        )
        if check.success:
            return True, check.output
        return False, explain_validation_error(check.output)

    async def apply_config(self, path: str, content: str, reload_after: bool = True,
                           restart: bool = False, ensure_started: bool = False) -> dict:
        async with self._apply_lock:
            return await self._apply_config_locked(
                path, content, reload_after, restart, ensure_started
            )

    async def _apply_config_locked(self, path: str, content: str, reload_after: bool,
                                   restart: bool, ensure_started: bool) -> dict:
        path = validate_install_path(path)
        conf = self._conf_path(path)

        current = await read_host_file_exact(conf)
        if current is None:
            return self._apply_result(False, f"Файл {conf} не найден — установка Remnawave не обнаружена")

        # Профиль в панели один на весь флот — числа, зависящие от размера
        # хоста, подставляются здесь. Хэш считаем уже от итогового содержимого:
        # его же панель хранит как эталон для drift-детекции.
        content = await self.apply_host_limits(path, content)
        new_hash = config_sha256(content)

        missing = await self.missing_certs_on_host(path, content)
        if missing:
            return self._apply_result(False, self._missing_certs_message(missing), validated=False)

        container = await self.container_status()
        cert_files = config_cert_files(content)

        # Пересоздание контейнера нужно в двух случаях: compose требует правки
        # (фрагментное монтирование nginx.conf из install.sh и/или недостающие
        # тома каталогов сертификатов) либо compose уже в порядке, но контейнер
        # создан до добавления томов и сертификатов не видит.
        compose_patch = await self._prepare_compose_patch(path, cert_files)
        needs_recreate = compose_patch is not None
        if not needs_recreate and container["running"]:
            needs_recreate = bool(await self._certs_not_visible_in_container(cert_files))
        if needs_recreate:
            start = container["running"] or ensure_started
            return await self._apply_with_recreate(
                path, conf, current, content, new_hash, compose_patch, start
            )

        if not container["running"]:
            # Валидируем одноразовым контейнером ДО записи: живого nginx,
            # который отловил бы ошибку через exec nginx -t, здесь нет
            valid, output = await self.validate_content(path, content)
            if not valid:
                return self._apply_result(False, f"Конфиг не прошёл проверку: {output}", validated=False)
            if not await self._write_with_backup(conf, current, content):
                return self._apply_result(False, "Не удалось записать конфиг на хост")
            if ensure_started:
                started, msg = await self._compose_up(path)
                if not started:
                    return self._apply_result(False, f"Конфиг записан, но контейнер не запустился: {msg}",
                                              validated=True, hash_=new_hash)
                return self._apply_result(True, "Конфиг применён, контейнер запущен",
                                          validated=True, reloaded=True, hash_=new_hash)
            return self._apply_result(True, "Конфиг применён (контейнер remnawave-nginx не запущен)",
                                      validated=True, hash_=new_hash)

        if not await self._write_with_backup(conf, current, content):
            return self._apply_result(False, "Не удалось записать конфиг на хост")

        # bind-mount: контейнер уже видит новый файл, работающий nginx —
        # ещё нет (до reload), поэтому откат при ошибке безопасен
        check = await _docker("exec", NGINX_CONTAINER, "nginx", "-t", timeout=_VALIDATE_TIMEOUT)
        if not check.success:
            await self._rollback(conf, current)
            return self._apply_result(
                False,
                f"Конфиг не прошёл проверку, откат: {explain_validation_error(check.output)}",
                validated=False,
            )

        if not reload_after:
            return self._apply_result(True, "Конфиг применён (reload пропущен)",
                                      validated=True, hash_=new_hash)

        if restart:
            action = await _docker("restart", NGINX_CONTAINER, timeout=_RESTART_TIMEOUT)
        else:
            action = await _docker("exec", NGINX_CONTAINER, "nginx", "-s", "reload",
                                   timeout=_RELOAD_TIMEOUT)
        if not action.success:
            await self._rollback(conf, current)
            await _docker("exec", NGINX_CONTAINER, "nginx", "-s", "reload", timeout=_RELOAD_TIMEOUT)
            return self._apply_result(False, f"Reload не удался, откат: {action.output}", validated=True)

        verb = "перезапущен" if restart else "перезагружен"
        return self._apply_result(True, f"Конфиг применён, nginx {verb}",
                                  validated=True, reloaded=True, hash_=new_hash)

    async def _prepare_compose_patch(self, path: str, cert_files: list[str]) -> Optional[dict]:
        """Патч docker-compose.yml установки, если он нужен: перевод фрагментного
        монтирования на полный nginx.conf и/или недостающие тома каталогов
        сертификатов. None — менять нечего."""
        compose_path = f"{path}/docker-compose.yml"
        compose = await read_host_file_exact(compose_path)
        if not compose:
            return None

        patched = patch_compose_mount(compose)
        remounted = patched is not None
        if patched is None:
            patched = compose

        added_volumes = missing_cert_mounts(patched, cert_files)
        with_volumes = patch_compose_volumes(patched, added_volumes)
        if with_volumes is not None:
            patched = with_volumes
        else:
            added_volumes = []

        if patched == compose:
            return None
        return {
            "path": compose_path, "current": compose, "patched": patched,
            "remounted": remounted, "added_volumes": added_volumes,
        }

    async def _certs_not_visible_in_container(self, cert_files: list[str]) -> list[str]:
        """Сертификаты вне маунтов работающего контейнера: compose уже содержит
        нужные тома, но контейнер создан раньше и их не подхватил."""
        if not cert_files:
            return []
        result = await _docker(
            "inspect", "-f", "{{range .Mounts}}{{.Destination}}\n{{end}}", NGINX_CONTAINER,
            timeout=10,
        )
        if not result.success:
            return []
        targets = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        return [f for f in cert_files if not is_covered_by_mounts(f, targets)]

    async def _apply_with_recreate(self, path: str, conf: str, current_conf: str,
                                   content: str, new_hash: str,
                                   compose_patch: Optional[dict], start: bool) -> dict:
        """Применение, требующее пересоздания контейнера.

        Кандидат проверяется одноразовым контейнером ДО правок: живому nginx
        может не хватать маунтов сертификатов, а nginx -t -c проверяет кандидата
        именно как главный конфиг. Затем пишутся compose (если патчился)
        и nginx.conf, контейнер пересоздаётся — иначе смена точки монтирования
        или новые тома не подхватятся.
        """
        valid, output = await self.validate_content(path, content, force_one_off=True)
        if not valid:
            return self._apply_result(False, f"Конфиг не прошёл проверку: {output}", validated=False)

        if compose_patch is not None:
            if not await self._write_with_backup(
                compose_patch["path"], compose_patch["current"], compose_patch["patched"]
            ):
                return self._apply_result(False, "Не удалось обновить docker-compose.yml установки")
        if not await self._write_with_backup(conf, current_conf, content):
            if compose_patch is not None:
                await write_host_file(compose_patch["path"], compose_patch["current"])
            return self._apply_result(False, "Не удалось записать конфиг на хост")

        remounted = bool(compose_patch and compose_patch["remounted"])
        changes = []
        if remounted:
            changes.append("монтирование переведено на полный nginx.conf")
        if compose_patch and compose_patch["added_volumes"]:
            changes.append(
                "в docker-compose.yml добавлены тома сертификатов: "
                + ", ".join(compose_patch["added_volumes"])
            )

        if not start:
            detail = "; ".join(changes) or "контейнер подхватит изменения при запуске"
            return self._apply_result(True, f"Конфиг применён ({detail}; контейнер не запущен)",
                                      validated=True, hash_=new_hash, remounted=remounted)

        recreated, msg = await self._compose_up(path, force_recreate=True)
        survived, startup_report = (await self._container_survived_start()) if recreated else (False, "")
        if not survived:
            if compose_patch is not None:
                await write_host_file(compose_patch["path"], compose_patch["current"])
            await self._rollback(conf, current_conf)
            await self._compose_up(path, force_recreate=True)
            detail = msg if not recreated else explain_validation_error(startup_report)
            return self._apply_result(
                False, f"Не удалось пересоздать контейнер с новым конфигом, откат: {detail}",
                validated=True,
            )

        changes.append("контейнер пересоздан")
        return self._apply_result(True, "Конфиг применён; " + "; ".join(changes),
                                  validated=True, reloaded=True, hash_=new_hash, remounted=remounted)

    async def _container_survived_start(self, expected_restarts: int = 0) -> tuple[bool, str]:
        """После пересоздания контейнер должен не просто стартовать, а пережить
        запуск nginx: `nginx -t` кандидата не биндит порты, и занятый порт
        валит nginx уже в работающем контейнере. `restart: always` тут же
        поднимает его снова, и `docker exec` попадает в окно между смертью и
        рестартом («unable to upgrade to tcp, received 409») — без логов
        причины. Поэтому статус опрашивается несколько секунд, а при падении
        логи контейнера забираются в отчёт до отката, пока они ещё есть.

        `expected_restarts` — счётчик рестартов, с которым контейнер должен
        дожить до конца проверки: ноль после запуска или пересоздания, прежнее
        значение у контейнера, который уже работал.
        """
        deadline = time.monotonic() + _STARTUP_GRACE_SEC
        while True:
            state = await _docker(
                "inspect", "-f", "{{.State.Status}}|{{.RestartCount}}|{{.State.ExitCode}}",
                NGINX_CONTAINER, timeout=10,
            )
            if not state.success:
                return False, f"контейнер не найден после запуска: {state.output}"
            status, _, rest = state.stdout.strip().partition("|")
            restarts, _, exit_code = rest.partition("|")
            if status != "running" or restarts != str(expected_restarts):
                logs = await _docker("logs", "--tail", _STARTUP_LOG_LINES, NGINX_CONTAINER, timeout=10)
                return False, (
                    f"nginx упал сразу после старта (статус {status}, код выхода {exit_code}, "
                    f"перезапусков {restarts}). Лог контейнера:\n{logs.output}"
                )
            if time.monotonic() >= deadline:
                return True, ""
            await asyncio.sleep(_STARTUP_POLL_SEC)

    async def reload(self) -> tuple[bool, str]:
        container = await self.container_status()
        if not container["running"]:
            return False, "Контейнер remnawave-nginx не запущен"
        check = await _docker("exec", NGINX_CONTAINER, "nginx", "-t", timeout=_VALIDATE_TIMEOUT)
        if not check.success:
            return False, f"Текущий конфиг невалиден, reload отменён: {check.output}"
        result = await _docker("exec", NGINX_CONTAINER, "nginx", "-s", "reload",
                               timeout=_RELOAD_TIMEOUT)
        if not result.success:
            return False, result.output
        return True, "nginx перезагружен"

    async def restart(self) -> tuple[bool, str]:
        result = await _docker("restart", NGINX_CONTAINER, timeout=_RESTART_TIMEOUT)
        if not result.success:
            return False, result.output
        return True, "Контейнер remnawave-nginx перезапущен"

    async def stop(self) -> tuple[bool, str]:
        async with self._apply_lock:
            return await self._stop_for_good()

    async def _stop_for_good(self) -> tuple[bool, str]:
        container = await self.container_status()
        if not container["exists"]:
            return True, "Контейнер remnawave-nginx не найден — останавливать нечего"
        result = await _docker("stop", NGINX_CONTAINER, timeout=_STOP_TIMEOUT)
        if not result.success:
            return False, f"Не удалось остановить контейнер: {result.output}"
        # Политика меняется у уже остановленного контейнера. У работающего
        # docker update идёт в runc и срывается, если nginx в эту секунду падает
        # (цикл рестартов), — и до остановки дело бы не дошло
        policy = await _docker("update", "--restart", STOPPED_RESTART_POLICY, NGINX_CONTAINER)
        if not policy.success:
            # Просили остановить — остановлен, поэтому это успех с оговоркой, а не
            # отказ: по отказу панель сочла бы nginx работающим и разошлась с нодой
            logger.warning("remnawave nginx: restart policy not changed: %s", policy.output)
            return True, (
                "Контейнер остановлен, но политика перезапуска не сменилась — после "
                f"перезагрузки сервера он запустится снова: {policy.output}"
            )
        return True, "Контейнер remnawave-nginx остановлен"

    async def _run_state(self) -> RunState:
        result = await _docker(
            "inspect", "-f", "{{.Id}}|{{.State.Status}}|{{.RestartCount}}", NGINX_CONTAINER, timeout=10,
        )
        if not result.success:
            return RunState("", "", 0)
        container_id, _, rest = result.stdout.strip().partition("|")
        status, _, restarts = rest.partition("|")
        return RunState(container_id, status, int(restarts) if restarts.isdigit() else 0)

    async def start(self, path: str) -> tuple[bool, str]:
        path = validate_install_path(path)
        async with self._apply_lock:
            before = await self._run_state()
            # compose, а не docker start: правки docker-compose.yml, сделанные
            # применением конфига при остановленном контейнере, подхватывает
            # только пересоздание
            started, message = await self._compose_up(path)
            if not started:
                return False, f"Контейнер не запустился: {message}"
            # Запуск остановленного контейнера и пересоздание обнуляют счётчик
            # рестартов; у контейнера, который работал и остался тем же, он
            # прежний. Расти за время проверки он не должен ни в одном случае.
            # По одному «запущен» судить нельзя: контейнер в цикле рестартов
            # Docker тоже числит запущенным
            after = await self._run_state()
            untouched = before.status == "running" and after.container_id == before.container_id
            survived, startup_report = await self._container_survived_start(
                before.restarts if untouched else 0
            )
            if survived:
                return True, "Контейнер remnawave-nginx запущен"
            stopped, stop_message = await self._stop_for_good()
            outcome = "контейнер остановлен обратно" if stopped else f"остановить его не удалось ({stop_message})"
            return False, f"Запуск не удался, {outcome}: {explain_validation_error(startup_report)}"

    @staticmethod
    def _apply_result(success: bool, message: str, validated: bool = False,
                      reloaded: bool = False, hash_: Optional[str] = None,
                      remounted: bool = False) -> dict:
        return {
            "success": success,
            "message": message,
            "validated": validated,
            "reloaded": reloaded,
            "hash": hash_,
            "remounted": remounted,
        }

    async def _write_with_backup(self, conf: str, current: str, content: str) -> bool:
        executor = get_host_executor()
        backup = await executor.execute(
            f"cp -f {shlex.quote(conf)} {shlex.quote(conf + BACKUP_SUFFIX)}", timeout=10
        )
        if not (backup.success and backup.exit_code == 0):
            logger.warning("remnawave nginx: backup failed for %s", conf)
            return False
        return await write_host_file(conf, content, mode="644", in_place=True)

    async def _rollback(self, conf: str, previous: str) -> None:
        if not await write_host_file(conf, previous, in_place=True):
            logger.error("remnawave nginx: rollback write failed for %s", conf)

    async def _compose_up(self, path: str, force_recreate: bool = False) -> tuple[bool, str]:
        executor = get_host_executor()
        flags = " --force-recreate" if force_recreate else ""
        result = await executor.execute(
            f"cd {path} && docker compose up -d{flags} {NGINX_CONTAINER}",
            timeout=_COMPOSE_UP_TIMEOUT, shell="bash",
        )
        if result.success and result.exit_code == 0:
            return True, "started"
        return False, (result.stderr or result.stdout or result.error or "compose up failed").strip()


_manager: Optional[RemnawaveNginxManager] = None


def get_remnawave_nginx_manager() -> RemnawaveNginxManager:
    global _manager
    if _manager is None:
        _manager = RemnawaveNginxManager()
    return _manager
