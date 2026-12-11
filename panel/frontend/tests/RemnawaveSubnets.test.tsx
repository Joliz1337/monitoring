import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import IpTable from '../src/components/remnawave/IpTable'
import SubnetIpList from '../src/components/remnawave/SubnetIpList'
import UserGeoDetails from '../src/components/remnawave/UserGeoDetails'
import {
  remnawaveApi,
  type RemnawaveGeoIpRow, type RemnawaveGeoSubnetRow, type RemnawaveUserDetails, type RemnawaveUserHistoryIp,
} from '../src/api/client'

// Мини-карта тянет MapLibre, которому в jsdom не на чем рисовать
vi.mock('../src/components/remnawave/ClientMiniMap', () => ({ default: () => null }))

// Тесту нужны только data: остальные поля ответа axios компоненты не читают
const respond = <T,>(data: T) => Promise.resolve({ data }) as never

const SEEN = '2026-11-28T10:00:00+00:00'
const PLACE = { country_code: 'RU', place: 'Tver', asn: 8359, as_org: 'MTS PJSC', relay: null }
const NODE = { uuid: 'node-1', name: 'Финляндия', country_code: 'FI' }
const IVAN = { users: [{ id: 7, username: 'ivan' }], users_total: 1 }

const MOBILE = '198.51.100.0/24'
const HOME = '203.0.113.0/24'

function subnet(key: string, ips: number, over: Partial<RemnawaveGeoSubnetRow> = {}): RemnawaveGeoSubnetRow {
  return { subnet: key, ips, last_seen: SEEN, online: true, nodes: [NODE], nodes_total: 1, ...IVAN, ...PLACE, ...over }
}

function address(ip: string): RemnawaveGeoIpRow {
  return { ip, last_seen: SEEN, online: true, nodes: [NODE], lat: 56.8, lon: 35.9, ...IVAN, ...PLACE }
}

async function openTable(rows: RemnawaveGeoSubnetRow[], addresses: Record<string, RemnawaveGeoIpRow[]> = {}) {
  vi.spyOn(remnawaveApi, 'getGeoSubnets').mockImplementation(() => respond({
    rows, total: rows.length, ips_total: rows.reduce((sum, row) => sum + row.ips, 0),
  }))
  const requestAddresses = vi.spyOn(remnawaveApi, 'getGeoIps').mockImplementation(params => {
    const found = addresses[params.subnet ?? ''] ?? []
    return respond({ rows: found, total: found.length })
  })
  const onOpenUser = vi.fn()
  render(
    <IpTable bbox="30,40,50,60" place={null} node="node-1" refreshKey={0} onClearPlace={() => {}} onOpenUser={onOpenUser} />,
  )
  await screen.findByText(rows[0].subnet)
  return { requestAddresses, onOpenUser }
}

describe('таблица IP на «Обзоре»: адреса свёрнуты по /24', () => {
  it('сначала видны подсети, адреса — после нажатия на подсеть', async () => {
    const { requestAddresses } = await openTable(
      [subnet(MOBILE, 2), subnet(HOME, 1)],
      { [MOBILE]: [address('198.51.100.7'), address('198.51.100.90')] },
    )

    expect(screen.getByText(HOME)).toBeTruthy()
    expect(screen.queryByText('198.51.100.7')).toBeNull()
    expect(requestAddresses).not.toHaveBeenCalled()

    fireEvent.click(screen.getByText('2 IP'))
    await screen.findByText('198.51.100.7')
    expect(screen.getByText('198.51.100.90')).toBeTruthy()

    fireEvent.click(screen.getByText('2 IP'))
    expect(screen.queryByText('198.51.100.7')).toBeNull()
  })

  it('адреса подсети запрашиваются с тем же фильтром, что и страница', async () => {
    const { requestAddresses } = await openTable([subnet(MOBILE, 2)], { [MOBILE]: [address('198.51.100.7')] })

    fireEvent.click(screen.getByText('2 IP'))
    await screen.findByText('198.51.100.7')

    expect(requestAddresses).toHaveBeenCalledWith({
      bbox: '30,40,50,60', node: 'node-1', active_only: true, sort: 'last_seen', dir: 'desc',
      subnet: MOBILE, limit: 256,
    })
  })

  it('в шапке — сколько адресов и во скольких подсетях', async () => {
    await openTable([subnet(MOBILE, 40), subnet(HOME, 2)])

    expect(screen.getByText('42')).toBeTruthy()
    expect(screen.getByText('подсетей: 2')).toBeTruthy()
  })

  it('нод у подсети больше, чем пришло в строке, — счётчик показывает все', async () => {
    const listed = Array.from({ length: 20 }, (_, index) => ({ ...NODE, uuid: `node-${index}`, name: `Нода ${index}` }))
    await openTable([subnet(MOBILE, 200, { nodes: listed, nodes_total: 137 })])

    expect(screen.getByText('Нода 0')).toBeTruthy()
    expect(screen.getByText('+136')).toBeTruthy()
  })

  it('имя пользователя в свёрнутой строке открывает его карточку, а подсеть не раскрывает', async () => {
    const { requestAddresses, onOpenUser } = await openTable([subnet(MOBILE, 2)])

    fireEvent.click(screen.getByRole('button', { name: 'ivan' }))

    expect(onOpenUser).toHaveBeenCalledWith(7)
    expect(requestAddresses).not.toHaveBeenCalled()
  })

  it('IPv6 не сворачивается: строка — сам адрес, нажатие открывает пользователя', async () => {
    const { requestAddresses, onOpenUser } = await openTable([subnet('2a00:1fa0::1', 1)])

    expect(screen.queryByText('1 IP')).toBeNull()
    fireEvent.click(screen.getByText('Tver'))

    expect(onOpenUser).toHaveBeenCalledWith(7)
    expect(requestAddresses).not.toHaveBeenCalled()
  })
})

