"""Авторазвёртывание ноды по SSH и хранилище сертификатов Remnawave.

POST /servers/deploy — запускает фоновую задачу установки ноды (+опции) и
возвращает её job_id. Сама установка идёт независимо от HTTP-соединения:
браузер опрашивает GET /servers/deploy/{job_id}/status и забирает новые строки
лога по смещению, список активных и недавних задач — GET /servers/deploy/jobs.
"""
import ipaddress
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from typing import Optional

from app.auth import verify_auth
from app.database import SAVED_ROOT_PASSWORD_SETTING, async_session_maker, get_db
from app.models import PanelSettings, RemnawaveCertProfile, RemnawaveNginxProfile
from app.routers.servers import clean_folder_name
from app.routers.settings import get_setting, set_setting
from app.services import update_channel, upstream_commit
from app.services.deploy_job_manager import PostDeployOptions, get_deploy_job_manager
from app.services.deploy_service import DeployParams, InstallerLanguage, build_install_command
from app.services.http_client import validate_proxy_input
from app.services.remnawave_nginx_config import DOMAIN_PLACEHOLDER, DOMAIN_RE
from app.services.remnawave_nginx_sync import NODE_DOMAIN_REQUIRED_MESSAGE
from app.services.net_utils import resolve_panel_ip
from app.services.pki import (
    PKIKeygenData,
    build_dedicated_installer_token,
    build_installer_token,
)
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/servers", tags=["deploy"])


def _validate_host(raw: str) -> str:
    """Хост ноды: непустой, без управляющих символов, не loopback/link-local."""
    host = raw.strip()
    if not host:
        raise HTTPException(400, "Host is empty")
    if any(ord(c) < 0x20 or ord(c) > 0x7E for c in host):
        raise HTTPException(400, "Host contains invalid characters")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        raise HTTPException(400, f"Disallowed host: {host}")
    return host


# ==================== Профили сертификатов Remnawave ====================


class CertProfileCreate(BaseModel):
    name: str
    secret_key: str


@router.get("/remnawave-certs")
async def list_remnawave_certs(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(verify_auth),
):
    """Список сохранённых сертификатов — без самих секретов."""
    result = await db.execute(
        select(RemnawaveCertProfile).order_by(RemnawaveCertProfile.name)
    )
    profiles = result.scalars().all()
    return {
        "profiles": [
            {
                "id": p.id,
                "name": p.name,
                "created_at": p.created_at.isoformat() if p.created_at else None,
            }
            for p in profiles
        ]
    }


@router.post("/remnawave-certs")
async def create_remnawave_cert(
    data: CertProfileCreate,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(verify_auth),
):
    name = data.name.strip()
    secret = data.secret_key.strip()
    if not name or not secret:
        raise HTTPException(400, "Name and secret_key are required")

    profile = RemnawaveCertProfile(name=name, secret_key=secret)
    db.add(profile)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "Профиль с таким именем уже существует")
    await db.refresh(profile)
    return {"success": True, "id": profile.id, "name": profile.name}


@router.delete("/remnawave-certs/{profile_id}")
async def delete_remnawave_cert(
    profile_id: int,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(verify_auth),
):
    result = await db.execute(
        select(RemnawaveCertProfile).where(RemnawaveCertProfile.id == profile_id)
    )
    profile = result.scalar_one_or_none()
    if not profile:
        raise HTTPException(404, "Profile not found")
    await db.delete(profile)
    await db.commit()
    return {"success": True}


# ==================== Сохранённый пароль root ====================

ROOT_PASSWORD_MIN_LENGTH = 8


class SavedRootPassword(BaseModel):
    password: str = Field(..., min_length=ROOT_PASSWORD_MIN_LENGTH, max_length=256)


@router.get("/deploy/root-password")
async def saved_root_password_status(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(verify_auth),
):
    """Есть ли сохранённый пароль. Сам пароль наружу не отдаётся —
    при установке его подставляет бэкенд (`use_saved_root_password`)."""
    return {"saved": bool(await get_setting(SAVED_ROOT_PASSWORD_SETTING, db))}


