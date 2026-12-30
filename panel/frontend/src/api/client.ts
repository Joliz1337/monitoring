import axios, { AxiosError, AxiosRequestConfig, AxiosResponse, InternalAxiosRequestConfig } from 'axios'
import type { ChartGap } from '../utils/chartUtils'

const DEFAULT_TIMEOUT_MS = 30000

declare module 'axios' {
  interface AxiosRequestConfig {
    // Без автоповтора: у ноды со сбоящей связью три попытки подряд — это минута
    // пустого экрана, а страница и так покажет «не ответил» с кнопкой повтора
    skipRetry?: boolean
  }
}

const api = axios.create({
  baseURL: '/api',
  withCredentials: true,
  timeout: DEFAULT_TIMEOUT_MS,
  headers: {
    'Content-Type': 'application/json',
  },
})

const MAX_RETRIES = 2
const RETRYABLE_STATUSES = new Set([502, 503, 504])

interface RetryableConfig extends InternalAxiosRequestConfig {
  __retryCount?: number
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

function resolveTimeout(url: string): number {
  if (url.includes('/backup')) return 300_000
  if (url.includes('/system/update') || url.includes('/wildcard-ssl')) return 180_000
  if (
    url.includes('/metrics') ||
    url.endsWith('/haproxy/status') ||
    url.endsWith('/haproxy/stats') ||
    url.includes('/auth/check')
  ) {
    return 15_000
  }
  return DEFAULT_TIMEOUT_MS
}

api.interceptors.request.use((config) => {
  const url = config.url || ''
  if (config.timeout === DEFAULT_TIMEOUT_MS || config.timeout === undefined) {
    config.timeout = resolveTimeout(url)
  }
  return config
})

api.interceptors.response.use(
  (response) => response,
  async (error: AxiosError) => {
    if (error.response?.status === 401) {
      const currentPath = window.location.pathname
      const uid = currentPath.split('/')[1]
      if (uid && !currentPath.includes('/login')) {
        window.location.href = `/${uid}/login`
      }
      return Promise.reject(error)
    }

    const config = error.config as RetryableConfig | undefined
    const method = config?.method?.toLowerCase()
    const status = error.response?.status
    const shouldRetry =
      config &&
      !config.skipRetry &&
      method === 'get' &&
      (status === undefined || RETRYABLE_STATUSES.has(status)) &&
      (config.__retryCount ?? 0) < MAX_RETRIES

    if (shouldRetry) {
      config.__retryCount = (config.__retryCount ?? 0) + 1
      const delay = 300 * Math.pow(2, config.__retryCount - 1)
      await sleep(delay)
      return api.request(config)
    }

    return Promise.reject(error)
  }
)

// GET request deduplication: if the same GET is already in-flight, reuse its promise
const inflightGets = new Map<string, Promise<AxiosResponse>>()
const originalGet = api.get.bind(api)
api.get = function <T = unknown>(url: string, config?: AxiosRequestConfig): Promise<AxiosResponse<T>> {
  const paramsKey = JSON.stringify(config?.params ?? {})
  const acceptKey = (config?.headers?.['Accept'] as string | undefined) ?? ''
  const key = `${url}|${paramsKey}|${acceptKey}`
  const existing = inflightGets.get(key)
  if (existing) return existing as Promise<AxiosResponse<T>>

  const promise = originalGet<T>(url, config).finally(() => {
    inflightGets.delete(key)
  })
  inflightGets.set(key, promise as Promise<AxiosResponse>)
  return promise
} as typeof api.get

// Разделы API ноды, которые её владелец может закрыть через NODE_CAPABILITIES.
// Порядок задаёт и порядок перечисления в подсказках интерфейса.
export const NODE_CAPABILITY_DOMAINS = [
  'traffic', 'haproxy', 'firewall', 'ipset', 'ssh',
  'ssl', 'antiddos', 'remnawave', 'system', 'exec', 'dnat',
] as const
export type NodeCapabilityDomain = (typeof NODE_CAPABILITY_DOMAINS)[number]

export const CAP_MODE = { FULL: 'rw', READ: 'ro', NONE: 'no' } as const
export type NodeCapabilityMode = (typeof CAP_MODE)[keyof typeof CAP_MODE]

/** null — нода без ограничений (в том числе любая нода старой версии) */
export type NodeCapabilities = Partial<Record<NodeCapabilityDomain, NodeCapabilityMode>>

/** Основной адрес сервера молчит: панель держит связь через запасной */
export interface ReserveLink {
  address: string
  since: string
}

/** Запасные адреса связи сервера: вписанные оператором и названные самой нодой */
export interface ServerReserveLink {
  enabled: boolean
  /** false — нода на ключе API, запасной адрес ей не положен */
  usable: boolean
  /** false — нода на персональном сертификате, её адресам панель не верит */
  node_addresses_trusted: boolean
  addresses: { address: string; manual: boolean }[]
  link: ReserveLink | null
}

export interface Server {
  id: number
  name: string
  url: string
  proxy_url?: string | null
  /** Запасные адреса связи, вписанные оператором: «ip» или «ip:порт» через запятую */
  reserve_link_addresses?: string | null
  reserve_link?: ReserveLink | null
  position: number
  is_active: boolean
  folder?: string | null
  note?: string | null
  last_seen?: string | null
  last_error?: string | null
  error_code?: number | null
  status?: 'online' | 'offline' | 'loading' | 'error'
  pki_enabled?: boolean
  uses_shared_cert?: boolean
  auth_kind?: 'shared' | 'dedicated' | 'per_server' | 'legacy'
  antiddos_emergency_mode?: boolean
  has_xray_node?: boolean
  node_capabilities?: NodeCapabilities | null
}

export interface TimezoneInfo {
  name: string
  offset: string
  offset_seconds: number
}

export interface CertificateExpiry {
  domain: string
  days_left: number
  expiry_date: string
  expired: boolean
}

/** Средние и пики за окно с прошлого опроса — нода отдаёт их только коллектору панели */
export interface NodeWindow {
  window_sec: number
  samples: number
  cpu_avg: number
  cpu_max: number
  per_cpu_avg: number[]
  net_rx_avg: number
  net_tx_avg: number
  net_rx_max: number
  net_tx_max: number
  disk_read_avg: number
  disk_write_avg: number
}

// free — остаток быстрой половины (fast_capacity − fast_held); у нод до 10.30.0
// fast_* нет, и free там считан от всего диапазона
export interface EphemeralDestination {
  ip: string
  port: number
  used: number
  time_wait: number
  held: number
  fast_held?: number
  free: number
}

// Направления отсортированы по занятому: первое — ближайшее к потолку.
// Остатка у самого адреса нет — он есть только у направления
export interface EphemeralSource {
  ip: string
  used: number
  time_wait: number
  destinations_total: number
  destinations: EphemeralDestination[]
}

// Потолок исходящих соединений — на пару «наш адрес → адрес:порт цели», а не на хост.
// fast_capacity — порты первого прохода connect() (чётности нижней границы):
// когда они кончаются, каждое соединение перебирает их целиком
export interface EphemeralPorts {
  range_low: number
  range_high: number
  reserved: number
  capacity: number
  fast_capacity?: number
  tw_reuse: number
  sources: EphemeralSource[]
}

// Память по процессорным сокетам; на VPS обычно один узел
export interface NumaNode {
  node: number
  cpus: number
  memory_total: number
}

export interface ServerMetrics {
  timestamp: string
  server_name: string
  // Есть, только когда нода не отвечает: это её последний ответ из памяти панели,
  // а значение — момент этого ответа
  node_silent_since?: string
  reserve_link?: ReserveLink | null
  timezone?: TimezoneInfo
  window?: NodeWindow | null
  cpu: {
    cores_physical: number
    cores_logical: number
    model: string
    usage_percent: number
    per_cpu_percent: number[]
    load_avg_1: number
    load_avg_5: number
    load_avg_15: number
    frequency?: {
      current: number
      min: number
      max: number
    }
  }
  memory: {
    ram: {
      total: number
      used: number
      free: number
      available: number
      percent: number
    }
    swap: {
      total: number
      used: number
      free: number
      percent: number
    }
    numa_nodes?: NumaNode[]
  }
  disk: {
    partitions: Array<{
      device: string
      mountpoint: string
      fstype: string
      total: number
      used: number
      free: number
      percent: number
    }>
    io: Record<string, {
      read_bytes: number
      write_bytes: number
      read_bytes_per_sec: number
      write_bytes_per_sec: number
    }>
  }
  network: {
    interfaces: Array<{
      name: string
      rx_bytes: number
      tx_bytes: number
      rx_bytes_per_sec: number
      tx_bytes_per_sec: number
      rx_peak_per_sec?: number
      tx_peak_per_sec?: number
      is_up: boolean
      is_virtual?: boolean
      // public_address — под каким адресом в интернете приватный IPv4 выходит через NAT
      addresses?: Array<{ type: 'ipv4' | 'ipv6'; address: string; netmask?: string; public_address?: string | null }>
    }>
    total: {
      rx_bytes: number
      tx_bytes: number
      rx_bytes_per_sec: number
      tx_bytes_per_sec: number
      rx_peak_per_sec?: number
      tx_peak_per_sec?: number
    }
  }
  system: {
    hostname: string
    os: string
    kernel: string
    architecture: string
    boot_time: string
    uptime_seconds: number
    uptime_human: string
    connections: {
      established: number
      listen: number
      time_wait: number
    }
    connections_detailed?: {
      tcp: {
        total: number
        established: number
        listen: number
        time_wait: number
        close_wait: number
        syn_sent: number
        fin_wait: number
        other: number
      }
      udp: {
        total: number
      }
    }
    ephemeral_ports?: EphemeralPorts | null
  }
  processes: {
    total: number
    running: number
    sleeping: number
    top_by_cpu: Array<{
      pid: number
      name: string
      cpu_percent: number
      memory_percent: number
      status: string
    }>
    top_by_memory: Array<{
      pid: number
      name: string
      cpu_percent: number
      memory_percent: number
      status: string
    }>
  }
  certificates?: {
    count: number
    closest_expiry: CertificateExpiry | null
  }
}

// Срез ответа ноды в списке серверов (GET /servers?include_metrics=true): только то,
// что читают карточки дашборда, сводка парка, дерево инфраструктуры и поиск по IP.
// Полный ответ весил ~15 КБ на сервер — 30 МБ на 2000 нод при каждом опросе.
// Набор полей обязан совпадать с card_metrics() в backend/app/services/server_card_metrics.py:
// поля, которого там нет, в списке не будет. Полный ответ — proxyApi.getMetrics()
export interface ServerCardMetrics {
  cpu: Pick<
    ServerMetrics['cpu'],
    'usage_percent' | 'per_cpu_percent' | 'cores_logical' | 'load_avg_1' | 'load_avg_5' | 'load_avg_15'
  >
  memory: { ram: Pick<ServerMetrics['memory']['ram'], 'percent' | 'used' | 'total'> }
  // Только первый раздел — его показывает карточка
  disk: { partitions: Array<Pick<ServerMetrics['disk']['partitions'][number], 'percent' | 'used' | 'total'>> }
  network: {
    total: Pick<ServerMetrics['network']['total'], 'rx_bytes_per_sec' | 'tx_bytes_per_sec'> | null
    // Адреса для поиска: без виртуальных карт, петли и link-local; public_address — адрес за NAT
    interfaces: Array<{ addresses: Array<{ address: string; public_address?: string }> }>
  }
  system: Pick<ServerMetrics['system'], 'hostname' | 'os' | 'uptime_seconds'>
  certificates?: { closest_expiry: Pick<CertificateExpiry, 'domain' | 'days_left' | 'expired'> }
  window?: Pick<NodeWindow, 'cpu_avg' | 'per_cpu_avg' | 'net_rx_avg' | 'net_tx_avg'>
}

export interface HAProxyRule {
  name: string
  rule_type: 'tcp' | 'https'
  listen_port: number
  target_ip: string
  target_port: number
  cert_domain?: string
  target_ssl?: boolean
  send_proxy?: boolean
  accept_proxy?: boolean
  use_wildcard?: boolean
}

export interface HAProxyStatus {
  running: boolean
  config_valid: boolean
  config_message: string
}

export interface HAProxyStatRow {
  name: string
  kind: 'frontend' | 'backend' | 'server'
  status: string
  check_status: string | null
  addr: string | null
  scur: number
  smax: number
  slim: number | null
  stot: number
  rate: number
  rate_max: number
  bin: number
  bout: number
  econ: number | null
  eresp: number | null
  weight: number | null
  backup: boolean
  lastchg: number | null
  downtime: number | null
  // Потери до addr по проверке с ноды; нет у старых нод и у не-серверов
  probe?: LossProbeStats | null
  // Сервер выведен из балансировки автоотключением панели; у старых нод поля нет
  quarantined?: boolean
  // Запасная строка `<основная>_rsv_<IPv4>`: свой адрес релея, с которого она ходит к серверу
  reserve_exit?: string | null
}

export interface LossProbeStats {
  loss_pct: number
  rtt_ms: number | null
  samples: number
  // false — подключение проходит, а на проверку «как клиент» сервер не отвечает; нет поля или null — проверка не идёт
  answers?: boolean | null
}

export interface HAProxyProxyStats {
  name: string
  mode: string | null
  frontend: HAProxyStatRow | null
  backend: HAProxyStatRow | null
  servers: HAProxyStatRow[]
}

export type HAProxyStatsReason =
  | 'socket_not_configured'
  | 'haproxy_stopped'
  | 'socket_unavailable'
  | 'timeout'
  | 'error'

export interface HAProxyLiveStats {
  available: boolean
  reason?: HAProxyStatsReason | null
  message?: string | null
  haproxy_version?: string | null
  uptime_sec?: number | null
  curr_conns?: number | null
  proxies: HAProxyProxyStats[]
}

export interface CertificateFiles {
  pem: string | null
  key: string | null
  cert: string | null
  fullchain: string | null
  chain: string | null
}

export interface Certificate {
  domain: string
  expiry_date: string
  days_left: number
  expired: boolean
  combined_exists?: boolean
  cert_path?: string
  source?: 'letsencrypt' | 'custom'
  files?: CertificateFiles
}

export interface FirewallRule {
  number: number
  port: number
  protocol: string
  action: string
  from_ip: string
  direction: string
  ipv6: boolean
}

export interface FirewallActionResponse {
  success: boolean
  message: string
  error_log?: string
}

export interface TrafficSummary {
  days: number
  total: {
    rx_bytes: number
    tx_bytes: number
    days: number
  }
  by_interface: Array<{
    interface: string
    rx_bytes: number
    tx_bytes: number
  }>
  by_port: Array<{
    port: number
    rx_bytes: number
    tx_bytes: number
  }>
  // Трафик соединений, открытых клиентами к адресу ноды; свои исходящие не входят
  by_ip: Array<{
    ip: string
    rx_bytes: number
    tx_bytes: number
  }>
  tracked_ports: number[]
  // Сервер молчит: дни сводки отсчитаны от его последнего ответа (это он), а не от «сегодня»
  frozen_at?: string | null
}

export type TrafficImportStatus =
  | 'pending'
  | 'node_too_old'
  | 'imported'
  | 'purged'
  | 'empty'
  | 'failed'

export interface TrafficStatus {
  supported: boolean
  node_version: string | null
  min_version: string
  ips_supported: boolean
  min_ip_version: string
  import: {
    status: TrafficImportStatus
    imported_at: string | null
  }
  first_data_at: string | null
}

export type TrafficScope = 'total' | 'iface' | 'port' | 'ip'

// Скорость сейчас (null — нода её сейчас не отдаёт) и средняя скорость по часам
// за сутки, последняя точка — текущий час
export interface TrafficSpeedView {
  rx_bytes_per_sec: number | null
  tx_bytes_per_sec: number | null
  sparkline: Array<number | null>
}

export interface TrafficBreakdownRow extends TrafficSpeedView {
  key: string
}

// ratio = во сколько раз упал против того же времени вчера; null — трафик пропал совсем
export interface TrafficDrop {
  ratio: number | null
}

// Строка адреса — весь его трафик; clients — только соединения, открытые клиентами к адресу
export interface TrafficBreakdownIpRow extends TrafficBreakdownRow {
  clients: TrafficSpeedView & { drop: TrafficDrop | null }
}

export interface TrafficBreakdown {
  ips_supported: boolean
  node_version: string | null
  min_ip_version: string
  ips: TrafficBreakdownIpRow[]
  interfaces: TrafficBreakdownRow[]
  ports: TrafficBreakdownRow[]
}

// rx/tx = null означает бакет без покрытия — нода была недоступна, разрыв в ряду
export interface TrafficSeriesPoint {
  timestamp: string
  rx: number | null
  tx: number | null
}

export interface TrafficGap {
  from: string
  to: string
}

export interface TrafficSeries {
  period: string
  scope: TrafficScope
  key: string
  points: TrafficSeriesPoint[]
  gaps: TrafficGap[]
  // Сервер молчит: окно периода кончается на его последнем ответе
  frozen_at?: string | null
  // Часовых бакетов у молчащего сервера уже нет: точки — суточные за последний месяц
  coarser_than_period?: boolean
}

export const authApi = {
  login: (password: string) => api.post('/auth/login', { password }),
  logout: () => api.post('/auth/logout'),
  check: () => api.get('/auth/check'),
  validateUid: (uid: string) => api.post<{ valid: boolean }>('/auth/validate-uid', { uid }),
}

export interface ServerWithMetrics extends Server {
  metrics?: ServerCardMetrics | null
  status?: 'online' | 'offline' | 'loading' | 'error'
}

export interface RemnawaveCertProfile {
  id: number
  name: string
  created_at: string | null
}

// Фоновая задача установки ноды (GET /servers/deploy/jobs)
export interface DeployJobInfo {
  job_id: string
  name: string
  host: string
  status: 'running' | 'success' | 'error'
  exit_code: number | null
  server_id: number | null
  error: string | null
}

// Опрос задачи (GET /servers/deploy/{job_id}/status?offset=N): статус плюс строки
// лога начиная с offset; next_offset передаётся в следующий запрос
export interface DeployJobStatus extends DeployJobInfo {
  lines: string[]
  next_offset: number
}

// Установка ноды Remnawave на уже добавленный сервер: через агента ноды или по SSH через панель
export type RemnawaveInstallEvent =
  | { type: 'start'; name?: string }
  | { type: 'log'; line: string }
  | { type: 'error'; message: string }
  | { type: 'done'; status: 'success' | 'error'; exit_code: number | null }

export interface RemnawaveInstallJobInfo {
  job_id: string
  server_id: number
  name: string
  status: 'running' | 'success' | 'error'
  exit_code: number | null
  error: string | null
}

export const remnawaveInstallStreamUrl = (jobId: string) =>
  `/api/servers/remnawave-install/${jobId}/stream`

export const remnawaveInstallApi = {
  // via_panel — по SSH, всё качается через панель; ssh — разовые креды поверх сохранённых у сервера
  start: (
    serverId: number,
    body: {
      remnawave_cert_profile_id?: number | null
      remnawave_cert_inline?: string | null
      via_panel?: boolean
      ssh?: ImageDeliveryCreds
    },
  ) => api.post<{ job_id: string }>(`/servers/${serverId}/install-remnawave`, body),
  jobs: () => api.get<{ jobs: RemnawaveInstallJobInfo[] }>('/servers/remnawave-install/jobs'),
}

// Обновление HAProxy до новейшей официальной LTS-сборки — такая же фоновая задача, как установка Remnawave
export const haproxyUpgradeStreamUrl = (jobId: string) =>
  `/api/servers/haproxy-upgrade/${jobId}/stream`

export const haproxyUpgradeApi = {
  // via_panel — по SSH, пакеты качаются через панель; ssh — разовые креды поверх сохранённых у сервера
  start: (serverId: number, body?: { via_panel?: boolean; ssh?: ImageDeliveryCreds }) =>
    api.post<{ job_id: string }>(`/servers/${serverId}/haproxy-upgrade`, body),
  jobs: () => api.get<{ jobs: RemnawaveInstallJobInfo[] }>('/servers/haproxy-upgrade/jobs'),
}

// Проверка прокси-конфигураций: ссылки, JSON-конфиги и подписки
export type XrayTestSource = 'links' | 'json' | 'subscription'
export type XrayTestVerdict = 'ok' | 'degraded' | 'fail'

export interface XrayTestConfigPreview {
  index: number
  remark: string
  protocol: string
  address: string
  port: number
  sni: string | null
  transport: string
  security: string
  flow: string | null
  core: string | null
  unsupported: string | null
  link: string | null
}

export interface XrayTestLineError {
  line: number
  preview: string
  reason: string
}

export interface XrayTestParseResult {
  format: string | null
  dropped_sections: string[]
  configs: XrayTestConfigPreview[]
  errors: XrayTestLineError[]
}

export interface XrayTestCell {
  index: number
  remark: string
  location: string
  location_name: string
  protocol: string
  address: string
  port: number
  sni: string | null
  sni_from_config?: boolean
  transport: string
  security: string
  core: string | null
  verdict: XrayTestVerdict
  reason: string | null
  detail: string
  hint: string | null
  resolved_ip: string | null
  exit_ip: string | null
  exit_country: string | null
  exit_asn: string | null
  http_status: number | null
  dns_ms: number | null
  tcp_min_ms: number | null
  tcp_avg_ms: number | null
  tcp_jitter_ms: number | null
  handshake_ms: number | null
  rtt_ms: number | null
  speed_mbps: number | null
  speed_server: string | null
  tls: {
    reachable: boolean
    issuer: string | null
    subject: string | null
    not_after: string | null
    version: string | null
    alpn: string | null
    self_signed: boolean
    error: string | null
  } | null
}

export type XrayTestEvent =
  | { type: 'start'; total: number; location: string }
  // Тик тишины: держит соединение, пока идут долгие проверки
  | { type: 'ping'; done: number; total: number }
  | { type: 'log'; line: string }
  | ({ type: 'cell'; done: number } & XrayTestCell)
  | { type: 'done'; status: string; error: string | null; total: number; done: number;
      ok: number; degraded: number; fail: number }

export interface XrayTestJobInfo {
  job_id: string
  status: 'running' | 'success' | 'error' | 'cancelled'
  location: string
  error: string | null
  started_at: number
  total: number
  done: number
  ok: number
  degraded: number
  fail: number
}

export interface XrayTestCoreInfo {
  core: string
  selected: string
  resolved: string | null
  installed: string[]
  ready: boolean
  pinned: string
  error: string | null
}

export interface XrayTestCoreRelease {
  version: string
  tag: string
  prerelease: boolean
  published_at: string
  available: boolean
  size: number | null
  verifiable: boolean
  installed: boolean
}

export interface XrayTestClient {
  id: string
  title: string
  user_agent: string
  sends_hwid: boolean
}

export interface XrayTestSubscriptionProfile {
  id: number
  name: string
  kind: 'url' | 'links'
  payload: string
  client: string | null
  last_fetched_at: string | null
  last_count: number
}

export interface XrayTestSniSet {
  id: number
  name: string
  sni_list: string[]
}

export interface XrayTestRunSummary {
  id: number
  started_at: string | null
  finished_at: string | null
  source: string
  source_name: string | null
  location: string
  location_name: string | null
  status: string
  total: number
  ok: number
  degraded: number
  fail: number
}

export interface XrayTestRunRequest {
  source: XrayTestSource
  payload: string
  client?: string | null
  source_name?: string | null
  profile_id?: number | null
  selected?: number[] | null
  sni_list: string[]
  sync_transport_host: boolean
  include_original_sni: boolean
  locations: string[]
  full: boolean
  tls_inspect: boolean
  measure_speed: boolean
}

export const xrayTestStreamUrl = (jobId: string) => `/api/xray-test/jobs/${jobId}/stream`
export const xrayTestExportUrl = (jobId: string, fmt: string, includeDegraded: boolean) =>
  `/api/xray-test/jobs/${jobId}/export?fmt=${fmt}&include_degraded=${includeDegraded}`

export const xrayTestApi = {
  parse: (body: {
    source: XrayTestSource; payload: string;
    client?: string | null; profile_id?: number | null
  }) =>
    api.post<XrayTestParseResult>('/xray-test/parse', body),
  run: (body: XrayTestRunRequest) =>
    api.post<{ job_id: string; total: number }>('/xray-test/run', body),
  jobs: () => api.get<{ jobs: XrayTestJobInfo[] }>('/xray-test/jobs'),
  cancel: (jobId: string) => api.post(`/xray-test/jobs/${jobId}/cancel`),
  clients: () =>
    api.get<{ clients: XrayTestClient[]; default: string }>('/xray-test/clients'),
  cores: () => api.get<{ cores: XrayTestCoreInfo[]; arch: string }>('/xray-test/cores'),
  coreReleases: (core: string, refresh = false) =>
    api.get<{ releases: XrayTestCoreRelease[]; selected: string }>(
      `/xray-test/cores/releases?core=${encodeURIComponent(core)}&refresh=${refresh}`,
    ),
  setCoreVersion: (core: string, version: string) =>
    api.put<{ success: boolean; selected: string }>('/xray-test/cores/version', { core, version }),
  downloadCore: (core: string, version?: string) =>
    api.post<{ success: boolean; version: string }>(
      `/xray-test/cores/download?core=${encodeURIComponent(core)}` +
      (version ? `&version=${encodeURIComponent(version)}` : ''),
    ),
  deleteCoreVersion: (core: string, version: string) =>
    api.delete(`/xray-test/cores/${encodeURIComponent(core)}/${encodeURIComponent(version)}`),
  subscriptions: () =>
    api.get<{ profiles: XrayTestSubscriptionProfile[] }>('/xray-test/subscriptions'),
  createSubscription: (body: {
    name: string; kind: 'url' | 'links'; payload: string; client?: string | null
  }) => api.post<XrayTestSubscriptionProfile>('/xray-test/subscriptions', body),
  updateSubscription: (
    id: number,
    body: { name?: string; payload?: string; client?: string | null },
  ) => api.patch<XrayTestSubscriptionProfile>(`/xray-test/subscriptions/${id}`, body),
  deleteSubscription: (id: number) => api.delete(`/xray-test/subscriptions/${id}`),
  sniSets: () => api.get<{ profiles: XrayTestSniSet[] }>('/xray-test/sni-sets'),
  createSniSet: (body: { name: string; sni_list: string[] }) =>
    api.post<XrayTestSniSet>('/xray-test/sni-sets', body),
  updateSniSet: (id: number, body: { name?: string; sni_list?: string[] }) =>
    api.patch<XrayTestSniSet>(`/xray-test/sni-sets/${id}`, body),
  deleteSniSet: (id: number) => api.delete(`/xray-test/sni-sets/${id}`),
  history: (limit = 30) =>
    api.get<{ runs: XrayTestRunSummary[] }>(`/xray-test/history?limit=${limit}`),
  historyResults: (runId: number) =>
    api.get<{ results: XrayTestCell[] }>(`/xray-test/history/${runId}`),
  deleteHistoryRun: (runId: number) => api.delete(`/xray-test/history/${runId}`),
}

// Доставка образа ноды с панели по SSH (ноды под ТСПУ, без доступа к GHCR)
export type NodeImageDeliveryEvent =
  | { type: 'start'; host: string }
  | { type: 'log'; line: string }
  | { type: 'error'; message: string }
  | { type: 'done'; status: 'success' | 'error' }

export const imageDeliveryJobStreamUrl = (jobId: string) =>
  `/api/servers/deliver-image/${jobId}/stream`

export interface ImageDeliverySettings {
  image_delivery: 'auto' | 'ssh'
  ssh_host: string
  // действующие порт и пользователь: свои, папки или общие
  ssh_port: number
  ssh_user: string
  // откуда сервер берёт вход; null — входа нет ни на одном уровне
  ssh_access_level: 'server' | 'folder' | 'global' | null
  ssh_access_folder: string | null
  // свой вход сервера
  has_ssh_password: boolean
  has_ssh_private_key: boolean
}

export interface ImageDeliveryCreds {
  ssh_host?: string
  ssh_port?: number
  ssh_user?: string
  ssh_password?: string
  ssh_private_key?: string
  ssh_passphrase?: string
}

export type ImageDeliveryJobStatus = 'queued' | 'running' | 'success' | 'error'
export type ImageDeliveryStep = 'prepare' | 'upload' | 'load' | 'start'

export interface ImageDeliveryJobInfo {
  job_id: string
  server_id: number
  name: string
  host: string
  status: ImageDeliveryJobStatus
  error: string | null
  started_at: number
  finished_at: number | null
  // этап, пока доставка идёт; percent — прогресс заливки образа
  step: ImageDeliveryStep | null
  percent: number | null
}

export type NodeUpdateStep = 'download' | 'files' | 'images' | 'restart'

// Обновление ноды через агента, за итогом которого следит панель
export interface NodeUpdateProgress {
  server_id: number
  // null — нода этапы не сообщает (старый агент) или ещё не ответила
  step: NodeUpdateStep | null
  started_at: string
}

export type ImageDeliverySkipReason = 'no_creds' | 'no_host' | 'not_root' | 'not_found'

export interface ImageDeliveryBulkResult {
  started: { server_id: number; job_id: string }[]
  skipped: { server_id: number; name: string | null; reason: ImageDeliverySkipReason }[]
}

export const nodeImageApi = {
  getSettings: (id: number) =>
    api.get<ImageDeliverySettings>(`/servers/${id}/image-delivery`),
  setSettings: (id: number, data: ImageDeliveryCreds & { image_delivery?: string }) =>
    api.patch(`/servers/${id}/image-delivery`, data),
  deliver: (id: number, creds: ImageDeliveryCreds) =>
    api.post<{ job_id: string }>(`/servers/${id}/deliver-image`, creds),
  deliverBulk: (serverIds: number[], creds: Omit<ImageDeliveryCreds, 'ssh_host'>, saveCreds: boolean) =>
    api.post<ImageDeliveryBulkResult>('/servers/deliver-image/bulk', {
      server_ids: serverIds, save_creds: saveCreds, ...creds,
    }),
  jobs: () => api.get<{ jobs: ImageDeliveryJobInfo[] }>('/servers/deliver-image/jobs'),
}

// SSH-доступ панели к серверам: общий, для папки, свой у сервера. Секреты write-only —
// наружу только способ входа; прокси приходит без логина и пароля
export type SshAccessScope = 'global' | 'folders' | 'servers'
export type SshProxyMode = 'fallback' | 'always' | 'off'
export type SshAccessPart = 'login' | 'port' | 'proxy'
export type SshAccessLevelName = 'server' | 'folder' | 'global'

export interface SshAccessLevel {
  ssh_user: string | null
  ssh_port: number | null
  auth: 'password' | 'key' | null
  proxy: string | null
  proxy_mode: SshProxyMode | null
}

export interface SshAccessOverview {
  global: SshAccessLevel | null
  // servers === 0 — папка опустела, её доступ остался
  folders: (SshAccessLevel & { folder: string; servers: number })[]
  // серверы со своим входом или своим прокси
  servers: (SshAccessLevel & { server_id: number; name: string; folder: string | null })[]
  // откуда активные серверы берут вход
  summary: { total: number; server: number; folder: number; global: number; none: number }
  without_login: { server_id: number; name: string; folder: string | null }[]
  without_login_total: number
}

export interface SshAccessTarget {
  scope: SshAccessScope
  folders?: string[]
  server_ids?: number[]
}

// Поле не передано — не менять
export type SshAccessChange = Omit<ImageDeliveryCreds, 'ssh_host'> & {
  ssh_proxy?: string
  ssh_proxy_mode?: SshProxyMode
}

export type SshCheckStatus =
  | 'ok' | 'auth_failed' | 'unreachable' | 'host_key_changed' | 'bad_key' | 'no_creds' | 'not_root' | 'no_host'

export interface SshCheckFailure {
  server_id: number
  name: string
  status: SshCheckStatus
  detail: string | null
  // с какого уровня был вход, который не подошёл
  login_level: SshAccessLevelName | null
}

export interface SshCheckState {
  job_id: string
  status: 'running' | 'done' | 'cancelled'
  total: number
  done: number
  counts: Partial<Record<SshCheckStatus, number>>
  // успешные входы, которым понадобился прокси
  ok_via_proxy: number
  // не больше лимита бэкенда; counts — по всем серверам
  failed: SshCheckFailure[]
  started_at: number
  finished_at: number | null
}

export const sshAccessApi = {
  overview: () => api.get<SshAccessOverview>('/ssh-access'),
  save: (target: SshAccessTarget, change: SshAccessChange) =>
    api.put<{ changed: number }>('/ssh-access', { ...target, ...change }),
  clear: (target: SshAccessTarget, parts: SshAccessPart[]) =>
    api.post<{ changed: number }>('/ssh-access/clear', { ...target, parts }),
  startCheck: (target: SshAccessTarget) => api.post<{ job_id: string }>('/ssh-access/check', target),
  checkState: () => api.get<{ check: SshCheckState | null }>('/ssh-access/check'),
  cancelCheck: () => api.post<{ cancelled: boolean }>('/ssh-access/check/cancel'),
  forgetHostKeys: (serverIds: number[]) =>
    api.post<{ forgotten: number }>('/ssh-access/forget-host-keys', { server_ids: serverIds }),
}

export const serversApi = {
  list: (includeMetrics?: boolean) =>
    api.get<{ count: number; servers: ServerWithMetrics[] }>('/servers', {
      params: includeMetrics ? { include_metrics: true } : undefined
    }),
  create: (data: { name: string; url: string; proxy_url?: string | null; folder?: string | null }) =>
    api.post<{
      success: boolean
      server: Server
    }>('/servers', data),
  installerToken: () => api.get<{ token: string }>('/servers/installer-token'),
  migrationStatus: () =>
    api.get<{
      total: number
      shared: number
      dedicated: number
      per_server: number
      legacy: number
      needs_migration: number
    }>('/servers/migration-status'),
  confirmMigration: (id: number) =>
    api.post<{ success: boolean }>(`/servers/${id}/confirm-migration`),
  migrateAll: () =>
    api.post<{
      auto_migrated: { id: number; name: string }[]
      failed: { id: number; name: string; error: string }[]
      manual_required: { id: number; name: string }[]
      token: string | null
    }>('/servers/migrate-all'),
  update: (id: number, data: Partial<Server>) => api.put(`/servers/${id}`, data),
  reserveLink: (id: number) => api.get<ServerReserveLink>(`/servers/${id}/reserve-link`),
  delete: (id: number) => api.delete(`/servers/${id}`),
  reorder: (serverIds: number[]) => api.post('/servers/reorder', { server_ids: serverIds }),
  test: (id: number) => api.post<{ success: boolean; status: string; message?: string }>(`/servers/${id}/test`),
  moveToFolder: (serverIds: number[], folder: string | null) =>
    api.post<{ success: boolean; moved: number }>('/servers/move-to-folder', { server_ids: serverIds, folder }),
  renameFolder: (oldName: string, newName: string) =>
    api.post<{ success: boolean; renamed: number }>('/servers/folders/rename', { old_name: oldName, new_name: newName }),
  deleteFolder: (folderName: string) =>
    api.delete<{ success: boolean; unfoldered: number }>(`/servers/folders/${encodeURIComponent(folderName)}`),
  startDeploy: (body: unknown) =>
    api.post<{ job_id: string }>('/servers/deploy', body),
  // Команда установки для запуска руками — с теми же опциями, что в форме автоустановки
  deployCommand: (body: unknown) =>
    api.post<{ command: string }>('/servers/deploy/command', body),
  listDeployJobs: () =>
    api.get<{ jobs: DeployJobInfo[] }>('/servers/deploy/jobs'),
  deployJobStatus: (jobId: string, offset: number) =>
    api.get<DeployJobStatus>(`/servers/deploy/${jobId}/status`, { params: { offset } }),
  remnawaveCerts: () =>
    api.get<{ profiles: RemnawaveCertProfile[] }>('/servers/remnawave-certs'),
  saveRemnawaveCert: (name: string, secretKey: string) =>
    api.post<{ success: boolean; id: number; name: string }>('/servers/remnawave-certs', {
      name,
      secret_key: secretKey,
    }),
  deleteRemnawaveCert: (id: number) =>
    api.delete<{ success: boolean }>(`/servers/remnawave-certs/${id}`),
  // Сохранённый пароль root для автоустановки: панель отдаёт только факт наличия
  savedRootPassword: () =>
    api.get<{ saved: boolean }>('/servers/deploy/root-password'),
  saveRootPassword: (password: string) =>
    api.put<{ success: boolean }>('/servers/deploy/root-password', { password }),
  deleteSavedRootPassword: () =>
    api.delete<{ success: boolean }>('/servers/deploy/root-password'),
  // Сводная история всего парка под плитками дашборда, с folder — одной папки
  getFleetHistory: (period: string, folder?: string) =>
    api.get<FleetHistoryResponse>('/servers/fleet/history', { params: { period, folder } }),
}

// Точка сводки по парку: CPU и память — средневзвешенные по ёмкости нод,
// скорости — суммы. servers — сколько нод попало в точку; в маркере простоя
// панели он 0, а все метрики null, чтобы линия там рвалась.
export interface FleetHistoryPoint {
  timestamp: string
  servers: number
  cpu_usage: number | null
  max_cpu: number | null
  memory_percent: number | null
  max_memory_percent: number | null
  memory_used: number | null
  memory_total: number | null
  net_rx_bytes_per_sec: number | null
  max_net_rx_bytes_per_sec: number | null
  net_tx_bytes_per_sec: number | null
  max_net_tx_bytes_per_sec: number | null
}

export interface FleetHistoryResponse {
  period: HistoryPeriod
  data_source: HistoryDataSource
  bucket_sec: number
  from_time: string
  to_time: string
  count: number
  data: FleetHistoryPoint[]
  gaps: ChartGap[]
}

export interface NodeInstallKey {
  id: number
  name: string
  fingerprint: string
  expires_at: string
  created_at: string
  token: string
  install_command: string
}

export const installKeysApi = {
  list: () => api.get<{ keys: NodeInstallKey[] }>('/install-keys'),
  create: (name: string, validityDays: number) =>
    api.post<NodeInstallKey>('/install-keys', { name, validity_days: validityDays }),
  delete: (id: number) => api.delete<{ success: boolean }>(`/install-keys/${id}`),
}

export type HistoryPeriod = '1h' | '24h' | '7d' | '30d' | '365d'
export type HistoryDataSource = 'raw' | 'hour' | 'day'

// Единая схема точки для всех периодов: чего нет в источнике — null, не 0.
// Точка-маркер внутри простоя — все метрики null, data_points: 0.
export interface HistoryPoint {
  timestamp: string
  data_points: number
  cpu_usage: number | null
  max_cpu: number | null
  // Часть cpu_usage, которую забрал гипервизор хостера; null — нода steal не считает
  cpu_steal: number | null
  memory_percent: number | null
  max_memory_percent: number | null
  memory_used: number | null
  memory_available: number | null
  load_avg_1: number | null
  max_load: number | null
  net_rx_bytes_per_sec: number | null
  max_net_rx_bytes_per_sec: number | null
  net_tx_bytes_per_sec: number | null
  max_net_tx_bytes_per_sec: number | null
  disk_percent: number | null
  disk_read_bytes_per_sec: number | null
  disk_write_bytes_per_sec: number | null
  process_count: number | null
  tcp_established: number | null
  tcp_listen: number | null
  tcp_time_wait: number | null
  tcp_close_wait: number | null
  tcp_syn_sent: number | null
  tcp_syn_recv: number | null
  tcp_fin_wait: number | null
}

// Регулярная сетка бакетов: cores[ядро][бакет], null — бакет без замеров
export interface PerCpuHistory {
  bucket_sec: number
  timestamps: string[]
  cores: (number | null)[][]
}

export interface HistoryResponse {
  period: HistoryPeriod
  data_source: HistoryDataSource
  bucket_sec: number | null
  from_time: string
  to_time: string
  count: number
  data: HistoryPoint[]
  gaps: ChartGap[]
  // Нода молчит: окно периода кончается на её последнем ответе (это он), а не на «сейчас».
  // Оба поля необязательны — в кэше браузера лежат ответы, сохранённые до их появления
  frozen_at?: string | null
  // Источника периода у молчащей ноды уже нет: data_source — ближайший более грубый
  coarser_than_period?: boolean
  // undefined — блок не запрашивали, null — запрашивали, но истории по ядрам нет
  per_cpu?: PerCpuHistory | null
}

export const proxyApi = {
  // Returns cached metrics from panel's database (collected by background worker)
  getMetrics: (serverId: number) => api.get<ServerMetrics>(`/proxy/${serverId}/metrics`),
  // Returns live metrics directly from node (use sparingly, causes load)
  getLiveMetrics: (serverId: number) => api.get<ServerMetrics>(`/proxy/${serverId}/metrics/live`),
  // 1h — снапшоты как есть, 24h — бакеты 5 мин, 7d/30d — часовые, 365d — суточные.
  // include_per_cpu — блок per_cpu под тепловую карту, только для 1h/24h
  getHistory: (serverId: number, params: { period: string; include_per_cpu?: boolean }) =>
    api.get<HistoryResponse>(`/proxy/${serverId}/metrics/history`, { params }),
  
  // Cached HAProxy data (status, stats, rules, certs, firewall) - updated every 30s.
  // node_silent_since — нода молчит с этого момента, а cached_at — когда снята сама копия
  getHAProxyCached: (serverId: number) =>
    api.get<{ status?: HAProxyStatus; stats?: HAProxyLiveStats; rules?: { count: number; rules: HAProxyRule[] }; certs?: { certificates: Certificate[]; count: number }; firewall?: { rules: FirewallRule[]; count: number; active: boolean }; cached_at?: string; node_silent_since?: string }>(`/proxy/${serverId}/haproxy/cached`),

  getHAProxyStatus: (serverId: number) => api.get<HAProxyStatus>(`/proxy/${serverId}/haproxy/status`),
  getHAProxyStats: (serverId: number) => api.get<HAProxyLiveStats>(`/proxy/${serverId}/haproxy/stats`),
  getHAProxyRules: (serverId: number) => 
    api.get<{ count: number; rules: HAProxyRule[] }>(`/proxy/${serverId}/haproxy/rules`),
  reloadHAProxy: (serverId: number) => api.post(`/proxy/${serverId}/haproxy/reload`),
  restartHAProxy: (serverId: number) => api.post(`/proxy/${serverId}/haproxy/restart`),
  startHAProxy: (serverId: number) => api.post(`/proxy/${serverId}/haproxy/start`),
  stopHAProxy: (serverId: number) => api.post(`/proxy/${serverId}/haproxy/stop`),
  getHAProxyConfig: (serverId: number) =>
    api.get<{ content: string; path: string; saved_at?: string }>(`/proxy/${serverId}/haproxy/config`),
  
  getHAProxyCerts: (serverId: number) => 
    api.get<{ certificates: string[] }>(`/proxy/${serverId}/haproxy/certs`),
  getAllCerts: (serverId: number) =>
    api.get<{ certificates: Certificate[]; count: number }>(`/proxy/${serverId}/haproxy/certs/all`),
  generateCert: (serverId: number, data: { domain: string; email?: string; method?: string }) =>
    api.post(`/proxy/${serverId}/haproxy/certs/generate`, data),
  renewSingleCert: (serverId: number, domain: string) => 
    api.post<{ success: boolean; message: string; domain: string; output_log?: string }>(`/proxy/${serverId}/haproxy/certs/${domain}/renew`),
  deleteCert: (serverId: number, domain: string) =>
    api.delete(`/proxy/${serverId}/haproxy/certs/${domain}`),
  uploadCert: (serverId: number, data: { domain: string; cert_content: string; key_content: string }) =>
    api.post(`/proxy/${serverId}/haproxy/certs/upload`, data),
  
  // Firewall management
  getFirewallRules: (serverId: number) =>
    api.get<{ rules: FirewallRule[]; count: number; active: boolean }>(`/proxy/${serverId}/haproxy/firewall/rules`),
  addFirewallRule: (serverId: number, data: {
    port: number
    protocol: string
    action: 'allow' | 'deny'
    from_ip?: string | null
    direction: 'in' | 'out'
  }) => api.post<FirewallActionResponse>(`/proxy/${serverId}/haproxy/firewall/rule`, data),
  deleteFirewallRuleByNumber: (serverId: number, ruleNumber: number) =>
    api.delete<FirewallActionResponse>(`/proxy/${serverId}/haproxy/firewall/rule/${ruleNumber}`),
  enableFirewall: (serverId: number) =>
    api.post<FirewallActionResponse>(`/proxy/${serverId}/haproxy/firewall/enable`),
  disableFirewall: (serverId: number) =>
    api.post<FirewallActionResponse>(`/proxy/${serverId}/haproxy/firewall/disable`),

  // Лимит полосы (tc на ноде)
  getBandwidthLimit: (serverId: number) => api.get<BandwidthLimitState>(`/proxy/${serverId}/system/bandwidth-limit`),
  setBandwidthLimit: (serverId: number, data: { enabled: boolean; mbit: number }) =>
    api.post<BandwidthLimitState & { message: string }>(`/proxy/${serverId}/system/bandwidth-limit`, data, { timeout: 45000 }),
  // Доп. IP-адреса: apply на панели — фоновая задача, ответ ждёт её ≤ 20 с
  getNetworkState: (serverId: number) => api.get<NetworkState>(`/proxy/${serverId}/network/state`),
  previewNetworkAddresses: (serverId: number, add_text: string, gateway: string) =>
    api.post<NetworkPreview>(`/proxy/${serverId}/network/preview`, { add_text, gateway }, { timeout: 10000 }),
  applyNetworkAddresses: (
    serverId: number,
    data: { interface: string; add_text: string; gateway?: string; remove: NetworkAddressRef[]; restore?: NetworkAddressRef[] },
  ) =>
    api.post<NetworkJobSnapshot>(`/proxy/${serverId}/network/apply`, data, { timeout: 45000 }),
  rollbackNetworkTransaction: (serverId: number, transaction_id: string) =>
    api.post<{ success: boolean; status: string | null; message: string }>(`/proxy/${serverId}/network/rollback`, { transaction_id }, { timeout: 45000 }),
  setNicRouting: (serverId: number, enabled: boolean) =>
    api.post<NicRoutingState>(`/proxy/${serverId}/network/nic-routing`, { enabled }, { timeout: 45000 }),

  // DNAT (проброс портов через iptables nat)
  getDnatState: (serverId: number) => api.get<DnatNodeState>(`/proxy/${serverId}/dnat/state`),
  reapplyDnat: (serverId: number) => api.post<{ success: boolean; message: string }>(`/proxy/${serverId}/dnat/reapply`),
  clearDnat: (serverId: number) => api.post<{ success: boolean; message: string }>(`/proxy/${serverId}/dnat/clear`),
  
  // Управление правилами учёта трафика в iptables ноды
  addTrackedPort: (serverId: number, port: number) =>
    api.post<{ success: boolean; message: string }>(`/proxy/${serverId}/traffic/ports/add`, { port }),
  removeTrackedPort: (serverId: number, port: number) =>
    api.post<{ success: boolean; message: string }>(`/proxy/${serverId}/traffic/ports/remove`, { port }),
  
  // Command execution
  executeCommand: (serverId: number, command: string, timeout?: number, shell?: 'sh' | 'bash') =>
    api.post<ExecuteResponse>(`/proxy/${serverId}/system/execute`, {
      command,
      timeout: timeout || 30,
      shell: shell || 'sh'
    }),
  
  // Get SSE URL for streaming command execution
  getExecuteStreamUrl: (serverId: number) => `/api/proxy/${serverId}/system/execute-stream`,

  // Разведка и вырезание средств доступа хостера (агенты, cloud-init, чужие ключи, репо)
  scanHosterAccess: (serverId: number) =>
    api.get<HosterScanState>(`/proxy/${serverId}/hoster-access/scan`, { timeout: 60000 }),
  purgeHosterAccess: (serverId: number, finding_ids: string[]) =>
    api.post<HosterPurgeResponse>(`/proxy/${serverId}/hoster-access/purge`, { finding_ids, confirm: true }, { timeout: 290000 }),
}

// История трафика хранится в PostgreSQL панели — эти запросы не ходят на ноды
// и работают, пока нода офлайн
export const trafficApi = {
  getStatus: (serverId: number) =>
    api.get<TrafficStatus>(`/traffic/${serverId}/status`),
  getSummary: (serverId: number, days: number = 30) =>
    api.get<TrafficSummary>(`/traffic/${serverId}/summary`, { params: { days } }),
  getSeries: (serverId: number, params: { period: string; scope?: TrafficScope; key?: string }) =>
    api.get<TrafficSeries>(`/traffic/${serverId}/series`, { params }),
  getBreakdown: (serverId: number) =>
    api.get<TrafficBreakdown>(`/traffic/${serverId}/breakdown`),
}

export interface ExecuteResponse {
  success: boolean
  exit_code: number
  stdout: string
  stderr: string
  execution_time_ms: number
  error: string | null
}

export interface SSEStdoutEvent {
  line: string
}

export interface SSEStderrEvent {
  line: string
}

export interface SSEDoneEvent {
  exit_code: number
  execution_time_ms: number
  success: boolean
}

export interface SSEErrorEvent {
  message: string
}

export interface TimeSyncStatus {
  sync_in_progress: boolean
  last_sync: string | null
  next_sync_in: number | null
  last_results: Array<{
    name: string
    server_id?: number
    success: boolean
    timezone?: string
    ntp_service?: string
    ntp_synchronized?: boolean
    error?: string
  }>
}

export const settingsApi = {
  getAll: () => api.get<{ settings: Record<string, string> }>('/settings'),
  set: (key: string, value: string) => api.put(`/settings/${key}`, { value }),
  timeSyncRun: () => api.post<{ success: boolean }>('/settings/time-sync/run'),
  timeSyncStatus: () => api.get<TimeSyncStatus>('/settings/time-sync/status'),
}

// Reserved ports (excluded from the kernel's ephemeral allocation on nodes)
export interface ReservedPortsServer {
  id: number
  name: string
  ports: string
  node_version: string | null
  supported: boolean
}

export interface ReservedPortsConfig {
  global_ports: string
  min_node_version: string
  servers: ReservedPortsServer[]
}

export interface ReservedPortsSaveResult {
  success: boolean
  ports: string
  queued?: boolean
  error?: string | null
}

export const reservedPortsApi = {
  getConfig: () => api.get<ReservedPortsConfig>('/reserved-ports'),
  setGlobal: (ports: string) =>
    api.put<ReservedPortsSaveResult>('/reserved-ports/global', { ports }),
  setServer: (serverId: number, ports: string) =>
    api.put<ReservedPortsSaveResult>(`/reserved-ports/servers/${serverId}`, { ports }, { timeout: 90000 }),
}

// Blocklist types
export type BlocklistDirection = 'in' | 'out'
export type BlocklistListType = 'block' | 'allow'

export interface BlocklistRule {
  id: number
  ip_cidr: string
  server_id: number | null
  is_permanent: boolean
  direction: BlocklistDirection
  list_type?: BlocklistListType
  comment: string | null
  source: string
  created_at: string
}

export interface BlocklistSource {
  id: number
  name: string
  url: string
  enabled: boolean
  is_default: boolean
  direction: BlocklistDirection
  last_updated: string | null
  ip_count: number
  error_message: string | null
}

export type PingBlockMode = 'off' | 'all' | 'selected'

export interface PingBlockScope {
  mode: PingBlockMode
  folders: string[]
  server_ids: number[]
}

export interface BlocklistSettings {
  ping_block: PingBlockScope
  min_node_version: string
  outdated_servers: string[]
}

export interface SyncServerResult {
  server_id: number
  server_name: string
  success: boolean
  // Сервер был офлайн: список ему не отправлен, панель применит его сама при возвращении ноды в сеть
  queued?: boolean
  in: { success: boolean; message: string; ip_count: number; added?: number; removed?: number }
  out: { success: boolean; message: string; ip_count: number; added?: number; removed?: number }
}

export interface SyncStatus {
  in_progress: boolean
  timestamp: string | null
  servers: Record<string, SyncServerResult>
  // Синк отменён целиком, до нод дело не дошло — например недоступен источник
  error?: string | null
}

export type BlocklistRuleCounts = Record<BlocklistDirection, number>

/** Счётчики правил для карточек серверов; сервера без собственных правил в servers нет */
export interface BlocklistServersSummary {
  global: BlocklistRuleCounts
  servers: Record<number, BlocklistRuleCounts>
}

/** Список IP/CIDR по URL (Cloudflare, Yandex Cloud…) — часть белого списка входящих */
export interface AllowlistSource {
  id: number
  name: string
  url: string
  enabled: boolean
  ip_count: number
  last_updated: string | null
  error_message: string | null
}

export const blocklistApi = {
  // Global rules
  getGlobal: (direction: BlocklistDirection = 'in', list_type: BlocklistListType = 'block') =>
    api.get<{ count: number; direction: string; list_type: string; rules: BlocklistRule[] }>('/blocklist/global', { params: { direction, list_type } }),
  addGlobalBulk: (ips: string[], is_permanent: boolean = true, direction: BlocklistDirection = 'in', list_type: BlocklistListType = 'block') =>
    api.post('/blocklist/global/bulk', { ips, is_permanent, direction, list_type }),
  deleteGlobal: (id: number) => api.delete(`/blocklist/global/${id}`),
  deleteGlobalBulk: (rule_ids: number[]) =>
    api.post<{ success: boolean; deleted: number; not_found: number }>('/blocklist/global/bulk-delete', { rule_ids }),

  // Server rules
  getServersSummary: () => api.get<BlocklistServersSummary>('/blocklist/servers/summary'),
  getServer: (serverId: number, direction: BlocklistDirection = 'in') => 
    api.get<{ server_id: number; count: number; global_count: number; direction: string; rules: BlocklistRule[] }>(
      `/blocklist/server/${serverId}`, { params: { direction } }
    ),
  addServer: (serverId: number, data: { ip_cidr: string; is_permanent?: boolean; direction?: BlocklistDirection; comment?: string }) =>
    api.post(`/blocklist/server/${serverId}`, data),
  deleteServer: (serverId: number, ruleId: number) =>
    api.delete(`/blocklist/server/${serverId}/${ruleId}`),
  deleteServerBulk: (serverId: number, rule_ids: number[]) =>
    api.post<{ success: boolean; deleted: number; not_found: number }>(`/blocklist/server/${serverId}/bulk-delete`, { rule_ids }),

  // Sources
  getSources: (direction?: BlocklistDirection) =>
    api.get<{ count: number; sources: BlocklistSource[] }>('/blocklist/sources', { params: direction ? { direction } : {} }),
  addSource: (data: { name: string; url: string; direction?: BlocklistDirection }) =>
    api.post('/blocklist/sources', data),
  updateSource: (id: number, data: { enabled?: boolean; name?: string }) =>
    api.put(`/blocklist/sources/${id}`, data),
  deleteSource: (id: number) => api.delete(`/blocklist/sources/${id}`),
  refreshSource: (id: number) => api.post(`/blocklist/sources/${id}/refresh`),
  refreshAll: () => api.post('/blocklist/sources/refresh-all'),

  // Белый список: списки по URL
  getAllowSources: () => api.get<{ sources: AllowlistSource[] }>('/blocklist/allow-sources'),
  addAllowSource: (data: { name: string; url: string }) =>
    api.post<{ success: boolean; source: AllowlistSource }>('/blocklist/allow-sources', data),
  updateAllowSource: (id: number, data: { enabled?: boolean; name?: string }) =>
    api.put<{ success: boolean; source: AllowlistSource }>(`/blocklist/allow-sources/${id}`, data),
  deleteAllowSource: (id: number) => api.delete(`/blocklist/allow-sources/${id}`),
  refreshAllowSources: () =>
    api.post<{ success: boolean; sources: AllowlistSource[] }>('/blocklist/allow-sources/refresh'),

  // Sync status
  getSyncStatus: () => api.get<SyncStatus>('/blocklist/sync/status'),

  // Settings
  getSettings: () => api.get<BlocklistSettings>('/blocklist/settings'),
  updateSettings: (data: { ping_block: PingBlockScope }) =>
    api.put<BlocklistSettings>('/blocklist/settings', data),

}

export interface NodeOptimizationsInfo {
  installed: boolean
  version: string | null
  nic_mode?: string
  profile?: string
  // Версия формул рендерера — двигается независимо от configs/VERSION.
  formula_version?: string | null
  // RAM/CPU хоста изменились с момента рендера: значения считались от старых
  // фактов, поэтому нужно переприменить даже если версия совпадает.
  drift?: boolean
  drift_detail?: string | null
}

export interface NicInterface {
  name: string
  max_hw_queues: number
  current_hw_queues: number
}

export interface NicInfo {
  nic_mode: string
  multiqueue_supported: boolean
  cpu_cores: number
  cpu_threads: number
  interfaces: NicInterface[]
  // Режим, который панель применит при выборе «Авто»
  auto_mode: string
}

export interface RemoveOptimizationsResponse {
  success: boolean
  message: string
  removed_files: string[]
  errors?: string[]
}

export interface VersionBaseNode {
  id: number
  name: string
  url: string
  folder: string | null
  has_ssh_creds: boolean
}

export interface VersionBaseInfo {
  panel: {
    version: string
    latest_version: string | null
    update_available: boolean
  }
  node: {
    latest_version: string | null
  }
  optimizations: {
    latest_version: string | null
  }
  nodes: VersionBaseNode[]
  update_in_progress: boolean
  // Ноды из «Обновить всё», которым панель ещё не разослала обновление
  pending_node_rollout?: number
}

// Сводка для значка в меню: версии нод панель берёт из своей БД, к нодам не ходит
export interface UpdateSummary {
  panel: {
    version: string
    latest_version: string | null
    update_available: boolean
  }
  nodes: {
    latest_version: string | null
    outdated: number
    total: number
  }
}

// target_version — последняя версия новейшей LTS-ветки под релиз сервера, если она новее установленной
export interface NodeHAProxyInfo {
  version: string | null
  target_version: string | null
}

export interface SingleNodeVersion {
  id: number
  name: string
  url: string
  version: string | null
  status: 'online' | 'offline'
  optimizations: NodeOptimizationsInfo
  haproxy: NodeHAProxyInfo | null
  // null — нода не ответила или ещё не умеет управлять прокси
  download_proxy: DownloadProxySummary | null
}

// Прокси для загрузок ноды: где найден (пароль скрыт), проверка и смена
export type DownloadProxySource =
  | 'monitoring' | 'apt' | 'docker_daemon' | 'docker_client' | 'git' | 'curl' | 'environment' | 'node_env' | 'agent_env'

export interface DownloadProxySummary {
  urls: string[]
  sources: DownloadProxySource[]
}

export interface DownloadProxyEntry {
  source: DownloadProxySource
  location: string
  url: string
}

export interface DownloadProxyState {
  entries: DownloadProxyEntry[]
  urls: string[]
}

export interface DownloadProxyCheck {
  target: string
  ok: boolean
  status?: number
  ms?: number
  error?: string
}

export interface DownloadProxyTest {
  url: string
  results: DownloadProxyCheck[]
}

export interface DownloadProxyChange {
  changed: string[]
  restart_docker: boolean
  recreate_agent: boolean
}

// Смена ждёт записи файлов на ноде, проверка — ответа GitHub и реестра через прокси
const DOWNLOAD_PROXY_TIMEOUT_MS = 45_000

export const downloadProxyApi = {
  get: (serverId: number) => api.get<DownloadProxyState>(`/proxy/${serverId}/system/download-proxy`),
  set: (serverId: number, url: string) =>
    api.put<DownloadProxyChange>(`/proxy/${serverId}/system/download-proxy`, { url }, { timeout: DOWNLOAD_PROXY_TIMEOUT_MS }),
  remove: (serverId: number) =>
    api.delete<DownloadProxyChange>(`/proxy/${serverId}/system/download-proxy`, { timeout: DOWNLOAD_PROXY_TIMEOUT_MS }),
  test: (serverId: number, url?: string) =>
    api.post<{ checks: DownloadProxyTest[] }>(
      `/proxy/${serverId}/system/download-proxy/test`, url ? { url } : {}, { timeout: DOWNLOAD_PROXY_TIMEOUT_MS },
    ),
}

export interface UpdateResponse {
  success: boolean
  message: string
  target_version: string
}

export interface UpdateStatus {
  in_progress: boolean
  last_result: 'success' | 'failed' | 'not_due' | null
  last_error: string | null
  output?: string | null
  started_at?: string | null
  completed_at?: string | null
}

export interface PanelCertificateInfo {
  domain: string | null
  expiry_date?: string
  days_left?: number
  expired?: boolean
  error?: string
  renewal_in_progress?: boolean
  managed_by_wildcard?: boolean
}

export interface CertRenewalResponse {
  success: boolean
  message: string
}

export interface ApplyOptimizationsResponse {
  success: boolean
  message: string
  version: string | null
}

export interface BulkResult {
  server_id: number
  server_name: string
  success: boolean
  message: string
}

export interface BulkTerminalResult extends BulkResult {
  stdout: string
  stderr: string
  exit_code: number
  execution_time_ms: number
}

export type BulkJobAction =
  | 'haproxy_start'
  | 'haproxy_stop'
  | 'haproxy_restart'
  | 'traffic_port_add'
  | 'traffic_port_remove'
  | 'firewall_rule_add'
  | 'firewall_rule_delete'
  | 'terminal_execute'

export interface BulkJobResult extends BulkResult {
  stdout?: string
  stderr?: string
  exit_code?: number
  execution_time_ms?: number
}

export interface BulkJobSummary {
  job_id: string
  action: BulkJobAction
  status: 'running' | 'completed'
  total: number
  done: number
}

export interface BulkJob extends BulkJobSummary {
  results: BulkJobResult[]
}

// Массовые операции выполняются в фоне на бэкенде: создаём задачу и
// опрашиваем её прогресс — обрыв связи с панелью выполнение не прерывает
export const bulkApi = {
  createJob: (action: BulkJobAction, serverIds: number[], params: Record<string, unknown> = {}) =>
    api.post<{ job_id: string }>('/bulk/jobs', { action, server_ids: serverIds, params }),

  listJobs: () =>
    api.get<{ jobs: BulkJobSummary[] }>('/bulk/jobs'),

  getJob: (jobId: string) =>
    api.get<BulkJob>(`/bulk/jobs/${jobId}`),
}

export interface PanelIpInfo {
  ip: string | null
  source: 'external' | 'interface' | 'dns' | null
  domain: string
}

export interface PanelServerStats {
  cpu: {
    percent: number
    cores: number
    load_avg_1: number
    load_avg_5: number
    load_avg_15: number
  }
  memory: {
    total: number
    used: number
    available: number
    percent: number
    swap_total: number
    swap_used: number
    swap_percent: number
  }
  disk: {
    total: number
    used: number
    free: number
    percent: number
  }
  disk_var?: {
    total: number
    used: number
    free: number
    percent: number
  } | null
}

export type HostHistoryPeriod = '1h' | '24h' | '7d' | '30d'

export interface PanelHostHistoryPoint {
  timestamp: string
  data_points: number
  cpu_usage: number | null
  max_cpu: number | null
  memory_percent: number | null
  max_memory_percent: number | null
  memory_used: number | null
  memory_available: number | null
  load_avg_1: number | null
  max_load: number | null
}

export interface PanelHostHistoryResponse {
  period: HostHistoryPeriod
  bucket_sec: number | null
  from_time: string
  to_time: string
  count: number
  data: PanelHostHistoryPoint[]
  gaps: ChartGap[]
}

export const systemApi = {
  getPanelIp: () => api.get<PanelIpInfo>('/system/panel-ip'),
  getVersionBase: () => api.get<VersionBaseInfo>('/system/version/base'),
  getUpdateSummary: () => api.get<UpdateSummary>('/system/update-summary'),
  getNodeVersionById: (nodeId: number) => api.get<SingleNodeVersion>(`/system/nodes/${nodeId}/version`, { timeout: 15000 }),
  nodeUpdates: () => api.get<{ updates: NodeUpdateProgress[] }>('/system/node-updates'),
  updatePanel: (targetRef?: string) =>
    api.post<UpdateResponse>('/system/update', undefined, targetRef ? { params: { target_ref: targetRef } } : undefined),
  // Панель обновляется первой и сама рассылает обновление этим нодам, когда поднимется
  updateEverything: (serverIds: number[]) =>
    api.post<UpdateResponse>('/system/update-everything', { server_ids: serverIds }),
  
  // Node updates via proxy
  updateNode: (serverId: number, targetVersion?: string) =>
    api.post<UpdateResponse>(`/proxy/${serverId}/system/update`, { 
      ...(targetVersion && { target_version: targetVersion })
    }),
  
  // Panel SSL certificate
  getCertificate: () => api.get<PanelCertificateInfo>('/system/certificate'),
  renewCertificate: () => api.post<CertRenewalResponse>('/system/certificate/renew?force=true'),
  getCertRenewalStatus: () => api.get<UpdateStatus>('/system/certificate/renew/status'),
  
  // System Optimizations
  getNodeNicInfo: (serverId: number) =>
    api.get<NicInfo>(`/proxy/${serverId}/system/nic-info`, { timeout: 15000 }),
  applyNodeOptimizations: (serverId: number, nicMode: string = 'rps', optProfile: string = 'vpn') =>
    api.post<ApplyOptimizationsResponse>(`/proxy/${serverId}/system/optimizations/apply`, { nic_mode: nicMode, opt_profile: optProfile }),
  removeNodeOptimizations: (serverId: number) =>
    api.post<RemoveOptimizationsResponse>(`/proxy/${serverId}/system/optimizations/remove`),
  
  // Panel server statistics (CPU, RAM, Disk)
  getServerStats: () => api.get<PanelServerStats>('/system/stats'),
  getStatsHistory: (period: HostHistoryPeriod) =>
    api.get<PanelHostHistoryResponse>('/system/stats/history', { params: { period } }),
}

// Anti-DDoS types
export interface AntiDdosSettings {
  enabled: boolean
  whitelist_push_interval: number
  status_poll_interval: number
  watchdog_default_enabled: boolean
  last_push_at: string | null
  last_push_status: string | null
  last_push_count: number
}

export interface NodeAntiDdosState {
  server_id: number
  server_name: string
  emergency_mode: boolean
  source: string          // auto | manual | none
  reason: string
  watchdog: boolean
  since: string | null
  last_sync_at: string | null
}

export interface AntiDdosFailedNode {
  server_id: number
  server_name: string
  message: string
}

// Команда на весь парк: идёт в фоне, пока finished_at пуст
export interface AntiDdosFleetAction {
  action: 'emergency' | 'watchdog' | 'install'
  enabled: boolean | null
  started_at: string
  finished_at: string | null
  total: number
  ok: number
  failed_count: number
  failed: AntiDdosFailedNode[]   // не больше 200 первых
}

export interface AntiDdosRollout {
  version: string
  confirmed: number
  pending: number
  failed: number
  halted: boolean
  failed_nodes: AntiDdosFailedNode[]
}

export interface AntiDdosStatus {
  nodes: NodeAntiDdosState[]
  active_count: number
  total: number
  last_action: AntiDdosFleetAction | null
  rollout: AntiDdosRollout | null
}

interface AntiDdosActionStarted {
  success: boolean
  started: boolean
  action: AntiDdosFleetAction
}

export const antiDdosApi = {
  getSettings: () => api.get<AntiDdosSettings>('/antiddos/settings'),
  updateSettings: (data: Partial<AntiDdosSettings>) =>
    api.put<AntiDdosSettings>('/antiddos/settings', data),
  getStatus: () => api.get<AntiDdosStatus>('/antiddos/status'),
  emergencyAll: (enabled: boolean) =>
    api.post<AntiDdosActionStarted>('/antiddos/emergency-all', { enabled }),
  retryFailed: () => api.post<AntiDdosActionStarted>('/antiddos/retry-failed'),

  // per-node (proxy)
  setNodeEmergency: (serverId: number, enabled: boolean) =>
    api.post(`/proxy/${serverId}/antiddos/emergency`, { enabled }),
  setNodeWatchdog: (serverId: number, enabled: boolean) =>
    api.post(`/proxy/${serverId}/antiddos/watchdog`, { enabled }),
}

// Remnawave types
export interface RemnawaveSettings {
  api_url: string | null
  api_token: string | null
  cookie_secret: string | null
  verify_tls: boolean
  enabled: boolean
  collection_interval: number
  ip_history_days: number
  ignored_user_ids: number[]
  anomaly_enabled: boolean
  anomaly_ip_enabled: boolean
  anomaly_hwid_enabled: boolean
  anomaly_ua_enabled: boolean
  anomaly_devdata_enabled: boolean
  anomaly_ip_margin: number
  anomaly_ip_confirm_count: number
  anomaly_asn_margin: number
  anomaly_ip_smart_enabled: boolean
  anomaly_ip_smart_traffic_gb: number
  anomaly_devdata_smart_enabled: boolean
  anomaly_devdata_smart_traffic_gb: number
  anomaly_ua_patterns: string
  anomaly_use_custom_bot: boolean
  anomaly_tg_bot_token: string | null
  anomaly_tg_chat_id: string | null
  anomaly_ignore_ip: number[]
  anomaly_ignore_hwid: number[]
  traffic_anomaly_enabled: boolean
  traffic_threshold_gb: number
  traffic_confirm_count: number
}

export interface IgnoredUser {
  user_id: number
  username: string | null
  status: string | null
  telegram_id: number | null
}

export interface IgnoredUsersResponse {
  ignored_users: IgnoredUser[]
  count: number
}

export interface RemnawaveApiNode {
  uuid: string
  name: string
  address: string
  is_connected: boolean
  is_disabled: boolean
  country_code: string
  users_online: number
}

export interface RemnawaveNodesResponse {
  nodes: RemnawaveApiNode[]
  error?: string
}

export interface RemnawaveCollectorStatus {
  running: boolean
  collecting: boolean
  collection_interval: number
  last_collect_time: string | null
  next_collect_in: number | null
  last_nodes_count: number
}

export interface RemnawaveCollectResponse {
  success: boolean
  collected_at: string | null
  nodes_count?: number
  error?: string
}

export interface RemnawaveSummary {
  unique_users: number
  unique_ips: number
  total_devices: number
  cities_online: number
  ips_history: number
  history_days: number
  relay_users: number
}

export interface RemnawaveGeoLocation {
  key: string
  country_code: string
  place: string
  lat: number
  lon: number
  ips: number
  users: number
  prev: number | null
}

export interface RemnawaveGeoCountry {
  country_code: string
  lat: number
  lon: number
  ips: number
  prev: number | null
}

export interface RemnawaveGeoNode {
  uuid: string
  name: string | null
  country_code: string | null
  ips: number
}

export interface RemnawaveGeoMap {
  locations: RemnawaveGeoLocation[]
  countries: RemnawaveGeoCountry[]
  nodes: RemnawaveGeoNode[]
  compare_available: boolean
  relay_users: number
  unlocated_ips: number
  geo_ready: boolean
  geo_error: string | null
}

export interface RemnawaveNodeBrief {
  uuid: string
  name: string | null
  country_code: string | null
}

export interface RemnawaveGeoIpRow {
  ip: string
  last_seen: string | null
  online: boolean
  users: { id: number; username: string | null }[]
  users_total: number
  nodes: RemnawaveNodeBrief[]
  country_code: string | null
  place: string | null
  asn: number | null
  as_org: string | null
  lat: number | null
  lon: number | null
  relay: string | null
}

export type RemnawaveGeoSubnetRow = Omit<RemnawaveGeoIpRow, 'ip' | 'lat' | 'lon'> & {
  subnet: string
  ips: number
  nodes_total: number
}

export interface RemnawaveGeoIpsParams {
  bbox?: string
  place?: string
  node?: string
  search?: string
  subnet?: string
  active_only?: boolean
  sort?: 'last_seen' | 'ip' | 'city' | 'provider'
  dir?: 'asc' | 'desc'
  offset?: number
  limit?: number
}

export interface RemnawaveUserHistoryIp {
  source_ip: string
  first_seen: string | null
  last_seen: string | null
  online: boolean
  nodes: string[]
  country_code: string | null
  place: string | null
  lat: number | null
  lon: number | null
  asn: number | null
  as_org: string | null
  relay: string | null
}

export interface RemnawaveUserNode extends RemnawaveNodeBrief {
  lat: number | null
  lon: number | null
}

export interface RemnawaveGeoStatus {
  ready: boolean
  month: string | null
  build: string | null
  updating: boolean
  error: string | null
  checked_at: string | null
}

export interface RemnawaveUser {
  email: number
  username: string | null
  status: string | null
  unique_ips: number
  device_count: number
}

export interface RemnawaveUserIp {
  source_ip: string
  last_seen: string | null
}

export interface RemnawaveHwidDevice {
  hwid: string
  user_uuid?: string
  username?: string | null
  platform: string | null
  os_version: string | null
  device_model: string | null
  user_agent?: string | null
  created_at: string | null
}

export interface RemnawaveUserDetails {
  email: number
  username: string | null
  status: string | null
  unique_ips: number
  ips: RemnawaveUserIp[]
  devices: RemnawaveHwidDevice[]
  history: RemnawaveUserHistoryIp[]
  history_days: number
  nodes: RemnawaveUserNode[]
  summary: { cities: number; providers: number; nodes: number; ips_history: number }
}

export interface RemnawaveAnomaly {
  type: 'ip_exceeds_limit' | 'hwid_exceeds_limit' | 'unknown_user_agent' | 'traffic_exceeds_limit' | 'invalid_device_data'
  severity: 'high' | 'medium' | 'low'
  email: number | null
  username: string | null
  status: string | null
  current: number | string
  limit: number | null
  detail: string
}

export interface RemnawaveAnomaliesResponse {
  anomalies: RemnawaveAnomaly[]
  summary: { ip_exceeds: number; hwid_exceeds: number; unknown_ua: number; traffic_exceeds: number; invalid_device: number; total: number }
  minutes: number
}

export const remnawaveApi = {
  getSettings: () => api.get<RemnawaveSettings>('/remnawave/settings'),
  updateSettings: (data: Partial<RemnawaveSettings>) =>
    api.put<{ success: boolean; message: string }>('/remnawave/settings', data),
  testConnection: () =>
    api.post<{ success: boolean; api_reachable: boolean; error: string | null; error_code?: string | null }>(
      '/remnawave/settings/test',
    ),

  getIgnoredUsers: () => api.get<IgnoredUsersResponse>('/remnawave/ignored-users'),
  addIgnoredUser: (userId: number) =>
    api.post<{ success: boolean; message?: string; error?: string }>('/remnawave/ignored-users', { user_id: userId }),
  removeIgnoredUser: (userId: number) =>
    api.delete<{ success: boolean; message?: string; error?: string }>(`/remnawave/ignored-users/${userId}`),

  getCollectorStatus: () => api.get<RemnawaveCollectorStatus>('/remnawave/status'),
  collectNow: () => api.post<RemnawaveCollectResponse>('/remnawave/collect'),

  getAnomalies: (minutes?: number) =>
    api.get<RemnawaveAnomaliesResponse>('/remnawave/anomalies', { params: { minutes } }),
  addAnomalyIgnore: (userId: number, listType: 'ip' | 'hwid' | 'all') =>
    api.post<{ success: boolean }>('/remnawave/anomalies/ignore', { user_id: userId, list_type: listType }),

  getIgnoreLists: () =>
    api.get<{ all: IgnoredUser[]; ip: IgnoredUser[]; hwid: IgnoredUser[] }>('/remnawave/ignore-lists'),
  removeFromIgnoreList: (listType: 'all' | 'ip' | 'hwid', userId: number) =>
    api.delete<{ success: boolean }>(`/remnawave/ignore-lists/${listType}/${userId}`),

  getNodes: () => api.get<RemnawaveNodesResponse>('/remnawave/nodes'),


  getSummary: () =>
    api.get<RemnawaveSummary>('/remnawave/stats/summary'),
  getTopUsers: (params: { limit?: number; offset?: number; search?: string; status?: string; source_ip?: string; sort_by?: string; sort_dir?: string }) =>
    api.get<{ users: RemnawaveUser[]; total: number; offset: number; limit: number }>('/remnawave/stats/top-users', { params }),
  getUserStats: (email: number) =>
    api.get<RemnawaveUserDetails>(`/remnawave/stats/user/${email}`),
  getUserTraffic: (email: number) =>
    api.get<{ bytes: number | null }>(`/remnawave/stats/user/${email}/traffic`),
  getGeoMap: (node?: string) =>
    api.get<RemnawaveGeoMap>('/remnawave/geo/map', { params: { node } }),
  getGeoIps: (params: RemnawaveGeoIpsParams) =>
    api.get<{ rows: RemnawaveGeoIpRow[]; total: number }>('/remnawave/geo/ips', { params }),
  getGeoSubnets: (params: Omit<RemnawaveGeoIpsParams, 'subnet'>) =>
    api.get<{ rows: RemnawaveGeoSubnetRow[]; total: number; ips_total: number }>('/remnawave/geo/subnets', { params }),
  getGeoStatus: () => api.get<RemnawaveGeoStatus>('/remnawave/geo/status'),
  updateGeoDb: () => api.post<{ started: boolean }>('/remnawave/geo/update'),
  clearStats: () =>
    api.delete<{ success: boolean; deleted: { xray_stats: number }; message: string }>('/remnawave/stats/clear'),
  clearUserIp: (email: number, sourceIp: string) =>
    api.delete<{ success: boolean; deleted_records: number; message: string }>(`/remnawave/stats/user/${email}/ips/${encodeURIComponent(sourceIp)}`),
  clearUserAllIps: (email: number) =>
    api.delete<{ success: boolean; deleted_records: number; message: string }>(`/remnawave/stats/user/${email}/ips`),

}

// Server Alerts
// О чём алерт «Потери с релеев» пишет в Telegram: обо всём, без одиночных сбоев, только об умерших адресах
export type PacketLossScope = 'all' | 'wide' | 'dead'

export interface AlertSettingsData {
  enabled: boolean
  // В ответе — маска '***', если токен сохранён, иначе ''. В PUT: новый токен, '' стирает
  telegram_bot_token: string
  telegram_chat_id: string
  language: string
  check_interval: number
  alert_cooldown: number
  offline_enabled: boolean
  offline_fail_threshold: number
  offline_recovery_notify: boolean
  // Сколько основной адрес должен молчать до алерта о запасном, секунды; 0 — сразу
  reserve_link_sustained_seconds: number
  cpu_enabled: boolean
  cpu_critical_threshold: number
  cpu_spike_percent: number
  cpu_sustained_seconds: number
  cpu_min_value: number
  ram_enabled: boolean
  ram_critical_threshold: number
  ram_spike_percent: number
  ram_sustained_seconds: number
  ram_min_value: number
  network_enabled: boolean
  network_spike_percent: number
  network_drop_percent: number
  network_sustained_seconds: number
  network_min_bytes: number
  tcp_established_enabled: boolean
  tcp_established_spike_percent: number
  tcp_established_drop_percent: number
  tcp_established_sustained_seconds: number
  tcp_min_connections: number
  tcp_listen_enabled: boolean
  tcp_listen_spike_percent: number
  tcp_listen_sustained_seconds: number
  tcp_timewait_enabled: boolean
  tcp_timewait_spike_percent: number
  tcp_timewait_sustained_seconds: number
  tcp_closewait_enabled: boolean
  tcp_closewait_spike_percent: number
  tcp_closewait_sustained_seconds: number
  tcp_synsent_enabled: boolean
  tcp_synsent_spike_percent: number
  tcp_synsent_sustained_seconds: number
  tcp_synrecv_enabled: boolean
  tcp_synrecv_spike_percent: number
  tcp_synrecv_sustained_seconds: number
  tcp_finwait_enabled: boolean
  tcp_finwait_spike_percent: number
  tcp_finwait_sustained_seconds: number
  load_avg_enabled: boolean
  load_avg_threshold_offset: number
  load_avg_sustained_checks: number
  conntrack_enabled: boolean
  conntrack_threshold: number
  steal_enabled: boolean
  steal_threshold: number
  steal_sustained_seconds: number
  packet_loss_enabled: boolean
  packet_loss_threshold: number
  packet_loss_sustained_seconds: number
  packet_loss_calm_seconds: number
  packet_loss_reminder_hours: number
  packet_loss_scope: PacketLossScope
  // С какой доли релеев адреса проблема считается общей, %
  packet_loss_wide_share: number
  panel_host_enabled: boolean
  panel_cpu_threshold: number
  panel_ram_threshold: number
  panel_disk_threshold: number
  panel_host_sustained_seconds: number
  excluded_server_ids: number[]
  offline_excluded_server_ids: number[]
  cpu_excluded_server_ids: number[]
  ram_excluded_server_ids: number[]
  network_excluded_server_ids: number[]
  tcp_excluded_server_ids: number[]
  load_avg_excluded_server_ids: number[]
  conntrack_excluded_server_ids: number[]
  packet_loss_excluded_server_ids: number[]
  steal_excluded_server_ids: number[]
}

export interface AlertHistoryItem {
  id: number
  // null — алерт о хосте самой панели
  server_id: number | null
  server_name: string
  alert_type: string
  severity: string
  message: string
  details: string | null
  notified: boolean
  created_at: string | null
}

export interface AlertStatus {
  running: boolean
  last_check: string | null
  next_check_in: number | null
  monitored_servers: number
  active_conditions: Record<number, string[]>
}

export interface LossRelay {
  server_id: number
  name: string
  loss_pct: number
  rtt_ms: number | null
  samples: number
  answers?: boolean | null
}

export interface LossTarget {
  target: string
  ip: string
  port: number
  owner: string | null
  // Адрес вне учёта с галочкой «только полные потери» — виден только при них
  total_only: boolean
  worst_loss: number
  relays: LossRelay[]
  episode: { level: number; opened_at: number } | null
  // Релеи, на которых адрес сейчас выведен из балансировки автоотключением
  quarantined: number[]
  // id релея → его запасной адрес, через который релей сейчас ведёт этот сервер
  reserve: Record<string, string>
}

export interface LossExcludedTarget {
  // "ip" — все порты адреса, "ip:port" / "[v6]:port" — один бэкенд
  target: string
  // Не скрывать совсем, а учитывать только полные потери (от 95%)
  total_only: boolean
}

export type QuarantineMode = 'off' | 'observe' | 'enforce'

export type QuarantineNotifyScope = 'all' | 'dead'

export interface QuarantineSettingsData {
  mode: QuarantineMode
  loss_threshold: number
  sustained_seconds: number
  downs_threshold: number
  calm_seconds: number
  chronic_strikes: number
  max_share_pct: number
  drop_sessions: boolean
  notify: boolean
  // О чём писать: о каждой паре «релей — адрес» или только об адресе, отключённом почти на всех релеях
  notify_scope: QuarantineNotifyScope
  // С какой доли релеев адрес считается умершим, %
  notify_dead_share_pct: number
  // Релеи проверяют адреса назначения «как клиент» (TLS-рукопожатие)
  client_probe: boolean
  // Неотвечающий сервер переводится на другой адрес релея, с которого он отвечает; без client_probe не работает
  reserve_exit: boolean
  exempt_server_ids: number[]
  // Формат адресов — как у excluded_targets
  exempt_targets: string[]
}

export interface LossSettingsData {
  excluded_server_ids: number[]
  excluded_targets: LossExcludedTarget[]
  quarantine: QuarantineSettingsData
  // С какой версии нода умеет запасную строку — для подсказки у выключателя
  reserve_exit_min_node: string
}

// Версию ноды панель только сообщает: при сохранении её не шлют
export type LossSettingsUpdate = Omit<LossSettingsData, 'reserve_exit_min_node'>

export type QuarantineBlockedReason =
  | 'last_server'
  | 'share_limit'
  | 'manual_maint'
  | 'not_found'
  | 'unsupported'
  | 'denied'
  | 'offline'
  | 'error'

// Почему нода не поставила запасную строку
export type QuarantineExitRefusal = 'static_balance' | 'unsupported' | 'no_address' | 'error'

// Пара «релей → адрес»: одна запись на каждый релей, где адрес отключён или должен быть отключён
export interface QuarantineItem {
  target: string
  ip: string
  port: number
  owner: string | null
  server_id: number
  server_name: string
  state: 'pending' | 'disabled' | 'blocked' | 'would_disable'
  reason: { kind: 'loss' | 'downs' | 'stalled' | 'no_reply'; loss_pct: number; downs: number }
  // Unix-секунды; у would_disable — когда панель так решила
  disabled_at: number | null
  // Раньше этого времени адрес не вернётся; есть только у disabled
  until: number | null
  strikes: number
  // Сколько соединений было на сервере в момент отключения
  sessions: number
  blocked_reason: QuarantineBlockedReason | null
  // Только у disabled: в части правил релея нода отключить сервер отказалась
  partial_reason: QuarantineBlockedReason | null
  // Запасной адрес релея, через который пара сейчас работает; только у disabled
  exit: string | null
  exit_refused: QuarantineExitRefusal | null
}

export interface QuarantineOverview {
  mode: QuarantineMode
  items: QuarantineItem[]
  // Адреса может не быть в items: за сутки отключался не раз, а сейчас в работе
  chronic: { target: string; ip: string; port: number; owner: string | null; strikes: number }[]
  paused_relays: { server_id: number; name: string; since: number }[]
}

export type LossCheckStatus = 'ok' | 'unsupported' | 'denied' | 'unreachable'

// Путь релея к адресу назначения: с какого своего IP он идёт и что там с потерями
export interface LossWay {
  // null — адрес по умолчанию, который нода не смогла назвать
  local_ip: string | null
  // Ходит ли этим адресом правило; false — адрес проверяется для сравнения
  used: boolean
  loss_pct: number
  rtt_ms: number | null
  samples: number
  answers: boolean | null
  // За сколько секунд набрано окно попыток
  span_sec: number
  // Автоотключение перевело сервер на этот адрес: трафик сейчас идёт через него
  active?: boolean
}

export interface LossWaysResult {
  status: LossCheckStatus
  ways: LossWay[]
}

export interface LossAllWaysResult {
  status: LossCheckStatus
  // target — адрес бэкенда, как его печатает статистика HAProxy
  targets: { target: string; ways: LossWay[] }[]
}

export interface LossCheckResult {
  server_id: number
  name: string
  status: LossCheckStatus
  loss_pct?: number | null
  rtt_ms?: number | null
  samples?: number | null
  answers?: boolean | null
}

export type BackendEditAction = 'replace' | 'delete'

export interface BackendEditBody {
  ip: string
  port: number
  all_ports: boolean
  action: BackendEditAction
  new_ip: string | null
  new_port: number | null
}

export interface BackendEditRule {
  rule: string
  outcome: 'changed' | 'merged' | 'skipped'
  reason: 'last_backend' | 'shared_port' | null
}

export interface BackendEditProfile {
  kind: 'haproxy' | 'dnat'
  profile_id: number
  profile_name: string
  servers: number
  rules: BackendEditRule[]
}

export interface LossSuggestion {
  ip: string
  worst_loss: number | null
}

export interface EditJobProfileProgress {
  kind: 'haproxy' | 'dnat'
  profile_id: number
  profile_name: string
  total: number
  synced: number
  pending: number
  failed: number
  denied: number
}

export interface BackendEditJob {
  id: string
  stage: 'editing' | 'rollout' | 'refresh' | 'done' | 'failed'
  created_at: number
  finished_at: number | null
  current: string | null
  error: string | null
  failures: string[]
  edits: BackendEditBody[]
  items: { changed: number; skipped: number }[]
  profiles: EditJobProfileProgress[]
}

export interface TraceHop {
  hop: number
  host: string | null
  asn: string | null
  as_name: string | null
  owner: string | null
  sent: number
  received: number
  loss_pct: number
  avg_ms: number | null
  best_ms: number | null
  worst_ms: number | null
}

export interface TraceAnalysis {
  verdict: 'waiting' | 'clean' | 'loss_from' | 'broken_after' | 'no_replies'
  preliminary: boolean
  start_hop: number | null
  prev_hop: number | null
  last_hop: number | null
  dest_loss: number | null
  problem_hops: number[]
  path_hidden: boolean
}

export interface PathTrace {
  id: string
  ip: string
  port: number
  state: 'running' | 'done' | 'failed'
  error: string | null
  rounds_done: number
  rounds_total: number
  hops: TraceHop[]
  analysis: TraceAnalysis
}

export const lossApi = {
  startTrace: (serverId: number, target: string) =>
    api.post<{ trace_id: string; ip: string; port: number }>('/loss/trace', { server_id: serverId, target }),
  getTrace: (serverId: number, traceId: string) => api.get<PathTrace>(`/loss/trace/${serverId}/${traceId}`),
  overview: () => api.get<{ targets: LossTarget[] }>('/loss/overview'),
  backendsPreview: (edits: BackendEditBody[]) =>
    api.post<{ items: BackendEditProfile[][]; suggestions: Record<string, LossSuggestion[]> }>(
      '/loss/backends/preview', { edits },
    ),
  backendsApply: (edits: BackendEditBody[]) =>
    api.post<{ job: BackendEditJob }>('/loss/backends/apply', { edits }),
  jobs: () => api.get<{ jobs: BackendEditJob[] }>('/loss/jobs'),
  settings: () => api.get<LossSettingsData>('/loss/settings'),
  updateSettings: (data: LossSettingsUpdate) => api.put<LossSettingsData>('/loss/settings', data),
  quarantine: () => api.get<QuarantineOverview>('/loss/quarantine'),
  releaseQuarantine: (serverId: number, target: string) =>
    api.post<{ released: boolean }>('/loss/quarantine/release', { server_id: serverId, target }),
  allWays: (serverId: number) => api.get<LossAllWaysResult>('/loss/ways/all', { params: { server_id: serverId } }),
  ways: (serverId: number, target: string) =>
    api.get<LossWaysResult>('/loss/ways', { params: { server_id: serverId, target } }),
  check: (target: string, serverIds: number[]) =>
    api.post<{ ip: string; port: number; results: LossCheckResult[] }>('/loss/check', {
      target,
      server_ids: serverIds,
    }),
}

export const alertsApi = {
  getSettings: () => api.get<AlertSettingsData>('/alerts/settings'),
  updateSettings: (data: Partial<AlertSettingsData>) =>
    api.put<AlertSettingsData>('/alerts/settings', data),
  testTelegram: (chatId: string) =>
    api.post<{ success: boolean; message?: string; error?: string }>('/alerts/test-telegram', {
      chat_id: chatId,
    }),
  getStatus: () => api.get<AlertStatus>('/alerts/status'),
  getHistory: (params?: { server_id?: number; alert_type?: string; limit?: number; offset?: number }) =>
    api.get<{ items: AlertHistoryItem[]; total: number }>('/alerts/history', { params }),
  clearHistory: () => api.delete<{ deleted: number }>('/alerts/history'),
}

// Billing types
export type BillingType = 'monthly' | 'resource' | 'cloud'

export interface BillingServerData {
  id: number
  name: string
  billing_type: BillingType
  paid_until: string | null
  days_left: number | null
  monthly_cost: number | null
  account_balance: number | null
  balance_updated_at: string | null
  currency: string
  notes: string | null
  folder: string | null
  created_at: string | null
  updated_at: string | null
  cloud_provider: string | null
  cloud_account_id: string | null
  cloud_login: string | null
  cloud_proxy: string | null
  cloud_balance_threshold: number | null
  cloud_daily_cost: number | null
  cloud_last_sync_at: string | null
  cloud_last_error: string | null
  has_cloud_credential: boolean
}

export interface BillingSettingsData {
  enabled: boolean
  notify_days: number[]
  check_interval_minutes: number
}

export const billingApi = {
  getServers: () =>
    api.get<{ servers: BillingServerData[]; count: number }>('/billing/servers'),
  createServer: (data: {
    name: string
    billing_type: BillingType
    paid_days?: number
    paid_until?: string
    monthly_cost?: number
    account_balance?: number
    currency?: string
    notes?: string
    folder?: string
    cloud_provider?: string
    cloud_credential?: string
    cloud_account_id?: string
    cloud_login?: string
    cloud_proxy?: string
    cloud_balance_threshold?: number
  }) => api.post<{ success: boolean; server: BillingServerData }>('/billing/servers', data),
  updateServer: (id: number, data: {
    name?: string
    billing_type?: BillingType
    paid_until?: string
    monthly_cost?: number
    account_balance?: number
    currency?: string
    notes?: string
    folder?: string | null
    cloud_provider?: string
    cloud_credential?: string
    cloud_account_id?: string | null
    cloud_login?: string | null
    cloud_proxy?: string | null
    cloud_balance_threshold?: number
  }) => api.put<BillingServerData>(`/billing/servers/${id}`, data),
  deleteServer: (id: number) =>
    api.delete<{ success: boolean }>(`/billing/servers/${id}`),
  extendServer: (id: number, days: number) =>
    api.post<BillingServerData>(`/billing/servers/${id}/extend`, { days }),
  topupServer: (id: number, amount: number) =>
    api.post<BillingServerData>(`/billing/servers/${id}/topup`, { amount }),
  syncServer: (id: number) =>
    api.post<BillingServerData>(`/billing/servers/${id}/sync`),
  moveToFolder: (serverIds: number[], folder: string | null) =>
    api.post<{ success: boolean; moved: number }>('/billing/servers/move-to-folder', { server_ids: serverIds, folder }),
  renameFolder: (oldName: string, newName: string) =>
    api.post<{ success: boolean; renamed: number }>('/billing/folders/rename', { old_name: oldName, new_name: newName }),
  deleteFolder: (folderName: string) =>
    api.delete<{ success: boolean; unfoldered: number }>(`/billing/folders/${encodeURIComponent(folderName)}`),
  getSettings: () =>
    api.get<BillingSettingsData>('/billing/settings'),
  updateSettings: (data: Partial<BillingSettingsData>) =>
    api.put<BillingSettingsData>('/billing/settings', data),
}

// Backup & Restore
export interface BackupInfo {
  filename: string
  encrypted: boolean
  size: number
  created_at: string
  version: string | null
}

export interface BackupStatus {
  state: 'idle' | 'creating' | 'restoring'
  operation: 'create' | 'restore' | null
  filename: string | null
  error: string | null
  started_at: string | null
  completed_at: string | null
}

export interface BackupAutoSettings {
  enabled: boolean
  schedule_kind: 'daily' | 'every_hours'
  at_time: string
  every_hours: number
  chat_id: string | null
  volume_size_mb: number
  has_bot_token: boolean
  has_archive_password: boolean
  last_run_at: string | null
  last_status: string | null
  last_error: string | null
}

export interface BackupAutoSettingsIn {
  enabled?: boolean
  schedule_kind?: string
  at_time?: string
  every_hours?: number
  bot_token?: string
  chat_id?: string
  archive_password?: string
  volume_size_mb?: number
}

// total не приходит, если сервер не отдал Content-Length — вызывающий подставляет свой
export type TransferProgress = (loaded: number, total: number | undefined) => void

export const backupApi = {
  create: () =>
    api.post<{ success: boolean; message: string }>('/backup/create'),
  list: () =>
    api.get<{ backups: BackupInfo[]; count: number }>('/backup/list'),
  download: (filename: string, onProgress?: TransferProgress) =>
    api.get(`/backup/${filename}/download`, {
      responseType: 'blob',
      onDownloadProgress: e => onProgress?.(e.loaded, e.total),
    }),
  delete: (filename: string) =>
    api.delete<{ success: boolean }>(`/backup/${filename}`),
  restore: (files: File[], password?: string, onProgress?: TransferProgress) => {
    const formData = new FormData()
    for (const f of files) formData.append('file', f)
    if (password) formData.append('password', password)
    return api.post<{ success: boolean; message: string }>('/backup/restore', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 600000,
      onUploadProgress: e => onProgress?.(e.loaded, e.total),
    })
  },
  getStatus: () =>
    api.get<BackupStatus>('/backup/status'),
  getAutoSettings: () =>
    api.get<BackupAutoSettings>('/backup/settings'),
  updateAutoSettings: (data: BackupAutoSettingsIn) =>
    api.put<{ success: boolean }>('/backup/settings', data),
  telegramNow: () =>
    api.post<{ success: boolean; message: string }>('/backup/telegram-now'),
  testTelegram: () =>
    api.post<{ success: boolean }>('/backup/test-telegram'),
}

