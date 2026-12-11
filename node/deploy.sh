#!/bin/bash
#
# Monitoring Node Agent - Auto Deploy Script
# Supports: Ubuntu 20.04+, Debian 11+
#

# ==================== Safety Settings ====================

set +e  # Handle errors manually

# Prevent interactive prompts during package installation
# needrestart on Ubuntu 22.04+ shows ncurses dialog that hangs scripts
# and can restart sshd, killing the SSH session
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=l
export NEEDRESTART_SUSPEND=1

LOCKFILE="/tmp/monitoring-node-deploy.lock"
LOCK_FD=200

# ==================== Timeouts Configuration ====================

TIMEOUT_APT_UPDATE=120
TIMEOUT_APT_INSTALL=300
TIMEOUT_DOCKER_COMPOSE_DOWN=120
TIMEOUT_SYSTEMCTL=60
TIMEOUT_HEALTH_CHECK=5

# Агент слушает только локальный сокет (command сервиса api в docker-compose.yml),
# снаружи ноду закрывает nginx с mTLS — самопроверки установщика идут через сокет.
AGENT_SOCKET="/run/monitoring-node/api.sock"

MAX_RETRIES=3
RETRY_DELAY=5

# ==================== Lock Management ====================

acquire_lock() {
    eval "exec $LOCK_FD>$LOCKFILE"
    if ! flock -n $LOCK_FD 2>/dev/null; then
        echo -e "\033[0;31m[ERROR] Another deploy is already running\033[0m"
        exit 1
    fi
    echo $$ > "$LOCKFILE"
}

release_lock() {
    flock -u $LOCK_FD 2>/dev/null || true
    rm -f "$LOCKFILE" 2>/dev/null || true
}

# ==================== Cleanup ====================

cleanup() {
    local exit_code=$?
    trap - EXIT INT TERM

    release_lock
    disable_apt_guard

    if [ $exit_code -ne 0 ] && [ $exit_code -ne 130 ] && [ $exit_code -ne 143 ]; then
        echo ""
        echo -e "\033[0;31m[ERROR] Script failed (exit code: $exit_code)\033[0m"
    fi
    
    exit $exit_code
}

trap cleanup EXIT
trap 'echo ""; echo -e "\033[0;31m[ERROR] Interrupted by user (Ctrl+C)\033[0m"; exit 130' INT
trap 'echo ""; echo -e "\033[0;31m[ERROR] Terminated by signal\033[0m"; exit 143' TERM

