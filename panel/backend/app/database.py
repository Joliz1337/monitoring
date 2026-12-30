"""Database module with PostgreSQL support."""

import json
import logging
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import event, text

from app.config import get_settings
from app import crypto

logger = logging.getLogger(__name__)
settings = get_settings()

# Транзакция, брошенная открытой, держит блокировки строк и не даёт VACUUM
# чистить историю — такое соединение PostgreSQL рвёт сам
IDLE_IN_TRANSACTION_TIMEOUT_MS = 10 * 60 * 1000
# Потолок одного SQL-запроса из API. Фоновые задачи и миграции не ограничены
API_STATEMENT_TIMEOUT_MS = 120 * 1000

# PostgreSQL engine with connection pool sized for concurrent background tasks
pool_size = 40
engine = create_async_engine(
    settings.database_url,
    echo=False,
    pool_size=pool_size,
    max_overflow=80,
    pool_pre_ping=True,
    pool_recycle=3600,
    pool_timeout=30,
    connect_args={
        "server_settings": {"idle_in_transaction_session_timeout": str(IDLE_IN_TRANSACTION_TIMEOUT_MS)},
    },
)


class PanelSession(AsyncSession):
    """Сессия, которая спокойно закрывается на уже оборванном соединении.

    Транзакцию, простоявшую открытой дольше IDLE_IN_TRANSACTION_TIMEOUT_MS, PostgreSQL
    рвёт вместе с соединением. Откатывать после этого нечего, а исключение из
    close() на выходе из `async with` пропустило бы код после блока, хотя
    сессией к тому моменту никто не пользуется."""

    async def close(self) -> None:
        try:
            await super().close()
        except DBAPIError as e:
            if not e.connection_invalidated:
                raise
            logger.warning(f"Session closed on a connection the database had already dropped: {e.orig}")


async_session = async_sessionmaker(engine, class_=PanelSession, expire_on_commit=False)

# Alias for background tasks
async_session_maker = async_session


class DatabaseMaintenanceError(RuntimeError):
    """Панель сама закрыла себе доступ к базе — идёт операция, при которой писать нельзя."""


_maintenance_reason: str | None = None


@event.listens_for(engine.sync_engine, "do_connect")
def _refuse_connections_during_maintenance(dialect, conn_rec, cargs, cparams):
    if _maintenance_reason:
        raise DatabaseMaintenanceError(_maintenance_reason)


@asynccontextmanager
async def database_maintenance(reason: str):
    """Закрыть панели доступ к базе на время операции.

    Восстановление из бэкапа сбрасывает схему и заливает её заново; фоновые
    циклы (сэмплер хоста панели, коллектор, импорт трафика) при этом пишут в
    таблицы прямо между фазами pg_restore — строка, вставленная в свежую
    таблицу до setval последовательности, получает id=1 и дублирует строку из
    дампа, после чего фаза post-data не может создать первичный ключ. Убить
    соединения один раз недостаточно — пул тут же переподключается, поэтому
    новые соединения отклоняются в do_connect до конца операции."""
    global _maintenance_reason
    _maintenance_reason = reason
    await engine.dispose()
    try:
        yield
    finally:
        _maintenance_reason = None


class Base(DeclarativeBase):
    pass


