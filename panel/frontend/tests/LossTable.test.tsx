import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import Loss from '../src/pages/Loss'
import { lossApi, serversApi, type LossRelay, type LossTarget } from '../src/api/client'

vi.mock('../src/components/loss/LossSettings', () => ({ default: () => null }))
vi.mock('../src/components/ssh/ServerSelector', () => ({ ServerSelector: () => null }))
// Вместо окна правки — список адресов, с которыми страница его открыла
vi.mock('../src/components/loss/BatchEditModal', () => ({
  default: ({ targets }: { targets: LossTarget[] }) => (
    <ul aria-label="в правку">{targets.map(target => <li key={target.target}>{target.target}</li>)}</ul>
  ),
}))

// Сервер принимает подключение, а на проверку «как клиент» не отвечает
const SILENT = 'молчит'
type Reading = number | typeof SILENT

function reading(loss: Reading, index: number): LossRelay {
  const silent = loss === SILENT
  return {
    server_id: index + 1, name: `релей ${index + 1}`, rtt_ms: 40, samples: 60,
    loss_pct: silent ? 100 : loss, answers: silent ? false : null,
  }
}

// Строка таблицы: что видит каждый релей, где стоит адрес; худший — первым, как отдаёт панель
function address(target: string, owner: string | null, losses: Reading[], over: Partial<LossTarget> = {}): LossTarget {
  const [ip, port] = target.split(':')
  const relays = losses.map(reading).sort((left, right) => right.loss_pct - left.loss_pct)
  return {
    target, ip, port: Number(port), owner, total_only: false, relays,
    worst_loss: relays[0].loss_pct, episode: null, quarantined: [], reserve: {}, ...over,
  }
}

const FLEET = [
  address('10.0.0.1:443', 'тубо', [SILENT, SILENT, 0, 0, 0, 0]),
  address('10.0.0.2:443', 'тубо', [SILENT, SILENT, SILENT, SILENT, 0, 0], { quarantined: [1, 2] }),
  address('10.0.0.3:443', 'Тубо 2', [SILENT, SILENT, SILENT, SILENT, SILENT, SILENT], { quarantined: [1, 2, 3] }),
  address('10.0.0.4:443', 'Тубо 2', [30, 30, 30, 30, 30, 30]),
  address('10.0.0.5:443', 'Тубо 2', [12, 0, 0, 0, 0, 0]),
  address('10.0.0.6:443', null, [0, 0, 0, 0, 0, 0]),
]

// Тесту нужны только data: остальные поля ответа axios страница не читает
const respond = <T,>(data: T) => Promise.resolve({ data }) as never

// Без настроек они не загружаются никогда: кнопок, которым они нужны, в строках нет
async function open(targets: LossTarget[] = FLEET, settings?: object) {
  vi.spyOn(lossApi, 'overview').mockImplementation(() => respond({ targets }))
  vi.spyOn(lossApi, 'quarantine').mockImplementation(() => respond({ mode: 'off', items: [], chronic: [], paused_relays: [] }))
  vi.spyOn(lossApi, 'settings').mockImplementation(() => (settings ? respond(settings) : new Promise(() => {}) as never))
  vi.spyOn(lossApi, 'jobs').mockImplementation(() => respond({ jobs: [] }))
  vi.spyOn(serversApi, 'list').mockImplementation(() => respond({ servers: [] }))
  render(<Loss />)
  await screen.findByRole('table')
}

const ADDRESS = /^\d+\.\d+\.\d+\.\d+:\d+$/
const addresses = () => screen.queryAllByText(ADDRESS).map(cell => cell.textContent)
const header = (name: string) => screen.getByRole('columnheader', { name })
const sortBy = (name: string) => fireEvent.click(screen.getByRole('button', { name }))

