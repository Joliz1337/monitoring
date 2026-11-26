import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { AnimatePresence, motion } from 'framer-motion'
import { AlertTriangle, CheckCircle2, ChevronDown, ChevronRight, Loader2, Lock, Network, Plus, RotateCcw, Trash2, XCircle } from 'lucide-react'
import {
  proxyApi,
  type NetworkAddress,
  type NetworkAddressFamily,
  type NetworkAddressRef,
  type NetworkInterface,
  type NetworkJobSnapshot,
  type NetworkPreview,
  type NetworkState,
  type NetworkTransaction,
  type NicRoutingInterface,
  type Server,
} from '../../api/client'
import { nodeAllows } from '../../utils/nodeCapabilities'
import { versionAtLeast } from '../../utils/version'
import { Tooltip } from '../ui/Tooltip'
import { Checkbox } from '../ui/Checkbox'
import { Toggle } from '../ui/Toggle'
import { CopyableIp } from '../ui/CopyableIp'
import { FAQIcon } from '../FAQ'
import { NoSavedAnswerNote, SavedAnswerNote, isAnswerCopyMissing } from './SavedAnswerNote'

const POLL_INTERVAL_MS = 3000
const PREVIEW_DEBOUNCE_MS = 400
const DEFAULT_ROLLBACK_SEC = 120
const MIN_NODE_VERSION_GATEWAY = '10.31.0'
const MIN_NODE_VERSION_HOSTER_REMOVAL = '10.31.0'
const MIN_NODE_VERSION_LINK_UP = '10.32.0'
const MIN_NODE_VERSION_NIC_ROUTING = '10.33.0'
// Потолок ноды на одну транзакцию (добавление + удаление)
const MAX_ADDRESSES_PER_APPLY = 256

type LockReason = 'access' | 'primary' | 'dhcp' | 'node'

const LOCK_HINT_KEYS: Record<LockReason, string> = {
  access: 'server_details.network_locked_access',
  primary: 'server_details.network_locked_primary',
  dhcp: 'server_details.network_locked_dhcp',
  node: 'server_details.network_locked_needs_node',
}

/** Почему адрес нельзя удалить; null — можно. Свои адреса нода убирает из конфига, адреса хостера снимает поверх него.
 *  Панель может ходить и на адрес за NAT: тогда трогать нельзя локальный адрес, который под ним выходит. */
function lockReason(
  addr: NetworkAddress, accessAddress: string | null | undefined, hosterRemoval: boolean, publicAddress?: string,
): LockReason | null {
  if (accessAddress && (addr.address === accessAddress || publicAddress === accessAddress)) return 'access'
  if (addr.primary) return 'primary'
  if (addr.managed) return null
  if (addr.dynamic) return 'dhcp'
  return hosterRemoval ? null : 'node'
}

interface Props {
  serverId: number
  server?: Server | null
  /** Нода не отвечает: смена значения — повод перечитать данные, ответ панели станет копией или снова живым */
  nodeSilent?: boolean
  /** Локальный адрес → адрес в интернете, под которым он выходит через NAT (из метрик ноды) */
  publicAddresses?: Record<string, string>
}

type ApiError = { response?: { status?: number; data?: { detail?: string } } }

function errorDetail(err: unknown): string | undefined {
  const detail = (err as ApiError).response?.data?.detail
  return typeof detail === 'string' ? detail : undefined
}

function errorStatus(err: unknown): number | undefined {
  return (err as ApiError).response?.status
}

function cidr(ref: NetworkAddressRef): string {
  return `${ref.address}/${ref.prefix}`
}

function secondsLeft(deadline: string | null | undefined, now: number): number | null {
  if (!deadline) return null
  const left = Math.round((new Date(deadline).getTime() - now) / 1000)
  return Math.max(0, left)
}

