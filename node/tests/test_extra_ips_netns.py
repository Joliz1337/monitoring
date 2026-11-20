"""Шлюзы доп. IP-адресов на настоящем ядре: host-скрипт в отдельном сетевом
пространстве (`unshare --user --net`), без root и без влияния на машину.

Запуск из node/:  python -m unittest tests.test_extra_ips_netns

Модуль не импортирует `app`, поэтому идёт и там, где зависимостей агента нет.
Нужен Linux с непривилегированными user namespace; иначе тест пропускается
(на Ubuntu 24.04 их может запрещать AppArmor).

Закреплено: правила и таблицы ставятся по routes.list и повторный прогон ничего
не пишет; самолечение возвращает снесённое; лишнее и пустой список убирают всё
своё, включая suppress-правила; адрес со своим шлюзом ходит в интернет через
него, свою подсеть — напрямую, а трафик без адреса — через основной шлюз;
транзакция ставит маршрут, откат и провал проверки его снимают, удаление адреса
забирает маршрут с собой; restore-runtime поднимает всё после «перезагрузки».
Бэкенд, который поставил или снял адрес раньше самого скрипта, транзакцию не роняет.
Снятый адрес хостера уходит с интерфейса, откат его возвращает, а цикл
самолечения и restore-runtime снимают снова, когда конфиг хостера его вернул;
возврат ставит адрес обратно и убирает его из suppressed.list. Строка
routes.list на пропавшей карте не роняет ни самолечение, ни транзакцию, ни откат
и переживает откат.
Второй тест гоняет живой трафик через два роутера-namespace: без своего шлюза
клиент за шлюзом доп. адреса ответов не получает, со шлюзом — получает, основной
адрес работает по-прежнему, после сноса маршрута самолечение возвращает ответы.
Третий — опущенная карта: транзакция поднимает её вместе с адресом и шлюзом,
откат опускает обратно, restore-runtime поднимает после «перезагрузки», снятие
последнего адреса опускает карту, а откат этого снятия возвращает и линк, и адрес.
Четвёртый — карта, которую облако после полного выключения вернуло под другим
именем: restore-runtime и цикл самолечения находят её по MAC, переписывают списки
и поднимают; при двух картах с этим MAC и при виртуальном интерфейсе с ним списки
не трогаются.
"""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app" / "services" / "host_extra_ips.sh"

