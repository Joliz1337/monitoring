import asyncio
import json
import logging
import re
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from app.auth import verify_auth
from app.config import get_settings as get_app_config
from app.database import async_session
from app.models import WildcardCertificate, ServerWildcardCertificate, Server, PanelSettings
from app.services.bulk_stream import stream_ndjson
from app.services.wildcard_ssl import (
    USE_FOR_PANEL_SETTING,
    DeployPathConflictError,
    copy_server_configs,
    get_wildcard_ssl_manager,
    get_issue_status,
    save_server_configs,
    wildcard_covers_domain,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/wildcard-ssl", tags=["wildcard-ssl"])

PEM_CERT_BLOCK = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL
)

RELOAD_CMD_PRESETS_KEY = "wildcard_reload_cmd_presets"
# Зеркало MAX_RELOAD_COMMAND_LEN ноды (node/app/services/ssl_manager.py)
MAX_RELOAD_CMD_LEN = 512


# ─── Schemas ───

class CertificateSettings(BaseModel):
    # None — оставить сохранённый токен
    cloudflare_api_token: Optional[str] = Field(None, min_length=1, max_length=500)
    email: str = Field("", max_length=255)
    auto_renew: bool
    renew_days_before: int = Field(..., ge=1, le=90)

    @field_validator("cloudflare_api_token", "email", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v


class IssueCertRequest(CertificateSettings):
    domain: str = Field(..., min_length=1, max_length=253)
    cloudflare_api_token: str = Field(..., min_length=1, max_length=500)
    # Сертификат, с которого новому скопировать серверы и настройки раскатки
    copy_servers_from: Optional[int] = None


class ServerConfigUpdate(BaseModel):
    """Поле не передано — не менять, "" — сбросить."""
    server_ids: list[int] = Field(..., min_length=1)
    enabled: Optional[bool] = None
    deploy_path: Optional[str] = Field(None, max_length=500)
    reload_cmd: Optional[str] = Field(None, max_length=MAX_RELOAD_CMD_LEN)
    fullchain_name: Optional[str] = Field(None, max_length=255)
    privkey_name: Optional[str] = Field(None, max_length=255)
    custom_path_enabled: Optional[bool] = None
    custom_fullchain_path: Optional[str] = Field(None, max_length=500)
    custom_privkey_path: Optional[str] = Field(None, max_length=500)


class CopyServersRequest(BaseModel):
    source_id: int


class DeployStreamRequest(BaseModel):
    # None — все серверы, где сертификат включён
    server_ids: Optional[list[int]] = None


class ReloadCmdPreset(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    command: str = Field(..., min_length=1, max_length=MAX_RELOAD_CMD_LEN)

    @field_validator("name", "command")
    @classmethod
    def _strip_nonempty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Значение не может быть пустым")
        return v


class ReloadCmdPresetDelete(BaseModel):
    name: str


class SettingsUpdate(BaseModel):
    use_for_panel: bool


# ─── Certificates ───

@router.get("/certificates")
async def list_certificates(_: dict = Depends(verify_auth)):
    async with async_session() as db:
        rows = (await db.execute(
            select(WildcardCertificate).order_by(WildcardCertificate.id)
        )).scalars().all()
        return {
            "certificates": [_cert_to_dict(c) for c in rows]
        }


@router.post("/certificates/issue")
async def issue_certificate(
    req: IssueCertRequest,
    background_tasks: BackgroundTasks,
    _: dict = Depends(verify_auth),
):
    status = get_issue_status()
    if status["in_progress"]:
        raise HTTPException(status_code=409, detail="Issuance already in progress")

    background_tasks.add_task(
        get_wildcard_ssl_manager().issue_certificate,
        req.domain.strip(),
        req.model_dump(exclude={"domain", "copy_servers_from"}),
        req.copy_servers_from,
    )
    return {"success": True, "message": "Certificate issuance started"}


@router.get("/issue-status")
async def issue_status(_: dict = Depends(verify_auth)):
    return get_issue_status()


@router.post("/certificates/{cert_id}/renew")
async def renew_certificate(cert_id: int, _: dict = Depends(verify_auth)):
    manager = get_wildcard_ssl_manager()
    ok, msg = await manager.renew_certificate(cert_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"success": True, "message": msg}


@router.get("/certificates/{cert_id}/pem")
async def get_certificate_pem(cert_id: int, _: dict = Depends(verify_auth)):
    """Материалы сертификата для ручного переноса в CDN и сторонние панели."""
    async with async_session() as db:
        cert = await _require_certificate(db, cert_id)
        domain = cert.domain
        base_domain = cert.base_domain
        fullchain = cert.fullchain_pem or ""
        privkey = cert.privkey_pem or ""

    # Первый блок fullchain — сертификат домена, остальные — промежуточные CA.
    # Часть CDN принимает их только раздельно, поэтому режем на стороне панели.
    blocks = [b.strip() for b in PEM_CERT_BLOCK.findall(fullchain)]
    leaf = f"{blocks[0]}\n" if blocks else ""
    chain = "\n".join(blocks[1:]) + "\n" if len(blocks) > 1 else ""

    logger.info(f"Wildcard certificate material exported: {domain}")
    return {
        "domain": domain,
        "base_domain": base_domain,
        "fullchain_pem": fullchain,
        "cert_pem": leaf,
        "chain_pem": chain,
        "privkey_pem": privkey,
    }


@router.delete("/certificates/{cert_id}")
async def delete_certificate(cert_id: int, _: dict = Depends(verify_auth)):
    async with async_session() as db:
        cert = await _require_certificate(db, cert_id)
        await db.delete(cert)
        await db.commit()
    return {"success": True}


@router.get("/certificates/{cert_id}/token")
async def get_certificate_token(cert_id: int, _: dict = Depends(verify_auth)):
    async with async_session() as db:
        cert = await _require_certificate(db, cert_id)
        return {"cloudflare_api_token": cert.cloudflare_api_token or ""}


@router.put("/certificates/{cert_id}/settings")
async def update_certificate_settings(
    cert_id: int, req: CertificateSettings, _: dict = Depends(verify_auth)
):
    async with async_session() as db:
        cert = await _require_certificate(db, cert_id)
        for field, value in req.model_dump(exclude_none=True).items():
            setattr(cert, field, value)
        await db.commit()
    return {"success": True}


# ─── Servers ───

@router.get("/certificates/{cert_id}/servers")
async def get_servers(cert_id: int, _: dict = Depends(verify_auth)):
    async with async_session() as db:
        await _require_certificate(db, cert_id)
        rows = (await db.execute(
            select(Server, ServerWildcardCertificate)
            .outerjoin(
                ServerWildcardCertificate,
                (ServerWildcardCertificate.server_id == Server.id)
                & (ServerWildcardCertificate.certificate_id == cert_id),
            )
            .where(Server.is_active == True)
            .order_by(Server.position)
        )).all()
        return {"servers": [_server_config_to_dict(server, link) for server, link in rows]}


@router.put("/certificates/{cert_id}/servers")
async def update_servers(cert_id: int, req: ServerConfigUpdate, _: dict = Depends(verify_auth)):
    changes = req.model_dump(exclude_none=True, exclude={"server_ids"})
    if not changes:
        raise HTTPException(status_code=400, detail="No changes specified")

    async with async_session() as db:
        await _require_certificate(db, cert_id)
        found = list((await db.execute(
            select(Server.id).where(Server.id.in_(req.server_ids))
        )).scalars().all())
        if not found:
            raise HTTPException(status_code=404, detail="No servers found")
        try:
            await save_server_configs(db, cert_id, found, changes)
        except DeployPathConflictError as e:
            raise HTTPException(status_code=409, detail={"server": e.server, "domain": e.domain})
        await db.commit()
    return {"success": True, "updated": len(found)}


@router.post("/certificates/{cert_id}/copy-servers")
async def copy_servers(cert_id: int, req: CopyServersRequest, _: dict = Depends(verify_auth)):
    if req.source_id == cert_id:
        raise HTTPException(status_code=400, detail="Cannot copy a certificate to itself")
    async with async_session() as db:
        await _require_certificate(db, cert_id)
        await _require_certificate(db, req.source_id)
        copied = await copy_server_configs(db, req.source_id, cert_id)
        await db.commit()
    return {"success": True, "copied": copied}


@router.post("/certificates/{cert_id}/deploy/stream")
async def deploy_stream(cert_id: int, req: DeployStreamRequest, _: dict = Depends(verify_auth)):
    """NDJSON-стрим раскатки сертификата: server_ids — явный выбор, null — все включённые."""
    manager = get_wildcard_ssl_manager()
    targets = await manager.get_deploy_targets([cert_id], req.server_ids)
    if not targets:
        raise HTTPException(status_code=400, detail="No eligible servers")
    items = {server.id: server_items for server, server_items in targets}

    # stream_ndjson создаёт таски на все серверы разом — без семафора это
    # сотни одновременных TLS-соединений на большом флоте
    sem = asyncio.Semaphore(30)

    async def worker(server):
        async with sem:
            return await manager.deploy_to_node(server, items[server.id])

    return stream_ndjson([s for s, _ in targets], worker, log_action="wildcard_deploy")


# ─── Settings ───

@router.get("/settings")
async def get_settings(_: dict = Depends(verify_auth)):
    async with async_session() as db:
        return {
            "use_for_panel": (await _get_setting(db, USE_FOR_PANEL_SETTING)) == "true",
            "panel_domain": get_app_config().domain or "",
        }


@router.put("/settings")
async def update_settings(req: SettingsUpdate, _: dict = Depends(verify_auth)):
    panel_cert_domain: Optional[str] = None

    async with async_session() as db:
        was_enabled = (await _get_setting(db, USE_FOR_PANEL_SETTING)) == "true"
        await _set_setting(db, USE_FOR_PANEL_SETTING, "true" if req.use_for_panel else "false")

        if req.use_for_panel and not was_enabled:
            panel_domain = get_app_config().domain or ""
            certs = (await db.execute(select(WildcardCertificate))).scalars().all()
            covering = next(
                (c for c in certs if wildcard_covers_domain(c.base_domain, panel_domain)), None
            )
            panel_cert_domain = covering.base_domain if covering else None

        await db.commit()

    # Применяем сразу при включении, а не ждём следующего продления.
    # Сетевые/докерные действия — после закрытия сессии БД.
    panel_deploy = None
    if panel_cert_domain:
        manager = get_wildcard_ssl_manager()
        panel_deploy = await manager.apply_to_panel(panel_cert_domain)

    return {"success": True, "panel_deploy": panel_deploy}


# ─── Пресеты reload-команд ───

def _presets_to_response(presets: list[dict]) -> dict:
    return {"presets": [{"name": p["name"], "command": p["command"]} for p in presets]}


async def _load_reload_presets(db) -> list[dict]:
    raw = await _get_setting(db, RELOAD_CMD_PRESETS_KEY)
    if raw:
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            pass
    return []


async def _save_reload_presets(db, presets: list[dict]) -> None:
    await _set_setting(db, RELOAD_CMD_PRESETS_KEY, json.dumps(presets, ensure_ascii=False))
    await db.commit()


def upsert_reload_preset(presets: list[dict], name: str, command: str) -> list[dict]:
    entry = {"name": name, "command": command}
    idx = next((i for i, p in enumerate(presets) if p["name"] == name), None)
    if idx is not None:
        presets[idx] = entry
    else:
        presets.append(entry)
    return presets


@router.get("/reload-cmd-presets")
async def list_reload_cmd_presets(_: dict = Depends(verify_auth)):
    async with async_session() as db:
        return _presets_to_response(await _load_reload_presets(db))


@router.post("/reload-cmd-presets")
async def save_reload_cmd_preset(req: ReloadCmdPreset, _: dict = Depends(verify_auth)):
    async with async_session() as db:
        presets = upsert_reload_preset(await _load_reload_presets(db), req.name, req.command)
        await _save_reload_presets(db, presets)
        return {"success": True, **_presets_to_response(presets)}


@router.delete("/reload-cmd-presets")
async def delete_reload_cmd_preset(req: ReloadCmdPresetDelete, _: dict = Depends(verify_auth)):
    async with async_session() as db:
        presets = [p for p in await _load_reload_presets(db) if p["name"] != req.name]
        await _save_reload_presets(db, presets)
        return {"success": True, **_presets_to_response(presets)}


# ─── Helpers ───

async def _require_certificate(db, cert_id: int) -> WildcardCertificate:
    cert = (await db.execute(
        select(WildcardCertificate).where(WildcardCertificate.id == cert_id)
    )).scalar_one_or_none()
    if not cert:
        raise HTTPException(status_code=404, detail="Certificate not found")
    return cert


def _mask_token(token: str) -> str:
    if len(token) <= 4:
        return "****" if token else ""
    return "*" * (len(token) - 4) + token[-4:]


def _server_config_to_dict(server: Server, link: Optional[ServerWildcardCertificate]) -> dict:
    # Нет строки — сертификат на этом сервере ещё не настраивали
    link = link or ServerWildcardCertificate()
    return {
        "server_id": server.id,
        "server_name": server.name,
        "server_url": server.url or "",
        "folder": server.folder,
        "enabled": link.enabled or False,
        "deploy_path": link.deploy_path or "",
        "reload_cmd": link.reload_cmd or "",
        "fullchain_name": link.fullchain_name or "",
        "privkey_name": link.privkey_name or "",
        "custom_path_enabled": link.custom_path_enabled or False,
        "custom_fullchain_path": link.custom_fullchain_path or "",
        "custom_privkey_path": link.custom_privkey_path or "",
    }


def _cert_to_dict(cert: WildcardCertificate) -> dict:
    from datetime import datetime, timezone
    token = cert.cloudflare_api_token or ""
    days_left = None
    expired = False
    if cert.expiry_date:
        now = datetime.now(timezone.utc)
        expiry = cert.expiry_date if cert.expiry_date.tzinfo else cert.expiry_date.replace(tzinfo=timezone.utc)
        days_left = (expiry - now).days
        expired = days_left <= 0
    return {
        "id": cert.id,
        "domain": cert.domain,
        "base_domain": cert.base_domain,
        "expiry_date": cert.expiry_date.isoformat() if cert.expiry_date else None,
        "days_left": days_left,
        "expired": expired,
        "issued_at": cert.issued_at.isoformat() if cert.issued_at else None,
        "last_renewed": cert.last_renewed.isoformat() if cert.last_renewed else None,
        "auto_renew": cert.auto_renew,
        "renew_days_before": cert.renew_days_before,
        "cloudflare_api_token": _mask_token(token),
        "cloudflare_api_token_set": bool(token),
        "email": cert.email or "",
    }


async def _get_setting(db, key: str) -> Optional[str]:
    row = (await db.execute(
        select(PanelSettings).where(PanelSettings.key == key)
    )).scalar_one_or_none()
    return row.value if row else None


async def _set_setting(db, key: str, value: str):
    row = (await db.execute(
        select(PanelSettings).where(PanelSettings.key == key)
    )).scalar_one_or_none()
    if row:
        row.value = value
    else:
        db.add(PanelSettings(key=key, value=value))
