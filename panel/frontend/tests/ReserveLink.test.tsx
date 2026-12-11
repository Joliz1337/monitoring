import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import NetworkAddressesCard from '../src/components/servers/NetworkAddressesCard'
import ReserveLinkBanner from '../src/components/servers/ReserveLinkBanner'
import ReserveLinkField from '../src/components/servers/ReserveLinkField'
import { proxyApi, serversApi, type NetworkState, type ServerReserveLink } from '../src/api/client'
import { isValidLinkAddresses, publicAddressesOf, MAX_LINK_ADDRESSES } from '../src/utils/reserveLink'

vi.mock('../src/components/FAQ', () => ({ FAQIcon: () => null }))

// Раннер CI в разы медленнее рабочей машины: секунды по умолчанию на первую отрисовку не хватает
const WAIT = { timeout: 5000 }
const LOCAL = '192.168.0.106'
const PUBLIC = '89.232.163.73'
const DIRECT = '5.9.0.10'

// Тесту нужны только data: остальные поля ответа axios блоки не читают
const respond = <T,>(data: T) => Promise.resolve({ data }) as never

const network = (accessAddress: string | null = null): NetworkState => ({
  supported: true,
  min_node_version: '10.29.0',
  node_version: '10.36.2',
  access_address: accessAddress,
  interfaces: [{
    name: 'eth0', is_up: true, is_default: true, kind: 'physical',
    addresses: [
      { address: DIRECT, prefix: 24, family: 'ipv4', scope: 'global', managed: false, primary: true, dynamic: false },
      { address: LOCAL, prefix: 24, family: 'ipv4', scope: 'global', managed: true, primary: false, dynamic: false },
    ],
  }],
  managed: [],
  transaction: null,
  history: [],
  job: null,
})