SCENARIO = r"""
set -u
SCRIPT="$1"
export EXTRA_IPS_STATE_DIR="$(mktemp -d)"
STATE="$EXTRA_IPS_STATE_DIR"
fail() { echo "FAIL: $*"; exit 1; }

mount -t sysfs sysfs /sys || fail "cannot mount sysfs"
ip link add eth0 type dummy && ip link set eth0 up
ip addr add 10.0.0.2/24 dev eth0
ip route add default via 10.0.0.1 dev eth0
ip -6 addr add 2001:db8:1::2/64 dev eth0 nodad
ip -6 route add default via fe80::1 dev eth0

printf '%s\n' "eth0 2.2.2.5 2.2.2.1 1001" "eth0 2.2.2.6 2.2.2.1 1001" "eth0 3.3.3.7 3.3.3.1 1002" \
    "eth0 2001:db8:9::5 fe80::9 1003" > "$STATE/routes.list"
routes_changed() { bash "$SCRIPT" sync-runtime | head -1; }
out=$(routes_changed)
[ "$out" != "ROUTES_CHANGED=0" ] || fail "first sync changed nothing: $out"
out=$(routes_changed)
[ "$out" = "ROUTES_CHANGED=0" ] || fail "second sync is not a no-op: $out"
ip rule show | grep -q "^999:.*lookup main suppress_prefixlength 0" || fail "v4 suppress rule missing"
ip -6 rule show | grep -q "^1000:.*from 2001:db8:9::5 lookup 1003" || fail "v6 rule missing"

ip addr add 2.2.2.5/32 dev eth0
ip route get 8.8.8.8 from 2.2.2.5 | grep -q "via 2.2.2.1 dev eth0 table 1001" || fail "extra address ignores its gateway"
ip route get 10.0.0.9 from 2.2.2.5 | head -1 | grep -q " via " && fail "own subnet must stay on-link"
ip route get 8.8.8.8 | grep -q "via 10.0.0.1" || fail "unbound traffic must keep the main gateway"

ip route flush table 1002
ip rule del from 2.2.2.6 lookup 1001 priority 1000
out=$(routes_changed)
[ "$out" = "ROUTES_CHANGED=2" ] || fail "self-heal: $out"

sed -i '/3.3.3.7/d' "$STATE/routes.list"
bash "$SCRIPT" sync-runtime >/dev/null
ip rule show | grep -q "3.3.3.7" && fail "stale rule kept"
[ -z "$(ip route show table 1002)" ] || fail "unused table kept"

: > "$STATE/routes.list"
bash "$SCRIPT" sync-runtime >/dev/null
ip rule show | grep -qE "^(999|1000):" && fail "v4 rules left"
ip -6 rule show | grep -qE "^(999|1000):" && fail "v6 rules left"
ip route show table all | grep -qE "table 10[0-9][0-9]" && fail "tables left"

b64() { printf '%s' "$1" | base64 -w0; }
plan() {
    printf 'TX_ID=%s\nIFACE=eth0\nBACKEND=fallback\nDETAIL=x\nTIMEOUT=30\nADD=%s\nREMOVE=%s\nPROTECTED=10.0.0.2\nMANAGED_B64=%s\nROUTES_B64=%s\nSUPPRESSED_B64=%s\n' \
        "$1" "$2" "$3" "$(b64 "$4")" "$(b64 "$5")" "$(b64 "${6:-}")"
}
NL='
'
rm -f "$STATE/routes.list"
plan 20260925-120000-aaaa 4.4.4.4/32 "" "eth0 4.4.4.4/32$NL" "eth0 4.4.4.4 4.4.4.1 1001$NL" | bash "$SCRIPT" apply >/dev/null \
    || fail "apply"
grep -q "TX_STATUS=pending" "$STATE/transaction.env" || fail "not pending"
ip rule show | grep -q "from 4.4.4.4 lookup 1001" || fail "rule missing after apply"
bash "$SCRIPT" rollback 20260925-120000-aaaa >/dev/null || fail "rollback"
ip rule show | grep -qE "4.4.4.4|^999:" && fail "rules survived rollback"
[ -f "$STATE/routes.list" ] && fail "routes.list survived rollback"

plan 20260925-120100-bbbb 4.4.4.4/32 "" "eth0 4.4.4.4/32$NL" "eth0 4.4.4.4 4.4.4.1 1001$NL" | bash "$SCRIPT" apply >/dev/null \
    || fail "apply 2"
bash "$SCRIPT" confirm 20260925-120100-bbbb >/dev/null || fail "confirm"

ip rule del from 4.4.4.4 lookup 1001 priority 1000
ip route flush table 1001
ip addr del 4.4.4.4/32 dev eth0
bash "$SCRIPT" restore-runtime || fail "restore-runtime"
ip addr show dev eth0 | grep -q "4.4.4.4/32" || fail "address not restored"
ip route get 8.8.8.8 from 4.4.4.4 | grep -q "via 4.4.4.1" || fail "gateway route not restored"

plan 20260925-120200-cccc "" 4.4.4.4/32 "" "" | bash "$SCRIPT" apply >/dev/null || fail "apply remove"
ip rule show | grep -qE "4.4.4.4|^999:" && fail "rules kept after the address was removed"
ip route show table all | grep -q "table 1001" && fail "table kept after the address was removed"
bash "$SCRIPT" confirm 20260925-120200-cccc >/dev/null

ip link set eth0 down
plan 20260925-120300-dddd 5.5.5.5/32 "" "eth0 5.5.5.5/32$NL" "eth0 5.5.5.5 5.5.5.1 1001$NL" | bash "$SCRIPT" apply >/dev/null 2>&1
rc=$?
ip link set eth0 up
[ "$rc" = 4 ] || fail "apply on a down link: exit $rc, expected rolled back (4)"
ip rule show | grep -qE "5.5.5.5|^999:" && fail "rules left after a failed apply"

# The backend sets the same address a moment before the script's own `ip` call:
# the kernel refuses ("already assigned" / "cannot assign"), but the change is in place
RACY_BIN=$(mktemp -d)
cat > "$RACY_BIN/ip" <<'EOF'
#!/bin/bash
case "$1 $2" in "addr add"|"addr del") "$REAL_IP" "$@" >/dev/null 2>&1 ;; esac
exec "$REAL_IP" "$@"
EOF
chmod +x "$RACY_BIN/ip"
racy_apply() { REAL_IP=$(command -v ip) PATH="$RACY_BIN:$PATH" bash "$SCRIPT" apply >/dev/null; }
plan 20260925-120310-abcd 7.7.7.7/32 "" "eth0 7.7.7.7/32$NL" "" | racy_apply || fail "add lost the race with the backend"
bash "$SCRIPT" confirm 20260925-120310-abcd >/dev/null
plan 20260925-120320-abcd "" 7.7.7.7/32 "" "" | racy_apply || fail "remove lost the race with the backend"
bash "$SCRIPT" confirm 20260925-120320-abcd >/dev/null
ip addr show dev eth0 | grep -q "7.7.7.7/32" && fail "raced remove left the address"

on_eth0() { ip addr show dev eth0 | grep -q "$1"; }
ip addr add 6.6.6.6/32 dev eth0
plan 20260925-120400-eeee "" 6.6.6.6/32 "" "" "eth0 6.6.6.6/32$NL" | bash "$SCRIPT" apply >/dev/null || fail "suppress"
on_eth0 6.6.6.6/32 && fail "suppressed address is still on the interface"
grep -qx "eth0 6.6.6.6/32" "$STATE/suppressed.list" || fail "suppressed.list not written"
bash "$SCRIPT" rollback 20260925-120400-eeee >/dev/null || fail "rollback of suppress"
on_eth0 6.6.6.6/32 || fail "rollback did not bring the hoster address back"
[ -s "$STATE/suppressed.list" ] && fail "rollback kept the address in suppressed.list"

plan 20260925-120500-ffff "" 6.6.6.6/32 "" "" "eth0 6.6.6.6/32$NL" | bash "$SCRIPT" apply >/dev/null || fail "suppress 2"
bash "$SCRIPT" confirm 20260925-120500-ffff >/dev/null
ip addr add 6.6.6.6/32 dev eth0
[ "$(bash "$SCRIPT" sync-runtime | tail -1)" = "ADDRS_DROPPED=1" ] || fail "self-heal kept the hoster address"
on_eth0 6.6.6.6/32 && fail "self-heal did not drop the hoster address"
[ "$(bash "$SCRIPT" sync-runtime | tail -1)" = "ADDRS_DROPPED=0" ] || fail "idle self-heal is not a no-op"
ip addr add 6.6.6.6/32 dev eth0
bash "$SCRIPT" restore-runtime || fail "restore-runtime with a suppressed address"
on_eth0 6.6.6.6/32 && fail "restore-runtime kept the suppressed address"

plan 20260925-120600-0000 6.6.6.6/32 "" "" "" "" | bash "$SCRIPT" apply >/dev/null || fail "restore"
bash "$SCRIPT" confirm 20260925-120600-0000 >/dev/null
on_eth0 6.6.6.6/32 || fail "restored address is missing"
[ -s "$STATE/suppressed.list" ] && fail "restored address is still suppressed"
bash "$SCRIPT" sync-runtime >/dev/null
on_eth0 6.6.6.6/32 || fail "self-heal dropped a restored address"

# A NIC that is gone (the cloud detached it, a reboot renamed it) keeps its line
# in routes.list: the route through it cannot exist, and nothing may wait for it
printf '%s\n' "gone0 9.9.9.9 9.9.9.1 1005" > "$STATE/routes.list"
bash "$SCRIPT" sync-runtime >/dev/null || fail "self-heal fails on a missing NIC"
plan 20260925-120700-1111 4.4.4.4/32 "" "eth0 4.4.4.4/32$NL" "gone0 9.9.9.9 9.9.9.1 1005${NL}eth0 4.4.4.4 4.4.4.1 1001$NL" \
    | bash "$SCRIPT" apply >/dev/null || fail "apply blocked by a missing NIC"
ip route get 8.8.8.8 from 4.4.4.4 | grep -q "via 4.4.4.1" || fail "gateway route next to a missing NIC"
bash "$SCRIPT" rollback 20260925-120700-1111 >/dev/null || fail "rollback blocked by a missing NIC"
ip rule show | grep -q "4.4.4.4" && fail "rule survived the rollback next to a missing NIC"
grep -qx "gone0 9.9.9.9 9.9.9.1 1005" "$STATE/routes.list" || fail "rollback lost the line of the missing NIC"
echo "ALL OK"
"""

