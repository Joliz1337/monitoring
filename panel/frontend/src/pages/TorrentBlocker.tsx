import { useEffect, useState, useCallback, useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import ReactApexChart from 'react-apexcharts'
import type { ApexOptions } from 'apexcharts'
import { toast } from 'sonner'
import {
  ShieldBan, Settings, Activity, BarChart3, Ban,
  Play, Save, Loader2, Webhook, Send, Unlock,
} from 'lucide-react'
import { useTorrentBlockerStore } from '../stores/torrentBlockerStore'
import type {
  TorrentBlockerFolderRule, TorrentBlockerServerMode, TorrentBlockerServerRule, TorrentBlockerStatsRange,
} from '../api/client'
import { SecretInput } from '../components/ui/SecretInput'
import { Toggle } from '../components/ui/Toggle'
import { FAQIcon } from '../components/FAQ'
import { BanTargetList, type BanList } from '../components/torrentBlocker/BanTargetList'
import { DestBanSwitch } from '../components/torrentBlocker/DestBanSwitch'

function formatRelative(iso: string | null): string {
  if (!iso) return '—'
  const diff = Date.now() - new Date(iso).getTime()
  const mins = Math.floor(diff / 60000)
  if (mins < 1) return 'just now'
  if (mins < 60) return `${mins}m ago`
  const hours = Math.floor(mins / 60)
  if (hours < 24) return `${hours}h ago`
  return `${Math.floor(hours / 24)}d ago`
}

function formatRemaining(iso: string | null): string {
  if (!iso) return '—'
  const diff = new Date(iso).getTime() - Date.now()
  if (diff <= 0) return '—'
  const mins = Math.floor(diff / 60000)
  if (mins < 1) return '<1m'
  if (mins < 60) return `${mins}m`
  const hours = Math.floor(mins / 60)
  if (hours < 24) return `${hours}h ${mins % 60}m`
  return `${Math.floor(hours / 24)}d ${hours % 24}h`
}

function StatusBadge({ status }: { status: string | null }) {
  if (!status) return <span className="text-dark-500 text-xs">—</span>
  const colors: Record<string, string> = {
    success: 'bg-green-500/20 text-green-400',
    error: 'bg-red-500/20 text-red-400',
    no_reports: 'bg-dark-600/50 text-dark-400',
  }
  return (
    <span className={`px-2 py-0.5 rounded text-xs font-medium ${colors[status] || 'bg-dark-600/50 text-dark-400'}`}>
      {status}
    </span>
  )
}

const RANGES: TorrentBlockerStatsRange[] = ['24h', '7d', '30d']
const MAX_NAMED_SERVERS = 5

export default function TorrentBlocker() {
  const { t, i18n } = useTranslation()
  const store = useTorrentBlockerStore()

  const [localSettings, setLocalSettings] = useState({
    enabled: false,
    poll_interval_minutes: 5,
    ban_duration_minutes: 30,
    server_mode: 'exclude' as TorrentBlockerServerMode,
    excluded_servers: [] as TorrentBlockerServerRule[],
    included_servers: [] as TorrentBlockerServerRule[],
    excluded_folders: [] as TorrentBlockerFolderRule[],
    included_folders: [] as TorrentBlockerFolderRule[],
    dest_ban_enabled: false,
    dest_ban_days: 0,
    folder_auto_add: true,
    webhook_enabled: false,
    webhook_url: '',
    webhook_secret: '',
    webhook_delay_seconds: 60,
  })
  const [saving, setSaving] = useState(false)
  const [testingWebhook, setTestingWebhook] = useState(false)
  const [bansPage, setBansPage] = useState(0)
  const [unbanIp, setUnbanIp] = useState('')
  const [unbanning, setUnbanning] = useState(false)

  const load = useCallback(() => {
    store.fetchSettings()
    store.fetchStatus()
    store.fetchInternalStats()
    store.fetchServers()
  }, [])

  useEffect(() => { load() }, [load])

  useEffect(() => {
    const interval = setInterval(() => {
      if (document.hidden) return
      store.fetchStatus()
      store.fetchInternalStats()
      store.fetchActiveBans(bansPage * 50, 50)
    }, 5000)
    return () => clearInterval(interval)
  }, [bansPage])

  useEffect(() => {
    if (store.settings) {
      setLocalSettings({
        enabled: store.settings.enabled,
        poll_interval_minutes: store.settings.poll_interval_minutes,
        ban_duration_minutes: store.settings.ban_duration_minutes,
        server_mode: store.settings.server_mode ?? 'exclude',
        excluded_servers: store.settings.excluded_servers ?? [],
        included_servers: store.settings.included_servers ?? [],
        excluded_folders: store.settings.excluded_folders ?? [],
        included_folders: store.settings.included_folders ?? [],
        dest_ban_enabled: store.settings.dest_ban_enabled ?? false,
        dest_ban_days: store.settings.dest_ban_days ?? 0,
        folder_auto_add: store.settings.folder_auto_add ?? true,
        webhook_enabled: store.settings.webhook_enabled ?? false,
        webhook_url: store.settings.webhook_url ?? '',
        webhook_secret: store.settings.webhook_secret ?? '',
        webhook_delay_seconds: store.settings.webhook_delay_seconds ?? 60,
      })
    }
  }, [store.settings])

  useEffect(() => {
    store.fetchActiveBans(bansPage * 50, 50)
  }, [bansPage])

  const handleSave = async () => {
    setSaving(true)
    await store.updateSettings(localSettings)
    setSaving(false)
  }

  const handleTestWebhook = async () => {
    setTestingWebhook(true)
    await store.testWebhook(localSettings.webhook_url, localSettings.webhook_secret)
    setTestingWebhook(false)
  }

  const nameServers = (names: string[]) => {
    const shown = names.slice(0, MAX_NAMED_SERVERS).join(', ')
    const rest = names.length - MAX_NAMED_SERVERS
    return rest > 0 ? `${shown} ${t('torrent_blocker.more_servers', { count: rest })}` : shown
  }

  const handleUnban = async (rawIp: string) => {
    const ip = rawIp.trim()
    if (!ip || unbanning) return
    setUnbanning(true)
    const result = await store.unban(ip)
    setUnbanning(false)
    if (!result) {
      toast.error(t('torrent_blocker.unban_error'))
      return
    }
    if (result.lifted === 0) {
      toast.error(t('torrent_blocker.unban_none'))
      return
    }
    setUnbanIp('')
    store.fetchActiveBans(bansPage * 50, 50)
    store.fetchInternalStats()
    const notes = [
      result.failed.length > 0 && t('torrent_blocker.unban_failed_servers', { servers: nameServers(result.failed) }),
      result.whole_ip_only.length > 0
        && t('torrent_blocker.unban_whole_ip_only', { servers: nameServers(result.whole_ip_only) }),
      result.skipped > 0 && t('torrent_blocker.unban_skipped', { count: result.skipped }),
    ].filter(Boolean)
    const message = t('torrent_blocker.unban_done', { ip, lifted: result.lifted, total: result.total })
    if (notes.length === 0) toast.success(message)
    else toast.warning(message, { description: notes.join('. ') })
  }

  const banList: BanList = localSettings.server_mode === 'exclude'
    ? { servers: localSettings.excluded_servers, folders: localSettings.excluded_folders }
    : { servers: localSettings.included_servers, folders: localSettings.included_folders }

  const setBanList = (list: BanList) => {
    setLocalSettings(prev => (prev.server_mode === 'exclude'
      ? { ...prev, excluded_servers: list.servers, excluded_folders: list.folders }
      : { ...prev, included_servers: list.servers, included_folders: list.folders }))
  }

  const outdatedRelays = useMemo(() => {
    const outdated = new Set(store.settings?.dest_ban_unsupported_server_ids ?? [])
    return store.servers.filter(server => outdated.has(server.id)).map(server => server.name)
  }, [store.settings, store.servers])

  const status = store.status
  const stats = store.internalStats
  const statsRange = store.statsRange

  const chart = useMemo(() => {
    const buckets = stats?.buckets || []
    const series = [{
      name: t('torrent_blocker.stats_chart_title'),
      data: buckets.map(b => ({ x: new Date(b.time).getTime(), y: b.count })),
    }]
    const isHourly = statsRange === '24h'
    const lang = i18n.language || 'en'
    const options: ApexOptions = {
      chart: {
        type: 'bar',
        toolbar: { show: false },
        zoom: { enabled: false },
        animations: { enabled: false },
        background: 'transparent',
      },
      theme: { mode: 'dark' },
      colors: ['#22d3ee'],
      plotOptions: {
        bar: { borderRadius: 3, columnWidth: '70%' },
      },
      dataLabels: { enabled: false },
      grid: {
        borderColor: '#343541',
        strokeDashArray: 4,
        xaxis: { lines: { show: false } },
        yaxis: { lines: { show: true } },
      },
      xaxis: {
        type: 'datetime',
        labels: {
          style: { colors: '#8e8ea0', fontSize: '11px' },
          datetimeUTC: false,
          formatter: (_value, timestamp) => {
            const ts = typeof timestamp === 'number' ? timestamp : Number(_value)
            const d = new Date(ts)
            if (isHourly) {
              return d.toLocaleTimeString(lang, { hour: '2-digit', minute: '2-digit' })
            }
            return d.toLocaleDateString(lang, { day: '2-digit', month: 'short' })
          },
        },
        axisBorder: { show: false },
        axisTicks: { show: false },
      },
      yaxis: {
        min: 0,
        forceNiceScale: true,
        labels: {
          style: { colors: '#8e8ea0', fontSize: '11px' },
          formatter: val => `${Math.round(val)}`,
        },
      },
      tooltip: {
        theme: 'dark',
        x: {
          formatter: value => {
            const d = new Date(value)
            if (isHourly) {
              return d.toLocaleString(lang, { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' })
            }
            return d.toLocaleDateString(lang, { day: '2-digit', month: 'short', year: 'numeric' })
          },
        },
        y: {
          formatter: val => `${val}`,
        },
      },
    }
    return { series, options }
  }, [stats, statsRange, i18n.language, t])

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <div className="p-2 bg-red-500/10 rounded-lg">
            <ShieldBan className="w-6 h-6 text-red-400" />
          </div>
          <div>
            <h1 className="text-xl font-semibold text-dark-100 flex items-center gap-2">
              {t('torrent_blocker.title')}
              <FAQIcon screen="PAGE_TORRENT_BLOCKER" />
            </h1>
            <p className="text-sm text-dark-400">{t('torrent_blocker.subtitle')}</p>
          </div>
        </div>
        {status && (
          <div className="flex items-center gap-2">
            <div className={`w-2 h-2 rounded-full ${status.enabled ? 'bg-green-400 animate-pulse' : 'bg-dark-500'}`} />
            <span className="text-sm text-dark-400">
              {status.enabled ? t('torrent_blocker.running') : t('torrent_blocker.stopped')}
            </span>
          </div>
        )}
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        {/* Settings */}
        <div className="bg-dark-900/50 border border-dark-800 rounded-xl p-5 space-y-4">
          <div className="flex items-center gap-2 text-dark-200 font-medium">
            <Settings className="w-4 h-4" />
            {t('torrent_blocker.settings')}
          </div>

          <label className="flex items-center justify-between cursor-pointer">
            <span className="text-sm text-dark-300">{t('torrent_blocker.enable')}</span>
            <button
              onClick={() => setLocalSettings(prev => ({ ...prev, enabled: !prev.enabled }))}
              className={`relative w-10 h-5 rounded-full transition-colors ${
                localSettings.enabled ? 'bg-accent-500' : 'bg-dark-700'
              }`}
            >
              <div className={`absolute top-0.5 left-0.5 w-4 h-4 rounded-full bg-white transition-transform ${
                localSettings.enabled ? 'translate-x-5' : ''
              }`} />
            </button>
          </label>

          <div className="space-y-1">
            <label className="text-sm text-dark-300">{t('torrent_blocker.poll_interval')}</label>
            <input
              type="number"
              min={1}
              max={60}
              value={localSettings.poll_interval_minutes}
              onChange={e => setLocalSettings(prev => ({ ...prev, poll_interval_minutes: Number(e.target.value) || 5 }))}
              className="w-full bg-dark-800 border border-dark-700 rounded-lg px-3 py-2 text-sm text-dark-200 focus:border-accent-500 focus:outline-none"
            />
          </div>

          <div className="space-y-1">
            <label className="text-sm text-dark-300">{t('torrent_blocker.ban_duration')}</label>
            <input
              type="number"
              min={1}
              max={43200}
              value={localSettings.ban_duration_minutes}
              onChange={e => setLocalSettings(prev => ({ ...prev, ban_duration_minutes: Number(e.target.value) || 30 }))}
              className="w-full bg-dark-800 border border-dark-700 rounded-lg px-3 py-2 text-sm text-dark-200 focus:border-accent-500 focus:outline-none"
            />
          </div>

          <BanTargetList
            mode={localSettings.server_mode}
            list={banList}
            servers={store.servers}
            portBanUnsupportedIds={store.settings?.port_ban_unsupported_server_ids ?? []}
            minNodeVersion={store.settings?.port_ban_min_node_version ?? ''}
            onModeChange={mode => setLocalSettings(prev => ({ ...prev, server_mode: mode }))}
            onListChange={setBanList}
          />

          <div className="space-y-1.5">
            <div className="flex items-center justify-between gap-3">
              <span className="text-sm text-dark-300">{t('torrent_blocker.folder_auto_add')}</span>
              <Toggle
                on={localSettings.folder_auto_add}
                onClick={() => setLocalSettings(prev => ({ ...prev, folder_auto_add: !prev.folder_auto_add }))}
                title={t('torrent_blocker.folder_auto_add')}
              />
            </div>
            <p className="text-xs text-dark-500">{t('torrent_blocker.folder_auto_add_hint')}</p>
          </div>

          <DestBanSwitch
            enabled={localSettings.dest_ban_enabled}
            days={localSettings.dest_ban_days}
            outdatedRelays={outdatedRelays}
            minNodeVersion={store.settings?.dest_ban_min_node_version ?? ''}
            onChange={enabled => setLocalSettings(prev => ({ ...prev, dest_ban_enabled: enabled }))}
            onDaysChange={days => setLocalSettings(prev => ({ ...prev, dest_ban_days: days }))}
          />

          <div className="border-t border-dark-800 pt-4 space-y-3">
            <label className="flex items-center justify-between cursor-pointer">
              <span className="flex items-center gap-2 text-sm text-dark-300">
                <Webhook className="w-4 h-4 text-dark-400" />
                {t('torrent_blocker.webhook_enable')}
                <FAQIcon screen="TORRENT_BLOCKER_WEBHOOK" size="sm" />
              </span>
              <button
                onClick={() => setLocalSettings(prev => ({ ...prev, webhook_enabled: !prev.webhook_enabled }))}
                className={`relative w-10 h-5 rounded-full transition-colors ${
                  localSettings.webhook_enabled ? 'bg-accent-500' : 'bg-dark-700'
                }`}
              >
                <div className={`absolute top-0.5 left-0.5 w-4 h-4 rounded-full bg-white transition-transform ${
                  localSettings.webhook_enabled ? 'translate-x-5' : ''
                }`} />
              </button>
            </label>
            <p className="text-xs text-dark-500">{t('torrent_blocker.webhook_hint')}</p>

            {localSettings.webhook_enabled && (
              <div className="space-y-3">
                <div className="space-y-1">
                  <label className="text-sm text-dark-300">{t('torrent_blocker.webhook_url')}</label>
                  <input
                    type="url"
                    value={localSettings.webhook_url}
                    onChange={e => setLocalSettings(prev => ({ ...prev, webhook_url: e.target.value }))}
                    placeholder="https://bot.example.com/torrent-webhook"
                    className="w-full bg-dark-800 border border-dark-700 rounded-lg px-3 py-2 text-sm text-dark-200 focus:border-accent-500 focus:outline-none"
                  />
                </div>

                <div className="space-y-1">
                  <label className="text-sm text-dark-300">{t('torrent_blocker.webhook_secret')}</label>
                  <SecretInput
                    value={localSettings.webhook_secret}
                    onChange={e => setLocalSettings(prev => ({ ...prev, webhook_secret: e.target.value }))}
                    placeholder={t('torrent_blocker.webhook_secret_placeholder')}
                    className="w-full bg-dark-800 border border-dark-700 rounded-lg px-3 py-2 text-sm text-dark-200 focus:border-accent-500 focus:outline-none"
                  />
                  <p className="text-xs text-dark-500">{t('torrent_blocker.webhook_secret_hint')}</p>
                </div>

                <div className="space-y-1">
                  <label className="text-sm text-dark-300">{t('torrent_blocker.webhook_delay')}</label>
                  <input
                    type="number"
                    min={0}
                    max={1800}
                    value={localSettings.webhook_delay_seconds}
                    onChange={e => setLocalSettings(prev => ({ ...prev, webhook_delay_seconds: Number(e.target.value) || 0 }))}
                    className="w-full bg-dark-800 border border-dark-700 rounded-lg px-3 py-2 text-sm text-dark-200 focus:border-accent-500 focus:outline-none"
                  />
                  <p className="text-xs text-dark-500">{t('torrent_blocker.webhook_delay_hint')}</p>
                </div>

                <button
                  onClick={handleTestWebhook}
                  disabled={testingWebhook || !localSettings.webhook_url}
                  className="w-full flex items-center justify-center gap-2 bg-dark-800 hover:bg-dark-700 text-dark-200 rounded-lg px-4 py-2 text-sm font-medium transition-colors disabled:opacity-50"
                >
                  {testingWebhook ? <Loader2 className="w-4 h-4 animate-spin" /> : <Send className="w-4 h-4" />}
                  {t('torrent_blocker.webhook_test')}
                </button>
              </div>
            )}
          </div>

          <button
            onClick={handleSave}
            disabled={saving}
            className="w-full flex items-center justify-center gap-2 bg-accent-500 hover:bg-accent-600 text-white rounded-lg px-4 py-2 text-sm font-medium transition-colors disabled:opacity-50"
          >
            {saving ? <Loader2 className="w-4 h-4 animate-spin" /> : <Save className="w-4 h-4" />}
            {t('torrent_blocker.save')}
          </button>
        </div>

        {/* Worker Status */}
        <div className="bg-dark-900/50 border border-dark-800 rounded-xl p-5 space-y-4">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2 text-dark-200 font-medium">
              <Activity className="w-4 h-4" />
              {t('torrent_blocker.status')}
            </div>
            <button
              onClick={() => { store.pollNow(); setTimeout(() => store.fetchStatus(), 3000) }}
              className="flex items-center gap-1.5 bg-dark-800 hover:bg-dark-700 text-dark-300 rounded-lg px-3 py-1.5 text-xs transition-colors"
            >
              <Play className="w-3.5 h-3.5" />
              {t('torrent_blocker.poll_now')}
            </button>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div className="bg-dark-800/50 rounded-lg p-3">
              <p className="text-xs text-dark-500 mb-1">{t('torrent_blocker.last_poll')}</p>
              <p className="text-sm text-dark-200">{formatRelative(status?.last_poll_at ?? null)}</p>
            </div>
            <div className="bg-dark-800/50 rounded-lg p-3">
              <p className="text-xs text-dark-500 mb-1">{t('torrent_blocker.last_result')}</p>
              <StatusBadge status={status?.last_poll_status ?? null} />
            </div>
            <div className="bg-dark-800/50 rounded-lg p-3">
              <p className="text-xs text-dark-500 mb-1">{t('torrent_blocker.ips_banned')}</p>
              <p className="text-sm text-dark-200 font-mono">{status?.last_ips_banned ?? 0}</p>
            </div>
            <div className="bg-dark-800/50 rounded-lg p-3">
              <p className="text-xs text-dark-500 mb-1">{t('torrent_blocker.reports_processed')}</p>
              <p className="text-sm text-dark-200 font-mono">{status?.last_reports_processed ?? 0}</p>
            </div>
          </div>

          {status?.last_poll_message && (
            <div className="bg-dark-800/30 rounded-lg p-3">
              <p className="text-xs text-dark-400">{status.last_poll_message}</p>
            </div>
          )}

          <div className="border-t border-dark-800 pt-3">
            <div className="flex justify-between text-sm">
              <span className="text-dark-400">{t('torrent_blocker.total_ips')}</span>
              <span className="text-dark-200 font-mono">{status?.total_ips_banned ?? 0}</span>
            </div>
            <div className="flex justify-between text-sm mt-1">
              <span className="text-dark-400">{t('torrent_blocker.total_cycles')}</span>
              <span className="text-dark-200 font-mono">{status?.total_cycles ?? 0}</span>
            </div>
          </div>
        </div>
      </div>

      {/* Own ban statistics */}
      <div className="bg-dark-900/50 border border-dark-800 rounded-xl p-5 space-y-4">
        <div className="flex items-center justify-between flex-wrap gap-3">
          <div className="flex items-center gap-2 text-dark-200 font-medium">
            <BarChart3 className="w-4 h-4" />
            {t('torrent_blocker.stats')}
          </div>
          <div className="flex items-center gap-1 bg-dark-800/60 border border-dark-700 rounded-lg p-0.5">
            {RANGES.map(r => (
              <button
                key={r}
                onClick={() => store.setStatsRange(r)}
                className={`px-3 py-1 rounded-md text-xs font-medium transition-colors ${
                  statsRange === r
                    ? 'bg-accent-500 text-white'
                    : 'text-dark-400 hover:text-dark-200'
                }`}
              >
                {t(`torrent_blocker.range_${r}`)}
              </button>
            ))}
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div className="bg-dark-800/50 rounded-lg p-4">
            <p className="text-xs text-dark-500 mb-1">{t('torrent_blocker.stats_currently_banned')}</p>
            <p className="text-2xl font-bold text-red-400 font-mono">{stats?.currently_banned ?? 0}</p>
          </div>
          <div className="bg-dark-800/50 rounded-lg p-4">
            <p className="text-xs text-dark-500 mb-1">
              {t('torrent_blocker.stats_total_in_range')} · {t(`torrent_blocker.range_${statsRange}`)}
            </p>
            <p className="text-2xl font-bold text-accent-400 font-mono">{stats?.total_in_range ?? 0}</p>
          </div>
        </div>

        <div>
          {(stats?.buckets?.length ?? 0) === 0 || (stats?.total_in_range ?? 0) === 0 ? (
            <div className="flex items-center justify-center h-48 text-dark-500 text-sm">
              {t('torrent_blocker.stats_no_data')}
            </div>
          ) : (
            <ReactApexChart
              key={statsRange}
              options={chart.options}
              series={chart.series}
              type="bar"
              height={260}
            />
          )}
        </div>
      </div>

      {/* Currently banned IPs */}
      <div className="bg-dark-900/50 border border-dark-800 rounded-xl p-5 space-y-4">
        <div className="flex items-center justify-between flex-wrap gap-3">
          <div className="flex items-center gap-2 text-dark-200 font-medium">
            <Ban className="w-4 h-4 text-red-400" />
            {t('torrent_blocker.active_bans')}
            <span className="text-xs text-dark-500">({store.activeBansTotal})</span>
          </div>
          <form
            className="flex items-center gap-2"
            onSubmit={e => { e.preventDefault(); handleUnban(unbanIp) }}
          >
            <input
              value={unbanIp}
              onChange={e => setUnbanIp(e.target.value)}
              placeholder={t('torrent_blocker.unban_placeholder')}
              aria-label={t('torrent_blocker.unban_placeholder')}
              className="w-44 bg-dark-800 border border-dark-700 rounded-lg px-3 py-1.5 text-sm font-mono text-dark-200 focus:border-accent-500 focus:outline-none"
            />
            <button
              type="submit"
              disabled={unbanning || !unbanIp.trim()}
              className="flex items-center gap-1.5 bg-dark-800 hover:bg-dark-700 text-dark-300 rounded-lg px-3 py-1.5 text-xs transition-colors disabled:opacity-50"
            >
              {unbanning ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Unlock className="w-3.5 h-3.5" />}
              {t('torrent_blocker.unban')}
            </button>
          </form>
        </div>
        <p className="text-xs text-dark-500">{t('torrent_blocker.unban_hint')}</p>

        {store.activeBans.length === 0 ? (
          <p className="text-dark-500 text-sm text-center py-4">{t('torrent_blocker.no_active_bans')}</p>
        ) : (
          <div className="space-y-2">
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="text-dark-500 text-xs border-b border-dark-800">
                    <th className="text-left pb-2 pr-3">IP</th>
                    <th className="text-left pb-2 pr-3">{t('torrent_blocker.col_banned_at')}</th>
                    <th className="text-left pb-2 pr-3">{t('torrent_blocker.col_expires_in')}</th>
                    <th className="pb-2" />
                  </tr>
                </thead>
                <tbody>
                  {store.activeBans.map(b => (
                    <tr key={b.ip} className="border-b border-dark-800/50 hover:bg-dark-800/30">
                      <td className="py-2 pr-3 font-mono text-dark-300">{b.ip}</td>
                      <td className="py-2 pr-3 text-dark-500 text-xs">{formatRelative(b.banned_at)}</td>
                      <td className="py-2 pr-3 text-dark-300 font-mono text-xs">{formatRemaining(b.expires_at)}</td>
                      <td className="py-2 text-right">
                        <button
                          onClick={() => handleUnban(b.ip)}
                          disabled={unbanning}
                          className="text-xs text-dark-400 hover:text-accent-400 transition-colors disabled:opacity-50"
                        >
                          {t('torrent_blocker.unban')}
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {store.activeBansTotal > 50 && (
              <div className="flex items-center justify-center gap-2 pt-2">
                <button
                  disabled={bansPage === 0}
                  onClick={() => setBansPage(p => p - 1)}
                  className="px-3 py-1 text-xs bg-dark-800 rounded hover:bg-dark-700 disabled:opacity-30 text-dark-300"
                >
                  Prev
                </button>
                <span className="text-xs text-dark-500">
                  {bansPage + 1} / {Math.ceil(store.activeBansTotal / 50)}
                </span>
                <button
                  disabled={(bansPage + 1) * 50 >= store.activeBansTotal}
                  onClick={() => setBansPage(p => p + 1)}
                  className="px-3 py-1 text-xs bg-dark-800 rounded hover:bg-dark-700 disabled:opacity-30 text-dark-300"
                >
                  Next
                </button>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
