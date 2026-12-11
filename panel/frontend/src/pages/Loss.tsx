import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import { motion } from 'framer-motion'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { ArrowDown, ArrowUp, ArrowUpDown, ChevronDown, ChevronRight, EyeOff, ListChecks, Loader2, Radar, Replace, Search, Trash2 } from 'lucide-react'
import {
  lossApi,
  type BackendEditJob,
  type LossCheckResult,
  type LossRelay,
  type LossSettingsData,
  type LossSettingsUpdate,
  type LossTarget,
  type QuarantineOverview,
} from '../api/client'
import { useServersStore } from '../stores/serversStore'
import { useAutoRefresh } from '../hooks/useAutoRefresh'
import LossProbeBadge from '../components/ui/LossProbeBadge'
import { Checkbox } from '../components/ui/Checkbox'
import { Toggle } from '../components/ui/Toggle'
import { ServerSelector } from '../components/ssh/ServerSelector'
import BackendEditModal from '../components/loss/BackendEditModal'
import BatchEditModal, { type BatchMode } from '../components/loss/BatchEditModal'
import ActivityStrip, { isJobRunning, type RunningCheck } from '../components/loss/ActivityStrip'
import LossSettings from '../components/loss/LossSettings'
import QuarantineBlock, { useMergePorts } from '../components/loss/QuarantineBlock'
import { RelayWaysCard } from '../components/loss/RelayWays'
import type { BackendAddress, ExemptAddress } from '../components/loss/quarantineGroups'
import {
  REPLACE_PCT,
  describeTargets,
  isLossy,
  nextSort,
  reserveExitOf,
  sortTargets,
  type SortKey,
  type TargetRow,
  type TargetSort,
} from '../components/loss/targetSort'
import TraceModal from '../components/loss/TraceModal'
import { readStorage, writeStorage } from '../utils/storage'

// Нода обновляет окно каждые 2 с, панель собирает метрики раз в ~10 с
// Столбцы, по которым таблицу адресов упорядочивает нажатие на заголовок
const SORT_COLUMNS: SortKey[] = ['address', 'worst', 'relays', 'episode']
const REFRESH_INTERVAL_MS = 10_000
// Пока задание идёт — полоска обновляется часто, иначе только подхватывает новые
const JOBS_ACTIVE_INTERVAL_MS = 2_000
const JOBS_IDLE_INTERVAL_MS = 15_000
// Завершённое задание висит в полоске, пока его не закроют, но не дольше этого
const FINISHED_JOB_VISIBLE_SEC = 30 * 60
const DISMISSED_JOBS_KEY = 'loss_dismissed_jobs'
const DISMISSED_JOBS_KEEP = 50

function readDismissed(): Set<string> {
  try {
    return new Set(JSON.parse(readStorage(DISMISSED_JOBS_KEY) ?? '[]'))
  } catch {
    return new Set()
  }
}

const inputCls = 'w-full px-3 py-2 bg-dark-800 border border-dark-700 rounded-lg text-sm text-dark-100 placeholder-dark-500 focus:outline-none focus:border-accent-500/50'

// Ключ строки `ip:port` для IPv6 неоднозначен — в список исключений IPv6 идёт в скобках.
// Без порта запись покрывает адрес на всех портах
function endpointText({ ip, port }: ExemptAddress): string {
  if (port === null) return ip
  return ip.includes(':') ? `[${ip}]:${port}` : `${ip}:${port}`
}

// Релей, который не слышит сервер со своего выходного адреса, ведёт его через запасной: клиенты его не теряют
function RelayLoss({ relay, exit }: { relay: LossRelay; exit: string | undefined }) {
  const { t } = useTranslation()
  if (exit === undefined) return <LossProbeBadge probe={relay} />
  return (
    <span className="px-2 py-0.5 rounded text-xs font-medium border whitespace-nowrap bg-accent-500/10 text-accent-400 border-accent-500/20">
      {t('loss.reserve_cell', { ip: exit })}
    </span>
  )
}

function errorDetail(err: unknown): string | undefined {
  const detail = (err as { response?: { data?: { detail?: unknown } } }).response?.data?.detail
  return typeof detail === 'string' ? detail : undefined
}