async def run_migrations(conn):
    """Run database migrations for existing tables (PostgreSQL)."""
    
    # Check if servers table exists and has required columns
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'servers'
    """))
    columns = {row[0] for row in result.fetchall()}
    
    if columns:  # Table exists
        # Add missing columns to servers table
        migrations = [
            ("last_seen", "TIMESTAMP"),
            ("last_error", "VARCHAR(500)"),
            ("error_code", "INTEGER"),
            ("last_metrics", "TEXT"),
            ("has_xray_node", "BOOLEAN DEFAULT FALSE"),
            ("proxy_url", "VARCHAR(255)"),
            ("reserved_ports", "TEXT"),
            ("note", "VARCHAR(40)"),
            ("reserve_link_addresses", "VARCHAR(255)"),
        ]
        
        for col_name, col_type in migrations:
            if col_name not in columns:
                try:
                    await conn.execute(text(f'ALTER TABLE servers ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: servers.{col_name}")
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        logger.warning(f"Could not add column {col_name}: {e}")
    
    # Check metrics_snapshots columns
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'metrics_snapshots'
    """))
    snapshot_columns = {row[0] for row in result.fetchall()}
    
    if snapshot_columns and "per_cpu_percent" not in snapshot_columns:
        try:
            await conn.execute(text('ALTER TABLE metrics_snapshots ADD COLUMN "per_cpu_percent" TEXT'))
            logger.info("Added column: metrics_snapshots.per_cpu_percent")
        except Exception:
            pass
    
    # Add TCP state columns to metrics_snapshots
    tcp_snapshot_columns = [
        ("tcp_established", "INTEGER"),
        ("tcp_listen", "INTEGER"),
        ("tcp_time_wait", "INTEGER"),
        ("tcp_close_wait", "INTEGER"),
        ("tcp_syn_sent", "INTEGER"),
        ("tcp_syn_recv", "INTEGER"),
        ("tcp_fin_wait", "INTEGER"),
    ]
    for col_name, col_type in tcp_snapshot_columns:
        if snapshot_columns and col_name not in snapshot_columns:
            try:
                await conn.execute(text(f'ALTER TABLE metrics_snapshots ADD COLUMN "{col_name}" {col_type}'))
                logger.info(f"Added column: metrics_snapshots.{col_name}")
            except Exception:
                pass
    
    # Add TCP state columns to aggregated_metrics
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'aggregated_metrics'
    """))
    agg_columns = {row[0] for row in result.fetchall()}
    
    tcp_agg_columns = [
        ("avg_tcp_established", "FLOAT"),
        ("avg_tcp_listen", "FLOAT"),
        ("avg_tcp_time_wait", "FLOAT"),
        ("avg_tcp_close_wait", "FLOAT"),
        ("avg_tcp_syn_sent", "FLOAT"),
        ("avg_tcp_syn_recv", "FLOAT"),
        ("avg_tcp_fin_wait", "FLOAT"),
    ]
    for col_name, col_type in tcp_agg_columns:
        if agg_columns and col_name not in agg_columns:
            try:
                await conn.execute(text(f'ALTER TABLE aggregated_metrics ADD COLUMN "{col_name}" {col_type}'))
                logger.info(f"Added column: aggregated_metrics.{col_name}")
            except Exception:
                pass
    
    # Check remnawave_user_cache columns
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'remnawave_user_cache'
    """))
    user_cache_columns = {row[0] for row in result.fetchall()}
    
    if user_cache_columns:
        new_columns = [
            ("short_uuid", "VARCHAR(50)"),
            ("expire_at", "TIMESTAMP"),
            ("subscription_url", "VARCHAR(500)"),
            ("sub_revoked_at", "TIMESTAMP"),
            ("traffic_limit_bytes", "BIGINT"),
            ("traffic_limit_strategy", "VARCHAR(20)"),
            ("last_traffic_reset_at", "TIMESTAMP"),
            ("used_traffic_bytes", "BIGINT"),
            ("lifetime_used_traffic_bytes", "BIGINT"),
            ("online_at", "TIMESTAMP"),
            ("first_connected_at", "TIMESTAMP"),
            ("last_connected_node_uuid", "VARCHAR(100)"),
            ("hwid_device_limit", "INTEGER"),
            ("user_email", "VARCHAR(200)"),
            ("description", "TEXT"),
            ("tag", "VARCHAR(100)"),
            ("created_at", "TIMESTAMP"),
            ("updated_at", "TIMESTAMP DEFAULT NOW()"),
        ]
        
        for col_name, col_type in new_columns:
            if col_name not in user_cache_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE remnawave_user_cache ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: remnawave_user_cache.{col_name}")
                except Exception:
                    pass
    
    # Widen VARCHAR(500) → TEXT for long URLs
    if user_cache_columns:
        if "subscription_url" in user_cache_columns:
            try:
                await conn.execute(text('ALTER TABLE remnawave_user_cache ALTER COLUMN "subscription_url" TYPE TEXT'))
            except Exception:
                pass

    # Drop removed Remnawave 2.7.0 fields
    if user_cache_columns:
        for col_name in ("sub_last_user_agent", "sub_last_opened_at"):
            if col_name in user_cache_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE remnawave_user_cache DROP COLUMN "{col_name}"'))
                    logger.info(f"Dropped column: remnawave_user_cache.{col_name}")
                except Exception:
                    pass

    # Check xray_user_ip_stats columns
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_user_ip_stats'
    """))
    ip_stats_columns = {row[0] for row in result.fetchall()}
    
    if ip_stats_columns and "is_infrastructure" not in ip_stats_columns:
        try:
            await conn.execute(text('ALTER TABLE xray_user_ip_stats ADD COLUMN "is_infrastructure" BOOLEAN DEFAULT FALSE'))
            logger.info("Added column: xray_user_ip_stats.is_infrastructure")
        except Exception:
            pass
    
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'xray_test_results'
    """))
    xray_test_columns = {row[0] for row in result.fetchall()}

    # Колонки, добавленные в модель после того, как таблица уже была создана
    # create_all: без них падает вставка каждого прогона, и история пустует
    if xray_test_columns:
        for col_name, col_type in (
            ("location", "VARCHAR(40)"),
            ("location_name", "VARCHAR(200)"),
            ("sni_from_config", "BOOLEAN DEFAULT FALSE"),
            ("speed_server", "VARCHAR(40)"),
        ):
            if col_name in xray_test_columns:
                continue
            try:
                await conn.execute(text(f'ALTER TABLE xray_test_results ADD COLUMN "{col_name}" {col_type}'))
                logger.info(f"Added column: xray_test_results.{col_name}")
            except Exception:
                pass

    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'packet_loss_episodes'
    """))
    loss_episode_columns = {row[0] for row in result.fetchall()}
    if loss_episode_columns and "blamed_relay_id" not in loss_episode_columns:
        try:
            await conn.execute(text('ALTER TABLE packet_loss_episodes ADD COLUMN "blamed_relay_id" INTEGER'))
            logger.info("Added column: packet_loss_episodes.blamed_relay_id")
        except Exception:
            pass

    # О начале эпизодов, открытых до появления уровня сообщений, писали всегда — отсюда TRUE
    for loss_table in ("packet_loss_episodes", "packet_loss_relay_incidents"):
        result = await conn.execute(
            text("SELECT column_name FROM information_schema.columns WHERE table_name = :name"),
            {"name": loss_table},
        )
        loss_columns = {row[0] for row in result.fetchall()}
        if loss_columns and "announced" not in loss_columns:
            try:
                await conn.execute(text(f'ALTER TABLE {loss_table} ADD COLUMN "announced" BOOLEAN DEFAULT TRUE'))
                logger.info(f"Added column: {loss_table}.announced")
            except Exception:
                pass

    # Check remnawave_settings columns
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'remnawave_settings'
    """))
    remnawave_settings_columns = {row[0] for row in result.fetchall()}
    
    if remnawave_settings_columns and "ignored_user_ids" not in remnawave_settings_columns:
        try:
            await conn.execute(text('ALTER TABLE remnawave_settings ADD COLUMN "ignored_user_ids" TEXT'))
            logger.info("Added column: remnawave_settings.ignored_user_ids")
        except Exception:
            pass

    if remnawave_settings_columns and "verify_tls" not in remnawave_settings_columns:
        try:
            await conn.execute(text(
                'ALTER TABLE remnawave_settings ADD COLUMN "verify_tls" BOOLEAN NOT NULL DEFAULT TRUE'
            ))
            logger.info("Added column: remnawave_settings.verify_tls")
        except Exception as e:
            if "already exists" not in str(e).lower():
                logger.warning(f"Could not add remnawave_settings.verify_tls: {e}")

    # Пер-раздельных retention-колонок здесь больше не заводится: их удаляет
    # _migrate_simplify_remnawave в том же init_db(), и пара «добавить → удалить»
    # выполнялась восемью ALTER TABLE при каждом старте панели.

    # Add direction column to blocklist_rules
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'blocklist_rules'
    """))
    blocklist_rules_columns = {row[0] for row in result.fetchall()}
    
    if blocklist_rules_columns and "direction" not in blocklist_rules_columns:
        try:
            await conn.execute(text("ALTER TABLE blocklist_rules ADD COLUMN direction VARCHAR(3) DEFAULT 'in'"))
            logger.info("Added column: blocklist_rules.direction")
        except Exception:
            pass

    if blocklist_rules_columns and "list_type" not in blocklist_rules_columns:
        try:
            await conn.execute(text("ALTER TABLE blocklist_rules ADD COLUMN list_type VARCHAR(10) DEFAULT 'block'"))
            logger.info("Added column: blocklist_rules.list_type")
        except Exception:
            pass
    
    # Add direction column to blocklist_sources
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'blocklist_sources'
    """))
    blocklist_sources_columns = {row[0] for row in result.fetchall()}
    
    if blocklist_sources_columns and "direction" not in blocklist_sources_columns:
        try:
            await conn.execute(text("ALTER TABLE blocklist_sources ADD COLUMN direction VARCHAR(3) DEFAULT 'in'"))
            logger.info("Added column: blocklist_sources.direction")
        except Exception:
            pass
    
    # Add new TCP alert columns to alert_settings
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'alert_settings'
    """))
    alert_columns = {row[0] for row in result.fetchall()}
    
    if alert_columns:
        if "language" not in alert_columns:
            try:
                await conn.execute(text("ALTER TABLE alert_settings ADD COLUMN language VARCHAR(5) DEFAULT 'en'"))
                logger.info("Added column: alert_settings.language")
            except Exception:
                pass

        tcp_alert_columns = [
            ("tcp_synsent_enabled", "BOOLEAN DEFAULT FALSE"),
            ("tcp_synsent_spike_percent", "FLOAT DEFAULT 200.0"),
            ("tcp_synsent_sustained_seconds", "INTEGER DEFAULT 300"),
            ("tcp_synrecv_enabled", "BOOLEAN DEFAULT FALSE"),
            ("tcp_synrecv_spike_percent", "FLOAT DEFAULT 200.0"),
            ("tcp_synrecv_sustained_seconds", "INTEGER DEFAULT 300"),
            ("tcp_finwait_enabled", "BOOLEAN DEFAULT FALSE"),
            ("tcp_finwait_spike_percent", "FLOAT DEFAULT 200.0"),
            ("tcp_finwait_sustained_seconds", "INTEGER DEFAULT 300"),
        ]
        for col_name, col_type in tcp_alert_columns:
            if col_name not in alert_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE alert_settings ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: alert_settings.{col_name}")
                except Exception:
                    pass

        min_value_columns = [
            ("cpu_min_value", "FLOAT DEFAULT 10.0"),
            ("ram_min_value", "FLOAT DEFAULT 10.0"),
            ("network_min_bytes", "FLOAT DEFAULT 1048576.0"),
            ("tcp_min_connections", "INTEGER DEFAULT 100"),
        ]
        for col_name, col_type in min_value_columns:
            if col_name not in alert_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE alert_settings ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: alert_settings.{col_name}")
                except Exception:
                    pass

        exclude_columns = [
            "excluded_server_ids",
            "offline_excluded_server_ids",
            "cpu_excluded_server_ids",
            "ram_excluded_server_ids",
            "network_excluded_server_ids",
            "tcp_excluded_server_ids",
            "load_avg_excluded_server_ids",
        ]
        for col_name in exclude_columns:
            if col_name not in alert_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE alert_settings ADD COLUMN "{col_name}" TEXT'))
                    logger.info(f"Added column: alert_settings.{col_name}")
                except Exception:
                    pass

        load_avg_columns = [
            ("load_avg_enabled", "BOOLEAN DEFAULT TRUE"),
            ("load_avg_threshold_offset", "FLOAT DEFAULT 1.0"),
            ("load_avg_sustained_checks", "INTEGER DEFAULT 3"),
        ]
        for col_name, col_type in load_avg_columns:
            if col_name not in alert_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE alert_settings ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: alert_settings.{col_name}")
                except Exception:
                    pass

        conntrack_columns = [
            ("conntrack_enabled", "BOOLEAN DEFAULT TRUE"),
            ("conntrack_threshold", "FLOAT DEFAULT 80.0"),
            ("conntrack_excluded_server_ids", "TEXT"),
        ]
        for col_name, col_type in conntrack_columns:
            if col_name not in alert_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE alert_settings ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: alert_settings.{col_name}")
                except Exception:
                    pass

        steal_columns = [
            ("steal_enabled", "BOOLEAN DEFAULT TRUE"),
            ("steal_threshold", "FLOAT DEFAULT 20.0"),
            ("steal_sustained_seconds", "INTEGER DEFAULT 300"),
            ("steal_excluded_server_ids", "TEXT"),
        ]
        for col_name, col_type in steal_columns:
            if col_name not in alert_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE alert_settings ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: alert_settings.{col_name}")
                except Exception:
                    pass

        packet_loss_columns = [
            ("packet_loss_enabled", "BOOLEAN DEFAULT TRUE"),
            ("packet_loss_threshold", "FLOAT DEFAULT 20.0"),
            ("packet_loss_sustained_seconds", "INTEGER DEFAULT 300"),
            ("packet_loss_calm_seconds", "INTEGER DEFAULT 900"),
            ("packet_loss_reminder_hours", "INTEGER DEFAULT 0"),
            ("packet_loss_excluded_server_ids", "TEXT"),
            ("packet_loss_scope", "VARCHAR(8) DEFAULT 'all'"),
            ("packet_loss_wide_share", "INTEGER DEFAULT 50"),
        ]
        for col_name, col_type in packet_loss_columns:
            if col_name not in alert_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE alert_settings ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: alert_settings.{col_name}")
                except Exception:
                    pass

        panel_host_columns = [
            ("panel_host_enabled", "BOOLEAN DEFAULT TRUE"),
            ("panel_cpu_threshold", "FLOAT DEFAULT 90.0"),
            ("panel_ram_threshold", "FLOAT DEFAULT 90.0"),
            ("panel_disk_threshold", "FLOAT DEFAULT 90.0"),
            ("panel_host_sustained_seconds", "INTEGER DEFAULT 300"),
        ]
        for col_name, col_type in panel_host_columns:
            if col_name not in alert_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE alert_settings ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: alert_settings.{col_name}")
                except Exception:
                    pass

        if "reserve_link_sustained_seconds" not in alert_columns:
            try:
                await conn.execute(text(
                    'ALTER TABLE alert_settings ADD COLUMN "reserve_link_sustained_seconds" INTEGER DEFAULT 600'
                ))
                logger.info("Added column: alert_settings.reserve_link_sustained_seconds")
            except Exception:
                pass

        # Подтянуть старые дефолты шумовых порогов к новым значениям.
        # Срабатывает только если пользователь не менял значения вручную —
        # т.е. они точно равны предыдущим встроенным дефолтам.
        try:
            await conn.execute(text(
                "UPDATE alert_settings SET network_min_bytes = 1048576.0 "
                "WHERE network_min_bytes = 102400.0"
            ))
            await conn.execute(text(
                "UPDATE alert_settings SET tcp_min_connections = 100 "
                "WHERE tcp_min_connections = 10"
            ))
        except Exception:
            pass

    # Алерты о хосте панели пишутся без сервера. Выполняется на каждом старте:
    # восстановленный бэкап старой версии возвращает NOT NULL из своей схемы
    try:
        await conn.execute(text("ALTER TABLE alert_history ALTER COLUMN server_id DROP NOT NULL"))
    except Exception as e:
        logger.debug(f"alert_history.server_id DROP NOT NULL: {e}")

    # Add webhook columns to torrent_blocker_settings
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'torrent_blocker_settings'
    """))
    torrent_blocker_columns = {row[0] for row in result.fetchall()}

    if torrent_blocker_columns:
        webhook_columns = [
            ("webhook_enabled", "BOOLEAN DEFAULT FALSE"),
            ("webhook_url", "TEXT"),
            ("webhook_secret", "TEXT"),
            ("webhook_delay_seconds", "INTEGER DEFAULT 60"),
        ]
        for col_name, col_type in webhook_columns:
            if col_name not in torrent_blocker_columns:
                try:
                    await conn.execute(text(f'ALTER TABLE torrent_blocker_settings ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: torrent_blocker_settings.{col_name}")
                except Exception:
                    pass

    # Drop redundant indexes (covered by unique constraints or low-cardinality)
    redundant_indexes = [
        "idx_xray_stats_server",      # covered by PK (server_id, ...)
        "idx_xray_stats_visits",       # visit_count never filtered directly
        "idx_user_ip_server",          # covered by PK (server_id, ...)
        "idx_user_ip_infra",           # boolean low-cardinality, seq scan is faster
        "idx_ip_dest_server",          # covered by PK (server_id, ...)
        "idx_user_ip_source",          # replaced by idx_user_ip_source_ip_id
        "idx_xray_stats_email",        # covered by PK (email, source_ip, host)
    ]
    for idx_name in redundant_indexes:
        try:
            await conn.execute(text(f'DROP INDEX IF EXISTS "{idx_name}"'))
        except Exception:
            pass
    
    # Composite indexes for period-filtered queries
    period_indexes = [
        ('idx_xray_stats_email_last_seen', 'xray_stats (email, last_seen)'),
        ('idx_xray_stats_lastseen_email', 'xray_stats (last_seen, email)'),
        ('idx_xray_stats_email_sourceip', 'xray_stats (email, source_ip)'),
    ]
    for idx_name, idx_def in period_indexes:
        try:
            await conn.execute(text(f'CREATE INDEX IF NOT EXISTS {idx_name} ON {idx_def}'))
        except Exception:
            pass
    
    # Drop unused hit_count column from xray_destinations
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_destinations'
    """))
    xray_dest_columns = {row[0] for row in result.fetchall()}
    
    if xray_dest_columns and "hit_count" in xray_dest_columns:
        try:
            await conn.execute(text('ALTER TABLE xray_destinations DROP COLUMN "hit_count"'))
            logger.info("Dropped column: xray_destinations.hit_count")
        except Exception:
            pass
    
    # Migrate xray_visit_stats and xray_ip_destination_stats to use normalized destinations
    await _migrate_destinations_normalization(conn)
    
    # Add host column to xray_destinations
    await _migrate_destination_host(conn)
    
    # Normalize source_ip into xray_source_ips table
    await _migrate_source_ip_normalization(conn)
    
    # Remove surrogate id columns and convert to composite PKs
    await _migrate_remove_surrogate_ids(conn)
    
    # Migrate to single xray_stats table (replaces 5 old tables)
    await _migrate_to_single_stats_table(conn)

    # HAProxy config profiles: add columns to servers table
    if columns:
        haproxy_profile_columns = [
            ("active_haproxy_profile_id", "INTEGER"),
            ("haproxy_config_hash", "VARCHAR(64)"),
            ("haproxy_last_sync_at", "TIMESTAMP"),
            ("haproxy_sync_status", "VARCHAR(20)"),
            ("haproxy_listen_ips", "TEXT"),
            ("haproxy_source_ips", "TEXT"),
            ("link_capacity_mbit", "INTEGER"),
        ]
        for col_name, col_type in haproxy_profile_columns:
            if col_name not in columns:
                try:
                    await conn.execute(text(f'ALTER TABLE servers ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: servers.{col_name}")
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        logger.warning(f"Could not add column {col_name}: {e}")

    # Firewall (UFW) profile binding columns
    if columns:
        firewall_profile_columns = [
            ("active_firewall_profile_id", "INTEGER"),
            ("firewall_rules_hash", "VARCHAR(64)"),
            ("firewall_last_sync_at", "TIMESTAMP"),
            ("firewall_sync_status", "VARCHAR(20)"),
        ]
        for col_name, col_type in firewall_profile_columns:
            if col_name not in columns:
                try:
                    await conn.execute(text(f'ALTER TABLE servers ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: servers.{col_name}")
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        logger.warning(f"Could not add column {col_name}: {e}")

    # DNAT profile binding columns
    if columns:
        dnat_profile_columns = [
            ("active_dnat_profile_id", "INTEGER"),
            ("dnat_rules_hash", "VARCHAR(64)"),
            ("dnat_last_sync_at", "TIMESTAMP"),
            ("dnat_sync_status", "VARCHAR(20)"),
            ("dnat_link_position", "INTEGER"),
        ]
        for col_name, col_type in dnat_profile_columns:
            if col_name not in columns:
                try:
                    await conn.execute(text(f'ALTER TABLE servers ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: servers.{col_name}")
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        logger.warning(f"Could not add column {col_name}: {e}")

    # Anti-DDoS emergency-mode state columns (mirrored from node watchdog)
    if columns:
        antiddos_columns = [
            ("antiddos_emergency_mode", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("antiddos_source", "VARCHAR(10)"),
            ("antiddos_since", "TIMESTAMP"),
            ("antiddos_reason", "VARCHAR(200)"),
            ("antiddos_watchdog", "BOOLEAN NOT NULL DEFAULT TRUE"),
            ("antiddos_last_sync_at", "TIMESTAMP"),
        ]
        for col_name, col_type in antiddos_columns:
            if col_name not in columns:
                try:
                    await conn.execute(text(f'ALTER TABLE servers ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: servers.{col_name}")
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        logger.warning(f"Could not add column {col_name}: {e}")

    # Node image delivery + SSH credentials (encrypted) for TSPU-blocked nodes
    if columns:
        image_delivery_columns = [
            ("image_delivery", "VARCHAR(10) NOT NULL DEFAULT 'auto'"),
            ("ssh_host", "VARCHAR(255)"),
            ("ssh_port", "INTEGER"),
            ("ssh_user", "VARCHAR(100)"),
            ("ssh_password", "TEXT"),
            ("ssh_private_key", "TEXT"),
            ("ssh_passphrase", "TEXT"),
            ("ssh_host_key", "TEXT"),
            ("ssh_proxy", "TEXT"),
            ("ssh_proxy_mode", "VARCHAR(10)"),
        ]
        for col_name, col_type in image_delivery_columns:
            if col_name not in columns:
                try:
                    await conn.execute(text(f'ALTER TABLE servers ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: servers.{col_name}")
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        logger.warning(f"Could not add column {col_name}: {e}")

    # Кэш фактического порта sshd с ноды (для проверки SSH в firewall-профилях)
    if columns and "sshd_port" not in columns:
        try:
            await conn.execute(text('ALTER TABLE servers ADD COLUMN "sshd_port" INTEGER'))
            logger.info("Added column: servers.sshd_port")
        except Exception as e:
            if "already exists" not in str(e).lower():
                logger.warning(f"Could not add column sshd_port: {e}")

    # Remnawave nginx profile binding columns
    if columns:
        remnawave_nginx_columns = [
            ("active_remnawave_nginx_profile_id", "INTEGER"),
            ("remnawave_nginx_domain", "VARCHAR(255)"),
            ("remnawave_nginx_config_hash", "VARCHAR(64)"),
            ("remnawave_nginx_node_hash", "VARCHAR(64)"),
            ("remnawave_nginx_last_sync_at", "TIMESTAMP"),
            ("remnawave_nginx_sync_status", "VARCHAR(20)"),
            ("remnawave_nginx_detected", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("remnawave_nginx_disabled", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ]
        for col_name, col_type in remnawave_nginx_columns:
            if col_name not in columns:
                try:
                    await conn.execute(text(f'ALTER TABLE servers ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: servers.{col_name}")
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        logger.warning(f"Could not add column {col_name}: {e}")

    # PKI (mTLS канал panel↔node): singleton таблица keygen + колонки в servers
    try:
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS keygen (
                id INTEGER PRIMARY KEY,
                ca_cert_pem TEXT NOT NULL,
                ca_key_pem TEXT NOT NULL,
                client_cert_pem TEXT NOT NULL,
                client_key_pem TEXT NOT NULL,
                shared_node_cert_pem TEXT,
                shared_node_key_pem TEXT,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """))
    except Exception as e:
        if "already exists" not in str(e).lower():
            logger.warning(f"Could not create keygen table: {e}")

    keygen_columns_result = await conn.execute(text(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'keygen'"
    ))
    keygen_columns = {row[0] for row in keygen_columns_result.fetchall()}
    for col_name in ("shared_node_cert_pem", "shared_node_key_pem"):
        if col_name not in keygen_columns:
            try:
                await conn.execute(text(f'ALTER TABLE keygen ADD COLUMN "{col_name}" TEXT'))
                logger.info(f"Added column: keygen.{col_name}")
            except Exception as e:
                if "already exists" not in str(e).lower():
                    logger.warning(f"Could not add column keygen.{col_name}: {e}")

    try:
        await conn.execute(text("ALTER TABLE servers ALTER COLUMN api_key DROP NOT NULL"))
    except Exception as e:
        if "does not exist" not in str(e).lower() and "is not" not in str(e).lower():
            logger.debug(f"api_key DROP NOT NULL: {e}")

    if columns:
        pki_columns = [
            ("pki_enabled", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("uses_shared_cert", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("dedicated_cert", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ]
        for col_name, col_type in pki_columns:
            if col_name not in columns:
                try:
                    await conn.execute(text(f'ALTER TABLE servers ADD COLUMN "{col_name}" {col_type}'))
                    logger.info(f"Added column: servers.{col_name}")
                except Exception as e:
                    if "already exists" not in str(e).lower():
                        logger.warning(f"Could not add column {col_name}: {e}")

        legacy_pki_columns = [
            "node_cert_pem",
            "node_key_pem",
            "node_cert_fingerprint",
            "node_cert_issued_at",
            "node_cert_expires_at",
        ]
        for col_name in legacy_pki_columns:
            if col_name in columns:
                try:
                    await conn.execute(text(f'ALTER TABLE servers DROP COLUMN "{col_name}"'))
                    logger.info(f"Dropped legacy column: servers.{col_name}")
                except Exception as e:
                    logger.warning(f"Could not drop column {col_name}: {e}")

    await _ensure_fk_constraints(conn)



async def _ensure_fk_constraints(conn):
    """Add missing FK constraints to tables created before create_all added them."""
    fk_specs = [
        ("server_cache", "server_cache_server_id_fkey", "server_id", "servers", "id"),
        ("metrics_snapshots", "metrics_snapshots_server_id_fkey", "server_id", "servers", "id"),
        ("aggregated_metrics", "aggregated_metrics_server_id_fkey", "server_id", "servers", "id"),
        ("blocklist_rules", "blocklist_rules_server_id_fkey", "server_id", "servers", "id"),
        ("alert_history", "alert_history_server_id_fkey", "server_id", "servers", "id"),
        ("firewall_sync_log", "firewall_sync_log_server_id_fkey", "server_id", "servers", "id"),
    ]
    result = await conn.execute(text(
        "SELECT conname FROM pg_constraint WHERE contype = 'f'"
    ))
    existing = {row[0] for row in result.fetchall()}

    for table, con_name, col, ref_table, ref_col in fk_specs:
        if con_name in existing:
            continue
        try:
            await conn.execute(text(
                f"DELETE FROM {table} WHERE {col} IS NOT NULL "
                f"AND {col} NOT IN (SELECT {ref_col} FROM {ref_table})"
            ))
            await conn.execute(text(
                f"ALTER TABLE {table} ADD CONSTRAINT {con_name} "
                f"FOREIGN KEY ({col}) REFERENCES {ref_table}({ref_col}) ON DELETE CASCADE"
            ))
            logger.info(f"Added FK constraint: {con_name}")
        except Exception as e:
            if "already exists" not in str(e).lower():
                logger.warning(f"Could not add FK {con_name}: {e}")


async def _migrate_destinations_normalization(conn):
    """Migrate destination columns to use normalized xray_destinations table.
    
    This migration is idempotent - safe to run multiple times.
    Handles partially completed migrations gracefully.
    """
    
    # Get current state of xray_visit_stats
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_visit_stats'
    """))
    visit_stats_columns = {row[0] for row in result.fetchall()}
    
    if not visit_stats_columns:
        return  # Table doesn't exist yet, will be created fresh
    
    has_destination = "destination" in visit_stats_columns
    has_destination_id = "destination_id" in visit_stats_columns
    
    # Migration complete: destination_id exists, old destination column is gone
    if has_destination_id and not has_destination:
        logger.info("Destination normalization already complete")
        return
    
    # Nothing to migrate: no old destination column
    if not has_destination and not has_destination_id:
        return
    
    logger.info("Starting destination normalization migration...")
    
    # Get xray_ip_destination_stats columns
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_ip_destination_stats'
    """))
    ip_dest_columns = {row[0] for row in result.fetchall()}
    
    # Step 1: Populate xray_destinations from existing data (if destination column exists)
    if has_destination:
        logger.info("Populating xray_destinations table...")
        try:
            await conn.execute(text("""
                INSERT INTO xray_destinations (destination, first_seen, hit_count)
                SELECT DISTINCT destination, MIN(first_seen), SUM(visit_count)
                FROM xray_visit_stats
                WHERE destination IS NOT NULL
                GROUP BY destination
                ON CONFLICT (destination) DO UPDATE SET hit_count = xray_destinations.hit_count + EXCLUDED.hit_count
            """))
        except Exception as e:
            logger.warning(f"Populating xray_destinations from visit_stats: {e}")
        
        # Also from xray_ip_destination_stats if it has old destination column
        if ip_dest_columns and "destination" in ip_dest_columns:
            try:
                await conn.execute(text("""
                    INSERT INTO xray_destinations (destination, first_seen, hit_count)
                    SELECT DISTINCT destination, MIN(first_seen), SUM(connection_count)
                    FROM xray_ip_destination_stats
                    WHERE destination IS NOT NULL
                    GROUP BY destination
                    ON CONFLICT (destination) DO UPDATE SET hit_count = xray_destinations.hit_count + EXCLUDED.hit_count
                """))
            except Exception as e:
                logger.warning(f"Populating xray_destinations from ip_dest_stats: {e}")
    
    # Step 2: Add destination_id column if not exists
    if not has_destination_id:
        logger.info("Adding destination_id column to xray_visit_stats...")
        try:
            await conn.execute(text("""
                ALTER TABLE xray_visit_stats ADD COLUMN destination_id INTEGER
            """))
        except Exception as e:
            if "already exists" not in str(e).lower():
                logger.warning(f"Adding destination_id column: {e}")
    
    # Step 3: Populate destination_id where it's NULL (handles partial migration)
    if has_destination:
        logger.info("Populating destination_id in xray_visit_stats...")
        try:
            await conn.execute(text("""
                UPDATE xray_visit_stats vs
                SET destination_id = d.id
                FROM xray_destinations d
                WHERE vs.destination = d.destination AND vs.destination_id IS NULL
            """))
        except Exception as e:
            logger.warning(f"Populating destination_id: {e}")
    
    # Step 4: Delete rows where destination_id is still null
    try:
        await conn.execute(text("""
            DELETE FROM xray_visit_stats WHERE destination_id IS NULL
        """))
    except Exception as e:
        logger.warning(f"Deleting orphaned rows: {e}")
    
    # Step 5: Make destination_id NOT NULL (if not already)
    try:
        await conn.execute(text("""
            ALTER TABLE xray_visit_stats 
            ALTER COLUMN destination_id SET NOT NULL
        """))
    except Exception as e:
        if "already" not in str(e).lower():
            logger.warning(f"Setting NOT NULL: {e}")
    
    # Step 6: Drop old unique constraint if exists
    try:
        await conn.execute(text("""
            ALTER TABLE xray_visit_stats DROP CONSTRAINT IF EXISTS uq_xray_stats_unique
        """))
    except Exception:
        pass
    
    # Step 7: Add new unique constraint (server_id, destination_id, email) - NO created_at
    try:
        await conn.execute(text("""
            ALTER TABLE xray_visit_stats 
            ADD CONSTRAINT uq_xray_stats_unique_v2 UNIQUE (server_id, destination_id, email)
        """))
    except Exception as e:
        if "already exists" not in str(e).lower():
            logger.debug(f"Adding unique constraint: {e}")
    
    # Step 8: Add FK constraint
    try:
        await conn.execute(text("""
            ALTER TABLE xray_visit_stats 
            ADD CONSTRAINT fk_visit_stats_destination 
            FOREIGN KEY (destination_id) REFERENCES xray_destinations(id) ON DELETE CASCADE
        """))
    except Exception as e:
        if "already exists" not in str(e).lower():
            logger.debug(f"Adding FK constraint: {e}")
    
    # Step 9: Drop old destination column
    if has_destination:
        logger.info("Dropping old destination column from xray_visit_stats...")
        try:
            await conn.execute(text("""
                ALTER TABLE xray_visit_stats DROP COLUMN IF EXISTS destination
            """))
        except Exception as e:
            logger.warning(f"Dropping destination column: {e}")
    
    # Now migrate xray_ip_destination_stats
    ip_has_destination = "destination" in ip_dest_columns
    ip_has_destination_id = "destination_id" in ip_dest_columns
    
    if ip_dest_columns and ip_has_destination:
        logger.info("Migrating xray_ip_destination_stats...")
        
        # Add destination_id column if not exists
        if not ip_has_destination_id:
            try:
                await conn.execute(text("""
                    ALTER TABLE xray_ip_destination_stats ADD COLUMN destination_id INTEGER
                """))
            except Exception as e:
                if "already exists" not in str(e).lower():
                    logger.warning(f"Adding destination_id to ip_dest_stats: {e}")
        
        # Populate destination_id
        try:
            await conn.execute(text("""
                UPDATE xray_ip_destination_stats ips
                SET destination_id = d.id
                FROM xray_destinations d
                WHERE ips.destination = d.destination AND ips.destination_id IS NULL
            """))
        except Exception as e:
            logger.warning(f"Populating destination_id in ip_dest_stats: {e}")
        
        # Delete orphaned rows
        try:
            await conn.execute(text("""
                DELETE FROM xray_ip_destination_stats WHERE destination_id IS NULL
            """))
        except Exception as e:
            logger.warning(f"Deleting orphaned ip_dest_stats rows: {e}")
        
        # Make NOT NULL
        try:
            await conn.execute(text("""
                ALTER TABLE xray_ip_destination_stats 
                ALTER COLUMN destination_id SET NOT NULL
            """))
        except Exception as e:
            if "already" not in str(e).lower():
                logger.warning(f"Setting NOT NULL on ip_dest_stats: {e}")
        
        # Drop old constraint
        try:
            await conn.execute(text("""
                ALTER TABLE xray_ip_destination_stats DROP CONSTRAINT IF EXISTS uq_ip_dest_stats_unique
            """))
        except Exception:
            pass
        
        # Add new constraint (server_id, email, source_ip, destination_id) - NO created_at
        try:
            await conn.execute(text("""
                ALTER TABLE xray_ip_destination_stats 
                ADD CONSTRAINT uq_ip_dest_stats_unique_v2 UNIQUE (server_id, email, source_ip, destination_id)
            """))
        except Exception as e:
            if "already exists" not in str(e).lower():
                logger.debug(f"Adding unique constraint to ip_dest_stats: {e}")
        
        # Add FK
        try:
            await conn.execute(text("""
                ALTER TABLE xray_ip_destination_stats 
                ADD CONSTRAINT fk_ip_dest_stats_destination 
                FOREIGN KEY (destination_id) REFERENCES xray_destinations(id) ON DELETE CASCADE
            """))
        except Exception as e:
            if "already exists" not in str(e).lower():
                logger.debug(f"Adding FK to ip_dest_stats: {e}")
        
        # Drop old column
        try:
            await conn.execute(text("""
                ALTER TABLE xray_ip_destination_stats DROP COLUMN IF EXISTS destination
            """))
        except Exception as e:
            logger.warning(f"Dropping destination column from ip_dest_stats: {e}")
    
    logger.info("Destination normalization migration completed")


async def _migrate_destination_host(conn):
    """Add host column to xray_destinations and populate from existing destinations.
    
    host = destination without :port suffix, used for fast GROUP BY.
    """
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_destinations'
    """))
    columns = {row[0] for row in result.fetchall()}
    
    if not columns or "host" in columns:
        return  # Table doesn't exist or already has host column
    
    logger.info("Adding host column to xray_destinations...")
    
    try:
        await conn.execute(text('ALTER TABLE xray_destinations ADD COLUMN "host" VARCHAR(500)'))
    except Exception as e:
        if "already exists" not in str(e).lower():
            logger.warning(f"Adding host column: {e}")
        return
    
    # Populate host from destination (strip :port suffix)
    await conn.execute(text("""
        UPDATE xray_destinations 
        SET host = regexp_replace(destination, ':\\d+$', '')
        WHERE host IS NULL
    """))
    
    # Create index
    try:
        await conn.execute(text('CREATE INDEX IF NOT EXISTS "idx_xray_dest_host" ON xray_destinations ("host")'))
    except Exception:
        pass
    
    logger.info("Host column added and populated in xray_destinations")


async def _migrate_source_ip_normalization(conn):
    """Normalize source_ip into xray_source_ips table.
    
    Replaces VARCHAR(45) source_ip with INTEGER source_ip_id FK
    in xray_user_ip_stats and xray_ip_destination_stats.
    """
    # Check if migration is needed
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_user_ip_stats'
    """))
    ip_stats_columns = {row[0] for row in result.fetchall()}
    
    if not ip_stats_columns:
        return  # Table doesn't exist yet
    
    has_source_ip = "source_ip" in ip_stats_columns
    has_source_ip_id = "source_ip_id" in ip_stats_columns
    
    # Already migrated
    if has_source_ip_id and not has_source_ip:
        return
    
    # Nothing to migrate
    if not has_source_ip and not has_source_ip_id:
        return
    
    logger.info("Starting source_ip normalization migration...")
    
    # Step 1: Ensure xray_source_ips table exists (create_all should handle it,
    # but populate from existing data)
    try:
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS xray_source_ips (
                id SERIAL PRIMARY KEY,
                ip VARCHAR(45) NOT NULL UNIQUE,
                first_seen TIMESTAMP DEFAULT NOW()
            )
        """))
    except Exception as e:
        logger.warning(f"Creating xray_source_ips: {e}")
    
    # Step 2: Populate xray_source_ips from existing data
    if has_source_ip:
        logger.info("Populating xray_source_ips from existing data...")
        try:
            await conn.execute(text("""
                INSERT INTO xray_source_ips (ip, first_seen)
                SELECT DISTINCT source_ip, MIN(first_seen)
                FROM xray_user_ip_stats
                WHERE source_ip IS NOT NULL
                GROUP BY source_ip
                ON CONFLICT (ip) DO NOTHING
            """))
        except Exception as e:
            logger.warning(f"Populating from user_ip_stats: {e}")
        
        # Also from xray_ip_destination_stats
        result2 = await conn.execute(text("""
            SELECT column_name FROM information_schema.columns 
            WHERE table_name = 'xray_ip_destination_stats'
        """))
        ip_dest_columns = {row[0] for row in result2.fetchall()}
        
        if ip_dest_columns and "source_ip" in ip_dest_columns:
            try:
                await conn.execute(text("""
                    INSERT INTO xray_source_ips (ip, first_seen)
                    SELECT DISTINCT source_ip, MIN(first_seen)
                    FROM xray_ip_destination_stats
                    WHERE source_ip IS NOT NULL
                    GROUP BY source_ip
                    ON CONFLICT (ip) DO NOTHING
                """))
            except Exception as e:
                logger.warning(f"Populating from ip_dest_stats: {e}")
    
    # Step 3: Add source_ip_id column if not exists
    if not has_source_ip_id:
        try:
            await conn.execute(text("""
                ALTER TABLE xray_user_ip_stats ADD COLUMN source_ip_id INTEGER
            """))
        except Exception as e:
            if "already exists" not in str(e).lower():
                logger.warning(f"Adding source_ip_id to user_ip_stats: {e}")
    
    # Step 4: Populate source_ip_id
    if has_source_ip:
        logger.info("Populating source_ip_id in xray_user_ip_stats...")
        try:
            await conn.execute(text("""
                UPDATE xray_user_ip_stats uis
                SET source_ip_id = sip.id
                FROM xray_source_ips sip
                WHERE uis.source_ip = sip.ip AND uis.source_ip_id IS NULL
            """))
        except Exception as e:
            logger.warning(f"Populating source_ip_id: {e}")
    
    # Delete orphaned rows
    try:
        await conn.execute(text("DELETE FROM xray_user_ip_stats WHERE source_ip_id IS NULL"))
    except Exception:
        pass
    
    # Make NOT NULL
    try:
        await conn.execute(text("ALTER TABLE xray_user_ip_stats ALTER COLUMN source_ip_id SET NOT NULL"))
    except Exception:
        pass
    
    # Drop old unique constraint
    try:
        await conn.execute(text("ALTER TABLE xray_user_ip_stats DROP CONSTRAINT IF EXISTS uq_user_ip_stats_unique"))
    except Exception:
        pass
    
    # Add FK
    try:
        await conn.execute(text("""
            ALTER TABLE xray_user_ip_stats 
            ADD CONSTRAINT fk_user_ip_stats_source_ip 
            FOREIGN KEY (source_ip_id) REFERENCES xray_source_ips(id) ON DELETE CASCADE
        """))
    except Exception as e:
        if "already exists" not in str(e).lower():
            logger.debug(f"Adding FK: {e}")
    
    # Drop old source_ip column
    if has_source_ip:
        try:
            await conn.execute(text("ALTER TABLE xray_user_ip_stats DROP COLUMN IF EXISTS source_ip"))
            logger.info("Dropped source_ip column from xray_user_ip_stats")
        except Exception as e:
            logger.warning(f"Dropping source_ip: {e}")
    
    # Create index on source_ip_id
    try:
        await conn.execute(text('CREATE INDEX IF NOT EXISTS "idx_user_ip_source_ip_id" ON xray_user_ip_stats ("source_ip_id")'))
    except Exception:
        pass
    
    # === Now migrate xray_ip_destination_stats ===
    result3 = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_ip_destination_stats'
    """))
    ip_dest_cols = {row[0] for row in result3.fetchall()}
    
    if not ip_dest_cols:
        logger.info("Source IP normalization completed (no ip_dest_stats table)")
        return
    
    ip_dest_has_source_ip = "source_ip" in ip_dest_cols
    ip_dest_has_source_ip_id = "source_ip_id" in ip_dest_cols
    
    if ip_dest_has_source_ip:
        logger.info("Migrating xray_ip_destination_stats source_ip...")
        
        if not ip_dest_has_source_ip_id:
            try:
                await conn.execute(text("ALTER TABLE xray_ip_destination_stats ADD COLUMN source_ip_id INTEGER"))
            except Exception as e:
                if "already exists" not in str(e).lower():
                    logger.warning(f"Adding source_ip_id to ip_dest_stats: {e}")
        
        # Populate source_ip_id
        try:
            await conn.execute(text("""
                UPDATE xray_ip_destination_stats ids
                SET source_ip_id = sip.id
                FROM xray_source_ips sip
                WHERE ids.source_ip = sip.ip AND ids.source_ip_id IS NULL
            """))
        except Exception as e:
            logger.warning(f"Populating source_ip_id in ip_dest_stats: {e}")
        
        # Delete orphaned rows
        try:
            await conn.execute(text("DELETE FROM xray_ip_destination_stats WHERE source_ip_id IS NULL"))
        except Exception:
            pass
        
        # Make NOT NULL
        try:
            await conn.execute(text("ALTER TABLE xray_ip_destination_stats ALTER COLUMN source_ip_id SET NOT NULL"))
        except Exception:
            pass
        
        # Drop old constraint
        try:
            await conn.execute(text("ALTER TABLE xray_ip_destination_stats DROP CONSTRAINT IF EXISTS uq_ip_dest_stats_unique_v2"))
        except Exception:
            pass
        
        # Add FK
        try:
            await conn.execute(text("""
                ALTER TABLE xray_ip_destination_stats 
                ADD CONSTRAINT fk_ip_dest_stats_source_ip 
                FOREIGN KEY (source_ip_id) REFERENCES xray_source_ips(id) ON DELETE CASCADE
            """))
        except Exception as e:
            if "already exists" not in str(e).lower():
                logger.debug(f"Adding FK to ip_dest_stats: {e}")
        
        # Drop old source_ip column
        try:
            await conn.execute(text("ALTER TABLE xray_ip_destination_stats DROP COLUMN IF EXISTS source_ip"))
            logger.info("Dropped source_ip column from xray_ip_destination_stats")
        except Exception as e:
            logger.warning(f"Dropping source_ip from ip_dest_stats: {e}")
    
    # Drop first_seen from xray_ip_destination_stats (not used in queries)
    if "first_seen" in ip_dest_cols or "first_seen" in (ip_dest_cols - {"source_ip"}):
        result_check = await conn.execute(text("""
            SELECT column_name FROM information_schema.columns 
            WHERE table_name = 'xray_ip_destination_stats' AND column_name = 'first_seen'
        """))
        if result_check.fetchone():
            try:
                await conn.execute(text("ALTER TABLE xray_ip_destination_stats DROP COLUMN IF EXISTS first_seen"))
                logger.info("Dropped first_seen from xray_ip_destination_stats")
            except Exception as e:
                logger.warning(f"Dropping first_seen: {e}")
    
    # Create index on (email, source_ip_id)
    try:
        await conn.execute(text('CREATE INDEX IF NOT EXISTS "idx_ip_dest_email_ip" ON xray_ip_destination_stats ("email", "source_ip_id")'))
    except Exception:
        pass
    
    logger.info("Source IP normalization completed")