// SSH Security
export interface SSHConfig {
  port: number
  permit_root_login: 'yes' | 'no' | 'prohibit-password'
  password_authentication: boolean
  pubkey_authentication: boolean
  permit_empty_passwords: boolean
  max_auth_tries: number
  login_grace_time: number
  client_alive_interval: number
  client_alive_count_max: number
  max_sessions: number
  max_startups: string
  allow_users: string[]
  x11_forwarding: boolean
}

export interface Fail2banConfig {
  installed: boolean
  enabled: boolean
  max_retry: number
  ban_time: number
  find_time: number
}

export interface Fail2banBannedIP {
  ip: string
  ban_time_remaining: number
}

export interface SSHKey {
  type: string
  fingerprint: string
  comment: string
  key_data: string
}

export interface SSHStatus {
  sshd_running: boolean
  sshd_port: number
  fail2ban_installed: boolean
  fail2ban_running: boolean
  fail2ban_banned_count: number
  auth_method: 'password' | 'key' | 'both' | 'none'
  authorized_keys_count: number
}

export interface SSHPresetData {
  ssh: Record<string, unknown>
  fail2ban: Record<string, unknown>
}

export interface SSHCustomPreset extends SSHPresetData {
  name: string
}

export interface SSHPresets {
  recommended: SSHPresetData
  maximum: SSHPresetData
  custom: SSHCustomPreset[]
}

