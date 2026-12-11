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

# Образы без тега — прежние версии панели и образа ноды, который панель держит
# для доставки на ноды, — и кэш сборки. Без уборки каждое обновление оставляло
# их на диске навсегда
cleanup_docker_leftovers() {
    docker image prune -f >/dev/null 2>&1 || true
    docker builder prune -f --keep-storage=500MB >/dev/null 2>&1 || true
}

# Образы панели и образа ноды под тегом, отличным от действующего в .env: остались
# после смены канала или отката на версию. Тег у них есть, поэтому image prune их
# не видит. Только после запуска на новых образах: до него контейнеры остановлены,
# и образ прежнего тега — то, на чём сбой поднимет панель обратно. Образ, занятый
# контейнером, docker rmi не удаляет
remove_stale_panel_images() {
    local keep_tag stale
    keep_tag=$(sed -n 's/^MON_IMAGE_TAG=//p' "$PANEL_DIR/.env" 2>/dev/null | tail -1)
    docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null \
        | grep -E '^ghcr\.io/joliz1337/monitoring-(panel-backend|panel-frontend|node-api):' \
        | grep -vE ":${keep_tag:-latest}\$" \
        | while read -r stale; do docker rmi "$stale" >/dev/null 2>&1 || true; done
}

# Клон, из которого запущен этот скрипт. update.sh до своей уборки не доходит:
# он уходит сюда через exec
remove_update_clone() {
    case "$TMP_DIR" in
        /tmp/panel-update-*) rm -rf "$TMP_DIR" 2>/dev/null || true ;;
    esac
}

