import { useId } from 'react'
import { useTranslation } from 'react-i18next'
import { AlertTriangle } from 'lucide-react'

const NAMES_IN_WARNING = 5

interface Props {
  enabled: boolean
  /** Имена релеев, чья нода запрет назначений ещё не умеет */
  outdatedRelays: string[]
  minNodeVersion: string
  onChange: (enabled: boolean) => void
}

export function DestBanSwitch({ enabled, outdatedRelays, minNodeVersion, onChange }: Props) {
  const { t } = useTranslation()
  const labelId = useId()

  const shown = outdatedRelays.slice(0, NAMES_IN_WARNING).join(', ')
  const rest = outdatedRelays.length - NAMES_IN_WARNING
  const names = rest > 0 ? `${shown} ${t('torrent_blocker.more_servers', { count: rest })}` : shown

  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-3">
        <span id={labelId} className="text-sm text-dark-300">{t('torrent_blocker.dest_ban')}</span>
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-labelledby={labelId}
          onClick={() => onChange(!enabled)}
          className={`relative w-10 h-5 rounded-full shrink-0 transition-colors ${
            enabled ? 'bg-accent-500' : 'bg-dark-700'
          }`}
        >
          <div className={`absolute top-0.5 left-0.5 w-4 h-4 rounded-full bg-white transition-transform ${
            enabled ? 'translate-x-5' : ''
          }`} />
        </button>
      </div>
      <p className="text-xs text-dark-500">{t('torrent_blocker.dest_ban_hint')}</p>
      {enabled && outdatedRelays.length > 0 && (
        <div className="flex items-start gap-1.5 text-xs text-amber-400">
          <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
          <span>{t('torrent_blocker.dest_ban_old_nodes', { version: minNodeVersion, servers: names })}</span>
        </div>
      )}
    </div>
  )
}
