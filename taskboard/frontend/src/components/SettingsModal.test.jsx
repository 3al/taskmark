// Настоящее окно настроек и клиент API; подменяется только сеть.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import SettingsModal from './SettingsModal'

let state
let enableError
let configError
let configValues
let checkError
const warning = 'Автозапуск отключён средствами Windows. Установите галочку и нажмите «Сохранить» или разрешите taskboard в Диспетчере задач → Автозагрузка приложений.'

beforeEach(() => {
  localStorage.clear()
  enableError = null
  configError = null
  checkError = ''
  configValues = { port: 8765 }
  state = { supported: true, registered: true, enabled: false, stale: false,
            disabled_by_windows: true, warning, hint: '' }
  vi.stubGlobal('fetch', vi.fn(async (url, options = {}) => {
    const path = new URL(url, 'http://test').pathname
    let body = {}
    if (path === '/api/config/autonomy') {
      const { integration_branch, autonomy_branch } = JSON.parse(options.body).updates
      const target = integration_branch || autonomy_branch
      body = { ready: !!target && !checkError, target, branches: ['dev', 'main', 'other'], current: 'main', error: checkError }
    }
    if (path === '/api/config') {
      if (options.method === 'POST') {
        if (configError) return { ok: false, json: async () => ({ detail: configError }) }
        body = { config: JSON.parse(options.body).updates }
      } else body = configValues
    }
    if (path === '/api/pipeline') body = { pipeline: [], actions: {} }
    if (path === '/api/autostart') {
      if (options.method === 'POST') {
        if (enableError) return { ok: false, json: async () => ({ detail: enableError }) }
        state = { ...state, enabled: JSON.parse(options.body).enabled,
                  disabled_by_windows: false, warning: '' }
      }
      body = state
    }
    return { ok: true, json: async () => body }
  }))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

test('системное отключение показано с объяснением и снятой галочкой', async () => {
  render(<SettingsModal onClose={() => {}} initialTab="tool" />)
  const checkbox = await screen.findByRole('checkbox', { name: 'Запускать при входе в систему' })
  expect(checkbox.checked).toBe(false)
  expect(await screen.findByText(warning)).toBeTruthy()
})

const changes = () => fetch.mock.calls.filter(([url, options]) => url === '/api/autostart'
  && options.method === 'POST')

test('условия раннего доступа видны до включения и при переключении режима', async () => {
  configValues = { ...configValues, autonomy_enabled: false, integration_branch: 'dev' }
  render(<SettingsModal onClose={() => {}} onSaved={() => {}} initialTab="agentic" />)
  const mode = await screen.findByRole('checkbox', { name: /Автономный режим/ })
  for (const checked of [false, true, false]) {
    if (mode.checked !== checked) fireEvent.click(mode)
    expect(mode.checked).toBe(checked)
    expect(screen.getByText('Ранний доступ')).toBeTruthy()
    expect(screen.getByText('Сейчас режим бесплатный. Позже он может стать платным, доска останется бесплатной.')).toBeTruthy()
  }
})

test('автономность проекта выключена до выбора и сохраняется по кнопке', async () => {
  configValues = { ...configValues, autonomy_enabled: false, integration_branch: 'dev' }
  const onClose = vi.fn()
  render(<SettingsModal onClose={onClose} onSaved={() => {}} initialTab="agentic" />)
  const mode = await screen.findByRole('checkbox', { name: /Автономный режим/ })
  expect(mode.checked).toBe(false)
  fireEvent.click(mode)
  const saved = () => fetch.mock.calls.find(([url, options]) => url === '/api/config' && options?.method === 'POST')
  expect(saved()).toBeUndefined()
  await screen.findByText('Настроена интеграционная ветка dev. Правки сначала будут попадать в нее.')
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
  expect(JSON.parse(saved()[1].body).updates.autonomy_enabled).toBe(true)
})

const approvalConfig = (automatic, other = {}) => ({
  autonomy_enabled: true, integration_branch: 'dev', harnesses: { claude: true, codex: true },
  approval_checks: [{ harness: 'claude', name: 'Claude Code', automatic: true },
                    { harness: 'codex', name: 'Codex', automatic }], ...other,
})
const waits = 'Codex будет ждать вашего разрешения на команды.'
const mayWait = 'Codex может ждать вашего разрешения на команды.'

test.each([[false, waits, 'text-amber-400'], [null, mayWait, 'text-zinc-400']])(
  'строка о разрешениях при automatic=%s ведёт в справку', async (automatic, text, tone) => {
    configValues = approvalConfig(automatic)
    const onOpenHelp = vi.fn()
    render(<SettingsModal onClose={() => {}} onOpenHelp={onOpenHelp} initialTab="agentic" />)
    const line = await screen.findByText(text)
    expect(line.className).toContain(tone)
    expect(screen.queryByText(/Claude Code (будет|может) ждать/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Как сделать автономнее' }))
    expect(onOpenHelp.mock.calls).toEqual([['autonomy#настройка-разрешений']])
  })

test('при автоматической проверке нет ни строки, ни места под неё', async () => {
  configValues = approvalConfig(true)
  render(<SettingsModal onClose={() => {}} onOpenHelp={() => {}} initialTab="agentic" />)
  const mode = await screen.findByRole('checkbox', { name: /Автономный режим/ })
  for (let i = 0; i < 2; i++) {
    expect(screen.queryByText(/вашего разрешения на команды/)).toBeNull()
    expect(screen.queryByText('Как сделать автономнее')).toBeNull()
    fireEvent.click(mode)
  }
})

test('строка о разрешениях следует за галочками до сохранения', async () => {
  configValues = approvalConfig(false)
  render(<SettingsModal onClose={() => {}} onOpenHelp={() => {}} initialTab="agentic" />)
  const line = await screen.findByText(waits)
  const link = () => screen.queryByRole('button', { name: 'Как сделать автономнее' })
  const mode = screen.getByRole('checkbox', { name: /Автономный режим/ })
  fireEvent.click(mode)
  // Место строки остаётся за ней, поэтому настройки ниже не сдвигаются
  expect(line.isConnected).toBe(true)
  expect(line.className).toContain('invisible')
  expect(link()).toBeNull()
  fireEvent.click(mode)
  expect(line.className).not.toContain('invisible')
  expect(link()).toBeTruthy()
  const codex = screen.getByRole('checkbox', { name: /^Codex/ })
  fireEvent.click(codex)
  expect(screen.queryByText(waits)).toBeNull()
  fireEvent.click(codex)
  expect(screen.getByText(waits)).toBeTruthy()
})

test('режим сохраняется при строке о разрешениях', async () => {
  configValues = approvalConfig(false, { autonomy_enabled: false })
  const onClose = vi.fn()
  render(<SettingsModal onClose={onClose} onSaved={() => {}} initialTab="agentic" />)
  fireEvent.click(await screen.findByRole('checkbox', { name: /Автономный режим/ }))
  await screen.findByText('Настроена интеграционная ветка dev. Правки сначала будут попадать в нее.')
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
  const saved = fetch.mock.calls.find(([url, options]) => url === '/api/config' && options?.method === 'POST')
  const { updates } = JSON.parse(saved[1].body)
  expect(updates.autonomy_enabled).toBe(true)
  expect(updates).not.toHaveProperty('approval_checks')
})

test('у каждой среды своя строка, в том числе у новой', async () => {
  configValues = approvalConfig(null, { harnesses: { claude: true, codex: true, next: true } })
  configValues.approval_checks.push({ harness: 'next', name: 'Новая среда', automatic: false })
  render(<SettingsModal onClose={() => {}} onOpenHelp={() => {}} initialTab="agentic" />)
  expect(await screen.findByText(mayWait)).toBeTruthy()
  expect(screen.getByText('Новая среда будет ждать вашего разрешения на команды.')).toBeTruthy()
  expect(screen.getAllByText('Как сделать автономнее')).toHaveLength(2)
})

test('команды запуска сред показаны и сохраняются вместе с настройками', async () => {
  configValues = { ...configValues, autonomy_enabled: false, integration_branch: 'dev',
                   launch_commands: { codex: 'моя обёртка', claude: 'другая' } }
  const onClose = vi.fn()
  render(<SettingsModal onClose={onClose} onSaved={() => {}} initialTab="agentic" />)
  const command = await screen.findByLabelText('Команда запуска Codex')
  expect(command.value).toBe('моя обёртка')
  const claude = screen.getByLabelText('Команда запуска Claude Code')
  expect(claude.value).toBe('другая')
  expect(screen.queryByLabelText('Команда запуска OpenCode')).toBeNull()
  fireEvent.change(command, { target: { value: 'новая команда' } })
  fireEvent.change(claude, { target: { value: 'обёртка' } })
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
  const saved = fetch.mock.calls.find(([url, options]) => url === '/api/config' && options?.method === 'POST')
  expect(JSON.parse(saved[1].body).updates.launch_commands).toEqual({ codex: 'новая команда', claude: 'обёртка' })
})

test('отказ команды запуска показан у поля и исчезает при правке', async () => {
  configValues = { ...configValues, autonomy_enabled: false, integration_branch: 'dev' }
  configError = { message: 'Команда запуска Codex: укажите полный путь.',
                  fields: { 'launch_commands.codex': 'Укажите полный путь.' } }
  render(<SettingsModal onClose={() => {}} onSaved={() => {}} initialTab="agentic" />)
  const command = await screen.findByLabelText('Команда запуска Codex')
  const place = document.getElementById('launch-error-codex')
  expect(place.textContent).toBe('')
  expect(place.className).toContain('min-h-4')
  fireEvent.change(command, { target: { value: 'мои/codex.cmd' } })
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  const error = await screen.findByText('Укажите полный путь.')
  // Строка занимает место и без ошибки, поэтому форма не сдвигается
  expect(error).toBe(place)
  expect(command.getAttribute('aria-describedby')).toBe(error.id)
  expect(error.className).toContain('text-[11px]')
  fireEvent.change(command, { target: { value: 'codex' } })
  expect(screen.queryByText('Укажите полный путь.')).toBeNull()
})

test('общая ошибка сохранения видна рядом с кнопками без прокрутки', async () => {
  configValues = { ...configValues, autonomy_enabled: false, integration_branch: 'dev' }
  configError = 'Не удалось сохранить'
  render(<SettingsModal onClose={() => {}} onSaved={() => {}} initialTab="agentic" />)
  await screen.findByLabelText('Команда запуска Codex')
  const button = screen.getByRole('button', { name: 'Сохранить' })
  fireEvent.click(button)
  const error = await screen.findByRole('alert')
  expect(error.textContent).toBe('Не удалось сохранить')
  expect(error.parentElement).toBe(button.parentElement)
})

test('после исправления ошибки ветку поручений подтверждают отдельно от выпуска', async () => {
  configValues = { autonomy_enabled: false, integration_branch: '', release_script: 'release.py' }
  checkError = 'Проверьте Git'
  render(<SettingsModal onClose={() => {}} onSaved={() => {}} initialTab="agentic" />)
  fireEvent.click(await screen.findByRole('checkbox', { name: /Автономный режим/ }))
  await screen.findByText('Проверьте Git')
  const save = screen.getByRole('button', { name: 'Сохранить' })
  expect(save.disabled).toBe(true)
  checkError = ''
  fireEvent.click(screen.getByText('Повторить проверку'))
  fireEvent.click(await screen.findByText('Использовать «main»'))
  await screen.findByText(/Правки попадут в ветку «main»/)
  fireEvent.change(screen.getByLabelText('Ветка для поручений'), { target: { value: 'other' } })
  await screen.findByText(/Правки попадут в ветку «other»/)
  fireEvent.click(save)
  await waitFor(() => {
    const saved = fetch.mock.calls.find(([url, opts]) => url === '/api/config' && opts?.method === 'POST')
    expect(JSON.parse(saved[1].body).updates).toMatchObject({
      integration_branch: '', release_script: 'release.py', autonomy_branch: 'other',
    })
  })
})

test('снятие интеграционной ветки предлагает прежнюю и ведёт к выбору поручений', async () => {
  configValues = { autonomy_enabled: true, integration_branch: 'dev' }
  render(<SettingsModal initialTab="agentic" onClose={() => {}} />)
  fireEvent.click(await screen.findByText('Изменить'))
  const release = screen.getByLabelText('Интеграционная ветка')
  expect(document.activeElement).toBe(release)
  expect(screen.getByText('Не настроена')).toBeTruthy()
  fireEvent.change(release, { target: { value: '' } })
  expect(screen.getByRole('button', { name: 'Сохранить' }).disabled).toBe(true)
  fireEvent.click(screen.getByText('Выбрать в «Агентах»'))
  const choice = screen.getByLabelText('Ветка для поручений')
  expect(document.activeElement).toBe(choice)
  fireEvent.click(await screen.findByText('Использовать «dev»'))
  await screen.findByText(/Правки попадут в ветку «dev»/)
  fireEvent.click(screen.getByRole('checkbox', { name: /Автономный режим/ }))
  expect(choice.disabled).toBe(true)
  expect(choice.isConnected).toBe(true)
})

test('явный выбор сохраняется при включении интеграционной ветки и после открытия', async () => {
  configValues = { autonomy_enabled: true, integration_branch: '' }
  const view = render(<SettingsModal initialTab="agentic" onClose={() => {}} onSaved={() => {}} />)
  await screen.findByText('Использовать «main»')
  fireEvent.change(screen.getByLabelText('Ветка для поручений'), { target: { value: 'other' } })
  await screen.findByText(/Правки попадут в ветку «other»/)
  fireEvent.click(screen.getByText('Выпуск'))
  fireEvent.change(screen.getByLabelText('Интеграционная ветка'), { target: { value: 'dev' } })
  const save = screen.getByRole('button', { name: 'Сохранить' })
  await waitFor(() => expect(save.disabled).toBe(false))
  fireEvent.click(save)
  const saved = () => fetch.mock.calls.find(([url, opts]) => url === '/api/config' && opts?.method === 'POST')
  await waitFor(() => expect(saved()).toBeTruthy())
  configValues = JSON.parse(saved()[1].body).updates
  expect(configValues).toMatchObject({ integration_branch: 'dev', autonomy_branch: 'other' })
  view.unmount()
  render(<SettingsModal initialTab="release" onClose={() => {}} />)
  await screen.findByText('Не настроена')
  fireEvent.change(screen.getByLabelText('Интеграционная ветка'), { target: { value: '' } })
  fireEvent.click(screen.getByText('Агенты'))
  await screen.findByText(/Правки попадут в ветку «other»/)
})

test('галочка остаётся черновиком и отменяется при закрытии', async () => {
  const onClose = vi.fn()
  const view = render(<SettingsModal onClose={onClose} initialTab="tool" />)
  const checkbox = await screen.findByRole('checkbox', { name: 'Запускать при входе в систему' })
  fireEvent.click(checkbox)
  expect(checkbox.checked).toBe(true)
  expect(screen.getByText(warning)).toBeTruthy()
  expect(changes()).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: 'Отмена' }))
  expect(onClose).toHaveBeenCalledOnce()
  view.unmount()
  render(<SettingsModal onClose={() => {}} initialTab="tool" />)
  expect((await screen.findByRole('checkbox', { name: 'Запускать при входе в систему' })).checked).toBe(false)
  expect(changes()).toHaveLength(0)
})

test('включение применяется только общим сохранением', async () => {
  const onClose = vi.fn()
  render(<SettingsModal onClose={onClose} onSaved={() => {}} initialTab="tool" />)
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Запускать при входе в систему' }))
  expect(changes()).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
  expect(changes()).toHaveLength(1)
  expect(JSON.parse(changes()[0][1].body).enabled).toBe(true)
  expect(screen.queryByText(warning)).toBeNull()
  expect(state.enabled).toBe(true)
})

test('отключение также ждёт общего сохранения', async () => {
  state = { ...state, enabled: true, disabled_by_windows: false, warning: '' }
  const onClose = vi.fn()
  render(<SettingsModal onClose={onClose} onSaved={() => {}} initialTab="tool" />)
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Запускать при входе в систему' }))
  expect(changes()).toHaveLength(0)
  expect(state.enabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
  expect(JSON.parse(changes()[0][1].body).enabled).toBe(false)
  expect(state.enabled).toBe(false)
})

test('отказ сохранения оставляет черновик для повторной попытки', async () => {
  enableError = 'Не удалось разрешить автозапуск: нет доступа к реестру'
  const onClose = vi.fn()
  render(<SettingsModal onClose={onClose} onSaved={() => {}} initialTab="tool" />)
  const checkbox = await screen.findByRole('checkbox', { name: 'Запускать при входе в систему' })
  fireEvent.click(checkbox)
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  expect(await screen.findByText(new RegExp(enableError))).toBeTruthy()
  expect(checkbox.checked).toBe(true)
  expect(screen.getByText(warning)).toBeTruthy()
  expect(onClose).not.toHaveBeenCalled()
  enableError = null
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
  expect(state.enabled).toBe(true)
})

test('отказ сохранения основных полей не применяет автозапуск', async () => {
  configError = 'Порт недопустим'
  render(<SettingsModal onClose={() => {}} onSaved={() => {}} initialTab="tool" />)
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Запускать при входе в систему' }))
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  expect(await screen.findByText(configError)).toBeTruthy()
  expect(changes()).toHaveLength(0)
  expect(state.enabled).toBe(false)
})

test('возврат галочки к исходному значению не меняет автозапуск', async () => {
  const onClose = vi.fn()
  render(<SettingsModal onClose={onClose} onSaved={() => {}} initialTab="tool" />)
  const checkbox = await screen.findByRole('checkbox', { name: 'Запускать при входе в систему' })
  fireEvent.click(checkbox)
  fireEvent.click(checkbox)
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
  expect(changes()).toHaveLength(0)
})

test('обновление устаревшей записи также ждёт сохранения', async () => {
  state = { ...state, enabled: true, stale: true, disabled_by_windows: false, warning: '' }
  const onClose = vi.fn()
  render(<SettingsModal onClose={onClose} onSaved={() => {}} initialTab="tool" />)
  fireEvent.click(await screen.findByRole('button', { name: 'Обновить запись' }))
  expect(changes()).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
  expect(JSON.parse(changes()[0][1].body).enabled).toBe(true)
})

test('включение из Telegram сохраняет черновик при переходе между вкладками', async () => {
  configValues.telegram = true
  const onClose = vi.fn()
  render(<SettingsModal onClose={onClose} onSaved={() => {}} initialTab="telegram" />)
  fireEvent.click(await screen.findByRole('button', { name: 'Включить автозапуск' }))
  expect(changes()).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: /Общие/ }))
  expect((await screen.findByRole('checkbox', { name: 'Запускать при входе в систему' })).checked).toBe(true)
  expect(screen.getByText(warning)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
  await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
  expect(changes()).toHaveLength(1)
})
