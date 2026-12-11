import asyncio
import socket
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from sqlalchemy import select, update, func, and_, bindparam
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel, Field, field_validator
from typing import Optional
import json
import logging

from app.database import get_db, async_session_maker
from app.models import (
    LINK_CAPACITY_MAX_MBIT, LINK_CAPACITY_MIN_MBIT,
    Server, HAProxyConfigProfile, HAProxySyncLog, ServerCache, MetricsSnapshot, PanelSettings,
)
from app.auth import verify_auth
from app.routers.rollouts import profile_rollout_state, start_profile_rollout
from app.services.haproxy_addresses import MAX_ADDRESSES, InvalidAddressError, ServerAddresses, dump_ips, normalize_ips
from app.services.haproxy_profile_sync import (
    check_addresses_on_node,
    expected_config_hash,
    is_server_online,
    mark_outdated_pending,
    server_addresses,
    stop_haproxy_on_server,
    sync_profile_to_servers,
)
from app.services.haproxy_config import (
    BackendServer,
    BalancerOptions,
    HAProxyRule,
    InvalidSniError,
    ProfileOptions,
    RuleBlockNotFoundError,
    SniMode,
    get_config_generator,
    normalize_sni_domains,
)
from app.services.haproxy_load_weights import nic_speed_mbps
from app.services.haproxy_load_weights_runner import get_load_weights_runner
from app.services.haproxy_validator import validate_config
from app.services.latest_metrics import get_latest_metrics
from app.services.node_ips import nat_public_addresses
from app.services.profile_rollouts import NO_PROGRESS, RolloutProgress
from app.services.reserved_ports_sync import _version_tuple
from app.services.server_ip_owners import load_ip_owners

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/haproxy-profiles", tags=["haproxy-profiles"])

ROLLOUT_KIND = "haproxy"

# Нода младше разбирает только `bind *:PORT` — порт правила с адресом читался бы нулём
MIN_NODE_VERSION_HAPROXY_ADDRESSES = "10.31.0"


def _addresses_supported(server: Server) -> bool:
    if not server.node_version:
        return False
    return _version_tuple(server.node_version) >= _version_tuple(MIN_NODE_VERSION_HAPROXY_ADDRESSES)


# ==================== Schemas ====================

class ProfileCreate(BaseModel):
    name: str
    description: Optional[str] = None
    config_content: Optional[str] = None  # None = шаблон по умолчанию


class ProfileUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    config_content: Optional[str] = None


class ReorderRequest(BaseModel):
    profile_ids: list[int]


class BackendServerData(BaseModel):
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


class BalancerOptionsData(BaseModel):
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
    load_weights_equal: bool = False


class ServerAddressesUpdate(BaseModel):
    listen_ips: list[str] = Field(default_factory=list, max_length=MAX_ADDRESSES)
    source_ips: list[str] = Field(default_factory=list, max_length=MAX_ADDRESSES)


MAX_CAPACITY_UPDATES = 500


class ServerCapacitiesUpdate(BaseModel):
    """id сервера → канал в Мбит/с; None снимает канал."""
    capacities: dict[int, Optional[int]] = Field(max_length=MAX_CAPACITY_UPDATES)

    @field_validator("capacities")
    @classmethod
    def validate_range(cls, value: dict[int, Optional[int]]) -> dict[int, Optional[int]]:
        for server_id, mbit in value.items():
            if mbit is not None and not LINK_CAPACITY_MIN_MBIT <= mbit <= LINK_CAPACITY_MAX_MBIT:
                raise ValueError(
                    f"Server {server_id}: capacity must be {LINK_CAPACITY_MIN_MBIT}-{LINK_CAPACITY_MAX_MBIT} Mbit/s"
                )
        return value


class RuleData(BaseModel):
    name: str
    rule_type: str = "tcp"
    listen_port: int
    target_ip: str = ""
    target_port: int = 0
    cert_domain: Optional[str] = None
    target_ssl: bool = False
    send_proxy: bool = False
    accept_proxy: bool = False
    use_wildcard: bool = False
    is_balancer: bool = False
    servers: list[BackendServerData] = []
    balancer_options: Optional[BalancerOptionsData] = None
    sni_mode: SniMode = SniMode.PROFILE
    sni_domains: list[str] = []


class ProfileOptionsData(BaseModel):
    sni_filter_enabled: bool = False
    sni_filter_domains: list[str] = []


# ==================== Available servers (must be before /{profile_id}) ====================

class ServerCoresRequest(BaseModel):
    profile_id: int
    addresses: list[str]


