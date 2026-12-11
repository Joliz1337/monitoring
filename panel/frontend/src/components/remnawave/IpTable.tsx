import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { motion } from 'framer-motion'
import { ArrowDown, ArrowUp, ExternalLink, Globe, MapPin, Search, X } from 'lucide-react'
import {
  remnawaveApi, type RemnawaveGeoIpRow, type RemnawaveGeoIpsParams, type RemnawaveGeoSubnetRow,
} from '../../api/client'
import { useToggleSet } from '../../hooks/useToggleSet'
import { getFlag } from '../../utils/format'
import { isSubnet } from '../../utils/subnet'
import { CopyableIp } from '../ui/CopyableIp'
import { Toggle } from '../ui/Toggle'
import { Tooltip } from '../ui/Tooltip'
import { formatAgo } from './geo'
import { ProviderBadge } from './ProviderBadge'
import { SubnetLabel } from './SubnetLabel'

const PAGE_SIZE = 50
const SUBNET_SIZE = 256
const COLUMN_COUNT = 6
const SEARCH_DEBOUNCE_MS = 300

type SortColumn = NonNullable<RemnawaveGeoIpsParams['sort']>
// Фильтр таблицы. С ним же подсеть запрашивает свои адреса — раскрытый список
// сходится со счётчиком в свёрнутой строке
type TableFilters = Omit<RemnawaveGeoIpsParams, 'subnet' | 'offset' | 'limit'>
type IpRowData = Omit<RemnawaveGeoIpRow, 'lat' | 'lon'>
type RowDetails = Omit<IpRowData, 'ip'>

interface IpTableProps {
  bbox: string | null
  place: string | null
  node: string | null
  refreshKey: number
  onClearPlace: () => void
  onOpenUser: (userId: number) => void
}

