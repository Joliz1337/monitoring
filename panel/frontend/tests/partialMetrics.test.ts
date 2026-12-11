import { describe, expect, it } from 'vitest'
import { summarizeLoad } from '../src/utils/fleetLoad'
import { matchesServerSearch } from '../src/utils/serverSearch'
import { brokenMetrics, fullMetrics, makeServer } from './helpers'

// Срез, каким его собирает card_metrics() для ноды с пустым ответом: блоки есть, чисел нет.
// Карточка такое рисует прочерками, но те же метрики читают сводка парка и поиск
const emptyBlocks = brokenMetrics({
  cpu: {},
  memory: { ram: {} },
  disk: { partitions: [] },
  network: { total: null, interfaces: [] },
  system: {},
})

describe('срез метрик без чисел', () => {
  it('не ломает сводку парка и считается сервером без нагрузки', () => {
    const load = summarizeLoad([makeServer({ id: 1, metrics: emptyBlocks }), makeServer({ id: 2 })])

    expect(load).toMatchObject({ count: 2, cores: 3, ramUsed: 2 * 1024 ** 3, rx: 125_000 })
    expect(load?.cpuPercent).toBeCloseTo((12.5 * 2) / 3)
  })

  it('не ломает поиск по имени и адресу', () => {
    const server = makeServer({ metrics: emptyBlocks })

    expect(matchesServerSearch(server, 'srv')).toBe(true)
    expect(matchesServerSearch(server, '192.168')).toBe(false)
  })
})

describe('поиск сервера по IP', () => {
  it('находит сервер по адресу за NAT', () => {
    const interfaces = [{ addresses: [{ address: '192.168.0.106', public_address: '89.232.163.73' }] }]
    const server = makeServer({ metrics: fullMetrics({ network: { total: null, interfaces } }) })

    expect(matchesServerSearch(server, '89.232.163')).toBe(true)
    expect(matchesServerSearch(server, '192.168.0.106')).toBe(true)
    expect(matchesServerSearch(server, '89.232.164')).toBe(false)
  })
})
