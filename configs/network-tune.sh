#!/bin/bash
#
# Network Tuning Script - RPS/RFS/XPS/Conntrack
# Software-only path: hardware NIC has 1 queue, all RX work moved to softirq
# across all CPUs via RPS.
#
# Safety: skips link-down cards and bridge ports; cards of a bond (LACP) are tuned
# like any other. Does NOT touch ring buffers
# (ethtool -G causes link reset on igb/ixgbe — on OVH edge that can kill SSH).
#

# CPU mask via awk (works for any core count including 64+)
# ---------------------------------------------------------------------------
# Derived numbers come from the renderer (tune-sysctl.sh), which owns them and
# persists them into /etc/sysctl.d/99-vless-tuning.conf. This script only sets
# what a .conf file cannot express: per-queue RPS/XPS masks, IRQ affinity and
# the flow_limit CPU bitmap.
# ---------------------------------------------------------------------------
FACTS_ENV="/opt/monitoring/configs/tuning-facts.env"
# shellcheck source=/dev/null
[ -r "$FACTS_ENV" ] && . "$FACTS_ENV"

# The kernel silently rejects a non-power-of-two rps_flow_cnt. The old code did a
# plain division, so on a 40-queue NIC RFS was quietly disabled.
pow2_floor() {
    local n=${1:-0} p=1
    [ "$n" -lt 1 ] && { echo 1; return; }
    while [ $((p * 2)) -le "$n" ]; do p=$((p * 2)); done
    echo "$p"
}

# flow_limit needs a CPU bitmap, which cannot be set from a .conf file, so this
# one value legitimately stays here. Its companion net.core.flow_limit_table_len
# IS in the rendered sysctl file; without both, a single flood flow can occupy an
# entire per-CPU backlog queue.
configure_flow_limit() {
    local mask=${FLOW_LIMIT_CPU_BITMAP:-}
    [ -n "$mask" ] || return 0
    [ -e /proc/sys/net/core/flow_limit_cpu_bitmap ] || return 0
    echo "$mask" > /proc/sys/net/core/flow_limit_cpu_bitmap 2>/dev/null || true
}

# CPU masks are built as comma-separated 32-bit groups ("ffff,ffffffff"): past
# CPU 31 the kernel rejects a solid hex string with EOVERFLOW, and the write
# would fail silently behind `|| true`.
get_cpu_mask() {
    local cpu_count
    cpu_count=$(nproc)
    awk -v c="$cpu_count" 'BEGIN {
        hex=""
        for (i=0; i<c; i+=4) {
            val = 0
            if (i+0 < c) val += 1
            if (i+1 < c) val += 2
            if (i+2 < c) val += 4
            if (i+3 < c) val += 8
            if (i > 0 && i % 32 == 0) hex = "," hex
            hex = sprintf("%x", val) hex
        }
        print hex
    }'
}

cpu_index_mask() {
    local cpu_idx=$1
    awk -v idx="$cpu_idx" 'BEGIN {
        hex=""
        for (i=0; i<=idx; i+=4) {
            val = (idx < i+4) ? 2^(idx-i) : 0
            if (i > 0 && i % 32 == 0) hex = "," hex
            hex = sprintf("%x", val) hex
        }
        print hex
    }'
}

# The renderer computes nf_conntrack_max and the hashsize from one formula and
# persists the hashsize into /etc/modprobe.d/nf_conntrack.conf. This function
# used to recompute it, and the three tune scripts disagreed: network/multiqueue
# floored it at 524288 while hybrid floored it at conntrack_max/8, so the same
# profile got a different table depending only on which NIC mode was chosen.
# What remains is raising a live table that is still smaller than intended.
configure_conntrack() {
    local hashsize_file="/sys/module/nf_conntrack/parameters/hashsize"

    [ -f "$hashsize_file" ] || modprobe nf_conntrack 2>/dev/null || true
    sleep 0.5
    [ -f "$hashsize_file" ] || return 0

    local want=${CONNTRACK_HASHSIZE:-0}
    [ "$want" -gt 0 ] 2>/dev/null || return 0

    local current
    current=$(cat "$hashsize_file" 2>/dev/null || echo 0)
    if [ "${current:-0}" -lt "$want" ] 2>/dev/null; then
        echo "$want" > "$hashsize_file" 2>/dev/null || true
    fi
}

configure_rps_rfs() {
    local iface=$1
    local cpu_mask
    cpu_mask=$(get_cpu_mask)
    local cpu_count
    cpu_count=$(nproc)
    # Single owner: net.core.rps_sock_flow_entries lives in the rendered
    # sysctl file. This script used to recompute it as nproc*32768 and
    # overwrite the value at boot, so the file and the script disagreed.
    local flow_entries=${RPS_SOCK_FLOW_ENTRIES:-}
    if [ -z "$flow_entries" ]; then
        flow_entries=$(cat /proc/sys/net/core/rps_sock_flow_entries 2>/dev/null || echo 0)
    fi
    [ "${flow_entries:-0}" -gt 0 ] 2>/dev/null || return 0

    local queue_dir="/sys/class/net/$iface/queues"
    local rx_queues
    rx_queues=$(ls -d "$queue_dir"/rx-* 2>/dev/null | wc -l)
    [ "$rx_queues" -eq 0 ] && rx_queues=1
    local flow_cnt
    flow_cnt=$(pow2_floor $(( flow_entries / rx_queues )))

    for rx_dir in "$queue_dir"/rx-*; do
        [ -d "$rx_dir" ] || continue
        echo "$cpu_mask" > "$rx_dir/rps_cpus" 2>/dev/null || true
        echo "$flow_cnt" > "$rx_dir/rps_flow_cnt" 2>/dev/null || true
    done
}