@router.put("/deploy/root-password")
async def save_root_password(
    data: SavedRootPassword,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(verify_auth),
):
    await set_setting(SAVED_ROOT_PASSWORD_SETTING, data.password, db)
    return {"success": True}


@router.delete("/deploy/root-password")
async def delete_saved_root_password(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(verify_auth),
):
    await db.execute(
        delete(PanelSettings).where(PanelSettings.key == SAVED_ROOT_PASSWORD_SETTING)
    )
    await db.commit()
    return {"success": True}


async def _load_saved_root_password() -> str:
    async with async_session_maker() as db:
        password = await get_setting(SAVED_ROOT_PASSWORD_SETTING, db)
    if not password:
        raise HTTPException(400, "Сохранённый пароль root не найден")
    return password


# ==================== Авторазвёртывание ноды ====================


class DeployRequest(BaseModel):
    name: str
    host: str
    # Папка, в которую ляжет сервер после установки
    folder: Optional[str] = Field(None, max_length=200)
    monitoring_port: int = Field(9100, ge=1, le=65535)
    ssh_port: int = 22
    ssh_user: str = "root"
    ssh_password: Optional[str] = None
    ssh_private_key: Optional[str] = None
    ssh_key_passphrase: Optional[str] = None
    install_warp: bool = False
    install_optimizations: bool = False
    opt_profile: str = "vpn"
    nic_mode: str = "auto"  # auto | multiqueue | hybrid | rps
    install_remnawave: bool = False
    remnawave_cert_profile_id: Optional[int] = None
    remnawave_cert_inline: Optional[str] = None
    save_remnawave_cert: bool = False
    save_remnawave_cert_name: Optional[str] = None
    install_proxy: bool = False
    proxy_url: Optional[str] = None
    # Сервер за ТСПУ: install.sh и всё, что он тянет, качается через панель по
    # SSH-туннелю. В полуавтоматическом режиме (без SSH) не действует
    via_panel: bool = False
    # SOCKS5-прокси панель→сервер: используется для SSH-подключения при установке
    # и сохраняется у созданного сервера (вся дальнейшая связь — тоже через него)
    socks5_proxy: Optional[str] = None
    ssh_preset: Optional[str] = None  # None | "recommended" | "maximum"
    new_root_password: Optional[str] = None
    # Взять новый пароль root из сохранённого в панели вместо new_root_password
    use_saved_root_password: bool = False
    haproxy_profile_id: Optional[int] = None
    firewall_profile_id: Optional[int] = None
    dnat_profile_id: Optional[int] = None
    wildcard_ssl_enabled: bool = False
    wildcard_ssl_reload_cmd: Optional[str] = Field(None, max_length=512)
    # Какие wildcard-сертификаты закрепить за сервером; None — все выпущенные
    wildcard_ssl_cert_ids: Optional[list[int]] = None
    remnawave_nginx_profile_id: Optional[int] = None
    remnawave_nginx_domain: Optional[str] = None
    # Одноразовый персональный сертификат вместо общего ключа парка:
    # компрометация такой ноды не даёт клиентского доступа к остальным
    dedicated_cert: bool = False
    # Язык интерфейса панели — установщик и меню `mon` на ноде будут на нём же
    lang: InstallerLanguage = InstallerLanguage.EN
    # Полуавтоматический режим: команду установки оператор запускает на сервере сам,
    # панель по SSH не ходит — ждёт появления ноды и выполняет постустановочные шаги
    manual: bool = False

    @field_validator('socks5_proxy')
    @classmethod
    def validate_socks5_proxy(cls, v: Optional[str]) -> Optional[str]:
        return validate_proxy_input(v)

    @model_validator(mode='after')
    def check_single_installer_proxy(self) -> 'DeployRequest':
        if self.via_panel and self.install_proxy:
            raise ValueError("«Качать всё через панель» и HTTP-прокси установщика — выберите что-то одно")
        return self

    @field_validator('remnawave_nginx_domain')
    @classmethod
    def validate_remnawave_nginx_domain(cls, v: Optional[str]) -> Optional[str]:
        if not v or not v.strip():
            return None
        value = v.strip().lower()
        if not DOMAIN_RE.match(value):
            raise ValueError(f"Некорректный домен: {value!r}")
        return value


