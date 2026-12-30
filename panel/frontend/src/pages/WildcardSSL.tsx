import { useEffect, useState, useCallback, useMemo, useRef, FormEvent } from 'react'
import { useNodeCapabilities } from '../hooks/useNodeCapabilities'
import { useOpenIds } from '../hooks/useOpenIds'
import { nodeAllows } from '../utils/nodeCapabilities'
import { ShieldCheck, RefreshCw, Server, Upload, Globe, Copy, Loader2, CheckCircle2, XCircle, Trash2, Eye, EyeOff, Save, Search, Send, Settings2, Info, ChevronDown, ChevronRight, Folder, FolderOpen, ToggleLeft, ToggleRight, Lock, X, Plus } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { motion, AnimatePresence } from 'framer-motion'
import { toast } from 'sonner'
import {
  wildcardSSLApi,
  wildcardDeployStreamUrl,
  WildcardCertificate,
  WildcardDeployResult,
  WildcardSSLSettings,
  WildcardServerConfig,
  WildcardServerConfigPatch,
  WildcardReloadCmdPreset,
} from '../api/client'
import { FAQIcon } from '../components/FAQ'
import { Checkbox } from '../components/ui/Checkbox'
import { SecretInput } from '../components/ui/SecretInput'
import CertificateMaterials from '../components/wildcard/CertificateMaterials'
import ReloadCmdPresetChips from '../components/wildcard/ReloadCmdPresetChips'
import { WildcardDeployProgress } from '../components/wildcard/WildcardDeployProgress'
import { useBulkStream, BulkStreamState } from '../hooks/useBulkStream'
import { writeStorage } from '../utils/storage'

const DEFAULT_DEPLOY_PATH = '/etc/letsencrypt/live'
const DEFAULT_FULLCHAIN_NAME = 'fullchain.pem'
const DEFAULT_PRIVKEY_NAME = 'privkey.pem'
const NO_FOLDER = '__no_folder__'

// Wildcard действует ровно на один уровень: *.example.com покрывает
// panel.example.com, но не a.b.example.com (та же логика на бэкенде)
function wildcardCoversDomain(baseDomain: string, domain: string): boolean {
  if (!baseDomain || !domain) return false
  if (domain === baseDomain) return true
  const suffix = '.' + baseDomain
  return domain.endsWith(suffix) && !domain.slice(0, -suffix.length).includes('.')
}

function certDaysColor(days: number | null): string {
  if (days === null) return 'text-dark-400'
  if (days <= 0) return 'text-red-400'
  if (days <= 14) return 'text-yellow-400'
  return 'text-green-400'
}

function certDotColor(days: number | null): string {
  if (days === null) return 'bg-dark-500'
  if (days <= 0) return 'bg-red-400'
  if (days <= 14) return 'bg-yellow-400'
  return 'bg-green-400'
}

// Пресеты избавляют от ручного ввода одной и той же команды на каждом сервере —
// общий блок для обычного и custom-режимов карточки
function ReloadCmdField({
  value,
  onChange,
  presets,
  savingPreset,
  onSavePreset,
  onDeletePreset,
  t,
}: {
  value: string
  onChange: (val: string) => void
  presets: WildcardReloadCmdPreset[]
  savingPreset: boolean
  onSavePreset: (command: string) => void
  onDeletePreset: (name: string) => void
  t: (key: string, opts?: any) => string
}) {
  return (
    <div>
      <label className="block text-xs text-dark-400 mb-1">{t('wildcard_ssl.reload_cmd')}</label>
      <div className="space-y-1.5">
        <ReloadCmdPresetChips
          presets={presets}
          value={value}
          onPick={onChange}
          onDelete={onDeletePreset}
          onSaveCurrent={() => onSavePreset(value.trim())}
          saving={savingPreset}
        />
        <input
          type="text"
          value={value}
          onChange={e => onChange(e.target.value)}
          placeholder={t('wildcard_ssl.reload_cmd_placeholder')}
          maxLength={512}
          className="w-full px-2.5 py-1.5 bg-dark-900 border border-dark-700 rounded-lg text-dark-200 text-sm placeholder-dark-600 focus:outline-none focus:border-accent-500 font-mono"
        />
      </div>
      {!value ? (
        <p className="text-2xs text-dark-500 mt-1">{t('wildcard_ssl.reload_cmd_empty_hint')}</p>
      ) : (
        <p className="text-2xs text-dark-500 mt-1">{t('wildcard_ssl.reload_cmd_hint')}</p>
      )}
    </div>
  )
}