describe('Потери: таблица адресов упорядочивается нажатием на заголовок столбца', () => {
  it('порядок по умолчанию — как отдала панель, столбец не выбран', async () => {
    await open()

    expect(addresses()).toEqual(['10.0.0.1:443', '10.0.0.2:443', '10.0.0.3:443', '10.0.0.4:443', '10.0.0.5:443'])
    expect(header('Адрес').getAttribute('aria-sort')).toBe('none')
  })

  it('«Релеи с потерями» — сверху адрес, который теряют больше релеев; повторное нажатие — наоборот', async () => {
    await open()

    sortBy('Релеи с потерями')
    expect(addresses()).toEqual(['10.0.0.3:443', '10.0.0.4:443', '10.0.0.2:443', '10.0.0.1:443', '10.0.0.5:443'])
    expect(header('Релеи с потерями').getAttribute('aria-sort')).toBe('descending')

    sortBy('Релеи с потерями')
    expect(addresses()).toEqual(['10.0.0.5:443', '10.0.0.1:443', '10.0.0.2:443', '10.0.0.3:443', '10.0.0.4:443'])
    expect(header('Релеи с потерями').getAttribute('aria-sort')).toBe('ascending')
  })

  it('«Адрес» — по возрастанию, затем по убыванию; прежний столбец отпускается', async () => {
    await open()
    sortBy('Худшие потери')

    sortBy('Адрес')
    expect(addresses()).toEqual(['10.0.0.1:443', '10.0.0.2:443', '10.0.0.3:443', '10.0.0.4:443', '10.0.0.5:443'])
    expect([header('Адрес').getAttribute('aria-sort'), header('Худшие потери').getAttribute('aria-sort')]).toEqual(['ascending', 'none'])

    sortBy('Адрес')
    expect(addresses()[0]).toBe('10.0.0.5:443')
  })

  it('отдельных кнопок-фильтров над таблицей нет', async () => {
    await open()

    expect(screen.queryByRole('button', { name: /^не отвечает/ })).toBeNull()
    expect(screen.queryByText('Сбросить')).toBeNull()
  })

  it('в раскрытом адресе у релея есть разбивка по его IP', async () => {
    await open()
    expect(screen.queryByText('по IP релея')).toBeNull()

    fireEvent.click(screen.getByText('10.0.0.1:443'))

    expect(screen.getAllByText('по IP релея').length).toBeGreaterThan(0)
  })
})

describe('Потери: «Не различать порты» склеивает и таблицу адресов', () => {
  // Релей 1 не слышит IP на 8443, релей 2 — на 443, где адрес у него ещё и отключён
  const TWO_PORTS = [
    address('10.0.0.8:8443', 'тубо', [SILENT, 0, 0]),
    address('10.0.0.8:443', 'тубо', [0, SILENT, 0], { quarantined: [2] }),
    address('10.0.0.9:443', 'тубо', [30, 0, 0]),
  ]
  const MERGE_PORTS_KEY = 'loss_quarantine_merge_ports'
  const mergePorts = () => fireEvent.click(screen.getByRole('checkbox', { name: 'Не различать порты' }))
  const rowOf = (text: string) => screen.getByText(text).closest('tr') as HTMLElement

  afterEach(() => localStorage.clear())

  it('один IP — одна строка с его портами; релеи и отключения по всем портам, каждый релей один раз', async () => {
    await open(TWO_PORTS)
    expect(addresses()).toEqual(['10.0.0.8:8443', '10.0.0.8:443', '10.0.0.9:443'])

    mergePorts()

    expect(addresses()).toEqual([])
    const row = rowOf('10.0.0.8').textContent
    expect(row).toContain(':443, :8443')
    expect(row).toContain('не отвечает')
    expect(row).toContain('2 из 3')
    expect(row).toContain('отключён на 1 релее')
    expect(localStorage.getItem(MERGE_PORTS_KEY)).toBe('1')

    fireEvent.click(screen.getByText('10.0.0.8'))
    expect(screen.getAllByText('релей 1').map(cell => cell.textContent)).toEqual(['релей 1:8443', 'релей 1:443'])
  })

  it('галочка на строке IP отправляет в правку все его порты и переживает переключение', async () => {
    await open(TWO_PORTS)
    mergePorts()

    fireEvent.click(within(rowOf('10.0.0.8')).getByRole('checkbox'))
    mergePorts()
    fireEvent.click(screen.getAllByRole('button', { name: 'Заменить списком' })[0])

    const sent = within(screen.getByRole('list', { name: 'в правку' })).getAllByRole('listitem')
    expect(sent.map(item => item.textContent)).toEqual(['10.0.0.8:8443', '10.0.0.8:443'])
  })

  it('«Скрыть» на строке IP скрывает адрес на всех портах', async () => {
    const settings = { excluded_targets: [], quarantine: {} }
    const save = vi.spyOn(lossApi, 'updateSettings').mockImplementation(() => respond(settings))
    await open(TWO_PORTS, settings)
    mergePorts()

    fireEvent.click(await within(rowOf('10.0.0.8')).findByRole('button', { name: 'Скрыть' }))

    await waitFor(() => expect(save).toHaveBeenCalled())
    expect(save.mock.calls[0][0].excluded_targets).toEqual([{ target: '10.0.0.8', total_only: false }])
  })
})

