import { useState, useEffect, useCallback, useMemo, useRef } from 'react'
import { useParams, useNavigate, Link } from 'react-router-dom'
import { motion, AnimatePresence } from 'framer-motion'
import { useTranslation } from 'react-i18next'
import {
  ArrowLeft,
  Cpu,
  MemoryStick,
  HardDrive,
  Network,
  Route,
  Shuffle,
  Waypoints,
  Activity,
  Clock,
  Server,
  RefreshCw,
  Settings,
  ChevronRight,
  Zap,
  Globe,
  Layers,
  Database,
  Power,
  RotateCcw,
  AlertTriangle,
} from 'lucide-react'
import { toast } from 'sonner'
import { proxyApi, ServerMetrics, HistoryPoint, HistoryResponse } from '../api/client'
import { useServersStore } from '../stores/serversStore'
import { useSmartRefresh } from '../hooks/useAutoRefresh'
import { useChartDisplay } from '../hooks/useChartDisplay'
import { useRememberedState } from '../hooks/useRememberedState'
import { useSettingsStore } from '../stores/settingsStore'
import { viewMetrics } from '../utils/metricsView'
import ProgressBar from '../components/ui/ProgressBar'
import StatusBadge from '../components/ui/StatusBadge'
import PeriodSelector from '../components/ui/PeriodSelector'
import MetricChart from '../components/Charts/MetricChart'
import MultiLineChart from '../components/Charts/MultiLineChart'
import ProcessTable from '../components/Processes/ProcessTable'
import CpuCoresChart from '../components/Charts/CpuCoresChart'
import CpuCoresHeatmap from '../components/Charts/CpuCoresHeatmap'
import CollapsibleChartSection from '../components/Charts/CollapsibleChartSection'
import ChartLoadingOverlay from '../components/Charts/ChartLoadingOverlay'
import { METRIC_COLORS, NETWORK_COLORS } from '../components/Charts/chartTheme'
import type { ChartGap } from '../utils/chartUtils'
import Terminal from '../components/Terminal/Terminal'
import NodeRestrictedNotice from '../components/servers/NodeRestrictedNotice'
import BandwidthLimitCard from '../components/servers/BandwidthLimitCard'
import NetworkAddressesCard from '../components/servers/NetworkAddressesCard'
import HosterAccessCard from '../components/servers/HosterAccessCard'
import { formatMoment } from '../components/servers/SavedAnswerNote'
import SilentNodeBanner from '../components/servers/SilentNodeBanner'
import ReserveLinkBanner from '../components/servers/ReserveLinkBanner'
import FrozenHistoryNote, { chartPeriodOf } from '../components/Charts/FrozenHistoryNote'
import NumaMemoryWarning from '../components/servers/NumaMemoryWarning'
import { nodeAllows } from '../utils/nodeCapabilities'
import { publicAddressesOf } from '../utils/reserveLink'
import { formatBytes, formatUptime, formatPercent, createBitsFormatter, formatTimeAgo } from '../utils/format'
import { useCachedData, createServerCacheKey } from '../hooks/useCachedData'
import CachedDataBanner from '../components/ui/CachedDataBanner'
import { MetricCardSkeleton, ChartSkeleton } from '../components/ui/Skeleton'
import { Tooltip } from '../components/ui/Tooltip'
import { FAQIcon } from '../components/FAQ'

function getLoadColor(percent: number): string {
  if (percent >= 80) return 'text-danger'
  if (percent >= 60) return 'text-warning'
  return 'text-success'
}

function getLoadAvgColor(loadAvg: number, coresLogical: number): string {
  const percent = (loadAvg / coresLogical) * 100
  if (percent > 100) return 'text-danger'
  if (percent >= 70) return 'text-warning'
  return 'text-success'
}

interface MetricsCacheData {
  metrics: ServerMetrics | null
  history: HistoryResponse | null
}

// История по ядрам есть только там, где бэкенд отдаёт снапшоты, а не часовые агрегаты
const PER_CPU_PERIODS = ['1h', '24h']

// Историю перечитывать не чаще, чем в ней появляется новая точка:
// на 24h бакет 5 минут, на 7d и дальше — час; 1h — каждый тик автообновления
const HISTORY_REFRESH_SEC: Record<string, number> = {
  '1h': 0,
  '24h': 60,
  '7d': 300,
  '30d': 300,
  '365d': 300,
}

// Stable identities keep the chart memos below from recomputing on every render
const EMPTY_POINTS: HistoryPoint[] = []
const NO_GAPS: ChartGap[] = []

/** Матрица ядер весит больше всей остальной истории — в localStorage её не кладём */
function withoutPerCpu(history: HistoryResponse): HistoryResponse {
  const copy = { ...history }
  delete copy.per_cpu
  return copy
}

function memoryPercentOf(point: HistoryPoint): number | null {
  if (point.memory_percent !== null) return point.memory_percent
  if (point.memory_used === null || point.memory_available === null) return null
  const total = point.memory_used + point.memory_available
  return total > 0 ? (point.memory_used / total) * 100 : null
}

