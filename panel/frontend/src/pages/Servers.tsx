import { memo, useState, useEffect, useMemo, useRef, useCallback, FormEvent, type MouseEvent, type ReactNode } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { DndContext, DragOverlay } from '@dnd-kit/core'
import { SortableContext, rectSortingStrategy, verticalListSortingStrategy, useSortable } from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import {
  Plus,
  Trash2,
  Server as ServerIcon,
  CheckCircle2,
  XCircle,
  Loader2,
  ExternalLink,
  Edit2,
  X,
  Link as LinkIcon,
  AlertTriangle,
  Power,
  Copy,
  Check,
  Globe,
  Zap,
  ShieldCheck,
  ShieldAlert,
  Search,
  Rocket,
  Terminal,
  PlusCircle,
  Lock,
  Activity,
  FolderPlus,
  Folder,
  GripVertical,
} from 'lucide-react'
import { useNavigate, useParams } from 'react-router-dom'
import { useServersStore, type ServerWithMetrics } from '../stores/serversStore'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { isAxiosError } from 'axios'
import {
  serversApi,
  systemApi,
  DeployJobStatus,
  RemnawaveCertProfile,
  haproxyProfilesApi,
  firewallProfilesApi,
  dnatProfilesApi,
  remnawaveNginxApi,
  wildcardSSLApi,
  HAProxyConfigProfile,
  FirewallProfile,
  DnatProfile,
  RemnawaveNginxProfile,
  WildcardCertificate,
  WildcardReloadCmdPreset,
} from '../api/client'
import InfraTree from '../components/Infra/InfraTree'
import { Tooltip } from '../components/ui/Tooltip'
import { Checkbox } from '../components/ui/Checkbox'
import { CopyableIp } from '../components/ui/CopyableIp'
import { extractHost } from '../utils/format'
import { describeAllowedDomains, nodeIsRestricted } from '../utils/nodeCapabilities'
import { FAQIcon } from '../components/FAQ'
import MigrationBanner from '../components/MigrationBanner'
import DeployTargetFields, {
  DEPLOY_DEFAULTS,
  NGINX_DOMAIN_PLACEHOLDER,
  ROOT_PASSWORD_MIN_LENGTH,
  type DeployFormData,
} from '../components/servers/DeployTargetFields'
import ExtraServerCard, { type ExtraTarget, type DeployStatus } from '../components/servers/ExtraServerCard'
import InstallKeysPanel from '../components/servers/InstallKeysPanel'
import ManualInstallBlock from '../components/servers/ManualInstallBlock'
import ReserveLinkField from '../components/servers/ReserveLinkField'
import { FolderStatusCounts } from '../components/Dashboard/FolderStats'
import {
  LAZY_CARDS_MIN_SERVERS,
  LazySlot,
  useSlotPlaceholder,
  type CardPlaceholder,
} from '../components/Dashboard/LazyServerCard'
import { SortableFolder, UnfolderDropZone, FolderDragPreview } from '../components/folders/SortableFolder'
import { FolderDialogs } from '../components/folders/FolderDialogs'
import { FolderChips, type FolderOption } from '../components/folders/FolderChips'
import { useFolderBoard, FOLDER_SORTABLE_PREFIX } from '../hooks/useFolderBoard'
import { useCollapsedFolders } from '../hooks/useCollapsedFolders'
import { writeStorage } from '../utils/storage'
import { collectFolders, groupByFolder } from '../utils/folders'
import { matchesServerSearch } from '../utils/serverSearch'
import { cleanInstallLogLine } from '../utils/installLog'
import { isValidProxyInput } from '../utils/proxy'
import { isValidLinkAddresses, MAX_LINK_ADDRESSES } from '../utils/reserveLink'

interface ServerFormData {
  name: string
  host: string
  port: string
  proxy: string
  reserveLink: string
  folder: string | null
}

const EMPTY_SERVER_FORM: ServerFormData = { name: '', host: '', port: '9100', proxy: '', reserveLink: '', folder: null }

const makeExtraTarget = (seed: DeployFormData, folder: string | null): ExtraTarget => ({
  id: typeof crypto !== 'undefined' && 'randomUUID' in crypto
    ? crypto.randomUUID()
    : `t-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
  name: '',
  host: '',
  port: '9100',
  proxy: '',
  folder,
  deploy: { ...seed, enabled: true },
  status: 'idle',
  log: [],
  error: null,
})

const parseServerUrl = (url: string): { host: string; port: string } => {
  const match = url.match(/^https?:\/\/([^:/]+):?(\d+)?/)
  return {
    host: match?.[1] || '',
    port: match?.[2] || '9100'
  }
}

const buildServerUrl = (host: string, port: string): string => {
  return `https://${host}:${port || '9100'}`
}

// Установка идёт в фоне на бэке — после успеха показываем результат и убираем
const AUTO_HIDE_MS = 6000

// Команда полуавтоматической установки пересобирается на бэке при каждом изменении
// опций — пауза, чтобы не дёргать API на каждый символ в поле
const MANUAL_COMMAND_DEBOUNCE_MS = 400

// Установка идёт на бэке, браузер только опрашивает статус и подтягивает новые
// строки лога по смещению — обрыв сети у клиента ничего не прерывает
const DEPLOY_POLL_INTERVAL_MS = 2000

const sleep = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms))

type DeployJobOutcome =
  | { finished: true; ok: boolean; error: string | null; serverId: number | null }
  // Ушли на логин — статус в интерфейсе не трогаем
  | { finished: false }

// Незавершённые задачи установки храним в localStorage, чтобы переподключить
// их лог после перезагрузки страницы (SSH держит бэкенд, фон не прерывается)
const DEPLOY_JOBS_KEY = 'deploy_active_jobs_v1'

interface StoredDeployJob {
  jobId: string
  kind: 'primary' | 'extra'
  extraId?: string
  name: string
  host: string
  port: string
}

const readStoredJobs = (): StoredDeployJob[] => {
  try {
    const raw = localStorage.getItem(DEPLOY_JOBS_KEY)
    return raw ? (JSON.parse(raw) as StoredDeployJob[]) : []
  } catch {
    return []
  }
}

const writeStoredJobs = (jobs: StoredDeployJob[]) => {
  writeStorage(DEPLOY_JOBS_KEY, JSON.stringify(jobs))
}

const storeJob = (job: StoredDeployJob) => {
  const jobs = readStoredJobs().filter(j => j.jobId !== job.jobId)
  jobs.push(job)
  writeStoredJobs(jobs)
}

const removeStoredJob = (jobId: string) => {
  writeStoredJobs(readStoredJobs().filter(j => j.jobId !== jobId))
}

const COLLAPSED_FOLDERS_KEY = 'servers_collapsed_folders'
const SERVER_GRID_CLASS = 'grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3'
const NO_SERVERS: ServerWithMetrics[] = []
const NO_IDS: number[] = []

// Высота заглушки, пока первые карточки не измерены: шапка с иконкой 40px, строка
// статуса с кнопками 30px, отступы и рамки
const SERVER_CARD_HEIGHT_ESTIMATE = 137
const SERVER_CARD_LAYOUT_KEY = 'servers'

// Дерево инфраструктуры от поиска не зависит — без memo оно перерисовывалось бы на каждый символ
const InfraTreeMemo = memo(InfraTree)

// Кнопки, ссылки и копируемый IP внутри карточки делают своё — выделение только от клика по свободному месту
const CARD_CONTROLS_SELECTOR = 'button, a, input, [role="button"]'

interface ServerDragHandle {
  attributes: ReturnType<typeof useSortable>['attributes']
  listeners: ReturnType<typeof useSortable>['listeners']
}

/** Действия карточки. Объект один на все карточки и не меняется от рендера к рендеру страницы */
interface ServerCardActions {
  toggleSelected: (serverId: number) => void
  openDashboard: (serverId: number) => void
  toggleMonitoring: (serverId: number, isActive: boolean) => void
  test: (serverId: number) => void
  edit: (server: ServerWithMetrics) => void
  cancelEdit: () => void
  armDelete: (serverId: number) => void
  confirmDelete: (serverId: number) => void
}

interface ServerListCardProps {
  server: ServerWithMetrics
  isEditing: boolean
  isSelected: boolean
  isTesting: boolean
  /** Первый клик по удалению уже был — следующий удалит сервер */
  isDeleteArmed: boolean
  testResult?: { status: string; message?: string }
  actions: ServerCardActions
  dragHandle?: ServerDragHandle
}

function cardBorderClass(server: ServerWithMetrics, isEditing: boolean, isSelected: boolean) {
  if (isEditing) return 'rounded-b-none border-b-0 border-accent-500/30'
  if (isSelected) return 'border-accent-500/60 ring-1 ring-accent-500/30'
  return server.is_active ? 'hover:border-dark-700' : 'border-dark-700/50'
}