export type SSHBulkStep = 'ssh_config' | 'fail2ban' | 'key' | 'password'

export interface SSHStepResult {
  step: SSHBulkStep
  success: boolean
  message?: string
  error?: string
  warnings?: string[]
}

export interface SSHServerStatusRow {
  server_id: number
  server_name: string
  reachable: boolean
  outdated?: boolean
  error?: string
  status?: SSHStatus
}

// NDJSON-события стриминговых bulk-эндпоинтов
export type SSHStatusEvent =
  | { type: 'start'; total: number; servers: { server_id: number; server_name: string }[] }
  | ({ type: 'result' } & SSHServerStatusRow)
  | { type: 'done'; total: number; ok: number; failed: number }

// Стриминговые эндпоинты не идут через axios — нужен полный путь с /api для fetch
export const sshBulkStreamUrls = {
  apply: '/api/ssh-security/bulk/apply',
  keys: '/api/ssh-security/bulk/keys',
  password: '/api/ssh-security/bulk/password',
  status: '/api/ssh-security/bulk/status',
}

// Чтение с одной ноды: ответ панели ограничен по времени, повтор — кнопкой на странице
const NODE_READ: AxiosRequestConfig = { skipRetry: true }

export const sshSecurityApi = {
  getConfig: (serverId: number) =>
    api.get<{ config: SSHConfig }>(`/ssh-security/server/${serverId}/config`, NODE_READ),
  updateConfig: (serverId: number, config: Partial<SSHConfig>) =>
    api.post<{ success: boolean; message: string; warnings: string[] }>(`/ssh-security/server/${serverId}/config`, config),

  getFail2ban: (serverId: number) =>
    api.get<Fail2banConfig>(`/ssh-security/server/${serverId}/fail2ban/status`, NODE_READ),
  updateFail2ban: (serverId: number, config: Partial<Fail2banConfig>) =>
    api.post<{ success: boolean; message: string }>(`/ssh-security/server/${serverId}/fail2ban/config`, config),
  getBanned: (serverId: number) =>
    api.get<{ count: number; ips: Fail2banBannedIP[] }>(`/ssh-security/server/${serverId}/fail2ban/banned`, NODE_READ),
  unbanIp: (serverId: number, ip: string) =>
    api.post<{ success: boolean }>(`/ssh-security/server/${serverId}/fail2ban/unban`, { ip }),
  unbanAll: (serverId: number) =>
    api.post<{ success: boolean }>(`/ssh-security/server/${serverId}/fail2ban/unban-all`),

  getKeys: (serverId: number) =>
    api.get<{ user: string; count: number; keys: SSHKey[] }>(`/ssh-security/server/${serverId}/keys`, NODE_READ),
  addKey: (serverId: number, publicKey: string, user: string = 'root') =>
    api.post<{ success: boolean; fingerprint: string }>(`/ssh-security/server/${serverId}/keys`, { public_key: publicKey, user }),
  removeKey: (serverId: number, fingerprint: string, user: string = 'root') =>
    api.delete<{ success: boolean }>(`/ssh-security/server/${serverId}/keys`, { data: { fingerprint, user } }),

  getStatus: (serverId: number) =>
    api.get<SSHStatus>(`/ssh-security/server/${serverId}/status`, NODE_READ),

  changePassword: (serverId: number, password: string, user: string = 'root') =>
    api.post<{ success: boolean; message: string }>(`/ssh-security/server/${serverId}/password`, { user, password }),

  getPresets: () =>
    api.get<SSHPresets>('/ssh-security/presets'),
  saveCustomPreset: (name: string, ssh: Record<string, unknown>, fail2ban: Record<string, unknown>) =>
    api.post<{ success: boolean; presets: SSHCustomPreset[] }>('/ssh-security/presets/custom', { name, ssh, fail2ban }),
  deleteCustomPreset: (name: string) =>
    api.delete<{ success: boolean; presets: SSHCustomPreset[] }>('/ssh-security/presets/custom', { data: { name } }),
}

