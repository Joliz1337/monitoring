import { Component, memo, useEffect, useState, type ReactNode } from 'react'
import { useSortable } from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { useNavigate, useParams } from 'react-router-dom'
import {
  GripVertical,
  Cpu,
  HardDrive,
  Network,
  Clock,
  MemoryStick,
  ChevronRight,
  WifiOff,
  AlertTriangle,
  ShieldCheck,
  ShieldAlert,
  Split,
  ArrowDownToLine,
  ArrowUpFromLine,
  PowerOff,
  Database,
  Activity,
} from 'lucide-react'
import { Server, ServerCardMetrics } from '../../api/client'
import StatusBadge from '../ui/StatusBadge'
import ProgressBar from '../ui/ProgressBar'
import { formatBytes, formatBitsPerSecLocalized, formatUptime, formatTimeAgo, extractHost } from '../../utils/format'
import { useTranslation } from 'react-i18next'
import { CopyableIp } from '../ui/CopyableIp'
import { ServerNote } from './ServerNote'
import { Tooltip } from '../ui/Tooltip'
import { HoverCard } from '../ui/HoverCard'
import NetworkBreakdown from './NetworkBreakdown'
import type { DetailLevel } from '../../stores/settingsStore'

interface ServerTraffic {
  rx_bytes: number
  tx_bytes: number
  days: number
}

// Высота карточки сетки, пока настоящая неизвестна: столько места получает карточка,
// которую браузер не рисует (content-visibility), и заглушка LazyServerCard до первого замера
export const GRID_CARD_HEIGHT_ESTIMATE = 320

const NO_VALUE = '—'

// «5m ago» считается от текущего времени, а минуты — самая мелкая единица в подписи
const TIME_AGO_REFRESH_MS = 30_000

// Срез метрик собирает бэкенд (card_metrics) и молча пропускает то, чего нода не прислала:
// у старой или сбойной ноды нет отдельных чисел, а то и целого блока
interface PartialCardMetrics {
  cpu?: Partial<ServerCardMetrics['cpu']>
  memory?: { ram?: Partial<ServerCardMetrics['memory']['ram']> }
  disk?: { partitions?: Array<Partial<ServerCardMetrics['disk']['partitions'][number]>> }
  network?: { total?: Partial<NonNullable<ServerCardMetrics['network']['total']>> | null }
  system?: Partial<ServerCardMetrics['system']>
  certificates?: ServerCardMetrics['certificates']
}

function isNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value)
}

function percentText(value: number | undefined, digits = 1): string {
  return isNumber(value) ? `${value.toFixed(digits)}%` : NO_VALUE
}

function uptimeText(seconds: number | undefined): string {
  return isNumber(seconds) ? formatUptime(seconds) : NO_VALUE
}

function getLoadAvgColor(loadAvg: number, coresLogical: number): string {
  const percent = (loadAvg / coresLogical) * 100
  if (percent > 100) return 'text-danger'
  if (percent >= 70) return 'text-warning'
  return 'text-success'
}

export interface ServerCardProps {
  server: Server & {
    metrics?: ServerCardMetrics | null
    traffic?: ServerTraffic | null
    status: 'online' | 'offline' | 'loading' | 'error'
    last_seen?: string | null
    last_error?: string | null
    error_code?: number | null
  }
  compact?: boolean
  detailLevel?: DetailLevel
  index?: number
  /** Карточку монтируют только рядом с экраном (LazyServerCard) */
  lazy?: boolean
}

interface DragHandle {
  attributes: ReturnType<typeof useSortable>['attributes']
  listeners: ReturnType<typeof useSortable>['listeners']
}

interface ServerCardViewProps extends ServerCardProps {
  cardRef?: (node: HTMLElement | null) => void
  dndStyle?: React.CSSProperties
  isDragging?: boolean
  isOverlay?: boolean
  handle?: DragHandle
}

