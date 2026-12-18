import asyncio
import html
import json
import logging
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from urllib.parse import urlparse
from typing import Optional, Sequence

from sqlalchemy import select, delete, func, or_, update

from app.database import async_session
from app.models import Server, AlertSettings, AlertHistory, PacketLossEpisode, PacketLossRelayIncident
from app.services.http_client import get_node_client, node_auth_headers, sanitize_proxy
from app.services.latest_metrics import get_latest_metrics
from app.services.loss_alerts import (
    WIDE_SHARE_PCT,
    AlertEvent,
    Episode,
    LossPolicy,
    LossTracker,
    OutageWatch,
    RelayIncident,
    VERDICT_WAIT_FROM_SEC,
    VERDICT_WAIT_UNTIL_SEC,
    collect_observations,
    format_digest,
    held_targets,
    history_records,
    parse_scope,
    total_only_targets,
)
from app.services.loss_registry import get_loss_registry
from app.services.metrics_rates import node_steal_percent
from app.services.node_ips import public_interface_ipv4, url_host
from app.services.node_link import get_node_links
from app.services import panel_host_alerts
from app.services.panel_host_alerts import PanelHostWatch, PanelReading, PanelResource
from app.services.panel_host_metrics import load_recent_host_load, read_host_disk
from app.services.socks_probe import ProxyFault, find_proxy_fault
from app.services.telegram_bot import OUTBOX_MAX_AGE
from app.services.threshold_watch import ThresholdEvent, ThresholdPolicy, ThresholdWatch
from app.services.traffic_ingest import get_traffic_ingest

ALERT_HISTORY_RETENTION_DAYS = 30

API_PROBE_TIMEOUT = 5.0
# Рукопожатие SOCKS5 таймаутами httpx не покрыто: без потолка зависший прокси
# подвесил бы пробу, а с ней и проверку всех серверов
API_PROBE_HARD_TIMEOUT = 10.0
# Проб разом — десятая часть пропавших нод, в этих пределах: при 2000 нодах
# полсотни растягивали первую же проверку на 20 минут
OFFLINE_PROBE_CONCURRENCY = 50
OFFLINE_PROBE_MAX_CONCURRENCY = 200
PROXY_CHECK_TIMEOUT = 5.0

# Пропало разом столько нод (и не меньше такой доли парка) — прежде чем пробовать
# каждую, панель проверяет, есть ли связь у неё самой
MASS_OFFLINE_MIN_CANDIDATES = 20
MASS_OFFLINE_SHARE = 0.3
# Три независимых сети: недоступность всех разом — это обрыв у панели, а не у них
CONNECTIVITY_ENDPOINTS = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))
CONNECTIVITY_TIMEOUT = 3.0
PANEL_ISOLATED = "panel_isolated"
PANEL_RECONNECTED = "panel_reconnected"

# В details строки истории, чьё сообщение Telegram не ушло сразу: тексты этого
# сообщения (в первой строке события) и id этой строки — в остальных его строках.
# По ним недоставленное отправляется заново после рестарта: в `message` лежит
# текст без заголовка, а у сводки он и вовсе другой
TELEGRAM_TEXTS_KEY = "telegram_texts"
TELEGRAM_TEXTS_ROW_KEY = "telegram_texts_row"

PROXY_FAULT_REASONS = {
    "ru": {
        ProxyFault.UNREACHABLE: "SOCKS5-прокси {proxy} не принимает подключения",
        ProxyFault.SILENT: "SOCKS5-прокси {proxy} принимает подключение, но не отвечает",
        ProxyFault.AUTH_REJECTED: "SOCKS5-прокси {proxy} отклоняет авторизацию — проверьте логин и пароль",
        ProxyFault.NOT_SOCKS5: "по адресу {proxy} отвечает не SOCKS5-прокси",
    },
    "en": {
        ProxyFault.UNREACHABLE: "SOCKS5 proxy {proxy} does not accept connections",
        ProxyFault.SILENT: "SOCKS5 proxy {proxy} accepts connections but does not respond",
        ProxyFault.AUTH_REJECTED: "SOCKS5 proxy {proxy} rejects authentication — check the login and password",
        ProxyFault.NOT_SOCKS5: "{proxy} does not answer as a SOCKS5 proxy",
    },
}

logger = logging.getLogger(__name__)

# Ниже этого steal в алертах CPU и Load Average не упоминается: пара процентов — фон любой ВМ
STEAL_NOTE_MIN_PERCENT = 5.0

STEAL_ALERT_TYPES = {
    ThresholdEvent.HIGH: "steal_high",
    ThresholdEvent.RECOVERED: "steal_recovered",
}

# Сервер на связи только через запасной адрес: «недоступен» о его основном адресе
# уже не скажет, хотя клиенты могут ходить именно на него
RESERVE_LINK_ALERT = "reserve_link"
RESERVE_LINK_OVER_ALERT = "reserve_link_over"

# Пары «проблема → снята»: если последней по серверу в истории была проблема,
# после рестарта она ещё открыта — «снята» должно прийти при восстановлении
PAIRED_ALERT_OPENER = {
    "offline": "offline",
    "recovery": "offline",
    "steal_high": "steal_high",
    "steal_recovered": "steal_high",
    RESERVE_LINK_ALERT: RESERVE_LINK_ALERT,
    RESERVE_LINK_OVER_ALERT: RESERVE_LINK_ALERT,
    PANEL_ISOLATED: PANEL_ISOLATED,
    PANEL_RECONNECTED: PANEL_ISOLATED,
    **panel_host_alerts.PAIRED_ALERT_OPENER,
}

# Один и тот же алерт за обход подняли больше стольких серверов — это массовое
# событие (упал хостер), и уходит оно одной сводкой. Группе Telegram даёт ~20
# сообщений в минуту: сотня одинаковых шла бы минутами и задерживала остальные
ALERT_DIGEST_THRESHOLD = 10
# Имя сервера — до 100 символов, так что столько имён заведомо входят
# в сообщение Telegram (4096 символов)
ALERT_DIGEST_NAMES_SHOWN = 30
ALERT_DIGEST_TITLES = {
    "ru": {
        "offline": "Недоступны",
        "recovery": "Снова онлайн",
        "cpu_critical": "CPU критический",
        "cpu_spike": "Скачок CPU",
        "ram_critical": "RAM критический",
        "ram_spike": "Скачок RAM",
        "network_spike": "Скачок Network",
        "network_drop": "Падение Network",
        "tcp_established_spike": "Скачок TCP Established",
        "tcp_established_drop": "Падение TCP Established",
        "tcp_listen_spike": "Скачок TCP Listen",
        "tcp_timewait_spike": "Скачок TCP Time Wait",
        "tcp_closewait_spike": "Скачок TCP Close Wait",
        "tcp_synsent_spike": "Скачок TCP SYN Sent",
        "tcp_synrecv_spike": "Скачок TCP SYN Recv",
        "tcp_finwait_spike": "Скачок TCP FIN Wait",
        "load_avg_high": "Load Average высокий",
        "steal_high": "Хостер забирает процессор",
        "steal_recovered": "Steal в норме",
        RESERVE_LINK_ALERT: "Основной адрес не отвечает, связь через запасной",
        RESERVE_LINK_OVER_ALERT: "Основной адрес снова отвечает",
        "antiddos_stuck": "Антиddos в аварийном режиме больше 30 минут",
        "antiddos_flap": "Антиddos срабатывает слишком часто",
        "conntrack_high": "Conntrack заполнен выше порога",
    },
    "en": {
        "offline": "Offline",
        "recovery": "Back online",
        "cpu_critical": "CPU critical",
        "cpu_spike": "CPU spike",
        "ram_critical": "RAM critical",
        "ram_spike": "RAM spike",
        "network_spike": "Network spike",
        "network_drop": "Network drop",
        "tcp_established_spike": "TCP Established spike",
        "tcp_established_drop": "TCP Established drop",
        "tcp_listen_spike": "TCP Listen spike",
        "tcp_timewait_spike": "TCP Time Wait spike",
        "tcp_closewait_spike": "TCP Close Wait spike",
        "tcp_synsent_spike": "TCP SYN Sent spike",
        "tcp_synrecv_spike": "TCP SYN Recv spike",
        "tcp_finwait_spike": "TCP FIN Wait spike",
        "load_avg_high": "Load Average high",
        "steal_high": "The hoster is taking CPU",
        "steal_recovered": "Steal is back to normal",
        RESERVE_LINK_ALERT: "Own address is silent, reached at a reserve address",
        RESERVE_LINK_OVER_ALERT: "Own address answers again",
        "antiddos_stuck": "Anti-DDoS in emergency mode for over 30 minutes",
        "antiddos_flap": "Anti-DDoS is triggering repeatedly",
        "conntrack_high": "Conntrack table above the threshold",
    },
}

EMA_WINDOW = 30
EMA_ALPHA = 2.0 / (EMA_WINDOW + 1)

MIN_EMA_SAMPLES = 5


def load_without_steal(load_avg: float, steal: Optional[float]) -> float:
    """Load Average, каким он был бы без steal.

    Пока гипервизор держит vCPU, готовые к работе процессы стоят в очереди и
    попадают в Load Average: работа идёт в (1 − steal) раз медленнее, и очередь
    во столько же раз длиннее. Эту долю создал хостер, а не сервер.
    """
    if steal is None:
        return load_avg
    share = min(max(steal, 0.0), 100.0) / 100
    return load_avg * (1 - share)


