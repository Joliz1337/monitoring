import { useEffect, useMemo, useState, useCallback, useRef, forwardRef, memo, type ForwardedRef, type ReactNode } from 'react'
import { useOpenIds } from '../hooks/useOpenIds'
import { useProfileRollout } from '../hooks/useProfileRollout'
import { useStableHandler } from '../hooks/useStableHandler'
import { DndContext, closestCenter, KeyboardSensor, PointerSensor, TouchSensor, useSensor, useSensors, type DragEndEvent } from '@dnd-kit/core'
import { arrayMove, SortableContext, sortableKeyboardCoordinates, verticalListSortingStrategy, useSortable } from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { FileCode2, Plus, Play, RefreshCw, Trash2, Server, ChevronDown, ChevronRight, Edit3, Link2, Unlink, Loader2, CheckCircle2, XCircle, AlertCircle, Clock, History, X, Code, Save, AlertTriangle, Activity, Scale, Cpu, Lock, GripVertical, ShieldCheck, Copy, ClipboardPaste, ArrowRightLeft } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { motion, AnimatePresence } from 'framer-motion'
import { toast } from 'sonner'
import { formatBitsPerSec } from '../utils/format'
import { uniqueCopyName } from '../utils/ruleClone'
import { copyToClipboard } from '../utils/clipboard'
import { formatServerLines } from '../utils/haproxyServerLines'
import { reuseUnchanged } from '../utils/reuseUnchanged'
import { withPublicAddress } from '../utils/reserveLink'
import {
  haproxyProfilesApi,
  proxyApi,
  HAProxyConfigProfile,
  HAProxyProfileDetail,
  HAProxyProfileOptions,
  HAProxyProfileRule,
  HAProxySniMode,
  HAProxySyncResult,
  HAProxySyncLogEntry,
  HAProxyAvailableServer,
  HAProxyIpOwner,
  HAProxyIpOwners,
  HAProxyLoadWeightLine,
  HAProxyLoadWeights,
  HAProxyServerStatus,
  BackendServer,
  BalancerOptions,
  PortRange,
  PortUsageMap,
  portUsageApi,
} from '../api/client'
import { DYNAMIC_ALGORITHMS, capacityWeights, groupBackendsByServer, isCapacityInvalid, parseCapacity } from '../utils/loadWeights'
import { formatPortRanges, formatServerPorts, portsInterceptedOnServers, rangesCover, ServerRanges } from '../utils/portConflicts'
import { Tooltip } from '../components/ui/Tooltip'
import { FAQIcon } from '../components/FAQ'
import LinkServerPicker from '../components/haproxy/LinkServerPicker'
import ServerAddressesEditor from '../components/haproxy/ServerAddressesEditor'
import ServersPasteBox, { type ServersMergeMode } from '../components/haproxy/ServersPasteBox'
import ServersFromNodesBox from '../components/haproxy/ServersFromNodesBox'
import ServersPortBox from '../components/haproxy/ServersPortBox'
import ServerCapacitiesBox from '../components/haproxy/ServerCapacitiesBox'