# Любой сбой после остановки контейнеров не должен оставить панель лежать:
# поднимаем то, что есть на диске (старую или уже скопированную версию)
cleanup() {
    local exit_code=$?
    if [ $exit_code -ne 0 ]; then
        echo ""
        echo -e "\033[0;31m[ERROR] Script interrupted or failed (exit code: $exit_code)\033[0m"
        if [ "$CONTAINERS_STOPPED" = "1" ]; then
            echo -e "\033[1;33m[RECOVERY] Restarting containers after failed update...\033[0m"
            if (cd "$PANEL_DIR" && docker compose up -d) 2>/dev/null; then
                echo -e "\033[0;32m[RECOVERY] Containers restarted\033[0m"
            else
                echo -e "\033[0;31m[RECOVERY] Failed to restart containers! Run: cd $PANEL_DIR && docker compose up -d\033[0m"
            fi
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

# ==================== Progress Spinner ====================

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

# ==================== PostgreSQL Tuning ====================

# Расчёт настроек PostgreSQL вынесен в общий scripts/pg-tune.sh, чтобы формулы
# не расходились с установщиком. Скрипт исполняется из свежего клона, рядом лежит
# и pg-tune.sh; отсутствие файла не должно ронять обновление.
PG_TUNE_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pg-tune.sh"
if [ -f "$PG_TUNE_LIB" ]; then
    . "$PG_TUNE_LIB"
else
    tune_postgres_env() { :; }
fi

# ==================== Configuration ====================

# Таймаут одной попытки pull. Панель всё это время работает на прежних образах
DOCKER_PULL_TIMEOUT="${DOCKER_PULL_TIMEOUT:-240}"
DOCKER_PULL_RETRIES=5
DOCKER_PULL_RETRY_DELAY=10

# Сколько ждать, пока панель доделает фоновые задачи перед остановкой. Должно быть
# больше, чем модули панели сами ждут свои задачи, иначе ответ не дождёмся.
PREPARE_SHUTDOWN_TIMEOUT=200

# Сколько ждать остановки контейнера: бэкенд при остановке дописывает в базу
# учёт трафика всех нод. Флаг --timeout перекрывает stop_grace_period из
# docker-compose.yml, а у compose-файла прежних версий его и нет
STOP_TIMEOUT=60

HEALTH_MAX_ATTEMPTS=30
HEALTH_RETRY_DELAY=2
HEALTH_PROBE_TIMEOUT=5

# Arguments
TMP_DIR="$1"
PANEL_DIR="$2"
CURRENT_VERSION="$3"
# Ветка/реф обновления: явный 4-й аргумент от update.sh; если запуск пришёл от
# старой версии без аргумента — вычитываем ветку из .git/HEAD скачанного клона
TARGET_REF="${4:-}"
if [ -z "$TARGET_REF" ] && [ -f "$TMP_DIR/.git/HEAD" ]; then
    TARGET_REF=$(sed -n 's|^ref: refs/heads/||p' "$TMP_DIR/.git/HEAD" | head -1)
fi

if [ -z "$TMP_DIR" ] || [ -z "$PANEL_DIR" ]; then
    log_error "Usage: apply-update.sh <tmp_dir> <panel_dir> [current_version] [target_ref]"
    exit 1
fi

# Get new version
NEW_VERSION="unknown"
if [ -f "$TMP_DIR/panel/VERSION" ]; then
    NEW_VERSION=$(cat "$TMP_DIR/panel/VERSION")
fi
log_info "Applying update: ${CURRENT_VERSION:-unknown} → $NEW_VERSION"

# rsync нужен для копирования файлов; на минимальных образах ОС его нет.
# Проверяем ДО остановки контейнеров — иначе панель ляжет из-за отсутствующей утилиты.
# Апдейтер из UI (контейнер docker:cli) ставит rsync сам через apk, здесь — путь с хоста.
ensure_rsync() {
    command -v rsync >/dev/null 2>&1 && return 0
    log_info "rsync not found, installing..."
    if command -v apt-get >/dev/null 2>&1; then
        spin_retry 300 3 5 "Installing rsync" \
            env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq -o DPkg::Lock::Timeout=120 rsync \
            || spin_retry 300 2 5 "Installing rsync (after apt update)" bash -c \
                'apt-get update -qq -o DPkg::Lock::Timeout=120 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq rsync'
    elif command -v apk >/dev/null 2>&1; then
        spin "Installing rsync" apk add --no-cache rsync
    fi
    command -v rsync >/dev/null 2>&1 && return 0
    log_error "rsync is required for the update — install it and run the update again"
    return 1
}
set +e
ensure_rsync || exit 1
set -e

# Тег версии из скачанного чекаута, если такой образ есть в реестре.
# Пустой ответ означает «оставить действующий тег» — тогда pull промахнётся мимо
# нужной версии и сработает локальная сборка ниже, которая соберёт ровно этот код.
resolve_pinned_tag() {
    local version="$1"
    [ -n "$version" ] && [ "$version" != "unknown" ] || return 0
    timeout 30 docker manifest inspect \
        "ghcr.io/joliz1337/monitoring-panel-backend:$version" >/dev/null 2>&1 || return 0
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

# Образы нового выпуска качаются и собираются из скачанного клона, пока панель
# работает на прежних: простой сводится к перезапуску контейнеров, а сорвавшаяся
# загрузка оставляет панель как была — её файлы ещё не тронуты. Переменные
# compose берутся из действующего .env; новый тег образов передаётся окружением,
# в .env он попадёт позже, вместе с остальными файлами
CLONE_COMPOSE=(docker compose -f "$TMP_DIR/panel/docker-compose.yml")
if [ -f "$PANEL_DIR/.env" ]; then
    CLONE_COMPOSE+=(--env-file "$PANEL_DIR/.env")
fi
if [ -n "$IMAGE_TAG" ]; then
    CLONE_COMPOSE=(env "MON_IMAGE_TAG=$IMAGE_TAG" "${CLONE_COMPOSE[@]}")
    log_info "Docker image tag: $IMAGE_TAG"
fi

cleanup_docker_leftovers

set +e
if ! spin_retry "$DOCKER_PULL_TIMEOUT" "$DOCKER_PULL_RETRIES" "$DOCKER_PULL_RETRY_DELAY" \
    "Pulling Docker images" "${CLONE_COMPOSE[@]}" pull; then
    log_warn "Failed to pull from registry, building locally..."
    spin "Pulling base images" "${CLONE_COMPOSE[@]}" pull --ignore-buildable
    spin_retry 600 2 10 "Building images from source" "${CLONE_COMPOSE[@]}" build || {
        log_error "Failed to get new images — update cancelled, panel keeps running the old version"
        exit 1
    }
fi
set -e

# Начатое в фоне панель доделывает, пока ещё целиком работает: при остановке
# контейнера её подпроцессы умирают по SIGKILL посреди шага. Код 404 — у старой
# версии панели такого входа нет, тогда просто останавливаем.
log_info "Finishing panel background tasks..."
prepare_status=$(docker exec panel-backend curl -s -o /dev/null -w '%{http_code}' \
    -m "$PREPARE_SHUTDOWN_TIMEOUT" -X POST http://127.0.0.1:8000/system/prepare-shutdown 2>/dev/null) || true
case "$prepare_status" in
    200) log_success "Background tasks finished" ;;
    404) ;;
    *)   log_warn "Panel did not confirm background tasks finished (${prepare_status:-no answer}), stopping anyway" ;;