// ==================== Infrastructure Tree ====================

export interface InfraProject {
  id: number
  name: string
  position: number
  server_ids: number[]
}

export interface InfraAccount {
  id: number
  name: string
  position: number
  projects: InfraProject[]
  server_ids: number[]
}

export interface InfraTree {
  accounts: InfraAccount[]
  unassigned_server_ids: number[]
}

export const infraApi = {
  getTree: () =>
    api.get<InfraTree>('/infra/tree'),
  createAccount: (name: string) =>
    api.post<{ success: boolean; account: InfraAccount }>('/infra/accounts', { name }),
  updateAccount: (id: number, name: string) =>
    api.put(`/infra/accounts/${id}`, { name }),
  deleteAccount: (id: number) =>
    api.delete(`/infra/accounts/${id}`),
  createProject: (accountId: number, name: string) =>
    api.post<{ success: boolean; project: InfraProject }>('/infra/projects', { account_id: accountId, name }),
  updateProject: (id: number, data: { name?: string; account_id?: number }) =>
    api.put(`/infra/projects/${id}`, data),
  deleteProject: (id: number) =>
    api.delete(`/infra/projects/${id}`),
  addServerToProject: (projectId: number, serverId: number) =>
    api.post(`/infra/projects/${projectId}/servers`, { server_id: serverId }),
  removeServerFromProject: (projectId: number, serverId: number) =>
    api.delete(`/infra/projects/${projectId}/servers/${serverId}`),
  addServerToAccount: (accountId: number, serverId: number) =>
    api.post(`/infra/accounts/${accountId}/servers`, { server_id: serverId }),
  removeServerFromAccount: (accountId: number, serverId: number) =>
    api.delete(`/infra/accounts/${accountId}/servers/${serverId}`),
}