function SyncStatusBadge({ status, online }: { status: string | null; online?: boolean }) {
  const { t } = useTranslation()
  if (!status) return null

  // Офлайн-сервер в ожидании синхронизации — раскатка отложена до его восстановления.
  if (status === 'pending' && online === false) {
    return (
      <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs border text-dark-300 bg-dark-700/40 border-dark-600/40">
        <Clock className="w-3.5 h-3.5" /> {t('haproxy_configs.waiting_server')}
      </span>
    )
  }

  const map: Record<string, { color: string; icon: React.ReactNode; label: string }> = {
    synced: { color: 'text-green-400 bg-green-500/10 border-green-500/20', icon: <CheckCircle2 className="w-3.5 h-3.5" />, label: t('haproxy_configs.synced') },
    pending: { color: 'text-yellow-400 bg-yellow-500/10 border-yellow-500/20', icon: <Clock className="w-3.5 h-3.5" />, label: t('haproxy_configs.pending') },
    failed: { color: 'text-red-400 bg-red-500/10 border-red-500/20', icon: <XCircle className="w-3.5 h-3.5" />, label: t('haproxy_configs.failed') },
    denied: { color: 'text-purple bg-purple/10 border-purple/20', icon: <Lock className="w-3.5 h-3.5" />, label: t('node_caps.status_denied') },
  }
  const s = map[status] || map.pending
  return (
    <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs border ${s.color}`}>
      {s.icon} {s.label}
    </span>
  )
}


// ==================== Balancer Constants ====================

const ALGORITHMS = [
  'leastconn', 'roundrobin', 'source', 'first',
] as const

const ALGO_NEEDS_HASH = new Set(['source'])

// maxconn 60000: к одному адресу:порту бэкенда физически не открыть больше
// ~64k соединений (лимит исходящих портов балансера), запас оставлен на
// TIME_WAIT и зарезервированные порты.
// Вес 100, а не единица HAProxy: доля задаётся с шагом в процент (120 — на 20% больше),
// и в той же шкале, что выдают авто-веса по CPU
const DEFAULT_SERVER: BackendServer = {
  name: 'srv1', address: '', port: 0, weight: 100,
  maxconn: 60000, check: true, inter: '5s', fall: 3, rise: 2,
  send_proxy: false, send_proxy_v2: true,
  backup: false, slowstart: '60s', disabled: false,
}

const SERVER_NAME_PATTERN = /^srv(\d+)$/

// Номер после самого большого srvN: по длине списка выходило занятое имя, стоило удалить сервер из середины
function nextServerName(servers: BackendServer[]): string {
  const numbers = servers.map(s => Number(SERVER_NAME_PATTERN.exec(s.name)?.[1] ?? 0))
  return `srv${Math.max(0, ...numbers) + 1}`
}

function sharedValue(values: number[]): number | undefined {
  return values.length > 0 && values.every(v => v === values[0]) ? values[0] : undefined
}

// Порт и вес нового сервера — как у остальных, если у них они одинаковые
function newBackendServer(servers: BackendServer[]): BackendServer {
  return {
    ...DEFAULT_SERVER,
    name: nextServerName(servers),
    port: sharedValue(servers.map(s => s.port).filter(port => port > 0)) ?? DEFAULT_SERVER.port,
    weight: sharedValue(servers.map(s => s.weight ?? 1)) ?? DEFAULT_SERVER.weight,
  }
}

// Новый сервер без имени или с уже занятым именем получает следующий srvN;
// при добавлении пустые строки формы (без адреса) уступают место новым
function mergeServers(current: BackendServer[], incoming: BackendServer[], mode: ServersMergeMode): BackendServer[] {
  const merged = mode === 'append' ? current.filter(s => s.address.trim()) : []
  for (const srv of incoming) {
    const nameTaken = !srv.name || merged.some(s => s.name === srv.name)
    merged.push(nameTaken ? { ...srv, name: nextServerName(merged) } : srv)
  }
  return merged
}

type ServersToolbox = 'paste' | 'nodes' | 'port'

function duplicateServerName(servers: BackendServer[]): string | undefined {
  const seen = new Set<string>()
  for (const { name } of servers) {
    if (seen.has(name)) return name
    seen.add(name)
  }
  return undefined
}

const DEFAULT_BALANCER_OPTIONS: BalancerOptions = {
  algorithm: 'leastconn', retries: 3, redispatch: true,
  health_check_type: 'tcp-check',
  sticky_type: 'stick-table', stick_table_type: 'ip',
  stick_table_size: '500k', stick_table_expire: '1h',
  fullconn: 100000, timeout_queue: '30s',
}

// ==================== Target owners ====================

const BALANCER_TARGETS_SHOWN = 2
const LOAD_WEIGHTS_POLL_MS = 10_000

type AddressRole = (owner: HAProxyIpOwner) => string

interface BalancerTarget {
  label: string
  roles: string[]
}

function findOwner(owners: HAProxyIpOwners, address: string): HAProxyIpOwner | undefined {
  return owners[address.trim().toLowerCase()]
}

function useAddressRole(): AddressRole {
  const { t } = useTranslation()
  return owner => owner.extra_number === null
    ? t('haproxy_configs.addresses_primary')
    : t('haproxy_configs.target_extra', { number: owner.extra_number })
}

function ownerLabel(owner: HAProxyIpOwner | undefined, addressRole: AddressRole): string | undefined {
  return owner && `${owner.name} · ${addressRole(owner)}`
}

// Несколько IP одного сервера дают одну цель с перечнем ролей, неизвестный адрес остаётся адресом
function balancerTargets(owners: HAProxyIpOwners, servers: BackendServer[], addressRole: AddressRole): BalancerTarget[] {
  const targets = new Map<string, BalancerTarget>()
  for (const { address } of servers) {
    if (!address) continue
    const owner = findOwner(owners, address)
    const key = owner ? `server:${owner.id}` : `address:${address}`
    const target = targets.get(key) ?? { label: owner?.name ?? address, roles: [] }
    const role = owner && addressRole(owner)
    if (role && !target.roles.includes(role)) target.roles.push(role)
    targets.set(key, target)
  }
  return [...targets.values()]
}

function summarizeTargets(targets: BalancerTarget[]): string {
  const shown = targets.slice(0, BALANCER_TARGETS_SHOWN).map(target => target.label).join(', ')
  const hidden = targets.length - BALANCER_TARGETS_SHOWN
  return hidden > 0 ? `${shown} +${hidden}` : shown
}

function describeTarget(target: BalancerTarget): string {
  return target.roles.length > 0 ? `${target.label} — ${target.roles.join(', ')}` : target.label
}

// Серая метка — на сервере есть DNAT, красная — он перехватывает порты правил профиля
function DnatChip({ ranges, rulePorts }: { ranges: PortRange[]; rulePorts: number[] }) {
  const { t } = useTranslation()
  if (ranges.length === 0) return null
  const intercepted = rulePorts.filter(port => rangesCover(ranges, port))
  if (intercepted.length > 0) {
    return (
      <Tooltip label={t('haproxy_configs.dnat_chip_conflict', { ports: intercepted.join(', ') })} maxWidth={360}>
        <span className="shrink-0 px-1.5 py-0.5 rounded text-2xs font-mono bg-red-500/10 text-red-400 border border-red-500/30">
          DNAT {intercepted.map(port => `:${port}`).join(' ')}
        </span>
      </Tooltip>
    )
  }
  return (
    <Tooltip label={t('haproxy_configs.dnat_chip', { ports: formatPortRanges(ranges) })} maxWidth={360}>
      <span className="shrink-0 px-1.5 py-0.5 rounded text-2xs bg-dark-700/50 text-dark-400 border border-dark-600/40">
        DNAT
      </span>
    </Tooltip>
  )
}

// ==================== Toggle Component ====================

function Toggle({ value, onChange, label }: { value: boolean; onChange: (v: boolean) => void; label?: string }) {
  return (
    <div className="flex items-center justify-between gap-3">
      {label && <span className="text-xs text-dark-300">{label}</span>}
      <button type="button" onClick={() => onChange(!value)}
        className={`relative w-9 h-5 shrink-0 rounded-full transition-colors duration-200 ${value ? 'bg-green-500' : 'bg-dark-600'}`}>
        <span className={`absolute top-0.5 left-0.5 w-4 h-4 bg-white rounded-full shadow transition-transform duration-200 ${value ? 'translate-x-4' : 'translate-x-0'}`} />
      </button>
    </div>
  )
}

// ==================== Backend Server Row ====================

function BackendLoadLine({ load }: { load: HAProxyLoadWeightLine }) {
  const { t } = useTranslation()
  return (
    <p className="text-2xs text-dark-400">
      {t(load.capacity_mbit === null ? 'balancer.load_line_uncapped' : 'balancer.load_line', {
        capacity: load.capacity_mbit,
        load: load.utilization === null ? '—' : `${Math.round(load.utilization * 100)}%`,
        weight: load.weight,
      })}
    </p>
  )
}

function BackendServerRow({
  srv, index, owner, load, loadMode, onChange, onRemove, canRemove, t,
}: {
  srv: BackendServer; index: number
  owner?: string
  load?: HAProxyLoadWeightLine
  loadMode?: boolean
  onChange: (i: number, s: BackendServer) => void
  onRemove: (i: number) => void
  canRemove: boolean
  t: (k: string) => string
}) {
  const [expanded, setExpanded] = useState(false)
  const upd = (patch: Partial<BackendServer>) => onChange(index, { ...srv, ...patch })
  const inp = "w-full px-2.5 py-1 rounded-lg bg-dark-800 border border-dark-700 text-dark-100 text-sm focus:outline-none focus:border-accent-500/50"

  return (
    <div className="p-3 bg-dark-900/40 rounded-lg border border-dark-700/40 space-y-2">
      <div className="flex items-center gap-2">
        <div className="flex-1 grid grid-cols-4 gap-2">
          <Tooltip label={t('balancer.server_name')}>
            <input type="text" value={srv.name} onChange={e => upd({ name: e.target.value })}
              placeholder="srv1" className={inp} />
          </Tooltip>
          <Tooltip label={t('balancer.address')}>
            <input type="text" value={srv.address} onChange={e => upd({ address: e.target.value })}
              placeholder="1.2.3.4" className={inp} />
          </Tooltip>
          <Tooltip label={t('haproxy.target_port')}>
            <input type="number" value={srv.port || ''} onChange={e => upd({ port: parseInt(e.target.value) || 0 })}
              placeholder="8080" className={inp} />
          </Tooltip>
          <Tooltip label={t('balancer.weight')}>
            <input type="number" value={srv.weight ?? 1} onChange={e => upd({ weight: parseInt(e.target.value) || 1 })}
              placeholder="1" className={inp} min={1} max={256} />
          </Tooltip>
        </div>
        <button type="button" onClick={() => setExpanded(e => !e)}
          className="p-1.5 text-dark-400 hover:text-dark-200 transition-colors">
          {expanded ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
        </button>
        {canRemove && (
          <Tooltip label={t('common.delete')}>
            <button type="button" onClick={() => onRemove(index)}
              className="p-1.5 text-dark-400 hover:text-red-400 transition-colors">
              <Trash2 className="w-4 h-4" />
            </button>
          </Tooltip>
        )}
      </div>

      {/* Labels row */}
      {!expanded && (
        <div className="grid grid-cols-4 gap-2 -mt-1">
          <span className="text-2xs text-dark-500">{t('balancer.server_name')}</span>
          {owner
            ? <span className="text-2xs text-accent-400 truncate" title={owner}>{owner}</span>
            : <span className="text-2xs text-dark-500">{t('balancer.address')}</span>}
          <span className="text-2xs text-dark-500">{t('haproxy.target_port')}</span>
          <span className="text-2xs text-dark-500">{t(loadMode ? 'balancer.weight_fallback' : 'balancer.weight')}</span>
        </div>
      )}

      {loadMode && load && <BackendLoadLine load={load} />}

      {expanded && (
        <div className="space-y-2 pt-1 border-t border-dark-700/30">
          <div className="grid grid-cols-3 gap-2">
            <div>
              <label className="block text-2xs text-dark-500 mb-0.5">{t('balancer.maxconn')}</label>
              <input type="number" value={srv.maxconn ?? ''} onChange={e => upd({ maxconn: e.target.value ? parseInt(e.target.value) : undefined })}
                placeholder="60000" className={inp} />
              {srv.maxconn != null && srv.maxconn > 64000 && (
                <p className="text-2xs text-amber-400 mt-0.5">{t('balancer.maxconn_warning')}</p>
              )}
            </div>
            <div>
              <label className="block text-2xs text-dark-500 mb-0.5">{t('balancer.slowstart')}</label>
              <input type="text" value={srv.slowstart ?? ''} onChange={e => upd({ slowstart: e.target.value || undefined })}
                placeholder="60s" className={inp} />
            </div>
            <div>
              <label className="block text-2xs text-dark-500 mb-0.5">{t('balancer.inter')}</label>
              <input type="text" value={srv.inter ?? '5s'} onChange={e => upd({ inter: e.target.value || '5s' })}
                placeholder="5s" className={inp} />
            </div>
          </div>
          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="block text-2xs text-dark-500 mb-0.5">Fall</label>
              <input type="number" value={srv.fall ?? 3} onChange={e => upd({ fall: parseInt(e.target.value) || 3 })}
                className={inp} min={1} />
            </div>
            <div>
              <label className="block text-2xs text-dark-500 mb-0.5">Rise</label>
              <input type="number" value={srv.rise ?? 2} onChange={e => upd({ rise: parseInt(e.target.value) || 2 })}
                className={inp} min={1} />
            </div>
          </div>
          <div className="flex flex-wrap gap-x-5 gap-y-1">
            <Toggle value={srv.check ?? true} onChange={v => upd({ check: v })} label={t('balancer.check')} />
            <Toggle value={srv.send_proxy ?? false} onChange={v => upd({ send_proxy: v, send_proxy_v2: v ? false : srv.send_proxy_v2 })} label="PROXY v1" />
            <Toggle value={srv.send_proxy_v2 ?? false} onChange={v => upd({ send_proxy_v2: v, send_proxy: v ? false : srv.send_proxy })} label="PROXY v2" />
            <Toggle value={srv.backup ?? false} onChange={v => upd({ backup: v })} label={t('balancer.backup')} />
            <Toggle value={srv.disabled ?? false} onChange={v => upd({ disabled: v })} label={t('balancer.disabled')} />
          </div>
        </div>
      )}
    </div>
  )
}

// ==================== Balancer Settings ====================

function BalancerSettingsSection({
  opts, onChange, t,
}: {
  opts: BalancerOptions; onChange: (o: BalancerOptions) => void; t: (k: string) => string
}) {
  const [expanded, setExpanded] = useState(false)
  const upd = (patch: Partial<BalancerOptions>) => onChange({ ...opts, ...patch })
  const inp = "w-full px-2.5 py-1 rounded-lg bg-dark-800 border border-dark-700 text-dark-100 text-sm focus:outline-none focus:border-accent-500/50"

  return (
    <div className="space-y-3">
      {/* Algorithm */}
      <div>
        <label className="flex items-center gap-1 text-xs text-dark-400 mb-1">
          {t('balancer.algorithm')}
          <FAQIcon screen="HAPROXY_CONFIGS_BALANCER" size="sm" />
        </label>
        <select value={opts.algorithm}
          onChange={e => upd({ algorithm: e.target.value, ...(DYNAMIC_ALGORITHMS.has(e.target.value) ? {} : { load_weights: false }) })}
          className={inp}>
          {ALGORITHMS.map(a => (
            <option key={a} value={a}>{t(`balancer.alg.${a.replace('-', '_')}`)}</option>
          ))}
        </select>
        <p className="text-2xs text-dark-500 mt-0.5">{t(`balancer.alg.${opts.algorithm.replace('-', '_')}_hint`)}</p>
      </div>

      {DYNAMIC_ALGORITHMS.has(opts.algorithm) && (
        <div className="space-y-1">
          <Toggle value={opts.load_weights ?? false} onChange={v => upd({ load_weights: v })} label={t('balancer.load_weights')} />
          <p className="text-2xs text-dark-500">{t('balancer.load_weights_hint')}</p>
          {opts.load_weights && (
            <>
              <Toggle value={opts.load_weights_equal ?? false} onChange={v => upd({ load_weights_equal: v })} label={t('balancer.load_weights_equal')} />
              <p className="text-2xs text-dark-500">{t('balancer.load_weights_equal_hint')}</p>
            </>
          )}
          {opts.load_weights && opts.sticky_type && (
            <p className="text-2xs text-amber-400">{t('balancer.load_weights_sticky_hint')}</p>
          )}
        </div>
      )}

      {ALGO_NEEDS_HASH.has(opts.algorithm) && (
        <div>
          <label className="block text-xs text-dark-400 mb-1">{t('balancer.hash_type')}</label>
          <select value={opts.hash_type ?? ''} onChange={e => upd({ hash_type: e.target.value || undefined })} className={inp}>
            <option value="">—</option>
            <option value="consistent">{t('balancer.consistent')}</option>
            <option value="map-based">{t('balancer.map_based')}</option>
          </select>
        </div>
      )}

      {/* Advanced toggle */}
      <button type="button" onClick={() => setExpanded(e => !e)} className="btn-disclosure">
        {expanded ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
        {t('balancer.advanced')}
      </button>

      {expanded && (
        <div className="space-y-3 pl-2 border-l-2 border-dark-700/40">
          {/* Health check */}
          <div>
            <label className="flex items-center gap-1 text-xs text-dark-400 mb-1">
              {t('balancer.health_check_type')}
              <FAQIcon screen="HAPROXY_CONFIGS_HEALTHCHECK" size="sm" />
            </label>
            <select value={opts.health_check_type ?? ''} onChange={e => upd({ health_check_type: e.target.value || undefined })} className={inp}>
              <option value="">—</option>
              <option value="tcp-check">{t('balancer.tcp_check')}</option>
              <option value="httpchk">{t('balancer.http_check')}</option>
            </select>
          </div>

          {opts.health_check_type === 'httpchk' && (
            <div className="grid grid-cols-3 gap-2">
              <div>
                <label className="block text-2xs text-dark-500 mb-0.5">{t('balancer.httpchk_method')}</label>
                <select value={opts.httpchk_method ?? 'GET'} onChange={e => upd({ httpchk_method: e.target.value })} className={inp}>
                  <option>GET</option><option>HEAD</option><option>OPTIONS</option>
                </select>
              </div>
              <div>
                <label className="block text-2xs text-dark-500 mb-0.5">{t('balancer.httpchk_uri')}</label>
                <input type="text" value={opts.httpchk_uri ?? ''} onChange={e => upd({ httpchk_uri: e.target.value || undefined })}
                  placeholder="/health" className={inp} />
              </div>
              <div>
                <label className="block text-2xs text-dark-500 mb-0.5">{t('balancer.httpchk_expect')}</label>
                <input type="text" value={opts.httpchk_expect ?? ''} onChange={e => upd({ httpchk_expect: e.target.value || undefined })}
                  placeholder="status 200" className={inp} />
              </div>
            </div>
          )}

          {/* Sticky sessions */}
          <div>
            <label className="flex items-center gap-1 text-xs text-dark-400 mb-1">
              {t('balancer.sticky')}
              <FAQIcon screen="HAPROXY_CONFIGS_STICKY" size="sm" />
            </label>
            <select value={opts.sticky_type ?? ''} onChange={e => upd({ sticky_type: e.target.value || undefined })} className={inp}>
              <option value="">{t('balancer.sticky_none')}</option>
              <option value="cookie">{t('balancer.sticky_cookie')}</option>
              <option value="stick-table">{t('balancer.sticky_stick_table')}</option>
            </select>
          </div>

          {opts.sticky_type === 'cookie' && (
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="block text-2xs text-dark-500 mb-0.5">{t('balancer.cookie_name')}</label>
                <input type="text" value={opts.cookie_name ?? ''} onChange={e => upd({ cookie_name: e.target.value || undefined })}
                  placeholder="SERVERID" className={inp} />
              </div>
              <div>
                <label className="block text-2xs text-dark-500 mb-0.5">Options</label>
                <input type="text" value={opts.cookie_options ?? ''} onChange={e => upd({ cookie_options: e.target.value || undefined })}
                  placeholder="insert indirect nocache" className={inp} />
              </div>
            </div>
          )}

          {opts.sticky_type === 'stick-table' && (
            <div className="grid grid-cols-3 gap-2">
              <div>
                <label className="block text-2xs text-dark-500 mb-0.5">Type</label>
                <select value={opts.stick_table_type ?? 'ip'} onChange={e => upd({ stick_table_type: e.target.value })} className={inp}>
                  <option value="ip">ip</option><option value="string">string</option>
                </select>
              </div>
              <div>
                <label className="block text-2xs text-dark-500 mb-0.5">{t('balancer.stick_table_size')}</label>
                <input type="text" value={opts.stick_table_size ?? ''} onChange={e => upd({ stick_table_size: e.target.value || undefined })}
                  placeholder="200k" className={inp} />
              </div>
              <div>
                <label className="block text-2xs text-dark-500 mb-0.5">{t('balancer.stick_table_expire')}</label>
                <input type="text" value={opts.stick_table_expire ?? ''} onChange={e => upd({ stick_table_expire: e.target.value || undefined })}
                  placeholder="30m" className={inp} />
              </div>
            </div>
          )}

          {/* Reliability */}
          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="block text-xs text-dark-400 mb-1">{t('balancer.retries')}</label>
              <input type="number" value={opts.retries ?? 3} onChange={e => upd({ retries: parseInt(e.target.value) || 3 })}
                className={inp} min={0} />
            </div>
            <div>
              <label className="block text-xs text-dark-400 mb-1">{t('balancer.timeout_queue')}</label>
              <input type="text" value={opts.timeout_queue ?? ''} onChange={e => upd({ timeout_queue: e.target.value || undefined })}
                placeholder="30s" className={inp} />
            </div>
          </div>
          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="block text-xs text-dark-400 mb-1">{t('balancer.fullconn')}</label>
              <input type="number" value={opts.fullconn ?? ''} onChange={e => upd({ fullconn: e.target.value ? parseInt(e.target.value) : undefined })}
                placeholder="1000" className={inp} />
            </div>
          </div>
          <div className="flex flex-wrap gap-x-5 gap-y-1">
            <Toggle value={opts.redispatch ?? true} onChange={v => upd({ redispatch: v })} label={t('balancer.redispatch')} />
            <Toggle value={opts.allbackups ?? false} onChange={v => upd({ allbackups: v })} label={t('balancer.allbackups')} />
          </div>
        </div>
      )}
    </div>
  )
}

// ==================== SNI Filter ====================

const SNI_MODES: HAProxySniMode[] = ['profile', 'custom', 'off']
const SNI_PREVIEW_COUNT = 5

function parseSniList(text: string): string[] {
  return text.split(/[\s,]+/).filter(Boolean)
}

function sniPreview(domains: string[]): string {
  const shown = domains.slice(0, SNI_PREVIEW_COUNT).join(', ')
  return domains.length > SNI_PREVIEW_COUNT ? `${shown} +${domains.length - SNI_PREVIEW_COUNT}` : shown
}

function SniDomainsInput({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const { t } = useTranslation()
  return (
    <div className="pl-2 border-l-2 border-dark-700/40 space-y-1">
      <label className="block text-xs text-dark-400">{t('haproxy_configs.sni_domains')}</label>
      <textarea value={value} onChange={e => onChange(e.target.value)} spellCheck={false} rows={4}
        placeholder={'www.google.com\n*.example.com'}
        className="w-full px-3 py-2 rounded-lg bg-dark-950 border border-dark-700 text-dark-200 text-xs font-mono focus:outline-none focus:border-accent-500/50 resize-y" />
      <p className="text-2xs text-dark-500">{t('haproxy_configs.sni_domains_hint')}</p>
    </div>
  )
}

function SniFilterSection({
  profileId, initial, onSaved,
}: {
  profileId: number
  initial: HAProxyProfileOptions
  onSaved: () => void
}) {
  const { t } = useTranslation()
  const [enabled, setEnabled] = useState(initial.sni_filter_enabled)
  const [domainsText, setDomainsText] = useState(initial.sni_filter_domains.join('\n'))
  const [saving, setSaving] = useState(false)

  const handleSave = async () => {
    const domains = parseSniList(domainsText)
    if (enabled && domains.length === 0) {
      toast.error(t('haproxy_configs.sni_domains_required')); return
    }
    setSaving(true)
    try {
      const res = await haproxyProfilesApi.updateOptions(profileId, { sni_filter_enabled: enabled, sni_filter_domains: domains })
      setDomainsText(res.data.options.sni_filter_domains.join('\n'))
      toast.success(t('haproxy_configs.sni_saved'))
      onSaved()
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || t('haproxy_configs.sni_save_error'))
    } finally { setSaving(false) }
  }

  return (
    <div className="p-4 bg-dark-900/40 rounded-xl border border-dark-700/40 space-y-3">
      <p className="text-xs text-dark-500">{t('haproxy_configs.sni_filter_hint')}</p>
      <Toggle value={enabled} onChange={setEnabled} label={t('haproxy_configs.sni_filter_enable')} />
      {enabled && <SniDomainsInput value={domainsText} onChange={setDomainsText} />}
      <div className="flex justify-end">
        <button onClick={handleSave} disabled={saving}
          className="px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50 flex items-center gap-1.5">
          {saving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
          {t('common.save')}
        </button>
      </div>
    </div>
  )
}

// ==================== Rule Form ====================

interface RuleFormData {
  name: string
  listen_port: string
  target_ip: string
  target_port: string
  send_proxy: boolean
  accept_proxy: boolean
  is_balancer: boolean
  servers: BackendServer[]
  balancer_options: BalancerOptions
  sni_mode: HAProxySniMode
  sni_domains: string
}

const EMPTY_RULE_FORM: RuleFormData = {
  name: '', listen_port: '', target_ip: '', target_port: '',
  send_proxy: false, accept_proxy: false,
  is_balancer: false, servers: [], balancer_options: { ...DEFAULT_BALANCER_OPTIONS },
  sni_mode: 'profile', sni_domains: '',
}

function ruleToForm(r: HAProxyProfileRule): RuleFormData {
  return {
    name: r.name, listen_port: String(r.listen_port),
    target_ip: r.target_ip, target_port: String(r.target_port),
    send_proxy: r.send_proxy, accept_proxy: r.accept_proxy ?? false,
    is_balancer: r.is_balancer ?? false,
    servers: r.servers ?? [],
    balancer_options: r.balancer_options ? { ...DEFAULT_BALANCER_OPTIONS, ...r.balancer_options } : { ...DEFAULT_BALANCER_OPTIONS },
    sni_mode: r.sni_mode ?? 'profile',
    sni_domains: (r.sni_domains ?? []).join('\n'),
  }
}

// Порт копии пустой: два правила на одном порту конфликтуют, а занятость порта при добавлении никто не проверяет
function cloneRuleForm(r: HAProxyProfileRule, takenNames: string[]): RuleFormData {
  return { ...ruleToForm(r), name: uniqueCopyName(r.name, takenNames), listen_port: '' }
}

function RuleForm({
  initial,
  isEdit,
  cloneOf,
  saving,
  onSave,
  onCancel,
  profileId,
  profileOptions,
  ipOwners,
  nodes,
  dnatServers,
  loadLines,
  onCapacitiesSaved,
}: {
  initial: RuleFormData
  isEdit: boolean
  cloneOf?: string
  saving: boolean
  onSave: (data: RuleFormData) => void
  onCancel: () => void
  /** Правились только каналы: правило не отправляется, форма закрывается */
  onCapacitiesSaved?: () => void
  profileId: number
  profileOptions: HAProxyProfileOptions
  ipOwners: HAProxyIpOwners
  nodes: HAProxyAvailableServer[]
  dnatServers: ServerRanges[]
  /** Последний расчёт весов по нагрузке для этого правила */
  loadLines?: HAProxyLoadWeightLine[]
}) {
  const { t } = useTranslation()
  const [form, setForm] = useState(initial)
  const [toolbox, setToolbox] = useState<ServersToolbox | null>(null)
  const addressRole = useAddressRole()
  const singleTargetLabel = ownerLabel(findOwner(ipOwners, form.target_ip), addressRole)
  const interceptedByDnat = portsInterceptedOnServers(dnatServers, [parseInt(form.listen_port) || 0])

  // Канал — свойство сервера панели: черновик правится здесь, а уходит на бэкенд при сохранении правила.
  // Сравнение — со снимком на открытии формы, а не со свежими nodes: иначе вторая открытая
  // форма при сохранении откатила бы канал, только что сохранённый в первой
  const [initialCapacities] = useState<Record<number, string>>(() => Object.fromEntries(
    nodes.filter(node => node.link_capacity_mbit != null).map(node => [node.id, String(node.link_capacity_mbit)]),
  ))
  const [capacityDraft, setCapacityDraft] = useState<Record<number, string>>(initialCapacities)
  const loadMode = form.is_balancer && (form.balancer_options?.load_weights ?? false)
  const ownerOf = (address: string) => findOwner(ipOwners, address)?.id
  const capacityOf = (serverId: number) => parseCapacity(capacityDraft[serverId])
  const backendGroups = groupBackendsByServer(form.servers, ownerOf)
  const equalShare = form.balancer_options?.load_weights_equal ?? false
  const fallbackWeights = capacityWeights(form.servers, ownerOf, capacityOf, equalShare)

  const changeBalancerOptions = (options: BalancerOptions) => {
    const equal = options.load_weights_equal ?? false
    // Запасные веса раскладываются заново, когда режим включили или сменили способ деления долей
    const relay = (options.load_weights ?? false) && (!(form.balancer_options?.load_weights ?? false) || equal !== equalShare)
    const relaid = relay ? capacityWeights(form.servers, ownerOf, capacityOf, equal) : null
    setForm(f => ({ ...f, balancer_options: options, servers: relaid ?? f.servers }))
  }

  const changedCapacities = (): Record<number, number | null> => Object.fromEntries(backendGroups.groups
    .map(({ serverId }) => [serverId, parseCapacity(capacityDraft[serverId])] as const)
    .filter(([serverId, mbit]) => mbit !== parseCapacity(initialCapacities[serverId])))

  const save = async () => {
    if (loadMode) {
      if (backendGroups.groups.some(({ serverId }) => isCapacityInvalid(capacityDraft[serverId]))) {
        toast.error(t('balancer.capacities_invalid'))
        return
      }
      const changed = changedCapacities()
      if (Object.keys(changed).length > 0) {
        try {
          await haproxyProfilesApi.setServerCapacities(changed)
        } catch {
          toast.error(t('balancer.capacities_save_failed'))
          return
        }
        // Канал не попадает в конфиг: сохранение правила без правок запустило бы
        // синхронизацию, и релеи перезагрузили бы HAProxy впустую
        if (onCapacitiesSaved && JSON.stringify(form) === JSON.stringify(initial)) {
          toast.success(t('balancer.capacities_saved'))
          onCancel()
          onCapacitiesSaved()
          return
        }
      }
    }
    onSave(form)
  }

  const toggleBalancer = (enabled: boolean) => {
    if (enabled && form.servers.length === 0) {
      const first: BackendServer = {
        ...DEFAULT_SERVER,
        address: form.target_ip || '', port: parseInt(form.target_port) || 0,
        send_proxy: form.send_proxy,
      }
      setForm(f => ({ ...f, is_balancer: true, servers: [first], balancer_options: f.balancer_options || { ...DEFAULT_BALANCER_OPTIONS } }))
    } else if (!enabled && form.servers.length > 0) {
      const first = form.servers[0]
      setForm(f => ({ ...f, is_balancer: false, target_ip: first.address, target_port: String(first.port), send_proxy: first.send_proxy ?? false }))
    } else {
      setForm(f => ({ ...f, is_balancer: enabled }))
    }
  }

  const updateServer = (i: number, srv: BackendServer) => {
    setForm(f => ({ ...f, servers: f.servers.map((s, idx) => idx === i ? srv : s) }))
  }

  const removeServer = (i: number) => {
    setForm(f => ({ ...f, servers: f.servers.filter((_, idx) => idx !== i) }))
  }

  const addServer = () => {
    setForm(f => ({ ...f, servers: [...f.servers, newBackendServer(f.servers)] }))
  }

  const copyableServers = form.servers.filter(s => s.address.trim())

  const copyServers = async () => {
    await copyToClipboard(formatServerLines(copyableServers))
    toast.success(t('balancer.servers_copied', { count: copyableServers.length }))
  }

  const pasteServers = (pasted: BackendServer[], mode: ServersMergeMode) => {
    setForm(f => ({ ...f, servers: mergeServers(f.servers, pasted, mode) }))
    setToolbox(null)
  }

  // Повторный выбор той же ноды не должен дублировать адреса, которые уже в списке
  const addNodeServers = (incoming: BackendServer[], mode: ServersMergeMode) => {
    setForm(f => {
      const isListed = (srv: BackendServer) => f.servers.some(s => s.address.trim() === srv.address && s.port === srv.port)
      const fresh = mode === 'append' ? incoming.filter(srv => !isListed(srv)) : incoming
      return { ...f, servers: mergeServers(f.servers, fresh, mode) }
    })
    setToolbox(null)
  }

  const changeServersPort = (servers: BackendServer[], changed: number) => {
    setForm(f => ({ ...f, servers }))
    setToolbox(null)
    toast.success(t('balancer.port_changed', { count: changed }))
  }

  const toggleToolbox = (box: ServersToolbox) => setToolbox(open => open === box ? null : box)

  const autoWeights = async () => {
    if (form.servers.length === 0) return
    const addresses = form.servers.map(s => s.address).filter(Boolean)
    if (addresses.length === 0) return

    try {
      const res = await haproxyProfilesApi.getServerCores(profileId, addresses)
      const coresMap = res.data  // { "nd2.example.com": 6, "nd.example.com": 4 }

      const serverCores = form.servers.map(s => coresMap[s.address] || 0)
      const totalCores = serverCores.reduce((a, b) => a + b, 0)

      if (totalCores === 0) {
        setForm(f => ({
          ...f,
          servers: f.servers.map(s => ({ ...s, weight: Math.round(100 / f.servers.length) })),
        }))
        return
      }

      setForm(f => ({
        ...f,
        servers: f.servers.map((s, i) => ({
          ...s,
          weight: Math.max(1, Math.min(256, Math.round((serverCores[i] / totalCores) * 100 * f.servers.length))),
        })),
      }))
    } catch {
      setForm(f => ({
        ...f,
        servers: f.servers.map(s => ({ ...s, weight: Math.round(100 / f.servers.length) })),
      }))
    }
  }

  const inp = "w-full px-3 py-1.5 rounded-lg bg-dark-800 border border-dark-700 text-dark-100 text-sm focus:outline-none focus:border-accent-500/50"

  const sniHint = {
    profile: profileOptions.sni_filter_enabled
      ? t('haproxy_configs.sni_profile_on', { domains: sniPreview(profileOptions.sni_filter_domains) })
      : t('haproxy_configs.sni_profile_off'),
    custom: t('haproxy_configs.sni_custom_hint'),
    off: t('haproxy_configs.sni_off_hint'),
  }[form.sni_mode]

  return (
    <motion.div
      className="p-4 bg-dark-800/50 rounded-xl border border-dark-700/50"
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: 'auto' }}
      exit={{ opacity: 0, height: 0 }}
    >
      <div className="flex items-center justify-between mb-3">
        <h4 className="text-sm font-medium text-dark-200 flex items-center gap-2">
          {isEdit
            ? <><Edit3 className="w-3.5 h-3.5 text-accent-500" /> {t('haproxy_configs.edit_rule')}</>
            : cloneOf
              ? <><Copy className="w-3.5 h-3.5 text-accent-500" /> {t('haproxy_configs.clone_rule_title', { name: cloneOf })}</>
              : <><Plus className="w-3.5 h-3.5 text-accent-500" /> {t('haproxy_configs.new_rule')}</>}
        </h4>
        <button onClick={onCancel} className="p-1.5 hover:bg-dark-700 rounded-lg text-dark-400 transition-colors">
          <X className="w-4 h-4" />
        </button>
      </div>

      <div className="space-y-3">
        {/* Name + Listen Port */}
        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className="block text-xs text-dark-400 mb-1">{t('common.name')}</label>
            <input type="text" value={form.name} onChange={e => setForm(f => ({ ...f, name: e.target.value }))}
              placeholder="my-proxy" className={inp} disabled={isEdit} />
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">{t('haproxy.listen_port')}</label>
            <input type="number" value={form.listen_port} onChange={e => setForm(f => ({ ...f, listen_port: e.target.value }))}
              placeholder="443" className={inp} />
          </div>
        </div>

        {interceptedByDnat.length > 0 && (
          <div className="flex items-start gap-2 p-2.5 rounded-lg bg-red-500/10 border border-red-500/30 text-red-300 text-xs">
            <AlertTriangle className="w-4 h-4 shrink-0" />
            <span>{t('haproxy_configs.dnat_conflict_form', { servers: formatServerPorts(interceptedByDnat) })}</span>
          </div>
        )}

        {/* Balancer toggle */}
        <div className="flex items-center gap-2">
          <span className="text-xs text-dark-300">{t('balancer.enable')}</span>
          <button type="button" onClick={() => toggleBalancer(!form.is_balancer)}
            className={`relative w-9 h-5 rounded-full transition-colors duration-200 ${form.is_balancer ? 'bg-green-500' : 'bg-dark-600'}`}>
            <span className={`absolute top-0.5 left-0.5 w-4 h-4 bg-white rounded-full shadow transition-transform duration-200 ${form.is_balancer ? 'translate-x-4' : 'translate-x-0'}`} />
          </button>
        </div>

        {!form.is_balancer ? (
          /* Simple mode */
          <>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="block text-xs text-dark-400 mb-1">{t('haproxy.target_ip')}</label>
                <input type="text" value={form.target_ip} onChange={e => setForm(f => ({ ...f, target_ip: e.target.value }))}
                  placeholder="192.168.1.10" className={inp} />
                {singleTargetLabel && (
                  <p className="flex items-center gap-1 mt-1 text-2xs text-accent-400 min-w-0">
                    <Server className="w-3.5 h-3.5 shrink-0" />
                    <span className="truncate">{singleTargetLabel}</span>
                  </p>
                )}
              </div>
              <div>
                <label className="block text-xs text-dark-400 mb-1">{t('haproxy.target_port')}</label>
                <input type="number" value={form.target_port} onChange={e => setForm(f => ({ ...f, target_port: e.target.value }))}
                  placeholder="8080" className={inp} />
              </div>
            </div>
            <div className="flex flex-wrap gap-x-5 gap-y-1">
              <Toggle value={form.send_proxy} onChange={v => setForm(f => ({ ...f, send_proxy: v }))} label={t('haproxy.send_proxy')} />
              <Toggle value={form.accept_proxy} onChange={v => setForm(f => ({ ...f, accept_proxy: v }))} label={t('haproxy.accept_proxy')} />
            </div>
          </>
        ) : (
          /* Balancer mode */
          <>
            <Toggle value={form.accept_proxy} onChange={v => setForm(f => ({ ...f, accept_proxy: v }))} label={t('haproxy.accept_proxy')} />

            {/* Algorithm + Settings */}
            <BalancerSettingsSection
              opts={form.balancer_options || { ...DEFAULT_BALANCER_OPTIONS }}
              onChange={changeBalancerOptions}
              t={t}
            />

            {loadMode && (
              <ServerCapacitiesBox
                groups={backendGroups.groups}
                foreign={backendGroups.foreign}
                nodes={nodes}
                draft={capacityDraft}
                onDraftChange={(serverId, value) => setCapacityDraft(draft => ({ ...draft, [serverId]: value }))}
                onFillWeights={() => { if (fallbackWeights) setForm(f => ({ ...f, servers: fallbackWeights })) }}
                canFillWeights={fallbackWeights !== null}
                equalShare={equalShare}
              />
            )}

            {/* Servers */}
            <div>
              <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
                <span className="text-sm text-dark-200 font-medium">{t('balancer.servers')}</span>
                <div className="flex flex-wrap items-center justify-end gap-2">
                  {copyableServers.length > 0 && (
                    <Tooltip label={t('balancer.copy_servers_hint')}>
                      <button type="button" onClick={copyServers} className="btn-tool">
                        <Copy className="w-4 h-4" /> {t('common.copy')}
                      </button>
                    </Tooltip>
                  )}
                  <Tooltip label={t('balancer.paste_servers_hint')}>
                    <button type="button" onClick={() => toggleToolbox('paste')}
                      className={`btn-tool ${toolbox === 'paste' ? 'btn-tool-active' : ''}`}>
                      <ClipboardPaste className="w-4 h-4" /> {t('balancer.paste_servers')}
                    </button>
                  </Tooltip>
                  <Tooltip label={t('balancer.from_nodes_hint')}>
                    <button type="button" onClick={() => toggleToolbox('nodes')}
                      className={`btn-tool ${toolbox === 'nodes' ? 'btn-tool-active' : ''}`}>
                      <Server className="w-4 h-4" /> {t('balancer.from_nodes')}
                    </button>
                  </Tooltip>
                  <Tooltip label={t('balancer.port_change_tooltip')}>
                    <button type="button" onClick={() => toggleToolbox('port')}
                      className={`btn-tool ${toolbox === 'port' ? 'btn-tool-active' : ''}`}>
                      <ArrowRightLeft className="w-4 h-4" /> {t('balancer.port_change')}
                    </button>
                  </Tooltip>
                  {form.servers.length > 1 && (
                    <Tooltip label={t('balancer.auto_weight')}>
                      <button type="button" onClick={autoWeights} className="btn-tool">
                        <Cpu className="w-4 h-4" /> {t('balancer.auto_weight')}
                      </button>
                    </Tooltip>
                  )}
                  <button type="button" onClick={addServer} className="btn-tool btn-tool-accent">
                    <Plus className="w-4 h-4" /> {t('balancer.add_server')}
                  </button>
                </div>
              </div>
              {toolbox === 'paste' && (
                <ServersPasteBox defaults={newBackendServer(form.servers)} onApply={pasteServers} onClose={() => setToolbox(null)} />
              )}
              {toolbox === 'nodes' && (
                <ServersFromNodesBox nodes={nodes} ipOwners={ipOwners} defaults={newBackendServer(form.servers)}
                  onApply={addNodeServers} onClose={() => setToolbox(null)} />
              )}
              {toolbox === 'port' && (
                <ServersPortBox servers={form.servers} onApply={changeServersPort} onClose={() => setToolbox(null)} />
              )}
              <div className="space-y-2">
                {form.servers.map((srv, i) => (
                  <BackendServerRow key={i} srv={srv} index={i} owner={ownerLabel(findOwner(ipOwners, srv.address), addressRole)}
                    load={loadLines?.find(line => line.server_name === srv.name)}
                    loadMode={loadMode}
                    onChange={updateServer}
                    onRemove={removeServer} canRemove={form.servers.length > 1} t={t} />
                ))}
              </div>
            </div>
          </>
        )}

        {/* SNI filter: свой режим правила перекрывает настройку профиля */}
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs text-dark-300">{t('haproxy_configs.sni_filter')}</span>
            <div className="inline-flex rounded-lg border border-dark-700 overflow-hidden">
              {SNI_MODES.map(mode => (
                <button key={mode} type="button" onClick={() => setForm(f => ({ ...f, sni_mode: mode }))}
                  className={`px-2.5 py-1 text-xs transition-colors ${form.sni_mode === mode ? 'bg-accent-600 text-white' : 'bg-dark-800 text-dark-400 hover:text-dark-200'}`}>
                  {t(`haproxy_configs.sni_mode_${mode}`)}
                </button>
              ))}
            </div>
          </div>
          {form.sni_mode === 'custom' && (
            <SniDomainsInput value={form.sni_domains} onChange={v => setForm(f => ({ ...f, sni_domains: v }))} />
          )}
          <p className="text-2xs text-dark-500 break-words">{sniHint}</p>
        </div>

        {/* Actions */}
        <div className="flex justify-end gap-2 pt-1">
          <button onClick={onCancel} className="px-3 py-1.5 rounded-lg text-xs text-dark-300 hover:text-dark-100 bg-dark-800 hover:bg-dark-700 border border-dark-700 transition-colors">
            {t('common.cancel')}
          </button>
          <button onClick={save} disabled={saving}
            className="px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50 flex items-center gap-1.5">
            {saving && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
            {isEdit ? t('common.save') : t('haproxy_configs.add_rule')}
          </button>
        </div>
      </div>
    </motion.div>
  )
}


// ==================== Profile Card ====================

interface DragHandleProps {
  ref: (node: HTMLElement | null) => void
  listeners: ReturnType<typeof useSortable>['listeners']
  attributes: ReturnType<typeof useSortable>['attributes']
}

function ProfileCard({
  profile, expanded, dragHandle, onExpand, onEdit, onDelete,
}: {
  profile: HAProxyConfigProfile; expanded: boolean; dragHandle: DragHandleProps
  onExpand: (id: number) => void; onEdit: (p: HAProxyConfigProfile) => void; onDelete: (id: number) => void
}) {
  const { t } = useTranslation()
  const allSynced = profile.linked_servers_count > 0 && profile.synced_servers_count === profile.linked_servers_count
  const hasUnsync = profile.linked_servers_count > 0 && profile.synced_servers_count < profile.linked_servers_count

  const totalNet = profile.total_net_rx + profile.total_net_tx
  const hasNet = profile.linked_servers_count > 0 && totalNet > 0

  return (
    <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -10 }}
      className="rounded-xl border bg-dark-800/60 border-dark-700/80 transition-all duration-200 hover:border-dark-600/80">
      <div className="flex items-center justify-between px-4 py-3 cursor-pointer select-none" onClick={() => onExpand(profile.id)}>
        <div className="flex items-center gap-3 min-w-0">
          <Tooltip label={t('haproxy_configs.drag_to_reorder')}>
            <div ref={dragHandle.ref} {...dragHandle.listeners} {...dragHandle.attributes} onClick={e => e.stopPropagation()}
              className="p-1 -ml-2 rounded text-dark-500 hover:text-dark-400 cursor-grab active:cursor-grabbing transition-colors shrink-0">
              <GripVertical className="w-4 h-4" />
            </div>
          </Tooltip>
          {expanded ? <ChevronDown className="w-4 h-4 text-dark-400 shrink-0" /> : <ChevronRight className="w-4 h-4 text-dark-400 shrink-0" />}
          <FileCode2 className="w-5 h-5 text-accent-400 shrink-0" />
          <div className="min-w-0">
            <div className="font-medium text-dark-100 truncate">{profile.name}</div>
            {profile.description && <div className="text-xs text-dark-400 truncate mt-0.5">{profile.description}</div>}
          </div>
        </div>
        <div className="flex items-center gap-3 shrink-0">
          <div className="flex items-center gap-1.5 text-xs text-dark-400"><Server className="w-3.5 h-3.5" /><span>{profile.linked_servers_count}</span></div>
          {hasNet && (
            <div className="hidden sm:flex items-center gap-1.5 text-sm font-mono text-dark-200 font-medium">
              <Activity className="w-4 h-4 text-accent-400" />
              <span>↓{formatBitsPerSec(profile.total_net_rx)} ↑{formatBitsPerSec(profile.total_net_tx)}</span>
            </div>
          )}
          {allSynced && profile.linked_servers_count > 0 && (
            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs border text-green-400 bg-green-500/10 border-green-500/20">
              <CheckCircle2 className="w-3.5 h-3.5" /> {t('haproxy_configs.all_synced')}
            </span>
          )}
          {hasUnsync && (
            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs border text-yellow-400 bg-yellow-500/10 border-yellow-500/20">
              <AlertCircle className="w-3.5 h-3.5" /> {profile.linked_servers_count - profile.synced_servers_count} {t('haproxy_configs.out_of_sync')}
            </span>
          )}
          <Tooltip label={t('common.edit')}>
            <button onClick={e => { e.stopPropagation(); onEdit(profile) }} className="p-1.5 rounded-lg text-dark-400 hover:text-dark-200 hover:bg-dark-700/50 transition-colors"><Edit3 className="w-4 h-4" /></button>
          </Tooltip>
          <Tooltip label={t('common.delete')}>
            <button onClick={e => { e.stopPropagation(); onDelete(profile.id) }} className="p-1.5 rounded-lg text-dark-400 hover:text-red-400 hover:bg-red-500/10 transition-colors"><Trash2 className="w-4 h-4" /></button>
          </Tooltip>
        </div>
      </div>
    </motion.div>
  )
}


// ==================== Sortable list item ====================

const SortableProfileItem = forwardRef(function SortableProfileItem(
  { profileId, children }: { profileId: number; children: (dragHandle: DragHandleProps) => ReactNode },
  forwardedRef: ForwardedRef<HTMLDivElement>,
) {
  const { setNodeRef, setActivatorNodeRef, attributes, listeners, transform, transition, isDragging } = useSortable({ id: profileId })

  const combinedRef = useCallback((node: HTMLDivElement | null) => {
    setNodeRef(node)
    if (typeof forwardedRef === 'function') forwardedRef(node)
    else if (forwardedRef) forwardedRef.current = node
  }, [setNodeRef, forwardedRef])

  return (
    <div ref={combinedRef}
      style={{ transform: CSS.Transform.toString(transform), transition, opacity: isDragging ? 0.4 : 1, position: 'relative', zIndex: isDragging ? 10 : undefined }}>
      {children({ ref: setActivatorNodeRef, listeners, attributes })}
    </div>
  )
})


// ==================== Linked server row ====================

const NO_DNAT_RANGES: PortRange[] = []

const loadColor = (percent: number) => percent < 50 ? 'text-green-400' : percent < 80 ? 'text-yellow-400' : 'text-red-400'
const formatSpeed = (bitsPerSec: number | null | undefined) => bitsPerSec == null ? '-' : formatBitsPerSec(bitsPerSec)

// Строка привязанного сервера — memo с общими для всех строк обработчиками: опрос статусов
// перерисовывает только строки, у которых что-то изменилось, а не весь список
const LinkedServerRow = memo(function LinkedServerRow({
  profileId, server: s, expanded, syncing, starting, dnatRanges, rulePorts,
  onToggleExpanded, onStart, onSync, onUnlink, onAddressesSaved,
}: {
  profileId: number
  server: HAProxyServerStatus
  expanded: boolean
  syncing: boolean
  starting: boolean
  dnatRanges: PortRange[]
  rulePorts: number[]
  onToggleExpanded: (serverId: number) => void
  onStart: (serverId: number) => void
  onSync: (serverId: number) => void
  onUnlink: (serverId: number) => void
  onAddressesSaved: () => void
}) {
  const { t } = useTranslation()
  const m = s.metrics
  const laPercent = m?.la1 != null && m?.cores ? (m.la1 / m.cores * 100) : null
  const addressSummary = [
    { label: t('haproxy_configs.addresses_in'), ips: s.listen_ips },
    { label: t('haproxy_configs.addresses_out'), ips: s.source_ips },
  ]
    .filter(part => part.ips.length > 0)
    .map(part => `${part.label} ${part.ips.map(ip => withPublicAddress(ip, s.public_addresses)).join(', ')}`)

  // Кнопки строки (запуск, синхронизация, отвязка) делают своё и строку не раскрывают
  const handleRowClick = (e: React.MouseEvent) => {
    if ((e.target as HTMLElement).closest('button')) return
    onToggleExpanded(s.server_id)
  }

  return (
    <div>
      <div onClick={handleRowClick}
        className={`flex items-center justify-between px-3 py-2 rounded-lg bg-dark-900/30 border border-dark-800/50 hover:border-dark-700 cursor-pointer transition-colors ${s.online ? '' : 'opacity-60'}`}>
        <div className="flex items-center gap-2.5 min-w-0">
          <Tooltip label={t('haproxy_configs.addresses_toggle')}>
            <button onClick={() => onToggleExpanded(s.server_id)}
              className="-ml-1 p-1 rounded text-dark-500 hover:text-dark-200 transition-colors">
              {expanded ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
            </button>
          </Tooltip>
          {/* Сигнализатор сервера: живой / мёртвый */}
          <Tooltip label={s.online ? t('haproxy_configs.server_online') : t('haproxy_configs.server_offline')}>
            <span className="relative flex w-2.5 h-2.5 shrink-0">
              {s.online && <span className="absolute inline-flex w-full h-full rounded-full bg-green-400/60 animate-ping" />}
              <span className={`relative inline-flex w-2.5 h-2.5 rounded-full ${s.online ? 'bg-green-400' : 'bg-red-500'}`} />
            </span>
          </Tooltip>
          <span className="text-sm text-dark-200 truncate">{s.server_name}</span>
          {/* Состояние службы HAProxy на ноде; у сервера офлайн — последнее известное,
              строка при этом приглушена и помечена красной точкой */}
          {s.haproxy_running != null && (
            <Tooltip label={s.haproxy_running ? t('haproxy_configs.haproxy_running') : t('haproxy_configs.haproxy_stopped')}>
              <Activity className={`w-3.5 h-3.5 shrink-0 ${s.haproxy_running ? 'text-green-400/70' : 'text-red-400/70'}`} />
            </Tooltip>
          )}
          <SyncStatusBadge status={s.sync_status} online={s.online} />
          <DnatChip ranges={dnatRanges} rulePorts={rulePorts} />
          {/* С адресами в интернете сводка длиннее строки: сжимается она, а не имя сервера,
              целиком её показывает подсказка */}
          {addressSummary.length > 0 && (
            <Tooltip label={<span className="font-mono whitespace-pre-line">{addressSummary.join('\n')}</span>} maxWidth={520}>
              <span className="hidden md:inline flex-1 min-w-0 text-xs font-mono text-dark-400 truncate">
                {addressSummary.join(' · ')}
              </span>
            </Tooltip>
          )}
        </div>
        <div className="flex items-center gap-3 shrink-0">
          {m && (
            <div className="hidden sm:flex items-center gap-3 text-xs font-mono">
              {m.cpu != null && <span><span className="text-dark-500 mr-1">CPU</span><span className={loadColor(m.cpu)}>{m.cpu.toFixed(0)}%</span></span>}
              {m.ram != null && <span><span className="text-dark-500 mr-1">RAM</span><span className={loadColor(m.ram)}>{m.ram.toFixed(0)}%</span></span>}
              {laPercent != null && <span><span className="text-dark-500 mr-1">LA</span><span className={loadColor(laPercent)}>{m.la1!.toFixed(2)}</span></span>}
              {(m.net_rx != null || m.net_tx != null) && <span><span className="text-dark-500 mr-1">NET</span><span className="text-dark-200">↓{formatSpeed(m.net_rx)} ↑{formatSpeed(m.net_tx)}</span></span>}
            </div>
          )}
          <div className="flex items-center gap-1">
            {s.online && s.haproxy_running === false && (
              <Tooltip label={t('haproxy_configs.start_haproxy')}>
                <button onClick={() => onStart(s.server_id)} disabled={starting}
                  className="p-1.5 rounded-lg text-dark-400 hover:text-green-400 hover:bg-green-500/10 transition-colors disabled:opacity-50">
                  {starting ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4" />}
                </button>
              </Tooltip>
            )}
            <Tooltip label={t('haproxy_configs.sync_server')}>
              <button onClick={() => onSync(s.server_id)} disabled={syncing}
                className="p-1.5 rounded-lg text-dark-400 hover:text-accent-400 hover:bg-accent-500/10 transition-colors">
                {syncing ? <Loader2 className="w-4 h-4 animate-spin" /> : <RefreshCw className="w-4 h-4" />}
              </button>
            </Tooltip>
            <Tooltip label={t('haproxy_configs.unlink_server')}>
              <button onClick={() => onUnlink(s.server_id)}
                className="p-1.5 rounded-lg text-dark-400 hover:text-red-400 hover:bg-red-500/10 transition-colors">
                <Unlink className="w-4 h-4" />
              </button>
            </Tooltip>
          </div>
        </div>
      </div>
      <AnimatePresence initial={false}>
        {expanded && (
          <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: 'auto' }} exit={{ opacity: 0, height: 0 }} className="overflow-hidden">
            <ServerAddressesEditor profileId={profileId} server={s} onSaved={onAddressesSaved} />
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
})


// ==================== Profile Detail Panel (with rules GUI) ====================

function ProfileDetailPanel({ profileId, profileNames, portUsage, onRefreshList }: {
  profileId: number
  profileNames: ReadonlyMap<number, string>
  portUsage: PortUsageMap
  onRefreshList: () => void
}) {
  const { t } = useTranslation()
  const [detail, setDetail] = useState<HAProxyProfileDetail | null>(null)
  const [rules, setRules] = useState<HAProxyProfileRule[]>([])
  const [availableServers, setAvailableServers] = useState<HAProxyAvailableServer[]>([])
  const [ipOwners, setIpOwners] = useState<HAProxyIpOwners>({})
  const [loadWeights, setLoadWeights] = useState<HAProxyLoadWeights | null>(null)
  const addressRole = useAddressRole()
  const [serversStatus, setServersStatus] = useState<HAProxyServerStatus[]>([])
  const [syncLog, setSyncLog] = useState<HAProxySyncLogEntry[]>([])
  const [loading, setLoading] = useState(true)
  const [syncingServerId, setSyncingServerId] = useState<number | null>(null)
  const [startingServerId, setStartingServerId] = useState<number | null>(null)
  const [startingAll, setStartingAll] = useState(false)
  const [showLog, setShowLog] = useState(false)
  const [showAddServer, setShowAddServer] = useState(false)
  const [expandedServers, setExpandedServers] = useState<Set<number>>(new Set())
  const [showRuleForm, setShowRuleForm] = useState(false)
  const [showSni, setShowSni] = useState(false)
  const [editingRules, setEditingRules] = useState<Set<string>>(new Set())
  const [cloningRule, setCloningRule] = useState<string | null>(null)
  const [ruleSaving, setRuleSaving] = useState(false)
  const [showConfig, setShowConfig] = useState(false)
  const [configEdit, setConfigEdit] = useState('')
  const [configSaving, setConfigSaving] = useState(false)
  const [configValidating, setConfigValidating] = useState(false)
  const [configModalMouseDown, setConfigModalMouseDown] = useState(false)
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)
  const prevSyncedRef = useRef<string>('')

  const fetchServersStatus = useCallback(async () => {
    try {
      const res = await haproxyProfilesApi.getServersStatus(profileId)
      setServersStatus(prev => reuseUnchanged(prev, res.data))

      // Обновить карточку профиля при изменении статусов синхронизации
      const syncKey = res.data.map((s: HAProxyServerStatus) => `${s.server_id}:${s.sync_status}`).join(',')
      if (prevSyncedRef.current && prevSyncedRef.current !== syncKey) {
        onRefreshList()
      }
      prevSyncedRef.current = syncKey
    } catch { /* silent */ }
  }, [profileId, onRefreshList])

  const fetchDetail = useCallback(async () => {
    try {
      const [detailRes, serversRes, rulesRes] = await Promise.all([
        haproxyProfilesApi.getProfile(profileId),
        haproxyProfilesApi.getAvailableServers(),
        haproxyProfilesApi.getRules(profileId),
      ])
      setDetail(detailRes.data)
      setAvailableServers(serversRes.data)
      setRules(rulesRes.data)
      setConfigEdit(detailRes.data.config_content)
      fetchServersStatus()
    } catch {
      toast.error(t('haproxy_configs.fetch_error'))
    } finally {
      setLoading(false)
    }
  }, [profileId, t, fetchServersStatus])

  useEffect(() => { fetchDetail() }, [fetchDetail])

  // Имена серверов у целей — только подсказка: без них правила показываются голыми адресами
  useEffect(() => {
    haproxyProfilesApi.getIpOwners().then(res => setIpOwners(res.data)).catch(() => {})
  }, [])

  // Расчёт весов панель обновляет раз в цикл метрик — чаще спрашивать незачем
  useEffect(() => {
    const load = () => {
      if (document.hidden) return
      haproxyProfilesApi.getLoadWeights(profileId).then(res => setLoadWeights(res.data)).catch(() => {})
    }
    load()
    const timer = setInterval(load, LOAD_WEIGHTS_POLL_MS)
    return () => clearInterval(timer)
  }, [profileId])

  // Автообновление статусов серверов каждые 3 секунды
  // (пропускаем, когда вкладка скрыта — не долбим бэкенд в фоне)
  useEffect(() => {
    pollRef.current = setInterval(() => { if (!document.hidden) fetchServersStatus() }, 3000)
    return () => { if (pollRef.current) clearInterval(pollRef.current) }
  }, [fetchServersStatus])

  // ---- Rules CRUD ----
  const buildRulePayload = (form: RuleFormData): Omit<HAProxyProfileRule, 'name'> & { name: string } => {
    const sni = { sni_mode: form.sni_mode, sni_domains: form.sni_mode === 'custom' ? parseSniList(form.sni_domains) : [] }
    if (form.is_balancer) {
      const first = form.servers[0]
      return {
        name: form.name, rule_type: 'tcp',
        listen_port: parseInt(form.listen_port) || 0,
        target_ip: first?.address || '', target_port: first?.port || 0,
        send_proxy: false, accept_proxy: form.accept_proxy, is_balancer: true,
        servers: form.servers, balancer_options: form.balancer_options,
        ...sni,
      }
    }
    return {
      name: form.name, rule_type: 'tcp',
      listen_port: parseInt(form.listen_port) || 0,
      target_ip: form.target_ip, target_port: parseInt(form.target_port) || 0,
      send_proxy: form.send_proxy, accept_proxy: form.accept_proxy, is_balancer: false,
      ...sni,
    }
  }

  const sniListMissing = (form: RuleFormData) => form.sni_mode === 'custom' && parseSniList(form.sni_domains).length === 0

  // HAProxy не примет конфиг с двумя серверами одного имени в бэкенде — раскатка упала бы на всех нодах
  const reportDuplicateServer = (form: RuleFormData): boolean => {
    const name = form.is_balancer ? duplicateServerName(form.servers) : undefined
    if (name) toast.error(t('balancer.duplicate_server_name', { name }))
    return name !== undefined
  }

  const handleAddRule = async (form: RuleFormData): Promise<boolean> => {
    if (!form.name || !form.listen_port) {
      toast.error(t('haproxy_configs.rule_fields_required')); return false
    }
    if (!form.is_balancer && (!form.target_ip || !form.target_port)) {
      toast.error(t('haproxy_configs.rule_fields_required')); return false
    }
    if (form.is_balancer && form.servers.length === 0) {
      toast.error(t('balancer.min_one_server')); return false
    }
    if (reportDuplicateServer(form)) return false
    if (sniListMissing(form)) {
      toast.error(t('haproxy_configs.sni_domains_required')); return false
    }
    setRuleSaving(true)
    try {
      const res = await haproxyProfilesApi.addRule(profileId, buildRulePayload(form))
      setRules(res.data.rules)
      toast.success(t('haproxy_configs.rule_added'))
      fetchDetail()
      onRefreshList()
      return true
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || t('haproxy_configs.rule_error'))
      return false
    } finally { setRuleSaving(false) }
  }

  const handleUpdateRule = async (form: RuleFormData) => {
    if (reportDuplicateServer(form)) return
    if (sniListMissing(form)) {
      toast.error(t('haproxy_configs.sni_domains_required')); return
    }
    setRuleSaving(true)
    try {
      const res = await haproxyProfilesApi.updateRule(profileId, form.name, buildRulePayload(form))
      setRules(res.data.rules)
      setEditingRules(prev => { const next = new Set(prev); next.delete(form.name); return next })
      toast.success(t('haproxy_configs.rule_updated'))
      fetchDetail()
      onRefreshList()
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || t('haproxy_configs.rule_error'))
    } finally { setRuleSaving(false) }
  }

  const handleDeleteRule = async (ruleName: string) => {
    try {
      const res = await haproxyProfilesApi.deleteRule(profileId, ruleName)
      setRules(res.data.rules)
      toast.success(t('haproxy_configs.rule_deleted'))
      fetchDetail()
      onRefreshList()
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || t('haproxy_configs.rule_error'))
    }
  }

  const toggleEditRule = (rule: HAProxyProfileRule) => {
    setEditingRules(prev => {
      const next = new Set(prev)
      if (next.has(rule.name)) next.delete(rule.name)
      else next.add(rule.name)
      return next
    })
    setCloningRule(prev => (prev === rule.name ? null : prev))
  }

  const startCloneRule = (rule: HAProxyProfileRule) => {
    setEditingRules(prev => { const next = new Set(prev); next.delete(rule.name); return next })
    setCloningRule(rule.name)
  }

  // ---- Config raw edit ----
  const handleSaveConfig = async () => {
    setConfigSaving(true)
    try {
      await haproxyProfilesApi.updateProfile(profileId, { config_content: configEdit })
      toast.success(t('haproxy_configs.config_saved'))
      fetchDetail()
      onRefreshList()
    } catch {
      toast.error(t('haproxy_configs.save_error'))
    } finally { setConfigSaving(false) }
  }

  const handleValidateConfig = async () => {
    setConfigValidating(true)
    try {
      const res = await haproxyProfilesApi.validateConfig(configEdit)
      if (res.data.valid) toast.success(t('haproxy_configs.config_valid'))
      else toast.error(`${t('haproxy_configs.config_invalid')}: ${res.data.message}`)
    } catch {
      toast.error(t('haproxy_configs.validate_error'))
    } finally { setConfigValidating(false) }
  }

  const handleApplyTemplate = async () => {
    try {
      const res = await haproxyProfilesApi.regenerateConfig(profileId)
      setConfigEdit(res.data.config_content)
      toast.success(t('haproxy_configs.template_applied'))
    } catch {
      toast.error(t('haproxy_configs.rule_error'))
    }
  }

  // ---- Sync ----
  const reportSyncResults = (results: HAProxySyncResult[]) => {
    const ok = results.filter(r => r.status === 'success').length
    const queued = results.filter(r => r.status === 'queued').length
    const fail = results.filter(r => r.status === 'failed').length
    if (fail === 0 && queued === 0) toast.success(t('haproxy_configs.sync_success', { count: ok }))
    else if (fail === 0 && queued > 0) toast.info(t('haproxy_configs.sync_queued', { ok, queued }))
    else toast.warning(t('haproxy_configs.sync_partial', { ok, fail }))
  }

  const { rollout, start: startRollout } = useProfileRollout(profileId, {
    fetchState: haproxyProfilesApi.syncState,
    onCompleted: reportSyncResults,
    // Раскатка кончается в фоне, иногда через минуты: fetchDetail вернул бы в открытый
    // редактор конфига сохранённый текст и стёр несохранённые правки
    onFinished: async () => { await (showConfig ? fetchServersStatus() : fetchDetail()); onRefreshList() },
    failedText: t('haproxy_configs.sync_error'),
    lostText: t('haproxy_configs.sync_lost'),
  })

  const handleSyncAll = () => startRollout(() => haproxyProfilesApi.syncAll(profileId))

  const handleSyncOne = async (serverId: number) => {
    setSyncingServerId(serverId)
    try {
      const res = await haproxyProfilesApi.syncOne(profileId, serverId)
      if (res.data.status === 'queued') toast.info(t('haproxy_configs.sync_one_queued'))
      else if (res.data.success) toast.success(res.data.message)
      else toast.error(res.data.message)
      await fetchDetail(); onRefreshList()
    } catch { toast.error(t('haproxy_configs.sync_error')) }
    finally { setSyncingServerId(null) }
  }

  const handleStartHaproxy = async (serverId: number) => {
    setStartingServerId(serverId)
    try {
      await proxyApi.startHAProxy(serverId)
      toast.success(t('haproxy_configs.haproxy_started'))
      await fetchServersStatus()
    } catch (err: any) {
      const msg = err?.response?.data?.detail || t('haproxy_configs.haproxy_start_error')
      toast.error(msg)
    } finally { setStartingServerId(null) }
  }

  const handleStartAllStopped = async () => {
    const stopped = serversStatus.filter(s => s.online && s.haproxy_running === false)
    if (stopped.length === 0) return
    setStartingAll(true)
    const results = await Promise.allSettled(stopped.map(s => proxyApi.startHAProxy(s.server_id)))
    const ok = results.filter(r => r.status === 'fulfilled').length
    const fail = results.length - ok
    if (fail === 0) toast.success(t('haproxy_configs.haproxy_start_bulk_success', { count: ok }))
    else toast.warning(t('haproxy_configs.haproxy_start_bulk_partial', { ok, fail }))
    await fetchServersStatus()
    setStartingAll(false)
  }

  const handleLinkServer = async (serverId: number) => {
    try {
      await haproxyProfilesApi.linkServer(profileId, serverId)
      toast.success(t('haproxy_configs.server_linked'))
      await fetchDetail(); onRefreshList(); setShowAddServer(false)
    } catch { toast.error(t('haproxy_configs.link_error')) }
  }

  const toggleServerExpanded = useCallback((serverId: number) => {
    setExpandedServers(prev => {
      const next = new Set(prev)
      if (next.has(serverId)) next.delete(serverId)
      else next.add(serverId)
      return next
    })
  }, [])

  const handleAddressesSaved = () => { fetchServersStatus(); onRefreshList() }

  const handleUnlinkServer = async (serverId: number) => {
    if (!confirm(t('haproxy_configs.unlink_confirm'))) return
    try {
      await haproxyProfilesApi.unlinkServer(profileId, serverId)
      toast.success(t('haproxy_configs.server_unlinked'))
      await fetchDetail(); onRefreshList()
    } catch { toast.error(t('haproxy_configs.unlink_error')) }
  }


  const fetchLog = async () => {
    try { const res = await haproxyProfilesApi.getSyncLog(profileId); setSyncLog(res.data) }
    catch { toast.error(t('haproxy_configs.log_error')) }
  }
  const toggleLog = () => { if (!showLog) fetchLog(); setShowLog(!showLog) }

  const startFromRow = useStableHandler(handleStartHaproxy)
  const syncFromRow = useStableHandler(handleSyncOne)
  const unlinkFromRow = useStableHandler(handleUnlinkServer)
  const addressesSavedFromRow = useStableHandler(handleAddressesSaved)

  const rulePorts = useMemo(() => rules.map(r => r.listen_port), [rules])
  const dnatServers = useMemo<ServerRanges[]>(
    () => serversStatus
      .map(s => ({ name: s.server_name, ranges: portUsage[s.server_id]?.dnat_ranges ?? [] }))
      .filter(s => s.ranges.length > 0),
    [serversStatus, portUsage],
  )
  const interceptedByDnat = portsInterceptedOnServers(dnatServers, rulePorts)
  const dnatChip = (server: HAProxyAvailableServer) => (
    <DnatChip ranges={portUsage[server.id]?.dnat_ranges ?? []} rulePorts={rulePorts} />
  )

  if (loading) return <div className="flex items-center justify-center py-12"><Loader2 className="w-6 h-6 text-accent-400 animate-spin" /></div>
  if (!detail) return null

  return (
    <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: 'auto' }} exit={{ opacity: 0, height: 0 }}
      className="border-t border-dark-700/50">
      <div className="p-4 space-y-4">

        {/* ===== Rules Section ===== */}
        <div>
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <h3 className="text-sm font-medium text-dark-200">{t('haproxy_configs.rules')}</h3>
            <div className="flex flex-wrap items-center gap-2">
              <button onClick={() => setShowSni(!showSni)}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs border transition-colors ${showSni ? 'text-accent-400 bg-accent-500/10 border-accent-500/30' : 'text-dark-300 hover:text-dark-100 bg-dark-800/50 hover:bg-dark-700/50 border-dark-700/50'}`}>
                <ShieldCheck className={`w-3.5 h-3.5 ${detail.options.sni_filter_enabled ? 'text-green-400' : ''}`} /> {t('haproxy_configs.sni_filter')}
              </button>
              <button onClick={() => { setShowConfig(!showConfig); if (!showConfig) setConfigEdit(detail.config_content) }}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-dark-300 hover:text-dark-100 bg-dark-800/50 hover:bg-dark-700/50 border border-dark-700/50 transition-colors">
                <Code className="w-3.5 h-3.5" /> {t('haproxy_configs.show_config')}
              </button>
              {!showRuleForm && (
                <button onClick={() => setShowRuleForm(true)}
                  className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors">
                  <Plus className="w-3.5 h-3.5" /> {t('haproxy_configs.add_rule')}
                </button>
              )}
            </div>
          </div>

          {interceptedByDnat.length > 0 && (
            <div className="flex items-start gap-3 p-3 mb-3 rounded-xl bg-red-500/10 border border-red-500/30 text-red-300">
              <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" />
              <div className="text-sm">{t('haproxy_configs.dnat_conflict_banner', { servers: formatServerPorts(interceptedByDnat) })}</div>
            </div>
          )}

          {/* Profile-wide SNI filter */}
          <AnimatePresence>
            {showSni && (
              <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: 'auto' }} exit={{ opacity: 0, height: 0 }} className="mb-3 overflow-hidden">
                <SniFilterSection
                  profileId={profileId}
                  initial={detail.options}
                  onSaved={() => { fetchDetail(); onRefreshList() }}
                />
              </motion.div>
            )}
          </AnimatePresence>

          {/* Add Rule Form (for new rules only) */}
          <AnimatePresence>
            {showRuleForm && (
              <div className="mb-3">
                <RuleForm
                  initial={EMPTY_RULE_FORM}
                  isEdit={false}
                  saving={ruleSaving}
                  onSave={async form => { if (await handleAddRule(form)) setShowRuleForm(false) }}
                  onCancel={() => { setShowRuleForm(false) }}
                  profileId={profileId}
                  profileOptions={detail.options}
                  ipOwners={ipOwners}
                  nodes={availableServers}
                  dnatServers={dnatServers}
                />
              </div>
            )}
          </AnimatePresence>

          {/* Rules List with inline edit */}
          {rules.length === 0 ? (
            <div className="text-center text-dark-500 text-sm py-6 bg-dark-900/30 rounded-lg border border-dark-800/50">
              {t('haproxy_configs.no_rules')}
            </div>
          ) : (
            <div className="space-y-1.5">
              {rules.map(r => {
                const isEditing = editingRules.has(r.name)
                const sniActive = r.sni_mode === 'custom' || (r.sni_mode !== 'off' && detail.options.sni_filter_enabled)
                const targets = r.is_balancer ? balancerTargets(ipOwners, r.servers ?? [], addressRole) : []
                const targetsTooltip = targets.length > BALANCER_TARGETS_SHOWN || targets.some(target => target.roles.length > 0)
                const singleTargetLabel = r.is_balancer ? undefined : ownerLabel(findOwner(ipOwners, r.target_ip), addressRole)
                const ruleInterceptedByDnat = portsInterceptedOnServers(dnatServers, [r.listen_port])
                return (
                  <div key={r.name}>
                    <div
                      className={`flex items-center justify-between px-3 py-2 rounded-lg border cursor-pointer transition-colors ${isEditing ? 'bg-dark-800/60 border-accent-500/30' : 'bg-dark-900/30 border-dark-800/50 hover:bg-dark-800/40'} group`}
                      onClick={() => toggleEditRule(r)}
                    >
                      <div className="flex items-center gap-3 min-w-0">
                        <span className="text-sm text-dark-200 font-medium">{r.name}</span>
                        {r.is_balancer ? (
                          <>
                            <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-2xs font-medium bg-accent-500/10 text-accent-400 border border-accent-500/20">
                              <Scale className="w-3.5 h-3.5" /> LB
                            </span>
                            <Tooltip
                              label={<div className="space-y-0.5">{targets.map((target, i) => <div key={i}>{describeTarget(target)}</div>)}</div>}
                              disabled={!targetsTooltip}
                            >
                              <span className="text-xs text-dark-500 truncate">
                                :{r.listen_port} → {targets.length > 0
                                  ? summarizeTargets(targets)
                                  : `${r.servers?.length ?? 0} ${t('balancer.servers').toLowerCase()}`}
                              </span>
                            </Tooltip>
                            <span className="text-2xs text-dark-500 hidden sm:block">{r.balancer_options?.algorithm}</span>
                            {r.balancer_options?.load_weights && (
                              <span className="text-2xs text-accent-400/80 hidden sm:block">{t('balancer.load_weights_badge')}</span>
                            )}
                            {r.accept_proxy && <span className="text-2xs text-cyan-400/60 hidden sm:block">ACCEPT</span>}
                          </>
                        ) : (
                          <>
                            <span className="text-xs text-dark-500 truncate">
                              :{r.listen_port} → {singleTargetLabel && <span className="text-dark-300">{singleTargetLabel} · </span>}{r.target_ip}:{r.target_port}
                            </span>
                            {r.accept_proxy && <span className="text-2xs text-cyan-400/60 hidden sm:block">ACCEPT</span>}
                            {r.send_proxy && <span className="text-2xs text-yellow-400/60 hidden sm:block">PROXY</span>}
                          </>
                        )}
                        {sniActive && <span className="text-2xs text-green-400/60 hidden sm:block">SNI</span>}
                        {ruleInterceptedByDnat.length > 0 && (
                          <Tooltip label={t('haproxy_configs.dnat_rule_hint', { servers: formatServerPorts(ruleInterceptedByDnat) })} maxWidth={380}>
                            <span className="shrink-0 inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-2xs font-medium bg-red-500/10 text-red-400 border border-red-500/30">
                              <AlertTriangle className="w-3 h-3" /> DNAT
                            </span>
                          </Tooltip>
                        )}
                      </div>
                      <div className="flex items-center gap-1 shrink-0 opacity-60 group-hover:opacity-100 transition-opacity">
                        <Tooltip label={t('haproxy_configs.clone_rule')}>
                          <button onClick={e => { e.stopPropagation(); startCloneRule(r) }} className="p-1.5 rounded-lg text-dark-400 hover:text-dark-200 hover:bg-dark-700/50 transition-colors">
                            <Copy className="w-4 h-4" />
                          </button>
                        </Tooltip>
                        <Tooltip label={t('common.delete')}>
                          <button onClick={e => { e.stopPropagation(); handleDeleteRule(r.name) }} className="p-1.5 rounded-lg text-dark-400 hover:text-red-400 hover:bg-red-500/10 transition-colors">
                            <Trash2 className="w-4 h-4" />
                          </button>
                        </Tooltip>
                      </div>
                    </div>
                    <AnimatePresence>
                      {isEditing && (
                        <motion.div key="edit" initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: 'auto' }} exit={{ opacity: 0, height: 0 }} className="overflow-hidden">
                          <div className="mt-1">
                            <RuleForm
                              initial={ruleToForm(r)}
                              isEdit={true}
                              saving={ruleSaving}
                              onSave={handleUpdateRule}
                              onCancel={() => setEditingRules(prev => { const next = new Set(prev); next.delete(r.name); return next })}
                              profileId={profileId}
                              profileOptions={detail.options}
                              ipOwners={ipOwners}
                              nodes={availableServers}
                              dnatServers={dnatServers}
                              loadLines={loadWeights?.rules[r.name]}
                              onCapacitiesSaved={fetchDetail}
                            />
                          </div>
                        </motion.div>
                      )}
                      {cloningRule === r.name && (
                        <motion.div key="clone" initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: 'auto' }} exit={{ opacity: 0, height: 0 }} className="overflow-hidden">
                          <div className="mt-1">
                            <RuleForm
                              initial={cloneRuleForm(r, rules.map(rule => rule.name))}
                              isEdit={false}
                              cloneOf={r.name}
                              saving={ruleSaving}
                              onSave={async form => { if (await handleAddRule(form)) setCloningRule(null) }}
                              onCancel={() => setCloningRule(null)}
                              profileId={profileId}
                              profileOptions={detail.options}
                              ipOwners={ipOwners}
                              nodes={availableServers}
                              dnatServers={dnatServers}
                            />
                          </div>
                        </motion.div>
                      )}
                    </AnimatePresence>
                  </div>
                )
              })}
            </div>
          )}
        </div>

        {/* ===== Raw Config Modal ===== */}
        <AnimatePresence>
          {showConfig && (
            <motion.div
              className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-dark-950/80 backdrop-blur-sm"
              initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}
              onMouseDown={e => { if (e.target === e.currentTarget) setConfigModalMouseDown(true) }}
              onClick={e => { if (e.target === e.currentTarget && configModalMouseDown) setShowConfig(false); setConfigModalMouseDown(false) }}
            >
              <motion.div
                className="bg-dark-900 border border-dark-700 rounded-2xl shadow-2xl w-full max-w-4xl max-h-[90vh] flex flex-col"
                initial={{ opacity: 0, scale: 0.95, y: 20 }} animate={{ opacity: 1, scale: 1, y: 0 }} exit={{ opacity: 0, scale: 0.95, y: 20 }}
                onMouseDown={() => setConfigModalMouseDown(false)}
              >
                <div className="flex items-center justify-between p-5 border-b border-dark-700">
                  <div className="flex items-center gap-3">
                    <div className="w-10 h-10 rounded-xl bg-accent-500/10 flex items-center justify-center">
                      <Code className="w-5 h-5 text-accent-500" />
                    </div>
                    <div>
                      <h2 className="text-lg font-semibold text-dark-100">{t('haproxy_configs.raw_config')}</h2>
                      <p className="text-xs text-dark-500">{detail?.name}</p>
                    </div>
                  </div>
                  <motion.button onClick={() => setShowConfig(false)}
                    className="p-2 hover:bg-dark-800 rounded-lg text-dark-400 transition-colors"
                    whileHover={{ scale: 1.1, rotate: 90 }} whileTap={{ scale: 0.9 }}>
                    <X className="w-5 h-5" />
                  </motion.button>
                </div>
                <div className="flex-1 overflow-hidden p-5">
                  <textarea value={configEdit} onChange={e => setConfigEdit(e.target.value)} spellCheck={false}
                    className="w-full h-[50vh] px-4 py-3 rounded-xl bg-dark-950 border border-dark-700 text-dark-200 text-sm font-mono focus:outline-none focus:border-accent-500/50 transition-colors resize-y
                      scrollbar-thin scrollbar-thumb-dark-700 scrollbar-track-transparent" />
                  <div className="flex items-center gap-1.5 mt-2 text-xs text-dark-500">
                    <AlertTriangle className="w-3.5 h-3.5" /> {t('haproxy_configs.raw_config_warning')}
                  </div>
                </div>
                <div className="flex items-center justify-between p-5 border-t border-dark-700">
                  <button onClick={handleApplyTemplate}
                    className="flex items-center gap-2 px-4 py-2 rounded-lg text-sm text-dark-300 hover:text-dark-100 bg-dark-800 hover:bg-dark-700 border border-dark-700 transition-colors">
                    <RefreshCw className="w-4 h-4" /> {t('haproxy_configs.apply_template')}
                  </button>
                  <div className="flex items-center gap-3">
                    <button onClick={handleValidateConfig} disabled={configValidating}
                      className="flex items-center gap-2 px-4 py-2 rounded-lg text-sm text-dark-300 hover:text-dark-100 bg-dark-800 hover:bg-dark-700 border border-dark-700 transition-colors disabled:opacity-50">
                      {configValidating ? <Loader2 className="w-4 h-4 animate-spin" /> : <CheckCircle2 className="w-4 h-4" />} {t('haproxy_configs.validate_config')}
                    </button>
                    <button onClick={() => setShowConfig(false)}
                      className="px-4 py-2 rounded-lg text-sm text-dark-300 hover:text-dark-100 bg-dark-800 hover:bg-dark-700 border border-dark-700 transition-colors">
                      {t('common.close')}
                    </button>
                    <button onClick={handleSaveConfig} disabled={configSaving}
                      className="flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50">
                      {configSaving ? <Loader2 className="w-4 h-4 animate-spin" /> : <Save className="w-4 h-4" />} {t('common.save')}
                    </button>
                  </div>
                </div>
              </motion.div>
            </motion.div>
          )}
        </AnimatePresence>

        {/* ===== Servers Section ===== */}
        <div>
          <div className="flex items-center justify-between mb-3">
            <h3 className="text-sm font-medium text-dark-200">{t('haproxy_configs.linked_servers')}</h3>
            <div className="flex items-center gap-2">
              <button onClick={toggleLog}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-dark-300 hover:text-dark-100 bg-dark-800/50 hover:bg-dark-700/50 border border-dark-700/50 transition-colors">
                <History className="w-3.5 h-3.5" /> {t('haproxy_configs.sync_log')}
              </button>
              <button onClick={() => setShowAddServer(!showAddServer)}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-dark-300 hover:text-dark-100 bg-dark-800/50 hover:bg-dark-700/50 border border-dark-700/50 transition-colors">
                <Link2 className="w-3.5 h-3.5" /> {t('haproxy_configs.add_server')}
              </button>
              {serversStatus.some(s => s.online && s.haproxy_running === false) && (
                <button onClick={handleStartAllStopped} disabled={startingAll}
                  className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-green-600 hover:bg-green-500 text-white transition-colors disabled:opacity-50">
                  {startingAll ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />} {t('haproxy_configs.start_all_stopped')}
                </button>
              )}
              {serversStatus.length > 0 && (
                <button onClick={handleSyncAll} disabled={rollout !== null}
                  className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50">
                  {rollout ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />} {t('haproxy_configs.sync_all')}
                  {rollout?.total != null && <span className="tabular-nums">{rollout.done}/{rollout.total}</span>}
                </button>
              )}
            </div>
          </div>

          <AnimatePresence>
            {showAddServer && (
              <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: 'auto' }} exit={{ opacity: 0, height: 0 }} className="mb-3 overflow-hidden">
                <LinkServerPicker
                  servers={availableServers}
                  profileId={profileId}
                  profileNames={profileNames}
                  renderBadge={dnatChip}
                  onLink={handleLinkServer}
                />
              </motion.div>
            )}
          </AnimatePresence>

          {serversStatus.length === 0 && detail.servers.length === 0 ? (
            <div className="text-center text-dark-500 text-sm py-6 bg-dark-900/30 rounded-lg border border-dark-800/50">{t('haproxy_configs.no_servers')}</div>
          ) : (
            <div className="space-y-1.5">
              {serversStatus.map(s => (
                <LinkedServerRow
                  key={s.server_id}
                  profileId={profileId}
                  server={s}
                  expanded={expandedServers.has(s.server_id)}
                  syncing={syncingServerId === s.server_id}
                  starting={startingServerId === s.server_id}
                  dnatRanges={portUsage[s.server_id]?.dnat_ranges ?? NO_DNAT_RANGES}
                  rulePorts={rulePorts}
                  onToggleExpanded={toggleServerExpanded}
                  onStart={startFromRow}
                  onSync={syncFromRow}
                  onUnlink={unlinkFromRow}
                  onAddressesSaved={addressesSavedFromRow}
                />
              ))}
            </div>
          )}
        </div>

        {/* Sync Log */}
        <AnimatePresence>
          {showLog && (
            <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: 'auto' }} exit={{ opacity: 0, height: 0 }} className="overflow-hidden">
              <div className="rounded-lg border border-dark-700/50 bg-dark-900/50 p-3">
                <div className="text-xs font-medium text-dark-300 mb-2">{t('haproxy_configs.recent_sync_log')}</div>
                {syncLog.length === 0 ? (
                  <div className="text-xs text-dark-500">{t('haproxy_configs.no_log')}</div>
                ) : (
                  <div className="space-y-1 max-h-48 overflow-y-auto">
                    {syncLog.map(entry => (
                      <div key={entry.id} className="flex items-center justify-between text-xs px-2 py-1.5 rounded bg-dark-800/50">
                        <div className="flex items-center gap-2 min-w-0">
                          {entry.status === 'success' ? <CheckCircle2 className="w-3.5 h-3.5 text-green-400 shrink-0" /> : <XCircle className="w-3.5 h-3.5 text-red-400 shrink-0" />}
                          <span className="text-dark-300 truncate">{entry.server_name}</span>
                          {entry.message && <span className="text-dark-500 truncate hidden sm:block">— {entry.message}</span>}
                        </div>
                        <span className="text-dark-500 shrink-0 ml-2">{entry.created_at ? new Date(entry.created_at).toLocaleString() : ''}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </motion.div>
          )}
        </AnimatePresence>
      </div>
    </motion.div>
  )
}


// ==================== Create/Edit Name Modal ====================

function ProfileModal({ profile, onClose, onSaved }: { profile: HAProxyConfigProfile | null; onClose: () => void; onSaved: () => void }) {
  const { t } = useTranslation()
  const isEdit = !!profile
  const [name, setName] = useState(profile?.name || '')
  const [description, setDescription] = useState(profile?.description || '')
  const [saving, setSaving] = useState(false)

  const handleSave = async () => {
    if (!name.trim()) { toast.error(t('haproxy_configs.name_required')); return }
    setSaving(true)
    try {
      if (isEdit) {
        await haproxyProfilesApi.updateProfile(profile!.id, { name: name.trim(), description: description.trim() || undefined })
        toast.success(t('haproxy_configs.profile_updated'))
      } else {
        await haproxyProfilesApi.createProfile({ name: name.trim(), description: description.trim() || undefined })
        toast.success(t('haproxy_configs.profile_created'))
      }
      onSaved(); onClose()
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || t('haproxy_configs.save_error'))
    } finally { setSaving(false) }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" onClick={onClose} />
      <motion.div initial={{ opacity: 0, scale: 0.95, y: 10 }} animate={{ opacity: 1, scale: 1, y: 0 }} exit={{ opacity: 0, scale: 0.95, y: 10 }}
        className="relative w-full max-w-lg bg-dark-900 border border-dark-700/80 rounded-2xl shadow-2xl overflow-hidden">
        <div className="flex items-center justify-between px-6 py-4 border-b border-dark-800">
          <h2 className="text-lg font-semibold text-dark-100">{isEdit ? t('haproxy_configs.edit_profile') : t('haproxy_configs.create_profile')}</h2>
          <button onClick={onClose} className="p-1.5 rounded-lg text-dark-400 hover:text-dark-200 hover:bg-dark-700/50 transition-colors"><X className="w-5 h-5" /></button>
        </div>
        <div className="p-6 space-y-4">
          <div>
            <label className="block text-xs font-medium text-dark-300 mb-1.5">{t('haproxy_configs.profile_name')}</label>
            <input type="text" value={name} onChange={e => setName(e.target.value)} placeholder={t('haproxy_configs.name_placeholder')}
              className="w-full px-3 py-2 rounded-lg bg-dark-800 border border-dark-700 text-dark-100 text-sm focus:outline-none focus:border-accent-500/50 transition-colors" autoFocus />
          </div>
          <div>
            <label className="block text-xs font-medium text-dark-300 mb-1.5">{t('haproxy_configs.description')}</label>
            <input type="text" value={description} onChange={e => setDescription(e.target.value)} placeholder={t('haproxy_configs.description_placeholder')}
              className="w-full px-3 py-2 rounded-lg bg-dark-800 border border-dark-700 text-dark-100 text-sm focus:outline-none focus:border-accent-500/50 transition-colors" />
          </div>
          {!isEdit && <div className="text-xs text-dark-500">{t('haproxy_configs.default_config_hint')}</div>}
        </div>
        <div className="flex items-center justify-end gap-3 px-6 py-4 border-t border-dark-800">
          <button onClick={onClose} className="px-4 py-2 rounded-lg text-sm text-dark-300 hover:text-dark-100 bg-dark-800 hover:bg-dark-700 border border-dark-700 transition-colors">{t('common.cancel')}</button>
          <button onClick={handleSave} disabled={saving}
            className="px-4 py-2 rounded-lg text-sm font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50 flex items-center gap-2">
            {saving && <Loader2 className="w-4 h-4 animate-spin" />}
            {isEdit ? t('common.save') : t('haproxy_configs.create')}
          </button>
        </div>
      </motion.div>
    </div>
  )
}


