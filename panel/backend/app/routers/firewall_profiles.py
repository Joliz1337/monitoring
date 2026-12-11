"""Firewall (UFW) profiles — CRUD, привязка серверов, массовая синхронизация."""

import asyncio
import json
import logging
import time
from typing import Optional, Literal

from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, update, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import verify_auth
from app.database import async_session_maker, get_db
from app.models import FirewallProfile, FirewallSyncLog, Server
from app.routers.rollouts import profile_rollout_state, start_profile_rollout
from app.services.firewall_profile_sync import compute_rules_hash, sync_profile_to_servers
from app.services.firewall_proxy_guard import NODE_API_DEFAULT_PORT
from app.services.net_utils import PanelIpSource, panel_ip_info
from app.services.profile_rollouts import NO_PROGRESS, RolloutProgress

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/firewall-profiles", tags=["firewall-profiles"])

ROLLOUT_KIND = "firewall"


# ==================== Schemas ====================

class FirewallRuleData(BaseModel):
    port: int = Field(..., ge=1, le=65535)
    protocol: Literal["tcp", "udp", "any"] = "tcp"
    action: Literal["allow", "deny"] = "allow"
    from_ip: Optional[str] = None
    direction: Literal["in", "out"] = "in"
    comment: Optional[str] = ""

    @field_validator("from_ip", mode="before")
    @classmethod
    def _empty_to_none(cls, v):
        if v in ("", "any", "anywhere", "Anywhere"):
            return None
        return v


DefaultPolicy = Literal["allow", "deny", "reject"]


class ProfileCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: Optional[str] = None
    rules: Optional[list[FirewallRuleData]] = None  # None => DEFAULT_RULES
    default_incoming: DefaultPolicy = "deny"
    default_outgoing: DefaultPolicy = "allow"


class ProfileUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    description: Optional[str] = None
    rules: Optional[list[FirewallRuleData]] = None
    default_incoming: Optional[DefaultPolicy] = None
    default_outgoing: Optional[DefaultPolicy] = None
    force_apply: Optional[bool] = None


class ReorderRequest(BaseModel):
    profile_ids: list[int]


class CloneRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)


MAX_BULK_RULES = 200


class BulkRulesAdd(BaseModel):
    rules: list[FirewallRuleData] = Field(..., min_length=1, max_length=MAX_BULK_RULES)


class BulkRuleDelete(BaseModel):
    indexes: list[int] = Field(..., min_length=1)


class BulkRulePatch(BaseModel):
    """Частичное изменение правил: применяются только явно переданные поля
    (различаем «не менять» и «сбросить» через model_fields_set)."""
    protocol: Optional[Literal["tcp", "udp", "any"]] = None
    action: Optional[Literal["allow", "deny"]] = None
    direction: Optional[Literal["in", "out"]] = None
    from_ip: Optional[str] = None
    comment: Optional[str] = None

    @field_validator("from_ip", mode="before")
    @classmethod
    def _empty_to_none(cls, v):
        if v in ("", "any", "anywhere", "Anywhere"):
            return None
        return v


class BulkRuleUpdate(BaseModel):
    indexes: list[int] = Field(..., min_length=1)
    patch: BulkRulePatch


class BulkServerIds(BaseModel):
    server_ids: list[int] = Field(..., min_length=1)


class SyncRequest(BaseModel):
    server_ids: Optional[list[int]] = None


# ==================== Helpers ====================

NODE_API_PORT = NODE_API_DEFAULT_PORT
SSH_DEFAULT_PORT = 22

DEFAULT_RULES: list[dict] = [
    {"port": NODE_API_PORT, "protocol": "tcp", "action": "allow",
     "from_ip": None, "direction": "in", "comment": "Monitoring node API"},
    {"port": SSH_DEFAULT_PORT, "protocol": "tcp", "action": "allow",
     "from_ip": None, "direction": "in", "comment": "SSH"},
]


