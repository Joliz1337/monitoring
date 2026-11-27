// Свёртка списка IP по подсетям /24. Сворачивается только канонический IPv4; IPv6 и всё
// остальное остаётся отдельным адресом — так же считает бэкенд (_subnet_sql в remnawave_geo_queries.py)

const OCTET = '(?:25[0-5]|2[0-4]\\d|1\\d\\d|[1-9]?\\d)'
const IPV4 = new RegExp(`^(?:${OCTET}\\.){3}${OCTET}$`)
const SUBNET_SUFFIX = '/24'

export function subnetOf(ip: string): string {
  return IPV4.test(ip) ? ip.replace(/\d+$/, `0${SUBNET_SUFFIX}`) : ip
}

export function isSubnet(key: string): boolean {
  return key.endsWith(SUBNET_SUFFIX)
}

export interface SubnetGroup<T> {
  subnet: string
  items: T[]
}

/** Группы идут в порядке первого адреса каждой подсети, адреса внутри — в исходном порядке. */
export function groupBySubnet<T>(items: T[], ipOf: (item: T) => string): SubnetGroup<T>[] {
  const groups = new Map<string, T[]>()
  for (const item of items) {
    const subnet = subnetOf(ipOf(item))
    const group = groups.get(subnet)
    if (group) group.push(item)
    else groups.set(subnet, [item])
  }
  return Array.from(groups, ([subnet, grouped]) => ({ subnet, items: grouped }))
}