// ==================== Shared Notes ====================

export interface SharedTask {
  id: number
  text: string
  is_done: boolean
}

export const notesApi = {
  getContent: () =>
    api.get<{ content: string; version: number }>('/notes/content'),
  saveContent: (content: string, version: number) =>
    api.post<{ status: string; version: number; content?: string }>('/notes/content', { content, version }),
  getTasks: () =>
    api.get<{ tasks: SharedTask[] }>('/notes/tasks'),
  createTask: (text: string) =>
    api.post<{ success: boolean; tasks: SharedTask[] }>('/notes/tasks', { text }),
  toggleTask: (id: number, isDone: boolean) =>
    api.put<{ success: boolean; tasks: SharedTask[] }>(`/notes/tasks/${id}`, { is_done: isDone }),
  deleteTask: (id: number) =>
    api.delete<{ success: boolean; tasks: SharedTask[] }>(`/notes/tasks/${id}`),
  getStreamUrl: () => '/api/notes/stream',
}

// ==================== Wildcard SSL ====================

export interface WildcardCertificate {
  id: number
  domain: string
  base_domain: string
  expiry_date: string | null
  days_left: number | null
  expired: boolean
  issued_at: string | null
  last_renewed: string | null
  // Замаскированный: в открытом виде токен отдаёт getCertificateToken
  cloudflare_api_token: string
  cloudflare_api_token_set: boolean
  email: string
  auto_renew: boolean
  renew_days_before: number
}