/** Дополнительные IP-адреса интерфейсов ноды: транзакция с таймером отката, подтверждается панелью. */
export default function NetworkAddressesCard({ serverId, server, nodeSilent, publicAddresses }: Props) {
  const { t } = useTranslation()
  const writable = nodeAllows(server, 'system', 'write')
  const readable = nodeAllows(server, 'system', 'read')

  const [state, setState] = useState<NetworkState | null>(null)
  const [unsupported, setUnsupported] = useState<{ version?: string; message?: string } | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState(false)
  const [copyMissing, setCopyMissing] = useState(false)
  const [job, setJob] = useState<NetworkJobSnapshot | null>(null)
  const [showProgress, setShowProgress] = useState(false)
  const [addOpen, setAddOpen] = useState(false)
  const [removeTarget, setRemoveTarget] = useState<{ iface: string; refs: NetworkAddressRef[]; hoster: number } | null>(null)
  // Выбор для массового удаления — по интерфейсам: одна транзакция ноды меняет один интерфейс
  const [selected, setSelected] = useState<Record<string, Set<string>>>({})
  const [busy, setBusy] = useState(false)
  const [nicRoutingBusy, setNicRoutingBusy] = useState(false)
  const [now, setNow] = useState(() => Date.now())

  const load = useCallback(async () => {
    if (!readable) {
      setLoading(false)
      return
    }
    try {
      const res = await proxyApi.getNetworkState(serverId)
      if (!res.data.supported) {
        setUnsupported({ version: res.data.min_node_version, message: res.data.message ?? undefined })
      } else {
        setUnsupported(null)
        setState(res.data)
        if (res.data.job) setJob(res.data.job)
      }
      setLoadError(false)
      setCopyMissing(false)
    } catch (err) {
      if (errorStatus(err) === 404) setUnsupported({})
      else if (isAnswerCopyMissing(err)) setCopyMissing(true)
      else setLoadError(true)
    } finally {
      setLoading(false)
    }
  }, [serverId, readable])

  useEffect(() => {
    load()
  }, [load, nodeSilent])

  const transaction = state?.transaction ?? null
  const transactionActive = transaction?.status === 'pending' || transaction?.status === 'applying'
  const jobActive = !!job && job.phase !== 'done'
  const inProgress = jobActive || transactionActive

  useEffect(() => {
    if (!inProgress) return
    const timer = setInterval(load, POLL_INTERVAL_MS)
    return () => clearInterval(timer)
  }, [inProgress, load])

  useEffect(() => {
    if (!inProgress) return
    const tick = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(tick)
  }, [inProgress])

  const previousPhase = useRef<string | null>(null)
  useEffect(() => {
    if (!job) return
    if (previousPhase.current && previousPhase.current !== 'done' && job.phase === 'done') {
      if (job.status === 'confirmed') toast.success(t('server_details.network_toast_confirmed'))
      else if (job.status === 'rolled_back') toast.error(t('server_details.network_toast_rolled_back'))
      else toast.error(job.message || t('server_details.network_toast_failed'))
      load()
    }
    previousPhase.current = job.phase
  }, [job, load, t])

  const runApply = async (
    iface: string, addText: string, gateway: string, remove: NetworkAddressRef[], restore: NetworkAddressRef[] = [],
  ): Promise<string | null> => {
    setBusy(true)
    try {
      const res = await proxyApi.applyNetworkAddresses(serverId, { interface: iface, add_text: addText, gateway, remove, restore })
      previousPhase.current = res.data.phase === 'done' ? null : res.data.phase
      setJob(res.data)
      setShowProgress(true)
      if (res.data.phase === 'done') {
        if (res.data.status === 'confirmed') toast.success(t('server_details.network_toast_confirmed'))
        else if (res.data.status === 'rolled_back') toast.error(t('server_details.network_toast_rolled_back'))
        else toast.error(res.data.message || t('server_details.network_toast_failed'))
      }
      load()
      return null
    } catch (err) {
      const status = errorStatus(err)
      const detail = errorDetail(err)
      if (status === 409) {
        toast.error(detail || t('server_details.network_tx_in_progress'))
        load()
        return null
      }
      if (status === 400) return detail || t('server_details.network_toast_failed')
      toast.error(detail || t('server_details.network_node_unreachable'))
      setShowProgress(true)
      load()
      return null
    } finally {
      setBusy(false)
    }
  }

  const setSelection = (iface: string, cidrs: string[], checked: boolean) => {
    setSelected(prev => {
      const next = new Set(prev[iface])
      for (const value of cidrs) {
        if (checked) next.add(value)
        else next.delete(value)
      }
      return { ...prev, [iface]: next }
    })
  }

  const restoreAddress = async (iface: string, ref: NetworkAddressRef) => {
    const error = await runApply(iface, '', '', [], [ref])
    if (error) toast.error(error)
  }

  const rollback = async () => {
    const id = job?.transaction_id ?? transaction?.id
    if (!id) return
    setBusy(true)
    try {
      await proxyApi.rollbackNetworkTransaction(serverId, id)
      toast.success(t('server_details.network_toast_cancelled'))
    } catch (err) {
      toast.error(errorDetail(err) || t('server_details.network_toast_failed'))
    } finally {
      setBusy(false)
      load()
    }
  }

  const toggleNicRouting = async (enabled: boolean) => {
    setNicRoutingBusy(true)
    try {
      const res = await proxyApi.setNicRouting(serverId, enabled)
      setState(prev => (prev ? { ...prev, nic_routing: res.data } : prev))
      toast.success(t(enabled ? 'server_details.network_nic_routing_toast_on' : 'server_details.network_nic_routing_toast_off'))
    } catch (err) {
      toast.error(errorDetail(err) || t('server_details.network_toast_failed'))
      load()
    } finally {
      setNicRoutingBusy(false)
    }
  }

  const rollbackTimeout = state?.rollback_timeout_sec ?? DEFAULT_ROLLBACK_SEC
  const minGatewayVersion = state?.min_node_version_gateway ?? MIN_NODE_VERSION_GATEWAY
  const gatewaySupported = versionAtLeast(state?.node_version, minGatewayVersion)
  const minHosterVersion = state?.min_node_version_hoster_removal ?? MIN_NODE_VERSION_HOSTER_REMOVAL
  const hosterRemoval = versionAtLeast(state?.node_version, minHosterVersion)
  const minLinkUpVersion = state?.min_node_version_link_up ?? MIN_NODE_VERSION_LINK_UP
  const linkUpSupported = versionAtLeast(state?.node_version, minLinkUpVersion)

  if (!readable || unsupported) {
    return (
      <div className="card">
        <h3 className="font-semibold text-dark-100 mb-2 flex items-center gap-2">
          <Network className="w-4 h-4 text-accent-500" />
          {t('server_details.network_title')}
        </h3>
        <p className="text-sm text-dark-500">
          {!readable
            ? t('node_caps.row_blocked')
            : unsupported?.message || t('server_details.network_unsupported', { version: unsupported?.version || '10.29.0' })}
        </p>
      </div>
    )
  }

  // Копия ответа молчащей ноды — только посмотреть: применять изменения некому
  const savedAt = state?.saved_at
  const editable = writable && !savedAt
  const canAct = editable && !busy && !inProgress

  return (
    <div className="card">
      <div className="flex items-center justify-between gap-3 mb-3 flex-wrap">
        <h3 className="font-semibold text-dark-100 flex items-center gap-2">
          <Network className="w-4 h-4 text-accent-500" />
          {t('server_details.network_title')}
          <FAQIcon screen="SERVER_DETAILS_NETWORK" size="sm" />
        </h3>
        <div className="flex items-center gap-3 text-xs text-dark-500">
          {state?.backend && (
            <Tooltip label={state.backend_detail || state.backend} maxWidth={360}>
              <span className="cursor-help">{t('server_details.network_backend', { backend: state.backend })}</span>
            </Tooltip>
          )}
          <button
            onClick={() => setAddOpen(true)}
            disabled={!canAct || !state}
            className="px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50 flex items-center gap-1.5"
          >
            <Plus className="w-3.5 h-3.5" />
            {t('server_details.network_add')}
          </button>
        </div>
      </div>

      {(showProgress || inProgress) && (
        <TransactionProgress
          job={job}
          transaction={transaction}
          now={now}
          busy={busy}
          canCancel={writable}
          onCancel={rollback}
          onHide={() => setShowProgress(false)}
        />
      )}

      {loading && <Loader2 className="w-4 h-4 animate-spin text-dark-500" />}

      {savedAt && <SavedAnswerNote savedAt={savedAt} fromMetrics={state?.from_metrics} />}
      {copyMissing && !loading && <NoSavedAnswerNote />}

      {loadError && !loading && (
        <div className="text-sm text-warning flex items-center gap-2 mb-3">
          <AlertTriangle className="w-4 h-4" />
          {t('server_details.network_load_error')}
          <button onClick={load} className="underline text-dark-300 hover:text-dark-100">{t('server_details.network_retry')}</button>
        </div>
      )}

      {state && state.interfaces.length === 0 && !loading && (
        <p className="text-sm text-dark-500">{t('server_details.network_empty_interfaces')}</p>
      )}

      {state && state.interfaces.map(iface => (
        <InterfaceBlock
          key={iface.name}
          iface={iface}
          suppressed={(state.suppressed ?? []).filter(entry => entry.interface === iface.name
            && !iface.addresses.some(addr => addr.address === entry.address))}
          lockOf={addr => lockReason(addr, state.access_address, hosterRemoval, publicAddresses?.[addr.address])}
          publicAddresses={publicAddresses}
          minHosterVersion={minHosterVersion}
          selectable={editable}
          canRemove={canAct}
          selected={selected[iface.name]}
          onSelect={(cidrs, checked) => setSelection(iface.name, cidrs, checked)}
          onRemove={addrs => setRemoveTarget({
            iface: iface.name,
            refs: addrs.map(addr => ({ address: addr.address, prefix: addr.prefix })),
            hoster: addrs.filter(addr => !addr.managed).length,
          })}
          onRestore={ref => restoreAddress(iface.name, ref)}
        />
      ))}

      {/* В метриках нет ни шлюзов, ни состояния службы: по ним раздел соврал бы про старую ноду */}
      {state && !state.from_metrics && (
        <NicRoutingSection
          state={state}
          minVersion={state.min_node_version_nic_routing ?? MIN_NODE_VERSION_NIC_ROUTING}
          writable={editable}
          busy={nicRoutingBusy}
          onToggle={toggleNicRouting}
        />
      )}

      <AnimatePresence>
        {addOpen && state && (
          <AddAddressesModal
            key="add"
            serverId={serverId}
            interfaces={state.interfaces}
            defaultInterface={state.default_interface ?? state.interfaces[0]?.name ?? ''}
            defaultGateway={state.default_gateway ?? {}}
            gatewaySupported={gatewaySupported}
            minGatewayVersion={minGatewayVersion}
            linkUpSupported={linkUpSupported}
            minLinkUpVersion={minLinkUpVersion}
            rollbackTimeout={rollbackTimeout}
            busy={busy}
            onClose={() => setAddOpen(false)}
            onApply={async (iface, text, gateway) => {
              const error = await runApply(iface, text, gateway, [])
              if (!error) setAddOpen(false)
              return error
            }}
          />
        )}
        {removeTarget && (
          <RemoveAddressesModal
            key="remove"
            iface={removeTarget.iface}
            refs={removeTarget.refs}
            hoster={removeTarget.hoster}
            rollbackTimeout={rollbackTimeout}
            busy={busy}
            onClose={() => setRemoveTarget(null)}
            onConfirm={async () => {
              const { iface, refs } = removeTarget
              const error = await runApply(iface, '', '', refs)
              if (error) toast.error(error)
              else setSelection(iface, refs.map(cidr), false)
              setRemoveTarget(null)
            }}
          />
        )}
      </AnimatePresence>
    </div>
  )
}

