import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import delete, select, update

from app.database import async_session
from app.models import (
    RemnawaveSettings,
    RemnawaveUserCache,
    Server,
    TorrentBlockerBan,
    TorrentBlockerSettings,
)
from app.services.http_client import get_external_client, get_node_client, node_auth_headers
from app.services.node_capabilities import Capability, server_allows
from app.services.remnawave_api import RemnawaveAPI, RemnawaveAPIError
from app.services.torrent_ban_scope import (
    LIVE_THRESHOLD_SECONDS,
    MIN_NODE_VERSION_PORT_BAN,
    BanScope,
    NodeBan,
    is_node_live,
    node_supports_port_ban,
)
from app.services.torrent_dest_ban import hold_seconds
from app.services.torrent_dest_ban_sender import RelaySend, get_dest_ban_sender

logger = logging.getLogger(__name__)

PAGE_SIZE = 500
BAN_RETENTION_DAYS = 35
SEND_CONCURRENCY = 30  # макс параллельных POST к нодам — без лимита 100+ одновременных запросов забивают keepalive-пул и роняют поток метрик
WEBHOOK_CONCURRENCY = 20


@dataclass
class BanTarget:
    """IP-кандидат на бан вместе с данными пользователя для вебхук-уведомления."""
    ip: str
    user_id: Optional[int] = None
    user_uuid: Optional[str] = None
    username: Optional[str] = None
    node_name: Optional[str] = None
    node_country: Optional[str] = None
    telegram_id: Optional[int] = None
    short_uuid: Optional[str] = None
    detection: Optional[dict] = None
    remnawave_block: Optional[dict] = None


@dataclass(frozen=True)
class NodeUnban:
    lifted: bool = False
    # Нода без команды разбана сняла только бан всего IP
    whole_ip_only: bool = False
    error: str = ""


