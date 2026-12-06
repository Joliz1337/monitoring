from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, IPvAnyAddress, field_validator
from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import verify_auth
from app.database import get_db
from app.models import TorrentBlockerBan, TorrentBlockerSettings
from app.services.torrent_ban_scope import (
    MIN_NODE_VERSION_PORT_BAN,
    FolderRules,
    ServerMode,
    ServerRule,
    ServerRules,
    dump_folder_rules,
    dump_server_rules,
    folder_rules_to_list,
    normalize_port_specs,
    parse_folder_rules,
    parse_mode,
    parse_server_rules,
    port_ban_unsupported_server_ids,
    server_rules_to_list,
)
from app.services.torrent_blocker import get_torrent_blocker_service
from app.services.torrent_dest_ban import (
    MAX_HOLD_DAYS,
    MIN_NODE_VERSION_DEST_BAN,
    dest_ban_unsupported_server_ids,
)
from app.services.torrent_dest_ban_sender import get_dest_ban_sender

router = APIRouter(prefix="/torrent-blocker", tags=["torrent-blocker"])

MAX_LISTED_SERVERS = 5000
MAX_PORT_SPECS = 500
FOLDER_NAME_MAX_LENGTH = 200  # Server.folder


class _PortsRule(BaseModel):
    ports: list[str] = Field(default_factory=list, max_length=MAX_PORT_SPECS)

    @field_validator("ports")
    @classmethod
    def _normalize_ports(cls, value: list[str]) -> list[str]:
        return normalize_port_specs(value)


class ServerBanRule(_PortsRule):
    id: int
    override: bool = False


class FolderBanRule(_PortsRule):
    name: str = Field(..., min_length=1, max_length=FOLDER_NAME_MAX_LENGTH)


def _server_rules_from_request(rules: list[ServerBanRule]) -> ServerRules:
    return {rule.id: ServerRule(tuple(rule.ports), rule.override) for rule in rules}


def _folder_rules_from_request(rules: list[FolderBanRule]) -> FolderRules:
    return {rule.name: tuple(rule.ports) for rule in rules if rule.ports}