function ServerCardView({
  server,
  compact,
  detailLevel = 'standard',
  index = 0,
  lazy = false,
  cardRef,
  dndStyle,
  isDragging = false,
  isOverlay = false,
  handle,
}: ServerCardViewProps) {
  const { uid } = useParams()
  const navigate = useNavigate()
  const { t } = useTranslation()

  // dnd-kit transform — оставляем как inline-style (он меняется в DOM напрямую при drag, без React-ререндера)
  // animationDelay тоже inline — entrance keyframe запускается один раз при mount
  const sortableStyle: React.CSSProperties = {
    ...dndStyle,
    position: 'relative' as const,
    animationDelay: `${Math.min(index, 20) * 30}ms`,
    // Виртуализация без удаления из DOM: браузер пропускает рендер/лейаут офф-скрин
    // карточек (критично на сотнях нод). При drag выключаем, чтобы не мешать перетаскиванию.
    // Ленивая карточка и так живёт только у экрана, а пропущенная браузером занимала бы
    // 320px вместо своей высоты — по ней заглушка получила бы неверный размер.
    contentVisibility: isDragging || isOverlay || lazy ? 'visible' : 'auto',
    containIntrinsicSize: `auto ${GRID_CARD_HEIGHT_ESTIMATE}px`,
  }

  // Во время drag настоящая карточка остаётся на месте приглушённым placeholder'ом,
  // за курсором едет копия в DragOverlay
  const dragClass = isOverlay
    ? 'shadow-2xl shadow-accent-500/20 ring-2 ring-accent-500/30'
    : isDragging
      ? 'opacity-30'
      : ''
  const disabledDragClass = isOverlay
    ? 'opacity-50 shadow-2xl ring-2 ring-dark-600/30'
    : isDragging
      ? 'opacity-30'
      : 'opacity-50'

  // CSS-анимация появления с fill-mode: forwards навсегда перебивает inline-transform
  // от dnd-kit (анимации в каскаде сильнее inline-стилей) — карточки не раздвигались
  // при перетаскивании. После завершения анимации снимаем класс с обёртки.
  // Карточка, перемонтированная посреди drag (перенос в другую папку), появляется
  // без entrance-анимации — иначе она снова глушит transform и мигает.
  // Ленивая тоже: её монтирует прокрутка, а анимация меняет transform, из-за чего
  // браузер отключает scroll anchoring — страница дёргалась, когда выше экрана
  // монтировались карточки другой высоты.
  const [entered, setEntered] = useState(isOverlay || isDragging || lazy)
  const wrapperProps = {
    style: sortableStyle,
    className: entered ? undefined : 'card-enter',
    onAnimationEnd: entered
      ? undefined
      : (e: React.AnimationEvent<HTMLDivElement>) => {
          if (e.animationName === 'card-enter') setEntered(true)
        },
  }

  const metrics: PartialCardMetrics | null | undefined = server.metrics
  const cpu = metrics?.cpu
  const ram = metrics?.memory?.ram

  const handleClick = () => {
    navigate(`/${uid}/server/${server.id}`)
  }

  // Server disabled (monitoring off)
  if (!server.is_active) {
    if (compact) {
      return (
        <div ref={cardRef} {...wrapperProps}>
          <div
            className={`server-card card group cursor-pointer ${disabledDragClass}`}
            onClick={handleClick}
          >
            <div className="flex items-center gap-4">
              <button
                {...handle?.attributes}
                {...handle?.listeners}
                className="p-1.5 text-dark-500 hover:text-dark-400 cursor-grab active:cursor-grabbing
                           hover:bg-dark-800 rounded-lg transition-colors touch-none"
                onClick={(e) => e.stopPropagation()}
              >
                <GripVertical className="w-5 h-5" />
              </button>

              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-3">
                  <h3 className="font-semibold text-dark-400 truncate">
                    {server.name}
                  </h3>
                  <CopyableIp value={extractHost(server.url)} className="text-xs text-dark-500 font-mono hidden sm:inline" />
                  <ServerNote serverId={server.id} note={server.note} />
                  <span className="text-xs px-2 py-0.5 rounded-md bg-dark-700/50 text-dark-500">
                    {t('servers.disabled')}
                  </span>
                </div>
              </div>

              <div className="flex items-center">
                <ChevronRight className="w-5 h-5 text-dark-500" />
              </div>
            </div>
          </div>
        </div>
      )
    }

    return (
      <div ref={cardRef} {...wrapperProps}>
        <div
          className={`server-card card group cursor-pointer ${disabledDragClass}`}
          onClick={handleClick}
        >
          <div className="flex items-start justify-between gap-2 mb-4">
            <div className="flex items-center gap-3 min-w-0">
              <button
                {...handle?.attributes}
                {...handle?.listeners}
                className="p-1.5 text-dark-500 hover:text-dark-400 cursor-grab active:cursor-grabbing
                           hover:bg-dark-800 rounded-lg transition-colors touch-none"
                onClick={(e) => e.stopPropagation()}
              >
                <GripVertical className="w-5 h-5" />
              </button>
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <h3 className="font-semibold text-dark-400">
                    {server.name}
                  </h3>
                  <CopyableIp value={extractHost(server.url)} className="text-xs text-dark-500 font-mono" />
                  <ServerNote serverId={server.id} note={server.note} />
                </div>
              </div>
            </div>
            <span className="flex-shrink-0 text-xs px-2 py-1 rounded-lg bg-dark-700/50 text-dark-500">
              {t('servers.disabled')}
            </span>
          </div>

          <div className="h-24 flex flex-col items-center justify-center gap-3">
            <PowerOff className="w-8 h-8 text-dark-500" />
            <span className="text-dark-500 text-sm">{t('servers.monitoring_disabled')}</span>
          </div>

          <div className="absolute right-4 top-1/2 -translate-y-1/2 opacity-0 group-hover:opacity-100 transition-opacity">
            <ChevronRight className="w-5 h-5 text-dark-500" />
          </div>
        </div>
      </div>
    )
  }

  if (compact) {
    return (
      <div ref={cardRef} {...wrapperProps}>
        <div
          className={`server-card card group cursor-pointer ${dragClass}`}
          onClick={handleClick}
        >
          <div className="flex items-center gap-4">
            <button
              {...handle?.attributes}
              {...handle?.listeners}
              className="p-1.5 text-dark-500 hover:text-dark-300 cursor-grab active:cursor-grabbing
                         hover:bg-dark-800 rounded-lg transition-colors touch-none"
              onClick={(e) => e.stopPropagation()}
            >
              <GripVertical className="w-5 h-5" />
            </button>

            <div className="flex-1 min-w-0">
              <div className="flex items-center gap-3">
                <h3 className="font-semibold text-dark-100 truncate">
                  {server.name}
                </h3>
                <CopyableIp value={extractHost(server.url)} className="text-xs text-dark-500 font-mono hidden sm:inline" />
                <ServerNote serverId={server.id} note={server.note} />
                <StatusBadge status={server.status} showLabel={false} />
              </div>
            </div>

            {metrics && (
              <div className="hidden sm:flex items-center gap-6 text-sm">
                {server.status === 'offline' && (
                  <Tooltip label={t('cache.cached')}>
                    <div className="flex items-center gap-1 px-1.5 py-0.5 bg-warning/15 border border-warning/25 rounded text-2xs text-warning">
                      <Database className="w-3.5 h-3.5" />
                    </div>
                  </Tooltip>
                )}
                <div className="flex items-center gap-2 text-dark-400">
                  <Cpu className="w-4 h-4" />
                  <span className="font-mono">{percentText(cpu?.usage_percent)}</span>
                </div>
                <div className="flex items-center gap-2 text-dark-400">
                  <MemoryStick className="w-4 h-4" />
                  <span className="font-mono">{percentText(ram?.percent)}</span>
                </div>
                {server.traffic && (server.traffic.rx_bytes > 0 || server.traffic.tx_bytes > 0) && (
                  <div className="flex items-center gap-2 text-dark-400">
                    <Network className="w-4 h-4" />
                    <span className="font-mono text-xs">
                      ↓{formatBytes(server.traffic.rx_bytes)} ↑{formatBytes(server.traffic.tx_bytes)}
                    </span>
                  </div>
                )}
                {metrics.certificates?.closest_expiry ? (
                  <div className={`flex items-center gap-2 ${
                    metrics.certificates.closest_expiry.expired
                      ? 'text-danger'
                      : metrics.certificates.closest_expiry.days_left < 30
                        ? 'text-warning'
                        : 'text-success'
                  }`}>
                    {metrics.certificates.closest_expiry.expired || metrics.certificates.closest_expiry.days_left < 30 ? (
                      <ShieldAlert className="w-4 h-4" />
                    ) : (
                      <ShieldCheck className="w-4 h-4" />
                    )}
                    <Tooltip label={metrics.certificates.closest_expiry.domain}>
                      <span className="font-mono text-xs truncate">
                        {metrics.certificates.closest_expiry.domain} ({metrics.certificates.closest_expiry.expired
                          ? t('server_card.cert_expired')
                          : t('server_card.cert_days', { days: metrics.certificates.closest_expiry.days_left })})
                      </span>
                    </Tooltip>
                  </div>
                ) : (
                  <div className="flex items-center gap-2 text-dark-500">
                    <ShieldAlert className="w-4 h-4" />
                    <span className="font-mono text-xs">{t('server_card.no_certs')}</span>
                  </div>
                )}
                <div className="flex items-center gap-2 text-dark-400">
                  <Clock className="w-4 h-4" />
                  <span className="font-mono">{uptimeText(metrics.system?.uptime_seconds)}</span>
                </div>
              </div>
            )}

            <div className="flex items-center">
              <ChevronRight className="w-5 h-5 text-dark-500 group-hover:text-accent-400 transition-colors" />
            </div>
          </div>
        </div>
      </div>
    )
  }

  return (
    <div ref={cardRef} {...wrapperProps}>
      <div
        className={`server-card card group cursor-pointer ${dragClass}`}
        onClick={handleClick}
      >
        {/* Gradient border on hover */}
        <div
          className="absolute inset-0 rounded-2xl opacity-0 group-hover:opacity-100 transition-opacity duration-500 pointer-events-none"
          style={{
            background: 'linear-gradient(135deg, rgba(34,211,238,0.1) 0%, rgba(16,185,129,0.1) 100%)',
            zIndex: -1
          }}
        />

        <div className="flex items-start justify-between gap-2 mb-4">
          <div className="flex items-center gap-3 min-w-0">
            <button
              {...handle?.attributes}
              {...handle?.listeners}
              className="p-1.5 text-dark-500 hover:text-dark-300 cursor-grab active:cursor-grabbing
                         hover:bg-dark-800 rounded-lg transition-colors touch-none"
              onClick={(e) => e.stopPropagation()}
            >
              <GripVertical className="w-5 h-5" />
            </button>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <h3 className="font-semibold text-dark-100 group-hover:text-white transition-colors">
                  {server.name}
                </h3>
                <CopyableIp value={extractHost(server.url)} className="text-xs text-dark-500 font-mono" />
                <ServerNote serverId={server.id} note={server.note} />
              </div>
              {metrics && (
                <p className="text-xs text-dark-500 mt-0.5">
                  {metrics.system?.hostname}
                </p>
              )}
            </div>
          </div>
          <div className="flex items-center gap-2 flex-shrink-0">
            {server.status === 'offline' && metrics && (
              <Tooltip label={server.last_seen ? <TimeAgoLabel labelKey="cache.last_update" date={server.last_seen} /> : t('cache.cached')}>
                <div className="inline-flex items-center gap-1 px-1.5 py-0.5 bg-warning/15 border border-warning/25 rounded text-2xs text-warning">
                  <Database className="w-3.5 h-3.5" />
                  <span className="font-medium">{t('cache.cached')}</span>
                </div>
              </Tooltip>
            )}
            {server.antiddos_emergency_mode && (
              <Tooltip label={t('anti_ddos.mode_emergency')}>
                <div className="flex items-center gap-1 px-1.5 py-0.5 rounded bg-red-500/15 border border-red-500/25 text-2xs text-red-400">
                  <ShieldAlert className="w-3.5 h-3.5" />
                  <span className="font-medium">{t('anti_ddos.mode_emergency')}</span>
                </div>
              </Tooltip>
            )}
            {server.reserve_link && (
              // Только значок: подпись рядом со статусом вытесняла бы имя сервера на вторую строку
              <Tooltip label={t('reserve_link.badge_hint', { address: server.reserve_link.address })}>
                <div
                  role="img"
                  aria-label={t('reserve_link.badge')}
                  className="flex items-center p-1 rounded bg-warning/15 border border-warning/25 text-warning"
                >
                  <Split className="w-3.5 h-3.5" />
                </div>
              </Tooltip>
            )}
            <StatusBadge status={server.status} />
          </div>
        </div>

        {metrics ? (
          <div>
            {detailLevel === 'minimal' && (
              <div className="flex items-center gap-4">
                <div className="flex items-center gap-2 flex-1">
                  <Cpu className="w-4 h-4 text-accent-500" />
                  <span className="text-sm text-dark-300">{t('common.cpu')}</span>
                  <span className="ml-auto text-sm font-mono text-dark-200">
                    {percentText(cpu?.usage_percent)}
                  </span>
                </div>
                <div className="flex items-center gap-2 flex-1">
                  <MemoryStick className="w-4 h-4 text-accent-500" />
                  <span className="text-sm text-dark-300">{t('common.ram')}</span>
                  <span className="ml-auto text-sm font-mono text-dark-200">
                    {percentText(ram?.percent)}
                  </span>
                </div>
              </div>
            )}

            {detailLevel === 'standard' && (
              <>
                <div className="grid grid-cols-2 gap-4 mb-4">
                  <MetricItem
                    icon={<Cpu className="w-4 h-4" />}
                    label={t('common.cpu')}
                    value={cpu?.usage_percent}
                  />
                  <MetricItem
                    icon={<MemoryStick className="w-4 h-4" />}
                    label={t('common.ram')}
                    value={ram?.percent}
                    usedBytes={ram?.used}
                    totalBytes={ram?.total}
                  />
                </div>

                <DiskAndNetwork serverId={server.id} metrics={metrics} />

                <CardFooter metrics={metrics} />
              </>
            )}

            {detailLevel === 'detailed' && (
              <>
                <div className="grid grid-cols-2 gap-4 mb-4">
                  <CpuCoresItem
                    icon={<Cpu className="w-4 h-4" />}
                    label={t('common.cpu')}
                    totalUsage={cpu?.usage_percent}
                    perCpuPercent={cpu?.per_cpu_percent}
                  />
                  <MetricItem
                    icon={<MemoryStick className="w-4 h-4" />}
                    label={t('common.ram')}
                    value={ram?.percent}
                    usedBytes={ram?.used}
                    totalBytes={ram?.total}
                  />
                </div>

                <DiskAndNetwork serverId={server.id} metrics={metrics} />

                {server.traffic && (server.traffic.rx_bytes > 0 || server.traffic.tx_bytes > 0) && (
                  <div className="mb-4 p-3 bg-dark-800/40 rounded-xl border border-dark-700/30">
                    <div className="flex items-center justify-between">
                      <div className="flex items-center gap-2">
                        <span className="text-xs text-dark-500">
                          {t('server_card.traffic_period', { days: server.traffic.days })}
                        </span>
                      </div>
                      <div className="flex gap-3 text-xs font-mono">
                        <span className="text-success flex items-center gap-1">
                          <ArrowDownToLine className="w-3.5 h-3.5" />
                          {formatBytes(server.traffic.rx_bytes)}
                        </span>
                        <span className="text-accent-400 flex items-center gap-1">
                          <ArrowUpFromLine className="w-3.5 h-3.5" />
                          {formatBytes(server.traffic.tx_bytes)}
                        </span>
                      </div>
                    </div>
                  </div>
                )}

                <CardFooter metrics={metrics} />
              </>
            )}
          </div>
        ) : server.status === 'loading' ? (
          <div className="h-32 flex items-center justify-center">
            <div className="spinner" />
          </div>
        ) : (
          <div className="h-32 flex flex-col items-center justify-center gap-3">
            <div>
              {server.status === 'error' ? (
                <AlertTriangle className="w-8 h-8 text-warning" />
              ) : (
                <WifiOff className="w-8 h-8 text-danger/70" />
              )}
            </div>
            <span className="text-danger font-medium text-sm">
              {server.last_error || t('server_card.server_unavailable')}
            </span>
            {server.error_code && (
              <span className="text-xs text-dark-500 bg-dark-800 px-2 py-0.5 rounded">
                {t('server_card.error_code', { code: server.error_code })}
              </span>
            )}
            {server.last_seen && (
              <span className="text-xs text-dark-500">
                <TimeAgoLabel labelKey="server_card.last_seen" date={server.last_seen} />
              </span>
            )}
          </div>
        )}

        <div className="absolute right-4 top-1/2 -translate-y-1/2 opacity-0 group-hover:opacity-100 transition-opacity">
          <ChevronRight className="w-5 h-5 text-accent-400" />
        </div>
      </div>
    </div>
  )
}