# Живой трафик: нода на общем сегменте с двумя роутерами. A — основной шлюз
# 10.0.0.1, про клиента 9.9.9.9 не знает; B — шлюз доп. адреса 5.5.5.1 (вне
# подсети ноды), клиент за ним. Ответ с 5.5.5.5 доходит, только если уходит через B.
E2E_SCENARIO = r"""
set -u
SCRIPT="$1"
export EXTRA_IPS_STATE_DIR="$(mktemp -d)"
fail() { echo "FAIL: $*"; kill "$PA" "$PB" 2>/dev/null; exit 1; }

mount -t sysfs sysfs /sys || fail "cannot mount sysfs"
ip link set lo up
ip link add br0 type bridge && ip link set br0 up
unshare --net sleep 600 & PA=$!
unshare --net sleep 600 & PB=$!
sleep 0.3
ip link add vA type veth peer name vA0
ip link set vA0 netns "$PA"
ip link set vA master br0 up
nsenter -t "$PA" -n sh -c 'ip link set lo up; ip link set vA0 up; ip addr add 10.0.0.1/24 dev vA0'
ip link add vB type veth peer name vB0
ip link set vB0 netns "$PB"
ip link set vB master br0 up
nsenter -t "$PB" -n sh -c 'ip link set lo up; ip link set vB0 up; ip addr add 5.5.5.1/32 dev vB0; ip addr add 9.9.9.9/32 dev lo; ip route add 5.5.5.5/32 dev vB0'
ip addr add 10.0.0.2/24 dev br0
ip route add default via 10.0.0.1 dev br0
sleep 1

client_ping() { nsenter -t "$PB" -n ping -c 2 -W 1 -I 9.9.9.9 "$1" >/dev/null 2>&1; }
b64() { printf '%s' "$1" | base64 -w0; }
NL='
'
plan() {
    printf 'TX_ID=%s\nIFACE=br0\nBACKEND=fallback\nDETAIL=x\nTIMEOUT=30\nADD=%s\nREMOVE=%s\nPROTECTED=10.0.0.2\nMANAGED_B64=%s\nROUTES_B64=%s\n' \
        "$1" "$2" "$3" "$(b64 "$4")" "$(b64 "$5")"
}

plan 20260925-130000-aaaa 5.5.5.5/32 "" "br0 5.5.5.5/32$NL" "" | bash "$SCRIPT" apply >/dev/null || fail "apply without gateway"
bash "$SCRIPT" confirm 20260925-130000-aaaa >/dev/null
client_ping 5.5.5.5 && fail "without its own gateway the reply must not reach the client"

plan 20260925-130100-bbbb "" 5.5.5.5/32 "" "" | bash "$SCRIPT" apply >/dev/null || fail "remove"
bash "$SCRIPT" confirm 20260925-130100-bbbb >/dev/null
plan 20260925-130200-cccc 5.5.5.5/32 "" "br0 5.5.5.5/32$NL" "br0 5.5.5.5 5.5.5.1 1001$NL" | bash "$SCRIPT" apply >/dev/null \
    || fail "apply with gateway"
bash "$SCRIPT" confirm 20260925-130200-cccc >/dev/null
client_ping 5.5.5.5 || fail "with its own gateway the client must get replies"

nsenter -t "$PA" -n ping -c 2 -W 1 10.0.0.2 >/dev/null 2>&1 || fail "primary address broken"
client_ping 10.0.0.2 && fail "primary address replies must keep going via the main gateway"

ip route flush table 1001
client_ping 5.5.5.5 && fail "damage was not simulated"
[ "$(bash "$SCRIPT" sync-runtime | head -1)" = "ROUTES_CHANGED=1" ] || fail "self-heal"
client_ping 5.5.5.5 || fail "replies are not back after self-heal"

kill "$PA" "$PB" 2>/dev/null
echo "E2E OK"
"""


