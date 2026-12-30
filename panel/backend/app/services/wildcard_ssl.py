import asyncio
import hashlib
import html
import json
import logging
import os
import posixpath
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import docker
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.database import async_session
from app.models import (
    WildcardCertificate, ServerWildcardCertificate, Server, PanelSettings, AlertSettings,
)
from app.services.http_client import get_node_client, node_auth_headers
from app.services.node_capabilities import Capability, server_allows
from app.services.server_status import get_offline_threshold, resolve_status

logger = logging.getLogger(__name__)

DEFAULT_DEPLOY_PATH = "/etc/letsencrypt/live"
# Зеркало имён ноды (node/app/services/ssl_manager.py): под ними ложатся файлы без своего имени
DEFAULT_FULLCHAIN_NAME = "fullchain.pem"
DEFAULT_PRIVKEY_NAME = "privkey.pem"
PANEL_NGINX_CONTAINER = "panel-nginx"
LETSENCRYPT_LIVE = Path("/etc/letsencrypt/live")
LETSENCRYPT_RENEWAL = Path("/etc/letsencrypt/renewal")
USE_FOR_PANEL_SETTING = "wildcard_use_for_panel"
# JSON «отпечаток → id серверов»: раскатки, о провале которых оператор уже знает
FAILED_DEPLOYS_SETTING = "wildcard_failed_deploys"

STARTUP_DELAY = 120
RECONCILE_INTERVAL = 3600
# Сроки сертификатов проверяются раз в сутки — на каждом 24-м проходе сверки
RECONCILES_PER_RENEW_CHECK = 24
DEPLOY_CONCURRENCY = 30

# Лимит Telegram — 4096 символов вместе с заголовком и экранированием
NOTIFY_TEXT_CHARS = 3500
FAILURE_LIST_CHARS = 3000
FAILURE_REASON_CHARS = 200

# Один сертификат на одном сервере: настройки раскатки и сам сертификат
DeployItem = tuple[ServerWildcardCertificate, WildcardCertificate]


class DeployPathConflictError(Exception):
    """Два сертификата раскатывались бы на сервере в одни и те же файлы."""

    def __init__(self, server: str, domain: str):
        super().__init__(f"{server}: files are already used by {domain}")
        self.server = server
        self.domain = domain


def wildcard_covers_domain(base_domain: str, domain: str) -> bool:
    """Покрывает ли сертификат (*.base + base) указанный домен.

    Wildcard действует ровно на один уровень: *.example.com покрывает
    panel.example.com, но не a.b.example.com.
    """
    if not base_domain or not domain:
        return False
    if domain == base_domain:
        return True
    suffix = f".{base_domain}"
    return domain.endswith(suffix) and "." not in domain[: -len(suffix)]


def uses_custom_paths(link: ServerWildcardCertificate) -> bool:
    return bool(link.custom_path_enabled and link.custom_fullchain_path and link.custom_privkey_path)


def deploy_target(link: ServerWildcardCertificate, cert: WildcardCertificate) -> dict:
    """Куда на сервере ложится сертификат — поля запроса к ноде."""
    if uses_custom_paths(link):
        return {
            "custom_fullchain_path": link.custom_fullchain_path,
            "custom_privkey_path": link.custom_privkey_path,
        }
    base_path = link.deploy_path or DEFAULT_DEPLOY_PATH
    target = {"deploy_path": f"{base_path.rstrip('/')}/{cert.base_domain}"}
    if link.fullchain_name:
        target["fullchain_filename"] = link.fullchain_name
    if link.privkey_name:
        target["privkey_filename"] = link.privkey_name
    return target


def target_files(link: ServerWildcardCertificate, cert: WildcardCertificate) -> set[str]:
    target = deploy_target(link, cert)
    if "deploy_path" in target:
        paths = (
            f"{target['deploy_path']}/{target.get('fullchain_filename', DEFAULT_FULLCHAIN_NAME)}",
            f"{target['deploy_path']}/{target.get('privkey_filename', DEFAULT_PRIVKEY_NAME)}",
        )
    else:
        paths = target.values()
    return {posixpath.normpath(path.strip()) for path in paths}


def deployment_fingerprint(link: ServerWildcardCertificate, cert: WildcardCertificate) -> str:
    """Отпечаток того, что раскатка кладёт на сервер: цепочка, пути и reload-команда.

    Продление сертификата и смена настроек раскатки дают другой отпечаток — по
    расхождению с сохранённым сверка понимает, что сертификат надо раскатать заново.
    """
    state = {
        "reload_command": link.reload_cmd or "",
        # Список из одного сертификата: от формы зависят отпечатки, уже сохранённые в базах
        "certificates": [{**deploy_target(link, cert), "fullchain_pem": cert.fullchain_pem}],
    }
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def certificate_expired(cert: WildcardCertificate, now: datetime) -> bool:
    expiry = cert.expiry_date
    if not expiry:
        return True
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry <= now


