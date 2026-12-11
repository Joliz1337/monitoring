import type { LossRelay, LossTarget } from '../../api/client'
import { LOSS_WARN_PCT } from '../ui/LossProbeBadge'

// Столбцы таблицы адресов, по которым её упорядочивает нажатие на заголовок
export type SortKey = 'address' | 'worst' | 'relays' | 'episode'

export interface TargetSort {
  key: SortKey
  descending: boolean
}

export interface TargetRow {
  // Когда порты не различаются — строка IP: его худшие потери и старший алерт по всем портам
  target: LossTarget
  // Адреса ip:порт за строкой: у строки IP — все его порты
  members: LossTarget[]
  lossyRelays: number
  relayCount: number
  // Замер для столбца худших потерь в строке адреса
  worstRelay: LossRelay
  worstExit: string | undefined
  // Релеи, где адрес выведен автоотключением и не переведён на запасной
  disabledRelays: number
  needsReplacing: boolean
}

export function isLossy(lossPct: number): boolean {
  return lossPct > LOSS_WARN_PCT
}

export function reserveExitOf(target: LossTarget, relay: LossRelay): string | undefined {
  return target.reserve[String(relay.server_id)]
}

function groupByIp(targets: LossTarget[]): LossTarget[][] {
  const groups = new Map<string, LossTarget[]>()
  for (const target of targets) groups.set(target.ip, [...(groups.get(target.ip) ?? []), target])
  return [...groups.values()]
}

function ipRow(members: LossTarget[]): LossTarget {
  const [first] = members
  return {
    ...first,
    target: first.ip,
    total_only: members.every(member => member.total_only),
    worst_loss: Math.max(...members.map(member => member.worst_loss)),
    episode: members.reduce<LossTarget['episode']>(
      (top, { episode }) => (episode && (!top || episode.level > top.level) ? episode : top),
      null,
    ),
  }
}

// Порог кнопки «Нужно менять», в процентах: и для потерь релея, и для доли таких релеев
export const REPLACE_PCT = 70

// Адрес пора менять, когда он не работает больше чем на 70% релеев (теряет больше 70%; тому, кто
// не отвечает как клиент, панель ставит 100%) либо теряет больше 70% в среднем по релеям
function needsReplacing(losses: number[]): boolean {
  const broken = losses.filter(loss => loss > REPLACE_PCT).length
  const total = losses.reduce((sum, loss) => sum + loss, 0)
  return broken * 100 > losses.length * REPLACE_PCT || total > losses.length * REPLACE_PCT
}

interface Probe {
  relay: LossRelay
  exit: string | undefined
}

const probesOf = (member: LossTarget): Probe[] =>
  member.relays.map(relay => ({ relay, exit: reserveExitOf(member, relay) }))

// Потери каждого релея по набору замеров: худшие из них; на запасном клиентов он не теряет
function relayLosses(probes: Probe[]): number[] {
  const lossOfRelay = new Map<number, number>()
  for (const { relay, exit } of probes) {
    const loss = exit === undefined ? relay.loss_pct : 0
    lossOfRelay.set(relay.server_id, Math.max(lossOfRelay.get(relay.server_id) ?? 0, loss))
  }
  return [...lossOfRelay.values()]
}

// Релей, который ведёт сервер через запасной адрес, клиентов не теряет: ни потерей, ни отключением
// он не считается. Релеи приходят худшими вперёд; если теряют только переведённые, в строке —
// худший из них, иначе не было бы видно, почему адрес в таблице. У строки IP потери релея —
// худшие из её портов, и считается он один раз
export function describeTargets(targets: LossTarget[], mergePorts: boolean): TargetRow[] {
  const groups = mergePorts ? groupByIp(targets) : targets.map(target => [target])
  return groups.map(members => {
    const byPort = members.map(probesOf)
    const probes = byPort.flat()
    if (members.length > 1) probes.sort((left, right) => right.relay.loss_pct - left.relay.loss_pct)
    const losses = relayLosses(probes)
    const worst = probes.find(({ relay, exit }) => isLossy(relay.loss_pct) && exit === undefined) ?? probes[0]
    const disabled = members.flatMap(member => member.quarantined.filter(relayId => !(String(relayId) in member.reserve)))
    return {
      target: mergePorts ? ipRow(members) : members[0],
      members,
      lossyRelays: losses.filter(isLossy).length,
      relayCount: losses.length,
      worstRelay: worst.relay,
      worstExit: worst.exit,
      disabledRelays: new Set(disabled).size,
      // По каждому порту отдельно: релеи других портов IP вердикт не разбавляют, и список
      // «Нужно менять» не зависит от галочки «Не различать порты»
      needsReplacing: byPort.some(portProbes => needsReplacing(relayLosses(portProbes))),
    }
  })
}

// Адрес сравнивается по числам: «10.0.0.3» раньше «10.0.0.20», а по буквам вышло бы наоборот
function addressParts({ ip, port }: LossTarget): number[] {
  const octets = ip.split('.').map(Number)
  const isIpv4 = octets.length === 4 && octets.every(Number.isInteger)
  return [...(isIpv4 ? octets : []), port]
}

function compareAddress(left: LossTarget, right: LossTarget): number {
  const leftParts = addressParts(left)
  const rightParts = addressParts(right)
  // Не IPv4 — после всех IPv4, между собой по тексту
  if (leftParts.length !== rightParts.length) return rightParts.length - leftParts.length
  for (let index = 0; index < leftParts.length; index += 1) {
    if (leftParts[index] !== rightParts[index]) return leftParts[index] - rightParts[index]
  }
  return left.ip.localeCompare(right.ip)
}

const NO_EPISODE = -1

const COMPARE: Record<SortKey, (left: TargetRow, right: TargetRow) => number> = {
  address: (left, right) => compareAddress(left.target, right.target),
  worst: (left, right) => left.target.worst_loss - right.target.worst_loss,
  relays: (left, right) =>
    left.lossyRelays - right.lossyRelays || left.relayCount - right.relayCount,
  episode: (left, right) =>
    (left.target.episode?.level ?? NO_EPISODE) - (right.target.episode?.level ?? NO_EPISODE),
}

// Первое нажатие ставит вперёд то, ради чего столбец открывают: адреса — по возрастанию,
// потери, релеи и алерты — худшее сверху
const DESCENDING_FIRST: Record<SortKey, boolean> = { address: false, worst: true, relays: true, episode: true }

export function nextSort(current: TargetSort | null, key: SortKey): TargetSort {
  if (current?.key === key) return { key, descending: !current.descending }
  return { key, descending: DESCENDING_FIRST[key] }
}

/** Пока столбец не выбран, порядок остаётся таким, каким его отдала панель: худшие сверху.
 *  Равные по столбцу строки свой порядок сохраняют */
export function sortTargets(rows: TargetRow[], sort: TargetSort | null): TargetRow[] {
  if (sort === null) return rows
  const direction = sort.descending ? -1 : 1
  return [...rows].sort((left, right) => direction * COMPARE[sort.key](left, right))
}
