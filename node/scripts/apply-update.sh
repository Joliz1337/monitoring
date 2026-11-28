#!/bin/bash
#
# Apply Update Script - called by update.sh after downloading new version
# This ensures all update logic uses the LATEST code
#

set -e

# Prevent interactive prompts during package installation
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=l
export NEEDRESTART_SUSPEND=1

CONTAINERS_STOPPED=0
# 1 — рестарт начат: до исправного старта образы на диске не трогаются, прежний —
# единственное, на что нода может вернуться
RESTART_STARTED=0

AGENT_IMAGE_REPO="ghcr.io/joliz1337/monitoring-node-api"
# Под этим тегом прежний образ агента хранится, пока проверяется новый
ROLLBACK_IMAGE="${AGENT_IMAGE_REPO}:rollback"

# Сборке образа на ноде нужны базовый образ, слои apt и pip и кэш — около 1,5 ГБ.
# На диске, где свободно меньше, она забила бы его до отказа
MIN_FREE_MB_FOR_BUILD=2000

# Свободно на разделе с хранилищем Docker, МБ. Пусто — узнать не удалось
docker_free_mb() {
    local root
    root=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null)
    [ -d "$root" ] || root=/var/lib/docker
    df -Pm "$root" 2>/dev/null | awk 'NR==2 {print $4}'
}

# Образы ноды под тегом, отличным от действующего в .env: остались после смены
# канала или отката на версию, сюда же локальная сборка старых версий, чей compose
# ещё не называл образ. Тег у них есть, поэтому image prune их не видит. Образ,
# занятый контейнером, docker rmi не удаляет
remove_stale_node_images() {
    local keep_tag stale
    keep_tag=$(sed -n 's/^MON_IMAGE_TAG=//p' "${NODE_DIR:-/opt/monitoring-node}/.env" 2>/dev/null | tail -1)
    docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null \
        | grep -E '^(ghcr\.io/joliz1337/monitoring-node-api|monitoring-node-api):' \
        | grep -vxF "ghcr.io/joliz1337/monitoring-node-api:${keep_tag:-latest}" \
        | while read -r stale; do docker rmi "$stale" >/dev/null 2>&1 || true; done
}

# Остатки обновлений: образы без тега (прежние версии ноды), образы ноды под
# другим тегом, кэш сборки, архив образа от прежних версий панели. Убираются и
# перед скачиванием, и после сорвавшегося обновления: на ноде, которая раз за
# разом не может обновиться, уборка в конце удачного прохода не наступает
# никогда, и диск забивается
cleanup_update_leftovers() {
    # Страховочный тег отката снимается первым: пока он есть, уборка ниже могла
    # бы снять с работающего образа рабочий тег, а оставить этот
    docker rmi "$ROLLBACK_IMAGE" >/dev/null 2>&1 || true
    docker image prune -f >/dev/null 2>&1 || true
    remove_stale_node_images || true
    docker builder prune -f --keep-storage=500MB >/dev/null 2>&1 || true
    rm -f /tmp/mon-node-img.tar.gz 2>/dev/null || true
}

# Клон, из которого запущен этот скрипт. update.sh до своей уборки не доходит:
# он уходит сюда через exec. Чужие каталоги (агент ноды кладёт клон в свой и
# убирает его сам) не трогаются
remove_update_clone() {
    case "$TMP_DIR" in
        /tmp/node-update-*) rm -rf "$TMP_DIR" 2>/dev/null || true ;;
    esac
}

cleanup() {
    local exit_code=$?
    if [ $exit_code -ne 0 ]; then
        echo ""
        echo -e "\033[0;31m[ERROR] Script interrupted or failed (exit code: $exit_code)\033[0m"
        if [ "$CONTAINERS_STOPPED" = "1" ]; then
            echo -e "\033[1;33m[RECOVERY] Restarting containers after failed update...\033[0m"
            cd "$NODE_DIR" 2>/dev/null || cd /opt/monitoring-node 2>/dev/null || true
            # up -d может упасть на ожидании healthy, оставив nginx в Created —
            # добиваем прямым стартом без ожидания здоровья
            if docker compose up -d 2>/dev/null || docker compose start 2>/dev/null \
                || docker start monitoring-api monitoring-nginx 2>/dev/null; then
                echo -e "\033[0;32m[RECOVERY] Containers restarted successfully\033[0m"
            else
                echo -e "\033[0;31m[RECOVERY] Failed to restart containers! Manual intervention required\033[0m"
                echo -e "\033[0;31m[RECOVERY] Run: cd /opt/monitoring-node && docker compose up -d\033[0m"
            fi
        elif [ "$RESTART_STARTED" != "1" ]; then
            # Сбой до рестарта — на скачивании или сборке: убираем то, что они
            # оставили. Сорвался сам рестарт или агент не поднялся на новом
            # образе — образы не трогаем: прежний ещё может понадобиться, чтобы
            # вернуть ноду руками
            cleanup_update_leftovers
        fi
    fi
    remove_update_clone
    exit $exit_code
}
trap cleanup EXIT
trap 'echo ""; echo -e "\033[0;31m[ERROR] Interrupted by user (Ctrl+C)\033[0m"; exit 130' INT
trap 'echo ""; echo -e "\033[0;31m[ERROR] Terminated by signal\033[0m"; exit 143' TERM

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