async def _migrate_remove_surrogate_ids(conn):
    """Remove surrogate id columns from stats tables and convert to composite PKs.
    
    Saves ~4 bytes per row + eliminates one index per table.
    Safe because no other table references these ids via FK.
    """
    
    # === xray_visit_stats: id -> PK(server_id, destination_id, email) ===
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_visit_stats'
    """))
    vs_columns = {row[0] for row in result.fetchall()}
    
    if vs_columns and "id" in vs_columns and "destination_id" in vs_columns:
        logger.info("Removing surrogate id from xray_visit_stats...")
        try:
            await conn.execute(text("ALTER TABLE xray_visit_stats DROP CONSTRAINT IF EXISTS xray_visit_stats_pkey"))
            await conn.execute(text("ALTER TABLE xray_visit_stats DROP CONSTRAINT IF EXISTS uq_xray_stats_unique_v2"))
            await conn.execute(text("ALTER TABLE xray_visit_stats DROP COLUMN id"))
            await conn.execute(text("ALTER TABLE xray_visit_stats ADD PRIMARY KEY (server_id, destination_id, email)"))
            logger.info("xray_visit_stats: converted to composite PK")
        except Exception as e:
            if "does not exist" in str(e).lower() or "already" in str(e).lower():
                pass
            else:
                logger.warning(f"Removing id from xray_visit_stats: {e}")
    
    # === xray_hourly_stats: id -> PK(server_id, hour) ===
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_hourly_stats'
    """))
    hs_columns = {row[0] for row in result.fetchall()}
    
    if hs_columns and "id" in hs_columns:
        logger.info("Removing surrogate id from xray_hourly_stats...")
        try:
            await conn.execute(text("ALTER TABLE xray_hourly_stats DROP CONSTRAINT IF EXISTS xray_hourly_stats_pkey"))
            await conn.execute(text("ALTER TABLE xray_hourly_stats DROP CONSTRAINT IF EXISTS uq_xray_hourly_unique"))
            await conn.execute(text("DROP INDEX IF EXISTS idx_xray_hourly_server_hour"))
            await conn.execute(text("ALTER TABLE xray_hourly_stats DROP COLUMN id"))
            await conn.execute(text("ALTER TABLE xray_hourly_stats ADD PRIMARY KEY (server_id, hour)"))
            logger.info("xray_hourly_stats: converted to composite PK")
        except Exception as e:
            if "does not exist" in str(e).lower() or "already" in str(e).lower():
                pass
            else:
                logger.warning(f"Removing id from xray_hourly_stats: {e}")
    
    # === xray_user_ip_stats: id -> PK(server_id, email, source_ip_id) ===
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_user_ip_stats'
    """))
    uis_columns = {row[0] for row in result.fetchall()}
    
    if uis_columns and "id" in uis_columns and "source_ip_id" in uis_columns:
        logger.info("Removing surrogate id from xray_user_ip_stats...")
        try:
            await conn.execute(text("ALTER TABLE xray_user_ip_stats DROP CONSTRAINT IF EXISTS xray_user_ip_stats_pkey"))
            await conn.execute(text("ALTER TABLE xray_user_ip_stats DROP COLUMN id"))
            await conn.execute(text("ALTER TABLE xray_user_ip_stats ADD PRIMARY KEY (server_id, email, source_ip_id)"))
            logger.info("xray_user_ip_stats: converted to composite PK")
        except Exception as e:
            if "does not exist" in str(e).lower() or "already" in str(e).lower():
                pass
            else:
                logger.warning(f"Removing id from xray_user_ip_stats: {e}")
    
    # === xray_ip_destination_stats: id -> PK(server_id, email, source_ip_id, destination_id) ===
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns 
        WHERE table_name = 'xray_ip_destination_stats'
    """))
    ids_columns = {row[0] for row in result.fetchall()}
    
    if ids_columns and "id" in ids_columns and "source_ip_id" in ids_columns:
        logger.info("Removing surrogate id from xray_ip_destination_stats...")
        try:
            await conn.execute(text("ALTER TABLE xray_ip_destination_stats DROP CONSTRAINT IF EXISTS xray_ip_destination_stats_pkey"))
            await conn.execute(text("ALTER TABLE xray_ip_destination_stats DROP COLUMN id"))
            await conn.execute(text("ALTER TABLE xray_ip_destination_stats ADD PRIMARY KEY (server_id, email, source_ip_id, destination_id)"))
            logger.info("xray_ip_destination_stats: converted to composite PK")
        except Exception as e:
            if "does not exist" in str(e).lower() or "already" in str(e).lower():
                pass
            else:
                logger.warning(f"Removing id from xray_ip_destination_stats: {e}")