export interface WildcardCertificateSettings {
  cloudflare_api_token?: string
  email: string
  auto_renew: boolean
  renew_days_before: number
}

export interface WildcardCertificateMaterial {
  domain: string
  base_domain: string
  fullchain_pem: string
  cert_pem: string
  chain_pem: string
  privkey_pem: string
}

export interface WildcardSSLSettings {
  use_for_panel: boolean
  panel_domain: string
}

// Настройки раскатки одного сертификата на один сервер
export interface WildcardServerConfig {
  server_id: number
  server_name: string
  server_url: string
  folder: string | null
  enabled: boolean
  deploy_path: string
  reload_cmd: string
  fullchain_name: string
  privkey_name: string
  custom_path_enabled: boolean
  custom_fullchain_path: string
  custom_privkey_path: string
}

export interface WildcardDeployResult {
  success: boolean
  message?: string
  // Заполняется стрим-обёрткой бэкенда при неожиданном падении воркера
  error?: string
  server_id?: number
  server_name?: string
  reload_result?: { exit_code: number; stdout: string; stderr: string } | null
}

// Настройки, допустимые в bulk-обновлении: всё кроме идентификации сервера
export type WildcardServerConfigPatch = Partial<
  Omit<WildcardServerConfig, 'server_id' | 'server_name' | 'server_url' | 'folder'>
>

export interface WildcardReloadCmdPreset {
  name: string
  command: string
}

// Стриминговый деплой не идёт через axios — нужен полный путь с /api для fetch.
// Тело: { server_ids: number[] | null }, null — все включённые серверы сертификата
export const wildcardDeployStreamUrl = (certId: number) => `/api/wildcard-ssl/certificates/${certId}/deploy/stream`

export const wildcardSSLApi = {
  getCertificates: () =>
    api.get<{ certificates: WildcardCertificate[] }>('/wildcard-ssl/certificates'),
  issueCertificate: (data: WildcardCertificateSettings & { domain: string; copy_servers_from?: number | null }) =>
    api.post<{ success: boolean; message: string }>('/wildcard-ssl/certificates/issue', data),
  getIssueStatus: () =>
    api.get<{ in_progress: boolean; last_result: string | null; last_error: string | null; output: string | null }>('/wildcard-ssl/issue-status'),
  renewCertificate: (id: number) =>
    api.post<{ success: boolean; message: string }>(`/wildcard-ssl/certificates/${id}/renew`),
  getCertificatePem: (id: number) =>
    api.get<WildcardCertificateMaterial>(`/wildcard-ssl/certificates/${id}/pem`),
  deleteCertificate: (id: number) =>
    api.delete(`/wildcard-ssl/certificates/${id}`),
  getCertificateToken: (id: number) =>
    api.get<{ cloudflare_api_token: string }>(`/wildcard-ssl/certificates/${id}/token`),
  updateCertificateSettings: (id: number, data: WildcardCertificateSettings) =>
    api.put<{ success: boolean }>(`/wildcard-ssl/certificates/${id}/settings`, data),
  getServers: (certId: number) =>
    api.get<{ servers: WildcardServerConfig[] }>(`/wildcard-ssl/certificates/${certId}/servers`),
  updateServers: (certId: number, data: { server_ids: number[] } & WildcardServerConfigPatch) =>
    api.put<{ success: boolean; updated: number }>(`/wildcard-ssl/certificates/${certId}/servers`, data),
  copyServers: (certId: number, sourceId: number) =>
    api.post<{ success: boolean; copied: number }>(`/wildcard-ssl/certificates/${certId}/copy-servers`, { source_id: sourceId }),
  getSettings: () =>
    api.get<WildcardSSLSettings>('/wildcard-ssl/settings'),
  updateSettings: (data: { use_for_panel: boolean }) =>
    api.put<{ success: boolean; panel_deploy: { success: boolean; message: string } | null }>('/wildcard-ssl/settings', data),
  getReloadCmdPresets: () =>
    api.get<{ presets: WildcardReloadCmdPreset[] }>('/wildcard-ssl/reload-cmd-presets'),
  saveReloadCmdPreset: (name: string, command: string) =>
    api.post<{ success: boolean; presets: WildcardReloadCmdPreset[] }>('/wildcard-ssl/reload-cmd-presets', { name, command }),
  deleteReloadCmdPreset: (name: string) =>
    api.delete<{ success: boolean; presets: WildcardReloadCmdPreset[] }>('/wildcard-ssl/reload-cmd-presets', { data: { name } }),
}

// ==================== Раскатка профилей ====================

// «Синхронизировать всё» в профилях HAProxy, Remnawave nginx, Firewall и DNAT идёт
// на бэкенде фоновой задачей: POST …/sync запускает её, GET …/sync отдаёт последнюю.
// R — итог по одному серверу
export interface ProfileRollout<R> {
  job_id: string
  status: 'running' | 'completed' | 'failed'
  // null, пока бэкенд не посчитал серверы
  total: number | null
  done: number
  // Заполнено только у упавшей раскатки
  error: string | null
  // Приходят один раз — когда раскатка уже не идёт
  results?: R[]
}

// ==================== HAProxy Config Profiles ====================

export interface HAProxyConfigProfile {
  id: number
  name: string
  description: string | null
  config_content: string
  position: number
  linked_servers_count: number
  synced_servers_count: number
  total_net_rx: number
  total_net_tx: number
  created_at: string | null
  updated_at: string | null
}

export interface HAProxyProfileServer {
  server_id: number
  server_name: string
  sync_status: 'synced' | 'pending' | 'failed' | 'denied' | null
  config_hash: string | null
  is_synced: boolean
  last_sync_at: string | null
}

export interface HAProxyProfileOptions {
  sni_filter_enabled: boolean
  sni_filter_domains: string[]
}

export interface HAProxyProfileDetail extends Omit<HAProxyConfigProfile, 'linked_servers_count' | 'synced_servers_count'> {
  options: HAProxyProfileOptions
  servers: HAProxyProfileServer[]
}

export interface HAProxySyncResult {
  server_id: number
  server_name: string
  success: boolean
  message: string
  status: 'success' | 'failed' | 'queued'
}

export interface HAProxySyncLogEntry {
  id: number
  server_id: number
  server_name: string
  status: string
  message: string | null
  config_hash: string | null
  created_at: string | null
}

export interface HAProxyAvailableServer {
  id: number
  name: string
  url: string
  active_profile_id: number | null
  sync_status: string | null
  folder: string | null
  /** Канал по тарифу, Мбит/с — общий для всех IP сервера и всех правил */
  link_capacity_mbit?: number | null
  /** Скорость карты с трафиком — только подсказка к каналу, на VPS часто врёт */
  nic_speed_mbps?: number | null
}

/** Строка бэкенда в последнем расчёте весов по нагрузке */
export interface HAProxyLoadWeightLine {
  server_name: string
  panel_server_id: number
  weight: number
  /** null — свежих данных о нагрузке нет, стоит базовый вес */
  utilization: number | null
  /** null — канал не задан: при равных долях у сервера нет потолка по каналу */
  capacity_mbit: number | null
}

export interface HAProxyLoadWeights {
  rules: Record<string, HAProxyLoadWeightLine[]>
  updated_at: string | null
}

export interface HAProxyIpOwner {
  id: number
  name: string
  // null — основной адрес сервера, N — его N-й дополнительный адрес
  extra_number: number | null
}

// Ключ — IPv4 или домен в нижнем регистре
export type HAProxyIpOwners = Record<string, HAProxyIpOwner>

export interface HAProxyServerStatus {
  server_id: number
  server_name: string
  server_url: string
  online: boolean
  sync_status: 'synced' | 'pending' | 'failed' | 'denied' | null
  config_hash: string | null
  last_sync_at: string | null
  haproxy_running: boolean | null
  metrics: {
    cpu: number | null
    ram: number | null
    net_rx: number | null
    net_tx: number | null
    la1: number | null
    cores: number | null
  } | null
  listen_ips: string[]
  source_ips: string[]
  // Локальный адрес сервера → адрес в интернете, под которым он выходит через NAT
  public_addresses: Record<string, string>
  addresses_supported: boolean
  addresses_min_node_version: string
}

export interface HAProxyServerAddressesResult {
  listen_ips: string[]
  source_ips: string[]
  sync: Pick<HAProxySyncResult, 'success' | 'message' | 'status'> | null
}

export interface BackendServer {
  name: string
  address: string
  port: number
  weight?: number
  maxconn?: number
  check?: boolean
  inter?: string
  fall?: number
  rise?: number
  send_proxy?: boolean
  send_proxy_v2?: boolean
  backup?: boolean
  slowstart?: string
  disabled?: boolean
}

export interface BalancerOptions {
  algorithm: string
  algorithm_param?: string | null
  hash_type?: string | null
  health_check_type?: string | null
  httpchk_method?: string | null
  httpchk_uri?: string | null
  httpchk_expect?: string | null
  sticky_type?: string | null
  cookie_name?: string | null
  cookie_options?: string | null
  stick_table_type?: string | null
  stick_table_size?: string | null
  stick_table_expire?: string | null
  retries?: number
  redispatch?: boolean
  allbackups?: boolean
  fullconn?: number | null
  timeout_queue?: string | null
  load_weights?: boolean
  /** Доли новых клиентов у серверов равные, канал — только потолок */
  load_weights_equal?: boolean
}

export interface HAProxyProfileRule {
  name: string
  rule_type: 'tcp' | 'https'
  listen_port: number
  target_ip: string
  target_port: number
  cert_domain?: string | null
  target_ssl?: boolean
  send_proxy: boolean
  accept_proxy?: boolean
  use_wildcard?: boolean
  is_balancer?: boolean
  servers?: BackendServer[]
  balancer_options?: BalancerOptions | null
  sni_mode?: HAProxySniMode
  sni_domains?: string[]
}

// profile — общий список профиля, custom — свой список правила, off — без фильтра
export type HAProxySniMode = 'profile' | 'custom' | 'off'

export const haproxyProfilesApi = {
  getServerCores: (profileId: number, addresses: string[]) =>
    api.post<Record<string, number>>('/haproxy-profiles/server-cores', { profile_id: profileId, addresses }),
  getProfiles: () =>
    api.get<HAProxyConfigProfile[]>('/haproxy-profiles/'),
  createProfile: (data: { name: string; description?: string; config_content?: string }) =>
    api.post<HAProxyConfigProfile>('/haproxy-profiles/', data),
  getProfile: (id: number) =>
    api.get<HAProxyProfileDetail>(`/haproxy-profiles/${id}`),
  updateProfile: (id: number, data: { name?: string; description?: string; config_content?: string }) =>
    api.put<{ success: boolean; id: number }>(`/haproxy-profiles/${id}`, data),
  deleteProfile: (id: number) =>
    api.delete(`/haproxy-profiles/${id}`),
  reorderProfiles: (profileIds: number[]) =>
    api.post('/haproxy-profiles/reorder', { profile_ids: profileIds }),
  linkServer: (profileId: number, serverId: number) =>
    api.post(`/haproxy-profiles/${profileId}/servers/${serverId}`),
  unlinkServer: (profileId: number, serverId: number) =>
    api.delete(`/haproxy-profiles/${profileId}/servers/${serverId}`),
  updateServerAddresses: (profileId: number, serverId: number, data: { listen_ips: string[]; source_ips: string[] }) =>
    api.put<HAProxyServerAddressesResult>(`/haproxy-profiles/${profileId}/servers/${serverId}/addresses`, data, { timeout: 60000 }),
  syncAll: (profileId: number) =>
    api.post<{ job: ProfileRollout<HAProxySyncResult> }>(`/haproxy-profiles/${profileId}/sync`),
  syncState: (profileId: number) =>
    api.get<{ job: ProfileRollout<HAProxySyncResult> | null }>(`/haproxy-profiles/${profileId}/sync`),
  syncOne: (profileId: number, serverId: number) =>
    api.post<HAProxySyncResult>(`/haproxy-profiles/${profileId}/sync/${serverId}`),
  getSyncLog: (profileId: number, limit?: number) =>
    api.get<HAProxySyncLogEntry[]>(`/haproxy-profiles/${profileId}/log`, { params: { limit: limit || 50 } }),
  getAvailableServers: () =>
    api.get<HAProxyAvailableServer[]>('/haproxy-profiles/available-servers'),
  getIpOwners: () =>
    api.get<HAProxyIpOwners>('/haproxy-profiles/ip-owners'),
  getLoadWeights: (profileId: number) =>
    api.get<HAProxyLoadWeights>(`/haproxy-profiles/${profileId}/load-weights`),
  setServerCapacities: (capacities: Record<number, number | null>) =>
    api.put<{ updated: number }>('/haproxy-profiles/server-capacities', { capacities }),
  getServersStatus: (profileId: number) =>
    api.get<HAProxyServerStatus[]>(`/haproxy-profiles/${profileId}/servers-status`),
  getRules: (profileId: number) =>
    api.get<HAProxyProfileRule[]>(`/haproxy-profiles/${profileId}/rules`),
  addRule: (profileId: number, rule: Omit<HAProxyProfileRule, 'name'> & { name: string }) =>
    api.post<{ success: boolean; rules: HAProxyProfileRule[] }>(`/haproxy-profiles/${profileId}/rules`, rule),
  updateRule: (profileId: number, ruleName: string, rule: HAProxyProfileRule) =>
    api.put<{ success: boolean; rules: HAProxyProfileRule[] }>(`/haproxy-profiles/${profileId}/rules/${ruleName}`, rule),
  deleteRule: (profileId: number, ruleName: string) =>
    api.delete<{ success: boolean; rules: HAProxyProfileRule[] }>(`/haproxy-profiles/${profileId}/rules/${ruleName}`),
  regenerateConfig: (profileId: number) =>
    api.post<{ config_content: string }>(`/haproxy-profiles/${profileId}/regenerate-config`),
  updateOptions: (profileId: number, options: HAProxyProfileOptions) =>
    api.put<{ success: boolean; options: HAProxyProfileOptions; config_content: string }>(`/haproxy-profiles/${profileId}/options`, options),
  validateConfig: (config_content: string) =>
    api.post<{ valid: boolean; message: string }>('/haproxy-profiles/validate', { config_content }),
}

// ==================== Remnawave nginx Profiles ====================

export interface RemnawaveNginxOptions {
  cdn_enabled: boolean
  cdn_ranges: string[]
  proxy_protocol_enabled: boolean
  proxy_protocol_port: number
  haproxy_ip: string
  http_redirect_enabled: boolean
  acme_enabled: boolean
  reject_default_server: boolean
  ssl_cert_path: string
  ssl_key_path: string
  wildcard_domain: string
  fallback_url: string
  tls_session_tickets: boolean
  client_tcp_keepalive: string
  access_log_enabled: boolean
}

export interface RemnawaveNginxProfile {
  id: number
  name: string
  description: string | null
  config_content: string
  options: RemnawaveNginxOptions
  position: number
  linked_servers_count: number
  synced_servers_count: number
  created_at: string | null
  updated_at: string | null
}

