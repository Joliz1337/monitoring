import { Fragment, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { Loader2, Network, Server } from 'lucide-react'
import QuarantineAddressRow, { type AddressActions } from './QuarantineAddressRow'
import { releaseItems } from './quarantineRelease'
import { releasable, situationState, type AddressGroup, type CardGroup, type SituationState } from './quarantineGroups'
import { spreadOf, type ProbeIndex } from './quarantineSpread'

// У ноды и у релея бывают десятки отключённых адресов — карточка показывает первые
const ADDRESSES_SHOWN = 10
const CONFIRM_WINDOW_MS = 5000

interface Props extends AddressActions {
  group: CardGroup
  // Карточка релея: в строке адреса — чья это нода, а не на каких релеях он отключён
  byRelay: boolean
  mergePorts: boolean
  now: number
  // Замеры из таблицы потерь и порог отключения; null — ещё не загружены
  probes: ProbeIndex | null
  lossThreshold: number | null
}

interface ReleaseAllProps {
  count: number
  releasing: boolean
  onConfirmed: () => void
}

// Возврат разом пускает клиентов на все больные адреса карточки, а панель час не отключит их заново —
// поэтому со второго нажатия. Подтверждение держится несколько секунд и только за тем числом
// адресов, которое было на кнопке: список обновляется сам
function ReleaseAllButton({ count, releasing, onConfirmed }: ReleaseAllProps) {
  const { t } = useTranslation()
  const [armedFor, setArmedFor] = useState<number | null>(null)
  const confirming = armedFor === count

  useEffect(() => {
    if (armedFor === null) return
    const timer = setTimeout(() => setArmedFor(null), CONFIRM_WINDOW_MS)
    return () => clearTimeout(timer)
  }, [armedFor])

  const click = () => {
    if (!confirming) {
      setArmedFor(count)
      return
    }
    setArmedFor(null)
    onConfirmed()
  }

  return (
    <button
      type="button"
      onClick={click}
      onBlur={() => setArmedFor(null)}
      disabled={releasing}
      title={t('loss.quarantine_release_hint')}
      className={`ml-auto shrink-0 inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs transition-colors disabled:opacity-40 ${
        confirming ? 'text-warning bg-warning/10' : 'text-accent-400 hover:bg-accent-500/10'
      }`}
    >
      {releasing && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
      {t(confirming ? 'loss.quarantine_release_all_confirm' : 'loss.quarantine_release_all', { count })}
    </button>
  )
}

function countWith(addresses: AddressGroup[], states: SituationState[]): number {
  return addresses.filter(address => address.items.some(item => states.includes(situationState(item)))).length
}

export default function QuarantineCard({ group, byRelay, mergePorts, now, probes, lossThreshold, ...actions }: Props) {
  const { t } = useTranslation()
  const [showAll, setShowAll] = useState(false)
  // Число адресов, которые сейчас возвращаются разом; список за это время успевает обновиться и
  // похудеть, а кнопка должна остаться на месте и не дать запустить возврат второй раз
  const [releasingCount, setReleasingCount] = useState<number | null>(null)
  const name = group.title ?? t('loss.owner_unknown')
  const Icon = byRelay ? Network : Server
  const returnable = group.addresses.filter(address => releasable(address.items).length > 0)
  // Пара на запасном для клиентов работает — в «отключено» она не входит, у неё своё число
  const disabled = countWith(group.addresses, ['disabled', 'pending'])
  const onReserve = countWith(group.addresses, ['on_reserve'])
  const wouldDisable = countWith(group.addresses, ['would_disable'])
  const refused = countWith(group.addresses, ['blocked'])
  const shown = showAll ? group.addresses : group.addresses.slice(0, ADDRESSES_SHOWN)
  // Сводка под именем карточки: каждое число переносится на новую строку целиком
  const facts = [{ text: t('loss.quarantine_node_addresses', { count: group.addresses.length }), alarming: false }]
  if (disabled > 0) facts.push({ text: t('loss.quarantine_node_disabled', { count: disabled }), alarming: false })
  if (onReserve > 0) facts.push({ text: t('loss.quarantine_node_on_reserve', { count: onReserve }), alarming: false })
  if (wouldDisable > 0) facts.push({ text: t('loss.quarantine_node_would_disable', { count: wouldDisable }), alarming: false })
  if (refused > 0) facts.push({ text: t('loss.quarantine_node_blocked', { count: refused }), alarming: true })

  const releaseAll = async () => {
    const pairs = returnable.flatMap(address => releasable(address.items))
    setReleasingCount(returnable.length)
    const failed = await releaseItems(pairs)
    setReleasingCount(null)
    if (failed === 0) toast.success(t('loss.quarantine_released_many', { count: returnable.length }))
    else toast.error(t('loss.quarantine_release_failed_many', { failed, total: pairs.length }))
    actions.onReleased()
  }

  return (
    <section aria-label={name} className="bg-dark-900/50 rounded-xl border border-dark-800/50">
      <header className="flex items-center gap-3 pl-4 pr-3 py-3.5">
        <div className="w-9 h-9 rounded-[10px] shrink-0 flex items-center justify-center bg-dark-800/60 text-dark-300">
          <Icon className="w-[18px] h-[18px]" />
        </div>
        <div className="min-w-0">
          <h3 className="text-[15px] font-semibold leading-tight text-dark-100 truncate">{name}</h3>
          <p className="text-xs text-dark-400">
            {facts.map(({ text, alarming }, index) => (
              <Fragment key={text}>
                {index > 0 && ' · '}
                <span className={`whitespace-nowrap ${alarming ? 'text-danger' : ''}`}>{text}</span>
              </Fragment>
            ))}
          </p>
        </div>
        {(returnable.length > 1 || releasingCount !== null) && (
          <ReleaseAllButton
            count={releasingCount ?? returnable.length}
            releasing={releasingCount !== null}
            onConfirmed={releaseAll}
          />
        )}
      </header>
      <ul>
        {shown.map(address => (
          <QuarantineAddressRow
            key={address.key}
            group={address}
            byRelay={byRelay}
            mergePorts={mergePorts}
            now={now}
            spread={probes && spreadOf(address, mergePorts, probes, lossThreshold)}
            {...actions}
          />
        ))}
      </ul>
      {group.addresses.length > ADDRESSES_SHOWN && (
        <button
          type="button"
          onClick={() => setShowAll(prev => !prev)}
          className="w-full px-4 py-2 rounded-b-xl border-t border-dark-800/50 text-xs text-accent-400 hover:bg-accent-500/10 transition-colors"
        >
          {showAll ? t('loss.quarantine_show_less') : t('loss.quarantine_show_all', { count: group.addresses.length })}
        </button>
      )}
    </section>
  )
}