async def _warmup_pool():
    """Pre-create database connections to avoid cold-start delays on first requests."""
    try:
        warmup_count = min(pool_size, 5)
        connections = []
        for _ in range(warmup_count):
            conn = await engine.connect()
            connections.append(conn)
        for conn in connections:
            await conn.close()
        logger.info(f"Database pool warmed up with {warmup_count} connections")
    except Exception as e:
        logger.warning(f"Pool warmup failed (non-critical): {e}")


async def _migrate_to_single_stats_table(conn):
    """Migrate from multi-table schema to single xray_stats table.
    
    Old tables: xray_visit_stats, xray_user_ip_stats, xray_ip_destination_stats,
                xray_destinations, xray_source_ips
    New table: xray_stats (email, source_ip, host) -> count, first_seen, last_seen
    
    Idempotent: skips if xray_stats already exists AND old tables are gone.
    """
    # Check if new table already exists
    new_exists = await conn.execute(text("""
        SELECT 1 FROM information_schema.tables WHERE table_name = 'xray_stats'
    """))
    has_new = new_exists.fetchone() is not None
    
    # Check if old tables exist
    old_tables = ['xray_visit_stats', 'xray_user_ip_stats', 'xray_ip_destination_stats',
                  'xray_destinations', 'xray_source_ips']
    existing_old = set()
    for table in old_tables:
        result = await conn.execute(text(f"""
            SELECT 1 FROM information_schema.tables WHERE table_name = '{table}'
        """))
        if result.fetchone():
            existing_old.add(table)
    
    if has_new and not existing_old:
        logger.info("xray_stats migration already completed (new table exists, old tables gone)")
        return
    
    if not has_new:
        logger.info("Creating xray_stats table...")
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS xray_stats (
                email INTEGER NOT NULL,
                source_ip VARCHAR(45) NOT NULL,
                host VARCHAR(500) NOT NULL,
                count BIGINT DEFAULT 0,
                first_seen TIMESTAMP DEFAULT NOW(),
                last_seen TIMESTAMP DEFAULT NOW(),
                PRIMARY KEY (email, source_ip, host)
            )
        """))
        await conn.execute(text('CREATE INDEX IF NOT EXISTS idx_xray_stats_host ON xray_stats (host)'))
        await conn.execute(text('CREATE INDEX IF NOT EXISTS idx_xray_stats_last_seen ON xray_stats (last_seen)'))
        await conn.execute(text('CREATE INDEX IF NOT EXISTS idx_xray_stats_email ON xray_stats (email)'))
        logger.info("xray_stats table created")
    
    # Migrate data from old tables (best effort)
    if 'xray_ip_destination_stats' in existing_old:
        # Check which schema: new (host column) or old (destination_id column)
        cols_result = await conn.execute(text("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'xray_ip_destination_stats'
        """))
        ip_dest_cols = {row[0] for row in cols_result.fetchall()}
        
        try:
            if 'host' in ip_dest_cols and 'source_ip_id' in ip_dest_cols and 'xray_source_ips' in existing_old:
                # Previous migration state: host-based but still normalized source_ip
                logger.info("Migrating from ip_destination_stats (host + source_ip_id)...")
                await conn.execute(text("""
                    INSERT INTO xray_stats (email, source_ip, host, count, first_seen, last_seen)
                    SELECT ids.email, sip.ip, ids.host,
                           SUM(ids.connection_count), NOW(), MAX(ids.last_seen)
                    FROM xray_ip_destination_stats ids
                    JOIN xray_source_ips sip ON ids.source_ip_id = sip.id
                    GROUP BY ids.email, sip.ip, ids.host
                    ON CONFLICT (email, source_ip, host) DO UPDATE SET
                        count = xray_stats.count + EXCLUDED.count,
                        last_seen = GREATEST(xray_stats.last_seen, EXCLUDED.last_seen)
                """))
                logger.info("Data migrated from ip_destination_stats")
            elif 'destination_id' in ip_dest_cols and 'source_ip_id' in ip_dest_cols:
                # Original old schema: destination_id + source_ip_id + server_id
                if 'xray_destinations' in existing_old and 'xray_source_ips' in existing_old:
                    logger.info("Migrating from ip_destination_stats (old 4D schema)...")
                    await conn.execute(text("""
                        INSERT INTO xray_stats (email, source_ip, host, count, first_seen, last_seen)
                        SELECT ids.email, sip.ip,
                               COALESCE(d.host, regexp_replace(d.destination, ':\\d+$', '')),
                               SUM(ids.connection_count), NOW(), MAX(ids.last_seen)
                        FROM xray_ip_destination_stats ids
                        JOIN xray_source_ips sip ON ids.source_ip_id = sip.id
                        JOIN xray_destinations d ON ids.destination_id = d.id
                        GROUP BY ids.email, sip.ip, COALESCE(d.host, regexp_replace(d.destination, ':\\d+$', ''))
                        ON CONFLICT (email, source_ip, host) DO UPDATE SET
                            count = xray_stats.count + EXCLUDED.count,
                            last_seen = GREATEST(xray_stats.last_seen, EXCLUDED.last_seen)
                    """))
                    logger.info("Data migrated from ip_destination_stats (old schema)")
        except Exception as e:
            logger.warning(f"Could not migrate ip_destination_stats data: {e}")
    
    # If ip_dest was empty/missing, try visit_stats as fallback
    stats_count = await conn.execute(text("SELECT COUNT(*) FROM xray_stats"))
    if (stats_count.scalar() or 0) == 0 and 'xray_visit_stats' in existing_old:
        try:
            if 'xray_destinations' in existing_old:
                logger.info("Migrating from xray_visit_stats as fallback...")
                await conn.execute(text("""
                    INSERT INTO xray_stats (email, source_ip, host, count, first_seen, last_seen)
                    SELECT vs.email, '0.0.0.0',
                           COALESCE(d.host, regexp_replace(d.destination, ':\\d+$', '')),
                           SUM(vs.visit_count), MIN(vs.first_seen), MAX(vs.last_seen)
                    FROM xray_visit_stats vs
                    JOIN xray_destinations d ON vs.destination_id = d.id
                    GROUP BY vs.email, COALESCE(d.host, regexp_replace(d.destination, ':\\d+$', ''))
                    ON CONFLICT (email, source_ip, host) DO UPDATE SET
                        count = xray_stats.count + EXCLUDED.count,
                        last_seen = GREATEST(xray_stats.last_seen, EXCLUDED.last_seen)
                """))
                logger.info("Data migrated from xray_visit_stats")
        except Exception as e:
            logger.warning(f"Could not migrate visit_stats data: {e}")
    
    # Drop old tables
    for table in old_tables:
        if table in existing_old:
            try:
                await conn.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE"))
                logger.info(f"Dropped old table: {table}")
            except Exception as e:
                logger.warning(f"Could not drop {table}: {e}")
    
    logger.info("Migration to single xray_stats table completed")


