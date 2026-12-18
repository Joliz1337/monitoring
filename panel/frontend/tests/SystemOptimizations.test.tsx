import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import SystemOptimizations from '../src/pages/SystemOptimizations'
import { reservedPortsApi, serversApi, systemApi } from '../src/api/client'

const settings = vi.hoisted(() => ({
  updateBranch: 'main', cpuAffinityEnabled: false, fetchSettings: () => {}, setCpuAffinityEnabled: () => {},
}))
vi.mock('../src/stores/settingsStore', () => ({ useSettingsStore: () => settings }))

const LATEST = '5.11.0'
const WAIT = { timeout: 5000 }

const server = (id: number, name: string, folder: string | null, optimizations: object, status = 'online') => ({
  id, name, url: `https://10.0.0.${id}:9100`, folder, status, optimizations, has_ssh_creds: false,
})
const installed = (version: string, profile = 'vpn') => ({ installed: true, version, profile, nic_mode: 'rps' })
const missing = { installed: false, version: null, nic_mode: 'none' }

const fleet = [
  server(1, 'de-old-1', 'Европа', installed('5.10.0')),
  server(2, 'de-old-2', 'Европа', installed('5.10.0', 'panel')),
  server(3, 'de-fresh', 'Европа', installed(LATEST)),
  server(4, 'de-empty', 'Европа', missing),
  server(5, 'de-down', 'Европа', { installed: false, version: null }, 'offline'),
  server(6, 'jp-fresh', 'Азия', installed(LATEST)),
  server(7, 'lonely', null, installed('5.10.0')),
]

// Тесту нужны только data: остальные поля ответа axios страница не читает
const respond = <T,>(data: T) => Promise.resolve({ data }) as never

const folder = (name: string) => screen.getByRole('button', { name: new RegExp(`^${name}`) })
const search = (query: string) =>
  fireEvent.change(screen.getByPlaceholderText('Поиск по имени или IP...'), { target: { value: query } })

describe('Оптимизации: серверы по папкам', () => {
  beforeEach(async () => {
    localStorage.clear()
    vi.spyOn(systemApi, 'getVersionBase').mockImplementation(() => respond({
      panel: { version: '10.0.0', latest_version: '10.0.0', update_available: false },
      node: { latest_version: '10.0.0' },
      optimizations: { latest_version: LATEST },
      nodes: fleet,
      update_in_progress: false,
    }))
    vi.spyOn(systemApi, 'getNodeVersionById').mockImplementation(id => respond(fleet[id - 1]))
    vi.spyOn(systemApi, 'getNodeNicInfo').mockImplementation(() => respond({
      nic_mode: 'rps', multiqueue_supported: false, cpu_cores: 2, cpu_threads: 4, interfaces: [], auto_mode: 'rps',
    }))
    vi.spyOn(serversApi, 'list').mockImplementation(() => respond({ servers: [] }))
    vi.spyOn(reservedPortsApi, 'getConfig').mockImplementation(() => respond({
      global_ports: '', min_node_version: '10.0.0',
      servers: fleet.map(({ id, name }) => ({ id, name, ports: '', supported: true })),
    }))
    render(<SystemOptimizations />)
    await waitFor(() => expect(within(folder('Европа')).getByText('Требуют обновления: 2')).toBeTruthy(), WAIT)
  })

  it('рядом с названием папки написано, сколько серверов требуют обновления', () => {
    expect(within(folder('Европа')).getByText('5')).toBeTruthy()
    expect(within(folder('Европа')).getByText('Без оптимизаций: 1')).toBeTruthy()
    expect(within(folder('Азия')).queryByText(/Требуют обновления|Без оптимизаций/)).toBeNull()
    expect(screen.getByText('lonely')).toBeTruthy()
  })

  it('поиск идёт по имени и адресу, раскрывает папку и не меняет её счётчик', () => {
    fireEvent.click(folder('Европа'))
    expect(screen.queryByText('de-old-1')).toBeNull()

    search('DE-OLD-1')
    expect(screen.getByText('de-old-1')).toBeTruthy()
    expect(screen.queryByText('de-old-2')).toBeNull()
    expect(screen.queryByText('Азия')).toBeNull()
    expect(within(folder('Европа')).getByText('Требуют обновления: 2')).toBeTruthy()

    search('10.0.0.6')
    expect(screen.getByText('jp-fresh')).toBeTruthy()
    expect(screen.queryByText('Европа')).toBeNull()

    search('нет такого')
    expect(screen.getByText('Ничего не найдено')).toBeTruthy()
  })

  it('недоступный сервер виден в папке, но не назван сервером без оптимизаций', () => {
    const card = screen.getByText('de-down').closest('.card') as HTMLElement
    expect(within(card).getByText('Оффлайн')).toBeTruthy()
    expect(within(card).queryByText('Не установлено')).toBeNull()
  })

  it('порты отдельных нод разложены по тем же папкам', async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Порты отдельных нод' }))
    await waitFor(() => expect(screen.getAllByRole('button', { name: /^Азия/ })).toHaveLength(2), WAIT)
  })
})