function SortableServerCard(props: ServerCardProps) {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: props.server.id })

  const dndStyle: React.CSSProperties = {
    transform: CSS.Transform.toString(transform),
    transition,
    zIndex: isDragging ? 50 : undefined,
  }

  return (
    <ServerCardView
      {...props}
      cardRef={setNodeRef}
      dndStyle={dndStyle}
      isDragging={isDragging}
      handle={{ attributes, listeners }}
    />
  )
}

export function areServerCardPropsEqual(prevProps: ServerCardProps, nextProps: ServerCardProps) {
  const a = prevProps.server
  const b = nextProps.server
  if (a.id !== b.id) return false
  if (a.name !== b.name) return false
  if (a.url !== b.url) return false
  if (a.status !== b.status) return false
  if (a.last_seen !== b.last_seen) return false
  if (a.last_error !== b.last_error) return false
  if (a.error_code !== b.error_code) return false
  if (a.is_active !== b.is_active) return false
  if (a.antiddos_emergency_mode !== b.antiddos_emergency_mode) return false
  if (a.reserve_link?.address !== b.reserve_link?.address) return false
  if (prevProps.compact !== nextProps.compact) return false
  if (prevProps.detailLevel !== nextProps.detailLevel) return false
  if (prevProps.index !== nextProps.index) return false
  if (prevProps.lazy !== nextProps.lazy) return false
  if (a.folder !== b.folder) return false
  if (a.note !== b.note) return false

  const am: PartialCardMetrics | null | undefined = a.metrics
  const bm: PartialCardMetrics | null | undefined = b.metrics
  if (!am !== !bm) return false
  if (am && bm) {
    if (am.cpu?.usage_percent !== bm.cpu?.usage_percent) return false
    if (am.cpu?.load_avg_1 !== bm.cpu?.load_avg_1) return false
    if (am.memory?.ram?.percent !== bm.memory?.ram?.percent) return false
    if (am.memory?.ram?.used !== bm.memory?.ram?.used) return false
    if (am.disk?.partitions?.[0]?.percent !== bm.disk?.partitions?.[0]?.percent) return false
    if (am.network?.total?.rx_bytes_per_sec !== bm.network?.total?.rx_bytes_per_sec) return false
    if (am.network?.total?.tx_bytes_per_sec !== bm.network?.total?.tx_bytes_per_sec) return false
    if (am.system?.uptime_seconds !== bm.system?.uptime_seconds) return false
    // per_cpu_percent — мелкий массив, сравним длиной и поэлементно
    if (prevProps.detailLevel === 'detailed') {
      const ac = am.cpu?.per_cpu_percent ?? []
      const bc = bm.cpu?.per_cpu_percent ?? []
      if (ac.length !== bc.length) return false
      for (let i = 0; i < ac.length; i++) if (ac[i] !== bc[i]) return false
    }
  }

  if (a.traffic?.rx_bytes !== b.traffic?.rx_bytes) return false
  if (a.traffic?.tx_bytes !== b.traffic?.tx_bytes) return false

  return true
}

