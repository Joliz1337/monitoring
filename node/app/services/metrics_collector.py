"""System metrics collector using psutil.

Мгновенный срез хоста плюс кумулятивные счётчики (их дельты и историю ведёт
панель). Скорости — CPU за последнюю секунду, байт/с по интерфейсам и дискам —
копируются из посекундного `RateSampler`, а не считаются в момент запроса.
"""

import asyncio
import ipaddress
import json
import logging
import os
import socket
import platform
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

import psutil

from app.config import get_settings
from app.services.adaptive_cache import AdaptiveTtlCache
from app.services.ephemeral_ports import (
    STATE_LISTEN,
    EphemeralPortsAggregator,
    read_kernel_settings,
)
from app.services.loss_probe import LossProbe, get_loss_probe, readable_sources
from app.services.nat_addresses import NatAddressProbe, get_nat_address_probe
from app.services.numa import read_numa_nodes
from app.services.traffic_counter_sampler import get_traffic_counter_sampler
from app.services.rate_sampler import (
    RateSample,
    RateSampler,
    get_rate_sampler,
    read_net_dev,
    summarize_window,
)

logger = logging.getLogger(__name__)

NO_RATE = (0.0, 0.0)

# Секции ответа /api/metrics считаются в своём пуле, по потоку на секцию. В общем
# пуле asyncio.to_thread (5 потоков на 1 vCPU) они стояли в очереди за долгими
# операциями хоста, nginx ноды отвечал 504, и панель видела живую ноду выключенной
METRICS_SECTION_THREADS = 8

TCP_COUNTERS = (
    'total', 'established', 'listen', 'time_wait', 'close_wait', 'syn_sent', 'syn_recv', 'fin_wait', 'other',
)
# Столбец st из /proc/net/tcp → счётчик; close, last_ack и closing идут в other
TCP_STATE_COUNTERS = {
    '01': 'established',
    '02': 'syn_sent',
    '03': 'syn_recv',
    '04': 'fin_wait',
    '05': 'fin_wait',
    '06': 'time_wait',
    '08': 'close_wait',
    '0A': 'listen',
}


def _is_accountable_ipv4(address: str) -> bool:
    try:
        parsed = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return not (parsed.is_loopback or parsed.is_link_local or parsed.is_unspecified)


def interface_addresses() -> dict[str, list]:
    """Адреса по интерфейсам. Адрес с меткой (`eth0:1` — так доп. IP заводят ifupdown и часть
    хостеров) система отдаёт под именем метки, а карты с таким именем нет: он относится к eth0.
    Двоеточия в имени самой карты ядро не допускает."""
    by_interface: dict[str, list] = {}
    for name, entries in psutil.net_if_addrs().items():
        by_interface.setdefault(name.partition(":")[0], []).extend(entries)
    return by_interface


