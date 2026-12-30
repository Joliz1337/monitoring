import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import WildcardSSL from '../src/pages/WildcardSSL'
import { wildcardSSLApi, type WildcardCertificate, type WildcardServerConfig } from '../src/api/client'

vi.mock('../src/hooks/useNodeCapabilities', async importOriginal => ({
  ...await importOriginal<typeof import('../src/hooks/useNodeCapabilities')>(),
  useNodeCapabilities: () => ({ servers: [] }),
}))

const respond = <T,>(data: T) => Promise.resolve({ data }) as never

const cert = (id: number, base: string, email: string): WildcardCertificate => ({
  id, domain: `*.${base}`, base_domain: base, expiry_date: '2027-03-01T00:00:00Z', days_left: 60, expired: false,
  issued_at: '2026-12-01T00:00:00Z', last_renewed: null, auto_renew: false, renew_days_before: 21, email,
  cloudflare_api_token: '****1234', cloudflare_api_token_set: true,
})

const server = (enabled: boolean): WildcardServerConfig => ({
  server_id: 5, server_name: 'node-5', server_url: 'https://10.0.0.5:9100', folder: null, enabled,
  deploy_path: '', reload_cmd: '', fullchain_name: '', privkey_name: '',
  custom_path_enabled: false, custom_fullchain_path: '', custom_privkey_path: '',
})

const field = (placeholder: string) => screen.getByPlaceholderText(placeholder) as HTMLInputElement
const click = (name: string | RegExp) => fireEvent.click(screen.getByRole('button', { name }))

describe('WildcardSSL: у каждого сертификата своя страница', () => {
  beforeEach(() => {
    localStorage.clear()
    vi.spyOn(wildcardSSLApi, 'getCertificates').mockImplementation(() => respond({
      certificates: [cert(1, 'first.example', 'me@first.example'), cert(2, 'second.example', 'me@second.example')],
    }))
    vi.spyOn(wildcardSSLApi, 'getSettings').mockImplementation(() => respond({ use_for_panel: false, panel_domain: '' }))
    vi.spyOn(wildcardSSLApi, 'getReloadCmdPresets').mockImplementation(() => respond({ presets: [] }))
    vi.spyOn(wildcardSSLApi, 'getServers').mockImplementation(id => respond({ servers: [server(id === 1)] }))
    vi.spyOn(wildcardSSLApi, 'getCertificateToken').mockImplementation(() => respond({ cloudflare_api_token: 'token-1234' }))
    vi.spyOn(wildcardSSLApi, 'issueCertificate').mockImplementation(() => respond({ success: true, message: '' }))
  })

  it('новый сертификат начинается с пустых полей и ничего не копирует', async () => {
    render(<WildcardSSL />)
    fireEvent.click(await screen.findByRole('button', { name: 'Новый сертификат' }))

    expect(field('API Token').value).toBe('')
    expect(field('admin@example.com').value).toBe('')
    expect(screen.queryByText('node-5')).toBeNull()

    fireEvent.change(field('example.com'), { target: { value: 'third.example' } })
    fireEvent.change(field('API Token'), { target: { value: 'own-token' } })
    click('Выпустить сертификат')
    expect(wildcardSSLApi.issueCertificate).toHaveBeenCalledWith({
      domain: 'third.example', cloudflare_api_token: 'own-token', email: '',
      auto_renew: true, renew_days_before: 30, copy_servers_from: null,
    })
  })

  it('кнопка заполняет форму из первого сертификата вместе с серверами', async () => {
    render(<WildcardSSL />)
    fireEvent.click(await screen.findByRole('button', { name: 'Новый сертификат' }))
    click('Заполнить из *.first.example')
    await waitFor(() => expect(field('admin@example.com').value).toBe('me@first.example'))

    fireEvent.change(field('example.com'), { target: { value: 'third.example' } })
    click('Выпустить сертификат')
    expect(wildcardSSLApi.issueCertificate).toHaveBeenCalledWith({
      domain: 'third.example', cloudflare_api_token: 'token-1234', email: 'me@first.example',
      auto_renew: false, renew_days_before: 21, copy_servers_from: 1,
    })
  })

  it('на странице второго сертификата его почта и его серверы', async () => {
    render(<WildcardSSL />)
    expect(await screen.findByText('Включённых серверов: 1')).toBeTruthy()

    click('*.second.example')
    expect(await screen.findByText(/Нет включённых серверов/)).toBeTruthy()
    expect(wildcardSSLApi.getServers).toHaveBeenLastCalledWith(2)
    // Форма нового сертификата остаётся в документе скрытой — берём видимое поле
    const emails = screen.getAllByPlaceholderText('admin@example.com') as HTMLInputElement[]
    expect(emails.map(e => e.value)).toContain('me@second.example')
  })
})
