import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useRememberedState } from '../hooks/useRememberedState'
import { useOpenIds } from '../hooks/useOpenIds'
import { useProfileRollout, type RolloutProgress } from '../hooks/useProfileRollout'
import { useStableHandler } from '../hooks/useStableHandler'
import { motion, AnimatePresence } from 'framer-motion'
import { toast } from 'sonner'
import {
  Flame,
  Plus,
  Trash2,
  RefreshCw,
  Loader2,
  Edit3,
  Save,
  X,
  AlertTriangle,
  Server,
  Link2,
  Unlink,
  ShieldAlert,
  ListChecks,
  History,
  CheckCircle2,
  XCircle,
  Clock,
  Copy,
  Search,
  Folder,
  FolderOpen,
  ChevronDown,
  Eye,
  EyeOff,
  Lock,
  ListPlus,
} from 'lucide-react'
import { Tooltip } from '../components/ui/Tooltip'
import { Checkbox } from '../components/ui/Checkbox'
import {
  firewallProfilesApi,
  FirewallProfile,
  FirewallProfileWithServers,
  FirewallProfileRuleData,
  FirewallRuleBulkPatch,
  FirewallSyncLogEntry,
  FirewallSyncResult,
  FirewallAvailableServer,
  FirewallProfileServerInfo,
  FirewallRuleProtocol,
  FirewallRuleAction,
  FirewallRuleDirection,
  FirewallDefaultPolicy,
  FirewallSyncStatus,
} from '../api/client'
import { FAQIcon } from '../components/FAQ'
import { writeStorage } from '../utils/storage'
import { reuseUnchanged } from '../utils/reuseUnchanged'

type TabKey = 'rules' | 'servers' | 'log'

const PROTOCOL_OPTIONS: FirewallRuleProtocol[] = ['tcp', 'udp', 'any']
const ACTION_OPTIONS: FirewallRuleAction[] = ['allow', 'deny']
const DIRECTION_OPTIONS: FirewallRuleDirection[] = ['in', 'out']
const POLICY_OPTIONS: FirewallDefaultPolicy[] = ['allow', 'deny', 'reject']

const ACTION_LABELS: Record<FirewallRuleAction, string> = {
  allow: 'разрешить',
  deny: 'запретить',
}
const DIRECTION_LABELS: Record<FirewallRuleDirection, string> = {
  in: 'входящее',
  out: 'исходящее',
}
const POLICY_LABELS: Record<FirewallDefaultPolicy, string> = {
  allow: 'разрешить',
  deny: 'запретить (deny)',
  reject: 'отклонить (reject)',
}

function computePortAllowed(
  rules: FirewallProfileRuleData[],
  defaultIn: FirewallDefaultPolicy,
  port: number,
): boolean {
  if (defaultIn === 'allow') return true
  return rules.some(r =>
    r.port === port
    && (r.protocol === 'tcp' || r.protocol === 'any')
    && r.action === 'allow'
    && r.direction === 'in',
  )
}

// Порты SSH берутся с привязанных серверов (фактический sshd с ноды → креды доставки → 22)
const sshWarning = (ports: number[]) =>
  `Нет правила allow для SSH (порт${ports.length > 1 ? 'ы' : ''} ${ports.join(', ')}) — применение профиля отрежет доступ к серверу`

// Флаги считает и бэкенд, но правки правил применяются оптимистично,
// без перезагрузки профиля — иначе предупреждения отставали бы на один шаг
function withGuardFlags(
  profile: FirewallProfileWithServers,
  rules: FirewallProfileRuleData[],
  defaultIn: FirewallDefaultPolicy,
): FirewallProfileWithServers {
  const sshBlocked = profile.ssh_ports.filter(p => !computePortAllowed(rules, defaultIn, p))
  return {
    ...profile,
    rules,
    node_port_allowed: computePortAllowed(rules, defaultIn, profile.node_api_port),
    ssh_port_allowed: sshBlocked.length === 0,
    ssh_ports_blocked: sshBlocked,
  }
}

const EMPTY_RULE: FirewallProfileRuleData = {
  port: 9100,
  protocol: 'tcp',
  action: 'allow',
  from_ip: null,
  direction: 'in',
  comment: '',
}

const inputCls =
  'w-full px-3 py-1.5 rounded-lg bg-dark-800 border border-dark-700 text-dark-100 text-sm placeholder-dark-600 focus:outline-none focus:border-accent-500/50 transition-colors'

// Потолок совпадает с MAX_BULK_RULES на бэкенде
const MAX_BULK_PORTS = 200

// «443, 8443, 10000-10010» → список портов; диапазоны разворачиваются в отдельные порты
function parsePortsList(input: string): { ports: number[]; error: string | null } {
  const tokens = input.split(/[\s,;]+/).filter(Boolean)
  if (tokens.length === 0) return { ports: [], error: 'Укажите хотя бы один порт' }
  const seen = new Set<number>()
  const ports: number[] = []
  for (const token of tokens) {
    const range = token.match(/^(\d+)[-:](\d+)$/)
    const single = token.match(/^\d+$/)
    let from: number
    let to: number
    if (range) {
      from = parseInt(range[1])
      to = parseInt(range[2])
    } else if (single) {
      from = to = parseInt(token)
    } else {
      return { ports: [], error: `Не удалось разобрать «${token}» — ожидается порт или диапазон вида 10000-10010` }
    }
    if (from < 1 || to > 65535 || from > to) {
      return { ports: [], error: `Неверный порт или диапазон «${token}»` }
    }
    for (let p = from; p <= to; p++) {
      if (seen.has(p)) continue
      seen.add(p)
      ports.push(p)
      if (ports.length > MAX_BULK_PORTS) {
        return { ports: [], error: `Не больше ${MAX_BULK_PORTS} портов за один раз` }
      }
    }
  }
  return { ports, error: null }
}

function extractErrorMessage(err: unknown, fallback: string): string {
  const e = err as { response?: { data?: { detail?: unknown } }; message?: string }
  const detail = e?.response?.data?.detail
  if (typeof detail === 'string') return detail
  if (e?.message) return e.message
  return fallback
}

