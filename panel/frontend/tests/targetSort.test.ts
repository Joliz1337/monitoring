import { describe, expect, it } from 'vitest'
import { describeTargets, nextSort, sortTargets, type TargetSort } from '../src/components/loss/targetSort'
import type { LossTarget } from '../src/api/client'

function address(target: string, losses: number[], over: Partial<LossTarget> = {}): LossTarget {
  const [ip, port] = target.split(':')
  const relays = losses
    .map((loss, index) => ({ server_id: index + 1, name: `релей ${index + 1}`, rtt_ms: 40, samples: 60, loss_pct: loss, answers: null }))
    .sort((left, right) => right.loss_pct - left.loss_pct)
  return { target, ip, port: Number(port), owner: null, total_only: false, relays, worst_loss: relays[0].loss_pct, episode: null, quarantined: [], reserve: {}, ...over }
}

// Порядок панели: как пришло
const ROWS = describeTargets([
  address('10.0.0.20:443', [30, 30, 0]),
  address('10.0.0.3:8443', [80, 0, 0], { episode: { level: 2, opened_at: 100 } }),
  address('10.0.0.3:443', [5, 5, 5]),
], false)
const order = (sort: TargetSort | null) => sortTargets(ROWS, sort).map(row => row.target.target)

describe('таблица адресов: порядок по нажатию на заголовок столбца', () => {
  it('пока столбец не выбран — порядок панели', () => {
    expect(order(null)).toEqual(['10.0.0.20:443', '10.0.0.3:8443', '10.0.0.3:443'])
  })

  it('по адресу — по числам, а не по буквам, затем по порту', () => {
    expect(order({ key: 'address', descending: false })).toEqual(['10.0.0.3:443', '10.0.0.3:8443', '10.0.0.20:443'])
    expect(order({ key: 'address', descending: true })).toEqual(['10.0.0.20:443', '10.0.0.3:8443', '10.0.0.3:443'])
  })

  it('по худшим потерям', () => {
    expect(order({ key: 'worst', descending: true })).toEqual(['10.0.0.3:8443', '10.0.0.20:443', '10.0.0.3:443'])
    expect(order({ key: 'worst', descending: false })).toEqual(['10.0.0.3:443', '10.0.0.20:443', '10.0.0.3:8443'])
  })

  it('по числу релеев с потерями', () => {
    expect(order({ key: 'relays', descending: true })).toEqual(['10.0.0.3:443', '10.0.0.20:443', '10.0.0.3:8443'])
  })

  it('по алерту — адрес с открытым алертом выше, остальные в порядке панели', () => {
    expect(order({ key: 'episode', descending: true })).toEqual(['10.0.0.3:8443', '10.0.0.20:443', '10.0.0.3:443'])
  })

  it('исходный список не переставляется', () => {
    sortTargets(ROWS, { key: 'address', descending: false })
    expect(ROWS.map(row => row.target.target)).toEqual(['10.0.0.20:443', '10.0.0.3:8443', '10.0.0.3:443'])
  })

  it('первое нажатие — интересное сверху, повторное — в обратную сторону, другой столбец — заново', () => {
    const worst = nextSort(null, 'worst')
    expect(worst).toEqual({ key: 'worst', descending: true })
    expect(nextSort(worst, 'worst')).toEqual({ key: 'worst', descending: false })
    expect(nextSort(worst, 'address')).toEqual({ key: 'address', descending: false })
    expect(nextSort({ key: 'address', descending: false }, 'address')).toEqual({ key: 'address', descending: true })
  })
})

describe('таблица адресов: релей, который ведёт адрес через запасной', () => {
  const [row] = describeTargets([address('10.0.0.7:443', [100, 40, 0], { reserve: { '1': '10.0.0.113' } })], false)

  it('в релеи с потерями не входит', () => {
    expect(row.lossyRelays).toBe(1)
  })

  it('в строке адреса — худший из остальных', () => {
    expect(row.worstRelay.server_id).toBe(2)
  })

  it('остальные без потерь — в строке адреса он сам: так видно, почему адрес в таблице', () => {
    const [clean] = describeTargets([address('10.0.0.7:443', [100, 0], { reserve: { '1': '10.0.0.113' } })], false)
    expect([clean.lossyRelays, clean.worstRelay.server_id]).toEqual([0, 1])
  })

  it('в отключённые не входит', () => {
    const [moved] = describeTargets([address('10.0.0.7:443', [100, 100], { quarantined: [1, 2], reserve: { '1': '10.0.0.113' } })], false)
    expect(moved.disabledRelays).toBe(1)
  })
})