function InterfaceBlock({
  iface, suppressed, lockOf, publicAddresses, minHosterVersion, selectable, canRemove, selected, onSelect, onRemove, onRestore,
}: {
  iface: NetworkInterface
  suppressed: NetworkAddressRef[]
  lockOf: (addr: NetworkAddress) => LockReason | null
  publicAddresses?: Record<string, string>
  minHosterVersion: string
  selectable: boolean
  canRemove: boolean
  selected?: Set<string>
  onSelect: (cidrs: string[], checked: boolean) => void
  onRemove: (addrs: NetworkAddress[]) => void
  onRestore: (ref: NetworkAddressRef) => void
}) {
  const { t } = useTranslation()
  const removable = iface.addresses.filter(addr => lockOf(addr) === null)
  const withCheckboxes = selectable && removable.length > 0
  const chosen = removable.filter(addr => selected?.has(cidr(addr)))
  const allChosen = chosen.length === removable.length
  const overLimit = chosen.length > MAX_ADDRESSES_PER_APPLY

  return (
    <div className={`mt-3 ${iface.is_up ? '' : 'opacity-60'}`}>
      <div className="flex items-center gap-2 text-sm text-dark-200 font-medium mb-1 flex-wrap">
        {withCheckboxes && (
          <Checkbox
            checked={allChosen}
            indeterminate={chosen.length > 0 && !allChosen}
            onChange={() => onSelect(removable.map(cidr), !allChosen)}
            className="ml-2"
          />
        )}
        <span className="font-mono">{iface.name}</span>
        {iface.kind !== 'physical' && <Badge tone="muted">{iface.kind}</Badge>}
        {iface.is_default && <Badge tone="accent">{t('server_details.network_default_badge')}</Badge>}
        {!iface.is_up && <Badge tone="warning">{t('server_details.network_down_badge')}</Badge>}
        {iface.brought_up && (
          <Tooltip label={t('server_details.network_brought_up_hint')} maxWidth={320}>
            <span className="cursor-help"><Badge tone="muted">{t('server_details.network_brought_up_badge')}</Badge></span>
          </Tooltip>
        )}
        {chosen.length > 0 && (
          <div className="ml-auto flex items-center gap-2 text-xs font-normal">
            <span className="text-dark-400">{t('server_details.network_selected_count', { count: chosen.length })}</span>
            <button
              onClick={() => onRemove(chosen)}
              disabled={!canRemove || overLimit}
              className="px-2 py-1 rounded-md font-medium bg-danger/15 text-danger hover:bg-danger/25 transition-colors disabled:opacity-40 flex items-center gap-1"
            >
              <Trash2 className="w-3.5 h-3.5" />
              {t('server_details.network_remove_selected')}
            </button>
          </div>
        )}
      </div>
      {overLimit && (
        <p className="text-xs text-warning ml-1 mb-1">{t('server_details.network_remove_limit', { max: MAX_ADDRESSES_PER_APPLY })}</p>
      )}
      {iface.addresses.length === 0 && suppressed.length === 0 && (
        <p className="text-xs text-dark-500 ml-1">{t('server_details.network_no_addresses')}</p>
      )}
      <div className="space-y-1">
        {iface.addresses.map(addr => (
          <AddressRow
            key={cidr(addr)}
            addr={addr}
            publicAddress={publicAddresses?.[addr.address]}
            lock={lockOf(addr)}
            minHosterVersion={minHosterVersion}
            withCheckbox={withCheckboxes}
            checked={!!selected?.has(cidr(addr))}
            canRemove={canRemove}
            onToggle={checked => onSelect([cidr(addr)], checked)}
            onRemove={() => onRemove([addr])}
          />
        ))}
        {suppressed.map(entry => (
          <SuppressedRow
            key={cidr(entry)}
            entry={entry}
            withCheckbox={withCheckboxes}
            showRestore={selectable}
            canRestore={canRemove}
            onRestore={() => onRestore({ address: entry.address, prefix: entry.prefix })}
          />
        ))}
      </div>
    </div>
  )
}