export default function ServerDetails() {
  const { uid, serverId } = useParams()
  const navigate = useNavigate()
  const { servers, fetchServers } = useServersStore()
  const { t, i18n } = useTranslation()
  
  const [metrics, setMetrics] = useState<ServerMetrics | null>(null)
  const [history, setHistory] = useState<HistoryResponse | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [isHistoryLoading, setIsHistoryLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [period, setPeriod] = useRememberedState('server-details.period', '1h')
  
  const [powerAction, setPowerAction] = useState<'reboot' | 'shutdown' | null>(null)
  const [isPowerActionLoading, setIsPowerActionLoading] = useState(false)
  const [powerActionError, setPowerActionError] = useState<string | null>(null)
  
  const cacheKey = serverId ? createServerCacheKey(serverId, 'metrics_v2') : ''
  const { isCached, cachedAt, saveToCache, loadFromCache, setIsCached, setCachedAt } = useCachedData<MetricsCacheData>(cacheKey)

  // Refs to avoid stale closures without adding state to useCallback deps
  const metricsRef = useRef(metrics)
  const historyRef = useRef(history)
  metricsRef.current = metrics
  historyRef.current = history
  const coresExpandedRef = useRef(false)
  const lastHistoryFetchRef = useRef<{ period: string; at: number } | null>(null)

  const liveValues = useSettingsStore(state => state.liveValues)
  const cpuDisplay = useChartDisplay('cpu')
  const memoryDisplay = useChartDisplay('memory')
  const networkDisplay = useChartDisplay('network')
  const loadDisplay = useChartDisplay('load')
  
  const server = servers.find(s => s.id === Number(serverId))
  const execAllowed = nodeAllows(server, 'exec', 'write')
  const nodeSilent = Boolean(metrics?.node_silent_since)
  // Свежий ответ опрашиваемой ноды говорит о статусе точнее, чем список серверов:
  // тот читается один раз при открытии и к возвращению ноды уже устарел.
  // Отключённый сервер панель не опрашивает — за него отвечает только список
  const answersNow = Boolean(metrics) && !isCached && server?.is_active !== false
  const nodeStatus = error || nodeSilent ? 'offline' : answersNow ? 'online' : (server?.status || 'online')
  
  const handleFetchError = useCallback((err: unknown) => {
    const cached = loadFromCache()
    if (cached && cached.metrics) {
      setMetrics(cached.metrics)
      setHistory(cached.history)
      setError(null)
    } else {
      const error = err as { response?: { status: number; data?: { detail?: string } } }
      const errorCode = error.response?.status
      const detail = error.response?.data?.detail
      
      if (errorCode === 504) {
        setError(t('server_details.connection_timeout'))
      } else if (errorCode === 502) {
        setError(detail || t('server_details.connection_refused'))
      } else if (errorCode === 401 || errorCode === 403) {
        setError(t('server_details.auth_failed'))
      } else {
        setError(detail || t('server_details.fetch_failed'))
      }
    }
  }, [loadFromCache, t])
  
  // Матрица ядер запрашивается только пока раскрыт аккордеон «История по ядрам»
  const loadHistory = useCallback(async (): Promise<HistoryResponse> => {
    const includePerCpu = coresExpandedRef.current && PER_CPU_PERIODS.includes(period)
    const res = await proxyApi.getHistory(Number(serverId), { period, include_per_cpu: includePerCpu })
    lastHistoryFetchRef.current = { period, at: Date.now() }
    return res.data
  }, [serverId, period])

  const historyIsFresh = useCallback(() => {
    const last = lastHistoryFetchRef.current
    if (last === null || last.period !== period) return false
    const needsPerCpu = coresExpandedRef.current && PER_CPU_PERIODS.includes(period) && historyRef.current?.per_cpu === undefined
    if (needsPerCpu) return false
    return Date.now() - last.at < HISTORY_REFRESH_SEC[period] * 1000
  }, [period])

  const fetchLiveData = useCallback(async (historyOnly = false, useCached = false, forceHistory = false) => {
    if (!serverId) return

    try {
      if (historyOnly) {
        setIsHistoryLoading(true)
        const historyData = await loadHistory()
        setHistory(historyData)
        setIsHistoryLoading(false)

        if (metricsRef.current) {
          saveToCache({ metrics: metricsRef.current, history: withoutPerCpu(historyData) })
        }
        return
      }

      const refreshHistory = forceHistory || !historyIsFresh()
      // Средние за интервал есть только в снапшоте коллектора: живой запрос
      // к ноде отдаёт последнюю секунду без блока window
      const [metricsRes, historyData] = await Promise.all([
        useCached || liveValues === 'average'
          ? proxyApi.getMetrics(Number(serverId))
          : proxyApi.getLiveMetrics(Number(serverId)),
        refreshHistory ? loadHistory() : Promise.resolve(historyRef.current),
      ])

      const metricsData = viewMetrics(metricsRes.data, liveValues)

      setMetrics(metricsData)
      setHistory(historyData)
      setError(null)
      setIsCached(false)
      setCachedAt(null)
      // Сериализовать сотни точек в localStorage на каждом тике незачем —
      // кэш обновляется вместе с историей, метрики в нём отстают не больше её бакета
      if (refreshHistory) {
        saveToCache({ metrics: metricsData, history: historyData ? withoutPerCpu(historyData) : null })
      }
    } catch (err: unknown) {
      handleFetchError(err)
      setIsHistoryLoading(false)
    } finally {
      setIsLoading(false)
    }
  }, [serverId, liveValues, loadHistory, historyIsFresh, saveToCache, handleFetchError, setIsCached, setCachedAt])

  const fetchCachedData = useCallback(async () => {
    if (!serverId) return

    try {
      const metricsRes = await proxyApi.getMetrics(Number(serverId))
      const metricsData = viewMetrics(metricsRes.data, liveValues)
      setMetrics(metricsData)
      setError(null)
      setIsCached(false)
      setCachedAt(null)
      saveToCache({ metrics: metricsData, history: historyRef.current ? withoutPerCpu(historyRef.current) : null })
    } catch (err: unknown) {
      handleFetchError(err)
    }
  }, [serverId, saveToCache, handleFetchError, setIsCached, setCachedAt])

  const handleCoresExpanded = useCallback((expanded: boolean) => {
    coresExpandedRef.current = expanded
    if (expanded && historyRef.current?.per_cpu === undefined) {
      fetchLiveData(true)
    }
  }, [fetchLiveData])
  
  useEffect(() => {
    fetchServers()
    fetchLiveData(false, true)
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fetchServers])
  
  const initialLoadDone = useRef(false)
  useEffect(() => {
    if (!initialLoadDone.current) {
      initialLoadDone.current = true
      return
    }
    fetchLiveData(true)
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [period])
  
  // Окно истории зависит от того, молчит ли нода: на длинных периодах история
  // перечитывается раз в минуты, и без этого графики отставали бы от плашки
  const historySilentRef = useRef<boolean | null>(null)
  useEffect(() => {
    if (!metrics) return
    const linkChanged = historySilentRef.current !== null && historySilentRef.current !== nodeSilent
    historySilentRef.current = nodeSilent
    if (linkChanged) fetchLiveData(true)
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [nodeSilent, metrics === null])

  // Smart refresh: live metrics when page visible, cached when hidden
  const { isPageVisible } = useSmartRefresh(
    async () => {
      setIsRefreshing(true)
      await fetchLiveData()
      setIsRefreshing(false)
    },
    fetchCachedData,
    { immediate: false }
  )
  
  const handleManualRefresh = async () => {
    setIsRefreshing(true)
    await fetchLiveData(false, false, true) // Always use live data for manual refresh
    setIsRefreshing(false)
  }
  
  const handlePowerAction = async () => {
    if (!serverId || !powerAction || !execAllowed) return
    
    setIsPowerActionLoading(true)
    setPowerActionError(null)
    
    try {
      const command = powerAction === 'reboot' ? 'reboot' : 'poweroff'
      await proxyApi.executeCommand(Number(serverId), command, 30, 'sh')
      toast.success(powerAction === 'reboot' ? t('server_details.reboot_initiated') : t('server_details.shutdown_initiated'))
      setPowerAction(null)
    } catch (err: unknown) {
      const error = err as { response?: { data?: { detail?: string } } }
      const msg = error.response?.data?.detail || t('server_details.power_action_failed')
      toast.error(msg)
      setPowerActionError(msg)
    } finally {
      setIsPowerActionLoading(false)
    }
  }
  
  // Memoized chart data - must be before any conditional returns to follow React hooks rules.
  // null остаётся null: простой ноды на графике — разрыв, а не нулевая линия
  const points = history?.data ?? EMPTY_POINTS
  const chartPeriod = chartPeriodOf(history, period)
  const historyGaps = history?.gaps ?? NO_GAPS

  // Steal — отдельной линией, только когда нода его считает: иначе в легенде
  // висел бы пустой ряд
  const cpuSeries = useMemo(() => {
    const series = [{
      name: t('server_details.cpu_series'),
      data: points.map(h => ({ timestamp: h.timestamp, value: h.cpu_usage, peak: h.max_cpu })),
      color: METRIC_COLORS.cpu,
    }]
    if (points.some(h => h.cpu_steal !== null)) {
      series.push({
        name: t('server_details.steal_series'),
        data: points.map(h => ({ timestamp: h.timestamp, value: h.cpu_steal, peak: null })),
        color: METRIC_COLORS.steal,
      })
    }
    return series
  }, [points, t])

  const memoryHistory = useMemo(() =>
    points.map(h => ({ timestamp: h.timestamp, value: memoryPercentOf(h), peak: h.max_memory_percent })),
    [points]
  )

  const loadAvgHistory = useMemo(() =>
    points.map(h => ({ timestamp: h.timestamp, value: h.load_avg_1, peak: h.max_load })),
    [points]
  )

  const networkHistory = useMemo(() => [
    {
      name: t('common.download'),
      data: points.map(h => ({
        timestamp: h.timestamp,
        value: h.net_rx_bytes_per_sec,
        peak: h.max_net_rx_bytes_per_sec,
      })),
      color: NETWORK_COLORS.download,
    },
    {
      name: t('common.upload'),
      data: points.map(h => ({
        timestamp: h.timestamp,
        value: h.net_tx_bytes_per_sec,
        peak: h.max_net_tx_bytes_per_sec,
      })),
      color: NETWORK_COLORS.upload,
    },
  ], [points, t])
  
  // Memoized localized bits formatter
  const bitsFormatter = useMemo(() => createBitsFormatter(t), [t])

  const publicAddresses = useMemo(() => publicAddressesOf(metrics), [metrics])
  
  if (isLoading) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
        {/* Header skeleton */}
        <div className="flex items-center gap-4 mb-6">
          <div className="p-2.5">
            <ArrowLeft className="w-5 h-5 text-dark-500" />
          </div>
          <div className="flex-1 space-y-2">
            <div className="h-6 w-40 bg-dark-700/50 rounded-lg animate-pulse" />
            <div className="h-4 w-56 bg-dark-700/30 rounded-lg animate-pulse" />
          </div>
        </div>
        {/* Metric cards skeleton */}
        <div className="grid grid-cols-2 md:grid-cols-4 gap-4 mb-6">
          {Array.from({ length: 4 }).map((_, i) => (
            <MetricCardSkeleton key={i} />
          ))}
        </div>
        {/* Charts skeleton */}
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-6">
          <ChartSkeleton />
          <ChartSkeleton />
        </div>
      </motion.div>
    )
  }
  
  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
    >
      {/* Header */}
      <motion.div 
        className="flex items-center gap-4 mb-6"
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.4 }}
      >
        <Tooltip label={t('common.back')}>
          <motion.button
            onClick={() => navigate(`/${uid}`)}
            className="p-2.5 hover:bg-dark-800 rounded-xl text-dark-400 hover:text-dark-200 transition-all"
            whileHover={{ scale: 1.05, x: -2 }}
            whileTap={{ scale: 0.95 }}
          >
            <ArrowLeft className="w-5 h-5" />
          </motion.button>
        </Tooltip>
        <div className="flex-1">
          <div className="flex items-center gap-3">
            <motion.h1 
              className="text-2xl font-bold text-dark-50"
              initial={{ opacity: 0, x: -10 }}
              animate={{ opacity: 1, x: 0 }}
            >
              {server?.name || t('common.server')}
            </motion.h1>
            <StatusBadge status={nodeStatus} />
            <FAQIcon screen="PAGE_SERVER_DETAILS" />
          </div>
          {metrics && (
            <motion.p 
              className="text-dark-400 mt-1 flex items-center gap-2"
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              transition={{ delay: 0.2 }}
            >
              <Globe className="w-3.5 h-3.5" />
              {metrics.system.hostname} • {metrics.system.os}
            </motion.p>
          )}
        </div>
        
        <motion.div 
          className="flex items-center gap-3"
          initial={{ opacity: 0, x: 20 }}
          animate={{ opacity: 1, x: 0 }}
          transition={{ delay: 0.3 }}
        >
          <motion.div 
            className="text-xs text-dark-500 hidden sm:flex items-center gap-1.5 bg-dark-800/40 px-3 py-2 rounded-lg"
            animate={{ opacity: [0.5, 1, 0.5] }}
            transition={{ duration: 2, repeat: Infinity }}
          >
            {isPageVisible ? (
              <>
                <Zap className="w-3.5 h-3.5 text-accent-500" />
                <span className="text-accent-400">{t('common.live')}</span>
              </>
            ) : (
              <>
                <Database className="w-3.5 h-3.5 text-dark-500" />
                <span>{t('common.background')}</span>
              </>
            )}
          </motion.div>
          <Tooltip label={t('common.refresh_data')}>
            <motion.button
              onClick={handleManualRefresh}
              className="btn btn-secondary"
              whileHover={{ scale: 1.02 }}
              whileTap={{ scale: 0.98 }}
            >
              <motion.div
                animate={isRefreshing ? { rotate: 360 } : {}}
                transition={{ duration: 1, repeat: isRefreshing ? Infinity : 0, ease: 'linear' }}
              >
                <RefreshCw className="w-4 h-4" />
              </motion.div>
            </motion.button>
          </Tooltip>

          {/* Power control buttons — идут через терминал ноды, поэтому тот же домен */}
          <Tooltip label={execAllowed ? t('server_details.reboot') : t('node_caps.exec_blocked')}>
            <motion.button
              onClick={() => setPowerAction('reboot')}
              disabled={!execAllowed}
              className={`btn btn-secondary ${execAllowed ? '' : 'opacity-40 cursor-not-allowed'}`}
              whileHover={{ scale: execAllowed ? 1.02 : 1 }}
              whileTap={{ scale: execAllowed ? 0.98 : 1 }}
            >
              <RotateCcw className="w-4 h-4" />
            </motion.button>
          </Tooltip>
          <Tooltip label={execAllowed ? t('server_details.shutdown') : t('node_caps.exec_blocked')}>
            <motion.button
              onClick={() => setPowerAction('shutdown')}
              disabled={!execAllowed}
              className={`btn btn-secondary text-danger hover:bg-danger/10 ${execAllowed ? '' : 'opacity-40 cursor-not-allowed'}`}
              whileHover={{ scale: execAllowed ? 1.02 : 1 }}
              whileTap={{ scale: execAllowed ? 0.98 : 1 }}
            >
              <Power className="w-4 h-4" />
            </motion.button>
          </Tooltip>
          
          <Link to={`/${uid}/server/${serverId}/traffic`}>
            <motion.div
              className="btn btn-secondary"
              whileHover={{ scale: 1.02 }}
              whileTap={{ scale: 0.98 }}
            >
              <Network className="w-4 h-4" />
              {t('server_details.traffic')}
            </motion.div>
          </Link>
          <Link to={`/${uid}/server/${serverId}/dnat`}>
            <motion.div
              className="btn btn-secondary"
              whileHover={{ scale: 1.02 }}
              whileTap={{ scale: 0.98 }}
            >
              <Route className="w-4 h-4" />
              {t('dnat.title')}
            </motion.div>
          </Link>
          <Link to={`/${uid}/server/${serverId}/source-pool`}>
            <motion.div
              className="btn btn-secondary"
              whileHover={{ scale: 1.02 }}
              whileTap={{ scale: 0.98 }}
            >
              <Shuffle className="w-4 h-4" />
              {t('server_details.source_pool')}
            </motion.div>
          </Link>
          <Link to={`/${uid}/server/${serverId}/gre`}>
            <motion.div
              className="btn btn-secondary"
              whileHover={{ scale: 1.02 }}
              whileTap={{ scale: 0.98 }}
            >
              <Waypoints className="w-4 h-4" />
              {t('server_details.gre')}
            </motion.div>
          </Link>
          <Link to={`/${uid}/server/${serverId}/haproxy`}>
            <motion.div
              className="btn btn-primary"
              whileHover={{ scale: 1.02 }}
              whileTap={{ scale: 0.98 }}
            >
              <Settings className="w-4 h-4" />
              {t('haproxy.server_settings')}
              <ChevronRight className="w-4 h-4" />
            </motion.div>
          </Link>
        </motion.div>
      </motion.div>
      
      <AnimatePresence mode="wait">
        {error ? (
          <motion.div 
            className="card text-center py-16"
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.95 }}
            key="error"
          >
            <motion.div
              animate={{ y: [0, -5, 0] }}
              transition={{ duration: 2, repeat: Infinity }}
            >
              <Server className="w-16 h-16 text-danger/50 mx-auto mb-4" />
            </motion.div>
            <h2 className="text-xl font-semibold text-dark-200 mb-2">{t('server_details.server_unavailable')}</h2>
            <p className="text-danger mb-4">{error}</p>
            
            {server?.error_code && (
              <div className="inline-flex items-center gap-2 px-3 py-1.5 bg-dark-800 rounded-lg text-sm mb-3">
                <span className="text-dark-400">{t('server_details.error_code')}:</span>
                <span className="font-mono text-dark-200">{server.error_code}</span>
              </div>
            )}
            
            {server?.last_seen && (
              <p className="text-dark-500 text-sm">
                {t('server_details.last_online')}: {formatTimeAgo(server.last_seen)}
              </p>
            )}
          </motion.div>
        ) : metrics && (
          <motion.div key="content" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}>
            {/* Cached data indicator */}
            <AnimatePresence>
              {isCached && (
                <CachedDataBanner cachedAt={cachedAt} />
              )}
            </AnimatePresence>

            {metrics.node_silent_since && (
              <SilentNodeBanner>
                {t('node_silent.last_data', { time: formatMoment(metrics.node_silent_since, i18n.language) })}
              </SilentNodeBanner>
            )}

            {metrics.reserve_link && <ReserveLinkBanner link={metrics.reserve_link} />}

            <NumaMemoryWarning nodes={metrics.memory.numa_nodes} />

            {/* Metric cards */}
            <motion.div 
              className="grid grid-cols-2 md:grid-cols-4 gap-4 mb-6"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4 }}
            >
              <MetricCard
                icon={<Cpu className="w-5 h-5" />}
                label={t('common.cpu')}
                value={metrics.cpu.usage_percent}
                subtext={`${metrics.cpu.cores_physical}/${metrics.cpu.cores_logical} cores`}
                showCores={metrics.cpu.per_cpu_percent && metrics.cpu.per_cpu_percent.length > 0}
                perCpuPercent={metrics.cpu.per_cpu_percent}
                className={metrics.cpu.per_cpu_percent && metrics.cpu.per_cpu_percent.length > 8 ? 'col-span-2' : ''}
                delay={0}
              />
              
              <MetricCard
                icon={<MemoryStick className="w-5 h-5" />}
                label={t('common.memory')}
                value={metrics.memory.ram.percent}
                subtext={`${formatBytes(metrics.memory.ram.used)} / ${formatBytes(metrics.memory.ram.total)}`}
                delay={0.1}
              />
              
              <MetricCard
                icon={<HardDrive className="w-5 h-5" />}
                label={t('common.disk')}
                value={metrics.disk.partitions[0]?.percent || 0}
                subtext={`${formatBytes(metrics.disk.partitions[0]?.used || 0)} / ${formatBytes(metrics.disk.partitions[0]?.total || 0)}`}
                delay={0.2}
              />
              
              <motion.div 
                className="card"
                initial={{ opacity: 0, y: 20 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ delay: 0.3 }}
              >
                <div className="flex items-center gap-2 mb-3">
                  <Clock className="w-5 h-5 text-accent-500" />
                  <span className="text-base text-dark-400">{t('common.uptime')}</span>
                </div>
                <motion.div
                  className="text-4xl font-bold font-mono text-dark-100"
                  initial={{ scale: 0.9 }}
                  animate={{ scale: 1 }}
                  transition={{ delay: 0.4, type: 'spring' }}
                >
                  {formatUptime(metrics.system.uptime_seconds)}
                </motion.div>
                <Tooltip label={t('server_card.load_avg_tooltip', { cores: metrics.cpu.cores_logical })}>
                <p className="text-sm mt-2 flex items-center gap-2 font-medium font-mono">
                  <Activity className="w-4 h-4 text-dark-400" />
                  <span className="text-dark-400">LA:</span>
                  <span className={getLoadAvgColor(metrics.cpu.load_avg_1, metrics.cpu.cores_logical)}>{metrics.cpu.load_avg_1.toFixed(2)}</span>
                  <span className="text-dark-500">/</span>
                  <span className={getLoadAvgColor(metrics.cpu.load_avg_5, metrics.cpu.cores_logical)}>{metrics.cpu.load_avg_5.toFixed(2)}</span>
                  <span className="text-dark-500">/</span>
                  <span className={getLoadAvgColor(metrics.cpu.load_avg_15, metrics.cpu.cores_logical)}>{metrics.cpu.load_avg_15.toFixed(2)}</span>
                </p>
                </Tooltip>
                <p className="text-sm text-dark-400 mt-1 flex items-center gap-2 font-medium">
                  <Layers className="w-4 h-4" />
                  {metrics.processes.total} proc • TCP: {metrics.system.connections_detailed?.tcp.total ?? metrics.system.connections.established} • UDP: {metrics.system.connections_detailed?.udp.total ?? 0}
                </p>
              </motion.div>
            </motion.div>
            
            {/* Charts section */}
            <motion.div 
              className="flex items-center justify-between mb-6"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4 }}
            >
              <h2 className="text-lg font-semibold text-dark-100 flex items-center gap-2">
                <Zap className="w-5 h-5 text-accent-500" />
                {t('server_details.performance_history')}
              </h2>
              <PeriodSelector value={period} onChange={setPeriod} />
            </motion.div>

            {history?.frozen_at && <FrozenHistoryNote history={history} className="-mt-3 mb-4" />}

            <motion.div 
              className="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-6"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4 }}
            >
              <div className="space-y-3">
                <ChartCard
                  icon={<Cpu className="w-4 h-4 text-accent-500" />}
                  title={t('server_details.cpu_usage')}
                  isLoading={isHistoryLoading}
                >
                  <MultiLineChart
                    series={cpuSeries}
                    height={200}
                    unit="%"
                    yMin={0}
                    yMax={100}
                    period={chartPeriod}
                    gaps={historyGaps}
                    display={cpuDisplay}
                  />
                </ChartCard>

                {/* Per-CPU cores history (collapsible) */}
                {PER_CPU_PERIODS.includes(period) && (
                  <CollapsibleChartSection
                    icon={<Cpu className="w-4 h-4 text-accent-500" />}
                    title={t('cpu_chart.cores_history')}
                    subtitle={`(${history?.per_cpu?.cores.length ?? metrics.cpu.cores_logical} ${t('cpu_chart.cores')})`}
                    isLoading={isHistoryLoading}
                    onExpandedChange={handleCoresExpanded}
                  >
                    <CpuCoresHeatmap
                      perCpu={history?.per_cpu ?? null}
                      period={period}
                      isLoading={isHistoryLoading}
                    />
                  </CollapsibleChartSection>
                )}
              </div>
              
              <ChartCard
                icon={<MemoryStick className="w-4 h-4 text-accent-500" />}
                title={t('server_details.memory_usage')}
                isLoading={isHistoryLoading}
              >
                <MetricChart
                  data={memoryHistory}
                  color={METRIC_COLORS.memory}
                  unit="%"
                  min={0}
                  max={100}
                  period={chartPeriod}
                  gaps={historyGaps}
                  display={memoryDisplay}
                />
              </ChartCard>
            </motion.div>
            
            <motion.div
              className="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-6"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4 }}
            >
              <ChartCard
                icon={<Network className="w-4 h-4 text-accent-500" />}
                title={t('server_details.network_traffic')}
                isLoading={isHistoryLoading}
              >
                <MultiLineChart
                  series={networkHistory}
                  formatValue={bitsFormatter}
                  height={250}
                  period={chartPeriod}
                  gaps={historyGaps}
                  display={networkDisplay}
                />
              </ChartCard>

              <ChartCard
                icon={<Activity className="w-4 h-4 text-accent-500" />}
                title={t('server_details.load_average')}
                isLoading={isHistoryLoading}
              >
                <MetricChart
                  data={loadAvgHistory}
                  color={METRIC_COLORS.load}
                  min={0}
                  period={chartPeriod}
                  gaps={historyGaps}
                  display={loadDisplay}
                />
              </ChartCard>
            </motion.div>
            
            {/* Bottom section */}
            <motion.div 
              className="grid grid-cols-1 lg:grid-cols-2 gap-6"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4 }}
            >
              <div className="card">
                <h3 className="font-semibold text-dark-100 mb-4 flex items-center gap-2">
                  <Activity className="w-4 h-4 text-accent-500" />
                  {t('server_details.processes')}
                </h3>
                <ProcessTable 
                  processes={[...metrics.processes.top_by_cpu, ...metrics.processes.top_by_memory]
                    .filter((proc, index, self) => 
                      index === self.findIndex(p => p.pid === proc.pid)
                    )
                  } 
                />
              </div>
              
              <div className="card">
                <h3 className="font-semibold text-dark-100 mb-4 flex items-center gap-2">
                  <Server className="w-4 h-4 text-accent-500" />
                  {t('server_details.system_info')}
                </h3>
                <div className="space-y-3 text-sm">
                  <InfoRow label={t('server_details.hostname')} value={metrics.system.hostname} mono />
                  <InfoRow label={t('server_details.os')} value={metrics.system.os} />
                  <InfoRow label={t('server_details.kernel')} value={metrics.system.kernel} mono />
                  <InfoRow label={t('server_details.architecture')} value={metrics.system.architecture} />
                  <InfoRow label={t('server_details.cpu_model')} value={metrics.cpu.model} />
                  <Tooltip label={t('server_card.load_avg_tooltip', { cores: metrics.cpu.cores_logical })}>
                  <motion.div
                    className="flex justify-between items-start gap-4"
                    initial={{ opacity: 0, x: -10 }}
                    animate={{ opacity: 1, x: 0 }}
                    transition={{ duration: 0.3 }}
                  >
                    <span className="text-dark-400 flex-shrink-0">{t('server_details.load_average')}</span>
                    <span className="font-mono text-right">
                      <span className={getLoadAvgColor(metrics.cpu.load_avg_1, metrics.cpu.cores_logical)}>{metrics.cpu.load_avg_1.toFixed(2)}</span>
                      <span className="text-dark-500"> / </span>
                      <span className={getLoadAvgColor(metrics.cpu.load_avg_5, metrics.cpu.cores_logical)}>{metrics.cpu.load_avg_5.toFixed(2)}</span>
                      <span className="text-dark-500"> / </span>
                      <span className={getLoadAvgColor(metrics.cpu.load_avg_15, metrics.cpu.cores_logical)}>{metrics.cpu.load_avg_15.toFixed(2)}</span>
                    </span>
                  </motion.div>
                  </Tooltip>
                  {metrics.timezone && (
                    <InfoRow 
                      label={t('server_details.timezone')} 
                      value={`${metrics.timezone.name} (${metrics.timezone.offset})`}
                    />
                  )}
                  {metrics.system.connections_detailed ? (
                    <>
                      <InfoRow 
                        label={t('server_details.tcp_connections')} 
                        value={`${metrics.system.connections_detailed.tcp.total} total (${metrics.system.connections_detailed.tcp.established} est)`}
                      />
                      <InfoRow 
                        label={t('server_details.tcp_states')} 
                        value={`${metrics.system.connections_detailed.tcp.listen} listen / ${metrics.system.connections_detailed.tcp.time_wait} tw / ${metrics.system.connections_detailed.tcp.close_wait} cw`}
                      />
                      <InfoRow 
                        label={t('server_details.udp_sockets')} 
                        value={`${metrics.system.connections_detailed.udp.total}`}
                      />
                    </>
                  ) : (
                    <InfoRow 
                      label={t('server_details.connections')} 
                      value={`${metrics.system.connections.established} est / ${metrics.system.connections.listen} listen`} 
                    />
                  )}
                </div>
              </div>
            </motion.div>
            
            {/* Лимит полосы (tc на ноде) */}
            <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4 }} className="mt-6">
              <BandwidthLimitCard serverId={Number(serverId)} server={server} nodeSilent={nodeSilent} />
            </motion.div>

            {/* Дополнительные IP-адреса интерфейсов (транзакция с авто-откатом на ноде) */}
            <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4 }} className="mt-6">
              <NetworkAddressesCard
                serverId={Number(serverId)}
                server={server}
                nodeSilent={nodeSilent}
                publicAddresses={publicAddresses}
              />
            </motion.div>

            {/* Доступы хостера: разведка и вырезание (агенты, cloud-init, чужие ключи, репо) */}
            <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4 }} className="mt-6">
              <HosterAccessCard serverId={Number(serverId)} server={server} nodeSilent={nodeSilent} />
            </motion.div>

            {/* Terminal section */}
            <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4 }} className="mt-6">
              {execAllowed
                ? <Terminal serverId={Number(serverId)} />
                : <NodeRestrictedNotice server={server} compact />}
            </motion.div>
          </motion.div>
        )}
      </AnimatePresence>
      
      {/* Power action confirmation modal */}
      <AnimatePresence>
        {powerAction && (
          <motion.div
            className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-sm"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            onClick={() => !isPowerActionLoading && setPowerAction(null)}
          >
            <motion.div
              className="bg-dark-800 rounded-2xl p-6 max-w-md w-full mx-4 border border-dark-700"
              initial={{ scale: 0.9, opacity: 0 }}
              animate={{ scale: 1, opacity: 1 }}
              exit={{ scale: 0.9, opacity: 0 }}
              onClick={(e) => e.stopPropagation()}
            >
              <div className="flex items-center gap-3 mb-4">
                <div className={`p-2 rounded-xl ${powerAction === 'shutdown' ? 'bg-danger/20' : 'bg-warning/20'}`}>
                  <AlertTriangle className={`w-6 h-6 ${powerAction === 'shutdown' ? 'text-danger' : 'text-warning'}`} />
                </div>
                <h3 className="text-lg font-semibold text-dark-100">
                  {powerAction === 'reboot' ? t('server_details.reboot') : t('server_details.shutdown')}
                </h3>
              </div>
              
              <p className="text-dark-300 mb-6">
                {powerAction === 'reboot' 
                  ? t('server_details.confirm_reboot')
                  : t('server_details.confirm_shutdown')
                }
              </p>
              
              {powerActionError && (
                <div className="mb-4 p-3 bg-danger/10 border border-danger/30 rounded-lg text-danger text-sm">
                  {powerActionError}
                </div>
              )}
              
              <div className="flex justify-end gap-3">
                <motion.button
                  className="btn btn-secondary"
                  onClick={() => setPowerAction(null)}
                  disabled={isPowerActionLoading}
                  whileHover={{ scale: 1.02 }}
                  whileTap={{ scale: 0.98 }}
                >
                  {t('common.cancel')}
                </motion.button>
                <motion.button
                  className={`btn ${powerAction === 'shutdown' ? 'bg-danger hover:bg-danger/80' : 'bg-warning hover:bg-warning/80'} text-white`}
                  onClick={handlePowerAction}
                  disabled={isPowerActionLoading}
                  whileHover={{ scale: 1.02 }}
                  whileTap={{ scale: 0.98 }}
                >
                  {isPowerActionLoading ? (
                    <motion.div
                      animate={{ rotate: 360 }}
                      transition={{ duration: 1, repeat: Infinity, ease: 'linear' }}
                    >
                      <RefreshCw className="w-4 h-4" />
                    </motion.div>
                  ) : powerAction === 'reboot' ? (
                    <>
                      <RotateCcw className="w-4 h-4" />
                      {t('server_details.reboot')}
                    </>
                  ) : (
                    <>
                      <Power className="w-4 h-4" />
                      {t('server_details.shutdown')}
                    </>
                  )}
                </motion.button>
              </div>
            </motion.div>
          </motion.div>
        )}
      </AnimatePresence>
    </motion.div>
  )
}