esac

# Stop containers
log_info "Stopping containers..."
cd "$PANEL_DIR"
docker compose down --timeout "$STOP_TIMEOUT" || true
CONTAINERS_STOPPED=1

# Wait for ports to be released
log_info "Waiting for ports to be released..."
for i in {1..15}; do
    if ! ss -tlnp 2>/dev/null | grep -qE ':(80|443|8000) '; then
        break
    fi
    sleep 1
done
log_success "Containers stopped"

# Copy files (preserve .env, database and this installation's nginx settings)
log_info "Copying new files..."
rsync -av --delete \
    --exclude='.env' \
    --exclude='.env.backup' \
    --exclude='backend/.env' \
    --exclude='backend/.env.backup' \
    --exclude='backend/data' \
    --exclude='nginx/extra' \
    "$TMP_DIR/panel/" "$PANEL_DIR/"

# Restore .env files from backup if they exist
if [ -f "$PANEL_DIR/.env.backup" ]; then
    mv "$PANEL_DIR/.env.backup" "$PANEL_DIR/.env"
    log_success ".env restored"
fi

if [ -f "$PANEL_DIR/backend/.env.backup" ]; then
    mv "$PANEL_DIR/backend/.env.backup" "$PANEL_DIR/backend/.env"
    log_success "backend/.env restored"
fi

# .env без перевода строки в конце: дописанная ниже переменная склеилась бы с его
# последней строкой — та потеряла бы значение, а новая не появилась бы вовсе
if [ -f "$PANEL_DIR/.env" ] && [ -n "$(tail -c 1 "$PANEL_DIR/.env")" ]; then
    echo >> "$PANEL_DIR/.env"
fi
if [ -n "$IMAGE_TAG" ] && [ -f "$PANEL_DIR/.env" ]; then
    if grep -q '^MON_IMAGE_TAG=' "$PANEL_DIR/.env"; then
        sed -i "s|^MON_IMAGE_TAG=.*|MON_IMAGE_TAG=$IMAGE_TAG|" "$PANEL_DIR/.env"
    else
        echo "MON_IMAGE_TAG=$IMAGE_TAG" >> "$PANEL_DIR/.env"
    fi
fi