/** Ответы через свою карту. Виден, когда у ноды есть карта с адресами кроме основной
 *  (или функция уже включена): на ноде с одной картой отвечать «не туда» нечему. */
function NicRoutingSection({ state, minVersion, writable, busy, onToggle }: {
  state: NetworkState
  minVersion: string
  writable: boolean
  busy: boolean
  onToggle: (enabled: boolean) => void
}) {
  const { t } = useTranslation()
  const routing = state.nic_routing
  if (!routing) {
    const withIpv4 = state.interfaces.filter(iface => iface.kind === 'physical'
      && iface.addresses.some(addr => addr.family === 'ipv4'))
    if (withIpv4.length < 2) return null
    return (
      <p className="mt-4 pt-3 border-t border-dark-800/60 text-xs text-dark-500">
        {t('server_details.network_nic_routing_needs_node', { version: minVersion })}
      </p>
    )
  }
  const secondary = routing.interfaces.filter(nic => nic.role !== 'primary')
  if (!routing.enabled && secondary.length === 0) return null
  const routed = secondary.filter(nic => nic.role === 'routed')

  return (
    <div className="mt-4 pt-3 border-t border-dark-800/60">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="text-sm text-dark-200 font-medium">{t('server_details.network_nic_routing_title')}</div>
          <p className="text-xs text-dark-500 mt-0.5">{t('server_details.network_nic_routing_desc')}</p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {busy && <Loader2 className="w-4 h-4 animate-spin text-dark-500" />}
          <Toggle
            on={routing.enabled}
            onClick={() => onToggle(!routing.enabled)}
            disabled={!writable || busy || !routing.supported}
          />
        </div>
      </div>
      {!routing.supported && <p className="text-xs text-warning mt-2">{routing.message}</p>}
      {routing.supported && !routing.enabled && routed.length > 0 && (
        <div className="mt-2 p-3 rounded-lg bg-warning/10 border border-warning/30 text-warning text-xs flex gap-2">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span>{t('server_details.network_nic_routing_hint', { interfaces: routed.map(nic => nic.name).join(', ') })}</span>
        </div>
      )}
      {routing.enabled && !routing.active && (
        <p className="text-xs text-warning mt-2">{t('server_details.network_nic_routing_inactive')}</p>
      )}
      {routing.enabled && routing.active && !routing.in_sync && (
        <p className="text-xs text-dark-500 mt-2">{t('server_details.network_nic_routing_out_of_sync')}</p>
      )}
      {secondary.length > 0 && (
        <div className="mt-2 space-y-1">
          {secondary.map(nic => <NicRoutingRow key={nic.name} nic={nic} enabled={routing.enabled} />)}
        </div>
      )}
    </div>
  )
}

