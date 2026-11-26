// Нода держит для пойманных на торренте клиентов второй набор серверов правила:
// backend `torrent_ok__<имя backend>`, а backend правила `X` зовётся `backend_X`
const MIRROR_PREFIX = 'torrent_ok__'
const BACKEND_PREFIX = 'backend_'

/** Имя правила, чей это второй набор; null — группа статистики обычная. */
export function destBanRuleName(proxyName: string): string | null {
  if (!proxyName.startsWith(MIRROR_PREFIX)) return null
  const backend = proxyName.slice(MIRROR_PREFIX.length)
  return backend.startsWith(BACKEND_PREFIX) ? backend.slice(BACKEND_PREFIX.length) : backend
}
