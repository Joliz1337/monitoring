import { describe, expect, it } from 'vitest'
import { capacityWeights } from '../src/utils/loadWeights'
import type { BackendServer } from '../src/api/client'

const line = (name: string, address: string): BackendServer => ({ name, address, port: 443, weight: 1 })

// Сервер 1 — два адреса и канал 1,2 Гбит/с, сервер 2 — 10 Гбит/с, сервер 3 без канала
const LINES = [line('a1', '10.0.0.1'), line('a2', '10.0.0.7'), line('b', '10.0.0.2'), line('c', '10.0.0.3')]
const OWNERS: Record<string, number> = { '10.0.0.1': 1, '10.0.0.7': 1, '10.0.0.2': 2, '10.0.0.3': 3 }
const CAPACITIES: Record<number, number> = { 1: 1200, 2: 10000 }

const ownerOf = (address: string) => OWNERS[address]
const capacityOf = (serverId: number) => CAPACITIES[serverId]
const weights = (servers: BackendServer[] | null) => servers?.map(srv => srv.weight)

describe('capacityWeights', () => {
  it('делит по каналу и отказывается, пока у сервера панели нет канала', () => {
    expect(weights(capacityWeights(LINES.slice(0, 3), ownerOf, capacityOf))).toEqual([6, 6, 100])
    expect(capacityWeights(LINES, ownerOf, capacityOf)).toBeNull()
  })

  it('при равных долях канал не нужен: сервер получает 100, поделённые на его адреса', () => {
    expect(weights(capacityWeights(LINES, ownerOf, capacityOf, true))).toEqual([50, 50, 100, 100])
  })

  it('адрес не из панели сохраняет свой вес в обоих режимах', () => {
    const lines = [...LINES.slice(0, 3), { ...line('ext', '203.0.113.9'), weight: 7 }]
    expect(weights(capacityWeights(lines, ownerOf, capacityOf))?.at(-1)).toBe(7)
    expect(weights(capacityWeights(lines, ownerOf, capacityOf, true))?.at(-1)).toBe(7)
  })
})