function NicRoutingRow({ nic, enabled }: { nic: NicRoutingInterface; enabled: boolean }) {
  const { t } = useTranslation()
  return (
    <div className="flex items-center gap-2 text-sm px-2 py-1 rounded-lg bg-dark-800/60 flex-wrap">
      <span className="font-mono text-dark-200">{nic.name}</span>
      <span className="font-mono text-xs text-dark-400">{nic.addresses.join(', ')}</span>
      {nic.gateway && <span className="text-xs font-mono text-dark-500">via {nic.gateway}</span>}
      <span className="ml-auto">
        {nic.role === 'routed' && (enabled
          ? <Badge tone="success">{t('server_details.network_nic_routing_own')}</Badge>
          : <Badge tone="muted">{t('server_details.network_nic_routing_main')}</Badge>)}
        {nic.role === 'no_gateway' && (
          <Tooltip label={t('server_details.network_nic_routing_no_gateway_hint')} maxWidth={320}>
            <span className="cursor-help"><Badge tone="warning">{t('server_details.network_nic_routing_no_gateway')}</Badge></span>
          </Tooltip>
        )}
        {nic.role === 'out_of_range' && (
          <Tooltip label={t('server_details.network_nic_routing_out_of_range_hint')} maxWidth={320}>
            <span className="cursor-help"><Badge tone="warning">{t('server_details.network_nic_routing_skipped')}</Badge></span>
          </Tooltip>
        )}
      </span>
    </div>
  )
}

// Пустое место под галочку держит неудаляемые адреса в одной колонке с остальными
const CheckboxSpacer = () => <span className="w-[18px] shrink-0" />

function AddressRow({ addr, publicAddress, lock, minHosterVersion, withCheckbox, checked, canRemove, onToggle, onRemove }: {
  addr: NetworkAddress
  publicAddress?: string
  lock: LockReason | null
  minHosterVersion: string
  withCheckbox: boolean
  checked: boolean
  canRemove: boolean
  onToggle: (checked: boolean) => void
  onRemove: () => void
}) {
  const { t } = useTranslation()
  return (
    <div className="flex items-center gap-2 text-sm px-2 py-1 rounded-lg bg-dark-800/60 flex-wrap">
      {withCheckbox && (lock === null
        ? <Checkbox checked={checked} onChange={e => onToggle(e.target.checked)} />
        : <CheckboxSpacer />)}
      <span className="font-mono text-dark-100">
        <CopyableIp value={addr.address} display={`${addr.address}/${addr.prefix}`} />
      </span>
      {publicAddress && (
        <Tooltip label={t('server_details.network_public_address_hint')} maxWidth={320}>
          <span className="font-mono text-dark-300">
            (<CopyableIp value={publicAddress} />)
          </span>
        </Tooltip>
      )}
      <Badge tone="muted">{addr.family === 'ipv6' ? 'v6' : 'v4'}</Badge>
      {addr.primary && <Badge tone="accent">{t('server_details.network_primary_badge')}</Badge>}
      {addr.dynamic && <Badge tone="muted">DHCP</Badge>}
      {addr.managed && <Badge tone="success">{t('server_details.network_managed_badge')}</Badge>}
      {addr.gateway && (
        <Tooltip label={t('server_details.network_gateway_badge_hint', { gateway: addr.gateway })} maxWidth={320}>
          <span className="text-xs font-mono text-dark-400 cursor-help">via {addr.gateway}</span>
        </Tooltip>
      )}
      {lock && (
        <Tooltip label={t(LOCK_HINT_KEYS[lock], { version: minHosterVersion })} maxWidth={320}>
          <Lock className="w-3.5 h-3.5 text-dark-500 cursor-help" />
        </Tooltip>
      )}
      {lock === null && (
        <button
          onClick={onRemove}
          disabled={!canRemove}
          className="ml-auto btn-tool btn-tool-danger"
        >
          <Trash2 className="w-4 h-4" />
          {t('server_details.network_remove')}
        </button>
      )}
    </div>
  )
}

function SuppressedRow({ entry, withCheckbox, showRestore, canRestore, onRestore }: {
  entry: NetworkAddressRef
  withCheckbox: boolean
  showRestore: boolean
  canRestore: boolean
  onRestore: () => void
}) {
  const { t } = useTranslation()
  return (
    <div className="flex items-center gap-2 text-sm px-2 py-1 rounded-lg bg-dark-800/30 flex-wrap">
      {withCheckbox && <CheckboxSpacer />}
      <span className="font-mono text-dark-500 line-through">{cidr(entry)}</span>
      <Tooltip label={t('server_details.network_suppressed_hint')} maxWidth={340}>
        <span className="cursor-help"><Badge tone="warning">{t('server_details.network_suppressed_badge')}</Badge></span>
      </Tooltip>
      {showRestore && (
        <button
          onClick={onRestore}
          disabled={!canRestore}
          className="ml-auto btn-tool"
        >
          <RotateCcw className="w-4 h-4" />
          {t('server_details.network_restore')}
        </button>
      )}
    </div>
  )
}