export default function Loss() {
  const { t } = useTranslation()
  const { servers, fetchServers } = useServersStore()
  const [targets, setTargets] = useState<LossTarget[] | null>(null)
  const [quarantine, setQuarantine] = useState<QuarantineOverview | null>(null)
  const [showAll, setShowAll] = useState(false)
  const [mergePorts, setMergePorts] = useMergePorts()
  // Только в памяти вкладки: сохранённый фильтр при следующем заходе молча спрятал бы новую проблему,
  // а забытая остановка обновления показывала бы вчерашние потери
  const [sort, setSort] = useState<TargetSort | null>(null)
  const [onlyReplace, setOnlyReplace] = useState(false)
  const [autoRefresh, setAutoRefresh] = useState(true)
  const [expanded, setExpanded] = useState<Set<string>>(new Set())

  const [checkTarget, setCheckTarget] = useState('')
  // null — выбор ещё не трогали: по умолчанию проверяют все релеи
  const [selectedIds, setSelectedIds] = useState<number[] | null>(null)
  const [checking, setChecking] = useState(false)
  const [checkResult, setCheckResult] = useState<{ ip: string; port: number; results: LossCheckResult[] } | null>(null)
  const checkBlockRef = useRef<HTMLDivElement>(null)
  const [editing, setEditing] = useState<BackendAddress | null>(null)
  const [tracing, setTracing] = useState<{ serverId: number; serverName: string; target: string } | null>(null)
  const [batch, setBatch] = useState<{ mode: BatchMode; targets: LossTarget[] } | null>(null)
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [jobs, setJobs] = useState<BackendEditJob[]>([])
  const [dismissed, setDismissed] = useState<Set<string>>(readDismissed)
  const [runningCheck, setRunningCheck] = useState<RunningCheck | null>(null)
  // null, пока не загружены: сохранение с пустыми списками стёрло бы настроенные исключения
  const [settings, setSettings] = useState<LossSettingsData | null>(null)
  const [settingsLoadFailed, setSettingsLoadFailed] = useState(false)

  // Таблица и блок отключённых адресов обновляются вместе; сбой одного запроса второму не мешает
  const fetchOverview = useCallback(async () => {
    const [overview, quarantineView] = await Promise.allSettled([lossApi.overview(), lossApi.quarantine()])
    if (overview.status === 'fulfilled') setTargets(overview.value.data.targets)
    else setTargets(prev => prev ?? [])
    if (quarantineView.status === 'fulfilled') setQuarantine(quarantineView.value.data)
  }, [])

  useEffect(() => {
    lossApi.settings()
      .then(({ data }) => setSettings(data))
      .catch(() => setSettingsLoadFailed(true))
  }, [])

  const saveSettings = async (next: LossSettingsUpdate, successMessage: string): Promise<boolean> => {
    try {
      const { data } = await lossApi.updateSettings(next)
      setSettings(data)
      toast.success(successMessage)
      fetchOverview()
      return true
    } catch (err) {
      const detail = errorDetail(err)
      toast.error(detail ? `${t('loss.settings_save_failed')}: ${detail}` : t('loss.settings_save_failed'))
      return false
    }
  }

  // Кнопки строк правят одну запись настроек. Настройки перед этим перечитываются:
  // вкладка, открытая до чужой правки, иначе вернула бы прежние режим автоотключения и списки
  const patchSettings = async (
    patch: (fresh: LossSettingsData) => LossSettingsUpdate,
    successMessage: string,
  ): Promise<boolean> => {
    try {
      const { data: fresh } = await lossApi.settings()
      return await saveSettings(patch(fresh), successMessage)
    } catch {
      toast.error(t('loss.settings_save_failed'))
      return false
    }
  }

  const hideTarget = async ({ target, members }: TargetRow) => {
    if (!settings) return
    const endpoint = endpointText({ ip: target.ip, port: mergePorts ? null : target.port })
    // Строка с галочкой «только полные потери» скрывается целиком — запись заменяется
    const saved = await patchSettings(
      fresh => ({
        ...fresh,
        excluded_targets: [
          ...fresh.excluded_targets.filter(item => item.target !== endpoint),
          { target: endpoint, total_only: false },
        ],
      }),
      t('loss.target_hidden', { target: endpoint }),
    )
    if (!saved) return
    setPicked(prev => {
      const next = new Set(prev)
      for (const member of members) next.delete(member.target)
      return next
    })
  }

  const exemptFromQuarantine = (address: ExemptAddress) => {
    if (!settings) return
    const endpoint = endpointText(address)
    patchSettings(
      fresh => ({
        ...fresh,
        quarantine: {
          ...fresh.quarantine,
          exempt_targets: [...new Set([...fresh.quarantine.exempt_targets, endpoint])],
        },
      }),
      t('loss.quarantine_exempted', { target: endpoint }),
    )
  }

  // Остановка касается только обновления по времени: после своей правки страница перечитывается
  useAutoRefresh(fetchOverview, { customInterval: REFRESH_INTERVAL_MS, enabled: autoRefresh })

  const toggleAutoRefresh = () => {
    // Включили обратно — свежие данные сразу, а не через интервал
    if (!autoRefresh) fetchOverview()
    setAutoRefresh(!autoRefresh)
  }

  // Задания, которые видели идущими: их завершение — повод сразу перечитать таблицу
  const runningJobIds = useRef<Set<string>>(new Set())

  const fetchJobs = useCallback(async () => {
    try {
      const { data } = await lossApi.jobs()
      setJobs(data.jobs)
      let finished = false
      for (const job of data.jobs) {
        if (isJobRunning(job)) runningJobIds.current.add(job.id)
        else if (runningJobIds.current.delete(job.id)) finished = true
      }
      if (finished) fetchOverview()
    } catch { /* полоска покажет прошлое состояние до следующего опроса */ }
  }, [fetchOverview])

  const anyJobRunning = jobs.some(isJobRunning)
  useAutoRefresh(fetchJobs, { customInterval: anyJobRunning ? JOBS_ACTIVE_INTERVAL_MS : JOBS_IDLE_INTERVAL_MS })

  const visibleJobs = useMemo(() => {
    const now = Date.now() / 1000
    return jobs.filter(job =>
      isJobRunning(job)
      || (!dismissed.has(job.id) && now - (job.finished_at ?? job.created_at) < FINISHED_JOB_VISIBLE_SEC))
  }, [jobs, dismissed])

  const dismissJob = (id: string) => {
    setDismissed(prev => {
      const next = new Set([...prev, id])
      writeStorage(DISMISSED_JOBS_KEY, JSON.stringify([...next].slice(-DISMISSED_JOBS_KEEP)))
      return next
    })
  }

  const onJobStarted = (job: BackendEditJob) => {
    runningJobIds.current.add(job.id)
    setJobs(prev => [job, ...prev.filter(existing => existing.id !== job.id)])
    setPicked(new Set())
  }

  useEffect(() => {
    fetchServers()
  }, [fetchServers])

  const activeServers = useMemo(() => servers.filter(s => s.is_active), [servers])

  const relayIds = useMemo(() => {
    const ids = new Set<number>()
    for (const target of targets ?? []) for (const relay of target.relays) ids.add(relay.server_id)
    return [...ids]
  }, [targets])

  const effectiveSelection = selectedIds ?? relayIds
  const rows = useMemo(
    () => describeTargets((targets ?? []).filter(target => showAll || isLossy(target.worst_loss)), mergePorts),
    [targets, showAll, mergePorts],
  )
  const replaceRows = useMemo(() => rows.filter(row => row.needsReplacing), [rows])
  const visible = useMemo(() => sortTargets(onlyReplace ? replaceRows : rows, sort), [rows, replaceRows, onlyReplace, sort])
  // Правка профилей — только IPv4: DNAT других адресов не держит. Галочки стоят на адресах ip:порт,
  // поэтому переключение «Не различать порты» выбор не сбрасывает
  const editable = useMemo(
    () => visible.flatMap(row => row.members).filter(target => target.ip.includes('.')),
    [visible],
  )
  // В правку уходит только отмеченное на экране. Адрес, ушедший из таблицы (потери прошли, а
  // «показать все» выключено), галочку не теряет, но в счёт и в окно правки не попадает
  const pickedTargets = useMemo(() => editable.filter(target => picked.has(target.target)), [editable, picked])
  const allPicked = editable.length > 0 && pickedTargets.length === editable.length

  const togglePicked = (members: LossTarget[]) => {
    setPicked(prev => {
      const next = new Set(prev)
      const allOn = members.every(({ target }) => next.has(target))
      for (const { target } of members) {
        if (allOn) next.delete(target)
        else next.add(target)
      }
      return next
    })
  }

  const togglePickAll = () => {
    setPicked(prev => {
      const next = new Set(prev)
      for (const { target } of editable) {
        if (allPicked) next.delete(target)
        else next.add(target)
      }
      return next
    })
  }

  const toggleExpanded = (key: string) => {
    setExpanded(prev => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  const prefillCheck = (target: string) => {
    setCheckTarget(target)
    checkBlockRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }

  const runCheck = async (e: FormEvent) => {
    e.preventDefault()
    if (!checkTarget.trim() || effectiveSelection.length === 0) return
    setChecking(true)
    setRunningCheck({ target: checkTarget.trim(), nodes: effectiveSelection.length })
    try {
      const { data } = await lossApi.check(checkTarget.trim(), effectiveSelection)
      setCheckResult(data)
    } catch (err) {
      const detail = errorDetail(err)
      toast.error(detail ? `${t('loss.check_failed')}: ${detail}` : t('loss.check_failed'))
    } finally {
      setChecking(false)
      setRunningCheck(null)
    }
  }

  const levelName = (level: number) => t(`loss.level_${level}`)

  return (
    <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className={`space-y-6 ${pickedTargets.length > 0 ? 'pb-24' : ''}`}>
      <div className="flex items-center gap-3">
        <div className="w-10 h-10 rounded-xl bg-gradient-to-br from-accent-500/20 to-accent-600/20 flex items-center justify-center border border-accent-500/20">
          <Radar className="w-5 h-5 text-accent-400" />
        </div>
        <div>
          <h1 className="text-2xl font-bold text-dark-100">{t('loss.title')}</h1>
          <p className="text-sm text-dark-400">{t('loss.subtitle')}</p>
        </div>
        <span title={t('loss.auto_refresh_hint')} className="ml-auto flex items-center gap-2 text-xs text-dark-400">
          {t('loss.auto_refresh')}
          <Toggle on={autoRefresh} onClick={toggleAutoRefresh} title={t('loss.auto_refresh')} />
        </span>
      </div>

      <ActivityStrip jobs={visibleJobs} check={runningCheck} onDismiss={dismissJob} />

      <QuarantineBlock
        view={quarantine}
        targets={targets}
        lossThreshold={settings?.quarantine.loss_threshold ?? null}
        sustainedSeconds={settings?.quarantine.sustained_seconds ?? null}
        canExempt={settings !== null}
        mergePorts={mergePorts}
        onMergePortsChange={setMergePorts}
        onReleased={fetchOverview}
        onExempt={exemptFromQuarantine}
        onEdit={setEditing}
      />

      <div className="bg-dark-900/50 rounded-xl border border-dark-800/50">
        <div className="flex items-center justify-between gap-3 px-4 py-3 border-b border-dark-800/50 flex-wrap">
          <h2 className="text-sm font-medium text-dark-200">{t('loss.overview_title')}</h2>
          <div className="flex items-center gap-4 flex-wrap">
            {targets && targets.length > 0 && (
              <>
                <label title={t('loss.merge_ports_hint')} className="flex items-center gap-2 text-xs text-dark-400 cursor-pointer">
                  <Checkbox checked={mergePorts} onChange={e => setMergePorts(e.target.checked)} />
                  {t('loss.merge_ports')}
                </label>
                <label className="flex items-center gap-2 text-xs text-dark-400 cursor-pointer">
                  <Checkbox checked={showAll} onChange={e => setShowAll(e.target.checked)} />
                  {t('loss.show_all', { count: targets.length })}
                </label>
                <button
                  type="button"
                  aria-pressed={onlyReplace}
                  title={t('loss.replace_needed_hint', { pct: REPLACE_PCT })}
                  onClick={() => setOnlyReplace(!onlyReplace)}
                  className={`flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs transition-colors ${
                    onlyReplace ? 'bg-danger/15 text-danger' : 'text-dark-400 hover:text-dark-200 hover:bg-dark-800/60'
                  }`}
                >
                  <Replace className="w-3.5 h-3.5" /> {t('loss.replace_needed', { count: replaceRows.length })}
                </button>
              </>
            )}
            <button
              onClick={() => setBatch({ mode: 'replace', targets: pickedTargets })}
              className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs text-accent-400 hover:bg-accent-500/10 transition-colors"
            >
              <ListChecks className="w-3.5 h-3.5" /> {t('loss.batch_replace_open')}
            </button>
          </div>
        </div>

        {targets === null ? (
          <div className="flex items-center justify-center py-12">
            <Loader2 className="w-6 h-6 text-accent-400 animate-spin" />
          </div>
        ) : targets.length === 0 ? (
          <p className="text-center text-sm text-dark-500 py-10 px-4">{t('loss.no_data')}</p>
        ) : rows.length === 0 ? (
          <p className="text-center text-sm text-dark-500 py-10 px-4">{t('loss.all_clean', { count: targets.length })}</p>
        ) : visible.length === 0 ? (
          <p className="text-center text-sm text-dark-500 py-10 px-4">{t('loss.replace_none')}</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs text-dark-500">
                  <th className="pl-4 py-2 w-8">
                    {editable.length > 0 && (
                      <Checkbox
                        checked={allPicked}
                        indeterminate={!allPicked && pickedTargets.length > 0}
                        onChange={togglePickAll}
                      />
                    )}
                  </th>
                  {SORT_COLUMNS.map(key => {
                    const active = sort?.key === key
                    const SortIcon = !active ? ArrowUpDown : sort.descending ? ArrowDown : ArrowUp
                    return (
                      <th
                        key={key}
                        className="px-4 py-2 font-medium"
                        aria-sort={!active ? 'none' : sort.descending ? 'descending' : 'ascending'}
                      >
                        <button
                          type="button"
                          title={t('loss.sort_hint')}
                          onClick={() => setSort(prev => nextSort(prev, key))}
                          className={`inline-flex items-center gap-1 transition-colors hover:text-dark-200 ${active ? 'text-accent-300' : ''}`}
                        >
                          {t(`loss.col_${key}`)}
                          <SortIcon className={`w-3 h-3 ${active ? '' : 'text-dark-600'}`} />
                        </button>
                      </th>
                    )
                  })}
                  <th className="px-4 py-2" />
                </tr>
              </thead>
              <tbody>
                {visible.map(row => {
                  const { target, members, lossyRelays, relayCount, worstRelay, worstExit, disabledRelays } = row
                  const isOpen = expanded.has(target.target)
                  const pickedCount = members.filter(member => picked.has(member.target)).length
                  return (
                    <Fragment key={target.target}>
                      <tr
                        className="border-t border-dark-800/50 hover:bg-dark-800/30 cursor-pointer"
                        onClick={e => {
                          if ((e.target as HTMLElement).closest('button, input, label')) return
                          toggleExpanded(target.target)
                        }}
                      >
                        <td className="pl-4 py-2">
                          {target.ip.includes('.') && (
                            <Checkbox
                              checked={pickedCount === members.length}
                              indeterminate={pickedCount > 0 && pickedCount < members.length}
                              onChange={() => togglePicked(members)}
                              onClick={e => e.stopPropagation()}
                            />
                          )}
                        </td>
                        <td className="px-4 py-2 whitespace-nowrap">
                          <div className="flex items-center gap-2">
                            {isOpen ? <ChevronDown className="w-4 h-4 text-dark-500" /> : <ChevronRight className="w-4 h-4 text-dark-500" />}
                            <div>
                              <div className="font-mono text-dark-100">
                                {target.target}
                                {mergePorts && (
                                  <span className="ml-2 text-xs text-dark-500">
                                    {members.map(member => member.port).sort((a, b) => a - b).map(port => `:${port}`).join(', ')}
                                  </span>
                                )}
                              </div>
                              <div className="text-xs text-dark-500">
                                {target.owner ?? t('loss.owner_unknown')}
                                {target.total_only && <span title={t('loss.total_only_hint')}> · {t('loss.total_only_mark')}</span>}
                                {disabledRelays > 0 && (
                                  <span className="ml-2 px-1.5 rounded text-2xs font-medium bg-warning/10 text-warning border border-warning/20">
                                    {t('loss.quarantined_relays', { count: disabledRelays })}
                                  </span>
                                )}
                              </div>
                            </div>
                          </div>
                        </td>
                        <td className="px-4 py-2"><RelayLoss relay={worstRelay} exit={worstExit} /></td>
                        <td className="px-4 py-2 text-dark-300 whitespace-nowrap">
                          {t('loss.relays_lossy', { lossy: lossyRelays, total: relayCount })}
                        </td>
                        <td className="px-4 py-2 text-xs whitespace-nowrap">
                          {target.episode
                            ? <span className="px-2 py-0.5 rounded border bg-warning/10 text-warning border-warning/20">{levelName(target.episode.level)}</span>
                            : <span className="text-dark-500">—</span>}
                        </td>
                        <td className="px-4 py-2 text-right whitespace-nowrap">
                          {target.ip.includes('.') && (
                            <button
                              onClick={() => setEditing(target)}
                              className="px-2.5 py-1 rounded-lg text-xs text-accent-400 hover:bg-accent-500/10 transition-colors"
                            >
                              {t('loss.edit_open')}
                            </button>
                          )}
                          <button
                            onClick={() => prefillCheck(members[0].target)}
                            className="px-2.5 py-1 rounded-lg text-xs text-accent-400 hover:bg-accent-500/10 transition-colors"
                          >
                            {t('loss.check_this')}
                          </button>
                          {settings && (
                            <button
                              onClick={() => hideTarget(row)}
                              title={t('loss.hide_target_hint')}
                              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs text-dark-400 hover:text-dark-200 hover:bg-dark-800/60 transition-colors"
                            >
                              <EyeOff className="w-3.5 h-3.5" /> {t('loss.hide_target')}
                            </button>
                          )}
                        </td>
                      </tr>
                      {isOpen && members.flatMap(member => member.relays.map(relay => (
                        <tr key={`${member.target}@${relay.server_id}`} className="bg-dark-900/30 text-xs">
                          <td />
                          <td className="px-4 py-1.5 pl-10 text-dark-300">
                            {relay.name}
                            {mergePorts && <span className="ml-2 font-mono text-dark-500">:{member.port}</span>}
                          </td>
                          <td className="px-4 py-1.5"><RelayLoss relay={relay} exit={reserveExitOf(member, relay)} /></td>
                          <td className="px-4 py-1.5 text-dark-500" colSpan={2}>
                            <span className="inline-flex items-center gap-3 flex-wrap">
                              {t('loss.samples', { count: relay.samples })}
                              <RelayWaysCard serverId={relay.server_id} serverName={relay.name} target={member.target}>
                                <span className="text-dark-300 underline decoration-dotted decoration-dark-500 underline-offset-4 cursor-help">
                                  {t('loss.ways_open')}
                                </span>
                              </RelayWaysCard>
                            </span>
                          </td>
                          <td className="px-4 py-1.5 text-right">
                            <button
                              onClick={() => setTracing({ serverId: relay.server_id, serverName: relay.name, target: member.target })}
                              className="px-2.5 py-1 rounded-lg text-xs text-accent-400 hover:bg-accent-500/10 transition-colors"
                            >
                              {t('loss.trace_open')}
                            </button>
                          </td>
                        </tr>
                      )))}
                    </Fragment>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div ref={checkBlockRef} className="bg-dark-900/50 rounded-xl border border-dark-800/50 p-4 space-y-4">
        <div>
          <h2 className="text-sm font-medium text-dark-200">{t('loss.check_title')}</h2>
          <p className="text-xs text-dark-500 mt-1">{t('loss.check_hint')}</p>
        </div>
        <form onSubmit={runCheck} className="flex flex-col sm:flex-row gap-3">
          <input
            type="text"
            value={checkTarget}
            onChange={e => setCheckTarget(e.target.value)}
            placeholder="62.50.146.225:8443"
            className={`${inputCls} font-mono sm:max-w-xs`}
          />
          <button
            type="submit"
            disabled={checking || !checkTarget.trim() || effectiveSelection.length === 0}
            className="flex items-center justify-center gap-2 px-4 py-2 rounded-lg text-sm font-medium bg-accent-600 hover:bg-accent-500 text-white transition-colors disabled:opacity-40"
          >
            {checking ? <Loader2 className="w-4 h-4 animate-spin" /> : <Search className="w-4 h-4" />}
            {t('loss.check_run', { count: effectiveSelection.length })}
          </button>
        </form>

        <ServerSelector servers={activeServers} selectedIds={effectiveSelection} onChange={setSelectedIds} />

        {checkResult && (
          <div className="overflow-x-auto rounded-lg border border-dark-800/50">
            <div className="px-4 py-2 text-xs text-dark-400 border-b border-dark-800/50">
              {t('loss.check_result_for', { target: `${checkResult.ip}:${checkResult.port}` })}
            </div>
            <table className="w-full text-sm">
              <tbody>
                {checkResult.results.map(result => (
                  <tr key={result.server_id} className="border-t border-dark-800/30 first:border-t-0">
                    <td className="px-4 py-2 text-dark-200">{result.name}</td>
                    <td className="px-4 py-2">
                      {result.status === 'ok' && result.loss_pct != null
                        ? <LossProbeBadge probe={{ loss_pct: result.loss_pct, rtt_ms: result.rtt_ms ?? null, samples: result.samples ?? 0, answers: result.answers }} />
                        : <span className="text-xs text-dark-500">{t(`loss.status_${result.status}`)}</span>}
                    </td>
                    <td className="px-4 py-2 text-right">
                      {result.status === 'ok' && (
                        <button
                          onClick={() => setTracing({ serverId: result.server_id, serverName: result.name, target: `${checkResult.ip}:${checkResult.port}` })}
                          className="px-2.5 py-1 rounded-lg text-xs text-accent-400 hover:bg-accent-500/10 transition-colors"
                        >
                          {t('loss.trace_open')}
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <LossSettings
        servers={activeServers}
        settings={settings}
        loadFailed={settingsLoadFailed}
        onSave={next => saveSettings(next, t('loss.settings_saved'))}
      />

      {/* fixed, а не sticky: длинную страницу прокручивает окно, sticky внутри <main> не прилипал.
          По центру области страницы — на десктопе слева статичное меню шириной 18rem */}
      {pickedTargets.length > 0 && (
        <div className="fixed bottom-6 z-40 left-1/2 -translate-x-1/2 lg:left-[calc(50%+9rem)] w-[calc(100vw-2rem)] lg:w-[calc(100vw-22rem)] max-w-4xl flex items-center gap-3 flex-wrap rounded-xl border border-accent-500/30 bg-dark-900/95 backdrop-blur px-4 py-3 shadow-2xl shadow-black/50">
          <span className="text-sm text-dark-200">{t('loss.picked', { count: pickedTargets.length })}</span>
          <button
            onClick={() => setBatch({ mode: 'delete', targets: pickedTargets })}
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm text-danger hover:bg-danger/10 transition-colors"
          >
            <Trash2 className="w-4 h-4" /> {t('loss.batch_delete_open')}
          </button>
          <button
            onClick={() => setBatch({ mode: 'replace', targets: pickedTargets })}
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm text-accent-400 hover:bg-accent-500/10 transition-colors"
          >
            <ListChecks className="w-4 h-4" /> {t('loss.batch_replace_open')}
          </button>
          <button onClick={() => setPicked(new Set())} className="ml-auto btn-tool">
            {t('loss.picked_clear')}
          </button>
        </div>
      )}

      {editing && (
        <BackendEditModal ip={editing.ip} port={editing.port} onClose={() => setEditing(null)} onJobStarted={onJobStarted} />
      )}
      {tracing && (
        <TraceModal
          serverId={tracing.serverId}
          serverName={tracing.serverName}
          target={tracing.target}
          onClose={() => setTracing(null)}
        />
      )}
      {batch && (
        <BatchEditModal mode={batch.mode} targets={batch.targets} onClose={() => setBatch(null)} onJobStarted={onJobStarted} />
      )}
    </motion.div>
  )
}