function BrokenCard({ name }: { name: string }) {
  const { t } = useTranslation()
  return (
    <div className="card flex items-center gap-3">
      <AlertTriangle className="w-5 h-5 text-warning flex-shrink-0" />
      <div className="min-w-0">
        <h3 className="font-semibold text-dark-200 truncate">{name}</h3>
        <p className="text-xs text-dark-500">{t('server_card.render_failed')}</p>
      </div>
    </div>
  )
}

interface CardErrorBoundaryProps {
  server: ServerCardProps['server']
  children: ReactNode
}

// Исключение в одной карточке без своей границы уходит в границу страницы и заменяет
// весь дашборд экраном ошибки. Новые данные сервера — новая попытка отрисовки
class CardErrorBoundary extends Component<CardErrorBoundaryProps, { failed: boolean }> {
  state = { failed: false }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  componentDidUpdate(prevProps: CardErrorBoundaryProps) {
    if (this.state.failed && prevProps.server !== this.props.server) this.setState({ failed: false })
  }

  render() {
    return this.state.failed ? <BrokenCard name={this.props.server.name} /> : this.props.children
  }
}

function GuardedServerCard(props: ServerCardProps) {
  return (
    <CardErrorBoundary server={props.server}>
      <SortableServerCard {...props} />
    </CardErrorBoundary>
  )
}

