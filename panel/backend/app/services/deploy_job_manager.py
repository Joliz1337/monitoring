"""Фоновые задачи авторазвёртывания нод.

Установка ноды по SSH выполняется в фоновой asyncio-задаче, не привязанной к
HTTP-соединению клиента: закрытие вкладки браузера установку не прерывает.
Лог копится в памяти со сквозной нумерацией строк: браузер периодически
запрашивает статус задачи и забирает новые строки по смещению, поэтому обрыв
связи у клиента на установку не влияет — следующий запрос просто продолжит
с того же места.

Ограничение: задача живёт в процессе backend — перезапуск контейнера прервёт
установку (SSH-сессию держит сам backend).
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select

from app.database import async_session_maker
from app.models import Server
from app.services.blocklist_manager import get_blocklist_manager
from app.services.deploy_service import DeployParams, deploy_node
from app.services.node_capabilities import (
    capabilities_from_version,
    remember_capabilities,
)
from app.services.ssh_manager import MAXIMUM_PRESET, RECOMMENDED_PRESET, proxy_to_node
from app.services.time_sync import get_time_sync_service
from app.services.torrent_ban_scope import enroll_folder_newcomers

logger = logging.getLogger(__name__)

# Завершённые задачи держим для переподключения и просмотра результата
FINISHED_TTL_SECONDS = 600
# Защита от разрастания памяти на очень длинных логах установки
LOG_BUFFER_LIMIT = 5000
# Сколько ждать появления ноды, которую панель не ставит сама: после ребута из
# Rescue System (firstboot ставит ОС → нода → docker pull может занять ~30 мин
# на медленном канале) и в полуавтоматическом режиме, где команду запускает оператор
NODE_ONLINE_TIMEOUT = 2400
NODE_POLL_INTERVAL = 10
# Сколько ждать, пока установленная нода начнёт отвечать самой панели. Установщик
# считает ноду готовой по внутреннему API (локальный сокет агента), а панель ходит через
# nginx на 9100 — compose поднимает его только после healthcheck агента, то есть
# заведомо позже выхода установщика. Окно короткое: агент уже здоров, ждём минуты.
NODE_READY_TIMEOUT = 180
NODE_READY_POLL_INTERVAL = 3


def _wildcard_cert_expired(cert) -> bool:
    if not cert.expiry_date:
        return True
    expiry = cert.expiry_date
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry <= datetime.now(timezone.utc)


@dataclass
class PostDeployOptions:
    """Постустановочные шаги, выполняемые после успешного развёртывания."""
    ssh_preset: Optional[str] = None
    new_root_password: Optional[str] = None
    haproxy_profile_id: Optional[int] = None
    firewall_profile_id: Optional[int] = None
    dnat_profile_id: Optional[int] = None
    wildcard_ssl_enabled: bool = False
    wildcard_ssl_reload_cmd: Optional[str] = None
    wildcard_ssl_cert_ids: Optional[list[int]] = None
    remnawave_nginx_profile_id: Optional[int] = None
    remnawave_nginx_domain: Optional[str] = None
    dedicated_cert: bool = False


@dataclass
class DeployJob:
    id: str
    name: str
    host: str
    server_url: str
    proxy_url: Optional[str] = None  # SOCKS5 панель→нода, наследуется созданным сервером
    folder: Optional[str] = None
    ssh_port: Optional[int] = None  # порт, по которому шёл деплой — сохраняется в креды сервера
    # Ключ хоста, принятый при установке по SSH, — закрепляется за созданным сервером
    ssh_host_key: Optional[str] = None
    status: str = "running"  # running | success | error
    log: list[str] = field(default_factory=list)
    # Сквозной номер первой строки в буфере: при переполнении старые строки
    # выбрасываются, а смещения клиентов остаются валидными
    log_offset: int = 0
    exit_code: Optional[int] = None
    server_id: Optional[int] = None
    error: Optional[str] = None
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    task: Optional[asyncio.Task] = None


def _job_info(job: DeployJob) -> dict:
    return {
        "job_id": job.id,
        "name": job.name,
        "host": job.host,
        "status": job.status,
        "exit_code": job.exit_code,
        "server_id": job.server_id,
        "error": job.error,
    }


class DeployJobManager:
    """In-memory реестр фоновых задач развёртывания; лог отдаётся по смещению."""

    def __init__(self) -> None:
        self._jobs: dict[str, DeployJob] = {}

    def _cleanup_finished(self) -> None:
        now = time.time()
        expired = [
            jid for jid, job in self._jobs.items()
            if job.finished_at is not None and now - job.finished_at > FINISHED_TTL_SECONDS
        ]
        for jid in expired:
            self._jobs.pop(jid, None)

    def list_jobs(self) -> list[dict]:
        """Активные и недавно завершённые задачи — для восстановления на фронте."""
        self._cleanup_finished()
        return [
            _job_info(job)
            for job in sorted(self._jobs.values(), key=lambda j: j.started_at)
        ]

    def snapshot(self, job_id: str, offset: int) -> Optional[dict]:
        """Статус задачи и строки лога начиная со сквозного номера `offset`.

        `next_offset` в ответе клиент передаёт в следующий запрос. Если он
        отстал сильнее, чем помещается в буфер, отдаём всё, что ещё хранится.
        """
        job = self._jobs.get(job_id)
        if job is None:
            return None
        start = max(offset - job.log_offset, 0)
        return {
            **_job_info(job),
            "lines": job.log[start:],
            "next_offset": job.log_offset + len(job.log),
        }

    def start(
        self,
        params: DeployParams,
        name: str,
        server_url: str,
        post_opts: PostDeployOptions,
        folder: Optional[str] = None,
        wait_for_manual_install: bool = False,
    ) -> str:
        self._cleanup_finished()
        job_id = uuid.uuid4().hex
        job = DeployJob(
            id=job_id,
            name=name,
            host=params.host,
            server_url=server_url,
            proxy_url=params.socks5_proxy,
            folder=folder,
            ssh_port=None if wait_for_manual_install else params.ssh_port,
        )
        self._jobs[job_id] = job
        runner = (
            self._run_manual(job, post_opts)
            if wait_for_manual_install
            else self._run(job, params, post_opts)
        )
        job.task = asyncio.create_task(runner)
        return job_id

    def _log(self, job: DeployJob, line: str) -> None:
        job.log.append(line)
        overflow = len(job.log) - LOG_BUFFER_LIMIT
        if overflow > 0:
            del job.log[:overflow]
            job.log_offset += overflow

    def _finish(self, job: DeployJob, status: str, error: Optional[str] = None) -> None:
        job.status = status
        if error and not job.error:
            job.error = error
        job.finished_at = time.time()

    def _fail(self, job: DeployJob, message: str) -> None:
        """Завершает задачу ошибкой: причина видна и в логе, и в поле error."""
        self._log(job, f"[ERROR] {message}")
        self._finish(job, "error", message)

    async def _run(
        self,
        job: DeployJob,
        params: DeployParams,
        post_opts: PostDeployOptions,
    ) -> None:
        try:
            async for event in deploy_node(params):
                etype = event.get("type")
                if etype == "done":
                    if event.get("rescue"):
                        # Ключ хоста Rescue System установленной ОС не принадлежит — не запоминаем
                        await self._on_rescue_reboot(job, params, post_opts)
                    else:
                        job.ssh_host_key = event.get("host_key")
                        await self._on_install_done(job, event.get("exit_code", 1), post_opts)
                    return
                if etype == "error":
                    self._fail(job, event.get("message", "Неизвестная ошибка"))
                    return
                self._log(job, event.get("line", ""))
            # Поток закончился без терминального события — трактуем как сбой
            self._fail(job, "Установка прервалась без кода завершения")
        except asyncio.CancelledError:
            self._fail(job, "Установка отменена")
            raise
        except Exception as exc:  # noqa: BLE001 — верхняя граница фоновой задачи
            logger.error("Deploy job %s failed: %s", job.id, exc)
            self._fail(job, str(exc))

    async def _on_install_done(
        self,
        job: DeployJob,
        exit_code: int,
        post_opts: PostDeployOptions,
        node_online: bool = False,
    ) -> None:
        job.exit_code = exit_code
        if exit_code != 0:
            self._finish(job, "error")
            return

        try:
            server_id = await self._create_server(
                job.name, job.server_url, job.proxy_url, job.ssh_port,
                folder=job.folder,
                dedicated_cert=post_opts.dedicated_cert,
                ssh_host_key=job.ssh_host_key,
            )
        except Exception as exc:  # noqa: BLE001 — финальная граница создания сервера
            logger.error("Deploy job %s: create server failed: %s", job.id, exc)
            self._fail(job, f"Установка прошла, но не удалось добавить сервер: {exc}")
            return

        job.server_id = server_id
        # Постшаги ходят к ноде по mTLS — сперва убеждаемся, что она отвечает
        if not node_online:
            await self._wait_node_ready(job, server_id)
        await self._post_install(job, server_id, post_opts)
        await self._bind_profiles(job, server_id, post_opts)
        # Сертификат раскатывается строго до nginx-синка: конфиг профиля
        # ссылается на пути сертификата, без него nginx -t на ноде провалится
        await self._apply_wildcard_ssl(job, server_id, post_opts)
        await self._bind_remnawave_nginx(job, server_id, post_opts)
        self._finish(job, "success")

    async def _run_manual(self, job: DeployJob, post_opts: PostDeployOptions) -> None:
        """Полуавтоматический режим: команду установки оператор запускает на сервере
        сам, панель по SSH не ходит — ждёт ноду и доделывает то, что скриптом не
        ставится (SSH-пресет, пароль root, привязка к профилям)."""
        try:
            await self._await_node_then_finish(
                job, post_opts,
                intro="[panel] Жду, пока нода установится по скопированной команде "
                      "(до 40 мин). После её появления применю SSH-настройки и профили...",
                timeout_message="Нода не появилась за отведённое время (~40 мин). "
                                "Проверьте, что команда установки выполнена на сервере, "
                                "и нажмите «Ждать ноду» ещё раз.",
            )
        except asyncio.CancelledError:
            self._fail(job, "Ожидание отменено")
            raise
        except Exception as exc:  # noqa: BLE001 — верхняя граница фоновой задачи
            logger.error("Manual deploy job %s failed: %s", job.id, exc)
            self._fail(job, str(exc))

    async def _on_rescue_reboot(
        self,
        job: DeployJob,
        params: DeployParams,
        post_opts: PostDeployOptions,
    ) -> None:
        """Rescue-сценарий: ОС поставлена, сервер ушёл в ребут. Нода доустановится
        сама (firstboot) с тем же NODE_SECRET."""
        await self._await_node_then_finish(
            job, post_opts,
            intro="[panel] ОС установлена, сервер перезагружается. Нода доустановится "
                  "автоматически — ожидаю её появления (до 40 мин)...",
            timeout_message="Нода не появилась за отведённое время (~40 мин). "
                            "ОС установлена — проверьте сервер вручную.",
        )

    async def _await_node_then_finish(
        self,
        job: DeployJob,
        post_opts: PostDeployOptions,
        intro: str,
        timeout_message: str,
    ) -> None:
        """Ждёт появления ноды, которую панель не ставила сама, затем выполняет
        обычные постустановочные шаги (создание записи, SSH-пресет, профили)."""
        self._log(job, intro)

        # Транзиентный объект (без записи в БД) — только чтобы поллить ноду по mTLS.
        # Реальную запись создаём через _create_server, когда нода ответит.
        probe = Server(
            name=job.name,
            url=job.server_url.rstrip("/"),
            api_key=None,
            proxy_url=job.proxy_url,
            pki_enabled=True,
            uses_shared_cert=True,
        )

        if not await self._wait_node_online(job, probe):
            self._fail(job, timeout_message)
            return

        # Нода онлайн — дальше тот же путь, что и при обычном успешном деплое
        await self._on_install_done(job, 0, post_opts, node_online=True)

    async def _wait_node_ready(self, job: DeployJob, server_id: int) -> None:
        """Ждёт, пока свежепоставленная нода начнёт отвечать панели по mTLS.

        Установщик выходит, как только ему ответил внутренний API ноды (сокет агента),
        а панель ходит через nginx на 9100 — тот стартует только после
        healthcheck агента и в этот момент ещё не слушает. Без ожидания постшаги
        уходят в закрытый порт, и раскатка wildcard-сертификата теряется совсем:
        повторов у неё, в отличие от синхронизации профилей, нет.
        """
        async with async_session_maker() as db:
            result = await db.execute(select(Server).where(Server.id == server_id))
            server = result.scalar_one_or_none()
        if not server:
            return

        ready = await self._wait_node_online(
            job, server, timeout=NODE_READY_TIMEOUT, interval=NODE_READY_POLL_INTERVAL,
        )
        if not ready:
            self._log(job, f"[panel] Нода не ответила панели за {NODE_READY_TIMEOUT // 60} мин — "
                           "продолжаю настройку, часть шагов может не примениться")

    async def _wait_node_online(
        self,
        job: DeployJob,
        server: Server,
        timeout: float = NODE_ONLINE_TIMEOUT,
        interval: float = NODE_POLL_INTERVAL,
    ) -> bool:
        """Поллит /api/version ноды до ответа или таймаута. True — нода поднялась.
        Периодическая строка в логе показывает оператору, что ожидание идёт."""
        deadline = time.time() + timeout
        attempt = 0
        while time.time() < deadline:
            try:
                info = await proxy_to_node(server, "GET", "/api/version", timeout=10.0)
                # Единственный момент, когда панель уже говорит с новой нодой, а
                # записи о её правах ещё нет: без этого вся пост-настройка ниже
                # упёрлась бы в пачку отказов
                found, caps = capabilities_from_version(info)
                if found:
                    await remember_capabilities(server.id, caps)
                self._log(job, "[panel] Нода онлайн — продолжаю настройку")
                return True
            except Exception:  # noqa: BLE001 — нода ещё грузится, любой сбой = ещё не готова
                pass
            attempt += 1
            if attempt % 3 == 0:
                remaining = max(0, int(deadline - time.time()))
                self._log(job, f"[panel] Жду ноду... осталось ~{remaining // 60} мин")
            await asyncio.sleep(interval)
        return False

    async def _create_server(
        self,
        name: str,
        url: str,
        proxy_url: Optional[str],
        ssh_port: Optional[int] = None,
        folder: Optional[str] = None,
        dedicated_cert: bool = False,
        ssh_host_key: Optional[str] = None,
    ) -> int:
        """Создаёт запись ноды после успешной установки (mTLS: shared cert или
        одноразовый персональный сертификат)."""
        async with async_session_maker() as db:
            result = await db.execute(select(Server).order_by(Server.position.desc()))
            last = result.scalars().first()
            server = Server(
                name=name,
                url=url.rstrip("/"),
                api_key=None,
                proxy_url=proxy_url,
                folder=folder,
                pki_enabled=True,
                uses_shared_cert=not dedicated_cert,
                dedicated_cert=dedicated_cert,
                ssh_port=ssh_port,
                ssh_host_key=ssh_host_key,
                position=(last.position + 1) if last else 0,
            )
            db.add(server)
            await db.commit()
            await db.refresh(server)
            server_id = server.id
            await enroll_folder_newcomers(db, folder, [server_id])

        blocklist = get_blocklist_manager()
        asyncio.ensure_future(blocklist.sync_single_node_by_id(server_id))
        blocklist.request_allowlist_push()
        asyncio.ensure_future(get_time_sync_service().sync_single_server(server_id))
        return server_id

    async def _post_install(
        self,
        job: DeployJob,
        server_id: int,
        post_opts: PostDeployOptions,
    ) -> None:
        """SSH-пресет и смена пароля root через API ноды. Best-effort."""
        if not post_opts.ssh_preset and not post_opts.new_root_password:
            return

        async with async_session_maker() as db:
            result = await db.execute(select(Server).where(Server.id == server_id))
            server = result.scalar_one_or_none()
        if not server:
            return

        self._log(job, "[panel] Применение SSH-настроек через API ноды...")

        if post_opts.ssh_preset:
            preset = RECOMMENDED_PRESET if post_opts.ssh_preset == "recommended" else MAXIMUM_PRESET
            label = "рекомендуемый" if post_opts.ssh_preset == "recommended" else "максимальный"
            try:
                await proxy_to_node(server, "POST", "/api/ssh/config", preset["ssh"], timeout=30.0)
                self._log(job, f"[panel] SSH-конфиг применён (пресет: {label})")
                # Ленивый импорт — как в _bind_profiles, чтобы не тянуть роутер на уровне модуля
                from app.routers.ssh_security import _cache_sshd_port, _valid_port
                await _cache_sshd_port(server_id, _valid_port(preset["ssh"].get("port")))
            except Exception as exc:  # noqa: BLE001 — best-effort постшаг
                self._log(job, f"[panel] SSH-конфиг не применён: {exc}")
            try:
                await proxy_to_node(
                    server, "POST", "/api/ssh/fail2ban/config", preset["fail2ban"],
                    timeout=120.0, use_apply_client=True,
                )
                self._log(job, "[panel] fail2ban настроен")
            except Exception as exc:  # noqa: BLE001 — best-effort постшаг
                self._log(job, f"[panel] fail2ban не настроен: {exc}")

        if post_opts.new_root_password:
            try:
                await proxy_to_node(
                    server, "POST", "/api/ssh/password",
                    {"user": "root", "password": post_opts.new_root_password},
                    timeout=120.0, use_apply_client=True,
                )
                self._log(job, "[panel] Пароль root изменён")
            except Exception as exc:  # noqa: BLE001 — best-effort постшаг
                self._log(job, f"[panel] Не удалось сменить пароль root: {exc}")

    async def _bind_profiles(
        self,
        job: DeployJob,
        server_id: int,
        post_opts: PostDeployOptions,
    ) -> None:
        """Привязка к HAProxy/Firewall/DNAT-профилям. Best-effort, результат в лог."""
        if (
            post_opts.haproxy_profile_id is None
            and post_opts.firewall_profile_id is None
            and post_opts.dnat_profile_id is None
        ):
            return

        # Ленивый импорт — роутеры профилей зависят от своих сервисов,
        # импорт на уровне модуля создал бы цикл
        from app.routers.dnat_profiles import _bg_sync_profile as dnat_sync
        from app.routers.firewall_profiles import _bg_sync_profile as firewall_sync
        from app.routers.haproxy_profiles import _bg_sync_server_start as haproxy_sync_server
        from app.services.dnat_profile_sync import link_server_to_profile as link_dnat_profile

        if post_opts.haproxy_profile_id is not None:
            try:
                async with async_session_maker() as db:
                    result = await db.execute(select(Server).where(Server.id == server_id))
                    server = result.scalar_one_or_none()
                    if server:
                        server.active_haproxy_profile_id = post_opts.haproxy_profile_id
                        server.haproxy_sync_status = "pending"
                        await db.commit()
                asyncio.ensure_future(
                    haproxy_sync_server(post_opts.haproxy_profile_id, server_id)
                )
                self._log(job, "[panel] Привязан к HAProxy-профилю")
            except Exception as exc:  # noqa: BLE001 — best-effort постшаг
                self._log(job, f"[panel] HAProxy-профиль не привязан: {exc}")

        if post_opts.firewall_profile_id is not None:
            try:
                async with async_session_maker() as db:
                    result = await db.execute(select(Server).where(Server.id == server_id))
                    server = result.scalar_one_or_none()
                    if server:
                        server.active_firewall_profile_id = post_opts.firewall_profile_id
                        server.firewall_sync_status = "pending"
                        await db.commit()
                asyncio.ensure_future(
                    firewall_sync(post_opts.firewall_profile_id, server_ids=[server_id])
                )
                self._log(job, "[panel] Привязан к Firewall-профилю")
            except Exception as exc:  # noqa: BLE001 — best-effort постшаг
                self._log(job, f"[panel] Firewall-профиль не привязан: {exc}")

        if post_opts.dnat_profile_id is not None:
            try:
                async with async_session_maker() as db:
                    result = await db.execute(select(Server).where(Server.id == server_id))
                    server = result.scalar_one_or_none()
                    if server:
                        await link_dnat_profile(server, post_opts.dnat_profile_id, db)
                        await db.commit()
                asyncio.ensure_future(
                    dnat_sync(post_opts.dnat_profile_id, server_ids=[server_id])
                )
                self._log(job, "[panel] Привязан к DNAT-профилю")
            except Exception as exc:  # noqa: BLE001 — best-effort постшаг
                self._log(job, f"[panel] DNAT-профиль не привязан: {exc}")

    async def _apply_wildcard_ssl(
        self,
        job: DeployJob,
        server_id: int,
        post_opts: PostDeployOptions,
    ) -> None:
        """Включение сервера в Wildcard SSL и раскатка выбранных сертификатов.
        Best-effort: настройки сохраняются в любом случае, раскатку можно повторить
        со страницы Wildcard SSL."""
        if not post_opts.wildcard_ssl_enabled:
            return

        # Ленивые импорты — как в _bind_profiles, чтобы не тянуть на уровне модуля
        from app.models import WildcardCertificate
        from app.services.node_capabilities import Capability, server_allows
        from app.services.wildcard_ssl import (
            get_wildcard_ssl_manager, linked_certificates, replace_certificate_links,
        )

        try:
            async with async_session_maker() as db:
                result = await db.execute(select(Server).where(Server.id == server_id))
                server = result.scalar_one_or_none()
                if not server:
                    return
                server.wildcard_ssl_enabled = True
                if post_opts.wildcard_ssl_reload_cmd:
                    server.wildcard_ssl_reload_cmd = post_opts.wildcard_ssl_reload_cmd
                cert_ids = post_opts.wildcard_ssl_cert_ids
                if cert_ids is None:
                    cert_ids = list((await db.execute(select(WildcardCertificate.id))).scalars().all())
                await replace_certificate_links(db, [server_id], cert_ids)
                # Коммит до раскатки: deploy_to_node читает команду из объекта сервера
                await db.commit()

                linked = (await linked_certificates(db, [server_id])).get(server_id, [])
            self._log(job, "[panel] Сервер включён в Wildcard SSL")

            valid = [c for c in linked if not _wildcard_cert_expired(c)]
            if not valid:
                self._log(job, "[panel] Действующего wildcard-сертификата нет — "
                               "раскатайте его позже со страницы Wildcard SSL")
                return
            if not server_allows(server, Capability.SSL, write=True):
                self._log(job, "[panel] Нода закрыла раздел SSL — раскатка сертификата пропущена")
                return

            result = await get_wildcard_ssl_manager().deploy_to_node(server, valid)
            if result.get("success"):
                self._log(job, "[panel] Wildcard-сертификат раскатан")
            else:
                self._log(job, f"[panel] Wildcard-сертификат не раскатан: {result.get('message', '')}")
        except Exception as exc:  # noqa: BLE001 — best-effort постшаг
            self._log(job, f"[panel] Wildcard SSL не настроен: {exc}")

    async def _bind_remnawave_nginx(
        self,
        job: DeployJob,
        server_id: int,
        post_opts: PostDeployOptions,
    ) -> None:
        """Привязка к nginx-профилю Remnawave и немедленный синк конфига. Best-effort."""
        if post_opts.remnawave_nginx_profile_id is None:
            return

        from app.models import RemnawaveNginxProfile
        from app.services.remnawave_nginx_sync import (
            NginxLinkError,
            apply_server_link,
            sync_profile_to_servers,
        )

        try:
            async with async_session_maker() as db:
                profile = await db.get(RemnawaveNginxProfile, post_opts.remnawave_nginx_profile_id)
                result = await db.execute(select(Server).where(Server.id == server_id))
                server = result.scalar_one_or_none()
                if not profile or not server:
                    self._log(job, "[panel] Nginx-профиль Remnawave не привязан: профиль не найден")
                    return
                apply_server_link(profile, server, post_opts.remnawave_nginx_domain)
                await db.commit()
                self._log(job, "[panel] Привязан к nginx-профилю Remnawave")

                # await вместо ensure_future: результат синка попадает в лог установки
                results = await sync_profile_to_servers(
                    profile, db, server_ids=[server_id], ensure_started=True
                )
            if results and results[0].success:
                self._log(job, "[panel] Nginx-конфиг Remnawave раскатан")
            else:
                message = results[0].message if results else "нода не ответила"
                self._log(job, f"[panel] Nginx-конфиг Remnawave не раскатан: {message}")
        except NginxLinkError as exc:
            self._log(job, f"[panel] Nginx-профиль Remnawave не привязан: {exc}")
        except Exception as exc:  # noqa: BLE001 — best-effort постшаг
            self._log(job, f"[panel] Nginx-профиль Remnawave не привязан: {exc}")


_manager = DeployJobManager()


def get_deploy_job_manager() -> DeployJobManager:
    return _manager