interface MetricCardProps {
  icon: React.ReactNode
  label: string
  value: number
  subtext: string
  delay: number
  showCores?: boolean
  perCpuPercent?: number[]
  className?: string
}

function MetricCard({ icon, label, value, subtext, delay, showCores, perCpuPercent, className = '' }: MetricCardProps) {
  return (
    <motion.div
      className={`card ${className}`}
      initial={{ opacity: 0, y: 20 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ delay }}
    >
      <div className="flex items-center gap-2 mb-3">
        <span className="text-accent-500">{icon}</span>
        <span className="text-base text-dark-400">{label}</span>
      </div>
      <motion.div 
        className={`text-4xl font-bold font-mono ${getLoadColor(value)}`}
        initial={{ scale: 0.9 }}
        animate={{ scale: 1 }}
        transition={{ delay: delay + 0.1, type: 'spring' }}
      >
        {formatPercent(value)}
      </motion.div>
      <ProgressBar value={value} size="md" className="mt-3" animated />
      <p className="text-sm text-dark-400 mt-3 font-medium">{subtext}</p>
      
      {showCores && perCpuPercent && (
        <div className="mt-4 pt-4 border-t border-dark-700/50">
          <CpuCoresChart perCpuPercent={perCpuPercent} />
        </div>
      )}
    </motion.div>
  )
}