const ServerCard = memo(GuardedServerCard, areServerCardPropsEqual)

export default ServerCard

// Копия карточки для DragOverlay: без useSortable, иначе оверлей регистрирует второй
// draggable/droppable с тем же id и при размонтировании удаляет из реестра dnd-kit
// регистрацию настоящей карточки — сервер после первого drag переставал перетаскиваться.
export function ServerCardOverlay(props: ServerCardProps) {
  return <ServerCardView {...props} isOverlay />
}

// «N назад» устаревает и без новых данных: у оффлайн-сервера пропсы карточки не меняются,
// memo её не перерисовывает — подпись обновляет себя сама
function TimeAgoLabel({ labelKey, date }: { labelKey: string; date: string }) {
  const { t } = useTranslation()
  const [, setTick] = useState(0)

  useEffect(() => {
    const timer = setInterval(() => setTick(tick => tick + 1), TIME_AGO_REFRESH_MS)
    return () => clearInterval(timer)
  }, [])

  return <>{t(labelKey, { time: formatTimeAgo(date) })}</>
}

interface MetricItemProps {
  icon: React.ReactNode
  label: string
  value: number | undefined
  usedBytes?: number
  totalBytes?: number
}

function MetricItem({ icon, label, value, usedBytes, totalBytes }: MetricItemProps) {
  return (
    <div>
      <div className="flex items-center gap-2 mb-2">
        <span className="text-accent-500">{icon}</span>
        <span className="text-sm text-dark-300">{label}</span>
        <span className="ml-auto text-sm font-mono text-dark-200">
          {percentText(value)}
        </span>
      </div>
      <ProgressBar value={isNumber(value) ? value : 0} size="sm" animated />
      {isNumber(usedBytes) && isNumber(totalBytes) && (
        <div className="text-xs text-dark-500 mt-1 font-mono">
          {formatBytes(usedBytes)} / {formatBytes(totalBytes)}
        </div>
      )}
    </div>
  )
}

