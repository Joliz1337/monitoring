import { describe, expect, it } from 'vitest'
import { groupBySubnet, isSubnet, subnetOf } from '../src/utils/subnet'

describe('свёртка IP по подсетям /24', () => {
  it('IPv4 сворачивается в свою /24', () => {
    expect(subnetOf('198.51.100.7')).toBe('198.51.100.0/24')
    expect(subnetOf('198.51.100.255')).toBe('198.51.100.0/24')
    expect(subnetOf('0.0.0.0')).toBe('0.0.0.0/24')
  })

  it('IPv6 и всё, что не IPv4, остаётся отдельным адресом', () => {
    for (const ip of ['2a00:1fa0::1', '256.1.1.1', '01.2.3.4', '1.2.3', '1.2.3.4.5', '']) {
      expect(subnetOf(ip)).toBe(ip)
      expect(isSubnet(subnetOf(ip))).toBe(false)
    }
  })

  it('подсети идут в порядке первого адреса, адреса внутри — как пришли', () => {
    const groups = groupBySubnet(
      ['203.0.113.9', '198.51.100.7', '203.0.113.1', '2a00:1fa0::1', '198.51.100.90'],
      ip => ip,
    )

    expect(groups).toEqual([
      { subnet: '203.0.113.0/24', items: ['203.0.113.9', '203.0.113.1'] },
      { subnet: '198.51.100.0/24', items: ['198.51.100.7', '198.51.100.90'] },
      { subnet: '2a00:1fa0::1', items: ['2a00:1fa0::1'] },
    ])
  })
})