const reserveLink = (patch: Partial<ServerReserveLink> = {}): ServerReserveLink => ({
  enabled: true, usable: true, node_addresses_trusted: true, addresses: [], link: null, ...patch,
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('Ввод запасных адресов связи', () => {
  it('принимает ip и ip:порт через запятую, пробел или с новой строки', () => {
    expect(isValidLinkAddresses('5.9.0.11, 5.9.0.12:19100\n5.9.0.13 5.9.0.14')).toBe(true)
  })

  it('пустое поле — это просто «без запасных адресов»', () => {
    expect(isValidLinkAddresses('')).toBe(true)
    expect(isValidLinkAddresses('  ')).toBe(true)
  })

  it('не принимает домен, кривой адрес и порт вне диапазона', () => {
    for (const typed of ['node.example.com', '5.9.0.300', '5.9.0.11:0', '5.9.0.11:70000', '5.9.0.11:ssh', '5.9.0']) {
      expect(isValidLinkAddresses(typed), typed).toBe(false)
    }
  })

  it('не принимает то же, что отвергнет бэкенд: петлю, link-local, multicast, нули и ведущий ноль', () => {
    for (const typed of ['127.0.0.1', '169.254.1.1', '224.0.0.1', '239.255.255.250', '0.0.0.0', '5.9.0.011']) {
      expect(isValidLinkAddresses(typed), typed).toBe(false)
    }
    // Приватный адрес годится: панель и сервер бывают в одной сети
    expect(isValidLinkAddresses('10.0.0.5, 192.168.1.10:9100')).toBe(true)
  })

  it('не принимает список длиннее потолка', () => {
    const typed = Array.from({ length: MAX_LINK_ADDRESSES + 1 }, (_, index) => `5.9.0.${index + 1}`).join(', ')
    expect(isValidLinkAddresses(typed)).toBe(false)
  })
})

describe('Адрес в интернете у локального адреса', () => {
  it('берётся из метрик ноды только у адресов, которые выходят через NAT', () => {
    const metrics = {
      network: {
        interfaces: [{
          name: 'eth0', rx_bytes: 0, tx_bytes: 0, rx_bytes_per_sec: 0, tx_bytes_per_sec: 0, is_up: true,
          addresses: [
            { type: 'ipv4' as const, address: DIRECT, public_address: null },
            { type: 'ipv4' as const, address: LOCAL, public_address: PUBLIC },
          ],
        }],
        total: { rx_bytes: 0, tx_bytes: 0, rx_bytes_per_sec: 0, tx_bytes_per_sec: 0 },
      },
    }
    expect(publicAddressesOf(metrics)).toEqual({ [LOCAL]: PUBLIC })
    expect(publicAddressesOf(null)).toEqual({})
  })

  it('стоит в скобках рядом с локальным адресом в блоке адресов сервера', async () => {
    vi.spyOn(proxyApi, 'getNetworkState').mockImplementation(() => respond(network()))
    render(<NetworkAddressesCard serverId={5} publicAddresses={{ [LOCAL]: PUBLIC }} />)

    expect(await screen.findByText(`${LOCAL}/24`, {}, WAIT)).toBeTruthy()
    expect(screen.getByText(`${DIRECT}/24`)).toBeTruthy()
    // У адреса, который сам смотрит в интернет, скобок нет
    expect(screen.getAllByText(PUBLIC)).toHaveLength(1)
  })

  it('без сведений о NAT блок выглядит как раньше', async () => {
    vi.spyOn(proxyApi, 'getNetworkState').mockImplementation(() => respond(network()))
    render(<NetworkAddressesCard serverId={5} />)

    expect(await screen.findByText(`${LOCAL}/24`, {}, WAIT)).toBeTruthy()
    expect(screen.queryByText(PUBLIC)).toBeNull()
  })

  it('локальный адрес, через NAT которого панель ходит на сервер, удалить нельзя', async () => {
    vi.spyOn(proxyApi, 'getNetworkState').mockImplementation(() => respond(network(PUBLIC)))
    render(<NetworkAddressesCard serverId={5} publicAddresses={{ [LOCAL]: PUBLIC }} />)

    await screen.findByText(`${LOCAL}/24`, {}, WAIT)

    expect(screen.queryByRole('button', { name: /Удалить/ })).toBeNull()
  })

  it('тот же адрес удаляется, пока панель ходит на сервер по другому', async () => {
    vi.spyOn(proxyApi, 'getNetworkState').mockImplementation(() => respond(network(DIRECT)))
    render(<NetworkAddressesCard serverId={5} publicAddresses={{ [LOCAL]: PUBLIC }} />)

    await screen.findByText(`${LOCAL}/24`, {}, WAIT)

    expect(screen.getAllByRole('button', { name: /Удалить/ })).toHaveLength(1)
  })
})

describe('Поле запасных адресов в форме сервера', () => {
  const open = (info: ServerReserveLink, value = '') => {
    vi.spyOn(serversApi, 'reserveLink').mockImplementation(() => respond(info))
    render(<ReserveLinkField serverId={7} value={value} onChange={() => {}} />)
  }

  it('показывает адреса, которые сервер назвал сам, без вписанных оператором', async () => {
    open(reserveLink({
      addresses: [
        { address: '203.0.113.7:19100', manual: true },
        { address: '5.9.0.11', manual: false },
        { address: PUBLIC, manual: false },
      ],
    }), '203.0.113.7:19100')

    expect(await screen.findByText(`5.9.0.11, ${PUBLIC}`, {}, WAIT)).toBeTruthy()
    expect(screen.getByText(/Сервер сам назвал/)).toBeTruthy()
    expect(screen.queryByText(/Сейчас не используются/)).toBeNull()
  })

  it('у релея с сотней адресов показывает первые и число остальных', async () => {
    open(reserveLink({
      addresses: Array.from({ length: 100 }, (_, index) => ({ address: `5.9.1.${index + 1}`, manual: false })),
    }))

    expect(await screen.findByText(/и ещё 94/, {}, WAIT)).toBeTruthy()
    expect(screen.queryByText(/5\.9\.1\.7,/)).toBeNull()
  })

  it('говорит, что запасные адреса выключены в настройках', async () => {
    open(reserveLink({ enabled: false }))

    expect(await screen.findByText(/Сейчас не используются: включите «Запасные адреса связи»/, {}, WAIT)).toBeTruthy()
  })

  it('говорит, через какой адрес связь идёт прямо сейчас', async () => {
    open(reserveLink({ link: { address: '5.9.0.11', since: '2026-11-26T10:00:00Z' } }))

    expect(await screen.findByText(/Сейчас связь идёт через 5\.9\.0\.11/, {}, WAIT)).toBeTruthy()
  })

  it('серверу на ключе API объясняет, что запасных адресов у него нет', async () => {
    open(reserveLink({ usable: false, addresses: [{ address: '5.9.0.11', manual: false }] }))

    expect(await screen.findByText(/подключён по ключу API/, {}, WAIT)).toBeTruthy()
    expect(screen.queryByText(/Сервер сам назвал/)).toBeNull()
  })

  it('серверу на персональном сертификате объясняет, что годятся только вписанные адреса', async () => {
    open(reserveLink({ node_addresses_trusted: false }))

    expect(await screen.findByText(/на персональном сертификате/, {}, WAIT)).toBeTruthy()
  })

  it('работает и без подсказки, когда панель её не отдала', async () => {
    vi.spyOn(serversApi, 'reserveLink').mockImplementation(() => Promise.reject(new Error('502')) as never)
    render(<ReserveLinkField serverId={7} value="5.9.0.11" onChange={() => {}} />)

    expect(await screen.findByDisplayValue('5.9.0.11', {}, WAIT)).toBeTruthy()
    expect(screen.queryByText(/Сервер сам назвал/)).toBeNull()
  })
})

describe('Плашка на странице сервера', () => {
  it('называет запасной адрес, через который панель держит связь', () => {
    render(<ReserveLinkBanner link={{ address: '5.9.0.11', since: '2026-11-26T10:00:00Z' }} />)

    expect(screen.getByText('Основной адрес не отвечает')).toBeTruthy()
    expect(screen.getByText(/через запасной адрес 5\.9\.0\.11/)).toBeTruthy()
  })
})