# Make scripts executable
chmod +x "$PANEL_DIR"/*.sh 2>/dev/null || true
chmod +x "$PANEL_DIR"/scripts/*.sh 2>/dev/null || true

# Add PostgreSQL settings if missing (older installations)
if [ -f "$PANEL_DIR/.env" ]; then
    if ! grep -q "^POSTGRES_PASSWORD=" "$PANEL_DIR/.env"; then
        log_info "Adding PostgreSQL configuration to .env..."
        POSTGRES_PASSWORD=$(openssl rand -hex 16 2>/dev/null || cat /dev/urandom | tr -dc 'a-zA-Z0-9' | head -c 32)
        cat >> "$PANEL_DIR/.env" << EOF

# PostgreSQL Database (auto-generated)
POSTGRES_USER=panel
POSTGRES_PASSWORD=${POSTGRES_PASSWORD}
POSTGRES_DB=panel
EOF
        log_success "PostgreSQL configuration added"
    fi
fi

# Add secret-encryption key if missing (older installations). БЭКАПИТЬ вместе с БД:
# потеря ключа = панель не расшифрует mTLS-ключи и потеряет доступ к нодам.
if [ -f "$PANEL_DIR/.env" ] && ! grep -q "^PANEL_ENC_KEY=" "$PANEL_DIR/.env"; then
    log_info "Adding PANEL_ENC_KEY to .env..."
    printf 'PANEL_ENC_KEY=%s\n' "$(openssl rand -base64 32 | tr -d '\n')" >> "$PANEL_DIR/.env"
    log_success "PANEL_ENC_KEY added"
fi

tune_postgres_env "$PANEL_DIR/.env"

log_success "Files updated"

# Migrate optimization files from old /opt/monitoring-node/ to /opt/monitoring/
if [ -f "/opt/monitoring-node/scripts/network-tune.sh" ] && [ ! -f "/opt/monitoring/scripts/network-tune.sh" ]; then
    mkdir -p /opt/monitoring/scripts 2>/dev/null || true
    mv "/opt/monitoring-node/scripts/network-tune.sh" "/opt/monitoring/scripts/network-tune.sh" 2>/dev/null || true
    rmdir "/opt/monitoring-node/scripts" 2>/dev/null || true
fi
if [ -f "/opt/monitoring-node/configs/VERSION" ] && [ ! -f "/opt/monitoring/configs/VERSION" ]; then
    mkdir -p /opt/monitoring/configs 2>/dev/null || true
    mv "/opt/monitoring-node/configs/VERSION" "/opt/monitoring/configs/VERSION" 2>/dev/null || true
    rmdir "/opt/monitoring-node/configs" 2>/dev/null || true
fi
if [ -f "/etc/systemd/system/network-tune.service" ]; then
    if grep -q "/opt/monitoring-node/scripts/" /etc/systemd/system/network-tune.service 2>/dev/null; then
        sed -i 's|/opt/monitoring-node/scripts/|/opt/monitoring/scripts/|g' /etc/systemd/system/network-tune.service 2>/dev/null || true
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
fi
# Clean up orphan node dir if it has no real installation
if [ -d "/opt/monitoring-node" ] && [ ! -f "/opt/monitoring-node/docker-compose.yml" ]; then
    rmdir "/opt/monitoring-node/scripts" 2>/dev/null || true
    rmdir "/opt/monitoring-node/configs" 2>/dev/null || true
    rmdir "/opt/monitoring-node" 2>/dev/null || true
fi

# У панелей, установленных до появления каталога, его ещё нет
mkdir -p "$PANEL_DIR/nginx/extra"

# Образы уже на диске — контейнеры поднимаются на них без обращения к реестру
cd "$PANEL_DIR"
spin "Starting containers" docker compose up -d || {
    log_error "Failed to start containers"
    exit 1
}
CONTAINERS_STOPPED=0

# Load domain and port from .env
if [ -f "$PANEL_DIR/.env" ]; then
    source "$PANEL_DIR/.env"
fi

# Порт берётся из .env: на панели с нестандартным PANEL_PORT проба порта 443
# всегда промахивалась бы, и каждое обновление считалось бы неудачным
wait_for_panel() {
    local attempt port="${PANEL_PORT:-443}"
    for ((attempt = 0; attempt < HEALTH_MAX_ATTEMPTS; attempt++)); do
        if curl -sfk --max-time "$HEALTH_PROBE_TIMEOUT" "https://localhost:${port}/health" > /dev/null 2>&1; then
            return 0
        fi
        if [ -n "$DOMAIN" ] && curl -sfk --max-time "$HEALTH_PROBE_TIMEOUT" "https://${DOMAIN}:${port}/health" > /dev/null 2>&1; then
            return 0
        fi
        sleep "$HEALTH_RETRY_DELAY"
    done
    return 1
}

log_info "Waiting for panel..."
if ! wait_for_panel; then
    # Уборка образов ниже не выполняется: прежние остаются на диске для разбора
    log_error "Update failed: containers are started, but the panel does not answer the health check"
    log_error "Check: cd $PANEL_DIR && docker compose ps && docker compose logs --tail 50 backend nginx"
    exit 1
fi
log_success "Panel is healthy"

# Контейнеры уже на новых образах — прежние остались без тега или под прежним тегом
cleanup_docker_leftovers
remove_stale_panel_images || true

# Final version
FINAL_VERSION="unknown"
if [ -f "$PANEL_DIR/VERSION" ]; then
    FINAL_VERSION=$(cat "$PANEL_DIR/VERSION")
fi

log_success "=== Update Complete ==="
log_info "Version: ${CURRENT_VERSION:-unknown} → $FINAL_VERSION"
log_info "Preserved: .env, database, server list, SSL config"
