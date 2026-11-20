import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import NetworkAddressesCard from '../src/components/servers/NetworkAddressesCard'
import { proxyApi, type NetworkJobSnapshot, type NetworkState } from '../src/api/client'

vi.mock('../src/components/FAQ', () => ({ FAQIcon: () => null }))

const POLL_INTERVAL_MS = 3000
const PREVIEW_DEBOUNCE_MS = 400
const NEW_ADDRESS = '10.0.0.113'
// Раннер CI в разы медленнее рабочей машины: секунды по умолчанию на первую отрисовку не хватает
const WAIT = { timeout: 5000 }

const COUNTDOWN = /откат через \d+ с/
const CANCEL = 'Отменить (откатить)'
const AUTO_ON = /Ответы через свою карту включены: без них адреса на enp2s0/
const AUTO_FAILED = /Не удалось включить ответы через свою карту: systemctl enable failed/
const REPLIES_VIA_MAIN = /сейчас отвечают через основную карту/

// Тесту нужны только data: остальные поля ответа axios карточка не читает
const respond = <T,>(data: T) => Promise.resolve({ data }) as never

const job = (patch: Partial<NetworkJobSnapshot> = {}): NetworkJobSnapshot => ({
  id: '5-1', phase: 'confirming', status: 'pending', transaction_id: 'tx1', interface: 'enp2s0',
  added: [{ address: NEW_ADDRESS, prefix: 24 }], removed: [], restored: [],
  started_at: new Date().toISOString(), deadline_at: new Date(Date.now() + 120_000).toISOString(),
  attempts: 0, last_error: null, message: null, error_log: null, rolled_back: false, warnings: [],
  reachability: null, nic_routing_enabled: null, nic_routing_error: null,
  ...patch,
})

// Вторая карта в сети основной (VK Cloud, приватная сеть с плавающим IP): до транзакции выключена и без адреса
const network = (options: { added?: boolean; routingOn?: boolean; job?: NetworkJobSnapshot } = {}): NetworkState => ({
  supported: true,
  min_node_version: '10.29.0',
  node_version: '10.36.2',
  default_interface: 'enp1s0',
  default_gateway: { ipv4: '10.0.0.1' },
  interfaces: [
    {
      name: 'enp1s0', is_up: true, is_default: true, kind: 'physical',
      addresses: [{
        address: '10.0.0.97', prefix: 24, family: 'ipv4', scope: 'global',
        managed: false, primary: true, dynamic: true,
      }],
    },
    {
      name: 'enp2s0', is_up: !!options.added, is_default: false, kind: 'physical', brought_up: !!options.added,
      addresses: options.added
        ? [{
          address: NEW_ADDRESS, prefix: 24, family: 'ipv4', scope: 'global',
          managed: true, primary: false, dynamic: false,
        }]
        : [],
    },
  ],
  managed: [],
  transaction: null,
  history: [],
  job: options.job ?? null,
  nic_routing: {
    supported: true, enabled: !!options.routingOn, active: !!options.routingOn, in_sync: true,
    interfaces: [
      { name: 'enp1s0', role: 'primary', table: 20002, gateway: '10.0.0.1', addresses: ['10.0.0.97/24'] },
      ...(options.added
        ? [{ name: 'enp2s0', role: 'routed' as const, table: 20003, gateway: '10.0.0.1', addresses: [`${NEW_ADDRESS}/24`] }]
        : []),
    ],
  },
})

let nodeState: NetworkState

const nextPoll = () => act(() => vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS + 100))

async function addAddressToSecondCard() {
  nodeState = network()
  vi.spyOn(proxyApi, 'getNetworkState').mockImplementation(() => respond(nodeState))
  vi.spyOn(proxyApi, 'previewNetworkAddresses').mockImplementation(() => respond({
    count: 1, ipv4: 1, ipv6: 0, addresses: [{ address: NEW_ADDRESS, prefix: 24, family: 'ipv4' }],
  }))
  vi.spyOn(proxyApi, 'applyNetworkAddresses').mockImplementation(() => {
    nodeState = network({ added: true, job: job() })
    return respond(job())
  })
  render(<NetworkAddressesCard serverId={5} />)

  fireEvent.click(await screen.findByRole('button', { name: /Добавить IP/ }, WAIT))
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'enp2s0' } })
  fireEvent.change(screen.getByPlaceholderText(/203\.0\.113\.10/), { target: { value: `${NEW_ADDRESS}/24` } })
  await act(() => vi.advanceTimersByTimeAsync(PREVIEW_DEBOUNCE_MS + 100))
  fireEvent.click(screen.getByRole('button', { name: 'Применить' }))
  await screen.findByText(COUNTDOWN, {}, WAIT)
}

describe('Адрес на второй карте: ответы через свою карту включаются сами', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('пока панель доделывает подтверждённую транзакцию, отката уже не обещает и отменить не даёт', async () => {
    await addAddressToSecondCard()
    expect(screen.getByRole('button', { name: CANCEL })).toBeTruthy()

    nodeState = network({ added: true, job: job({ status: 'confirmed' }) })
    await nextPoll()

    expect(screen.queryByText(COUNTDOWN)).toBeNull()
    expect(screen.queryByRole('button', { name: CANCEL })).toBeNull()
    expect(screen.queryByText(AUTO_ON)).toBeNull()
  })

  it('итог говорит, что переключатель включён, и он уже включён', async () => {
    await addAddressToSecondCard()

    nodeState = network({
      added: true, routingOn: true,
      job: job({ phase: 'done', status: 'confirmed', nic_routing_enabled: true }),
    })
    await nextPoll()

    expect(await screen.findByText(AUTO_ON, {}, WAIT)).toBeTruthy()
    expect(screen.getByRole('button', { pressed: true })).toBeTruthy()
    expect(screen.queryByText(REPLIES_VIA_MAIN)).toBeNull()
  })

  it('не удалось включить — итог называет причину, переключатель остаётся выключенным', async () => {
    await addAddressToSecondCard()

    nodeState = network({
      added: true,
      job: job({
        phase: 'done', status: 'confirmed',
        nic_routing_enabled: false, nic_routing_error: 'systemctl enable failed',
      }),
    })
    await nextPoll()

    expect(await screen.findByText(AUTO_FAILED, {}, WAIT)).toBeTruthy()
    expect(screen.getByRole('button', { pressed: false })).toBeTruthy()
    expect(screen.getByText(REPLIES_VIA_MAIN)).toBeTruthy()
  })

  it('адресу, которому переключатель не нужен, итог о нём молчит', async () => {
    await addAddressToSecondCard()

    nodeState = network({ added: true, routingOn: true, job: job({ phase: 'done', status: 'confirmed' }) })
    await nextPoll()

    expect(await screen.findByText(/Подтверждено — адреса закреплены/, {}, WAIT)).toBeTruthy()
    expect(screen.queryByText(AUTO_ON)).toBeNull()
    expect(screen.queryByText(AUTO_FAILED)).toBeNull()
  })
})