function syncStatusBadge(status: FirewallSyncStatus | null) {
  const map: Record<string, { color: string; label: string; icon: React.ReactNode }> = {
    pending: {
      color: 'text-yellow-400 bg-yellow-500/10 border-yellow-500/20',
      label: 'Ожидает',
      icon: <Clock className="w-3.5 h-3.5" />,
    },
    synced: {
      color: 'text-green-400 bg-green-500/10 border-green-500/20',
      label: 'Синхронизирован',
      icon: <CheckCircle2 className="w-3.5 h-3.5" />,
    },
    failed: {
      color: 'text-red-400 bg-red-500/10 border-red-500/20',
      label: 'Ошибка',
      icon: <XCircle className="w-3.5 h-3.5" />,
    },
    rolled_back: {
      color: 'text-orange-400 bg-orange-500/10 border-orange-500/20',
      label: 'Откат',
      icon: <RefreshCw className="w-3.5 h-3.5" />,
    },
    drifted: {
      color: 'text-dark-300 bg-dark-700/40 border-dark-600/40',
      label: 'Расхождение',
      icon: <AlertTriangle className="w-3.5 h-3.5" />,
    },
    denied: {
      color: 'text-purple bg-purple/10 border-purple/20',
      label: 'Закрыто на ноде',
      icon: <Lock className="w-3.5 h-3.5" />,
    },
  }
  const s = status ? map[status] : null
  if (!s) {
    return (
      <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs border text-dark-400 bg-dark-700/30 border-dark-600/40">
        <Clock className="w-3.5 h-3.5" /> —
      </span>
    )
  }
  return (
    <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs border ${s.color}`}>
      {s.icon} {s.label}
    </span>
  )
}

function formatDateTime(value: string | null | undefined): string {
  if (!value) return '—'
  try {
    return new Date(value).toLocaleString()
  } catch {
    return value
  }
}


function RuleForm({
  initial,
  isEdit,
  saving,
  onSave,
  onCancel,
}: {
  initial: FirewallProfileRuleData
  isEdit: boolean
  saving: boolean
  onSave: (rule: FirewallProfileRuleData) => void
  onCancel: () => void
}) {
  const [form, setForm] = useState<FirewallProfileRuleData>(initial)

  const update = (patch: Partial<FirewallProfileRuleData>) => setForm(prev => ({ ...prev, ...patch }))

  const handleSubmit = () => {
    if (!form.port || form.port < 1 || form.port > 65535) {
      toast.error('Порт должен быть в диапазоне 1–65535')
      return
    }
    const normalized: FirewallProfileRuleData = {
      ...form,
      from_ip: form.from_ip && form.from_ip.trim() ? form.from_ip.trim() : null,
      comment: form.comment?.trim() ? form.comment.trim() : null,
    }
    onSave(normalized)
  }

  return (
    <motion.div
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: 'auto' }}
      exit={{ opacity: 0, height: 0 }}
      className="overflow-hidden"
    >
      <div className="p-4 bg-dark-800/50 rounded-xl border border-dark-700/50 space-y-3">
        <div className="flex items-center justify-between">
          <h4 className="text-sm font-medium text-dark-200 flex items-center gap-2">
            {isEdit ? <><Edit3 className="w-3.5 h-3.5 text-accent-400" /> Редактировать правило</> : <><Plus className="w-3.5 h-3.5 text-accent-400" /> Новое правило</>}
          </h4>
          <button onClick={onCancel} className="p-1.5 hover:bg-dark-700 rounded-lg text-dark-400 transition-colors">
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
          <div>
            <label className="block text-xs text-dark-400 mb-1">Действие</label>
            <select value={form.action} onChange={e => update({ action: e.target.value as FirewallRuleAction })} className={inputCls}>
              {ACTION_OPTIONS.map(a => <option key={a} value={a}>{ACTION_LABELS[a]}</option>)}
            </select>
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Порт</label>
            <input
              type="number"
              min={1}
              max={65535}
              value={form.port || ''}
              onChange={e => update({ port: parseInt(e.target.value) || 0 })}
              placeholder="22"
              className={inputCls}
            />
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Протокол</label>
            <select value={form.protocol} onChange={e => update({ protocol: e.target.value as FirewallRuleProtocol })} className={inputCls}>
              {PROTOCOL_OPTIONS.map(p => <option key={p} value={p}>{p}</option>)}
            </select>
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Источник (IP / CIDR)</label>
            <input
              type="text"
              value={form.from_ip ?? ''}
              onChange={e => update({ from_ip: e.target.value })}
              placeholder="любой"
              className={inputCls}
            />
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Направление</label>
            <select value={form.direction} onChange={e => update({ direction: e.target.value as FirewallRuleDirection })} className={inputCls}>
              {DIRECTION_OPTIONS.map(d => <option key={d} value={d}>{DIRECTION_LABELS[d]}</option>)}
            </select>
          </div>
          <div className="col-span-2 sm:col-span-3">
            <label className="block text-xs text-dark-400 mb-1">Комментарий</label>
            <input
              type="text"
              value={form.comment ?? ''}
              onChange={e => update({ comment: e.target.value })}
              placeholder="SSH из офиса"
              className={inputCls}
            />
          </div>
        </div>

        <div className="flex justify-end gap-2 pt-1">
          <button
            onClick={onCancel}
            className="px-3 py-1.5 rounded-lg text-xs text-dark-300 hover:text-dark-100 bg-dark-800 hover:bg-dark-700 border border-dark-700 transition-colors"
          >
            Отмена
          </button>
          <button
            onClick={handleSubmit}
            disabled={saving}
            className="px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50 flex items-center gap-1.5"
          >
            {saving && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
            {isEdit ? 'Сохранить' : 'Добавить'}
          </button>
        </div>
      </div>
    </motion.div>
  )
}


function BulkAddForm({
  saving,
  onSave,
  onCancel,
}: {
  saving: boolean
  onSave: (rules: FirewallProfileRuleData[]) => void
  onCancel: () => void
}) {
  const [portsText, setPortsText] = useState('')
  const [action, setAction] = useState<FirewallRuleAction>('allow')
  const [protocol, setProtocol] = useState<FirewallRuleProtocol>('tcp')
  const [direction, setDirection] = useState<FirewallRuleDirection>('in')
  const [fromIp, setFromIp] = useState('')
  const [comment, setComment] = useState('')

  const handleSubmit = () => {
    const { ports, error } = parsePortsList(portsText)
    if (error) {
      toast.error(error)
      return
    }
    const rules: FirewallProfileRuleData[] = ports.map(port => ({
      port,
      protocol,
      action,
      from_ip: fromIp.trim() ? fromIp.trim() : null,
      direction,
      comment: comment.trim() ? comment.trim() : null,
    }))
    onSave(rules)
  }

  return (
    <motion.div
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: 'auto' }}
      exit={{ opacity: 0, height: 0 }}
      className="overflow-hidden"
    >
      <div className="p-4 bg-dark-800/50 rounded-xl border border-dark-700/50 space-y-3">
        <div className="flex items-center justify-between">
          <h4 className="text-sm font-medium text-dark-200 flex items-center gap-2">
            <ListPlus className="w-3.5 h-3.5 text-accent-400" /> Добавить правила списком
          </h4>
          <button onClick={onCancel} className="p-1.5 hover:bg-dark-700 rounded-lg text-dark-400 transition-colors">
            <X className="w-4 h-4" />
          </button>
        </div>

        <div>
          <label className="block text-xs text-dark-400 mb-1">Порты (через запятую, диапазоны через дефис)</label>
          <input
            type="text"
            value={portsText}
            onChange={e => setPortsText(e.target.value)}
            placeholder="443, 8443, 10000-10010"
            className={inputCls}
          />
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
          <div>
            <label className="block text-xs text-dark-400 mb-1">Действие</label>
            <select value={action} onChange={e => setAction(e.target.value as FirewallRuleAction)} className={inputCls}>
              {ACTION_OPTIONS.map(a => <option key={a} value={a}>{ACTION_LABELS[a]}</option>)}
            </select>
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Протокол</label>
            <select value={protocol} onChange={e => setProtocol(e.target.value as FirewallRuleProtocol)} className={inputCls}>
              {PROTOCOL_OPTIONS.map(p => <option key={p} value={p}>{p}</option>)}
            </select>
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Направление</label>
            <select value={direction} onChange={e => setDirection(e.target.value as FirewallRuleDirection)} className={inputCls}>
              {DIRECTION_OPTIONS.map(d => <option key={d} value={d}>{DIRECTION_LABELS[d]}</option>)}
            </select>
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Источник (IP / CIDR)</label>
            <input
              type="text"
              value={fromIp}
              onChange={e => setFromIp(e.target.value)}
              placeholder="любой"
              className={inputCls}
            />
          </div>
          <div className="col-span-2">
            <label className="block text-xs text-dark-400 mb-1">Комментарий (общий для всех)</label>
            <input
              type="text"
              value={comment}
              onChange={e => setComment(e.target.value)}
              placeholder="Порты приложения"
              className={inputCls}
            />
          </div>
        </div>

        <div className="flex justify-end gap-2 pt-1">
          <button
            onClick={onCancel}
            className="px-3 py-1.5 rounded-lg text-xs text-dark-300 hover:text-dark-100 bg-dark-800 hover:bg-dark-700 border border-dark-700 transition-colors"
          >
            Отмена
          </button>
          <button
            onClick={handleSubmit}
            disabled={saving}
            className="px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50 flex items-center gap-1.5"
          >
            {saving && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
            Добавить
          </button>
        </div>
      </div>
    </motion.div>
  )
}


const KEEP = '__keep__'

function BulkEditForm({
  count,
  saving,
  onSave,
  onCancel,
}: {
  count: number
  saving: boolean
  onSave: (patch: FirewallRuleBulkPatch) => void
  onCancel: () => void
}) {
  const [action, setAction] = useState<string>(KEEP)
  const [protocol, setProtocol] = useState<string>(KEEP)
  const [direction, setDirection] = useState<string>(KEEP)
  const [fromIp, setFromIp] = useState('')
  const [comment, setComment] = useState('')

  const handleSubmit = () => {
    const patch: FirewallRuleBulkPatch = {}
    if (action !== KEEP) patch.action = action as FirewallRuleAction
    if (protocol !== KEEP) patch.protocol = protocol as FirewallRuleProtocol
    if (direction !== KEEP) patch.direction = direction as FirewallRuleDirection
    const ip = fromIp.trim()
    if (ip) patch.from_ip = ip.toLowerCase() === 'any' || ip.toLowerCase() === 'любой' ? null : ip
    if (comment.trim()) patch.comment = comment.trim()
    if (Object.keys(patch).length === 0) {
      toast.error('Не указано ни одного изменения')
      return
    }
    onSave(patch)
  }

  return (
    <motion.div
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: 'auto' }}
      exit={{ opacity: 0, height: 0 }}
      className="overflow-hidden"
    >
      <div className="p-4 bg-dark-800/50 rounded-xl border border-dark-700/50 space-y-3">
        <div className="flex items-center justify-between">
          <h4 className="text-sm font-medium text-dark-200 flex items-center gap-2">
            <Edit3 className="w-3.5 h-3.5 text-accent-400" /> Изменить выбранные правила ({count})
          </h4>
          <button onClick={onCancel} className="p-1.5 hover:bg-dark-700 rounded-lg text-dark-400 transition-colors">
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
          <div>
            <label className="block text-xs text-dark-400 mb-1">Действие</label>
            <select value={action} onChange={e => setAction(e.target.value)} className={inputCls}>
              <option value={KEEP}>— не менять —</option>
              {ACTION_OPTIONS.map(a => <option key={a} value={a}>{ACTION_LABELS[a]}</option>)}
            </select>
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Протокол</label>
            <select value={protocol} onChange={e => setProtocol(e.target.value)} className={inputCls}>
              <option value={KEEP}>— не менять —</option>
              {PROTOCOL_OPTIONS.map(p => <option key={p} value={p}>{p}</option>)}
            </select>
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Направление</label>
            <select value={direction} onChange={e => setDirection(e.target.value)} className={inputCls}>
              <option value={KEEP}>— не менять —</option>
              {DIRECTION_OPTIONS.map(d => <option key={d} value={d}>{DIRECTION_LABELS[d]}</option>)}
            </select>
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Источник (IP / CIDR)</label>
            <input
              type="text"
              value={fromIp}
              onChange={e => setFromIp(e.target.value)}
              placeholder="пусто — не менять, any — сбросить"
              className={inputCls}
            />
          </div>
          <div className="col-span-2">
            <label className="block text-xs text-dark-400 mb-1">Комментарий (пусто — не менять)</label>
            <input
              type="text"
              value={comment}
              onChange={e => setComment(e.target.value)}
              placeholder="Новый комментарий"
              className={inputCls}
            />
          </div>
        </div>

        <div className="flex justify-end gap-2 pt-1">
          <button
            onClick={onCancel}
            className="px-3 py-1.5 rounded-lg text-xs text-dark-300 hover:text-dark-100 bg-dark-800 hover:bg-dark-700 border border-dark-700 transition-colors"
          >
            Отмена
          </button>
          <button
            onClick={handleSubmit}
            disabled={saving}
            className="px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50 flex items-center gap-1.5"
          >
            {saving && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
            Применить
          </button>
        </div>
      </div>
    </motion.div>
  )
}


function CreateProfileModal({
  onClose,
  onCreated,
}: {
  onClose: () => void
  onCreated: (profile: FirewallProfile) => void
}) {
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [defaultIn, setDefaultIn] = useState<FirewallDefaultPolicy>('deny')
  const [defaultOut, setDefaultOut] = useState<FirewallDefaultPolicy>('allow')
  const [saving, setSaving] = useState(false)
  const [mouseDown, setMouseDown] = useState(false)

  const handleSubmit = async () => {
    if (!name.trim()) {
      toast.error('Имя профиля обязательно')
      return
    }
    setSaving(true)
    try {
      const res = await firewallProfilesApi.create({
        name: name.trim(),
        description: description.trim() || null,
        rules: null,
        default_incoming: defaultIn,
        default_outgoing: defaultOut,
      })
      toast.success('Профиль создан')
      onCreated(res.data)
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось создать профиль'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <motion.div
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-dark-950/80 backdrop-blur-sm"
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      onMouseDown={e => { if (e.target === e.currentTarget) setMouseDown(true) }}
      onClick={e => {
        if (e.target === e.currentTarget && mouseDown) onClose()
        setMouseDown(false)
      }}
    >
      <motion.div
        className="bg-dark-900 border border-dark-700 rounded-2xl shadow-2xl w-full max-w-lg"
        initial={{ opacity: 0, scale: 0.95, y: 20 }}
        animate={{ opacity: 1, scale: 1, y: 0 }}
        exit={{ opacity: 0, scale: 0.95, y: 20 }}
        onMouseDown={() => setMouseDown(false)}
      >
        <div className="flex items-center justify-between p-5 border-b border-dark-700">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-xl bg-accent-500/10 flex items-center justify-center">
              <Flame className="w-5 h-5 text-accent-400" />
            </div>
            <h2 className="text-lg font-semibold text-dark-100">Новый firewall профиль</h2>
          </div>
          <button onClick={onClose} className="p-2 hover:bg-dark-800 rounded-lg text-dark-400 transition-colors">
            <X className="w-5 h-5" />
          </button>
        </div>

        <div className="p-5 space-y-4">
          <div>
            <label className="block text-xs text-dark-400 mb-1">Имя</label>
            <input type="text" value={name} onChange={e => setName(e.target.value)} placeholder="prod-frontends" className={inputCls} autoFocus />
          </div>
          <div>
            <label className="block text-xs text-dark-400 mb-1">Описание</label>
            <input type="text" value={description} onChange={e => setDescription(e.target.value)} placeholder="Описание профиля" className={inputCls} />
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-xs text-dark-400 mb-1">По умолчанию: входящий</label>
              <select value={defaultIn} onChange={e => setDefaultIn(e.target.value as FirewallDefaultPolicy)} className={inputCls}>
                {POLICY_OPTIONS.map(p => <option key={p} value={p}>{POLICY_LABELS[p]}</option>)}
              </select>
            </div>
            <div>
              <label className="block text-xs text-dark-400 mb-1">По умолчанию: исходящий</label>
              <select value={defaultOut} onChange={e => setDefaultOut(e.target.value as FirewallDefaultPolicy)} className={inputCls}>
                {POLICY_OPTIONS.map(p => <option key={p} value={p}>{POLICY_LABELS[p]}</option>)}
              </select>
            </div>
          </div>
          <p className="text-xs text-dark-500">
            По умолчанию будет создано правило allow для порта API ноды (9100/tcp), чтобы панель не потеряла связь с сервером.
          </p>
        </div>

        <div className="flex items-center justify-end gap-3 p-5 border-t border-dark-700">
          <button onClick={onClose} className="px-4 py-2 rounded-lg text-sm text-dark-300 hover:text-dark-100 bg-dark-800 hover:bg-dark-700 border border-dark-700 transition-colors">
            Отмена
          </button>
          <button
            onClick={handleSubmit}
            disabled={saving}
            className="flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50"
          >
            {saving ? <Loader2 className="w-4 h-4 animate-spin" /> : <Plus className="w-4 h-4" />}
            Создать
          </button>
        </div>
      </motion.div>
    </motion.div>
  )
}


function ProfileListItem({
  profile,
  open,
  onToggle,
}: {
  profile: FirewallProfile
  open: boolean
  onToggle: (id: number) => void
}) {
  const linked = profile.linked_servers_count
  const synced = profile.synced_servers_count
  const hasUnsync = linked > 0 && synced < linked

  return (
    <motion.button
      layout
      initial={{ opacity: 0, y: 8 }}
      animate={{ opacity: 1, y: 0 }}
      exit={{ opacity: 0, y: -4 }}
      onClick={() => onToggle(profile.id)}
      className={`w-full text-left rounded-xl border transition-all duration-200 ${
        open
          ? 'bg-accent-500/10 border-accent-500/40'
          : 'bg-dark-800/60 border-dark-700/60 hover:border-dark-600'
      }`}
    >
      <div className="px-4 py-3 flex items-center justify-between gap-3 min-w-0">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <Flame className={`w-4 h-4 shrink-0 ${open ? 'text-accent-400' : 'text-dark-400'}`} />
            <span className={`text-sm font-medium truncate ${open ? 'text-dark-100' : 'text-dark-200'}`}>{profile.name}</span>
            {!profile.node_port_allowed && (
              <Tooltip label={`Нет правила allow для порта API ноды (${profile.node_api_port}/tcp)`}>
                <span className="shrink-0 text-yellow-400">
                  <ShieldAlert className="w-3.5 h-3.5" />
                </span>
              </Tooltip>
            )}
            {!profile.ssh_port_allowed && (
              <Tooltip label={sshWarning(profile.ssh_ports_blocked)}>
                <span className="shrink-0 text-red-400">
                  <ShieldAlert className="w-3.5 h-3.5" />
                </span>
              </Tooltip>
            )}
          </div>
          {profile.description && (
            <div className="text-xs text-dark-500 truncate mt-0.5">{profile.description}</div>
          )}
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <span className="inline-flex items-center gap-1 text-xs text-dark-400">
            <Server className="w-3.5 h-3.5" /> {synced}/{linked}
          </span>
          {hasUnsync && (
            <Tooltip label="Есть несинхронизированные серверы">
              <span className="w-2 h-2 rounded-full bg-yellow-400" />
            </Tooltip>
          )}
        </div>
      </div>
    </motion.button>
  )
}


function ProfileHeader({
  profile,
  saving,
  rollout,
  forceSync,
  onForceChange,
  onSyncAll,
  onClone,
  onDelete,
  onSave,
  onClose,
}: {
  profile: FirewallProfileWithServers
  saving: boolean
  rollout: RolloutProgress | null
  forceSync: boolean
  onForceChange: (v: boolean) => void
  onSyncAll: () => void
  onClone: () => void
  onDelete: () => void
  onSave: (patch: { name?: string; description?: string | null }) => Promise<void>
  onClose: () => void
}) {
  const [editing, setEditing] = useState(false)
  const [name, setName] = useState(profile.name)
  const [description, setDescription] = useState(profile.description ?? '')

  useEffect(() => {
    setName(profile.name)
    setDescription(profile.description ?? '')
  }, [profile.id, profile.name, profile.description])

  const handleSave = async () => {
    const trimmedName = name.trim()
    if (!trimmedName) {
      toast.error('Имя не может быть пустым')
      return
    }
    await onSave({ name: trimmedName, description: description.trim() || null })
    setEditing(false)
  }

  if (editing) {
    return (
      <div className="space-y-3">
        <input value={name} onChange={e => setName(e.target.value)} placeholder="Имя" className={inputCls} />
        <input value={description} onChange={e => setDescription(e.target.value)} placeholder="Описание" className={inputCls} />
        <div className="flex justify-end gap-2">
          <button
            onClick={() => { setEditing(false); setName(profile.name); setDescription(profile.description ?? '') }}
            className="px-3 py-1.5 rounded-lg text-xs text-dark-300 hover:text-dark-100 bg-dark-800 hover:bg-dark-700 border border-dark-700 transition-colors"
          >
            Отмена
          </button>
          <button
            onClick={handleSave}
            disabled={saving}
            className="px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50 flex items-center gap-1.5"
          >
            {saving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
            Сохранить
          </button>
        </div>
      </div>
    )
  }

  return (
    <div className="flex items-start justify-between gap-4 flex-wrap">
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <h2 className="text-xl font-bold text-dark-100 truncate">{profile.name}</h2>
          <Tooltip label="Редактировать">
            <button
              onClick={() => setEditing(true)}
              className="p-1.5 rounded-lg text-dark-400 hover:text-dark-200 hover:bg-dark-800 transition-colors"
            >
              <Edit3 className="w-4 h-4" />
            </button>
          </Tooltip>
        </div>
        <p className="text-sm text-dark-400 mt-1">{profile.description || 'Без описания'}</p>
      </div>
      <div className="flex items-center gap-2 flex-wrap">
        <Tooltip
          label="Применять профиль, даже если в правилах нет allow для порта API ноды (9100/tcp). Сохраняется в профиле и действует на любую раскатку — по кнопке и автоматическую: после правки правил, привязки сервера, возвращения сервера в сеть. Опасно — можно потерять связь с сервером. Включайте только когда default_incoming = allow или вы точно знаете, что 9100 разрешён иным способом."
          maxWidth={340}
        >
        <label
          className={`flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs cursor-pointer transition-colors ${
            forceSync
              ? 'text-orange-300 bg-orange-500/10 border border-orange-500/30 hover:border-orange-500/50'
              : 'text-dark-300 bg-dark-800/50 border border-dark-700/50 hover:border-dark-600'
          }`}
        >
          <Checkbox checked={forceSync} onChange={e => onForceChange(e.target.checked)} tone="warning" />
          {forceSync && <AlertTriangle className="w-3.5 h-3.5" />}
          Принудительно
        </label>
        </Tooltip>
        <Tooltip label="Раскатать профиль на все привязанные серверы">
          <button
            onClick={onSyncAll}
            disabled={rollout !== null || profile.servers.length === 0}
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50"
          >
            {rollout ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
            Синхронизировать все
            {rollout?.total != null && <span className="tabular-nums">{rollout.done}/{rollout.total}</span>}
          </button>
        </Tooltip>
        <Tooltip label="Создать копию профиля со всеми правилами">
          <button
            onClick={onClone}
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-dark-300 hover:text-dark-100 bg-dark-800/50 hover:bg-dark-700/50 border border-dark-700/50 transition-colors"
          >
            <Copy className="w-3.5 h-3.5" /> Клонировать
          </button>
        </Tooltip>
        <button
          onClick={onDelete}
          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-red-400 hover:text-red-300 bg-red-500/10 hover:bg-red-500/20 border border-red-500/20 transition-colors"
        >
          <Trash2 className="w-3.5 h-3.5" /> Удалить
        </button>
        <Tooltip label="Закрыть">
          <button
            onClick={onClose}
            className="p-1.5 rounded-lg text-dark-400 hover:text-dark-200 hover:bg-dark-800 transition-colors"
          >
            <X className="w-4 h-4" />
          </button>
        </Tooltip>
      </div>
    </div>
  )
}


function RulesTab({
  profile,
  rules,
  defaultIn,
  defaultOut,
  onDefaultChange,
  onAddRule,
  onUpdateRule,
  onDeleteRule,
  onBulkAdd,
  onBulkUpdate,
  onBulkDelete,
}: {
  profile: FirewallProfileWithServers
  rules: FirewallProfileRuleData[]
  defaultIn: FirewallDefaultPolicy
  defaultOut: FirewallDefaultPolicy
  onDefaultChange: (patch: { default_incoming?: FirewallDefaultPolicy; default_outgoing?: FirewallDefaultPolicy }) => void
  onAddRule: (rule: FirewallProfileRuleData) => Promise<void>
  onUpdateRule: (index: number, rule: FirewallProfileRuleData) => Promise<void>
  onDeleteRule: (index: number) => Promise<void>
  onBulkAdd: (rules: FirewallProfileRuleData[]) => Promise<void>
  onBulkUpdate: (indexes: number[], patch: FirewallRuleBulkPatch) => Promise<void>
  onBulkDelete: (indexes: number[]) => Promise<void>
}) {
  const [showForm, setShowForm] = useState(false)
  const [showBulkForm, setShowBulkForm] = useState(false)
  const [showBulkEdit, setShowBulkEdit] = useState(false)
  const [editingIndex, setEditingIndex] = useState<number | null>(null)
  const [saving, setSaving] = useState(false)
  const [selected, setSelected] = useState<Set<number>>(new Set())

  // Индексы выбранных правил после изменения списка теряют смысл.
  // На сам массив завязываться нельзя — автообновление каждые 3 секунды
  // пересоздаёт его и сбрасывало бы выбор
  useEffect(() => {
    setSelected(prev => (prev.size ? new Set() : prev))
  }, [rules.length])

  const toggleSelected = (index: number) => {
    setSelected(prev => {
      const next = new Set(prev)
      if (next.has(index)) next.delete(index)
      else next.add(index)
      return next
    })
  }

  const allSelected = rules.length > 0 && selected.size === rules.length
  const toggleSelectAll = () => {
    setSelected(allSelected ? new Set() : new Set(rules.map((_, i) => i)))
  }

  const selectedIndexes = useMemo(
    () => [...selected].filter(i => i < rules.length),
    [selected, rules.length]
  )

  const handleAdd = async (rule: FirewallProfileRuleData) => {
    setSaving(true)
    try {
      await onAddRule(rule)
      setShowForm(false)
    } finally {
      setSaving(false)
    }
  }

  const handleUpdate = async (rule: FirewallProfileRuleData) => {
    if (editingIndex === null) return
    setSaving(true)
    try {
      await onUpdateRule(editingIndex, rule)
      setEditingIndex(null)
    } finally {
      setSaving(false)
    }
  }

  const handleBulkAdd = async (newRules: FirewallProfileRuleData[]) => {
    setSaving(true)
    try {
      await onBulkAdd(newRules)
      setShowBulkForm(false)
    } finally {
      setSaving(false)
    }
  }

  const handleBulkEdit = async (patch: FirewallRuleBulkPatch) => {
    if (selectedIndexes.length === 0) return
    setSaving(true)
    try {
      await onBulkUpdate(selectedIndexes, patch)
      setShowBulkEdit(false)
      setSelected(new Set())
    } finally {
      setSaving(false)
    }
  }

  const handleBulkDelete = async () => {
    if (selectedIndexes.length === 0) return
    if (!confirm(`Удалить выбранные правила (${selectedIndexes.length})?`)) return
    setSaving(true)
    try {
      await onBulkDelete(selectedIndexes)
      setSelected(new Set())
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="space-y-4">
      {!profile.ssh_port_allowed && (
        <div className="flex items-start gap-3 p-3 rounded-xl bg-red-500/10 border border-red-500/30 text-red-300">
          <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" />
          <div className="text-sm">
            Нет правила allow для SSH ({profile.ssh_ports_blocked.map(p => `${p}/tcp`).join(', ')}). Применение сбрасывает ufw и включает запрет входящих — доступ к серверу пропадёт, и вернуть его можно будет только через консоль хостера.
            {(() => {
              const affected = profile.servers.filter(s => profile.ssh_ports_blocked.includes(s.ssh_port))
              if (affected.length === 0) return ' Порт определяется по привязанным серверам; без них проверка идёт по 22.'
              return ` Затронуты: ${affected.map(s => `${s.server_name} (${s.ssh_port})`).join(', ')}. Порт определяется по фактическому порту sshd сервера.`
            })()}
          </div>
        </div>
      )}

      {!profile.node_port_allowed && (
        <div className="flex items-start gap-3 p-3 rounded-xl bg-yellow-500/10 border border-yellow-500/30 text-yellow-300">
          <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" />
          <div className="text-sm">
            Нет правила allow для порта API ноды ({profile.node_api_port}/tcp) — под таким профилем панель дойдёт до сервера только по белому списку «Блокировки IP». Список доставляется на ноду перед профилем; проверьте, что в нём есть адрес панели (у сервера за прокси — адрес прокси), либо добавьте правило. Без правила профиль применяется только с галочкой «Принудительно».
          </div>
        </div>
      )}

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <div>
          <label className="block text-xs text-dark-400 mb-1">По умолчанию: входящий</label>
          <select
            value={defaultIn}
            onChange={e => onDefaultChange({ default_incoming: e.target.value as FirewallDefaultPolicy })}
            className={inputCls}
          >
            {POLICY_OPTIONS.map(p => <option key={p} value={p}>{POLICY_LABELS[p]}</option>)}
          </select>
        </div>
        <div>
          <label className="block text-xs text-dark-400 mb-1">По умолчанию: исходящий</label>
          <select
            value={defaultOut}
            onChange={e => onDefaultChange({ default_outgoing: e.target.value as FirewallDefaultPolicy })}
            className={inputCls}
          >
            {POLICY_OPTIONS.map(p => <option key={p} value={p}>{POLICY_LABELS[p]}</option>)}
          </select>
        </div>
      </div>

      <div className="flex items-center justify-between gap-2 flex-wrap">
        <h3 className="text-sm font-medium text-dark-200">Правила ({rules.length})</h3>
        {!showForm && !showBulkForm && editingIndex === null && (
          <div className="flex items-center gap-2">
            <button
              onClick={() => { setShowBulkForm(true); setShowBulkEdit(false) }}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium text-accent-400 bg-accent-500/10 hover:bg-accent-500/20 transition-colors"
            >
              <ListPlus className="w-3.5 h-3.5" /> Добавить списком
            </button>
            <button
              onClick={() => setShowForm(true)}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors"
            >
              <Plus className="w-3.5 h-3.5" /> Добавить правило
            </button>
          </div>
        )}
      </div>

      <AnimatePresence>
        {showForm && (
          <RuleForm
            initial={EMPTY_RULE}
            isEdit={false}
            saving={saving}
            onSave={handleAdd}
            onCancel={() => setShowForm(false)}
          />
        )}
        {showBulkForm && (
          <BulkAddForm
            saving={saving}
            onSave={handleBulkAdd}
            onCancel={() => setShowBulkForm(false)}
          />
        )}
        {showBulkEdit && selectedIndexes.length > 0 && (
          <BulkEditForm
            count={selectedIndexes.length}
            saving={saving}
            onSave={handleBulkEdit}
            onCancel={() => setShowBulkEdit(false)}
          />
        )}
      </AnimatePresence>

      {selectedIndexes.length > 0 && (
        <div className="flex items-center justify-between gap-2 px-3 py-2 rounded-lg bg-accent-500/10 border border-accent-500/30">
          <span className="text-xs text-accent-300">Выбрано правил: {selectedIndexes.length}</span>
          <div className="flex items-center gap-2">
            <button
              onClick={() => { setShowBulkEdit(true); setShowForm(false); setShowBulkForm(false) }}
              disabled={saving}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-dark-200 hover:text-dark-100 bg-dark-800/60 hover:bg-dark-700/60 border border-dark-700 transition-colors disabled:opacity-50"
            >
              <Edit3 className="w-3.5 h-3.5" /> Изменить
            </button>
            <button
              onClick={handleBulkDelete}
              disabled={saving}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-red-400 hover:text-red-300 bg-red-500/10 hover:bg-red-500/20 transition-colors disabled:opacity-50"
            >
              {saving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Trash2 className="w-3.5 h-3.5" />} Удалить
            </button>
          </div>
        </div>
      )}

      {rules.length === 0 ? (
        <div className="text-center text-dark-500 text-sm py-6 bg-dark-900/30 rounded-lg border border-dark-800/50">
          Нет правил
        </div>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-dark-800/50">
          <table className="w-full text-sm">
            <thead className="bg-dark-900/40 text-dark-400 text-xs">
              <tr>
                <th className="px-3 py-2 w-8">
                  <Tooltip label="Выбрать все">
                    <Checkbox
                      checked={allSelected}
                      indeterminate={!allSelected && selectedIndexes.length > 0}
                      onChange={toggleSelectAll}
                    />
                  </Tooltip>
                </th>
                <th className="text-left px-3 py-2 font-medium">Действие</th>
                <th className="text-left px-3 py-2 font-medium">Порт</th>
                <th className="text-left px-3 py-2 font-medium">Протокол</th>
                <th className="text-left px-3 py-2 font-medium">Источник</th>
                <th className="text-left px-3 py-2 font-medium">Напр.</th>
                <th className="text-left px-3 py-2 font-medium">Комментарий</th>
                <th className="text-right px-3 py-2 font-medium">Действия</th>
              </tr>
            </thead>
            <tbody>
              {rules.map((rule, index) => {
                const actionColor = rule.action === 'allow' ? 'text-green-400' : 'text-red-400'
                return (
                  <Fragment key={index}>
                    <tr className="border-t border-dark-800/40 hover:bg-dark-800/30 transition-colors">
                      <td className="px-3 py-2 w-8">
                        <Checkbox
                          checked={selected.has(index)}
                          onChange={() => toggleSelected(index)}
                        />
                      </td>
                      <td className={`px-3 py-2 font-medium ${actionColor}`}>{ACTION_LABELS[rule.action]}</td>
                      <td className="px-3 py-2 font-mono text-dark-200">{rule.port}</td>
                      <td className="px-3 py-2 text-dark-300">{rule.protocol}</td>
                      <td className="px-3 py-2 text-dark-300 font-mono">{rule.from_ip || 'любой'}</td>
                      <td className="px-3 py-2 text-dark-300">{DIRECTION_LABELS[rule.direction]}</td>
                      <td className="px-3 py-2 text-dark-400 truncate max-w-xs">{rule.comment || '—'}</td>
                      <td className="px-3 py-2">
                        <div className="flex items-center justify-end gap-1">
                          <Tooltip label="Редактировать">
                            <button
                              onClick={() => { setEditingIndex(index); setShowForm(false) }}
                              className="p-1.5 rounded-lg text-dark-400 hover:text-dark-200 hover:bg-dark-700/50 transition-colors"
                            >
                              <Edit3 className="w-4 h-4" />
                            </button>
                          </Tooltip>
                          <Tooltip label="Удалить">
                            <button
                              onClick={() => {
                                if (confirm('Удалить правило?')) void onDeleteRule(index)
                              }}
                              className="p-1.5 rounded-lg text-dark-400 hover:text-red-400 hover:bg-red-500/10 transition-colors"
                            >
                              <Trash2 className="w-4 h-4" />
                            </button>
                          </Tooltip>
                        </div>
                      </td>
                    </tr>
                    {editingIndex === index && (
                      <tr>
                        <td colSpan={8} className="px-3 py-2 bg-dark-900/40">
                          <RuleForm
                            initial={rule}
                            isEdit={true}
                            saving={saving}
                            onSave={handleUpdate}
                            onCancel={() => setEditingIndex(null)}
                          />
                        </td>
                      </tr>
                    )}
                  </Fragment>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}


function toggleInSet(setter: React.Dispatch<React.SetStateAction<Set<number>>>, id: number) {
  setter(prev => {
    const next = new Set(prev)
    if (next.has(id)) next.delete(id)
    else next.add(id)
    return next
  })
}

// Строки серверов — memo с общими для всех строк обработчиками: опрос профиля и клик по
// одной галочке перерисовывают только строки, у которых что-то изменилось, а не весь список
const LinkedServerRow = memo(function LinkedServerRow({
  server,
  selected,
  syncing,
  forceSync,
  onToggleSelect,
  onSyncOne,
  onUnlink,
}: {
  server: FirewallProfileServerInfo
  selected: boolean
  syncing: boolean
  forceSync: boolean
  onToggleSelect: (serverId: number) => void
  onSyncOne: (serverId: number) => void
  onUnlink: (serverId: number) => void
}) {
  return (
    <div className="flex items-center justify-between px-3 py-2 rounded-lg bg-dark-900/30 border border-dark-800/50">
      <div className="flex items-center gap-3 min-w-0">
        <Checkbox checked={selected} onChange={() => onToggleSelect(server.server_id)} />
        <Server className="w-4 h-4 text-dark-400 shrink-0" />
        <div className="min-w-0">
          <div className="text-sm text-dark-200 truncate">{server.server_name}</div>
          <div className="text-xs text-dark-500 truncate">{server.server_url}</div>
        </div>
        {syncStatusBadge(server.sync_status)}
      </div>
      <div className="flex items-center gap-1 shrink-0">
        <span className="hidden sm:inline text-xs text-dark-500 mr-2">
          {server.last_sync_at ? `Синхр: ${formatDateTime(server.last_sync_at)}` : 'Не синхронизирован'}
        </span>
        <Tooltip label={forceSync ? 'Принудительная синхронизация' : 'Синхронизировать'}>
          <button
            onClick={() => onSyncOne(server.server_id)}
            disabled={syncing}
            className="p-1.5 rounded-lg text-dark-400 hover:text-accent-400 hover:bg-accent-500/10 transition-colors disabled:opacity-50"
          >
            {syncing ? <Loader2 className="w-4 h-4 animate-spin" /> : <RefreshCw className="w-4 h-4" />}
          </button>
        </Tooltip>
        <Tooltip label="Отвязать">
          <button
            onClick={() => {
              if (confirm(`Отвязать ${server.server_name}? Правила на ноде НЕ откатываются.`)) onUnlink(server.server_id)
            }}
            className="p-1.5 rounded-lg text-dark-400 hover:text-red-400 hover:bg-red-500/10 transition-colors"
          >
            <Unlink className="w-4 h-4" />
          </button>
        </Tooltip>
      </div>
    </div>
  )
})

const CandidateServerRow = memo(function CandidateServerRow({
  server,
  selected,
  onToggleSelect,
  onLink,
}: {
  server: FirewallAvailableServer
  selected: boolean
  onToggleSelect: (serverId: number) => void
  onLink: (serverId: number) => void
}) {
  return (
    <div className="flex items-center justify-between px-3 py-2 rounded-lg bg-dark-900/30 border border-dark-800/50">
      <div className="flex items-center gap-3 min-w-0">
        <Checkbox checked={selected} onChange={() => onToggleSelect(server.id)} />
        <Server className="w-4 h-4 text-dark-400 shrink-0" />
        <div className="min-w-0">
          <div className="text-sm text-dark-200 truncate">{server.name}</div>
          <div className="text-xs text-dark-500 truncate">{server.url}</div>
        </div>
        {server.active_profile_id && (
          <span className="text-xs text-yellow-400/80 shrink-0">Уже в другом профиле</span>
        )}
      </div>
      <button
        onClick={() => onLink(server.id)}
        className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-accent-400 hover:text-accent-300 bg-accent-500/10 hover:bg-accent-500/20 transition-colors"
      >
        <Link2 className="w-3.5 h-3.5" /> Привязать
      </button>
    </div>
  )
})


function ServersTab({
  profile,
  availableServers,
  syncingServerId,
  forceSync,
  bulkBusy,
  rolloutRunning,
  onSyncOne,
  onUnlink,
  onLink,
  onBulkLink,
  onBulkUnlink,
  onSyncSelected,
}: {
  profile: FirewallProfileWithServers
  availableServers: FirewallAvailableServer[]
  syncingServerId: number | null
  forceSync: boolean
  bulkBusy: boolean
  rolloutRunning: boolean
  onSyncOne: (serverId: number) => void
  onUnlink: (serverId: number) => void
  onLink: (serverId: number) => void
  onBulkLink: (serverIds: number[]) => Promise<void>
  onBulkUnlink: (serverIds: number[]) => Promise<void>
  onSyncSelected: (serverIds: number[]) => Promise<void>
}) {
  const [searchQuery, setSearchQuery] = useState('')
  const [showBusy, setShowBusy] = useState(false)
  const [selectedLinked, setSelectedLinked] = useState<Set<number>>(new Set())
  const [selectedCandidates, setSelectedCandidates] = useState<Set<number>>(new Set())
  const [expandedFolders, setExpandedFolders] = useState<Set<string>>(() => {
    try {
      const raw = localStorage.getItem('fw_add_expanded_folders')
      return raw ? new Set(JSON.parse(raw)) : new Set()
    } catch { return new Set() }
  })

  const toggleCollapsed = (folder: string) => {
    setExpandedFolders(prev => {
      const next = new Set(prev)
      if (next.has(folder)) next.delete(folder)
      else next.add(folder)
      writeStorage('fw_add_expanded_folders', JSON.stringify([...next]))
      return next
    })
  }

  const linkedIds = useMemo(() => new Set(profile.servers.map(s => s.server_id)), [profile.servers])

  const base = useMemo(
    () => availableServers.filter(s => !linkedIds.has(s.id)),
    [availableServers, linkedIds]
  )
  const hiddenBusy = useMemo(() => base.filter(s => s.active_profile_id != null).length, [base])
  const visibleCandidates = useMemo(
    () => (showBusy ? base : base.filter(s => s.active_profile_id == null)),
    [base, showBusy]
  )

  const grouped = useMemo(() => {
    const folders = new Map<string, FirewallAvailableServer[]>()
    const noFolder: FirewallAvailableServer[] = []
    for (const s of visibleCandidates) {
      if (s.folder) {
        if (!folders.has(s.folder)) folders.set(s.folder, [])
        folders.get(s.folder)!.push(s)
      } else {
        noFolder.push(s)
      }
    }
    return { folders, noFolder }
  }, [visibleCandidates])

  const sortedFolderNames = useMemo(() => {
    const allNames = [...grouped.folders.keys()]
    try {
      const saved: string[] = JSON.parse(localStorage.getItem('dashboard_folder_order') || '[]')
      const ordered = saved.filter(f => allNames.includes(f))
      const rest = allNames.filter(f => !saved.includes(f)).sort()
      return [...ordered, ...rest]
    } catch {
      return allNames.sort()
    }
  }, [grouped.folders])

  const matchesQuery = (name: string, url: string, q: string) =>
    name.toLowerCase().includes(q) || url.toLowerCase().includes(q)

  const filteredGroups = useMemo(() => {
    const q = searchQuery.toLowerCase().trim()
    if (!q) return grouped
    const folders = new Map<string, FirewallAvailableServer[]>()
    for (const [name, svrs] of grouped.folders) {
      const matched = svrs.filter(s => matchesQuery(s.name, s.url, q))
      if (matched.length > 0) folders.set(name, matched)
    }
    const noFolder = grouped.noFolder.filter(s => matchesQuery(s.name, s.url, q))
    return { folders, noFolder }
  }, [searchQuery, grouped])

  const filteredLinked = useMemo(() => {
    const q = searchQuery.toLowerCase().trim()
    if (!q) return profile.servers
    return profile.servers.filter(s => matchesQuery(s.server_name, s.server_url, q))
  }, [searchQuery, profile.servers])

  // Профиль автообновляется каждые 3 секунды — выбор храним по id серверов,
  // а перед действием отфильтровываем то, что успело исчезнуть из списка
  const selectedLinkedIds = useMemo(
    () => [...selectedLinked].filter(id => linkedIds.has(id)),
    [selectedLinked, linkedIds]
  )
  const visibleCandidateIds = useMemo(
    () => new Set(visibleCandidates.map(s => s.id)),
    [visibleCandidates]
  )
  const selectedCandidateIds = useMemo(
    () => [...selectedCandidates].filter(id => visibleCandidateIds.has(id)),
    [selectedCandidates, visibleCandidateIds]
  )

  const toggleLinked = useCallback((serverId: number) => toggleInSet(setSelectedLinked, serverId), [])
  const toggleCandidate = useCallback((serverId: number) => toggleInSet(setSelectedCandidates, serverId), [])
  const syncOne = useStableHandler(onSyncOne)
  const unlink = useStableHandler(onUnlink)
  const link = useStableHandler(onLink)

  const allLinkedSelected =
    filteredLinked.length > 0 && filteredLinked.every(s => selectedLinked.has(s.server_id))
  const toggleAllLinked = () => {
    setSelectedLinked(allLinkedSelected ? new Set() : new Set(filteredLinked.map(s => s.server_id)))
  }

  const handleBulkLink = async () => {
    if (selectedCandidateIds.length === 0) return
    await onBulkLink(selectedCandidateIds)
    setSelectedCandidates(new Set())
  }

  const handleBulkUnlink = async () => {
    if (selectedLinkedIds.length === 0) return
    if (!confirm(`Отвязать серверы (${selectedLinkedIds.length})? Правила на нодах НЕ откатываются.`)) return
    await onBulkUnlink(selectedLinkedIds)
    setSelectedLinked(new Set())
  }

  const handleSyncSelectedClick = async () => {
    if (selectedLinkedIds.length === 0) return
    await onSyncSelected(selectedLinkedIds)
    setSelectedLinked(new Set())
  }

  const syncSelectedBusy = bulkBusy || rolloutRunning
  const searching = searchQuery.trim().length > 0
  const hasFolders = grouped.folders.size > 0
  const noCandidates = filteredGroups.folders.size === 0 && filteredGroups.noFolder.length === 0
  const emptyCandidatesMsg = searching
    ? 'Ничего не найдено'
    : base.length === 0
      ? 'Все доступные серверы уже привязаны'
      : hiddenBusy > 0
        ? 'Свободных серверов нет — включите «Показать занятые»'
        : 'Все доступные серверы уже привязаны'

  const renderCandidate = (srv: FirewallAvailableServer) => (
    <CandidateServerRow
      key={srv.id}
      server={srv}
      selected={selectedCandidates.has(srv.id)}
      onToggleSelect={toggleCandidate}
      onLink={link}
    />
  )

  const renderCandidateGroup = (
    key: string,
    label: string,
    servers: FirewallAvailableServer[],
    isFolder: boolean,
  ) => {
    const isCollapsed = !searching && !expandedFolders.has(key)
    const icon = isFolder
      ? (isCollapsed
          ? <Folder className="w-4 h-4 text-accent-400 shrink-0" />
          : <FolderOpen className="w-4 h-4 text-accent-400 shrink-0" />)
      : <Server className="w-4 h-4 text-dark-400 shrink-0" />
    const allInGroupSelected = servers.every(s => selectedCandidates.has(s.id))
    const toggleGroupSelected = () => {
      setSelectedCandidates(prev => {
        const next = new Set(prev)
        for (const s of servers) {
          if (allInGroupSelected) next.delete(s.id)
          else next.add(s.id)
        }
        return next
      })
    }
    return (
      <div key={key} className="mb-1">
        <div
          className="flex items-center gap-2 p-2 rounded-lg hover:bg-dark-800/50 transition-colors cursor-pointer"
          onClick={() => toggleCollapsed(key)}
        >
          <Tooltip label="Выбрать всю группу">
            <Checkbox
              checked={allInGroupSelected}
              indeterminate={!allInGroupSelected && servers.some(s => selectedCandidates.has(s.id))}
              onChange={toggleGroupSelected}
              onClick={e => e.stopPropagation()}
            />
          </Tooltip>
          {icon}
          <span className={`font-medium text-sm truncate ${isFolder ? 'text-dark-200' : 'text-dark-400'}`}>{label}</span>
          <span className="text-xs text-dark-500 ml-auto shrink-0">{servers.length}</span>
          <motion.div animate={{ rotate: isCollapsed ? -90 : 0 }} transition={{ duration: 0.15 }}>
            <ChevronDown className="w-3.5 h-3.5 text-dark-500" />
          </motion.div>
        </div>
        <AnimatePresence initial={false}>
          {!isCollapsed && (
            <motion.div
              initial={{ height: 0, opacity: 0 }}
              animate={{ height: 'auto', opacity: 1 }}
              exit={{ height: 0, opacity: 0 }}
              transition={{ duration: 0.15 }}
              className="overflow-hidden"
            >
              <div className="pl-4 space-y-1.5 pt-1.5">
                {servers.map(renderCandidate)}
              </div>
            </motion.div>
          )}
        </AnimatePresence>
      </div>
    )
  }

  return (
    <div className="space-y-5">
      <div className="relative">
        <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-dark-500 pointer-events-none" />
        <input
          type="text"
          value={searchQuery}
          onChange={e => setSearchQuery(e.target.value)}
          placeholder="Поиск по имени или адресу…"
          className="w-full pl-9 pr-3 py-2 rounded-lg bg-dark-900/50 border border-dark-800 text-sm text-dark-200 placeholder-dark-500 focus:outline-none focus:border-accent-500/50 transition-colors"
        />
      </div>

      <div>
        <div className="flex items-center justify-between gap-2 mb-3 flex-wrap">
          <div className="flex items-center gap-2.5">
            {filteredLinked.length > 0 && (
              <Tooltip label="Выбрать все">
                <Checkbox
                  checked={allLinkedSelected}
                  indeterminate={!allLinkedSelected && selectedLinkedIds.length > 0}
                  onChange={toggleAllLinked}
                />
              </Tooltip>
            )}
            <h3 className="text-sm font-medium text-dark-200">
              Привязанные серверы ({searching ? `${filteredLinked.length}/${profile.servers.length}` : profile.servers.length})
            </h3>
          </div>
          {selectedLinkedIds.length > 0 && (
            <div className="flex items-center gap-2">
              <button
                onClick={handleSyncSelectedClick}
                disabled={syncSelectedBusy}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-accent-400 hover:text-accent-300 bg-accent-500/10 hover:bg-accent-500/20 transition-colors disabled:opacity-50"
              >
                {syncSelectedBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
                Синхронизировать выбранные ({selectedLinkedIds.length})
              </button>
              <button
                onClick={handleBulkUnlink}
                disabled={bulkBusy}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-red-400 hover:text-red-300 bg-red-500/10 hover:bg-red-500/20 transition-colors disabled:opacity-50"
              >
                <Unlink className="w-3.5 h-3.5" /> Отвязать ({selectedLinkedIds.length})
              </button>
            </div>
          )}
        </div>
        {profile.servers.length === 0 ? (
          <div className="text-center text-dark-500 text-sm py-6 bg-dark-900/30 rounded-lg border border-dark-800/50">
            Нет привязанных серверов
          </div>
        ) : filteredLinked.length === 0 ? (
          <div className="text-center text-dark-500 text-sm py-6 bg-dark-900/30 rounded-lg border border-dark-800/50">
            Ничего не найдено
          </div>
        ) : (
          <div className="space-y-1.5">
            {filteredLinked.map(srv => (
              <LinkedServerRow
                key={srv.server_id}
                server={srv}
                selected={selectedLinked.has(srv.server_id)}
                syncing={syncingServerId === srv.server_id}
                forceSync={forceSync}
                onToggleSelect={toggleLinked}
                onSyncOne={syncOne}
                onUnlink={unlink}
              />
            ))}
          </div>
        )}
      </div>

      <div>
        <div className="flex items-center justify-between gap-2 mb-3 flex-wrap">
          <h3 className="text-sm font-medium text-dark-200">Добавить серверы</h3>
          {selectedCandidateIds.length > 0 && (
            <button
              onClick={handleBulkLink}
              disabled={bulkBusy}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-50"
            >
              {bulkBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Link2 className="w-3.5 h-3.5" />}
              Привязать выбранные ({selectedCandidateIds.length})
            </button>
          )}
          {hiddenBusy > 0 && (
            <Tooltip label="Серверы, привязанные к другим профилям">
              <button
                onClick={() => setShowBusy(v => !v)}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs whitespace-nowrap border transition-colors ${
                  showBusy
                    ? 'text-accent-400 bg-accent-500/10 border-accent-500/30'
                    : 'text-dark-400 bg-dark-900/40 border-dark-800 hover:text-dark-200'
                }`}
              >
                {showBusy ? <EyeOff className="w-3.5 h-3.5" /> : <Eye className="w-3.5 h-3.5" />}
                {showBusy ? 'Скрыть занятые' : `Показать занятые (${hiddenBusy})`}
              </button>
            </Tooltip>
          )}
        </div>
        {noCandidates ? (
          <div className="text-center text-dark-500 text-sm py-6 bg-dark-900/30 rounded-lg border border-dark-800/50">
            {emptyCandidatesMsg}
          </div>
        ) : hasFolders ? (
          <div className="space-y-1">
            {sortedFolderNames
              .filter(name => filteredGroups.folders.has(name))
              .map(name => renderCandidateGroup(name, name, filteredGroups.folders.get(name)!, true))}
            {filteredGroups.noFolder.length > 0 &&
              renderCandidateGroup('__no_folder__', 'Без папки', filteredGroups.noFolder, false)}
          </div>
        ) : (
          <div className="space-y-1.5">
            {filteredGroups.noFolder.map(renderCandidate)}
          </div>
        )}
      </div>
    </div>
  )
}