export default function IpTable({ bbox, place, node, refreshKey, onClearPlace, onOpenUser }: IpTableProps) {
  const { t, i18n } = useTranslation()
  const [searchInput, setSearchInput] = useState('')
  const [search, setSearch] = useState('')
  const [activeOnly, setActiveOnly] = useState(true)
  const [sort, setSort] = useState<SortColumn>('last_seen')
  const [dir, setDir] = useState<'asc' | 'desc'>('desc')
  const [rows, setRows] = useState<RemnawaveGeoSubnetRow[]>([])
  const [total, setTotal] = useState(0)
  const [ipsTotal, setIpsTotal] = useState(0)
  const [loading, setLoading] = useState(true)
  const [expanded, toggleExpanded] = useToggleSet<string>()

  useEffect(() => {
    const timer = window.setTimeout(() => setSearch(searchInput.trim()), SEARCH_DEBOUNCE_MS)
    return () => window.clearTimeout(timer)
  }, [searchInput])

  const filters = useMemo<TableFilters>(() => ({
    bbox: place ? undefined : bbox ?? undefined,
    place: place ?? undefined,
    node: node ?? undefined,
    search: search || undefined,
    active_only: activeOnly,
    sort,
    dir,
  }), [bbox, place, node, search, activeOnly, sort, dir])

  const filterKey = JSON.stringify(filters)
  const [page, setPage] = useState({ key: filterKey, offset: 0 })
  const offset = page.key === filterKey ? page.offset : 0
  const setOffset = (value: number) => setPage({ key: filterKey, offset: value })
  const requestId = useRef(0)

  const fetchRows = useCallback(async () => {
    const id = ++requestId.current
    try {
      const res = await remnawaveApi.getGeoSubnets({ ...filters, offset, limit: PAGE_SIZE })
      if (id !== requestId.current) return
      setRows(res.data.rows)
      setTotal(res.data.total)
      setIpsTotal(res.data.ips_total)
    } catch { /* таблица останется с прошлыми данными до следующего обновления */ } finally {
      if (id === requestId.current) setLoading(false)
    }
  }, [filters, offset])

  useEffect(() => { fetchRows() }, [fetchRows, refreshKey])

  const toggleSort = (column: SortColumn) => {
    if (sort === column) {
      setDir(d => (d === 'desc' ? 'asc' : 'desc'))
      return
    }
    setSort(column)
    setDir(column === 'last_seen' ? 'desc' : 'asc')
  }

  const lang = i18n.language
  const placeName = place?.split('|')[1]

  return (
    <div className="card !p-0 overflow-hidden">
      <div className="flex flex-wrap items-center gap-3 px-5 py-4 border-b border-dark-800/50">
        <div className="flex items-center gap-2 text-dark-200 text-sm font-medium">
          <Globe className="w-4 h-4" />
          {t('remnawave.geo.table_title')}
          <span className="text-dark-500 font-normal">{ipsTotal.toLocaleString()}</span>
        </div>
        <span className="text-xs text-dark-500">
          {t('remnawave.geo.table_subnets', { subnets: total.toLocaleString() })}
        </span>
        {bbox && !place && (
          <span className="text-xs text-dark-500">{t('remnawave.geo.table_visible_area')}</span>
        )}
        {place && (
          <button
            type="button"
            onClick={onClearPlace}
            className="inline-flex items-center gap-1.5 text-xs px-2 py-1 rounded-lg bg-accent-500/15 text-accent-300 hover:bg-accent-500/25 transition-colors"
          >
            <MapPin className="w-3.5 h-3.5" />
            {getFlag(place.split('|')[0])} {placeName || '—'}
            <X className="w-3.5 h-3.5" />
          </button>
        )}
        <div className="flex-1" />
        <label className="flex items-center gap-2 text-xs text-dark-400 cursor-pointer select-none">
          <Toggle on={activeOnly} onClick={() => setActiveOnly(v => !v)} />
          {t('remnawave.geo.table_active_only')}
        </label>
        <div className="relative w-full sm:w-72">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-dark-500" />
          <input
            type="text"
            value={searchInput}
            onChange={e => setSearchInput(e.target.value)}
            placeholder={t('remnawave.geo.table_search')}
            className="input pl-9 !py-2 text-sm"
          />
        </div>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full text-sm min-w-[860px]">
          <thead>
            <tr className="border-b border-dark-800/50 text-dark-400 text-left">
              <SortHeader label={t('remnawave.geo.table_activity')} column="last_seen" sort={sort} dir={dir} onSort={toggleSort} />
              <SortHeader label={t('remnawave.geo.table_subnet')} column="ip" sort={sort} dir={dir} onSort={toggleSort} />
              <th className="px-4 py-3 font-medium">{t('remnawave.geo.table_user')}</th>
              <th className="px-4 py-3 font-medium">{t('remnawave.geo.table_node')}</th>
              <SortHeader label={t('remnawave.geo.table_city')} column="city" sort={sort} dir={dir} onSort={toggleSort} />
              <SortHeader label={t('remnawave.geo.table_provider')} column="provider" sort={sort} dir={dir} onSort={toggleSort} />
            </tr>
          </thead>
          <tbody>
            {loading ? (
              Array.from({ length: 5 }).map((_, i) => <SkeletonRow key={i} />)
            ) : rows.length === 0 ? (
              <tr><td colSpan={COLUMN_COUNT} className="text-center py-10 text-dark-500">{t('remnawave.geo.table_empty')}</td></tr>
            ) : (
              rows.map(row => (
                <SubnetRows
                  key={row.subnet}
                  row={row}
                  filters={filters}
                  refreshKey={refreshKey}
                  lang={lang}
                  expanded={expanded.has(row.subnet)}
                  onToggle={toggleExpanded}
                  onOpenUser={onOpenUser}
                />
              ))
            )}
          </tbody>
        </table>
      </div>

      {total > PAGE_SIZE && (
        <div className="flex items-center justify-center gap-4 py-3 border-t border-dark-800/50">
          <motion.button
            onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            disabled={offset === 0}
            className="btn btn-secondary text-sm"
            whileTap={{ scale: offset === 0 ? 1 : 0.98 }}
          >
            {t('common.prev', 'Prev')}
          </motion.button>
          <span className="text-dark-400 text-sm">
            {offset + 1}-{Math.min(offset + PAGE_SIZE, total)} / {total}
          </span>
          <motion.button
            onClick={() => setOffset(offset + PAGE_SIZE)}
            disabled={offset + PAGE_SIZE >= total}
            className="btn btn-secondary text-sm"
            whileTap={{ scale: offset + PAGE_SIZE >= total ? 1 : 0.98 }}
          >
            {t('common.next', 'Next')}
          </motion.button>
        </div>
      )}
    </div>
  )
}