class TorrentBlockerService:
    def __init__(self):
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    async def start(self):
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info("Torrent blocker service started")

    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("Torrent blocker service stopped")

    async def _loop(self):
        await asyncio.sleep(30)
        while self._running:
            await asyncio.sleep(await self._iteration())

    async def _iteration(self) -> int:
        """Один виток цикла; ответ — пауза до следующего в секундах."""
        interval = 300
        # До проверки выключателя и до запроса отчётов: выключенный блокировщик и виток без
        # поимок тоже должны донести до релеев изменившийся список запрещённых адресов
        try:
            await get_dest_ban_sender().sync_if_changed()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Torrent blocker destination list sync error: {e}")
        try:
            settings = await self._get_settings()
            if settings and settings.enabled:
                await self._poll_cycle()
                interval = max(60, settings.poll_interval_minutes * 60)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Torrent blocker cycle error: {e}")
        return interval

    async def _get_settings(self) -> Optional[TorrentBlockerSettings]:
        async with async_session() as db:
            result = await db.execute(select(TorrentBlockerSettings).limit(1))
            return result.scalar_one_or_none()

    async def _get_remnawave_api(self) -> Optional[RemnawaveAPI]:
        async with async_session() as db:
            result = await db.execute(select(RemnawaveSettings).limit(1))
            rw = result.scalar_one_or_none()
            if not rw or not rw.api_url or not rw.api_token:
                return None
            return RemnawaveAPI(rw.api_url, rw.api_token, rw.cookie_secret, rw.verify_tls)

    async def _fetch_all_reports(self, api: RemnawaveAPI) -> list[dict]:
        all_records: list[dict] = []
        start = 0
        while True:
            page = await api.get_torrent_blocker_reports(start=start, size=PAGE_SIZE)
            records = page.get("records", [])
            all_records.extend(records)
            total = page.get("total", 0)
            if len(all_records) >= total or not records:
                break
            start += PAGE_SIZE
        return all_records

    @staticmethod
    def _extract_ban_targets(records: list[dict]) -> list[BanTarget]:
        seen: set[str] = set()
        targets: list[BanTarget] = []
        for record in records:
            report = record.get("report", {})
            action = report.get("actionReport", {})
            xray = report.get("xrayReport", {})
            ip_str = action.get("ip", "")
            if not ip_str:
                # Фолбэк: source из xrayReport (формат ip:port)
                source = xray.get("source") or ""
                if ":" in source:
                    ip_str = source.rsplit(":", 1)[0]
            if not ip_str:
                continue
            try:
                ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if ip_str in seen:
                continue
            seen.add(ip_str)
            user = record.get("user", {})
            node = record.get("node", {})
            targets.append(BanTarget(
                ip=ip_str,
                user_id=record.get("userId"),
                username=user.get("username") or None,
                node_name=node.get("name") or None,
                node_country=node.get("countryCode") or None,
                detection={
                    "protocol": xray.get("protocol") or None,
                    "network": xray.get("network") or None,
                    "source": xray.get("source") or None,
                    "destination": xray.get("destination") or None,
                    "inbound_tag": xray.get("inboundTag") or None,
                    "inbound_name": xray.get("inboundName") or None,
                    "outbound_tag": xray.get("outboundTag") or None,
                    "detected_at": action.get("processedAt") or None,
                },
                remnawave_block={
                    "blocked": action.get("blocked"),
                    "block_duration_seconds": action.get("blockDuration"),
                    "will_unblock_at": action.get("willUnblockAt") or None,
                },
            ))
        return targets

    async def _enrich_targets(self, targets: list[BanTarget]):
        """Подтянуть данные пользователей из кэша Remnawave по числовому id.

        Поле `uuid` в вебхуке осталось ради совместимости с получателями: в Remnawave 3.x
        его больше нет ни в одном ответе API, и подставить его неоткуда — там будет null.
        """
        user_ids = {t.user_id for t in targets if t.user_id}
        if not user_ids:
            return
        async with async_session() as db:
            rows = (await db.execute(
                select(
                    RemnawaveUserCache.email,
                    RemnawaveUserCache.uuid,
                    RemnawaveUserCache.telegram_id,
                    RemnawaveUserCache.short_uuid,
                    RemnawaveUserCache.username,
                ).where(RemnawaveUserCache.email.in_(user_ids))
            )).all()
        by_user_id = {row.email: row for row in rows}
        for target in targets:
            row = by_user_id.get(target.user_id)
            if not row:
                continue
            target.user_uuid = row.uuid
            target.telegram_id = row.telegram_id
            target.short_uuid = target.short_uuid or row.short_uuid
            target.username = target.username or row.username

    async def _send_webhooks(
        self, targets: list[BanTarget], settings: TorrentBlockerSettings,
        ban_seconds: int, ban_at: datetime,
    ) -> int:
        url = (settings.webhook_url or "").strip()
        if not url:
            return 0

        secret = (settings.webhook_secret or "").encode("utf-8")
        delay_seconds = max(0, settings.webhook_delay_seconds or 0)
        scheduled_at = datetime.now(timezone.utc).isoformat()
        client = get_external_client()
        sem = asyncio.Semaphore(WEBHOOK_CONCURRENCY)

        async def _send_one(target: BanTarget) -> bool:
            payload = {
                "event": "torrent_ban_scheduled",
                "ip": target.ip,
                "user": {
                    "id": target.user_id,
                    "uuid": target.user_uuid,
                    "short_uuid": target.short_uuid,
                    "username": target.username,
                    "telegram_id": target.telegram_id,
                },
                "node": {"name": target.node_name, "country": target.node_country},
                "detection": target.detection,
                "remnawave_block": target.remnawave_block,
                "ban_duration_seconds": ban_seconds,
                "delay_seconds": delay_seconds,
                "ban_at": ban_at.isoformat(),
                "scheduled_at": scheduled_at,
            }
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if secret:
                signature = hmac.new(secret, body, hashlib.sha256).hexdigest()
                headers["X-Signature"] = f"sha256={signature}"
            async with sem:
                try:
                    response = await client.post(url, content=body, headers=headers)
                    if response.status_code < 400:
                        return True
                    logger.warning(f"Torrent blocker webhook for {target.ip}: HTTP {response.status_code}")
                    return False
                except Exception as e:
                    logger.warning(f"Torrent blocker webhook for {target.ip} failed: {e}")
                    return False

        results = await asyncio.gather(*[_send_one(t) for t in targets])
        return sum(1 for ok in results if ok)

    @classmethod
    def _plan_bans(
        cls, servers: list[Server], scope: BanScope, cutoff: datetime,
    ) -> list[tuple[Server, NodeBan]]:
        planned = [(s, ban) for s in servers if (ban := scope.ban_for(s.id, s.folder)) is not None]

        # Слать бан только на живые ноды: мёртвые лишь висят до таймаута 20с и тормозят
        # весь цикл (gather ждёт всех). Живость — по свежести last_seen от сборщика метрик.
        live = [(s, ban) for s, ban in planned if is_node_live(s, cutoff)]
        allowed = [(s, ban) for s, ban in live if server_allows(s, Capability.IPSET, write=True)]

        # Бан всего IP вместо непонятого нодой бана по портам отрезал бы клиенту все серверы моста
        targets: list[tuple[Server, NodeBan]] = []
        outdated: list[str] = []
        for server, ban in allowed:
            if ban.whole_ip or node_supports_port_ban(server.node_version):
                targets.append((server, ban))
            else:
                outdated.append(server.name)

        skipped_dead = len(planned) - len(live)
        if skipped_dead:
            logger.info(f"Torrent blocker: skipping {skipped_dead} offline node(s)")
        skipped_denied = len(live) - len(allowed)
        if skipped_denied:
            logger.info(f"Torrent blocker: skipping {skipped_denied} node(s) with IP blocking closed")
        if outdated:
            logger.warning(
                f"Torrent blocker: skipping port ban on node(s) older than "
                f"{MIN_NODE_VERSION_PORT_BAN}: {', '.join(outdated)}"
            )
        return targets

    async def _send_to_relays(self, ips: list[str], timeout: int, sem: asyncio.Semaphore) -> RelaySend:
        """Запрет назначений релеям; его сбой не должен стоить банов на нодах."""
        try:
            return await get_dest_ban_sender().send_catch(ips, timeout, sem)
        except Exception as e:
            logger.error(f"Torrent blocker destination ban send failed: {e}")
            return RelaySend()

    async def _active_servers(self) -> list[Server]:
        async with async_session() as db:
            result = await db.execute(
                select(Server).where(Server.is_active == True)  # noqa: E712
            )
            return list(result.scalars().all())

    async def _send_to_nodes(
        self, ips: list[str], ban_seconds: int, scope: BanScope, sem: asyncio.Semaphore,
    ) -> dict[int, dict]:
        servers = await self._active_servers()
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=LIVE_THRESHOLD_SECONDS)
        targets = self._plan_bans(servers, scope, cutoff)
        if not targets:
            logger.warning("No live target nodes for torrent blocker bans")
            return {}

        async def _send_one(server: Server, ban: NodeBan) -> dict:
            if ban.whole_ip:
                path = "/api/ipset/bulk-add"
                payload = {"ips": ips, "permanent": False, "direction": "in", "timeout": ban_seconds}
            else:
                path = "/api/ipset/port-ban"
                payload = {"ips": ips, "ports": list(ban.ports), "timeout": ban_seconds}
            async with sem:
                try:
                    client = get_node_client(server)
                    response = await client.post(
                        f"{server.url}{path}",
                        headers=node_auth_headers(server),
                        json=payload,
                        timeout=20.0,
                    )
                    if response.status_code == 200:
                        data = response.json()
                        return {"success": True, "added": data.get("added", 0)}
                    return {"success": False, "error": f"HTTP {response.status_code}"}
                except Exception as e:
                    return {"success": False, "error": str(e)}

        results_list = await asyncio.gather(*[_send_one(s, ban) for s, ban in targets])
        return {s.id: r for (s, _), r in zip(targets, results_list)}

    async def _poll_cycle(self):
        if self._lock.locked():
            return
        async with self._lock:
            settings = await self._get_settings()
            if not settings or not settings.enabled:
                return

            api = await self._get_remnawave_api()
            if not api:
                logger.warning("Torrent blocker: Remnawave API not configured")
                await self._update_status("error", "Remnawave API not configured", 0, 0)
                return

            try:
                records = await self._fetch_all_reports(api)
                if not records:
                    await self._update_status("no_reports", "No reports", 0, 0)
                    await api.close()
                    return

                targets = self._extract_ban_targets(records)
                if not targets:
                    await self._update_status("no_reports", "Reports found but no valid IPs", len(records), 0)
                    await api.close()
                    return

                scope = BanScope.from_settings(settings)
                ban_seconds = settings.ban_duration_minutes * 60
                ips = [t.ip for t in targets]

                # Вебхук-предупреждение + грейс-период: уведомляем бота о грядущем бане,
                # ждём задержку, затем баним. Сбой вебхука бан не отменяет (fail-open).
                webhook_sent = None
                if settings.webhook_enabled and (settings.webhook_url or "").strip():
                    delay_seconds = max(0, settings.webhook_delay_seconds or 0)
                    ban_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
                    await self._enrich_targets(targets)
                    webhook_sent = await self._send_webhooks(targets, settings, ban_seconds, ban_at)
                    if delay_seconds > 0:
                        await asyncio.sleep(delay_seconds)

                # Один ограничитель на баны и на запрет назначений: релей получает оба запроса
                sem = asyncio.Semaphore(SEND_CONCURRENCY)
                node_results, relays = await asyncio.gather(
                    self._send_to_nodes(ips, ban_seconds, scope, sem),
                    self._send_to_relays(ips, hold_seconds(ban_seconds, settings.dest_ban_days), sem),
                )

                successful = sum(1 for r in node_results.values() if r.get("success"))
                failed = len(node_results) - successful
                # Релей идёт в счёт, только если запрет на нём что-то изменил: иначе при молчащих нодах
                # отчёты Remnawave стёрлись бы, а бан на нодах уже нечем было бы повторить
                applied = successful > 0 or relays.applied > 0

                if applied:
                    await self._record_bans(ips, ban_seconds)
                    try:
                        await api.truncate_torrent_blocker_reports()
                    except RemnawaveAPIError as e:
                        logger.error(f"Failed to truncate reports: {e}")

                if failed:
                    for sid, r in node_results.items():
                        if not r.get("success"):
                            logger.warning(f"Torrent blocker: node {sid} failed: {r.get('error')}")

                msg = f"Banned {len(ips)} IPs on {successful}/{successful + failed} nodes"
                if relays.sent:
                    msg += f"; dest-ban relays {relays.succeeded}/{relays.sent}"
                if webhook_sent is not None:
                    msg += f"; webhooks {webhook_sent}/{len(targets)}"
                status = "success" if applied else "error"
                await self._update_status(status, msg, len(records), len(ips))
                logger.info(f"Torrent blocker: {msg}")

            except RemnawaveAPIError as e:
                logger.error(f"Torrent blocker Remnawave error: {e}")
                await self._update_status("error", str(e.message), 0, 0)
            except Exception as e:
                logger.error(f"Torrent blocker unexpected error: {e}")
                await self._update_status("error", str(e), 0, 0)
            finally:
                await api.close()

    async def _record_bans(self, ips: list[str], ban_seconds: int):
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=ban_seconds)
        async with async_session() as db:
            db.add_all([
                TorrentBlockerBan(ip=ip, banned_at=now, expires_at=expires_at)
                for ip in ips
            ])
            cutoff = now - timedelta(days=BAN_RETENTION_DAYS)
            await db.execute(delete(TorrentBlockerBan).where(TorrentBlockerBan.banned_at < cutoff))
            await db.commit()

    async def unban(self, ip: str) -> dict:
        """Досрочно снять бан адреса: на нодах — весь IP и порты, на релеях — запрет назначений."""
        servers = await self._active_servers()
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=LIVE_THRESHOLD_SECONDS)
        # Всем живым, а не по списку «Где банить»: он мог смениться после бана, а запрет
        # назначений держат и релеи, на которых блокировщик не банит
        targets = [
            s for s in servers
            if is_node_live(s, cutoff) and server_allows(s, Capability.IPSET, write=True)
        ]
        sem = asyncio.Semaphore(SEND_CONCURRENCY)
        outcomes = await asyncio.gather(*[self._unban_on_node(s, ip, sem) for s in targets])

        failed: list[str] = []
        for server, outcome in zip(targets, outcomes):
            if outcome.lifted:
                continue
            failed.append(server.name)
            logger.warning(f"Torrent blocker: unban of {ip} on {server.name} failed: {outcome.error}")
        lifted = len(targets) - len(failed)
        # Журнал закрывается, только если бан где-то снят: иначе адрес пропал бы из таблицы,
        # оставаясь забаненным на всех нодах
        if lifted:
            await self._close_ban_records(ip)
        logger.info(f"Torrent blocker: unbanned {ip} on {lifted}/{len(targets)} nodes")
        return {
            "ip": ip,
            "total": len(targets),
            "lifted": lifted,
            "failed": failed,
            "whole_ip_only": [s.name for s, outcome in zip(targets, outcomes) if outcome.whole_ip_only],
            "skipped": len(servers) - len(targets),
        }

    async def _unban_on_node(self, server: Server, ip: str, sem: asyncio.Semaphore) -> NodeUnban:
        client = get_node_client(server)
        headers = node_auth_headers(server)
        async with sem:
            try:
                response = await client.post(
                    f"{server.url}/api/ipset/unban", headers=headers, json={"ips": [ip]}, timeout=20.0,
                )
                # Команды разбана у ноды нет: из трёх видов бана она умеет снять только бан всего IP
                whole_ip_only = response.status_code == 404
                if whole_ip_only:
                    response = await client.post(
                        f"{server.url}/api/ipset/bulk-remove", headers=headers,
                        json={"ips": [ip], "permanent": False, "direction": "in"}, timeout=20.0,
                    )
            except Exception as e:
                return NodeUnban(error=str(e) or type(e).__name__)
        if response.status_code != 200:
            return NodeUnban(error=f"HTTP {response.status_code}")
        return NodeUnban(lifted=True, whole_ip_only=whole_ip_only)

    async def _close_ban_records(self, ip: str):
        now = datetime.now(timezone.utc)
        async with async_session() as db:
            await db.execute(
                update(TorrentBlockerBan)
                .where(TorrentBlockerBan.ip == ip, TorrentBlockerBan.expires_at > now)
                .values(expires_at=now)
            )
            await db.commit()

    async def _update_status(
        self, status: str, message: str, reports_processed: int, ips_banned: int
    ):
        async with async_session() as db:
            result = await db.execute(select(TorrentBlockerSettings).limit(1))
            settings = result.scalar_one_or_none()
            if not settings:
                return
            settings.last_poll_at = datetime.now(timezone.utc)
            settings.last_poll_status = status
            settings.last_poll_message = message
            settings.last_reports_processed = reports_processed
            settings.last_ips_banned = ips_banned
            settings.total_ips_banned = (settings.total_ips_banned or 0) + ips_banned
            settings.total_cycles = (settings.total_cycles or 0) + 1
            await db.commit()

    async def get_status(self) -> dict:
        settings = await self._get_settings()
        if not settings:
            return {
                "running": self._running,
                "enabled": False,
                "last_poll_at": None,
                "last_poll_status": None,
                "last_poll_message": None,
                "last_ips_banned": 0,
                "last_reports_processed": 0,
                "total_ips_banned": 0,
                "total_cycles": 0,
            }
        return {
            "running": self._running,
            "enabled": settings.enabled,
            "last_poll_at": settings.last_poll_at.isoformat() if settings.last_poll_at else None,
            "last_poll_status": settings.last_poll_status,
            "last_poll_message": settings.last_poll_message,
            "last_ips_banned": settings.last_ips_banned or 0,
            "last_reports_processed": settings.last_reports_processed or 0,
            "total_ips_banned": settings.total_ips_banned or 0,
            "total_cycles": settings.total_cycles or 0,
        }

    async def run_now(self):
        asyncio.ensure_future(self._poll_cycle())

    @staticmethod
    async def send_test_webhook(url: str, secret: Optional[str]) -> tuple[bool, str]:
        """Отправить тестовый payload на вебхук. Возвращает (успех, сообщение)."""
        url = (url or "").strip()
        if not url.startswith("https://"):
            return False, "webhook_url must use https://"

        now = datetime.now(timezone.utc)
        payload = {
            "event": "torrent_ban_scheduled",
            "test": True,
            "ip": "203.0.113.10",
            "user": {
                "id": 1337,
                "uuid": "00000000-0000-0000-0000-000000000000",
                "short_uuid": "testshort",
                "username": "test_user",
                "telegram_id": 123456789,
            },
            "node": {"name": "test-node", "country": "NL"},
            "detection": {
                "protocol": "bittorrent",
                "network": "tcp",
                "source": "203.0.113.10:53210",
                "destination": "198.51.100.20:6969",
                "inbound_tag": "VLESS_TCP",
                "inbound_name": "test-inbound",
                "outbound_tag": "DIRECT",
                "detected_at": now.isoformat(),
            },
            "remnawave_block": {
                "blocked": True,
                "block_duration_seconds": 600,
                "will_unblock_at": (now + timedelta(seconds=600)).isoformat(),
            },
            "ban_duration_seconds": 1800,
            "delay_seconds": 60,
            "ban_at": (now + timedelta(seconds=60)).isoformat(),
            "scheduled_at": now.isoformat(),
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if secret:
            signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
            headers["X-Signature"] = f"sha256={signature}"

        try:
            response = await get_external_client().post(url, content=body, headers=headers)
            if response.status_code < 400:
                return True, f"HTTP {response.status_code}"
            return False, f"HTTP {response.status_code}"
        except Exception as e:
            return False, str(e)


_service: Optional[TorrentBlockerService] = None


def get_torrent_blocker_service() -> TorrentBlockerService:
    global _service
    if _service is None:
        _service = TorrentBlockerService()
    return _service


async def start_torrent_blocker():
    service = get_torrent_blocker_service()
    await service.start()


async def stop_torrent_blocker():
    service = get_torrent_blocker_service()
    await service.stop()
