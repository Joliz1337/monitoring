import { useTranslation } from 'react-i18next'
import { Split } from 'lucide-react'
import type { ReserveLink } from '../../api/client'
import { formatMoment } from './SavedAnswerNote'

/**
 * Плашка страницы сервера: его основной адрес не отвечает, панель держит связь
 * через запасной. Сервер при этом в сети, поэтому без плашки молчащий адрес,
 * на который могут ходить клиенты, остался бы незамеченным.
 */
export default function ReserveLinkBanner({ link }: { link: ReserveLink }) {
  const { t, i18n } = useTranslation()
  return (
    <div className="flex items-center gap-3 p-4 bg-warning/10 border border-warning/30 rounded-xl mb-6">
      <div className="flex-shrink-0 p-2 bg-warning/20 rounded-lg">
        <Split className="w-5 h-5 text-warning" />
      </div>
      <div className="min-w-0">
        <div className="text-warning font-medium">{t('reserve_link.title')}</div>
        <div className="text-warning/70 text-sm mt-1">
          {t('reserve_link.text', { address: link.address, time: formatMoment(link.since, i18n.language) })}
        </div>
      </div>
    </div>
  )
}