async def resolve_remnawave_cert(
    inline: Optional[str],
    profile_id: Optional[int],
    save: bool = False,
    save_name: Optional[str] = None,
) -> str:
    """Достаёт сертификат Remnawave из inline-поля или сохранённого профиля,
    при необходимости сохраняет новый профиль."""
    cert = (inline or "").strip()

    if not cert and profile_id is not None:
        async with async_session_maker() as db:
            result = await db.execute(
                select(RemnawaveCertProfile).where(RemnawaveCertProfile.id == profile_id)
            )
            profile = result.scalar_one_or_none()
        if not profile:
            raise HTTPException(404, "Сохранённый сертификат не найден")
        cert = profile.secret_key

    if not cert:
        raise HTTPException(400, "Не указан сертификат ноды Remnawave")

    if save and inline:
        name = (save_name or "").strip()
        if not name:
            raise HTTPException(400, "Не указано имя для сохранения сертификата")
        async with async_session_maker() as db:
            db.add(RemnawaveCertProfile(name=name, secret_key=cert))
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                raise HTTPException(409, "Профиль с таким именем уже существует")

    return cert


async def _validate_remnawave_nginx_option(req: DeployRequest) -> None:
    """Профиль должен существовать, а без wildcard-домена в нём — нужен домен ноды.
    Проверяется до старта джобы, чтобы оператор узнал об ошибке сразу, а не из лога."""
    if not req.install_remnawave or req.remnawave_nginx_profile_id is None:
        return
    async with async_session_maker() as db:
        profile = await db.get(RemnawaveNginxProfile, req.remnawave_nginx_profile_id)
    if not profile:
        raise HTTPException(404, "Nginx-профиль Remnawave не найден")
    if DOMAIN_PLACEHOLDER in profile.config_content and not req.remnawave_nginx_domain:
        raise HTTPException(400, NODE_DOMAIN_REQUIRED_MESSAGE)


def _installer_proxy_url(req: DeployRequest) -> Optional[str]:
    if not req.install_proxy:
        return None
    proxy_url = (req.proxy_url or "").strip()
    if not proxy_url:
        raise HTTPException(400, "Не указан адрес прокси")
    return proxy_url


async def _build_deploy_params(
    req: DeployRequest,
    host: str,
    pki: PKIKeygenData,
    save_remnawave_cert: bool,
) -> DeployParams:
    """Параметры установки из запроса: общий NODE_SECRET, сертификат Remnawave,
    HTTP-прокси установщика. Сохранение сертификата — только при реальном запуске."""
    remnawave_cert: Optional[str] = None
    if req.install_remnawave:
        remnawave_cert = await resolve_remnawave_cert(
            req.remnawave_cert_inline,
            req.remnawave_cert_profile_id,
            save=save_remnawave_cert and req.save_remnawave_cert,
            save_name=req.save_remnawave_cert_name,
        )

    panel_ip = await resolve_panel_ip()
    node_secret = (
        build_dedicated_installer_token(pki, panel_ip=panel_ip)
        if req.dedicated_cert
        else build_installer_token(pki, panel_ip=panel_ip)
    )
    return DeployParams(
        host=host,
        ssh_port=req.ssh_port,
        ssh_user=req.ssh_user.strip() or "root",
        node_secret=node_secret,
        panel_ip=panel_ip,
        node_api_port=req.monitoring_port,
        ssh_password=req.ssh_password,
        ssh_private_key=req.ssh_private_key,
        ssh_key_passphrase=req.ssh_key_passphrase,
        install_warp=req.install_warp,
        install_optimizations=req.install_optimizations,
        opt_profile="panel" if req.opt_profile == "panel" else "vpn",
        nic_mode=req.nic_mode if req.nic_mode in ("multiqueue", "hybrid", "rps") else "auto",
        install_remnawave=req.install_remnawave,
        remnawave_cert=remnawave_cert,
        proxy_url=_installer_proxy_url(req),
        socks5_proxy=req.socks5_proxy,
        new_password=req.new_root_password,
        lang=req.lang,
        via_panel=req.via_panel,
    )