class ServerAlertState:
    """In-memory state per server for adaptive thresholds and cooldowns."""

    def __init__(self):
        self.was_offline: bool = False
        # Нода лежит, а алерт об этом придержан кулдауном: уйдёт, как только тот истечёт
        self.offline_unannounced: bool = False
        self.offline_icmp_reachable: bool | None = None
        # Последний алерт «недоступен» из истории, наивный UTC: по нему после рестарта
        # видно, что об идущей аварии уже писали
        self.offline_announced_at: Optional[datetime] = None
        # Об основном адресе, который молчит, уже сообщено
        self.reserve_link_alerted: bool = False
        # Когда алертер впервые увидел связь через запасной адрес; 0 — основной отвечает
        self.reserve_link_since: float = 0.0
        self.samples: int = 0

        self.ema_cpu: float = 0.0
        self.ema_ram: float = 0.0
        # Anti-DDoS: when emergency mode was first observed active, and how many
        # off->on transitions we have seen (for flap detection).
        self.antiddos_on_since: float = 0.0
        self.antiddos_transitions: list = []
        self.ema_net_rx: float = 0.0
        self.ema_net_tx: float = 0.0
        self.ema_tcp_established: float = 0.0
        self.ema_tcp_listen: float = 0.0
        self.ema_tcp_timewait: float = 0.0
        self.ema_tcp_closewait: float = 0.0
        self.ema_tcp_synsent: float = 0.0
        self.ema_tcp_synrecv: float = 0.0
        self.ema_tcp_finwait: float = 0.0

        self.load_avg_fail_count: int = 0
        self.steal = ThresholdWatch()

        self.alert_start: dict[str, float] = {}
        self.last_alert: dict[str, float] = {}

    def update_ema(self, attr: str, value: float):
        current = getattr(self, attr)
        if self.samples < 2:
            setattr(self, attr, value)
        else:
            setattr(self, attr, current * (1 - EMA_ALPHA) + value * EMA_ALPHA)

    def is_warmed(self) -> bool:
        return self.samples >= MIN_EMA_SAMPLES


@dataclass(frozen=True)
class DueAlert:
    """Алерт, поднятый проверкой сервера: ждёт конца обхода, где решается,
    уйдёт он своим сообщением или в сводке."""

    settings: AlertSettings
    server_id: int
    server_name: str
    alert_type: str
    severity: str
    message: str
    details: dict


@dataclass
class TelegramDelivery:
    """Сообщения Telegram одного события и строки истории, которые ждут их доставки.

    Не ушедшее сразу сервис Telegram доставляет позже сам; `notified` строки
    получают, только когда дошло всё.
    """

    undelivered: list[str]
    row_ids: list[int] = field(default_factory=list)

    @property
    def done(self) -> bool:
        return not self.undelivered