interface ChartCardProps {
  icon: React.ReactNode
  title: string
  isLoading: boolean
  className?: string
  children: React.ReactNode
}

function ChartCard({ icon, title, isLoading, className = '', children }: ChartCardProps) {
  return (
    <motion.div 
      className={`card relative transition-opacity duration-200 ${isLoading ? 'opacity-60' : ''} ${className}`}
      whileHover={{ scale: 1.01 }}
      transition={{ duration: 0.2 }}
    >
      <h3 className="font-semibold text-dark-100 mb-4 flex items-center gap-2">
        {icon}
        {title}
      </h3>
      {children}
      <ChartLoadingOverlay visible={isLoading} className="rounded-2xl" />
    </motion.div>
  )
}

interface InfoRowProps {
  label: string
  value: string
  mono?: boolean
}

function InfoRow({ label, value, mono }: InfoRowProps) {
  return (
    <motion.div 
      className="flex justify-between items-start gap-4"
      initial={{ opacity: 0, x: -10 }}
      animate={{ opacity: 1, x: 0 }}
      transition={{ duration: 0.3 }}
    >
      <span className="text-dark-400 flex-shrink-0">{label}</span>
      <span className={`text-dark-200 text-right break-words ${mono ? 'font-mono' : ''}`}>
        {value}
      </span>
    </motion.div>
  )
}