async def _migrate_server_cache_split(conn):
    """Migrate last_haproxy_data and last_traffic_data from servers to server_cache table."""
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'servers'
    """))
    server_cols = {row[0] for row in result.fetchall()}
    
    has_haproxy = "last_haproxy_data" in server_cols
    has_traffic = "last_traffic_data" in server_cols
    
    if not has_haproxy and not has_traffic:
        return
    
    result = await conn.execute(text("""
        SELECT 1 FROM information_schema.tables WHERE table_name = 'server_cache'
    """))
    if not result.fetchone():
        return
    
    logger.info("Migrating server cache data to server_cache table...")
    
    # Переносится только haproxy-кэш: last_traffic_data перестала кем-либо
    # читаться после переезда истории трафика в PostgreSQL, и её содержимое
    # такое же мёртвое в приёмнике, как и в источнике.
    if has_haproxy:
        try:
            await conn.execute(text("""
                INSERT INTO server_cache (server_id, last_haproxy_data)
                SELECT id, last_haproxy_data FROM servers
                WHERE last_haproxy_data IS NOT NULL
                ON CONFLICT (server_id) DO NOTHING
            """))
        except Exception as e:
            logger.warning(f"Could not migrate server cache: {e}")
    
    if has_haproxy:
        try:
            await conn.execute(text("ALTER TABLE servers DROP COLUMN IF EXISTS last_haproxy_data"))
            logger.info("Dropped servers.last_haproxy_data")
        except Exception:
            pass
    
    if has_traffic:
        try:
            await conn.execute(text("ALTER TABLE servers DROP COLUMN IF EXISTS last_traffic_data"))
            logger.info("Dropped servers.last_traffic_data")
        except Exception:
            pass
    
    logger.info("Server cache migration completed")


async def _migrate_folder_columns(conn):
    for table in ("billing_servers", "servers"):
        result = await conn.execute(text(f"""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = '{table}'
        """))
        columns = {row[0] for row in result.fetchall()}
        if columns and "folder" not in columns:
            try:
                await conn.execute(text(f'ALTER TABLE {table} ADD COLUMN "folder" VARCHAR(200)'))
                logger.info(f"Added column: {table}.folder")
            except Exception as e:
                if "already exists" not in str(e).lower():
                    logger.warning(f"Could not add {table}.folder: {e}")


async def _migrate_simplify_remnawave(conn):
    """Remove destinations/analyzer/export and simplify xray_stats to (email, source_ip) -> count.
    
    Idempotent: checks state before each step.
    """
    # --- Step 1: DROP tables that are no longer used ---
    tables_to_drop = [
        'xray_hourly_stats', 'xray_global_summary', 'xray_destination_summary',
        'xray_user_summary', 'remnawave_infrastructure_addresses',
        'remnawave_excluded_destinations', 'remnawave_exports',
        'traffic_analyzer_settings', 'traffic_anomaly_logs',
        'user_traffic_snapshots',
    ]
    for table in tables_to_drop:
        try:
            await conn.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE"))
        except Exception:
            pass

    # --- Step 2: Migrate xray_stats — remove host column, aggregate ---
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'xray_stats'
    """))
    xray_cols = {row[0] for row in result.fetchall()}

    if xray_cols and 'host' in xray_cols:
        logger.info("Simplifying xray_stats: removing host column, aggregating data...")
        try:
            await conn.execute(text("""
                CREATE TABLE xray_stats_new (
                    email INTEGER NOT NULL,
                    source_ip VARCHAR(45) NOT NULL,
                    count BIGINT DEFAULT 0,
                    first_seen TIMESTAMP DEFAULT NOW(),
                    last_seen TIMESTAMP DEFAULT NOW(),
                    PRIMARY KEY (email, source_ip)
                )
            """))
            await conn.execute(text("""
                INSERT INTO xray_stats_new (email, source_ip, count, first_seen, last_seen)
                SELECT email, source_ip, SUM(count), MIN(first_seen), MAX(last_seen)
                FROM xray_stats
                GROUP BY email, source_ip
            """))
            await conn.execute(text("DROP TABLE xray_stats CASCADE"))
            await conn.execute(text("ALTER TABLE xray_stats_new RENAME TO xray_stats"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_xray_stats_last_seen ON xray_stats (last_seen)"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_xray_stats_email_last_seen ON xray_stats (email, last_seen)"))
            logger.info("xray_stats simplified: host column removed, data aggregated")
        except Exception as e:
            logger.error(f"Failed to simplify xray_stats: {e}")
            try:
                await conn.execute(text("DROP TABLE IF EXISTS xray_stats_new"))
            except Exception:
                pass

    # --- Step 3: удалить пер-раздельные retention-колонки remnawave_settings ---
    # Сводной колонки retention_days здесь больше не появляется: следом идущая
    # _migrate_remnawave_ephemeral_ips её удаляет, и пара «добавить → удалить»
    # выполнялась двумя лишними ALTER TABLE при каждом старте панели.
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'remnawave_settings'
    """))
    settings_cols = {row[0] for row in result.fetchall()}

    for col in ('visit_stats_retention_days', 'ip_stats_retention_days',
                'ip_destination_retention_days', 'hourly_stats_retention_days'):
        if col in settings_cols:
            try:
                await conn.execute(text(f'ALTER TABLE remnawave_settings DROP COLUMN IF EXISTS "{col}"'))
            except Exception:
                pass

    # Drop leftover indexes from old schema
    old_indexes = [
        'idx_xray_stats_host', 'idx_xray_stats_lastseen_host',
        'idx_xray_stats_lastseen_email', 'idx_xray_stats_email_sourceip',
    ]
    for idx in old_indexes:
        try:
            await conn.execute(text(f'DROP INDEX IF EXISTS "{idx}"'))
        except Exception:
            pass


async def _migrate_remnawave_api_collection(conn):
    """Drop remnawave_nodes table, remove count column from xray_stats."""
    try:
        await conn.execute(text("DROP TABLE IF EXISTS remnawave_nodes CASCADE"))
    except Exception:
        pass

    try:
        result = await conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'xray_stats' AND column_name = 'count'"
        ))
        if result.fetchone():
            await conn.execute(text('ALTER TABLE xray_stats DROP COLUMN "count"'))
            logger.info("Dropped column xray_stats.count")
    except Exception as e:
        logger.debug(f"xray_stats.count drop skipped: {e}")


async def _migrate_remnawave_anomaly_settings(conn):
    """Add anomaly detection columns to remnawave_settings."""
    try:
        result = await conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'remnawave_settings'"
        ))
        existing = {row[0] for row in result.fetchall()}
    except Exception:
        return

    new_cols = {
        "anomaly_enabled": "BOOLEAN DEFAULT FALSE",
        "anomaly_tg_bot_token": "TEXT",
        "anomaly_tg_chat_id": "VARCHAR(100)",
        "anomaly_ignore_ip": "TEXT",
        "anomaly_ignore_hwid": "TEXT",
        "anomaly_cooldown": "INTEGER DEFAULT 300",
        "traffic_anomaly_enabled": "BOOLEAN DEFAULT FALSE",
        "traffic_threshold_gb": "FLOAT DEFAULT 30.0",
        "traffic_confirm_count": "INTEGER DEFAULT 2",
        "anomaly_ip_enabled": "BOOLEAN DEFAULT TRUE",
        "anomaly_hwid_enabled": "BOOLEAN DEFAULT TRUE",
        "anomaly_ua_enabled": "BOOLEAN DEFAULT TRUE",
        "anomaly_devdata_enabled": "BOOLEAN DEFAULT TRUE",
        "anomaly_ip_margin": "INTEGER DEFAULT 2",
        "anomaly_ip_confirm_count": "INTEGER DEFAULT 5",
        "anomaly_asn_margin": "INTEGER DEFAULT 0",
        "anomaly_ip_smart_enabled": "BOOLEAN DEFAULT TRUE",
        "anomaly_ip_smart_traffic_gb": "FLOAT DEFAULT 20.0",
        "anomaly_devdata_smart_enabled": "BOOLEAN DEFAULT TRUE",
        "anomaly_devdata_smart_traffic_gb": "FLOAT DEFAULT 20.0",
        "anomaly_ua_patterns": "TEXT",
    }
    for col_name, col_type in new_cols.items():
        if col_name not in existing:
            try:
                await conn.execute(text(f'ALTER TABLE remnawave_settings ADD COLUMN "{col_name}" {col_type}'))
                logger.info(f"Added column: remnawave_settings.{col_name}")
            except Exception as e:
                logger.debug(f"Column add skipped {col_name}: {e}")

    # Реестр UA переведён с regex-фрагментов на простые маски (*/?) — сохранённый
    # текст старого regex-формата вернул бы ложные тревоги, сбрасываем на встроенный
    try:
        await conn.execute(text(
            "UPDATE remnawave_settings SET anomaly_ua_patterns = NULL "
            "WHERE anomaly_ua_patterns LIKE '%(ios|android|windows)%'"
        ))
    except Exception as e:
        logger.debug(f"anomaly_ua_patterns reset skipped: {e}")

    # anomaly_whitelist существовал только в одной dev-сборке — вычищаем
    if "anomaly_whitelist" in existing:
        try:
            await conn.execute(text('ALTER TABLE remnawave_settings DROP COLUMN "anomaly_whitelist"'))
            logger.info("Dropped column remnawave_settings.anomaly_whitelist")
        except Exception as e:
            logger.debug(f"anomaly_whitelist drop skipped: {e}")


async def _migrate_remnawave_ephemeral_ips(conn):
    """Drop first_seen from xray_stats (IPs are now ephemeral).
    Drop retention_days from remnawave_settings.
    Add anomaly_use_custom_bot to remnawave_settings.
    """
    # Drop first_seen from xray_stats
    try:
        result = await conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'xray_stats' AND column_name = 'first_seen'"
        ))
        if result.fetchone():
            await conn.execute(text('ALTER TABLE xray_stats DROP COLUMN "first_seen"'))
            logger.info("Dropped column xray_stats.first_seen")
    except Exception as e:
        logger.debug(f"xray_stats.first_seen drop skipped: {e}")

    # Drop old indexes, recreate simplified
    for idx in ('idx_xray_stats_last_seen', 'idx_xray_stats_email_last_seen'):
        try:
            await conn.execute(text(f'DROP INDEX IF EXISTS "{idx}"'))
        except Exception:
            pass

    try:
        await conn.execute(text(
            'CREATE INDEX IF NOT EXISTS "idx_xray_stats_email" ON xray_stats (email)'
        ))
    except Exception:
        pass

    # Drop retention_days from remnawave_settings
    try:
        result = await conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'remnawave_settings' AND column_name = 'retention_days'"
        ))
        if result.fetchone():
            await conn.execute(text('ALTER TABLE remnawave_settings DROP COLUMN "retention_days"'))
            logger.info("Dropped column remnawave_settings.retention_days")
    except Exception as e:
        logger.debug(f"retention_days drop skipped: {e}")

    # Add anomaly_use_custom_bot
    try:
        result = await conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'remnawave_settings' AND column_name = 'anomaly_use_custom_bot'"
        ))
        if not result.fetchone():
            await conn.execute(text(
                'ALTER TABLE remnawave_settings ADD COLUMN "anomaly_use_custom_bot" BOOLEAN DEFAULT FALSE'
            ))
            logger.info("Added column: remnawave_settings.anomaly_use_custom_bot")
    except Exception as e:
        logger.debug(f"anomaly_use_custom_bot add skipped: {e}")


async def _migrate_hwid_user_id(conn):
    """remnawave_hwid_devices: владелец устройства — числовой id вместо uuid.

    В Remnawave 3.x uuid пользователя удалён из API целиком, поэтому связь с кэшем
    пользователей строится по числовому id. Уже накопленные устройства переносим
    через кэш; те, чей владелец в кэше не нашёлся, теряются — таблица наполняется
    заново при ближайшей синхронизации (раз в 30 минут).
    """
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'remnawave_hwid_devices'
    """))
    columns = {row[0] for row in result.fetchall()}
    if not columns or "user_id" in columns:
        return

    try:
        await conn.execute(text('ALTER TABLE remnawave_hwid_devices ADD COLUMN "user_id" INTEGER'))
        await conn.execute(text("""
            UPDATE remnawave_hwid_devices d SET user_id = c.email
            FROM remnawave_user_cache c WHERE c.uuid = d.user_uuid
        """))
        await conn.execute(text("DELETE FROM remnawave_hwid_devices WHERE user_id IS NULL"))
        await conn.execute(text('ALTER TABLE remnawave_hwid_devices ALTER COLUMN "user_id" SET NOT NULL'))
        await conn.execute(text(
            'CREATE INDEX IF NOT EXISTS "ix_remnawave_hwid_devices_user_id" '
            'ON remnawave_hwid_devices (user_id)'
        ))
        await conn.execute(text('ALTER TABLE remnawave_hwid_devices DROP COLUMN "user_uuid"'))
        logger.info("Migrated remnawave_hwid_devices.user_uuid -> user_id")
    except Exception as e:
        logger.error(f"Could not migrate remnawave_hwid_devices to user_id: {e}")
        raise


