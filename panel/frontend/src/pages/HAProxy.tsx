import { useState, useEffect, useRef, FormEvent, useMemo, useCallback } from 'react'
import { useParams, useNavigate, Link } from 'react-router-dom'
import { motion, AnimatePresence } from 'framer-motion'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import {
  ArrowLeft,
  Shield,
  Plus,
  Trash2,
  RefreshCw,
  CheckCircle2,
  XCircle,
  AlertTriangle,
  Lock,
  Globe,
  Loader2,
  X,
  Activity,
  Zap,
  Play,
  Square,
  Upload,
  FileKey,
  Shuffle,
  Flame,
  ChevronDown,
  ChevronUp,
  Copy,
  FileText,
  Code,
} from 'lucide-react'
import { proxyApi, HAProxyRule, HAProxyStatus, HAProxyLiveStats, HAProxyStatRow, HAProxyIpOwners, Certificate, FirewallRule, haproxyProfilesApi, portUsageApi, PortRange } from '../api/client'
import { useServersStore } from '../stores/serversStore'
import NodeRestrictedNotice from '../components/servers/NodeRestrictedNotice'
import SilentNodeBanner from '../components/servers/SilentNodeBanner'
import { NoSavedAnswerNote, SavedAnswerNote, formatMoment, isAnswerCopyMissing } from '../components/servers/SavedAnswerNote'
import { destBanRuleName } from '../utils/destBanGroup'
import { nodeAllows } from '../utils/nodeCapabilities'
import { formatBytes, formatUptime } from '../utils/format'
import { useAutoRefresh } from '../hooks/useAutoRefresh'
import { useModuleEnabled } from '../hooks/useModuleEnabled'
import { useOpenIds } from '../hooks/useOpenIds'
import { useCachedData, createServerCacheKey } from '../hooks/useCachedData'
import CachedDataBanner from '../components/ui/CachedDataBanner'
import { Tooltip } from '../components/ui/Tooltip'
import BackendLoss, { useAllWays } from '../components/loss/BackendLoss'
import { FAQIcon } from '../components/FAQ'
import { formatPortRanges, rangesCover } from '../utils/portConflicts'
import { findOwner, ownerLabel } from '../utils/nodeAddresses'
import { useAddressRole } from '../hooks/useAddressRole'

// Статусы show stat с суффиксами вида "UP 1/3" — сравниваем по префиксу
function statsStatusClass(status: string): string {
  const s = status.toUpperCase()
  if (s.startsWith('UP') || s === 'OPEN') return 'bg-success/10 text-success border-success/20'
  if (s.startsWith('DOWN')) return 'bg-danger/10 text-danger border-danger/20'
  if (s.startsWith('MAINT') || s.startsWith('DRAIN') || s.startsWith('NOLB')) return 'bg-warning/10 text-warning border-warning/20'
  return 'bg-dark-700/50 text-dark-400 border-dark-600/30'
}

// Запасную строку автоотключения нода называет `<основная>_rsv_<IPv4>`
const RESERVE_ROW_MARK = '_rsv_'
const reserveBadgeCls = 'ml-2 px-1.5 py-0.5 rounded text-2xs font-medium bg-accent-500/10 text-accent-400 border border-accent-500/20'

// Основная строка правила → запасной адрес, на который автоотключение её перевело
function reserveExits(servers: HAProxyStatRow[]): Map<string, string> {
  const exits = new Map<string, string>()
  for (const row of servers) {
    if (!row.reserve_exit) continue
    const suffix = `${RESERVE_ROW_MARK}${row.reserve_exit}`
    if (row.name.endsWith(suffix)) exits.set(row.name.slice(0, -suffix.length), row.reserve_exit)
  }
  return exits
}

// Строка, выведенная автоотключением; переведённая на запасной адрес называет его
function QuarantinedBadge({ movedTo }: { movedTo: string | undefined }) {
  const { t } = useTranslation()
  return (
    <Tooltip label={t('haproxy.stats_quarantined_hint')} maxWidth={280}>
      {movedTo ? (
        <span className={reserveBadgeCls}>{t('haproxy.stats_moved_badge', { ip: movedTo })}</span>
      ) : (
        <span className="ml-2 px-1.5 py-0.5 rounded text-2xs font-medium bg-warning/10 text-warning border border-warning/20">
          {t('haproxy.stats_quarantined_badge')}
        </span>
      )}
    </Tooltip>
  )
}

function StatsAddress({ addr, owner }: { addr: string; owner: string | undefined }) {
  return (
    <p className="text-xs text-dark-500">
      <span className="font-mono">{addr}</span>
      {owner && <span className="text-dark-300"> ({owner})</span>}
    </p>
  )
}

// У кнопок этой страницы нет своего вида для disabled: без приглушения отключённые
// при молчащей ноде выглядели бы рабочими
const SILENT_CONTENT_CLASS = '[&_button:disabled]:opacity-40 [&_button:disabled]:cursor-not-allowed'