# Карта, которую облако подключило позже: опущена, конфига у неё нет
LINK_SCENARIO = r"""
set -u
SCRIPT="$1"
export EXTRA_IPS_STATE_DIR="$(mktemp -d)"
STATE="$EXTRA_IPS_STATE_DIR"
fail() { echo "FAIL: $*"; exit 1; }

mount -t sysfs sysfs /sys || fail "cannot mount sysfs"
ip link add eth0 type dummy && ip link set eth0 up
ip addr add 10.0.0.2/24 dev eth0
ip route add default via 10.0.0.1 dev eth0
ip link add eth1 type dummy

b64() { printf '%s' "$1" | base64 -w0; }
NL='
'
# plan <tx> <add> <remove> <managed> <routes> <links> <link>
plan() {
    printf 'TX_ID=%s\nIFACE=eth1\nBACKEND=fallback\nDETAIL=x\nTIMEOUT=30\nADD=%s\nREMOVE=%s\nPROTECTED=10.0.0.2\nMANAGED_B64=%s\nROUTES_B64=%s\nSUPPRESSED_B64=\nLINKS_B64=%s\nLINK=%s\n' \
        "$1" "$2" "$3" "$(b64 "$4")" "$(b64 "$5")" "$(b64 "$6")" "$7"
}
up_plan() { plan "$1" 8.8.4.4/32 "" "eth1 8.8.4.4/32$NL" "eth1 8.8.4.4 8.8.4.1 1001$NL" "eth1$NL" up; }
down_plan() { plan "$1" "" 8.8.4.4/32 "" "" "" down; }
link_up() { ip -o link show dev eth1 | grep -qE '<([^>]*,)?UP(,[^>]*)?>'; }
has_addr() { ip addr show dev eth1 | grep -q "8.8.4.4/32"; }
routed() { ip route get 8.8.8.8 from 8.8.4.4 2>/dev/null | grep -q "via 8.8.4.1 dev eth1"; }

link_up && fail "eth1 must start down"
up_plan 20260925-140000-aaaa | bash "$SCRIPT" apply >/dev/null || fail "apply with link up"
link_up || fail "the link was not brought up"
has_addr || fail "address missing"
routed || fail "gateway route missing"
grep -qx eth1 "$STATE/links.list" || fail "links.list not written"
bash "$SCRIPT" rollback 20260925-140000-aaaa >/dev/null || fail "rollback"
link_up && fail "rollback left the link up"
has_addr && fail "rollback left the address"
[ -s "$STATE/links.list" ] && fail "rollback kept links.list"

up_plan 20260925-140100-bbbb | bash "$SCRIPT" apply >/dev/null || fail "apply 2"
bash "$SCRIPT" confirm 20260925-140100-bbbb >/dev/null || fail "confirm"

ip link set eth1 down
ip addr flush dev eth1
bash "$SCRIPT" restore-runtime || fail "restore-runtime"
link_up || fail "restore-runtime did not bring the link up"
has_addr || fail "restore-runtime did not re-add the address"
routed || fail "restore-runtime did not restore the gateway route"

down_plan 20260925-140200-cccc | bash "$SCRIPT" apply >/dev/null || fail "apply with link down"
link_up && fail "the last address is gone but the link is up"
[ -s "$STATE/links.list" ] && fail "links.list kept the card"
bash "$SCRIPT" rollback 20260925-140200-cccc >/dev/null || fail "rollback of link down"
link_up || fail "rollback did not bring the link back up"
has_addr || fail "rollback did not return the address"
routed || fail "rollback did not return the gateway route"
grep -qx eth1 "$STATE/links.list" || fail "rollback did not return links.list"
echo "LINK OK"
"""