@router.post("/deploy/command")
async def deploy_command(
    req: DeployRequest,
    request: Request,
    _: dict = Depends(verify_auth),
):
    """Команда установки для запуска руками — с теми же компонентами и
    настройками, что выбраны в форме автоустановки. Ничего не запускает."""
    params = await _build_deploy_params(
        req, req.host.strip(), request.app.state.pki, save_remnawave_cert=False,
    )
    return {"command": build_install_command(params)}


@router.post("/deploy")
async def deploy_server(
    req: DeployRequest,
    request: Request,
    _: dict = Depends(verify_auth),
):
    """Запустить фоновую установку ноды на удалённом сервере по SSH — или, в
    полуавтоматическом режиме (`manual`), только ожидание ноды, которую оператор
    ставит сам скопированной командой.

    Возвращает job_id — статус и лог читаются опросом /deploy/{job_id}/status.
    """
    host = _validate_host(req.host)

    if not req.manual and not req.ssh_password and not req.ssh_private_key:
        raise HTTPException(400, "Укажите пароль или приватный SSH-ключ")

    if req.ssh_preset and req.ssh_preset not in ("recommended", "maximum"):
        raise HTTPException(400, "Некорректный SSH-пресет")
    if req.use_saved_root_password:
        req.new_root_password = await _load_saved_root_password()
    if req.new_root_password is not None and len(req.new_root_password) < ROOT_PASSWORD_MIN_LENGTH:
        raise HTTPException(400, "Пароль root: минимум 8 символов")

    await _validate_remnawave_nginx_option(req)

    params = await _build_deploy_params(
        req, host, request.app.state.pki, save_remnawave_cert=True,
    )
    if not req.manual:
        params.expected_commit = await upstream_commit.resolve(update_channel.current_branch())
    server_url = f"https://{host}:{req.monitoring_port}"

    post_opts = PostDeployOptions(
        ssh_preset=req.ssh_preset,
        new_root_password=req.new_root_password,
        haproxy_profile_id=req.haproxy_profile_id,
        firewall_profile_id=req.firewall_profile_id,
        dnat_profile_id=req.dnat_profile_id,
        wildcard_ssl_enabled=req.wildcard_ssl_enabled,
        wildcard_ssl_reload_cmd=(req.wildcard_ssl_reload_cmd or "").strip() or None,
        wildcard_ssl_cert_ids=req.wildcard_ssl_cert_ids,
        remnawave_nginx_profile_id=(
            req.remnawave_nginx_profile_id if req.install_remnawave else None
        ),
        remnawave_nginx_domain=req.remnawave_nginx_domain,
        dedicated_cert=req.dedicated_cert,
    )

    job_id = get_deploy_job_manager().start(
        params, req.name, server_url, post_opts,
        folder=clean_folder_name(req.folder),
        wait_for_manual_install=req.manual,
    )
    return {"job_id": job_id}


@router.get("/deploy/jobs")
async def list_deploy_jobs(_: dict = Depends(verify_auth)):
    """Активные и недавно завершённые задачи установки — для восстановления UI."""
    return {"jobs": get_deploy_job_manager().list_jobs()}


@router.get("/deploy/{job_id}/status")
async def deploy_job_status(
    job_id: str,
    offset: int = Query(0, ge=0),
    _: dict = Depends(verify_auth),
):
    """Статус задачи и строки лога начиная с `offset`. Короткий запрос вместо
    долгоживущего стрима: обрыв связи у клиента ничего не теряет — следующий
    опрос продолжит с `next_offset` из последнего ответа."""
    snapshot = get_deploy_job_manager().snapshot(job_id, offset)
    if snapshot is None:
        raise HTTPException(404, "Задача установки не найдена")
    return snapshot