# Одна очередь — один NAPI-поток, и он же становится потолком скорости. Отложенные
# hard-IRQ дают GRO время собрать несколько пакетов в один skb, поэтому через стек
# и через единственное кольцо проходит меньше буферов. На карте с несколькими
# очередями смысла нет: там нагрузка и так разложена, а задержка добавилась бы зря.
# Ядро < 5.10 этих файлов не имеет — тогда просто пропускаем.
GRO_FLUSH_TIMEOUT_NS=50000

configure_gro_batching() {
    local iface=$1
    local rx_queues
    rx_queues=$(find "/sys/class/net/$iface/queues" -maxdepth 1 -name 'rx-*' -type d 2>/dev/null | wc -l)
    [ "${rx_queues:-0}" -le 1 ] || return 0

    [ -w "/sys/class/net/$iface/napi_defer_hard_irqs" ] || return 0
    echo 1 > "/sys/class/net/$iface/napi_defer_hard_irqs" 2>/dev/null || return 0
    echo "$GRO_FLUSH_TIMEOUT_NS" > "/sys/class/net/$iface/gro_flush_timeout" 2>/dev/null || true
    echo "  $iface: GRO batching (single queue, gro_flush_timeout=${GRO_FLUSH_TIMEOUT_NS}ns)" >&2
}

configure_xps() {
    local iface=$1
    local cpu_count
    cpu_count=$(nproc)
    local queue_dir="/sys/class/net/$iface/queues"
    local queue_num=0

    for tx_dir in "$queue_dir"/tx-*; do
        [ -d "$tx_dir" ] && [ -f "$tx_dir/xps_cpus" ] || continue
        local cpu_idx=$(( queue_num % cpu_count ))
        cpu_index_mask "$cpu_idx" > "$tx_dir/xps_cpus" 2>/dev/null || true
        queue_num=$((queue_num + 1))
    done
}

# Vector names in /proc/interrupts are fixed when the driver opens the device.
# After a rename while UP (netplan set-name: eno1 -> eth0) they still read
# "eno1-TxRx-N", and a grep by the current name finds only the misc vector.
# A PCI NIC lists its vectors in msi_irqs regardless of the name; virtio has no
# such directory next to the interface and keeps the lookup by name.
nic_irqs() {
    local iface=$1 irqs=""
    local msi_dir="/sys/class/net/$iface/device/msi_irqs"
    [ -d "$msi_dir" ] && irqs=$(ls "$msi_dir" 2>/dev/null | sort -n)
    [ -z "$irqs" ] && irqs=$(grep "$iface" /proc/interrupts 2>/dev/null | awk -F: '{print $1}' | tr -d ' ')
    echo "$irqs"
}

# Runs on across the cards: started anew for each one, the cards of a bond would
# share the same first cores and leave the rest idle.
NEXT_IRQ_CPU=0

configure_irq_affinity() {
    local iface=$1
    pgrep -x irqbalance &>/dev/null && return 0

    local irqs
    irqs=$(nic_irqs "$iface")
    [ -z "$irqs" ] && return 0

    local cpu_count
    cpu_count=$(nproc)

    for irq in $irqs; do
        if [ -f "/proc/irq/$irq/smp_affinity" ]; then
            cpu_index_mask "$NEXT_IRQ_CPU" > "/proc/irq/$irq/smp_affinity" 2>/dev/null || true
            NEXT_IRQ_CPU=$(( (NEXT_IRQ_CPU + 1) % cpu_count ))
        fi
    done
}

# Physical cards only. At boot a bond port may still be waiting for its link, and
# nothing here needs one, so it is taken without it.
is_safe_interface() {
    local dev_path=$1
    [ -d "$dev_path/device" ] || return 1
    [ -d "$dev_path/master/bonding" ] && return 0
    [ -e "$dev_path/master" ] && return 1
    [ -d "$dev_path/bridge" ] && return 1
    [ "$(cat "$dev_path/operstate" 2>/dev/null)" = "up" ] || return 1
    [ "$(cat "$dev_path/carrier" 2>/dev/null)" = "1" ] || return 1
    return 0
}

main() {
    configure_conntrack
    configure_flow_limit

    for dev_path in /sys/class/net/*; do
        [ -d "$dev_path" ] || continue
        is_safe_interface "$dev_path" || continue

        local iface
        iface=$(basename "$dev_path")

        configure_rps_rfs "$iface"
        configure_xps "$iface"
        configure_irq_affinity "$iface"
        configure_gro_batching "$iface"
    done

    echo "=== Network Tuning Summary ==="
    echo "CPU cores: $(nproc)"
    echo "CPU mask: 0x$(get_cpu_mask)"
    echo "RPS flow entries: $(cat /proc/sys/net/core/rps_sock_flow_entries 2>/dev/null || echo 'N/A')"
    echo "Conntrack max: $(sysctl -n net.netfilter.nf_conntrack_max 2>/dev/null || echo 'N/A')"
    echo "Conntrack hashsize: $(cat /sys/module/nf_conntrack/parameters/hashsize 2>/dev/null || echo 'N/A')"
    echo "tcp_mem (pages): $(sysctl -n net.ipv4.tcp_mem 2>/dev/null || echo 'N/A')  [set by tune-sysctl.sh]"
    echo "min_free_kbytes: $(sysctl -n vm.min_free_kbytes 2>/dev/null || echo 'N/A')"
    echo "Configured interfaces:"
    for dev_path in /sys/class/net/*; do
        [ -d "$dev_path" ] || continue
        is_safe_interface "$dev_path" || continue
        echo "  - $(basename "$dev_path")"
    done
}

main "$@"