class UpdateSettings(BaseModel):
    enabled: Optional[bool] = None
    poll_interval_minutes: Optional[int] = Field(None, ge=1, le=60)
    ban_duration_minutes: Optional[int] = Field(None, ge=1, le=43200)
    server_mode: Optional[ServerMode] = None
    excluded_servers: Optional[list[ServerBanRule]] = Field(None, max_length=MAX_LISTED_SERVERS)
    included_servers: Optional[list[ServerBanRule]] = Field(None, max_length=MAX_LISTED_SERVERS)
    excluded_folders: Optional[list[FolderBanRule]] = Field(None, max_length=MAX_LISTED_SERVERS)
    included_folders: Optional[list[FolderBanRule]] = Field(None, max_length=MAX_LISTED_SERVERS)
    dest_ban_enabled: Optional[bool] = None
    dest_ban_days: Optional[int] = Field(None, ge=0, le=MAX_HOLD_DAYS)
    folder_auto_add: Optional[bool] = None
    webhook_enabled: Optional[bool] = None
    webhook_url: Optional[str] = Field(None, max_length=2000)
    webhook_secret: Optional[str] = Field(None, max_length=500)
    webhook_delay_seconds: Optional[int] = Field(None, ge=0, le=1800)

    @field_validator("webhook_url")
    @classmethod
    def _require_https(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        if value and not value.startswith("https://"):
            raise ValueError("webhook_url must use https://")
        return value


def _settings_to_dict(s: TorrentBlockerSettings) -> dict:
    return {
        "enabled": s.enabled,
        "poll_interval_minutes": s.poll_interval_minutes,
        "ban_duration_minutes": s.ban_duration_minutes,
        "server_mode": parse_mode(s.server_mode).value,
        "excluded_servers": server_rules_to_list(parse_server_rules(s.excluded_servers)),
        "included_servers": server_rules_to_list(parse_server_rules(s.included_servers)),
        "excluded_folders": folder_rules_to_list(parse_folder_rules(s.excluded_folders)),
        "included_folders": folder_rules_to_list(parse_folder_rules(s.included_folders)),
        "dest_ban_enabled": bool(s.dest_ban_enabled),
        "dest_ban_days": s.dest_ban_days or 0,
        # NULL — строка настроек старше выключателя, а по умолчанию он включён
        "folder_auto_add": s.folder_auto_add is not False,
        "webhook_enabled": s.webhook_enabled,
        "webhook_url": s.webhook_url or "",
        "webhook_secret": s.webhook_secret or "",
        "webhook_delay_seconds": s.webhook_delay_seconds if s.webhook_delay_seconds is not None else 60,
    }


DEFAULTS = {
    "enabled": False,
    "poll_interval_minutes": 5,
    "ban_duration_minutes": 30,
    "server_mode": ServerMode.EXCLUDE.value,
    "excluded_servers": [],
    "included_servers": [],
    "excluded_folders": [],
    "included_folders": [],
    "dest_ban_enabled": False,
    "dest_ban_days": 0,
    "folder_auto_add": True,
    "webhook_enabled": False,
    "webhook_url": "",
    "webhook_secret": "",
    "webhook_delay_seconds": 60,
}


async def _settings_response(db: AsyncSession, settings: Optional[TorrentBlockerSettings]) -> dict:
    body = _settings_to_dict(settings) if settings else dict(DEFAULTS)
    body["port_ban_min_node_version"] = MIN_NODE_VERSION_PORT_BAN
    body["port_ban_unsupported_server_ids"] = await port_ban_unsupported_server_ids(db)
    body["dest_ban_min_node_version"] = MIN_NODE_VERSION_DEST_BAN
    body["dest_ban_unsupported_server_ids"] = await dest_ban_unsupported_server_ids(db)
    return body


@router.get("/settings")
async def get_settings(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(verify_auth),
):
    result = await db.execute(select(TorrentBlockerSettings).limit(1))
    return await _settings_response(db, result.scalar_one_or_none())


@router.put("/settings")
async def update_settings(
    body: UpdateSettings,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(verify_auth),
):
    result = await db.execute(select(TorrentBlockerSettings).limit(1))
    settings = result.scalar_one_or_none()

    if not settings:
        settings = TorrentBlockerSettings()
        db.add(settings)

    if body.enabled is not None:
        settings.enabled = body.enabled
    if body.poll_interval_minutes is not None:
        settings.poll_interval_minutes = body.poll_interval_minutes
    if body.ban_duration_minutes is not None:
        settings.ban_duration_minutes = body.ban_duration_minutes
    if body.server_mode is not None:
        settings.server_mode = body.server_mode.value
    if body.excluded_servers is not None:
        settings.excluded_servers = dump_server_rules(_server_rules_from_request(body.excluded_servers))
    if body.included_servers is not None:
        settings.included_servers = dump_server_rules(_server_rules_from_request(body.included_servers))
    if body.excluded_folders is not None:
        settings.excluded_folders = dump_folder_rules(_folder_rules_from_request(body.excluded_folders))
    if body.included_folders is not None:
        settings.included_folders = dump_folder_rules(_folder_rules_from_request(body.included_folders))
    if body.dest_ban_enabled is not None:
        settings.dest_ban_enabled = body.dest_ban_enabled
    if body.dest_ban_days is not None:
        settings.dest_ban_days = body.dest_ban_days
    if body.folder_auto_add is not None:
        settings.folder_auto_add = body.folder_auto_add
    if body.webhook_enabled is not None:
        settings.webhook_enabled = body.webhook_enabled
    if body.webhook_url is not None:
        settings.webhook_url = body.webhook_url or None
    if body.webhook_secret is not None:
        settings.webhook_secret = body.webhook_secret or None
    if body.webhook_delay_seconds is not None:
        settings.webhook_delay_seconds = body.webhook_delay_seconds

    await db.commit()
    await db.refresh(settings)
    # Режим, списки и выключатели меняют список запрещённых адресов: релеям он нужен сейчас, а не к следующему витку
    get_dest_ban_sender().schedule_sync()
    return await _settings_response(db, settings)


@router.get("/status")
async def get_status(_: dict = Depends(verify_auth)):
    service = get_torrent_blocker_service()
    return await service.get_status()


@router.post("/poll-now")
async def poll_now(_: dict = Depends(verify_auth)):
    service = get_torrent_blocker_service()
    await service.run_now()
    return {"message": "Poll cycle triggered"}


class TestWebhook(BaseModel):
    webhook_url: str = Field(..., max_length=2000)
    webhook_secret: Optional[str] = Field(None, max_length=500)


@router.post("/test-webhook")
async def test_webhook(body: TestWebhook, _: dict = Depends(verify_auth)):
    service = get_torrent_blocker_service()
    success, message = await service.send_test_webhook(body.webhook_url, body.webhook_secret)
    return {"success": success, "message": message}


@router.get("/active-bans")
async def get_active_bans(
    start: int = 0,
    size: int = 50,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(verify_auth),
):
    """Список IP, заблокированных на данный момент (бан ещё не истёк).

    IP мог баниться несколько раз — группируем по IP и берём самый поздний срок.
    """
    now = datetime.now(timezone.utc)
    expires_col = func.max(TorrentBlockerBan.expires_at).label("expires_at")
    grouped = (
        select(
            TorrentBlockerBan.ip,
            func.max(TorrentBlockerBan.banned_at).label("banned_at"),
            expires_col,
        )
        .group_by(TorrentBlockerBan.ip)
        .having(func.max(TorrentBlockerBan.expires_at) > now)
    )

    total = (await db.execute(
        select(func.count()).select_from(grouped.subquery())
    )).scalar_one() or 0

    rows = (await db.execute(
        grouped.order_by(expires_col.desc()).offset(start).limit(size)
    )).all()

    records = [
        {
            "ip": row.ip,
            "banned_at": row.banned_at.isoformat() if row.banned_at else None,
            "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        }
        for row in rows
    ]
    return {"records": records, "total": int(total)}


class UnbanRequest(BaseModel):
    ip: IPvAnyAddress


@router.post("/unban")
async def unban(body: UnbanRequest, _: dict = Depends(verify_auth)):
    return await get_torrent_blocker_service().unban(str(body.ip))


RANGE_CONFIG: dict[str, tuple[timedelta, timedelta, str]] = {
    "24h": (timedelta(hours=24), timedelta(hours=1), "hour"),
    "7d":  (timedelta(days=7),   timedelta(days=1),  "day"),
    "30d": (timedelta(days=30),  timedelta(days=1),  "day"),
}


@router.get("/stats-internal")
async def get_internal_stats(
    range_: Literal["24h", "7d", "30d"] = Query("24h", alias="range"),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(verify_auth),
):
    period, step, trunc_unit = RANGE_CONFIG[range_]
    now = datetime.now(timezone.utc)
    period_start = now - period

    active_q = select(func.count(distinct(TorrentBlockerBan.ip))).where(
        TorrentBlockerBan.expires_at > now
    )
    currently_banned = (await db.execute(active_q)).scalar_one() or 0

    bucket_col = func.date_trunc(trunc_unit, TorrentBlockerBan.banned_at, "UTC").label("bucket")
    rows = (await db.execute(
        select(bucket_col, func.count())
        .where(TorrentBlockerBan.banned_at >= period_start)
        .group_by(bucket_col)
        .order_by(bucket_col)
    )).all()

    counts: dict[datetime, int] = {}
    for bucket, cnt in rows:
        if bucket.tzinfo is None:
            bucket = bucket.replace(tzinfo=timezone.utc)
        counts[bucket] = int(cnt)

    if trunc_unit == "hour":
        anchor = now.replace(minute=0, second=0, microsecond=0)
    else:
        anchor = now.replace(hour=0, minute=0, second=0, microsecond=0)

    bucket_count = int(period / step)
    series: list[dict] = []
    total = 0
    for i in range(bucket_count - 1, -1, -1):
        ts = anchor - step * i
        cnt = counts.get(ts, 0)
        total += cnt
        series.append({"time": ts.isoformat(), "count": cnt})

    return {
        "range": range_,
        "currently_banned": int(currently_banned),
        "total_in_range": total,
        "buckets": series,
    }