function SortHeader({ label, column, sort, dir, onSort }: {
  label: string
  column: SortColumn
  sort: SortColumn
  dir: 'asc' | 'desc'
  onSort: (column: SortColumn) => void
}) {
  const active = sort === column
  return (
    <th
      onClick={() => onSort(column)}
      className={`px-4 py-3 font-medium cursor-pointer select-none transition-colors hover:text-dark-200 ${active ? 'text-accent-400' : ''}`}
    >
      <span className="inline-flex items-center gap-1">
        {label}
        {active && (dir === 'desc' ? <ArrowDown className="w-3.5 h-3.5" /> : <ArrowUp className="w-3.5 h-3.5" />)}
      </span>
    </th>
  )
}

function SkeletonRow() {
  return (
    <tr className="border-b border-dark-800/30">
      <td colSpan={COLUMN_COUNT} className="px-4 py-3"><div className="h-5 bg-dark-700/50 rounded-lg animate-pulse" /></td>
    </tr>
  )
}

// Копирование, ссылка и имена делают своё; отпускание мыши после выделения текста — не клик по строке
function isRowClick(e: React.MouseEvent): boolean {
  if (e.target instanceof Element && e.target.closest('a, button, [role="button"]')) return false
  return !window.getSelection()?.toString()
}

interface RowsProps {
  filters: TableFilters
  refreshKey: number
  lang: string
  onOpenUser: (userId: number) => void
}

function SubnetRows({ row, expanded, onToggle, ...rest }: RowsProps & {
  row: RemnawaveGeoSubnetRow
  expanded: boolean
  onToggle: (subnet: string) => void
}) {
  // IPv6 в подсети не сворачивается: бэкенд отдаёт такой адрес строкой на адрес
  if (!isSubnet(row.subnet)) {
    return <IpRow row={{ ...row, ip: row.subnet }} lang={rest.lang} onOpenUser={rest.onOpenUser} />
  }

  return (
    <>
      <tr
        onClick={e => { if (isRowClick(e)) onToggle(row.subnet) }}
        aria-expanded={expanded}
        className="border-b border-dark-800/30 hover:bg-dark-800/20 transition-colors cursor-pointer"
      >
        <ActivityCell row={row} lang={rest.lang} />
        <td className="px-4 py-2.5 whitespace-nowrap">
          <SubnetLabel subnet={row.subnet} count={row.ips} expanded={expanded} />
        </td>
        <DetailCells row={row} nodesTotal={row.nodes_total} onOpenUser={rest.onOpenUser} />
      </tr>
      {expanded && <SubnetIps subnet={row.subnet} {...rest} />}
    </>
  )
}

function SubnetIps({ subnet, filters, refreshKey, lang, onOpenUser }: RowsProps & { subnet: string }) {
  const { t } = useTranslation()
  const [rows, setRows] = useState<RemnawaveGeoIpRow[] | null>(null)

  useEffect(() => {
    let alive = true
    remnawaveApi.getGeoIps({ ...filters, subnet, limit: SUBNET_SIZE })
      .then(res => { if (alive) setRows(res.data.rows) })
      // Прошлый список остаётся до следующего обновления; пустым он станет, только если его ещё не было
      .catch(() => { if (alive) setRows(prev => prev ?? []) })
    return () => { alive = false }
  }, [subnet, filters, refreshKey])

  if (rows === null) return <SkeletonRow />
  if (rows.length === 0) {
    return (
      <tr className="border-b border-dark-800/30 bg-dark-900/40">
        <td colSpan={COLUMN_COUNT} className="px-4 py-2.5 pl-12 text-dark-500">{t('remnawave.geo.table_empty')}</td>
      </tr>
    )
  }
  return <>{rows.map(row => <IpRow key={row.ip} row={row} lang={lang} onOpenUser={onOpenUser} nested />)}</>
}

