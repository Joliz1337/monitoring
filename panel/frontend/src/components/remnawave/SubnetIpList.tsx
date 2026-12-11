import { useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import { ExternalLink, Trash2 } from 'lucide-react'
import type { RemnawaveUserIp } from '../../api/client'
import { useToggleSet } from '../../hooks/useToggleSet'
import { groupBySubnet, isSubnet } from '../../utils/subnet'
import { Tooltip } from '../ui/Tooltip'
import { SubnetLabel } from './SubnetLabel'

interface SubnetIpListProps {
  ips: RemnawaveUserIp[]
  onDeleteIp: (ip: string) => void
}

// Текущие IP пользователя в карточке аномалии: свёрнуты по /24, подсеть раскрывается в адреса
export default function SubnetIpList({ ips, onDeleteIp }: SubnetIpListProps) {
  const subnets = useMemo(() => groupBySubnet(ips, ip => ip.source_ip), [ips])
  const [expanded, toggleExpanded] = useToggleSet<string>()

  return (
    <div className="space-y-1">
      {subnets.map(({ subnet, items }) => {
        if (!isSubnet(subnet)) return <IpLine key={subnet} ip={items[0]} onDeleteIp={onDeleteIp} />
        const open = expanded.has(subnet)
        return (
          <div key={subnet} className="space-y-1">
            <div
              onClick={() => toggleExpanded(subnet)}
              aria-expanded={open}
              className="flex items-center justify-between py-2 px-3 bg-dark-800/40 rounded-xl cursor-pointer transition-colors hover:bg-dark-800/60"
            >
              <SubnetLabel subnet={subnet} count={items.length} expanded={open} />
              {/* Адреса приходят от свежих к давним: первый — виденный последним */}
              <LastSeen value={items[0].last_seen} />
            </div>
            {open && (
              <div className="space-y-1 pl-6">
                {items.map(ip => <IpLine key={ip.source_ip} ip={ip} onDeleteIp={onDeleteIp} />)}
              </div>
            )}
          </div>
        )
      })}
    </div>
  )
}

function LastSeen({ value }: { value: string | null }) {
  if (!value) return null
  return <span className="text-dark-500 text-xs">{new Date(value).toLocaleString()}</span>
}

function IpLine({ ip, onDeleteIp }: { ip: RemnawaveUserIp; onDeleteIp: (ip: string) => void }) {
  const { t } = useTranslation()
  return (
    <div className="flex items-center justify-between py-2 px-3 bg-dark-800/40 rounded-xl group transition-colors hover:bg-dark-800/60">
      <div className="flex items-center gap-2">
        <span className="text-dark-100 font-mono text-sm">{ip.source_ip}</span>
        <a
          href={`https://check-host.net/ip-info?host=${encodeURIComponent(ip.source_ip)}`}
          target="_blank"
          rel="noopener noreferrer"
          className="text-dark-500 hover:text-accent-400 transition-colors"
        >
          <ExternalLink className="w-3.5 h-3.5" />
        </a>
      </div>
      <div className="flex items-center gap-3">
        <LastSeen value={ip.last_seen} />
        <Tooltip label={t('common.delete')}>
          <button
            onClick={() => onDeleteIp(ip.source_ip)}
            className="opacity-60 group-hover:opacity-100 p-1.5 hover:bg-danger/20 rounded-lg text-danger transition-all"
          >
            <Trash2 className="w-4 h-4" />
          </button>
        </Tooltip>
      </div>
    </div>
  )
}