function ServerCard({
  srv,
  baseDomain,
  deploying,
  deployDisabled,
  expanded,
  selected,
  onToggle,
  onExpand,
  onSelect,
  onSave,
  onDeploy,
  restricted,
  reloadPresets,
  savingReloadPreset,
  onSaveReloadPreset,
  onDeleteReloadPreset,
  t,
}: {
  srv: WildcardServerConfig
  baseDomain: string
  deploying: boolean
  deployDisabled: boolean
  expanded: boolean
  selected: boolean
  onToggle: (id: number, enabled: boolean) => void
  onExpand: (id: number) => void
  onSelect: (id: number) => void
  onSave: (id: number, data: WildcardServerConfigPatch) => Promise<boolean>
  onDeploy: (id: number) => void
  restricted: boolean
  reloadPresets: WildcardReloadCmdPreset[]
  savingReloadPreset: boolean
  onSaveReloadPreset: (command: string) => void
  onDeleteReloadPreset: (name: string) => void
  t: (key: string, opts?: any) => string
}) {
  const [localPath, setLocalPath] = useState(srv.deploy_path)
  const [localCmd, setLocalCmd] = useState(srv.reload_cmd)
  const [localFullchainName, setLocalFullchainName] = useState(srv.fullchain_name)
  const [localPrivkeyName, setLocalPrivkeyName] = useState(srv.privkey_name)
  const [localCustomMode, setLocalCustomMode] = useState(srv.custom_path_enabled)
  const [localCustomFullchainPath, setLocalCustomFullchainPath] = useState(srv.custom_fullchain_path)
  const [localCustomPrivkeyPath, setLocalCustomPrivkeyPath] = useState(srv.custom_privkey_path)
  const [dirty, setDirty] = useState(false)
  const [saved, setSaved] = useState(false)

  useEffect(() => {
    setLocalPath(srv.deploy_path)
    setLocalCmd(srv.reload_cmd)
    setLocalFullchainName(srv.fullchain_name)
    setLocalPrivkeyName(srv.privkey_name)
    setLocalCustomMode(srv.custom_path_enabled)
    setLocalCustomFullchainPath(srv.custom_fullchain_path)
    setLocalCustomPrivkeyPath(srv.custom_privkey_path)
    setDirty(false)
  }, [
    srv.deploy_path,
    srv.reload_cmd,
    srv.fullchain_name,
    srv.privkey_name,
    srv.custom_path_enabled,
    srv.custom_fullchain_path,
    srv.custom_privkey_path,
  ])

  const markDirty = () => {
    setDirty(true)
    setSaved(false)
  }

  const handlePathChange = (val: string) => { setLocalPath(val); markDirty() }
  const handleCmdChange = (val: string) => { setLocalCmd(val); markDirty() }
  const handleFullchainNameChange = (val: string) => { setLocalFullchainName(val); markDirty() }
  const handlePrivkeyNameChange = (val: string) => { setLocalPrivkeyName(val); markDirty() }
  const handleCustomFullchainPathChange = (val: string) => { setLocalCustomFullchainPath(val); markDirty() }
  const handleCustomPrivkeyPathChange = (val: string) => { setLocalCustomPrivkeyPath(val); markDirty() }
  const handleCustomModeToggle = () => { setLocalCustomMode(prev => !prev); markDirty() }

  const handleSave = async () => {
    const ok = await onSave(srv.server_id, {
      deploy_path: localPath,
      reload_cmd: localCmd,
      fullchain_name: localFullchainName,
      privkey_name: localPrivkeyName,
      custom_path_enabled: localCustomMode,
      custom_fullchain_path: localCustomFullchainPath,
      custom_privkey_path: localCustomPrivkeyPath,
    })
    if (!ok) return
    setDirty(false)
    setSaved(true)
    setTimeout(() => setSaved(false), 2000)
  }

  const certDir = `${(localPath || DEFAULT_DEPLOY_PATH).replace(/\/+$/, '')}/${baseDomain}`
  const [previewFullchain, previewPrivkey] = localCustomMode
    ? [
        localCustomFullchainPath || '/etc/pve/local/pveproxy-ssl.pem',
        localCustomPrivkeyPath || '/etc/pve/local/pveproxy-ssl.key',
      ]
    : [
        `${certDir}/${localFullchainName || DEFAULT_FULLCHAIN_NAME}`,
        `${certDir}/${localPrivkeyName || DEFAULT_PRIVKEY_NAME}`,
      ]
  const isEnabled = srv.enabled

  return (
    <div className={`rounded-xl border transition-all duration-200 ${
      selected
        ? 'bg-accent-500/10 border-accent-500/30'
        : isEnabled
          ? 'bg-dark-800/60 border-dark-700/80'
          : 'bg-dark-800/20 border-dark-800/50'
    }`}>
      {/* Header: checkbox | toggle | clickable area (name) | deploy button */}
      <div className="flex items-center px-4 py-3 gap-3">
        <Checkbox
          checked={selected}
          onClick={e => e.stopPropagation()}
          onChange={() => onSelect(srv.server_id)}
        />

        {/* Toggle — только вкл/выкл */}
        <button
          onClick={e => { e.stopPropagation(); onToggle(srv.server_id, !isEnabled) }}
          className={`relative shrink-0 w-9 h-5 rounded-full transition-colors duration-200 ${
            isEnabled ? 'bg-accent-500' : 'bg-dark-600'
          }`}
        >
          <span className={`absolute top-0.5 left-0.5 w-4 h-4 rounded-full bg-white shadow-sm transition-all duration-200 ${
            isEnabled ? 'translate-x-4' : 'translate-x-0'
          }`} />
        </button>

        {/* Кликабельная область — раскрытие настроек */}
        <button
          onClick={() => onExpand(srv.server_id)}
          className="flex-1 flex items-center justify-between min-w-0 group"
        >
          <span className={`text-sm font-medium transition-colors truncate ${
            isEnabled ? 'text-dark-100' : 'text-dark-500'
          }`}>
            {srv.server_name}
          </span>
          {restricted && (
            <Lock className="w-3.5 h-3.5 text-purple shrink-0 ml-2" />
          )}
          <ChevronRight className={`w-4 h-4 ml-auto shrink-0 transition-all duration-200 ${
            expanded ? 'rotate-90 text-accent-400' : 'text-dark-500 group-hover:text-dark-400'
          }`} />
        </button>

        {/* Deploy button */}
        {isEnabled && (
          <button
            onClick={e => { e.stopPropagation(); onDeploy(srv.server_id) }}
            disabled={deployDisabled}
            className="shrink-0 px-3 py-1.5 bg-blue-500/20 text-blue-400 rounded-lg text-xs hover:bg-blue-500/30 transition-colors disabled:opacity-50 flex items-center gap-1.5"
          >
            {deploying
              ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
              : <Upload className="w-3.5 h-3.5" />}
            {t('wildcard_ssl.deploy_one')}
          </button>
        )}
      </div>

      {/* Expandable config — раскрывается по клику на карточку */}
      <AnimatePresence>
        {expanded && (
          <motion.div
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.2 }}
            className="overflow-hidden"
          >
            <div className="px-4 pb-4 space-y-3 border-t border-dark-700/40 pt-3">
              <div className="flex items-center justify-between gap-3 px-1">
                <div className="min-w-0">
                  <div className="text-xs text-dark-300 font-medium">{t('wildcard_ssl.custom_path_mode')}</div>
                  <div className="text-2xs text-dark-500 mt-0.5">{t('wildcard_ssl.custom_path_hint')}</div>
                </div>
                <button
                  type="button"
                  onClick={handleCustomModeToggle}
                  className={`relative shrink-0 w-9 h-5 rounded-full transition-colors duration-200 ${
                    localCustomMode ? 'bg-accent-500' : 'bg-dark-600'
                  }`}
                >
                  <span className={`absolute top-0.5 left-0.5 w-4 h-4 rounded-full bg-white shadow-sm transition-all duration-200 ${
                    localCustomMode ? 'translate-x-4' : 'translate-x-0'
                  }`} />
                </button>
              </div>

              {!localCustomMode ? (
                <>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div>
                      <label className="block text-xs text-dark-400 mb-1">{t('wildcard_ssl.deploy_path')}</label>
                      <input
                        type="text"
                        value={localPath}
                        onChange={e => handlePathChange(e.target.value)}
                        placeholder={DEFAULT_DEPLOY_PATH}
                        className="w-full px-2.5 py-1.5 bg-dark-900 border border-dark-700 rounded-lg text-dark-200 text-sm placeholder-dark-600 focus:outline-none focus:border-accent-500"
                      />
                      {!localPath ? (
                        <p className="text-2xs text-accent-400/70 mt-1">{t('wildcard_ssl.deploy_path_default')}</p>
                      ) : (
                        <p className="text-2xs text-dark-500 mt-1">{t('wildcard_ssl.deploy_path_hint')}</p>
                      )}
                    </div>
                    <ReloadCmdField
                      value={localCmd}
                      onChange={handleCmdChange}
                      presets={reloadPresets}
                      savingPreset={savingReloadPreset}
                      onSavePreset={onSaveReloadPreset}
                      onDeletePreset={onDeleteReloadPreset}
                      t={t}
                    />
                  </div>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div>
                      <label className="block text-xs text-dark-400 mb-1">{t('wildcard_ssl.fullchain_filename')}</label>
                      <input
                        type="text"
                        value={localFullchainName}
                        onChange={e => handleFullchainNameChange(e.target.value)}
                        placeholder={DEFAULT_FULLCHAIN_NAME}
                        className="w-full px-2.5 py-1.5 bg-dark-900 border border-dark-700 rounded-lg text-dark-200 text-sm placeholder-dark-600 focus:outline-none focus:border-accent-500 font-mono"
                      />
                      <p className="text-2xs text-dark-500 mt-1">{t('wildcard_ssl.fullchain_filename_hint')}</p>
                    </div>
                    <div>
                      <label className="block text-xs text-dark-400 mb-1">{t('wildcard_ssl.privkey_filename')}</label>
                      <input
                        type="text"
                        value={localPrivkeyName}
                        onChange={e => handlePrivkeyNameChange(e.target.value)}
                        placeholder={DEFAULT_PRIVKEY_NAME}
                        className="w-full px-2.5 py-1.5 bg-dark-900 border border-dark-700 rounded-lg text-dark-200 text-sm placeholder-dark-600 focus:outline-none focus:border-accent-500 font-mono"
                      />
                      <p className="text-2xs text-dark-500 mt-1">{t('wildcard_ssl.privkey_filename_hint')}</p>
                    </div>
                  </div>
                </>
              ) : (
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <div>
                    <label className="block text-xs text-dark-400 mb-1">{t('wildcard_ssl.custom_fullchain_path')}</label>
                    <input
                      type="text"
                      value={localCustomFullchainPath}
                      onChange={e => handleCustomFullchainPathChange(e.target.value)}
                      placeholder="/etc/pve/local/pveproxy-ssl.pem"
                      className="w-full px-2.5 py-1.5 bg-dark-900 border border-dark-700 rounded-lg text-dark-200 text-sm placeholder-dark-600 focus:outline-none focus:border-accent-500 font-mono"
                    />
                    <p className="text-2xs text-dark-500 mt-1">{t('wildcard_ssl.custom_fullchain_path_hint')}</p>
                  </div>
                  <div>
                    <label className="block text-xs text-dark-400 mb-1">{t('wildcard_ssl.custom_privkey_path')}</label>
                    <input
                      type="text"
                      value={localCustomPrivkeyPath}
                      onChange={e => handleCustomPrivkeyPathChange(e.target.value)}
                      placeholder="/etc/pve/local/pveproxy-ssl.key"
                      className="w-full px-2.5 py-1.5 bg-dark-900 border border-dark-700 rounded-lg text-dark-200 text-sm placeholder-dark-600 focus:outline-none focus:border-accent-500 font-mono"
                    />
                    <p className="text-2xs text-dark-500 mt-1">{t('wildcard_ssl.custom_privkey_path_hint')}</p>
                  </div>
                  <div className="sm:col-span-2">
                    <ReloadCmdField
                      value={localCmd}
                      onChange={handleCmdChange}
                      presets={reloadPresets}
                      savingPreset={savingReloadPreset}
                      onSavePreset={onSaveReloadPreset}
                      onDeletePreset={onDeleteReloadPreset}
                      t={t}
                    />
                  </div>
                </div>
              )}

              <p className="text-2xs text-dark-500 font-mono bg-dark-900/50 px-2.5 py-1.5 rounded-lg break-all">
                ssl_certificate {previewFullchain};<br />
                ssl_certificate_key {previewPrivkey};
              </p>

              {dirty && (
                <motion.div
                  initial={{ opacity: 0, y: -5 }}
                  animate={{ opacity: 1, y: 0 }}
                  className="flex justify-end"
                >
                  <button
                    onClick={handleSave}
                    className="px-3 py-1.5 bg-accent-500 text-white rounded-lg text-xs hover:bg-accent-600 transition-colors flex items-center gap-1.5"
                  >
                    <Save className="w-3.5 h-3.5" />
                    {t('wildcard_ssl.server_save')}
                  </button>
                </motion.div>
              )}
              {saved && (
                <motion.div
                  initial={{ opacity: 0 }}
                  animate={{ opacity: 1 }}
                  className="flex justify-end"
                >
                  <span className="text-xs text-green-400 flex items-center gap-1">
                    <CheckCircle2 className="w-3.5 h-3.5" />
                    {t('wildcard_ssl.server_saved')}
                  </span>
                </motion.div>
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}


const KEEP = '__keep__'

type BulkTextFieldKey =
  | 'deploy_path'
  | 'reload_cmd'
  | 'fullchain_name'
  | 'privkey_name'
  | 'custom_fullchain_path'
  | 'custom_privkey_path'

const BULK_TEXT_FIELDS: { key: BulkTextFieldKey; labelKey: string; placeholder: string }[] = [
  { key: 'deploy_path', labelKey: 'wildcard_ssl.deploy_path', placeholder: DEFAULT_DEPLOY_PATH },
  { key: 'reload_cmd', labelKey: 'wildcard_ssl.reload_cmd', placeholder: '' },
  { key: 'fullchain_name', labelKey: 'wildcard_ssl.fullchain_filename', placeholder: DEFAULT_FULLCHAIN_NAME },
  { key: 'privkey_name', labelKey: 'wildcard_ssl.privkey_filename', placeholder: DEFAULT_PRIVKEY_NAME },
  { key: 'custom_fullchain_path', labelKey: 'wildcard_ssl.custom_fullchain_path', placeholder: '/etc/pve/local/pveproxy-ssl.pem' },
  { key: 'custom_privkey_path', labelKey: 'wildcard_ssl.custom_privkey_path', placeholder: '/etc/pve/local/pveproxy-ssl.key' },
]

// Массовое редактирование: невключённое поле не попадает в патч («не менять»),
// включённое и пустое — сбрасывает значение к дефолту
function WildcardBulkEditForm({
  count,
  saving,
  onSave,
  onClose,
  reloadPresets,
  onDeleteReloadPreset,
  t,
}: {
  count: number
  saving: boolean
  onSave: (patch: WildcardServerConfigPatch) => void
  onClose: () => void
  reloadPresets: WildcardReloadCmdPreset[]
  onDeleteReloadPreset: (name: string) => void
  t: (key: string, opts?: any) => string
}) {
  const [customMode, setCustomMode] = useState(KEEP)
  const [texts, setTexts] = useState<Record<BulkTextFieldKey, { on: boolean; value: string }>>(
    () => Object.fromEntries(
      BULK_TEXT_FIELDS.map(f => [f.key, { on: false, value: '' }])
    ) as Record<BulkTextFieldKey, { on: boolean; value: string }>
  )

  const setFieldOn = (key: BulkTextFieldKey, on: boolean) =>
    setTexts(prev => ({ ...prev, [key]: { ...prev[key], on } }))
  const setFieldValue = (key: BulkTextFieldKey, value: string) =>
    setTexts(prev => ({ ...prev, [key]: { ...prev[key], value } }))

  const handleSubmit = () => {
    const patch: WildcardServerConfigPatch = {}
    if (customMode !== KEEP) patch.custom_path_enabled = customMode === 'on'
    for (const field of BULK_TEXT_FIELDS) {
      const state = texts[field.key]
      if (state.on) patch[field.key] = state.value.trim()
    }
    if (Object.keys(patch).length === 0) {
      toast.error(t('wildcard_ssl.bulk_no_changes'))
      return
    }
    onSave(patch)
  }

  return (
    <motion.div
      initial={{ height: 0, opacity: 0 }}
      animate={{ height: 'auto', opacity: 1 }}
      exit={{ height: 0, opacity: 0 }}
      transition={{ duration: 0.2 }}
      className="overflow-hidden"
    >
      <div className="p-4 bg-dark-900/60 border border-dark-700 rounded-xl space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold text-dark-100">
            {t('wildcard_ssl.bulk_edit_title', { count })}
          </h3>
          <button onClick={onClose} className="text-dark-500 hover:text-dark-300">
            <X className="w-4 h-4" />
          </button>
        </div>

        <div>
          <label className="block text-xs text-dark-400 mb-1">{t('wildcard_ssl.custom_path_mode')}</label>
          <select
            value={customMode}
            onChange={e => setCustomMode(e.target.value)}
            className="w-full sm:w-64 px-2.5 py-1.5 bg-dark-900 border border-dark-700 rounded-lg text-dark-200 text-sm focus:outline-none focus:border-accent-500"
          >
            <option value={KEEP}>{t('wildcard_ssl.bulk_keep')}</option>
            <option value="off">{t('wildcard_ssl.bulk_custom_off')}</option>
            <option value="on">{t('wildcard_ssl.bulk_custom_on')}</option>
          </select>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          {BULK_TEXT_FIELDS.map(field => {
            const state = texts[field.key]
            return (
              <div key={field.key}>
                <label className="flex items-center gap-2 text-xs text-dark-400 mb-1 cursor-pointer w-fit">
                  <Checkbox
                    checked={state.on}
                    onChange={() => setFieldOn(field.key, !state.on)}
                  />
                  {t(field.labelKey)}
                </label>
                <input
                  type="text"
                  value={state.value}
                  disabled={!state.on}
                  onChange={e => setFieldValue(field.key, e.target.value)}
                  placeholder={field.placeholder || t('wildcard_ssl.reload_cmd_placeholder')}
                  className="w-full px-2.5 py-1.5 bg-dark-900 border border-dark-700 rounded-lg text-dark-200 text-sm placeholder-dark-600 focus:outline-none focus:border-accent-500 font-mono disabled:opacity-40"
                />
                {field.key === 'reload_cmd' && reloadPresets.length > 0 && (
                  <div className="mt-1.5">
                    <ReloadCmdPresetChips
                      presets={reloadPresets}
                      value={state.on ? state.value : ''}
                      onPick={command => setTexts(prev => ({
                        ...prev,
                        reload_cmd: { on: true, value: command },
                      }))}
                      onDelete={onDeleteReloadPreset}
                    />
                  </div>
                )}
              </div>
            )
          })}
        </div>

        <p className="text-2xs text-dark-500">{t('wildcard_ssl.bulk_field_clear_hint')}</p>

        <div className="flex justify-end">
          <button
            onClick={handleSubmit}
            disabled={saving}
            className="px-3 py-1.5 bg-accent-500 text-white rounded-lg text-xs hover:bg-accent-600 transition-colors disabled:opacity-50 flex items-center gap-1.5"
          >
            {saving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
            {t('wildcard_ssl.bulk_apply', { count })}
          </button>
        </div>
      </div>
    </motion.div>
  )
}


interface SettingsDraft {
  token: string
  email: string
  autoRenew: boolean
  renewDays: number
}

const EMPTY_SETTINGS: SettingsDraft = { token: '', email: '', autoRenew: true, renewDays: 30 }

const settingsPayload = (draft: SettingsDraft) => ({
  email: draft.email.trim(),
  auto_renew: draft.autoRenew,
  renew_days_before: draft.renewDays,
})

// Одни и те же поля у нового сертификата и у выпущенного; saved — выпущенный, у него
// токен уже лежит в панели и показывается по кнопке
function CertificateSettingsFields({
  draft,
  onChange,
  saved,
}: {
  draft: SettingsDraft
  onChange: (patch: Partial<SettingsDraft>) => void
  saved?: WildcardCertificate
}) {
  const { t } = useTranslation()
  const [showToken, setShowToken] = useState(false)
  const [savedToken, setSavedToken] = useState('')

  const toggleToken = async () => {
    if (!showToken && !draft.token && saved?.cloudflare_api_token_set) {
      try {
        const res = await wildcardSSLApi.getCertificateToken(saved.id)
        setSavedToken(res.data.cloudflare_api_token)
      } catch {
        return
      }
    }
    setShowToken(prev => !prev)
  }

  return (
    <>
      <div>
        <label className="block text-sm text-dark-300 mb-1">{t('wildcard_ssl.cf_token')}</label>
        <div className="flex items-center gap-2">
          <div className="relative flex-1 sm:max-w-md">
            <SecretInput
              revealed={showToken}
              value={draft.token || (showToken ? savedToken : '')}
              onChange={e => { setSavedToken(''); onChange({ token: e.target.value }) }}
              placeholder={saved?.cloudflare_api_token || 'API Token'}
              className="w-full px-3 py-2 bg-dark-800 border border-dark-700 rounded-lg text-dark-100 placeholder-dark-500 focus:outline-none focus:border-accent-500 pr-10"
            />
            <button type="button" onClick={toggleToken}
              className="absolute right-2 top-1/2 -translate-y-1/2 text-dark-500 hover:text-dark-300">
              {showToken ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
            </button>
          </div>
          {saved && (saved.cloudflare_api_token_set ? (
            <span className="text-xs text-green-400 flex items-center gap-1">
              <CheckCircle2 className="w-3.5 h-3.5" />
              {t('wildcard_ssl.cf_token_set')}
            </span>
          ) : (
            <span className="text-xs text-red-400 flex items-center gap-1">
              <XCircle className="w-3.5 h-3.5" />
              {t('wildcard_ssl.cf_token_not_set')}
            </span>
          ))}
        </div>
        <p className="text-xs text-dark-500 mt-1">{t('wildcard_ssl.cf_token_hint')}</p>
      </div>

      <div>
        <label className="block text-sm text-dark-300 mb-1">{t('wildcard_ssl.email')}</label>
        <input
          type="email"
          value={draft.email}
          onChange={e => onChange({ email: e.target.value })}
          placeholder="admin@example.com"
          className="w-full sm:w-80 px-3 py-2 bg-dark-800 border border-dark-700 rounded-lg text-dark-100 placeholder-dark-500 focus:outline-none focus:border-accent-500"
        />
        <p className="text-xs text-dark-500 mt-1">{t('wildcard_ssl.email_hint')}</p>
      </div>

      <div className="space-y-2">
        <div className="flex items-center gap-4 flex-wrap">
          <label className="flex items-center gap-2 cursor-pointer">
            <Checkbox checked={draft.autoRenew} onChange={e => onChange({ autoRenew: e.target.checked })} />
            <span className="text-sm text-dark-200">{t('wildcard_ssl.auto_renew')}</span>
          </label>
          <div className="flex items-center gap-2">
            <span className="text-sm text-dark-400">{t('wildcard_ssl.renew_days_before')}:</span>
            <input
              type="number"
              value={draft.renewDays}
              onChange={e => onChange({ renewDays: Number(e.target.value) })}
              min={1}
              max={90}
              className="w-16 px-2 py-1 bg-dark-800 border border-dark-700 rounded-lg text-dark-100 text-sm focus:outline-none focus:border-accent-500"
            />
          </div>
        </div>
        <p className="text-xs text-dark-500 flex items-center gap-1">
          <Info className="w-3.5 h-3.5 shrink-0" />
          {t('wildcard_ssl.auto_renew_hint')}
        </p>
      </div>
    </>
  )
}


// Новый сертификат ничего не наследует: свой токен, своя почта, пустые серверы.
// main — первый сертификат панели, из него всё можно скопировать кнопкой
function NewCertificate({
  main,
  issuing,
  setIssuing,
  onIssued,
  onCancel,
}: {
  main: WildcardCertificate | null
  issuing: boolean
  setIssuing: (issuing: boolean) => void
  onIssued: (domain: string) => void
  onCancel: () => void
}) {
  const { t } = useTranslation()
  const [domain, setDomain] = useState('')
  const [draft, setDraft] = useState(EMPTY_SETTINGS)
  const [copyServers, setCopyServers] = useState(false)
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)

  const stopPolling = () => {
    if (pollRef.current) clearInterval(pollRef.current)
    pollRef.current = null
  }
  useEffect(() => stopPolling, [])

  const fillFromMain = async () => {
    if (!main) return
    try {
      const res = await wildcardSSLApi.getCertificateToken(main.id)
      setDraft({
        token: res.data.cloudflare_api_token,
        email: main.email,
        autoRenew: main.auto_renew,
        renewDays: main.renew_days_before,
      })
      setCopyServers(true)
    } catch {
      toast.error(t('wildcard_ssl.fill_error'))
    }
  }

  const checkIssued = async (issuedDomain: string) => {
    try {
      const { data } = await wildcardSSLApi.getIssueStatus()
      if (data.in_progress) return
      stopPolling()
      setIssuing(false)
      if (data.last_result !== 'success') {
        toast.error(data.last_error || t('wildcard_ssl.issue_error'))
        return
      }
      toast.success(t('wildcard_ssl.issue_success'))
      setDomain('')
      setDraft(EMPTY_SETTINGS)
      setCopyServers(false)
      onIssued(issuedDomain)
    } catch {
      stopPolling()
      setIssuing(false)
    }
  }

  const handleIssue = async (e: FormEvent) => {
    e.preventDefault()
    const issuedDomain = domain.trim()
    setIssuing(true)
    try {
      await wildcardSSLApi.issueCertificate({
        domain: issuedDomain,
        cloudflare_api_token: draft.token.trim(),
        ...settingsPayload(draft),
        copy_servers_from: copyServers && main ? main.id : null,
      })
      pollRef.current = setInterval(() => checkIssued(issuedDomain), 3000)
    } catch (err: any) {
      setIssuing(false)
      const detail = err?.response?.data?.detail
      toast.error(typeof detail === 'string' ? detail : t('wildcard_ssl.issue_error'))
    }
  }

  return (
    <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4 }}
      className="card group hover:border-dark-700 transition-all">
      <div className="flex items-center justify-between flex-wrap gap-3 mb-4">
        <div className="flex items-center gap-2">
          <Globe className="w-5 h-5 text-accent-400" />
          <h2 className="text-lg font-semibold text-dark-100">{t('wildcard_ssl.add_certificate')}</h2>
          <FAQIcon screen="WILDCARD_SSL_ACME" size="sm" />
        </div>
        {main && (
          <button type="button" onClick={fillFromMain} disabled={issuing}
            className="px-3 py-1.5 bg-accent-500/20 text-accent-400 rounded-lg text-sm hover:bg-accent-500/30 transition-colors disabled:opacity-50 flex items-center gap-1.5">
            <Copy className="w-4 h-4" />
            {t('wildcard_ssl.fill_from', { domain: main.domain })}
          </button>
        )}
      </div>

      <form onSubmit={handleIssue} className="space-y-4">
        {!main && <p className="text-dark-400 text-sm">{t('wildcard_ssl.no_certificate')}</p>}
        <div>
          <label className="block text-sm text-dark-300 mb-1">{t('wildcard_ssl.domain_label')}</label>
          <input
            type="text"
            value={domain}
            onChange={e => setDomain(e.target.value)}
            placeholder={t('wildcard_ssl.domain_placeholder')}
            className="w-full sm:w-80 px-3 py-2 bg-dark-800 border border-dark-700 rounded-lg text-dark-100 placeholder-dark-500 focus:outline-none focus:border-accent-500"
          />
          <p className="text-xs text-dark-500 mt-1">{t('wildcard_ssl.domain_hint')}</p>
          {main && <p className="text-xs text-dark-500 mt-1">{t('wildcard_ssl.issue_more_hint')}</p>}
        </div>

        <CertificateSettingsFields draft={draft} onChange={patch => setDraft(prev => ({ ...prev, ...patch }))} />

        {main && (
          <div>
            <label className="flex items-center gap-2 cursor-pointer w-fit">
              <Checkbox checked={copyServers} onChange={e => setCopyServers(e.target.checked)} />
              <span className="text-sm text-dark-200">{t('wildcard_ssl.copy_servers', { domain: main.domain })}</span>
            </label>
            <p className="text-xs text-dark-500 mt-1">{t('wildcard_ssl.copy_servers_hint')}</p>
          </div>
        )}

        <div className="flex items-center gap-3 flex-wrap">
          <button type="submit" disabled={issuing || !domain.trim() || !draft.token.trim()}
            className="px-4 py-2 bg-accent-500 text-white rounded-lg hover:bg-accent-600 transition-colors disabled:opacity-50 flex items-center gap-2">
            {issuing ? <Loader2 className="w-4 h-4 animate-spin" /> : <ShieldCheck className="w-4 h-4" />}
            {issuing ? t('wildcard_ssl.issuing') : t('wildcard_ssl.issue_new')}
          </button>
          {main && !issuing && (
            <button type="button" onClick={onCancel}
              className="px-4 py-2 text-dark-400 hover:text-dark-200 rounded-lg transition-colors">
              {t('common.cancel')}
            </button>
          )}
          {issuing && <span className="text-xs text-dark-500">{t('wildcard_ssl.dns_note')}</span>}
        </div>
      </form>
    </motion.div>
  )
}


// Страница одного сертификата: настройки выпуска и серверы у каждого свои.
// Монтируется с key по id, поэтому между сертификатами ничего не перетекает
function CertificatePage({
  cert,
  certs,
  settings,
  onCertsChanged,
  onSettingsChanged,
}: {
  cert: WildcardCertificate
  certs: WildcardCertificate[]
  settings: WildcardSSLSettings
  onCertsChanged: () => void
  onSettingsChanged: () => void
}) {
  const { t } = useTranslation()
  const main = certs[0].id === cert.id ? null : certs[0]

  const [renewing, setRenewing] = useState(false)
  const [draft, setDraft] = useState<SettingsDraft>({
    token: '',
    email: cert.email,
    autoRenew: cert.auto_renew,
    renewDays: cert.renew_days_before,
  })
  const [useForPanel, setUseForPanel] = useState(settings.use_for_panel)
  const [savingSettings, setSavingSettings] = useState(false)

  // Servers state
  const [servers, setServers] = useState<WildcardServerConfig[]>([])
  const { servers: allServers } = useNodeCapabilities()
  const [serversLoading, setServersLoading] = useState(true)
  const { openIds: expandedServers, toggle: toggleServerExpanded } = useOpenIds<number>(`wildcard-ssl.open-servers.${cert.id}`)
  const [reloadPresets, setReloadPresets] = useState<WildcardReloadCmdPreset[]>([])
  const [savingReloadPreset, setSavingReloadPreset] = useState(false)

  // Search + bulk selection
  const [searchQuery, setSearchQuery] = useState('')
  const [selectedIds, setSelectedIds] = useState<number[]>([])
  const [showBulkEdit, setShowBulkEdit] = useState(false)
  const [bulkSaving, setBulkSaving] = useState(false)
  const [expandedFolders, setExpandedFolders] = useState<Set<string>>(() => {
    try {
      const raw = localStorage.getItem('wildcard_expanded_folders')
      return raw ? new Set(JSON.parse(raw)) : new Set()
    } catch { return new Set() }
  })
  const { progress: deployProgress, run: runDeploy, cancel: cancelDeploy, reset: resetDeploy } =
    useBulkStream<WildcardDeployResult>()

  const fetchServers = useCallback(async () => {
    try {
      const res = await wildcardSSLApi.getServers(cert.id)
      setServers(res.data.servers)
      setSelectedIds(prev => prev.filter(id => res.data.servers.some(s => s.server_id === id)))
    } catch { /* ignore */ } finally {
      setServersLoading(false)
    }
  }, [cert.id])

  const fetchReloadPresets = useCallback(async () => {
    try {
      const res = await wildcardSSLApi.getReloadCmdPresets()
      setReloadPresets(res.data.presets)
    } catch { /* ignore */ }
  }, [])

  useEffect(() => {
    fetchServers()
    fetchReloadPresets()
  }, [fetchServers, fetchReloadPresets])

  const handleRenew = async () => {
    setRenewing(true)
    try {
      await wildcardSSLApi.renewCertificate(cert.id)
      toast.success(t('wildcard_ssl.renew_success'))
      onCertsChanged()
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || t('wildcard_ssl.renew_error'))
    } finally {
      setRenewing(false)
    }
  }

  // Итоговый тост по done-состоянию стрима; детали ошибок видны в панели прогресса
  const notifyDeployFinished = (state: BulkStreamState<WildcardDeployResult>) => {
    if (state.error) {
      toast.error(state.error, { duration: 8000 })
      return
    }
    if (!state.finished) return
    const failedRows = state.rows.filter(r => r.state === 'error')
    if (failedRows.length === 0) {
      toast.success(t('wildcard_ssl.deploy_success', { success: state.ok, total: state.total }))
    } else {
      const names = failedRows.map(r => r.server_name).join(', ')
      toast.error(t('wildcard_ssl.deploy_partial', { success: state.ok, total: state.total, failed: names }), { duration: 8000 })
    }
  }

  // null — все серверы, включённые у этого сертификата
  const handleDeploy = async (serverIds: number[] | null) => {
    notifyDeployFinished(await runDeploy(wildcardDeployStreamUrl(cert.id), { server_ids: serverIds }))
  }

  const handleDelete = async () => {
    if (!confirm(t('wildcard_ssl.delete_confirm', { domain: cert.domain }))) return
    try {
      await wildcardSSLApi.deleteCertificate(cert.id)
      toast.success('OK')
      onCertsChanged()
    } catch {
      toast.error('Delete failed')
    }
  }

  const handleSaveSettings = async () => {
    setSavingSettings(true)
    try {
      const token = draft.token.trim()
      await wildcardSSLApi.updateCertificateSettings(cert.id, {
        ...settingsPayload(draft),
        ...(token && { cloudflare_api_token: token }),
      })
      if (useForPanel !== settings.use_for_panel) {
        const { data } = await wildcardSSLApi.updateSettings({ use_for_panel: useForPanel })
        if (data.panel_deploy?.success) toast.success(t('wildcard_ssl.panel_applied'))
        else if (data.panel_deploy) {
          toast.error(t('wildcard_ssl.panel_apply_failed', { message: data.panel_deploy.message }), { duration: 8000 })
        }
        onSettingsChanged()
      }
      toast.success(t('wildcard_ssl.settings_saved'))
      setDraft(prev => ({ ...prev, token: '' }))
      onCertsChanged()
    } catch {
      toast.error(t('wildcard_ssl.save_error'))
    } finally {
      setSavingSettings(false)
    }
  }

  const handleSaveReloadPreset = async (command: string) => {
    if (!command) return
    const name = window.prompt(t('wildcard_ssl.reload_preset_save_prompt'))
    if (!name || !name.trim()) return
    setSavingReloadPreset(true)
    try {
      const res = await wildcardSSLApi.saveReloadCmdPreset(name.trim(), command)
      setReloadPresets(res.data.presets)
      toast.success(t('wildcard_ssl.reload_preset_saved'))
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || t('wildcard_ssl.reload_preset_save_failed'))
    } finally {
      setSavingReloadPreset(false)
    }
  }

  const handleDeleteReloadPreset = async (name: string) => {
    if (!confirm(t('wildcard_ssl.reload_preset_delete_confirm'))) return
    try {
      const res = await wildcardSSLApi.deleteReloadCmdPreset(name)
      setReloadPresets(res.data.presets)
    } catch {
      toast.error(t('wildcard_ssl.reload_preset_save_failed'))
    }
  }

  const saveServers = async (serverIds: number[], patch: WildcardServerConfigPatch): Promise<boolean> => {
    try {
      await wildcardSSLApi.updateServers(cert.id, { server_ids: serverIds, ...patch })
      setServers(prev => prev.map(s => serverIds.includes(s.server_id) ? { ...s, ...patch } : s))
      return true
    } catch (err: any) {
      const conflict = err?.response?.status === 409 ? err.response.data.detail : null
      toast.error(conflict ? t('wildcard_ssl.path_conflict', { server: conflict.server, domain: conflict.domain }) : t('wildcard_ssl.save_error'), { duration: 8000 })
      return false
    }
  }

  // Переключатель срабатывает сразу, при отказе панели возвращается на место
  const toggleServers = async (serverIds: number[], enabled: boolean) => {
    setServers(prev => prev.map(s => serverIds.includes(s.server_id) ? { ...s, enabled } : s))
    if (!await saveServers(serverIds, { enabled })) fetchServers()
  }

  const handleCopyServers = async () => {
    if (!main) return
    const configured = servers.some(s => s.enabled || s.deploy_path || s.reload_cmd || s.custom_path_enabled)
    if (configured && !confirm(t('wildcard_ssl.copy_servers_confirm', { domain: main.domain }))) return
    try {
      await wildcardSSLApi.copyServers(cert.id, main.id)
      toast.success(t('wildcard_ssl.servers_copied'))
      fetchServers()
    } catch {
      toast.error(t('wildcard_ssl.save_error'))
    }
  }

  const enabledCount = servers.filter(s => s.enabled).length
  const coversPanel = wildcardCoversDomain(cert.base_domain, settings.panel_domain)
  // Настройка одна на панель и видна у сертификата её домена. Если такого не осталось —
  // у всех, иначе её было бы негде выключить
  const showPanelOption = coversPanel || (
    settings.use_for_panel && !certs.some(c => wildcardCoversDomain(c.base_domain, settings.panel_domain))
  )

  const groupedServers = useMemo(() => {
    const folders = new Map<string, WildcardServerConfig[]>()
    const noFolder: WildcardServerConfig[] = []
    for (const s of servers) {
      if (s.folder) {
        if (!folders.has(s.folder)) folders.set(s.folder, [])
        folders.get(s.folder)!.push(s)
      } else {
        noFolder.push(s)
      }
    }
    return { folders, noFolder }
  }, [servers])

  const sortedFolderNames = useMemo(() => {
    const allNames = [...groupedServers.folders.keys()]
    try {
      const saved: string[] = JSON.parse(localStorage.getItem('dashboard_folder_order') || '[]')
      const ordered = saved.filter(f => allNames.includes(f))
      const rest = allNames.filter(f => !saved.includes(f)).sort()
      return [...ordered, ...rest]
    } catch {
      return allNames.sort()
    }
  }, [groupedServers.folders])

  const filteredGroups = useMemo(() => {
    const q = searchQuery.toLowerCase().trim()
    if (!q) return groupedServers
    const matches = (s: WildcardServerConfig) =>
      s.server_name.toLowerCase().includes(q) || (s.server_url || '').toLowerCase().includes(q)
    const folders = new Map<string, WildcardServerConfig[]>()
    for (const [name, svrs] of groupedServers.folders) {
      // Совпадение по имени папки показывает всю папку целиком
      const matched = name.toLowerCase().includes(q) ? svrs : svrs.filter(matches)
      if (matched.length > 0) folders.set(name, matched)
    }
    return { folders, noFolder: groupedServers.noFolder.filter(matches) }
  }, [searchQuery, groupedServers])

  const filteredServers = useMemo(
    () => [...Array.from(filteredGroups.folders.values()).flat(), ...filteredGroups.noFolder],
    [filteredGroups]
  )

  const hasFolders = groupedServers.folders.size > 0

  const visibleIds = useMemo(() => filteredServers.map(s => s.server_id), [filteredServers])
  const allVisibleSelected = visibleIds.length > 0 && visibleIds.every(id => selectedIds.includes(id))
  const someVisibleSelected = visibleIds.some(id => selectedIds.includes(id))

  const toggleSelect = (id: number) => {
    setSelectedIds(prev => prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id])
  }

  const toggleSelectAllVisible = () => {
    if (allVisibleSelected) {
      setSelectedIds(prev => prev.filter(id => !visibleIds.includes(id)))
    } else {
      setSelectedIds(prev => [...new Set([...prev, ...visibleIds])])
    }
  }

  const clearSelection = () => {
    setSelectedIds([])
    setShowBulkEdit(false)
  }

  const toggleFolderSelect = (folderServers: WildcardServerConfig[]) => {
    const folderIds = folderServers.map(s => s.server_id)
    const allSelected = folderIds.every(id => selectedIds.includes(id))
    if (allSelected) {
      setSelectedIds(prev => prev.filter(id => !folderIds.includes(id)))
    } else {
      setSelectedIds(prev => [...new Set([...prev, ...folderIds])])
    }
  }

  const getFolderCheckState = (folderServers: WildcardServerConfig[]): 'none' | 'some' | 'all' => {
    const count = folderServers.filter(s => selectedIds.includes(s.server_id)).length
    if (count === 0) return 'none'
    if (count === folderServers.length) return 'all'
    return 'some'
  }

  const toggleCollapsed = (folder: string) => {
    setExpandedFolders(prev => {
      const next = new Set(prev)
      if (next.has(folder)) next.delete(folder)
      else next.add(folder)
      writeStorage('wildcard_expanded_folders', JSON.stringify([...next]))
      return next
    })
  }

  // Ноды с закрытым разделом SSL можно выделять (настройки живут в БД панели),
  // но деплой на них панель не отправит
  const eligibleIds = useMemo(
    () => selectedIds.filter(id => nodeAllows(allServers.find(s => s.id === id), 'ssl', 'write')),
    [selectedIds, allServers]
  )
  const blockedCount = selectedIds.length - eligibleIds.length

  const handleBulkDeploy = () => {
    if (eligibleIds.length === 0) {
      toast.error(t('wildcard_ssl.bulk_deploy_blocked', { count: blockedCount }))
      return
    }
    handleDeploy(eligibleIds)
  }

  const renderServerCard = (srv: WildcardServerConfig) => {
    const restricted = !nodeAllows(allServers.find(s => s.id === srv.server_id), 'ssl', 'write')
    return (
      <ServerCard
        key={srv.server_id}
        srv={srv}
        baseDomain={cert.base_domain}
        deploying={deployProgress.rows.some(r => r.server_id === srv.server_id && r.state === 'running')}
        deployDisabled={deployProgress.active || restricted}
        expanded={expandedServers.includes(srv.server_id)}
        selected={selectedIds.includes(srv.server_id)}
        onToggle={(id, enabled) => toggleServers([id], enabled)}
        onExpand={toggleServerExpanded}
        onSelect={toggleSelect}
        onSave={(id, patch) => saveServers([id], patch)}
        onDeploy={id => handleDeploy([id])}
        restricted={restricted}
        reloadPresets={reloadPresets}
        savingReloadPreset={savingReloadPreset}
        onSaveReloadPreset={handleSaveReloadPreset}
        onDeleteReloadPreset={handleDeleteReloadPreset}
        t={t}
      />
    )
  }

  const handleBulkEditSave = async (patch: WildcardServerConfigPatch) => {
    setBulkSaving(true)
    if (await saveServers(selectedIds, patch)) {
      toast.success(t('wildcard_ssl.bulk_updated', { count: selectedIds.length }))
      setShowBulkEdit(false)
    }
    setBulkSaving(false)
  }

  return (
    <>
      {/* Certificate */}
      <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4 }}
        className="card group hover:border-dark-700 transition-all space-y-4">
        <div className="p-4 bg-dark-800/50 rounded-xl border border-dark-700/50">
          <div className="flex items-center justify-between flex-wrap gap-3">
            <div>
              <div className="text-lg font-mono text-dark-100">{cert.domain}</div>
              <div className="text-sm text-dark-400 mt-1">
                {t('wildcard_ssl.expires')}: {cert.expiry_date ? new Date(cert.expiry_date).toLocaleDateString() : '—'}
                <span className={`ml-2 font-medium ${certDaysColor(cert.days_left)}`}>
                  {cert.days_left !== null
                    ? cert.days_left <= 0
                      ? t('wildcard_ssl.expired')
                      : t('wildcard_ssl.days_left', { days: cert.days_left })
                    : ''}
                </span>
              </div>
              {cert.last_renewed && (
                <div className="text-xs text-dark-500 mt-1">
                  {t('wildcard_ssl.renew')}: {new Date(cert.last_renewed).toLocaleDateString()}
                </div>
              )}
              {!serversLoading && (
                <div className={`text-xs mt-1 flex items-center gap-1 ${
                  enabledCount === 0 ? 'text-yellow-400' : 'text-dark-500'
                }`}>
                  <Server className="w-3.5 h-3.5" />
                  {enabledCount === 0
                    ? t('wildcard_ssl.cert_no_servers')
                    : t('wildcard_ssl.cert_servers', { count: enabledCount })}
                </div>
              )}
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              <button onClick={handleRenew} disabled={renewing}
                className="px-3 py-1.5 bg-accent-500/20 text-accent-400 rounded-lg text-sm hover:bg-accent-500/30 transition-colors disabled:opacity-50 flex items-center gap-1.5">
                {renewing ? <Loader2 className="w-4 h-4 animate-spin" /> : <RefreshCw className="w-4 h-4" />}
                {renewing ? t('wildcard_ssl.renewing') : t('wildcard_ssl.renew')}
              </button>
              <button onClick={handleDelete}
                className="px-3 py-1.5 bg-red-500/20 text-red-400 rounded-lg text-sm hover:bg-red-500/30 transition-colors flex items-center gap-1.5">
                <Trash2 className="w-4 h-4" />
                {t('wildcard_ssl.delete')}
              </button>
            </div>
          </div>
        </div>

        {/* key по времени выпуска: после продления компонент пересоздаётся
            и не показывает PEM старого сертификата */}
        <CertificateMaterials key={cert.last_renewed || cert.issued_at} certId={cert.id} />
      </motion.div>

      {/* Issue settings */}
      <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4, delay: 0.1 }}
        className="card group hover:border-dark-700 transition-all">
        <div className="flex items-center gap-2 mb-4">
          <ShieldCheck className="w-5 h-5 text-accent-400" />
          <h2 className="text-lg font-semibold text-dark-100">{t('wildcard_ssl.settings_title')}</h2>
          <FAQIcon screen="WILDCARD_SSL_ACME" size="sm" />
        </div>

        <div className="space-y-4">
          <CertificateSettingsFields
            draft={draft}
            onChange={patch => setDraft(prev => ({ ...prev, ...patch }))}
            saved={cert}
          />

          {showPanelOption && (
            <div className="space-y-2">
              <label className="flex items-center gap-2 cursor-pointer">
                <Checkbox checked={useForPanel} onChange={e => setUseForPanel(e.target.checked)} />
                <span className="text-sm text-dark-200">{t('wildcard_ssl.use_for_panel')}</span>
                {settings.panel_domain && (
                  <span className="text-xs text-dark-500 font-mono">({settings.panel_domain})</span>
                )}
              </label>
              <p className="text-xs text-dark-500 flex items-center gap-1">
                <Info className="w-3.5 h-3.5 shrink-0" />
                {t('wildcard_ssl.use_for_panel_hint')}
              </p>
              {useForPanel && !coversPanel && (
                <div className="flex items-start gap-2 p-3 bg-yellow-500/10 border border-yellow-500/20 rounded-lg">
                  <Info className="w-4 h-4 text-yellow-400 mt-0.5 shrink-0" />
                  <span className="text-xs text-yellow-300">
                    {t('wildcard_ssl.use_for_panel_not_covered', { domain: settings.panel_domain })}
                  </span>
                </div>
              )}
            </div>
          )}

          <button onClick={handleSaveSettings} disabled={savingSettings}
            className="px-4 py-2 bg-accent-500 text-white rounded-lg hover:bg-accent-600 transition-colors disabled:opacity-50 flex items-center gap-2">
            {savingSettings ? <Loader2 className="w-4 h-4 animate-spin" /> : <Save className="w-4 h-4" />}
            {t('wildcard_ssl.save_settings')}
          </button>
        </div>
      </motion.div>

      {/* Server Configuration */}
      <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4, delay: 0.2 }}
        className="card group hover:border-dark-700 transition-all">
        <div className="flex items-center justify-between flex-wrap gap-2 mb-2">
          <div className="flex items-center gap-2">
            <Server className="w-5 h-5 text-accent-400" />
            <h2 className="text-lg font-semibold text-dark-100">{t('wildcard_ssl.servers_title')}</h2>
            {enabledCount > 0 && (
              <span className="text-xs text-accent-400 bg-accent-500/10 px-2 py-0.5 rounded-full">
                {enabledCount}
              </span>
            )}
          </div>
          <div className="flex items-center gap-2 flex-wrap">
            {main && (
              <button onClick={handleCopyServers}
                className="px-3 py-1.5 bg-accent-500/20 text-accent-400 rounded-lg text-sm hover:bg-accent-500/30 transition-colors flex items-center gap-1.5">
                <Copy className="w-4 h-4" />
                {t('wildcard_ssl.fill_from', { domain: main.domain })}
              </button>
            )}
            {enabledCount > 0 && (
              <button onClick={() => handleDeploy(null)} disabled={deployProgress.active}
                className="px-3 py-1.5 bg-blue-500/20 text-blue-400 rounded-lg text-sm hover:bg-blue-500/30 transition-colors disabled:opacity-50 flex items-center gap-1.5">
                {deployProgress.active ? <Loader2 className="w-4 h-4 animate-spin" /> : <Send className="w-4 h-4" />}
                {t('wildcard_ssl.deploy_all')}
              </button>
            )}
          </div>
        </div>

        <p className="text-xs text-dark-500 mb-4 flex items-center gap-1.5">
          <Info className="w-3.5 h-3.5 shrink-0" />
          {t('wildcard_ssl.servers_hint')}
        </p>

        {serversLoading ? (
          <div className="flex items-center justify-center py-8">
            <Loader2 className="w-6 h-6 text-accent-400 animate-spin" />
          </div>
        ) : servers.length === 0 ? (
          <p className="text-dark-400 text-sm py-4">{t('wildcard_ssl.no_servers')}</p>
        ) : (
          <div className="space-y-2">
            {/* Search */}
            <div className="flex items-center gap-2 bg-dark-800 border border-dark-600 rounded-lg px-3 py-1.5">
              <Search className="w-4 h-4 text-dark-400 shrink-0" />
              <input
                type="text"
                value={searchQuery}
                onChange={e => setSearchQuery(e.target.value)}
                placeholder={t('wildcard_ssl.search_placeholder')}
                className="bg-transparent text-sm text-dark-100 placeholder-dark-500 outline-none w-full"
              />
              {searchQuery && (
                <button onClick={() => setSearchQuery('')} className="text-dark-500 hover:text-dark-300 shrink-0">
                  <X className="w-4 h-4" />
                </button>
              )}
            </div>

            {/* Select all */}
            <div className="flex items-center justify-between px-1 pb-1">
              <label className="flex items-center gap-2 cursor-pointer text-xs text-dark-400 hover:text-dark-200 transition-colors">
                <Checkbox
                  checked={allVisibleSelected}
                  indeterminate={someVisibleSelected && !allVisibleSelected}
                  onChange={toggleSelectAllVisible}
                />
                {t('wildcard_ssl.select_all')}
                <span className="text-dark-500">({filteredServers.length})</span>
              </label>
            </div>

            {/* Bulk actions bar */}
            <AnimatePresence>
              {selectedIds.length > 0 && (
                <motion.div
                  initial={{ opacity: 0, y: -5 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0, y: -5 }}
                  className="flex items-center justify-between gap-2 flex-wrap px-3 py-2 rounded-lg bg-accent-500/10 border border-accent-500/30"
                >
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-xs text-accent-300">
                      {t('wildcard_ssl.bulk_selected', { count: selectedIds.length })}
                    </span>
                    {blockedCount > 0 && (
                      <span className="text-2xs text-purple flex items-center gap-1">
                        <Lock className="w-3.5 h-3.5" />
                        {t('wildcard_ssl.bulk_deploy_blocked', { count: blockedCount })}
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5 flex-wrap">
                    <button
                      onClick={() => toggleServers(selectedIds, true)}
                      className="px-2.5 py-1 text-xs rounded-lg text-dark-300 hover:text-accent-400 hover:bg-dark-800/60 transition-colors flex items-center gap-1.5"
                    >
                      <ToggleRight className="w-4 h-4" />
                      {t('wildcard_ssl.bulk_enable')}
                    </button>
                    <button
                      onClick={() => toggleServers(selectedIds, false)}
                      className="px-2.5 py-1 text-xs rounded-lg text-dark-300 hover:text-red-400 hover:bg-dark-800/60 transition-colors flex items-center gap-1.5"
                    >
                      <ToggleLeft className="w-4 h-4" />
                      {t('wildcard_ssl.bulk_disable')}
                    </button>
                    <button
                      onClick={handleBulkDeploy}
                      disabled={eligibleIds.length === 0 || deployProgress.active}
                      className="px-2.5 py-1 text-xs rounded-lg bg-blue-500/20 text-blue-400 hover:bg-blue-500/30 transition-colors disabled:opacity-50 flex items-center gap-1.5"
                    >
                      {deployProgress.active
                        ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        : <Upload className="w-3.5 h-3.5" />}
                      {t('wildcard_ssl.bulk_deploy')}
                    </button>
                    <button
                      onClick={() => setShowBulkEdit(v => !v)}
                      className={`px-2.5 py-1 text-xs rounded-lg transition-colors flex items-center gap-1.5 ${
                        showBulkEdit
                          ? 'bg-accent-500/20 text-accent-300'
                          : 'text-dark-300 hover:text-accent-400 hover:bg-dark-800/60'
                      }`}
                    >
                      <Settings2 className="w-3.5 h-3.5" />
                      {t('wildcard_ssl.bulk_edit')}
                    </button>
                    <button onClick={clearSelection} className="p-1.5 text-dark-400 hover:text-dark-200 transition-colors">
                      <X className="w-4 h-4" />
                    </button>
                  </div>
                </motion.div>
              )}
            </AnimatePresence>

            {/* Bulk edit form */}
            <AnimatePresence>
              {showBulkEdit && selectedIds.length > 0 && (
                <WildcardBulkEditForm
                  count={selectedIds.length}
                  saving={bulkSaving}
                  onSave={handleBulkEditSave}
                  onClose={() => setShowBulkEdit(false)}
                  reloadPresets={reloadPresets}
                  onDeleteReloadPreset={handleDeleteReloadPreset}
                  t={t}
                />
              )}
            </AnimatePresence>

            {/* Deploy progress */}
            <AnimatePresence>
              {(deployProgress.active || deployProgress.total > 0) && (
                <WildcardDeployProgress
                  progress={deployProgress}
                  onClose={resetDeploy}
                  onCancel={cancelDeploy}
                />
              )}
            </AnimatePresence>

            {filteredServers.length === 0 ? (
              <div className="text-center py-6">
                <Search className="w-8 h-8 text-dark-500 mx-auto mb-2" />
                <p className="text-dark-400 text-sm">{t('wildcard_ssl.search_empty')}</p>
              </div>
            ) : !hasFolders ? (
              filteredServers.map(renderServerCard)
            ) : (
              <>
                {sortedFolderNames
                  .filter(name => filteredGroups.folders.has(name))
                  .map(folderName => {
                    const folderServers = filteredGroups.folders.get(folderName)!
                    const allFolderServers = groupedServers.folders.get(folderName)!
                    const checkState = getFolderCheckState(allFolderServers)
                    const isCollapsed = !expandedFolders.has(folderName)
                    const selectedInFolder = allFolderServers.filter(s => selectedIds.includes(s.server_id)).length

                    return (
                      <div key={folderName}>
                        <div className="flex items-center gap-2 p-2 rounded-lg hover:bg-dark-800/50 transition-colors">
                          <Checkbox
                            checked={checkState === 'all'}
                            indeterminate={checkState === 'some'}
                            onChange={() => toggleFolderSelect(allFolderServers)}
                          />
                          <div
                            className="flex items-center gap-2 flex-1 min-w-0 cursor-pointer"
                            onClick={() => toggleCollapsed(folderName)}
                          >
                            {isCollapsed
                              ? <Folder className="w-4 h-4 text-accent-400 shrink-0" />
                              : <FolderOpen className="w-4 h-4 text-accent-400 shrink-0" />}
                            <span className="font-medium text-sm text-dark-200 truncate">{folderName}</span>
                            <span className="text-xs text-dark-500 ml-auto shrink-0">{selectedInFolder}/{allFolderServers.length}</span>
                            <motion.div animate={{ rotate: isCollapsed ? -90 : 0 }} transition={{ duration: 0.15 }}>
                              <ChevronDown className="w-3.5 h-3.5 text-dark-500" />
                            </motion.div>
                          </div>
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
                              <div className="pl-6 space-y-2 pt-1 pb-1">
                                {folderServers.map(renderServerCard)}
                              </div>
                            </motion.div>
                          )}
                        </AnimatePresence>
                      </div>
                    )
                  })}

                {filteredGroups.noFolder.length > 0 && (() => {
                  const checkState = getFolderCheckState(groupedServers.noFolder)
                  const isCollapsed = !expandedFolders.has(NO_FOLDER)
                  const selectedInGroup = groupedServers.noFolder.filter(s => selectedIds.includes(s.server_id)).length

                  return (
                    <div>
                      <div className="flex items-center gap-2 p-2 rounded-lg hover:bg-dark-800/50 transition-colors">
                        <Checkbox
                          checked={checkState === 'all'}
                          indeterminate={checkState === 'some'}
                          onChange={() => toggleFolderSelect(groupedServers.noFolder)}
                        />
                        <div
                          className="flex items-center gap-2 flex-1 min-w-0 cursor-pointer"
                          onClick={() => toggleCollapsed(NO_FOLDER)}
                        >
                          <Server className="w-4 h-4 text-dark-400 shrink-0" />
                          <span className="font-medium text-sm text-dark-400 truncate">{t('bulk_actions.no_folder')}</span>
                          <span className="text-xs text-dark-500 ml-auto shrink-0">{selectedInGroup}/{groupedServers.noFolder.length}</span>
                          <motion.div animate={{ rotate: isCollapsed ? -90 : 0 }} transition={{ duration: 0.15 }}>
                            <ChevronDown className="w-3.5 h-3.5 text-dark-500" />
                          </motion.div>
                        </div>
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
                            <div className="pl-6 space-y-2 pt-1 pb-1">
                              {filteredGroups.noFolder.map(renderServerCard)}
                            </div>
                          </motion.div>
                        )}
                      </AnimatePresence>
                    </div>
                  )
                })()}
              </>
            )}
          </div>
        )}
      </motion.div>
    </>
  )
}