# Облако подключило карту к работающей ВМ (слот горячего подключения, enp6s0), а
# после полного выключения собрало ВМ заново — та же карта вернулась как enp2s0.
# У dummy-карт нет device/, «настоящие» подсовываются через EXTRA_IPS_SYS_NET.
RENAME_SCENARIO = r"""
set -u
SCRIPT="$1"
export EXTRA_IPS_STATE_DIR="$(mktemp -d)"
export EXTRA_IPS_SYS_NET="$(mktemp -d)"
STATE="$EXTRA_IPS_STATE_DIR"
fail() { echo "FAIL: $*"; exit 1; }
mark_physical() { mkdir -p "$EXTRA_IPS_SYS_NET/$1/device"; }

mount -t sysfs sysfs /sys || fail "cannot mount sysfs"
ip link add eth0 type dummy && ip link set eth0 up
ip addr add 10.0.0.2/24 dev eth0
ip route add default via 10.0.0.1 dev eth0
ip link add enp6s0 type dummy
mark_physical eth0
mark_physical enp6s0
MAC=$(cat /sys/class/net/enp6s0/address)

b64() { printf '%s' "$1" | base64 -w0; }
NL='
'
printf 'TX_ID=20260925-150000-aaaa\nIFACE=enp6s0\nBACKEND=fallback\nDETAIL=x\nTIMEOUT=30\nADD=8.8.4.4/32\nREMOVE=\nPROTECTED=10.0.0.2\nMANAGED_B64=%s\nROUTES_B64=%s\nSUPPRESSED_B64=\nLINKS_B64=%s\nLINK=up\n' \
    "$(b64 "enp6s0 8.8.4.4/32$NL")" "$(b64 "enp6s0 8.8.4.4 8.8.4.1 1001$NL")" "$(b64 "enp6s0$NL")" \
    | bash "$SCRIPT" apply >/dev/null || fail "apply"
bash "$SCRIPT" confirm 20260925-150000-aaaa >/dev/null || fail "confirm"
grep -qx "enp6s0 $MAC" "$STATE/nics.list" || fail "the MAC of the card is not remembered"

link_up() { ip -o link show dev "$1" 2>/dev/null | grep -qE '<([^>]*,)?UP(,[^>]*)?>'; }
has_addr() { ip addr show dev "$1" 2>/dev/null | grep -q "8.8.4.4/32"; }
routed() { ip route get 8.8.8.8 from 8.8.4.4 2>/dev/null | grep -q "via 8.8.4.1 dev $1"; }
lists_name() {
    grep -qx "$1" "$STATE/links.list" && grep -qx "$1 8.8.4.4/32" "$STATE/managed.list" \
        && grep -qx "$1 8.8.4.4 8.8.4.1 1001" "$STATE/routes.list" && grep -qx "$1 $MAC" "$STATE/nics.list"
}
# cold_start <old> <new>: the card comes back bare, the kernel remembers nothing
cold_start() {
    ip link set "$1" down
    ip addr flush dev "$1"
    ip link set "$1" name "$2"
    mv "$EXTRA_IPS_SYS_NET/$1" "$EXTRA_IPS_SYS_NET/$2"
    while ip rule del priority 1000 2>/dev/null; do :; done
    while ip rule del priority 999 2>/dev/null; do :; done
    ip route flush table 1001 2>/dev/null
}
works_as() {
    link_up "$1" || fail "$1 was not brought up"
    has_addr "$1" || fail "$1 did not get the address back"
    routed "$1" || fail "the gateway route does not go through $1"
    lists_name "$1" || fail "the lists do not name $1"
}

cold_start enp6s0 enp2s0
bash "$SCRIPT" restore-runtime || fail "restore-runtime after the first power cycle"
works_as enp2s0
grep -q enp6s0 "$STATE"/*.list && fail "the old name is still in the lists"

cold_start enp2s0 enp7s0
out=$(bash "$SCRIPT" sync-runtime) || fail "self-heal after a rename"
printf '%s\n' "$out" | grep -qx "NICS_RENAMED=1" || fail "self-heal did not report the rename: $out"
works_as enp7s0
bash "$SCRIPT" sync-runtime | grep -qx "NICS_RENAMED=0" || fail "idle self-heal renames again"

# Two real cards with this MAC: nothing tells which one is ours
cold_start enp7s0 enp3s0
ip link add twin0 address "$MAC" type dummy
mark_physical twin0
bash "$SCRIPT" restore-runtime || fail "restore-runtime with an ambiguous MAC"
lists_name enp7s0 || fail "the lists followed an ambiguous MAC"
link_up enp3s0 && fail "a card with an ambiguous MAC was brought up"

# The card is detached, and a virtual interface carries its MAC (a VLAN or a bond
# takes the MAC of the card under it): that is not the card
ip link del twin0
ip link del enp3s0
rm -r "$EXTRA_IPS_SYS_NET/twin0" "$EXTRA_IPS_SYS_NET/enp3s0"
ip link add virt0 address "$MAC" type dummy
bash "$SCRIPT" restore-runtime || fail "restore-runtime with only a virtual interface left"
lists_name enp7s0 || fail "the lists followed a virtual interface"
link_up virt0 && fail "a virtual interface was brought up as the card"

# The card is attached again and is the only one with its MAC
ip link del virt0
ip link add enp9s0 address "$MAC" type dummy
mark_physical enp9s0
bash "$SCRIPT" restore-runtime || fail "restore-runtime after the card is back"
works_as enp9s0
echo "RENAME OK"
"""


