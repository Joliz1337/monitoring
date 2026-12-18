import { Terminal, KeyRound, Save, Loader2, Plus, X, Network, Shield, Route, Globe, Lock } from 'lucide-react'
import { AnimatePresence, motion } from 'framer-motion'
import { useTranslation } from 'react-i18next'
import { Tooltip } from '../ui/Tooltip'
import { Checkbox } from '../ui/Checkbox'
import { SecretInput } from '../ui/SecretInput'
import CertificateChips from '../wildcard/CertificateChips'
import ReloadCmdPresetChips from '../wildcard/ReloadCmdPresetChips'
import type {
  RemnawaveCertProfile,
  HAProxyConfigProfile,
  FirewallProfile,
  DnatProfile,
  RemnawaveNginxProfile,
  WildcardCertificate,
  WildcardReloadCmdPreset,
} from '../../api/client'

export const NGINX_DOMAIN_PLACEHOLDER = '{{DOMAIN}}'
export const ROOT_PASSWORD_MIN_LENGTH = 8

export interface DeployFormData {
  enabled: boolean
  sshPort: string
  sshUser: string
  sshAuth: 'password' | 'key'
  sshPassword: string
  sshPrivateKey: string
  sshPassphrase: string
  sshPreset: 'none' | 'recommended' | 'maximum'
  changePassword: boolean
  newPassword: string
  useSavedPassword: boolean
  installWarp: boolean
  installOptimizations: boolean
  optProfile: 'vpn' | 'panel'
  optNicMode: 'auto' | 'multiqueue' | 'hybrid' | 'rps'
  installRemnawave: boolean
  remnaCertMode: 'inline' | 'saved'
  remnaCertInline: string
  remnaCertProfileId: number | null
  viaPanel: boolean
  installProxy: boolean
  proxyUrl: string
  haproxyProfileId: number | null
  firewallProfileId: number | null
  dnatProfileId: number | null
  remnawaveNginxProfileId: number | null
  remnawaveNginxDomain: string
  wildcardSslEnabled: boolean
  wildcardReloadCmd: string
  // null — все выпущенные сертификаты
  wildcardCertIds: number[] | null
  dedicatedCert: boolean
}

export const DEPLOY_DEFAULTS: DeployFormData = {
  enabled: false,
  sshPort: '22',
  sshUser: 'root',
  sshAuth: 'password',
  sshPassword: '',
  sshPrivateKey: '',
  sshPassphrase: '',
  sshPreset: 'none',
  changePassword: false,
  newPassword: '',
  useSavedPassword: false,
  installWarp: false,
  installOptimizations: false,
  optProfile: 'vpn',
  optNicMode: 'auto',
  installRemnawave: false,
  remnaCertMode: 'inline',
  remnaCertInline: '',
  remnaCertProfileId: null,
  viaPanel: false,
  installProxy: false,
  proxyUrl: '',
  haproxyProfileId: null,
  firewallProfileId: null,
  dnatProfileId: null,
  remnawaveNginxProfileId: null,
  remnawaveNginxDomain: '',
  wildcardSslEnabled: false,
  wildcardReloadCmd: '',
  wildcardCertIds: null,
  dedicatedCert: false,
}

interface Props {
  deploy: DeployFormData
  onChange: (patch: Partial<DeployFormData>) => void
  remnaCertProfiles: RemnawaveCertProfile[]
  haproxyProfiles: HAProxyConfigProfile[]
  firewallProfiles: FirewallProfile[]
  dnatProfiles: DnatProfile[]
  nginxProfiles: RemnawaveNginxProfile[]
  wildcardCerts: WildcardCertificate[]
  reloadPresets: WildcardReloadCmdPreset[]
  savingCert: boolean
  onSaveCert: () => void
  onDeleteCert: (id: number) => void
  savingReloadPreset: boolean
  onSaveReloadPreset: (command: string) => void
  onDeleteReloadPreset: (name: string) => void
  rootPasswordSaved: boolean
  savingRootPassword: boolean
  // true — пароль сохранён, форма переключается на него
  onSaveRootPassword: (password: string) => Promise<boolean>
  onDeleteRootPassword: () => void
  footerSlot?: React.ReactNode
}

