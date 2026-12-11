import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import ServerAddressesEditor from '../src/components/haproxy/ServerAddressesEditor'
import { proxyApi, type HAProxyServerStatus, type NetworkState } from '../src/api/client'
import { withPublicAddress } from '../src/utils/reserveLink'

// Раннер CI в разы медленнее рабочей машины: секунды по умолчанию на первую отрисовку не хватает
const WAIT = { timeout: 5000 }
const LOCAL = '192.168.0.106'
const PUBLIC = '89.232.163.73'
const DIRECT = '5.9.0.10'

// Тесту нужны только data: остальные поля ответа axios блок не читает
const respond = <T,>(data: T) => Promise.resolve({ data }) as never

const server = (publicAddresses: Record<string, string>): HAProxyServerStatus => ({
  server_id: 6, server_name: 'релей 6', server_url: `https://${DIRECT}:9100`, online: true,
  sync_status: 'synced', config_hash: null, last_sync_at: null, haproxy_running: true, metrics: null,
  listen_ips: [], source_ips: [LOCAL], public_addresses: publicAddresses,
  addresses_supported: true, addresses_min_node_version: '10.31.0',
})

const network: NetworkState = {
  supported: true,
  min_node_version: '10.29.0',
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
}

const open = (publicAddresses: Record<string, string>) => {
  vi.spyOn(proxyApi, 'getNetworkState').mockImplementation(() => respond(network))
  render(<ServerAddressesEditor profileId={1} server={server(publicAddresses)} onSaved={() => {}} />)
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('Адрес в интернете у локального адреса в профиле HAProxy', () => {
  it('стоит в скобках рядом с локальным адресом в списке адресов сервера', async () => {
    open({ [LOCAL]: PUBLIC })

    expect(await screen.findByText(LOCAL, {}, WAIT)).toBeTruthy()
    expect(screen.getByText(DIRECT)).toBeTruthy()
    // У адреса, который сам смотрит в интернет, скобок нет
    expect(screen.getAllByText(PUBLIC)).toHaveLength(1)
  })

  it('без сведений о NAT список выглядит как раньше', async () => {
    open({})

    expect(await screen.findByText(LOCAL, {}, WAIT)).toBeTruthy()
    expect(screen.queryByText(PUBLIC)).toBeNull()
  })

  it('в сводке строки сервера дописывается только локальному адресу', () => {
    const known = { [LOCAL]: PUBLIC }

    expect(withPublicAddress(LOCAL, known)).toBe(`${LOCAL} (${PUBLIC})`)
    expect(withPublicAddress(DIRECT, known)).toBe(DIRECT)
  })
})