export default function WildcardSSL() {
  const { t } = useTranslation()
  const [certs, setCerts] = useState<WildcardCertificate[]>([])
  const [settings, setSettings] = useState<WildcardSSLSettings>({ use_for_panel: false, panel_domain: '' })
  const [loading, setLoading] = useState(true)
  const [activeCertId, setActiveCertId] = useState<number | null>(null)
  const [addingNew, setAddingNew] = useState(false)
  const [issuing, setIssuing] = useState(false)
  const cert = certs.find(c => c.id === activeCertId) ?? certs[0] ?? null
  const showNew = addingNew || !cert

  const fetchCerts = useCallback(async (): Promise<WildcardCertificate[]> => {
    try {
      const res = await wildcardSSLApi.getCertificates()
      setCerts(res.data.certificates)
      return res.data.certificates
    } catch {
      return []
    }
  }, [])

  const fetchSettings = useCallback(async () => {
    try {
      const res = await wildcardSSLApi.getSettings()
      setSettings(res.data)
    } catch { /* ignore */ }
  }, [])

  useEffect(() => {
    Promise.all([fetchCerts(), fetchSettings()]).then(() => setLoading(false))
  }, [fetchCerts, fetchSettings])

  const handleIssued = async (domain: string) => {
    const issued = (await fetchCerts()).find(c => c.base_domain === domain)
    if (issued) setActiveCertId(issued.id)
    setAddingNew(false)
  }

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      className="space-y-6"
    >
      {/* Header */}
      <div className="flex items-center gap-3">
        <div className="w-10 h-10 rounded-xl bg-gradient-to-br from-accent-500/20 to-accent-600/20 flex items-center justify-center border border-accent-500/20">
          <ShieldCheck className="w-5 h-5 text-accent-400" />
        </div>
        <div>
          <h1 className="text-2xl font-bold text-dark-100 flex items-center gap-2">
            {t('wildcard_ssl.title')}
            <FAQIcon screen="PAGE_WILDCARD_SSL" />
          </h1>
        </div>
      </div>

      {loading ? (
        <div className="flex items-center justify-center py-8">
          <Loader2 className="w-6 h-6 text-accent-400 animate-spin" />
        </div>
      ) : (
        <>
          {cert && (
            <div className="flex flex-wrap gap-2">
              {certs.map(c => (
                <button
                  key={c.id}
                  type="button"
                  onClick={() => { setActiveCertId(c.id); setAddingNew(false) }}
                  className={`flex items-center gap-2 px-3 py-1.5 rounded-lg border text-sm font-mono transition-colors ${
                    !showNew && c.id === cert.id
                      ? 'border-accent-500/50 bg-accent-500/10 text-accent-300'
                      : 'border-dark-700/50 bg-dark-800/50 text-dark-300 hover:text-dark-100'
                  }`}
                >
                  <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${certDotColor(c.days_left)}`} />
                  {c.domain}
                </button>
              ))}
              <button
                type="button"
                onClick={() => setAddingNew(true)}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-dashed text-sm transition-colors ${
                  showNew
                    ? 'border-accent-500/50 bg-accent-500/10 text-accent-300'
                    : 'border-dark-700 text-dark-400 hover:text-dark-100'
                }`}
              >
                {issuing ? <Loader2 className="w-4 h-4 animate-spin" /> : <Plus className="w-4 h-4" />}
                {t('wildcard_ssl.add_certificate')}
              </button>
            </div>
          )}

          {/* Скрыта, а не размонтирована: введённое и идущий выпуск переживают переход к другому сертификату */}
          <div className={showNew ? '' : 'hidden'}>
            <NewCertificate
              main={certs[0] ?? null}
              issuing={issuing}
              setIssuing={setIssuing}
              onIssued={handleIssued}
              onCancel={() => setAddingNew(false)}
            />
          </div>
          {cert && !showNew && (
            <CertificatePage
              key={cert.id}
              cert={cert}
              certs={certs}
              settings={settings}
              onCertsChanged={fetchCerts}
              onSettingsChanged={fetchSettings}
            />
          )}
        </>
      )}
    </motion.div>
  )
}