class ServerAlerter:
    """Background service that monitors server health and sends Telegram alerts."""

    def __init__(self):
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._states: dict[int, ServerAlertState] = {}
        self._check_interval = 60
        self._last_check: Optional[datetime] = None
        self._time_since_check = 0
        # Эпизоды потерь — на весь парк, по адресу назначения; в базе
        # хранится последний записанный набор, чтобы писать только изменения
        self._loss = LossTracker()
        self._loss_persisted: Optional[dict] = None
        self._outages = OutageWatch()
        self._panel = PanelHostWatch()
        self._due: deque[DueAlert] = deque()
        # Ответы проверки прокси на один обход: за одним прокси стоят десятки нод
        self._proxy_faults: dict[str, ProxyFault | None] = {}
        self._panel_isolated = False
        # Когда ушёл алерт о потере связи панелью; None — открытого эпизода нет
        self._isolation_alerted_at: Optional[float] = None

    async def start(self):
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info("Server alerter started")

    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Server alerter stopped")

    def get_status(self) -> dict:
        next_check = None
        if self._running:
            next_check = max(0, self._check_interval - self._time_since_check)
        active_alerts: dict[int, list[str]] = {}
        for sid, st in self._states.items():
            ongoing = [k for k, v in st.alert_start.items() if v]
            if ongoing:
                active_alerts[sid] = ongoing
        return {
            "running": self._running,
            "last_check": self._last_check.isoformat() if self._last_check else None,
            "next_check_in": next_check,
            "monitored_servers": len(self._states),
            "active_conditions": active_alerts,
        }

    # ------------------------------------------------------------------
    async def _restore_state_from_history(self):
        """Восстановить кулдауны и offline-флаги из истории алертов.

        Состояние алертера живёт в памяти: при рестарте бэкенда оно обнулялось,
        и каждый рестарт заново слал алерты по всё ещё лежащим серверам —
        при crash-loop панели это превращалось в спам одинаковых уведомлений.

        Кулдауны и открытые пары — по алертам за сутки. Алерт «недоступен» берётся
        любой давности: сервер лежит и неделями."""
        try:
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
            async with async_session() as db:
                result = await db.execute(
                    select(
                        AlertHistory.server_id,
                        AlertHistory.alert_type,
                        func.max(AlertHistory.created_at),
                    )
                    .where(or_(AlertHistory.created_at >= cutoff, AlertHistory.alert_type == "offline"))
                    .group_by(AlertHistory.server_id, AlertHistory.alert_type)
                )
                rows = result.all()

            now_ts = time.time()
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            last_paired_event: dict[tuple[Optional[int], str], tuple[datetime, str]] = {}

            for server_id, alert_type, created_at in rows:
                if created_at is None:
                    continue
                if created_at.tzinfo is not None:
                    created_at = created_at.replace(tzinfo=None)

                if alert_type == "offline" and server_id is not None:
                    self._states.setdefault(server_id, ServerAlertState()).offline_announced_at = created_at
                if created_at < cutoff:
                    continue

                # server_id пуст у алертов о хосте самой панели
                last_alert = (
                    self._panel.last_alert if server_id is None
                    else self._states.setdefault(server_id, ServerAlertState()).last_alert
                )
                last_alert[alert_type] = now_ts - (now_utc - created_at).total_seconds()

                opener = PAIRED_ALERT_OPENER.get(alert_type)
                if opener:
                    prev = last_paired_event.get((server_id, opener))
                    if prev is None or created_at > prev[0]:
                        last_paired_event[(server_id, opener)] = (created_at, alert_type)

            # Сервер, по которому offline свежее recovery, всё ещё считается лежащим —
            # повторный offline-алерт не уйдёт, а recovery при оживании сработает.
            # Так же steal: «в норме» придёт, когда steal уйдёт
            for (server_id, opener), (_, alert_type) in last_paired_event.items():
                if alert_type != opener:
                    continue
                if opener == PANEL_ISOLATED:
                    self._isolation_alerted_at = self._panel.last_alert[opener]
                elif server_id is None:
                    self._panel.restore_alerted(opener)
                elif opener == "offline":
                    self._states[server_id].was_offline = True
                elif opener == RESERVE_LINK_ALERT:
                    self._states[server_id].reserve_link_alerted = True
                else:
                    self._states[server_id].steal.alerted = True

            if rows:
                logger.info(f"Alert state restored from history: {len(rows)} entries")
        except Exception as e:
            logger.warning(f"Alert state restore failed: {e}")

    async def _requeue_undelivered(self) -> None:
        """Вернуть в очередь Telegram алерты, не доставленные до рестарта панели.

        Очередь повтора живёт в памяти сервиса Telegram, а строки истории
        с пометкой о недоставленном сообщении — в базе."""
        try:
            settings = await self._load_settings()
            if not (settings and settings.enabled and settings.telegram_bot_token and settings.telegram_chat_id):
                return
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            async with async_session() as db:
                rows = (await db.execute(
                    select(AlertHistory.id, AlertHistory.details, AlertHistory.created_at)
                    .where(
                        AlertHistory.notified.is_(False),
                        AlertHistory.created_at >= now_utc - timedelta(seconds=OUTBOX_MAX_AGE),
                    )
                    .order_by(AlertHistory.id)
                )).all()

            pending: dict[int, tuple[TelegramDelivery, float]] = {}
            for row_id, raw_details, created_at in rows:
                details = self._parse_details(raw_details)
                texts = details.get(TELEGRAM_TEXTS_KEY)
                if texts:
                    age = (now_utc - created_at.replace(tzinfo=None)).total_seconds()
                    pending[row_id] = (TelegramDelivery(list(texts), [row_id]), age)
                elif details.get(TELEGRAM_TEXTS_ROW_KEY) in pending:
                    pending[details[TELEGRAM_TEXTS_ROW_KEY]][0].row_ids.append(row_id)
            if not pending:
                return

            from app.services.telegram_bot import get_telegram_bot_service
            service = get_telegram_bot_service()
            for delivery, age in pending.values():
                for text in delivery.undelivered:
                    service.queue_message(
                        settings.telegram_bot_token, settings.telegram_chat_id, text,
                        on_delivered=partial(self._mark_delivered, delivery, text), age=age,
                    )
            logger.info(f"Undelivered alerts queued for Telegram again: {len(pending)}")
        except Exception as e:
            logger.warning(f"Undelivered alerts requeue failed: {e}")

    @staticmethod
    def _parse_details(raw: str | None) -> dict:
        try:
            details = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {}
        return details if isinstance(details, dict) else {}

    async def _loop(self):
        self._time_since_check = 0
        self._last_cleanup: float = 0
        first_run = True

        await self._restore_state_from_history()
        await self._restore_loss_episodes()
        await self._requeue_undelivered()

        while self._running:
            try:
                settings = await self._load_settings()
                if settings:
                    self._check_interval = max(10, settings.check_interval or 60)

                should_run = settings and settings.enabled and (
                    first_run or self._time_since_check >= self._check_interval
                )

                if should_run:
                    await self._check_all(settings)
                    self._time_since_check = 0
                    first_run = False
                    
                    # Cleanup old history once per hour
                    now = time.time()
                    if now - self._last_cleanup >= 3600:
                        await self._cleanup_old_history()
                        self._last_cleanup = now

                await asyncio.sleep(1)
                self._time_since_check += 1
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Alerter loop error: {e}")
                await asyncio.sleep(10)
                self._time_since_check += 10
    
    async def _cleanup_old_history(self):
        """Remove alert history older than retention period."""
        try:
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=ALERT_HISTORY_RETENTION_DAYS)
            async with async_session() as db:
                result = await db.execute(
                    delete(AlertHistory).where(AlertHistory.created_at < cutoff)
                )
                if result.rowcount > 0:
                    logger.info(f"Cleaned {result.rowcount} old alert history entries")
                await db.commit()
        except Exception as e:
            logger.debug(f"Alert history cleanup error: {e}")

    async def _load_settings(self) -> Optional[AlertSettings]:
        async with async_session() as db:
            result = await db.execute(select(AlertSettings).limit(1))
            return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    @staticmethod
    def _parse_id_list(raw: str | None) -> set[int]:
        if not raw:
            return set()
        try:
            return set(json.loads(raw))
        except (json.JSONDecodeError, TypeError):
            return set()

    async def _check_all(self, settings: AlertSettings):
        now = time.time()
        self._last_check = datetime.now(timezone.utc).replace(tzinfo=None)
        self._proxy_faults = {}

        await self._check_panel_host(settings, now)

        excluded_ids = self._parse_id_list(settings.excluded_server_ids)

        self._trigger_excluded = {
            "offline": self._parse_id_list(settings.offline_excluded_server_ids),
            "cpu": self._parse_id_list(settings.cpu_excluded_server_ids),
            "ram": self._parse_id_list(settings.ram_excluded_server_ids),
            "network": self._parse_id_list(settings.network_excluded_server_ids),
            "tcp": self._parse_id_list(settings.tcp_excluded_server_ids),
            "load_avg": self._parse_id_list(settings.load_avg_excluded_server_ids),
            "conntrack": self._parse_id_list(settings.conntrack_excluded_server_ids),
            "packet_loss": self._parse_id_list(settings.packet_loss_excluded_server_ids),
            "steal": self._parse_id_list(settings.steal_excluded_server_ids),
        }

        async with async_session() as db:
            result = await db.execute(
                select(Server).where(Server.is_active == True)  # noqa: E712
            )
            servers = result.scalars().all()

        was_down = self._down_server_ids(settings)
        probes = await self._probe_offline_candidates(servers, excluded_ids, settings)

        failed_checks = 0
        for srv in servers:
            if srv.id in excluded_ids:
                continue
            if srv.id not in self._states:
                self._states[srv.id] = ServerAlertState()
            state = self._states[srv.id]

            # Кривые метрики одной ноды не должны оставлять без проверки весь парк за ней
            try:
                await self._check_server(srv, state, settings, now, probes.get(srv.id))
            except Exception as e:
                # Трассировка — одна на обход: общий для парка сбой иначе вытеснил бы из лога всё остальное
                logger.error(
                    f"Alert check failed for server {srv.name}: {type(e).__name__}: {e}",
                    exc_info=failed_checks == 0,
                )
                failed_checks += 1

        await self._deliver_due_alerts()

        monitored_ids = {s.id for s in servers} - excluded_ids
        stale = [k for k in self._states if k not in monitored_ids]
        for k in stale:
            del self._states[k]

        await self._check_packet_loss(settings, excluded_ids, now, servers, was_down)

    async def _probe_offline_candidates(
        self, servers: list[Server], excluded_ids: set[int], settings: AlertSettings,
    ) -> dict[int, tuple[bool, bool | None]]:
        """Активные пробы всех только что пропавших нод — разом, до обхода парка.

        Проба одной ноды длится 20–40 секунд. По очереди внутри обхода падение
        сотни нод одного хостера растягивало его на час: алерты опаздывали,
        а снимок last_seen успевал устареть, и живые ноды выглядели пропавшими.
        """
        if not settings.offline_enabled:
            return {}

        skipped = excluded_ids | self._trigger_excluded["offline"]
        candidates = [
            srv for srv in servers
            if srv.id not in skipped
            and not self._server_is_online(srv, settings)
            and not (srv.id in self._states and self._states[srv.id].was_offline)
        ]
        await self._watch_panel_connectivity(settings, len(candidates), len(servers))
        if not candidates or self._panel_isolated:
            return {}

        semaphore = asyncio.Semaphore(
            min(OFFLINE_PROBE_MAX_CONCURRENCY, max(OFFLINE_PROBE_CONCURRENCY, len(candidates) // 10))
        )

        async def probe(srv: Server) -> tuple[int, tuple[bool, bool | None]]:
            async with semaphore:
                return srv.id, await self._active_probe_sequence(srv)

        return dict(await asyncio.gather(*[probe(srv) for srv in candidates]))

    # ------------------------------------------------------------------
    # Связь самой панели
    # ------------------------------------------------------------------
    async def _watch_panel_connectivity(self, settings: AlertSettings, silent: int, active: int) -> None:
        """Массовая пропажа нод — возможно, обрыв у самой панели, а не у них.

        Без связи наружу панель не видит ни одной ноды, и пробы объявили бы
        мёртвым весь парк. Пока связи нет, недоступность серверов не проверяется
        (`_panel_isolated`), а оператор получает один алерт о самой панели.
        """
        mass_offline = silent >= max(MASS_OFFLINE_MIN_CANDIDATES, MASS_OFFLINE_SHARE * active)
        if not (mass_offline or self._panel_isolated or self._isolation_alerted_at is not None):
            return

        isolated = not await self._panel_reaches_outside()
        if isolated and not self._panel_isolated:
            logger.warning(
                f"Panel has no outbound connectivity ({silent} of {active} servers silent, "
                f"no check address reachable): offline checks are paused"
            )
        elif self._panel_isolated and not isolated:
            logger.info("Panel outbound connectivity is back: offline checks resumed")
        self._panel_isolated = isolated

        now = time.time()
        if isolated and self._isolation_alerted_at is None:
            last = self._panel.last_alert.get(PANEL_ISOLATED)
            if last is not None and now - last < (settings.alert_cooldown or 1800):
                return
            self._panel.last_alert[PANEL_ISOLATED] = now
            self._isolation_alerted_at = now
            await self._alert_panel(
                settings, PANEL_ISOLATED, "critical",
                self._msg_panel_isolated(settings, silent, active),
                {"silent": silent, "active": active},
            )
        elif not isolated and self._isolation_alerted_at is not None:
            minutes = max(1, round((now - self._isolation_alerted_at) / 60))
            self._isolation_alerted_at = None
            await self._alert_panel(
                settings, PANEL_RECONNECTED, "info",
                self._msg_panel_reconnected(settings, minutes),
                {"isolated_minutes": minutes},
            )

    async def _alert_panel(
        self, settings: AlertSettings, alert_type: str, severity: str, message: str, details: dict,
    ) -> None:
        lang = panel_host_alerts.language(self._lang(settings))
        delivery = await self._notify(settings, severity, message, panel_host_alerts.HEADER[lang])
        await self._save_history(
            None, panel_host_alerts.SERVER_NAME[lang], alert_type, severity, message, details, delivery,
        )

    async def _panel_reaches_outside(self) -> bool:
        return any(await asyncio.gather(*[
            self._tcp_connects(host, port) for host, port in CONNECTIVITY_ENDPOINTS
        ]))

    @staticmethod
    async def _tcp_connects(host: str, port: int) -> bool:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), CONNECTIVITY_TIMEOUT)
        except (OSError, TimeoutError):
            return False
        writer.close()
        return True

    def _msg_panel_isolated(self, settings: AlertSettings, silent: int, active: int) -> str:
        endpoints = ", ".join(f"{host}:{port}" for host, port in CONNECTIVITY_ENDPOINTS)
        if self._lang(settings) == "ru":
            return (
                f"Панель потеряла связь с внешним миром: молчат {silent} из {active} серверов, "
                f"и ни один из адресов проверки ({endpoints}) не отвечает. "
                f"Пока связи нет, серверы недоступными не объявляются"
            )
        return (
            f"The panel has lost outbound connectivity: {silent} of {active} servers are silent "
            f"and none of the check addresses ({endpoints}) responds. "
            f"Servers are not reported offline until connectivity returns"
        )

    def _msg_panel_reconnected(self, settings: AlertSettings, minutes: int) -> str:
        if self._lang(settings) == "ru":
            return f"Связь панели с внешним миром восстановлена, её не было {self._fmt_minutes(minutes, True)}"
        return f"Panel outbound connectivity is restored after {self._fmt_minutes(minutes, False)}"

    async def _check_server(
        self,
        srv: Server,
        state: ServerAlertState,
        settings: AlertSettings,
        now: float,
        offline_probe: Optional[tuple[bool, bool | None]] = None,
    ):
        metrics = get_latest_metrics().get(srv.id)
        is_online = self._server_is_online(srv, settings)
        tex = self._trigger_excluded

        # --- Offline / Recovery ---
        if settings.offline_enabled and srv.id not in tex["offline"]:
            await self._check_offline(srv, state, settings, is_online, now, offline_probe)
            await self._check_reserve_link(srv, state, settings, is_online, now)

        if not is_online or not metrics:
            return

        steal_val = node_steal_percent(metrics)

        # --- Load Average (не зависит от EMA, проверяем сразу) ---
        if settings.load_avg_enabled and srv.id not in tex.get("load_avg", set()):
            await self._check_load_avg(srv, state, settings, now, metrics, steal_val)

        # --- Anti-DDoS (состояние, не ресурс — EMA не нужна) ---
        await self._check_antiddos(srv, state, settings, now, metrics)

        cpu_val = self._extract_cpu(metrics)
        ram_val = self._extract_ram(metrics)
        tcp = self._extract_tcp(metrics)

        # --- Steal (порог, а не скачок — EMA не нужна) ---
        await self._check_steal(srv, state, settings, now, steal_val, cpu_val)

        # Скорость сети берём у учёта трафика: он единственный владелец дельт по
        # счётчикам интерфейсов. Своя вторая формула расходилась с историей после
        # ребута ноды — сброс счётчика там и здесь трактовался по-разному.
        speeds = get_traffic_ingest().speed_for(
            srv.id, metrics.get("collected_at") or time.time()
        )

        state.update_ema("ema_cpu", cpu_val)
        state.update_ema("ema_ram", ram_val)
        if speeds is not None:
            state.update_ema("ema_net_rx", speeds.rx_bytes_per_sec)
            state.update_ema("ema_net_tx", speeds.tx_bytes_per_sec)
        state.update_ema("ema_tcp_established", tcp.get("established", 0))
        state.update_ema("ema_tcp_listen", tcp.get("listen", 0))
        state.update_ema("ema_tcp_timewait", tcp.get("time_wait", 0))
        state.update_ema("ema_tcp_closewait", tcp.get("close_wait", 0))
        state.update_ema("ema_tcp_synsent", tcp.get("syn_sent", 0))
        state.update_ema("ema_tcp_synrecv", tcp.get("syn_recv", 0))
        state.update_ema("ema_tcp_finwait", tcp.get("fin_wait", 0))
        state.samples += 1

        if not state.is_warmed():
            return

        cooldown = settings.alert_cooldown or 1800

        # --- CPU ---
        if settings.cpu_enabled and srv.id not in tex["cpu"]:
            await self._check_resource(
                srv, state, settings, now, cooldown,
                current=cpu_val,
                ema=state.ema_cpu,
                critical_threshold=settings.cpu_critical_threshold,
                spike_percent=settings.cpu_spike_percent,
                sustained=settings.cpu_sustained_seconds,
                critical_type="cpu_critical",
                spike_type="cpu_spike",
                label="CPU",
                unit="%",
                min_value=settings.cpu_min_value or 0,
                note=self._steal_note(settings, steal_val),
            )

        # --- RAM ---
        if settings.ram_enabled and srv.id not in tex["ram"]:
            await self._check_resource(
                srv, state, settings, now, cooldown,
                current=ram_val,
                ema=state.ema_ram,
                critical_threshold=settings.ram_critical_threshold,
                spike_percent=settings.ram_spike_percent,
                sustained=settings.ram_sustained_seconds,
                critical_type="ram_critical",
                spike_type="ram_spike",
                label="RAM",
                unit="%",
                min_value=settings.ram_min_value or 0,
            )

        # --- Network ---
        if settings.network_enabled and speeds is not None and srv.id not in tex["network"]:
            await self._check_deviation_both(
                srv, state, settings, now, cooldown,
                current_val=speeds.rx_bytes_per_sec + speeds.tx_bytes_per_sec,
                ema_val=state.ema_net_rx + state.ema_net_tx,
                spike_pct=settings.network_spike_percent,
                drop_pct=settings.network_drop_percent,
                sustained=settings.network_sustained_seconds,
                spike_type="network_spike",
                drop_type="network_drop",
                label="Network",
                format_fn=self._fmt_bytes_speed,
                min_value=settings.network_min_bytes or 0,
            )

        tcp_min = settings.tcp_min_connections or 0
        tcp_ignored = srv.id in tex["tcp"]

        # --- TCP Established ---
        if settings.tcp_established_enabled and not tcp_ignored:
            await self._check_deviation_both(
                srv, state, settings, now, cooldown,
                current_val=tcp.get("established", 0),
                ema_val=state.ema_tcp_established,
                spike_pct=settings.tcp_established_spike_percent,
                drop_pct=settings.tcp_established_drop_percent,
                sustained=settings.tcp_established_sustained_seconds,
                spike_type="tcp_established_spike",
                drop_type="tcp_established_drop",
                label="TCP Established",
                min_value=tcp_min,
            )

        # --- TCP Listen ---
        if settings.tcp_listen_enabled and not tcp_ignored:
            await self._check_deviation_spike(
                srv, state, settings, now, cooldown,
                current_val=tcp.get("listen", 0),
                ema_val=state.ema_tcp_listen,
                spike_pct=settings.tcp_listen_spike_percent,
                sustained=settings.tcp_listen_sustained_seconds,
                spike_type="tcp_listen_spike",
                label="TCP Listen",
                min_value=tcp_min,
            )

        # --- TCP Time Wait ---
        if settings.tcp_timewait_enabled and not tcp_ignored:
            await self._check_deviation_spike(
                srv, state, settings, now, cooldown,
                current_val=tcp.get("time_wait", 0),
                ema_val=state.ema_tcp_timewait,
                spike_pct=settings.tcp_timewait_spike_percent,
                sustained=settings.tcp_timewait_sustained_seconds,
                spike_type="tcp_timewait_spike",
                label="TCP Time Wait",
                min_value=tcp_min,
            )

        # --- TCP Close Wait ---
        if settings.tcp_closewait_enabled and not tcp_ignored:
            await self._check_deviation_spike(
                srv, state, settings, now, cooldown,
                current_val=tcp.get("close_wait", 0),
                ema_val=state.ema_tcp_closewait,
                spike_pct=settings.tcp_closewait_spike_percent,
                sustained=settings.tcp_closewait_sustained_seconds,
                spike_type="tcp_closewait_spike",
                label="TCP Close Wait",
                min_value=tcp_min,
            )

        # --- TCP SYN Sent ---
        if settings.tcp_synsent_enabled and not tcp_ignored:
            await self._check_deviation_spike(
                srv, state, settings, now, cooldown,
                current_val=tcp.get("syn_sent", 0),
                ema_val=state.ema_tcp_synsent,
                spike_pct=settings.tcp_synsent_spike_percent,
                sustained=settings.tcp_synsent_sustained_seconds,
                spike_type="tcp_synsent_spike",
                label="TCP SYN Sent",
                min_value=tcp_min,
            )

        # --- TCP SYN Recv ---
        if settings.tcp_synrecv_enabled and not tcp_ignored:
            await self._check_deviation_spike(
                srv, state, settings, now, cooldown,
                current_val=tcp.get("syn_recv", 0),
                ema_val=state.ema_tcp_synrecv,
                spike_pct=settings.tcp_synrecv_spike_percent,
                sustained=settings.tcp_synrecv_sustained_seconds,
                spike_type="tcp_synrecv_spike",
                label="TCP SYN Recv",
                min_value=tcp_min,
            )

        # --- TCP FIN Wait ---
        if settings.tcp_finwait_enabled and not tcp_ignored:
            await self._check_deviation_spike(
                srv, state, settings, now, cooldown,
                current_val=tcp.get("fin_wait", 0),
                ema_val=state.ema_tcp_finwait,
                spike_pct=settings.tcp_finwait_spike_percent,
                sustained=settings.tcp_finwait_sustained_seconds,
                spike_type="tcp_finwait_spike",
                label="TCP FIN Wait",
                min_value=tcp_min,
            )

    # ------------------------------------------------------------------
    # Localized message builders
    # ------------------------------------------------------------------
    @staticmethod
    def _lang(settings: AlertSettings) -> str:
        return (settings.language or "en").lower()

    @staticmethod
    def _fmt_minutes(minutes: int, ru: bool) -> str:
        hours, rest = divmod(minutes, 60)
        if not hours:
            return f"{minutes} мин" if ru else f"{minutes} min"
        return f"{hours} ч {rest} мин" if ru else f"{hours} h {rest} min"

    def _offline_state(self, settings: AlertSettings, down_minutes: int) -> str:
        """«Недоступен» — для алерта вовремя; придержанный кулдауном говорит ещё и сколько нода уже лежит."""
        ru = self._lang(settings) == "ru"
        if not down_minutes:
            return "недоступен" if ru else "is offline"
        duration = self._fmt_minutes(down_minutes, ru)
        return f"недоступен уже {duration}" if ru else f"has been offline for {duration}"

    def _msg_offline_full(self, srv: Server, settings: AlertSettings, down_minutes: int = 0) -> str:
        state = self._offline_state(settings, down_minutes)
        if self._lang(settings) == "ru":
            return f"Сервер {srv.name} {state} (API и ICMP не отвечают)"
        return f"Server {srv.name} {state} (API and ICMP unreachable)"

    def _msg_offline_api_only(self, srv: Server, settings: AlertSettings, down_minutes: int = 0) -> str:
        state = self._offline_state(settings, down_minutes)
        if self._lang(settings) == "ru":
            return f"Сервер {srv.name} {state} (API не отвечает, ICMP доступен)"
        return f"Server {srv.name} {state} (API unreachable, ICMP reachable)"

    def _msg_offline_proxy(
        self, srv: Server, settings: AlertSettings, fault: ProxyFault, down_minutes: int = 0,
    ) -> str:
        lang = "ru" if self._lang(settings) == "ru" else "en"
        reason = PROXY_FAULT_REASONS[lang][fault].format(proxy=sanitize_proxy(srv.proxy_url))
        state = self._offline_state(settings, down_minutes)
        if lang == "ru":
            return f"Сервер {srv.name} {state} из-за прокси: {reason}"
        return f"Server {srv.name} {state} because of its proxy: {reason}"

    def _msg_recovery(self, srv: Server, settings: AlertSettings) -> str:
        if self._lang(settings) == "ru":
            return f"Сервер {srv.name} снова онлайн"
        return f"Server {srv.name} is back online"

    def _msg_reserve_link(self, srv: Server, settings: AlertSettings, address: str) -> str:
        own = url_host(srv.url)
        if self._lang(settings) == "ru":
            return (
                f"Сервер {srv.name}: основной адрес {own} не отвечает, "
                f"панель держит связь через запасной {address}"
            )
        return (
            f"Server {srv.name}: its address {own} does not answer, "
            f"the panel reaches it at the reserve address {address}"
        )

    def _msg_reserve_link_over(self, srv: Server, settings: AlertSettings) -> str:
        own = url_host(srv.url)
        if self._lang(settings) == "ru":
            return f"Сервер {srv.name}: основной адрес {own} снова отвечает, панель вернулась на него"
        return f"Server {srv.name}: its address {own} answers again, the panel is back on it"

    def _msg_critical(self, srv: Server, settings: AlertSettings, label: str, current: float, threshold: float, unit: str) -> str:
        if self._lang(settings) == "ru":
            return f"{label} критический на {srv.name}: {current:.1f}{unit} (порог {threshold:.0f}{unit})"
        return f"{label} critical on {srv.name}: {current:.1f}{unit} (threshold {threshold:.0f}{unit})"

    def _msg_spike(self, srv: Server, settings: AlertSettings, label: str, current_str: str, ema_str: str, pct: float) -> str:
        if self._lang(settings) == "ru":
            return f"Скачок {label} на {srv.name}: {current_str} (базовое {ema_str}, +{pct:.0f}%)"
        return f"{label} spike on {srv.name}: {current_str} (baseline {ema_str}, +{pct:.0f}%)"

    def _msg_drop(self, srv: Server, settings: AlertSettings, label: str, current_str: str, ema_str: str, pct: float) -> str:
        if self._lang(settings) == "ru":
            return f"Падение {label} на {srv.name}: {current_str} (базовое {ema_str}, -{pct:.0f}%)"
        return f"{label} drop on {srv.name}: {current_str} (baseline {ema_str}, -{pct:.0f}%)"

    def _msg_steal_high(
        self, srv: Server, settings: AlertSettings, steal: float, threshold: float, minutes: int, own: float,
    ) -> str:
        if self._lang(settings) == "ru":
            return (
                f"Хостер забирает процессор у {srv.name}: steal {steal:.0f}% уже {minutes} мин "
                f"(порог {threshold:.0f}%). Своя нагрузка сервера — {own:.0f}%. "
                f"Физический сервер хостера перегружен — попросите перенести ВМ на другой хост"
            )
        return (
            f"The hoster is taking CPU from {srv.name}: steal {steal:.0f}% for {minutes} min "
            f"(threshold {threshold:.0f}%). The server's own load is {own:.0f}%. "
            f"The hoster's physical machine is overloaded — ask them to move the VM to another host"
        )

    def _msg_steal_recovered(self, srv: Server, settings: AlertSettings, steal: float, threshold: float) -> str:
        if self._lang(settings) == "ru":
            return f"Steal на {srv.name} в норме: {steal:.0f}% (порог {threshold:.0f}%)"
        return f"Steal on {srv.name} is back to normal: {steal:.0f}% (threshold {threshold:.0f}%)"

    def _steal_note(self, settings: AlertSettings, steal: Optional[float]) -> str:
        """Приписка к CPU-алерту: steal входит в CPU, и без неё нагрузку хостера
        легко принять за свою."""
        if steal is None or steal < STEAL_NOTE_MIN_PERCENT:
            return ""
        if self._lang(settings) == "ru":
            return f" — из них steal {steal:.0f}%, его забирает хостер"
        return f" — {steal:.0f}% of it is steal taken by the hoster"

    def _msg_header(self, settings: AlertSettings) -> str:
        if self._lang(settings) == "ru":
            return "Уведомление сервера"
        return "Server Alert"

    def _msg_load_avg(self, srv: Server, settings: AlertSettings, load_avg: float, threshold: float, cores: int) -> str:
        if self._lang(settings) == "ru":
            return f"Load Average высокий на {srv.name}: {load_avg:.2f} (порог {threshold:.1f}, ядер: {cores})"
        return f"Load Average high on {srv.name}: {load_avg:.2f} (threshold {threshold:.1f}, cores: {cores})"

    def _load_steal_note(self, settings: AlertSettings, steal: Optional[float], own_load: float) -> str:
        """Приписка к алерту Load Average: часть очереди создал не сервер, а steal."""
        if steal is None or steal < STEAL_NOTE_MIN_PERCENT:
            return ""
        if self._lang(settings) == "ru":
            return f" — steal {steal:.0f}% забирает хостер, без него около {own_load:.2f}"
        return f" — {steal:.0f}% steal is taken by the hoster, about {own_load:.2f} without it"

    def _msg_digest(self, settings: AlertSettings, alert_type: str, names: list[str]) -> str:
        """Сводка вместо сообщения на каждый сервер; подробности по серверам остаются в истории."""
        lang = "ru" if self._lang(settings) == "ru" else "en"
        title = ALERT_DIGEST_TITLES[lang].get(alert_type, alert_type)
        # База отдаёт серверы в произвольном порядке, а по алфавиту ноды одного хостера стоят рядом.
        # Имя с «<» без экранирования Telegram отверг бы вместе со всей сводкой
        ordered = sorted(names, key=str.casefold)
        shown = ", ".join(html.escape(name) for name in ordered[:ALERT_DIGEST_NAMES_SHOWN])
        hidden = len(names) - ALERT_DIGEST_NAMES_SHOWN
        if lang == "ru":
            more = f"\n… ещё {hidden}" if hidden > 0 else ""
            return f"{title} — серверов: {len(names)}\n{shown}{more}"
        more = f"\n… and {hidden} more" if hidden > 0 else ""
        return f"{title} — servers: {len(names)}\n{shown}{more}"

    # ------------------------------------------------------------------
    # Anti-DDoS
    # ------------------------------------------------------------------
    def _msg_antiddos(self, srv: Server, settings: AlertSettings, kind: str, detail: str) -> str:
        ru = self._lang(settings) == "ru"
        if kind == "stuck":
            return (
                f"Антиddos на {srv.name} в аварийном режиме больше 30 минут — {detail}"
                if ru else
                f"Anti-DDoS on {srv.name} has been in emergency mode for over 30 minutes — {detail}"
            )
        if kind == "flap":
            return (
                f"Антиddos на {srv.name} срабатывает слишком часто — {detail}. "
                f"Похоже, порог занижен для этого сервера"
                if ru else
                f"Anti-DDoS on {srv.name} is triggering repeatedly — {detail}. "
                f"The threshold is probably too low for this host"
            )
        return (
            f"Conntrack на {srv.name} заполнен на {detail}"
            if ru else
            f"Conntrack table on {srv.name} is {detail} full"
        )

    async def _check_antiddos(
        self,
        srv: Server,
        state: ServerAlertState,
        settings: AlertSettings,
        now: float,
        metrics: dict,
    ):
        """Alert on anti-DDoS state that needs a human, not on every engagement.

        The node's own manager already sends a Telegram message when emergency
        mode engages. What it cannot see is duration and repetition: a chain that
        has been up for half an hour is either a real sustained attack or a
        threshold set too low, and both need someone to look. Routing this
        through the alerter also gives it the shared cooldown/dedupe that the
        direct notification never had.
        """
        ad = metrics.get("antiddos") or {}
        if not ad:
            return

        cooldown = settings.alert_cooldown or 1800
        mode = str(ad.get("mode") or "off")
        source = str(ad.get("source") or "none")

        if mode == "on":
            if not state.antiddos_on_since:
                state.antiddos_on_since = now
                if source == "auto":
                    state.antiddos_transitions.append(now)
            active_for = now - state.antiddos_on_since
            if active_for > 1800 and self._cooldown_ok(state, "antiddos_stuck", now, cooldown):
                state.last_alert["antiddos_stuck"] = now
                detail = f"{int(active_for // 60)} min (source: {source})"
                await self._send_and_save(
                    srv, settings, "antiddos_stuck", "critical",
                    self._msg_antiddos(srv, settings, "stuck", detail),
                    {"active_seconds": int(active_for), "source": source},
                )
        else:
            state.antiddos_on_since = 0.0

        # Flapping: three or more auto engagements within an hour means the
        # thresholds do not fit this host's normal traffic.
        cutoff = now - 3600
        state.antiddos_transitions = [t for t in state.antiddos_transitions if t >= cutoff]
        if len(state.antiddos_transitions) >= 3 and self._cooldown_ok(
            state, "antiddos_flap", now, cooldown
        ):
            state.last_alert["antiddos_flap"] = now
            count = len(state.antiddos_transitions)
            await self._send_and_save(
                srv, settings, "antiddos_flap", "warning",
                self._msg_antiddos(srv, settings, "flap", f"{count}x/hour"),
                {"transitions_per_hour": count},
            )

        fill = ad.get("conntrack_fill_pct")
        conntrack_ignored = srv.id in self._trigger_excluded.get("conntrack", set())
        threshold = settings.conntrack_threshold or 80.0
        if settings.conntrack_enabled and not conntrack_ignored and isinstance(
            fill, (int, float)
        ) and fill > threshold and self._cooldown_ok(
            state, "conntrack_high", now, cooldown
        ):
            state.last_alert["conntrack_high"] = now
            await self._send_and_save(
                srv, settings, "conntrack_high", "warning",
                self._msg_antiddos(srv, settings, "conntrack", f"{fill:.0f}%"),
                {
                    "fill_pct": fill,
                    "count": ad.get("conntrack_count"),
                    "max": ad.get("conntrack_max"),
                },
            )

    # ------------------------------------------------------------------
    # Packet loss (relays -> destination addresses), весь парк разом
    # ------------------------------------------------------------------
    def loss_episodes(self) -> dict[str, Episode]:
        return self._loss.episodes

    def _down_server_ids(self, settings: AlertSettings) -> frozenset[int]:
        """Серверы, о недоступности которых панель сообщила и за которыми следит.

        Пометку was_offline снимает только проверка доступности: у сервера,
        для которого её выключили, пометка осталась бы навсегда.
        """
        if not settings.offline_enabled:
            return frozenset()
        unchecked = self._trigger_excluded.get("offline", set())
        return frozenset(
            server_id for server_id, state in self._states.items()
            if state.was_offline and server_id not in unchecked
        )

    def _loss_outage(
        self, servers: Sequence[Server], settings: AlertSettings, excluded_ids: set[int],
        was_down: frozenset[int], now: float,
    ) -> tuple[frozenset[int], frozenset[str]]:
        """Серверы, чьи замеры потерь сейчас не в счёт, и IP, о потерях до которых не пишем.

        Про упавший сервер уже сказал алерт о недоступности: потери до него и по
        его замерам — та же новость второй раз, а после возвращения окна замеров
        ещё помнят простой. Адрес, переехавший на живую ноду, — уже её.
        """
        unsettled = self._outages.update(was_down, self._down_server_ids(settings), now)
        quiet = unsettled | self._awaiting_offline_verdict(servers, settings, excluded_ids)
        if not quiet:
            return unsettled, frozenset()
        latest = get_latest_metrics()
        addresses = {
            address
            for srv in servers if srv.id in quiet
            for address in (url_host(srv.url), *public_interface_ipv4(latest.get(srv.id)))
            if address
        }
        return unsettled, frozenset(addresses - get_loss_registry().live_addresses(except_ids=quiet))

    def _awaiting_offline_verdict(
        self, servers: Sequence[Server], settings: AlertSettings, excluded_ids: set[int],
    ) -> set[int]:
        """Ноды, которые замолчали, но проверка доступности о них ещё не высказалась."""
        if not settings.offline_enabled:
            return set()
        registry = get_loss_registry()
        unchecked = excluded_ids | self._trigger_excluded.get("offline", set())
        return {
            srv.id for srv in servers
            if srv.id not in unchecked
            and VERDICT_WAIT_FROM_SEC < (registry.silent_for(srv.id) or 0) <= VERDICT_WAIT_UNTIL_SEC
            and self._server_is_online(srv, settings)
        }

    @staticmethod
    def _loss_policy(settings: AlertSettings) -> LossPolicy:
        return LossPolicy(
            threshold=settings.packet_loss_threshold or 20.0,
            sustained_sec=settings.packet_loss_sustained_seconds or 300,
            calm_sec=settings.packet_loss_calm_seconds or 900,
            reminder_sec=(settings.packet_loss_reminder_hours or 0) * 3600,
            scope=parse_scope(settings.packet_loss_scope),
            wide_share_pct=settings.packet_loss_wide_share or WIDE_SHARE_PCT,
        )

    async def _check_packet_loss(
        self, settings: AlertSettings, excluded_ids: set[int], now: float,
        servers: Sequence[Server] = (), was_down: frozenset[int] = frozenset(),
    ):
        if not settings.packet_loss_enabled:
            if self._loss.episodes:
                self._loss.reset()
                await self._save_loss_episodes()
            return
        registry = get_loss_registry()
        unsettled, held_ips = self._loss_outage(servers, settings, excluded_ids, was_down, now)
        excluded = excluded_ids | self._trigger_excluded.get("packet_loss", set()) | unsettled
        policy = self._loss_policy(settings)
        rules = registry.target_rules()
        from app.services.backend_quarantine_runner import get_quarantine_runner
        quarantine = get_quarantine_runner()
        observations = collect_observations(registry.fresh(), excluded, rules, quarantine.tracker.reserve_pairs())
        events = self._loss.evaluate(
            observations, policy, now, total_only_targets(observations, rules),
            held_targets(observations, held_ips), quarantine.spoken_targets(),
        )
        await self._save_loss_episodes()
        if events:
            await self._send_loss_digest(settings, events, registry.owners(), policy)

    async def _send_loss_digest(self, settings: AlertSettings, events: list[AlertEvent],
                                owners: dict[str, str], policy: LossPolicy):
        """В историю идёт всё; в Telegram — что положено уровню сообщений (`format_digest`)."""
        lang = self._lang(settings)
        delivery = await self._send_telegram(settings, format_digest(events, owners, policy, lang))
        for record in history_records(events, owners, lang):
            await self._save_history(
                record.server_id, record.server_name,
                "packet_loss_recovery" if record.recovered else "packet_loss",
                "info" if record.recovered else "warning",
                record.message, record.details, None if record.quiet else delivery,
            )

    async def _restore_loss_episodes(self):
        try:
            async with async_session() as db:
                rows = (await db.execute(select(PacketLossEpisode))).scalars().all()
                incident_rows = (await db.execute(select(PacketLossRelayIncident))).scalars().all()
        except Exception as e:
            logger.warning(f"Packet loss episodes restore failed: {e}")
            return
        # Строка, записанная до появления уровня сообщений, — о начале тогда писали всегда
        self._loss.episodes = {
            row.target: Episode(
                level=row.level, opened_at=row.opened_at, last_data_at=row.last_data_at,
                notified_at=row.notified_at, calm_since=row.calm_since, blamed_relay_id=row.blamed_relay_id,
                announced=row.announced is not False,
            )
            for row in rows
        }
        self._loss.incidents = {
            row.relay_id: RelayIncident(
                relay_name=row.relay_name, opened_at=row.opened_at,
                notified_at=row.notified_at, reported=row.reported, announced=row.announced is not False,
            )
            for row in incident_rows
        }
        self._loss_persisted = self._loss_state()

    def _loss_state(self) -> dict:
        return {
            "episodes": {target: asdict(e) for target, e in self._loss.episodes.items()},
            "incidents": {relay_id: asdict(i) for relay_id, i in self._loss.incidents.items()},
        }

    async def _save_loss_episodes(self):
        current = self._loss_state()
        if current == self._loss_persisted:
            return
        try:
            async with async_session() as db:
                await db.execute(delete(PacketLossEpisode))
                await db.execute(delete(PacketLossRelayIncident))
                db.add_all([
                    PacketLossEpisode(target=target, **fields)
                    for target, fields in current["episodes"].items()
                ])
                db.add_all([
                    PacketLossRelayIncident(relay_id=relay_id, **fields)
                    for relay_id, fields in current["incidents"].items()
                ])
                await db.commit()
            self._loss_persisted = current
        except Exception as e:
            logger.error(f"Failed to save packet loss episodes: {e}")

    # ------------------------------------------------------------------
    # Хост самой панели
    # ------------------------------------------------------------------
    async def _check_panel_host(self, settings: AlertSettings, now: float):
        if not settings.panel_host_enabled:
            self._panel.reset()
            return
        # Сбой чтения хоста не должен срывать проверку серверов после него
        try:
            readings = await self._panel_host_readings()
        except Exception as e:
            logger.warning(f"Panel host readings failed: {e}")
            return

        thresholds = {
            PanelResource.CPU: settings.panel_cpu_threshold or 90.0,
            PanelResource.RAM: settings.panel_ram_threshold or 90.0,
            PanelResource.DISK: settings.panel_disk_threshold or 90.0,
        }
        sustained = settings.panel_host_sustained_seconds or 300
        cooldown = settings.alert_cooldown or 1800
        lang = panel_host_alerts.language(self._lang(settings))

        for reading in readings:
            threshold = thresholds[reading.resource]
            policy = ThresholdPolicy(threshold=threshold, sustained_sec=sustained)
            event = self._panel.evaluate(reading, policy, now, cooldown)
            if event is None:
                continue
            minutes = self._panel.high_minutes(reading.resource, now)
            message = panel_host_alerts.format_message(reading, event, threshold, minutes, lang)
            severity = panel_host_alerts.SEVERITY[event]
            await self._alert_panel(
                settings, panel_host_alerts.alert_type(reading.resource, event), severity, message,
                panel_host_alerts.history_details(reading, threshold),
            )

    async def _panel_host_readings(self) -> list[PanelReading]:
        async with async_session() as db:
            load = await load_recent_host_load(db, self._check_interval)
        disk = await asyncio.to_thread(read_host_disk)

        readings = [PanelReading(PanelResource.DISK, disk.percent, free_bytes=disk.free, total_bytes=disk.total)]
        # Нет снапшотов — CPU и память пропускаются, их эпизоды ждут данных
        if load is not None:
            readings += [
                PanelReading(PanelResource.CPU, load.cpu_percent),
                PanelReading(PanelResource.RAM, load.memory_percent, free_bytes=load.memory_available),
            ]
        return readings

    # ------------------------------------------------------------------
    # Steal
    # ------------------------------------------------------------------
    async def _check_steal(
        self,
        srv: Server,
        state: ServerAlertState,
        settings: AlertSettings,
        now: float,
        steal: Optional[float],
        cpu: float,
    ):
        watch = state.steal
        if not settings.steal_enabled or srv.id in self._trigger_excluded["steal"]:
            watch.reset()
            return
        # Нода до 10.34.0 steal не присылает — эпизод ждёт данных, а не закрывается
        if steal is None:
            return

        threshold = settings.steal_threshold or 20.0
        policy = ThresholdPolicy(threshold=threshold, sustained_sec=settings.steal_sustained_seconds or 300)
        event = watch.evaluate(steal, now, policy)
        if event is None:
            return
        alert_type = STEAL_ALERT_TYPES[event]
        details = {"steal": round(steal, 1), "cpu": round(cpu, 1), "threshold": threshold}

        if event is ThresholdEvent.HIGH:
            if not self._cooldown_ok(state, alert_type, now, settings.alert_cooldown or 1800):
                return
            state.last_alert[alert_type] = now
            watch.alerted = True
            minutes = max(1, round(watch.high_for(now) / 60))
            await self._send_and_save(
                srv, settings, alert_type, "warning",
                self._msg_steal_high(srv, settings, steal, threshold, minutes, max(cpu - steal, 0.0)),
                details,
            )
        else:
            await self._send_and_save(
                srv, settings, alert_type, "info",
                self._msg_steal_recovered(srv, settings, steal, threshold),
                details,
            )

    # ------------------------------------------------------------------
    # Load Average
    # ------------------------------------------------------------------
    async def _check_load_avg(
        self,
        srv: Server,
        state: ServerAlertState,
        settings: AlertSettings,
        now: float,
        metrics: dict,
        steal: Optional[float],
    ):
        cpu = metrics.get("cpu", {})
        cores = cpu.get("cores_logical", 1)
        load_avg_1 = cpu.get("load_avg_1", 0)
        # С порогом сравнивается своя очередь сервера: ту, что создал steal,
        # сервер не разгрузит, и сообщает о ней триггер steal
        own_load = load_without_steal(load_avg_1, steal)

        offset = settings.load_avg_threshold_offset if settings.load_avg_threshold_offset is not None else 1.0
        threshold = cores + offset
        required_checks = settings.load_avg_sustained_checks or 3
        cooldown = settings.alert_cooldown or 1800

        if own_load > threshold:
            state.load_avg_fail_count += 1
            if state.load_avg_fail_count >= required_checks:
                if self._cooldown_ok(state, "load_avg_high", now, cooldown):
                    state.last_alert["load_avg_high"] = now
                    state.load_avg_fail_count = 0
                    details = {"load_avg_1": round(load_avg_1, 2), "threshold": round(threshold, 2), "cores": cores}
                    if steal is not None:
                        details |= {"steal": round(steal, 1), "load_without_steal": round(own_load, 2)}
                    await self._send_and_save(
                        srv, settings, "load_avg_high", "warning",
                        self._msg_load_avg(srv, settings, load_avg_1, threshold, cores)
                        + self._load_steal_note(settings, steal, own_load),
                        details,
                    )
        else:
            state.load_avg_fail_count = 0

    # ------------------------------------------------------------------
    # Offline / Recovery
    # ------------------------------------------------------------------
    async def _check_offline(
        self,
        srv: Server,
        state: ServerAlertState,
        settings: AlertSettings,
        is_online: bool,
        now: float,
        probe: Optional[tuple[bool, bool | None]] = None,
    ):
        cooldown = settings.alert_cooldown or 1800

        if is_online:
            if state.was_offline and settings.offline_recovery_notify:
                if self._cooldown_ok(state, "recovery", now, cooldown):
                    state.last_alert["recovery"] = now
                    await self._send_and_save(
                        srv, settings, "recovery", "info",
                        self._msg_recovery(srv, settings),
                        {},
                    )
            state.was_offline = False
            state.offline_unannounced = False
            state.alert_start.pop("offline", None)
            return

        if self._panel_isolated:
            return

        just_went_down = not state.was_offline
        if just_went_down:
            if probe is None:
                logger.info(f"Server {srv.name} appears offline, starting active probe")
                probe = await self._active_probe_sequence(srv)
            is_dead, icmp_reachable = probe

            if not is_dead:
                logger.info(f"Server {srv.name} responded during probe, not offline")
                return

            state.was_offline = True
            state.offline_unannounced = not self._outage_already_announced(srv, state)
            state.offline_icmp_reachable = icmp_reachable
            if not state.offline_unannounced:
                logger.info(f"Server {srv.name} went offline before the panel restart, already reported")

        # Кулдаун глушит повторное падение, но не всю аварию: лежащая дольше него
        # нода обязана дать алерт, иначе о ней не узнают вовсе
        if not state.offline_unannounced or not self._cooldown_ok(state, "offline", now, cooldown):
            return
        state.offline_unannounced = False
        state.last_alert["offline"] = now

        down_minutes = 0 if just_went_down else self._silent_minutes(srv)
        details = {"icmp_reachable": state.offline_icmp_reachable}
        proxy_fault = await self._proxy_fault(srv.proxy_url) if srv.proxy_url else None

        if proxy_fault:
            message = self._msg_offline_proxy(srv, settings, proxy_fault, down_minutes)
            details["proxy_fault"] = proxy_fault.value
        elif state.offline_icmp_reachable:
            message = self._msg_offline_api_only(srv, settings, down_minutes)
        else:
            message = self._msg_offline_full(srv, settings, down_minutes)

        await self._send_and_save(srv, settings, "offline", "critical", message, details)

    async def _check_reserve_link(
        self, srv: Server, state: ServerAlertState, settings: AlertSettings, is_online: bool, now: float,
    ) -> None:
        """Связь с сервером идёт через запасной адрес: сообщить, что основной молчит,
        и что он ожил — когда панель на него вернётся."""
        links = get_node_links()
        link = links.state_of(srv.id)
        if link is not None:
            if state.reserve_link_alerted or not is_online:
                return
            # Короткий провал основного адреса — не новость: алерт уходит,
            # когда адрес молчит дольше заданного срока
            state.reserve_link_since = state.reserve_link_since or now
            if now - state.reserve_link_since < settings.reserve_link_sustained_seconds:
                return
            if not self._cooldown_ok(state, RESERVE_LINK_ALERT, now, settings.alert_cooldown or 1800):
                return
            state.reserve_link_alerted = True
            state.last_alert[RESERVE_LINK_ALERT] = now
            await self._send_and_save(
                srv, settings, RESERVE_LINK_ALERT, "warning",
                self._msg_reserve_link(srv, settings, link.address),
                {"address": link.address},
            )
            return

        if not is_online or not links.enabled:
            # Сервер замолчал целиком — дальше о нём говорит алерт «недоступен»;
            # запасные адреса выключили — сообщать о них больше нечего
            state.reserve_link_since = 0.0
            state.reserve_link_alerted = False
            return
        # Связи нет и тогда, когда сервер упал целиком, и сразу после перезапуска
        # панели, пока она ищет запасной адрес заново. Основной адрес ожил, только
        # если опрос дошёл до ноды именно по нему — до тех пор и отсчёт молчания идёт
        # дальше: смена одного запасного адреса на другой его не обнуляет
        if not links.on_primary(srv.id):
            return
        state.reserve_link_since = 0.0
        if not state.reserve_link_alerted:
            return
        state.reserve_link_alerted = False
        if settings.offline_recovery_notify:
            await self._send_and_save(
                srv, settings, RESERVE_LINK_OVER_ALERT, "info",
                self._msg_reserve_link_over(srv, settings),
                {},
            )

    async def _proxy_fault(self, proxy_url: str) -> ProxyFault | None:
        if proxy_url not in self._proxy_faults:
            self._proxy_faults[proxy_url] = await find_proxy_fault(proxy_url, PROXY_CHECK_TIMEOUT)
        return self._proxy_faults[proxy_url]

    # ------------------------------------------------------------------
    # Resource check (CPU / RAM) with critical threshold + spike
    # ------------------------------------------------------------------
    async def _check_resource(
        self,
        srv: Server,
        state: ServerAlertState,
        settings: AlertSettings,
        now: float,
        cooldown: int,
        *,
        current: float,
        ema: float,
        critical_threshold: float,
        spike_percent: float,
        sustained: int,
        critical_type: str,
        spike_type: str,
        label: str,
        unit: str = "%",
        min_value: float = 0,
        note: str = "",
    ):
        if current >= critical_threshold:
            self._track_condition(state, critical_type, now)
            if self._sustained_met(state, critical_type, now, sustained):
                if self._cooldown_ok(state, critical_type, now, cooldown):
                    state.last_alert[critical_type] = now
                    await self._send_and_save(
                        srv, settings, critical_type, "critical",
                        self._msg_critical(srv, settings, label, current, critical_threshold, unit) + note,
                        {"current": round(current, 1), "threshold": critical_threshold, "ema": round(ema, 1)},
                    )
        else:
            self._clear_condition(state, critical_type)

        if current < min_value:
            self._clear_condition(state, spike_type)
            return

        if ema > 0:
            deviation_pct = ((current - ema) / ema) * 100
        else:
            deviation_pct = 0 if current == 0 else 100

        if deviation_pct > spike_percent:
            self._track_condition(state, spike_type, now)
            if self._sustained_met(state, spike_type, now, sustained):
                if self._cooldown_ok(state, spike_type, now, cooldown):
                    state.last_alert[spike_type] = now
                    await self._send_and_save(
                        srv, settings, spike_type, "warning",
                        self._msg_spike(srv, settings, label, f"{current:.1f}{unit}", f"{ema:.1f}{unit}", deviation_pct) + note,
                        {"current": round(current, 1), "ema": round(ema, 1), "deviation_pct": round(deviation_pct, 1)},
                    )
        else:
            self._clear_condition(state, spike_type)

    # ------------------------------------------------------------------
    # Deviation check (spike + drop) for network / tcp
    # ------------------------------------------------------------------
    async def _check_deviation_both(
        self,
        srv: Server,
        state: ServerAlertState,
        settings: AlertSettings,
        now: float,
        cooldown: int,
        *,
        current_val: float,
        ema_val: float,
        spike_pct: float,
        drop_pct: float,
        sustained: int,
        spike_type: str,
        drop_type: str,
        label: str,
        format_fn=None,
        min_value: float = 0,
    ):
        # Гейт шума: если текущая активность ниже порога значимости —
        # ни падение, ни всплеск не считаем аномалией. Падение с высокого
        # базового до idle (например, ночной простой) — это нормальная
        # смена нагрузки, а не инцидент.
        if current_val < min_value:
            self._clear_condition(state, spike_type)
            self._clear_condition(state, drop_type)
            return

        fmt = format_fn or (lambda v: f"{v:.0f}")

        if ema_val > 0:
            increase_pct = ((current_val - ema_val) / ema_val) * 100
        else:
            increase_pct = 0 if current_val == 0 else 100

        if increase_pct > spike_pct:
            self._track_condition(state, spike_type, now)
            if self._sustained_met(state, spike_type, now, sustained):
                if self._cooldown_ok(state, spike_type, now, cooldown):
                    state.last_alert[spike_type] = now
                    await self._send_and_save(
                        srv, settings, spike_type, "warning",
                        self._msg_spike(srv, settings, label, fmt(current_val), fmt(ema_val), increase_pct),
                        {"current": current_val, "ema": ema_val, "deviation_pct": round(increase_pct, 1)},
                    )
        else:
            self._clear_condition(state, spike_type)

        if ema_val > 0:
            decrease_pct = ((ema_val - current_val) / ema_val) * 100
            if decrease_pct > drop_pct:
                self._track_condition(state, drop_type, now)
                if self._sustained_met(state, drop_type, now, sustained):
                    if self._cooldown_ok(state, drop_type, now, cooldown):
                        state.last_alert[drop_type] = now
                        await self._send_and_save(
                            srv, settings, drop_type, "warning",
                            self._msg_drop(srv, settings, label, fmt(current_val), fmt(ema_val), decrease_pct),
                            {"current": current_val, "ema": ema_val, "deviation_pct": round(decrease_pct, 1)},
                        )
            else:
                self._clear_condition(state, drop_type)
        else:
            self._clear_condition(state, drop_type)

    async def _check_deviation_spike(
        self,
        srv: Server,
        state: ServerAlertState,
        settings: AlertSettings,
        now: float,
        cooldown: int,
        *,
        current_val: float,
        ema_val: float,
        spike_pct: float,
        sustained: int,
        spike_type: str,
        label: str,
        min_value: float = 0,
    ):
        if current_val < min_value:
            self._clear_condition(state, spike_type)
            return

        if ema_val > 0:
            increase_pct = ((current_val - ema_val) / ema_val) * 100
        else:
            increase_pct = 0 if current_val == 0 else 100

        if increase_pct > spike_pct:
            self._track_condition(state, spike_type, now)
            if self._sustained_met(state, spike_type, now, sustained):
                if self._cooldown_ok(state, spike_type, now, cooldown):
                    state.last_alert[spike_type] = now
                    await self._send_and_save(
                        srv, settings, spike_type, "warning",
                        self._msg_spike(srv, settings, label, f"{current_val:.0f}", f"{ema_val:.0f}", increase_pct),
                        {"current": current_val, "ema": ema_val, "deviation_pct": round(increase_pct, 1)},
                    )
        else:
            self._clear_condition(state, spike_type)

    # ------------------------------------------------------------------
    # Helpers: sustained tracking, cooldown, condition management
    # ------------------------------------------------------------------
    @staticmethod
    def _track_condition(state: ServerAlertState, alert_type: str, now: float):
        if alert_type not in state.alert_start:
            state.alert_start[alert_type] = now

    @staticmethod
    def _clear_condition(state: ServerAlertState, alert_type: str):
        state.alert_start.pop(alert_type, None)

    @staticmethod
    def _sustained_met(state: ServerAlertState, alert_type: str, now: float, sustained: int) -> bool:
        started = state.alert_start.get(alert_type)
        if started is None:
            return False
        return (now - started) >= sustained

    @staticmethod
    def _cooldown_ok(state: ServerAlertState, alert_type: str, now: float, cooldown: int) -> bool:
        last = state.last_alert.get(alert_type)
        if last is None:
            return True
        return (now - last) >= cooldown

    # ------------------------------------------------------------------
    # Metric extraction from cached JSON
    # ------------------------------------------------------------------
    @staticmethod
    def _silent_seconds(srv: Server) -> float:
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        return (now_utc - srv.last_seen.replace(tzinfo=None)).total_seconds()

    @staticmethod
    def _silent_minutes(srv: Server) -> int:
        """0 — панель эту ноду ещё ни разу не видела, срок назвать не из чего."""
        if not srv.last_seen:
            return 0
        return max(1, round(ServerAlerter._silent_seconds(srv) / 60))

    @staticmethod
    def _outage_already_announced(srv: Server, state: ServerAlertState) -> bool:
        """Об этой аварии писали до рестарта панели: после алерта нода на связь не выходила.

        Молчащая дольше, чем хранится история, — тоже: её алерт оттуда уже вычищен.
        """
        announced_at = state.offline_announced_at
        if not srv.last_seen:
            return announced_at is not None
        if announced_at is not None and announced_at > srv.last_seen.replace(tzinfo=None):
            return True
        return ServerAlerter._silent_seconds(srv) > timedelta(days=ALERT_HISTORY_RETENTION_DAYS).total_seconds()

    @staticmethod
    def _server_is_online(srv: Server, settings: AlertSettings) -> bool:
        if not srv.last_seen:
            return False
        try:
            interval = settings.check_interval or 60
            threshold = max(1, settings.offline_fail_threshold or 3)
            return ServerAlerter._silent_seconds(srv) < interval * threshold + 30
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Active probe methods
    # ------------------------------------------------------------------
    @staticmethod
    async def _api_probe(srv: Server) -> bool:
        try:
            client = get_node_client(srv)
            response = await asyncio.wait_for(
                client.get(
                    f"{srv.url}/api/metrics",
                    headers=node_auth_headers(srv),
                    timeout=API_PROBE_TIMEOUT,
                ),
                API_PROBE_HARD_TIMEOUT,
            )
            return response.status_code == 200
        except Exception:
            return False

    @staticmethod
    async def _icmp_ping(srv: Server) -> bool:
        try:
            hostname = urlparse(srv.url).hostname
            if not hostname:
                return False
            proc = await asyncio.create_subprocess_exec(
                "ping", "-c", "1", "-W", "3", hostname,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            return await proc.wait() == 0
        except Exception:
            return False

    async def _active_probe_sequence(self, srv: Server) -> tuple[bool, bool | None]:
        """Возвращает (is_dead, icmp_reachable). icmp_reachable=None если сервер ожил во время пробинга."""
        for attempt in range(3):
            if await self._api_probe(srv):
                return False, None
            if attempt < 2:
                await asyncio.sleep(1)

        icmp_ok = await self._icmp_ping(srv)

        if not icmp_ok:
            return True, False

        # ICMP доступен, пробуем API ещё 2 раза с паузой 5 сек
        for attempt in range(2):
            await asyncio.sleep(5)
            if await self._api_probe(srv):
                return False, None

        return True, True

    # ------------------------------------------------------------------
    # Metric extraction from cached JSON
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_cpu(metrics: dict) -> float:
        # Среднее за окно опроса, когда нода его прислала: секундная проба раз
        # в 10–60 с против порога — лотерея, а не нагрузка. Окно без измеренного
        # CPU (per_cpu_avg пуст) отдаёт нули — тогда честнее секундная проба.
        window = metrics.get("window") or {}
        if window.get("per_cpu_avg") and window.get("cpu_avg") is not None:
            return window["cpu_avg"]
        cpu = metrics.get("cpu", {})
        return cpu.get("usage_percent", 0) or 0

    @staticmethod
    def _extract_ram(metrics: dict) -> float:
        mem = metrics.get("memory", {})
        ram = mem.get("ram", {})
        return ram.get("percent", 0) or 0

    @staticmethod
    def _extract_tcp(metrics: dict) -> dict:
        system = metrics.get("system", {})
        conn = system.get("connections", {})
        detailed = system.get("connections_detailed", {}).get("tcp", {})
        src = detailed if detailed else conn
        return {
            "established": (src.get("established", 0) or 0),
            "listen": (src.get("listen", 0) or 0),
            "time_wait": (src.get("time_wait", 0) or 0),
            "close_wait": (src.get("close_wait", 0) or 0),
            "syn_sent": (src.get("syn_sent", 0) or 0),
            "syn_recv": (src.get("syn_recv", 0) or src.get("syn_received", 0) or 0),
            "fin_wait": (src.get("fin_wait", 0) or 0),
        }

    @staticmethod
    def _fmt_bytes_speed(val: float) -> str:
        if val >= 1_000_000_000:
            return f"{val / 1_000_000_000:.1f} GB/s"
        if val >= 1_000_000:
            return f"{val / 1_000_000:.1f} MB/s"
        if val >= 1_000:
            return f"{val / 1_000:.1f} KB/s"
        return f"{val:.0f} B/s"

    # ------------------------------------------------------------------
    # Save to DB + send Telegram
    # ------------------------------------------------------------------
    async def _send_and_save(
        self,
        srv: Server,
        settings: AlertSettings,
        alert_type: str,
        severity: str,
        message: str,
        details: dict,
    ):
        """Алерт уходит не сразу, а в конце обхода: только там видно, сколько
        серверов подняли такой же (см. _deliver_due_alerts)."""
        self._due.append(DueAlert(settings, srv.id, srv.name, alert_type, severity, message, details))

    async def _deliver_due_alerts(self) -> None:
        """Отправить и записать в историю всё, что набрал обход.

        Алерт, который разом подняли больше ALERT_DIGEST_THRESHOLD серверов, уходит
        одной сводкой на месте первого из них. В историю каждый пишется своей
        строкой и со своим текстом — как при отправке по одному.
        """
        names_by_type: dict[str, list[str]] = {}
        for alert in self._due:
            names_by_type.setdefault(alert.alert_type, []).append(alert.server_name)
        digests: dict[str, Optional[TelegramDelivery]] = {}

        # Алерт покидает очередь до своей отправки: сбой на нём не теряет
        # остальные — они уйдут следующим обходом
        while self._due:
            alert = self._due.popleft()
            header = self._msg_header(alert.settings)
            names = names_by_type[alert.alert_type]
            if len(names) <= ALERT_DIGEST_THRESHOLD:
                delivery = await self._notify(alert.settings, alert.severity, alert.message, header)
            else:
                if alert.alert_type not in digests:
                    digest = self._msg_digest(alert.settings, alert.alert_type, names)
                    digests[alert.alert_type] = await self._notify(
                        alert.settings, alert.severity, digest, header,
                    )
                delivery = digests[alert.alert_type]
            await self._save_history(
                alert.server_id, alert.server_name, alert.alert_type,
                alert.severity, alert.message, alert.details, delivery,
            )

    @staticmethod
    async def _notify(
        settings: AlertSettings, severity: str, message: str, header: str,
    ) -> Optional[TelegramDelivery]:
        severity_map = {"critical": "\U0001f534", "warning": "\U0001f7e1", "info": "\U0001f7e2"}
        emoji = severity_map.get(severity, "\u2139\ufe0f")
        return await ServerAlerter._send_telegram(settings, [f"{emoji} <b>{header}</b>\n\n{message}"])

    @staticmethod
    async def _send_telegram(settings: AlertSettings, texts: list[str]) -> Optional[TelegramDelivery]:
        """Отправить сообщения одного события; None — Telegram не настроен.

        Что не ушло из-за сети или сбоя Telegram, сервис доставит позже сам —
        строки истории события узнают об этом через `_mark_delivered`."""
        if not (settings.telegram_bot_token and settings.telegram_chat_id):
            return None
        from app.services.telegram_bot import get_telegram_bot_service
        service = get_telegram_bot_service()
        delivery = TelegramDelivery(list(texts))
        for text in texts:
            delivered = await service.send_message(
                settings.telegram_bot_token, settings.telegram_chat_id, text,
                retry_later=True, on_delivered=partial(ServerAlerter._mark_delivered, delivery, text),
            )
            if delivered:
                delivery.undelivered.remove(text)
        return delivery

    @staticmethod
    async def _mark_delivered(delivery: TelegramDelivery, text: str) -> None:
        delivery.undelivered.remove(text)
        if delivery.done:
            await ServerAlerter._set_notified(delivery.row_ids)

    @staticmethod
    async def _set_notified(row_ids: list[int]) -> None:
        if not row_ids:
            return
        async with async_session() as db:
            await db.execute(update(AlertHistory).where(AlertHistory.id.in_(row_ids)).values(notified=True))
            await db.commit()

    @staticmethod
    async def _save_history(
        server_id: Optional[int],
        server_name: str,
        alert_type: str,
        severity: str,
        message: str,
        details: dict,
        delivery: Optional[TelegramDelivery],
    ):
        waits_for_telegram = delivery is not None and not delivery.done
        if waits_for_telegram and delivery.row_ids:
            details = {**details, TELEGRAM_TEXTS_ROW_KEY: delivery.row_ids[0]}
        elif waits_for_telegram:
            details = {**details, TELEGRAM_TEXTS_KEY: list(delivery.undelivered)}
        row = AlertHistory(
            server_id=server_id,
            server_name=server_name,
            alert_type=alert_type,
            severity=severity,
            message=message,
            details=json.dumps(details, ensure_ascii=False),
            notified=delivery is not None and delivery.done,
        )
        try:
            async with async_session() as db:
                db.add(row)
                await db.commit()
            if not waits_for_telegram:
                return
            delivery.row_ids.append(row.id)
            # Сообщение могло дойти, пока строка писалась в базу
            if delivery.done:
                await ServerAlerter._set_notified([row.id])
        except Exception as e:
            logger.error(f"Failed to save alert history: {e}")

    async def test_telegram(self, bot_token: str, chat_id: str) -> dict:
        from app.services.telegram_bot import get_telegram_bot_service
        text = "\u2705 <b>Test alert</b>\n\nServer monitoring alerts configured successfully!"
        return await get_telegram_bot_service().send_test(bot_token, chat_id, text)


# Singleton
_alerter: Optional[ServerAlerter] = None


def get_server_alerter() -> ServerAlerter:
    global _alerter
    if _alerter is None:
        _alerter = ServerAlerter()
    return _alerter


async def start_server_alerter():
    alerter = get_server_alerter()
    await alerter.start()


async def stop_server_alerter():
    alerter = get_server_alerter()
    await alerter.stop()