async def build_default_rules() -> list[dict]:
    """Правила нового профиля: API ноды открыт только адресу панели.

    Подставляется только адрес, который назвал внешний сервис, — его и видят ноды.
    Адрес интерфейса за NAT и A-запись домена за Cloudflare могут оказаться чужими,
    а такое правило при раскатке отрезало бы ноды от панели. Поэтому без ответа
    сервиса правило остаётся «откуда угодно».
    """
    found = await panel_ip_info()
    panel_ip = found.ip if found and found.source is PanelIpSource.EXTERNAL else None
    return [
        {**rule, "from_ip": panel_ip} if rule["port"] == NODE_API_PORT and panel_ip else dict(rule)
        for rule in DEFAULT_RULES
    ]


def _serialize_rules(profile: FirewallProfile) -> list[dict]:
    try:
        rules = json.loads(profile.rules_json) if profile.rules_json else []
        return rules if isinstance(rules, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _rule_identity(rule: dict) -> tuple:
    """Каноничный ключ правила для сравнения дубликатов (как минимум по порту,
    плюс протокол, действие, источник, направление). Комментарий не учитывается."""
    from_ip = (rule.get("from_ip") or "").strip().lower() or None
    return (
        int(rule.get("port", 0)),
        (rule.get("protocol") or "tcp").lower(),
        (rule.get("action") or "allow").lower(),
        from_ip,
        (rule.get("direction") or "in").lower(),
    )


def _has_port_allow(rules: list[dict], default_in: str, port: int) -> bool:
    if (default_in or "deny").lower() == "allow":
        return True
    for r in rules:
        if (
            int(r.get("port", 0)) == port
            and (r.get("protocol") or "tcp").lower() in ("tcp", "any")
            and (r.get("action") or "").lower() == "allow"
            and (r.get("direction") or "in").lower() == "in"
        ):
            return True
    return False


def _has_node_port_allow(rules: list[dict], default_in: str) -> bool:
    """Гарантирует, что панель не потеряет связь с нодой после применения."""
    return _has_port_allow(rules, default_in, NODE_API_PORT)


def _effective_ssh_port(sshd_port: Optional[int], ssh_port: Optional[int]) -> int:
    """SSH-порт сервера: фактический sshd с ноды (кэш) → креды доставки образа → 22."""
    return sshd_port or ssh_port or SSH_DEFAULT_PORT


async def _linked_ssh_ports(profile_id: int, db: AsyncSession) -> list[int]:
    result = await db.execute(
        select(Server.sshd_port, Server.ssh_port)
        .where(Server.active_firewall_profile_id == profile_id)
    )
    return [_effective_ssh_port(sshd, ssh) for sshd, ssh in result.fetchall()]


# Пока порт sshd сервера не закэширован, проверка падает на фолбэк 22 и на
# нестандартных портах ложно горит. Поэтому при просмотре профилей панель сама
# фоном спрашивает порт у нод без кэша; повтор по офлайн-нодам — с троттлингом.
SSHD_PROBE_RETRY_SECONDS = 600
SSHD_PROBE_CONCURRENCY = 10

_sshd_probe_attempts: dict[int, float] = {}


def _servers_due_for_sshd_probe(rows: list[tuple[int, Optional[int]]]) -> list[int]:
    """(server_id, sshd_port) → id серверов без кэша, которые пора опросить."""
    now = time.monotonic()
    due = []
    for server_id, sshd_port in rows:
        if sshd_port is not None:
            continue
        # Сентинел None, не 0.0: monotonic на свежезагруженной машине близок к нулю,
        # и «now - 0 < интервал» глушил бы первый опрос все 10 минут после старта
        last_attempt = _sshd_probe_attempts.get(server_id)
        if last_attempt is not None and now - last_attempt < SSHD_PROBE_RETRY_SECONDS:
            continue
        _sshd_probe_attempts[server_id] = now
        due.append(server_id)
    return due


async def _bg_probe_sshd_ports(server_ids: list[int]) -> None:
    """Фоново узнаёт у нод фактический порт sshd и кэширует его. Best-effort:
    офлайн-нода, старая нода или закрытый раздел SSH просто пропускаются."""
    # Ленивый импорт — как в deploy_job_manager, чтобы не связывать роутеры на уровне модулей
    from app.routers.ssh_security import _cache_sshd_port, _valid_port
    from app.services.ssh_manager import proxy_to_node

    async with async_session_maker() as db:
        result = await db.execute(select(Server).where(Server.id.in_(server_ids)))
        servers = list(result.scalars().all())

    sem = asyncio.Semaphore(SSHD_PROBE_CONCURRENCY)

    async def probe(server: Server) -> None:
        async with sem:
            try:
                status = await proxy_to_node(server, "GET", "/api/ssh/status", timeout=15.0)
            except Exception:  # noqa: BLE001 — недоступность любой природы = попробуем позже
                return
        if isinstance(status, dict):
            await _cache_sshd_port(server.id, _valid_port(status.get("sshd_port")))

    await asyncio.gather(*(probe(s) for s in servers))


async def _get_profile(profile_id: int, db: AsyncSession) -> FirewallProfile:
    result = await db.execute(
        select(FirewallProfile).where(FirewallProfile.id == profile_id)
    )
    profile = result.scalar_one_or_none()
    if not profile:
        raise HTTPException(404, "Firewall profile not found")
    return profile


def _profile_to_dict(
    profile: FirewallProfile,
    *,
    linked: int = 0,
    synced: int = 0,
    ssh_ports: Optional[list[int]] = None,
) -> dict:
    rules = _serialize_rules(profile)
    # Профиль без allow на SSH отрезает администратора от сервера: применение идёт
    # как `ufw --force reset` → default deny → правила → enable, все команды успешны,
    # а нода остаётся на связи через 9100 — панель сбой не заметит. Проверка идёт по
    # фактическим SSH-портам привязанных серверов (_effective_ssh_port), для профиля
    # без серверов — по 22. Это предупреждение, а не запрет.
    ports = sorted(set(ssh_ports)) if ssh_ports else [SSH_DEFAULT_PORT]
    blocked = [p for p in ports if not _has_port_allow(rules, profile.default_incoming, p)]
    return {
        "id": profile.id,
        "name": profile.name,
        "description": profile.description,
        "rules": rules,
        "default_incoming": profile.default_incoming,
        "default_outgoing": profile.default_outgoing,
        "force_apply": bool(profile.force_apply),
        "position": profile.position,
        "linked_servers_count": linked,
        "synced_servers_count": synced,
        "node_port_allowed": _has_node_port_allow(rules, profile.default_incoming),
        "node_api_port": NODE_API_PORT,
        "ssh_port_allowed": not blocked,
        "ssh_ports": ports,
        "ssh_ports_blocked": blocked,
        "ssh_default_port": SSH_DEFAULT_PORT,
        "created_at": profile.created_at.isoformat() if profile.created_at else None,
        "updated_at": profile.updated_at.isoformat() if profile.updated_at else None,
    }


async def _mark_servers_pending(profile: FirewallProfile, db: AsyncSession) -> None:
    """После изменения правил помечает привязанные серверы с устаревшим хэшем как pending."""
    new_hash = compute_rules_hash(
        profile.rules_json, profile.default_incoming, profile.default_outgoing
    )
    await db.execute(
        update(Server)
        .where(
            Server.active_firewall_profile_id == profile.id,
            Server.firewall_rules_hash != new_hash,
        )
        .values(firewall_sync_status="pending")
    )


async def _roll_out_profile(
    profile_id: int,
    server_ids: list[int] | None = None,
    progress: RolloutProgress = NO_PROGRESS,
) -> None:
    """Раскатка в собственной сессии БД: сессия запроса, запустившего её, к этому
    времени уже закрыта."""
    async with async_session_maker() as db:
        profile = await db.get(FirewallProfile, profile_id)
        if profile:
            await sync_profile_to_servers(profile, db, server_ids=server_ids, progress=progress)


async def _bg_sync_profile(profile_id: int, server_ids: list[int] | None = None):
    """Фоновая синхронизация профиля. Без server_ids — на все привязанные серверы,
    с ними — только на указанные (привязка одного сервера не трогает остальные:
    apply на ноде идёт через `ufw --force reset`, то есть не бесплатен)."""
    try:
        await _roll_out_profile(profile_id, server_ids)
    except Exception as e:
        logger.error("Background firewall sync failed for profile %s: %s", profile_id, e)


# ==================== Available servers (до /{profile_id}) ====================

@router.get("/available-servers")
async def get_available_servers(db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    result = await db.execute(
        select(Server.id, Server.name, Server.url,
               Server.active_firewall_profile_id, Server.firewall_sync_status,
               Server.folder)
        .order_by(Server.name)
    )
    return [
        {
            "id": row[0],
            "name": row[1],
            "url": row[2],
            "active_profile_id": row[3],
            "sync_status": row[4],
            "folder": row[5],
        }
        for row in result.fetchall()
    ]


# ==================== CRUD ====================

@router.get("/")
async def list_profiles(bg: BackgroundTasks, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    result = await db.execute(
        select(FirewallProfile).order_by(FirewallProfile.position, FirewallProfile.id)
    )
    profiles = list(result.scalars().all())

    profile_ids = [p.id for p in profiles]
    counts: dict[int, dict] = {pid: {"total": 0, "synced": 0} for pid in profile_ids}
    ssh_ports: dict[int, list[int]] = {pid: [] for pid in profile_ids}
    server_rows: list[tuple[int, Optional[int]]] = []

    if profile_ids:
        srv_result = await db.execute(
            select(
                Server.id,
                Server.active_firewall_profile_id,
                Server.firewall_sync_status,
                Server.sshd_port,
                Server.ssh_port,
            ).where(Server.active_firewall_profile_id.in_(profile_ids))
        )
        for srv_id, prof_id, sync_st, sshd, ssh in srv_result.fetchall():
            counts[prof_id]["total"] += 1
            if sync_st == "synced":
                counts[prof_id]["synced"] += 1
            ssh_ports[prof_id].append(_effective_ssh_port(sshd, ssh))
            server_rows.append((srv_id, sshd))

    probe_ids = _servers_due_for_sshd_probe(server_rows)
    if probe_ids:
        bg.add_task(_bg_probe_sshd_ports, probe_ids)

    return [
        _profile_to_dict(
            p,
            linked=counts[p.id]["total"],
            synced=counts[p.id]["synced"],
            ssh_ports=ssh_ports[p.id],
        )
        for p in profiles
    ]


@router.post("/")
async def create_profile(data: ProfileCreate, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    existing = await db.execute(
        select(FirewallProfile).where(FirewallProfile.name == data.name)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(400, f"Profile '{data.name}' already exists")

    max_pos = await db.execute(select(func.max(FirewallProfile.position)))
    position = (max_pos.scalar() or 0) + 1

    if data.rules is None:
        rules = await build_default_rules()
    else:
        rules = [r.model_dump() for r in data.rules]

    profile = FirewallProfile(
        name=data.name,
        description=data.description,
        rules_json=json.dumps(rules),
        default_incoming=data.default_incoming,
        default_outgoing=data.default_outgoing,
        position=position,
    )
    db.add(profile)
    await db.commit()
    await db.refresh(profile)

    return _profile_to_dict(profile)


@router.get("/{profile_id}")
async def get_profile(
    profile_id: int,
    bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    profile = await _get_profile(profile_id, db)

    result = await db.execute(
        select(Server).where(Server.active_firewall_profile_id == profile_id).order_by(Server.name)
    )
    servers = list(result.scalars().all())

    probe_ids = _servers_due_for_sshd_probe([(s.id, s.sshd_port) for s in servers])
    if probe_ids:
        bg.add_task(_bg_probe_sshd_ports, probe_ids)

    rules_hash = compute_rules_hash(
        profile.rules_json, profile.default_incoming, profile.default_outgoing
    )

    data = _profile_to_dict(
        profile,
        ssh_ports=[_effective_ssh_port(s.sshd_port, s.ssh_port) for s in servers],
    )
    data["rules_hash"] = rules_hash
    data["servers"] = [
        {
            "server_id": s.id,
            "server_name": s.name,
            "server_url": s.url,
            "ssh_port": _effective_ssh_port(s.sshd_port, s.ssh_port),
            "sync_status": s.firewall_sync_status,
            "rules_hash": s.firewall_rules_hash,
            "is_synced": s.firewall_rules_hash == rules_hash,
            "last_sync_at": s.firewall_last_sync_at.isoformat() if s.firewall_last_sync_at else None,
        }
        for s in servers
    ]
    return data


@router.put("/{profile_id}")
async def update_profile(
    profile_id: int,
    data: ProfileUpdate,
    bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    profile = await _get_profile(profile_id, db)
    rules_changed = False

    if data.name is not None and data.name != profile.name:
        dup = await db.execute(
            select(FirewallProfile).where(
                FirewallProfile.name == data.name,
                FirewallProfile.id != profile_id,
            )
        )
        if dup.scalar_one_or_none():
            raise HTTPException(400, f"Profile '{data.name}' already exists")
        profile.name = data.name

    if data.description is not None:
        profile.description = data.description
    if data.default_incoming is not None:
        profile.default_incoming = data.default_incoming
        rules_changed = True
    if data.default_outgoing is not None:
        profile.default_outgoing = data.default_outgoing
        rules_changed = True
    if data.rules is not None:
        profile.rules_json = json.dumps([r.model_dump() for r in data.rules])
        rules_changed = True
    # Правил не меняет, раскатку не запускает: `ufw reset` на нодах ради галочки не нужен
    if data.force_apply is not None:
        profile.force_apply = data.force_apply

    if rules_changed:
        await _mark_servers_pending(profile, db)

    await db.commit()
    await db.refresh(profile)

    if rules_changed:
        bg.add_task(_bg_sync_profile, profile_id)

    return _profile_to_dict(profile, ssh_ports=await _linked_ssh_ports(profile_id, db))


@router.post("/{profile_id}/clone")
async def clone_profile(
    profile_id: int,
    data: CloneRequest,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Скопировать профиль: правила, политики и «Принудительно» идентичны, имя новое."""
    source = await _get_profile(profile_id, db)

    base_name = (data.name or "").strip() or f"{source.name} (копия)"
    new_name = base_name
    suffix = 2
    while True:
        existing = await db.execute(
            select(FirewallProfile).where(FirewallProfile.name == new_name)
        )
        if existing.scalar_one_or_none() is None:
            break
        new_name = f"{base_name} ({suffix})"
        suffix += 1
        if suffix > 100:
            raise HTTPException(400, "Could not generate unique name")

    max_pos = await db.execute(select(func.max(FirewallProfile.position)))
    position = (max_pos.scalar() or 0) + 1

    clone = FirewallProfile(
        name=new_name,
        description=source.description,
        rules_json=source.rules_json,
        default_incoming=source.default_incoming,
        default_outgoing=source.default_outgoing,
        force_apply=bool(source.force_apply),
        position=position,
    )
    db.add(clone)
    await db.commit()
    await db.refresh(clone)

    return _profile_to_dict(clone)


@router.delete("/{profile_id}")
async def delete_profile(profile_id: int, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    profile = await _get_profile(profile_id, db)

    await db.execute(
        update(Server)
        .where(Server.active_firewall_profile_id == profile_id)
        .values(
            active_firewall_profile_id=None,
            firewall_sync_status=None,
        )
    )
    await db.delete(profile)
    await db.commit()
    return {"success": True}


# ==================== Rules CRUD ====================

@router.post("/{profile_id}/rules")
async def add_rule(
    profile_id: int,
    rule: FirewallRuleData,
    bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    profile = await _get_profile(profile_id, db)
    rules = _serialize_rules(profile)

    new_rule = rule.model_dump()
    if any(_rule_identity(r) == _rule_identity(new_rule) for r in rules):
        raise HTTPException(409, "Такое правило уже есть в профиле")

    rules.append(new_rule)
    profile.rules_json = json.dumps(rules)

    await _mark_servers_pending(profile, db)
    await db.commit()

    bg.add_task(_bg_sync_profile, profile_id)
    return {"success": True, "rules": rules}


@router.put("/{profile_id}/rules/{rule_index}")
async def update_rule(
    profile_id: int,
    rule_index: int,
    rule: FirewallRuleData,
    bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    profile = await _get_profile(profile_id, db)
    rules = _serialize_rules(profile)
    if not 0 <= rule_index < len(rules):
        raise HTTPException(404, "Rule index out of range")

    new_rule = rule.model_dump()
    new_key = _rule_identity(new_rule)
    if any(i != rule_index and _rule_identity(r) == new_key for i, r in enumerate(rules)):
        raise HTTPException(409, "Такое правило уже есть в профиле")

    rules[rule_index] = new_rule
    profile.rules_json = json.dumps(rules)

    await _mark_servers_pending(profile, db)
    await db.commit()

    bg.add_task(_bg_sync_profile, profile_id)
    return {"success": True, "rules": rules}


@router.delete("/{profile_id}/rules/{rule_index}")
async def delete_rule(
    profile_id: int,
    rule_index: int,
    bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    profile = await _get_profile(profile_id, db)
    rules = _serialize_rules(profile)
    if not 0 <= rule_index < len(rules):
        raise HTTPException(404, "Rule index out of range")

    rules.pop(rule_index)
    profile.rules_json = json.dumps(rules)

    await _mark_servers_pending(profile, db)
    await db.commit()

    bg.add_task(_bg_sync_profile, profile_id)
    return {"success": True, "rules": rules}


# ==================== Rules bulk ====================

@router.post("/{profile_id}/rules/bulk")
async def add_rules_bulk(
    profile_id: int,
    data: BulkRulesAdd,
    bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Пакетное добавление правил: дубликаты пропускаются, раскатка одна на весь пакет."""
    profile = await _get_profile(profile_id, db)
    rules = _serialize_rules(profile)

    existing_keys = {_rule_identity(r) for r in rules}
    added = 0
    skipped = 0
    for rule in data.rules:
        new_rule = rule.model_dump()
        key = _rule_identity(new_rule)
        if key in existing_keys:
            skipped += 1
            continue
        existing_keys.add(key)
        rules.append(new_rule)
        added += 1

    if added:
        profile.rules_json = json.dumps(rules)
        await _mark_servers_pending(profile, db)
        await db.commit()
        bg.add_task(_bg_sync_profile, profile_id)

    return {"success": True, "added": added, "skipped": skipped, "rules": rules}


@router.post("/{profile_id}/rules/bulk-update")
async def update_rules_bulk(
    profile_id: int,
    data: BulkRuleUpdate,
    bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    profile = await _get_profile(profile_id, db)
    rules = _serialize_rules(profile)

    indexes = set(data.indexes)
    if any(not 0 <= i < len(rules) for i in indexes):
        raise HTTPException(404, "Rule index out of range")

    patch = {
        k: v for k, v in data.patch.model_dump().items()
        if k in data.patch.model_fields_set
    }
    if not patch:
        raise HTTPException(400, "Не указано ни одного изменения")

    for i in indexes:
        rules[i] = {**rules[i], **patch}

    keys = [_rule_identity(r) for r in rules]
    if len(set(keys)) != len(keys):
        raise HTTPException(409, "После изменения в профиле появились бы одинаковые правила")

    profile.rules_json = json.dumps(rules)
    await _mark_servers_pending(profile, db)
    await db.commit()

    bg.add_task(_bg_sync_profile, profile_id)
    return {"success": True, "rules": rules}


@router.post("/{profile_id}/rules/bulk-delete")
async def delete_rules_bulk(
    profile_id: int,
    data: BulkRuleDelete,
    bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    profile = await _get_profile(profile_id, db)
    rules = _serialize_rules(profile)

    indexes = set(data.indexes)
    if any(not 0 <= i < len(rules) for i in indexes):
        raise HTTPException(404, "Rule index out of range")

    rules = [r for i, r in enumerate(rules) if i not in indexes]
    profile.rules_json = json.dumps(rules)
    await _mark_servers_pending(profile, db)
    await db.commit()

    bg.add_task(_bg_sync_profile, profile_id)
    return {"success": True, "rules": rules}


# ==================== Server bindings ====================

# Bulk-маршруты объявлены раньше /{profile_id}/servers/{server_id},
# иначе «bulk-link» пытался бы распарситься как server_id

@router.post("/{profile_id}/servers/bulk-link")
async def link_servers_bulk(
    profile_id: int,
    data: BulkServerIds,
    bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    await _get_profile(profile_id, db)

    result = await db.execute(select(Server.id).where(Server.id.in_(data.server_ids)))
    found_ids = [row[0] for row in result.fetchall()]
    if not found_ids:
        raise HTTPException(404, "Servers not found")

    await db.execute(
        update(Server)
        .where(Server.id.in_(found_ids))
        .values(active_firewall_profile_id=profile_id, firewall_sync_status="pending")
    )
    await db.commit()

    bg.add_task(_bg_sync_profile, profile_id, server_ids=found_ids)
    return {"success": True, "linked": len(found_ids)}


@router.post("/{profile_id}/servers/bulk-unlink")
async def unlink_servers_bulk(
    profile_id: int,
    data: BulkServerIds,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    await _get_profile(profile_id, db)

    result = await db.execute(
        update(Server)
        .where(
            Server.id.in_(data.server_ids),
            Server.active_firewall_profile_id == profile_id,
        )
        .values(
            active_firewall_profile_id=None,
            firewall_sync_status=None,
            firewall_rules_hash=None,
            firewall_last_sync_at=None,
        )
    )
    await db.commit()
    return {"success": True, "unlinked": result.rowcount}


@router.post("/{profile_id}/servers/{server_id}")
async def link_server(
    profile_id: int,
    server_id: int,
    bg: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    await _get_profile(profile_id, db)

    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(404, "Server not found")

    server.active_firewall_profile_id = profile_id
    server.firewall_sync_status = "pending"
    await db.commit()

    bg.add_task(_bg_sync_profile, profile_id, server_ids=[server_id])
    return {"success": True}


@router.delete("/{profile_id}/servers/{server_id}")
async def unlink_server(profile_id: int, server_id: int, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(404, "Server not found")

    server.active_firewall_profile_id = None
    server.firewall_sync_status = None
    server.firewall_rules_hash = None
    server.firewall_last_sync_at = None
    await db.commit()
    return {"success": True}


# ==================== Sync ====================

@router.post("/{profile_id}/sync", status_code=202)
async def sync_all(
    profile_id: int,
    data: Optional[SyncRequest] = None,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Запускает раскатку фоновым заданием и сразу отдаёт его состояние; ход — GET того же пути.
    Без тела — все привязанные серверы, с server_ids — только выбранные."""
    await _get_profile(profile_id, db)
    server_ids = data.server_ids if data and data.server_ids else None
    return start_profile_rollout(
        ROLLOUT_KIND, profile_id,
        lambda progress: _roll_out_profile(profile_id, server_ids, progress),
    )


@router.get("/{profile_id}/sync")
async def sync_state(profile_id: int, _=Depends(verify_auth)):
    return profile_rollout_state(ROLLOUT_KIND, profile_id)


@router.post("/{profile_id}/sync/{server_id}")
async def sync_one(
    profile_id: int,
    server_id: int,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    profile = await _get_profile(profile_id, db)
    results = await sync_profile_to_servers(profile, db, server_ids=[server_id])
    if not results:
        raise HTTPException(404, "Server not linked to this profile or inactive")
    r = results[0]
    return {
        "server_id": r.server_id,
        "server_name": r.server_name,
        "success": r.success,
        "message": r.message,
        "rolled_back": r.rolled_back,
        "queued": r.queued,
    }


# ==================== Sync log ====================

@router.get("/{profile_id}/log")
async def get_sync_log(profile_id: int, limit: int = 50, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    await _get_profile(profile_id, db)

    result = await db.execute(
        select(FirewallSyncLog)
        .where(FirewallSyncLog.profile_id == profile_id)
        .order_by(FirewallSyncLog.created_at.desc())
        .limit(limit)
    )
    logs = list(result.scalars().all())

    server_ids = list({l.server_id for l in logs})
    server_names: dict[int, str] = {}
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
            "rules_hash": l.rules_hash,
            "created_at": l.created_at.isoformat() if l.created_at else None,
        }
        for l in logs
    ]