function DiskAndNetwork({ serverId, metrics }: { serverId: number; metrics: PartialCardMetrics }) {
  const { t } = useTranslation()
  const disk = metrics.disk?.partitions?.[0]
  const speed = metrics.network?.total

  return (
    <div className="grid grid-cols-2 gap-4 mb-4">
      <MetricItem
        icon={<HardDrive className="w-4 h-4" />}
        label={t('common.disk')}
        value={disk?.percent}
        usedBytes={disk?.used}
        totalBytes={disk?.total}
      />
      <NetworkSpeedItem
        serverId={serverId}
        rxBytesPerSec={speed?.rx_bytes_per_sec}
        txBytesPerSec={speed?.tx_bytes_per_sec}
      />
    </div>
  )
}

function LoadAvgValue({ value, cores }: { value: number | undefined; cores: number | undefined }) {
  if (!isNumber(value)) return <span>{NO_VALUE}</span>
  const tone = isNumber(cores) && cores > 0 ? getLoadAvgColor(value, cores) : ''
  return <span className={tone}>{value.toFixed(2)}</span>
}

function CardFooter({ metrics }: { metrics: PartialCardMetrics }) {
  const { t } = useTranslation()
  const cores = metrics.cpu?.cores_logical
  const expiry = metrics.certificates?.closest_expiry

  return (
    <div className="pt-3 border-t border-dark-700/50 flex flex-wrap items-center text-xs text-dark-400 gap-x-3 gap-y-1">
      <div className="flex items-center gap-1.5">
        <Clock className="w-3.5 h-3.5" />
        <span>{uptimeText(metrics.system?.uptime_seconds)}</span>
      </div>
      <Tooltip label={t('server_card.load_avg_tooltip', { cores: cores ?? NO_VALUE })}>
        <div className="flex items-center gap-1.5">
          <Activity className="w-3.5 h-3.5" />
          <span className="font-mono">
            <LoadAvgValue value={metrics.cpu?.load_avg_1} cores={cores} />
            {' / '}
            <LoadAvgValue value={metrics.cpu?.load_avg_5} cores={cores} />
            {' / '}
            <LoadAvgValue value={metrics.cpu?.load_avg_15} cores={cores} />
          </span>
        </div>
      </Tooltip>
      {expiry ? (
        <div className={`flex items-center gap-1 ${
          expiry.expired
            ? 'text-danger'
            : expiry.days_left < 30
              ? 'text-warning'
              : 'text-success'
        }`}>
          <ShieldCheck className="w-3.5 h-3.5 flex-shrink-0" />
          <Tooltip label={expiry.domain}>
            <span className="truncate">
              {expiry.expired
                ? t('server_card.cert_expired_domain', { domain: expiry.domain })
                : t('server_card.cert_days_domain', { domain: expiry.domain, days: expiry.days_left })}
            </span>
          </Tooltip>
        </div>
      ) : (
        <div className="flex items-center gap-1 text-dark-500">
          <ShieldAlert className="w-3.5 h-3.5" />
          <span>{t('server_card.no_certs')}</span>
        </div>
      )}
      <span className="text-dark-500 truncate max-w-[140px] ml-auto">{metrics.system?.os}</span>
    </div>
  )
}