function Badge({ tone, children }: { tone: 'accent' | 'warning' | 'success' | 'muted'; children: React.ReactNode }) {
  const tones = {
    accent: 'bg-accent-500/15 text-accent-400',
    warning: 'bg-warning/15 text-warning',
    success: 'bg-success/15 text-success',
    muted: 'bg-dark-700 text-dark-400',
  }
  return <span className={`text-2xs uppercase tracking-wide px-1.5 py-0.5 rounded ${tones[tone]}`}>{children}</span>
}

function TransactionProgress({ job, transaction, now, busy, canCancel, onCancel, onHide }: {
  job: NetworkJobSnapshot | null
  transaction: NetworkTransaction | null
  now: number
  busy: boolean
  canCancel: boolean
  onCancel: () => void
  onHide: () => void
}) {
  const { t } = useTranslation()
  const [logOpen, setLogOpen] = useState(false)

  // Источник истины — снимок задачи панели; без него (после перезагрузки страницы) — транзакция ноды
  const phase = job?.phase ?? (transaction?.status === 'pending' || transaction?.status === 'applying' ? 'confirming' : 'done')
  const status = job?.status ?? transaction?.status ?? 'pending'
  const done = phase === 'done'
  const deadline = job?.deadline_at ?? transaction?.deadline_at ?? null
  const left = secondsLeft(deadline, now)
  const message = job?.message ?? transaction?.message ?? ''
  const warnings = job?.warnings ?? transaction?.warnings ?? []
  const pendingId = job?.transaction_id ?? transaction?.id ?? null

  const stepIcon = (index: number) => {
    const current = phase === 'applying' ? 0 : phase === 'confirming' ? 1 : 2
    if (index < current || (done && status === 'confirmed')) return <CheckCircle2 className="w-4 h-4 text-success" />
    if (index === current && !done) return <Loader2 className="w-4 h-4 animate-spin text-accent-400" />
    if (done && index === 2) return <XCircle className="w-4 h-4 text-danger" />
    return <span className="w-4 h-4 rounded-full border border-dark-600 inline-block" />
  }

  const finalText = status === 'confirmed'
    ? t('server_details.network_status_confirmed')
    : status === 'rolled_back'
      ? t('server_details.network_status_rolled_back')
      : status === 'failed'
        ? t('server_details.network_status_failed')
        : t('server_details.network_status_pending')

  return (
    <div className="mb-4 p-3 rounded-xl border border-dark-700 bg-dark-800/60 text-sm">
      <div className="flex flex-col gap-1.5">
        <div className="flex items-center gap-2 text-dark-200">{stepIcon(0)}{t('server_details.network_step_apply')}</div>
        <div className="flex items-center gap-2 text-dark-200">
          {stepIcon(1)}{t('server_details.network_step_probe')}
          {phase === 'confirming' && status === 'pending' && left !== null && (
            <span className="text-dark-500 text-xs">{t('server_details.network_deadline_in', { seconds: left })}</span>
          )}
        </div>
        <div className={`flex items-center gap-2 ${done ? (status === 'confirmed' ? 'text-success' : 'text-danger') : 'text-dark-200'}`}>
          {stepIcon(2)}{done ? finalText : t('server_details.network_step_done')}
        </div>
      </div>

      {!done && job && job.attempts > 0 && (
        <p className="mt-2 text-xs text-warning">{t('server_details.network_attempt', { n: job.attempts, error: job.last_error || '' })}</p>
      )}
      {done && message && <p className="mt-2 text-xs text-dark-400">{message}</p>}
      {warnings.length > 0 && <p className="mt-1 text-xs text-warning">{warnings.join('; ')}</p>}

      {done && status === 'confirmed' && job && job.added.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-2 text-xs">
          {job.added.map(ref => {
            const reach = job.reachability?.[ref.address]
            const tone = reach === true ? 'text-success' : reach === false ? 'text-warning' : 'text-dark-400'
            const label = reach === true
              ? t('server_details.network_reachable')
              : reach === false
                ? t('server_details.network_unreachable')
                : t('server_details.network_reachability_skipped')
            return (
              <span key={cidr(ref)} className={`inline-flex items-center gap-1 ${tone}`}>
                <span className={`w-1.5 h-1.5 rounded-full ${reach === true ? 'bg-success' : reach === false ? 'bg-warning' : 'bg-dark-500'}`} />
                <span className="font-mono text-dark-200">{cidr(ref)}</span> {label}
              </span>
            )
          })}
        </div>
      )}

      {done && job?.nic_routing_enabled === true && (
        <p className="mt-2 text-xs text-dark-400">
          {t('server_details.network_nic_routing_auto_on', { interface: job.interface })}
        </p>
      )}
      {done && job?.nic_routing_enabled === false && (
        <p className="mt-2 text-xs text-warning">
          {t('server_details.network_nic_routing_auto_failed', { error: job.nic_routing_error || '' })}
        </p>
      )}

      {job?.error_log && (
        <div className="mt-2">
          <button onClick={() => setLogOpen(v => !v)} className="btn-disclosure">
            {logOpen ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
            {t('server_details.network_error_log')}
          </button>
          {logOpen && <pre className="mt-1 p-2 rounded-lg bg-dark-900 text-2xs text-dark-300 overflow-x-auto whitespace-pre-wrap">{job.error_log}</pre>}
        </div>
      )}

      <div className="mt-3 flex justify-end gap-2">
        {!done && status === 'pending' && pendingId && canCancel && (
          <button onClick={onCancel} disabled={busy} className="btn btn-secondary text-xs py-1 px-2 disabled:opacity-50">
            {t('server_details.network_cancel_tx')}
          </button>
        )}
        {done && (
          <button onClick={onHide} className="btn-tool">{t('server_details.network_hide')}</button>
        )}
      </div>
    </div>
  )
}

