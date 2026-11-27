import { ChevronDown, ChevronRight } from 'lucide-react'
import { CopyableIp } from '../ui/CopyableIp'

interface SubnetLabelProps {
  subnet: string
  count: number
  expanded: boolean
  muted?: boolean
}

// Свёрнутая подсеть /24 в списке IP; раскрывает её клик по строке, в которой она стоит
export function SubnetLabel({ subnet, count, expanded, muted = false }: SubnetLabelProps) {
  const Chevron = expanded ? ChevronDown : ChevronRight
  return (
    <span className="inline-flex items-center gap-2">
      <Chevron className="w-3.5 h-3.5 shrink-0 text-dark-500" />
      <CopyableIp value={subnet} className={`font-mono ${muted ? 'text-dark-400' : 'text-dark-100'}`} />
      <span className="px-1.5 py-0.5 rounded-md bg-dark-800/70 text-2xs font-medium text-dark-400">{count} IP</span>
    </span>
  )
}
