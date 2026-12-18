import { Fragment, useState, type ReactNode } from 'react'
import { ChevronDown, ChevronRight, Folder, FolderOpen, Search, X } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { useCollapsedFolders } from '../../hooks/useCollapsedFolders'
import { collectFolders, groupByFolder, readFolderOrder } from '../../utils/folders'

interface ListedServer {
  id: number
  name: string
  url: string
  folder: string | null
}

interface Props<T extends ListedServer> {
  servers: T[]
  /** Ключ localStorage для свёрнутых папок этого списка */
  collapsedKey: string
  /** Пометки рядом с названием папки; считаются по всей папке, а не по найденному */
  folderBadges?: (members: T[]) => ReactNode
  itemsClassName: string
  renderServer: (server: T) => ReactNode
}

/** Серверы по папкам дашборда с поиском по имени и адресу */
export function ServerFolderList<T extends ListedServer>({
  servers, collapsedKey, folderBadges, itemsClassName, renderServer,
}: Props<T>) {
  const { t } = useTranslation()
  const [search, setSearch] = useState('')
  const [collapsedFolders, toggleFolder] = useCollapsedFolders(collapsedKey)

  const query = search.trim().toLowerCase()
  const found = query
    ? servers.filter(s => s.name.toLowerCase().includes(query) || s.url.toLowerCase().includes(query))
    : servers
  const membersByFolder = groupByFolder(servers)
  const foundByFolder = groupByFolder(found)
  const unfoldered = foundByFolder.get(null) ?? []

  const renderServers = (list: T[]) => (
    <div className={itemsClassName}>
      {list.map(server => <Fragment key={server.id}>{renderServer(server)}</Fragment>)}
    </div>
  )

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2 bg-dark-800/50 border border-dark-700/50 rounded-xl px-3 py-2">
        <Search className="w-4 h-4 text-dark-400 shrink-0" />
        <input
          type="text"
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder={t('dashboard.search_placeholder')}
          className="bg-transparent text-sm text-dark-100 placeholder-dark-500 outline-none w-full"
        />
        {search && (
          <button onClick={() => setSearch('')} className="text-dark-500 hover:text-dark-300 transition-colors shrink-0">
            <X className="w-4 h-4" />
          </button>
        )}
      </div>

      {found.length === 0 && <p className="text-sm text-dark-500 text-center py-6">{t('common.no_results')}</p>}

      {collectFolders(found, [], readFolderOrder()).map(name => {
        const members = membersByFolder.get(name) ?? []
        const collapsed = !query && collapsedFolders.has(name)
        const FolderIcon = collapsed ? Folder : FolderOpen
        const Chevron = collapsed ? ChevronRight : ChevronDown
        // Без overflow-hidden и анимации высоты: выпадающие списки карточек выходят за край папки
        return (
          <div key={name} className="rounded-xl border bg-dark-900/50 border-dark-800/50">
            <button
              onClick={() => toggleFolder(name)}
              aria-expanded={!collapsed}
              className="w-full flex flex-wrap items-center gap-2.5 px-4 py-3 text-left group"
            >
              <div className="w-8 h-8 rounded-lg bg-blue-500/15 flex items-center justify-center shrink-0">
                <FolderIcon className="w-4 h-4 text-blue-400" />
              </div>
              <span className="min-w-0 text-sm font-semibold text-white truncate group-hover:text-blue-300 transition">{name}</span>
              <span className="text-xs text-dark-500 shrink-0">{members.length}</span>
              {folderBadges?.(members)}
              <Chevron className="w-3.5 h-3.5 text-dark-500 shrink-0" />
            </button>
            {!collapsed && <div className="px-3 pb-3">{renderServers(foundByFolder.get(name) ?? [])}</div>}
          </div>
        )
      })}

      {unfoldered.length > 0 && renderServers(unfoldered)}
    </div>
  )
}