@dataclass(frozen=True)
class ReconcileState:
    offline_threshold: int
    alerts: Optional[AlertSettings]
    cert_ids: list[int]
    # (id сервера, отпечаток) раскаток, которые уже падали
    failed: set[tuple[int, str]]


async def save_server_configs(db, cert_id: int, server_ids: list[int], changes: dict) -> None:
    """Изменить настройки раскатки сертификата на серверах; незаданные поля остаются прежними."""
    await db.execute(
        insert(ServerWildcardCertificate)
        .values([{"server_id": server_id, "certificate_id": cert_id, **changes} for server_id in server_ids])
        .on_conflict_do_update(index_elements=["server_id", "certificate_id"], set_=changes)
    )
    await _refuse_shared_files(db, cert_id, server_ids)


async def _refuse_shared_files(db, cert_id: int, server_ids: list[int]) -> None:
    """Включённые сертификаты сервера не должны писать в одни файлы: при каждом
    продлении они сменяли бы друг друга."""
    links = (await db.execute(
        select(ServerWildcardCertificate).where(
            ServerWildcardCertificate.server_id.in_(server_ids),
            ServerWildcardCertificate.enabled == True,
        )
    )).scalars().all()
    certs = {c.id: c for c in (await db.execute(select(WildcardCertificate))).scalars().all()}
    own = {
        link.server_id: target_files(link, certs[cert_id])
        for link in links if link.certificate_id == cert_id
    }
    for link in links:
        other = certs[link.certificate_id]
        if other.id == cert_id or not own.get(link.server_id, set()) & target_files(link, other):
            continue
        server_name = (await db.execute(
            select(Server.name).where(Server.id == link.server_id)
        )).scalar_one()
        raise DeployPathConflictError(server_name, other.domain)


async def copy_server_configs(db, source_id: int, target_id: int) -> int:
    """Заменить серверы сертификата копией серверов другого. Возвращает их число."""
    await db.execute(
        delete(ServerWildcardCertificate).where(ServerWildcardCertificate.certificate_id == target_id)
    )
    source = (await db.execute(
        select(ServerWildcardCertificate).where(ServerWildcardCertificate.certificate_id == source_id)
    )).scalars().all()
    for link in source:
        # Свои пути заняты исходным сертификатом — копия ждёт выключенной, пока ей не дадут другие
        path_taken = uses_custom_paths(link)
        db.add(ServerWildcardCertificate(
            server_id=link.server_id,
            certificate_id=target_id,
            enabled=link.enabled and not path_taken,
            deploy_path=link.deploy_path,
            reload_cmd=link.reload_cmd,
            fullchain_name=link.fullchain_name,
            privkey_name=link.privkey_name,
            custom_path_enabled=link.custom_path_enabled and not path_taken,
            custom_fullchain_path=link.custom_fullchain_path,
            custom_privkey_path=link.custom_privkey_path,
        ))
    return len(source)


# Статус выпуска/продления (in-memory, для polling)
_issue_status = {
    "in_progress": False,
    "last_result": None,
    "last_error": None,
    "output": None,
    "started_at": None,
    "completed_at": None,
}


