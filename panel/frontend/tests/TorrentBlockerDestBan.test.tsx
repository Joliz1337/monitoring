import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { DestBanSwitch } from '../src/components/torrentBlocker/DestBanSwitch'
import { destBanRuleName } from '../src/utils/destBanGroup'

const LABEL = 'Не пускать пойманных на серверы с запретом торрентов'
// Нужную версию ноды называет ответ панели, а не текст интерфейса
const MIN_NODE = '10.36.3'

const DAYS_LABEL = 'Держать на серверах без запрета, дней'

function show(over: { enabled?: boolean; days?: number; outdatedRelays?: string[] } = {}) {
  const onChange = vi.fn<(enabled: boolean) => void>()
  const onDaysChange = vi.fn<(days: number) => void>()
  render(
    <DestBanSwitch
      enabled={over.enabled ?? false} days={over.days ?? 0} outdatedRelays={over.outdatedRelays ?? []}
      minNodeVersion={MIN_NODE} onChange={onChange} onDaysChange={onDaysChange}
    />,
  )
  return { onChange, onDaysChange }
}

const toggle = () => screen.getByRole('switch', { name: LABEL })
const warning = () => screen.queryByText(/Не сработает на релеях/)
const daysField = () => screen.queryByLabelText<HTMLInputElement>(DAYS_LABEL)

describe('запрет назначений на странице блокировщика', () => {
  it('выключен, пока его не включили, и включается нажатием', () => {
    const { onChange } = show()

    expect(toggle().getAttribute('aria-checked')).toBe('false')
    fireEvent.click(toggle())
    expect(onChange).toHaveBeenCalledWith(true)
  })

  it('включённый выключается нажатием', () => {
    const { onChange } = show({ enabled: true })

    expect(toggle().getAttribute('aria-checked')).toBe('true')
    fireEvent.click(toggle())
    expect(onChange).toHaveBeenCalledWith(false)
  })

  it('объясняет, какой сервер считается запрещённым', () => {
    show()

    expect(screen.getByText(/Запрещённым считается сервер, на котором блокировщик банит весь IP/)).toBeTruthy()
  })

  it('срок в днях спрашивает только при включённом запрете', () => {
    show()

    expect(daysField()).toBeNull()
  })

  it('срок в днях уходит наверх и не выходит за 0–30', () => {
    const { onDaysChange } = show({ enabled: true, days: 7 })
    const field = daysField()

    expect(field?.value).toBe('7')
    for (const [typed, saved] of [['14', 14], ['99', 30], ['-3', 0], ['', 0]] as const) {
      fireEvent.change(field!, { target: { value: typed } })
      expect(onDaysChange).toHaveBeenLastCalledWith(saved)
    }
  })

  it('называет релеи на старой ноде и нужную версию', () => {
    show({ enabled: true, outdatedRelays: ['relay-msk', 'relay-spb'] })

    expect(warning()?.textContent).toBe('Не сработает на релеях с нодой старее 10.36.3: relay-msk, relay-spb')
  })

  it('длинный список релеев сокращается', () => {
    show({ enabled: true, outdatedRelays: ['r1', 'r2', 'r3', 'r4', 'r5', 'r6', 'r7'] })

    expect(warning()?.textContent).toBe('Не сработает на релеях с нодой старее 10.36.3: r1, r2, r3, r4, r5 и ещё 2')
  })

  it('пока запрет выключен, о старых нодах не напоминает', () => {
    show({ enabled: false, outdatedRelays: ['relay-msk'] })

    expect(warning()).toBeNull()
  })

  it('без старых нод предупреждения нет', () => {
    show({ enabled: true })

    expect(warning()).toBeNull()
  })
})

describe('второй набор запрета назначений в живой статистике HAProxy', () => {
  it('имя правила берётся из имени второго набора', () => {
    expect(destBanRuleName('torrent_ok__backend_tcp_lb')).toBe('tcp_lb')
    expect(destBanRuleName('torrent_ok__custom')).toBe('custom')
  })

  it('обычная группа — не второй набор', () => {
    expect(destBanRuleName('tcp_lb')).toBeNull()
    expect(destBanRuleName('backend_tcp_lb')).toBeNull()
  })
})