export interface RemnawaveNginxProfileServer {
  server_id: number
  server_name: string
  domain: string | null
  sync_status: 'synced' | 'pending' | 'failed' | 'denied' | null
  config_hash: string | null
  is_synced: boolean
  detected: boolean
  last_sync_at: string | null
}

export interface RemnawaveNginxProfileDetail extends RemnawaveNginxProfile {
  servers: RemnawaveNginxProfileServer[]
  has_markers: boolean
}

export interface RemnawaveNginxRule {
  name: string
  rule_type: 'grpc' | 'xhttp' | 'proxy'
  service_path?: string
  port?: number
  path?: string
  target_url?: string
}

export interface RemnawaveNginxRulesResponse {
  has_markers: boolean
  rules: RemnawaveNginxRule[]
}

export interface RemnawaveNginxSyncResult {
  server_id: number
  server_name: string
  success: boolean
  message: string
  status: 'success' | 'failed' | 'queued'
}

export interface RemnawaveNginxSyncLogEntry {
  id: number
  server_id: number
  server_name: string
  status: string
  message: string | null
  config_hash: string | null
  created_at: string | null
}

export interface RemnawaveNginxAvailableServer {
  id: number
  name: string
  url: string
  active_profile_id: number | null
  sync_status: string | null
  detected: boolean
  domain: string | null
  folder: string | null
}

export interface RemnawaveNginxServerStatus {
  server_id: number
  server_name: string
  online: boolean
  domain: string | null
  sync_status: 'synced' | 'pending' | 'failed' | 'denied' | null
  is_synced: boolean
  detected: boolean
  nginx_enabled: boolean
  last_sync_at: string | null
}

export interface RemnawaveNginxNodeStatus {
  container: { exists: boolean; running: boolean; image: string | null }
  config_hash: string | null
  // Нет у старых агентов; null — буфер полный или задан в профиле вручную
  reduced_upload_buffer?: { buffer_kb: number; ram_gb: number; full_ram_gb: number } | null
}

export const remnawaveNginxApi = {
  getProfiles: () =>
    api.get<RemnawaveNginxProfile[]>('/remnawave-nginx-profiles/'),
  createProfile: (data: { name: string; description?: string; config_content?: string; options?: Partial<RemnawaveNginxOptions> }) =>
    api.post<RemnawaveNginxProfile>('/remnawave-nginx-profiles/', data),
  getProfile: (id: number) =>
    api.get<RemnawaveNginxProfileDetail>(`/remnawave-nginx-profiles/${id}`),
  updateProfile: (id: number, data: { name?: string; description?: string; config_content?: string }) =>
    api.put<{ success: boolean; id: number }>(`/remnawave-nginx-profiles/${id}`, data),
  deleteProfile: (id: number) =>
    api.delete(`/remnawave-nginx-profiles/${id}`),
  updateOptions: (id: number, options: RemnawaveNginxOptions) =>
    api.put<{ success: boolean; config_content: string }>(`/remnawave-nginx-profiles/${id}/options`, { options }),
  regenerateConfig: (id: number) =>
    api.post<{ config_content: string }>(`/remnawave-nginx-profiles/${id}/regenerate-config`),
  validateConfig: (config_content: string) =>
    api.post<{ valid: boolean; message: string }>('/remnawave-nginx-profiles/validate', { config_content }),
  importFromNode: (serverId: number) =>
    api.post<{ content: string; detected_domain: string | null; has_markers: boolean }>('/remnawave-nginx-profiles/import-from-node', { server_id: serverId }),
  getCloudflareRanges: () =>
    api.get<{ ranges: string[] }>('/remnawave-nginx-profiles/cloudflare-ranges'),
  getAvailableServers: () =>
    api.get<RemnawaveNginxAvailableServer[]>('/remnawave-nginx-profiles/available-servers'),
  linkServer: (profileId: number, serverId: number, domain: string | null) =>
    api.post(`/remnawave-nginx-profiles/${profileId}/servers/${serverId}`, { domain }),
  updateServerDomain: (profileId: number, serverId: number, domain: string) =>
    api.put(`/remnawave-nginx-profiles/${profileId}/servers/${serverId}/domain`, { domain }),
  unlinkServer: (profileId: number, serverId: number) =>
    api.delete<{ success: boolean; nginx_stop_scheduled: boolean; nginx_stop_skipped: 'offline' | 'denied' | 'old_agent' | null }>(
      `/remnawave-nginx-profiles/${profileId}/servers/${serverId}`,
    ),
  // Запуск на ноде ждёт docker compose up и проверку, что nginx не упал сразу
  setServerPower: (profileId: number, serverId: number, enabled: boolean) =>
    api.put<{ success: boolean; message: string; nginx_enabled: boolean }>(
      `/remnawave-nginx-profiles/${profileId}/servers/${serverId}/power`, { enabled }, { timeout: 140000 },
    ),
  syncAll: (profileId: number) =>
    api.post<{ job: ProfileRollout<RemnawaveNginxSyncResult> }>(`/remnawave-nginx-profiles/${profileId}/sync`),
  syncState: (profileId: number) =>
    api.get<{ job: ProfileRollout<RemnawaveNginxSyncResult> | null }>(`/remnawave-nginx-profiles/${profileId}/sync`),
  syncOne: (profileId: number, serverId: number) =>
    api.post<RemnawaveNginxSyncResult>(`/remnawave-nginx-profiles/${profileId}/sync/${serverId}`, undefined, { timeout: 90000 }),
  getSyncLog: (profileId: number, limit?: number) =>
    api.get<RemnawaveNginxSyncLogEntry[]>(`/remnawave-nginx-profiles/${profileId}/log`, { params: { limit: limit || 50 } }),
  getServersStatus: (profileId: number) =>
    api.get<RemnawaveNginxServerStatus[]>(`/remnawave-nginx-profiles/${profileId}/servers-status`),
  getRules: (profileId: number) =>
    api.get<RemnawaveNginxRulesResponse>(`/remnawave-nginx-profiles/${profileId}/rules`),
  addRule: (profileId: number, rule: RemnawaveNginxRule) =>
    api.post<{ success: boolean } & RemnawaveNginxRulesResponse>(`/remnawave-nginx-profiles/${profileId}/rules`, rule),
  updateRule: (profileId: number, ruleName: string, rule: RemnawaveNginxRule) =>
    api.put<{ success: boolean } & RemnawaveNginxRulesResponse>(`/remnawave-nginx-profiles/${profileId}/rules/${ruleName}`, rule),
  deleteRule: (profileId: number, ruleName: string) =>
    api.delete<{ success: boolean } & RemnawaveNginxRulesResponse>(`/remnawave-nginx-profiles/${profileId}/rules/${ruleName}`),
  // Per-node (через прокси-роутер)
  getNodeStatus: (serverId: number) =>
    api.get<RemnawaveNginxNodeStatus>(`/proxy/${serverId}/remnawave-nginx/status`),
  restartNode: (serverId: number) =>
    api.post(`/proxy/${serverId}/remnawave-nginx/restart`, undefined, { timeout: 130000 }),
}

// ==================== Firewall Profiles (UFW) ====================

export type FirewallRuleProtocol = 'tcp' | 'udp' | 'any'
export type FirewallRuleAction = 'allow' | 'deny'
export type FirewallRuleDirection = 'in' | 'out'
export type FirewallDefaultPolicy = 'allow' | 'deny' | 'reject'
export type FirewallSyncStatus = 'synced' | 'pending' | 'failed' | 'rolled_back' | 'denied' | null

export interface FirewallProfileRuleData {
  port: number
  protocol: FirewallRuleProtocol
  action: FirewallRuleAction
  from_ip: string | null
  direction: FirewallRuleDirection
  comment: string | null
}

// Массовое изменение правил: отсутствующее поле — «не менять», from_ip: null — «сбросить на любой»
export interface FirewallRuleBulkPatch {
  protocol?: FirewallRuleProtocol
  action?: FirewallRuleAction
  direction?: FirewallRuleDirection
  from_ip?: string | null
  comment?: string
}

export interface FirewallProfile {
  id: number
  name: string
  description: string | null
  rules: FirewallProfileRuleData[]
  default_incoming: FirewallDefaultPolicy
  default_outgoing: FirewallDefaultPolicy
  // «Принудительно»: нода применяет профиль и без allow на свой порт API — при любой раскатке
  force_apply: boolean
  position: number
  linked_servers_count: number
  synced_servers_count: number
  node_port_allowed: boolean
  node_api_port: number
  ssh_port_allowed: boolean
  // Эффективные SSH-порты привязанных серверов (sshd с ноды → креды доставки → 22);
  // без серверов — [ssh_default_port]
  ssh_ports: number[]
  ssh_ports_blocked: number[]
  ssh_default_port: number
  created_at: string | null
  updated_at: string | null
}

export interface FirewallProfileServerInfo {
  server_id: number
  server_name: string
  server_url: string
  ssh_port: number
  sync_status: FirewallSyncStatus
  rules_hash: string | null
  is_synced: boolean
  last_sync_at: string | null
}

export interface FirewallProfileWithServers extends FirewallProfile {
  rules_hash: string
  servers: FirewallProfileServerInfo[]
}

export interface FirewallSyncResult {
  server_id: number
  server_name: string
  success: boolean
  message: string
  rolled_back: boolean
  // Сервер был офлайн: профиль не отправлен, панель раскатает его при возвращении ноды в сеть
  queued?: boolean
}

export interface FirewallSyncLogEntry {
  id: number
  server_id: number
  server_name: string
  status: string
  message: string | null
  rules_hash: string | null
  created_at: string | null
}

export interface FirewallAvailableServer {
  id: number
  name: string
  url: string
  active_profile_id: number | null
  sync_status: FirewallSyncStatus
  folder?: string | null
}

export const firewallProfilesApi = {
  list: () =>
    api.get<FirewallProfile[]>('/firewall-profiles/'),
  create: (data: {
    name: string
    description?: string | null
    rules?: FirewallProfileRuleData[] | null
    default_incoming?: FirewallDefaultPolicy
    default_outgoing?: FirewallDefaultPolicy
  }) => api.post<FirewallProfile>('/firewall-profiles/', data),
  get: (id: number) =>
    api.get<FirewallProfileWithServers>(`/firewall-profiles/${id}`),
  update: (
    id: number,
    data: Partial<{
      name: string
      description: string | null
      rules: FirewallProfileRuleData[]
      default_incoming: FirewallDefaultPolicy
      default_outgoing: FirewallDefaultPolicy
      force_apply: boolean
    }>,
  ) => api.put<FirewallProfile>(`/firewall-profiles/${id}`, data),
  delete: (id: number) =>
    api.delete(`/firewall-profiles/${id}`),
  clone: (id: number, name?: string) =>
    api.post<FirewallProfile>(`/firewall-profiles/${id}/clone`, { name: name ?? null }),
  addRule: (profileId: number, rule: FirewallProfileRuleData) =>
    api.post<{ success: boolean; rules: FirewallProfileRuleData[] }>(
      `/firewall-profiles/${profileId}/rules`, rule,
    ),
  updateRule: (profileId: number, index: number, rule: FirewallProfileRuleData) =>
    api.put<{ success: boolean; rules: FirewallProfileRuleData[] }>(
      `/firewall-profiles/${profileId}/rules/${index}`, rule,
    ),
  deleteRule: (profileId: number, index: number) =>
    api.delete<{ success: boolean; rules: FirewallProfileRuleData[] }>(
      `/firewall-profiles/${profileId}/rules/${index}`,
    ),
  addRulesBulk: (profileId: number, rules: FirewallProfileRuleData[]) =>
    api.post<{ success: boolean; added: number; skipped: number; rules: FirewallProfileRuleData[] }>(
      `/firewall-profiles/${profileId}/rules/bulk`, { rules },
    ),
  updateRulesBulk: (profileId: number, indexes: number[], patch: FirewallRuleBulkPatch) =>
    api.post<{ success: boolean; rules: FirewallProfileRuleData[] }>(
      `/firewall-profiles/${profileId}/rules/bulk-update`, { indexes, patch },
    ),
  deleteRulesBulk: (profileId: number, indexes: number[]) =>
    api.post<{ success: boolean; rules: FirewallProfileRuleData[] }>(
      `/firewall-profiles/${profileId}/rules/bulk-delete`, { indexes },
    ),
  linkServer: (profileId: number, serverId: number) =>
    api.post(`/firewall-profiles/${profileId}/servers/${serverId}`),
  unlinkServer: (profileId: number, serverId: number) =>
    api.delete(`/firewall-profiles/${profileId}/servers/${serverId}`),
  linkServersBulk: (profileId: number, serverIds: number[]) =>
    api.post<{ success: boolean; linked: number }>(
      `/firewall-profiles/${profileId}/servers/bulk-link`, { server_ids: serverIds },
    ),
  unlinkServersBulk: (profileId: number, serverIds: number[]) =>
    api.post<{ success: boolean; unlinked: number }>(
      `/firewall-profiles/${profileId}/servers/bulk-unlink`, { server_ids: serverIds },
    ),
  syncAll: (profileId: number) =>
    api.post<{ job: ProfileRollout<FirewallSyncResult> }>(`/firewall-profiles/${profileId}/sync`),
  syncSelected: (profileId: number, serverIds: number[]) =>
    api.post<{ job: ProfileRollout<FirewallSyncResult> }>(
      `/firewall-profiles/${profileId}/sync`, { server_ids: serverIds },
    ),
  syncState: (profileId: number) =>
    api.get<{ job: ProfileRollout<FirewallSyncResult> | null }>(`/firewall-profiles/${profileId}/sync`),
  syncOne: (profileId: number, serverId: number) =>
    api.post<FirewallSyncResult>(`/firewall-profiles/${profileId}/sync/${serverId}`),
  getLog: (profileId: number, limit = 50) =>
    api.get<FirewallSyncLogEntry[]>(
      `/firewall-profiles/${profileId}/log`, { params: { limit } },
    ),
  getAvailableServers: () =>
    api.get<FirewallAvailableServer[]>('/firewall-profiles/available-servers'),
}

// ==================== DNAT Profiles (проброс портов через iptables nat) ====================

export type DnatProtocol = 'tcp' | 'udp' | 'both'
// per_server — каждой ноде свой IP из списка (распределяет панель); остальные — нода раскидывает соединения сама
export type DnatDistribution = 'per_server' | 'random' | 'round_robin' | 'client_hash'
export type DnatSyncStatus = 'synced' | 'pending' | 'failed' | 'denied' | null

export interface DnatRuleData {
  name: string
  protocol: DnatProtocol
  listen_port: number
  listen_port_end: number | null
  // Один IPv4 или несколько через запятую
  target_ip: string
  distribution: DnatDistribution
  // 0 — порт назначения равен входящему (для диапазона порты сохраняются)
  target_port: number
  masquerade: boolean
  // Маскировка транзита на ноде: TTL=64 + MSS clamp на потоках правила
  mask_ttl: boolean
  enabled: boolean
  comment: string | null
}

export interface DnatProfile {
  id: number
  name: string
  description: string | null
  rules: DnatRuleData[]
  position: number
  linked_servers_count: number
  synced_servers_count: number
  ssh_port_covered: boolean
  ssh_default_port: number
  node_api_port: number
  created_at: string | null
  updated_at: string | null
}

export interface DnatProfileServerInfo {
  server_id: number
  server_name: string
  server_url: string
  sync_status: DnatSyncStatus
  rules_hash: string | null
  is_synced: boolean
  last_sync_at: string | null
  // Порядок привязки (с 1): по нему сервер получает свой IP из списка назначения правила
  link_position: number
  // Правило → IP, доставшийся этому серверу (только для правил с несколькими IP)
  targets: Record<string, string>
}

export interface DnatProfileWithServers extends DnatProfile {
  rules_hash: string
  servers: DnatProfileServerInfo[]
}

export interface DnatSyncResult {
  server_id: number
  server_name: string
  success: boolean
  message: string
  queued: boolean
}

export interface DnatSyncLogEntry {
  id: number
  server_id: number
  server_name: string
  status: string
  message: string | null
  rules_hash: string | null
  created_at: string | null
}

export interface DnatAvailableServer {
  id: number
  name: string
  url: string
  active_profile_id: number | null
  sync_status: DnatSyncStatus
  folder?: string | null
}

export interface DnatTargetCounters {
  ip: string
  present: boolean
  conns: number
  packets_in: number
  bytes_in: number
  packets_out: number
  bytes_out: number
  probe?: LossProbeStats | null
}

export type NetworkAddressFamily = 'ipv4' | 'ipv6'

export interface NetworkAddress {
  address: string
  prefix: number
  family: NetworkAddressFamily
  scope: string
  managed: boolean
  primary: boolean
  dynamic: boolean
  gateway?: string | null
}

export interface NetworkInterface {
  name: string
  is_up: boolean
  is_default: boolean
  kind: 'physical' | 'bond' | 'vlan' | 'bridge'
  addresses: NetworkAddress[]
  /** Опущенную карту подняла панель вместе с адресами; с последним адресом опустит */
  brought_up?: boolean
}

export interface NetworkAddressRef {
  address: string
  prefix: number
  gateway?: string | null
}

export type NetworkTxStatus = 'applying' | 'pending' | 'confirmed' | 'rolled_back' | 'failed'

export interface NetworkTransaction {
  id: string
  status: NetworkTxStatus
  interface: string
  backend: string
  added: string[]
  removed: string[]
  started_at: string | null
  deadline_at: string | null
  finished_at: string | null
  message: string
  warnings: string[]
}

export interface NetworkJobSnapshot {
  id: string
  phase: 'applying' | 'confirming' | 'done'
  status: 'pending' | 'confirmed' | 'rolled_back' | 'failed'
  transaction_id: string | null
  interface: string
  added: NetworkAddressRef[]
  removed: NetworkAddressRef[]
  restored: NetworkAddressRef[]
  started_at: string
  deadline_at: string | null
  attempts: number
  last_error: string | null
  message: string | null
  error_log: string | null
  rolled_back: boolean
  warnings: string[]
  reachability: Record<string, boolean> | null
  /** Ответы через свою карту, которые панель включала сама; null — не понадобились */
  nic_routing_enabled: boolean | null
  nic_routing_error: string | null
}

/** primary — карта основного default, отвечает через неё и так; routed — через свою таблицу */
export type NicRoutingRole = 'primary' | 'routed' | 'no_gateway' | 'out_of_range'

export interface NicRoutingInterface {
  name: string
  role: NicRoutingRole
  table: number
  gateway: string | null
  addresses: string[]
}

export interface NicRoutingState {
  supported: boolean
  message?: string | null
  enabled: boolean
  /** Служба на хосте ноды работает и возвращает правила после перезапуска сети */
  active: boolean
  /** Включено — правила в ядре на месте; выключено — своих правил не осталось */
  in_sync: boolean
  interfaces: NicRoutingInterface[]
}

export interface NetworkState {
  supported: boolean
  message?: string | null
  min_node_version: string
  min_node_version_gateway?: string
  min_node_version_hoster_removal?: string
  min_node_version_link_up?: string
  min_node_version_nic_routing?: string
  // Адрес, по которому панель ходит на ноду: его удалить нельзя
  access_address?: string | null
  node_version?: string | null
  backend?: string | null
  backend_detail?: string
  default_interface?: string | null
  default_gateway?: Partial<Record<NetworkAddressFamily, string>>
  interfaces: NetworkInterface[]
  managed: { interface: string; address: string; prefix: number; gateway?: string | null }[]
  // Адреса хостера, снятые панелью: в конфиге хостера остались, нода снимает их после перезагрузки
  suppressed?: { interface: string; address: string; prefix: number }[]
  transaction: NetworkTransaction | null
  history: NetworkTransaction[]
  rollback_timeout_sec?: number
  job: NetworkJobSnapshot | null
  /** Ответы через свою карту; нет у нод старше min_node_version_nic_routing */
  nic_routing?: NicRoutingState | null
  /** Нода не отвечает: это копия её ответа, снятая панелью в этот момент */
  saved_at?: string
  /** Копии не было — интерфейсы и адреса взяты из последних метрик ноды, без шлюзов и пометок «добавлен панелью» */
  from_metrics?: boolean
}