// ==================== Main Page ====================

export default function HAProxyConfigs() {
  const { t } = useTranslation()
  const [profiles, setProfiles] = useState<HAProxyConfigProfile[]>([])
  const [loading, setLoading] = useState(true)
  const { openIds, close: collapseProfile, toggle: toggleProfile } = useOpenIds<number>('haproxy-configs.open')
  const [modalProfile, setModalProfile] = useState<HAProxyConfigProfile | null | 'new'>(null)

  const initialLoadDone = useRef(false)
  // Растёт при каждом локальном изменении порядка: ответ опроса, ушедшего в сеть раньше,
  // принёс бы старый порядок и карточки прыгнули бы назад
  const listGeneration = useRef(0)

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 8 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 200, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  )

  const fetchProfiles = useCallback(async () => {
    const generation = listGeneration.current
    try {
      const res = await haproxyProfilesApi.getProfiles()
      if (generation === listGeneration.current) setProfiles(prev => reuseUnchanged(prev, res.data))
    } catch {
      if (!initialLoadDone.current) toast.error(t('haproxy_configs.fetch_error'))
    } finally {
      if (!initialLoadDone.current) { initialLoadDone.current = true; setLoading(false) }
    }
  }, [t])

  useEffect(() => { fetchProfiles() }, [fetchProfiles])

  // В скрытой вкладке бэкенд не дёргаем
  useEffect(() => {
    const id = setInterval(() => { if (!document.hidden) fetchProfiles() }, 3000)
    return () => clearInterval(id)
  }, [fetchProfiles])

  // DNAT настраивается на другой странице — карты на время захода сюда достаточно
  const [portUsage, setPortUsage] = useState<PortUsageMap>({})
  useEffect(() => {
    portUsageApi.get().then(res => setPortUsage(res.data)).catch(() => { /* предупреждения не критичны */ })
  }, [])

  const handleDragEnd = async ({ active, over }: DragEndEvent) => {
    if (!over || active.id === over.id) return
    const oldIndex = profiles.findIndex(p => p.id === active.id)
    const newIndex = profiles.findIndex(p => p.id === over.id)
    if (oldIndex === -1 || newIndex === -1) return

    const reordered = arrayMove(profiles, oldIndex, newIndex)
    listGeneration.current += 1
    setProfiles(reordered)
    try {
      await haproxyProfilesApi.reorderProfiles(reordered.map(p => p.id))
    } catch {
      toast.error(t('haproxy_configs.reorder_error'))
    }
    listGeneration.current += 1
    await fetchProfiles()
  }

  const profileNames = useMemo(() => new Map(profiles.map(profile => [profile.id, profile.name])), [profiles])

  const handleDelete = async (id: number) => {
    try {
      await haproxyProfilesApi.deleteProfile(id)
      toast.success(t('haproxy_configs.profile_deleted'))
      collapseProfile(id)
      await fetchProfiles()
    } catch { toast.error(t('haproxy_configs.delete_error')) }
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <div className="p-2.5 rounded-xl bg-gradient-to-br from-dark-800 to-dark-900 border border-dark-700/50">
            <FileCode2 className="w-6 h-6 text-accent-400" />
          </div>
          <div>
            <h1 className="text-xl font-bold text-dark-100 flex items-center gap-2">
              {t('haproxy_configs.title')}
              <FAQIcon screen="PAGE_HAPROXY_CONFIGS" />
            </h1>
            <p className="text-sm text-dark-400">{t('haproxy_configs.subtitle')}</p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <button onClick={fetchProfiles} className="p-2 rounded-lg text-dark-400 hover:text-dark-200 hover:bg-dark-800/50 border border-dark-700/50 transition-colors">
            <RefreshCw className="w-4 h-4" />
          </button>
          <button onClick={() => setModalProfile('new')} className="flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors">
            <Plus className="w-4 h-4" /> {t('haproxy_configs.create_profile')}
          </button>
        </div>
      </div>

      {loading ? (
        <div className="flex items-center justify-center py-16"><Loader2 className="w-6 h-6 text-accent-400 animate-spin" /></div>
      ) : profiles.length === 0 ? (
        <div className="text-center py-16 text-dark-500">
          <FileCode2 className="w-12 h-12 mx-auto mb-3 opacity-30" />
          <p className="text-lg">{t('haproxy_configs.no_profiles')}</p>
          <p className="text-sm mt-1">{t('haproxy_configs.no_profiles_hint')}</p>
        </div>
      ) : (
        <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={handleDragEnd}>
          <SortableContext items={profiles.map(p => p.id)} strategy={verticalListSortingStrategy}>
            <div className="space-y-2">
              <AnimatePresence mode="popLayout">
                {profiles.map(p => (
                  <SortableProfileItem key={p.id} profileId={p.id}>
                    {dragHandle => (
                      <>
                        <ProfileCard profile={p} expanded={openIds.includes(p.id)} dragHandle={dragHandle} onExpand={toggleProfile} onEdit={setModalProfile} onDelete={handleDelete} />
                        <AnimatePresence>
                          {openIds.includes(p.id) && <ProfileDetailPanel profileId={p.id} profileNames={profileNames} portUsage={portUsage} onRefreshList={fetchProfiles} />}
                        </AnimatePresence>
                      </>
                    )}
                  </SortableProfileItem>
                ))}
              </AnimatePresence>
            </div>
          </SortableContext>
        </DndContext>
      )}

      <AnimatePresence>
        {modalProfile && (
          <ProfileModal profile={modalProfile === 'new' ? null : modalProfile} onClose={() => setModalProfile(null)} onSaved={fetchProfiles} />
        )}
      </AnimatePresence>
    </div>
  )
}