const ServerListCard = memo(function ServerListCard({
  server, isEditing, isSelected, isTesting, isDeleteArmed, testResult, actions, dragHandle,
}: ServerListCardProps) {
  const { t } = useTranslation()

  const handleCardClick = (event: MouseEvent) => {
    if ((event.target as HTMLElement).closest(CARD_CONTROLS_SELECTOR)) return
    actions.toggleSelected(server.id)
  }

  return (
    <div
      onClick={handleCardClick}
      className={`card group transition-all overflow-visible flex flex-col cursor-pointer ${
        server.is_active ? '' : 'opacity-60'
      } ${cardBorderClass(server, isEditing, isSelected)}`}
    >
      {/* Шапка: иконка + имя + URL */}
      <div className="flex items-center gap-3">
        <button
          type="button"
          {...dragHandle?.attributes}
          {...dragHandle?.listeners}
          className="p-1.5 -ml-2 -mr-1 text-dark-500 hover:text-dark-400 cursor-grab active:cursor-grabbing rounded touch-none flex-shrink-0"
        >
          <GripVertical className="w-4 h-4" />
        </button>
        <div
          className={`w-10 h-10 rounded-xl flex items-center justify-center border flex-shrink-0 transition-colors ${
            server.is_active
              ? 'bg-gradient-to-br from-dark-700 to-dark-800 border-dark-700/50 group-hover:border-accent-500/30'
              : 'bg-dark-800/50 border-dark-700/30'
          }`}
        >
          <ServerIcon className={`w-4 h-4 ${server.is_active ? 'text-accent-500' : 'text-dark-500'}`} />
        </div>
        <div className="min-w-0 flex-1">
          <h3 className="font-semibold text-dark-100 flex items-center gap-2 truncate">
            <button
              type="button"
              onClick={() => actions.openDashboard(server.id)}
              title={t('servers.open_dashboard')}
              className="truncate text-left hover:text-accent-400 transition-colors"
            >
              {server.name}
            </button>
            <span
              className={`w-2 h-2 rounded-full flex-shrink-0 ${
                !server.is_active
                  ? 'bg-dark-500'
                  : server.status === 'online'
                    ? 'bg-success'
                    : server.status === 'loading'
                      ? 'bg-dark-400 animate-pulse'
                      : 'bg-danger'
              }`}
            />
            {nodeIsRestricted(server) && (
              <Tooltip
                maxWidth={320}
                label={
                  <span>
                    {t('node_caps.badge_tooltip_title')}
                    <br />
                    {t('node_caps.allowed', { allowed: describeAllowedDomains(server, t) })}
                    <br />
                    {t('node_caps.where')}
                  </span>
                }
              >
                <span className="flex items-center gap-1 px-1.5 py-0.5 rounded-md bg-purple/10 text-purple text-2xs font-medium flex-shrink-0">
                  <Lock className="w-3.5 h-3.5" />
                  {t('servers.restricted_badge')}
                </span>
              </Tooltip>
            )}
            {server.uses_shared_cert ? (
              <Tooltip label={t('servers.shared_cert_tooltip')}>
                <ShieldCheck className="w-3.5 h-3.5 text-success flex-shrink-0" />
              </Tooltip>
            ) : server.auth_kind === 'dedicated' ? (
              <Tooltip label={t('servers.dedicated_cert_tooltip')}>
                <ShieldCheck className="w-3.5 h-3.5 text-accent-400 flex-shrink-0" />
              </Tooltip>
            ) : (
              <Tooltip label={t('servers.needs_migration_tooltip')}>
                <span className="flex items-center gap-1 px-1.5 py-0.5 rounded-md bg-warning/10 text-warning text-2xs font-medium flex-shrink-0">
                  <ShieldAlert className="w-3.5 h-3.5" />
                  {server.auth_kind === 'legacy'
                    ? t('servers.legacy_badge')
                    : t('servers.old_key_badge')}
                </span>
              </Tooltip>
            )}
          </h3>
          <p className="text-xs text-dark-500 flex items-center gap-1.5 min-w-0">
            <CopyableIp value={extractHost(server.url)} display={server.url} className="truncate" />
            <a
              href={server.url}
              target="_blank"
              rel="noopener noreferrer"
              className="hover:text-accent-400 transition-colors flex-shrink-0"
              onClick={(e) => e.stopPropagation()}
            >
              <ExternalLink className="w-3.5 h-3.5" />
            </a>
          </p>
        </div>
      </div>

      {/* Статус + кнопки действий */}
      <div className="flex items-center justify-between mt-3 pt-3 border-t border-dark-700/30 gap-2">
        <div className="flex-1 min-w-0">
          <AnimatePresence mode="wait">
            {testResult ? (
              <motion.div
                key="test-result"
                className={`flex items-center gap-1.5 text-xs px-2 py-1 rounded-lg w-fit ${
                  testResult.status === 'online'
                    ? 'text-success bg-success/10'
                    : 'text-danger bg-danger/10'
                }`}
                initial={{ opacity: 0, scale: 0.8 }}
                animate={{ opacity: 1, scale: 1 }}
                exit={{ opacity: 0, scale: 0.8 }}
              >
                {testResult.status === 'online' ? (
                  <CheckCircle2 className="w-3.5 h-3.5" />
                ) : (
                  <XCircle className="w-3.5 h-3.5" />
                )}
                <span className="truncate max-w-[140px]">
                  {testResult.status === 'online'
                    ? t('common.connected')
                    : testResult.message || t('common.failed')}
                </span>
              </motion.div>
            ) : !server.is_active ? (
              <motion.span
                key="disabled"
                className="px-2 py-0.5 text-xs font-medium bg-dark-700/50 text-dark-400 rounded-full"
                initial={{ opacity: 0 }}
                animate={{ opacity: 1 }}
              >
                {t('servers.disabled')}
              </motion.span>
            ) : server.status === 'online' ? (
              <motion.span
                key="online"
                className="flex items-center gap-1.5 text-xs text-success"
                initial={{ opacity: 0 }}
                animate={{ opacity: 1 }}
              >
                <CheckCircle2 className="w-3.5 h-3.5" />
                {t('common.online')}
              </motion.span>
            ) : server.status === 'loading' ? (
              <motion.span
                key="loading"
                className="flex items-center gap-1.5 text-xs text-dark-400"
                initial={{ opacity: 0 }}
                animate={{ opacity: 1 }}
              >
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
                {t('common.loading')}
              </motion.span>
            ) : (
              <motion.span
                key="offline"
                className="flex items-center gap-1.5 text-xs text-danger"
                initial={{ opacity: 0 }}
                animate={{ opacity: 1 }}
              >
                <XCircle className="w-3.5 h-3.5" />
                <span className="truncate max-w-[140px]">
                  {server.last_error || t('common.offline')}
                </span>
              </motion.span>
            )}
          </AnimatePresence>
        </div>

        <div className="flex items-center gap-1 flex-shrink-0">
          <Tooltip label={t('servers.open_dashboard')}>
            <motion.button
              onClick={() => actions.openDashboard(server.id)}
              className="p-2 rounded-lg transition-all text-accent-400 hover:bg-accent-500/10"
              whileTap={{ scale: 0.9 }}
            >
              <Activity className="w-3.5 h-3.5" />
            </motion.button>
          </Tooltip>

          <Tooltip label={server.is_active ? t('servers.monitoring_enabled') : t('servers.monitoring_disabled')}>
            <motion.button
              onClick={() => actions.toggleMonitoring(server.id, !server.is_active)}
              className={`p-2 rounded-lg transition-all ${
                server.is_active
                  ? 'text-success hover:bg-success/10'
                  : 'text-dark-500 hover:bg-dark-700/50'
              }`}
              whileTap={{ scale: 0.9 }}
            >
              <Power className="w-3.5 h-3.5" />
            </motion.button>
          </Tooltip>

          <Tooltip label={t('common.test')}>
            <motion.button
              onClick={() => actions.test(server.id)}
              disabled={isTesting || !server.is_active}
              className={`p-2 rounded-lg transition-all text-dark-300 hover:bg-dark-700/50 ${
                !server.is_active ? 'opacity-40 cursor-not-allowed' : ''
              }`}
              whileTap={{ scale: server.is_active ? 0.9 : 1 }}
            >
              {isTesting ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <Zap className="w-3.5 h-3.5" />
              )}
            </motion.button>
          </Tooltip>

          <Tooltip label={isEditing ? t('common.cancel') : t('common.edit')}>
            <motion.button
              onClick={() => (isEditing ? actions.cancelEdit() : actions.edit(server))}
              className={`p-2 rounded-lg transition-all ${
                isEditing
                  ? 'text-accent-400 bg-accent-500/10'
                  : 'text-dark-300 hover:bg-dark-700/50'
              }`}
              whileTap={{ scale: 0.9 }}
            >
              {isEditing ? <X className="w-3.5 h-3.5" /> : <Edit2 className="w-3.5 h-3.5" />}
            </motion.button>
          </Tooltip>

          <Tooltip label={t('common.delete')}>
            <motion.button
              onClick={() => (isDeleteArmed ? actions.confirmDelete(server.id) : actions.armDelete(server.id))}
              className={`p-2 rounded-lg transition-all ${
                isDeleteArmed
                  ? 'bg-danger text-white'
                  : 'text-danger hover:bg-danger/10'
              }`}
              whileTap={{ scale: 0.9 }}
              animate={isDeleteArmed ? { scale: [1, 1.1, 1] } : {}}
              transition={{ duration: 0.15 }}
            >
              <Trash2 className="w-3.5 h-3.5" />
            </motion.button>
          </Tooltip>
        </div>
      </div>
    </div>
  )
})

interface SortableServerProps extends Omit<ServerListCardProps, 'dragHandle'> {
  /** Форма правки под карточкой — только у сервера, который сейчас редактируют */
  editForm: ReactNode
  className?: string
  /** Карточку монтирует прокрутка: анимация появления меняла бы transform и дёргала страницу */
  lazy?: boolean
}