function IpRow({ row, lang, onOpenUser, nested = false }: {
  row: IpRowData
  lang: string
  onOpenUser: (id: number) => void
  nested?: boolean
}) {
  const { t } = useTranslation()
  const firstUser = row.users[0]

  return (
    <tr
      onClick={e => { if (firstUser && isRowClick(e)) onOpenUser(firstUser.id) }}
      className={`border-b border-dark-800/30 hover:bg-dark-800/20 transition-colors ${nested ? 'bg-dark-900/40' : ''} ${firstUser ? 'cursor-pointer' : ''}`}
    >
      <ActivityCell row={row} lang={lang} />
      <td className={`px-4 py-2.5 whitespace-nowrap ${nested ? 'pl-12' : ''}`}>
        <span className="inline-flex items-center gap-2">
          <CopyableIp value={row.ip} className="font-mono text-dark-100" />
          <Tooltip label={t('remnawave.geo.check_host')}>
            <a
              href={`https://check-host.net/ip-info?host=${encodeURIComponent(row.ip)}`}
              target="_blank"
              rel="noopener noreferrer"
              className="text-dark-500 hover:text-accent-400 transition-colors"
            >
              <ExternalLink className="w-3.5 h-3.5" />
            </a>
          </Tooltip>
        </span>
      </td>
      <DetailCells row={row} onOpenUser={onOpenUser} />
    </tr>
  )
}

function ActivityCell({ row, lang }: { row: RowDetails; lang: string }) {
  return (
    <td className="px-4 py-2.5 whitespace-nowrap">
      <span className="inline-flex items-center gap-2 text-dark-300">
        <span className={`w-2 h-2 rounded-full ${row.online ? 'bg-green-400 shadow-sm shadow-green-400/50' : 'bg-dark-600'}`} />
        {formatAgo(row.last_seen, lang)}
      </span>
    </td>
  )
}

function DetailCells({ row, nodesTotal = row.nodes.length, onOpenUser }: {
  row: RowDetails
  // У подсети нод может быть больше, чем пришло в строке: бэкенд отдаёт первые и общее число
  nodesTotal?: number
  onOpenUser: (id: number) => void
}) {
  const { t } = useTranslation()
  const [firstNode, ...otherNodes] = row.nodes
  const otherNodesTotal = nodesTotal - 1
  const otherNodeNames = otherNodes.map(n => n.name ?? n.uuid.slice(0, 8))
  if (otherNodesTotal > otherNodes.length) otherNodeNames.push('…')

  return (
    <>
      <td className="px-4 py-2.5">
        <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-0.5">
          {row.users.map(user => (
            <button
              key={user.id}
              type="button"
              onClick={() => onOpenUser(user.id)}
              className="text-dark-100 hover:text-accent-400 transition-colors truncate max-w-[160px]"
            >
              {user.username ?? `#${user.id}`}
            </button>
          ))}
          {row.users_total > row.users.length && (
            <span className="text-dark-500 text-xs">+{row.users_total - row.users.length}</span>
          )}
        </span>
      </td>
      <td className="px-4 py-2.5 whitespace-nowrap">
        {firstNode ? (
          <span className="inline-flex items-center gap-1.5 text-dark-200">
            <span>{getFlag(firstNode.country_code)}</span>
            <span className="truncate max-w-[140px]">{firstNode.name ?? firstNode.uuid.slice(0, 8)}</span>
            {otherNodesTotal > 0 && (
              <Tooltip label={otherNodeNames.join(', ')}>
                <span className="text-xs text-dark-500 cursor-default">+{otherNodesTotal}</span>
              </Tooltip>
            )}
          </span>
        ) : <span className="text-dark-600">—</span>}
      </td>
      <td className="px-4 py-2.5 whitespace-nowrap">
        {row.relay ? (
          <span className="text-dark-400 italic">{t('remnawave.geo.via_relay', { name: row.relay })}</span>
        ) : row.place || row.country_code ? (
          <span className="inline-flex items-center gap-1.5 text-dark-200">
            <span>{getFlag(row.country_code)}</span>
            <span className="truncate max-w-[160px]">{row.place || row.country_code}</span>
          </span>
        ) : <span className="text-dark-600">—</span>}
      </td>
      <td className="px-4 py-2.5 max-w-[220px]">
        {row.relay ? <span className="text-dark-600">—</span> : <ProviderBadge asOrg={row.as_org} asn={row.asn} />}
      </td>
    </>
  )
}