class WildcardSSLManager:

    def __init__(self):
        self._running = False
        self._task: Optional[asyncio.Task] = None

    # ─── Lifecycle ───

    async def start(self):
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info("Wildcard SSL manager started")

    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Wildcard SSL manager stopped")

    async def _loop(self):
        await asyncio.sleep(STARTUP_DELAY)
        passes = 0
        while self._running:
            await self._run_pass(renew=passes % RECONCILES_PER_RENEW_CHECK == 0)
            passes += 1
            await asyncio.sleep(RECONCILE_INTERVAL)

    async def _run_pass(self, renew: bool) -> None:
        if renew:
            try:
                await self._check_and_renew()
            except Exception as e:
                logger.error(f"Wildcard SSL auto-renew error: {e}")
        try:
            await self.reconcile_deployments(retry_failed=renew)
        except Exception as e:
            logger.error(f"Wildcard SSL deploy reconcile error: {e}")

    # ─── Issue ───

    async def issue_certificate(
        self, base_domain: str, settings: dict, copy_servers_from: Optional[int] = None
    ) -> tuple[bool, str]:
        """settings — поля WildcardCertificate: токен, почта и автопродление."""
        _issue_status["in_progress"] = True
        _issue_status["last_error"] = None
        _issue_status["output"] = None
        _issue_status["started_at"] = datetime.now(timezone.utc).isoformat()
        _issue_status["completed_at"] = None

        try:
            result = await self._run_certbot(
                base_domain, settings["email"], settings["cloudflare_api_token"], force_renewal=False
            )
            if not result[0]:
                _issue_status["last_result"] = "failed"
                _issue_status["last_error"] = result[1]
                return result

            fullchain, privkey, expiry = await self._read_cert_files(base_domain)
            if not fullchain:
                _issue_status["last_result"] = "failed"
                _issue_status["last_error"] = "Certificate files not found after issuance"
                return False, "Certificate files not found after issuance"

            async with async_session() as db:
                # Повторный выпуск домена обновляет запись на месте: id и настроенные
                # для сертификата серверы сохраняются
                cert = (await db.execute(
                    select(WildcardCertificate).where(WildcardCertificate.base_domain == base_domain)
                )).scalars().first()
                is_new = cert is None
                if is_new:
                    cert = WildcardCertificate(domain=f"*.{base_domain}", base_domain=base_domain)
                    db.add(cert)
                for field, value in settings.items():
                    setattr(cert, field, value)
                cert.fullchain_pem = fullchain
                cert.privkey_pem = privkey
                cert.expiry_date = expiry
                cert.issued_at = datetime.now(timezone.utc)
                cert.last_renewed = None
                if is_new and copy_servers_from is not None:
                    await db.flush()
                    await copy_server_configs(db, copy_servers_from, cert.id)
                await db.commit()

            _issue_status["last_result"] = "success"
            _issue_status["output"] = result[1]
            logger.info(f"Wildcard certificate issued for *.{base_domain}")
            await self._apply_to_panel_if_enabled(base_domain)
            return True, f"Certificate issued for *.{base_domain}"

        except Exception as e:
            logger.error(f"Certificate issuance failed: {e}")
            _issue_status["last_result"] = "failed"
            _issue_status["last_error"] = str(e)
            return False, str(e)
        finally:
            _issue_status["in_progress"] = False
            _issue_status["completed_at"] = datetime.now(timezone.utc).isoformat()

    # ─── Renew ───

    async def renew_certificate(self, cert_id: int) -> tuple[bool, str]:
        async with async_session() as db:
            cert = (await db.execute(
                select(WildcardCertificate).where(WildcardCertificate.id == cert_id)
            )).scalar_one_or_none()
            if not cert:
                return False, "Certificate not found"

            if not cert.cloudflare_api_token:
                return False, "Cloudflare API token not configured"

            old_expiry = cert.expiry_date
            if old_expiry and old_expiry.tzinfo is None:
                old_expiry = old_expiry.replace(tzinfo=timezone.utc)

            # Целимся в реальную линию certbot: после сбоев её имя может быть
            # base_domain-000X. Продление по точному имени идёт «на месте» и не
            # плодит новые дубли (forking случается, когда named-линию не загрузить).
            lineage = await self._find_cert_lineage(cert.base_domain)
            cert_name = lineage[0] if lineage else cert.base_domain

            result = await self._run_certbot(
                cert.base_domain, cert.email or "", cert.cloudflare_api_token,
                force_renewal=True, cert_name=cert_name,
            )
            if not result[0]:
                return result

            fullchain, privkey, expiry = await self._read_cert_files(cert.base_domain)
            if not fullchain:
                return False, "Certificate files not found after renewal"

            # certbot вернул 0, но срок не сдвинулся → линия повреждена и сертификат
            # не обновился. Не выдаём это за успех — иначе панель тихо показывает старый.
            if old_expiry and expiry and expiry <= old_expiry:
                logger.error(
                    f"Renewal of *.{cert.base_domain} did not advance expiry "
                    f"(old={old_expiry.isoformat()}, new={expiry.isoformat()}); "
                    f"certbot lineage '{cert_name}' likely broken"
                )
                return False, "Сертификат не продлился: срок не сдвинулся (повреждённая certbot-линия)"

            cert.fullchain_pem = fullchain
            cert.privkey_pem = privkey
            cert.expiry_date = expiry
            cert.last_renewed = datetime.now(timezone.utc)
            await db.commit()

            logger.info(
                f"Wildcard certificate renewed for *.{cert.base_domain} "
                f"(expires {expiry.isoformat() if expiry else '?'})"
            )

        await self._apply_to_panel_if_enabled(cert.base_domain)
        return True, f"Certificate renewed for *.{cert.base_domain}"

    # ─── Deploy ───

    async def get_deploy_targets(
        self, cert_ids: list[int], server_ids: Optional[list[int]] = None
    ) -> list[tuple[Server, list[DeployItem]]]:
        """Серверы и то, что на каждый из них раскатать.

        server_ids — явный выбор (он и есть согласие, включать сервер у сертификата не нужно),
        None — все, где сертификат включён.
        """
        async with async_session() as db:
            certs = (await db.execute(
                select(WildcardCertificate)
                .where(WildcardCertificate.id.in_(cert_ids)).order_by(WildcardCertificate.id)
            )).scalars().all()
            query = select(ServerWildcardCertificate).where(
                ServerWildcardCertificate.certificate_id.in_(cert_ids)
            )
            if server_ids is None:
                query = query.where(ServerWildcardCertificate.enabled == True)
            links = {
                (link.server_id, link.certificate_id): link
                for link in (await db.execute(query)).scalars().all()
            }
            wanted = {server_id for server_id, _ in links} if server_ids is None else server_ids
            servers = (await db.execute(
                select(Server).where(Server.is_active == True, Server.id.in_(wanted)).order_by(Server.position)
            )).scalars().all()

        targets = []
        for server in servers:
            if not server_allows(server, Capability.SSL, write=True):
                continue
            items = []
            for cert in certs:
                link = links.get((server.id, cert.id))
                if link is None and server_ids is not None:
                    # Сервер ещё не настраивали — раскатка с путями и именами по умолчанию
                    link = ServerWildcardCertificate(server_id=server.id, certificate_id=cert.id)
                if link is not None:
                    items.append((link, cert))
            if items:
                targets.append((server, items))
        return targets

    async def reconcile_deployments(self, retry_failed: bool = False) -> None:
        """Довезти сертификаты на включённые серверы, где лежит не то, что должно.

        Сервер без связи молча ждёт следующего прохода. Упавшую раскатку повторяем
        только с retry_failed: каждая попытка на ноде — это бэкап, запись файлов и
        reload-команда, раз в час это уже вмешательство в работу сервера.
        """
        state = await self._load_reconcile_state()
        if state is None:
            return

        now = datetime.now(timezone.utc)
        still_failed: set[tuple[int, str]] = set()
        queue: list[tuple[Server, list[DeployItem]]] = []
        offline = 0
        for server, items in await self.get_deploy_targets(state.cert_ids):
            diverged = []
            for link, cert in items:
                fingerprint = deployment_fingerprint(link, cert)
                if certificate_expired(cert, now) or link.deployed_fingerprint == fingerprint:
                    continue
                if (server.id, fingerprint) in state.failed:
                    still_failed.add((server.id, fingerprint))
                    if not retry_failed:
                        continue
                diverged.append((link, cert))
            if not diverged:
                continue
            if resolve_status(server, state.offline_threshold) != "online":
                offline += 1
                continue
            queue.append((server, diverged))

        # Bounded fan-out: на сотнях нод не открываем разом сотни TLS-соединений.
        semaphore = asyncio.Semaphore(DEPLOY_CONCURRENCY)

        async def deploy(server: Server, items: list[DeployItem]) -> dict:
            async with semaphore:
                try:
                    return await self.deploy_to_node(server, items)
                except Exception as e:  # noqa: BLE001 — одна нода не должна срывать проход по остальным
                    return {
                        "server_id": server.id, "server_name": server.name,
                        "success": False, "message": str(e) or type(e).__name__,
                        "failed_certificate_ids": [cert.id for _, cert in items],
                    }

        results = await asyncio.gather(*(deploy(server, items) for server, items in queue))

        new_failures: list[dict] = []
        for (server, items), result in zip(queue, results):
            new_domains = []
            for link, cert in items:
                key = (server.id, deployment_fingerprint(link, cert))
                if cert.id not in result["failed_certificate_ids"]:
                    still_failed.discard(key)
                    continue
                if key not in still_failed:
                    new_domains.append(cert.domain)
                still_failed.add(key)
            if new_domains:
                new_failures.append({**result, "domains": ", ".join(new_domains)})

        if still_failed != state.failed:
            await self._save_failed_deploys(still_failed)
        if queue or offline:
            deployed = sum(1 for result in results if result["success"])
            logger.info(
                f"Wildcard deploy reconcile: {deployed} deployed, {len(queue) - deployed} failed, "
                f"{offline} offline nodes waiting"
            )
        if new_failures:
            logger.error(
                f"Wildcard deploy failed on {len(new_failures)} of {len(queue)} nodes:\n"
                + self._failure_lines(new_failures)
            )
            await self._notify(
                state.alerts, self._msg_deploy_failed(state.alerts, new_failures, len(queue))
            )

    async def _load_reconcile_state(self) -> Optional[ReconcileState]:
        """None — автопродление выключено у всех: без него панель сама ничего не раскатывает."""
        async with async_session() as db:
            cert_ids = list((await db.execute(
                select(WildcardCertificate.id).where(WildcardCertificate.auto_renew == True)
            )).scalars().all())
            if not cert_ids:
                return None
            return ReconcileState(
                offline_threshold=await get_offline_threshold(db),
                alerts=(await db.execute(select(AlertSettings).limit(1))).scalar_one_or_none(),
                cert_ids=cert_ids,
                failed=self._parse_failed_deploys(await self._get_setting(db, FAILED_DEPLOYS_SETTING)),
            )

    @staticmethod
    def _parse_failed_deploys(raw: Optional[str]) -> set[tuple[int, str]]:
        try:
            stored = json.loads(raw or "{}")
            return {
                (int(server_id), fingerprint)
                for fingerprint, server_ids in stored.items()
                for server_id in server_ids
            }
        except (ValueError, AttributeError, TypeError):
            return set()

    @staticmethod
    def _dump_failed_deploys(failed: set[tuple[int, str]]) -> str:
        # Ключом — отпечаток: у серверов с одинаковыми настройками он общий, и значение
        # не растёт на 64 символа с каждой нодой (его целиком отдаёт GET /api/settings)
        by_fingerprint: dict[str, list[int]] = defaultdict(list)
        for server_id, fingerprint in sorted(failed):
            by_fingerprint[fingerprint].append(server_id)
        return json.dumps(by_fingerprint)

    async def _save_failed_deploys(self, failed: set[tuple[int, str]]) -> None:
        value = self._dump_failed_deploys(failed)
        async with async_session() as db:
            row = (await db.execute(
                select(PanelSettings).where(PanelSettings.key == FAILED_DEPLOYS_SETTING)
            )).scalar_one_or_none()
            if row:
                row.value = value
            else:
                db.add(PanelSettings(key=FAILED_DEPLOYS_SETTING, value=value))
            await db.commit()

    @staticmethod
    async def _remember_deployed(server_id: int, cert_id: int, fingerprint: str) -> None:
        try:
            async with async_session() as db:
                await db.execute(
                    update(ServerWildcardCertificate).where(
                        ServerWildcardCertificate.server_id == server_id,
                        ServerWildcardCertificate.certificate_id == cert_id,
                    ).values(deployed_fingerprint=fingerprint)
                )
                await db.commit()
        except (SQLAlchemyError, OSError) as e:
            # Сертификат уже на ноде: без этой записи сверка лишь раскатает его ещё раз
            logger.error(f"Failed to store deployed wildcard fingerprint for server {server_id}: {e}")

    async def deploy_to_node(self, server: Server, items: list[DeployItem]) -> dict:
        """Раскатать сертификаты на сервер. Не вышло вместе — каждый раскатывается отдельно:
        один сломанный не должен оставлять остальные без обновления."""
        error, reload_result = await self._deploy_together(server, items)
        errors = {cert.id: error for _, cert in items} if error else {}
        if error and len(items) > 1:
            errors = {}
            for item in items:
                error, reload_result = await self._deploy_together(server, [item])
                if error:
                    errors[item[1].id] = f"{item[1].domain}: {error}"
        return {
            "server_id": server.id,
            "server_name": server.name,
            "success": not errors,
            "message": "; ".join(errors.values()) or f"Deployed {', '.join(cert.domain for _, cert in items)}",
            "reload_result": reload_result,
            "failed_certificate_ids": list(errors),
        }

    async def _deploy_together(self, server: Server, items: list[DeployItem]) -> tuple[str, Optional[dict]]:
        """Возвращает текст ошибки (пустой — всё на месте) и результат reload-команды."""
        commands = [link.reload_cmd or "" for link, _ in items]
        reload_result = None
        for index, (link, cert) in enumerate(items):
            # Службу перечитываем один раз — когда легли файлы всех сертификатов с этой командой
            is_last = commands[index] not in commands[index + 1:]
            ok, message, reload_result = await self._push_certificate(
                server, link, cert, commands[index] if is_last else ""
            )
            if not ok:
                return message or "Unknown error", reload_result
        for link, cert in items:
            await self._remember_deployed(server.id, cert.id, deployment_fingerprint(link, cert))
        return "", reload_result

    async def _push_certificate(
        self, server: Server, link: ServerWildcardCertificate, cert: WildcardCertificate, reload_command: str
    ) -> tuple[bool, str, Optional[dict]]:
        payload = {
            "fullchain_pem": cert.fullchain_pem,
            "privkey_pem": cert.privkey_pem,
            "reload_command": reload_command,
            **deploy_target(link, cert),
        }

        try:
            client = get_node_client(server)
            response = await client.post(
                f"{server.url}/api/ssl/wildcard/deploy",
                headers=node_auth_headers(server),
                json=payload,
                timeout=60.0,
            )
            if response.status_code != 200:
                # Без этой проверки любой не-200 разбирался как обычный ответ
                # и превращался в «success=False, Unknown» с уведомлением
                detail = ""
                try:
                    detail = response.json().get("detail", "")
                except Exception:
                    pass
                return False, detail or f"HTTP {response.status_code}", None
            data = response.json()
            return data.get("success", False), data.get("message", "Unknown"), data.get("reload_result")
        except Exception as e:
            logger.error(f"Deploy of {cert.domain} to {server.name} failed: {e}")
            return False, str(e), None

    # ─── Deploy to panel itself ───

    async def apply_to_panel(self, base_domain: str) -> dict:
        """Применить wildcard-сертификат к nginx самой панели.

        Nginx панели читает /etc/letsencrypt/live/{DOMAIN}/ — направляем этот
        путь симлинком на линию wildcard-сертификата и перезагружаем nginx.
        После этого каждое продление обновляет файлы «на месте», панели
        достаточно reload.
        """
        panel_domain = get_settings().domain
        if not panel_domain:
            return {"success": False, "message": "Panel domain is not configured"}
        if not wildcard_covers_domain(base_domain, panel_domain):
            return {
                "success": False,
                "message": f"Certificate *.{base_domain} does not cover panel domain {panel_domain}",
            }

        lineage = await self._find_cert_lineage(base_domain)
        if not lineage:
            return {"success": False, "message": "Certificate files not found in /etc/letsencrypt/live"}
        _, lineage_dir = lineage

        try:
            await asyncio.to_thread(self._link_panel_cert, panel_domain, lineage_dir)
        except OSError as e:
            logger.error(f"Failed to link panel cert to wildcard lineage: {e}")
            return {"success": False, "message": f"Failed to link certificate: {e}"}

        ok, detail = await self._reload_panel_nginx()
        if not ok:
            return {"success": False, "message": f"Certificate linked, but nginx reload failed: {detail}"}

        logger.info(f"Wildcard certificate *.{base_domain} applied to panel ({panel_domain})")
        return {"success": True, "message": f"Certificate applied to panel ({panel_domain})"}

    def _link_panel_cert(self, panel_domain: str, lineage_dir: Path) -> None:
        live_path = LETSENCRYPT_LIVE / panel_domain

        if live_path.is_symlink():
            if live_path.exists() and live_path.resolve() == lineage_dir.resolve():
                return
            live_path.unlink()
        elif live_path.exists():
            if live_path.resolve() == lineage_dir.resolve():
                return
            # Собственная standalone-линия панели. Убираем её вместе с
            # renewal-конфигом: иначе ночной certbot renew этой линии перепишет
            # симлинки внутри каталога wildcard-линии на свой архив.
            live_path.rename(self._free_backup_path(live_path.parent, f"{panel_domain}.pre-wildcard"))
            renewal_conf = LETSENCRYPT_RENEWAL / f"{panel_domain}.conf"
            if renewal_conf.exists():
                renewal_conf.rename(
                    self._free_backup_path(renewal_conf.parent, f"{panel_domain}.conf.pre-wildcard")
                )

        live_path.symlink_to(lineage_dir)

    @staticmethod
    def _free_backup_path(parent: Path, name: str) -> Path:
        candidate = parent / name
        counter = 2
        while candidate.exists() or candidate.is_symlink():
            candidate = parent / f"{name}-{counter}"
            counter += 1
        return candidate

    async def _reload_panel_nginx(self) -> tuple[bool, str]:
        def _reload() -> tuple[int, str]:
            client = docker.from_env()
            container = client.containers.get(PANEL_NGINX_CONTAINER)
            # nginx -s reload возвращает 0 даже при битом конфиге (сигнал ушёл,
            # мастер молча остаётся на старом) — валидируем заранее
            code, output = container.exec_run(["nginx", "-t"])
            if code != 0:
                return code, (output or b"").decode(errors="replace")
            code, output = container.exec_run(["nginx", "-s", "reload"])
            return code, (output or b"").decode(errors="replace")

        try:
            code, output = await asyncio.to_thread(_reload)
        except Exception as e:
            return False, str(e)
        if code != 0:
            return False, output.strip() or f"exit code {code}"
        return True, "reloaded"

    async def _apply_to_panel_if_enabled(self, base_domain: str, notify: bool = True) -> Optional[dict]:
        """Применить сертификат к панели, если настройка включена.

        Возвращает None, когда настройка выключена или сертификат выпущен на
        другой домен — из нескольких сертификатов панели подходит только её
        собственный. Сбой применения не роняет выпуск/продление: ошибка
        логируется и (в фоновых сценариях) уходит в Telegram.
        """
        if not wildcard_covers_domain(base_domain, get_settings().domain or ""):
            return None

        async with async_session() as db:
            enabled = await self._get_setting(db, USE_FOR_PANEL_SETTING)
            alerts = None
            if notify:
                alerts = (await db.execute(select(AlertSettings).limit(1))).scalar_one_or_none()

        if enabled != "true":
            return None

        try:
            result = await self.apply_to_panel(base_domain)
        except Exception as e:
            logger.error(f"Panel wildcard SSL apply crashed: {e}")
            result = {"success": False, "message": str(e)}

        if not result["success"]:
            logger.error(f"Panel wildcard SSL apply failed: {result['message']}")
            if notify:
                await self._notify(
                    alerts, self._msg_panel_apply_failed(alerts, base_domain, result["message"])
                )
        return result

    # ─── Auto-renew loop ───

    async def _check_and_renew(self):
        async with async_session() as db:
            certs = (await db.execute(
                select(WildcardCertificate).where(WildcardCertificate.auto_renew == True)
            )).scalars().all()
            alerts = (await db.execute(select(AlertSettings).limit(1))).scalar_one_or_none()

            now = datetime.now(timezone.utc)
            for cert in certs:
                if not cert.expiry_date:
                    continue
                days_left = (cert.expiry_date - now).days
                if days_left > cert.renew_days_before:
                    continue

                # Раскатывает продлённый сертификат сверка — она идёт следом в том же проходе
                logger.info(f"Auto-renewing *.{cert.base_domain} ({days_left} days left)")
                ok, msg = await self.renew_certificate(cert.id)
                if not ok:
                    logger.error(f"Auto-renew failed for *.{cert.base_domain}: {msg}")
                    await self._notify(alerts, self._msg_renew_failed(alerts, cert.base_domain, msg))

    # ─── Notifications ───

    @staticmethod
    def _alert_lang(settings: Optional[AlertSettings]) -> str:
        return (settings.language or "en").lower() if settings else "en"

    def _msg_renew_failed(self, settings: Optional[AlertSettings], base_domain: str, reason: str) -> str:
        if self._alert_lang(settings) == "ru":
            return f"Не удалось автоматически продлить сертификат *.{base_domain}:\n{reason}"
        return f"Failed to auto-renew certificate *.{base_domain}:\n{reason}"

    def _msg_deploy_failed(
        self, settings: Optional[AlertSettings], failed: list[dict], attempted: int
    ) -> str:
        lines = self._failure_lines(failed)
        if self._alert_lang(settings) == "ru":
            return (
                f"Сертификаты не развернулись на {len(failed)} из {attempted} нод:\n{lines}\n\n"
                "Панель повторяет раскатку раз в сутки. Новое уведомление об этих нодах "
                "придёт только после продления сертификата или смены настроек раскатки."
            )
        return (
            f"Certificates failed to deploy on {len(failed)} of {attempted} nodes:\n{lines}\n\n"
            "The panel retries the deploy once a day. These nodes will be reported again "
            "only after a certificate renewal or a change of their deploy settings."
        )

    @staticmethod
    def _failure_lines(failed: list[dict]) -> str:
        lines: list[str] = []
        used = 0
        for index, result in enumerate(failed):
            reason = (result.get("message") or "?").strip()[:FAILURE_REASON_CHARS]
            line = f"• {result['server_name']} ({result['domains']}): {reason}"
            if lines and used + len(line) > FAILURE_LIST_CHARS:
                lines.append(f"… +{len(failed) - index}")
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines)

    def _msg_panel_apply_failed(
        self, settings: Optional[AlertSettings], base_domain: str, reason: str
    ) -> str:
        if self._alert_lang(settings) == "ru":
            return f"Сертификат *.{base_domain} не удалось применить к самой панели:\n{reason}"
        return f"Failed to apply certificate *.{base_domain} to the panel itself:\n{reason}"

    async def _notify(self, settings: Optional[AlertSettings], message: str):
        if not settings or not settings.telegram_bot_token or not settings.telegram_chat_id:
            return
        # В тексте — вывод certbot и stderr reload-команд: сообщение с неэкранированным
        # «<» или длиннее лимита Telegram отвергает целиком
        body = html.escape(message[:NOTIFY_TEXT_CHARS], quote=False)
        text = f"\U0001f534 <b>Wildcard SSL</b>\n\n{body}"
        try:
            from app.services.telegram_bot import get_telegram_bot_service
            await get_telegram_bot_service().send_message(
                settings.telegram_bot_token, settings.telegram_chat_id, text, retry_later=True,
            )
        except Exception as e:
            logger.error(f"Wildcard SSL notification failed: {e}")

    # ─── Certbot runner ───

    async def _run_certbot(
        self, base_domain: str, email: str, cf_token: str, force_renewal: bool,
        cert_name: Optional[str] = None,
    ) -> tuple[bool, str]:
        # Записать credentials во временный файл
        cf_ini = tempfile.NamedTemporaryFile(
            mode="w", suffix=".ini", prefix="cloudflare_", delete=False
        )
        try:
            cf_ini.write(f"dns_cloudflare_api_token = {cf_token}\n")
            cf_ini.close()
            os.chmod(cf_ini.name, 0o600)

            cmd = [
                "certbot", "certonly",
                "--non-interactive",
                "--agree-tos",
                "--expand",
                # Переиспользуем приватный ключ при продлении: cert обновляется,
                # ключ остаётся прежним. Это нужно внешним потребителям ключа
                # (anti-DDoS фронт Куратор) — им ключ передаётся один раз, а не
                # каждый цикл продления.
                "--reuse-key",
                "--cert-name", cert_name or base_domain,
                "--dns-cloudflare",
                "--dns-cloudflare-credentials", cf_ini.name,
                "--dns-cloudflare-propagation-seconds", "30",
                "-d", f"*.{base_domain}",
                "-d", base_domain,
            ]
            if email:
                cmd.extend(["--email", email])
            else:
                cmd.append("--register-unsafely-without-email")

            if force_renewal:
                cmd.append("--force-renewal")

            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=300)
            output = (stdout.decode() + "\n" + stderr.decode()).strip()

            if process.returncode == 0:
                return True, output
            else:
                logger.error(f"Certbot failed (exit {process.returncode}): {output}")
                return False, output
        finally:
            try:
                os.unlink(cf_ini.name)
            except OSError:
                pass

    # ─── Helpers ───

    async def _find_cert_lineage(self, base_domain: str) -> Optional[tuple[str, Path]]:
        """Найти актуальную certbot-линию для домена.

        После сбоев certbot может расплодить дубли base_domain-0001, -0002...
        Берём линию с самым поздним сроком; при равенстве предпочитаем ту, у
        которой цел renewal-конфиг (её certbot сможет продлить «на месте»).
        Возвращает (имя_линии, каталог в live) или None.
        """
        live_root = Path("/etc/letsencrypt/live")
        renewal_root = Path("/etc/letsencrypt/renewal")
        if not live_root.exists():
            return None

        oldest = datetime.min.replace(tzinfo=timezone.utc)
        candidates = []
        for d in live_root.iterdir():
            if not d.is_dir():
                continue
            if d.name != base_domain and not d.name.startswith(f"{base_domain}-"):
                continue
            fullchain = d / "fullchain.pem"
            if not (fullchain.exists() and (d / "privkey.pem").exists()):
                continue
            conf = renewal_root / f"{d.name}.conf"
            conf_valid = conf.exists() and conf.stat().st_size > 0
            expiry = await self._read_expiry(fullchain)
            candidates.append((expiry or oldest, conf_valid, d.name, d))

        if not candidates:
            return None

        candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
        _, _, name, path = candidates[0]
        return name, path

    async def _read_cert_files(self, base_domain: str) -> tuple[Optional[str], Optional[str], Optional[datetime]]:
        lineage = await self._find_cert_lineage(base_domain)
        if not lineage:
            return None, None, None

        _, cert_dir = lineage
        fullchain_path = cert_dir / "fullchain.pem"
        privkey_path = cert_dir / "privkey.pem"

        fullchain = fullchain_path.read_text()
        privkey = privkey_path.read_text()
        expiry = await self._read_expiry(fullchain_path)
        return fullchain, privkey, expiry

    async def _read_expiry(self, fullchain_path: Path) -> Optional[datetime]:
        try:
            proc = await asyncio.create_subprocess_exec(
                "openssl", "x509", "-enddate", "-noout", "-in", str(fullchain_path),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await proc.communicate()
            if proc.returncode != 0:
                return None
            expiry_str = out.decode().strip().replace("notAfter=", "")
            return datetime.strptime(expiry_str, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        except Exception as e:
            logger.warning(f"Could not parse cert expiry for {fullchain_path}: {e}")
            return None

    @staticmethod
    async def _get_setting(db, key: str) -> Optional[str]:
        row = (await db.execute(
            select(PanelSettings).where(PanelSettings.key == key)
        )).scalar_one_or_none()
        return row.value if row else None

# ─── Singleton ───

_manager: Optional[WildcardSSLManager] = None


def get_wildcard_ssl_manager() -> WildcardSSLManager:
    global _manager
    if _manager is None:
        _manager = WildcardSSLManager()
    return _manager


def get_issue_status() -> dict:
    return dict(_issue_status)


async def start_wildcard_ssl_manager():
    manager = get_wildcard_ssl_manager()
    await manager.start()


async def stop_wildcard_ssl_manager():
    manager = get_wildcard_ssl_manager()
    await manager.stop()