export default function HAProxy() {
  const { uid, serverId } = useParams()
  const navigate = useNavigate()
  const { servers, fetchServers } = useServersStore()
  const { t, i18n } = useTranslation()
  const profilesEnabled = useModuleEnabled('haproxy-configs')

  const [status, setStatus] = useState<HAProxyStatus | null>(null)
  const [rules, setRules] = useState<HAProxyRule[]>([])
  const [certs, setCerts] = useState<string[]>([])
  const [certDetails, setCertDetails] = useState<Record<string, Certificate>>({})
  const [stats, setStats] = useState<HAProxyLiveStats | null>(null)
  // Нода не отвечает: на странице её последний сохранённый ответ, в саму ноду страница
  // не ходит и менять ничего не даёт
  const [nodeSilent, setNodeSilent] = useState(false)
  // Отложенное живое обновление стартует из замыкания прошлого рендера — признак ему нужен свежий
  const nodeSilentRef = useRef(false)
  const [panelCopyAt, setPanelCopyAt] = useState<string | null>(null)
  const waysByAddr = useAllWays(Number(serverId), stats !== null && !nodeSilent)
  // false после 404 от ноды — агент старой версии без эндпоинта /haproxy/stats
  const [statsSupported, setStatsSupported] = useState(true)
  
  const [isLoading, setIsLoading] = useState(true)
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [actionLoading, setActionLoading] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [reloadMenuOpen, setReloadMenuOpen] = useState(false)
  const reloadMenuRef = useRef<HTMLDivElement>(null)
  
  const lastLiveRefreshRef = useRef<number>(0)
  const lastStatsLiveRef = useRef<number>(0)

  // Cache for offline data
  interface HAProxyCacheData {
    status: HAProxyStatus | null
    rules: HAProxyRule[]
    certs: string[]
    certDetails: Record<string, Certificate>
    firewallRules: FirewallRule[]
    firewallActive: boolean
    stats?: HAProxyLiveStats | null
  }
  const cacheKey = serverId ? createServerCacheKey(serverId, 'haproxy') : ''
  const { isCached, cachedAt, saveToCache, loadFromCache, setIsCached, setCachedAt } = useCachedData<HAProxyCacheData>(cacheKey)
  
  
  // Certificate form states
  const [showCertForm, setShowCertForm] = useState<'generate' | 'upload' | null>(null)
  const [certForm, setCertForm] = useState({
    domain: '',
    email: '',
    cert_content: '',
    key_content: '',
  })
  const [certFormError, setCertFormError] = useState('')
  const [certErrorLog, setCertErrorLog] = useState<string | null>(null)
  const [certErrorExpanded, setCertErrorExpanded] = useState(false)
  
  // Certificate renewal states
  const [renewLog, setRenewLog] = useState<{ domain: string; success: boolean; message: string; log?: string } | null>(null)
  const [renewLogExpanded, setRenewLogExpanded] = useState(false)
  
  const { openIds: expandedCerts, toggle: toggleCertExpanded } = useOpenIds<string>('haproxy.open-certs')
  
  // Config editor states
  const [showConfigModal, setShowConfigModal] = useState(false)
  const [configContent, setConfigContent] = useState('')
  const [configPath, setConfigPath] = useState('')
  const [configLoading, setConfigLoading] = useState(false)
  const [configError, setConfigError] = useState<string | null>(null)
  const [configSavedAt, setConfigSavedAt] = useState<string | null>(null)
  const [configCopyMissing, setConfigCopyMissing] = useState(false)
  const [configModalMouseDownOnOverlay, setConfigModalMouseDownOnOverlay] = useState(false)
  
  // Firewall states
  const [firewallRules, setFirewallRules] = useState<FirewallRule[]>([])
  const [firewallActive, setFirewallActive] = useState(false)
  const [showFirewallForm, setShowFirewallForm] = useState(false)
  const [firewallForm, setFirewallForm] = useState({
    port: '',
    protocol: 'any' as 'tcp' | 'udp' | 'any',
    action: 'allow' as 'allow' | 'deny',
    from_ip: '',
    direction: 'in' as 'in' | 'out',
  })
  const [firewallFormError, setFirewallFormError] = useState('')
  const [firewallErrorLog, setFirewallErrorLog] = useState<string | null>(null)
  const [firewallErrorExpanded, setFirewallErrorExpanded] = useState(false)
  
  // Collapsed sections states
  const [collapsedSections, setCollapsedSections] = useState<{
    liveStats: boolean
    proxyRules: boolean
    sslCerts: boolean
    firewall: boolean
  }>({ liveStats: false, proxyRules: false, sslCerts: false, firewall: false })

  const toggleSection = (section: 'liveStats' | 'proxyRules' | 'sslCerts' | 'firewall') => {
    setCollapsedSections(prev => ({ ...prev, [section]: !prev[section] }))
  }
  
  const server = servers.find(s => s.id === Number(serverId))
  // Правила UFW живут под тем же префиксом /api/haproxy, но закрываются своим
  // доменом: балансировщик и файрвол разрешают по отдельности
  const haproxyReadable = nodeAllows(server, 'haproxy', 'read')
  const haproxyWritable = nodeAllows(server, 'haproxy', 'write')
  const firewallReadable = nodeAllows(server, 'firewall', 'read')
  // Команды HAProxy и сертификатов выполняет сама нода: молчащей их отдать некому
  const canCommandHaproxy = haproxyWritable && !nodeSilent

  // HAProxy config profile info
  const [profileInfo, setProfileInfo] = useState<{ name: string; id: number } | null>(null)

  useEffect(() => {
    if (!serverId) return
    haproxyProfilesApi.getAvailableServers().then(res => {
      const srv = res.data.find((s: { id: number }) => s.id === Number(serverId))
      if (srv?.active_profile_id) {
        haproxyProfilesApi.getProfile(srv.active_profile_id).then(pRes => {
          setProfileInfo({ name: pRes.data.name, id: pRes.data.id })
        }).catch(() => {})
      }
    }).catch(() => {})
  }, [serverId])

  // DNAT ловит порт раньше HAProxy — правило на этом порту соединений не получит
  const [dnatRanges, setDnatRanges] = useState<PortRange[]>([])
  useEffect(() => {
    if (!serverId) return
    portUsageApi.get(Number(serverId))
      .then(res => setDnatRanges(res.data[Number(serverId)]?.dnat_ranges ?? []))
      .catch(() => { /* предупреждение не критично */ })
  }, [serverId])

  const [ipOwners, setIpOwners] = useState<HAProxyIpOwners>({})
  const addressRole = useAddressRole()
  useEffect(() => {
    haproxyProfilesApi.getIpOwners()
      .then(res => setIpOwners(res.data))
      .catch(() => { /* без карты в таблице остаются голые адреса */ })
  }, [])

  // В show stat адрес сервера идёт с портом, в карте — без него
  const addrOwnerLabel = (addr: string) => ownerLabel(findOwner(ipOwners, addr.replace(/:\d+$/, '')), addressRole)

  // Memoized filtered firewall rules (IPv4 only)
  const filteredFirewallRules = useMemo(() => 
    firewallRules.filter(r => !r.ipv6),
    [firewallRules]
  )
  
  const markNodeSilent = useCallback((silent: boolean, copySavedAt: string | null = null) => {
    nodeSilentRef.current = silent
    setNodeSilent(silent)
    setPanelCopyAt(copySavedAt)
    // Открытое меню «Перезагрузить» осталось бы с пунктами, которые ничего не делают
    if (silent) setReloadMenuOpen(false)
  }, [])

  const applyCachedResponse = useCallback((data: { status?: HAProxyStatus; stats?: HAProxyLiveStats; rules?: { rules: HAProxyRule[] }; certs?: { certificates: Certificate[] }; firewall?: { rules: FirewallRule[]; active: boolean }; cached_at?: string; node_silent_since?: string }) => {
    const silentSince = data.node_silent_since
    markNodeSilent(Boolean(silentSince), silentSince ? data.cached_at ?? silentSince : null)
    setStatus(data.status || null)
    setRules(data.rules?.rules || [])
    setCerts((data.certs?.certificates || []).map(c => c.domain))
    setFirewallRules(data.firewall?.rules || [])
    setFirewallActive(data.firewall?.active || false)
    // Кэш панели (до 5 минут) не должен затирать свежие live-данные статистики
    if (data.stats && Date.now() - lastStatsLiveRef.current > 15000) {
      setStats(data.stats)
    }

    const details: Record<string, Certificate> = {}
    for (const cert of data.certs?.certificates || []) {
      details[cert.domain] = cert
    }
    setCertDetails(details)
    setError(null)
    setIsCached(false)
    setCachedAt(null)

    saveToCache({
      status: data.status || null,
      rules: data.rules?.rules || [],
      certs: (data.certs?.certificates || []).map(c => c.domain),
      certDetails: details,
      firewallRules: data.firewall?.rules || [],
      firewallActive: data.firewall?.active || false,
      stats: data.stats || null,
    })
  }, [markNodeSilent, saveToCache, setIsCached, setCachedAt])

  // Initial data load — single request from panel DB cache
  const fetchData = useCallback(async () => {
    if (!serverId) return
    setIsLoading(true)
    
    try {
      const { data } = await proxyApi.getHAProxyCached(Number(serverId))
      applyCachedResponse(data)
    } catch (err) {
      // «Копии нет» панель отвечает только за молчащую ноду: идти в неё за живыми данными бесполезно
      const copyMissing = isAnswerCopyMissing(err)
      markNodeSilent(copyMissing)
      const cached = loadFromCache()
      if (cached) {
        setStatus(cached.status)
        setRules(cached.rules)
        setCerts(cached.certs)
        setCertDetails(cached.certDetails)
        setFirewallRules(cached.firewallRules)
        setFirewallActive(cached.firewallActive)
        setStats(cached.stats ?? null)
        setError(null)
      } else {
        // Молчащая нода без копии — не сбой загрузки: страница скажет, что показать за неё нечего
        setError(copyMissing ? null : t('haproxy.failed_fetch'))
      }
    } finally {
      setIsLoading(false)
    }
  }, [serverId, applyCachedResponse, markNodeSilent, loadFromCache, t])

  // Auto-refresh — single request from panel DB cache (lightweight, no loader)
  // Skips if live data was fetched recently (within 35s) to prevent stale cache overwriting fresh data
  const refreshFromCache = useCallback(async () => {
    if (!serverId) return
    if (Date.now() - lastLiveRefreshRef.current < 35000) return
    try {
      const { data } = await proxyApi.getHAProxyCached(Number(serverId))
      applyCachedResponse(data)
    } catch {
      // Silent fail for background refresh
    }
  }, [serverId, applyCachedResponse])
  
  // Background refresh (no full-screen loader)
  // Each request has its own catch — partial success updates what it can
  const refreshData = useCallback(async () => {
    if (!serverId || isRefreshing) return
    // Каждый из шести запросов к молчащей ноде провисел бы до таймаута
    if (nodeSilentRef.current) return
    setIsRefreshing(true)
    
    try {
      const [statusRes, rulesRes, certsRes, fwRes, allCertsRes, statsRes] = await Promise.all([
        haproxyReadable ? proxyApi.getHAProxyStatus(Number(serverId)).catch(() => null) : null,
        haproxyReadable ? proxyApi.getHAProxyRules(Number(serverId)).catch(() => null) : null,
        haproxyReadable ? proxyApi.getHAProxyCerts(Number(serverId)).catch(() => null) : null,
        firewallReadable ? proxyApi.getFirewallRules(Number(serverId)).catch(() => null) : null,
        haproxyReadable ? proxyApi.getAllCerts(Number(serverId)).catch(() => null) : null,
        haproxyReadable && statsSupported ? proxyApi.getHAProxyStats(Number(serverId)).catch((err: unknown) => {
          if ((err as { response?: { status?: number } }).response?.status === 404) setStatsSupported(false)
          return null
        }) : null,
      ])

      const hasAnyData = statusRes || rulesRes || certsRes || fwRes || allCertsRes || statsRes
      if (!hasAnyData) {
        if (!status && !rules.length) {
          const cached = loadFromCache()
          if (cached) {
            setStatus(cached.status)
            setRules(cached.rules)
            setCerts(cached.certs)
            setCertDetails(cached.certDetails)
            setFirewallRules(cached.firewallRules)
            setFirewallActive(cached.firewallActive)
            setStats(cached.stats ?? null)
          }
        }
        return
      }

      const statusData = statusRes?.data ?? status
      const rulesData = rulesRes?.data?.rules ?? rules
      const certsData = certsRes?.data?.certificates ?? certs.map(d => d)
      const fwRulesData = fwRes?.data?.rules ?? firewallRules
      const fwActiveData = fwRes?.data?.active ?? firewallActive
      const statsData = statsRes?.data ?? stats

      const details: Record<string, Certificate> = allCertsRes
        ? Object.fromEntries((allCertsRes.data.certificates || []).map((c: Certificate) => [c.domain, c]))
        : { ...certDetails }

      if (statusRes) setStatus(statusData)
      if (rulesRes) setRules(rulesData)
      if (certsRes) setCerts(certsData)
      if (fwRes) {
        setFirewallRules(fwRulesData)
        setFirewallActive(fwActiveData)
      }
      if (allCertsRes) setCertDetails(details)
      if (statsRes) {
        setStats(statsData)
        lastStatsLiveRef.current = Date.now()
      }
      setError(null)
      setIsCached(false)
      setCachedAt(null)
      lastLiveRefreshRef.current = Date.now()

      saveToCache({
        status: statusData,
        rules: rulesData,
        certs: certsData,
        certDetails: details,
        firewallRules: fwRulesData,
        firewallActive: fwActiveData,
        stats: statsData,
      })
    } finally {
      setIsRefreshing(false)
    }
  }, [serverId, isRefreshing, status, rules, certs, firewallRules, firewallActive, certDetails, stats, statsSupported, haproxyReadable, firewallReadable, saveToCache, loadFromCache, setIsCached, setCachedAt])
  
  // Quick status-only refresh
  const refreshStatus = async () => {
    if (!serverId || nodeSilentRef.current) return
    try {
      const statusRes = await proxyApi.getHAProxyStatus(Number(serverId))
      setStatus(statusRes.data)
    } catch {
      // Silent fail
    }
  }

  // Кнопка «Обновить»: у молчащей ноды спрашивать нечего, перечитывается её копия из базы панели
  const handleRefreshClick = async () => {
    if (!nodeSilent) {
      await refreshData()
      return
    }
    setIsRefreshing(true)
    // Пауза после живого обновления бережёт свежие данные от копии постарше; у
    // молчащей ноды свежее копии ничего нет — кнопка должна перечитать её сразу
    lastLiveRefreshRef.current = 0
    await refreshFromCache()
    setIsRefreshing(false)
  }

  const liveRefreshRef = useRef<() => Promise<void>>()
  liveRefreshRef.current = refreshData

  // Нода вернулась: копия в базе панели успела от неё отстать, спрашиваем саму ноду
  const wasSilentRef = useRef(false)
  useEffect(() => {
    const nodeReturned = wasSilentRef.current && !nodeSilent
    wasSilentRef.current = nodeSilent
    if (nodeReturned) liveRefreshRef.current?.()
  }, [nodeSilent])

  useEffect(() => {
    fetchServers()
    fetchData().then(() => {
      // After showing cached data, fetch live data to ensure freshness
      const timer = setTimeout(() => liveRefreshRef.current?.(), 300)
      return () => clearTimeout(timer)
    })
  }, [serverId, fetchServers, fetchData])
  
  useAutoRefresh(refreshFromCache, { immediate: false })

  // Live-поллинг статистики — только пока секция раскрыта: фоновый кэш
  // обновляется раз в ~5 минут и «живости» не даёт
  const refreshStats = useCallback(async () => {
    if (!serverId) return
    try {
      const { data } = await proxyApi.getHAProxyStats(Number(serverId))
      setStats(data)
      lastStatsLiveRef.current = Date.now()
    } catch (err) {
      if ((err as { response?: { status?: number } }).response?.status === 404) {
        setStatsSupported(false)
      }
    }
  }, [serverId])

  useAutoRefresh(refreshStats, {
    immediate: false,
    enabled: haproxyReadable && statsSupported && !collapsedSections.liveStats && !nodeSilent,
  })

  // Конфиг-генератор кладёт frontend `X` и backend `backend_X` в разные pxname —
  // для отображения склеиваем такие пары в одну группу
  const statsGroups = useMemo(() => {
    if (!stats?.available) return []
    const byName = new Map(stats.proxies.map(p => [p.name, p]))
    const paired = new Set<string>()
    const groups: {
      name: string
      mode: string | null
      frontend: HAProxyStatRow | null
      backend: HAProxyStatRow | null
      servers: HAProxyStatRow[]
      movedTo: Map<string, string>
    }[] = []
    for (const proxy of stats.proxies) {
      if (proxy.name.startsWith('backend_')) continue
      const backendProxy = byName.get(`backend_${proxy.name}`)
      if (backendProxy) paired.add(backendProxy.name)
      const servers = proxy.servers.length ? proxy.servers : backendProxy?.servers ?? []
      groups.push({
        name: proxy.name,
        mode: proxy.mode ?? backendProxy?.mode ?? null,
        frontend: proxy.frontend,
        backend: proxy.backend ?? backendProxy?.backend ?? null,
        servers,
        movedTo: reserveExits(servers),
      })
    }
    for (const proxy of stats.proxies) {
      if (!proxy.name.startsWith('backend_') || paired.has(proxy.name)) continue
      groups.push({
        name: proxy.name, mode: proxy.mode, frontend: proxy.frontend, backend: proxy.backend,
        servers: proxy.servers, movedTo: reserveExits(proxy.servers),
      })
    }
    return groups
  }, [stats])

  const statsGroupTitle = (name: string) => {
    const rule = destBanRuleName(name)
    return rule === null ? name : t('haproxy.stats_dest_ban_group', { rule })
  }

  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (reloadMenuRef.current && !reloadMenuRef.current.contains(e.target as Node)) {
        setReloadMenuOpen(false)
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [])

  const handleReload = async () => {
    if (!canCommandHaproxy) return
    setActionLoading('reload')
    try {
      await proxyApi.reloadHAProxy(Number(serverId))
      await refreshData()
      toast.success(t('haproxy.haproxy_reloaded'))
    } catch {
      toast.error(t('haproxy.failed_save_rule'))
    }
    setActionLoading(null)
  }

  const handleRestart = async () => {
    if (!canCommandHaproxy) return
    setActionLoading('restart')
    try {
      await proxyApi.restartHAProxy(Number(serverId))
      await refreshData()
      toast.success(t('haproxy.haproxy_restarted'))
    } catch {
      toast.error(t('haproxy.failed_save_rule'))
    }
    setActionLoading(null)
  }
  
  const handleRenewCerts = async () => {
    if (!canCommandHaproxy) return
    if (certs.length === 0) return
    
    setActionLoading('renew')
    setRenewLog(null)
    setRenewLogExpanded(false)
    
    const results: { domain: string; success: boolean; message: string }[] = []
    let fullLog = ''
    
    for (const domain of certs) {
      try {
        const res = await proxyApi.renewSingleCert(Number(serverId), domain)
        results.push({
          domain,
          success: res.data.success,
          message: res.data.message,
        })
        fullLog += `[${domain}] ${res.data.success ? '✓' : '✗'} ${res.data.message}\n`
        if (res.data.output_log) {
          fullLog += `${res.data.output_log}\n`
        }
        fullLog += '\n'
      } catch (err: unknown) {
        const error = err as { response?: { data?: { detail?: string | Array<{ msg?: string }>; message?: string } } }
        const detail = error.response?.data?.detail
        let errorMessage: string
        if (Array.isArray(detail)) {
          errorMessage = detail.map(d => d.msg || JSON.stringify(d)).join('; ') || t('haproxy.renewal_failed')
        } else {
          errorMessage = detail || error.response?.data?.message || t('haproxy.renewal_failed')
        }
        results.push({
          domain,
          success: false,
          message: errorMessage,
        })
        fullLog += `[${domain}] ✗ ${errorMessage}\n\n`
      }
    }
    
    const successCount = results.filter(r => r.success).length
    const allSuccess = successCount === results.length
    const renewedDomains = results.filter(r => r.success).map(r => r.domain)
    
    setRenewLog({
      domain: renewedDomains.length > 0 ? renewedDomains.join(', ') : t('haproxy.renew_all'),
      success: allSuccess,
      message: `${successCount}/${results.length} ${t('haproxy.certs_renewed')}`,
      log: fullLog.trim(),
    })
    setRenewLogExpanded(true)
    
    if (successCount > 0) {
      await refreshData()
    }
    
    setActionLoading(null)
  }
  
  const handleRenewSingleCert = async (domain: string) => {
    if (!canCommandHaproxy) return
    setActionLoading(`renew-${domain}`)
    setRenewLog(null)
    setRenewLogExpanded(false)
    
    try {
      const res = await proxyApi.renewSingleCert(Number(serverId), domain)
      setRenewLog({
        domain,
        success: res.data.success,
        message: res.data.message,
        log: res.data.output_log,
      })
      setRenewLogExpanded(true)
      if (res.data.success) {
        await refreshData()
      }
    } catch (err: unknown) {
      const error = err as { response?: { data?: { detail?: string | Array<{ msg?: string }>; message?: string; output_log?: string } } }
      const detail = error.response?.data?.detail
      let errorMessage: string
      if (Array.isArray(detail)) {
        errorMessage = detail.map(d => d.msg || JSON.stringify(d)).join('; ') || t('haproxy.renewal_failed')
      } else {
        errorMessage = detail || error.response?.data?.message || t('haproxy.renewal_failed')
      }
      setRenewLog({
        domain,
        success: false,
        message: errorMessage,
        log: error.response?.data?.output_log,
      })
      setRenewLogExpanded(true)
    }
    setActionLoading(null)
  }
  
  const handleStartHAProxy = async () => {
    if (!canCommandHaproxy) return
    setActionLoading('start')
    try {
      await proxyApi.startHAProxy(Number(serverId))
      // Quick status check, then full refresh
      await refreshStatus()
      await refreshData()
      toast.success(t('haproxy.haproxy_started'))
    } catch {
      toast.error(t('haproxy.failed_save_rule'))
    }
    setActionLoading(null)
  }
  
  const handleStopHAProxy = async () => {
    if (!canCommandHaproxy) return
    if (!confirm(t('haproxy.confirm_stop'))) return
    setActionLoading('stop')
    try {
      await proxyApi.stopHAProxy(Number(serverId))
      // Quick status check, then full refresh
      await refreshStatus()
      await refreshData()
      toast.success(t('haproxy.haproxy_stopped'))
    } catch {
      toast.error(t('haproxy.failed_save_rule'))
    }
    setActionLoading(null)
  }
  
  const handleGenerateCert = async (e: FormEvent) => {
    e.preventDefault()
    if (!canCommandHaproxy) return
    setCertFormError('')
    setCertErrorLog(null)
    setCertErrorExpanded(false)
    setActionLoading('generate-cert')
    
    try {
      const res = await proxyApi.generateCert(Number(serverId), {
        domain: certForm.domain,
        email: certForm.email || undefined,
        method: 'standalone',
      })
      
      // Check if response indicates failure with error_log
      const data = res.data as { success?: boolean; message?: string; error_log?: string }
      if (data.success === false) {
        setCertFormError(data.message || t('haproxy.failed_generate_cert'))
        if (data.error_log) {
          setCertErrorLog(data.error_log)
        }
        toast.error(t('haproxy.failed_generate_cert'))
      } else {
        await refreshData()
        setShowCertForm(null)
        setCertForm({ domain: '', email: '', cert_content: '', key_content: '' })
        toast.success(t('haproxy.cert_generated'))
      }
    } catch (err: unknown) {
      toast.error(t('haproxy.failed_generate_cert'))
      const error = err as { response?: { data?: { detail?: string | Array<{ msg?: string }>; message?: string; error_log?: string } } }
      const detail = error.response?.data?.detail
      // Handle FastAPI validation errors (422) which return detail as array
      if (Array.isArray(detail)) {
        setCertFormError(detail.map(d => d.msg || JSON.stringify(d)).join('; ') || t('haproxy.failed_generate_cert'))
      } else {
        setCertFormError(detail || error.response?.data?.message || t('haproxy.failed_generate_cert'))
      }
      if (error.response?.data?.error_log) {
        setCertErrorLog(error.response.data.error_log)
      }
    }
    setActionLoading(null)
  }
  
  const handleUploadCert = async (e: FormEvent) => {
    e.preventDefault()
    if (!canCommandHaproxy) return
    setCertFormError('')
    setActionLoading('upload-cert')
    
    try {
      await proxyApi.uploadCert(Number(serverId), {
        domain: certForm.domain,
        cert_content: certForm.cert_content,
        key_content: certForm.key_content,
      })
      await refreshData()
      setShowCertForm(null)
      setCertForm({ domain: '', email: '', cert_content: '', key_content: '' })
      toast.success(t('haproxy.cert_uploaded'))
    } catch (err: unknown) {
      toast.error(t('haproxy.failed_upload_cert'))
      const error = err as { response?: { data?: { detail?: string | Array<{ msg?: string }> } } }
      const detail = error.response?.data?.detail
      if (Array.isArray(detail)) {
        setCertFormError(detail.map(d => d.msg || JSON.stringify(d)).join('; ') || t('haproxy.failed_upload_cert'))
      } else {
        setCertFormError(detail || t('haproxy.failed_upload_cert'))
      }
    }
    setActionLoading(null)
  }
  
  const handleDeleteCert = async (domain: string) => {
    if (!canCommandHaproxy) return
    if (!confirm(t('haproxy.confirm_delete_cert', { domain }))) return
    setActionLoading(`delete-cert-${domain}`)
    try {
      await proxyApi.deleteCert(Number(serverId), domain)
      await refreshData()
      toast.success(t('haproxy.cert_deleted'))
    } catch {
      toast.error(t('haproxy.failed_save_rule'))
    }
    setActionLoading(null)
  }
  
  // Firewall handlers
  const handleAddFirewallRule = async (e: FormEvent) => {
    e.preventDefault()
    if (nodeSilent) return
    setFirewallFormError('')
    setFirewallErrorLog(null)
    setFirewallErrorExpanded(false)
    setActionLoading('add-fw-rule')
    
    try {
      const res = await proxyApi.addFirewallRule(Number(serverId), {
        port: parseInt(firewallForm.port),
        protocol: firewallForm.protocol,
        action: firewallForm.action,
        from_ip: firewallForm.from_ip || null,
        direction: firewallForm.direction,
      })
      if (!res.data.success) {
        setFirewallFormError(res.data.message || t('firewall.failed_add_rule'))
        if (res.data.error_log) {
          setFirewallErrorLog(res.data.error_log)
        }
        toast.error(t('firewall.failed_add_rule'))
      } else {
        await refreshData()
        setShowFirewallForm(false)
        setFirewallForm({ port: '', protocol: 'any', action: 'allow', from_ip: '', direction: 'in' })
        toast.success(t('haproxy.firewall_rule_added'))
      }
    } catch (err: unknown) {
      toast.error(t('firewall.failed_add_rule'))
      const error = err as { response?: { data?: { detail?: string | Array<{ msg?: string }>; message?: string; error_log?: string } } }
      const detail = error.response?.data?.detail
      if (Array.isArray(detail)) {
        setFirewallFormError(detail.map(d => d.msg || JSON.stringify(d)).join('; ') || t('firewall.failed_add_rule'))
      } else {
        setFirewallFormError(detail || error.response?.data?.message || t('firewall.failed_add_rule'))
      }
      if (error.response?.data?.error_log) {
        setFirewallErrorLog(error.response.data.error_log)
      }
    }
    setActionLoading(null)
  }
  
  const handleDeleteFirewallRule = async (ruleNumber: number, port: number, protocol: string) => {
    if (nodeSilent) return
    if (!confirm(t('firewall.confirm_delete', { number: ruleNumber, port, protocol }))) return
    setActionLoading(`delete-fw-${ruleNumber}`)
    try {
      await proxyApi.deleteFirewallRuleByNumber(Number(serverId), ruleNumber)
      await refreshData()
      toast.success(t('haproxy.firewall_rule_deleted'))
    } catch {
      toast.error(t('firewall.failed_add_rule'))
    }
    setActionLoading(null)
  }
  
  const handleEnableFirewall = async () => {
    if (nodeSilent) return
    setActionLoading('enable-fw')
    setFirewallFormError('')
    setFirewallErrorLog(null)
    try {
      const res = await proxyApi.enableFirewall(Number(serverId))
      if (!res.data.success) {
        setFirewallFormError(res.data.message || t('firewall.failed_enable'))
        if (res.data.error_log) {
          setFirewallErrorLog(res.data.error_log)
        }
        toast.error(t('firewall.failed_enable'))
      } else {
        toast.success(t('haproxy.firewall_enabled'))
      }
      await refreshData()
    } catch (err: unknown) {
      toast.error(t('firewall.failed_enable'))
      const error = err as { response?: { data?: { detail?: string | Array<{ msg?: string }>; message?: string; error_log?: string } } }
      const detail = error.response?.data?.detail
      if (Array.isArray(detail)) {
        setFirewallFormError(detail.map(d => d.msg || JSON.stringify(d)).join('; ') || t('firewall.failed_enable'))
      } else {
        setFirewallFormError(detail || t('firewall.failed_enable'))
      }
      if (error.response?.data?.error_log) {
        setFirewallErrorLog(error.response.data.error_log)
      }
    }
    setActionLoading(null)
  }
  
  const handleDisableFirewall = async () => {
    if (nodeSilent) return
    if (!confirm(t('firewall.confirm_disable'))) return
    setActionLoading('disable-fw')
    setFirewallFormError('')
    setFirewallErrorLog(null)
    try {
      const res = await proxyApi.disableFirewall(Number(serverId))
      if (!res.data.success) {
        setFirewallFormError(res.data.message || t('firewall.failed_disable'))
        if (res.data.error_log) {
          setFirewallErrorLog(res.data.error_log)
        }
        toast.error(t('firewall.failed_disable'))
      } else {
        toast.success(t('haproxy.firewall_disabled'))
      }
      await refreshData()
    } catch (err: unknown) {
      toast.error(t('firewall.failed_disable'))
      const error = err as { response?: { data?: { detail?: string | Array<{ msg?: string }>; message?: string; error_log?: string } } }
      const detail = error.response?.data?.detail
      if (Array.isArray(detail)) {
        setFirewallFormError(detail.map(d => d.msg || JSON.stringify(d)).join('; ') || t('firewall.failed_disable'))
      } else {
        setFirewallFormError(detail || t('firewall.failed_disable'))
      }
      if (error.response?.data?.error_log) {
        setFirewallErrorLog(error.response.data.error_log)
      }
    }
    setActionLoading(null)
  }
  
  // Config editor handlers
  const handleOpenConfig = async () => {
    setShowConfigModal(true)
    setConfigLoading(true)
    setConfigError(null)
    setConfigCopyMissing(false)

    try {
      const res = await proxyApi.getHAProxyConfig(Number(serverId))
      setConfigContent(res.data.content)
      setConfigPath(res.data.path)
      setConfigSavedAt(res.data.saved_at ?? null)
    } catch (err: unknown) {
      // Молчащая нода без копии конфига — не ошибка загрузки: окно скажет, что показать нечего
      if (isAnswerCopyMissing(err)) {
        setConfigCopyMissing(true)
        return
      }
      const error = err as { response?: { data?: { detail?: string } } }
      setConfigError(error.response?.data?.detail || 'Failed to load config')
    } finally {
      setConfigLoading(false)
    }
  }
  
  if (isLoading) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
        <div className="flex items-center gap-4 mb-6">
          <div className="p-2.5"><ArrowLeft className="w-5 h-5 text-dark-500" /></div>
          <div className="flex-1 space-y-2">
            <div className="h-6 w-48 bg-dark-700/50 rounded-lg animate-pulse" />
            <div className="h-4 w-32 bg-dark-700/30 rounded-lg animate-pulse" />
          </div>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-6 mb-6">
          {Array.from({ length: 4 }).map((_, i) => (
            <div key={i} className="card p-5 space-y-3">
              <div className="h-4 w-24 bg-dark-700/50 rounded animate-pulse" />
              <div className="h-8 w-32 bg-dark-700/30 rounded animate-pulse" />
            </div>
          ))}
        </div>
      </motion.div>
    )
  }

  // Копии в базе панели может не оказаться — тогда на странице то, что запомнил браузер
  const copyShownAt = panelCopyAt ?? cachedAt?.toISOString()
  // Подпись ко всему, что показано за молчащую ноду; null у неё — показать нечего
  const copyMoment = nodeSilent && copyShownAt ? formatMoment(copyShownAt, i18n.language) : null
  // Пульсация — знак живых данных, а у молчащей ноды состояние показано как снимок
  const showsLivePulse = Boolean(status?.running) && !nodeSilent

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
            onClick={() => navigate(`/${uid}/server/${serverId}`)}
            className="p-2.5 hover:bg-dark-800 rounded-xl text-dark-400 hover:text-dark-200 transition-all"
            whileHover={{ scale: 1.05, x: -2 }}
            whileTap={{ scale: 0.95 }}
          >
            <ArrowLeft className="w-5 h-5" />
          </motion.button>
        </Tooltip>
        <div className="flex-1">
          <motion.h1 
            className="text-2xl font-bold text-dark-50 flex items-center gap-3"
            initial={{ opacity: 0, x: -10 }}
            animate={{ opacity: 1, x: 0 }}
          >
            <Shield className="w-7 h-7 text-accent-400" />
            {t('haproxy.title')}
            <FAQIcon screen="PAGE_HAPROXY" />
            {isRefreshing && (
              <motion.div
                initial={{ opacity: 0, scale: 0.8 }}
                animate={{ opacity: 1, scale: 1 }}
                exit={{ opacity: 0 }}
              >
                <Loader2 className="w-5 h-5 text-accent-400 animate-spin" />
              </motion.div>
            )}
          </motion.h1>
          <motion.p 
            className="text-dark-400 mt-1"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            transition={{ delay: 0.1 }}
          >
            {server?.name}
          </motion.p>
        </div>
        <Tooltip label={t('common.refresh_data')}>
          <motion.button
            onClick={handleRefreshClick}
            disabled={isRefreshing}
            className="p-2.5 hover:bg-dark-800 rounded-xl text-dark-400 hover:text-dark-200 transition-all disabled:opacity-50"
            whileHover={{ scale: 1.05 }}
            whileTap={{ scale: 0.95 }}
          >
            <RefreshCw className={`w-5 h-5 ${isRefreshing ? 'animate-spin' : ''}`} />
          </motion.button>
        </Tooltip>
      </motion.div>

      {/* Profile management banner */}
      {profileInfo && (
        <motion.div
          initial={{ opacity: 0, y: -10 }}
          animate={{ opacity: 1, y: 0 }}
          className="mb-4 flex items-center justify-between px-4 py-3 rounded-xl bg-accent-500/10 border border-accent-500/20"
        >
          <div className="flex items-center gap-2 text-sm">
            <FileText className="w-4 h-4 text-accent-400" />
            <span className="text-dark-300">{t('haproxy_configs.managed_by_profile')}:</span>
            <span className="font-medium text-accent-300">{profileInfo.name}</span>
          </div>
          {profilesEnabled && (
            <Link
              to={`/${uid}/haproxy-configs`}
              className="text-xs text-accent-400 hover:text-accent-300 transition-colors"
            >
              {t('haproxy_configs.view_profile')} →
            </Link>
          )}
        </motion.div>
      )}

      <AnimatePresence mode="wait">
        {error ? (
          <motion.div
            className="card text-center py-16"
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0 }}
            key="error"
          >
            <motion.div
              animate={{ y: [0, -5, 0] }}
              transition={{ duration: 2, repeat: Infinity }}
            >
              <AlertTriangle className="w-16 h-16 text-warning/70 mx-auto mb-4" />
            </motion.div>
            <p className="text-dark-400">{error}</p>
          </motion.div>
        ) : nodeSilent && !copyMoment ? (
          <motion.div key="nothing-saved">
            <SilentNodeBanner>{t('node_silent.nothing_saved')}</SilentNodeBanner>
          </motion.div>
        ) : !haproxyReadable && !firewallReadable ? (
          <motion.div key="restricted">
            <NodeRestrictedNotice server={server} />
          </motion.div>
        ) : (
          <motion.div key="content" className={nodeSilent ? SILENT_CONTENT_CLASS : undefined}>
            {copyMoment && (
              <SilentNodeBanner>{t('node_silent.saved_readonly', { time: copyMoment })}</SilentNodeBanner>
            )}

            {/* Cached data indicator */}
            <AnimatePresence>
              {isCached && !nodeSilent && (
                <CachedDataBanner cachedAt={cachedAt} />
              )}
            </AnimatePresence>

            {!haproxyReadable && <NodeRestrictedNotice server={server} compact />}

            {haproxyReadable && <>
            {/* Status Cards */}
            <motion.div 
              className="grid grid-cols-1 md:grid-cols-3 gap-4 mb-6"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4 }}
            >
              <motion.div 
                className={`card group hover:border-dark-700 transition-all relative overflow-hidden ${
                  actionLoading === 'start' || actionLoading === 'stop' ? 'border-accent-500/30' : ''
                }`}
                whileHover={{ scale: 1.02 }}
              >
                {/* Loading overlay for status changes */}
                <AnimatePresence>
                  {(actionLoading === 'start' || actionLoading === 'stop') && (
                    <motion.div
                      className="absolute inset-0 bg-dark-900/50 backdrop-blur-sm flex items-center justify-center z-10"
                      initial={{ opacity: 0 }}
                      animate={{ opacity: 1 }}
                      exit={{ opacity: 0 }}
                    >
                      <div className="flex items-center gap-2 text-accent-400">
                        <Loader2 className="w-5 h-5 animate-spin" />
                        <span className="text-sm">{actionLoading === 'start' ? t('haproxy.starting') : t('haproxy.stopping')}</span>
                      </div>
                    </motion.div>
                  )}
                </AnimatePresence>
                
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-3">
                    <motion.div 
                      className={`w-12 h-12 rounded-xl flex items-center justify-center ${
                        status?.running ? 'bg-success/10' : 'bg-danger/10'
                      }`}
                      animate={showsLivePulse ? { scale: [1, 1.05, 1] } : {}}
                      transition={{ duration: 2, repeat: Infinity }}
                    >
                      {status?.running ? (
                        <CheckCircle2 className="w-6 h-6 text-success" />
                      ) : (
                        <XCircle className="w-6 h-6 text-danger" />
                      )}
                    </motion.div>
                    <div>
                      <p className="text-sm text-dark-400">{t('haproxy.service_status')}</p>
                      <p className={`font-semibold ${status?.running ? 'text-success' : 'text-danger'}`}>
                        {status?.running ? t('haproxy.running') : t('haproxy.stopped')}
                      </p>
                    </div>
                  </div>
                  {showsLivePulse && (
                    <motion.div
                      className="w-2 h-2 rounded-full bg-success"
                      animate={{ opacity: [1, 0.5, 1] }}
                      transition={{ duration: 1.5, repeat: Infinity }}
                    />
                  )}
                </div>
              </motion.div>
              
              <motion.div 
                className="card group hover:border-dark-700 transition-all"
                whileHover={{ scale: 1.02 }}
              >
                <div className="flex items-center gap-3">
                  <motion.div 
                    className={`w-12 h-12 rounded-xl flex items-center justify-center ${
                      status?.config_valid ? 'bg-success/10' : 'bg-danger/10'
                    }`}
                  >
                    {status?.config_valid ? (
                      <Activity className="w-6 h-6 text-success" />
                    ) : (
                      <AlertTriangle className="w-6 h-6 text-danger" />
                    )}
                  </motion.div>
                  <div>
                    <p className="text-sm text-dark-400">{t('haproxy.config_status')}</p>
                    <p className={`font-semibold ${status?.config_valid ? 'text-success' : 'text-danger'}`}>
                      {status?.config_valid ? t('haproxy.valid') : t('haproxy.invalid')}
                    </p>
                  </div>
                </div>
              </motion.div>
              
              <motion.div
                className={`card relative overflow-visible ${reloadMenuOpen ? 'z-30' : ''}`}
                whileHover={{ scale: 1.02 }}
              >
                {/* Loading overlay for reload/restart */}
                <AnimatePresence>
                  {(actionLoading === 'reload' || actionLoading === 'restart') && (
                    <motion.div
                      className="absolute inset-0 rounded-2xl bg-dark-900/50 backdrop-blur-sm flex items-center justify-center z-10"
                      initial={{ opacity: 0 }}
                      animate={{ opacity: 1 }}
                      exit={{ opacity: 0 }}
                    >
                      <div className="flex items-center gap-2 text-accent-400">
                        <Loader2 className="w-5 h-5 animate-spin" />
                        <span className="text-sm">
                          {actionLoading === 'restart' ? t('haproxy.restarting') : t('haproxy.reloading')}
                        </span>
                      </div>
                    </motion.div>
                  )}
                </AnimatePresence>

                <div className="flex items-center gap-2 flex-wrap">
                  {status?.running ? (
                    <>
                      <div className="relative flex-1" ref={reloadMenuRef}>
                        <motion.button
                          onClick={() => setReloadMenuOpen(!reloadMenuOpen)}
                          disabled={!!actionLoading || nodeSilent}
                          className="btn btn-secondary w-full"
                          whileHover={{ scale: 1.02 }}
                          whileTap={{ scale: 0.98 }}
                        >
                          <RefreshCw className={`w-4 h-4 ${actionLoading === 'reload' || actionLoading === 'restart' ? 'animate-spin' : ''}`} />
                          {t('haproxy.reload')}
                          <ChevronDown className={`w-3.5 h-3.5 transition-transform ${reloadMenuOpen ? 'rotate-180' : ''}`} />
                        </motion.button>
                        {reloadMenuOpen && (
                          <div className="absolute left-0 top-full z-20 mt-1 min-w-[16rem] bg-dark-900 border border-dark-700 rounded-lg shadow-xl overflow-hidden">
                            <button
                              onClick={() => { setReloadMenuOpen(false); handleReload() }}
                              className="w-full text-left px-3 py-2.5 hover:bg-dark-800 transition-colors"
                            >
                              <p className="text-sm text-dark-100">{t('haproxy.reload_config')}</p>
                              <p className="text-xs text-dark-400">({t('haproxy.reload_config_hint')})</p>
                            </button>
                            <button
                              onClick={() => { setReloadMenuOpen(false); handleRestart() }}
                              className="w-full text-left px-3 py-2.5 hover:bg-dark-800 transition-colors border-t border-dark-800"
                            >
                              <p className="text-sm text-dark-100">{t('haproxy.restart_process')}</p>
                              <p className="text-xs text-dark-400">({t('haproxy.restart_process_hint')})</p>
                            </button>
                          </div>
                        )}
                      </div>
                      <motion.button
                        onClick={handleStopHAProxy}
                        disabled={!!actionLoading || nodeSilent}
                        className="btn btn-danger flex-1"
                        whileHover={{ scale: 1.02 }}
                        whileTap={{ scale: 0.98 }}
                      >
                        {actionLoading === 'stop' ? <Loader2 className="w-4 h-4 animate-spin" /> : <Square className="w-4 h-4" />}
                        {t('haproxy.stop')}
                      </motion.button>
                    </>
                  ) : (
                    <motion.button
                      onClick={handleStartHAProxy}
                      disabled={!!actionLoading || nodeSilent}
                      className="btn btn-primary flex-1"
                      whileHover={{ scale: 1.02 }}
                      whileTap={{ scale: 0.98 }}
                    >
                      {actionLoading === 'start' ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4" />}
                      {t('haproxy.start_haproxy')}
                    </motion.button>
                  )}
                </div>
              </motion.div>
            </motion.div>
            
            {/* Live Stats */}
            <motion.div
              className="card mb-6"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4 }}
            >
              <div className="flex items-center justify-between mb-5">
                <button
                  onClick={() => toggleSection('liveStats')}
                  className="flex items-center gap-2 hover:opacity-80 transition-opacity"
                >
                  <motion.div
                    animate={{ rotate: collapsedSections.liveStats ? -90 : 0 }}
                    transition={{ duration: 0.2 }}
                  >
                    <ChevronDown className="w-5 h-5 text-dark-400" />
                  </motion.div>
                  <h2 className="text-lg font-semibold text-dark-100 flex items-center gap-2">
                    <Activity className="w-5 h-5 text-accent-500" />
                    {t('haproxy.live_stats')}
                  </h2>
                  {stats?.available && (
                    <span className="text-sm text-dark-500">({statsGroups.length})</span>
                  )}
                  {copyMoment && stats && (
                    <span className="text-xs text-warning">{t('node_silent.snapshot', { time: copyMoment })}</span>
                  )}
                </button>
                {stats?.available && (
                  <div className="hidden sm:flex items-center gap-4 text-xs text-dark-400">
                    {stats.haproxy_version && <span>v{stats.haproxy_version}</span>}
                    {stats.uptime_sec != null && (
                      <span>{t('haproxy.stats_uptime')}: {formatUptime(stats.uptime_sec)}</span>
                    )}
                    {stats.curr_conns != null && (
                      <span>{t('haproxy.stats_current_conns')}: {stats.curr_conns}</span>
                    )}
                  </div>
                )}
              </div>

              <div className={`collapse-grid ${!collapsedSections.liveStats ? 'open' : ''}`}>
              <div className="collapse-content">

              {!statsSupported ? (
                <div className="text-center py-8 text-dark-500">
                  <AlertTriangle className="w-10 h-10 mx-auto mb-3 opacity-50" />
                  <p>{t('haproxy.stats_node_too_old')}</p>
                </div>
              ) : !stats && nodeSilent ? (
                <p className="text-sm text-dark-500 text-center py-8">{t('node_silent.not_in_copy')}</p>
              ) : !stats ? (
                <div className="text-center py-8 text-dark-500">
                  <Loader2 className="w-6 h-6 mx-auto animate-spin opacity-50" />
                </div>
              ) : !stats.available ? (
                <div className="text-center py-8 text-dark-500">
                  <AlertTriangle className="w-10 h-10 mx-auto mb-3 opacity-50" />
                  <p>
                    {stats.reason === 'socket_not_configured' ? t('haproxy.stats_socket_not_configured')
                      : stats.reason === 'haproxy_stopped' ? t('haproxy.stats_haproxy_stopped')
                      : stats.reason === 'socket_unavailable' ? t('haproxy.stats_socket_unavailable')
                      : stats.reason === 'timeout' ? t('haproxy.stats_timeout')
                      : stats.message || t('haproxy.stats_unavailable')}
                  </p>
                  {stats.reason === 'socket_not_configured' && (
                    <p className="text-sm mt-2 text-dark-500">{t('haproxy.stats_socket_not_configured_hint')}</p>
                  )}
                  {stats.reason === 'socket_unavailable' && (
                    <p className="text-sm mt-2 text-dark-500">{t('haproxy.stats_socket_unavailable_hint')}</p>
                  )}
                </div>
              ) : statsGroups.length === 0 ? (
                <div className="text-center py-8 text-dark-500">
                  <Activity className="w-10 h-10 mx-auto mb-3 opacity-50" />
                  <p>{t('haproxy.stats_no_proxies')}</p>
                </div>
              ) : (
                <div className="space-y-4">
                  {statsGroups.map(group => (
                    <div key={group.name} className="bg-dark-800/50 rounded-xl border border-dark-700/30 overflow-hidden">
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-3">
                        <span className="font-medium text-dark-100">{statsGroupTitle(group.name)}</span>
                        {group.mode && (
                          <span className="px-2 py-0.5 rounded text-xs font-medium bg-accent-500/10 text-accent-400 border border-accent-500/20 uppercase">
                            {group.mode}
                          </span>
                        )}
                        {group.frontend && (
                          <>
                            <span className={`px-2 py-0.5 rounded text-xs font-medium border ${statsStatusClass(group.frontend.status)}`}>
                              {group.frontend.status}
                            </span>
                            <span className="text-xs text-dark-400">
                              {t('haproxy.stats_col_sessions')}: {group.frontend.scur} · {t('haproxy.stats_col_rate')}: {group.frontend.rate}/s
                            </span>
                          </>
                        )}
                      </div>
                      {(group.backend || group.servers.length > 0) && (
                        <div className="overflow-x-auto border-t border-dark-700/30">
                          <table className="w-full text-sm">
                            <thead>
                              <tr className="text-left text-xs text-dark-500">
                                <th className="px-4 py-2 font-medium">{t('haproxy.stats_col_server')}</th>
                                <th className="px-4 py-2 font-medium">{t('haproxy.stats_col_status')}</th>
                                <th className="px-4 py-2 font-medium">{t('haproxy.stats_col_check')}</th>
                                <th className="px-4 py-2 font-medium">{t('loss_probe.column')}</th>
                                <th className="px-4 py-2 font-medium">{t('haproxy.stats_col_sessions')}</th>
                                <th className="px-4 py-2 font-medium">{t('haproxy.stats_col_rate')}</th>
                                <th className="px-4 py-2 font-medium">{t('haproxy.stats_col_in')}</th>
                                <th className="px-4 py-2 font-medium">{t('haproxy.stats_col_out')}</th>
                                <th className="px-4 py-2 font-medium">{t('haproxy.stats_col_weight')}</th>
                                <th className="px-4 py-2 font-medium">{t('haproxy.stats_col_since')}</th>
                              </tr>
                            </thead>
                            <tbody>
                              {[...group.servers, ...(group.backend ? [group.backend] : [])].map(row => (
                                <tr key={row.name} className="border-t border-dark-700/30">
                                  <td className="px-4 py-2 whitespace-nowrap">
                                    <span className={row.kind === 'backend' ? 'text-dark-400' : 'text-dark-100'}>
                                      {row.kind === 'backend' ? t('haproxy.stats_backend_total') : row.name}
                                    </span>
                                    {row.backup && (
                                      <span className="ml-2 px-1.5 py-0.5 rounded text-2xs font-medium bg-warning/10 text-warning border border-warning/20">
                                        {t('haproxy.stats_backup_badge')}
                                      </span>
                                    )}
                                    {row.addr && <StatsAddress addr={row.addr} owner={addrOwnerLabel(row.addr)} />}
                                  </td>
                                  <td className="px-4 py-2 whitespace-nowrap">
                                    <span className={`px-2 py-0.5 rounded text-xs font-medium border ${statsStatusClass(row.status)}`}>
                                      {row.status}
                                    </span>
                                    {row.quarantined && <QuarantinedBadge movedTo={group.movedTo.get(row.name)} />}
                                    {row.reserve_exit && (
                                      <Tooltip label={t('haproxy.stats_reserve_hint')} maxWidth={280}>
                                        <span className={reserveBadgeCls}>{t('haproxy.stats_reserve_badge', { ip: row.reserve_exit })}</span>
                                      </Tooltip>
                                    )}
                                  </td>
                                  <td className="px-4 py-2 text-xs text-dark-400">{row.check_status || '—'}</td>
                                  <td className="px-4 py-2">
                                    {row.kind === 'server' && (
                                      <BackendLoss
                                        serverId={Number(serverId)}
                                        serverName={server?.name ?? ''}
                                        addr={row.addr}
                                        probe={row.probe}
                                        // Запасная строка и есть путь с другого IP: метке «там лучше» у неё не место
                                        ways={row.addr && !row.reserve_exit ? waysByAddr.get(row.addr) : undefined}
                                      />
                                    )}
                                  </td>
                                  <td className="px-4 py-2 text-dark-200">
                                    {row.scur}<span className="text-dark-500"> / {row.smax}</span>
                                  </td>
                                  <td className="px-4 py-2 text-dark-200">{row.rate}/s</td>
                                  <td className="px-4 py-2 text-dark-200 whitespace-nowrap">{formatBytes(row.bin)}</td>
                                  <td className="px-4 py-2 text-dark-200 whitespace-nowrap">{formatBytes(row.bout)}</td>
                                  <td className="px-4 py-2 text-dark-400">{row.weight ?? '—'}</td>
                                  <td className="px-4 py-2 text-dark-400 whitespace-nowrap">
                                    {row.lastchg != null ? formatUptime(row.lastchg) : '—'}
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )}
              </div>
              </div>
            </motion.div>

            {/* Proxy Rules */}
            <motion.div
              className="card mb-6"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4 }}
            >
              <div className="flex items-center justify-between mb-5">
                <button
                  onClick={() => toggleSection('proxyRules')}
                  className="flex items-center gap-2 hover:opacity-80 transition-opacity"
                >
                  <motion.div
                    animate={{ rotate: collapsedSections.proxyRules ? -90 : 0 }}
                    transition={{ duration: 0.2 }}
                  >
                    <ChevronDown className="w-5 h-5 text-dark-400" />
                  </motion.div>
                  <h2 className="text-lg font-semibold text-dark-100 flex items-center gap-2">
                    <Zap className="w-5 h-5 text-accent-500" />
                    {t('haproxy.proxy_rules')}
                  </h2>
                  <span className="text-sm text-dark-500">({rules.length})</span>
                </button>
                <div className="flex items-center gap-2">
                  {dnatRanges.length > 0 && !rules.some(rule => rangesCover(dnatRanges, rule.listen_port)) && (
                    <Tooltip label={t('haproxy.dnat_present', { ports: formatPortRanges(dnatRanges) })} maxWidth={360}>
                      <Link
                        to={`/${uid}/server/${serverId}/dnat`}
                        className="px-2 py-1 rounded-lg text-xs bg-dark-700/50 text-dark-400 border border-dark-600/40 hover:text-dark-200 transition-colors"
                      >
                        DNAT
                      </Link>
                    </Tooltip>
                  )}
                  <motion.button
                    onClick={handleOpenConfig}
                    className="btn btn-secondary text-sm"
                    whileHover={{ scale: 1.02 }}
                    whileTap={{ scale: 0.98 }}
                  >
                    <Code className="w-4 h-4" />
                    {t('haproxy.view_config')}
                  </motion.button>
                </div>
              </div>
              
              <div className={`collapse-grid ${!collapsedSections.proxyRules ? 'open' : ''}`}>
              <div className="collapse-content">
              
              {rules.length === 0 ? (
                <motion.div 
                  className="text-center py-12 text-dark-500"
                  initial={{ opacity: 0 }}
                  animate={{ opacity: 1 }}
                >
                  <motion.div
                    animate={{ y: [0, -5, 0] }}
                    transition={{ duration: 3, repeat: Infinity }}
                  >
                    <Shield className="w-12 h-12 mx-auto mb-3 opacity-50" />
                  </motion.div>
                  <p>{t('haproxy.no_rules')}</p>
                </motion.div>
              ) : (
                <motion.div className="space-y-3" initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
                  <AnimatePresence mode="popLayout">
                    {rules.map((rule, index) => (
                      <motion.div
                        key={rule.name}
                        className="flex items-center justify-between p-4 bg-dark-800/50 rounded-xl border border-dark-700/30 group hover:border-dark-600 transition-all"
                        initial={{ opacity: 0, y: 20 }}
                        animate={{ opacity: 1, y: 0 }}
                        exit={{ opacity: 0, x: -100 }}
                        transition={{ delay: index * 0.05 }}
                        whileHover={{ scale: 1.01 }}
                        layout
                      >
                        <div className="flex items-center gap-4">
                          <motion.div 
                            className={`w-12 h-12 rounded-xl flex items-center justify-center ${
                              rule.rule_type === 'https' ? 'bg-success/10' : 'bg-accent-500/10'
                            }`}
                            whileHover={{ rotate: 5, scale: 1.05 }}
                          >
                            {rule.rule_type === 'https' ? (
                              <Lock className="w-5 h-5 text-success" />
                            ) : (
                              <Globe className="w-5 h-5 text-accent-500" />
                            )}
                          </motion.div>
                          <div>
                            <p className="font-medium text-dark-100 group-hover:text-white transition-colors">
                              {rule.name}
                            </p>
                            <p className="text-sm text-dark-500 font-mono">
                              :{rule.listen_port} → {rule.target_ip}:{rule.target_port}
                              {rule.cert_domain && (
                                <span className="text-dark-500"> ({rule.cert_domain})</span>
                              )}
                            </p>
                          </div>
                        </div>
                        
                        <div className="flex items-center gap-2">
                          <span className={`px-2.5 py-1 rounded-lg text-xs font-medium ${
                            rule.rule_type === 'https' 
                              ? 'bg-success/10 text-success border border-success/20' 
                              : 'bg-accent-500/10 text-accent-400 border border-accent-500/20'
                          }`}>
                            {rule.rule_type === 'https' ? 'WEB' : 'TCP'}
                          </span>
                          {rule.send_proxy && (
                            <span className="px-2.5 py-1 rounded-lg text-xs font-medium bg-warning/10 text-warning border border-warning/20">
                              PP
                            </span>
                          )}
                          {rangesCover(dnatRanges, rule.listen_port) && (
                            <Tooltip label={t('haproxy.dnat_rule_hint', { port: rule.listen_port })} maxWidth={360}>
                              <Link
                                to={`/${uid}/server/${serverId}/dnat`}
                                className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs font-medium bg-danger/10 text-danger border border-danger/30 hover:bg-danger/20 transition-colors"
                              >
                                <AlertTriangle className="w-3.5 h-3.5" />
                                {t('haproxy.dnat_badge')}
                              </Link>
                            </Tooltip>
                          )}
                        </div>
                      </motion.div>
                    ))}
                  </AnimatePresence>
                </motion.div>
              )}
              </div>
              </div>
            </motion.div>
            
            {/* SSL Certificates */}
            <motion.div 
              className="card"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4 }}
            >
              <div className="flex items-center justify-between mb-5">
                <button 
                  onClick={() => toggleSection('sslCerts')}
                  className="flex items-center gap-2 hover:opacity-80 transition-opacity"
                >
                  <motion.div
                    animate={{ rotate: collapsedSections.sslCerts ? -90 : 0 }}
                    transition={{ duration: 0.2 }}
                  >
                    <ChevronDown className="w-5 h-5 text-dark-400" />
                  </motion.div>
                  <h2 className="text-lg font-semibold text-dark-100 flex items-center gap-2">
                    <Lock className="w-5 h-5 text-accent-500" />
                    {t('haproxy.ssl_certificates')}
                  </h2>
                  <span className="text-sm text-dark-500">({certs.length})</span>
                </button>
                <div className="flex items-center gap-2">
                  <FAQIcon screen="HAPROXY_SSL" />
                  <motion.button
                    onClick={() => {
                      setShowCertForm('generate')
                      setCertForm({ domain: '', email: '', cert_content: '', key_content: '' })
                      setCertFormError('')
                    }}
                    disabled={nodeSilent}
                    className="btn btn-primary text-sm"
                    whileHover={{ scale: 1.02 }}
                    whileTap={{ scale: 0.98 }}
                  >
                    <Plus className="w-4 h-4" />
                    {t('haproxy.create_cert')}
                  </motion.button>
                  <motion.button
                    onClick={() => {
                      setShowCertForm('upload')
                      setCertForm({ domain: '', email: '', cert_content: '', key_content: '' })
                      setCertFormError('')
                    }}
                    disabled={nodeSilent}
                    className="btn btn-secondary text-sm"
                    whileHover={{ scale: 1.02 }}
                    whileTap={{ scale: 0.98 }}
                  >
                    <Upload className="w-4 h-4" />
                    {t('haproxy.upload_cert')}
                  </motion.button>
                  <motion.button
                    onClick={handleRenewCerts}
                    disabled={actionLoading === 'renew' || nodeSilent}
                    className="btn btn-ghost text-sm"
                    whileHover={{ scale: 1.02 }}
                    whileTap={{ scale: 0.98 }}
                  >
                    <motion.div
                      animate={actionLoading === 'renew' ? { rotate: 360 } : {}}
                      transition={{ duration: 1, repeat: actionLoading === 'renew' ? Infinity : 0, ease: 'linear' }}
                    >
                      <RefreshCw className="w-4 h-4" />
                    </motion.div>
                    {t('haproxy.renew_all')}
                  </motion.button>
                </div>
              </div>
              
              <div className={`collapse-grid ${!collapsedSections.sslCerts ? 'open' : ''}`}>
              <div className="collapse-content">
              {/* Certificate Forms */}
              <AnimatePresence>
                {showCertForm && (
                  <motion.div 
                    className="mb-6 p-5 bg-dark-800/50 rounded-xl border border-dark-700/50"
                    initial={{ opacity: 0, height: 0 }}
                    animate={{ opacity: 1, height: 'auto' }}
                    exit={{ opacity: 0, height: 0 }}
                    transition={{ duration: 0.3 }}
                  >
                    <div className="flex items-center justify-between mb-4">
                      <h3 className="font-medium text-dark-200 flex items-center gap-2">
                        {showCertForm === 'generate' ? (
                          <>
                            <FileKey className="w-4 h-4 text-accent-500" />
                            {t('haproxy.create_ssl')}
                          </>
                        ) : (
                          <>
                            <Upload className="w-4 h-4 text-accent-500" />
                            {t('haproxy.upload_ssl')}
                          </>
                        )}
                      </h3>
                      <motion.button
                        onClick={() => {
                          setShowCertForm(null)
                          setCertFormError('')
                        }}
                        className="p-2 hover:bg-dark-700 rounded-lg text-dark-400 transition-colors"
                        whileHover={{ scale: 1.1, rotate: 90 }}
                        whileTap={{ scale: 0.9 }}
                      >
                        <X className="w-5 h-5" />
                      </motion.button>
                    </div>
                    
                    <AnimatePresence>
                      {certFormError && (
                        <motion.div 
                          className="mb-4 bg-danger/10 border border-danger/20 rounded-xl text-danger text-sm overflow-hidden"
                          initial={{ opacity: 0, y: -10 }}
                          animate={{ opacity: 1, y: 0 }}
                          exit={{ opacity: 0, y: -10 }}
                        >
                          <div className="flex items-center justify-between p-4">
                            <div className="flex items-center gap-3">
                              <AlertTriangle className="w-4 h-4 flex-shrink-0" />
                              <span>{certFormError}</span>
                            </div>
                            {certErrorLog && (
                              <motion.button
                                onClick={() => setCertErrorExpanded(!certErrorExpanded)}
                                className="flex items-center gap-1 text-xs px-2 py-1 hover:bg-danger/20 rounded-lg transition-colors"
                                whileHover={{ scale: 1.05 }}
                                whileTap={{ scale: 0.95 }}
                              >
                                {certErrorExpanded ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
                                {certErrorExpanded ? t('common.hide') : t('common.details')}
                              </motion.button>
                            )}
                          </div>
                          <AnimatePresence>
                            {certErrorExpanded && certErrorLog && (
                              <motion.div
                                initial={{ height: 0, opacity: 0 }}
                                animate={{ height: 'auto', opacity: 1 }}
                                exit={{ height: 0, opacity: 0 }}
                                className="border-t border-danger/20"
                              >
                                <pre className="p-4 text-xs overflow-auto max-h-64 whitespace-pre-wrap text-danger/80 bg-danger/5">
                                  {certErrorLog}
                                </pre>
                              </motion.div>
                            )}
                          </AnimatePresence>
                        </motion.div>
                      )}
                    </AnimatePresence>
                    
                    {showCertForm === 'generate' ? (
                      <form onSubmit={handleGenerateCert} className="space-y-4">
                        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                          <div>
                            <label className="block text-sm text-dark-400 mb-2">{t('haproxy.domain')}</label>
                            <input
                              type="text"
                              value={certForm.domain}
                              onChange={(e) => setCertForm(f => ({ ...f, domain: e.target.value }))}
                              placeholder="example.com"
                              className="input"
                              required
                            />
                          </div>
                          <div>
                            <label className="block text-sm text-dark-400 mb-2">{t('haproxy.email')}</label>
                            <div className="flex gap-2">
                              <input
                                type="email"
                                value={certForm.email}
                                onChange={(e) => setCertForm(f => ({ ...f, email: e.target.value }))}
                                placeholder="admin@example.com"
                                className="input flex-1"
                              />
                              <Tooltip label={t('haproxy.generate_random_email')}>
                                <motion.button
                                  type="button"
                                  onClick={() => {
                                    const randomStr = Math.random().toString(36).substring(2, 10)
                                    setCertForm(f => ({ ...f, email: `${randomStr}@gmail.com` }))
                                  }}
                                  className="btn btn-ghost px-3"
                                  whileHover={{ scale: 1.05 }}
                                  whileTap={{ scale: 0.95 }}
                                >
                                  <Shuffle className="w-4 h-4" />
                                </motion.button>
                              </Tooltip>
                            </div>
                          </div>
                        </div>
                        <p className="text-xs text-dark-500">
                          {t('haproxy.ssl_note')}
                        </p>
                        <div className="flex gap-3 pt-2">
                          <motion.button
                            type="submit"
                            disabled={actionLoading === 'generate-cert' || nodeSilent}
                            className="btn btn-primary"
                            whileHover={{ scale: 1.02 }}
                            whileTap={{ scale: 0.98 }}
                          >
                            {actionLoading === 'generate-cert' ? (
                              <motion.div
                                animate={{ rotate: 360 }}
                                transition={{ duration: 1, repeat: Infinity, ease: 'linear' }}
                              >
                                <Loader2 className="w-4 h-4" />
                              </motion.div>
                            ) : (
                              t('haproxy.create_certificate')
                            )}
                          </motion.button>
                        </div>
                      </form>
                    ) : (
                      <form onSubmit={handleUploadCert} className="space-y-4">
                        <div>
                          <label className="block text-sm text-dark-400 mb-2">{t('haproxy.domain')}</label>
                          <input
                            type="text"
                            value={certForm.domain}
                            onChange={(e) => setCertForm(f => ({ ...f, domain: e.target.value }))}
                            placeholder="example.com"
                            className="input"
                            required
                          />
                        </div>
                        <div>
                          <label className="block text-sm text-dark-400 mb-2">{t('haproxy.cert_pem')}</label>
                          <textarea
                            value={certForm.cert_content}
                            onChange={(e) => setCertForm(f => ({ ...f, cert_content: e.target.value }))}
                            placeholder="-----BEGIN CERTIFICATE-----&#10;...&#10;-----END CERTIFICATE-----"
                            className="input font-mono text-xs h-32"
                            required
                          />
                        </div>
                        <div>
                          <label className="block text-sm text-dark-400 mb-2">{t('haproxy.private_key')}</label>
                          <textarea
                            value={certForm.key_content}
                            onChange={(e) => setCertForm(f => ({ ...f, key_content: e.target.value }))}
                            placeholder="-----BEGIN PRIVATE KEY-----&#10;...&#10;-----END PRIVATE KEY-----"
                            className="input font-mono text-xs h-32"
                            required
                          />
                        </div>
                        <div className="flex gap-3 pt-2">
                          <motion.button
                            type="submit"
                            disabled={actionLoading === 'upload-cert' || nodeSilent}
                            className="btn btn-primary"
                            whileHover={{ scale: 1.02 }}
                            whileTap={{ scale: 0.98 }}
                          >
                            {actionLoading === 'upload-cert' ? (
                              <motion.div
                                animate={{ rotate: 360 }}
                                transition={{ duration: 1, repeat: Infinity, ease: 'linear' }}
                              >
                                <Loader2 className="w-4 h-4" />
                              </motion.div>
                            ) : (
                              t('haproxy.upload_certificate')
                            )}
                          </motion.button>
                        </div>
                      </form>
                    )}
                  </motion.div>
                )}
              </AnimatePresence>
              
              {certs.length === 0 ? (
                <motion.div 
                  className="text-center py-12 text-dark-500"
                  initial={{ opacity: 0 }}
                  animate={{ opacity: 1 }}
                >
                  <motion.div
                    animate={{ y: [0, -5, 0] }}
                    transition={{ duration: 3, repeat: Infinity }}
                  >
                    <Lock className="w-12 h-12 mx-auto mb-3 opacity-50" />
                  </motion.div>
                  <p>{t('haproxy.no_certs')}</p>
                </motion.div>
              ) : (
                <motion.div className="space-y-3" initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
                  {certs.map((domain, index) => {
                    const cert = certDetails[domain]
                    const isExpiringSoon = cert && cert.days_left < 30
                    const isExpired = cert && cert.expired
                    const isExpanded = expandedCerts.includes(domain)
                    
                    const copyToClipboard = (text: string) => {
                      navigator.clipboard.writeText(text)
                    }
                    
                    return (
                      <motion.div
                        key={domain}
                        className="bg-dark-800/50 rounded-xl border border-dark-700/30 group hover:border-dark-600 transition-all overflow-hidden"
                        initial={{ opacity: 0, y: 20 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={{ delay: index * 0.05 }}
                        layout
                      >
                        <div 
                          className="flex items-center justify-between p-4 cursor-pointer"
                          onClick={() => toggleCertExpanded(domain)}
                        >
                          <div className="flex items-center gap-4">
                            <motion.div 
                              className={`w-12 h-12 rounded-xl flex items-center justify-center ${
                                isExpired ? 'bg-danger/10' : isExpiringSoon ? 'bg-warning/10' : 'bg-success/10'
                              }`}
                              whileHover={{ rotate: 5, scale: 1.05 }}
                            >
                              <Lock className={`w-5 h-5 ${
                                isExpired ? 'text-danger' : isExpiringSoon ? 'text-warning' : 'text-success'
                              }`} />
                            </motion.div>
                            <div>
                              <p className="font-medium text-dark-100 group-hover:text-white transition-colors flex items-center gap-2">
                                {domain}
                                <motion.span
                                  animate={{ rotate: isExpanded ? 180 : 0 }}
                                  transition={{ duration: 0.2 }}
                                >
                                  <ChevronDown className="w-4 h-4 text-dark-500" />
                                </motion.span>
                              </p>
                              {cert && (
                                <p className="text-sm text-dark-500">
                                  {t('haproxy.expires')}: {new Date(cert.expiry_date).toLocaleDateString()}
                                  {cert.source && (
                                    <span className="ml-2 text-dark-500">
                                      ({cert.source === 'letsencrypt' ? t('haproxy.letsencrypt') : t('haproxy.custom')})
                                    </span>
                                  )}
                                </p>
                              )}
                            </div>
                          </div>
                          
                          <div className="flex items-center gap-2" onClick={(e) => e.stopPropagation()}>
                            {cert && (
                              <motion.span 
                                className={`px-3 py-1.5 rounded-lg text-xs font-medium ${
                                  isExpired 
                                    ? 'bg-danger/10 text-danger border border-danger/20' 
                                    : isExpiringSoon 
                                      ? 'bg-warning/10 text-warning border border-warning/20' 
                                      : 'bg-success/10 text-success border border-success/20'
                                }`}
                                initial={{ scale: 0.8 }}
                                animate={{ scale: 1 }}
                              >
                                {isExpired ? t('haproxy.expired') : t('haproxy.days_left', { days: cert.days_left })}
                              </motion.span>
                            )}
                            <Tooltip label={t('haproxy.renew')}>
                              <motion.button
                                onClick={() => handleRenewSingleCert(domain)}
                                disabled={!!actionLoading || nodeSilent}
                                className="btn btn-ghost p-2.5 text-accent-400 hover:bg-accent-500/10"
                                whileHover={{ scale: 1.1 }}
                                whileTap={{ scale: 0.9 }}
                              >
                                {actionLoading === `renew-${domain}` ? (
                                  <motion.div
                                    animate={{ rotate: 360 }}
                                    transition={{ duration: 1, repeat: Infinity, ease: 'linear' }}
                                  >
                                    <Loader2 className="w-4 h-4" />
                                  </motion.div>
                                ) : (
                                  <RefreshCw className="w-4 h-4" />
                                )}
                              </motion.button>
                            </Tooltip>
                            <Tooltip label={t('common.delete')}>
                              <motion.button
                                onClick={() => handleDeleteCert(domain)}
                                disabled={actionLoading === `delete-cert-${domain}` || nodeSilent}
                                className="btn btn-ghost p-2.5 text-danger hover:bg-danger/10"
                                whileHover={{ scale: 1.1 }}
                                whileTap={{ scale: 0.9 }}
                              >
                                {actionLoading === `delete-cert-${domain}` ? (
                                  <motion.div
                                    animate={{ rotate: 360 }}
                                    transition={{ duration: 1, repeat: Infinity, ease: 'linear' }}
                                  >
                                    <Loader2 className="w-4 h-4" />
                                  </motion.div>
                                ) : (
                                  <Trash2 className="w-4 h-4" />
                                )}
                              </motion.button>
                            </Tooltip>
                          </div>
                        </div>
                        
                        {/* Certificate Files Section */}
                        <AnimatePresence>
                          {isExpanded && cert?.files && (
                            <motion.div
                              initial={{ height: 0, opacity: 0 }}
                              animate={{ height: 'auto', opacity: 1 }}
                              exit={{ height: 0, opacity: 0 }}
                              transition={{ duration: 0.2 }}
                              className="border-t border-dark-700/30"
                            >
                              <div className="p-4 space-y-2">
                                <p className="text-xs text-dark-500 uppercase tracking-wider mb-3 flex items-center gap-2">
                                  <FileText className="w-3.5 h-3.5" />
                                  {t('haproxy.certificate_files')}
                                </p>
                                
                                {cert.files.pem && (
                                  <div className="flex items-center justify-between p-2.5 bg-dark-900/50 rounded-lg group/file">
                                    <div className="flex items-center gap-2 min-w-0">
                                      <span className="text-xs font-medium text-accent-400 w-20 flex-shrink-0">.pem</span>
                                      <span className="text-xs text-dark-400 font-mono truncate">{cert.files.pem}</span>
                                    </div>
                                    <Tooltip label={t('common.copy')}>
                                      <motion.button
                                        onClick={() => copyToClipboard(cert.files!.pem!)}
                                        className="p-1.5 hover:bg-dark-700 rounded text-dark-500 hover:text-dark-300 opacity-60 group-hover/file:opacity-100 transition-opacity"
                                        whileHover={{ scale: 1.1 }}
                                        whileTap={{ scale: 0.9 }}
                                      >
                                        <Copy className="w-3.5 h-3.5" />
                                      </motion.button>
                                    </Tooltip>
                                  </div>
                                )}
                                
                                {cert.files.key && (
                                  <div className="flex items-center justify-between p-2.5 bg-dark-900/50 rounded-lg group/file">
                                    <div className="flex items-center gap-2 min-w-0">
                                      <span className="text-xs font-medium text-warning w-20 flex-shrink-0">.key</span>
                                      <span className="text-xs text-dark-400 font-mono truncate">{cert.files.key}</span>
                                    </div>
                                    <Tooltip label={t('common.copy')}>
                                      <motion.button
                                        onClick={() => copyToClipboard(cert.files!.key!)}
                                        className="p-1.5 hover:bg-dark-700 rounded text-dark-500 hover:text-dark-300 opacity-60 group-hover/file:opacity-100 transition-opacity"
                                        whileHover={{ scale: 1.1 }}
                                        whileTap={{ scale: 0.9 }}
                                      >
                                        <Copy className="w-3.5 h-3.5" />
                                      </motion.button>
                                    </Tooltip>
                                  </div>
                                )}
                                
                                {cert.files.fullchain && (
                                  <div className="flex items-center justify-between p-2.5 bg-dark-900/50 rounded-lg group/file">
                                    <div className="flex items-center gap-2 min-w-0">
                                      <span className="text-xs font-medium text-success w-20 flex-shrink-0">fullchain</span>
                                      <span className="text-xs text-dark-400 font-mono truncate">{cert.files.fullchain}</span>
                                    </div>
                                    <Tooltip label={t('common.copy')}>
                                      <motion.button
                                        onClick={() => copyToClipboard(cert.files!.fullchain!)}
                                        className="p-1.5 hover:bg-dark-700 rounded text-dark-500 hover:text-dark-300 opacity-60 group-hover/file:opacity-100 transition-opacity"
                                        whileHover={{ scale: 1.1 }}
                                        whileTap={{ scale: 0.9 }}
                                      >
                                        <Copy className="w-3.5 h-3.5" />
                                      </motion.button>
                                    </Tooltip>
                                  </div>
                                )}
                                
                                {cert.files.cert && (
                                  <div className="flex items-center justify-between p-2.5 bg-dark-900/50 rounded-lg group/file">
                                    <div className="flex items-center gap-2 min-w-0">
                                      <span className="text-xs font-medium text-blue-400 w-20 flex-shrink-0">.crt</span>
                                      <span className="text-xs text-dark-400 font-mono truncate">{cert.files.cert}</span>
                                    </div>
                                    <Tooltip label={t('common.copy')}>
                                      <motion.button
                                        onClick={() => copyToClipboard(cert.files!.cert!)}
                                        className="p-1.5 hover:bg-dark-700 rounded text-dark-500 hover:text-dark-300 opacity-60 group-hover/file:opacity-100 transition-opacity"
                                        whileHover={{ scale: 1.1 }}
                                        whileTap={{ scale: 0.9 }}
                                      >
                                        <Copy className="w-3.5 h-3.5" />
                                      </motion.button>
                                    </Tooltip>
                                  </div>
                                )}
                                
                                {cert.files.chain && (
                                  <div className="flex items-center justify-between p-2.5 bg-dark-900/50 rounded-lg group/file">
                                    <div className="flex items-center gap-2 min-w-0">
                                      <span className="text-xs font-medium text-purple-400 w-20 flex-shrink-0">chain</span>
                                      <span className="text-xs text-dark-400 font-mono truncate">{cert.files.chain}</span>
                                    </div>
                                    <Tooltip label={t('common.copy')}>
                                      <motion.button
                                        onClick={() => copyToClipboard(cert.files!.chain!)}
                                        className="p-1.5 hover:bg-dark-700 rounded text-dark-500 hover:text-dark-300 opacity-60 group-hover/file:opacity-100 transition-opacity"
                                        whileHover={{ scale: 1.1 }}
                                        whileTap={{ scale: 0.9 }}
                                      >
                                        <Copy className="w-3.5 h-3.5" />
                                      </motion.button>
                                    </Tooltip>
                                  </div>
                                )}
                              </div>
                            </motion.div>
                          )}
                        </AnimatePresence>
                      </motion.div>
                    )
                  })}
                </motion.div>
              )}
              
              {/* Certificate Renewal Log */}
              <AnimatePresence>
                {renewLog && (
                  <motion.div 
                    className={`mt-4 rounded-xl text-sm overflow-hidden ${
                      renewLog.success 
                        ? 'bg-success/10 border border-success/20' 
                        : 'bg-danger/10 border border-danger/20'
                    }`}
                    initial={{ opacity: 0, y: -10 }}
                    animate={{ opacity: 1, y: 0 }}
                    exit={{ opacity: 0, y: -10 }}
                  >
                    <div className="flex items-center justify-between p-4">
                      <div className="flex items-center gap-3">
                        {renewLog.success ? (
                          <CheckCircle2 className="w-4 h-4 text-success flex-shrink-0" />
                        ) : (
                          <AlertTriangle className="w-4 h-4 text-danger flex-shrink-0" />
                        )}
                        <span className={renewLog.success ? 'text-success' : 'text-danger'}>
                          {renewLog.success ? t('haproxy.renew_success') : t('haproxy.renewal_failed')} ({renewLog.domain})
                        </span>
                      </div>
                      <div className="flex items-center gap-2">
                        {renewLog.log && (
                          <motion.button
                            onClick={() => setRenewLogExpanded(!renewLogExpanded)}
                            className={`flex items-center gap-1 text-xs px-2 py-1 rounded-lg transition-colors ${
                              renewLog.success ? 'hover:bg-success/20' : 'hover:bg-danger/20'
                            }`}
                            whileHover={{ scale: 1.05 }}
                            whileTap={{ scale: 0.95 }}
                          >
                            {renewLogExpanded ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
                            {renewLogExpanded ? t('firewall.hide') : t('firewall.details')}
                          </motion.button>
                        )}
                        <motion.button
                          onClick={() => setRenewLog(null)}
                          className={`p-1 rounded transition-colors ${
                            renewLog.success ? 'hover:bg-success/20' : 'hover:bg-danger/20'
                          }`}
                          whileHover={{ scale: 1.1 }}
                        >
                          <X className="w-3.5 h-3.5" />
                        </motion.button>
                      </div>
                    </div>
                    <AnimatePresence>
                      {renewLogExpanded && renewLog.log && (
                        <motion.div
                          initial={{ height: 0, opacity: 0 }}
                          animate={{ height: 'auto', opacity: 1 }}
                          exit={{ height: 0, opacity: 0 }}
                          className={`border-t ${renewLog.success ? 'border-success/20' : 'border-danger/20'}`}
                        >
                          <pre className={`p-4 text-xs overflow-auto max-h-64 whitespace-pre-wrap ${
                            renewLog.success ? 'text-success/80 bg-success/5' : 'text-danger/80 bg-danger/5'
                          }`}>
                            {renewLog.log}
                          </pre>
                        </motion.div>
                      )}
                    </AnimatePresence>
                  </motion.div>
                )}
              </AnimatePresence>
              </div>
              </div>
            </motion.div>
            
            {/* Config Editor Modal */}
            <AnimatePresence>
              {showConfigModal && (
                <motion.div
                  className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-dark-950/80 backdrop-blur-sm"
                  initial={{ opacity: 0 }}
                  animate={{ opacity: 1 }}
                  exit={{ opacity: 0 }}
                  onMouseDown={(e) => {
                    if (e.target === e.currentTarget) {
                      setConfigModalMouseDownOnOverlay(true)
                    }
                  }}
                  onClick={(e) => {
                    if (e.target === e.currentTarget && configModalMouseDownOnOverlay) {
                      setShowConfigModal(false)
                    }
                    setConfigModalMouseDownOnOverlay(false)
                  }}
                >
                  <motion.div
                    className="bg-dark-900 border border-dark-700 rounded-2xl shadow-2xl w-full max-w-4xl max-h-[90vh] flex flex-col"
                    initial={{ opacity: 0, scale: 0.95, y: 20 }}
                    animate={{ opacity: 1, scale: 1, y: 0 }}
                    exit={{ opacity: 0, scale: 0.95, y: 20 }}
                    onMouseDown={() => setConfigModalMouseDownOnOverlay(false)}
                  >
                    {/* Modal Header */}
                    <div className="flex items-center justify-between p-5 border-b border-dark-700">
                      <div className="flex items-center gap-3">
                        <div className="w-10 h-10 rounded-xl bg-accent-500/10 flex items-center justify-center">
                          <Code className="w-5 h-5 text-accent-500" />
                        </div>
                        <div>
                          <h2 className="flex items-center gap-1 text-lg font-semibold text-dark-100">
                            {t('haproxy.config_editor')}
                            <FAQIcon screen="HAPROXY_CPU_AFFINITY" size="sm" />
                          </h2>
                          {configPath && (
                            <p className="text-xs text-dark-500 font-mono">{configPath}</p>
                          )}
                        </div>
                      </div>
                      <motion.button
                        onClick={() => setShowConfigModal(false)}
                        className="p-2 hover:bg-dark-800 rounded-lg text-dark-400 transition-colors"
                        whileHover={{ scale: 1.1, rotate: 90 }}
                        whileTap={{ scale: 0.9 }}
                      >
                        <X className="w-5 h-5" />
                      </motion.button>
                    </div>
                    
                    {/* Modal Body */}
                    <div className="flex-1 overflow-hidden p-5">
                      {configLoading ? (
                        <div className="flex items-center justify-center h-64">
                          <div className="flex items-center gap-3 text-dark-400">
                            <Loader2 className="w-5 h-5 animate-spin" />
                            {t('haproxy.config_loading')}
                          </div>
                        </div>
                      ) : configCopyMissing ? (
                        <div className="flex items-center justify-center h-64">
                          <NoSavedAnswerNote />
                        </div>
                      ) : (
                        <>
                          {configSavedAt && <SavedAnswerNote savedAt={configSavedAt} />}
                          <pre className="w-full h-[50vh] bg-dark-950 border border-dark-700 rounded-xl p-4
                                       font-mono text-sm text-dark-200 overflow-auto
                                       scrollbar-thin scrollbar-thumb-dark-700 scrollbar-track-transparent whitespace-pre"
                          >{configContent}</pre>
                        </>
                      )}
                      
                      {/* Status messages */}
                      <AnimatePresence>
                        {configError && (
                          <motion.div
                            className="mt-3 p-3 bg-danger/10 border border-danger/20 rounded-xl text-danger text-sm flex items-center gap-2"
                            initial={{ opacity: 0, y: -10 }}
                            animate={{ opacity: 1, y: 0 }}
                            exit={{ opacity: 0, y: -10 }}
                          >
                            <AlertTriangle className="w-4 h-4 flex-shrink-0" />
                            {configError}
                          </motion.div>
                        )}
                      </AnimatePresence>
                    </div>
                    
                    {/* Modal Footer */}
                    <div className="flex items-center justify-end gap-3 p-5 border-t border-dark-700">
                      <motion.button
                        onClick={() => setShowConfigModal(false)}
                        className="btn btn-ghost"
                        whileHover={{ scale: 1.02 }}
                        whileTap={{ scale: 0.98 }}
                      >
                        {t('common.close')}
                      </motion.button>
                    </div>
                  </motion.div>
                </motion.div>
              )}
            </AnimatePresence>
            
            </>}

            {/* Firewall Rules */}
            <motion.div 
              className="card mt-6"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4 }}
            >
              <div className="flex items-center justify-between mb-5">
                <button 
                  onClick={() => toggleSection('firewall')}
                  className="flex items-center gap-2 hover:opacity-80 transition-opacity"
                >
                  <motion.div
                    animate={{ rotate: collapsedSections.firewall ? -90 : 0 }}
                    transition={{ duration: 0.2 }}
                  >
                    <ChevronDown className="w-5 h-5 text-dark-400" />
                  </motion.div>
                  <h2 className="text-lg font-semibold text-dark-100 flex items-center gap-2">
                    <Flame className="w-5 h-5 text-orange-500" />
                    {t('firewall.title')}
                  </h2>
                  <span className={`px-2 py-0.5 rounded text-xs font-medium ${
                    firewallActive 
                      ? 'bg-success/10 text-success border border-success/20' 
                      : 'bg-dark-700 text-dark-400 border border-dark-600'
                  }`}>
                    {firewallActive ? t('firewall.active') : t('firewall.inactive')}
                  </span>
                  <span className="text-sm text-dark-500">({filteredFirewallRules.length})</span>
                </button>
                <div className="flex items-center gap-2">
                  <FAQIcon screen="HAPROXY_FIREWALL" />
                  {firewallActive ? (
                    <motion.button
                      onClick={handleDisableFirewall}
                      disabled={!!actionLoading || nodeSilent}
                      className="btn btn-danger text-sm"
                      whileHover={{ scale: 1.02 }}
                      whileTap={{ scale: 0.98 }}
                    >
                      {actionLoading === 'disable-fw' ? (
                        <Loader2 className="w-4 h-4 animate-spin" />
                      ) : (
                        <Square className="w-4 h-4" />
                      )}
                      {t('firewall.disable')}
                    </motion.button>
                  ) : (
                    <motion.button
                      onClick={handleEnableFirewall}
                      disabled={!!actionLoading || nodeSilent}
                      className="btn btn-success text-sm"
                      whileHover={{ scale: 1.02 }}
                      whileTap={{ scale: 0.98 }}
                    >
                      {actionLoading === 'enable-fw' ? (
                        <Loader2 className="w-4 h-4 animate-spin" />
                      ) : (
                        <Play className="w-4 h-4" />
                      )}
                      {t('firewall.enable')}
                    </motion.button>
                  )}
                  <motion.button
                    onClick={() => {
                      setShowFirewallForm(true)
                      setFirewallForm({ port: '', protocol: 'any', action: 'allow', from_ip: '', direction: 'in' })
                      setFirewallFormError('')
                      setFirewallErrorLog(null)
                    }}
                    disabled={nodeSilent}
                    className="btn btn-primary text-sm"
                    whileHover={{ scale: 1.02 }}
                    whileTap={{ scale: 0.98 }}
                  >
                    <Plus className="w-4 h-4" />
                    {t('firewall.open_port')}
                  </motion.button>
                </div>
              </div>
              
              <div className={`collapse-grid ${!collapsedSections.firewall ? 'open' : ''}`}>
              <div className="collapse-content">
              {/* Firewall Error Display (outside form) */}
              <AnimatePresence>
                {firewallFormError && !showFirewallForm && (
                  <motion.div 
                    className="mb-4 bg-danger/10 border border-danger/20 rounded-xl text-danger text-sm overflow-hidden"
                    initial={{ opacity: 0, y: -10 }}
                    animate={{ opacity: 1, y: 0 }}
                    exit={{ opacity: 0, y: -10 }}
                  >
                    <div className="flex items-center justify-between p-4">
                      <div className="flex items-center gap-3">
                        <AlertTriangle className="w-4 h-4 flex-shrink-0" />
                        <span>{firewallFormError}</span>
                      </div>
                      <div className="flex items-center gap-2">
                        {firewallErrorLog && (
                          <motion.button
                            onClick={() => setFirewallErrorExpanded(!firewallErrorExpanded)}
                            className="flex items-center gap-1 text-xs px-2 py-1 hover:bg-danger/20 rounded-lg transition-colors"
                            whileHover={{ scale: 1.05 }}
                            whileTap={{ scale: 0.95 }}
                          >
                            {firewallErrorExpanded ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
                            {firewallErrorExpanded ? t('common.hide') : t('common.details')}
                          </motion.button>
                        )}
                        <motion.button
                          onClick={() => {
                            setFirewallFormError('')
                            setFirewallErrorLog(null)
                          }}
                          className="p-1 hover:bg-danger/20 rounded transition-colors"
                          whileHover={{ scale: 1.1 }}
                        >
                          <X className="w-3.5 h-3.5" />
                        </motion.button>
                      </div>
                    </div>
                    <AnimatePresence>
                      {firewallErrorExpanded && firewallErrorLog && (
                        <motion.div
                          initial={{ height: 0, opacity: 0 }}
                          animate={{ height: 'auto', opacity: 1 }}
                          exit={{ height: 0, opacity: 0 }}
                          className="border-t border-danger/20"
                        >
                          <pre className="p-4 text-xs overflow-auto max-h-64 whitespace-pre-wrap text-danger/80 bg-danger/5">
                            {firewallErrorLog}
                          </pre>
                        </motion.div>
                      )}
                    </AnimatePresence>
                  </motion.div>
                )}
              </AnimatePresence>
              
              {/* Firewall Form */}
              <AnimatePresence>
                {showFirewallForm && (
                  <motion.div 
                    className="mb-6 p-5 bg-dark-800/50 rounded-xl border border-dark-700/50"
                    initial={{ opacity: 0, height: 0 }}
                    animate={{ opacity: 1, height: 'auto' }}
                    exit={{ opacity: 0, height: 0 }}
                    transition={{ duration: 0.3 }}
                  >
                    <div className="flex items-center justify-between mb-4">
                      <h3 className="font-medium text-dark-200 flex items-center gap-2">
                        <Plus className="w-4 h-4 text-orange-500" />
                        {t('firewall.open_port')}
                      </h3>
                      <motion.button
                        onClick={() => {
                          setShowFirewallForm(false)
                          setFirewallFormError('')
                          setFirewallErrorLog(null)
                        }}
                        className="p-2 hover:bg-dark-700 rounded-lg text-dark-400 transition-colors"
                        whileHover={{ scale: 1.1, rotate: 90 }}
                        whileTap={{ scale: 0.9 }}
                      >
                        <X className="w-5 h-5" />
                      </motion.button>
                    </div>
                    
                    <AnimatePresence>
                      {firewallFormError && (
                        <motion.div 
                          className="mb-4 bg-danger/10 border border-danger/20 rounded-xl text-danger text-sm overflow-hidden"
                          initial={{ opacity: 0, y: -10 }}
                          animate={{ opacity: 1, y: 0 }}
                          exit={{ opacity: 0, y: -10 }}
                        >
                          <div className="flex items-center justify-between p-4">
                            <div className="flex items-center gap-3">
                              <AlertTriangle className="w-4 h-4 flex-shrink-0" />
                              <span>{firewallFormError}</span>
                            </div>
                            {firewallErrorLog && (
                              <motion.button
                                onClick={() => setFirewallErrorExpanded(!firewallErrorExpanded)}
                                className="flex items-center gap-1 text-xs px-2 py-1 hover:bg-danger/20 rounded-lg transition-colors"
                                whileHover={{ scale: 1.05 }}
                                whileTap={{ scale: 0.95 }}
                              >
                                {firewallErrorExpanded ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
                                {firewallErrorExpanded ? t('firewall.hide') : t('firewall.details')}
                              </motion.button>
                            )}
                          </div>
                          <AnimatePresence>
                            {firewallErrorExpanded && firewallErrorLog && (
                              <motion.div
                                initial={{ height: 0, opacity: 0 }}
                                animate={{ height: 'auto', opacity: 1 }}
                                exit={{ height: 0, opacity: 0 }}
                                className="border-t border-danger/20"
                              >
                                <pre className="p-4 text-xs overflow-auto max-h-64 whitespace-pre-wrap text-danger/80 bg-danger/5">
                                  {firewallErrorLog}
                                </pre>
                              </motion.div>
                            )}
                          </AnimatePresence>
                        </motion.div>
                      )}
                    </AnimatePresence>
                    
                    <form onSubmit={handleAddFirewallRule} className="space-y-4">
                      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
                        <div>
                          <label className="block text-sm text-dark-400 mb-2">{t('firewall.port')}</label>
                          <input
                            type="number"
                            value={firewallForm.port}
                            onChange={(e) => setFirewallForm(f => ({ ...f, port: e.target.value }))}
                            placeholder="80"
                            className="input"
                            min="1"
                            max="65535"
                            required
                          />
                        </div>
                        <div>
                          <label className="block text-sm text-dark-400 mb-2">{t('firewall.protocol')}</label>
                          <select
                            value={firewallForm.protocol}
                            onChange={(e) => setFirewallForm(f => ({ ...f, protocol: e.target.value as 'tcp' | 'udp' | 'any' }))}
                            className="input"
                          >
                            <option value="tcp">TCP</option>
                            <option value="udp">UDP</option>
                            <option value="any">Any</option>
                          </select>
                        </div>
                        <div>
                          <label className="block text-sm text-dark-400 mb-2">{t('firewall.action')}</label>
                          <select
                            value={firewallForm.action}
                            onChange={(e) => setFirewallForm(f => ({ ...f, action: e.target.value as 'allow' | 'deny' }))}
                            className="input"
                          >
                            <option value="allow">{t('firewall.allow')}</option>
                            <option value="deny">{t('firewall.deny')}</option>
                          </select>
                        </div>
                      </div>
                      
                      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                        <div>
                          <label className="block text-sm text-dark-400 mb-2">{t('firewall.from')} (IP)</label>
                          <input
                            type="text"
                            value={firewallForm.from_ip}
                            onChange={(e) => setFirewallForm(f => ({ ...f, from_ip: e.target.value }))}
                            placeholder={t('firewall.from_placeholder')}
                            className="input"
                          />
                          <p className="text-xs text-dark-500 mt-1">{t('firewall.from_hint')}</p>
                        </div>
                        <div>
                          <label className="block text-sm text-dark-400 mb-2">{t('firewall.direction')}</label>
                          <select
                            value={firewallForm.direction}
                            onChange={(e) => setFirewallForm(f => ({ ...f, direction: e.target.value as 'in' | 'out' }))}
                            className="input"
                          >
                            <option value="in">{t('firewall.direction_in')}</option>
                            <option value="out">{t('firewall.direction_out')}</option>
                          </select>
                        </div>
                      </div>
                      
                      <div className="flex gap-3 pt-2">
                        <motion.button
                          type="submit"
                          disabled={actionLoading === 'add-fw-rule' || nodeSilent}
                          className="btn btn-primary"
                          whileHover={{ scale: 1.02 }}
                          whileTap={{ scale: 0.98 }}
                        >
                          {actionLoading === 'add-fw-rule' ? (
                            <motion.div
                              animate={{ rotate: 360 }}
                              transition={{ duration: 1, repeat: Infinity, ease: 'linear' }}
                            >
                              <Loader2 className="w-4 h-4" />
                            </motion.div>
                          ) : (
                            t('firewall.open_port')
                          )}
                        </motion.button>
                      </div>
                    </form>
                  </motion.div>
                )}
              </AnimatePresence>
              
              {firewallRules.length === 0 ? (
                <motion.div 
                  className="text-center py-12 text-dark-500"
                  initial={{ opacity: 0 }}
                  animate={{ opacity: 1 }}
                >
                  <motion.div
                    animate={{ y: [0, -5, 0] }}
                    transition={{ duration: 3, repeat: Infinity }}
                  >
                    <Flame className="w-12 h-12 mx-auto mb-3 opacity-50" />
                  </motion.div>
                  <p>{t('firewall.no_rules')}</p>
                </motion.div>
              ) : (
                <motion.div className="space-y-3" initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
                  {filteredFirewallRules.map((rule, index) => (
                    <motion.div
                      key={`${rule.port}-${rule.protocol}-${rule.number}`}
                      className="flex items-center justify-between p-4 bg-dark-800/50 rounded-xl border border-dark-700/30 group hover:border-dark-600 transition-all"
                      initial={{ opacity: 0, y: 20 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ delay: index * 0.05 }}
                      whileHover={{ scale: 1.01 }}
                    >
                      <div className="flex items-center gap-4">
                        <motion.div 
                          className={`w-12 h-12 rounded-xl flex items-center justify-center ${
                            rule.action === 'ALLOW' ? 'bg-success/10' : 'bg-danger/10'
                          }`}
                          whileHover={{ rotate: 5, scale: 1.05 }}
                        >
                          <Flame className={`w-5 h-5 ${
                            rule.action === 'ALLOW' ? 'text-success' : 'text-danger'
                          }`} />
                        </motion.div>
                        <div>
                          <p className="font-medium text-dark-100 group-hover:text-white transition-colors font-mono">
                            {t('firewall.port')} {rule.port}
                          </p>
                          <p className="text-sm text-dark-500">
                            {rule.protocol.toUpperCase()} • {rule.from_ip} • {rule.direction}
                          </p>
                        </div>
                      </div>
                      
                      <div className="flex items-center gap-2">
                        <span className={`px-2.5 py-1 rounded-lg text-xs font-medium ${
                          rule.action === 'ALLOW' 
                            ? 'bg-success/10 text-success border border-success/20' 
                            : 'bg-danger/10 text-danger border border-danger/20'
                        }`}>
                          {rule.action}
                        </span>
                        <Tooltip label={t('firewall.close_port')}>
                          <motion.button
                            onClick={() => handleDeleteFirewallRule(rule.number, rule.port, rule.protocol)}
                            disabled={actionLoading === `delete-fw-${rule.number}` || nodeSilent}
                            className="btn btn-ghost p-2.5 text-danger hover:bg-danger/10"
                            whileHover={{ scale: 1.1 }}
                            whileTap={{ scale: 0.9 }}
                          >
                            {actionLoading === `delete-fw-${rule.number}` ? (
                              <motion.div
                                animate={{ rotate: 360 }}
                                transition={{ duration: 1, repeat: Infinity, ease: 'linear' }}
                              >
                                <Loader2 className="w-4 h-4" />
                              </motion.div>
                            ) : (
                              <Trash2 className="w-4 h-4" />
                            )}
                          </motion.button>
                        </Tooltip>
                      </div>
                    </motion.div>
                  ))}
                </motion.div>
              )}
              </div>
              </div>
            </motion.div>
            
          </motion.div>
        )}
      </AnimatePresence>
      
    </motion.div>
  )
}