function LogTab({
  log,
  loading,
  onRefresh,
}: {
  log: FirewallSyncLogEntry[]
  loading: boolean
  onRefresh: () => void
}) {
  const statusColor = (status: string): string => {
    const lower = status.toLowerCase()
    if (lower === 'success' || lower === 'synced') return 'text-green-400'
    if (lower === 'failed' || lower === 'error') return 'text-red-400'
    if (lower === 'rolled_back') return 'text-orange-400'
    return 'text-yellow-400'
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-medium text-dark-200">История синхронизаций</h3>
        <button
          onClick={onRefresh}
          disabled={loading}
          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-dark-300 hover:text-dark-100 bg-dark-800/50 hover:bg-dark-700/50 border border-dark-700/50 transition-colors disabled:opacity-50"
        >
          {loading ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
          Обновить
        </button>
      </div>
      {log.length === 0 ? (
        <div className="text-center text-dark-500 text-sm py-6 bg-dark-900/30 rounded-lg border border-dark-800/50">
          {loading ? 'Загрузка...' : 'История пуста'}
        </div>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-dark-800/50">
          <table className="w-full text-sm">
            <thead className="bg-dark-900/40 text-dark-400 text-xs">
              <tr>
                <th className="text-left px-3 py-2 font-medium">Сервер</th>
                <th className="text-left px-3 py-2 font-medium">Статус</th>
                <th className="text-left px-3 py-2 font-medium">Сообщение</th>
                <th className="text-left px-3 py-2 font-medium">Время</th>
              </tr>
            </thead>
            <tbody>
              {log.map(entry => (
                <tr key={entry.id} className="border-t border-dark-800/40 hover:bg-dark-800/30 transition-colors">
                  <td className="px-3 py-2 text-dark-200">{entry.server_name}</td>
                  <td className={`px-3 py-2 font-medium ${statusColor(entry.status)}`}>{entry.status}</td>
                  <td className="px-3 py-2 text-dark-400 break-words max-w-md">{entry.message || '—'}</td>
                  <td className="px-3 py-2 text-dark-500 whitespace-nowrap">{formatDateTime(entry.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}


function ProfileDetail({
  profileId,
  onProfileDeleted,
  onProfileChanged,
  onProfileCloned,
  onClose,
}: {
  profileId: number
  onProfileDeleted: () => void
  onProfileChanged: () => void
  onProfileCloned: (clone: FirewallProfile) => void
  onClose: () => void
}) {
  const [profile, setProfile] = useState<FirewallProfileWithServers | null>(null)
  const [loading, setLoading] = useState(true)
  const [tab, setTab] = useRememberedState<TabKey>('firewall-profiles.detail-tab', 'rules')
  const [availableServers, setAvailableServers] = useState<FirewallAvailableServer[]>([])
  const [log, setLog] = useState<FirewallSyncLogEntry[]>([])
  const [logLoading, setLogLoading] = useState(false)
  const [savingHeader, setSavingHeader] = useState(false)
  const [syncingServerId, setSyncingServerId] = useState<number | null>(null)
  const [bulkBusy, setBulkBusy] = useState(false)

  const fetchProfile = useCallback(async () => {
    try {
      const res = await firewallProfilesApi.get(profileId)
      setProfile(prev => reuseUnchanged(prev, res.data))
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось загрузить профиль'))
    } finally {
      setLoading(false)
    }
  }, [profileId])

  const refreshProfileSilent = useCallback(async () => {
    try {
      const res = await firewallProfilesApi.get(profileId)
      setProfile(prev => reuseUnchanged(prev, res.data))
    } catch { /* silent */ }
  }, [profileId])

  const fetchAvailableServers = useCallback(async () => {
    try {
      const res = await firewallProfilesApi.getAvailableServers()
      setAvailableServers(res.data)
    } catch {
      // silent
    }
  }, [])

  const fetchLog = useCallback(async () => {
    setLogLoading(true)
    try {
      const res = await firewallProfilesApi.getLog(profileId)
      setLog(res.data)
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось загрузить лог'))
    } finally {
      setLogLoading(false)
    }
  }, [profileId])

  useEffect(() => {
    setLoading(true)
    setTab('rules')
    fetchProfile()
    fetchAvailableServers()
  }, [profileId, fetchProfile, fetchAvailableServers])

  // Автообновление статусов серверов и счётчиков sync каждые 3 секунды
  // (пропускаем, когда вкладка скрыта — не долбим бэкенд в фоне)
  useEffect(() => {
    const id = setInterval(() => { if (!document.hidden) refreshProfileSilent() }, 3000)
    return () => clearInterval(id)
  }, [refreshProfileSilent])

  useEffect(() => {
    if (tab === 'log') fetchLog()
  }, [tab, fetchLog])

  // Автообновление лога пока активен таб «История»
  useEffect(() => {
    if (tab !== 'log') return
    const id = setInterval(() => {
      firewallProfilesApi.getLog(profileId)
        .then(res => setLog(res.data))
        .catch(() => { /* silent */ })
    }, 3000)
    return () => clearInterval(id)
  }, [tab, profileId])

  const handleHeaderSave = async (patch: { name?: string; description?: string | null }) => {
    setSavingHeader(true)
    try {
      await firewallProfilesApi.update(profileId, patch)
      toast.success('Профиль обновлён')
      await fetchProfile()
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось обновить'))
    } finally {
      setSavingHeader(false)
    }
  }

  const handleDelete = async () => {
    if (!profile) return
    if (!confirm(`Удалить профиль "${profile.name}"? Серверы будут отвязаны, правила на нодах останутся.`)) return
    try {
      await firewallProfilesApi.delete(profileId)
      toast.success('Профиль удалён')
      onProfileDeleted()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось удалить'))
    }
  }

  const handleClone = async () => {
    if (!profile) return
    const suggested = `${profile.name} (копия)`
    const name = prompt('Имя нового профиля:', suggested)
    if (name === null) return
    try {
      const res = await firewallProfilesApi.clone(profileId, name.trim() || undefined)
      toast.success(`Создан профиль "${res.data.name}"`)
      onProfileCloned(res.data)
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось клонировать'))
    }
  }

  // Профиль без SSH-правила отрезает доступ необратимо, и ошибки при этом не
  // происходит — ufw честно применяет то, что ему дали. Единственная точка,
  // где это ещё можно остановить, — здесь
  const confirmSshLockout = (target: string): boolean => {
    if (!profile || profile.ssh_port_allowed) return true
    const ports = profile.ssh_ports_blocked.map(p => `${p}/tcp`).join(', ')
    const risk = profile.servers.length > 0
      ? `На ${profile.ssh_ports_blocked.length > 1 ? 'этих портах' : 'этом порту'} слушает SSH привязанных серверов — после применения ${target} останется доступен только через консоль хостера.`
      : `Если SSH слушает этот порт, после применения ${target} останется доступен только через консоль хостера.`
    return confirm(
      `${sshWarning(profile.ssh_ports_blocked)}.\n\nПрофиль "${profile.name}" не разрешает входящие на ${ports}. ${risk}\n\nПродолжить?`
    )
  }

  const reportSyncResults = (results: FirewallSyncResult[]) => {
    const ok = results.filter(r => r.success).length
    // Офлайн-сервер не сбой: профиль встал в очередь и раскатается сам при его возвращении
    const queued = results.filter(r => r.queued).length
    const fail = results.length - ok - queued
    const queuedNote = queued > 0 ? `, ${queued} отложено (офлайн)` : ''
    if (fail === 0) toast.success(`Синхронизация успешна: ${ok}/${results.length}${queuedNote}`)
    else toast.warning(`Синхронизация: ${ok} успешно, ${fail} с ошибками${queuedNote}`)
  }

  const { rollout, start: startRollout } = useProfileRollout(profileId, {
    fetchState: firewallProfilesApi.syncState,
    onCompleted: reportSyncResults,
    onFinished: async () => {
      await fetchProfile()
      onProfileChanged()
    },
    failedText: 'Синхронизация не удалась',
    lostText: 'Итог синхронизации неизвестен — похоже, панель перезапускалась. Проверьте статусы серверов',
  })

  const handleSyncAll = async () => {
    if (!confirmSshLockout('все привязанные серверы')) return
    await startRollout(() => firewallProfilesApi.syncAll(profileId))
  }

  const handleSyncSelected = async (serverIds: number[]) => {
    if (!confirmSshLockout(`выбранные серверы (${serverIds.length})`)) return
    await startRollout(() => firewallProfilesApi.syncSelected(profileId, serverIds))
  }

  const handleSyncOne = async (serverId: number) => {
    const target = profile?.servers.find(s => s.server_id === serverId)?.server_name ?? 'сервер'
    if (!confirmSshLockout(target)) return
    setSyncingServerId(serverId)
    try {
      const res = await firewallProfilesApi.syncOne(profileId, serverId)
      if (res.data.success) toast.success(`${res.data.server_name}: ${res.data.message}`)
      else if (res.data.queued) toast.warning(`${res.data.server_name}: ${res.data.message}`)
      else toast.error(`${res.data.server_name}: ${res.data.message}`)
      await fetchProfile()
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Синхронизация не удалась'))
    } finally {
      setSyncingServerId(null)
    }
  }

  const handleLink = async (serverId: number) => {
    try {
      await firewallProfilesApi.linkServer(profileId, serverId)
      toast.success('Сервер привязан')
      await Promise.all([fetchProfile(), fetchAvailableServers()])
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось привязать'))
    }
  }

  const handleUnlink = async (serverId: number) => {
    try {
      await firewallProfilesApi.unlinkServer(profileId, serverId)
      toast.success('Сервер отвязан')
      await Promise.all([fetchProfile(), fetchAvailableServers()])
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось отвязать'))
    }
  }

  const handleBulkLink = async (serverIds: number[]) => {
    setBulkBusy(true)
    try {
      const res = await firewallProfilesApi.linkServersBulk(profileId, serverIds)
      toast.success(`Привязано серверов: ${res.data.linked}`)
      await Promise.all([fetchProfile(), fetchAvailableServers()])
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось привязать'))
    } finally {
      setBulkBusy(false)
    }
  }

  const handleBulkUnlink = async (serverIds: number[]) => {
    setBulkBusy(true)
    try {
      const res = await firewallProfilesApi.unlinkServersBulk(profileId, serverIds)
      toast.success(`Отвязано серверов: ${res.data.unlinked}`)
      await Promise.all([fetchProfile(), fetchAvailableServers()])
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось отвязать'))
    } finally {
      setBulkBusy(false)
    }
  }

  const handleDefaultChange = async (patch: { default_incoming?: FirewallDefaultPolicy; default_outgoing?: FirewallDefaultPolicy }) => {
    if (!profile) return
    const patched: FirewallProfileWithServers = { ...profile, ...patch }
    setProfile(withGuardFlags(patched, patched.rules, patched.default_incoming))
    try {
      await firewallProfilesApi.update(profileId, patch)
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось обновить'))
      await fetchProfile()
    }
  }

  // Хранится в профиле: раскатки после правки правил, привязки сервера и из очереди
  // идут без этой страницы и взять галочку могут только оттуда
  const handleForceChange = async (force_apply: boolean) => {
    if (!profile) return
    setProfile({ ...profile, force_apply })
    try {
      await firewallProfilesApi.update(profileId, { force_apply })
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось обновить'))
      await fetchProfile()
    }
  }

  const handleAddRule = async (rule: FirewallProfileRuleData) => {
    try {
      const res = await firewallProfilesApi.addRule(profileId, rule)
      toast.success('Правило добавлено')
      setProfile(prev => prev ? withGuardFlags(prev, res.data.rules, prev.default_incoming) : prev)
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось добавить правило'))
    }
  }

  const handleUpdateRule = async (index: number, rule: FirewallProfileRuleData) => {
    try {
      const res = await firewallProfilesApi.updateRule(profileId, index, rule)
      toast.success('Правило обновлено')
      setProfile(prev => prev ? withGuardFlags(prev, res.data.rules, prev.default_incoming) : prev)
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось обновить правило'))
    }
  }

  const handleDeleteRule = async (index: number) => {
    try {
      const res = await firewallProfilesApi.deleteRule(profileId, index)
      toast.success('Правило удалено')
      setProfile(prev => prev ? withGuardFlags(prev, res.data.rules, prev.default_incoming) : prev)
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось удалить правило'))
    }
  }

  const handleBulkAddRules = async (rules: FirewallProfileRuleData[]) => {
    try {
      const res = await firewallProfilesApi.addRulesBulk(profileId, rules)
      const { added, skipped } = res.data
      if (added === 0) toast.warning('Все эти правила уже есть в профиле')
      else if (skipped > 0) toast.success(`Добавлено правил: ${added}, пропущено дубликатов: ${skipped}`)
      else toast.success(`Добавлено правил: ${added}`)
      setProfile(prev => prev ? withGuardFlags(prev, res.data.rules, prev.default_incoming) : prev)
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось добавить правила'))
    }
  }

  const handleBulkUpdateRules = async (indexes: number[], patch: FirewallRuleBulkPatch) => {
    try {
      const res = await firewallProfilesApi.updateRulesBulk(profileId, indexes, patch)
      toast.success(`Изменено правил: ${indexes.length}`)
      setProfile(prev => prev ? withGuardFlags(prev, res.data.rules, prev.default_incoming) : prev)
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось изменить правила'))
    }
  }

  const handleBulkDeleteRules = async (indexes: number[]) => {
    try {
      const res = await firewallProfilesApi.deleteRulesBulk(profileId, indexes)
      toast.success(`Удалено правил: ${indexes.length}`)
      setProfile(prev => prev ? withGuardFlags(prev, res.data.rules, prev.default_incoming) : prev)
      onProfileChanged()
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Не удалось удалить правила'))
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center py-16">
        <Loader2 className="w-6 h-6 text-accent-400 animate-spin" />
      </div>
    )
  }
  if (!profile) {
    return <div className="text-center text-dark-500 py-12">Профиль не найден</div>
  }

  const tabs: { key: TabKey; label: string; icon: React.ReactNode }[] = [
    { key: 'rules', label: `Правила (${profile.rules.length})`, icon: <ListChecks className="w-3.5 h-3.5" /> },
    { key: 'servers', label: `Серверы (${profile.servers.length})`, icon: <Server className="w-3.5 h-3.5" /> },
    { key: 'log', label: 'История', icon: <History className="w-3.5 h-3.5" /> },
  ]

  return (
    <div className="space-y-5">
      <ProfileHeader
        profile={profile}
        saving={savingHeader}
        rollout={rollout}
        forceSync={profile.force_apply}
        onForceChange={handleForceChange}
        onSyncAll={handleSyncAll}
        onClone={handleClone}
        onDelete={handleDelete}
        onSave={handleHeaderSave}
        onClose={onClose}
      />

      <div className="flex items-center gap-1 border-b border-dark-700/60">
        {tabs.map(t => (
          <button
            key={t.key}
            onClick={() => setTab(t.key)}
            className={`flex items-center gap-1.5 px-4 py-2 text-sm border-b-2 transition-colors -mb-px ${
              tab === t.key
                ? 'text-accent-400 border-accent-400'
                : 'text-dark-400 border-transparent hover:text-dark-200'
            }`}
          >
            {t.icon} {t.label}
          </button>
        ))}
      </div>

      {tab === 'rules' && (
        <RulesTab
          profile={profile}
          rules={profile.rules}
          defaultIn={profile.default_incoming}
          defaultOut={profile.default_outgoing}
          onDefaultChange={handleDefaultChange}
          onAddRule={handleAddRule}
          onUpdateRule={handleUpdateRule}
          onDeleteRule={handleDeleteRule}
          onBulkAdd={handleBulkAddRules}
          onBulkUpdate={handleBulkUpdateRules}
          onBulkDelete={handleBulkDeleteRules}
        />
      )}
      {tab === 'servers' && (
        <ServersTab
          profile={profile}
          availableServers={availableServers}
          syncingServerId={syncingServerId}
          forceSync={profile.force_apply}
          bulkBusy={bulkBusy}
          rolloutRunning={rollout !== null}
          onSyncOne={handleSyncOne}
          onUnlink={handleUnlink}
          onLink={handleLink}
          onBulkLink={handleBulkLink}
          onBulkUnlink={handleBulkUnlink}
          onSyncSelected={handleSyncSelected}
        />
      )}
      {tab === 'log' && (
        <LogTab log={log} loading={logLoading} onRefresh={fetchLog} />
      )}
    </div>
  )
}


export default function FirewallProfiles() {
  const [profiles, setProfiles] = useState<FirewallProfile[]>([])
  const [loading, setLoading] = useState(true)
  const { openIds, setOpenIds, open: openProfile, close: closeProfile, toggle: toggleProfile } = useOpenIds<number>('firewall-profiles.open')
  const [showCreate, setShowCreate] = useState(false)
  const initialLoadDone = useRef(false)

  const fetchProfiles = useCallback(async () => {
    try {
      const res = await firewallProfilesApi.list()
      setProfiles(prev => reuseUnchanged(prev, res.data))
      // На первом заходе справа сразу виден первый профиль, а не пустая заглушка
      if (!initialLoadDone.current && res.data.length > 0) {
        setOpenIds(prev => (prev.length > 0 ? prev : [res.data[0].id]))
      }
    } catch (err) {
      if (!initialLoadDone.current) toast.error(extractErrorMessage(err, 'Не удалось загрузить профили'))
    } finally {
      if (!initialLoadDone.current) {
        initialLoadDone.current = true
        setLoading(false)
      }
    }
  }, [setOpenIds])

  useEffect(() => {
    fetchProfiles()
  }, [fetchProfiles])

  // Автообновление списка профилей (счётчики synced/linked) каждые 3 секунды
  // (пропускаем, когда вкладка скрыта — не долбим бэкенд в фоне)
  useEffect(() => {
    const id = setInterval(() => { if (!document.hidden) fetchProfiles() }, 3000)
    return () => clearInterval(id)
  }, [fetchProfiles])

  const handleCreated = (profile: FirewallProfile) => {
    setShowCreate(false)
    setProfiles(prev => [...prev, profile])
    openProfile(profile.id)
  }

  const handleDeleted = async (id: number) => {
    closeProfile(id)
    await fetchProfiles()
  }

  const handleCloned = async (clone: FirewallProfile) => {
    await fetchProfiles()
    openProfile(clone.id)
  }

  // Запомненный с прошлого захода профиль мог быть удалён — открываем только живые
  const openProfileIds = openIds.filter(id => profiles.some(p => p.id === id))

  return (
    <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-6">
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-xl bg-gradient-to-br from-accent-500/20 to-accent-600/20 flex items-center justify-center border border-accent-500/20">
            <Flame className="w-5 h-5 text-accent-400" />
          </div>
          <div>
            <h1 className="text-2xl font-bold text-dark-100 flex items-center gap-2">
              Firewall профили
              <FAQIcon screen="PAGE_FIREWALL_PROFILES" />
            </h1>
            <p className="text-sm text-dark-400">Централизованное управление правилами фаервола на нодах</p>
          </div>
        </div>
        <button
          onClick={() => setShowCreate(true)}
          className="flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors"
        >
          <Plus className="w-4 h-4" /> Создать профиль
        </button>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-[320px_1fr] gap-6">
        <div className="space-y-2">
          {loading ? (
            <div className="flex items-center justify-center py-12">
              <Loader2 className="w-6 h-6 text-accent-400 animate-spin" />
            </div>
          ) : profiles.length === 0 ? (
            <div className="text-center text-dark-500 text-sm py-8 bg-dark-900/30 rounded-xl border border-dark-800/50">
              Профилей пока нет.
              <br />Создайте первый через кнопку «Создать профиль».
            </div>
          ) : (
            <AnimatePresence>
              {profiles.map(p => (
                <ProfileListItem
                  key={p.id}
                  profile={p}
                  open={openIds.includes(p.id)}
                  onToggle={toggleProfile}
                />
              ))}
            </AnimatePresence>
          )}
        </div>

        <div className="space-y-6">
          {openProfileIds.length === 0 ? (
            <div className="card">
              <div className="flex flex-col items-center justify-center py-16 text-dark-500">
                <Flame className="w-10 h-10 mb-3 text-dark-500" />
                <p className="text-sm">Выберите профиль слева</p>
              </div>
            </div>
          ) : openProfileIds.map(id => (
            <div key={id} className="card">
              <ProfileDetail
                profileId={id}
                onProfileDeleted={() => handleDeleted(id)}
                onProfileChanged={fetchProfiles}
                onProfileCloned={handleCloned}
                onClose={() => closeProfile(id)}
              />
            </div>
          ))}
        </div>
      </div>

      <AnimatePresence>
        {showCreate && (
          <CreateProfileModal onClose={() => setShowCreate(false)} onCreated={handleCreated} />
        )}
      </AnimatePresence>
    </motion.div>
  )
}