class MetricsCollector:
    """Collects current system metrics from host."""

    def __init__(
        self,
        rate_sampler: Optional[RateSampler] = None,
        loss_probe: Optional[LossProbe] = None,
        nat_addresses: Optional[NatAddressProbe] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = get_settings()
        self._rate_sampler = rate_sampler or get_rate_sampler()
        self._loss_probe = loss_probe or get_loss_probe()
        self._nat_addresses = nat_addresses or get_nat_address_probe()
        # Process cache to avoid blocking
        self._processes_cache: list = []
        self._processes_cache_time: float = 0
        self._processes_cache_ttl: float = 5.0  # 5 seconds
        # Медленно меняющаяся часть блока system: os-release, open_files, таймзона
        self._system_cache: dict = {}
        self._system_cache_time: float = 0
        self._system_cache_ttl: float = 5.0  # 5 seconds
        # Таблица сокетов кэшируется отдельно от неё: на ноде с сотнями тысяч
        # сокетов разбор стоит доли секунды, и его срок жизни растёт с его ценой
        self._socket_table = AdaptiveTtlCache(self._read_host_connections, clock=clock)
        self._section_pool = ThreadPoolExecutor(
            max_workers=METRICS_SECTION_THREADS, thread_name_prefix="metrics",
        )
        # boot_id не меняется в пределах жизни хоста — читаем лениво один раз
        self._boot_id: Optional[str] = None
        # Раскладка памяти по сокетам меняется только сменой железа — с ребутом
        self._numa_nodes: Optional[list[dict]] = None
        # Роутер системы уже читает /app/VERSION, а NODE_VERSION из app.main
        # импортировать нельзя — main сам импортирует этот модуль
        from app.routers.system import get_current_version
        self._agent_version: str = get_current_version()
        # Права в пределах процесса не меняются — собирать карту заново на
        # каждый опрос (а он раз в 10 секунд) незачем
        from app.capabilities import get_policy
        policy = get_policy()
        self._capabilities: Optional[dict] = policy.published()
        self._loss_probe_sources = readable_sources(policy)

    def request_client_probe(self, reserve: bool = False) -> None:
        """Просьба панели проверять адреса назначения как клиент — только из разделов,
        которые ей разрешено читать; `reserve` — заодно искать молчащим серверам запасные адреса."""
        self._loss_probe.request_client_probe(self._loss_probe_sources, reserve=reserve)

    def _read_host_file(self, path: str) -> str:
        """Read file from host filesystem"""
        host_path = Path(self.settings.host_proc).parent / path.lstrip('/')
        if host_path.exists():
            return host_path.read_text(encoding='utf-8', errors='replace')
        fallback = Path(path)
        if fallback.exists():
            return fallback.read_text(encoding='utf-8', errors='replace')
        return ""

    @staticmethod
    def live_rates(rates: Optional[RateSample]) -> Optional[dict]:
        """Маркер для панели: скорости в ответе — реальные, за это окно.
        Без свежего замера маркера нет, и панель считает дельты сама."""
        if rates is None:
            return None
        return {"window_sec": round(rates.window_sec, 3), "sampled_at": rates.sampled_at}

    def window_stats(self, window_sec: Optional[int]) -> Optional[dict]:
        """Средние и пики за последние `window_sec` секунд — отдельный блок
        ответа, мгновенные поля он не подменяет.

        Читает буфер семплера, поэтому зовётся только из потока event loop —
        там же `advance()` его пополняет. Без параметра или при протухшем
        семплере блока нет.
        """
        if not window_sec:
            return None
        samples = self._rate_sampler.window(window_sec)
        if samples is None:
            return None
        seen_ifaces = {name for sample in samples for name in sample.net}
        summary = summarize_window(samples, self.physical_interfaces(seen_ifaces))
        return {
            "window_sec": round(summary.window_sec, 3),
            "samples": summary.samples,
            "cpu_avg": round(summary.cpu_avg, 1),
            "cpu_max": round(summary.cpu_max, 1),
            "per_cpu_avg": [round(percent, 1) for percent in summary.per_cpu_avg],
            "steal_avg": round(summary.steal_avg, 1),
            "net_rx_avg": round(summary.net_rx_avg, 1),
            "net_tx_avg": round(summary.net_tx_avg, 1),
            "net_rx_max": round(summary.net_rx_max, 1),
            "net_tx_max": round(summary.net_tx_max, 1),
            "disk_read_avg": round(summary.disk_read_avg, 1),
            "disk_write_avg": round(summary.disk_write_avg, 1),
        }

    def get_cpu_info(self, rates: Optional[RateSample]) -> dict:
        """Get CPU information and usage"""
        cpu_count_logical = psutil.cpu_count(logical=True) or 1
        cpu_count_physical = psutil.cpu_count(logical=False) or 1

        per_cpu = list(rates.per_cpu_percent) if rates else []

        try:
            load_avg = os.getloadavg()
        except (OSError, AttributeError):
            load_avg = (0.0, 0.0, 0.0)
        
        freq = psutil.cpu_freq()
        cpu_freq = {
            "current": freq.current if freq else 0,
            "min": freq.min if freq else 0,
            "max": freq.max if freq else 0
        }
        
        temps = {}
        try:
            temp_data = psutil.sensors_temperatures()
            if temp_data:
                for name, entries in temp_data.items():
                    temps[name] = [
                        {"label": e.label or f"core_{i}", "current": e.current, "high": e.high, "critical": e.critical}
                        for i, e in enumerate(entries)
                    ]
        # Широкий перехват здесь осознанный: температуры — необязательная косметика,
        # а бэкенды psutil для hwmon/ipmi на экзотическом железе бросают что угодно.
        # Любое исключение отсюда поднялось бы в /api/metrics, а это единственный
        # эндпоинт, по которому панель определяет живость ноды — сервер ушёл бы в offline.
        except Exception as e:
            logger.debug(f"Temperature sensors unavailable: {e}")
        
        model = "Unknown"
        cpuinfo = self._read_host_file("/proc/cpuinfo")
        for line in cpuinfo.split('\n'):
            if line.startswith('model name'):
                model = line.split(':')[1].strip()
                break
        
        return {
            "cores_physical": cpu_count_physical,
            "cores_logical": cpu_count_logical,
            "model": model,
            "usage_percent": sum(per_cpu) / len(per_cpu) if per_cpu else 0,
            "per_cpu_percent": per_cpu,
            "steal_percent": rates.steal_percent if rates else 0.0,
            "load_avg_1": load_avg[0],
            "load_avg_5": load_avg[1],
            "load_avg_15": load_avg[2],
            "frequency": cpu_freq,
            "temperatures": temps
        }
    
    def get_memory_info(self) -> dict:
        """Get RAM and swap information"""
        mem = psutil.virtual_memory()
        swap = psutil.swap_memory()
        
        return {
            "ram": {
                "total": mem.total,
                "used": mem.used,
                "free": mem.free,
                "available": mem.available,
                "percent": mem.percent,
                "buffers": getattr(mem, 'buffers', 0),
                "cached": getattr(mem, 'cached', 0)
            },
            "swap": {
                "total": swap.total,
                "used": swap.used,
                "free": swap.free,
                "percent": swap.percent
            },
            "numa_nodes": self._get_numa_nodes(),
        }

    def _get_numa_nodes(self) -> list[dict]:
        if self._numa_nodes is None:
            host_sys = Path(self.settings.host_proc).parent / "sys"
            self._numa_nodes = read_numa_nodes(host_sys if host_sys.is_dir() else Path("/sys"))
        return self._numa_nodes

    def get_disk_info(self, rates: Optional[RateSample]) -> dict:
        """Get disk partitions, usage, cumulative I/O counters and per-second rates"""
        partitions = []
        
        for part in psutil.disk_partitions(all=False):
            if part.fstype and not part.mountpoint.startswith(('/snap', '/boot/efi')):
                try:
                    usage = psutil.disk_usage(part.mountpoint)
                    partitions.append({
                        "device": part.device,
                        "mountpoint": part.mountpoint,
                        "fstype": part.fstype,
                        "total": usage.total,
                        "used": usage.used,
                        "free": usage.free,
                        "percent": usage.percent
                    })
                except (PermissionError, OSError):
                    continue
        
        disk_rates = rates.disk if rates else {}
        total_read, total_write = rates.disk_total if rates else NO_RATE

        io_counters = psutil.disk_io_counters(perdisk=True)
        io_stats = {}
        for disk, counters in (io_counters or {}).items():
            read_rate, write_rate = disk_rates.get(disk, NO_RATE)
            io_stats[disk] = {
                "read_bytes": counters.read_bytes,
                "write_bytes": counters.write_bytes,
                "read_count": counters.read_count,
                "write_count": counters.write_count,
                "read_time_ms": counters.read_time,
                "write_time_ms": counters.write_time,
                "read_bytes_per_sec": read_rate,
                "write_bytes_per_sec": write_rate,
            }

        return {
            "partitions": partitions,
            "io": io_stats,
            # Только целые диски: раздел sda1 уже внутри счётчика sda
            "io_total": {
                "read_bytes_per_sec": total_read,
                "write_bytes_per_sec": total_write,
            },
        }

    # Virtual/bridge/tunnel interfaces whose traffic is already counted on physical interfaces
    VIRTUAL_IFACE_PREFIXES = (
        'veth', 'docker', 'br-', 'virbr', 'flannel', 'cni', 'cali',
        'wg', 'tun', 'tap', 'warp', 'gre', 'sit', 'ip6tnl',
    )

    def _is_virtual_interface(self, name: str) -> bool:
        return name.startswith(self.VIRTUAL_IFACE_PREFIXES)

    @staticmethod
    def _get_bond_slaves() -> set[str]:
        """Read slave interfaces from all bond masters via /sys/class/net/*/bonding/slaves.
        Returns set of slave interface names to exclude from total traffic calculation
        (bond master already accounts for all slave traffic).
        """
        slaves = set()
        try:
            for bond_dir in Path("/sys/class/net").iterdir():
                slaves_file = bond_dir / "bonding" / "slaves"
                if slaves_file.exists():
                    content = slaves_file.read_text().strip()
                    if content:
                        slaves.update(content.split())
        except OSError as e:
            logger.debug(f"Failed to enumerate bond slaves, totals may double-count: {e}")
        return slaves

    def physical_interfaces(self, names: Iterable[str]) -> list[str]:
        """Интерфейсы, чей трафик не дублирует чужой: без veth/docker/br-*
        (зеркалят физические) и без bond-слейвов (их байты уже на мастере)."""
        bond_slaves = self._get_bond_slaves()
        return [
            name for name in names
            if not self._is_virtual_interface(name) and name not in bond_slaves
        ]

    def get_network_info(self, rates: Optional[RateSample]) -> dict:
        """Get network interfaces: cumulative counters plus one-second rates"""
        interfaces = []

        host_net_stats = read_net_dev()

        addrs = interface_addresses()
        stats = psutil.net_if_stats()

        physical = self.physical_interfaces(host_net_stats)

        net_rates = rates.net if rates else {}

        for iface, io in host_net_stats.items():
            is_virtual = iface not in physical
            rx_rate, tx_rate = net_rates.get(iface, NO_RATE)
            iface_info = {
                "name": iface,
                "addresses": [],
                "mac": None,
                "mtu": None,
                "speed_mbps": None,
                "is_up": True,
                "is_virtual": is_virtual,
                "rx_bytes": io['rx_bytes'],
                "tx_bytes": io['tx_bytes'],
                "rx_packets": io['rx_packets'],
                "tx_packets": io['tx_packets'],
                "rx_errors": io['rx_errors'],
                "tx_errors": io['tx_errors'],
                "rx_drops": io['rx_drops'],
                "tx_drops": io['tx_drops'],
                "rx_bytes_per_sec": rx_rate,
                "tx_bytes_per_sec": tx_rate,
            }

            # Get addresses if available (from container's view)
            if iface in addrs:
                for addr in addrs[iface]:
                    if addr.family == socket.AF_INET:
                        iface_info["addresses"].append({
                            "type": "ipv4",
                            "address": addr.address,
                            "netmask": addr.netmask,
                            "public_address": self._nat_addresses.public_address(addr.address),
                        })
                    elif addr.family == socket.AF_INET6:
                        iface_info["addresses"].append({
                            "type": "ipv6",
                            "address": addr.address
                        })
                    elif addr.family == psutil.AF_LINK:
                        iface_info["mac"] = addr.address

            if iface in stats:
                s = stats[iface]
                iface_info["mtu"] = s.mtu
                iface_info["speed_mbps"] = s.speed if s.speed > 0 else None
                iface_info["is_up"] = s.isup

            interfaces.append(iface_info)

        total = {
            "rx_bytes": sum(host_net_stats[i]['rx_bytes'] for i in physical),
            "tx_bytes": sum(host_net_stats[i]['tx_bytes'] for i in physical),
            "rx_packets": sum(host_net_stats[i]['rx_packets'] for i in physical),
            "tx_packets": sum(host_net_stats[i]['tx_packets'] for i in physical),
            "rx_bytes_per_sec": sum(net_rates.get(i, NO_RATE)[0] for i in physical),
            "tx_bytes_per_sec": sum(net_rates.get(i, NO_RATE)[1] for i in physical),
        }

        port_counters, ip_counters = self._traffic_counters()
        ports, ports_available, ports_sampled_at = port_counters
        ips, ips_available, ips_sampled_at = ip_counters

        return {
            "interfaces": interfaces,
            "total": total,
            "ports": ports,
            "ports_available": ports_available,
            "ports_sampled_at": ports_sampled_at,
            "ips": ips,
            "ips_available": ips_available,
            "ips_sampled_at": ips_sampled_at,
        }

    def accounted_ipv4_addresses(self) -> list[str]:
        """IPv4 физических интерфейсов — по ним нода ведёт учёт трафика клиентов.

        Адреса docker-мостов, WARP и туннелей пропускаются тем же фильтром, что и
        их трафик в суммарном счётчике: клиенты к ним не подключаются.
        """
        physical = set(self.physical_interfaces(read_net_dev()))
        addresses: set[str] = set()
        for iface, entries in interface_addresses().items():
            if iface not in physical:
                continue
            for entry in entries:
                if entry.family == socket.AF_INET and _is_accountable_ipv4(entry.address):
                    addresses.add(entry.address)
        return sorted(addresses)

    @staticmethod
    def _traffic_counters() -> tuple[tuple, tuple]:
        """Снимки счётчиков по портам и по IP — уже в памяти, их наполняет фоновый семплер.

        Перехват широкий по той же причине, что и у температур: /api/metrics —
        единственный признак живости ноды, и учёт по портам и адресам не стоит
        того, чтобы из-за него сервер уходил в offline.
        """
        try:
            sampler = get_traffic_counter_sampler()
            return sampler.snapshot(), sampler.ip_snapshot()
        except Exception as e:
            logger.error(f"Traffic counter snapshot unavailable: {e}")
            return ([], False, None), ([], False, None)

    def get_processes_info(self, top_n: int = 10) -> dict:
        """Get process statistics and top processes with caching to avoid blocking"""
        current_time = time.time()
        cpu_count = psutil.cpu_count() or 1
        
        # Cache processes for 5 seconds to avoid blocking on frequent requests
        if current_time - self._processes_cache_time > self._processes_cache_ttl or not self._processes_cache:
            processes = []
            for proc in psutil.process_iter(['pid', 'name', 'cpu_percent', 'memory_percent', 'status']):
                try:
                    pinfo = proc.info
                    # Normalize cpu_percent to 0-100% range (psutil returns 0 to 100*cpu_count)
                    raw_cpu = pinfo['cpu_percent'] or 0
                    normalized_cpu = raw_cpu / cpu_count
                    processes.append({
                        "pid": pinfo['pid'],
                        "name": pinfo['name'],
                        "cpu_percent": round(normalized_cpu, 1),
                        "memory_percent": pinfo['memory_percent'] or 0,
                        "status": pinfo['status']
                    })
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            self._processes_cache = processes
            self._processes_cache_time = current_time
        
        processes = self._processes_cache
        top_by_cpu = sorted(processes, key=lambda x: x['cpu_percent'], reverse=True)[:top_n]
        top_by_memory = sorted(processes, key=lambda x: x['memory_percent'], reverse=True)[:top_n]
        
        return {
            "total": len(processes),
            "running": sum(1 for p in processes if p['status'] == 'running'),
            "sleeping": sum(1 for p in processes if p['status'] == 'sleeping'),
            "top_by_cpu": top_by_cpu,
            "top_by_memory": top_by_memory
        }
    
    def _read_host_connections(self) -> dict:
        """Read TCP/UDP connection stats from host's /proc/net/*"""
        tcp_stats = dict.fromkeys(TCP_COUNTERS, 0)
        udp_stats = {'total': 0}

        # Слушающие порты копятся по ходу того же прохода: ядро печатает слушающие
        # сокеты раньше остальных, а агрегатор отсеивает по ним входящие
        # соединения. Отдельный проход за ними — это файл целиком в памяти
        listening: set[str] = set()
        aggregator = self._ephemeral_aggregator(listening)
        tables_read = 0
        for name in ('tcp', 'tcp6'):
            try:
                for line in self._socket_table_rows(name):
                    parts = line.split(None, 4)
                    if len(parts) < 4:
                        continue
                    state = parts[3].upper()
                    tcp_stats['total'] += 1
                    tcp_stats[TCP_STATE_COUNTERS.get(state, 'other')] += 1
                    if state == STATE_LISTEN:
                        listening.add(parts[1].rpartition(':')[2])
                    elif aggregator is not None:
                        aggregator.add(parts[1], parts[2], state)
                tables_read += 1
            except FileNotFoundError:
                continue
            except OSError as e:
                logger.warning(f"Failed to read /proc/net/{name}, TCP connection counters are incomplete: {e}")

        for name in ('udp', 'udp6'):
            try:
                udp_stats['total'] += sum(1 for _ in self._socket_table_rows(name))
            except FileNotFoundError:
                continue
            except OSError as e:
                logger.warning(f"Failed to read /proc/net/{name}, UDP connection counters are incomplete: {e}")

        return {
            'tcp': tcp_stats,
            'udp': udp_stats,
            'ephemeral_ports': self._summarize_ephemeral(aggregator) if tables_read else None,
        }

    def _socket_table_rows(self, name: str) -> Iterator[str]:
        """Строки /proc/net/<name> хоста без заголовка, по одной: на ноде с
        миллионом сокетов файл целиком — сотни мегабайт памяти на каждый разбор."""
        with open(Path(self.settings.host_proc) / 'net' / name) as table:
            next(table, None)
            yield from table

    def _ephemeral_aggregator(self, listening: set[str]) -> Optional[EphemeralPortsAggregator]:
        try:
            return EphemeralPortsAggregator(read_kernel_settings(Path(self.settings.host_proc)), listening)
        except Exception as e:
            logger.error(f"Ephemeral port accounting unavailable: {e}")
            return None

    @staticmethod
    def _summarize_ephemeral(aggregator: Optional[EphemeralPortsAggregator]) -> Optional[dict]:
        """Перехват широкий по той же причине, что у счётчиков портов: /api/metrics —
        единственный признак живости ноды, и учёт портов не стоит ухода в offline."""
        if aggregator is None:
            return None
        try:
            return aggregator.summarize()
        except Exception as e:
            logger.error(f"Ephemeral port summary failed: {e}")
            return None
    
    def get_system_info(self) -> dict:
        """Блок system: аптайм — на каждый вызов, остальное — из двух кэшей с разным
        сроком жизни, чтобы дорогой разбор сокетов не старил дешёвые поля."""
        boot_time = datetime.fromtimestamp(psutil.boot_time())
        uptime_seconds = (datetime.now() - boot_time).total_seconds()
        socket_table = self._socket_table.get()
        tcp_stats = socket_table['tcp']

        return {
            **self._slow_changing_system_info(boot_time),
            "uptime_seconds": int(uptime_seconds),
            "uptime_human": self._format_uptime(uptime_seconds),
            # Legacy format for backward compatibility
            "connections": {
                "established": tcp_stats['established'],
                "listen": tcp_stats['listen'],
                "time_wait": tcp_stats['time_wait'],
                "other": tcp_stats['other'],
            },
            "connections_detailed": {"tcp": tcp_stats, "udp": socket_table['udp']},
            "ephemeral_ports": socket_table['ephemeral_ports'],
        }

    def _slow_changing_system_info(self, boot_time: datetime) -> dict:
        current_time = time.time()
        if self._system_cache and current_time - self._system_cache_time < self._system_cache_ttl:
            return self._system_cache

        os_release = self._read_host_file("/etc/os-release")
        os_name = "Unknown"
        for line in os_release.split('\n'):
            if line.startswith('PRETTY_NAME='):
                os_name = line.split('=')[1].strip().strip('"')
                break
        
        try:
            kernel = platform.release()
        except Exception:
            kernel = "Unknown"
        
        try:
            open_files = len(psutil.Process().open_files())
        except Exception:
            open_files = 0

        self._system_cache = {
            "hostname": socket.gethostname(),
            "os": os_name,
            "kernel": kernel,
            "architecture": platform.machine(),
            "boot_time": boot_time.isoformat(),
            "open_files": open_files,
            "server_name": self.settings.node_name,
            "timezone": self._get_timezone_info(),
            "boot_id": self._get_boot_id(),
        }
        self._system_cache_time = current_time
        return self._system_cache

    def _get_boot_id(self) -> Optional[str]:
        """Идентификатор загрузки ядра — по нему панель отличает ребут от сбоя счётчика."""
        # Пустой результат не кэшируем: одна осечка на старте контейнера иначе навсегда
        # лишила бы панель точного признака ребута и оставила только эвристику по аптайму.
        if not self._boot_id:
            self._boot_id = self._read_host_file("/proc/sys/kernel/random/boot_id").strip()
        return self._boot_id or None

    def _format_uptime(self, seconds: float) -> str:
        """Format uptime in human readable format"""
        days = int(seconds // 86400)
        hours = int((seconds % 86400) // 3600)
        minutes = int((seconds % 3600) // 60)
        
        parts = []
        if days > 0:
            parts.append(f"{days}d")
        if hours > 0:
            parts.append(f"{hours}h")
        if minutes > 0 or not parts:
            parts.append(f"{minutes}m")
        
        return " ".join(parts)
    
    def _get_timezone_info(self) -> dict:
        """Get server timezone information"""
        now = datetime.now()

        local_offset = now.astimezone().utcoffset()
        offset_seconds = int(local_offset.total_seconds()) if local_offset else 0
        offset_hours = offset_seconds / 3600
        
        # Format offset as +03:00 or -05:00
        sign = '+' if offset_hours >= 0 else '-'
        abs_hours = abs(int(offset_hours))
        abs_minutes = abs(int((offset_hours % 1) * 60))
        offset_string = f"{sign}{abs_hours:02d}:{abs_minutes:02d}"
        
        # Try to get timezone name
        tz_name = time.tzname[time.daylight] if time.daylight else time.tzname[0]
        
        # Try reading /etc/timezone for more readable name
        tz_file = self._read_host_file("/etc/timezone").strip()
        if tz_file:
            tz_name = tz_file
        
        return {
            "name": tz_name,
            "offset": offset_string,
            "offset_seconds": offset_seconds
        }
    
    def get_certificates_info(self) -> dict:
        """Get SSL certificate information (closest to expiry)"""
        try:
            from app.services.haproxy_manager import get_haproxy_manager
            manager = get_haproxy_manager()
            certs = manager.get_all_certs_info()
            
            if not certs:
                return {"count": 0, "closest_expiry": None}
            
            # Find closest to expiry (already sorted by days_left)
            closest = certs[0]
            
            return {
                "count": len(certs),
                "closest_expiry": {
                    "domain": closest["domain"],
                    "days_left": closest["days_left"],
                    "expiry_date": closest["expiry_date"],
                    "expired": closest["expired"],
                }
            }
        except Exception as e:
            logger.error(f"Failed to get certificates info: {e}")
            return {"count": 0, "closest_expiry": None}
    
    def _read_proc_int(self, path: str, default=None):
        """Read a single integer out of /proc, preferring the host mount."""
        for base in ("/host", ""):
            try:
                with open(f"{base}{path}", "r") as fh:
                    return int(fh.read().strip())
            except (OSError, ValueError):
                continue
        return default

    def _read_hex_column_sum(self, path: str, column: int):
        """Sum one hex column across all rows (/proc/net/softnet_stat)."""
        for base in ("/host", ""):
            try:
                total = 0
                with open(f"{base}{path}", "r") as fh:
                    for line in fh:
                        parts = line.split()
                        if len(parts) > column:
                            total += int(parts[column], 16)
                return total
            except (OSError, ValueError):
                continue
        return None

    def _read_netstat_counters(self, names) -> dict:
        """Pull named TcpExt counters out of /proc/net/netstat."""
        out = {}
        for base in ("/host", ""):
            try:
                header = None
                with open(f"{base}/proc/net/netstat", "r") as fh:
                    for line in fh:
                        if not line.startswith("TcpExt:"):
                            continue
                        fields = line.split()
                        if header is None:
                            header = fields
                            continue
                        for name in names:
                            if name in header:
                                idx = header.index(name)
                                if idx < len(fields):
                                    out[name] = int(fields[idx])
                        break
                if out:
                    return out
            except (OSError, ValueError):
                continue
        return out

    def get_antiddos_info(self) -> dict:
        """Anti-DDoS watchdog state plus the counters it decides on.

        /proc is read straight from the container's /host mount — no nsenter, so
        this stays cheap enough to run on every metrics poll.
        """
        info = {"mode": "off", "source": "none", "since": 0, "watchdog": "off"}

        try:
            with open("/opt/monitoring/antiddos/state.json", "r") as fh:
                state = json.load(fh)
            for key in ("mode", "source", "watchdog"):
                if state.get(key):
                    info[key] = str(state[key])
            info["since"] = int(state.get("since") or 0)
        except (OSError, ValueError, TypeError):
            # No state file: the watchdog is not installed on this node.
            pass

        ct_count = self._read_proc_int("/proc/sys/net/netfilter/nf_conntrack_count")
        ct_max = self._read_proc_int("/proc/sys/net/netfilter/nf_conntrack_max")
        info["conntrack_count"] = ct_count
        info["conntrack_max"] = ct_max
        if ct_count is not None and ct_max:
            info["conntrack_fill_pct"] = round(ct_count * 100.0 / ct_max, 1)

        info["softnet_dropped_total"] = self._read_hex_column_sum("/proc/net/softnet_stat", 1)

        counters = self._read_netstat_counters(
            ["SyncookiesSent", "ListenOverflows", "ListenDrops"]
        )
        if "SyncookiesSent" in counters:
            info["syncookies_sent_total"] = counters["SyncookiesSent"]
        # Разведены намеренно: ListenDrops растёт при штатной смене слушающих
        # сокетов, а полную очередь accept означает только ListenOverflows.
        # Суммирование этих двух в один показатель приводило к ложным
        # срабатываниям вотчдога.
        if "ListenOverflows" in counters:
            info["listen_overflows_total"] = counters["ListenOverflows"]
        if "ListenDrops" in counters:
            info["listen_drops_total"] = counters["ListenDrops"]

        # insert_failed is the "table full, dropping packets" counter; it is
        # per-CPU hex in a named-column file.
        for base in ("/host", ""):
            try:
                with open(f"{base}/proc/net/stat/nf_conntrack", "r") as fh:
                    lines = fh.read().splitlines()
                if len(lines) < 2:
                    break
                header = lines[0].split()
                if "insert_failed" not in header:
                    break
                idx = header.index("insert_failed")
                total = 0
                for row in lines[1:]:
                    parts = row.split()
                    if len(parts) > idx:
                        total += int(parts[idx], 16)
                info["insert_failed_total"] = total
                break
            except (OSError, ValueError):
                continue

        return info

    async def get_all_metrics(self, window_sec: Optional[int] = None) -> dict:
        """Collect all metrics in parallel using thread pool"""
        tz_info = self._get_timezone_info()
        # Один сэмпл на весь ответ: маркер live_rates и сами скорости — из одного окна
        rates = self._rate_sampler.snapshot()
        window = self.window_stats(window_sec)
        in_section_pool = partial(asyncio.get_running_loop().run_in_executor, self._section_pool)
        cpu, memory, disk, network, processes, system, certs, antiddos = await asyncio.gather(
            in_section_pool(self.get_cpu_info, rates),
            in_section_pool(self.get_memory_info),
            in_section_pool(self.get_disk_info, rates),
            in_section_pool(self.get_network_info, rates),
            in_section_pool(self.get_processes_info),
            in_section_pool(self.get_system_info),
            in_section_pool(self.get_certificates_info),
            in_section_pool(self.get_antiddos_info),
        )
        return {
            "timestamp": datetime.now().isoformat(),
            "server_name": self.settings.node_name,
            "timezone": tz_info,
            "cpu": cpu,
            "memory": memory,
            "disk": disk,
            "network": network,
            "processes": processes,
            "system": system,
            "certificates": certs,
            "antiddos": antiddos,
            "live_rates": self.live_rates(rates),
            "window": window,
            "loss_probe": self._loss_probe.snapshot(self._loss_probe_sources),
            "agent_version": self._agent_version,
            "capabilities": self._capabilities,
        }


# Singleton instance
_collector = None


def get_collector() -> MetricsCollector:
    """Get or create metrics collector instance"""
    global _collector
    if _collector is None:
        _collector = MetricsCollector()
    return _collector