// transform перетаскивания — на этой обёртке, а анимация появления — на вложенном motion.div:
// framer-motion пишет свой transform и на том же элементе глушил бы сдвиг от dnd-kit
const SortableServer = memo(function SortableServer({
  editForm, className = '', lazy = false, ...cardProps
}: SortableServerProps) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id: cardProps.server.id })
  // Обёртку dnd-kit перерисовывает на каждый сдвиг соседей; ручка — тот же объект, пока
  // не сменились обработчики, поэтому карточка под memo эти перерисовки пропускает
  const dragHandle = useMemo(() => ({ attributes, listeners }), [attributes, listeners])

  return (
    <div
      ref={setNodeRef}
      className={`${className} ${isDragging ? 'opacity-30' : ''}`}
      style={{ transform: CSS.Transform.toString(transform), transition }}
    >
      <motion.div
        initial={isDragging || lazy ? false : { opacity: 0, y: 8 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.15 }}
      >
        <ServerListCard {...cardProps} dragHandle={dragHandle} />
        <AnimatePresence>{editForm}</AnimatePresence>
      </motion.div>
    </div>
  )
})

interface ServerGridItemProps extends Omit<SortableServerProps, 'className' | 'lazy'> {
  /** null — парк небольшой, карточки монтируются сразу */
  placeholder: CardPlaceholder | null
  holdMounted: boolean
  dragged: boolean
}

const ServerGridItem = memo(function ServerGridItem({
  placeholder, holdMounted, dragged, ...serverProps
}: ServerGridItemProps) {
  const { isEditing } = serverProps
  // Открытая форма правки занимает весь ряд сетки
  const spanClass = isEditing ? 'col-span-full' : ''

  if (!placeholder) return <SortableServer {...serverProps} className={spanClass} />

  // Сервер с открытой формой остаётся в DOM и вдали от экрана: иначе при возврате
  // к нему форма разворачивалась бы заново
  return (
    <LazySlot placeholder={placeholder} holdMounted={holdMounted || isEditing} dragged={dragged} className={spanClass}>
      <SortableServer {...serverProps} lazy />
    </LazySlot>
  )
})

