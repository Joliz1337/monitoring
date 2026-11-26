import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Split } from 'lucide-react'
import { serversApi, type ServerReserveLink } from '../../api/client'

// У релея бывают сотни адресов: в подсказке — первые, остальные числом
const NAMED_SHOWN = 6

interface Props {
  serverId: number
  value: string
  onChange: (value: string) => void
}

/** Запасные адреса связи в форме сервера: вписанные оператором и те, что нода назвала сама. */
export default function ReserveLinkField({ serverId, value, onChange }: Props) {
  const { t } = useTranslation()
  const [info, setInfo] = useState<ServerReserveLink | null>(null)

  useEffect(() => {
    let cancelled = false
    serversApi.reserveLink(serverId)
      .then(res => { if (!cancelled) setInfo(res.data) })
      // Подсказка необязательна: поле работает и без неё
      .catch(() => {})
    return () => { cancelled = true }
  }, [serverId])

  return (
    <div>
      <label className="block text-sm text-dark-300 mb-2 flex items-center gap-2">
        <Split className="w-4 h-4" />
        {t('servers.reserve_link_label')}
      </label>
      <input
        type="text"
        value={value}
        onChange={e => onChange(e.target.value)}
        placeholder="203.0.113.7, 203.0.113.8:19100"
        className="input font-mono"
        autoComplete="off"
        spellCheck={false}
      />
      <p className="text-xs text-dark-500 mt-1.5">{t('servers.reserve_link_hint')}</p>
      {info && <ReserveLinkNotes info={info} />}
    </div>
  )
}

function ReserveLinkNotes({ info }: { info: ServerReserveLink }) {
  const { t } = useTranslation()
  if (!info.usable) {
    return <p className="text-xs text-warning mt-1.5">{t('servers.reserve_link_legacy')}</p>
  }
  const named = info.addresses.filter(entry => !entry.manual).map(entry => entry.address)
  const hidden = named.length - NAMED_SHOWN

  return (
    <div className="mt-1.5 space-y-1 text-xs">
      {info.link && (
        <p className="text-warning">{t('servers.reserve_link_active', { address: info.link.address })}</p>
      )}
      {!info.enabled && <p className="text-dark-400">{t('servers.reserve_link_disabled')}</p>}
      {!info.node_addresses_trusted && (
        <p className="text-dark-400">{t('servers.reserve_link_untrusted')}</p>
      )}
      {named.length > 0 && (
        <p className="text-dark-400">
          {t('servers.reserve_link_named')}{' '}
          <span className="font-mono text-dark-300">{named.slice(0, NAMED_SHOWN).join(', ')}</span>
          {hidden > 0 && <> {t('servers.reserve_link_more', { count: hidden })}</>}
        </p>
      )}
    </div>
  )
}
