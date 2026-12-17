#!/bin/bash
# Чинит автозапуск и ограничение памяти WARP, который поставил install.sh. Что уже в порядке — не трогает.
#
# Служба warp-auto падала при каждой загрузке, а на сервере с адресом /32 вместе с ней не поднимался и сам WARP.
# Без MemorySwapMax=0 демон при утечке памяти месяцами живёт в свопе и почти не принимает соединения.
#
# На парке: панель → «Массовые действия» → терминал, shell bash, таймаут от 60 секунд:
#   curl -fsSL https://raw.githubusercontent.com/Joliz1337/monitoring/<ветка>/scripts/fix-warp.sh -o /tmp/fix-warp.sh && bash /tmp/fix-warp.sh
# Сервер без WARP и WARP, поставленный не установщиком, остаются как есть. Там, где было что чинить, соединения
# через WARP прервутся на несколько секунд.
#
# Тексты файлов повторяют install_warp() из install.sh, их сверяет node/tests/test_fix_warp.py.

UNIT=/etc/systemd/system/warp-auto.service
NETWORK_FIX=/usr/local/bin/warp-fix-network.sh
MEMORY_LIMIT=/etc/systemd/system/warp-svc.service.d/memory-limit.conf
CONNECT_WAIT_SEC=15

command -v warp-cli >/dev/null || { echo "ПРОПУСК: WARP не установлен"; exit 0; }
[ -f "$UNIT" ] || { echo "ПРОПУСК: WARP поставлен не установщиком"; exit 0; }

# Пишет stdin в файл, если он отличается. Код 0 — файл записан
put() {
    local file=$1 mode=$2 tmp
    tmp=$(mktemp)
    cat > "$tmp"
    if cmp -s "$tmp" "$file"; then
        rm -f "$tmp"
        return 1
    fi
    install -D -m "$mode" "$tmp" "$file" || { echo "ОШИБКА: не удалось записать $file"; exit 1; }
    rm -f "$tmp"
}

# Не «Disconnected»: у него та же часть слова, но со строчной буквы
is_connected() { warp-cli --accept-tos status 2>/dev/null | grep -q 'Connected'; }

changed=""

put "$NETWORK_FIX" 755 << 'FIXSCRIPT' && changed=", автозапуск"
#!/bin/bash
iface=$(ip route show default 2>/dev/null | awk '{print $5}' | head -1)
[ -z "$iface" ] && exit 0
ip -4 addr show dev "$iface" | grep -q '172\.30\.255\.1/' && exit 0
prefix=$(ip -4 addr show dev "$iface" 2>/dev/null | awk '/inet / {split($2,a,"/"); print a[2]}' | head -1)
if [ "$prefix" = "32" ] || [ -z "$prefix" ]; then
    ip addr add 172.30.255.1/24 dev "$iface" 2>/dev/null || true
    systemctl restart warp-svc
    sleep 5
fi
FIXSCRIPT

put "$UNIT" 644 << 'SYSTEMD' && changed=", автозапуск"
[Unit]
Description=Cloudflare WARP auto-connect
After=network.target warp-svc.service
Requires=warp-svc.service

[Service]
Type=oneshot
ExecStartPre=/usr/local/bin/warp-fix-network.sh
ExecStart=/bin/bash -c 'for i in {1..30}; do warp-cli --accept-tos connect && exit 0; sleep 1; done; exit 1'
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
SYSTEMD

# Свой предел памяти оператора остаётся, к нему добавляется только запрет свопа
restart_daemon=""
if [ ! -f "$MEMORY_LIMIT" ]; then
    put "$MEMORY_LIMIT" 644 << 'OVERRIDE'
[Service]
MemoryMax=1G
MemorySwapMax=0
Restart=always
RestartSec=5
OVERRIDE
    restart_daemon=1
elif ! grep -q '^MemorySwapMax=0' "$MEMORY_LIMIT"; then
    printf '\n[Service]\nMemorySwapMax=0\n' >> "$MEMORY_LIMIT"
    restart_daemon=1
fi
[ -n "$restart_daemon" ] && changed+=", память"

[ -n "$changed" ] || systemctl is-active --quiet warp-auto || changed=", служба не была запущена"

if [ -z "$changed" ]; then
    is_connected && echo "В ПОРЯДКЕ: WARP подключён, ничего не менял" \
        || echo "В ПОРЯДКЕ: файлы верные, ничего не менял, но WARP сейчас не подключён"
    exit 0
fi

systemctl daemon-reload
systemctl reset-failed warp-svc warp-auto 2>/dev/null
systemctl enable warp-auto >/dev/null 2>&1
[ -n "$restart_daemon" ] && systemctl restart warp-svc
systemctl restart warp-auto

for ((left = CONNECT_WAIT_SEC; left > 0; left--)); do
    if systemctl is-active --quiet warp-auto && is_connected; then
        echo "ИСПРАВЛЕНО: ${changed#, }. WARP подключён"
        exit 0
    fi
    sleep 1
done

echo "ОШИБКА: исправил ${changed#, }, но WARP не подключился"
warp-cli --accept-tos status 2>&1 | head -3
journalctl -u warp-auto -n 5 --no-pager -o cat
exit 1