async def _migrate_cloud_billing(conn):
    """Колонки облачного биллинга: yc_* → cloud_*, тип 'yandex_cloud' → 'cloud'."""
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'billing_servers'
    """))
    columns = {row[0] for row in result.fetchall()}
    if not columns:
        return

    # Учётка провайдера пережила два переименования (yc_service_key → yc_iam_token →
    # yc_oauth_token); в cloud_credential переезжает первая найденная, остальные лишние.
    legacy_credentials = [
        c for c in ("yc_oauth_token", "yc_iam_token", "yc_service_key") if c in columns
    ]
    if legacy_credentials and "cloud_credential" not in columns:
        source = legacy_credentials.pop(0)
        try:
            await conn.execute(text(
                f'ALTER TABLE billing_servers RENAME COLUMN "{source}" TO "cloud_credential"'
            ))
            columns.discard(source)
            columns.add("cloud_credential")
            logger.info(f"Renamed billing_servers.{source} → cloud_credential")
        except Exception as e:
            logger.warning(f"Rename {source} → cloud_credential failed: {e}")
    for obsolete in legacy_credentials:
        try:
            await conn.execute(text(f'ALTER TABLE billing_servers DROP COLUMN "{obsolete}"'))
            columns.discard(obsolete)
            logger.info(f"Dropped obsolete column: billing_servers.{obsolete}")
        except Exception:
            pass

    renames = [
        ("yc_billing_account_id", "cloud_account_id"),
        ("yc_balance_threshold", "cloud_balance_threshold"),
        ("yc_daily_cost", "cloud_daily_cost"),
        ("yc_last_sync_at", "cloud_last_sync_at"),
        ("yc_last_error", "cloud_last_error"),
    ]
    for old_col, new_col in renames:
        if old_col in columns and new_col not in columns:
            try:
                await conn.execute(text(
                    f'ALTER TABLE billing_servers RENAME COLUMN "{old_col}" TO "{new_col}"'
                ))
                columns.discard(old_col)
                columns.add(new_col)
                logger.info(f"Renamed billing_servers.{old_col} → {new_col}")
            except Exception as e:
                logger.warning(f"Rename {old_col} → {new_col} failed: {e}")
        elif old_col in columns:
            try:
                await conn.execute(text(f'ALTER TABLE billing_servers DROP COLUMN "{old_col}"'))
                columns.discard(old_col)
            except Exception:
                pass

    cloud_columns = [
        ("cloud_provider", "VARCHAR(30)"),
        ("cloud_credential", "TEXT"),
        ("cloud_account_id", "VARCHAR(100)"),
        ("cloud_login", "VARCHAR(255)"),
        ("cloud_proxy", "TEXT"),
        ("cloud_balance_threshold", "DOUBLE PRECISION DEFAULT 0"),
        ("cloud_daily_cost", "DOUBLE PRECISION"),
        ("cloud_last_sync_at", "TIMESTAMP WITH TIME ZONE"),
        ("cloud_last_error", "VARCHAR(500)"),
        ("cloud_balance_history", "TEXT"),
    ]
    for col_name, col_type in cloud_columns:
        if col_name not in columns:
            try:
                await conn.execute(text(
                    f'ALTER TABLE billing_servers ADD COLUMN "{col_name}" {col_type}'
                ))
                logger.info(f"Added column: billing_servers.{col_name}")
            except Exception as e:
                if "already exists" not in str(e).lower():
                    logger.warning(f"Could not add billing_servers.{col_name}: {e}")

    # Шифротекст длиннее исходного токена — VARCHAR(200) из старой схемы его обрежет.
    try:
        await conn.execute(text(
            'ALTER TABLE billing_servers ALTER COLUMN "cloud_credential" TYPE TEXT'
        ))
    except Exception as e:
        logger.warning(f"Could not widen billing_servers.cloud_credential: {e}")

    try:
        await conn.execute(text("""
            UPDATE billing_servers
            SET billing_type = 'cloud', cloud_provider = 'yandex_cloud'
            WHERE billing_type = 'yandex_cloud'
        """))
    except Exception as e:
        logger.warning(f"Could not convert yandex_cloud billing rows: {e}")


# Остаток VK Cloud раньше включал бонусы: старые снимки истории выше новых на сумму
# бонусов, и этот скачок посчитался бы расходом. Метка — чтобы сбросить один раз.
VK_PERSONAL_BALANCE_MARKER = "migration_vk_cloud_personal_balance"


async def _migrate_vk_cloud_personal_balance(conn):
    try:
        done = await conn.execute(
            text("SELECT 1 FROM panel_settings WHERE key = :key"),
            {"key": VK_PERSONAL_BALANCE_MARKER},
        )
        if done.first():
            return
        await conn.execute(text("""
            UPDATE billing_servers
            SET cloud_balance_history = NULL, cloud_daily_cost = NULL
            WHERE cloud_provider = 'vk_cloud'
        """))
        await conn.execute(
            text("INSERT INTO panel_settings (key, value) VALUES (:key, '1')"),
            {"key": VK_PERSONAL_BALANCE_MARKER},
        )
        logger.info("Reset VK Cloud balance history: balance no longer includes bonuses")
    except Exception as e:
        logger.warning(f"Could not reset VK Cloud balance history: {e}")


# Сертификат раскатывается только на закреплённые за ним серверы. Без привязок
# уже выпущенный сертификат после обновления не доехал бы ни до одной ноды —
# закрепляем существующие сертификаты за всеми серверами один раз.
WILDCARD_CERT_LINKS_MARKER = "migration_wildcard_cert_links"


async def _migrate_wildcard_cert_links(conn):
    try:
        done = await conn.execute(
            text("SELECT 1 FROM panel_settings WHERE key = :key"),
            {"key": WILDCARD_CERT_LINKS_MARKER},
        )
        if done.first():
            return
        await conn.execute(text("""
            INSERT INTO server_wildcard_certificates (server_id, certificate_id)
            SELECT s.id, c.id FROM servers s CROSS JOIN wildcard_certificates c
            ON CONFLICT DO NOTHING
        """))
        await conn.execute(
            text("INSERT INTO panel_settings (key, value) VALUES (:key, '1')"),
            {"key": WILDCARD_CERT_LINKS_MARKER},
        )
        logger.info("Linked existing wildcard certificates to all servers")
    except Exception as e:
        logger.warning(f"Could not link wildcard certificates to servers: {e}")


WILDCARD_PER_CERTIFICATE_MARKER = "migration_wildcard_per_certificate"

# Поле server_wildcard_certificates → общая для всех сертификатов колонка servers прежней схемы
_WILDCARD_SERVER_COLUMNS = {
    "enabled": "wildcard_ssl_enabled",
    "deploy_path": "wildcard_ssl_deploy_path",
    "reload_cmd": "wildcard_ssl_reload_cmd",
    "fullchain_name": "wildcard_ssl_fullchain_name",
    "privkey_name": "wildcard_ssl_privkey_name",
    "custom_path_enabled": "wildcard_ssl_custom_path_enabled",
    "custom_fullchain_path": "wildcard_ssl_custom_fullchain_path",
    "custom_privkey_path": "wildcard_ssl_custom_privkey_path",
    "deployed_fingerprint": "wildcard_ssl_deployed_fingerprint",
}


async def _migrate_wildcard_per_certificate(conn):
    """Токен Cloudflare, автопродление и настройки раскатки — у каждого сертификата свои.

    Общие настройки раздаются уже выпущенным сертификатам один раз. Прежние колонки servers
    и строки panel_settings остаются на месте: с ними работает откат на старую версию панели.
    """
    try:
        for statement in (
            "ALTER TABLE wildcard_certificates"
            " ADD COLUMN IF NOT EXISTS cloudflare_api_token TEXT,"
            " ADD COLUMN IF NOT EXISTS email VARCHAR(255),"
            " ADD COLUMN IF NOT EXISTS renew_days_before INTEGER NOT NULL DEFAULT 30",
            "ALTER TABLE server_wildcard_certificates"
            " ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT FALSE,"
            " ADD COLUMN IF NOT EXISTS deploy_path VARCHAR(500),"
            " ADD COLUMN IF NOT EXISTS reload_cmd VARCHAR(512),"
            " ADD COLUMN IF NOT EXISTS fullchain_name VARCHAR(255),"
            " ADD COLUMN IF NOT EXISTS privkey_name VARCHAR(255),"
            " ADD COLUMN IF NOT EXISTS custom_path_enabled BOOLEAN NOT NULL DEFAULT FALSE,"
            " ADD COLUMN IF NOT EXISTS custom_fullchain_path VARCHAR(500),"
            " ADD COLUMN IF NOT EXISTS custom_privkey_path VARCHAR(500),"
            " ADD COLUMN IF NOT EXISTS deployed_fingerprint VARCHAR(64)",
        ):
            await conn.execute(text(statement))
        # Одной транзакцией: оборвавшийся на середине перенос повторится с начала
        async with engine.begin() as tx:
            await _split_wildcard_settings(tx)
    except Exception as e:
        logger.error(f"Could not move wildcard settings to certificates: {e}")


async def _split_wildcard_settings(conn) -> None:
    done = await conn.execute(
        text("SELECT 1 FROM panel_settings WHERE key = :key"), {"key": WILDCARD_PER_CERTIFICATE_MARKER},
    )
    if done.first():
        return

    existing = {row[0] for row in (await conn.execute(text(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'servers'"
    ))).fetchall()}
    # У новой установки этих колонок в servers нет — переносить нечего
    moved = {
        field: f"COALESCE(s.{column}, FALSE)" if field.endswith("enabled") else f"s.{column}"
        for field, column in _WILDCARD_SERVER_COLUMNS.items() if column in existing
    }
    if moved:
        assignments = ", ".join(f"{field} = {source}" for field, source in moved.items())
        await conn.execute(text(
            f"UPDATE server_wildcard_certificates l SET {assignments} FROM servers s WHERE s.id = l.server_id"
        ))
        # Сервер без сертификатов: раскатки не было и не будет, но введённые для него
        # пути и reload-команда не должны пропасть
        kept = {f: s for f, s in moved.items() if f not in ("enabled", "deployed_fingerprint")}
        await conn.execute(text(
            f"INSERT INTO server_wildcard_certificates (server_id, certificate_id, {', '.join(kept)}) "
            f"SELECT s.id, c.id, {', '.join(kept.values())} FROM servers s "
            "JOIN wildcard_certificates c ON c.id = (SELECT MIN(id) FROM wildcard_certificates) "
            "WHERE NOT EXISTS (SELECT 1 FROM server_wildcard_certificates l WHERE l.server_id = s.id)"
        ))
        # Несколько сертификатов на одни свои пути прежняя панель не раскатывала вовсе.
        # Теперь они затирали бы друг друга — выключаем, пути остаются первому
        await conn.execute(text("""
            UPDATE server_wildcard_certificates l
            SET enabled = FALSE, custom_path_enabled = (l.certificate_id = m.first_id)
            FROM (
                SELECT server_id, MIN(certificate_id) AS first_id
                FROM server_wildcard_certificates GROUP BY server_id HAVING COUNT(*) > 1
            ) m
            WHERE m.server_id = l.server_id AND l.custom_path_enabled
              AND l.custom_fullchain_path <> '' AND l.custom_privkey_path <> ''
        """))

    settings = dict((await conn.execute(text(
        "SELECT key, value FROM panel_settings WHERE key LIKE 'wildcard%'"
    ))).fetchall())
    days = settings.get("wildcard_renew_days_before") or ""
    await conn.execute(
        text("UPDATE wildcard_certificates SET cloudflare_api_token = :token, email = :email, "
             "auto_renew = :auto_renew, renew_days_before = :days"),
        {
            # Как лежит, без расшифровки: формат шифротекста у колонок и настроек общий
            "token": settings.get("wildcard_cloudflare_api_token"),
            "email": settings.get("wildcard_email"),
            "auto_renew": settings.get("wildcard_auto_renew_enabled") == "true",
            "days": int(days) if days.isdigit() else 30,
        },
    )
    await conn.execute(
        text("INSERT INTO panel_settings (key, value) VALUES (:key, '1')"),
        {"key": WILDCARD_PER_CERTIFICATE_MARKER},
    )
    logger.info("Wildcard settings moved to certificates")


async def _migrate_aggregated_metrics_unique(conn):
    """Дедуп aggregated_metrics + UNIQUE(server_id, period_type, timestamp).

    Без уникального констрейнта ON CONFLICT DO NOTHING в часовой/дневной агрегации
    был no-op: каждый рестарт панели в пределах периода плодил дубль-строки, и
    графики за 7/30/365 дней двоились. Идемпотентно — выходим, если констрейнт уже есть.
    """
    try:
        exists = await conn.execute(text(
            "SELECT 1 FROM pg_constraint WHERE conname = 'uq_aggregated_metrics'"
        ))
        if exists.first():
            return

        table_exists = await conn.execute(text(
            "SELECT 1 FROM information_schema.tables WHERE table_name = 'aggregated_metrics'"
        ))
        if not table_exists.first():
            return

        logger.info("Deduplicating aggregated_metrics before adding unique constraint...")
        await conn.execute(text("""
            DELETE FROM aggregated_metrics a
            USING aggregated_metrics b
            WHERE a.id > b.id
              AND a.server_id = b.server_id
              AND a.period_type = b.period_type
              AND a.timestamp = b.timestamp
        """))
        await conn.execute(text("""
            ALTER TABLE aggregated_metrics
            ADD CONSTRAINT uq_aggregated_metrics UNIQUE (server_id, period_type, timestamp)
        """))
        # Старый обычный индекс полностью покрывается уникальным — убираем дубль.
        await conn.execute(text("DROP INDEX IF EXISTS idx_aggregated_server_period"))
        logger.info("aggregated_metrics: duplicates removed, unique constraint added")
    except Exception as e:
        logger.warning(f"aggregated_metrics unique migration: {e}")


async def _migrate_bigint_pk_ids(conn):
    """metrics_snapshots.id: int4 → int8.

    int4-serial при 500 нодах (×10с) переполняется за ~1.5 года и валит сбор метрик
    на всех нодах разом. Выполняется один раз, пока таблицы небольшие (проверка типа).
    """
    for table in ("metrics_snapshots",):
        try:
            res = await conn.execute(text("""
                SELECT data_type FROM information_schema.columns
                WHERE table_name = :t AND column_name = 'id'
            """), {"t": table})
            row = res.first()
            if not row or row[0] == "bigint":
                continue
            logger.info(f"Migrating {table}.id to BIGINT (one-time table rewrite)...")
            await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN id TYPE BIGINT"))
            logger.info(f"{table}.id migrated to BIGINT")
        except Exception as e:
            logger.warning(f"BIGINT migration for {table}: {e}")


async def _migrate_drop_redundant_indexes(conn):
    """Удаляет избыточные индексы: idx_xray_stats_email (покрыт PK email,source_ip)
    и idx_blocklist_direction/idx_blocklist_list_type (кардинальность 2 — бесполезны,
    только удорожают массовые вставки). Идемпотентно (IF EXISTS)."""
    for idx in ("idx_xray_stats_email", "idx_blocklist_direction", "idx_blocklist_list_type"):
        try:
            await conn.execute(text(f"DROP INDEX IF EXISTS {idx}"))
        except Exception as e:
            logger.warning(f"Dropping index {idx}: {e}")


async def _migrate_db_optimizations(conn):
    """Индексы под реальные запросы панели + снятие дубля с горячего пути вставки метрик.

    Каждый DDL идёт отдельным запросом со своей защитой: init_db() вызывается на старте
    без try/except, поэтому выпущенное отсюда исключение вообще не дало бы бэкенду
    подняться, а сбой одного индекса не должен отменять остальные. IF NOT EXISTS /
    IF EXISTS делают повторный запуск no-op.
    """
    statements = [
        # Последний снапшот сервера — max(id) с GROUP BY server_id; idx_metrics_server_time
        # упорядочен по timestamp и для max(id) планировщику бесполезен
        "CREATE INDEX IF NOT EXISTS idx_metrics_server_latest ON metrics_snapshots (server_id, id)",
        # Чистка протухшего кеша ASN выполняется перед каждым разрешением IP
        "CREATE INDEX IF NOT EXISTS idx_asn_cache_cached_at ON asn_cache (cached_at)",
        # Удаление устройств, не попавших в синхронизацию, и сортировка списка в API
        "CREATE INDEX IF NOT EXISTS idx_hwid_devices_synced_at ON remnawave_hwid_devices (synced_at)",
        # Чистка кеша пользователей Remnawave старше недели
        "CREATE INDEX IF NOT EXISTS idx_rw_user_cache_updated_at ON remnawave_user_cache (updated_at)",
        # Пагинация истории алертов: фильтр по серверу или типу + сортировка по дате
        "CREATE INDEX IF NOT EXISTS idx_alert_history_server_created ON alert_history (server_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_alert_history_type_created ON alert_history (alert_type, created_at)",
        # Журналы синка читаются только в разрезе профиля
        "CREATE INDEX IF NOT EXISTS idx_sync_log_profile ON haproxy_sync_log (profile_id)",
        "CREATE INDEX IF NOT EXISTS idx_rw_nginx_sync_log_profile ON remnawave_nginx_sync_log (profile_id)",
        "CREATE INDEX IF NOT EXISTS idx_fw_sync_log_profile ON firewall_sync_log (profile_id)",
        # server_id полностью покрыт составными индексами выше, а его одиночный индекс
        # оплачивался на вставке метрик каждые 10 секунд по всем нодам
        "DROP INDEX IF EXISTS ix_metrics_snapshots_server_id",
        # xray_stats переписывается целиком каждый цикл сбора, то есть за час даёт
        # больше мёртвых кортежей, чем строк в самой таблице. Дефолтный порог
        # autovacuum (20% + 50 строк) на таком профиле просыпается слишком поздно,
        # а брать TRUNCATE вместо DELETE нельзя — эксклюзивный лок вставал бы
        # поперёк читателей страницы Remnawave
        "ALTER TABLE xray_stats SET ("
        " autovacuum_vacuum_scale_factor = 0.02,"
        " autovacuum_vacuum_threshold = 1000,"
        " autovacuum_analyze_scale_factor = 0.05)",
    ]
    for sql in statements:
        try:
            await conn.execute(text(sql))
        except Exception as e:
            logger.warning(f"DB optimization DDL skipped ({sql}): {e}")


async def _migrate_traffic_v2(conn):
    """Учёт трафика на панели: колонки в servers и storage-параметры горячих таблиц.

    Сами таблицы создаёт create_all, здесь только то, что ему недоступно.
    fillfactor: обновляемые rx_bytes/tx_bytes/covered_seconds не входят ни в один
    индекс, поэтому UPDATE идут по HOT-пути — но лишь пока на странице есть место
    под новую версию строки, иначе каждый флаш плодит страницы и раздувает индексы.
    Целиком под try — исключение отсюда не дало бы бэкенду подняться вообще.
    """
    try:
        result = await conn.execute(text("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'servers'
        """))
        columns = {row[0] for row in result.fetchall()}

        traffic_columns = [
            ("node_version", "VARCHAR(20)"),
            ("tracked_ports", "TEXT"),
        ]
        for col_name, col_type in traffic_columns:
            if not columns or col_name in columns:
                continue
            try:
                await conn.execute(text(f'ALTER TABLE servers ADD COLUMN "{col_name}" {col_type}'))
                logger.info(f"Added column: servers.{col_name}")
            except Exception as e:
                if "already exists" not in str(e).lower():
                    logger.warning(f"Could not add servers.{col_name}: {e}")

        storage_params = {
            "server_traffic": (
                "fillfactor=80",
                "autovacuum_vacuum_scale_factor=0.05",
                "autovacuum_vacuum_threshold=5000",
            ),
            "server_traffic_counters": ("fillfactor=70",),
        }
        for table, options in storage_params.items():
            try:
                # ALTER TABLE SET берёт ACCESS EXCLUSIVE, поэтому на каждом старте
                # панели его дёргать не стоит — сверяемся с уже записанными опциями
                res = await conn.execute(text(
                    "SELECT COALESCE(reloptions, '{}') FROM pg_class WHERE oid = to_regclass(:t)"
                ), {"t": table})
                row = res.first()
                if not row or set(options) <= set(row[0]):
                    continue
                await conn.execute(text(f"ALTER TABLE {table} SET ({', '.join(options)})"))
                logger.info(f"{table}: storage parameters applied")
            except Exception as e:
                logger.warning(f"Storage parameters for {table}: {e}")
    except Exception as e:
        logger.warning(f"traffic v2 migration: {e}")