function ModalShell({ title, danger, onClose, children }: {
  title: string
  danger?: boolean
  onClose: () => void
  children: React.ReactNode
}) {
  return (
    <motion.div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-sm"
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      onClick={onClose}
    >
      <motion.div
        className="bg-dark-800 rounded-2xl p-6 max-w-lg w-full mx-4 border border-dark-700"
        initial={{ scale: 0.9, opacity: 0 }}
        animate={{ scale: 1, opacity: 1 }}
        exit={{ scale: 0.9, opacity: 0 }}
        onClick={e => e.stopPropagation()}
      >
        <div className="flex items-center gap-3 mb-4">
          <div className={`p-2 rounded-xl ${danger ? 'bg-danger/20' : 'bg-accent-500/20'}`}>
            {danger ? <AlertTriangle className="w-5 h-5 text-danger" /> : <Network className="w-5 h-5 text-accent-400" />}
          </div>
          <h3 className="text-lg font-semibold text-dark-100">{title}</h3>
        </div>
        {children}
      </motion.div>
    </motion.div>
  )
}

function RollbackWarning({ seconds }: { seconds: number }) {
  const { t } = useTranslation()
  return (
    <div className="p-3 rounded-lg bg-warning/10 border border-warning/30 text-warning text-xs flex gap-2">
      <AlertTriangle className="w-4 h-4 shrink-0" />
      <span>{t('server_details.network_rollback_warning', { seconds })}</span>
    </div>
  )
}

function AddAddressesModal({
  serverId, interfaces, defaultInterface, defaultGateway, gatewaySupported, minGatewayVersion,
  linkUpSupported, minLinkUpVersion, rollbackTimeout, busy, onClose, onApply,
}: {
  serverId: number
  interfaces: NetworkInterface[]
  defaultInterface: string
  defaultGateway: Partial<Record<NetworkAddressFamily, string>>
  gatewaySupported: boolean
  minGatewayVersion: string
  linkUpSupported: boolean
  minLinkUpVersion: string
  rollbackTimeout: number
  busy: boolean
  onClose: () => void
  onApply: (iface: string, text: string, gateway: string) => Promise<string | null>
}) {
  const { t } = useTranslation()
  const [iface, setIface] = useState(defaultInterface)
  const [text, setText] = useState('')
  const [gateway, setGateway] = useState('')
  const [preview, setPreview] = useState<NetworkPreview | null>(null)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const [previewing, setPreviewing] = useState(false)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const gatewayValue = gatewaySupported ? gateway.trim() : ''

  useEffect(() => {
    if (!text.trim()) {
      setPreview(null)
      setPreviewError(null)
      return
    }
    setPreviewing(true)
    const timer = setTimeout(async () => {
      try {
        const res = await proxyApi.previewNetworkAddresses(serverId, text, gatewayValue)
        setPreview(res.data)
        setPreviewError(null)
      } catch (err) {
        setPreview(null)
        setPreviewError(errorDetail(err) || t('server_details.network_preview_error'))
      } finally {
        setPreviewing(false)
      }
    }, PREVIEW_DEBOUNCE_MS)
    return () => clearTimeout(timer)
  }, [text, gatewayValue, serverId, t])

  // Шлюз основного адреса того семейства, что в списке: его и подразумевает пустое поле
  const family: NetworkAddressFamily = preview && preview.ipv6 > 0 && preview.ipv4 === 0 ? 'ipv6' : 'ipv4'
  const mainGateway = defaultGateway[family]
  const sameAsMain = !!gatewayValue && gatewayValue.toLowerCase() === mainGateway?.toLowerCase()

  const target = interfaces.find(i => i.name === iface)
  const present = useMemo(() => new Set((target?.addresses ?? []).map(a => a.address)), [target])
  const hasDownCards = interfaces.some(i => !i.is_up)
  const alreadyPresent = preview ? preview.addresses.filter(a => present.has(a.address)).length : 0
  const willAdd = preview ? preview.count - alreadyPresent : 0

  const submit = async () => {
    setSubmitError(null)
    const error = await onApply(iface, text, gatewayValue)
    if (error) setSubmitError(error)
  }

  return (
    <ModalShell title={t('server_details.network_modal_add_title')} onClose={() => !busy && onClose()}>
      <label className="block text-xs text-dark-400 mb-1">{t('server_details.network_interface')}</label>
      <select
        value={iface}
        onChange={e => setIface(e.target.value)}
        className="w-full mb-3 px-3 py-2 rounded-lg bg-dark-900 border border-dark-700 text-dark-100 text-sm focus:outline-none focus:border-accent-500/50"
      >
        {interfaces.map(i => (
          <option key={i.name} value={i.name} disabled={!i.is_up && !linkUpSupported}>
            {i.name}{i.is_default ? ` — ${t('server_details.network_default_badge')}` : ''}{i.is_up ? '' : ` (${t('server_details.network_down_badge')})`}
          </option>
        ))}
      </select>
      {target && !target.is_up && (
        <p className="text-xs text-warning -mt-2 mb-3">{t('server_details.network_link_up_hint')}</p>
      )}
      {hasDownCards && !linkUpSupported && (
        <p className="text-xs text-dark-500 -mt-2 mb-3">{t('server_details.network_link_up_needs_node', { version: minLinkUpVersion })}</p>
      )}

      <label className="block text-xs text-dark-400 mb-1">{t('server_details.network_addresses_label')}</label>
      <textarea
        value={text}
        onChange={e => setText(e.target.value)}
        rows={5}
        placeholder={'203.0.113.10\n203.0.113.20-203.0.113.25\n203.0.113.32/29\n2001:db8::2/64'}
        className="w-full font-mono text-sm px-3 py-2 rounded-lg bg-dark-900 border border-dark-700 text-dark-100 placeholder-dark-600 focus:outline-none focus:border-accent-500/50"
      />
      <p className="text-xs text-dark-500 mt-1 mb-3">{t('server_details.network_format_hint')}</p>

      <label className="block text-xs text-dark-400 mb-1">{t('server_details.network_gateway_label')}</label>
      <input
        value={gatewaySupported ? gateway : ''}
        onChange={e => setGateway(e.target.value)}
        disabled={!gatewaySupported}
        placeholder={mainGateway
          ? t('server_details.network_gateway_placeholder', { gateway: mainGateway })
          : t('server_details.network_gateway_placeholder_unknown')}
        className="w-full font-mono text-sm px-3 py-2 rounded-lg bg-dark-900 border border-dark-700 text-dark-100 placeholder-dark-600 focus:outline-none focus:border-accent-500/50 disabled:opacity-50"
      />
      <p className="text-xs text-dark-500 mt-1 mb-3">
        {!gatewaySupported
          ? t('server_details.network_gateway_needs_node', { version: minGatewayVersion })
          : sameAsMain
            ? t('server_details.network_gateway_same_as_main')
            : t('server_details.network_gateway_hint')}
      </p>

      <div className="min-h-[1.5rem] text-xs mb-3">
        {previewing && <span className="text-dark-500 flex items-center gap-1"><Loader2 className="w-3.5 h-3.5 animate-spin" />{t('server_details.network_preview_wait')}</span>}
        {!previewing && previewError && <span className="text-danger">{previewError}</span>}
        {!previewing && preview && (
          <span className="text-dark-300">
            {t('server_details.network_preview_count', { count: willAdd, ipv4: preview.ipv4, ipv6: preview.ipv6 })}
            {gatewayValue && !sameAsMain && (
              <span className="text-dark-500"> · {t('server_details.network_preview_via', { gateway: gatewayValue })}</span>
            )}
            {alreadyPresent > 0 && <span className="text-dark-500"> · {t('server_details.network_already_present', { count: alreadyPresent })}</span>}
          </span>
        )}
      </div>

      <RollbackWarning seconds={rollbackTimeout} />

      {submitError && (
        <div className="mt-3 p-3 bg-danger/10 border border-danger/30 rounded-lg text-danger text-sm">{submitError}</div>
      )}

      <div className="flex justify-end gap-3 mt-5">
        <button className="btn btn-secondary" onClick={onClose} disabled={busy}>{t('common.cancel')}</button>
        <button
          className="btn bg-accent-600 hover:bg-accent-500 text-white flex items-center gap-2 disabled:opacity-50"
          onClick={submit}
          disabled={busy || previewing || !preview || !!previewError || willAdd === 0}
        >
          {busy && <Loader2 className="w-4 h-4 animate-spin" />}
          {t('server_details.network_apply')}
        </button>
      </div>
    </ModalShell>
  )
}