describe('таблица адресов: какие адреса пора менять', () => {
  const needs = (losses: number[], over: Partial<LossTarget> = {}) =>
    describeTargets([address('10.0.0.7:443', losses, over)], false)[0].needsReplacing

  it('не работает больше чем на 70% релеев — пора; ровно на 70% — ещё нет', () => {
    expect(needs([100, 100, 100, 0])).toBe(true)
    expect(needs([100, 100, 100, 100, 100, 100, 100, 0, 0, 0])).toBe(false)
  })

  it('релей с потерями выше 70% считается неработающим, с меньшими — нет', () => {
    expect(needs([80, 80, 80, 80])).toBe(true)
    expect(needs([60, 60, 60, 60])).toBe(false)
  })

  it('потери больше 70% в среднем — пора, даже если не работает на половине релеев', () => {
    expect(needs([100, 50])).toBe(true)
    expect(needs([100, 30])).toBe(false)
  })

  it('релей на запасном клиентов не теряет и неработающим не считается', () => {
    expect(needs([100, 100, 100, 0])).toBe(true)
    expect(needs([100, 100, 100, 0], { reserve: { '1': '10.0.0.113', '2': '10.0.0.113' } })).toBe(false)
  })

  const dead = (count: number) => Array<number>(count).fill(100)
  const fine = (count: number) => Array<number>(count).fill(0)

  it('строку IP пора менять, если пора менять хотя бы один её порт: релеи других портов вердикт не разбавляют', () => {
    // Порт 5443 мёртв на 8 релеях из 10; порт 8443 проверяют 16 релеев, и на половине он работает
    const ports = [
      address('10.0.0.7:5443', [...dead(8), ...fine(2)]),
      address('10.0.0.7:8443', [...dead(8), ...fine(8)]),
    ]
    expect(describeTargets(ports, false).map(row => row.needsReplacing)).toEqual([true, false])
    expect(describeTargets(ports, true).map(row => row.needsReplacing)).toEqual([true])
  })

  it('ни один порт менять не пора — не пора и строку IP, даже если каждый релей теряет его на каком-то порту', () => {
    const ports = [address('10.0.0.7:8443', [100, 100, 0]), address('10.0.0.7:443', [0, 0, 100])]
    expect(describeTargets(ports, false).map(row => row.needsReplacing)).toEqual([false, false])
    expect(describeTargets(ports, true).map(row => row.needsReplacing)).toEqual([false])
  })
})

describe('таблица адресов: «Не различать порты» — строка IP за все его порты', () => {
  const [row, other] = describeTargets([
    address('10.0.0.3:8443', [80, 0, 0], { episode: { level: 1, opened_at: 100 } }),
    address('10.0.0.3:443', [0, 100, 0], { episode: { level: 2, opened_at: 200 }, quarantined: [2] }),
    address('10.0.0.20:443', [30, 30, 0]),
  ], true)

  it('подпись — IP, потери и алерт — худшие из портов, порты в порядке панели', () => {
    expect([row.target.target, row.target.worst_loss, row.target.episode?.level]).toEqual(['10.0.0.3', 100, 2])
    expect(row.members.map(member => member.target)).toEqual(['10.0.0.3:8443', '10.0.0.3:443'])
    expect(other.target.target).toBe('10.0.0.20')
  })

  it('релей считается один раз, в строке — худший замер всех портов', () => {
    expect([row.lossyRelays, row.relayCount, row.disabledRelays]).toEqual([2, 3, 1])
    expect(row.worstRelay.server_id).toBe(2)
  })

  it('запасной на одном порту не прячет потери релея на другом', () => {
    const [moved] = describeTargets([
      address('10.0.0.7:8443', [100, 0], { reserve: { '1': '10.0.0.113' } }),
      address('10.0.0.7:443', [60, 0]),
    ], true)
    expect([moved.lossyRelays, moved.worstRelay.loss_pct, moved.worstExit]).toEqual([1, 60, undefined])
  })
})