@router.post("/server-cores")
async def get_server_cores(
    data: ServerCoresRequest,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Возвращает address → cores для backend-серверов, матчит по IP с нодами профиля."""
    addresses = data.addresses
    if not addresses:
        return {}

    # Все серверы панели (backend-адреса могут указывать на любой сервер)
    result = await db.execute(select(Server.id, Server.url))
    servers = result.all()
    # Дальше только DNS-резолвы — освобождаем коннект пула, чтобы не держать его
    # на всё время (возможно медленных) lookup'ов.
    await db.commit()
    if not servers:
        return {}

    from urllib.parse import urlparse

    loop = asyncio.get_event_loop()
    sem = asyncio.Semaphore(20)

    def _is_ip(s: str) -> bool:
        try:
            socket.inet_aton(s)
            return True
        except socket.error:
            return False

    async def _resolve(host: str) -> str | None:
        if not host:
            return None
        if _is_ip(host):
            return host
        async with sem:
            try:
                return await loop.run_in_executor(None, socket.gethostbyname, host)
            except socket.gaierror:
                return None

    # Хосты нод с известным числом ядер
    latest = get_latest_metrics()
    node_hosts: list[tuple[str, int]] = []
    for server_id, url in servers:
        cores_val = None
        metrics = latest.get(server_id)
        if metrics:
            try:
                cores_val = metrics.get("cpu", {}).get("cores_logical")
            except AttributeError:
                pass
        if not cores_val or cores_val <= 0:
            continue
        try:
            host = urlparse(url).hostname or ""
        except Exception:
            continue
        if host:
            node_hosts.append((host, cores_val))

    # Резолвим хосты нод и backend-адреса параллельно (волнами), затем матчим по IP.
    node_ips = await asyncio.gather(*[_resolve(h) for h, _ in node_hosts])
    ip_cores: dict[str, int] = {}
    for (_, cores_val), ip in zip(node_hosts, node_ips):
        if ip:
            ip_cores[ip] = cores_val

    addr_list = addresses[:50]
    addr_ips = await asyncio.gather(*[_resolve(a) for a in addr_list])
    result_map: dict[str, int] = {}
    for addr, ip in zip(addr_list, addr_ips):
        if ip and ip in ip_cores:
            result_map[addr] = ip_cores[ip]

    return result_map


@router.get("/available-servers")
async def get_available_servers(db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    result = await db.execute(
        select(
            Server.id, Server.name, Server.url,
            Server.active_haproxy_profile_id,
            Server.haproxy_sync_status,
            Server.folder,
            Server.link_capacity_mbit,
        )
        .order_by(Server.name)
    )
    latest = get_latest_metrics()
    return [
        {
            "id": row[0],
            "name": row[1],
            "url": row[2],
            "active_profile_id": row[3],
            "sync_status": row[4],
            "folder": row[5],
            "link_capacity_mbit": row[6],
            "nic_speed_mbps": nic_speed_mbps(latest.get(row[0])),
        }
        for row in result.fetchall()
    ]


@router.put("/server-capacities")
async def set_server_capacities(
    data: ServerCapacitiesUpdate,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Каналы серверов из формы правила: один на сервер со всеми его IP и для всех правил."""
    if not data.capacities:
        return {"updated": 0}
    result = await db.execute(select(Server.id).where(Server.id.in_(data.capacities)))
    unknown = sorted(set(data.capacities) - set(result.scalars().all()))
    if unknown:
        raise HTTPException(400, f"Unknown servers: {', '.join(map(str, unknown))}")
    conn = await db.connection()
    await conn.execute(
        update(Server).where(Server.id == bindparam("sid")).values(link_capacity_mbit=bindparam("mbit")),
        [{"sid": server_id, "mbit": mbit} for server_id, mbit in data.capacities.items()],
    )
    await db.commit()
    logger.info("server capacities updated: %s", data.capacities)
    return {"updated": len(data.capacities)}


@router.get("/ip-owners")
async def get_ip_owners(db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    """Адрес → сервер панели: интерфейс подписывает цели правил именами серверов."""
    owners = await load_ip_owners(db)
    return {address: asdict(owner) for address, owner in owners.items()}


class ValidateRequest(BaseModel):
    config_content: str


@router.post("/validate")
async def validate_profile_config(data: ValidateRequest, _=Depends(verify_auth)):
    """Проверяет конфиг HAProxy на панели через `haproxy -c` до раскатки на серверы."""
    valid, message = await validate_config(data.config_content)
    return {"valid": valid, "message": message}


# ==================== CRUD ====================

@router.get("/")
async def list_profiles(db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    result = await db.execute(
        select(HAProxyConfigProfile).order_by(HAProxyConfigProfile.position, HAProxyConfigProfile.id)
    )
    profiles = result.scalars().all()

    # Собираем ID всех серверов привязанных к профилям
    all_profile_ids = [p.id for p in profiles]
    profile_servers: dict[int, list[int]] = {pid: [] for pid in all_profile_ids}

    if all_profile_ids:
        srv_result = await db.execute(
            select(Server.id, Server.active_haproxy_profile_id, Server.haproxy_sync_status)
            .where(Server.active_haproxy_profile_id.in_(all_profile_ids))
        )
        for srv_id, prof_id, sync_st in srv_result.fetchall():
            profile_servers[prof_id].append(srv_id)

        # Последние снапшоты для подсчёта скорости сети
        all_server_ids = [sid for sids in profile_servers.values() for sid in sids]
        snap_speeds: dict[int, tuple[float, float]] = {}
        if all_server_ids:
            latest_sub = (
                select(
                    MetricsSnapshot.server_id,
                    func.max(MetricsSnapshot.id).label("max_id"),
                )
                .where(MetricsSnapshot.server_id.in_(all_server_ids))
                .group_by(MetricsSnapshot.server_id)
                .subquery()
            )
            snaps = await db.execute(
                select(MetricsSnapshot.server_id, MetricsSnapshot.net_rx_bytes_per_sec, MetricsSnapshot.net_tx_bytes_per_sec)
                .join(latest_sub, and_(
                    MetricsSnapshot.server_id == latest_sub.c.server_id,
                    MetricsSnapshot.id == latest_sub.c.max_id,
                ))
            )
            for sid, rx, tx in snaps.fetchall():
                snap_speeds[sid] = (rx or 0, tx or 0)

    # Считаем статистику
    srv_all = await db.execute(
        select(Server.active_haproxy_profile_id, Server.haproxy_sync_status, func.count())
        .where(Server.active_haproxy_profile_id.in_(all_profile_ids))
        .group_by(Server.active_haproxy_profile_id, Server.haproxy_sync_status)
    )
    counts: dict[int, dict] = {pid: {"total": 0, "synced": 0} for pid in all_profile_ids}
    for prof_id, sync_st, cnt in srv_all.fetchall():
        counts[prof_id]["total"] += cnt
        if sync_st == "synced":
            counts[prof_id]["synced"] += cnt

    items = []
    for p in profiles:
        total_rx = sum(snap_speeds.get(sid, (0, 0))[0] for sid in profile_servers.get(p.id, []))
        total_tx = sum(snap_speeds.get(sid, (0, 0))[1] for sid in profile_servers.get(p.id, []))

        items.append({
            "id": p.id,
            "name": p.name,
            "description": p.description,
            "config_content": p.config_content,
            "position": p.position,
            "linked_servers_count": counts[p.id]["total"],
            "synced_servers_count": counts[p.id]["synced"],
            "total_net_rx": total_rx,
            "total_net_tx": total_tx,
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "updated_at": p.updated_at.isoformat() if p.updated_at else None,
        })

    return items


@router.post("/")
async def create_profile(data: ProfileCreate, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    existing = await db.execute(
        select(HAProxyConfigProfile).where(HAProxyConfigProfile.name == data.name)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(400, f"Profile '{data.name}' already exists")

    max_pos = await db.execute(select(func.max(HAProxyConfigProfile.position)))
    position = (max_pos.scalar() or 0) + 1

    config_content = data.config_content
    if not config_content:
        gen = get_config_generator()
        config_content = gen.generate_base_config()

    profile = HAProxyConfigProfile(
        name=data.name,
        description=data.description,
        config_content=config_content,
        position=position,
    )
    db.add(profile)
    await db.commit()
    await db.refresh(profile)

    return {
        "id": profile.id,
        "name": profile.name,
        "description": profile.description,
        "config_content": profile.config_content,
        "position": profile.position,
        "linked_servers_count": 0,
        "synced_servers_count": 0,
        "created_at": profile.created_at.isoformat() if profile.created_at else None,
        "updated_at": profile.updated_at.isoformat() if profile.updated_at else None,
    }


@router.post("/reorder")
async def reorder_profiles(data: ReorderRequest, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    """Порядок карточек в списке: позиция профиля равна его индексу в переданном массиве."""
    if not data.profile_ids:
        return {"success": True}

    # Один executemany вместо UPDATE на каждый профиль — через connection(), потому что
    # ORM-путь bulk-by-PK требует id внутри values, а нам нужен WHERE по bindparam
    conn = await db.connection()
    await conn.execute(
        update(HAProxyConfigProfile)
        .where(HAProxyConfigProfile.id == bindparam("pid"))
        .values(position=bindparam("pos")),
        [{"pid": profile_id, "pos": position} for position, profile_id in enumerate(data.profile_ids)],
    )
    await db.commit()
    return {"success": True}


@router.get("/{profile_id}")
async def get_profile(profile_id: int, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    profile = await _get_profile(profile_id, db)

    result = await db.execute(
        select(Server).where(Server.active_haproxy_profile_id == profile_id).order_by(Server.name)
    )
    servers = result.scalars().all()

    return {
        "id": profile.id,
        "name": profile.name,
        "description": profile.description,
        "config_content": profile.config_content,
        "options": _profile_options(profile).to_dict(),
        "position": profile.position,
        "created_at": profile.created_at.isoformat() if profile.created_at else None,
        "updated_at": profile.updated_at.isoformat() if profile.updated_at else None,
        "servers": [
            {
                "server_id": s.id,
                "server_name": s.name,
                "sync_status": s.haproxy_sync_status,
                "config_hash": s.haproxy_config_hash,
                "is_synced": s.haproxy_config_hash == expected_config_hash(profile.config_content, s),
                "last_sync_at": s.haproxy_last_sync_at.isoformat() if s.haproxy_last_sync_at else None,
            }
            for s in servers
        ],
    }


@router.put("/{profile_id}")
async def update_profile(profile_id: int, data: ProfileUpdate, bg: BackgroundTasks, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    profile = await _get_profile(profile_id, db)
    config_changed = False

    if data.name is not None and data.name != profile.name:
        dup = await db.execute(
            select(HAProxyConfigProfile).where(
                HAProxyConfigProfile.name == data.name,
                HAProxyConfigProfile.id != profile_id,
            )
        )
        if dup.scalar_one_or_none():
            raise HTTPException(400, f"Profile '{data.name}' already exists")
        profile.name = data.name

    if data.description is not None:
        profile.description = data.description
    if data.config_content is not None:
        valid, message = await validate_config(data.config_content)
        if not valid:
            raise HTTPException(400, f"Конфиг не прошёл проверку HAProxy: {message}")
        profile.config_content = data.config_content
        config_changed = True
        await mark_outdated_pending(db, profile)

    await db.commit()
    await db.refresh(profile)

    if config_changed:
        bg.add_task(_bg_sync_profile, profile_id)

    return {"success": True, "id": profile.id}


@router.delete("/{profile_id}")
async def delete_profile(profile_id: int, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    profile = await _get_profile(profile_id, db)

    # Отвязать серверы
    await db.execute(
        update(Server)
        .where(Server.active_haproxy_profile_id == profile_id)
        .values(
            active_haproxy_profile_id=None,
            haproxy_sync_status=None,
        )
    )

    await db.delete(profile)
    await db.commit()

    return {"success": True}


# ==================== Server Binding ====================

@router.post("/{profile_id}/servers/{server_id}")
async def link_server(profile_id: int, server_id: int, bg: BackgroundTasks, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    await _get_profile(profile_id, db)

    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(404, "Server not found")

    server.active_haproxy_profile_id = profile_id
    server.haproxy_sync_status = "pending"
    await db.commit()

    # Раскатываем конфиг только на привязываемый сервер и заодно поднимаем HAProxy,
    # чтобы не трогать остальные ноды профиля (например, остановленные вручную).
    bg.add_task(_bg_sync_server_start, profile_id, server_id)
    return {"success": True}


@router.delete("/{profile_id}/servers/{server_id}")
async def unlink_server(profile_id: int, server_id: int, bg: BackgroundTasks, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(404, "Server not found")

    server.active_haproxy_profile_id = None
    server.haproxy_sync_status = None
    server.haproxy_config_hash = None
    server.haproxy_last_sync_at = None
    await db.commit()

    # Отвязали от профиля — гасим HAProxy на ноде (stop + disable autostart)
    bg.add_task(_bg_stop_haproxy, server_id)
    return {"success": True}


@router.put("/{profile_id}/servers/{server_id}/addresses")
async def update_server_addresses(
    profile_id: int, server_id: int, data: ServerAddressesUpdate,
    db: AsyncSession = Depends(get_db), _=Depends(verify_auth),
):
    """Входные и выходные IP сервера; сохраняет и сразу раскатывает конфиг на этот сервер."""
    profile = await _get_profile(profile_id, db)
    server = await db.get(Server, server_id)
    if not server or server.active_haproxy_profile_id != profile_id:
        raise HTTPException(404, "Server not linked to this profile")

    try:
        addresses = ServerAddresses(listen=normalize_ips(data.listen_ips), source=normalize_ips(data.source_ips))
    except InvalidAddressError as e:
        raise HTTPException(400, str(e))

    # Сброс адресов проверять незачем — он возвращает сервер к общему конфигу профиля
    if not addresses.is_empty:
        if not _addresses_supported(server):
            raise HTTPException(
                409,
                f"Агент ноды {server.node_version or 'unknown'} не умеет привязку HAProxy к IP — "
                f"обновите ноду до {MIN_NODE_VERSION_HAPROXY_ADDRESSES}",
            )
        # Коннект пула не держим на время запроса к ноде
        await db.commit()
        problem = await check_addresses_on_node(server, addresses)
        if problem:
            raise HTTPException(400, problem)

    server.haproxy_listen_ips = dump_ips(addresses.listen)
    server.haproxy_source_ips = dump_ips(addresses.source)
    server.haproxy_sync_status = "pending"
    await db.commit()
    logger.info(
        "HAProxy addresses updated: server=%s listen=%s source=%s",
        server.name, list(addresses.listen), list(addresses.source),
    )

    results = await sync_profile_to_servers(profile, db, server_ids=[server_id])
    sync = results[0] if results else None
    return {
        "listen_ips": list(addresses.listen),
        "source_ips": list(addresses.source),
        "sync": {"success": sync.success, "message": sync.message, "status": sync.status} if sync else None,
    }


# ==================== Sync ====================

@router.post("/{profile_id}/sync", status_code=202)
async def sync_all(profile_id: int, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    """Запускает раскатку фоновым заданием и сразу отдаёт его состояние; ход — GET того же пути."""
    await _get_profile(profile_id, db)
    return start_profile_rollout(
        ROLLOUT_KIND, profile_id, lambda progress: _roll_out_profile(profile_id, progress),
    )


@router.get("/{profile_id}/sync")
async def sync_state(profile_id: int, _=Depends(verify_auth)):
    return profile_rollout_state(ROLLOUT_KIND, profile_id)


@router.post("/{profile_id}/sync/{server_id}")
async def sync_one(profile_id: int, server_id: int, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    profile = await _get_profile(profile_id, db)
    results = await sync_profile_to_servers(profile, db, server_ids=[server_id])

    if not results:
        raise HTTPException(404, "Server not linked to this profile or inactive")

    r = results[0]
    return {"server_id": r.server_id, "server_name": r.server_name, "success": r.success, "message": r.message, "status": r.status}


# ==================== Import ====================


# ==================== Sync Log ====================

@router.get("/{profile_id}/log")
async def get_sync_log(profile_id: int, limit: int = 50, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    await _get_profile(profile_id, db)

    result = await db.execute(
        select(HAProxySyncLog)
        .where(HAProxySyncLog.profile_id == profile_id)
        .order_by(HAProxySyncLog.created_at.desc())
        .limit(limit)
    )
    logs = result.scalars().all()

    # Получить имена серверов
    server_ids = list({l.server_id for l in logs})
    server_names = {}
    if server_ids:
        srv_result = await db.execute(select(Server.id, Server.name).where(Server.id.in_(server_ids)))
        server_names = {row[0]: row[1] for row in srv_result.fetchall()}

    return [
        {
            "id": l.id,
            "server_id": l.server_id,
            "server_name": server_names.get(l.server_id, "Unknown"),
            "status": l.status,
            "message": l.message,
            "config_hash": l.config_hash,
            "created_at": l.created_at.isoformat() if l.created_at else None,
        }
        for l in logs
    ]


@router.post("/{profile_id}/regenerate-config")
async def regenerate_config(profile_id: int, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    """Перегенерировать конфиг из текущих правил по стандартному шаблону."""
    profile = await _get_profile(profile_id, db)
    gen = get_config_generator()
    rules = gen.parse_rules_from_config(profile.config_content)
    regenerated = gen.generate_full_config(rules, _profile_options(profile))
    return {"config_content": regenerated}


@router.put("/{profile_id}/options")
async def update_options(
    profile_id: int, data: ProfileOptionsData, bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db), _=Depends(verify_auth),
):
    """Общий фильтр SNI вписан в frontend каждого TCP-правила — меняются только эти frontend."""
    profile = await _get_profile(profile_id, db)
    gen = get_config_generator()

    try:
        options = ProfileOptions(
            sni_filter_enabled=data.sni_filter_enabled,
            sni_filter_domains=normalize_sni_domains(data.sni_filter_domains),
        )
    except InvalidSniError as e:
        raise HTTPException(400, str(e))
    ok, msg = gen.validate_options(options)
    if not ok:
        raise HTTPException(400, msg)

    try:
        new_config = gen.apply_options(profile.config_content, _profile_options(profile), options)
    except RuleBlockNotFoundError as e:
        raise HTTPException(409, str(e))
    config_changed = new_config != profile.config_content
    if config_changed:
        await _store_rules_config(db, profile, new_config)
    profile.options = json.dumps(options.to_dict())
    await db.commit()

    if config_changed:
        bg.add_task(_bg_sync_profile, profile_id)
    logger.info(
        "HAProxy profile options updated: profile=%s sni_filter=%s domains=%d",
        profile.name, options.sni_filter_enabled, len(options.sni_filter_domains),
    )
    return {"success": True, "options": options.to_dict(), "config_content": profile.config_content}


async def _roll_out_profile(profile_id: int, progress: RolloutProgress = NO_PROGRESS) -> None:
    """Раскатка в собственной сессии БД: сессия запроса, запустившего её, к этому
    времени уже закрыта."""
    async with async_session_maker() as db:
        profile = await db.get(HAProxyConfigProfile, profile_id)
        if profile:
            await sync_profile_to_servers(profile, db, progress=progress)


async def _bg_sync_profile(profile_id: int):
    """Фоновая синхронизация профиля на все привязанные серверы."""
    try:
        await _roll_out_profile(profile_id)
    except Exception as e:
        logger.error("Background sync failed for profile %s: %s", profile_id, e)


async def _bg_sync_server_start(profile_id: int, server_id: int):
    """Раскатка конфига на один (привязанный) сервер с авто-запуском HAProxy."""
    async with async_session_maker() as db:
        try:
            profile = await db.get(HAProxyConfigProfile, profile_id)
            if profile:
                await sync_profile_to_servers(profile, db, server_ids=[server_id], ensure_started=True)
        except Exception as e:
            logger.error("Background sync+start failed for server %s: %s", server_id, e)


async def _bg_stop_haproxy(server_id: int):
    """Остановка HAProxy на ноде после отвязки от профиля."""
    async with async_session_maker() as db:
        try:
            server = await db.get(Server, server_id)
            if server:
                await stop_haproxy_on_server(server)
        except Exception as e:
            logger.error("Background HAProxy stop failed for server %s: %s", server_id, e)


# ==================== Rules Management ====================

def _serialize_server(s: BackendServer) -> dict:
    return {
        "name": s.name, "address": s.address, "port": s.port,
        "weight": s.weight, "maxconn": s.maxconn,
        "check": s.check, "inter": s.inter, "fall": s.fall, "rise": s.rise,
        "send_proxy": s.send_proxy, "send_proxy_v2": s.send_proxy_v2,
        "backup": s.backup, "slowstart": s.slowstart,
        "disabled": s.disabled,
    }


def _serialize_balancer_options(opts: BalancerOptions) -> dict:
    return {
        "algorithm": opts.algorithm, "algorithm_param": opts.algorithm_param,
        "hash_type": opts.hash_type,
        "health_check_type": opts.health_check_type,
        "httpchk_method": opts.httpchk_method, "httpchk_uri": opts.httpchk_uri,
        "httpchk_expect": opts.httpchk_expect,
        "sticky_type": opts.sticky_type, "cookie_name": opts.cookie_name,
        "cookie_options": opts.cookie_options,
        "stick_table_type": opts.stick_table_type,
        "stick_table_size": opts.stick_table_size,
        "stick_table_expire": opts.stick_table_expire,
        "retries": opts.retries, "redispatch": opts.redispatch,
        "allbackups": opts.allbackups,
        "fullconn": opts.fullconn, "timeout_queue": opts.timeout_queue,
        "load_weights": opts.load_weights,
        "load_weights_equal": opts.load_weights_equal,
    }


def _serialize_rule(r: HAProxyRule) -> dict:
    result = {
        "name": r.name,
        "rule_type": r.rule_type,
        "listen_port": r.listen_port,
        "target_ip": r.target_ip,
        "target_port": r.target_port,
        "cert_domain": r.cert_domain,
        "target_ssl": r.target_ssl,
        "send_proxy": r.send_proxy,
        "accept_proxy": r.accept_proxy,
        "use_wildcard": r.use_wildcard,
        "is_balancer": r.is_balancer,
        "servers": [_serialize_server(s) for s in r.servers],
        "balancer_options": _serialize_balancer_options(r.balancer_options) if r.balancer_options else None,
        "sni_mode": r.sni_mode.value,
        "sni_domains": list(r.sni_domains),
    }
    return result


def _rule_from_data(data: RuleData) -> HAProxyRule:
    servers = [BackendServer(**s.model_dump()) for s in data.servers]
    balancer_options = BalancerOptions(**data.balancer_options.model_dump()) if data.balancer_options else None
    try:
        sni_domains = normalize_sni_domains(data.sni_domains) if data.sni_mode == SniMode.CUSTOM else ()
    except InvalidSniError as e:
        raise HTTPException(400, str(e))
    return HAProxyRule(
        name=data.name, rule_type=data.rule_type,
        listen_port=data.listen_port, target_ip=data.target_ip,
        target_port=data.target_port, cert_domain=data.cert_domain,
        target_ssl=data.target_ssl, send_proxy=data.send_proxy,
        accept_proxy=data.accept_proxy,
        use_wildcard=data.use_wildcard, is_balancer=data.is_balancer,
        servers=servers, balancer_options=balancer_options,
        sni_mode=data.sni_mode, sni_domains=sni_domains,
    )


@router.get("/{profile_id}/load-weights")
async def get_load_weights(profile_id: int, _=Depends(verify_auth)):
    """Последний расчёт весов по нагрузке для формы правила: канал, загрузка, вес сейчас."""
    return get_load_weights_runner().profile_view(profile_id)


@router.get("/{profile_id}/rules")
async def get_rules(profile_id: int, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    profile = await _get_profile(profile_id, db)
    gen = get_config_generator()
    rules = gen.parse_rules_from_config(profile.config_content)
    return [_serialize_rule(r) for r in rules]


@router.post("/{profile_id}/rules")
async def add_rule(profile_id: int, data: RuleData, bg: BackgroundTasks, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    profile = await _get_profile(profile_id, db)
    gen = get_config_generator()

    rule = _rule_from_data(data)
    ok, msg = gen.validate_rule(rule)
    if not ok:
        raise HTTPException(400, msg)

    existing_rules = gen.parse_rules_from_config(profile.config_content)
    if any(r.name == rule.name for r in existing_rules):
        raise HTTPException(400, f"Rule '{rule.name}' already exists")

    await _store_rules_config(db, profile, gen.add_rule_to_config(profile.config_content, rule, _profile_options(profile)))
    existing_rules.append(rule)
    await db.commit()

    bg.add_task(_bg_sync_profile, profile_id)
    return {"success": True, "rules": [_serialize_rule(r) for r in existing_rules]}


@router.put("/{profile_id}/rules/{rule_name}")
async def update_rule(profile_id: int, rule_name: str, data: RuleData, bg: BackgroundTasks, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    profile = await _get_profile(profile_id, db)
    gen = get_config_generator()

    rule = _rule_from_data(data)
    ok, msg = gen.validate_rule(rule)
    if not ok:
        raise HTTPException(400, msg)

    existing_rules = gen.parse_rules_from_config(profile.config_content)
    idx = next((i for i, r in enumerate(existing_rules) if r.name == rule_name), None)
    if idx is None:
        raise HTTPException(404, f"Rule '{rule_name}' not found")

    options = _profile_options(profile)
    try:
        new_config = gen.replace_rule_in_config(profile.config_content, existing_rules[idx], rule, options, options)
    except RuleBlockNotFoundError as e:
        raise HTTPException(409, str(e))
    await _store_rules_config(db, profile, new_config)
    existing_rules[idx] = rule
    await db.commit()

    bg.add_task(_bg_sync_profile, profile_id)
    return {"success": True, "rules": [_serialize_rule(r) for r in existing_rules]}


@router.delete("/{profile_id}/rules/{rule_name}")
async def delete_rule(profile_id: int, rule_name: str, bg: BackgroundTasks, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    profile = await _get_profile(profile_id, db)
    gen = get_config_generator()

    existing_rules = gen.parse_rules_from_config(profile.config_content)
    removed = next((r for r in existing_rules if r.name == rule_name), None)
    if removed is None:
        raise HTTPException(404, f"Rule '{rule_name}' not found")

    try:
        new_config = gen.remove_rule_from_config(profile.config_content, removed)
    except RuleBlockNotFoundError as e:
        raise HTTPException(409, str(e))
    await _store_rules_config(db, profile, new_config)
    new_rules = [r for r in existing_rules if r is not removed]
    await db.commit()

    bg.add_task(_bg_sync_profile, profile_id)
    return {"success": True, "rules": [_serialize_rule(r) for r in new_rules]}


# ==================== Server Metrics ====================

@router.get("/{profile_id}/servers-status")
async def get_servers_status(profile_id: int, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    await _get_profile(profile_id, db)

    result = await db.execute(
        select(Server)
        .where(Server.active_haproxy_profile_id == profile_id)
        .order_by(Server.name)
    )
    servers = list(result.scalars().all())
    if not servers:
        return []

    server_ids = [s.id for s in servers]

    interval_row = await db.execute(
        select(PanelSettings.value).where(PanelSettings.key == "metrics_collect_interval")
    )
    interval_val = interval_row.scalar_one_or_none()
    collect_interval = int(interval_val) if interval_val else 10
    online_threshold = max(90, collect_interval * 3 + 30)

    cache_result = await db.execute(
        select(ServerCache).where(ServerCache.server_id.in_(server_ids))
    )
    cache_map = {c.server_id: c for c in cache_result.scalars().all()}

    # Последний снапшот метрик для каждого сервера (содержит скорость сети)
    latest_snapshots_sub = (
        select(
            MetricsSnapshot.server_id,
            func.max(MetricsSnapshot.id).label("max_id"),
        )
        .where(MetricsSnapshot.server_id.in_(server_ids))
        .group_by(MetricsSnapshot.server_id)
        .subquery()
    )
    snap_result = await db.execute(
        select(MetricsSnapshot)
        .join(latest_snapshots_sub, and_(
            MetricsSnapshot.server_id == latest_snapshots_sub.c.server_id,
            MetricsSnapshot.id == latest_snapshots_sub.c.max_id,
        ))
    )
    snap_map = {snap.server_id: snap for snap in snap_result.scalars().all()}

    latest = get_latest_metrics()
    items = []
    for s in servers:
        metrics = None
        haproxy_running = None

        snap = snap_map.get(s.id)
        m = latest.get(s.id)
        if m:
            try:
                cpu_data = m.get("cpu", {})
                mem_data = m.get("memory", {}).get("ram", {})
                metrics = {
                    "cpu": cpu_data.get("usage_percent"),
                    "ram": mem_data.get("percent"),
                    "net_rx": snap.net_rx_bytes_per_sec if snap else None,
                    "net_tx": snap.net_tx_bytes_per_sec if snap else None,
                    "la1": cpu_data.get("load_avg_1"),
                    "cores": cpu_data.get("cores_logical"),
                }
            except AttributeError:
                pass

        cache = cache_map.get(s.id)
        if cache and cache.last_haproxy_data:
            try:
                hdata = json.loads(cache.last_haproxy_data)
                status = hdata.get("status", {})
                haproxy_running = status.get("running")
            except (json.JSONDecodeError, AttributeError):
                pass

        addresses = server_addresses(s)
        items.append({
            "server_id": s.id,
            "server_name": s.name,
            "server_url": s.url,
            "online": is_server_online(s, online_threshold),
            "sync_status": s.haproxy_sync_status,
            "config_hash": s.haproxy_config_hash,
            "last_sync_at": s.haproxy_last_sync_at.isoformat() if s.haproxy_last_sync_at else None,
            "haproxy_running": haproxy_running,
            "metrics": metrics,
            "listen_ips": list(addresses.listen),
            "source_ips": list(addresses.source),
            "public_addresses": nat_public_addresses(m),
            "addresses_supported": _addresses_supported(s),
            "addresses_min_node_version": MIN_NODE_VERSION_HAPROXY_ADDRESSES,
        })

    return items


# ==================== Helpers ====================

async def _get_profile(profile_id: int, db: AsyncSession) -> HAProxyConfigProfile:
    result = await db.execute(
        select(HAProxyConfigProfile).where(HAProxyConfigProfile.id == profile_id)
    )
    profile = result.scalar_one_or_none()
    if not profile:
        raise HTTPException(404, "Profile not found")
    return profile


async def _store_rules_config(db: AsyncSession, profile: HAProxyConfigProfile, new_config: str) -> None:
    """Правка через форму оставляет в конфиге ручные строки, поэтому итог
    проверяется тем же `haproxy -c`, что и сырой конфиг."""
    valid, message = await validate_config(new_config)
    if not valid:
        raise HTTPException(400, f"Конфиг не прошёл проверку HAProxy: {message}")
    profile.config_content = new_config
    await mark_outdated_pending(db, profile)


def _profile_options(profile: HAProxyConfigProfile) -> ProfileOptions:
    try:
        data = json.loads(profile.options) if profile.options else None
    except (json.JSONDecodeError, TypeError):
        data = None
    return ProfileOptions.from_dict(data)