def netns_available() -> bool:
    if sys.platform == "win32" or not shutil.which("unshare"):
        return False
    probe = subprocess.run(["unshare", "--user", "--map-root-user", "--net", "--mount", "true"], capture_output=True)
    return probe.returncode == 0


def run_in_netns(scenario: str) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "extra-ips.sh"
        # Байтами: на хосте с autocrlf текстовое чтение принесло бы CRLF
        script.write_bytes(SCRIPT_PATH.read_bytes().replace(b"\r\n", b"\n"))
        run = subprocess.run(
            ["unshare", "--user", "--map-root-user", "--net", "--mount", "bash", "-s", str(script)],
            input=scenario.encode("utf-8"), capture_output=True, timeout=180,
        )
    return run.returncode, run.stdout.decode("utf-8", "replace") + run.stderr.decode("utf-8", "replace")


class GatewayRoutesNetnsTest(unittest.TestCase):
    @unittest.skipUnless(netns_available(), "needs Linux with unprivileged user and network namespaces")
    def test_gateway_routes_on_a_real_kernel(self):
        code, output = run_in_netns(SCENARIO)
        self.assertEqual(code, 0, output)
        self.assertIn("ALL OK", output)

    @unittest.skipUnless(netns_available(), "needs Linux with unprivileged user and network namespaces")
    def test_down_card_follows_its_addresses(self):
        code, output = run_in_netns(LINK_SCENARIO)
        self.assertEqual(code, 0, output)
        self.assertIn("LINK OK", output)

    @unittest.skipUnless(netns_available(), "needs Linux with unprivileged user and network namespaces")
    def test_card_renamed_by_a_power_cycle_is_found_by_mac(self):
        code, output = run_in_netns(RENAME_SCENARIO)
        self.assertEqual(code, 0, output)
        self.assertIn("RENAME OK", output)

    @unittest.skipUnless(netns_available() and shutil.which("nsenter") and shutil.which("ping"),
                         "needs user/network namespaces, nsenter and ping")
    def test_replies_reach_the_client_only_through_the_own_gateway(self):
        code, output = run_in_netns(E2E_SCENARIO)
        self.assertEqual(code, 0, output)
        self.assertIn("E2E OK", output)


if __name__ == "__main__":
    unittest.main()