function seen(ip: string, online = false): RemnawaveUserHistoryIp {
  return { source_ip: ip, first_seen: SEEN, last_seen: SEEN, online, nodes: [NODE.uuid], lat: 56.8, lon: 35.9, ...PLACE }
}

function card(history: RemnawaveUserHistoryIp[]): RemnawaveUserDetails {
  return {
    email: 7, username: 'ivan', status: 'ACTIVE', unique_ips: history.length, ips: [], devices: [],
    history, history_days: 30, nodes: [{ ...NODE, lat: 60.2, lon: 24.9 }],
    summary: { cities: 1, providers: 1, nodes: 1, ips_history: history.length },
  }
}

const deleteButtonOf = (ip: string) => screen.getByText(ip).closest('tr, div.group')!.querySelector('button')!

describe('карточка пользователя: история IP свёрнута по /24', () => {
  it('подсеть раскрывается в свои адреса, удаляется адрес, а не подсеть', () => {
    vi.spyOn(remnawaveApi, 'getUserTraffic').mockImplementation(() => new Promise(() => {}) as never)
    const onDeleteIp = vi.fn()
    render(
      <UserGeoDetails
        details={card([seen('198.51.100.7', true), seen('203.0.113.1'), seen('198.51.100.90')])}
        onDeleteIp={onDeleteIp}
      />,
    )

    expect(screen.getByText(MOBILE)).toBeTruthy()
    expect(screen.getByText(HOME)).toBeTruthy()
    expect(screen.queryByText('198.51.100.90')).toBeNull()

    fireEvent.click(screen.getByText('2 IP'))
    expect(screen.getByText('198.51.100.7')).toBeTruthy()
    expect(screen.queryByText('203.0.113.1')).toBeNull()

    fireEvent.click(deleteButtonOf('198.51.100.90'))
    expect(onDeleteIp).toHaveBeenCalledWith('198.51.100.90')
  })
})

describe('карточка аномалии: текущие IP свёрнуты по /24', () => {
  it('подсеть раскрывается в свои адреса, удаляется адрес', () => {
    const onDeleteIp = vi.fn()
    render(
      <SubnetIpList
        ips={[
          { source_ip: '198.51.100.7', last_seen: SEEN },
          { source_ip: '2a00:1fa0::1', last_seen: SEEN },
          { source_ip: '198.51.100.90', last_seen: SEEN },
        ]}
        onDeleteIp={onDeleteIp}
      />,
    )

    expect(screen.getByText(MOBILE)).toBeTruthy()
    expect(screen.getByText('2a00:1fa0::1')).toBeTruthy()
    expect(screen.queryByText('198.51.100.7')).toBeNull()

    fireEvent.click(screen.getByText('2 IP'))
    fireEvent.click(deleteButtonOf('198.51.100.7'))

    expect(onDeleteIp).toHaveBeenCalledWith('198.51.100.7')
  })
})