export interface NetworkPreview {
  count: number
  ipv4: number
  ipv6: number
  addresses: { address: string; prefix: number; family: NetworkAddressFamily }[]
}

export interface BandwidthLimitState {
  enabled: boolean
  mbit: number
  iface: string
  applied: boolean
  applied_mbit: number | null
  qdisc: 'cake' | 'tbf' | null
  in_sync: boolean
  /** Нода не отвечает: это копия её ответа, снятая панелью в этот момент */
  saved_at?: string
}

export interface HosterFinding {
  id: string
  category: string
  title: string
  detail: string
  severity: 'info' | 'warning' | 'danger'
  access_critical: boolean
  default_selected: boolean
  remove_hint: string
}

export interface HosterScanState {
  supported: boolean
  min_node_version?: string
  node_version?: string | null
  hoster_hint?: string | null
  generated_at?: string | null
  findings: HosterFinding[]
  /** Нода не отвечает: это копия её ответа, снятая панелью в этот момент */
  saved_at?: string
}

export interface HosterPurgeResultItem {
  id: string
  ok: boolean
  message: string
}

export interface HosterPurgeResponse {
  results: HosterPurgeResultItem[]
  reboot_recommended: boolean
}

export interface DnatRuleCounters {
  name: string
  present: boolean
  conns: number
  packets_in: number
  bytes_in: number
  packets_out: number
  bytes_out: number
  targets: DnatTargetCounters[]
}

export interface DnatNodeState {
  /** Нода не отвечает: это копия её ответа, снятая панелью в этот момент */
  saved_at?: string
  available: boolean
  ip_forward: boolean
  rules: DnatRuleData[]
  rules_hash: string
  healthy: boolean
  missing: string[]
  counters: DnatRuleCounters[]
  applied_at: string | null
  message: string | null
}

export const dnatProfilesApi = {
  list: () => api.get<DnatProfile[]>('/dnat-profiles/'),
  create: (data: { name: string; description?: string | null; rules?: DnatRuleData[] | null }) =>
    api.post<DnatProfile>('/dnat-profiles/', data),
  get: (id: number) => api.get<DnatProfileWithServers>(`/dnat-profiles/${id}`),
  update: (id: number, data: Partial<{ name: string; description: string | null; rules: DnatRuleData[] }>) =>
    api.put<DnatProfile>(`/dnat-profiles/${id}`, data),
  delete: (id: number) => api.delete(`/dnat-profiles/${id}`),
  clone: (id: number, name?: string) =>
    api.post<DnatProfile>(`/dnat-profiles/${id}/clone`, { name: name ?? null }),
  addRule: (profileId: number, rule: DnatRuleData) =>
    api.post<{ success: boolean; rules: DnatRuleData[] }>(`/dnat-profiles/${profileId}/rules`, rule),
  updateRule: (profileId: number, index: number, rule: DnatRuleData) =>
    api.put<{ success: boolean; rules: DnatRuleData[] }>(`/dnat-profiles/${profileId}/rules/${index}`, rule),
  deleteRule: (profileId: number, index: number) =>
    api.delete<{ success: boolean; rules: DnatRuleData[] }>(`/dnat-profiles/${profileId}/rules/${index}`),
  linkServer: (profileId: number, serverId: number) =>
    api.post(`/dnat-profiles/${profileId}/servers/${serverId}`),
  unlinkServer: (profileId: number, serverId: number) =>
    api.delete(`/dnat-profiles/${profileId}/servers/${serverId}`),
  syncAll: (profileId: number) =>
    api.post<{ job: ProfileRollout<DnatSyncResult> }>(`/dnat-profiles/${profileId}/sync`),
  syncState: (profileId: number) =>
    api.get<{ job: ProfileRollout<DnatSyncResult> | null }>(`/dnat-profiles/${profileId}/sync`),
  syncOne: (profileId: number, serverId: number) =>
    api.post<DnatSyncResult>(`/dnat-profiles/${profileId}/sync/${serverId}`),
  getLog: (profileId: number, limit = 50) =>
    api.get<DnatSyncLogEntry[]>(`/dnat-profiles/${profileId}/log`, { params: { limit } }),
  getAvailableServers: () => api.get<DnatAvailableServer[]>('/dnat-profiles/available-servers'),
}

// ==================== Порты HAProxy и DNAT ====================

export type PortRange = [number, number]

export interface ServerPortUsage {
  // Правила на ноде при запущенном HAProxy + правила привязанного HAProxy-профиля
  haproxy_ports: number[]
  // Включённые правила DNAT-профиля, ловящие TCP
  dnat_ranges: PortRange[]
  dnat_profile_id: number | null
}

// Ключ — id сервера; серверов без HAProxy и DNAT в ответе нет
export type PortUsageMap = Record<number, ServerPortUsage>

export const portUsageApi = {
  get: (serverId?: number) =>
    api.get<PortUsageMap>('/port-usage', { params: serverId === undefined ? undefined : { server_id: serverId } }),
}

// ==================== Torrent Blocker ====================

export type TorrentBlockerServerMode = 'exclude' | 'include'

/**
 * Сервер в списке режима. Пустые ports без override — порты папки, а без них способ
 * режима по умолчанию (exclude: не банить, include: весь IP); override — своя настройка
 * сервера главнее папки (с непустыми ports всегда true).
 */
export interface TorrentBlockerServerRule {
  id: number
  ports: string[]
  override: boolean
}

/** Порты для серверов папки из списка, у которых нет своей настройки */
export interface TorrentBlockerFolderRule {
  name: string
  ports: string[]
}

export interface TorrentBlockerSettings {
  enabled: boolean
  poll_interval_minutes: number
  ban_duration_minutes: number
  server_mode: TorrentBlockerServerMode
  excluded_servers: TorrentBlockerServerRule[]
  included_servers: TorrentBlockerServerRule[]
  excluded_folders: TorrentBlockerFolderRule[]
  included_folders: TorrentBlockerFolderRule[]
  webhook_enabled: boolean
  webhook_url: string
  webhook_secret: string
  webhook_delay_seconds: number
  port_ban_min_node_version: string
  port_ban_unsupported_server_ids: number[]
  /** В смешанном балансере релея пойманный клиент попадает только на серверы без запрета торрентов */
  dest_ban_enabled: boolean
  /** Сколько дней релей держит пойманного на серверах без запрета; 0 — столько же, сколько длится бан */
  dest_ban_days: number
  /** Сервер, созданный в папке или перенесённый в неё, сам попадает в список, где папка стоит целиком */
  folder_auto_add: boolean
  dest_ban_min_node_version: string
  /** Активные релеи с HAProxy-профилем, чья нода запрет назначений ещё не умеет */
  dest_ban_unsupported_server_ids: number[]
}

export interface TorrentBlockerStatus {
  running: boolean
  enabled: boolean
  last_poll_at: string | null
  last_poll_status: string | null
  last_poll_message: string | null
  last_ips_banned: number
  last_reports_processed: number
  total_ips_banned: number
  total_cycles: number
}

export type TorrentBlockerStatsRange = '24h' | '7d' | '30d'

export interface TorrentBlockerStatsBucket {
  time: string
  count: number
}

export interface TorrentBlockerInternalStats {
  range: TorrentBlockerStatsRange
  currently_banned: number
  total_in_range: number
  buckets: TorrentBlockerStatsBucket[]
}

export interface TorrentBlockerActiveBan {
  ip: string
  banned_at: string | null
  expires_at: string | null
}

export interface TorrentBlockerUnbanResult {
  ip: string
  total: number
  lifted: number
  failed: string[]
  whole_ip_only: string[]
  skipped: number
}

export const torrentBlockerApi = {
  getSettings: () =>
    api.get<TorrentBlockerSettings>('/torrent-blocker/settings'),
  updateSettings: (data: Partial<TorrentBlockerSettings>) =>
    api.put<TorrentBlockerSettings>('/torrent-blocker/settings', data),
  getStatus: () =>
    api.get<TorrentBlockerStatus>('/torrent-blocker/status'),
  getInternalStats: (range: TorrentBlockerStatsRange) =>
    api.get<TorrentBlockerInternalStats>('/torrent-blocker/stats-internal', { params: { range } }),
  getActiveBans: (start = 0, size = 50) =>
    api.get<{ records: TorrentBlockerActiveBan[]; total: number }>('/torrent-blocker/active-bans', { params: { start, size } }),
  unban: (ip: string) =>
    api.post<TorrentBlockerUnbanResult>('/torrent-blocker/unban', { ip }),
  pollNow: () =>
    api.post('/torrent-blocker/poll-now'),
  testWebhook: (webhookUrl: string, webhookSecret: string) =>
    api.post<{ success: boolean; message: string }>('/torrent-blocker/test-webhook', {
      webhook_url: webhookUrl,
      webhook_secret: webhookSecret || null,
    }),
}

// ==================== Exit Proxy ====================
// Локальный SOCKS5 на нодах с пулом исходящих IP; логика выбора выхода живёт на ноде

export type ExitProxyInstallStatus = 'off' | 'pending' | 'active' | 'failed' | 'denied' | 'unsupported'
export type ExitProxySelectMode = 'auto' | 'manual'
export type ExitProxyBuiltinCheckKey = 'google_country' | 'google_captcha' | 'gemini'

export interface ExitProxySettings {
  enabled: boolean
  check_interval_min: number
  port: number
  blocked_countries: string[]
  notify_enabled: boolean
  min_node_version: string
  last_cycle_at: string | null
  last_cycle_error: string | null
}

export type ExitProxySettingsPatch = Partial<Pick<
  ExitProxySettings, 'enabled' | 'check_interval_min' | 'port' | 'blocked_countries' | 'notify_enabled'
>>

export interface ExitProxyStatus {
  running: boolean
  last_tick_at: string | null
  last_error: string | null
  enabled: boolean
  port: number
  min_node_version: string
}

export interface ExitCandidateCheck {
  ok: boolean
  status: number | null
  detail: string
}

export interface ExitCandidate {
  tag: string
  kind: 'ip' | 'warp'
  label: string
  ip: string | null
  primary: boolean
  managed: boolean
  priority: number
  enabled: boolean
  healthy: boolean | null
  country: string | null
  country_confirm: string | null
  captcha: boolean
  gemini: string | null
  checks: Record<string, ExitCandidateCheck>
  checked_at: string | null
  error: string | null
}

export interface ExitProxyCurrentExit {
  tag: string
  label: string
  ip: string | null
  country: string | null
  healthy: boolean | null
}

export interface ExitProxySelfTest {
  ok: boolean
  ip: string | null
  expected: string | null
  at: string | null
  error: string | null
}

export interface ExitProxyNode {
  server_id: number
  name: string
  folder: string | null
  online: boolean
  node_version: string | null
  enabled: boolean
  install_status: ExitProxyInstallStatus
  sync_error: string | null
  listening: boolean
  listen_error: string | null
  select_mode: ExitProxySelectMode
  pinned_candidate: string | null
  current_exit: ExitProxyCurrentExit | null
  candidates: ExitCandidate[]
  warp: { present: boolean }
  check_in_progress: boolean
  last_check_at: string | null
  last_check_error: string | null
  self_test: ExitProxySelfTest | null
  stats: { active_connections: number; total_connections: number; failed_connections: number }
  last_status_at: string | null
}

export interface ExitProxyNodePatch {
  enabled?: boolean
  select_mode?: ExitProxySelectMode
  pinned_candidate?: string
  candidates_order?: string[]
  candidates_disabled?: string[]
}

export interface ExitProxyCustomCheck {
  id: string
  name: string
  url: string
  enabled: boolean
  block_status: number[]
  block_regex: string
  block_url_regex: string
  expect_status: number | null
}

export type ExitProxyCustomCheckInput = Omit<ExitProxyCustomCheck, 'id'>

export interface ExitProxyChecks {
  builtin: { key: ExitProxyBuiltinCheckKey; enabled: boolean }[]
  custom: ExitProxyCustomCheck[]
}

export interface ExitProxyLogEntry {
  id: number
  at: string | null
  server_id: number
  server_name: string
  kind: string
  from: string | null
  to: string | null
  reason: string | null
}

export interface ExitProxySnippet {
  outbound_json: string
  rules_json: string
  text: string
}

export const warpInstallStreamUrl = (jobId: string) =>
  `/api/exit-proxy/warp-install/${jobId}/stream`

// Проверка «сейчас» ждёт прогон на ноде (до 3 минут) — таймаут задан явно
const EXIT_PROXY_CHECK_TIMEOUT_MS = 200_000
const EXIT_PROXY_NODE_TIMEOUT_MS = 60_000

export const exitProxyApi = {
  getSettings: () => api.get<ExitProxySettings>('/exit-proxy/settings'),
  updateSettings: (data: ExitProxySettingsPatch) =>
    api.put<ExitProxySettings>('/exit-proxy/settings', data),
  getStatus: () => api.get<ExitProxyStatus>('/exit-proxy/status'),
  getNodes: () => api.get<{ nodes: ExitProxyNode[] }>('/exit-proxy/nodes'),
  updateNode: (serverId: number, patch: ExitProxyNodePatch) =>
    api.put<ExitProxyNode>(`/exit-proxy/nodes/${serverId}`, patch, { timeout: EXIT_PROXY_NODE_TIMEOUT_MS }),
  checkNow: (serverId: number) =>
    api.post<ExitProxyNode>(`/exit-proxy/nodes/${serverId}/check-now`, undefined, { timeout: EXIT_PROXY_CHECK_TIMEOUT_MS }),
  switchExit: (serverId: number, tag: string) =>
    api.post<ExitProxyNode>(`/exit-proxy/nodes/${serverId}/switch`, { tag }, { timeout: EXIT_PROXY_NODE_TIMEOUT_MS }),
  installWarp: (serverId: number) =>
    api.post<{ job_id: string }>(`/exit-proxy/nodes/${serverId}/install-warp`),
  warpInstallJobs: () =>
    api.get<{ jobs: RemnawaveInstallJobInfo[] }>('/exit-proxy/warp-install/jobs'),
  getChecks: () => api.get<ExitProxyChecks>('/exit-proxy/checks'),
  setBuiltinCheck: (key: ExitProxyBuiltinCheckKey, enabled: boolean) =>
    api.put<ExitProxyChecks>(`/exit-proxy/checks/builtin/${key}`, { enabled }),
  addCheck: (data: ExitProxyCustomCheckInput) =>
    api.post<ExitProxyChecks>('/exit-proxy/checks/custom', data),
  updateCheck: (id: string, data: ExitProxyCustomCheckInput) =>
    api.put<ExitProxyChecks>(`/exit-proxy/checks/custom/${id}`, data),
  deleteCheck: (id: string) =>
    api.delete<ExitProxyChecks>(`/exit-proxy/checks/custom/${id}`),
  getSnippet: () => api.get<ExitProxySnippet>('/exit-proxy/snippet'),
  getLog: (limit = 100) =>
    api.get<{ events: ExitProxyLogEntry[] }>('/exit-proxy/log', { params: { limit } }),
}

// ── Пул исходящих адресов ──

export type SourcePoolInstallStatus = 'off' | 'pending' | 'active' | 'drift' | 'failed' | 'denied' | 'unsupported'

export type SourcePoolMode = 'auto' | 'manual'

// Метка (строкой, как в JSON) → адрес
export type SourcePoolAssignments = Record<string, string>

export interface SourcePoolAddress {
  address: string
  excluded: boolean
  marks: number
}

export interface SourcePoolBinding {
  mark: number
  address: string
}

export interface SourcePoolNodeView {
  server_id: number
  name: string
  online: boolean
  node_version: string | null
  min_node_version: string
  min_node_version_manual: string
  supported_by_node: boolean
  supports_manual: boolean
  enabled: boolean
  mode: SourcePoolMode
  assignments: SourcePoolAssignments
  bindings: SourcePoolBinding[]
  unavailable_marks: number[]
  install_status: SourcePoolInstallStatus
  sync_error: string | null
  interface: string | null
  addresses: SourcePoolAddress[]
  excluded: string[]
  active_count: number
  mark_count: number | null
  mark_base: number | null
  in_sync: boolean
  missing_marks: number[]
  conflict: string | null
  node_error: string | null
  last_state_at: string | null
}

export interface SourcePoolSnippet {
  outbounds_json: string
  routing_json: string
  text: string
}

const SOURCE_POOL_NODE_TIMEOUT_MS = 40000

export interface SourcePoolNodePatch {
  enabled?: boolean
  mode?: SourcePoolMode
  excluded?: string[]
  assignments?: SourcePoolAssignments
}

export const sourcePoolApi = {
  getNodes: () => api.get<{ nodes: SourcePoolNodeView[] }>('/source-pool/nodes'),
  getNode: (serverId: number) => api.get<SourcePoolNodeView>(`/source-pool/nodes/${serverId}`),
  updateNode: (serverId: number, patch: SourcePoolNodePatch) =>
    api.put<SourcePoolNodeView>(`/source-pool/nodes/${serverId}`, patch, { timeout: SOURCE_POOL_NODE_TIMEOUT_MS }),
  refreshNode: (serverId: number) =>
    api.post<SourcePoolNodeView>(`/source-pool/nodes/${serverId}/refresh`, undefined, { timeout: SOURCE_POOL_NODE_TIMEOUT_MS }),
  getSnippet: () => api.get<SourcePoolSnippet>('/source-pool/snippet'),
}

// ── GRE-туннели DDoS-Guard ──

export type GreInstallStatus = 'off' | 'pending' | 'active' | 'drift' | 'failed' | 'denied' | 'unsupported'

/** ok — поднят как задан; drift — расходится, нода вернёт сама; no_local — GRE SRC нет на интерфейсах;
 * conflict — на сервере уже есть чужой туннель с теми же адресами */
export type GreLinkState = 'ok' | 'drift' | 'missing' | 'no_local' | 'conflict'

/** alive — пакеты идут; waiting — туннель только появился; silent — пакетов нет дольше порога */
export type GreActivity = 'alive' | 'waiting' | 'silent'

export interface GreTunnelInput {
  slot?: number | null
  local: string
  remote: string
  pe?: string | null
  ce: string
  health_net: string
}

export interface GreTunnelView {
  slot: number
  name: string
  local: string
  remote: string
  pe: string
  ce: string
  health_net: string
  link: GreLinkState | null
  mtu: number | null
  conflict_with: string | null
  rx_bytes: number
  tx_bytes: number
  rx_packets: number
  tx_packets: number
  activity: GreActivity
  last_rx_at: string | null
}

export interface GreNodeView {
  server_id: number
  name: string
  online: boolean
  node_version: string | null
  min_node_version: string
  supported_by_node: boolean
  install_status: GreInstallStatus
  sync_error: string | null
  node_error: string | null
  notify: boolean
  tunnels: GreTunnelView[]
  max_tunnels: number
  default_remote: string
  default_health_net: string
  silent_after_seconds: number
  last_state_at: string | null
}

export interface GreCheckResult {
  slot: number
  ping_sent: number
  ping_received: number
  rtt_ms: number | null
  https_ok: boolean
  external_ip: string | null
  https_error: string | null
}

const GRE_NODE_TIMEOUT_MS = 40000

export const greApi = {
  getNode: (serverId: number) => api.get<GreNodeView>(`/gre/nodes/${serverId}`),
  updateNode: (serverId: number, patch: { tunnels?: GreTunnelInput[]; notify?: boolean }) =>
    api.put<GreNodeView>(`/gre/nodes/${serverId}`, patch, { timeout: GRE_NODE_TIMEOUT_MS }),
  refreshNode: (serverId: number) =>
    api.post<GreNodeView>(`/gre/nodes/${serverId}/refresh`, undefined, { timeout: GRE_NODE_TIMEOUT_MS }),
  checkTunnel: (serverId: number, slot: number) =>
    api.post<GreCheckResult>(`/gre/nodes/${serverId}/check`, { slot }, { timeout: GRE_NODE_TIMEOUT_MS }),
}

export default api