export default function DeployTargetFields({
  deploy,
  onChange,
  remnaCertProfiles,
  haproxyProfiles,
  firewallProfiles,
  dnatProfiles,
  nginxProfiles,
  wildcardCerts,
  reloadPresets,
  savingCert,
  onSaveCert,
  onDeleteCert,
  savingReloadPreset,
  onSaveReloadPreset,
  onDeleteReloadPreset,
  rootPasswordSaved,
  savingRootPassword,
  onSaveRootPassword,
  onDeleteRootPassword,
  footerSlot,
}: Props) {
  const { t } = useTranslation()
  const usesSavedPassword = deploy.useSavedPassword && rootPasswordSaved
  const selectedNginxProfile = nginxProfiles.find(p => p.id === deploy.remnawaveNginxProfileId) ?? null
  const nginxDomainRequired = Boolean(
    selectedNginxProfile && selectedNginxProfile.config_content.includes(NGINX_DOMAIN_PLACEHOLDER),
  )

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-3 gap-3">
        <div>
          <label className="block text-xs text-dark-400 mb-1.5">{t('servers.deploy_ssh_port')}</label>
          <input
            type="text"
            value={deploy.sshPort}
            onChange={(e) => onChange({ sshPort: e.target.value.replace(/\D/g, '') })}
            placeholder="22"
            className="input text-center"
          />
        </div>
        <div className="col-span-2">
          <label className="block text-xs text-dark-400 mb-1.5">{t('servers.deploy_ssh_user')}</label>
          <input
            type="text"
            value={deploy.sshUser}
            onChange={(e) => onChange({ sshUser: e.target.value })}
            placeholder="root"
            className="input"
            autoComplete="off"
          />
        </div>
      </div>

      <div>
        <label className="block text-xs text-dark-400 mb-1.5">{t('servers.deploy_ssh_auth')}</label>
        <div className="flex gap-2 mb-2">
          {(['password', 'key'] as const).map(m => (
            <button
              key={m}
              type="button"
              onClick={() => onChange({ sshAuth: m })}
              className={`btn text-sm flex-1 ${deploy.sshAuth === m ? 'btn-primary' : 'btn-secondary'}`}
            >
              {m === 'password' ? <KeyRound className="w-4 h-4" /> : <Terminal className="w-4 h-4" />}
              {t(m === 'password' ? 'servers.deploy_auth_password' : 'servers.deploy_auth_key')}
            </button>
          ))}
        </div>
        {deploy.sshAuth === 'password' ? (
          <SecretInput
            value={deploy.sshPassword}
            onChange={(e) => onChange({ sshPassword: e.target.value })}
            placeholder={t('servers.deploy_ssh_password')}
            className="input"
          />
        ) : (
          <div className="space-y-2">
            <textarea
              value={deploy.sshPrivateKey}
              onChange={(e) => onChange({ sshPrivateKey: e.target.value })}
              placeholder={t('servers.deploy_ssh_key_placeholder')}
              className="input font-mono text-xs resize-none w-full min-h-[88px]"
            />
            <SecretInput
              value={deploy.sshPassphrase}
              onChange={(e) => onChange({ sshPassphrase: e.target.value })}
              placeholder={t('servers.deploy_ssh_passphrase')}
              className="input"
            />
          </div>
        )}
      </div>

      <div className="space-y-3 pt-1">
        <p className="text-xs text-dark-400">{t('servers.deploy_ssh_hardening')}</p>

        <div>
          <label className="block text-xs text-dark-400 mb-1.5">{t('servers.deploy_ssh_preset')}</label>
          <div className="flex gap-2">
            {(['none', 'recommended', 'maximum'] as const).map(p => (
              <button
                key={p}
                type="button"
                onClick={() => onChange({ sshPreset: p })}
                className={`btn text-xs flex-1 ${deploy.sshPreset === p ? 'btn-primary' : 'btn-secondary'}`}
              >
                {t(`servers.deploy_preset_${p}`)}
              </button>
            ))}
          </div>
        </div>

        <label className="flex items-center gap-2.5 cursor-pointer">
          <Checkbox
            checked={deploy.changePassword}
            onChange={(e) => onChange({
              changePassword: e.target.checked,
              useSavedPassword: e.target.checked && rootPasswordSaved,
            })}
          />
          <span className="text-sm text-dark-200">{t('servers.deploy_change_password')}</span>
        </label>
        {deploy.changePassword && (
          <div className="ml-6 space-y-2">
            {rootPasswordSaved && (
              <div className="flex flex-wrap gap-2">
                <div
                  className={`flex items-center rounded-lg border text-xs overflow-hidden ${
                    usesSavedPassword
                      ? 'border-accent-500/50 bg-accent-500/10'
                      : 'border-dark-700/50 bg-dark-800/50'
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => onChange({ useSavedPassword: true })}
                    className={`px-2.5 py-1.5 transition-colors ${
                      usesSavedPassword ? 'text-accent-300' : 'text-dark-200 hover:text-dark-50'
                    }`}
                  >
                    {t('servers.deploy_password_saved_chip')}
                  </button>
                  <Tooltip label={t('common.delete')}>
                    <button
                      type="button"
                      onClick={onDeleteRootPassword}
                      className="px-1.5 py-1.5 text-dark-500 hover:text-danger hover:bg-danger/10 transition-colors"
                    >
                      <X className="w-4 h-4" />
                    </button>
                  </Tooltip>
                </div>
                <button
                  type="button"
                  onClick={() => onChange({ useSavedPassword: false })}
                  className={`flex items-center gap-1 px-2.5 py-1.5 rounded-lg border text-xs transition-colors ${
                    usesSavedPassword
                      ? 'border-dark-700/50 bg-dark-800/50 text-dark-200 hover:text-dark-50'
                      : 'border-accent-500/50 bg-accent-500/10 text-accent-300'
                  }`}
                >
                  <Plus className="w-3.5 h-3.5" />
                  {t('servers.deploy_password_other')}
                </button>
              </div>
            )}
            {!usesSavedPassword && (
              <>
                <SecretInput
                  value={deploy.newPassword}
                  onChange={(e) => onChange({ newPassword: e.target.value })}
                  placeholder={t('servers.deploy_new_password')}
                  className="input"
                />
                <button
                  type="button"
                  onClick={async () => {
                    if (await onSaveRootPassword(deploy.newPassword)) {
                      onChange({ useSavedPassword: true, newPassword: '' })
                    }
                  }}
                  disabled={savingRootPassword || deploy.newPassword.length < ROOT_PASSWORD_MIN_LENGTH}
                  className="btn btn-secondary text-xs"
                >
                  {savingRootPassword ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
                  {t('servers.deploy_password_save')}
                </button>
              </>
            )}
          </div>
        )}
      </div>

      <label className="flex items-start gap-2.5 cursor-pointer">
        <Checkbox
          checked={deploy.dedicatedCert}
          onChange={(e) => onChange({ dedicatedCert: e.target.checked })}
          className="mt-0.5"
        />
        <span className="text-sm text-dark-200">
          <span className="flex items-center gap-1.5">
            <KeyRound className="w-3.5 h-3.5 text-dark-400" />
            {t('servers.deploy_dedicated_cert')}
          </span>
          <span className="block text-xs text-dark-500">{t('servers.deploy_dedicated_cert_hint')}</span>
        </span>
      </label>

      <div className="space-y-3 pt-1">
        <p className="text-xs text-dark-400">{t('servers.deploy_extras')}</p>

        <label className="flex items-center gap-2.5 cursor-pointer">
          <Checkbox
            checked={deploy.installWarp}
            onChange={(e) => onChange({ installWarp: e.target.checked })}
          />
          <span className="text-sm text-dark-200">{t('servers.deploy_install_warp')}</span>
        </label>

        <label className="flex items-start gap-2.5 cursor-pointer">
          <Checkbox
            checked={deploy.installOptimizations}
            onChange={(e) => onChange({ installOptimizations: e.target.checked })}
            className="mt-0.5"
          />
          <span className="text-sm text-dark-200">
            {t('servers.deploy_install_optimizations')}
            <span className="block text-xs text-dark-500">{t('servers.deploy_optimizations_hint')}</span>
          </span>
        </label>
        {deploy.installOptimizations && (
          <div className="ml-6 space-y-2">
            <div>
              <label className="block text-xs text-dark-400 mb-1">{t('servers.deploy_opt_profile')}</label>
              <div className="flex gap-2">
                {(['vpn', 'panel'] as const).map(p => (
                  <button
                    key={p}
                    type="button"
                    onClick={() => onChange({ optProfile: p })}
                    className={`btn text-xs flex-1 ${deploy.optProfile === p ? 'btn-primary' : 'btn-secondary'}`}
                  >
                    {t(p === 'vpn' ? 'servers.deploy_opt_vpn' : 'servers.deploy_opt_universal')}
                  </button>
                ))}
              </div>
            </div>
            <div>
              <label className="block text-xs text-dark-400 mb-1">{t('servers.deploy_opt_nic')}</label>
              <div className="flex gap-2">
                {(['auto', 'multiqueue', 'hybrid', 'rps'] as const).map(m => (
                  <button
                    key={m}
                    type="button"
                    onClick={() => onChange({ optNicMode: m })}
                    className={`btn text-xs flex-1 ${deploy.optNicMode === m ? 'btn-primary' : 'btn-secondary'}`}
                  >
                    {t(`servers.deploy_nic_${m}`)}
                  </button>
                ))}
              </div>
            </div>
          </div>
        )}

        <label className="flex items-center gap-2.5 cursor-pointer">
          <Checkbox
            checked={deploy.installRemnawave}
            onChange={(e) => onChange({
              installRemnawave: e.target.checked,
              remnaCertMode: e.target.checked && remnaCertProfiles.length > 0 ? 'saved' : 'inline',
            })}
          />
          <span className="text-sm text-dark-200">{t('servers.deploy_install_remnawave')}</span>
        </label>
        <AnimatePresence>
          {deploy.installRemnawave && (
            <motion.div
              className="ml-6 space-y-2 overflow-hidden"
              initial={{ height: 0, opacity: 0 }}
              animate={{ height: 'auto', opacity: 1 }}
              exit={{ height: 0, opacity: 0 }}
              transition={{ duration: 0.15 }}
            >
              <div className="flex flex-wrap gap-2">
                {remnaCertProfiles.map(p => {
                  const active = deploy.remnaCertMode === 'saved' && deploy.remnaCertProfileId === p.id
                  return (
                    <div
                      key={p.id}
                      className={`flex items-center rounded-lg border text-xs overflow-hidden ${
                        active
                          ? 'border-accent-500/50 bg-accent-500/10'
                          : 'border-dark-700/50 bg-dark-800/50'
                      }`}
                    >
                      <button
                        type="button"
                        onClick={() => onChange({
                          remnaCertMode: 'saved',
                          remnaCertProfileId: p.id,
                        })}
                        className={`px-2.5 py-1.5 transition-colors ${
                          active ? 'text-accent-300' : 'text-dark-200 hover:text-dark-50'
                        }`}
                      >
                        {p.name}
                      </button>
                      <Tooltip label={t('common.delete')}>
                        <button
                          type="button"
                          onClick={() => onDeleteCert(p.id)}
                          className="px-1.5 py-1.5 text-dark-500 hover:text-danger hover:bg-danger/10 transition-colors"
                        >
                          <X className="w-4 h-4" />
                        </button>
                      </Tooltip>
                    </div>
                  )
                })}
                <button
                  type="button"
                  onClick={() => onChange({
                    remnaCertMode: 'inline',
                    remnaCertProfileId: null,
                  })}
                  className={`flex items-center gap-1 px-2.5 py-1.5 rounded-lg border text-xs transition-colors ${
                    deploy.remnaCertMode === 'inline'
                      ? 'border-accent-500/50 bg-accent-500/10 text-accent-300'
                      : 'border-dark-700/50 bg-dark-800/50 text-dark-200 hover:text-dark-50'
                  }`}
                >
                  <Plus className="w-3.5 h-3.5" />
                  {t('servers.deploy_remna_new')}
                </button>
              </div>
              {deploy.remnaCertMode === 'inline' && (
                <>
                  <textarea
                    value={deploy.remnaCertInline}
                    onChange={(e) => onChange({ remnaCertInline: e.target.value })}
                    placeholder={t('servers.deploy_remna_cert_placeholder')}
                    className="input font-mono text-xs resize-none w-full min-h-[72px]"
                  />
                  <button
                    type="button"
                    onClick={onSaveCert}
                    disabled={savingCert || !deploy.remnaCertInline.trim()}
                    className="btn btn-secondary text-xs"
                  >
                    {savingCert ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
                    {t('servers.deploy_remna_save')}
                  </button>
                </>
              )}

              <div>
                <label className="block text-xs text-dark-400 mb-1.5 flex items-center gap-1.5">
                  <Globe className="w-3.5 h-3.5" />
                  {t('servers.deploy_nginx_profile')}
                </label>
                <select
                  value={deploy.remnawaveNginxProfileId ?? ''}
                  onChange={(e) => onChange({ remnawaveNginxProfileId: e.target.value ? Number(e.target.value) : null })}
                  className="input"
                >
                  <option value="">{t('servers.deploy_profile_none')}</option>
                  {nginxProfiles.map(p => (
                    <option key={p.id} value={p.id}>{p.name}</option>
                  ))}
                </select>
              </div>
              {selectedNginxProfile && (
                nginxDomainRequired ? (
                  <div>
                    <input
                      type="text"
                      value={deploy.remnawaveNginxDomain}
                      onChange={(e) => onChange({ remnawaveNginxDomain: e.target.value })}
                      placeholder={t('servers.deploy_nginx_domain_placeholder')}
                      className="input"
                      autoComplete="off"
                    />
                    <p className="text-xs text-dark-500 mt-1">{t('servers.deploy_nginx_domain_hint')}</p>
                  </div>
                ) : (
                  <p className="text-xs text-dark-500">{t('servers.deploy_nginx_wildcard_hint')}</p>
                )
              )}
            </motion.div>
          )}
        </AnimatePresence>

        <div>
          <label className="flex items-center gap-2.5 cursor-pointer">
            <Checkbox
              checked={deploy.viaPanel}
              onChange={(e) => onChange({ viaPanel: e.target.checked, installProxy: false })}
            />
            <span className="text-sm text-dark-200">{t('servers.deploy_via_panel')}</span>
          </label>
          <p className="text-xs text-dark-500 mt-1 ml-6">{t('servers.deploy_via_panel_hint')}</p>
        </div>

        <label className="flex items-center gap-2.5 cursor-pointer">
          <Checkbox
            checked={deploy.installProxy}
            onChange={(e) => onChange({ installProxy: e.target.checked, viaPanel: false })}
          />
          <span className="text-sm text-dark-200">{t('servers.deploy_install_proxy')}</span>
        </label>
        {deploy.installProxy && (
          <div className="ml-6">
            <input
              type="text"
              value={deploy.proxyUrl}
              onChange={(e) => onChange({ proxyUrl: e.target.value })}
              placeholder={t('servers.deploy_proxy_placeholder')}
              className="input"
              autoComplete="off"
            />
            <p className="text-xs text-dark-500 mt-1">{t('servers.deploy_proxy_hint')}</p>
          </div>
        )}
      </div>

      <div className="space-y-3 pt-1">
        <p className="text-xs text-dark-400">{t('servers.deploy_bindings')}</p>

        <div>
          <label className="block text-xs text-dark-400 mb-1.5 flex items-center gap-1.5">
            <Network className="w-3.5 h-3.5" />
            {t('servers.deploy_haproxy_profile')}
          </label>
          <select
            value={deploy.haproxyProfileId ?? ''}
            onChange={(e) => onChange({ haproxyProfileId: e.target.value ? Number(e.target.value) : null })}
            className="input"
          >
            <option value="">{t('servers.deploy_profile_none')}</option>
            {haproxyProfiles.map(p => (
              <option key={p.id} value={p.id}>{p.name}</option>
            ))}
          </select>
        </div>

        <div>
          <label className="block text-xs text-dark-400 mb-1.5 flex items-center gap-1.5">
            <Shield className="w-3.5 h-3.5" />
            {t('servers.deploy_firewall_profile')}
          </label>
          <select
            value={deploy.firewallProfileId ?? ''}
            onChange={(e) => onChange({ firewallProfileId: e.target.value ? Number(e.target.value) : null })}
            className="input"
          >
            <option value="">{t('servers.deploy_profile_none')}</option>
            {firewallProfiles.map(p => (
              <option key={p.id} value={p.id}>{p.name}</option>
            ))}
          </select>
        </div>

        <div>
          <label className="block text-xs text-dark-400 mb-1.5 flex items-center gap-1.5">
            <Route className="w-3.5 h-3.5" />
            {t('servers.deploy_dnat_profile')}
          </label>
          <select
            value={deploy.dnatProfileId ?? ''}
            onChange={(e) => onChange({ dnatProfileId: e.target.value ? Number(e.target.value) : null })}
            className="input"
          >
            <option value="">{t('servers.deploy_profile_none')}</option>
            {dnatProfiles.map(p => (
              <option key={p.id} value={p.id}>{p.name}</option>
            ))}
          </select>
        </div>

        <label className="flex items-start gap-2.5 cursor-pointer">
          <Checkbox
            checked={deploy.wildcardSslEnabled}
            onChange={(e) => onChange({ wildcardSslEnabled: e.target.checked })}
            className="mt-0.5"
          />
          <span className="text-sm text-dark-200">
            <span className="flex items-center gap-1.5">
              <Lock className="w-3.5 h-3.5 text-dark-400" />
              {t('servers.deploy_wildcard_ssl')}
            </span>
            <span className="block text-xs text-dark-500">{t('servers.deploy_wildcard_ssl_hint')}</span>
          </span>
        </label>
        <AnimatePresence>
          {deploy.wildcardSslEnabled && (
            <motion.div
              className="ml-6 space-y-2 overflow-hidden"
              initial={{ height: 0, opacity: 0 }}
              animate={{ height: 'auto', opacity: 1 }}
              exit={{ height: 0, opacity: 0 }}
              transition={{ duration: 0.15 }}
            >
              {/* С одним сертификатом выбирать нечего — он и раскатается */}
              {wildcardCerts.length > 1 && (
                <>
                  <label className="block text-xs text-dark-400">{t('servers.deploy_wildcard_certs')}</label>
                  <CertificateChips
                    certificates={wildcardCerts}
                    selected={deploy.wildcardCertIds ?? wildcardCerts.map(c => c.id)}
                    onChange={(ids) => onChange({ wildcardCertIds: ids })}
                  />
                </>
              )}
              <label className="block text-xs text-dark-400">{t('servers.deploy_wildcard_reload_cmd')}</label>
              <ReloadCmdPresetChips
                presets={reloadPresets}
                value={deploy.wildcardReloadCmd}
                onPick={(command) => onChange({ wildcardReloadCmd: command })}
                onDelete={onDeleteReloadPreset}
                onSaveCurrent={() => onSaveReloadPreset(deploy.wildcardReloadCmd.trim())}
                saving={savingReloadPreset}
              />
              <input
                type="text"
                value={deploy.wildcardReloadCmd}
                onChange={(e) => onChange({ wildcardReloadCmd: e.target.value })}
                placeholder={t('wildcard_ssl.reload_cmd_placeholder')}
                className="input font-mono text-xs"
                maxLength={512}
                autoComplete="off"
              />
              <p className="text-xs text-dark-500">{t('servers.deploy_wildcard_reload_hint')}</p>
            </motion.div>
          )}
        </AnimatePresence>
      </div>

      {footerSlot}
    </div>
  )
}