export default function Servers() {
  const { servers, fetchServersWithMetrics, addServer, deleteServer, testServer, updateServer, toggleServer } = useServersStore()
  const { t, i18n } = useTranslation()
  const { uid } = useParams()
  const navigate = useNavigate()

  const openDashboard = useCallback(
    (serverId: number) => navigate(`/${uid}/server/${serverId}`),
    [navigate, uid],
  )

  const board = useFolderBoard(servers)
  const [collapsedFolders, toggleFolderCollapsed] = useCollapsedFolders(COLLAPSED_FOLDERS_KEY)

  const [showForm, setShowForm] = useState(false)
  const [editingId, setEditingId] = useState<number | null>(null)
  const [formData, setFormData] = useState<ServerFormData>(EMPTY_SERVER_FORM)
  const [isSubmitting, setIsSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [testResults, setTestResults] = useState<Record<number, { status: string; message?: string }>>({})
  const [testingId, setTestingId] = useState<number | null>(null)
  const [deleteConfirm, setDeleteConfirm] = useState<number | null>(null)
  const [copied, setCopied] = useState(false)
  const [panelIp, setPanelIp] = useState<string | null>(null)
  const [installerToken, setInstallerToken] = useState<string | null>(null)
  const [tokenCopied, setTokenCopied] = useState(false)
  const [searchQuery, setSearchQuery] = useState('')
  const [selectedServerId, setSelectedServerId] = useState<number | null>(null)

  const [deploy, setDeploy] = useState<DeployFormData>(DEPLOY_DEFAULTS)
  const [remnaCertProfiles, setRemnaCertProfiles] = useState<RemnawaveCertProfile[]>([])
  const [haproxyProfiles, setHaproxyProfiles] = useState<HAProxyConfigProfile[]>([])
  const [firewallProfiles, setFirewallProfiles] = useState<FirewallProfile[]>([])
  const [dnatProfiles, setDnatProfiles] = useState<DnatProfile[]>([])
  const [nginxProfiles, setNginxProfiles] = useState<RemnawaveNginxProfile[]>([])
  const [wildcardCerts, setWildcardCerts] = useState<WildcardCertificate[]>([])
  const [reloadPresets, setReloadPresets] = useState<WildcardReloadCmdPreset[]>([])
  const [savingReloadPreset, setSavingReloadPreset] = useState(false)
  const [deployLog, setDeployLog] = useState<string[]>([])
  const [primaryStatus, setPrimaryStatus] = useState<DeployStatus>('idle')
  const [extras, setExtras] = useState<ExtraTarget[]>([])
  const [savingCert, setSavingCert] = useState(false)
  const [rootPasswordSaved, setRootPasswordSaved] = useState(false)
  const [savingRootPassword, setSavingRootPassword] = useState(false)
  const [manualOpen, setManualOpen] = useState(false)
  const [manualCommand, setManualCommand] = useState<string | null>(null)
  const [manualCommandLoading, setManualCommandLoading] = useState(false)
  const deployLogRef = useRef<HTMLPreElement>(null)

  const isDeploying = primaryStatus === 'running' || extras.some(e => e.status === 'running')

  const patchDeploy = (patch: Partial<DeployFormData>) => setDeploy(d => ({ ...d, ...patch }))

  const updateExtra = (id: string, patch: Partial<Omit<ExtraTarget, 'id' | 'deploy'>>) =>
    setExtras(prev => prev.map(t => (t.id === id ? { ...t, ...patch } : t)))

  const updateExtraDeploy = (id: string, patch: Partial<DeployFormData>) =>
    setExtras(prev => prev.map(t => (t.id === id ? { ...t, deploy: { ...t.deploy, ...patch } } : t)))

  const removeExtra = (id: string) => setExtras(prev => prev.filter(t => t.id !== id))

  const addExtra = () => setExtras(prev => [...prev, makeExtraTarget(deploy, formData.folder)])

  const resetForm = useCallback(() => {
    setShowForm(false)
    setEditingId(null)
    setFormData(EMPTY_SERVER_FORM)
    setDeploy(DEPLOY_DEFAULTS)
    setDeployLog([])
    setPrimaryStatus('idle')
    setExtras([])
    setManualOpen(false)
    setManualCommand(null)
    setError('')
  }, [])

  useEffect(() => {
    const el = deployLogRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [deployLog])

  // Все цели автоустановки завершились успешно — форма закрывается, как после обычного добавления
  useEffect(() => {
    if (!showForm || !deploy.enabled || primaryStatus !== 'success') return
    if (extras.some(e => e.status !== 'success')) return
    resetForm()
  }, [showForm, deploy.enabled, primaryStatus, extras, resetForm])

  const normalizedQuery = searchQuery.toLowerCase().trim()
  const isSearching = normalizedQuery.length > 0

  const { displayedServers } = board

  const filteredServers = useMemo(() => {
    if (!normalizedQuery) return displayedServers
    return displayedServers.filter(s => matchesServerSearch(s, normalizedQuery))
  }, [normalizedQuery, displayedServers])

  // Папки как на дашборде: общий порядок папок, внутри — порядок карточек.
  // При поиске пустые папки не показываем — в них нечего искать
  const groupedServers = useMemo(() => groupByFolder(filteredServers), [filteredServers])

  // SortableContext кладёт items в свой контекст: массив, собранный прямо в JSX, новый
  // на каждом рендере, и все карточки перерисовывались бы в обход memo
  const sortableIds = useMemo(() => {
    const ids = new Map<string | null, number[]>()
    groupedServers.forEach((list, folder) => ids.set(folder, list.map(s => s.id)))
    return ids
  }, [groupedServers])

  // По размеру парка, а не по числу найденных: иначе поиск, сузив список до порога,
  // переключал бы режим и разом монтировал сотни карточек
  const lazyCards = servers.length > LAZY_CARDS_MIN_SERVERS
  const cardPlaceholder = useSlotPlaceholder(SERVER_CARD_LAYOUT_KEY, SERVER_CARD_HEIGHT_ESTIMATE)
  const isDragActive = board.activeServerId !== null || board.activeFolderName !== null

  const folderNames = useMemo(
    () => collectFolders(filteredServers, isSearching ? [] : board.emptyFolders, board.folderOrder),
    [filteredServers, isSearching, board.emptyFolders, board.folderOrder],
  )
  const folderSortableIds = useMemo(() => folderNames.map(f => `${FOLDER_SORTABLE_PREFIX}${f}`), [folderNames])
  const unfolderedServers = groupedServers.get(null) ?? NO_SERVERS

  // Счётчики в заголовке описывают папку целиком: поиск меняет только показанные карточки
  const { activeByFolder, disabledByFolder } = useMemo(() => ({
    activeByFolder: groupByFolder(displayedServers.filter(s => s.is_active)),
    disabledByFolder: groupByFolder(displayedServers.filter(s => !s.is_active)),
  }), [displayedServers])

  const folderOptions = useMemo<FolderOption[]>(() => {
    const byFolder = groupByFolder(servers)
    return collectFolders(servers, board.emptyFolders, board.folderOrder)
      .map(name => ({ name, serverCount: byFolder.get(name)?.length ?? 0 }))
  }, [servers, board.emptyFolders, board.folderOrder])

  const activeServer = board.activeServerId === null
    ? undefined
    : displayedServers.find(s => s.id === board.activeServerId)

  const handleCopyPanelIp = async () => {
    if (!panelIp) return
    try {
      await navigator.clipboard.writeText(panelIp)
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
    } catch {
      // Fallback for older browsers
      const textArea = document.createElement('textarea')
      textArea.value = panelIp
      document.body.appendChild(textArea)
      textArea.select()
      document.execCommand('copy')
      document.body.removeChild(textArea)
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
    }
  }
  
  useEffect(() => {
    fetchServersWithMetrics()
    systemApi.getPanelIp().then(res => {
      setPanelIp(res.data.ip)
    }).catch(() => {})
  }, [fetchServersWithMetrics])

  useEffect(() => {
    if (!showForm || editingId) return
    if (installerToken) return
    serversApi.installerToken()
      .then(res => setInstallerToken(res.data.token))
      .catch(() => {})
  }, [showForm, editingId, installerToken])

  const loadRemnaCertProfiles = () => {
    serversApi.remnawaveCerts()
      .then(res => setRemnaCertProfiles(res.data.profiles))
      .catch(() => {})
  }

  useEffect(() => {
    if (!showForm || editingId) return
    loadRemnaCertProfiles()
    serversApi.savedRootPassword()
      .then(res => setRootPasswordSaved(res.data.saved))
      .catch(() => {})
    haproxyProfilesApi.getProfiles()
      .then(res => setHaproxyProfiles(res.data))
      .catch(() => {})
    firewallProfilesApi.list()
      .then(res => setFirewallProfiles(res.data))
      .catch(() => {})
    dnatProfilesApi.list()
      .then(res => setDnatProfiles(res.data))
      .catch(() => {})
    remnawaveNginxApi.getProfiles()
      .then(res => setNginxProfiles(res.data))
      .catch(() => {})
    wildcardSSLApi.getReloadCmdPresets()
      .then(res => setReloadPresets(res.data.presets))
      .catch(() => {})
    wildcardSSLApi.getCertificates()
      .then(res => setWildcardCerts(res.data.certificates))
      .catch(() => {})
  }, [showForm, editingId])

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    setError('')
    setIsSubmitting(true)

    const proxyTrim = formData.proxy.trim()
    if (proxyTrim && !isValidProxyInput(proxyTrim)) {
      setError(t('servers.proxy_invalid'))
      setIsSubmitting(false)
      return
    }

    const reserveLink = formData.reserveLink.trim()
    if (editingId && !isValidLinkAddresses(reserveLink)) {
      setError(t('servers.reserve_link_invalid', { max: MAX_LINK_ADDRESSES }))
      setIsSubmitting(false)
      return
    }

    if (editingId) {
      const updateData = {
        name: formData.name,
        url: buildServerUrl(formData.host, formData.port),
        proxy_url: proxyTrim || null,
        reserve_link_addresses: reserveLink || null,
      }

      try {
        await updateServer(editingId, updateData)
        toast.success(t('servers.server_updated'))
        setEditingId(null)
        setFormData(EMPTY_SERVER_FORM)
        setShowForm(false)
      } catch {
        toast.error(t('servers.failed_update'))
        setError(t('servers.failed_update'))
      }
    } else if (deploy.enabled) {
      setIsSubmitting(false)
      await handleDeployAll()
      return
    } else {
      const serverData = {
        name: formData.name,
        url: buildServerUrl(formData.host, formData.port),
        proxy_url: proxyTrim || null,
        folder: formData.folder,
      }
      const result = await addServer(serverData)
      if (result.success) {
        toast.success(t('servers.server_added'))
        setShowForm(false)
        setFormData(EMPTY_SERVER_FORM)
      } else {
        toast.error(result.error || t('servers.failed_add'))
        setError(result.error || t('servers.failed_add'))
      }
    }

    setIsSubmitting(false)
  }

  const usesSavedRootPassword = (d: DeployFormData) =>
    d.changePassword && d.useSavedPassword && rootPasswordSaved

  // manual — полуавтоматический режим: SSH-доступ панели не нужен, остальное проверяется как обычно
  const validateDeployForm = (
    name: string,
    host: string,
    d: DeployFormData,
    proxy: string,
    manual = false,
  ): string | null => {
    if (!name.trim()) return t('servers.server_name_placeholder')
    if (!host.trim()) return t('servers.server_host_placeholder')
    if (proxy.trim() && !isValidProxyInput(proxy.trim())) return t('servers.proxy_invalid')
    if (!manual && d.sshAuth === 'password' && !d.sshPassword.trim()) return t('servers.deploy_no_password')
    if (!manual && d.sshAuth === 'key' && !d.sshPrivateKey.trim()) return t('servers.deploy_no_key')
    if (d.installRemnawave) {
      const hasInline = d.remnaCertMode === 'inline' && d.remnaCertInline.trim()
      const hasSaved = d.remnaCertMode === 'saved' && d.remnaCertProfileId != null
      if (!hasInline && !hasSaved) return t('servers.deploy_no_remna_cert')
    }
    if (d.installProxy && !d.proxyUrl.trim()) return t('servers.deploy_no_proxy')
    if (d.changePassword && !usesSavedRootPassword(d) && d.newPassword.length < ROOT_PASSWORD_MIN_LENGTH) {
      return t('servers.deploy_password_short')
    }
    if (d.wildcardSslEnabled && d.wildcardReloadCmd.trim().length > 512) return t('servers.deploy_wildcard_cmd_too_long')
    if (d.wildcardSslEnabled && d.wildcardCertIds?.length === 0) return t('servers.deploy_wildcard_no_certs')
    if (d.installRemnawave && d.remnawaveNginxProfileId != null) {
      const profile = nginxProfiles.find(p => p.id === d.remnawaveNginxProfileId)
      if (profile && profile.config_content.includes(NGINX_DOMAIN_PLACEHOLDER) && !d.remnawaveNginxDomain.trim()) {
        return t('servers.deploy_nginx_domain_required')
      }
    }
    return null
  }

  const buildDeployBody = (target: Omit<ServerFormData, 'reserveLink'>, d: DeployFormData) => ({
    name: target.name,
    host: target.host,
    folder: target.folder,
    socks5_proxy: target.proxy.trim() || null,
    monitoring_port: parseInt(target.port || '9100', 10),
    ssh_port: parseInt(d.sshPort || '22', 10),
    ssh_user: d.sshUser.trim() || 'root',
    ssh_password: d.sshAuth === 'password' ? d.sshPassword : null,
    ssh_private_key: d.sshAuth === 'key' ? d.sshPrivateKey : null,
    ssh_key_passphrase: d.sshAuth === 'key' ? d.sshPassphrase : null,
    install_warp: d.installWarp,
    install_optimizations: d.installOptimizations,
    opt_profile: d.optProfile,
    nic_mode: d.optNicMode,
    install_remnawave: d.installRemnawave,
    remnawave_cert_profile_id:
      d.installRemnawave && d.remnaCertMode === 'saved' ? d.remnaCertProfileId : null,
    remnawave_cert_inline:
      d.installRemnawave && d.remnaCertMode === 'inline' ? d.remnaCertInline : null,
    via_panel: d.viaPanel,
    install_proxy: d.installProxy,
    proxy_url: d.installProxy ? d.proxyUrl : null,
    ssh_preset: d.sshPreset === 'none' ? null : d.sshPreset,
    new_root_password: d.changePassword && !usesSavedRootPassword(d) ? d.newPassword : null,
    use_saved_root_password: usesSavedRootPassword(d),
    haproxy_profile_id: d.haproxyProfileId ?? null,
    firewall_profile_id: d.firewallProfileId ?? null,
    dnat_profile_id: d.dnatProfileId ?? null,
    wildcard_ssl_enabled: d.wildcardSslEnabled,
    wildcard_ssl_reload_cmd: d.wildcardSslEnabled ? d.wildcardReloadCmd.trim() || null : null,
    wildcard_ssl_cert_ids: d.wildcardSslEnabled ? d.wildcardCertIds : null,
    remnawave_nginx_profile_id: d.installRemnawave ? d.remnawaveNginxProfileId : null,
    remnawave_nginx_domain: d.installRemnawave ? d.remnawaveNginxDomain.trim() || null : null,
    dedicated_cert: d.dedicatedCert,
    // Установщик на ноде говорит на языке интерфейса панели
    lang: i18n.language.startsWith('ru') ? 'ru' : 'en',
  })

  // Опрашивает задачу до завершения. Сбой сети — не провал установки: она идёт
  // на бэке, опрос просто повторяется. 404 означает, что задачи на бэке больше
  // нет (панель перезапускалась) — тогда это уже ошибка.
  const pollDeployJob = async (
    jobId: string,
    onLines: (lines: string[]) => void,
  ): Promise<DeployJobOutcome> => {
    let offset = 0
    let offline = false
    for (;;) {
      let data: DeployJobStatus
      try {
        data = (await serversApi.deployJobStatus(jobId, offset)).data
      } catch (e) {
        if (isAxiosError(e) && e.response?.status === 401) return { finished: false }
        if (isAxiosError(e) && e.response?.status === 404) {
          return { finished: true, ok: false, error: t('servers.deploy_job_lost'), serverId: null }
        }
        if (!offline) {
          offline = true
          onLines([t('servers.deploy_poll_offline')])
        }
        await sleep(DEPLOY_POLL_INTERVAL_MS)
        continue
      }
      if (offline) {
        offline = false
        onLines([t('servers.deploy_poll_online')])
      }
      if (data.lines.length > 0) onLines(data.lines.map(cleanInstallLogLine))
      offset = data.next_offset
      if (data.status !== 'running') {
        return { finished: true, ok: data.status === 'success', error: data.error, serverId: data.server_id }
      }
      await sleep(DEPLOY_POLL_INTERVAL_MS)
    }
  }

  const schedulePrimaryHide = () => {
    setTimeout(() => {
      setPrimaryStatus('idle')
      setDeployLog([])
    }, AUTO_HIDE_MS)
  }

  const scheduleExtraHide = (id: string) => {
    setTimeout(() => removeExtra(id), AUTO_HIDE_MS)
  }

  const followPrimaryJob = async (jobId: string): Promise<boolean> => {
    const outcome = await pollDeployJob(jobId, lines => setDeployLog(prev => [...prev, ...lines]))
    if (!outcome.finished) return false
    removeStoredJob(jobId)
    setPrimaryStatus(outcome.ok ? 'success' : 'error')
    if (outcome.ok) schedulePrimaryHide()
    else if (outcome.error) setError(outcome.error)
    return outcome.ok
  }

  const followExtraJob = async (id: string, jobId: string): Promise<boolean> => {
    const outcome = await pollDeployJob(jobId, lines =>
      setExtras(prev => prev.map(x => x.id === id ? { ...x, log: [...x.log, ...lines] } : x)),
    )
    if (!outcome.finished) return false
    removeStoredJob(jobId)
    setExtras(prev => prev.map(x => x.id === id
      ? {
          ...x,
          status: outcome.ok ? 'success' : 'error',
          error: outcome.ok ? null : outcome.error,
          serverId: outcome.serverId ?? x.serverId,
        }
      : x,
    ))
    if (outcome.ok) scheduleExtraHide(id)
    return outcome.ok
  }

  const deployPrimary = async (manual = false): Promise<boolean> => {
    const body = { ...buildDeployBody(formData, deploy), manual }
    let jobId: string
    try {
      const res = await serversApi.startDeploy(body)
      jobId = res.data.job_id
    } catch (e) {
      setPrimaryStatus('error')
      setError(e instanceof Error ? e.message : String(e))
      return false
    }
    storeJob({ jobId, kind: 'primary', name: formData.name, host: formData.host, port: formData.port })
    return followPrimaryJob(jobId)
  }

  const deployExtra = async (id: string): Promise<boolean> => {
    const target = extras.find(t => t.id === id)
    if (!target) return false
    const body = buildDeployBody(target, target.deploy)
    let jobId: string
    try {
      const res = await serversApi.startDeploy(body)
      jobId = res.data.job_id
    } catch (e) {
      setExtras(prev => prev.map(x => x.id === id
        ? { ...x, status: 'error', error: e instanceof Error ? e.message : String(e) }
        : x,
      ))
      return false
    }
    setExtras(prev => prev.map(x => x.id === id ? { ...x, jobId } : x))
    storeJob({ jobId, kind: 'extra', extraId: id, name: target.name, host: target.host, port: target.port })
    return followExtraJob(id, jobId)
  }

  // Переподключение к незавершённым задачам установки после перезагрузки страницы
  const restoreDeployJobs = async () => {
    const stored = readStoredJobs()
    if (stored.length === 0) return

    let liveIds: Set<string>
    try {
      const res = await serversApi.listDeployJobs()
      liveIds = new Set(res.data.jobs.map(j => j.job_id))
    } catch {
      return
    }

    const alive = stored.filter(s => liveIds.has(s.jobId))
    writeStoredJobs(alive)
    if (alive.length === 0) return

    setShowForm(true)
    setDeploy(prev => ({ ...prev, enabled: true }))

    for (const s of alive) {
      if (s.kind === 'primary') {
        setFormData({ ...EMPTY_SERVER_FORM, name: s.name, host: s.host, port: s.port })
        setPrimaryStatus('running')
        setDeployLog([])
        void followPrimaryJob(s.jobId)
      } else {
        const extraId = s.extraId || s.jobId
        setExtras(prev => prev.some(x => x.id === extraId) ? prev : [...prev, {
          id: extraId,
          name: s.name,
          host: s.host,
          port: s.port,
          proxy: '',
          folder: null,
          deploy: { ...DEPLOY_DEFAULTS, enabled: true },
          status: 'running',
          log: [],
          error: null,
          jobId: s.jobId,
        }])
        void followExtraJob(extraId, s.jobId)
      }
    }
  }

  useEffect(() => {
    void restoreDeployJobs()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const handleDeployAll = async () => {
    const primaryErr = validateDeployForm(formData.name, formData.host, deploy, formData.proxy)
    if (primaryErr && primaryStatus !== 'success') {
      setError(primaryErr)
      return
    }

    const extrasToRun = extras.filter(t => t.status !== 'success')
    for (const t of extrasToRun) {
      const e = validateDeployForm(t.name, t.host, t.deploy, t.proxy)
      if (e) {
        setExtras(prev => prev.map(x => x.id === t.id ? { ...x, status: 'error', error: e } : x))
        setError(t.name ? `${t.name}: ${e}` : e)
        return
      }
    }

    setError('')
    const runPrimary = primaryStatus !== 'success'
    if (runPrimary) {
      setDeployLog([])
      setPrimaryStatus('running')
    }
    setExtras(prev => prev.map(t => t.status === 'success' ? t : { ...t, status: 'running', log: [], error: null }))

    const tasks: Promise<boolean>[] = []
    if (runPrimary) tasks.push(deployPrimary())
    for (const t of extrasToRun) tasks.push(deployExtra(t.id))

    const results = await Promise.all(tasks)
    const allOk = results.every(Boolean)

    await fetchServersWithMetrics()

    if (allOk) {
      // Успех показываем с галочкой — лог и карточки убираются таймером (AUTO_HIDE_MS)
      toast.success(extras.length > 0 ? t('servers.deploy_success_multi') : t('servers.deploy_success'))
      setError('')
    } else {
      toast.error(t('servers.deploy_failed_multi'))
    }
  }

  const retryPrimary = async () => {
    const err = validateDeployForm(formData.name, formData.host, deploy, formData.proxy)
    if (err) {
      setError(err)
      return
    }
    setError('')
    setDeployLog([])
    setPrimaryStatus('running')
    const ok = await deployPrimary()
    await fetchServersWithMetrics()
    if (ok) toast.success(t('servers.deploy_success'))
    else toast.error(t('servers.deploy_failed'))
  }

  // Полуавтоматический режим: оператор сам запустил команду на сервере,
  // панель ждёт ноду и применяет SSH-настройки/профили через её API
  const waitManualPrimary = async () => {
    const err = validateDeployForm(formData.name, formData.host, deploy, formData.proxy, true)
    if (err) {
      setError(err)
      return
    }
    setError('')
    setDeployLog([])
    setPrimaryStatus('running')
    const ok = await deployPrimary(true)
    await fetchServersWithMetrics()
    if (ok) toast.success(t('servers.deploy_success'))
    else toast.error(t('servers.deploy_failed'))
  }

  // Команда для ручного запуска собирается на бэке из тех же опций, что и автоустановка
  useEffect(() => {
    if (!showForm || !deploy.enabled || !manualOpen) return
    const body = buildDeployBody(formData, deploy)
    let cancelled = false
    setManualCommandLoading(true)
    const timer = setTimeout(() => {
      serversApi.deployCommand(body)
        .then(res => { if (!cancelled) setManualCommand(res.data.command) })
        .catch(() => { if (!cancelled) setManualCommand(null) })
        .finally(() => { if (!cancelled) setManualCommandLoading(false) })
    }, MANUAL_COMMAND_DEBOUNCE_MS)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showForm, manualOpen, deploy, formData.host, formData.port, i18n.language])

  const retryExtra = async (id: string) => {
    const target = extras.find(t => t.id === id)
    if (!target) return
    const err = validateDeployForm(target.name, target.host, target.deploy, target.proxy)
    if (err) {
      updateExtra(id, { status: 'error', error: err })
      return
    }
    setExtras(prev => prev.map(x => x.id === id ? { ...x, status: 'running', log: [], error: null } : x))
    const ok = await deployExtra(id)
    await fetchServersWithMetrics()
    if (ok) toast.success(t('servers.deploy_success'))
    else toast.error(t('servers.deploy_failed'))
  }

  const handleSaveCert = async () => {
    const name = window.prompt(t('servers.deploy_remna_save_prompt'))
    if (!name || !name.trim()) return
    setSavingCert(true)
    try {
      const { data } = await serversApi.saveRemnawaveCert(name.trim(), deploy.remnaCertInline.trim())
      toast.success(t('servers.deploy_remna_saved'))
      loadRemnaCertProfiles()
      setDeploy(d => ({ ...d, remnaCertMode: 'saved', remnaCertProfileId: data.id }))
    } catch (e) {
      const err = e as { response?: { data?: { detail?: string } } }
      toast.error(err.response?.data?.detail || t('servers.deploy_remna_save_failed'))
    }
    setSavingCert(false)
  }

  const handleDeleteCert = async (id: number) => {
    if (!window.confirm(t('servers.deploy_remna_delete_confirm'))) return
    try {
      await serversApi.deleteRemnawaveCert(id)
      setRemnaCertProfiles(prev => prev.filter(p => p.id !== id))
      setDeploy(d => (d.remnaCertProfileId === id ? { ...d, remnaCertProfileId: null } : d))
    } catch {
      toast.error(t('servers.deploy_remna_save_failed'))
    }
  }

  const handleSaveRootPassword = async (password: string): Promise<boolean> => {
    if (rootPasswordSaved && !window.confirm(t('servers.deploy_password_replace_confirm'))) return false
    setSavingRootPassword(true)
    try {
      await serversApi.saveRootPassword(password)
      setRootPasswordSaved(true)
      toast.success(t('servers.deploy_password_saved'))
      return true
    } catch {
      toast.error(t('common.action_failed'))
      return false
    } finally {
      setSavingRootPassword(false)
    }
  }

  const handleDeleteRootPassword = async () => {
    if (!window.confirm(t('servers.deploy_password_delete_confirm'))) return
    try {
      await serversApi.deleteSavedRootPassword()
      setRootPasswordSaved(false)
    } catch {
      toast.error(t('common.action_failed'))
    }
  }

  const handleSaveReloadPreset = async (command: string) => {
    if (!command) return
    const name = window.prompt(t('wildcard_ssl.reload_preset_save_prompt'))
    if (!name || !name.trim()) return
    setSavingReloadPreset(true)
    try {
      const { data } = await wildcardSSLApi.saveReloadCmdPreset(name.trim(), command)
      setReloadPresets(data.presets)
      toast.success(t('wildcard_ssl.reload_preset_saved'))
    } catch (e) {
      const err = e as { response?: { data?: { detail?: string } } }
      toast.error(err.response?.data?.detail || t('wildcard_ssl.reload_preset_save_failed'))
    }
    setSavingReloadPreset(false)
  }

  const handleDeleteReloadPreset = async (name: string) => {
    if (!window.confirm(t('wildcard_ssl.reload_preset_delete_confirm'))) return
    try {
      const { data } = await wildcardSSLApi.deleteReloadCmdPreset(name)
      setReloadPresets(data.presets)
    } catch {
      toast.error(t('wildcard_ssl.reload_preset_save_failed'))
    }
  }

  const handleEdit = useCallback((server: ServerWithMetrics) => {
    setShowForm(false)
    setEditingId(server.id)
    const { host, port } = parseServerUrl(server.url)
    setFormData({
      name: server.name,
      host,
      port,
      proxy: server.proxy_url ?? '',
      reserveLink: server.reserve_link_addresses ?? '',
      folder: server.folder ?? null,
    })
    setError('')
  }, [])

  const handleCancel = useCallback(() => {
    if (isDeploying) return
    resetForm()
  }, [isDeploying, resetForm])

  const handleCopyToken = async () => {
    if (!installerToken) return
    try {
      await navigator.clipboard.writeText(installerToken)
    } catch {
      const ta = document.createElement('textarea')
      ta.value = installerToken
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    setTokenCopied(true)
    setTimeout(() => setTokenCopied(false), 2000)
  }

  const handleTest = useCallback(async (serverId: number) => {
    setTestingId(serverId)
    const result = await testServer(serverId)
    setTestResults(prev => ({ ...prev, [serverId]: result }))
    if (result.status === 'online') {
      toast.success(t('servers.test_success'))
    } else {
      toast.error(result.message || t('servers.test_failed'))
    }
    setTestingId(null)
  }, [testServer, t])

  // Удаление в два клика: первый взводит кнопку на три секунды, второй удаляет
  const armDelete = useCallback((serverId: number) => {
    setDeleteConfirm(serverId)
    setTimeout(() => setDeleteConfirm(null), 3000)
  }, [])

  const confirmDelete = useCallback(async (serverId: number) => {
    await deleteServer(serverId)
    toast.success(t('servers.server_deleted'))
    setDeleteConfirm(null)
  }, [deleteServer, t])

  const toggleSelected = useCallback((serverId: number) => {
    setSelectedServerId(prev => (prev === serverId ? null : serverId))
  }, [])

  // Ссылки на обработчики постоянны, пока не меняется то, от чего они зависят: ввод в поиске
  // и перетаскивание перерисовывают страницу, но не карточки под memo
  const cardActions = useMemo<ServerCardActions>(() => ({
    toggleSelected,
    openDashboard,
    toggleMonitoring: toggleServer,
    test: handleTest,
    edit: handleEdit,
    cancelEdit: handleCancel,
    armDelete,
    confirmDelete,
  }), [toggleSelected, openDashboard, toggleServer, handleTest, handleEdit, handleCancel, armDelete, confirmDelete])

  const cardStateOf = (server: ServerWithMetrics) => ({
    server,
    isEditing: editingId === server.id,
    isSelected: selectedServerId === server.id,
    isTesting: testingId === server.id,
    isDeleteArmed: deleteConfirm === server.id,
    testResult: testResults[server.id],
    actions: cardActions,
  })

  const renderEditForm = () => (
    <motion.div
      className="card rounded-t-none border-t-0 border-accent-500/30 bg-dark-800/60"
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: 'auto' }}
      exit={{ opacity: 0, height: 0 }}
      transition={{ duration: 0.15 }}
    >
      <AnimatePresence>
        {error && (
          <motion.div
            className="flex items-center gap-3 p-4 mb-4 bg-danger/10 border border-danger/20 rounded-xl text-danger"
            initial={{ opacity: 0, y: -10 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: -10 }}
          >
            <AlertTriangle className="w-5 h-5 flex-shrink-0" />
            <span className="text-sm">{error}</span>
          </motion.div>
        )}
      </AnimatePresence>

      <form onSubmit={handleSubmit} className="space-y-4" autoComplete="off" data-form-type="other">
        <div>
          <label className="block text-sm text-dark-300 mb-2 flex items-center gap-2">
            <ServerIcon className="w-4 h-4" />
            {t('servers.server_name')}
          </label>
          <input
            type="text"
            value={formData.name}
            onChange={(e) => setFormData(d => ({ ...d, name: e.target.value }))}
            placeholder={t('servers.server_name_placeholder')}
            className="input"
            required
          />
        </div>

        <div>
          <label className="block text-sm text-dark-300 mb-2 flex items-center gap-2">
            <LinkIcon className="w-4 h-4" />
            {t('servers.server_host')}
          </label>
          <div className="flex gap-3">
            <div className="flex-1">
              <input
                type="text"
                value={formData.host}
                onChange={(e) => setFormData(d => ({ ...d, host: e.target.value }))}
                placeholder={t('servers.server_host_placeholder')}
                className="input"
                required
              />
            </div>
            <div className="w-28">
              <input
                type="text"
                value={formData.port}
                onChange={(e) => setFormData(d => ({ ...d, port: e.target.value.replace(/\D/g, '') }))}
                placeholder={t('servers.server_port_placeholder')}
                className="input text-center"
              />
            </div>
          </div>
          <p className="text-xs text-dark-500 mt-1.5">
            {t('servers.server_host_hint')}
          </p>
        </div>

        <div>
          <label className="block text-sm text-dark-300 mb-2 flex items-center gap-2">
            <Globe className="w-4 h-4" />
            {t('servers.proxy_label')}
          </label>
          <input
            type="text"
            value={formData.proxy}
            onChange={(e) => setFormData(d => ({ ...d, proxy: e.target.value }))}
            placeholder="ip:port@login:pass"
            className="input"
            autoComplete="off"
          />
          <p className="text-xs text-dark-500 mt-1.5">
            {t('servers.proxy_hint')}
          </p>
        </div>

        {editingId !== null && (
          <ReserveLinkField
            serverId={editingId}
            value={formData.reserveLink}
            onChange={value => setFormData(d => ({ ...d, reserveLink: value }))}
          />
        )}

        <div className="flex gap-3 pt-2">
          <motion.button
            type="submit"
            disabled={isSubmitting}
            className="btn btn-primary"
            whileTap={{ scale: 0.98 }}
          >
            {isSubmitting ? (
              <Loader2 className="w-4 h-4 animate-spin" />
            ) : (
              t('servers.update_server')
            )}
          </motion.button>
          <motion.button
            type="button"
            onClick={handleCancel}
            className="btn btn-secondary"
            whileTap={{ scale: 0.98 }}
          >
            {t('common.cancel')}
          </motion.button>
        </div>
      </form>
    </motion.div>
  )

  const renderServerGrid = (folder: string | null, list: ServerWithMetrics[]) => (
    <SortableContext items={sortableIds.get(folder) ?? NO_IDS} strategy={rectSortingStrategy}>
      <div className={SERVER_GRID_CLASS}>
        {list.map(server => (
          <ServerGridItem
            key={server.id}
            {...cardStateOf(server)}
            editForm={editingId === server.id ? renderEditForm() : null}
            placeholder={lazyCards ? cardPlaceholder : null}
            holdMounted={isDragActive}
            dragged={server.id === board.activeServerId}
          />
        ))}
      </div>
    </SortableContext>
  )

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
    >
      {/* Panel IP */}
      {panelIp && (
        <motion.div
          className="mb-6 p-4 rounded-xl bg-dark-800/40 border border-dark-700/50 flex items-center justify-between"
          initial={{ opacity: 0, y: 8 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.15 }}
        >
          <div className="flex items-center gap-3">
            <Globe className="w-5 h-5 text-accent-500" />
            <span className="text-dark-300">{t('servers.panel_ip')}</span>
            <code className="px-2 py-1 bg-dark-900/50 rounded-lg text-dark-100 font-mono text-sm">
              {panelIp}
            </code>
          </div>
          <motion.button
            onClick={handleCopyPanelIp}
            className={`btn btn-secondary text-sm ${copied ? 'bg-success/20 text-success border-success/30' : ''}`}
            whileTap={{ scale: 0.98 }}
          >
            {copied ? (
              <>
                <Check className="w-4 h-4" />
                {t('servers.copied')}
              </>
            ) : (
              <>
                <Copy className="w-4 h-4" />
                {t('common.copy')}
              </>
            )}
          </motion.button>
        </motion.div>
      )}

      {/* Header */}
      <motion.div
        className="flex items-center justify-between mb-8"
        initial={{ opacity: 0, y: 8 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.15 }}
      >
        <div>
          <h1 className="text-2xl font-bold text-dark-50 flex items-center gap-3">
            <ServerIcon className="w-7 h-7 text-accent-400" />
            {t('servers.title')}
            <FAQIcon screen="PAGE_SERVERS" />
          </h1>
          <p className="text-dark-400 mt-1">
            {t('servers.subtitle')}
          </p>
        </div>

        <div className="flex items-center gap-3">
          <Tooltip label={t('dashboard.create_folder')}>
            <button
              onClick={board.openCreateFolder}
              className="btn-scale p-2.5 bg-dark-800/60 rounded-xl border border-dark-700/50 text-dark-400 hover:text-white transition-colors"
            >
              <FolderPlus className="w-4 h-4" />
            </button>
          </Tooltip>
          <AnimatePresence>
            {!showForm && (
              <motion.button
                onClick={() => setShowForm(true)}
                className="btn btn-primary"
                initial={{ opacity: 0, scale: 0.9 }}
                animate={{ opacity: 1, scale: 1 }}
                exit={{ opacity: 0, scale: 0.9 }}
                whileTap={{ scale: 0.98 }}
              >
                <Plus className="w-4 h-4" />
                {t('servers.add_server')}
              </motion.button>
            )}
          </AnimatePresence>
        </div>
      </motion.div>
      
      {/* Infrastructure Tree */}
      <InfraTreeMemo highlightedServerId={selectedServerId} />

      <MigrationBanner onMigrated={fetchServersWithMetrics} />

      {/* Search */}
      {servers.length > 0 && (
        <div className="flex items-center gap-2 mb-4">
          <div className="flex-1 flex items-center gap-2 bg-dark-800/50 border border-dark-700/50 rounded-xl px-3 py-2">
            <Search className="w-4 h-4 text-dark-400 shrink-0" />
            <input
              type="text"
              value={searchQuery}
              onChange={e => setSearchQuery(e.target.value)}
              placeholder={t('servers.search_placeholder')}
              className="bg-transparent text-sm text-dark-100 placeholder-dark-500 outline-none w-full"
            />
          </div>
          {isSearching && (
            <span className="text-xs text-dark-500 hidden sm:inline">{t('servers.search_drag_hint')}</span>
          )}
        </div>
      )}

      {/* Add Server Form */}
      <AnimatePresence>
        {showForm && !editingId && (
          <motion.div 
            className="card mb-6 overflow-hidden"
            initial={{ opacity: 0, height: 0, marginBottom: 0 }}
            animate={{ opacity: 1, height: 'auto', marginBottom: 24 }}
            exit={{ opacity: 0, height: 0, marginBottom: 0 }}
            transition={{ duration: 0.15 }}
          >
            <div className="flex items-center justify-between mb-6">
              <h2 className="text-lg font-semibold text-dark-100 flex items-center gap-2">
                <Plus className="w-5 h-5 text-accent-500" />
                {t('servers.add_new_server')}
              </h2>
              <motion.button
                onClick={handleCancel}
                className="p-2 hover:bg-dark-700 rounded-xl text-dark-400 transition-colors"
                whileTap={{ scale: 0.95 }}
              >
                <X className="w-5 h-5" />
              </motion.button>
            </div>
            
            <AnimatePresence>
              {error && (
                <motion.div
                  className="flex items-center gap-3 p-4 mb-6 bg-danger/10 border border-danger/20 rounded-xl text-danger"
                  initial={{ opacity: 0, y: -10 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0, y: -10 }}
                >
                  <AlertTriangle className="w-5 h-5 flex-shrink-0" />
                  <span className="text-sm">{error}</span>
                </motion.div>
              )}
            </AnimatePresence>

            <div className="mb-6 p-4 rounded-xl bg-accent-500/5 border border-accent-500/20">
              <div className="flex items-center gap-2 mb-2">
                <ShieldCheck className="w-5 h-5 text-accent-500" />
                <h3 className="text-sm font-semibold text-dark-100">{t('servers.installer_token_title')}</h3>
              </div>
              <p className="text-xs text-dark-400 mb-3">{t('servers.installer_token_subtitle')}</p>
              {installerToken ? (
                <>
                  <textarea
                    readOnly
                    value={installerToken}
                    className="input font-mono text-xs break-all resize-none w-full min-h-[88px] mb-3"
                    onClick={(e) => (e.target as HTMLTextAreaElement).select()}
                  />
                  <motion.button
                    type="button"
                    onClick={handleCopyToken}
                    className={`btn text-sm ${tokenCopied ? 'bg-success/20 text-success border-success/30' : 'btn-secondary'}`}
                    whileTap={{ scale: 0.98 }}
                  >
                    {tokenCopied ? (
                      <><Check className="w-4 h-4" />{t('servers.copied')}</>
                    ) : (
                      <><Copy className="w-4 h-4" />{t('servers.copy_installer_token')}</>
                    )}
                  </motion.button>
                  <details className="mt-3 text-xs text-dark-300">
                    <summary className="cursor-pointer text-dark-200 font-medium">{t('servers.install_steps_title')}</summary>
                    <ol className="list-decimal list-inside mt-2 space-y-1 text-dark-400">
                      <li>{t('servers.install_step_1')}</li>
                      <li>{t('servers.install_step_2')}</li>
                      <li>{t('servers.install_step_3')}</li>
                      <li>{t('servers.install_step_4')}</li>
                    </ol>
                  </details>
                </>
              ) : (
                <div className="flex items-center gap-2 text-dark-400 text-sm">
                  <Loader2 className="w-4 h-4 animate-spin" />
                  {t('common.loading')}
                </div>
              )}
            </div>

            <InstallKeysPanel />

            <form onSubmit={handleSubmit} className="space-y-5" autoComplete="off" data-form-type="other">
              <div>
                <label className="block text-sm text-dark-300 mb-2 flex items-center gap-2">
                  <ServerIcon className="w-4 h-4" />
                  {t('servers.server_name')}
                </label>
                <input
                  type="text"
                  value={formData.name}
                  onChange={(e) => setFormData(d => ({ ...d, name: e.target.value }))}
                  placeholder={t('servers.server_name_placeholder')}
                  className="input"
                  required
                />
              </div>
              
              <div>
                <label className="block text-sm text-dark-300 mb-2 flex items-center gap-2">
                  <LinkIcon className="w-4 h-4" />
                  {t('servers.server_host')}
                </label>
                <div className="flex gap-3">
                  <div className="flex-1">
                    <input
                      type="text"
                      value={formData.host}
                      onChange={(e) => setFormData(d => ({ ...d, host: e.target.value }))}
                      placeholder={t('servers.server_host_placeholder')}
                      className="input"
                      required
                    />
                  </div>
                  <div className="w-28">
                    <input
                      type="text"
                      value={formData.port}
                      onChange={(e) => setFormData(d => ({ ...d, port: e.target.value.replace(/\D/g, '') }))}
                      placeholder={t('servers.server_port_placeholder')}
                      className="input text-center"
                    />
                  </div>
                </div>
                <p className="text-xs text-dark-500 mt-1.5">
                  {t('servers.server_host_hint')}
                </p>
              </div>

              <div>
                <label className="block text-sm text-dark-300 mb-2 flex items-center gap-2">
                  <Globe className="w-4 h-4" />
                  {t('servers.proxy_label')}
                </label>
                <input
                  type="text"
                  value={formData.proxy}
                  onChange={(e) => setFormData(d => ({ ...d, proxy: e.target.value }))}
                  placeholder="ip:port@login:pass"
                  className="input"
                  autoComplete="off"
                />
                <p className="text-xs text-dark-500 mt-1.5">
                  {t('servers.proxy_hint')}
                </p>
              </div>

              <div>
                <label className="block text-sm text-dark-300 mb-2 flex items-center gap-2">
                  <Folder className="w-4 h-4" />
                  {t('servers.folder_label')}
                </label>
                <FolderChips
                  folders={folderOptions}
                  value={formData.folder}
                  onChange={(folder) => setFormData(d => ({ ...d, folder }))}
                  disabled={primaryStatus === 'running'}
                />
              </div>

              {/* Авторазвёртывание по SSH */}
              <div className="rounded-xl border border-dark-700/50 bg-dark-800/30 overflow-hidden">
                <label className="flex items-center gap-3 p-4 cursor-pointer">
                  <Checkbox
                    checked={deploy.enabled}
                    onChange={(e) => {
                      const enabled = e.target.checked
                      setDeploy(d => ({ ...d, enabled }))
                      if (!enabled) {
                        setExtras([])
                        setPrimaryStatus('idle')
                        setDeployLog([])
                      }
                    }}
                  />
                  <Rocket className="w-4 h-4 text-accent-500 flex-shrink-0" />
                  <div>
                    <span className="text-sm font-medium text-dark-100">{t('servers.deploy_title')}</span>
                    <p className="text-xs text-dark-500">{t('servers.deploy_subtitle')}</p>
                  </div>
                </label>

                <AnimatePresence>
                  {deploy.enabled && (
                    <motion.div
                      className="px-4 pb-4 pt-4 border-t border-dark-700/50 overflow-hidden"
                      initial={{ height: 0, opacity: 0 }}
                      animate={{ height: 'auto', opacity: 1 }}
                      exit={{ height: 0, opacity: 0 }}
                      transition={{ duration: 0.15 }}
                    >
                      <DeployTargetFields
                        deploy={deploy}
                        onChange={patchDeploy}
                        remnaCertProfiles={remnaCertProfiles}
                        haproxyProfiles={haproxyProfiles}
                        firewallProfiles={firewallProfiles}
                        dnatProfiles={dnatProfiles}
                        nginxProfiles={nginxProfiles}
                        wildcardCerts={wildcardCerts}
                        reloadPresets={reloadPresets}
                        savingCert={savingCert}
                        onSaveCert={handleSaveCert}
                        onDeleteCert={handleDeleteCert}
                        savingReloadPreset={savingReloadPreset}
                        onSaveReloadPreset={handleSaveReloadPreset}
                        onDeleteReloadPreset={handleDeleteReloadPreset}
                        rootPasswordSaved={rootPasswordSaved}
                        savingRootPassword={savingRootPassword}
                        onSaveRootPassword={handleSaveRootPassword}
                        onDeleteRootPassword={handleDeleteRootPassword}
                        footerSlot={
                          <>
                            <ManualInstallBlock
                              open={manualOpen}
                              onToggle={() => setManualOpen(v => !v)}
                              command={manualCommand}
                              loading={manualCommandLoading}
                              onWait={waitManualPrimary}
                              disabled={isDeploying}
                            />
                            <button
                              type="button"
                              onClick={addExtra}
                              disabled={isDeploying}
                              className="btn btn-secondary text-sm w-full mt-2"
                            >
                              <PlusCircle className="w-4 h-4" />
                              {t('servers.deploy_add_extra')}
                            </button>
                          </>
                        }
                      />
                    </motion.div>
                  )}
                </AnimatePresence>
              </div>

              {/* Extras */}
              {deploy.enabled && extras.length > 0 && (
                <div className="space-y-3">
                  <AnimatePresence>
                    {extras.map((target, idx) => (
                      <ExtraServerCard
                        key={target.id}
                        index={idx}
                        target={target}
                        onChange={(patch) => updateExtra(target.id, patch)}
                        onDeployChange={(patch) => updateExtraDeploy(target.id, patch)}
                        onRemove={() => removeExtra(target.id)}
                        onRetry={() => retryExtra(target.id)}
                        onAddAnother={addExtra}
                        folders={folderOptions}
                        remnaCertProfiles={remnaCertProfiles}
                        haproxyProfiles={haproxyProfiles}
                        firewallProfiles={firewallProfiles}
                        dnatProfiles={dnatProfiles}
                        nginxProfiles={nginxProfiles}
                        wildcardCerts={wildcardCerts}
                        reloadPresets={reloadPresets}
                        savingCert={savingCert}
                        onSaveCert={handleSaveCert}
                        onDeleteCert={handleDeleteCert}
                        savingReloadPreset={savingReloadPreset}
                        onSaveReloadPreset={handleSaveReloadPreset}
                        onDeleteReloadPreset={handleDeleteReloadPreset}
                        rootPasswordSaved={rootPasswordSaved}
                        savingRootPassword={savingRootPassword}
                        onSaveRootPassword={handleSaveRootPassword}
                        onDeleteRootPassword={handleDeleteRootPassword}
                        disabled={isDeploying}
                      />
                    ))}
                  </AnimatePresence>
                </div>
              )}

              {/* Primary deploy log + status */}
              {deploy.enabled && (deployLog.length > 0 || primaryStatus === 'running') && (
                <div className="rounded-xl bg-dark-900/70 border border-dark-700/50 p-3">
                  <div className="flex items-center justify-between mb-2 text-xs">
                    <div className="flex items-center gap-2 text-dark-400">
                      {primaryStatus === 'running'
                        ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        : <Terminal className="w-3.5 h-3.5" />}
                      {t('servers.deploy_log')}
                      <span className="text-dark-500">— {formData.name.trim() || formData.host || t('servers.deploy_primary')}</span>
                    </div>
                    {primaryStatus === 'success' && (
                      <span className="flex items-center gap-1 text-success">
                        <CheckCircle2 className="w-3.5 h-3.5" />
                        {t('servers.deploy_extra_ok')}
                      </span>
                    )}
                    {primaryStatus === 'error' && (
                      <span className="flex items-center gap-1 text-danger">
                        <XCircle className="w-3.5 h-3.5" />
                        {t('servers.deploy_extra_failed')}
                      </span>
                    )}
                  </div>
                  <pre
                    ref={deployLogRef}
                    className="text-2xs leading-relaxed font-mono text-dark-300 max-h-64 overflow-auto whitespace-pre-wrap"
                  >
                    {deployLog.join('\n')}
                  </pre>
                  {primaryStatus === 'error' && (
                    <button
                      type="button"
                      onClick={retryPrimary}
                      disabled={isDeploying}
                      className="btn btn-secondary text-sm mt-3"
                    >
                      <Rocket className="w-4 h-4" />
                      {t('servers.deploy_extra_retry')}
                    </button>
                  )}
                </div>
              )}

              <div className="flex gap-3 pt-3">
                <motion.button
                  type="submit"
                  disabled={isSubmitting || isDeploying}
                  className="btn btn-primary"
                  whileTap={{ scale: 0.98 }}
                >
                  {isSubmitting || isDeploying ? (
                    <Loader2 className="w-4 h-4 animate-spin" />
                  ) : deploy.enabled ? (
                    <>
                      <Rocket className="w-4 h-4" />
                      {extras.length > 0
                        ? t('servers.deploy_btn_multi', { count: 1 + extras.filter(e => e.status !== 'success').length })
                        : t('servers.deploy_btn')}
                    </>
                  ) : (
                    t('servers.add_server')
                  )}
                </motion.button>
                <motion.button
                  type="button"
                  onClick={handleCancel}
                  disabled={isDeploying}
                  className="btn btn-secondary"
                  whileTap={{ scale: 0.98 }}
                >
                  {t('common.cancel')}
                </motion.button>
              </div>
            </form>
          </motion.div>
        )}
      </AnimatePresence>

      {/* Server list */}
      {filteredServers.length === 0 ? (
        isSearching ? (
          <motion.div
            className="card text-center py-16"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            key="no-results"
          >
            <Search className="w-12 h-12 text-dark-500 mx-auto mb-3" />
            <p className="text-dark-400">{t('common.no_results')}</p>
          </motion.div>
        ) : (
          <motion.div
            className="card text-center py-16"
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            key="empty"
          >
            <motion.div
              animate={{ y: [0, -6, 0] }}
              transition={{ duration: 2.5, repeat: Infinity, ease: 'easeInOut' }}
            >
              <ServerIcon className="w-16 h-16 text-dark-500 mx-auto mb-4" />
            </motion.div>
            <p className="text-dark-400 mb-4">{t('servers.no_servers')}</p>
            <motion.button
              onClick={() => setShowForm(true)}
              className="btn btn-primary mx-auto"
              whileTap={{ scale: 0.97 }}
            >
              <Plus className="w-4 h-4" />
              {t('servers.add_first_server')}
            </motion.button>
          </motion.div>
        )
      ) : (
        <DndContext {...board.dndContextProps(folderNames, !isSearching)}>
          <div className="space-y-4">
            <SortableContext items={folderSortableIds} strategy={verticalListSortingStrategy}>
              {folderNames.map(name => {
                const members = groupedServers.get(name) ?? NO_SERVERS
                return (
                  <SortableFolder
                    key={name}
                    name={name}
                    collapsed={!isSearching && collapsedFolders.has(name)}
                    isDropTarget={board.isDropTarget(name)}
                    onToggle={() => toggleFolderCollapsed(name)}
                    onRename={() => board.openRenameFolder(name)}
                    onDelete={() => board.deleteFolder(name)}
                    badges={
                      <FolderStatusCounts
                        servers={activeByFolder.get(name) ?? NO_SERVERS}
                        disabled={disabledByFolder.get(name)?.length ?? 0}
                      />
                    }
                  >
                    {members.length > 0 ? (
                      renderServerGrid(name, members)
                    ) : (
                      <div className="py-6 text-center text-dark-500 text-xs">{t('dashboard.no_servers')}</div>
                    )}
                  </SortableFolder>
                )
              })}
            </SortableContext>

            <UnfolderDropZone
              isOver={board.isDropTarget(null)}
              hasServers={unfolderedServers.length > 0}
              hasFolders={folderNames.length > 0}
            >
              {renderServerGrid(null, unfolderedServers)}
            </UnfolderDropZone>
          </div>

          <DragOverlay>
            {activeServer && (
              <div className="opacity-90 rounded-2xl shadow-2xl shadow-accent-500/20 ring-2 ring-accent-500/30">
                <ServerListCard {...cardStateOf(activeServer)} />
              </div>
            )}
            {board.activeFolderName && (
              <FolderDragPreview
                name={board.activeFolderName}
                count={(groupedServers.get(board.activeFolderName) ?? NO_SERVERS).length}
              />
            )}
          </DragOverlay>
        </DndContext>
      )}

      <FolderDialogs board={board} existingFolders={folderNames} />

    </motion.div>
  )
}
