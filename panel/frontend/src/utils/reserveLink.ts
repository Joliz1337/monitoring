import type { ServerMetrics } from '../api/client'

// Запасные адреса связи: «ip» или «ip:порт» через запятую, пробел или с новой строки.
// Тот же формат проверяет clean_link_addresses на бэкенде
export const MAX_LINK_ADDRESSES = 8

const ENTRY_RE = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?::(\d{1,5}))?$/
const MAX_OCTET = 255
const MAX_PORT = 65535

// Бэкенд не примет адрес, на который панели ходить нельзя: петлю, link-local,
// multicast и 0.0.0.0, а ещё октет с ведущим нулём
function isUsableAddress(octets: string[]): boolean {
  if (octets.some(octet => (octet.length > 1 && octet.startsWith('0')) || Number(octet) > MAX_OCTET)) return false
  const [first, second] = octets.map(Number)
  if (first === 127 || (first === 169 && second === 254) || (first >= 224 && first <= 239)) return false
  return octets.some(octet => Number(octet) !== 0)
}

function isValidEntry(entry: string): boolean {
  const match = ENTRY_RE.exec(entry)
  if (!match) return false
  const [, a, b, c, d, port] = match
  if (!isUsableAddress([a, b, c, d])) return false
  return port === undefined || (Number(port) >= 1 && Number(port) <= MAX_PORT)
}

export function isValidLinkAddresses(value: string): boolean {
  const entries = value.split(/[\s,;]+/).filter(Boolean)
  return entries.length <= MAX_LINK_ADDRESSES && entries.every(isValidEntry)
}

/** Локальный адрес ноды → адрес в интернете, под которым он выходит через NAT */
export function publicAddressesOf(metrics: Pick<ServerMetrics, 'network'> | null | undefined): Record<string, string> {
  const found: Record<string, string> = {}
  for (const iface of metrics?.network?.interfaces ?? []) {
    for (const addr of iface.addresses ?? []) {
      if (addr.public_address) found[addr.address] = addr.public_address
    }
  }
  return found
}

/** «192.168.0.106 (89.232.163.73)»: локальный адрес вместе с его адресом в интернете, остальные — как есть */
export function withPublicAddress(address: string, publicAddresses: Record<string, string>): string {
  const publicAddress = publicAddresses[address]
  return publicAddress ? `${address} (${publicAddress})` : address
}