interface NetworkSpeedItemProps {
  serverId: number
  rxBytesPerSec: number | undefined
  txBytesPerSec: number | undefined
}

// Наведение открывает разбивку скорости по IP, интерфейсам и портам
function NetworkSpeedItem({ serverId, rxBytesPerSec, txBytesPerSec }: NetworkSpeedItemProps) {
  const { t } = useTranslation()
  const speedText = (bytesPerSec: number | undefined) =>
    isNumber(bytesPerSec) ? formatBitsPerSecLocalized(bytesPerSec, t) : NO_VALUE
  return (
    <HoverCard content={() => <NetworkBreakdown serverId={serverId} />}>
      <div className="flex items-center gap-2 mb-2">
        <Network className="w-4 h-4 text-accent-500" />
        <span className="text-sm text-dark-300 underline decoration-dotted decoration-dark-500 underline-offset-4">
          {t('common.network')}
        </span>
      </div>
      <div className="flex gap-2 text-xs font-mono">
        <span className="text-success flex items-center gap-1">
          ↓ {speedText(rxBytesPerSec)}
        </span>
        <span className="text-accent-400 flex items-center gap-1">
          ↑ {speedText(txBytesPerSec)}
        </span>
      </div>
    </HoverCard>
  )
}

interface CpuCoresItemProps {
  icon: React.ReactNode
  label: string
  totalUsage: number | undefined
  perCpuPercent: number[] | undefined
}

function getColorForPercent(percent: number): string {
  if (percent >= 80) return 'bg-danger'
  if (percent >= 50) return 'bg-warning'
  return 'bg-success'
}

function CpuCoresItem({ icon, label, totalUsage, perCpuPercent = [] }: CpuCoresItemProps) {
  return (
    <div>
      <div className="flex items-center gap-2 mb-2">
        <span className="text-accent-500">{icon}</span>
        <span className="text-sm text-dark-300">{label}</span>
        <span className="ml-auto text-sm font-mono text-dark-200">
          {percentText(totalUsage)}
        </span>
      </div>
      <div className="space-y-1">
        {perCpuPercent.map((percent, index) => (
          <div key={index} className="flex items-center gap-2">
            <span className="text-xs font-mono text-dark-500 w-4 text-right">{index}</span>
            <div className="flex-1 h-1.5 bg-dark-800/60 rounded-full overflow-hidden">
              <div
                className={`cpu-core-fill ${getColorForPercent(percent)}`}
                style={{ width: `${Math.min(100, percent)}%` }}
              />
            </div>
            <span className="text-xs font-mono text-dark-400 w-10 text-right">{percentText(percent, 0)}</span>
          </div>
        ))}
      </div>
    </div>
  )
}