async def _migrate_node_capabilities(conn):
    """Права, которые нода выдала панели.

    Единственная миграция, которой позволено остановить старт: колонку уже
    объявляет модель, значит SQLAlchemy подставит её в каждый SELECT по servers.
    Панель, поднявшаяся без неё, отвечала бы 500 на любой запрос о серверах —
    внятная строка в логе полезнее.
    """
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'servers'
    """))
    columns = {row[0] for row in result.fetchall()}
    if not columns or "node_capabilities" in columns:
        return

    try:
        await conn.execute(text('ALTER TABLE servers ADD COLUMN "node_capabilities" TEXT'))
        logger.info("Added column: servers.node_capabilities")
    except Exception as e:
        if "already exists" in str(e).lower():
            return
        logger.error(
            "Could not add servers.node_capabilities: %s. "
            'Run manually: ALTER TABLE servers ADD COLUMN "node_capabilities" TEXT', e
        )
        raise


# Пики и steal за окно опроса: (таблица, колонки). NULL — значения нет
# (старая нода, строка до миграции)
_WINDOW_COLUMNS = (
    ("metrics_snapshots", ("cpu_usage_max", "net_rx_bytes_per_sec_max", "net_tx_bytes_per_sec_max", "cpu_steal")),
    ("aggregated_metrics", ("max_load", "max_rx_speed", "max_tx_speed", "avg_cpu_steal")),
)


async def _migrate_metrics_window_columns(conn):
    """ADD COLUMN FLOAT без DEFAULT в PG16 правит только каталог — горячая
    таблица снапшотов не переписывается, старт не задерживается."""
    for table, window_columns in _WINDOW_COLUMNS:
        result = await conn.execute(text(f"""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = '{table}'
        """))
        columns = {row[0] for row in result.fetchall()}
        if not columns:
            continue
        for col_name in window_columns:
            if col_name in columns:
                continue
            try:
                await conn.execute(text(f'ALTER TABLE {table} ADD COLUMN "{col_name}" FLOAT'))
                logger.info(f"Added column: {table}.{col_name}")
            except Exception as e:
                if "already exists" not in str(e).lower():
                    logger.warning(f"Could not add {table}.{col_name}: {e}")


async def _migrate_haproxy_profile_options(conn):
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'haproxy_config_profiles'
    """))
    columns = {row[0] for row in result.fetchall()}
    if not columns or "options" in columns:
        return
    try:
        await conn.execute(text('ALTER TABLE haproxy_config_profiles ADD COLUMN "options" TEXT'))
        logger.info("Added column: haproxy_config_profiles.options")
    except Exception as e:
        if "already exists" not in str(e).lower():
            logger.warning(f"Could not add haproxy_config_profiles.options: {e}")