function RemoveAddressesModal({ iface, refs, hoster, rollbackTimeout, busy, onClose, onConfirm }: {
  iface: string
  refs: NetworkAddressRef[]
  // Сколько среди них адресов хостера: их нода снимает поверх конфига, а не удаляет из него
  hoster: number
  rollbackTimeout: number
  busy: boolean
  onClose: () => void
  onConfirm: () => Promise<void>
}) {
  const { t } = useTranslation()
  const single = refs.length === 1
  return (
    <ModalShell
      title={t(single ? 'server_details.network_modal_remove_title' : 'server_details.network_modal_remove_many_title')}
      danger
      onClose={() => !busy && onClose()}
    >
      <p className="text-dark-300 text-sm mb-4">
        {single
          ? t(hoster ? 'server_details.network_remove_hoster_confirm' : 'server_details.network_remove_confirm',
            { address: cidr(refs[0]), iface })
          : t(hoster ? 'server_details.network_remove_many_hoster_confirm' : 'server_details.network_remove_many_confirm',
            { count: refs.length, iface })}
      </p>
      {!single && (
        <ul className="mb-4 max-h-48 overflow-y-auto pr-1 font-mono text-xs text-dark-200 space-y-0.5">
          {refs.map(ref => <li key={cidr(ref)}>{cidr(ref)}</li>)}
        </ul>
      )}
      {hoster > 0 && <p className="text-dark-400 text-xs mb-4">{t('server_details.network_remove_hoster_note')}</p>}
      <RollbackWarning seconds={rollbackTimeout} />
      <div className="flex justify-end gap-3 mt-5">
        <button className="btn btn-secondary" onClick={onClose} disabled={busy}>{t('common.cancel')}</button>
        <button className="btn bg-danger hover:bg-danger/80 text-white flex items-center gap-2 disabled:opacity-50" onClick={onConfirm} disabled={busy}>
          {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Trash2 className="w-4 h-4" />}
          {t('server_details.network_remove')}
        </button>
      </div>
    </ModalShell>
  )
}