# ==================== Colors ====================

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $1"; }
log_success() { echo -e "${GREEN}[OK]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# ==================== Safe Execution Helpers ====================

safe_read() {
    local prompt="$1"
    local default="$2"
    local timeout="${3:-30}"
    local input=""
    
    # Ensure we're reading from terminal
    if [ -t 0 ]; then
        # Explicitly print prompt to /dev/tty to ensure visibility
        printf "%s" "$prompt" >/dev/tty 2>/dev/null || printf "%s" "$prompt"
        if read -t "$timeout" -r input </dev/tty 2>/dev/null; then
            if [ -n "$input" ]; then
                echo "$input"
            else
                echo "$default"
            fi
        else
            # Print newline after timeout
            echo "" >/dev/tty 2>/dev/null || true
            echo "$default"
        fi
    else
        # Non-interactive mode - use default
        echo "$default"
    fi
}

# Run command with animated spinner showing elapsed time
spin() {
    local desc="$1"; shift
    local logf
    logf=$(mktemp /tmp/.spin-XXXXXX 2>/dev/null || echo "/tmp/.spin-$$")
    local chars='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    local t0
    t0=$(date +%s)

    "$@" >"$logf" 2>&1 &
    local pid=$!

    # Анимированный спиннер — только в реальном терминале. Вне TTY (запуск
    # по SSH из панели) \r-перерисовка превращается в мусор, поэтому только ждём.
    if [ -t 1 ]; then
        local i=0
        while kill -0 "$pid" 2>/dev/null; do
            local e=$(( $(date +%s) - t0 ))
            local m=$((e / 60)) s=$((e % 60))
            if [ $m -gt 0 ]; then
                printf "\r  \033[0;36m%s\033[0m %s \033[1;33m[%dm %02ds]\033[0m  " \
                    "${chars:$((i % 10)):1}" "$desc" "$m" "$s"
            else
                printf "\r  \033[0;36m%s\033[0m %s \033[1;33m[%ds]\033[0m  " \
                    "${chars:$((i % 10)):1}" "$desc" "$s"
            fi
            i=$((i + 1))
            sleep 0.12 2>/dev/null || sleep 1
        done
    else
        echo "  • ${desc}..."
    fi

    wait "$pid" 2>/dev/null
    local rc=$?
    local e=$(( $(date +%s) - t0 ))
    [ -t 1 ] && printf "\r\033[2K"

    if [ $rc -eq 0 ]; then
        echo -e "  ${GREEN}✓${NC} ${desc} ${CYAN}(${e}s)${NC}"
    else
        echo -e "  ${RED}✗${NC} ${desc} ${RED}— failed after ${e}s${NC}"
        if [ -s "$logf" ]; then
            echo -e "    ${RED}┌── last output ──────────────────────────${NC}"
            tail -15 "$logf" | while IFS= read -r line; do
                echo -e "    ${RED}│${NC} $line"
            done
            echo -e "    ${RED}└─────────────────────────────────────────${NC}"
        fi
    fi

    rm -f "$logf" 2>/dev/null
    return $rc
}

spin_retry() {
    local tmo="$1" retries="$2" delay="$3" desc="$4"
    shift 4

    local attempt=1
    while [ $attempt -le $retries ]; do
        local label="$desc"
        [ "$retries" -gt 1 ] && label="$desc ($attempt/$retries)"

        if spin "$label" timeout "$tmo" "$@"; then
            return 0
        fi

        [ $attempt -lt $retries ] && sleep "$delay"
        attempt=$((attempt + 1))
    done

    return 1
}

suppress_needrestart() {
    if [ -d /etc/needrestart ] || dpkg -l needrestart &>/dev/null 2>&1; then
        mkdir -p /etc/needrestart/conf.d 2>/dev/null || true
        echo '$nrconf{restart} = "l";' > /etc/needrestart/conf.d/no-prompt.conf 2>/dev/null || true
    fi
    pkill -9 needrestart 2>/dev/null || true
}

# ==================== Proxy Support ====================

load_proxy() {
    local conf="/etc/monitoring/proxy.conf"
    [ -f "$conf" ] || return 0
    . "$conf" 2>/dev/null || return 0
    [ "$PROXY_ENABLED" = "1" ] && [ -n "$PROXY_URL" ] || return 0
    export http_proxy="$PROXY_URL" https_proxy="$PROXY_URL"
    export HTTP_PROXY="$PROXY_URL" HTTPS_PROXY="$PROXY_URL"
    export all_proxy="$PROXY_URL" ALL_PROXY="$PROXY_URL"
    export no_proxy="localhost,127.0.0.1,::1" NO_PROXY="localhost,127.0.0.1,::1"
    git config --global http.proxy "$PROXY_URL" 2>/dev/null || true
    git config --global https.proxy "$PROXY_URL" 2>/dev/null || true
}

configure_apt_proxy() {
    if [ -f /etc/apt/apt.conf ]; then
        sed -i '/Acquire::.*::Proxy/d' /etc/apt/apt.conf 2>/dev/null || true
    fi
    for f in /etc/apt/apt.conf.d/*; do
        [ -f "$f" ] || continue
        [ "$(basename "$f")" = "99monitoring-proxy" ] && continue
        if grep -q 'Acquire::.*::Proxy' "$f" 2>/dev/null; then
            sed -i '/Acquire::.*::Proxy/d' "$f" 2>/dev/null || true
        fi
    done

    [ -f /etc/monitoring/proxy.conf ] || return 0
    . /etc/monitoring/proxy.conf 2>/dev/null || return 0
    [ "$PROXY_ENABLED" = "1" ] && [ -n "$PROXY_URL" ] || { rm -f /etc/apt/apt.conf.d/99monitoring-proxy 2>/dev/null; return 0; }

    mkdir -p /etc/apt/apt.conf.d 2>/dev/null || true
    # В адресе прокси бывают логин и пароль, а apt.conf.d по умолчанию читают
    # все: файл заводится закрытым ещё до записи
    install -m 600 /dev/null /etc/apt/apt.conf.d/99monitoring-proxy 2>/dev/null || true
    cat > /etc/apt/apt.conf.d/99monitoring-proxy << PROXYEOF
Acquire::http::Proxy "$PROXY_URL";
Acquire::https::Proxy "$PROXY_URL";
PROXYEOF
    chmod 600 /etc/apt/apt.conf.d/99monitoring-proxy 2>/dev/null || true
}

configure_docker_proxy() {
    [ -f /etc/monitoring/proxy.conf ] || return 0
    . /etc/monitoring/proxy.conf 2>/dev/null || return 0
    [ "$PROXY_ENABLED" = "1" ] && [ -n "$PROXY_URL" ] || return 0
    command -v docker &>/dev/null || return 0

    mkdir -p /etc/systemd/system/docker.service.d 2>/dev/null || true
    cat > /etc/systemd/system/docker.service.d/proxy.conf << PROXYEOF
[Service]
Environment="HTTP_PROXY=$PROXY_URL"
Environment="HTTPS_PROXY=$PROXY_URL"
Environment="NO_PROXY=localhost,127.0.0.1,::1"
PROXYEOF
    timeout 60 systemctl daemon-reload >/dev/null 2>&1 || true
    timeout 60 systemctl restart docker >/dev/null 2>&1 || true
}

# ==================== APT Lock Wait ====================

wait_for_apt_lock() {
    local max_wait=120
    local waited=0
    while fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1 || \
          fuser /var/lib/apt/lists/lock >/dev/null 2>&1 || \
          fuser /var/lib/dpkg/lock >/dev/null 2>&1; do
        if [ $waited -eq 0 ]; then
            log_warn "Waiting for apt lock..."
        fi
        sleep 3
        waited=$((waited + 3))
        if [ $waited -ge $max_wait ]; then
            log_warn "apt lock wait timeout (${max_wait}s), trying anyway..."
            return 0
        fi
    done
    return 0
}

# ==================== dpkg Self-Heal ====================
#
# Сразу после провижининга systemd бывает ещё не готов, и postinst пакетов
# (openssh-server и т.п.) падает на `systemctl restart`, оставляя dpkg в битом
# состоянии — после чего ЛЮБАЯ команда apt валится с "dpkg returned error".
# Гард policy-rc.d=101 запрещает пакетным скриптам трогать сервисы во время
# установки, что разрывает этот цикл, а `dpkg --configure -a` донастраивает
# застрявшие пакеты. На наши прямые `systemctl start docker` гард НЕ влияет —
# его читают только invoke-rc.d/deb-systemd-invoke, а не сам systemctl.

POLICY_RC_D="/usr/sbin/policy-rc.d"
POLICY_RC_D_OWNED=0

enable_apt_guard() {
    if [ ! -e "$POLICY_RC_D" ]; then
        if printf '#!/bin/sh\nexit 101\n' > "$POLICY_RC_D" 2>/dev/null; then
            chmod +x "$POLICY_RC_D" 2>/dev/null || true
            POLICY_RC_D_OWNED=1
        fi
    fi

    wait_for_apt_lock
    DEBIAN_FRONTEND=noninteractive dpkg --configure -a >/dev/null 2>&1 || true
}

disable_apt_guard() {
    [ "$POLICY_RC_D_OWNED" = "1" ] || return 0
    rm -f "$POLICY_RC_D" 2>/dev/null || true
    POLICY_RC_D_OWNED=0
}

# ==================== System Checks ====================

check_disk_space() {
    local required_mb="${1:-2000}"
    local available_mb
    
    available_mb=$(df -m /opt 2>/dev/null | awk 'NR==2 {print $4}' || echo "0")
    
    if [ "$available_mb" -lt "$required_mb" ] 2>/dev/null; then
        log_warn "Low disk space: ${available_mb}MB available, ${required_mb}MB required"
        return 1
    fi
    return 0
}

check_memory() {
    local required_mb="${1:-512}"
    local available_mb
    
    available_mb=$(free -m 2>/dev/null | awk '/^Mem:/ {print $7}' || echo "0")
    
    if [ "$available_mb" -lt "$required_mb" ] 2>/dev/null; then
        log_warn "Low memory: ${available_mb}MB available, ${required_mb}MB recommended"
        return 1
    fi
    return 0
}

# ==================== Core Functions ====================

check_root() {
    if [ "$EUID" -ne 0 ]; then
        log_error "Please run as root: sudo ./deploy.sh"
        exit 1
    fi
}

check_os() {
    if [ -f /etc/os-release ]; then
        . /etc/os-release
        OS=$ID
        VERSION=$VERSION_ID
        log_info "Detected OS: $PRETTY_NAME"
    else
        log_error "Cannot detect OS"
        exit 1
    fi
}

DOCKER_APT_KEY_FPR="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"
DOCKER_APT_KEYRING="/etc/apt/keyrings/docker.gpg"
TIMEOUT_DOCKER_KEY=60

# Ключ репозитория Docker закреплён отпечатком: в доверенные apt уходит только он,
# даже если по дороге ключ подменили или подложили лишний. На место файл ключа
# встаёт только после сверки
install_docker_apt_key() {
    local os_id="$1" gnupg_home rc=1
    gnupg_home=$(mktemp -d) || return 1
    if curl -fsSL --max-time "$TIMEOUT_DOCKER_KEY" "https://download.docker.com/linux/${os_id}/gpg" -o "$gnupg_home/key" \
        && GNUPGHOME="$gnupg_home" gpg --batch --quiet --import "$gnupg_home/key" \
        && GNUPGHOME="$gnupg_home" gpg --batch --with-colons --list-keys 2>/dev/null \
            | awk -F: '$1 == "fpr" {print $10}' | grep -qx "$DOCKER_APT_KEY_FPR" \
        && GNUPGHOME="$gnupg_home" gpg --batch --export "$DOCKER_APT_KEY_FPR" > "$gnupg_home/docker.gpg" \
        && [ -s "$gnupg_home/docker.gpg" ] \
        && install -D -m 0644 "$gnupg_home/docker.gpg" "$DOCKER_APT_KEYRING"; then
        rc=0
    fi
    rm -rf "$gnupg_home"
    return $rc
}

install_docker() {
    if command -v docker &> /dev/null; then
        local docker_version
        docker_version=$(docker --version 2>/dev/null | cut -d ' ' -f3 | cut -d ',' -f1 || echo "unknown")
        log_success "Docker already installed: $docker_version"
        if ensure_docker_running; then
            return 0
        fi
        log_warn "Existing Docker installation is broken, reinstalling..."
    fi

    log_info "Installing Docker..."
    suppress_needrestart
    wait_for_apt_lock

    spin "Removing old Docker packages" \
        env DEBIAN_FRONTEND=noninteractive \
        apt-get remove -y docker docker-engine docker.io containerd runc 2>/dev/null || true

    spin_retry "$TIMEOUT_APT_UPDATE" "$MAX_RETRIES" "$RETRY_DELAY" "Updating package lists" \
        env DEBIAN_FRONTEND=noninteractive \
        apt-get update -qq || log_warn "apt update had issues"

    spin_retry "$TIMEOUT_APT_INSTALL" "$MAX_RETRIES" "$RETRY_DELAY" "Installing Docker dependencies" \
        env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 \
        apt-get install -y -qq \
        -o Dpkg::Options::="--force-confold" \
        -o Dpkg::Options::="--force-confdef" \
        ca-certificates curl gnupg lsb-release || {
        log_error "Failed to install dependencies"
        return 1
    }

    if ! spin "Downloading and verifying Docker GPG key" install_docker_apt_key "$OS"; then
        log_error "Docker repository key was not downloaded or its fingerprint does not match — repository not added"
        return 1
    fi

    echo \
        "deb [arch=$(dpkg --print-architecture) signed-by=${DOCKER_APT_KEYRING}] https://download.docker.com/linux/$OS \
        $(lsb_release -cs) stable" | tee /etc/apt/sources.list.d/docker.list > /dev/null

    spin_retry "$TIMEOUT_APT_UPDATE" "$MAX_RETRIES" "$RETRY_DELAY" "Updating package lists (Docker repo)" \
        env DEBIAN_FRONTEND=noninteractive \
        apt-get update -qq || log_warn "apt update had issues"

    suppress_needrestart
    spin_retry "$TIMEOUT_APT_INSTALL" "$MAX_RETRIES" "$RETRY_DELAY" "Installing Docker Engine" \
        env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 \
        apt-get install -y -qq \
        -o Dpkg::Options::="--force-confold" \
        -o Dpkg::Options::="--force-confdef" \
        docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin || {
        log_error "Failed to install Docker"
        return 1
    }

    if ! ensure_docker_running; then
        log_error "Docker daemon failed to start after install. Check: systemctl status docker; journalctl -u docker -n 50"
        return 1
    fi

    log_success "Docker installed successfully"
}

ensure_docker_running() {
    if docker info >/dev/null 2>&1; then
        return 0
    fi

    log_info "Docker daemon is not running, starting..."

    timeout "$TIMEOUT_SYSTEMCTL" systemctl unmask docker.socket docker.service >/dev/null 2>&1 || true
    timeout "$TIMEOUT_SYSTEMCTL" systemctl enable docker >/dev/null 2>&1 || true
    timeout "$TIMEOUT_SYSTEMCTL" systemctl start docker >/dev/null 2>&1 || true

    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if docker info >/dev/null 2>&1; then
            log_success "Docker daemon is running"
            return 0
        fi
        sleep 1
    done

    return 1
}

_validate_node_secret() {
    # Проверка что NODE_SECRET — валидный urlsafe base64 + JSON с нужными полями.
    # Через python3, потому что GNU base64 не принимает urlsafe без padding.
    NODE_SECRET="$1" python3 - <<'PYEOF' 2>/dev/null
import base64, json, os, sys

secret = os.environ.get("NODE_SECRET", "").strip()
if not secret:
    sys.exit(1)
padding = "=" * (-len(secret) % 4)
try:
    raw = base64.urlsafe_b64decode(secret + padding)
    data = json.loads(raw.decode())
except Exception:
    sys.exit(1)
if data.get("v") != 1:
    sys.exit(1)
for field in ("ca", "crt", "key"):
    if not data.get(field):
        sys.exit(1)
PYEOF
}

prompt_node_secret() {
    # NODE_SECRET может прилетать через env (NODE_SECRET=xxx ./deploy.sh)
    if [ -n "${NODE_SECRET:-}" ]; then
        log_info "NODE_SECRET provided via env"
        return 0
    fi

    # Переустановка: если mTLS-сертификаты уже лежат, просто используем их
    if [ -f nginx/ssl/ca.pem ] && [ -f nginx/ssl/cert.pem ] && [ -f nginx/ssl/key.pem ]; then
        log_success "mTLS certificates already present, reusing existing NODE_SECRET"
        return 0
    fi

    echo
    echo -e "${YELLOW}========================================${NC}"
    echo -e "${YELLOW}             NODE SECRET${NC}"
    echo -e "${YELLOW}========================================${NC}"
    echo
    echo "Откройте панель → Серверы → Добавить сервер → блок «Установка ноды»."
    echo "Скопируйте общий NODE_SECRET (один и тот же для всех нод) и вставьте ниже."
    echo

    local attempt=0
    while [ $attempt -lt 3 ]; do
        NODE_SECRET=$(safe_read "Вставьте NODE_SECRET: " "" 600)
        if [ -z "$NODE_SECRET" ]; then
            log_warn "NODE_SECRET пустой"
            attempt=$((attempt + 1))
            continue
        fi
        if _validate_node_secret "$NODE_SECRET"; then
            export NODE_SECRET
            return 0
        fi
        log_warn "Некорректный NODE_SECRET (ожидается urlsafe base64 с JSON-полями v/ca/crt/key)"
        attempt=$((attempt + 1))
    done

    log_error "NODE_SECRET обязателен"
    exit 1
}

unpack_node_secret_to_ssl() {
    if [ -z "${NODE_SECRET:-}" ]; then
        if [ -f nginx/ssl/ca.pem ] && [ -f nginx/ssl/cert.pem ] && [ -f nginx/ssl/key.pem ]; then
            log_success "Reusing existing mTLS certificates"
            return 0
        fi
        log_error "NODE_SECRET is empty and no cached certificates"
        return 1
    fi

    log_info "Unpacking NODE_SECRET → nginx/ssl/..."
    mkdir -p nginx/ssl 2>/dev/null || true

    local panel_ip_file="$(pwd)/.panel_ip_from_secret"
    rm -f "$panel_ip_file" 2>/dev/null || true

    NODE_SECRET="$NODE_SECRET" SSL_DIR="$(pwd)/nginx/ssl" PANEL_IP_FILE="$panel_ip_file" python3 - <<'PYEOF'
import base64, json, os, sys

secret = os.environ.get("NODE_SECRET", "")
ssl_dir = os.environ.get("SSL_DIR", "")
panel_ip_file = os.environ.get("PANEL_IP_FILE", "")
if not secret or not ssl_dir:
    sys.exit("NODE_SECRET or SSL_DIR missing")

padding = "=" * (-len(secret) % 4)
try:
    raw = base64.urlsafe_b64decode(secret + padding)
    data = json.loads(raw.decode())
except Exception as exc:
    sys.exit(f"Invalid NODE_SECRET: {exc}")

if data.get("v") != 1:
    sys.exit(f"Unsupported NODE_SECRET version: {data.get('v')}")

for field in ("ca", "crt", "key"):
    if not data.get(field):
        sys.exit(f"Missing field: {field}")

os.makedirs(ssl_dir, exist_ok=True)
files = [
    ("ca.pem", data["ca"], 0o644),
    ("cert.pem", data["crt"], 0o644),
    ("key.pem", data["key"], 0o600),
]
for fname, content, mode in files:
    path = os.path.join(ssl_dir, fname)
    with open(path, "w") as f:
        f.write(content)
    os.chmod(path, mode)

panel_ip = data.get("panel_ip", "").strip()
if panel_ip and panel_ip_file:
    with open(panel_ip_file, "w") as f:
        f.write(panel_ip)
PYEOF
    if [ $? -ne 0 ]; then
        log_error "Failed to unpack NODE_SECRET"
        return 1
    fi

    if [ -s "$panel_ip_file" ]; then
        PANEL_IP=$(cat "$panel_ip_file")
        export PANEL_IP
        log_success "Panel IP from token: $PANEL_IP"
    fi
    rm -f "$panel_ip_file" 2>/dev/null || true

    NODE_NAME=$(hostname 2>/dev/null || echo "node")
    export NODE_NAME
    log_success "mTLS certificates installed (node=$NODE_NAME)"
    return 0
}

setup_env() {
    if [ ! -f .env ]; then
        log_info "Creating .env from .env.example..."
        cp .env.example .env 2>/dev/null || {
            log_error "Failed to copy .env.example"
            return 1
        }
    fi
    # .env без перевода строки в конце: первая дописанная переменная склеилась бы
    # с его последней строкой
    if [ -n "$(tail -c 1 .env 2>/dev/null)" ]; then
        echo >> .env
    fi

    if grep -q "^PANEL_IP=" .env 2>/dev/null; then
        sed -i "s/^PANEL_IP=.*/PANEL_IP=$PANEL_IP/" .env
    else
        echo "" >> .env
        echo "# Panel IP (set by deploy.sh, used for UFW firewall rule)" >> .env
        echo "PANEL_IP=$PANEL_IP" >> .env
    fi

    # Кастомный порт mTLS-API: env NODE_API_PORT задаёт его при установке;
    # без него уже настроенный в .env порт не трогаем (переустановка)
    if [ -n "${NODE_API_PORT:-}" ]; then
        if ! printf '%s' "$NODE_API_PORT" | grep -qE '^[0-9]+$' || [ "$NODE_API_PORT" -lt 1 ] || [ "$NODE_API_PORT" -gt 65535 ]; then
            log_error "NODE_API_PORT must be a port number (1-65535), got: $NODE_API_PORT"
            return 1
        fi
        if grep -q "^NODE_API_PORT=" .env 2>/dev/null; then
            sed -i "s/^NODE_API_PORT=.*/NODE_API_PORT=$NODE_API_PORT/" .env
        else
            echo "NODE_API_PORT=$NODE_API_PORT" >> .env
        fi
        log_info "Node API port: $NODE_API_PORT"
    fi

    if [ -n "${NODE_NAME:-}" ]; then
        if grep -q "^NODE_NAME=" .env; then
            sed -i "s/^NODE_NAME=.*/NODE_NAME=$NODE_NAME/" .env
        else
            echo "NODE_NAME=$NODE_NAME" >> .env
        fi
    fi

    # Убираем legacy API_KEY — mTLS заменил его
    if grep -q "^API_KEY=" .env 2>/dev/null; then
        sed -i "/^API_KEY=/d" .env
    fi

    # Канал обновлений: установка с dev-ветки тянет и dev-образы из GHCR
    local image_tag="latest"
    [ "${MON_BRANCH:-main}" = "dev" ] && image_tag="dev"
    if grep -q "^MON_IMAGE_TAG=" .env 2>/dev/null; then
        sed -i "s/^MON_IMAGE_TAG=.*/MON_IMAGE_TAG=$image_tag/" .env
    else
        echo "MON_IMAGE_TAG=$image_tag" >> .env
    fi

    # Права панели на этой ноде. Свою проверку держим здесь, а не только в
    # install.sh: deploy.sh запускают и напрямую, а "&" в правой части sed
    # раскрылся бы в найденный текст.
    if [ -n "${MON_NODE_CAPABILITIES:-}" ]; then
        if printf '%s' "$MON_NODE_CAPABILITIES" | grep -qE '^[A-Za-z:, ]+$'; then
            if grep -q "^NODE_CAPABILITIES=" .env 2>/dev/null; then
                sed -i "s|^NODE_CAPABILITIES=.*|NODE_CAPABILITIES=$MON_NODE_CAPABILITIES|" .env
            else
                echo "NODE_CAPABILITIES=$MON_NODE_CAPABILITIES" >> .env
            fi
            log_info "Node capabilities: $MON_NODE_CAPABILITIES"
        else
            log_error "MON_NODE_CAPABILITIES contains unexpected characters, ignored"
        fi
    fi

    log_success "Environment configured"
}

# The node used to install /etc/cron.d/certbot-renew, which stopped HAProxy
# unconditionally every night at 03:00 — killing every established tunnel on
# every port even when nothing was due for renewal. Certificate renewal is
# operator-driven now (HAProxy page). Exact filenames only: the Debian certbot
# package ships /etc/cron.d/certbot and certbot.timer — never touch those.
cleanup_legacy_cert_cron() {
    if [ -f /etc/cron.d/certbot-renew ] || [ -f /opt/monitoring-node/renew-certs.sh ]; then
        rm -f /etc/cron.d/certbot-renew /opt/monitoring-node/renew-certs.sh 2>/dev/null || true
        rm -f /var/log/certbot-renew.log 2>/dev/null || true
        log_success "Removed legacy certbot renewal cron (was stopping HAProxy nightly)"
    fi
}

check_haproxy_status() {
    log_info "Checking HAProxy status..."
    
    if timeout 5 systemctl is-active --quiet haproxy 2>/dev/null; then
        log_success "HAProxy service is running (will not be restarted)"
    elif command -v haproxy &>/dev/null; then
        log_info "HAProxy is installed but not running"
    else
        log_info "HAProxy is not installed"
    fi
}

ensure_haproxy_dir() {
    if [ ! -d "/etc/haproxy" ]; then
        log_info "Creating /etc/haproxy directory..."
        mkdir -p /etc/haproxy 2>/dev/null || true
        chmod 755 /etc/haproxy 2>/dev/null || true
    fi
}

validate_ip() {
    local ip=$1
    if [[ $ip =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
        IFS='.' read -ra ADDR <<< "$ip"
        for i in "${ADDR[@]}"; do
            if [ "$i" -gt 255 ] 2>/dev/null; then
                return 1
            fi
        done
        return 0
    fi
    return 1
}

# Фактический порт mTLS-API: env установки → .env (переустановка) → дефолт 9100
effective_api_port() {
    local port="${NODE_API_PORT:-}"
    [ -z "$port" ] && port=$(grep -s '^NODE_API_PORT=' .env | head -1 | cut -d= -f2 | tr -dc '0-9')
    [ -z "$port" ] && port=9100
    echo "$port"
}

ask_panel_ip() {
    if [ -n "${PANEL_IP:-}" ] && validate_ip "$PANEL_IP"; then
        log_success "Using panel IP from NODE_SECRET: $PANEL_IP"
        return 0
    fi

    echo ""
    echo -e "${YELLOW}========================================${NC}"
    echo -e "${YELLOW}       Panel IP Configuration${NC}"
    echo -e "${YELLOW}========================================${NC}"
    echo ""
    echo -e "Enter the IP address of your monitoring panel."
    echo -e "Node API port ($(effective_api_port)) will be accessible ONLY from this IP."
    echo ""

    local max_attempts=5
    local attempt=0

    while [ $attempt -lt $max_attempts ]; do
        PANEL_IP=$(safe_read "Panel IP address: " "" 60)
        
        if [ -z "$PANEL_IP" ]; then
            log_error "IP address cannot be empty"
            attempt=$((attempt + 1))
            continue
        fi
        
        if validate_ip "$PANEL_IP"; then
            log_success "IP address validated: $PANEL_IP"
            return 0
        else
            log_error "Invalid IP address format. Please enter a valid IPv4 address."
            attempt=$((attempt + 1))
        fi
    done
    
    log_error "Too many invalid attempts"
    exit 1
}

setup_firewall() {
    log_info "Configuring firewall..."

    if ! command -v ufw &> /dev/null; then
        suppress_needrestart
        wait_for_apt_lock
        spin_retry "$TIMEOUT_APT_UPDATE" "$MAX_RETRIES" "$RETRY_DELAY" "Updating package lists" \
            env DEBIAN_FRONTEND=noninteractive \
            apt-get update -qq || true
        spin_retry "$TIMEOUT_APT_INSTALL" "$MAX_RETRIES" "$RETRY_DELAY" "Installing UFW" \
            env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 \
            apt-get install -y -qq \
            -o Dpkg::Options::="--force-confold" \
            -o Dpkg::Options::="--force-confdef" \
            ufw || log_warn "UFW installation had issues"
    fi

    if ! command -v ipset &> /dev/null; then
        suppress_needrestart
        wait_for_apt_lock
        spin_retry "$TIMEOUT_APT_INSTALL" "$MAX_RETRIES" "$RETRY_DELAY" "Installing ipset" \
            env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 \
            apt-get install -y -qq \
            -o Dpkg::Options::="--force-confold" \
            -o Dpkg::Options::="--force-confdef" \
            ipset || log_warn "ipset installation had issues"
    else
        log_success "ipset already installed"
    fi
    
    local ufw_was_active=false
    if ufw status 2>/dev/null | grep -q "Status: active"; then
        ufw_was_active=true
    fi
    
    ask_panel_ip

    local api_port
    api_port=$(effective_api_port)

    ufw delete allow 9100/tcp >/dev/null 2>&1 || true

    log_info "Adding UFW rule: allow port $api_port from $PANEL_IP"
    ufw allow from "$PANEL_IP" to any port "$api_port" proto tcp comment "Monitoring API from Panel" >/dev/null 2>&1 || \
    ufw allow from "$PANEL_IP" to any port "$api_port" proto tcp >/dev/null 2>&1 || true

    ufw allow 80/tcp comment "HTTP for Let's Encrypt" >/dev/null 2>&1 || true
    ufw allow ssh >/dev/null 2>&1 || ufw allow 22/tcp >/dev/null 2>&1 || true

    if [ "$ufw_was_active" = true ]; then
        log_success "Firewall configured"
    else
        log_warn "UFW is not active - rules added but firewall remains disabled"
    fi

    log_info "Port $api_port accessible only from: $PANEL_IP"
}

# Все образы из compose уже есть локально? На ноде под ТСПУ, где GHCR недоступен,
# оператор переносит образ вручную (`docker save` на достижимой машине → `docker
# load` на ноде) — тогда pull ожидаемо падает, но сборка не нужна.
compose_images_present() {
    local images image
    images=$(docker compose config --images 2>/dev/null) || return 1
    [ -n "$images" ] || return 1
    while IFS= read -r image; do
        [ -z "$image" ] && continue
        docker image inspect "$image" >/dev/null 2>&1 || return 1
    done <<< "$images"
    return 0
}

pull_and_start() {
    log_info "Building and starting containers..."

    spin "Stopping old containers" \
        timeout "$TIMEOUT_DOCKER_COMPOSE_DOWN" docker compose down 2>/dev/null || true

    # Блок-режим (сервер без доступа к реестру): не тратим 20 мин на обречённый pull.
    # Либо образ уже на диске (доставлен/загружен вручную) — поднимаемся на нём,
    # либо быстрый выход 20 «нужна доставка образа с панели».
    if [ "${MON_ALLOW_LOCAL_BUILD:-1}" = "0" ]; then
        if compose_images_present; then
            log_success "Образ уже на диске — скачивание не требуется"
        else
            log_error "Образ недоступен из реестра, скачивание/сборка отключены — доставьте образ с панели"
            exit 20
        fi
    elif ! spin_retry 240 5 10 "Pulling Docker images" docker compose pull 2>/dev/null; then
        if compose_images_present; then
            log_success "Registry unreachable — using images already present locally"
        else
            log_warn "Failed to pull from registry, building locally..."
            spin "Pulling base images" bash -c \
                'docker compose pull --ignore-buildable 2>/dev/null || true'
            spin_retry 600 2 10 "Building images from source" docker compose build || {
                log_error "Failed to build images"
                exit 1
            }
        fi
    fi

    ensure_haproxy_dir

    spin "Starting containers" docker compose up -d || {
        log_error "Failed to start containers"
        exit 1
    }

    # Cleanup dangling images and build cache from previous versions
    docker image prune -f >/dev/null 2>&1 || true
    docker builder prune -f --keep-storage=500MB >/dev/null 2>&1 || true
}

# GET во внутренний API агента, $1 — путь
agent_get() {
    timeout "$TIMEOUT_HEALTH_CHECK" curl -sf --unix-socket "$AGENT_SOCKET" "http://localhost$1"
}

wait_for_services() {
    log_info "Waiting for services to start..."
    
    local max_attempts=30
    local attempt=1

    while [ $attempt -le $max_attempts ]; do
        if agent_get /health > /dev/null 2>&1; then
            log_success "Services are ready"
            return 0
        fi
        sleep 2
        attempt=$((attempt + 1))
    done

    log_warn "Services may still be starting"
    return 0
}

check_endpoints() {
    log_info "Checking API endpoints..."

    echo ""

    echo -n "  /health: "
    local response
    response=$(agent_get /health 2>/dev/null || echo "")
    if echo "$response" | grep -q '"status":"ok"'; then
        echo -e "${GREEN}OK${NC}"
    else
        echo -e "${RED}FAIL${NC}"
    fi

    echo -n "  /api/metrics: "
    response=$(agent_get /api/metrics 2>/dev/null || echo "")
    if echo "$response" | grep -q '"cpu"'; then
        echo -e "${GREEN}OK${NC}"
    else
        echo -e "${RED}FAIL${NC}"
    fi

    echo -n "  /api/haproxy/status: "
    response=$(agent_get /api/haproxy/status 2>/dev/null || echo "")
    if echo "$response" | grep -q '"running":true'; then
        echo -e "${GREEN}OK (running)${NC}"
    elif echo "$response" | grep -q '"running":false'; then
        echo -e "${YELLOW}OK (stopped)${NC}"
    else
        echo -e "${RED}FAIL${NC}"
    fi

    # Снаружи ноду видно только через nginx с mTLS, а клиентский сертификат
    # лежит на панели — с самой ноды полноценный запрос не сделать,
    # поэтому проверяется только то, что порт принимает соединения.
    local api_port
    api_port=$(effective_api_port)
    echo -n "  nginx :$api_port (mTLS): "
    if timeout "$TIMEOUT_HEALTH_CHECK" bash -c "</dev/tcp/127.0.0.1/$api_port" 2>/dev/null; then
        echo -e "${GREEN}OK${NC}"
    else
        echo -e "${RED}FAIL${NC}"
    fi

    echo ""
}

get_server_ip() {
    local ip=""
    local services=(
        "https://api.ipify.org"
        "https://icanhazip.com"
        "https://ifconfig.me"
        "https://2ip.me/api/ip"
        "https://checkip.amazonaws.com"
        "https://ipinfo.io/ip"
        "https://ident.me"
        "https://ifconfig.co"
        "https://ipecho.net/plain"
        "https://ip.sb"
    )

    for svc in "${services[@]}"; do
        ip=$(timeout 5 curl -4 -fsSL --noproxy '*' --connect-timeout 3 --max-time 5 "$svc" 2>/dev/null | tr -d '[:space:]')
        if [[ "$ip" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
            echo "$ip"
            return 0
        fi
    done

    ip=$(ip -4 route get 1.1.1.1 2>/dev/null | grep -oE 'src [0-9.]+' | awk '{print $2}')
    [ -n "$ip" ] && echo "$ip" && return 0

    ip=$(hostname -I 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+' | head -1)
    [ -n "$ip" ] && echo "$ip" && return 0

    echo "unknown"
}

show_status() {
    local server_ip
    server_ip=$(get_server_ip)
    local ca_fp="unknown"
    if [ -f nginx/ssl/ca.pem ]; then
        ca_fp=$(openssl x509 -in nginx/ssl/ca.pem -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2 || echo "unknown")
    fi

    echo ""
    echo "=========================================="
    echo -e "${GREEN}Deployment Complete!${NC}"
    echo "=========================================="
    echo ""
    echo -e "${GREEN}Firewall Configuration:${NC}"
    echo "  - Panel IP (port $(effective_api_port) allowed): $PANEL_IP"
    echo "  - SSH (port 22): Open for all"
    echo "  - HTTP (port 80): Open for all"
    echo ""

    echo -e "${GREEN}HAProxy (native systemd service):${NC}"
    if timeout 5 systemctl is-active --quiet haproxy 2>/dev/null; then
        echo -e "  - Status: ${GREEN}Running${NC}"
    elif command -v haproxy &>/dev/null; then
        echo -e "  - Status: ${YELLOW}Stopped${NC}"
    else
        echo -e "  - Status: ${YELLOW}Not installed${NC}"
    fi
    echo "  - Config: /etc/haproxy/haproxy.cfg"
    echo ""
    echo "Container status:"
    docker compose ps 2>/dev/null || true
    echo ""
    echo "Commands:"
    echo "  docker compose logs -f          # View API logs"
    echo "  docker compose restart          # Restart API"
    echo "  systemctl status haproxy        # HAProxy status"
    echo ""

    echo ""
    echo -e "  ${GREEN}══ NODE READY (mTLS) ══${NC}"
    echo ""
    echo -e "    ${YELLOW}Server IP:${NC}   ${CYAN}${server_ip}${NC}"
    echo -e "    ${YELLOW}Port:${NC}        ${CYAN}$(effective_api_port)${NC}"
    echo -e "    ${YELLOW}Auth:${NC}        ${CYAN}mTLS (client certificate required)${NC}"
    echo -e "    ${YELLOW}CA fp SHA256:${NC}"
    echo -e "    ${BLUE}${ca_fp}${NC}"
    echo ""
    echo -e "    ${GREEN}This node accepts only panel clients signed by the above CA.${NC}"
    echo ""

    safe_read "Press Enter to finish..." "" 7200 >/dev/null
}

# ==================== Main ====================

main() {
    acquire_lock
    
    echo ""
    echo "=========================================="
    echo " Monitoring Node Agent - Deploy Script"
    echo "=========================================="
    echo ""

    check_root
    check_os
    load_proxy
    configure_apt_proxy
    check_disk_space 2000 || true
    check_memory 512 || true
    check_haproxy_status
    prompt_node_secret
    unpack_node_secret_to_ssl || exit 1
    enable_apt_guard
    install_docker || exit 1
    configure_docker_proxy
    setup_firewall
    setup_env || exit 1
    cleanup_legacy_cert_cron
    pull_and_start
    wait_for_services
    check_endpoints
    show_status
}

cd "$(dirname "$0")" || exit 1
main "$@"