async def _migrate_source_pool_manual(conn):
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'source_pool_nodes'
    """))
    columns = {row[0] for row in result.fetchall()}
    if not columns:
        return
    for col_name, col_type in (("mode", "VARCHAR(10) DEFAULT 'auto'"), ("assignments", "TEXT")):
        if col_name in columns:
            continue
        try:
            await conn.execute(text(f'ALTER TABLE source_pool_nodes ADD COLUMN "{col_name}" {col_type}'))
            logger.info(f"Added column: source_pool_nodes.{col_name}")
        except Exception as e:
            if "already exists" not in str(e).lower():
                logger.warning(f"Could not add source_pool_nodes.{col_name}: {e}")


async def _migrate_torrent_blocker_server_mode(conn):
    """Режимы «кроме выбранных / только выбранные» и порты у серверов и папок блокировщика торрентов.

    Старый список id исключений переносится в записи режима exclude без портов;
    колонка удаляется только после переноса, иначе исключения пропали бы.
    """
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'torrent_blocker_settings'
    """))
    columns = {row[0] for row in result.fetchall()}
    if not columns:
        return
    for col_name, col_type in (
        ("server_mode", "VARCHAR(10) DEFAULT 'exclude'"),
        ("excluded_servers", "TEXT"),
        ("included_servers", "TEXT"),
        ("excluded_folders", "TEXT"),
        ("included_folders", "TEXT"),
    ):
        if col_name in columns:
            continue
        try:
            await conn.execute(text(f'ALTER TABLE torrent_blocker_settings ADD COLUMN "{col_name}" {col_type}'))
            logger.info(f"Added column: torrent_blocker_settings.{col_name}")
        except Exception as e:
            if "already exists" not in str(e).lower():
                logger.warning(f"Could not add torrent_blocker_settings.{col_name}: {e}")
    if "excluded_server_ids" not in columns:
        return
    try:
        rows = (await conn.execute(text(
            "SELECT id, excluded_server_ids FROM torrent_blocker_settings WHERE excluded_servers IS NULL"
        ))).all()
        for row_id, raw in rows:
            try:
                server_ids = [int(server_id) for server_id in json.loads(raw or "[]")]
            except (ValueError, TypeError):
                logger.warning(f"Unreadable torrent_blocker_settings.excluded_server_ids {raw!r}, dropping it")
                server_ids = []
            await conn.execute(
                text("UPDATE torrent_blocker_settings SET excluded_servers = :value WHERE id = :id"),
                {"value": json.dumps([{"id": server_id, "ports": []} for server_id in server_ids]), "id": row_id},
            )
        await conn.execute(text('ALTER TABLE torrent_blocker_settings DROP COLUMN "excluded_server_ids"'))
        logger.info("Moved torrent_blocker_settings.excluded_server_ids to excluded_servers")
    except Exception as e:
        logger.warning(f"Could not migrate torrent_blocker_settings.excluded_server_ids: {e}")


async def _add_torrent_blocker_column(conn, column: str, definition: str) -> None:
    """Колонка настроек блокировщика торрентов; таблицы ещё нет — её целиком создаст create_all."""
    result = await conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'torrent_blocker_settings'
    """))
    columns = {row[0] for row in result.fetchall()}
    if not columns or column in columns:
        return
    try:
        await conn.execute(text(
            f'ALTER TABLE torrent_blocker_settings ADD COLUMN "{column}" {definition}'
        ))
        logger.info(f"Added column: torrent_blocker_settings.{column}")
    except Exception as e:
        if "already exists" not in str(e).lower():
            logger.warning(f"Could not add torrent_blocker_settings.{column}: {e}")


async def _migrate_torrent_blocker_dest_ban(conn):
    """Выключатель запрета назначений блокировщика торрентов (services/torrent_dest_ban)."""
    await _add_torrent_blocker_column(conn, "dest_ban_enabled", "BOOLEAN DEFAULT FALSE")


async def _migrate_torrent_blocker_dest_ban_days(conn):
    """Срок запрета назначений в днях отдельно от срока бана (services/torrent_dest_ban.hold_seconds)."""
    await _add_torrent_blocker_column(conn, "dest_ban_days", "INTEGER DEFAULT 0")


async def _migrate_torrent_blocker_folder_auto_add(conn):
    """Выключатель «новые серверы папки — в список сами» (services/torrent_ban_scope)."""
    await _add_torrent_blocker_column(conn, "folder_auto_add", "BOOLEAN DEFAULT TRUE")


async def _migrate_node_update_step(conn):
    """Этап обновления ноды для статуса на «Обновлениях» — таблица старше колонки."""
    try:
        await conn.execute(text('ALTER TABLE node_update_attempts ADD COLUMN IF NOT EXISTS "step" VARCHAR(20)'))
    except Exception as e:
        logger.warning(f"Could not add node_update_attempts.step: {e}")


# (таблица, колонка) — целевые секреты: приватные ключи и токены, не публичные сертификаты
_SECRET_COLUMNS = [
    ("keygen", "ca_key_pem"),
    ("keygen", "client_key_pem"),
    ("keygen", "shared_node_key_pem"),
    ("node_install_keys", "key_pem"),
    ("servers", "api_key"),
    ("remnawave_cert_profiles", "secret_key"),
    ("billing_servers", "cloud_credential"),
    ("billing_servers", "cloud_proxy"),
    ("remnawave_settings", "api_token"),
    ("remnawave_settings", "cookie_secret"),
    ("remnawave_settings", "anomaly_tg_bot_token"),
    ("alert_settings", "telegram_bot_token"),
    ("torrent_blocker_settings", "webhook_secret"),
    ("wildcard_certificates", "privkey_pem"),
    ("wildcard_certificates", "cloudflare_api_token"),
]

# Ключи panel_settings с секретным значением. Таблица общая для всех настроек,
# поэтому шифруются только они: при записи — models.PanelSettings, уже лежащие — миграцией
SAVED_ROOT_PASSWORD_SETTING = "deploy_saved_root_password"
SECRET_SETTING_KEYS = frozenset({"wildcard_cloudflare_api_token", SAVED_ROOT_PASSWORD_SETTING})


def needs_encryption(value) -> bool:
    return bool(value) and not value.startswith(crypto.ENC_PREFIX)


async def _migrate_firewall_profile_force_apply(conn):
    """«Принудительно» в самом firewall-профиле — таблица старше колонки."""
    try:
        await conn.execute(text(
            'ALTER TABLE firewall_profiles ADD COLUMN IF NOT EXISTS "force_apply" BOOLEAN NOT NULL DEFAULT FALSE'
        ))
    except Exception as e:
        logger.warning(f"Could not add firewall_profiles.force_apply: {e}")


async def _migrate_widen_secret_columns(conn) -> None:
    """Шифротекст длиннее значения (nonce, тег и base64), в VARCHAR(n) прежней
    схемы он не помещается. VARCHAR → TEXT правит только каталог, без перезаписи таблицы."""
    result = await conn.execute(text("""
        SELECT table_name, column_name FROM information_schema.columns
        WHERE data_type = 'character varying'
    """))
    narrow = {(row[0], row[1]) for row in result.fetchall()}
    for table, col in _SECRET_COLUMNS:
        if (table, col) not in narrow:
            continue
        try:
            await conn.execute(text(f'ALTER TABLE {table} ALTER COLUMN "{col}" TYPE TEXT'))
            logger.info(f"Widened column: {table}.{col}")
        except Exception as e:
            logger.warning(f"Could not widen {table}.{col}: {e}")


async def _encrypt_plaintext(conn, table: str, col: str, setting_key: str | None = None) -> None:
    """Имена таблиц/колонок — константы, не пользовательский ввод; значения параметризованы."""
    key_filter = " AND key = :key" if setting_key else ""
    params = {"pfx": crypto.ENC_PREFIX + "%"}
    if setting_key:
        params["key"] = setting_key
    rows = (await conn.execute(
        text(f'SELECT id, "{col}" AS v FROM {table} '
             f'WHERE "{col}" IS NOT NULL AND "{col}" NOT LIKE :pfx{key_filter}'),
        params,
    )).fetchall()
    for row in rows:
        if not needs_encryption(row.v):
            continue
        await conn.execute(
            text(f'UPDATE {table} SET "{col}" = :val WHERE id = :id'),
            {"val": crypto.encrypt_secret(row.v), "id": row.id},
        )


async def _migrate_encrypt_secrets(conn) -> None:
    """Зашифровать уже лежащие открытым текстом секреты. Гейт по ключу: без
    PANEL_ENC_KEY не трогаем — панель продолжает работать на плейнтексте."""
    if not crypto.encryption_enabled():
        return
    targets = [(table, col, None) for table, col in _SECRET_COLUMNS]
    targets += [("panel_settings", "value", key) for key in sorted(SECRET_SETTING_KEYS)]
    for table, col, setting_key in targets:
        try:
            await _encrypt_plaintext(conn, table, col, setting_key)
        except Exception as e:
            # Открытый текст читается как раньше — один несошедшийся секрет не должен
            # ни остановить старт панели, ни оставить незашифрованными остальные
            logger.error(f"Could not encrypt {table}.{col}: {e}")


async def _migrate_remnawave_geo(conn):
    """Карта клиентов Remnawave: ноды в текущем снимке IP и срок истории.

    Таблицы истории, гео и присутствия создаёт create_all; здесь — только новые
    колонки существующих таблиц и автовакуум для истории, которую каждый цикл
    сбора обновляет upsert'ом.
    """
    statements = [
        "ALTER TABLE xray_stats ADD COLUMN IF NOT EXISTS node_uuids VARCHAR(64)[] NOT NULL DEFAULT '{}'",
        "ALTER TABLE remnawave_settings ADD COLUMN IF NOT EXISTS ip_history_days INTEGER DEFAULT 30",
        "ALTER TABLE remnawave_ip_history SET ("
        " autovacuum_vacuum_scale_factor = 0.02,"
        " autovacuum_vacuum_threshold = 1000,"
        " autovacuum_analyze_scale_factor = 0.05)",
    ]
    for sql in statements:
        try:
            await conn.execute(text(sql))
        except Exception as e:
            logger.warning(f"Remnawave geo DDL skipped ({sql}): {e}")


async def init_db():
    """Initialize database: create tables, run migrations."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # Миграции в AUTOCOMMIT — каждый DDL в своей транзакции,
    # неудачный ALTER TABLE не ломает последующие запросы
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        await run_migrations(conn)
        await _migrate_server_cache_split(conn)
        await _migrate_folder_columns(conn)
        await _migrate_simplify_remnawave(conn)
        await _migrate_remnawave_api_collection(conn)
        await _migrate_remnawave_anomaly_settings(conn)
        await _migrate_remnawave_ephemeral_ips(conn)
        await _migrate_hwid_user_id(conn)
        await _migrate_cloud_billing(conn)
        await _migrate_vk_cloud_personal_balance(conn)
        await _migrate_wildcard_cert_links(conn)
        await _migrate_wildcard_per_certificate(conn)
        await _migrate_aggregated_metrics_unique(conn)
        await _migrate_bigint_pk_ids(conn)
        await _migrate_drop_redundant_indexes(conn)
        await _migrate_db_optimizations(conn)
        await _migrate_traffic_v2(conn)
        await _migrate_node_capabilities(conn)
        await _migrate_metrics_window_columns(conn)
        await _migrate_haproxy_profile_options(conn)
        await _migrate_source_pool_manual(conn)
        await _migrate_torrent_blocker_server_mode(conn)
        await _migrate_torrent_blocker_dest_ban(conn)
        await _migrate_torrent_blocker_dest_ban_days(conn)
        await _migrate_torrent_blocker_folder_auto_add(conn)
        await _migrate_node_update_step(conn)
        await _migrate_firewall_profile_force_apply(conn)
        await _migrate_widen_secret_columns(conn)
        await _migrate_encrypt_secrets(conn)
        await _migrate_remnawave_geo(conn)

    await _warmup_pool()


def _limit_statement_time(session, transaction, connection) -> None:
    connection.exec_driver_sql(f"SET LOCAL statement_timeout = {API_STATEMENT_TIMEOUT_MS}")


async def get_db():
    async with async_session() as session:
        # SET LOCAL живёт до конца транзакции, а обработчик нередко коммитит и
        # работает дальше — лимит ставится в начале каждой транзакции сессии
        event.listen(session.sync_session, "after_begin", _limit_statement_time)
        try:
            yield session
        finally:
            await session.close()