log_info() { echo -e "${CYAN}[INFO]${NC} $1"; }
log_success() { echo -e "${GREEN}[OK]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# Метка этапа для агента ноды: по последней из них в логе апдейтера панель
# показывает, на каком шаге обновление. В терминале при ручном запуске не нужна
stage() { [ -t 1 ] || echo "[STAGE] $1"; }

# ==================== Container Detection ====================

IN_CONTAINER=0
if [ -f /.dockerenv ] || grep -qE 'docker|lxc|containerd' /proc/1/cgroup 2>/dev/null; then
    IN_CONTAINER=1
    log_warn "Running inside container — host package management (apt-get, systemctl) will be skipped"
fi

# ==================== Progress Spinner ====================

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
load_proxy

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

# ==================== Configuration ====================

# Timeouts (in seconds)
# Pull идёт ДО остановки контейнеров, поэтому длинный таймаут безопасен: нода
# продолжает работать на старой версии всё время скачивания. На нодах с очень
# медленной сетью один слой может качаться 10-15+ минут (реальный случай: 755с).
# Docker переиспользует уже скачанные слои между попытками.
DOCKER_PULL_TIMEOUT="${DOCKER_PULL_TIMEOUT:-1800}"
DOCKER_PULL_RETRIES=3
DOCKER_PULL_RETRY_DELAY=15

# Агент слушает только локальный сокет (command сервиса api в docker-compose.yml)
AGENT_SOCKET="/run/monitoring-node/api.sock"
AGENT_CONTAINER="monitoring-api"
# По истечении ожидания нода откатывается на прежний образ, поэтому запас с
# избытком: на старте агент восстанавливает правила iptables, и на загруженной
# ноде это десятки секунд
HEALTH_MAX_ATTEMPTS=60
HEALTH_RETRY_DELAY=2
# Агент, принявший соединение и замолчавший, без потолка повесил бы обновление
HEALTH_PROBE_TIMEOUT=3
# Откат удаляет контейнер неподнявшегося агента вместе с его логом — хвост
# лога печатается до отката, иначе причину уже не узнать
FAILED_AGENT_LOG_LINES=20

# Arguments
TMP_DIR="$1"
NODE_DIR="$2"
CURRENT_VERSION="$3"
# Ветка/реф обновления: явный 4-й аргумент от апдейтера; если запуск пришёл от
# старой версии без аргумента — вычитываем ветку из .git/HEAD скачанного клона
TARGET_REF="${4:-}"
if [ -z "$TARGET_REF" ] && [ -f "$TMP_DIR/.git/HEAD" ]; then
    TARGET_REF=$(sed -n 's|^ref: refs/heads/||p' "$TMP_DIR/.git/HEAD" | head -1)
fi

if [ -z "$TMP_DIR" ] || [ -z "$NODE_DIR" ]; then
    log_error "Usage: apply-update.sh <tmp_dir> <node_dir> [current_version] [target_ref]"
    exit 1
fi

# ==================== HAProxy Functions ====================

ensure_haproxy_dir() {
    if [ ! -d "/etc/haproxy" ]; then
        log_info "Creating /etc/haproxy directory..."
        mkdir -p /etc/haproxy
        chmod 755 /etc/haproxy
    fi
}

check_haproxy_container() {
    if docker ps -a --format '{{.Names}}' 2>/dev/null | grep -q "^monitoring-haproxy$"; then
        return 0
    fi
    return 1
}

check_native_haproxy() {
    command -v haproxy &>/dev/null
}

wait_for_apt_lock() {
    local max_wait=60
    local waited=0
    
    while fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1 || \
          fuser /var/lib/apt/lists/lock >/dev/null 2>&1 || \
          fuser /var/lib/dpkg/lock >/dev/null 2>&1; do
        if [ $waited -eq 0 ]; then
            log_warn "Waiting for apt lock (another process is using apt)..."
        fi
        sleep 2
        waited=$((waited + 2))
        if [ $waited -ge $max_wait ]; then
            log_error "Timeout waiting for apt lock after ${max_wait}s"
            return 1
        fi
    done
    return 0
}

install_native_haproxy() {
    log_info "Installing native HAProxy..."
    suppress_needrestart

    if ! wait_for_apt_lock; then
        log_error "Cannot acquire apt lock"
        return 1
    fi

    spin_retry 120 3 5 "Updating package lists" \
        env DEBIAN_FRONTEND=noninteractive \
        apt-get update -qq || log_warn "apt-get update had issues, continuing anyway..."

    suppress_needrestart
    if spin_retry 180 3 5 "Installing HAProxy" \
        env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 \
        apt-get install -y -qq \
        -o Dpkg::Options::="--force-confold" \
        -o Dpkg::Options::="--force-confdef" \
        haproxy; then
        return 0
    else
        log_error "Failed to install HAProxy"
        return 1
    fi
}

install_ipset() {
    if command -v ipset &>/dev/null; then
        log_success "ipset already installed"
        return 0
    fi

    suppress_needrestart

    if ! wait_for_apt_lock; then
        log_error "Cannot acquire apt lock"
        return 1
    fi

    if spin_retry 120 3 5 "Installing ipset" \
        env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 \
        apt-get install -y -qq \
        -o Dpkg::Options::="--force-confold" \
        -o Dpkg::Options::="--force-confdef" \
        ipset; then
        return 0
    else
        log_warn "Failed to install ipset — IP blocklist may not work"
        return 1
    fi
}

# На минимальных образах ОС rsync отсутствует — без него копирование файлов
# невозможно, а контейнеры ещё не тронуты, так что обновление просто отменяется
ensure_rsync() {
    command -v rsync &>/dev/null && return 0
    if [ $IN_CONTAINER -eq 1 ] || ! command -v apt-get &>/dev/null; then
        log_error "rsync is required for the update — install it on the host and run the update again"
        return 1
    fi

    suppress_needrestart
    wait_for_apt_lock || true
    spin_retry 300 3 5 "Installing rsync" \
        env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 \
        apt-get install -y -qq rsync \
        || spin_retry 300 2 5 "Installing rsync (after apt update)" bash -c \
            'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq rsync'

    command -v rsync &>/dev/null && return 0
    log_error "Failed to install rsync — install it manually and run the update again"
    return 1
}

migrate_haproxy_config_from_volume() {
    # Check for config in Docker volume (old container setup)
    local volume_config="/var/lib/docker/volumes/monitoring-node_haproxy_config/_data/haproxy.cfg"
    local host_config="/etc/haproxy/haproxy.cfg"
    
    if [ -f "$volume_config" ]; then
        log_info "Found HAProxy config in Docker volume"
        
        # Check if volume config has actual rules (not just defaults)
        if grep -q "RULES START" "$volume_config" && grep -q "frontend\|backend" "$volume_config"; then
            log_info "Migrating config from Docker volume..."
            
            # Backup existing config if present
            if [ -f "$host_config" ]; then
                cp "$host_config" "${host_config}.bak.$(date +%s)"
            fi
            
            # Copy from volume to host
            cp "$volume_config" "$host_config"
            chmod 644 "$host_config"
            log_success "Config migrated from Docker volume"
            return 0
        else
            log_info "Volume config has no rules, skipping migration"
        fi
    fi
    
    return 1
}

migrate_haproxy_container_to_native() {
    log_info "=== HAProxy Migration: Container → Native ==="
    
    # First, try to migrate config from Docker volume BEFORE stopping container
    local config_migrated=0
    if migrate_haproxy_config_from_volume; then
        config_migrated=1
    fi
    
    # Install native HAProxy if not present
    if ! check_native_haproxy; then
        if ! install_native_haproxy; then
            log_error "Failed to install native HAProxy"
            return 1
        fi
    else
        log_success "Native HAProxy already installed"
    fi
    
    # Stop and remove container
    log_info "Stopping HAProxy container..."
    docker stop monitoring-haproxy >/dev/null 2>&1 || true
    docker rm -f monitoring-haproxy >/dev/null 2>&1 || true
    log_success "HAProxy container removed"
    
    # If config wasn't migrated yet, try again (in case volume check failed earlier)
    if [ $config_migrated -eq 0 ]; then
        migrate_haproxy_config_from_volume || true
    fi
    
    # Validate and start HAProxy
    if [ -f "/etc/haproxy/haproxy.cfg" ]; then
        log_info "Validating HAProxy config..."
        if haproxy -c -f /etc/haproxy/haproxy.cfg >/dev/null 2>&1; then
            log_success "Config is valid"
            
            log_info "Enabling native HAProxy service..."
            systemctl enable haproxy >/dev/null 2>&1 || true
            
            log_info "Starting native HAProxy service..."
            systemctl start haproxy >/dev/null 2>&1 || true
            
            if systemctl is-active --quiet haproxy; then
                log_success "Native HAProxy started successfully"
            else
                log_warn "HAProxy failed to start - check: journalctl -u haproxy"
            fi
        else
            log_warn "HAProxy config is invalid - service not started"
            log_warn "Fix config and start manually: systemctl start haproxy"
        fi
    else
        log_info "No HAProxy config found - service not started"
        log_info "Configure HAProxy via panel or manually"
    fi
    
    log_success "=== HAProxy Migration Complete ==="
    return 0
}

ensure_native_haproxy() {
    if check_native_haproxy; then
        return 0
    fi
    log_info "Native HAProxy not found, installing..."
    install_native_haproxy
}

# ==================== DNS Configuration ====================

configure_dns() {
    local DNS_PRIMARY="1.1.1.1"
    local DNS_SECONDARY="8.8.8.8"
    local DNS_FALLBACK1="1.0.0.1"
    local DNS_FALLBACK2="8.8.4.4"

    local KNOWN_DNS_PATTERN="8\.8\.8\.8|8\.8\.4\.4|208\.67\.222\.222|208\.67\.220\.220|77\.88\.8\.8|77\.88\.8\.1|9\.9\.9\.9|149\.112\.112\.112|4\.2\.2\.1|4\.2\.2\.2|1\.1\.1\.1|1\.0\.0\.1"

    log_info "Configuring DNS ($DNS_PRIMARY, $DNS_SECONDARY)..."

    # ── Шаг 1: systemd-resolved drop-in ──
    if systemctl is-active --quiet systemd-resolved 2>/dev/null; then
        mkdir -p /etc/systemd/resolved.conf.d
        cat > /etc/systemd/resolved.conf.d/dns.conf << EOF
[Resolve]
DNS=$DNS_PRIMARY $DNS_SECONDARY
FallbackDNS=$DNS_FALLBACK1 $DNS_FALLBACK2
EOF
        systemctl restart systemd-resolved 2>/dev/null || true
        log_success "systemd-resolved: configured"
    fi

    # ── Шаг 2: Netplan (если есть) ──
    local netplan_changed=0
    for yaml_file in /etc/netplan/*.yaml /etc/netplan/*.yml; do
        [ -f "$yaml_file" ] || continue
        grep -qE "($KNOWN_DNS_PATTERN)" "$yaml_file" || continue

        cp "$yaml_file" "${yaml_file}.dns-backup"

        local tmp_file="${yaml_file}.dns-tmp"
        cp "$yaml_file" "$tmp_file"

        local dns_index=0
        while IFS= read -r line; do
            if echo "$line" | grep -qE "^\s+- ($KNOWN_DNS_PATTERN)\s*$"; then
                dns_index=$((dns_index + 1))
                local indent
                indent=$(echo "$line" | sed 's/- .*/- /')
                if [ $dns_index -eq 1 ]; then
                    echo "${indent}${DNS_PRIMARY}"
                elif [ $dns_index -eq 2 ]; then
                    echo "${indent}${DNS_SECONDARY}"
                fi
            else
                echo "$line"
            fi
        done < "$tmp_file" > "$yaml_file"
        rm -f "$tmp_file"

        if [ $dns_index -eq 1 ]; then
            local last_indent
            last_indent=$(grep -E "^\s+- ${DNS_PRIMARY//./\\.}" "$yaml_file" | head -1 | sed 's/- .*/- /')
            sed -i "/- ${DNS_PRIMARY//./\\.}/a\\${last_indent}${DNS_SECONDARY}" "$yaml_file"
        fi

        netplan_changed=1
    done

    if [ "$netplan_changed" = "1" ]; then
        if netplan generate 2>/dev/null; then
            netplan apply 2>/dev/null || true
            log_success "Netplan: DNS updated"
            rm -f /etc/netplan/*.dns-backup 2>/dev/null || true
        else
            log_warn "Netplan: validation failed, rolling back"
            for backup in /etc/netplan/*.dns-backup; do
                [ -f "$backup" ] || continue
                mv "$backup" "${backup%.dns-backup}"
            done
        fi
    fi

    # ── Шаг 3: /etc/resolv.conf напрямую (если НЕ symlink на resolved) ──
    if [ -f /etc/resolv.conf ] && [ ! -L /etc/resolv.conf ]; then
        cp /etc/resolv.conf /etc/resolv.conf.dns-backup

        sed -i -E "s/^nameserver\s+($KNOWN_DNS_PATTERN)\s*$/nameserver __REPLACED__/" /etc/resolv.conf

        local count=0
        local tmp_resolv="/etc/resolv.conf.dns-tmp"
        while IFS= read -r line; do
            if [ "$line" = "nameserver __REPLACED__" ]; then
                count=$((count + 1))
                if [ $count -eq 1 ]; then
                    echo "nameserver $DNS_PRIMARY"
                elif [ $count -eq 2 ]; then
                    echo "nameserver $DNS_SECONDARY"
                fi
            else
                echo "$line"
            fi
        done < /etc/resolv.conf > "$tmp_resolv"
        mv "$tmp_resolv" /etc/resolv.conf

        if [ $count -eq 1 ]; then
            sed -i "/nameserver ${DNS_PRIMARY//./\\.}/a\\nameserver $DNS_SECONDARY" /etc/resolv.conf
        fi

        log_success "resolv.conf: DNS updated"
    elif [ -L /etc/resolv.conf ]; then
        log_info "resolv.conf: symlink (managed by resolved), skipping"
    fi

    # ── Шаг 4: dhclient.conf (чтобы DHCP не перезаписывал DNS) ──
    if [ -d /etc/dhcp ] && command -v dhclient &>/dev/null; then
        local dhclient_conf="/etc/dhcp/dhclient.conf"
        local dns_line="prepend domain-name-servers $DNS_PRIMARY, $DNS_SECONDARY;"
        if [ -f "$dhclient_conf" ]; then
            if ! grep -q "prepend domain-name-servers.*${DNS_PRIMARY}" "$dhclient_conf" 2>/dev/null; then
                sed -i '/^prepend domain-name-servers/d' "$dhclient_conf"
                echo "$dns_line" >> "$dhclient_conf"
                log_success "dhclient.conf: DNS prepend added"
            fi
        else
            echo "$dns_line" > "$dhclient_conf"
            log_success "dhclient.conf: created with DNS prepend"
        fi
    fi

    # ── Проверка ──
    local global_dns
    global_dns=$(resolvectl status 2>/dev/null | awk '/^Global/,/^Link/{if(/Current DNS Server:/) print $NF}' || true)
    if [ "$global_dns" = "$DNS_PRIMARY" ]; then
        log_success "DNS verified: $DNS_PRIMARY"
    elif [ -n "$global_dns" ]; then
        log_success "DNS configured (global: $global_dns, drop-in: $DNS_PRIMARY)"
    else
        local resolv_dns
        resolv_dns=$(awk '/^nameserver/{print $2; exit}' /etc/resolv.conf 2>/dev/null || true)
        if [ "$resolv_dns" = "$DNS_PRIMARY" ]; then
            log_success "DNS verified: $DNS_PRIMARY"
        elif [ "$resolv_dns" = "127.0.0.53" ]; then
            log_success "DNS configured via systemd-resolved ($DNS_PRIMARY)"
        elif [ -n "$resolv_dns" ]; then
            log_warn "DNS: $resolv_dns (drop-in active, will use $DNS_PRIMARY)"
        fi
    fi
}

# ==================== Restart & Rollback ====================

# up -d ждёт healthy у api (depends_on) и при медленном старте может выйти с
# ошибкой, оставив nginx в статусе Created — тогда поднимаем контейнеры напрямую
start_containers() {
    spin "Starting containers" docker compose up -d && return 0
    log_warn "compose up failed, starting containers directly..."
    docker compose start 2>/dev/null || docker start "$AGENT_CONTAINER" monitoring-nginx
}

wait_for_agent() {
    local attempt
    for ((attempt = 0; attempt < HEALTH_MAX_ATTEMPTS; attempt++)); do
        if curl -sf --max-time "$HEALTH_PROBE_TIMEOUT" --unix-socket "$AGENT_SOCKET" http://localhost/health > /dev/null 2>&1; then
            return 0
        fi
        sleep "$HEALTH_RETRY_DELAY"
    done
    return 1
}

# Возвращает прежний образ под тег, которого ждёт compose, и поднимает ноду на
# нём. Файлы на диске остаются новыми: command и healthcheck из
# docker-compose.yml задают запуск образу любой версии
rollback_to_previous_image() {
    local image_ref
    if [ -z "$PREVIOUS_IMAGE_ID" ] \
        || [ "$(docker inspect --format '{{.Image}}' "$AGENT_CONTAINER" 2>/dev/null)" = "$PREVIOUS_IMAGE_ID" ]; then
        log_warn "No previous image to roll back to"
        return 1
    fi
    image_ref=$(docker compose config --images 2>/dev/null | grep -m1 -F "${AGENT_IMAGE_REPO}:") || return 1
    docker tag "$PREVIOUS_IMAGE_ID" "$image_ref" || return 1

    docker compose down --timeout 30 || true
    CONTAINERS_STOPPED=1
    start_containers || return 1
    CONTAINERS_STOPPED=0
    wait_for_agent
}

# ==================== Main Update Logic ====================

# Get new version
NEW_VERSION="unknown"
if [ -f "$TMP_DIR/node/VERSION" ]; then
    NEW_VERSION=$(cat "$TMP_DIR/node/VERSION")
fi
stage files
log_info "Applying update: ${CURRENT_VERSION:-unknown} → $NEW_VERSION"

# HAProxy migration check
cd "$NODE_DIR"

if [ $IN_CONTAINER -eq 0 ]; then
    if check_haproxy_container; then
        log_warn "Detected old HAProxy container - migrating to native service"
        migrate_haproxy_container_to_native
    else
        ensure_native_haproxy
    fi

    install_ipset
    configure_dns
else
    log_info "Skipping HAProxy/ipset management (not on host)"
    # Still remove old HAProxy container if exists (Docker socket is available)
    if check_haproxy_container; then
        log_info "Removing old HAProxy container..."
        docker stop monitoring-haproxy >/dev/null 2>&1 || true
        docker rm -f monitoring-haproxy >/dev/null 2>&1 || true
    fi
fi

# Copy files (preserve .env and SSL certs). Контейнеры ещё работают: rsync меняет
# файлы на диске через rename (новый inode), bind-mounts запущенных контейнеров
# продолжают видеть старые — ноль даунтайма на этом шаге.
ensure_rsync || exit 1
log_info "Copying new files..."
rsync -av --delete \
    --exclude='.env' \
    --exclude='.env.backup' \
    --exclude='nginx/ssl' \
    --exclude='configs/' \
    "$TMP_DIR/node/" "$NODE_DIR/"

# Copy VERSION file
if [ -f "$TMP_DIR/node/VERSION" ]; then
    cp "$TMP_DIR/node/VERSION" "$NODE_DIR/VERSION"
fi

# Restore .env from backup
if [ -f "$NODE_DIR/.env.backup" ]; then
    mv "$NODE_DIR/.env.backup" "$NODE_DIR/.env"
    log_success "Configuration restored"
fi

# Тег версии из скачанного чекаута, если такой образ есть в реестре.
# Пустой ответ означает «оставить действующий тег» — тогда pull промахнётся мимо
# нужной версии и сработает локальная сборка ниже, которая соберёт ровно этот код.
resolve_pinned_tag() {
    local version="$1"
    [ -n "$version" ] && [ "$version" != "unknown" ] || return 0
    timeout 30 docker manifest inspect \
        "ghcr.io/joliz1337/monitoring-node-api:$version" >/dev/null 2>&1 || return 0
    printf '%s' "$version"
}

# Канал → тег образов GHCR: ветка dev тянет :dev, main — :latest.
# Обновление на тег/коммит — это путь отката, и канал он не меняет. Но и оставить
# действующий :latest нельзя: pull притащил бы ровно ту версию, от которой
# откатываются, потому что код живёт в образе, а не в чекауте на диске.
case "$TARGET_REF" in
    dev)  IMAGE_TAG="dev" ;;
    main) IMAGE_TAG="latest" ;;
    *)    IMAGE_TAG=$(resolve_pinned_tag "$NEW_VERSION") ;;
esac
# .env без перевода строки в конце: дописанная переменная склеилась бы с его
# последней строкой — та потеряла бы значение, а новая не появилась бы вовсе
if [ -f "$NODE_DIR/.env" ] && [ -n "$(tail -c 1 "$NODE_DIR/.env")" ]; then
    echo >> "$NODE_DIR/.env"
fi
if [ -n "$IMAGE_TAG" ] && [ -f "$NODE_DIR/.env" ]; then
    if grep -q '^MON_IMAGE_TAG=' "$NODE_DIR/.env"; then
        sed -i "s|^MON_IMAGE_TAG=.*|MON_IMAGE_TAG=$IMAGE_TAG|" "$NODE_DIR/.env"
    else
        echo "MON_IMAGE_TAG=$IMAGE_TAG" >> "$NODE_DIR/.env"
    fi
    log_info "Docker image tag: $IMAGE_TAG"
fi

# Права панели на ноде: строку заводим пустой, чтобы владелец сервера увидел её
# в .env и знал, что настройка есть. Существующее значение не трогаем никогда.
if [ -f "$NODE_DIR/.env" ] && ! grep -q '^NODE_CAPABILITIES=' "$NODE_DIR/.env"; then
    {
        echo ""
        echo "# Что из API доступно панели. Пусто — всё. Подробности в .env.example"
        echo "NODE_CAPABILITIES="
    } >> "$NODE_DIR/.env"
fi

# Make scripts executable
chmod +x "$NODE_DIR"/*.sh 2>/dev/null || true
chmod +x "$NODE_DIR"/scripts/*.sh 2>/dev/null || true

log_success "Files updated"

# Migrate optimization files from old /opt/monitoring-node/ to /opt/monitoring/
if [ -f "/opt/monitoring-node/scripts/network-tune.sh" ] && [ ! -f "/opt/monitoring/scripts/network-tune.sh" ]; then
    mkdir -p /opt/monitoring/scripts 2>/dev/null || true
    mv "/opt/monitoring-node/scripts/network-tune.sh" "/opt/monitoring/scripts/network-tune.sh" 2>/dev/null || true
    rmdir "/opt/monitoring-node/scripts" 2>/dev/null || true
    log_success "Migrated network-tune.sh to /opt/monitoring/scripts/"
fi
if [ -f "/opt/monitoring-node/configs/VERSION" ] && [ ! -f "/opt/monitoring/configs/VERSION" ]; then
    mkdir -p /opt/monitoring/configs 2>/dev/null || true
    mv "/opt/monitoring-node/configs/VERSION" "/opt/monitoring/configs/VERSION" 2>/dev/null || true
    rmdir "/opt/monitoring-node/configs" 2>/dev/null || true
    log_success "Migrated configs/VERSION to /opt/monitoring/configs/"
fi
# One-time: the node-local certbot cron is gone. It ran `systemctl stop haproxy`
# unconditionally every night at 03:00 — dropping every established tunnel on
# every port, even though certbot only renews certs expiring within 30 days.
# Renewal is operator-driven now (HAProxy page in the panel).
# This must run on the HOST: the container has no /etc/cron.d mount, so the
# Python API could never remove the cron file itself. Do not "optimise" this
# back into Python. Exact filenames only — the Debian certbot package ships
# /etc/cron.d/certbot and certbot.timer, which are none of our business.
# Guarded: inside the container /etc/cron.d is not mounted but
# /opt/monitoring-node is, so an unguarded run would delete the script and leave
# the host cron firing at a missing file every night.
if [ $IN_CONTAINER -eq 0 ]; then
    if [ -f /etc/cron.d/certbot-renew ] || [ -f /opt/monitoring-node/renew-certs.sh ]; then
        rm -f /etc/cron.d/certbot-renew /opt/monitoring-node/renew-certs.sh 2>/dev/null || true
        rm -f /var/log/certbot-renew.log 2>/dev/null || true
        log_success "Removed legacy certbot renewal cron (was stopping HAProxy nightly)"
    fi
fi
# Update network-tune.service if it references old path
if [ -f "/etc/systemd/system/network-tune.service" ]; then
    if grep -q "/opt/monitoring-node/scripts/" /etc/systemd/system/network-tune.service 2>/dev/null; then
        sed -i 's|/opt/monitoring-node/scripts/|/opt/monitoring/scripts/|g' /etc/systemd/system/network-tune.service 2>/dev/null || true
        systemctl daemon-reload >/dev/null 2>&1 || true
        log_success "Updated network-tune.service path"
    fi
fi

# Pull new Docker images ДО остановки контейнеров: пока образы качаются
# (на плохой сети — десятки минут), нода продолжает работать на старой версии.
# Если скачать/собрать не удалось — обновление отменяется без даунтайма.
cd "$NODE_DIR"
stage images
# Образ, на котором агент работает сейчас: на него нода вернётся, если новый не
# поднимется. Пока контейнер жив, уборка ниже занятый им образ не удаляет
PREVIOUS_IMAGE_ID=$(docker inspect --format '{{.Image}}' "$AGENT_CONTAINER" 2>/dev/null || true)
cleanup_update_leftovers
# Прежний образ получает собственный тег: после pull под рабочим тегом он
# остаётся без имени, и пока новый образ проверяется, его снёс бы любой
# посторонний docker image prune. Тег ставится после уборки: она его снимает,
# и в конце удачного обновления прежний образ уходит вместе с ним
if [ -n "$PREVIOUS_IMAGE_ID" ]; then
    docker tag "$PREVIOUS_IMAGE_ID" "$ROLLBACK_IMAGE" 2>/dev/null || PREVIOUS_IMAGE_ID=""
fi
log_info "Free space for Docker images: $(docker_free_mb) MB"

set +e
# Блок-режим (MON_ALLOW_LOCAL_BUILD=0, панель-триггер для заблокированной ноды):
# не молотим обречённые pull/сборку. Либо образ уже на диске — поднимаемся на нём,
# либо быстрый выход 20 «нужна доставка образа с панели».
if [ "${MON_ALLOW_LOCAL_BUILD:-1}" = "0" ]; then
    if compose_images_present; then
        log_success "Образ уже на диске — скачивание не требуется"
    else
        log_error "Image unavailable, local build disabled (MON_ALLOW_LOCAL_BUILD=0) — expecting delivery from panel"
        exit 20
    fi
elif ! spin_retry "$DOCKER_PULL_TIMEOUT" "$DOCKER_PULL_RETRIES" "$DOCKER_PULL_RETRY_DELAY" \
    "Pulling Docker images" docker compose pull; then
    if compose_images_present; then
        log_success "Registry unreachable — using images already present locally"
    else
        free_mb=$(docker_free_mb)
        if [ -n "$free_mb" ] && [ "$free_mb" -lt "$MIN_FREE_MB_FOR_BUILD" ]; then
            # Тот же выход, что при запрещённой сборке: образ довезёт панель по SSH
            log_error "Not enough free disk space to build the image locally: ${free_mb} MB free, ${MIN_FREE_MB_FOR_BUILD} MB needed — expecting delivery from panel"
            exit 20
        fi
        log_warn "Failed to pull from registry, building locally..."
        spin "Pulling base images" bash -c \
            'docker compose pull --ignore-buildable 2>/dev/null || true'
        spin_retry 900 2 10 "Building images from source" docker compose build || {
            log_error "Failed to get new images — update cancelled, node keeps running old version"
            exit 1
        }
    fi
fi
set -e

# Ensure /etc/haproxy directory exists (host filesystem only)
if [ $IN_CONTAINER -eq 0 ]; then
    ensure_haproxy_dir
fi

# Образы на диске — теперь короткий рестарт на новую версию
stage restart
log_info "Restarting containers on new version..."
RESTART_STARTED=1
docker compose down --timeout 30 || true
CONTAINERS_STOPPED=1

AGENT_HEALTHY=0
if start_containers; then
    log_info "Waiting for API..."
    if wait_for_agent; then
        AGENT_HEALTHY=1
    fi
fi
CONTAINERS_STOPPED=0

if [ "$AGENT_HEALTHY" != "1" ]; then
    log_warn "Agent did not become healthy on the new image, its last log lines:"
    docker logs --tail "$FAILED_AGENT_LOG_LINES" "$AGENT_CONTAINER" 2>&1 | sed 's/^/    /'
    log_warn "Rolling back to the previous image..."
    if rollback_to_previous_image; then
        ROLLBACK_VERDICT="Node rolled back to the previous image and is running on it"
    else
        ROLLBACK_VERDICT="Rollback failed — no working agent on the node. Previous image, if there was one, is kept as $ROLLBACK_IMAGE. Check: cd $NODE_DIR && docker compose ps && docker compose logs api"
    fi
    # Причина и итог — последними строками подряд: панель показывает хвост лога
    log_error "Update failed: agent did not become healthy on the new image"
    log_error "$ROLLBACK_VERDICT"
    exit 1
fi
log_success "API is healthy"

log_info "Cleaning up old Docker images..."
cleanup_update_leftovers
# Недокачанные архивы образа от панели: нода обновилась сама, докачивать их незачем
rm -f /var/tmp/mon-node-img-*.tar.gz 2>/dev/null || true
log_success "Docker cleanup done"

# Final version
FINAL_VERSION="unknown"
if [ -f "$NODE_DIR/VERSION" ]; then
    FINAL_VERSION=$(cat "$NODE_DIR/VERSION")
fi

log_success "=== Update Complete ==="
log_info "Version: ${CURRENT_VERSION:-unknown} → $FINAL_VERSION"
log_info "Preserved: .env, nginx/ssl, configs/, /etc/haproxy config, /etc/letsencrypt certs, traffic data"

# Show HAProxy status
if [ $IN_CONTAINER -eq 0 ]; then
    if systemctl is-active --quiet haproxy 2>/dev/null; then
        log_success "HAProxy (native service): Running"
    elif command -v haproxy &>/dev/null; then
        log_warn "HAProxy (native service): Installed but not running"
        log_info "Start with: systemctl start haproxy"
    else
        log_warn "HAProxy: Not installed"
        log_info "Install with: apt install haproxy"
    fi
else
    log_info "HAProxy status check skipped (not on host)"
fi