describe('Потери: кнопка «Нужно менять»', () => {
  const replaceOnly = () => screen.getByRole('button', { name: /^Нужно менять/ })

  afterEach(() => localStorage.clear())

  it('оставляет только адреса, которые не работают почти везде; второе нажатие возвращает остальные', async () => {
    await open()
    // Из парка везде не работает один адрес; 4 релея из 6 — ещё не «больше 70%»
    expect(replaceOnly().textContent).toContain('Нужно менять (1)')
    expect(replaceOnly().getAttribute('aria-pressed')).toBe('false')

    fireEvent.click(replaceOnly())
    expect(addresses()).toEqual(['10.0.0.3:443'])
    expect(replaceOnly().getAttribute('aria-pressed')).toBe('true')

    fireEvent.click(replaceOnly())
    expect(addresses()).toHaveLength(5)
  })

  it('список не зависит от «Не различать порты»: порт, мёртвый почти везде, держит свой IP в списке', async () => {
    const silent = (count: number) => Array<Reading>(count).fill(SILENT)
    const clean = (count: number) => Array<Reading>(count).fill(0)
    // Порт 5443 мёртв на 8 релеях из 10; порт 8443 того же IP проверяют 16 релеев, и на половине он работает
    await open([
      address('10.0.0.8:5443', 'Тубо 2', [...silent(8), ...clean(2)]),
      address('10.0.0.8:8443', 'Тубо 2', [...silent(8), ...clean(8)]),
      address('10.0.0.9:443', 'тубо', [30, 0, 0]),
    ])
    fireEvent.click(replaceOnly())
    expect(replaceOnly().textContent).toContain('Нужно менять (1)')
    expect(addresses()).toEqual(['10.0.0.8:5443'])

    fireEvent.click(screen.getByRole('checkbox', { name: 'Не различать порты' }))

    expect(replaceOnly().textContent).toContain('Нужно менять (1)')
    expect(screen.getByText('10.0.0.8').closest('tr')?.textContent).toContain(':5443, :8443')
  })

  it('менять нечего — вместо пустой таблицы об этом сказано', async () => {
    await open([address('10.0.0.4:443', 'Тубо 2', [30, 30, 30])])

    fireEvent.click(replaceOnly())

    expect(screen.queryByRole('table')).toBeNull()
    expect(screen.getByText('Адресов, которые пора менять, сейчас нет.')).toBeTruthy()
  })
})

describe('Потери: тумблер «Автообновление»', () => {
  const REFRESH_MS = 10_000
  const toggle = () => screen.getByRole('button', { name: 'Автообновление' })
  const reads = () => vi.mocked(lossApi.overview).mock.calls.length
  const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms))

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('выключенный не перечитывает страницу; включённый обратно — сразу и дальше по времени', async () => {
    await open()
    const opened = reads()
    await wait(REFRESH_MS + 100)
    expect(reads()).toBe(opened + 1)

    fireEvent.click(toggle())
    await wait(REFRESH_MS * 3)
    expect(reads()).toBe(opened + 1)

    fireEvent.click(toggle())
    expect(reads()).toBe(opened + 2)
    await wait(REFRESH_MS + 100)
    expect(reads()).toBe(opened + 3)
  })

  it('при новом заходе на страницу снова включён', async () => {
    await open()
    expect(toggle().getAttribute('aria-pressed')).toBe('true')
    fireEvent.click(toggle())
    expect(toggle().getAttribute('aria-pressed')).toBe('false')

    cleanup()
    await open()

    expect(toggle().getAttribute('aria-pressed')).toBe('true')
  })
})

describe('Потери: релей, который ведёт адрес через запасной', () => {
  const MOVED = '10.0.0.7:443'
  // Релей 10 сервер не слышит со своего выходного адреса и ведёт его через запасной
  // Пара на запасном для автоотключения отключена: панель кладёт релей и в quarantined
  const movedOn10 = (relays: LossRelay[], quarantined: number[] = [10]): LossTarget => ({
    ...address(MOVED, 'тубо', [0]), relays, worst_loss: relays[0].loss_pct, quarantined, reserve: { '10': '10.0.0.113' },
  })
  const rowOf = (text: string) => screen.getByText(text).closest('tr') as HTMLElement

  it('вместо «не отвечает» и процента — «на запасном» с адресом', async () => {
    await open([movedOn10([reading(SILENT, 9), reading(0, 0)])])
    expect(rowOf(MOVED).textContent).toContain('на запасном 10.0.0.113')
    expect(rowOf(MOVED).textContent).not.toContain('не отвечает')
    expect(rowOf(MOVED).textContent).not.toContain('отключён')

    fireEvent.click(screen.getByText(MOVED))

    expect(rowOf('релей 10').textContent).toContain('на запасном 10.0.0.113')
    expect(rowOf('релей 10').textContent).not.toMatch(/не отвечает|%/)
  })

  it('переведённый релей потерей не считается: в строке адреса — худший из остальных', async () => {
    await open([movedOn10([reading(SILENT, 9), reading(SILENT, 1), reading(0, 0)], [2, 10])])

    expect(rowOf(MOVED).textContent).toContain('не отвечает')
    expect(rowOf(MOVED).textContent).not.toContain('на запасном')
    expect(rowOf(MOVED).textContent).toContain('1 из 3')
    expect(rowOf(MOVED).textContent).toContain('отключён на 1 релее')

    fireEvent.click(screen.getByText(MOVED))

    expect(rowOf('релей 10').textContent).toContain('на запасном 10.0.0.113')
    expect(rowOf('релей 2').textContent).toContain('не отвечает')
  })
})
