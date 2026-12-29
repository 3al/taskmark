import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import App from './App'
import { setTabProject } from './api'
import { applyPlace, readPlace } from './components/ExpandedView'

const project = { name: 'Демо-проект', tasks_dir: '/demo/tasks' }
const loading = 'Загрузка проектов…'
const noProject = '— проект не выбран —'
const boardLoading = 'Загрузка доски…'
const boardUnavailable = 'Доска недоступна'

const licenseText = readFileSync(join(process.cwd(), '..', '..', 'LICENSE'), 'utf-8')

const jsonResponse = (data) => ({ ok: true, json: async () => data })

function mockNetwork({
  active = null, pendingProjects = null, boardResponse = jsonResponse({ columns: [] }), version,
  dispatcherAvailable = false,
} = {}) {
  let connection
  vi.stubGlobal('EventSource', class {
    constructor() { connection = this }
    close() {}
  })
  vi.stubGlobal('fetch', vi.fn(async (url) => {
    switch (new URL(url, window.location.href).pathname) {
      case '/api/projects':
        return pendingProjects ?? jsonResponse({
          active: active?.name ?? null,
          projects: active ? [active] : [],
          dispatcher_available: dispatcherAvailable,
        })
      case '/api/health':
        return jsonResponse({
          ok: !!active,
          project: active,
          version,
          report: active ? {
            ok: true,
            degraded: [],
            warnings: [],
            features: { queue_section: true },
            harnesses: { choice: true },
          } : null,
        })
      case '/api/board':
        return boardResponse
      case '/api/dispatch/wake':
        return jsonResponse({ ok: true })
      case '/api/update/status':
        return jsonResponse({ update_available: false })
      case '/api/license':
        return { ok: true, text: async () => licenseText }
      case '/api/brainstorm':
        return jsonResponse({ items: [], results: {} })
      default:
        throw new Error(`Неожиданный запрос в тесте: ${url}`)
    }
  }))
  return (data = 'changed') => connection.onmessage({ data })
}

test('Сборка обновилась один раз на вкладку до следующей версии', async () => {
  const send = mockNetwork({ active: project })
  const meta = document.createElement('meta')
  meta.name = 'taskboard-build'
  meta.content = 'a'
  document.head.append(meta)
  try {
    await act(async () => { render(<App />) })
    const build = version => act(() => { send(JSON.stringify({ event: 'build', version })) })
    const title = 'Сборка обновилась'
    build('a')
    expect(screen.queryByText(title)).toBeNull()
    build('b')
    build('c')
    expect(screen.getAllByText(title)).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'Перезагрузить' })).toBeTruthy()
    fireEvent.click(screen.getByTitle('Закрыть'))
    await waitFor(() => expect(screen.queryByText(title)).toBeNull())
    build('c')
    expect(screen.queryByText(title)).toBeNull()
    build('d')
    expect(screen.getByText(title)).toBeTruthy()
  } finally {
    meta.remove()
  }
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  setTabProject(null)
  window.history.replaceState(null, '', window.location.pathname)
  localStorage.clear()
})

const header = () => within(screen.getByRole('banner'))
const boardArea = () => within(screen.getByRole('main'))

test.each(['поручение', 'номер в To Do'])('с доски без автономности открывается %s другого проекта с возвратом к выбору', async (source) => {
  const second = { name: 'Документация', tasks_dir: '/docs/tasks' }
  let active = project
  mockNetwork({ active })
  const fallback = fetch.getMockImplementation()
  fetch.mockImplementation(async (url, options) => {
    const request = new URL(url, window.location.href)
    if (request.pathname === '/api/dispatch/overview') {
      return jsonResponse({
        projects: [
          { name: project.name, runs: [], queue: { tasks: [] } },
          { name: second.name, runs: [{
            run_id: 7, task_id: 'TASK-007', title: 'Проверить руководство', state: 'running',
            stages: [], participants: [], events: [],
          }], queue: { total: 1, available: 1, tasks: [{ id: 'TASK-008', title: 'Добавить пример' }] } },
        ],
        workspaces: [], service: { running: true, started_at: '2026-01-02T03:04:00Z' },
        working_agents: 0,
      })
    }
    if (request.pathname === '/api/projects') {
      return jsonResponse({ active: active.name, projects: [project, second], dispatcher_available: true })
    }
    if (request.pathname === '/api/projects/activate') {
      active = second
      return jsonResponse({})
    }
    if (request.pathname === '/api/health') {
      return jsonResponse({
        project: active, report: { ok: true, degraded: [], warnings: [], features: {} },
      })
    }
    const id = source === 'поручение' ? 'TASK-007' : 'TASK-008'
    if (request.pathname === `/api/task/${id}` && request.searchParams.get('project') === second.name) {
      return jsonResponse({
        id, meta: { id, title: 'Карточка из Документации', status: source === 'поручение' ? 'development' : 'todo' },
        body: '', sections: [],
      })
    }
    return fallback(url, options)
  })

  await act(async () => { render(<App />) })
  expect(header().queryByRole('button', { name: 'Диспетчер' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Диспетчер' }))
  const panel = await screen.findByRole('dialog', { name: 'Диспетчер' })
  expect(await within(panel).findByRole('heading', { name: project.name })).toBeTruthy()
  expect(within(panel).getByRole('heading', { name: second.name })).toBeTruthy()
  expect(within(panel).getByText(/Диспетчер работает/)).toBeTruthy()
  fireEvent.click(within(panel).getByRole('button', { name: /Проверить руководство/ }))
  const queue = within(panel).getByRole('heading', { name: second.name }).closest('section').querySelector('details')
  fireEvent.click(queue.querySelector('summary'))
  fireEvent.click(within(panel).getByRole('button', {
    name: source === 'поручение' ? 'Открыть карточку' : 'Открыть TASK-008',
  }))
  expect(await screen.findByText('Карточка из Документации')).toBeTruthy()
  fireEvent.keyDown(document, { key: 'Escape' })
  expect(within(panel).getByRole('heading', { name: 'Проверить руководство' })).toBeTruthy()
  expect(queue.open).toBe(true)
})

function mockDispatcher() {
  const changed = mockNetwork({ active: project, dispatcherAvailable: true })
  const fallback = fetch.getMockImplementation()
  const run = {
    run_id: 7, task_id: 'TASK-007', title: 'Проверить руководство', state: 'running',
    session_id: 'executor-7', source_session_id: 'lead-1',
    question: 'Подтверждаете правку?', question_id: 'question-7', question_version: 12,
    can_reply: true, can_message: true,
    participants: [
      { role: 'lead', session_id: 'lead-1', state: 'working', label: 'Модель ведущего', chat_name: 'План работ' },
      { role: 'executor', session_id: 'executor-7', state: 'waiting', detail: 'Ждёт ответа по поручению' },
    ],
    stages: [
      { id: 'launch', label: 'Запуск', status: 'done' },
      { id: 'work', label: 'Работа', status: 'done' },
      { id: 'review-1', label: 'Проверка', status: 'done' },
      { id: 'revision', label: 'Доработка', status: 'interrupted' },
      { id: 'review-2', label: 'Повторная проверка', status: 'future' },
      { id: 'accepted', label: 'Принято', status: 'future' },
    ],
    events: [
      { id: 1, stage: 'launch', text: 'Поручение выдано.' },
      { id: 2, stage: 'work', text: 'Поручение возобновлено.' },
      { id: 3, stage: 'review-1', text: 'Передано на проверку.' },
      { id: 4, stage: 'revision', text: 'Ход неожиданно прервался.' },
    ],
    dialogue: [{ kind: 'question', id: 12, text: 'Подтверждаете правку?' }],
  }
  const dashboard = {
    projects: [{
      name: project.name, runs: [
        run, { ...run, run_id: 9, task_id: 'TASK-009', title: 'Другой этап работы', question: null,
          state: 'ready', display_state: 'ready', participants: [
            run.participants[0], { ...run.participants[1], session_id: 'executor-9', state: 'unknown' },
          ] },
      ],
      queue: { total: 1, available: 0, stalled: 1, mode: 'automatic', state: 'paused', tasks: [
        { id: 'TASK-008', title: 'Подготовить заметку', paused: 'Ждём согласования', stalled: true,
          blocked_by: ['TASK-005'] },
      ] },
    }],
    workspaces: [{
      project: project.name, task_id: 'TASK-006', cwd: '/repo/task-6',
      accepted_at: '2026-01-02T03:04:00Z',
      detail: 'Рабочая папка занята. Taskmark повторит очистку, когда она освободится',
    }],
    service: { running: true, started_at: '2026-01-02T03:04:00Z' },
    working_agents: 1,
  }
  let available = true
  fetch.mockImplementation(async (url, options) => {
    const request = new URL(url, window.location.href)
    if (request.pathname === '/api/dispatch/overview') return jsonResponse(structuredClone(dashboard))
    if (request.pathname === '/api/projects') {
      return jsonResponse({ active: project.name, projects: [project], dispatcher_available: available })
    }
    if (request.pathname === '/api/dispatch/TASK-007/reply') {
      return jsonResponse({ reply: {
        id: 'reply-7', text: 'Подтверждаю', state: 'queued', question_version: 12,
      } })
    }
    if (request.pathname === '/api/dispatch/TASK-007/message') {
      return jsonResponse({ message: { id: 'm8', kind: 'message', state: 'queued',
                                       text: JSON.parse(options.body).text } })
    }
    return fallback(url, options)
  })
  return { dashboard, changed, disable: () => { available = false } }
}

test.each([
  ['limit', 'Лимит исчерпан. Срок неизвестен.'],
  ['interrupted', 'Ход Codex завершился ошибкой. Соединение потеряно'],
])('причина остановки без расписания автопродолжения — %s', async (state, detail) => {
  const { dashboard } = mockDispatcher()
  Object.assign(dashboard.projects[0].runs[0], { display_state: state, detail, question: null })
  const panel = await openDispatcher()
  expect(panel.getByText(state === 'limit' ? 'Срок восстановления неизвестен.' : detail)).toBeTruthy()
  expect(panel.queryByText(/Проверка и продолжение/)).toBeNull()
  expect(panel.queryByRole('button', { name: 'Отменить автопродолжение' })).toBeNull()
})

test.each([
  [0, 'в 18:17'],
  [1, 'завтра в 18:17'],
  [4, '02.01 в 18:17, через 4 дня'],
])('ожидание лимита называет известный срок один раз (%i дней)', async (days, when) => {
  const { dashboard } = mockDispatcher()
  const run = dashboard.projects[0].runs[0]
  vi.spyOn(Date, 'now').mockReturnValue(new Date(2026, 11, 29, 16, 0).getTime())
  const until = new Date(2026, 11, 29 + days, 18, 17).getTime() / 1000
  Object.assign(run, { state: 'idle', display_state: 'limit', question: null,
    detail: 'Лимит ещё не восстановлен. Ожидаемое восстановление — 29.12.2026 18:17:00.',
    limit_until: until, last_probe: 1000, next_probe: until, recovery: { id: 414, reason: 'limit' },
    events: [{ id: 414, stage: 'revision', kind: 'recovery_limit', important: true,
      role: 'service', source: 'Диспетчер', text: 'Лимит исчерпан. Восстановление — 03:00.',
      details: 'Usage limit reached.' }] })
  const panel = await openDispatcher()
  const assignment = within(panel.getByRole('article'))
  const text = assignment.getByText(`Лимит вернётся ${when}, затем работа продолжится сама.`)
  expect(assignment.getAllByText(/18:17/)).toEqual([text])
  expect(text.nextElementSibling).toBe(assignment.getByRole('button', { name: 'Отменить автопродолжение' }))
  const details = panel.getByText('Usage limit reached.').closest('details')
  expect(details.open).toBe(false)
  fireEvent.click(panel.getByText('Подробности'))
  expect(details.open).toBe(true)
})

test('ожидание лимита с неизвестным сроком называет следующую проверку', async () => {
  const { dashboard } = mockDispatcher()
  vi.spyOn(Date, 'now').mockReturnValue(new Date(2026, 11, 29, 17, 0).getTime())
  Object.assign(dashboard.projects[0].runs[0], {
    question: null, display_state: 'limit', state: 'idle', detail: 'Лимит исчерпан. Срок неизвестен.',
    next_probe: new Date(2026, 11, 29, 17, 30).getTime() / 1000,
    recovery: { id: 33, reason: 'limit', owner: 'dispatcher' },
  })
  const panel = await openDispatcher()
  const assignment = within(panel.getByRole('article'))
  const text = assignment.getByText('Когда вернётся лимит, неизвестно. Следующая проверка в 17:30.')
  expect(assignment.getAllByText(/17:30/)).toEqual([text])
  expect(text.nextElementSibling).toBe(assignment.getByRole('button', { name: 'Отменить автопродолжение' }))
})

test('ожидание лимита можно отменить в поручении диспетчера', async () => {
  const { dashboard, changed } = mockDispatcher()
  const run = dashboard.projects[0].runs[0]
  Object.assign(run, { state: 'idle', display_state: 'limit', question: null,
    detail: 'Лимит исчерпан. Ожидаемое восстановление — 29.12.2026 18:17:00.',
    limit_until: 2000000000, next_probe: 2000000000, recovery: { id: 33, reason: 'limit', owner: 'dispatcher' } })
  const fallback = fetch.getMockImplementation()
  let sent
  fetch.mockImplementation(async (url, options) => {
    if (url.includes('/TASK-007/cancel-limit')) {
      sent = JSON.parse(options.body)
      return jsonResponse({ ok: true })
    }
    return fallback(url, options)
  })
  const panel = await openDispatcher()
  const assignment = within(panel.getByRole('article'))
  expect(assignment.getByText(/^Лимит вернётся/)).toBeTruthy()
  fireEvent.click(assignment.getByRole('button', { name: 'Отменить автопродолжение' }))
  const manual = 'Автопродолжение отменено. Попросите ведущего продолжить задачу.'
  await assignment.findByText(manual)
  expect(sent).toEqual({ run_id: 7, event_id: 33 })
  Object.assign(run, {
    detail: run.detail + ' Автопродолжение отменено.', limit_until: null, next_probe: null,
    recovery: { ...run.recovery, owner: 'human' },
  })
  await act(async () => changed())
  expect(assignment.getAllByText(manual)).toHaveLength(1)
  expect(assignment.getByText('Лимит · ждёт вас', { selector: 'header *' })).toBeTruthy()
  expect(assignment.queryByText(/18:17|Лимит вернётся|Следующая проверка/)).toBeNull()
  expect(assignment.queryByRole('button', { name: 'Отменить автопродолжение' })).toBeNull()
})

test('при ожидании сети причина и время следующей попытки в одном предложении', async () => {
  const { dashboard } = mockDispatcher()
  vi.spyOn(Date, 'now').mockReturnValue(new Date(2026, 11, 29, 17, 0).getTime())
  Object.assign(dashboard.projects[0].runs[0], {
    question: null, display_state: 'network', state: 'idle', waits: { kind: 'network' },
    detail: 'Claude Code не запустился. Ошибка прокси: 502 Bad Gateway. Следующая попытка в 17:30.',
    next_probe: new Date(2026, 11, 29, 17, 30).getTime() / 1000,
  })
  const panel = await openDispatcher()
  const assignment = within(panel.getByRole('article'))
  const text = assignment.getByText('После сбоя сети запуск повторится в 17:30.')
  expect(assignment.getAllByText(/17:30/)).toEqual([text])
  expect(assignment.queryByRole('button', { name: 'Отменить автопродолжение' })).toBeNull()
})

test('панель показывает ожидание доработки и причину неудавшегося возврата', async () => {
  const { dashboard } = mockDispatcher()
  const [first, second] = dashboard.projects[0].runs
  Object.assign(first, { state: 'returning', display_state: 'returning', question: null,
    detail: 'Доработка начнётся после TASK-009.',
    events: [{ id: 5, stage: 'review-1', kind: 'return_withdrawn', role: 'service', source: 'Диспетчер',
      text: 'Возврат отозван до начала доработки.' }] })
  first.stages = first.stages.slice(0, 3)
  Object.assign(second, { state: 'ready', display_state: 'return_failed', detail: 'Codex недоступен.' })
  const panel = await openDispatcher()
  expect(panel.getAllByText('Ожидает доработки').length).toBeGreaterThan(0)
  expect(panel.getByText('Доработка начнётся после TASK-009.')).toBeTruthy()
  expect(panel.getByText('Возврат отозван до начала доработки.')).toBeTruthy()
  fireEvent.click(panel.getByRole('button', { name: /Другой этап работы/ }))
  expect(panel.getAllByText('Доработка не началась').length).toBeGreaterThan(0)
  expect(panel.getByText('Codex недоступен.')).toBeTruthy()
})

async function openDispatcher() {
  await act(async () => { render(<App />) })
  fireEvent.click(screen.getByRole('button', { name: 'Диспетчер' }))
  const dialog = within(await screen.findByRole('dialog', { name: 'Диспетчер' }))
  await dialog.findByRole('heading', { name: project.name })
  return dialog
}

test('развёрнутый диалог диспетчера удерживает Tab и возвращает к выбранному поручению', async () => {
  mockDispatcher()
  const panel = await openDispatcher()
  fireEvent.click(panel.getByRole('radio', { name: 'Диалог' }))
  fireEvent.click(panel.getByRole('button', { name: 'Развернуть диалог' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Развёрнутый диалог' }))
  const collapse = dialog.getByRole('button', { name: 'Свернуть' })
  expect(document.activeElement).toBe(collapse)
  expect(dialog.getByText('Проверить руководство')).toBeTruthy()
  const menu = dialog.getByRole('button', { name: 'Действия с сообщением' })
  fireEvent.keyDown(collapse, { key: 'Tab', shiftKey: true })
  expect(document.activeElement).toBe(menu)
  fireEvent.keyDown(menu, { key: 'Tab' })
  expect(document.activeElement).toBe(collapse)
  fireEvent.keyDown(collapse, { key: 'Escape' })
  expect(panel.getByRole('heading', { name: 'Проверить руководство' })).toBeTruthy()
  expect(panel.getByRole('radio', { name: 'Диалог' }).checked).toBe(true)
  expect(document.activeElement).toBe(panel.getByRole('button', { name: 'Развернуть диалог' }))
  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  expect(screen.queryByRole('dialog', { name: 'Диспетчер' })).toBeNull()
})

const openRun = (dashboard) => dashboard.projects[0].runs[0]
const expandedEvents = () => within(screen.getByRole('dialog', { name: 'Развёрнутые события' }))
const expandEvents = (panel) => {
  fireEvent.click(panel.getByRole('button', { name: 'Развернуть события' }))
  return expandedEvents()
}
const pressed = (scope, name) => scope.getByRole('button', { name }).getAttribute('aria-pressed')

test('развёрнутые события фильтруются по этапам без запросов, выбор и подробности общие с обычным видом', async () => {
  const { dashboard } = mockDispatcher()
  const run = openRun(dashboard)
  run.harness = 'codex'
  run.events[0].details = 'Журнал запуска'
  run.events[2] = { ...run.events[2], report: true,
    text: '## Что изменилось\nИтог\n\n## Как проверить\nОткрыть\n\n## Технические подробности\nСборка' }
  const panel = await openDispatcher()
  const stages = within(panel.getByRole('region', { name: 'Ход поручения' }))
  fireEvent.click(panel.getByRole('button', { name: 'Все события поручения' }))
  panel.getByText('Подробности').closest('details').open = true
  expect(document.querySelector('.dispatcher-track')).toBeNull()
  const requests = fetch.mock.calls.length

  const events = expandEvents(panel)
  expect(events.getByText('TASK-007')).toBeTruthy()
  expect(events.getByText('Проверить руководство')).toBeTruthy()
  expect(events.getByText('Codex')).toBeTruthy()
  expect(events.queryByRole('heading', { name: 'История поручения' })).toBeNull()
  expect(events.getByText('Подробности').closest('details').open).toBe(true)
  events.getByText('Технические подробности').closest('details').open = true
  const track = within(events.getByRole('region', { name: 'Этапы поручения' }))
  expect(track.getAllByRole('listitem').map(item => item.textContent.replace(/[✓!]/, '')))
    .toEqual(['Запуск', 'Работа', 'Проверка', 'Доработка'])
  expect(pressed(track, 'Все события')).toBe('true')
  fireEvent.click(events.getByRole('button', { name: 'Свернуть' }))
  for (const name of ['Подробности', 'Технические подробности']) {
    expect(panel.getByText(name).closest('details').open).toBe(true)
  }

  expandEvents(panel)
  fireEvent.click(events.getByRole('button', { name: 'Работа' }))
  expect(expandedEvents().getByText('Поручение возобновлено.')).toBeTruthy()
  expect(expandedEvents().queryByText('Поручение выдано.')).toBeNull()
  expect(expandedEvents().getByRole('button', { name: 'Работа' }).title).toBe('Работа · Пройдено')
  fireEvent.click(expandedEvents().getByRole('button', { name: 'Свернуть' }))
  expect(pressed(stages, /Работа/)).toBe('true')
  expect(panel.getByRole('heading', { name: 'Работа' })).toBeTruthy()
  expect(document.querySelector('.dispatcher-track')).toBeNull()
  expect(expandEvents(panel).getByRole('button', { name: 'Работа' }).getAttribute('aria-pressed')).toBe('true')
  fireEvent.click(expandedEvents().getByRole('button', { name: 'Все события' }))
  expect(expandedEvents().getByText('Поручение выдано.')).toBeTruthy()
  expect(fetch.mock.calls).toHaveLength(requests)
})

test('в развёрнутых событиях Tab не уходит из ленты, Esc закрывает по одному слою', async () => {
  const { dashboard } = mockDispatcher()
  openRun(dashboard).stages = waitingStages(8)
  const panel = await openDispatcher()
  const events = expandEvents(panel)
  const collapse = events.getByRole('button', { name: 'Свернуть' })
  expect(document.activeElement).toBe(collapse)
  fireEvent.keyDown(collapse, { key: 'Tab', shiftKey: true })
  const last = document.activeElement
  expect(last).not.toBe(collapse)
  expect(screen.getByRole('dialog', { name: 'Развёрнутые события' }).contains(last)).toBe(true)
  fireEvent.keyDown(last, { key: 'Tab' })
  expect(document.activeElement).toBe(collapse)

  const stack = events.getByRole('button', { name: /Все этапы, скрыто 7/ })
  expect(events.getByRole('button', { name: 'Доработка' })).toBeTruthy()
  fireEvent.click(stack)
  const ring = within(screen.getByRole('dialog', { name: 'Все этапы поручения' }))
  fireEvent.click(ring.getByRole('button', { name: /Этап 3, Этап 3/ }))
  expect(screen.queryByRole('dialog', { name: 'Все этапы поручения' })).toBeNull()
  expect(stack.getAttribute('aria-pressed')).toBe('true')
  expect(stack.textContent).toContain('Этап 3')
  fireEvent.click(stack)
  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  expect(screen.queryByRole('dialog', { name: 'Все этапы поручения' })).toBeNull()
  expect(document.activeElement).toBe(stack)
  expect(expandedEvents()).toBeTruthy()
  fireEvent.keyDown(stack, { key: 'Escape' })
  expect(screen.queryByRole('dialog', { name: 'Развёрнутые события' })).toBeNull()
  expect(document.activeElement).toBe(panel.getByRole('button', { name: 'Развернуть события' }))
  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  expect(screen.queryByRole('dialog', { name: 'Диспетчер' })).toBeNull()
})

test('развёрнутые события остаются на этапе, когда поручение ушло дальше', async () => {
  const { dashboard, changed } = mockDispatcher()
  const run = openRun(dashboard)
  const panel = await openDispatcher()
  const advance = async (done, next) => {
    run.stages[done].status = 'done'
    run.stages[next].status = 'working'
    run.events = [...run.events, { id: 10 + next, stage: run.stages[next].id, text: `Событие ${run.stages[next].label}` }]
    await act(async () => changed())
  }
  expandEvents(panel)
  fireEvent.click(expandedEvents().getByRole('button', { name: 'Свернуть' }))
  await advance(3, 4)
  // Этап не выбирали, и он не менялся за время чтения: обычный вид следует за поручением
  expect(panel.getByRole('heading', { name: 'Повторная проверка' })).toBeTruthy()

  expandEvents(panel)
  await advance(4, 5)
  expect(pressed(expandedEvents(), 'Повторная проверка')).toBe('true')
  expect(expandedEvents().getByRole('button', { name: 'Принято' })).toBeTruthy()
  expect(expandedEvents().queryByText('Событие Принято')).toBeNull()
  fireEvent.click(expandedEvents().getByRole('button', { name: 'Свернуть' }))
  expect(panel.getByRole('heading', { name: 'Повторная проверка' })).toBeTruthy()
})

test('место чтения на пустой строке кода сохраняется, хотя у точки на ней нет размеров', () => {
  render(<div data-testid="scroller"><div className="dispatch-entry-text"><pre>{'один\n\nдва'}</pre></div></div>)
  const scroller = screen.getByTestId('scroller')
  const text = scroller.querySelector('pre').firstChild
  // Блок начинается на 500 выше края, пустая строка — у самого края прокрутки
  const box = (top, height) => ({ top: top - scroller.scrollTop, bottom: top + height - scroller.scrollTop, left: 0, height })
  scroller.scrollTop = 500
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function () {
    return this === scroller ? { top: 0, bottom: 100, left: 0, height: 100 } : box(0, 900)
  })
  const before = Range.prototype.getBoundingClientRect
  Range.prototype.getBoundingClientRect = function () { return this.collapsed ? { top: 0, height: 0 } : box(510, 20) }
  document.caretRangeFromPoint = () => {
    const range = document.createRange()
    range.setStart(text, 5)
    return range
  }
  try {
    const place = readPlace(scroller, null, false)
    scroller.scrollTop = 0
    applyPlace(scroller, place)
    expect(scroller.scrollTop).toBe(500)
  } finally {
    vi.restoreAllMocks()
    delete document.caretRangeFromPoint
    if (before) Range.prototype.getBoundingClientRect = before
    else delete Range.prototype.getBoundingClientRect
  }
})

test('развёрнутые события сохраняют середину и показывают новую запись с начала, если лента прокручена до конца', async () => {
  const { dashboard, changed } = mockDispatcher()
  const run = openRun(dashboard)
  const add = async (text) => {
    run.events = [...run.events, { id: run.events.length + 1, stage: 'revision', text }]
    await act(async () => changed())
  }
  // Каждая запись высотой 400, видимая часть обычной ленты 100, развёрнутой 300
  const height = 400
  vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockImplementation(function () { return this.children.length * height })
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockImplementation(function () {
    return this.closest('.dispatch-expanded') ? 300 : 100
  })
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function () {
    const row = this.closest('.dispatcher-events > li')
    const top = row ? [...row.parentElement.children].indexOf(row) * height - row.parentElement.scrollTop : 0
    return { top, bottom: top + height, left: 0, width: 0, height }
  })
  try {
    const panel = await openDispatcher()
    fireEvent.click(panel.getByRole('button', { name: 'Все события поручения' }))
    const list = panel.getByText('Поручение выдано.').closest('ol')
    let position = 0
    Object.defineProperty(list, 'scrollTop', {
      get: () => position,
      set: (value) => { position = Math.max(0, Math.min(value, list.scrollHeight - list.clientHeight)) },
    })
    list.scrollTop = 550
    expandEvents(panel)
    expect(list.isConnected).toBe(true)
    expect(list.scrollTop).toBe(550)
    await add('Первая новая')
    expect(list.scrollTop).toBe(550)
    list.scrollTop = 5000
    expect(list.scrollTop).toBe(1700)
    await add('Вторая новая')
    // Начало пятой по счёту новой записи — 5 × 400
    expect(list.scrollTop).toBe(2000)
    list.scrollTop = 550
    fireEvent.click(expandedEvents().getByRole('button', { name: 'Свернуть' }))
    expect(list.scrollTop).toBe(550)
  } finally {
    vi.restoreAllMocks()
  }
})

test('«Ждёт ответа» приходит в развёрнутые события и ведёт к полю ответа, этап сохраняется', async () => {
  const { dashboard, changed } = mockDispatcher()
  const run = openRun(dashboard)
  Object.assign(run, { stages: waitingStages(8), question: null, display_state: 'running',
    events: [{ id: 1, stage: 's2', text: 'Запись третьего этапа' }, { id: 2, stage: 'now', text: 'Запись доработки' }] })
  const panel = await openDispatcher()
  const pick = () => {
    fireEvent.click(expandedEvents().getByRole('button', { name: /Все этапы/ }))
    return within(screen.getByRole('dialog', { name: 'Все этапы поручения' }))
  }
  expandEvents(panel)
  fireEvent.click(pick().getByRole('button', { name: /Этап 3, Этап 3/ }))
  expect(expandedEvents().queryByRole('button', { name: 'Ждёт ответа' })).toBeNull()
  Object.assign(run, { question: 'Подтверждаете правку?', display_state: 'question' })
  await act(async () => changed())
  expect(expandedEvents().getByText('Запись третьего этапа')).toBeTruthy()
  const answers = [
    () => expandedEvents().getByRole('button', { name: 'Ждёт ответа' }),
    () => {
      const ring = pick()
      // Центр кольца показывает этап под фокусом
      act(() => ring.getByRole('button', { name: /Этап 9, Доработка/ }).focus())
      return ring.getByRole('button', { name: 'Ждёт ответа' })
    },
  ]
  for (const answer of answers) {
    fireEvent.click(answer())
    expect(screen.queryByRole('dialog', { name: /^Развёрнут/ })).toBeNull()
    expect(document.activeElement).toBe(panel.getByRole('textbox', { name: 'Сообщение исполнителю' }))
    fireEvent.click(panel.getByRole('radio', { name: 'События' }))
    expect(panel.getByRole('heading', { name: 'Этап 3' })).toBeTruthy()
    expect(panel.getByText('Запись третьего этапа')).toBeTruthy()
    expandEvents(panel)
  }
})

test('новый запуск и уход поручения из списка открывают обычный вид событий', async () => {
  const { dashboard, changed } = mockDispatcher()
  const panel = await openDispatcher()
  expandEvents(panel)
  openRun(dashboard).run_id = 82
  await act(async () => changed())
  expect(screen.queryByRole('dialog', { name: 'Развёрнутые события' })).toBeNull()
  expect(panel.getByRole('button', { name: 'Развернуть события' })).toBeTruthy()
  expect(panel.getByRole('button', { name: /Проверить руководство/ }).getAttribute('aria-pressed')).toBe('true')
  expandEvents(panel)
  dashboard.projects[0].runs.shift()
  await act(async () => changed())
  expect(screen.queryByRole('dialog', { name: 'Развёрнутые события' })).toBeNull()
  expect(panel.getByRole('button', { name: /Другой этап работы/ }).getAttribute('aria-pressed')).toBe('true')
})

test('новый запуск в диспетчере открывается без разворачивания и прежнего черновика', async () => {
  const { dashboard, changed } = mockDispatcher()
  const panel = await openDispatcher()
  fireEvent.click(panel.getByRole('radio', { name: 'Диалог' }))
  fireEvent.click(panel.getByRole('button', { name: 'Развернуть диалог' }))
  const expanded = within(screen.getByRole('dialog', { name: 'Развёрнутый диалог' }))
  fireEvent.change(expanded.getByRole('textbox'), { target: { value: 'Прежний черновик' } })
  Object.assign(dashboard.projects[0].runs[0], { run_id: 82, question: null })
  await act(async () => changed())
  expect(screen.queryByRole('dialog', { name: 'Развёрнутый диалог' })).toBeNull()
  fireEvent.click(panel.getByRole('radio', { name: 'Диалог' }))
  expect(panel.getByRole('button', { name: 'Развернуть диалог' })).toBeTruthy()
  expect(panel.getByRole('textbox').value).toBe('')
})

test('возврат на доску запрашивает сверку текущего проекта', async () => {
  mockNetwork({ active: project, dispatcherAvailable: true })
  await act(async () => { render(<App />) })
  fireEvent.focus(window)
  const [url, options] = fetch.mock.calls.find(([url]) => url.startsWith('/api/dispatch/wake'))
  expect(new URL(url, location.href).searchParams.get('project')).toBe(project.name)
  expect(options.method).toBe('POST')
})

test('смена ведущего разделяет проходы и поручения и подтверждает только выбранное', async () => {
  const { dashboard } = mockDispatcher()
  const items = [
    { key: 'q13', source: 'lead-1', queue: 13, runs: [{ task: 'TASK-007', id: 7 }] },
    { key: 'r9', runs: [{ task: 'TASK-009', id: 9 }], source: 'lead-1', task: 'TASK-009' },
    { key: 'r4', source: 'other', task: 'TASK-004' },
  ]
  dashboard.projects[0].transfer = { items, history: [] }
  const panel = await openDispatcher()
  expect(panel.queryByText('Принять управление')).toBeNull()
  fireEvent.click(panel.getByText('По ведущим'))
  const change = panel.getByRole('button', { name: 'Сменить ведущего · План работ' })
  fireEvent.focus(change)
  expect(screen.getByRole('tooltip').textContent).toBe('Сменить ведущего для выбранных поручений и проходов')
  fireEvent.click(change)
  const dialog = within(screen.getByRole('dialog', { name: 'Сменить ведущего' }))
  expect(dialog.getByText('CODEX_THREAD_ID')).toBeTruthy()
  expect(dialog.getAllByRole('checkbox')).toHaveLength(2)
  expect(dialog.getByText(/TASK-007/)).toBeTruthy()
  expect(dialog.queryByText(/TASK-004/)).toBeNull()
  fireEvent.change(dialog.getByLabelText('ID нового чата'), { target: { value: 'new' } })
  fireEvent.click(dialog.getByRole('checkbox', { name: /Проход №13/ }))
  fireEvent.click(dialog.getByRole('checkbox', { name: /TASK-009/ }))
  const named = (item, text) => ({ ...item, runs: item.runs.map(run => ({ ...run, executor: { text } })) })
  const preview = { token: 'token', target: 'new', items: [
    named(items[0], 'Работу продолжит прежний исполнитель Codex.'),
    named(items[1], 'Если вернёте на доработку, её сделает новый исполнитель Claude Code.'),
  ] }
  fetch.mockResolvedValueOnce(jsonResponse(preview))
  fireEvent.click(dialog.getByText('Предпросмотр'))
  expect(await dialog.findByText('Новый ведущий')).toBeTruthy()
  expect(JSON.parse(fetch.mock.calls.find(([url]) => url.includes('/dispatch/transfer'))[1].body).confirm).toBe('')
  expect(dialog.getAllByText('План работ')).toHaveLength(1)
  expect(dialog.getByText('TASK-007: Работу продолжит прежний исполнитель Codex.')).toBeTruthy()
  expect(dialog.getByText('Если вернёте на доработку, её сделает новый исполнитель Claude Code.')).toBeTruthy()
  fetch.mockResolvedValueOnce(jsonResponse({ ...preview, transferred: true }))
  fireEvent.click(dialog.getByRole('button', { name: 'Сменить ведущего' }))
  expect(await screen.findByText('Управление передано')).toBeTruthy()
  expect(JSON.parse(fetch.mock.calls.find(([, opts]) => opts?.body?.includes('"confirm":"token"'))[1].body).items).toEqual(['q13', 'r9'])
})

test('для чата Claude Code окно смены ведущего даёт фразу вместо поля ID', async () => {
  const { dashboard } = mockDispatcher()
  const writeText = vi.fn().mockResolvedValue()
  vi.stubGlobal('navigator', Object.assign(Object.create(navigator), { clipboard: { writeText } }))
  dashboard.projects[0].transfer = { items: [
    { key: 'q13', source: 'lead-1', queue: 13, runs: [] },
    { key: 'r7', task: 'TASK-007', source: 'lead-1' }] }
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  fireEvent.click(panel.getByRole('button', { name: /Сменить ведущего/ }))
  const dialog = within(screen.getByRole('dialog', { name: 'Сменить ведущего' }))
  const harness = dialog.getByLabelText('Где открыт новый чат')
  expect(dialog.getByLabelText('ID нового чата')).toBeTruthy()
  fireEvent.change(harness, { target: { value: 'claude' } })
  expect(dialog.queryByLabelText('ID нового чата')).toBeNull()
  expect(dialog.queryByText('Предпросмотр')).toBeNull()
  expect(dialog.queryByText(/Прими управление/)).toBeNull()
  for (const box of dialog.getAllByRole('checkbox')) fireEvent.click(box)
  fireEvent.click(dialog.getByRole('button', { name: 'Скопировать фразу' }))
  expect(await dialog.findByText('Скопировано')).toBeTruthy()
  expect(writeText).toHaveBeenCalledWith('Прими управление: проход №13, TASK-007')
  fireEvent.change(harness, { target: { value: 'codex' } })
  expect(dialog.getByLabelText('ID нового чата')).toBeTruthy()
  expect(fetch.mock.calls.some(([url]) => url.includes('/dispatch/transfer'))).toBe(false)
})

test('полный ID ведущего появляется в подсказке и закрывается независимо от окна', async () => {
  const { dashboard } = mockDispatcher()
  const source = '01234567-89ab-cdef-0123-456789abcdef'
  const p = dashboard.projects[0]
  p.runs[0].participants[0].session_id = source
  p.transfer = { items: [{ key: 'r7', task: 'TASK-007', source }] }
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  fireEvent.click(panel.getByRole('button', { name: /Сменить ведущего/ }))
  const dialog = within(screen.getByRole('dialog', { name: 'Сменить ведущего' }))
  const chat = dialog.getByText('План работ')
  expect(dialog.queryByText(source)).toBeNull()
  fireEvent.mouseEnter(chat)
  expect(dialog.getByRole('tooltip').textContent).toBe(source)
  fireEvent.mouseLeave(chat)
  fireEvent.focus(chat)
  expect(chat.getAttribute('aria-describedby')).toBe(dialog.getByRole('tooltip').id)
  fireEvent.keyDown(chat, { key: 'Escape' })
  expect(dialog.queryByRole('tooltip')).toBeNull()
  expect(dialog.getByLabelText('ID нового чата')).toBeTruthy()
})

test('ошибка адреса связана с полем, общая ошибка остаётся у действий до исправления', async () => {
  const { dashboard } = mockDispatcher()
  const items = [{ key: 'r7', task: 'TASK-007', source: 'lead-1' }]
  dashboard.projects[0].transfer = { items }
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  fireEvent.click(panel.getByRole('button', { name: /Сменить ведущего/ }))
  const dialog = within(screen.getByRole('dialog', { name: 'Сменить ведущего' }))
  const input = dialog.getByLabelText('ID нового чата')
  const box = dialog.getByRole('checkbox')
  fireEvent.click(box)
  fireEvent.change(input, { target: { value: 'bad' } })
  fetch.mockResolvedValueOnce({ ok: false, json: async () => ({ detail: { code: 'transfer_target', message: 'Проверьте ID' } }) })
  fireEvent.click(dialog.getByText('Предпросмотр'))
  const alert = await dialog.findByRole('alert')
  expect(input.getAttribute('aria-invalid')).toBe('true')
  expect(input.getAttribute('aria-describedby')).toBe(alert.id)
  fireEvent.change(input, { target: { value: 'new' } })
  expect(dialog.queryByRole('alert')).toBeNull()
  expect(box.checked).toBe(true)
  fetch.mockResolvedValueOnce(jsonResponse({ items, token: 'token', target: 'new' }))
  fireEvent.click(dialog.getByText('Предпросмотр'))
  const confirm = await dialog.findByRole('button', { name: 'Сменить ведущего' })
  fetch.mockRejectedValueOnce(new Error('Ошибка передачи'))
  fireEvent.click(confirm)
  expect((await dialog.findByRole('alert')).closest('footer')).toBe(confirm.closest('footer'))
  expect(dialog.getByText('Новый ведущий')).toBeTruthy()
  fireEvent.click(dialog.getByText('Назад'))
  expect(dialog.queryByRole('alert')).toBeNull()
  expect(dialog.getByRole('checkbox').checked).toBe(true)
})

test('полный состав прохода раскрывается без выбора отдельных задач', async () => {
  const { dashboard } = mockDispatcher()
  const p = dashboard.projects[0]
  p.transfer = { items: [{ key: 'q13', source: 'lead-1', queue: 13, runs: [{ task: 'TASK-007', id: 7 }] }] }
  p.queue.lead = 'lead-1'
  p.queue.composition = {
    id: 13, all_tasks: false, started: 2, counts: { accepted: 1, open: 1, waiting: 13 },
    members: Array.from({ length: 15 }, (_, i) => ({
      id: 'TASK-' + (100 + i), title: 'Проверка', detail: i === 2 ? 'Ждёт TASK-391' : 'Ожидает запуска',
    })),
  }
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  const group = panel.getByText('План работ', { selector: 'summary strong' }).closest('details')
  expect(within(within(group).getByRole('region', { name: 'Проход №13' })).getByText('Принято 1 из 15')).toBeTruthy()
  expect(panel.getAllByText('План работ', { selector: 'summary strong' })).toHaveLength(1)
  fireEvent.click(panel.getByRole('button', { name: /Сменить ведущего/ }))
  const dialog = within(screen.getByRole('dialog', { name: 'Сменить ведущего' }))
  expect(dialog.getByText(/Смена ведущего потребует подтверждения/)).toBeTruthy()
  expect(dialog.getByText(/нет поручений вне прохода/)).toBeTruthy()
  expect(dialog.getByText(/Принято: 1/)).toBeTruthy()
  expect(dialog.getByText(/Открыто: 1/)).toBeTruthy()
  expect(dialog.getByText(/Ожидают: 13/)).toBeTruthy()
  fireEvent.click(dialog.getByText(/Состав прохода/))
  expect(dialog.getAllByRole('listitem')).toHaveLength(15)
  expect(dialog.getByText('Ждёт TASK-391')).toBeTruthy()
  expect(dialog.getAllByRole('checkbox')).toHaveLength(1)
  expect(dialog.getByRole('checkbox').checked).toBe(false)
})

test('проход без поручений доступен в обычной группе ведущего', async () => {
  const { dashboard } = mockDispatcher()
  const p = dashboard.projects[0]
  p.runs = []
  p.transfer = { items: [{ key: 'q13', source: 'lead-1', queue: 13, runs: [] }] }
  Object.assign(p.queue, { mode: 'confirm', state: 'confirming', candidate: 'TASK-383', lead: 'lead-1',
    composition: { id: 13, all_tasks: false, started: 0, counts: { accepted: 0, waiting: 1 },
      members: [{ id: 'TASK-383', detail: 'Ждёт подтверждения' }] } })
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  expect(panel.queryByText('Другие передачи')).toBeNull()
  expect(within(panel.getByRole('region', { name: 'Проход №13' })).getByText(/Следующая TASK-383/)).toBeTruthy()
  fireEvent.click(panel.getByText('Нет поручений'))
  expect(await panel.findByText('Проход №13 · принято 0 из 1 · Ожидает подтверждения TASK-383')).toBeTruthy()
  fireEvent.click(panel.getByRole('button', { name: /Сменить ведущего/ }))
  expect(screen.getByRole('dialog', { name: 'Сменить ведущего' })).toBeTruthy()
})

test('живая очередь показывает запуски и лимит без итогового количества задач', async () => {
  const { dashboard } = mockDispatcher()
  const p = dashboard.projects[0]
  p.transfer = { items: [{ key: 'q13', source: 'lead-1', queue: 13, runs: [] }] }
  p.queue.composition = { id: 13, all_tasks: true, started: 2, max_tasks: 4, counts: { open: 0 }, members: [] }
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  fireEvent.click(panel.getByRole('button', { name: /Сменить ведущего/ }))
  const dialog = within(screen.getByRole('dialog', { name: 'Сменить ведущего' }))
  expect(dialog.getByText('Вся живая очередь')).toBeTruthy()
  expect(dialog.getByText('Запусков: 2')).toBeTruthy()
  expect(dialog.getByText('Лимит запусков: 4')).toBeTruthy()
  expect(dialog.getByText('Сейчас нет открытых поручений')).toBeTruthy()
  expect(dialog.queryByText(/Разрешено задач/)).toBeNull()
})

test('большой выбор поручений доступен в группе ведущего и без подсказки чужой среды', async () => {
  const { dashboard } = mockDispatcher()
  dashboard.projects[0].transfer = { items: Array.from({ length: 60 }, (_, i) =>
    ({ key: 'r' + i, task: 'TASK-' + (100 + i), source: 'lead-1' })), history: [] }
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  expect(panel.queryByText('Другие передачи')).toBeNull()
  fireEvent.click(panel.getByRole('button', { name: 'Сменить ведущего · План работ' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Сменить ведущего' }))
  fireEvent.change(dialog.getByLabelText('Где открыт новый чат'), { target: { value: 'claude' } })
  expect(dialog.queryByText('CODEX_THREAD_ID')).toBeNull()
  expect(dialog.getAllByRole('checkbox')).toHaveLength(60)
  fireEvent.click(dialog.getByRole('checkbox', { name: /TASK-159/ }))
  fireEvent.click(dialog.getByText('Закрыть'))
  expect(screen.queryByRole('dialog', { name: 'Сменить ведущего' })).toBeNull()
  expect(fetch.mock.calls.some(([url]) => url.includes('/dispatch/transfer'))).toBe(false)
})

test('смена проекта сбрасывает выбор, самостоятельные поручения выбираются независимо', async () => {
  const { dashboard } = mockDispatcher()
  const first = dashboard.projects[0]
  first.transfer = { items: [{ key: 'r7', task: 'TASK-007', source: 'lead-1' }] }
  dashboard.projects.push({ ...first, name: 'Другой', tasks_dir: '/second/tasks', runs: [],
    transfer: { items: [
      { key: 'r31', task: 'TASK-031', source: 'lead-1' },
      { key: 'r32', task: 'TASK-032', source: 'lead-1' },
    ] } })
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  fireEvent.click(panel.getByRole('button', { name: 'Сменить ведущего · План работ' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Сменить ведущего' }))
  fireEvent.click(dialog.getByRole('checkbox'))
  fireEvent.change(dialog.getByLabelText('Проект'), { target: { value: '1' } })
  expect(dialog.queryByText(/TASK-007/)).toBeNull()
  fireEvent.change(dialog.getByLabelText('ID нового чата'), { target: { value: 'new' } })
  expect(dialog.getByText('Предпросмотр').disabled).toBe(true)
  fireEvent.click(dialog.getByRole('checkbox', { name: /TASK-032/ }))
  fetch.mockResolvedValueOnce(jsonResponse({ items: [{ key: 'r32', source: 'changed' }] }))
  fireEvent.click(dialog.getByText('Предпросмотр'))
  expect((await dialog.findByRole('alert')).textContent).toContain('Состав изменился')
  const call = fetch.mock.calls.find(([url]) => url.includes('/dispatch/transfer'))
  expect(JSON.parse(call[1].body)).toMatchObject({ tasks_dir: '/second/tasks', items: ['r32'] })
})

test('диспетчер обновляет живую очередь и объединяет поручения одного ведущего', async () => {
  const { dashboard, changed } = mockDispatcher()
  const dialog = await openDispatcher()
  fireEvent.click(dialog.getByText('To Do'))
  expect(dialog.getByText('1 задача')).toBeTruthy()
  expect(dialog.getByText('Доступно 0 · стоят 1')).toBeTruthy()
  expect(dialog.queryByText('Ждём согласования')).toBeNull()
  const pause = dialog.getByRole('button', { name: 'Пауза' })
  expect(pause.querySelector('svg[aria-hidden="true"]')).toBeTruthy()
  expect(dialog.getByRole('button', { name: 'Блокировка' }).textContent).toBe('⛔')
  fireEvent.focus(pause)
  expect(screen.getByRole('tooltip').textContent).toContain('Ждём согласования')
  fireEvent.blur(pause)
  expect(dialog.getByText('Запуск приостановлен')).toBeTruthy()
  expect(dialog.getByText('Режим: автоматическая очередь')).toBeTruthy()
  fireEvent.click(dialog.getByRole('button', { name: 'По ведущим' }))
  expect(dialog.getByText('План работ')).toBeTruthy()
  expect(dialog.queryByText(/2 исполнителя/)).toBeNull()
  expect(dialog.getByText('1 готово к проверке')).toBeTruthy()
  expect(dialog.queryByText(/Неизвестно 1/)).toBeNull()
  expect(dialog.getByRole('button', { name: /Другой этап работы/ })).toBeTruthy()
  expect(dialog.getByText('1 агент работает')).toBeTruthy()
  expect(dialog.getByText('Модель ведущего')).toBeTruthy()

  dashboard.projects[0].queue = {
    total: 2, stalled: 0, available: 2, state: 'idle',
    tasks: [
      { id: 'TASK-010', title: 'Следующая задача' },
      { id: 'TASK-008', title: 'Подготовить заметку' },
    ],
  }
  dashboard.working_agents = 0
  await act(async () => changed())
  await dialog.findByText('0 агентов работают')
  const summary = (await dialog.findByText('2 задачи')).closest('summary')
  if (!summary.parentElement.open) fireEvent.click(summary)
  expect(dialog.getByText('Режим: отдельные поручения')).toBeTruthy()
  expect(dialog.queryByText('Запуск приостановлен')).toBeNull()
  const items = within(summary.parentElement).getAllByRole('listitem')
  expect(items.map(item => within(item).getByRole('button').textContent)).toEqual(['010', '008'])
  expect(within(items[0]).getByText('Следующая задача')).toBeTruthy()
  expect(within(items[1]).getByText('Подготовить заметку')).toBeTruthy()

  dashboard.projects[0].queue.state = 'active'
  dashboard.projects[0].queue.mode = 'automatic'
  dashboard.projects[0].runs[0].participants[0].chat_name = null
  await act(async () => changed())
  expect(await dialog.findByText('Режим: автоматическая очередь')).toBeTruthy()
  expect(dialog.getByText('Ведущий · lead-1')).toBeTruthy()
})

function mockPass(queue = {}, composition = {}) {
  const network = mockDispatcher()
  const p = network.dashboard.projects[0]
  p.queue = {
    total: 4, available: 3, stalled: 1, mode: 'automatic', state: 'active', request: 'Разбери пять задач',
    occupant: null, candidate: null,
    tasks: [
      { id: 'TASK-020', title: 'Чужая первая' },
      { id: 'TASK-012', title: 'Своя первая', stalled: true, blocked_by: ['TASK-005'] },
      { id: 'TASK-021', title: 'Чужая между' },
      { id: 'TASK-011', title: 'Своя вторая' },
    ],
    composition: {
      id: 20, all_tasks: false, started: 2, max_tasks: null, counts: { accepted: 1, open: 1, waiting: 2, other: 1 },
      members: [
        { id: 'TASK-012', title: 'Своя первая', state: 'waiting', detail: 'Ждёт TASK-005' },
        { id: 'TASK-011', title: 'Своя вторая', state: 'waiting', detail: 'Ожидает запуска' },
        { id: 'TASK-007', title: 'Проверить руководство', state: 'open', detail: 'В работе' },
        { id: 'TASK-003', title: 'Готовая', state: 'accepted', detail: 'Принята' },
        { id: 'TASK-004', title: 'Лишняя', state: 'other', detail: 'Cancelled' },
      ],
      ...composition,
    },
    ...queue,
  }
  return { ...network, p }
}
const todoOf = panel => within(panel.getByText('To Do', { selector: 'summary' }).closest('details'))
const numbers = scope => scope.getAllByRole('button', { name: /^Открыть TASK/ }).map(item => item.textContent)

test('среда прохода на одну задачу указана у ведущего', async () => {
  mockPass({ mode: 'once', executor_label: 'Codex' })
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  expect(panel.getByText(/Проход №20 .*Исполнитель — Codex/)).toBeTruthy()
})

test('среда прохода видна один раз в заголовке', async () => {
  mockPass({ executor_label: 'Claude Code' })
  const panel = await openDispatcher()
  const pass = panel.getByRole('region', { name: 'Проход №20' })
  expect(pass.contains(panel.getByText('Исполнитель — Claude Code'))).toBe(true)
})

test('проход держит взятые задачи внутри, остальные поручения стоят отдельно', async () => {
  const { p, changed } = mockPass()
  const panel = await openDispatcher()
  const pass = within(panel.getByRole('region', { name: 'Проход №20' }))
  expect(pass.getByText('автоматический')).toBeTruthy()
  expect(pass.queryByText(/Исполнитель —/)).toBeNull()
  expect(pass.getByText('Принято 1 из 5')).toBeTruthy()
  expect(panel.queryByText(/Активен/)).toBeNull()
  expect(pass.getByRole('button', { name: /Проверить руководство/ })).toBeTruthy()
  expect(pass.queryByRole('button', { name: /Другой этап работы/ })).toBeNull()
  const heading = panel.getByRole('heading', { name: 'Отдельные поручения' })
  expect(heading.nextElementSibling.textContent).toContain('TASK-009')
  const info = pass.getByRole('button', { name: 'О проходе' })
  fireEvent.focus(info)
  expect(screen.getByRole('tooltip').textContent).toContain('Разбери пять задач')
  fireEvent.blur(info)

  const accepted = pass.getByText('✓ Принятые: 1')
  expect(accepted.closest('details').open).toBe(false)
  expect(within(accepted.closest('details')).getByRole('button', { name: 'Открыть TASK-003' })).toBeTruthy()
  expect(within(pass.getByText('Вне To Do: 1').closest('details')).getByText('Cancelled')).toBeTruthy()

  p.queue = { total: 1, available: 1, stalled: 0, state: 'idle', tasks: [{ id: 'TASK-020', title: 'Чужая первая' }] }
  await act(async () => changed())
  expect(await panel.findByText('Режим: отдельные поручения')).toBeTruthy()
  expect(panel.queryByText(/Проход №20|Отдельные поручения|Только задачи прохода/)).toBeNull()
  expect(numbers(todoOf(panel))).toEqual(['020'])
})

test('во время лимита проход называет, что и когда продолжится', async () => {
  const until = new Date()
  until.setHours(23, 59, 0, 0)
  const pause = { until: until.getTime() / 1000, known: true, task_id: 'TASK-007', more: true }
  const { p, changed } = mockPass({ pause })
  Object.assign(p.runs[0], { state: 'idle', display_state: 'limit', question: null })
  const panel = await openDispatcher()
  const pass = within(panel.getByRole('region', { name: 'Проход №20' }))
  const shows = async (change, text) => {
    p.queue.pause = { ...pause, ...change }
    await act(async () => changed())
    expect(await pass.findByText(text)).toBeTruthy()
  }
  await shows({}, 'В 23:59 продолжится TASK-007, затем новые задачи')
  await shows({ more: false }, 'В 23:59 продолжится TASK-007')
  await shows({ known: false }, 'В 23:59 попробуем продолжить TASK-007, затем новые задачи')
  await shows({ task_id: null }, 'В 23:59 начнутся новые задачи')
  await shows({ until: new Date(2100, 0, 2, 3, 4).getTime() / 1000 }, '02.01 в 03:04 продолжится TASK-007, затем новые задачи')

  p.queue.pause = null
  Object.assign(p.runs[0], { display_state: 'place', waits: { kind: 'place', task_id: 'TASK-009' } })
  await act(async () => changed())
  expect(await pass.findByText('Ждёт TASK-009')).toBeTruthy()
  expect(pass.queryByText('Лимит исчерпан')).toBeNull()

  Object.assign(p.runs[0], { display_state: 'network', waits: { kind: 'network' } })
  await act(async () => changed())
  expect(await pass.findByText('Ждёт сети')).toBeTruthy()
})

test('деления полосы называют состояние задачи при наведении и с клавиатуры', async () => {
  const { p } = mockPass()
  p.queue.composition.members[2].id = 'TASK-009'
  p.queue.composition.members.push({ id: 'TASK-007', title: 'Проверить руководство', state: 'open', run_id: 7 })
  Object.assign(p.runs[0], { state: 'idle', display_state: 'limit', question: null })
  const panel = await openDispatcher()
  const bar = within(panel.getByRole('group', { name: 'Состояния задач прохода' }))
  const steps = bar.getAllByRole('button')
  expect(steps.map(step => step.getAttribute('aria-label'))).toEqual([
    'TASK-003: Принята', 'TASK-009: Готово к проверке', 'TASK-007: Лимит исчерпан',
    'TASK-012: Не взята', 'TASK-011: Не взята', 'TASK-004: Cancelled',
  ])
  fireEvent.pointerEnter(steps[1], mouse)
  expect(hintText()).toBe('TASK-009 · Готово к проверке')
  fireEvent.pointerLeave(steps[1], mouse)
  act(() => steps[2].focus())
  expect(hintText()).toBe('TASK-007 · Лимит исчерпан')
})

test('проход и диспетчер показывают состояние отправленного ответа, а остановки требуют внимания', async () => {
  const { p, changed } = mockPass({ lead: 'lead-1' })
  const run = p.runs[0]
  Object.assign(run, { harness: 'codex', display_state: 'reply_pending', reply_delivery: 'pending', can_reply: false })
  const reply = { kind: 'reply', id: 'answer-7', question_version: 12, text: 'Правку подтверждаю', state: 'verifying' }
  run.dialogue = [...run.dialogue, reply]
  const panel = await openDispatcher()
  fireEvent.click(panel.getByRole('button', { name: /Проверить руководство/ }))
  fireEvent.click(panel.getByRole('radio', { name: 'Диалог' }))
  fireEvent.click(panel.getByText('По ведущим'))
  const bar = within(panel.getByRole('group', { name: 'Состояния задач прохода' }))
  const asks = () => panel.queryByRole('button', { name: 'Нужен ваш ответ' })
  expect(panel.getAllByText('Ответ ожидает доставки')).toHaveLength(1)
  expect(panel.queryByText('сверяем доставку')).toBeNull()
  expect(panel.queryByRole('img', { name: 'Доставлено' })).toBeNull()
  expect(bar.getByRole('button', { name: 'TASK-007: Ответ ожидает доставки' })).toBeTruthy()
  expect(panel.queryByText(/1 вопрос/)).toBeNull()
  expect(asks()).toBeNull()

  Object.assign(run, { display_state: 'running', reply_delivery: 'delivered' })
  reply.state = 'delivered'
  await act(async () => changed())
  expect(await panel.findByText('Ответ передан')).toBeTruthy()
  const answer = within(panel.getByText('Правку подтверждаю').closest('.thread-entry'))
  expect(answer.getByRole('img', { name: 'Доставлено' })).toBeTruthy()
  expect(bar.getByRole('button', { name: 'TASK-007: Ответ передан' })).toBeTruthy()
  expect(asks()).toBeNull()

  Object.assign(run, { display_state: 'interrupted', reply_delivery: 'delivered', reply_interrupted: true, detail: 'Связь прервалась.' })
  await act(async () => changed())
  expect(await bar.findByRole('button', { name: 'TASK-007: Ход прервался · Ответ передан' })).toBeTruthy()
  expect(panel.getByText(/1 остановка/)).toBeTruthy()
  expect(asks()).toBeNull()
  fireEvent.click(panel.getByRole('button', { name: /Другой этап работы/ }))
  expect(panel.getByText('Ход прервался · Ответ передан', { selector: '.dispatcher-badge' }).dataset.tone).toBe('red')
  fireEvent.click(panel.getByRole('button', { name: /Проверить руководство/ }))

  Object.assign(run, { display_state: 'reply_failed', reply_delivery: 'failed', reply_interrupted: false, detail: 'Исполнитель не открыл чат.' })
  reply.state = 'failed'
  await act(async () => changed())
  expect(await panel.findByText('Откройте чат исполнителя и отправьте ответ там.')).toBeTruthy()
  const pending = within(panel.getByRole('region', { name: 'Ждут вас' }))
  expect(pending.getByRole('button', { name: /TASK-007.*Ответ не доставлен/ })).toBeTruthy()
  expect(bar.getByRole('button', { name: 'TASK-007: Ответ не доставлен' })).toBeTruthy()
  expect(panel.getByText(/1 остановка/)).toBeTruthy()
  expect(asks()).toBeNull()

  Object.assign(run, { display_state: 'question', reply_delivery: null, can_reply: true, question_version: 13 })
  run.participants[1].state = 'idle'
  await act(async () => changed())
  expect(await bar.findByRole('button', { name: 'TASK-007: Нужен ваш ответ' })).toBeTruthy()
  fireEvent.click(panel.getByRole('radio', { name: 'Диалог' }))
  expect(panel.getByText('Codex отклонил ответ')).toBeTruthy()
  expect(panel.getAllByRole('button', { name: 'Нужен ваш ответ' }).length).toBeGreaterThan(0)
  expect(panel.getByText(/1 вопрос/)).toBeTruthy()
})

test.each(['По задачам', 'По ведущим'])('%s: в проходе сверху работа, затем ожидание и сданные, выбор сохраняется', async (grouping) => {
  const { p, changed } = mockPass({ lead: 'lead-1' })
  const ready = at => ({ display_state: 'ready', stages: [
    { id: 'review-1', label: 'Проверка', status: 'done', occurred_at: '2026-01-01T00:00:00Z' },
    { id: 'review-2', label: 'Повторная проверка', status: 'pending', occurred_at: at },
    { id: 'accepted', label: 'Принято', status: 'future' },
  ] })
  const states = {
    'TASK-101': ready('2026-01-05T00:00:00Z'), 'TASK-102': { display_state: 'limit' }, 'TASK-103': { display_state: 'interrupted' },
    'TASK-104': { display_state: 'question' }, 'TASK-105': ready('2026-01-03T00:00:00Z'), 'TASK-106': { display_state: 'running' },
    'TASK-107': { display_state: 'running', integration: { state: 'waiting', position: 2, branch: 'dev' } },
  }
  p.runs = Object.entries(states).map(([id, extra], index) =>
    ({ ...p.runs[0], question: null, run_id: 100 + index, task_id: id, title: 'Работа ' + id, ...extra }))
  p.queue.composition.members = p.runs.map(run => ({ id: run.task_id, state: 'open', run_id: run.run_id }))
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText(grouping))
  const rows = () => within(panel.getByRole('region', { name: 'Проход №20' })).getAllByRole('button', { name: /Работа TASK/ })
  const order = () => rows().map(row => row.nextElementSibling.querySelector('.dispatcher-code').textContent.slice(-1)).join('')
  expect(order()).toBe('6432751')
  fireEvent.click(rows()[5])
  p.runs[4].display_state = 'running'
  await act(async () => changed())
  await waitFor(() => expect(order()).toBe('5643271'))
  expect(rows().map(row => row.getAttribute('aria-pressed') === 'true')).toEqual([true, ...Array(6).fill(false)])
})

test('законченный проход остаётся до приёмки и стоит ниже нового', async () => {
  const { p, changed } = mockPass()
  const finished = structuredClone(p.queue)
  Object.assign(finished, { state: 'finished', detail: 'Проход завершён.' })
  Object.assign(finished.composition, { id: 19, counts: { accepted: 1 }, members: [
    { id: 'TASK-009', title: 'Другой этап работы', state: 'open', run_id: 9 },
    { id: 'TASK-002', title: 'Прежняя', state: 'accepted', run_id: 2 },
  ] })
  p.finished = [finished]
  const panel = await openDispatcher()
  const names = () => panel.queryAllByRole('region', { name: /^Проход №/ }).map(item => item.getAttribute('aria-label'))
  expect(names()).toEqual(['Проход №20', 'Проход №19'])
  const old = within(panel.getByRole('region', { name: 'Проход №19' }))
  expect(old.getByText('Все задачи готовы к проверке')).toBeTruthy()
  expect(old.getByText('Принято 1 из 2')).toBeTruthy()
  expect(old.getByRole('button', { name: /Другой этап работы/ })).toBeTruthy()
  expect(old.queryByRole('button', { name: /To Do/ })).toBeNull()
  expect(panel.getAllByRole('button', { name: /Другой этап работы/ })).toHaveLength(1)

  // Проход завершили командой, взятая задача ещё в работе
  p.queue = { total: 1, available: 1, stalled: 0, state: 'idle', tasks: [{ id: 'TASK-020', title: 'Чужая первая' }] }
  Object.assign(p.runs[1], { state: 'running', display_state: 'running' })
  await act(async () => changed())
  expect(await old.findByText('В работе', { selector: 'header .dispatch-tone' })).toBeTruthy()
  Object.assign(p.runs[1], { state: 'returning', display_state: 'limit_wait' })
  await act(async () => changed())
  expect(await old.findByText('Ждёт лимита', { selector: 'header .dispatch-tone' })).toBeTruthy()
  expect(panel.queryByText(/Проход завершён/)).toBeNull()
  expect(names()).toEqual(['Проход №19'])
  expect(panel.queryByRole('button', { name: 'Только задачи прохода' })).toBeNull()
  expect(numbers(todoOf(panel))).toEqual(['020'])

  p.finished = []
  await act(async () => changed())
  await waitFor(() => expect(names()).toEqual([]))
})

test('по ведущим: проект, его ведущие с проходом и поручениями, затем общая To Do', async () => {
  const { dashboard, p } = mockPass({ lead: 'lead-1' })
  const own = { ...p.runs[1], run_id: 11, task_id: 'TASK-031', title: 'Вне прохода' }
  const other = { ...own, run_id: 12, task_id: 'TASK-032', title: 'Чужое поручение', source_session_id: 'lead-2',
    participants: [{ role: 'lead', session_id: 'lead-2', chat_name: 'Второй чат', state: 'idle' }, own.participants[1]] }
  p.runs = [p.runs[0], own, other]
  p.transfer = { items: [{ key: 'q20', source: 'lead-1', queue: 20, runs: [] }, { key: 'r12', source: 'lead-2', task: 'TASK-032' }] }
  dashboard.projects.push({ name: 'Второй', tasks_dir: '/second', queue: { total: 0, state: 'idle', tasks: [] },
    runs: [{ ...own, run_id: 21, task_id: 'TASK-041', title: 'В другом проекте' }],
    transfer: { items: [{ key: 'r21', source: 'lead-1', task: 'TASK-041' }] } })
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  const section = name => panel.getByRole('heading', { name, level: 4 }).closest('section')
  const leads = name => [...section(name).querySelectorAll('summary strong')].map(item => item.textContent)
  expect(leads(project.name)).toEqual(['План работ', 'Второй чат'])
  expect(leads('Второй')).toEqual(['План работ'])

  const first = within(section(project.name))
  const group = first.getByText('План работ').closest('details')
  const pass = within(within(group).getByRole('region', { name: 'Проход №20' }))
  expect(pass.getByRole('button', { name: /Проверить руководство/ })).toBeTruthy()
  const heading = within(group).getByRole('heading', { name: 'Отдельные поручения' })
  expect(heading.nextElementSibling.textContent).toContain('TASK-031')
  expect(within(group).queryByText('Чужое поручение')).toBeNull()
  expect(panel.getAllByRole('region', { name: 'Проход №20' })).toHaveLength(1)
  expect(section(project.name).lastElementChild).toBe(first.getByText('To Do', { selector: 'summary' }).parentElement)
  expect(within(section('Второй')).getByRole('button', { name: /В другом проекте/ })).toBeTruthy()

  // Строка прохода под именем нужна, только когда блока не видно
  expect(group.open).toBe(true)
  expect(first.queryByText(/Проход №20 · принято 1 из 5/)).toBeNull()
  fireEvent.click(first.getByText('План работ'))
  expect(await first.findByText('Проход №20 · принято 1 из 5')).toBeTruthy()

  fireEvent.click(within(section('Второй')).getByRole('button', { name: 'Сменить ведущего · План работ' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Сменить ведущего' }))
  expect(dialog.getByLabelText('Проект').selectedOptions[0].textContent).toBe('Второй')
})

test('задачи прохода стоят в To Do под скобкой, фильтр переживает обновление', async () => {
  const { p, changed } = mockPass()
  const panel = await openDispatcher()
  const todo = todoOf(panel)
  const scroll = vi.fn()
  Element.prototype.scrollIntoView = scroll
  try {
    fireEvent.click(panel.getByRole('button', { name: /Ещё 2 в To Do/ }))
  } finally {
    delete Element.prototype.scrollIntoView
  }
  const bracket = todo.getByRole('group', { name: 'Проход №20 в To Do' })
  expect(bracket.closest('details').open).toBe(true)
  expect(scroll.mock.contexts).toEqual([bracket])
  expect(numbers(within(bracket))).toEqual(['012', '011'])
  expect(within(bracket).getByRole('button', { name: 'Блокировка' })).toBeTruthy()
  expect(numbers(todo)).toEqual(['012', '011', '020', '021'])

  fireEvent.click(todo.getByRole('button', { name: 'Только задачи прохода' }))
  expect(numbers(todo)).toEqual(['012', '011'])
  expect(todo.queryByRole('group', { name: /в To Do$/ })).toBeNull()

  p.queue.tasks.reverse()
  await act(async () => changed())
  await waitFor(() => expect(numbers(todo)).toEqual(['011', '012']))
  p.queue.tasks = p.queue.tasks.filter(task => task.title.startsWith('Чужая'))
  p.queue.composition.members.splice(0, 2)
  await act(async () => changed())
  expect(await todo.findByText('В To Do нет задач прохода')).toBeTruthy()
  expect(panel.queryByRole('button', { name: /Ещё/ })).toBeNull()
  fireEvent.click(todo.getByRole('button', { name: 'Вся очередь' }))
  expect(numbers(todo)).toEqual(['021', '020'])
})

test('проход по всей очереди показывает запуски и лимит без скобки и фильтра', async () => {
  const { p, changed } = mockPass({}, { all_tasks: true, max_tasks: 4 })
  const panel = await openDispatcher()
  const pass = within(panel.getByRole('region', { name: 'Проход №20' }))
  expect(pass.getByText('Вся очередь · запусков 2 из 4')).toBeTruthy()
  expect(pass.getByRole('button', { name: /Очередь To Do/ })).toBeTruthy()
  expect(panel.queryByRole('button', { name: 'Только задачи прохода' })).toBeNull()
  expect(numbers(todoOf(panel))).toEqual(['020', '012', '021', '011'])
  p.queue.composition.max_tasks = null
  await act(async () => changed())
  expect(await pass.findByText('Вся очередь · запусков 2')).toBeTruthy()
  Object.assign(p.queue.composition, { all_tasks: false, max_tasks: 4 })
  await act(async () => changed())
  expect(await pass.findByText('Принято 1 из 5 · запусков 2 из 4')).toBeTruthy()
})

test('передача прохода без поручений видна в пояснении в обеих группировках', async () => {
  const { p } = mockPass()
  const text = 'Ведущий сменился: прежний → новый.'
  p.queue.lead_transfers = [{ id: 'lead-transfer-1', text, occurred_at: '2026-12-17T17:00:00Z' }]
  p.transfer = { items: [], history: [{ id: 1, time: '2026-12-17T17:00:00Z', previous: ['прежний'],
                                      target: 'новый', items: [] }] }
  const panel = await openDispatcher()
  const check = () => {
    const pass = within(panel.getByRole('region', { name: 'Проход №20' }))
    expect(panel.queryByText('История передач')).toBeNull()
    expect(pass.queryByText(text)).toBeNull()
    const icon = pass.getByRole('button', { name: 'О проходе' })
    fireEvent.focus(icon)
    const tooltip = within(screen.getByRole('tooltip'))
    expect(tooltip.getByText(text)).toBeTruthy()
    expect(tooltip.getByText(/17 дек\./)).toBeTruthy()
    fireEvent.blur(icon)
  }
  check()
  fireEvent.click(panel.getByRole('button', { name: 'По ведущим' }))
  check()
})

test('проход называет согласие, занявшую проект задачу и паузу', async () => {
  const { p, changed } = mockPass({ mode: 'confirm', state: 'confirming', candidate: 'TASK-011',
    occupant: { run_id: 9, task_id: 'TASK-009' } })
  p.runs[1].stages = [{ id: 'launch', label: 'Запуск', status: 'done' },
    { id: 'revision-4', label: 'Доработка', status: 'working' }]
  const panel = await openDispatcher()
  const pass = within(panel.getByRole('region', { name: 'Проход №20' }))
  const show = async (text, queue) => {
    Object.assign(p.queue, queue)
    await act(async () => changed())
    expect(await pass.findByText(text)).toBeTruthy()
  }
  const next = () => todoOf(panel).getAllByRole('listitem').filter(item => item.dataset.next).map(item => item.textContent)
  expect(pass.getByText('с подтверждением')).toBeTruthy()
  await show('Следующая TASK-011, нужно ваше согласие. Сейчас дорабатывается TASK-009', {})
  expect(next()).toEqual(['011Своя вторая'])
  await show('Запуск TASK-011 подтверждён. Ожидается завершение TASK-009', { state: 'approved' })
  await show('Следующая TASK-012, нужно ваше согласие', { state: 'confirming', candidate: 'TASK-012', occupant: null })
  expect(pass.queryByText(/подтверждён/)).toBeNull()
  expect(next()[0]).toContain('012')
  await show('Следующая начнётся после TASK-009',
    { state: 'active', candidate: null, occupant: { run_id: 9, task_id: 'TASK-009' } })
  await show('Приостановлен. Текущая задача завершится, новые не начнутся', { state: 'paused' })
  await show('Приостановлен. TASK-007 ждёт решения ведущего.',
    { detail: 'Выдача приостановлена. TASK-007 ждёт решения ведущего.' })
})

test('разовая задача остаётся отдельным поручением, режим объясняет управление через ведущего', async () => {
  const { dashboard } = mockDispatcher()
  Object.assign(dashboard.projects[0].queue, { mode: 'once', state: 'active' })
  dashboard.projects[0].runs[0].participants[0].label = 'Codex · Astra 6.3 · High'
  const dialog = await openDispatcher()
  const mode = dialog.getByRole('button', { name: 'О режиме запуска' })
  fireEvent.focus(mode)
  expect(screen.getByRole('tooltip').textContent).toMatch(/ведущего/)
  expect(dialog.getByText('Codex · Astra 6.3 · High')).toBeTruthy()
  expect(dialog.queryByRole('combobox')).toBeNull()
})

// В jsdom нет PointerEvent, без него теряется вид указателя
window.PointerEvent ??= class extends window.MouseEvent {
  constructor(type, init = {}) {
    super(type, init)
    this.pointerType = init.pointerType || ''
  }
}
const mouse = { pointerType: 'mouse' }
const touch = { pointerType: 'touch' }
const hintText = () => screen.queryByRole('tooltip')?.textContent

test('пояснение режима открывает наведение на значок, а не на строку', async () => {
  const { dashboard } = mockDispatcher()
  dashboard.projects[0].queue.mode = 'once'
  const dialog = await openDispatcher()
  const caption = dialog.getByText('Режим: отдельные поручения')
  for (const element of [caption, caption.parentElement]) {
    fireEvent.pointerEnter(element, mouse)
    expect(hintText()).toBeUndefined()
    fireEvent.pointerLeave(element, mouse)
  }
  const icon = dialog.getByRole('button', { name: 'О режиме запуска' })
  fireEvent.pointerEnter(icon, mouse)
  expect(hintText()).toMatch(/Каждую задачу вы поручаете отдельно/)
  fireEvent.pointerLeave(icon, mouse)
  fireEvent.pointerEnter(caption, mouse)
  await waitFor(() => expect(hintText()).toBeUndefined())
})

test('пояснение доступно с клавиатуры и касанием', async () => {
  mockDispatcher()
  const dialog = await openDispatcher()
  const icon = dialog.getByRole('button', { name: 'О режиме запуска' })
  act(() => icon.focus())
  expect(hintText()).toMatch(/Диспетчер запускает/)
  // Указатель, прошедший по значку, не отбирает пояснение у клавиатуры
  fireEvent.pointerEnter(icon, mouse)
  fireEvent.pointerLeave(icon, mouse)
  await act(() => new Promise(resolve => setTimeout(resolve, 150)))
  expect(hintText()).toMatch(/Диспетчер запускает/)
  act(() => icon.blur())
  expect(hintText()).toBeUndefined()

  const tap = () => {
    fireEvent.pointerDown(icon, touch)
    act(() => icon.focus())
    fireEvent.click(icon)
  }
  tap()
  expect(hintText()).toMatch(/Диспетчер запускает/)
  tap()
  expect(hintText()).toBeUndefined()
  tap()
  fireEvent.pointerDown(dialog.getByText('Режим: автоматическая очередь'), touch)
  expect(hintText()).toBeUndefined()
})

test.each([
  ['наведением', icon => fireEvent.pointerEnter(icon, mouse)],
  ['с клавиатуры', icon => act(() => icon.focus())],
  ['касанием', icon => { fireEvent.pointerDown(icon, touch); fireEvent.click(icon) }],
])('Escape закрывает пояснение, открытое %s, затем панель', async (_, open) => {
  mockDispatcher()
  const dialog = await openDispatcher()
  open(dialog.getByRole('button', { name: 'Кого учитывает счётчик' }))
  expect(hintText()).toMatch(/Каждый чат/)
  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  expect(hintText()).toBeUndefined()
  expect(screen.getByRole('button', { name: 'Свернуть диспетчер' })).toBeTruthy()
  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  expect(screen.getByRole('button', { name: 'Диспетчер' })).toBeTruthy()
})

test('после приёмки папки свёрнуты, счётчик раскрывает их, сводка сворачивает', async () => {
  mockDispatcher()
  const dialog = await openDispatcher()
  const summary = dialog.getByText('Папки после приёмки · 1').closest('summary')
  expect(summary.parentElement.open).toBe(false)
  fireEvent.click(dialog.getByRole('button', { name: /1 папка ждёт очистки/ }))
  expect(summary.parentElement.open).toBe(true)
  fireEvent.click(summary)
  expect(summary.parentElement.open).toBe(false)
})

test.each(['executor', 'lead'])('участники и команды названы по своим средам, Claude Code у %s', async claudeRole => {
  const { dashboard } = mockDispatcher()
  const run = dashboard.projects.flatMap((entry) => entry.runs).find((entry) => entry.run_id === 7)
  const claudeOpens = { command: 'команда запуска', terminal: 'PowerShell' }
  const claudeExecutes = claudeRole === 'executor'
  Object.assign(run, {
    harness: claudeExecutes ? 'claude' : 'codex', lead_harness: claudeExecutes ? 'codex' : 'claude',
    executor_open: claudeExecutes ? claudeOpens : null, lead_open: claudeExecutes ? null : claudeOpens,
  })
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  const claudeLabel = 'Claude Code · Sonnet 5.6 · High (выбрано: Opus)'
  run.participants[0].label = claudeExecutes ? 'Codex' : claudeLabel
  run.participants[1].label = claudeExecutes ? claudeLabel : 'Codex'
  const dialog = await openDispatcher()
  const people = within(dialog.getByRole('region', { name: 'Участники' })).getAllByRole('listitem')
  expect(people[0].textContent).toContain('Ведущий' + run.participants[0].label)
  expect(people[1].textContent).toContain('Исполнитель' + run.participants[1].label)
  fireEvent.click(dialog.getByRole('radio', { name: 'Диалог' }))
  const dialogue = within(dialog.getByRole('region', { name: 'Диалог' }))
  const chat = dialogue.getByRole('combobox', { name: 'Чат' })
  for (const role of ['executor', 'lead']) {
    fireEvent.change(chat, { target: { value: role } })
    const place = role === claudeRole ? 'PowerShell' : 'Codex'
    const hint = `Скопировать команду открытия чата. Вставьте её в ${place}`
    const copy = dialogue.getByRole('button', { name: hint })
    expect(copy.title).toBe(hint)
    expect(copy.textContent).toBe(`Команда для ${place}`)
    expect(dialogue.queryByText(/^Вставьте в /)).toBeNull()
    await act(async () => fireEvent.click(copy))
    expect(writeText).toHaveBeenLastCalledWith(role === claudeRole ? 'команда запуска' : `/resume ${role === 'lead' ? 'lead-1' : 'executor-7'}`)
    expect(copy.textContent).toBe('Скопировано')
  }
})

test('подтверждение копирования команды видно 1,2 секунды только при успехе', async () => {
  mockDispatcher()
  const writeText = vi.fn().mockRejectedValueOnce(new Error('Нет доступа')).mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  const dialog = await openDispatcher()
  fireEvent.click(dialog.getByRole('radio', { name: 'Диалог' }))
  const copy = dialog.getByRole('button', { name: 'Скопировать команду открытия чата' })
  await act(async () => fireEvent.click(copy))
  expect(writeText).toHaveBeenCalledWith('/resume executor-7')
  expect(dialog.queryByText('Скопировано')).toBeNull()
  vi.useFakeTimers()
  try {
    await act(async () => fireEvent.click(copy))
    act(() => vi.advanceTimersByTime(1199))
    expect(copy.textContent).toBe('Скопировано')
    expect(copy.querySelector('svg')).toBeTruthy()
    expect(copy.getAttribute('aria-live')).toBe('polite')
    act(() => vi.advanceTimersByTime(1))
    expect(copy.textContent).toBe('Скопировать команду открытия чата')
  } finally {
    vi.useRealTimers()
  }
})

test('та же закладка сворачивает диспетчер, запоминает поручение и исчезает при отключении во всех проектах', async () => {
  const { changed, disable } = mockDispatcher()
  const dialog = await openDispatcher()
  const tab = screen.getByRole('button', { name: 'Свернуть диспетчер' })
  expect(tab.getAttribute('aria-expanded')).toBe('true')
  fireEvent.click(dialog.getByRole('button', { name: /Другой этап работы/ }))
  fireEvent.click(tab)
  expect(screen.queryByRole('dialog', { name: 'Диспетчер' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Диспетчер' })).toBe(tab)
  fireEvent.click(tab)
  expect(dialog.getByRole('heading', { name: 'Другой этап работы' })).toBeTruthy()
  fireEvent.keyDown(document, { key: 'Escape' })
  expect(tab.getAttribute('aria-expanded')).toBe('false')
  fireEvent.click(tab)
  disable()
  await act(async () => changed())
  expect(screen.queryByRole('dialog', { name: 'Диспетчер' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Диспетчер' })).toBeNull()
})

test('шапка и состояние службы остаются вне прокручиваемой области при смене поручения, этапа и вкладки', async () => {
  mockDispatcher()
  const dialog = await openDispatcher()
  const viewport = dialog.getByRole('region', { name: 'Содержимое диспетчера' })
  const service = dialog.getByLabelText('Состояние диспетчера')
  const title = dialog.getByRole('heading', { name: 'Диспетчер' })
  expect(viewport.contains(service)).toBe(false)
  expect(viewport.contains(title)).toBe(false)
  fireEvent.click(dialog.getByRole('button', { name: /Проверка Пройдено/ }))
  fireEvent.click(dialog.getByRole('radio', { name: 'Диалог' }))
  fireEvent.click(dialog.getByRole('button', { name: /Другой этап работы/ }))
  expect(dialog.getByRole('region', { name: 'Содержимое диспетчера' })).toBe(viewport)
  expect(dialog.getByLabelText('Состояние диспетчера')).toBe(service)
  expect(dialog.getByRole('heading', { name: 'Диспетчер' })).toBe(title)
})

test('источник события независим от важности, подробности ошибки свёрнуты', async () => {
  const { dashboard } = mockDispatcher()
  const run = dashboard.projects.flatMap(entry => entry.runs).find(entry => entry.run_id === 7)
  run.events = ['service', 'executor', 'lead', 'service'].map((role, id) => ({
    id, role, source: ['Диспетчер', 'Исполнитель', 'Ведущий', 'Диспетчер'][id],
    stage: 'revision', text: 'Запись ' + id, important: id < 2,
    ...(id === 3 && { text: 'Получен ответ с доски.', decision: 'Согласован синий фон' }),
    ...(id === 0 && { details: 'set_status.py', action: 'Проверьте баннеры' }),
  }))
  const dialog = await openDispatcher()
  const history = within(dialog.getByRole('region', { name: 'События поручения' }))
  expect(history.getAllByText('Препятствие')).toHaveLength(2)
  expect(history.getByText('Запись 1').closest('li').dataset.role).toBe('executor')
  expect(history.getByText('Запись 2').closest('li').dataset.role).toBe('lead')
  const answer = history.getByText('Получен ответ с доски.').closest('li')
  expect(answer.textContent).toContain('Диспетчер · Доработка')
  expect(within(answer).getByText('Решение: Согласован синий фон')).toBeTruthy()
  expect(history.getAllByText(/^Решение:/)).toHaveLength(1)
  expect(history.getByText('Проверьте баннеры')).toBeTruthy()
  const details = history.getByText('set_status.py').closest('details')
  expect(details.open).toBe(false)
  fireEvent.click(history.getByText('Подробности'))
  expect(details.open).toBe(true)
})

test('новый результат появляется с источником и этапом в открытой ленте', async () => {
  const { dashboard, changed } = mockDispatcher()
  const run = dashboard.projects.flatMap(entry => entry.runs).find(entry => entry.run_id === 7)
  const dialog = await openDispatcher()
  const history = within(dialog.getByRole('region', { name: 'События поручения' }))
  run.events.push({ id: 5, stage: 'revision', source: 'Исполнитель', text: 'Сборка снова работает',
                    occurred_at: '2026-12-13T02:24:00Z' })
  await act(async () => changed())
  const row = (await history.findByText('Сборка снова работает')).closest('li')
  expect(row.textContent).toContain('Исполнитель · Доработка')
  expect(row.textContent).toContain(':24')
})

test('смена ведущего и выбор исполнителя показаны в одной строке события', async () => {
  const { dashboard } = mockDispatcher()
  const text = 'Ведущий сменился: Codex прежний → Claude Code новый.'
  const executor = 'Для доработки выбран новый исполнитель Claude Code.'
  const run = dashboard.projects[0].runs[0]
  run.events.push({
    id: 'lead-transfer-1', stage: 'revision', kind: 'lead_transferred', role: 'service',
    source: 'Диспетчер', text, executor_change: executor, occurred_at: '2026-12-27T11:11:23.346Z',
  })
  const dialog = await openDispatcher()
  const history = within(dialog.getByRole('region', { name: 'События поручения' }))
  const row = history.getByText(text).closest('li')
  expect(row.dataset.role).toBe('service')
  expect(within(row).getByText('Диспетчер · Доработка')).toBeTruthy()
  expect(within(row).getByText(executor)).toBeTruthy()
  expect(within(row).getByText(/:11/).dateTime).toBe('2026-12-27T11:11:23.346Z')
  fireEvent.click(history.getByRole('button', { name: 'Все события поручения' }))
  expect(history.getAllByText(text)).toHaveLength(1)
  expect(history.getAllByText(executor)).toHaveLength(1)
})

test('после смены исполнителя в «Событиях» доступны этапы и записи прежнего', async () => {
  const { dashboard } = mockDispatcher()
  Object.assign(dashboard.projects[0].runs[0], {
    question: null, run_id: 84, harness: 'claude',
    stages: [
      { id: 'launch', label: 'Запуск', status: 'done' },
      { id: 'work', label: 'Работа', status: 'done' },
      { id: 'review-1', label: 'Проверка', status: 'done', qualifier: 'Вернули на доработку' },
      { id: 'revision-9', label: 'Доработка', status: 'working' },
      { id: 'review-2', label: 'Повторная проверка', status: 'future' },
      { id: 'accepted', label: 'Принято', status: 'future' },
    ],
    events: [
      { id: 1, run_id: 66, stage: 'work', source: 'Исполнитель', text: 'Лента собрана', occurred_at: '2026-12-22T10:00:00Z' },
      { id: 3, run_id: 66, stage: 'review-1', source: 'Диспетчер', text: 'Передано на проверку.', occurred_at: '2026-12-22T11:00:00Z' },
      { id: 8, run_id: 83, stage: 'review-1', source: 'Диспетчер', occurred_at: '2026-12-25T11:15:00Z',
        text: 'Исполнитель сменился: Codex → Claude Code. Рабочая папка прежняя.' },
      { id: 10, run_id: 83, stage: 'revision-9', source: 'Диспетчер', important: true, text: 'Операция остановлена.',
        occurred_at: '2026-12-25T11:16:00Z' },
      { id: 12, run_id: 84, stage: 'revision-9', source: 'Исполнитель', text: 'Причина найдена', occurred_at: '2026-12-25T11:39:00Z' },
    ],
  })
  const dialog = await openDispatcher()
  const steps = within(dialog.getByRole('region', { name: 'Ход поручения' }))
  const history = within(dialog.getByRole('region', { name: 'События поручения' }))
  const rows = () => history.getAllByRole('listitem').map(row => row.textContent)
  expect(rows()).toHaveLength(2)
  fireEvent.click(steps.getByRole('button', { name: /Работа/ }))
  expect(rows()).toHaveLength(1)
  expect(rows()[0]).toContain('Лента собрана')
  fireEvent.click(history.getByRole('button', { name: 'Все события поручения' }))
  expect(rows().map(text => ['Лента собрана', 'Передано', 'Codex → Claude Code', 'остановлена', 'Причина найдена']
    .findIndex(part => text.includes(part)))).toEqual([0, 1, 2, 3, 4])
})

test('возвращённая после приёмки задача показывает прежнюю приёмку, доработку и новую приёмку впереди', async () => {
  const { dashboard } = mockDispatcher()
  Object.assign(dashboard.projects[0].runs[0], {
    question: null, run_id: 84,
    stages: [
      { id: 'launch', label: 'Запуск', status: 'done' },
      { id: 'work', label: 'Работа', status: 'done' },
      { id: 'review-1', label: 'Проверка', status: 'done' },
      { id: 'accepted-5', label: 'Принято', status: 'done', qualifier: 'Вернули на доработку' },
      { id: 'revision-9', label: 'Доработка', status: 'working' },
      { id: 'review-2', label: 'Повторная проверка', status: 'future' },
      { id: 'accepted', label: 'Принято', status: 'future' },
    ],
    events: [
      { id: 5, run_id: 66, stage: 'accepted-5', source: 'Диспетчер', text: 'Человек подтвердил приёмку.', occurred_at: '2026-12-22T11:00:00Z' },
      { id: 10, run_id: 84, stage: 'revision-9', source: 'Диспетчер', text: 'Замечания переданы.', occurred_at: '2026-12-25T11:16:00Z' },
    ],
  })
  const dialog = await openDispatcher()
  const steps = within(dialog.getByRole('region', { name: 'Ход поручения' }))
  const history = within(dialog.getByRole('region', { name: 'События поручения' }))
  expect(steps.getByRole('button', { name: /Доработка/ }).closest('li').getAttribute('aria-current')).toBe('step')
  expect(steps.getByRole('button', { name: /Принято/ }).disabled).toBe(true)
  expect(history.getAllByRole('listitem').map(row => row.textContent).join()).toContain('Замечания переданы')
  // Пройденные этапы длинного хода лежат в стопке и открываются кольцом.
  const stack = steps.getByRole('button', { name: /Все этапы, скрыто 3/ })
  fireEvent.click(stack)
  fireEvent.click(within(screen.getByRole('dialog', { name: 'Все этапы поручения' }))
    .getByRole('button', { name: 'Этап 4, Принято, Вернули на доработку' }))
  expect(within(stack).getByText('Вернули на доработку')).toBeTruthy()
  expect(history.getAllByRole('listitem')).toHaveLength(1)
  expect(history.getByText('Человек подтвердил приёмку.')).toBeTruthy()
})

test('номер выбранного поручения виден в шапке и копируется без смены выбора', async () => {
  mockDispatcher()
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  const dialog = await openDispatcher()
  fireEvent.click(dialog.getByRole('button', { name: /Другой этап работы/ }))
  const number = dialog.getByRole('button', { name: 'Поручение №9' })
  expect(number.closest('header').textContent).toContain(`${project.name} · TASK-009 · Поручение №9`)
  expect(number.title).toBe('Скопировать номер поручения')
  number.focus()
  expect(document.activeElement).toBe(number)
  vi.useFakeTimers()
  try {
    await act(async () => { fireEvent.click(number) })
    expect(writeText.mock.calls).toEqual([['9']])
    expect(dialog.getByText('Скопировано')).toBeTruthy()
    expect(dialog.getByRole('button', { name: /Другой этап работы/ }).getAttribute('aria-pressed')).toBe('true')
    expect(screen.getAllByRole('dialog')).toHaveLength(1)
    act(() => vi.advanceTimersByTime(1200))
    expect(dialog.queryByText('Скопировано')).toBeNull()
    writeText.mockRejectedValue(new Error('Нет доступа'))
    await act(async () => { fireEvent.click(number) })
    expect(writeText).toHaveBeenCalledTimes(2)
    expect(dialog.queryByText('Скопировано')).toBeNull()
    expect(number.textContent).toBe('Поручение №9')
  } finally { vi.useRealTimers() }
})

test('номер задачи в шапке поручения копируется целиком и не открывает карточку', async () => {
  mockDispatcher()
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  const dialog = await openDispatcher()
  const number = dialog.getByRole('button', { name: 'TASK-007' })
  expect(number.title).toBe('Скопировать номер задачи')
  act(() => number.focus())
  expect(document.activeElement).toBe(number)
  await act(async () => { fireEvent.click(number) })
  expect(writeText.mock.calls).toEqual([['TASK-007']])
  expect(number.nextElementSibling.textContent).toContain('Скопировано')
  expect(screen.getAllByRole('dialog')).toHaveLength(1)
})

test('новый запуск выбранной задачи меняет номер в шапке, у прежних записей остаётся свой', async () => {
  const { dashboard, changed } = mockDispatcher()
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  const dialog = await openDispatcher()
  fireEvent.click(dialog.getByRole('button', { name: /Другой этап работы/ }))
  Object.assign(dashboard.projects[0].runs[1], {
    run_id: 85, stages: [{ id: 'work', label: 'Работа', status: 'working' }],
    events: [
      { id: 1, run_id: 9, stage: 'work', source: 'Исполнитель', text: 'Прежняя запись' },
      { id: 2, run_id: 85, stage: 'work', source: 'Исполнитель', text: 'Свежая запись' },
    ],
  })
  await act(async () => changed())
  const current = await dialog.findByRole('button', { name: 'Поручение №85' })
  expect(current.closest('header').textContent).toContain('TASK-009')
  const former = within(dialog.getByText('Прежняя запись').closest('li'))
  expect(dialog.getByText('Прежняя запись').closest('li').textContent).toContain('Исполнитель · Работа · Поручение №9')
  expect(dialog.getByText('Свежая запись').closest('li').textContent).not.toContain('Поручение №')
  await act(async () => { fireEvent.click(former.getByRole('button', { name: 'Поручение №9' })) })
  await act(async () => { fireEvent.click(current) })
  expect(writeText.mock.calls).toEqual([['9'], ['85']])
})

test('этапы фильтруют историю, диалог отвечает по текущему адресу, принятая папка видна отдельно', async () => {
  const { dashboard } = mockDispatcher()
  const run = dashboard.projects.flatMap((entry) => entry.runs).find((entry) => entry.run_id === 7)
  run.dialogue.push({ kind: 'message', id: 'm7', text: 'Покажи пример', state: 'queued' })
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  const dialog = await openDispatcher()
  const steps = within(dialog.getByRole('region', { name: 'Ход поручения' }))
  expect(steps.getByRole('button', { name: /Доработка Ход прервался/ })).toBeTruthy()
  expect(steps.getByRole('button', { name: /Повторная проверка Предстоит/ })).toBeTruthy()
  const history = within(dialog.getByRole('region', { name: 'События поручения' }))
  expect(history.getByText('Ход неожиданно прервался.')).toBeTruthy()
  expect(history.queryByText('Поручение возобновлено.')).toBeNull()
  fireEvent.click(steps.getByRole('button', { name: /Проверка Пройдено/ }))
  expect(history.getByText('Передано на проверку.')).toBeTruthy()
  fireEvent.click(history.getByRole('button', { name: 'Все события поручения' }))
  expect(history.getByText('Поручение возобновлено.')).toBeTruthy()

  fireEvent.click(dialog.getByRole('radio', { name: 'Диалог' }))
  expect(dialog.getByText('Покажи пример')).toBeTruthy()
  expect(dialog.getByText('ожидает доставки')).toBeTruthy()
  fireEvent.change(dialog.getByRole('combobox', { name: 'Чат' }), { target: { value: 'lead' } })
  fireEvent.click(dialog.getByRole('button', { name: 'Скопировать команду открытия чата' }))
  await act(async () => {})
  expect(writeText).toHaveBeenLastCalledWith('/resume lead-1')
  fireEvent.change(dialog.getByRole('combobox', { name: 'Чат' }), { target: { value: 'executor' } })
  fireEvent.click(dialog.getByRole('button', { name: 'Скопировать команду открытия чата' }))
  await act(async () => {})
  expect(writeText).toHaveBeenLastCalledWith('/resume executor-7')
  expect(dialog.getByRole('region', { name: 'Диалог' }).querySelectorAll('textarea')).toHaveLength(1)
  const composer = dialog.getByRole('textbox', { name: 'Сообщение исполнителю' })
  fireEvent.change(composer, { target: { value: 'Покажи ещё пример' } })
  fireEvent.click(dialog.getByRole('button', { name: 'Действия с сообщением' }))
  fireEvent.click(dialog.getByRole('button', { name: 'Отправить без закрытия вопроса' }))
  expect(await dialog.findByText('Покажи ещё пример')).toBeTruthy()
  expect(within(dialog.getByRole('region', { name: 'Диалог' })).getByText('Подтверждаете правку?')).toBeTruthy()
  fireEvent.change(composer, { target: { value: 'Подтверждаю' } })
  fireEvent.click(dialog.getByRole('button', { name: 'Ответить на вопрос' }))
  expect(await dialog.findByText('Подтверждаю')).toBeTruthy()
  expect(dialog.getByRole('button', { name: 'Ответить на вопрос' }).disabled).toBe(true)
  const [url, options] = fetch.mock.calls.find(([address]) => address.includes('/TASK-007/reply'))
  expect(new URL(url, window.location.href).searchParams.get('project')).toBe(project.name)
  expect(JSON.parse(options.body)).toMatchObject({
    run_id: 7, session_id: 'executor-7', question_id: 'question-7', question_version: 12, text: 'Подтверждаю',
  })

  fireEvent.click(dialog.getByText('Папки после приёмки · 1'))
  const folders = within(dialog.getByRole('group', { name: 'Рабочие папки после приёмки' }))
  expect(folders.getByText('/repo/task-6')).toBeTruthy()
  expect(folders.getByText('Рабочая папка занята. Taskmark повторит очистку, когда она освободится')).toBeTruthy()
  expect(folders.getByRole('button', { name: /TASK-006/ })).toBeTruthy()
  expect(folders.getByText(/^Ждёт /)).toBeTruthy()
})

// У первого поручения открыт вопрос, второе ждёт проверки
async function openWithQuestion(extra) {
  const { dashboard } = mockDispatcher()
  Object.assign(dashboard.projects.flatMap((entry) => entry.runs).find((entry) => entry.run_id === 7),
    { display_state: 'question' }, extra)
  const dialog = await openDispatcher()
  const badges = () => dialog.getAllByRole('button', { name: 'Нужен ваш ответ' })
  const field = () => dialog.getByRole('textbox', { name: 'Сообщение исполнителю' })
  const thread = () => within(dialog.getByRole('region', { name: 'Диалог' }))
  return { dialog, badges, field, thread }
}

test('«Нужен ваш ответ» в списке выбирает поручение и ставит курсор в поле ответа', async () => {
  const { dialog, badges, field, thread } = await openWithQuestion()
  const row = dialog.getByRole('button', { name: /Проверить руководство/ })
  fireEvent.click(dialog.getByRole('button', { name: /Другой этап работы/ }))
  expect(badges()).toHaveLength(1)
  fireEvent.click(row)
  expect(row.getAttribute('aria-pressed')).toBe('true')
  expect(dialog.getByRole('radio', { name: 'События' }).checked).toBe(true)

  fireEvent.click(dialog.getByRole('button', { name: /Другой этап работы/ }))
  fireEvent.click(badges()[0])
  expect(row.getAttribute('aria-pressed')).toBe('true')
  expect(thread().getByText('Подтверждаете правку?')).toBeTruthy()
  expect(document.activeElement).toBe(field())
  // Возврат на вкладку обычным путём фокус в поле не уводит
  fireEvent.click(dialog.getByRole('radio', { name: 'События' }))
  const tab = dialog.getByRole('radio', { name: 'Диалог' })
  tab.focus()
  fireEvent.click(tab)
  expect(document.activeElement).toBe(tab)
})

test('«Нужен ваш ответ» в шапке открывает поле с любой вкладки, повторное нажатие сохраняет черновик', async () => {
  const { dialog, badges, field, thread } = await openWithQuestion()
  const [listed, header] = badges()
  fireEvent.click(dialog.getByRole('radio', { name: 'Папка' }))
  fireEvent.click(header)
  expect(thread().getByText('Подтверждаете правку?')).toBeTruthy()
  expect(document.activeElement).toBe(field())
  fireEvent.change(dialog.getByRole('combobox', { name: 'Чат' }), { target: { value: 'lead' } })
  fireEvent.click(header)
  expect(document.activeElement).toBe(field())

  fireEvent.change(field(), { target: { value: 'Черновик' } })
  for (const badge of [header, listed]) {
    badge.focus()
    fireEvent.click(badge)
    expect(document.activeElement).toBe(field())
    expect(field().value).toBe('Черновик')
  }
})

test('без поля ответа плашка открывает переписку, другие состояния остаются подписями', async () => {
  const { dialog, badges, thread } = await openWithQuestion({ can_reply: false, can_message: false, dialogue: [
    { kind: 'question', id: 12, text: 'Подтверждаете правку?' },
    { kind: 'reply', id: 'r12', text: 'Да', state: 'queued', question_version: 12 },
  ] })
  fireEvent.click(badges()[1])
  expect(thread().getByText('Да')).toBeTruthy()
  expect(dialog.queryByRole('textbox')).toBeNull()
  expect(document.activeElement).toBe(dialog.getByRole('region', { name: 'Диалог' }))
  expect(dialog.getByText('Готово к проверке', { selector: '.dispatcher-badge' }).closest('button')).toBeNull()
})

// Текущий этап ждёт ответа, перед ним — заданное число пройденных
const waitingStages = (done) => [
  ...Array.from({ length: done }, (_, i) => ({ id: `s${i}`, label: `Этап ${i + 1}`, status: 'done' })),
  { id: 'now', label: 'Доработка', status: 'working' },
  { id: 'accepted', label: 'Принято', status: 'future' },
]

test.each([['короткой', 2], ['свёрнутой', 8]])('«Ждёт ответа» под этапом %s цепочки ведёт к полю ответа, этап — к событиям', async (_, done) => {
  const { dialog, field } = await openWithQuestion({ stages: waitingStages(done) })
  const steps = within(dialog.getByRole('region', { name: 'Ход поручения' }))
  const link = steps.getByRole('button', { name: 'Ждёт ответа' })
  fireEvent.click(link)
  expect(document.activeElement).toBe(field())
  fireEvent.change(field(), { target: { value: 'Черновик' } })
  link.focus()
  fireEvent.click(link)
  expect(document.activeElement).toBe(field())
  expect(field().value).toBe('Черновик')
  fireEvent.click(steps.getByRole('button', { name: /Доработка/ }))
  expect(dialog.getByRole('radio', { name: 'События' }).checked).toBe(true)
  if (done < 6) return

  fireEvent.click(steps.getByRole('button', { name: /Все этапы/ }))
  const ring = within(screen.getByRole('dialog', { name: 'Все этапы поручения' }))
  fireEvent.click(ring.getByRole('button', { name: 'Ждёт ответа' }))
  expect(screen.queryByRole('dialog', { name: 'Все этапы поручения' })).toBeNull()
  expect(document.activeElement).toBe(field())
})

test('«Ждёт ответа» у исполнителя ведёт к полю ответа, у ведущего и без вопроса это подпись', async () => {
  const { dialog, field } = await openWithQuestion({ stages: waitingStages(2), participants: [
    { role: 'lead', session_id: 'lead-1', state: 'waiting' },
    { role: 'executor', session_id: 'executor-7', state: 'waiting' },
  ] })
  const people = within(dialog.getByRole('region', { name: 'Участники' }))
  expect(people.getAllByText('Ждёт ответа')).toHaveLength(2)
  const link = people.getByRole('button', { name: 'Ждёт ответа' })
  expect(link.closest('li').textContent).toContain('Исполнитель')
  fireEvent.click(link)
  expect(document.activeElement).toBe(field())

  cleanup()
  const quiet = await openWithQuestion({ display_state: 'running', question: null, stages: waitingStages(2) })
  const card = within(quiet.dialog.getByRole('region', { name: 'Участники' }))
  expect(card.getByText('Ждёт ответа')).toBeTruthy()
  expect(quiet.dialog.queryByRole('button', { name: 'Ждёт ответа' })).toBeNull()
})

test('в пустом диалоге диспетчера можно написать исполнителю во время проверки', async () => {
  const { dashboard } = mockDispatcher()
  const [run] = dashboard.projects[0].runs
  Object.assign(run, { state: 'ready', display_state: 'ready', question: null, can_reply: false,
                      can_message: true, consultation: true, dialogue: [] })
  const dialog = await openDispatcher()
  fireEvent.click(dialog.getByRole('radio', { name: 'Диалог' }))
  const field = dialog.getByRole('textbox', { name: 'Сообщение исполнителю' })
  fireEvent.change(field, { target: { value: 'С чего начать проверку?' } })
  fireEvent.click(dialog.getByRole('button', { name: 'Отправить сообщение' }))
  expect(await dialog.findByText('С чего начать проверку?')).toBeTruthy()
  expect(dialog.getByText('ожидает доставки')).toBeTruthy()
})

test('диспетчер показывает реплики без подложек и безопасный Markdown', async () => {
  const { dashboard } = mockDispatcher()
  const [run] = dashboard.projects[0].runs
  run.dialogue.push({ kind: 'question', id: 'updated-question', text:
    '**Согласуете обновлённые сценарии?**\n\nПункты 1–4 без изменений.\n\n' +
    '5. **Проход без активных поручений**\n   - Новые поручения добавляются в ту же группу.'
  })
  run.dialogue.push({ kind: 'agent', id: 'markdown', text:
    '[TASK-369](<D:/taskboard/tasks/TASK-369-отправлять-сообщения.md>) возвращена в Development.\n\n' +
    '1. **Общий диалог.**\n2. [Ссылка](javascript:alert%281%29) и [файл](file:///C:/test.txt).\n\n' +
    '```text\nшаг 1\n  шаг 2\n```'
  })
  run.dialogue.push({ kind: 'message', id: 'message', text: 'Спасибо, проверю.' })
  const dialog = await openDispatcher()
  fireEvent.click(dialog.getByRole('radio', { name: 'Диалог' }))
  const thread = dialog.getByRole('list', { name: 'Диалог с исполнителем' })
  const userEntry = within(thread).getByText('Вы').closest('li')
  const agentEntry = within(thread).getByText('Общий диалог.').closest('li').parentElement.closest('li')
  expect(userEntry.className).toBe('thread-entry role-user')
  expect(agentEntry.className).toBe('thread-entry role-executor')
  expect(agentEntry.querySelector('.dispatch-entry-text').classList.contains('whitespace-pre-wrap')).toBe(false)
  expect(agentEntry.querySelector('p + ol')?.children).toHaveLength(2)
  expect(agentEntry.querySelector('pre code')?.textContent).toBe('шаг 1\n  шаг 2\n')
  expect(thread.querySelector('ol[start="5"] strong').textContent).toBe('Проход без активных поручений')
  expect(within(thread).getByText('Пункты 1–4 без изменений.').tagName).toBe('P')
  expect(within(thread).getByText('Общий диалог.').tagName).toBe('STRONG')
  expect(within(thread).getByText('TASK-369').closest('a')).toBeNull()
  expect(within(thread).queryByRole('link')).toBeNull()
  expect(thread.textContent).not.toContain('file:///')
})

// Одни и те же тексты записями событий и репликой исполнителя в диалоге
async function openEntries(...events) {
  const { dashboard } = mockDispatcher()
  const run = openRun(dashboard)
  run.events = events.map((event, index) => ({ id: index + 1, stage: 'revision', role: 'executor', source: 'Исполнитель', ...event }))
  run.dialogue = [{ kind: 'agent', id: 'entry', text: events[0].text }]
  const panel = await openDispatcher()
  const rows = [...panel.getByRole('region', { name: 'События поручения' }).querySelectorAll('.dispatcher-events > li')]
  return { panel, rows, openDialogue: () => {
    fireEvent.click(panel.getByRole('radio', { name: 'Диалог' }))
    return panel.getByRole('list', { name: 'Диалог с исполнителем' })
  } }
}

test('записи исполнителя и ведущего в событиях оформлены как реплика диалога, служебные показаны как написаны', async () => {
  const text = '## Макеты\n\n- **Группа** в `шапке`\n\n| Вид | Ширина |\n| --- | --- |\n| Широкий | 1440 px |'
  const { rows, openDialogue } = await openEntries({ text }, { text, role: 'lead', source: 'Ведущий' },
    { text, role: 'service', source: 'Диспетчер' }, { text, role: 'service', source: 'Скрипт' },
    { text, role: 'unknown', source: 'Источник неизвестен' })
  const [executor, lead, ...service] = rows
  const entry = within(executor)
  expect(entry.getByRole('heading', { name: 'Макеты' })).toBeTruthy()
  expect(entry.getByText('Группа').tagName).toBe('STRONG')
  expect(entry.getByText('шапке').tagName).toBe('CODE')
  expect(entry.getByRole('columnheader', { name: 'Ширина' })).toBeTruthy()
  expect(entry.getByRole('cell', { name: '1440 px' })).toBeTruthy()
  expect(executor.textContent).not.toMatch(/[#*|`]/)
  const markup = executor.querySelector('.dispatch-entry-text').innerHTML
  expect(lead.querySelector('.dispatch-entry-text').innerHTML).toBe(markup)
  for (const row of service) expect(row.querySelector('.dispatcher-event-body > span').textContent).toBe(text)
  expect(openDialogue().querySelector('.dispatch-entry-text').innerHTML).toBe(markup)
})

test('таблица и путь к файлу видны в отчёте о сдаче', async () => {
  const { rows } = await openEntries({ report: true, text: '## Что изменилось\nИтог\n\n## Как проверить\n' +
    '| Вид | Снимок |\n| --- | --- |\n| Широкий | [1440 px](D:/shots/ready.png) |\n\n## Технические подробности\nСборка' })
  const report = within(rows[0])
  expect(report.getByRole('columnheader', { name: 'Снимок' })).toBeTruthy()
  expect(report.getByRole('cell', { name: /1440 px D:\\shots\\ready\.png/ })).toBeTruthy()
})

test('переносы старых записей сохраняются, в том числе под последним пунктом', async () => {
  const { rows, openDialogue } = await openEntries({ text: 'Согласовать сценарии.\nОни в карточке.\n\n3. Папка на месте.\n4. Папка удалена.\nВарианты: 1 или 2.' })
  for (const place of [rows[0], openDialogue()]) {
    const body = place.querySelector('.dispatch-entry-text')
    expect(body.querySelector('ol').start).toBe(3)
    // Переносы внутри абзаца видны на экране, внутри самого пункта браузер их склеивает
    expect([...body.querySelectorAll('p')].map(p => p.textContent)).toEqual(
      ['Согласовать сценарии.\nОни в карточке.', 'Папка на месте.', 'Папка удалена.\nВарианты: 1 или 2.'])
  }
})

test.each([
  'Папка D:\\taskboard\\.taskmark\\__tests__ и D:\\a_b\\_c_ занята',
  'Кэш __pycache__ и __init__.py удалён',
  'Команды tasks/*.py и tools/*.py, маски *.md и *.txt',
  'Займёт ~5 минут, потом ещё ~10 минут',
  'Вызовите start-task <TASK-NNN> и <b>дождитесь</b>',
  '<img src="x" onerror="alert(1)">',
])('текст без разметки показан без потерь: %s', async text => {
  const { rows, openDialogue } = await openEntries({ text })
  for (const place of [rows[0], openDialogue()]) {
    const body = place.querySelector('.dispatch-entry-text')
    expect(body.textContent).toBe(text)
    expect(body.querySelector('strong, em, del, b, img')).toBeNull()
  }
})

test('в коде пути и маски не меняются, намеренное выделение рядом с путём остаётся', async () => {
  const { rows } = await openEntries({ text: '**D:\\work\\.git** и `D:\\work\\.git tasks/*.py`\n\n```\nD:\\work\\.git __init__\n```' })
  const body = rows[0].querySelector('.dispatch-entry-text')
  expect(body.querySelector('strong').textContent).toBe('D:\\work\\.git')
  expect([...body.querySelectorAll('code')].map(code => code.textContent)).toEqual(
    ['D:\\work\\.git tasks/*.py', 'D:\\work\\.git __init__\n'])
})

test.each([
  ['D:/taskboard/ready-1440.png', 'D:\\taskboard\\ready-1440.png'],
  ['/D:/taskboard/ready-1440.png', 'D:\\taskboard\\ready-1440.png'],
  ['<D:/taskboard/отчёт 1.md>', 'D:\\taskboard\\отчёт 1.md'],
  ['D:\\taskboard\\.git\\ready.png', 'D:\\taskboard\\.git\\ready.png'],
  ['file:///C:/shots/ready.png', 'C:\\shots\\ready.png'],
  ['file:///Users/anna/ready.png', '/Users/anna/ready.png'],
  ['/home/anna/ready.png', '/home/anna/ready.png'],
  ['logs/ready.png', 'logs/ready.png'],
])('вместо ссылки на файл %s виден путь с кнопкой копирования', async (address, path) => {
  const writeText = vi.fn()
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  const { rows, openDialogue } = await openEntries({ text: `[1440 px](${address}) и [доска](http://127.0.0.1:8765/)` })
  for (const place of [() => rows[0], openDialogue]) {
    const entry = within(place())
    expect(entry.getByText('1440 px')).toBeTruthy()
    expect(entry.getByText(path)).toBeTruthy()
    expect(entry.getAllByRole('link').map(link => link.textContent)).toEqual(['доска'])
    writeText.mockClear()
    await act(async () => fireEvent.click(entry.getByRole('button', { name: `Скопировать путь ${path}` })))
    expect(writeText).toHaveBeenCalledWith(path)
  }
})

test('диалог подписывает ответы с доски, от ведущего и из Telegram', async () => {
  const { dashboard } = mockDispatcher()
  const [run] = dashboard.projects[0].runs
  run.harness = 'codex'
  run.dialogue.push(
    { kind: 'reply', id: 'r1', text: 'Ответ с доски', source: 'board', state: 'delivered' },
    { kind: 'reply', id: 'r2', text: 'Ответ ведущего', source: 'lead', state: 'delivered' },
    { kind: 'reply', id: 'r3', text: 'Ответ из чата', source: 'telegram', state: 'delivered' },
    { kind: 'question', id: 'q4', text: 'Вопрос ведущего', source: 'lead' },
    { kind: 'message', id: 'm5', text: 'Сообщение с доски', source: 'board', state: 'delivered' },
    { kind: 'message', id: 'm6', text: 'Дополнение ведущего', source: 'lead', state: 'queued' },
    { kind: 'message', id: 'm7', text: 'Опоздавшее дополнение', source: 'lead', state: 'failed' },
    { kind: 'message', id: 'm8', text: 'Исход неизвестен', source: 'lead', state: 'unknown' },
    { kind: 'reply', id: 'r9', text: 'Ответ на прежний вопрос', question_version: 4, state: 'failed' })
  const dialog = await openDispatcher()
  fireEvent.click(dialog.getByRole('radio', { name: 'Диалог' }))
  const thread = within(dialog.getByRole('list', { name: 'Диалог с исполнителем' }))
  const header = text => thread.getByText(text).closest('li').firstElementChild
  expect(header('Подтверждаете правку?').textContent).toBe('Исполнительвопрос')
  expect(header('Ответ с доски').textContent).toBe('Вы✓')
  expect(header('Ответ из чата').textContent).toBe('Вы✓Из Telegram')
  expect(header('Сообщение с доски').textContent).toBe('Вы✓')
  expect(header('Дополнение ведущего').textContent).toBe('Ведущийожидает доставки')
  expect(header('Опоздавшее дополнение').textContent).toBe('Ведущийне доставлено')
  expect(header('Исход неизвестен').textContent).toBe('Ведущийнеизвестно, дошло ли')
  expect(header('Ответ на прежний вопрос').textContent).toBe('ВыCodex отклонил ответ')
  expect(header('Ответ ведущего').textContent).toBe('Ведущий✓')
  for (const text of ['Ответ ведущего', 'Вопрос ведущего']) {
    expect(thread.getByText(text).closest('li').className).toBe('thread-entry role-lead')
  }
  for (const text of ['Ответ с доски', 'Ответ из чата', 'Ответ ведущего', 'Сообщение с доски']) {
    expect(within(header(text)).getByRole('img', { name: 'Доставлено' }).title).toBe('Доставлено')
  }
})

test('в диалоге диспетчера видны время, день и цвета меню те же, что в карточке', async () => {
  const { dashboard } = mockDispatcher()
  const [run] = dashboard.projects[0].runs
  const at = new Date(new Date().getFullYear(), 2, 5, 23, 26)
  run.dialogue[0].occurred_at = at.toISOString()
  const dialog = await openDispatcher()
  fireEvent.click(dialog.getByRole('radio', { name: 'Диалог' }))
  const thread = within(dialog.getByRole('list', { name: 'Диалог с исполнителем' }))
  expect(thread.getByText('5 марта')).toBeTruthy()
  expect(thread.getByText('23:26').title).toContain(`5 марта ${at.getFullYear()}`)
  fireEvent.click(dialog.getByRole('button', { name: 'Действия с сообщением' }))
  expect(dialog.getByRole('button', { name: 'Отправить без закрытия вопроса' }).className).not.toContain('amber')
  expect(dialog.getByRole('button', { name: 'Ответить на вопрос' }).className).toContain('amber')
  // Панель не перекрашивает кнопки формы поверх общего вида
  const css = readFileSync('src/components/DispatcherPanel.css', 'utf-8')
  expect(css).not.toMatch(/\.dispatcher-dialogue form/)
})

test('значок в шапке диалога меняется с выбором чата и совпадает с «Участниками»', async () => {
  mockDispatcher()
  const dialog = await openDispatcher()
  const people = dialog.getByRole('region', { name: 'Участники' })
  const personIcon = (name) => within(people).getByText(name).parentElement.querySelector('svg')
  fireEvent.click(dialog.getByRole('radio', { name: 'Диалог' }))
  const chat = dialog.getByRole('combobox', { name: 'Чат' })
  const chatIcon = () => chat.closest('label').querySelector('svg')
  for (const [value, name, color] of [['executor', 'Исполнитель', 'role-executor'], ['lead', 'Ведущий', 'role-lead']]) {
    fireEvent.change(chat, { target: { value } })
    expect(chatIcon().outerHTML).toBe(personIcon(name).outerHTML)
    expect(chatIcon().classList.contains(color)).toBe(true)
    expect(chatIcon().getAttribute('aria-hidden')).toBe('true')
  }
  expect(personIcon('Ведущий').innerHTML).not.toBe(personIcon('Исполнитель').innerHTML)
})

test('подсказки диспетчера используют SVG, шапка скрывает отчёт, сохраняя вопрос и причину остановки', async () => {
  const { dashboard } = mockDispatcher()
  const [first, ready] = dashboard.projects[0].runs
  ready.checks = 'Технический отчёт'
  ready.detail = 'Отчёт о сдаче'
  dashboard.projects[0].runs.push({ ...first, run_id: 12, title: 'Остановка', question: null,
    display_state: 'interrupted', detail: 'Прервалась связь' })
  const panel = await openDispatcher()
  for (const name of ['Кого учитывает счётчик', 'О режиме запуска', 'О событиях поручения']) {
    expect(panel.getByRole('button', { name }).querySelector('svg')).toBeTruthy()
  }
  expect(panel.getByText('Подтверждаете правку?')).toBeTruthy()
  fireEvent.click(panel.getByRole('button', { name: /Другой этап работы/ }))
  expect(panel.queryByText(/отчёт/i)).toBeNull()
  expect(panel.getByRole('button', { name: 'Открыть карточку' })).toBeTruthy()
  fireEvent.click(panel.getByRole('button', { name: /Остановка/ }))
  expect(panel.getByText('Прервалась связь')).toBeTruthy()
})

test.each(['working', 'interrupted'])('кольцо из 20 этапов — %s, навигация, выбор и Esc', async status => {
  const { dashboard } = mockDispatcher()
  const run = dashboard.projects[0].runs[0]
  run.stages = Array.from({ length: 20 }, (_, i) => ({
    id: String(i), label: 'Шаг ' + (i + 1), status: i < 17 ? 'done' : i === 17 ? status : 'future',
    occurred_at: i < 18 ? '2026-12-10T12:00:00Z' : null,
  }))
  run.events = [{ id: 1, stage: '16', text: 'Событие шага 17' }]
  run.stages[16].qualifier = 'Вернули на доработку'
  const panel = await openDispatcher()
  const stack = panel.getByRole('button', { name: /Все этапы.*16/ })
  fireEvent.click(stack)
  const ring = within(screen.getByRole('dialog', { name: 'Все этапы поручения' }))
  expect(ring.getAllByRole('button', { name: /^Этап / })).toHaveLength(20)
  const current = ring.getByRole('button', { name: /^Этап 18,/ })
  expect(document.activeElement).toBe(current)
  fireEvent.keyDown(current, { key: 'ArrowRight' })
  expect(document.activeElement.getAttribute('aria-disabled')).toBe('true')
  fireEvent.click(document.activeElement)
  expect(ring.getByText('Шаг 19')).toBeTruthy()
  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  expect(document.activeElement).toBe(stack)
  fireEvent.click(stack)
  fireEvent.click(screen.getByRole('button', { name: /^Этап 17,/ }))
  expect(panel.getByText('Событие шага 17')).toBeTruthy()
  expect(within(stack).getByText('Шаг 17')).toBeTruthy()
  expect(within(stack).getByText('Вернули на доработку')).toBeTruthy()
  expect(stack.querySelector('time').dateTime).toBe(run.stages[16].occurred_at)
  expect(stack.title).toContain('Пройдено')
  expect(stack.title).toContain('Вернули на доработку')
  expect(screen.queryByRole('dialog', { name: 'Все этапы поручения' })).toBeNull()
})

test('кольцо отличает выбор на линии и в стопке от фокуса и наведения', async () => {
  const { dashboard } = mockDispatcher()
  const run = dashboard.projects[0].runs[0]
  run.stages.splice(1, 0, { id: 'early', label: 'Подготовка', status: 'done' })
  const panel = await openDispatcher()
  const stack = panel.getByRole('button', { name: /Все этапы/ })
  const openRing = () => {
    fireEvent.click(stack)
    return within(screen.getByRole('dialog', { name: 'Все этапы поручения' }))
  }
  function expectSelection(ring, number) {
    const marked = ring.getAllByRole('button', { pressed: true })
    expect(marked).toHaveLength(1)
    expect(marked[0].textContent).toBe(String(number))
    expect(marked[0].querySelector('svg')).toBeTruthy()
  }
  fireEvent.click(panel.getByRole('button', { name: /Запуск Пройдено/ }))
  let ring = openRing()
  expectSelection(ring, 1)
  fireEvent.keyDown(document.activeElement, { key: 'ArrowRight' })
  expect(document.activeElement.textContent).toBe('2')
  fireEvent.pointerEnter(ring.getByRole('button', { name: /^Этап 3,/ }))
  expectSelection(ring, 1)
  fireEvent.click(ring.getByRole('button', { name: /^Этап 2,/ }))
  ring = openRing()
  expectSelection(ring, 2)
  fireEvent.keyDown(document.activeElement, { key: 'ArrowRight' })
  expectSelection(ring, 2)
  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  expectSelection(openRing(), 2)
  expect(document.activeElement.textContent).toBe('2')
})

test('до ответа о проектах шапка показывает загрузку', async () => {
  let reply
  const pendingProjects = new Promise((resolve) => { reply = resolve })
  mockNetwork({ active: project, pendingProjects })
  await act(async () => { render(<App />) })

  try {
    expect(header().queryByText(noProject)).toBeNull()
    expect(header().getByText(loading)).toBeTruthy()
    expect(boardArea().getByText(boardLoading)).toBeTruthy()
    expect(boardArea().queryByText(boardUnavailable)).toBeNull()
  } finally {
    await act(async () => {
      reply(jsonResponse({ active: project.name, projects: [project] }))
    })
  }
})

test('после ответа с выбранным проектом шапка показывает его имя', async () => {
  mockNetwork({ active: project })
  await act(async () => { render(<App />) })

  expect(header().getByText(project.name)).toBeTruthy()
  expect(header().queryByText(loading)).toBeNull()
})

test('после ответа без выбранного проекта шапка сообщает об этом', async () => {
  mockNetwork()
  await act(async () => { render(<App />) })

  expect(header().getByText(noProject)).toBeTruthy()
  expect(header().queryByText(loading)).toBeNull()
  expect(boardArea().getByText(/Нет активного проекта/)).toBeTruthy()
})

test('до получения доски видно сообщение о загрузке, после ответа видна колонка', async () => {
  let reply
  const boardResponse = new Promise((resolve) => { reply = resolve })
  mockNetwork({ active: project, boardResponse })
  await act(async () => { render(<App />) })

  try {
    expect(header().getByText(project.name)).toBeTruthy()
    expect(boardArea().getByText(boardLoading)).toBeTruthy()
    expect(boardArea().queryByText(boardUnavailable)).toBeNull()
  } finally {
    await act(async () => {
      reply(jsonResponse({ columns: [{ title: 'Бэклог', status: 'backlog', groups: [] }] }))
    })
  }

  expect(boardArea().getByText('Бэклог')).toBeTruthy()
  expect(boardArea().queryByText(boardLoading)).toBeNull()
})

test('при ошибке загрузки доска сообщает, что недоступна', async () => {
  mockNetwork({ active: project, boardResponse: { ok: false, statusText: 'Ошибка загрузки' } })
  await act(async () => { render(<App />) })

  expect(boardArea().getByText(boardUnavailable)).toBeTruthy()
  expect(boardArea().queryByText(boardLoading)).toBeNull()
})

test.each([
  ['S', 'emerald', 'мелкая правка, один заход'],
  ['M', 'sky', 'обычная задача на сессию'],
  ['L', 'amber', 'несколько сессий, лучше с планом'],
  ['XL', 'rose', 'стоит разбить на задачи'],
])('превью окрашивает размер %s в цвет списка выбора', async (size, color, hint) => {
  mockNetwork({
    active: project,
    boardResponse: jsonResponse({
      columns: [{ title: 'To Do', status: 'todo', groups: [{
        tasks: [{ id: 'TASK-042', title: 'Пример', size }],
      }] }],
    }),
  })
  await act(async () => { render(<App />) })
  const mark = boardArea().getByTitle(`Размер: ${size} — ${hint}`)
  expect(mark.classList.contains(`text-${color}-400`)).toBe(true)
})

test('на открытой доске метка поручения сменяется в одном обновлении', async () => {
  let dispatch = { dispatch_running: true }
  let status = 'development'
  const changed = mockNetwork({
    active: project,
    boardResponse: {
      ok: true,
      json: async () => ({
        config: { autonomy_enabled: true },
        columns: [{ title: status === 'testing' ? 'На проверке' : 'В работе', status, groups: [{
          tasks: [{ id: 'TASK-042', title: 'Поручение', ...dispatch }],
        }] }],
      }),
    },
  })
  await act(async () => { render(<App />) })
  const dispatchLabels = /^(Нужен ваш ответ|В работе|Готово к проверке|Ход остановился)$/
  const visibleLabels = () => boardArea().queryAllByText(dispatchLabels, { selector: '.dispatch-tone' }).map(mark => mark.textContent.trim())
  expect(visibleLabels()).toEqual(['В работе'])

  dispatch = { dispatch_running: true, dispatch_question: true }
  await act(async () => changed())
  expect(visibleLabels()).toHaveLength(1)
  expect(boardArea().getByText('Нужен ваш ответ')).toBeTruthy()

  dispatch = { dispatch_running: true, dispatch_reply_delivery: 'delivered' }
  await act(async () => changed())
  expect(boardArea().getByText('Ответ передан')).toBeTruthy()
  expect(visibleLabels()).toHaveLength(0)

  dispatch = { dispatch_reply_delivery: 'delivered', dispatch_reply_interrupted: true }
  await act(async () => changed())
  expect(boardArea().getByText('Ход прервался · Ответ передан')).toBeTruthy()

  dispatch = { dispatch_running: true }
  await act(async () => changed())
  expect(visibleLabels()).toEqual(['В работе'])

  status = 'testing'
  dispatch = { dispatch_ready: true }
  await act(async () => changed())
  expect(visibleLabels()).toHaveLength(1)
  expect(boardArea().getByText('Готово к проверке')).toBeTruthy()
})

test('превью показывает, у кого идёт интеграция и кто её ждёт', async () => {
  mockNetwork({
    active: project,
    boardResponse: jsonResponse({
      config: { autonomy_enabled: true },
      columns: [{ title: 'В работе', status: 'development', groups: [{ tasks: [
        { id: 'TASK-041', title: 'Первая', dispatch_running: true, dispatch_integration: 'active' },
        { id: 'TASK-042', title: 'Вторая', dispatch_integration: 'waiting' },
        { id: 'TASK-043', title: 'Третья', dispatch_question: true, dispatch_integration: 'waiting' },
      ] }] }],
    }),
  })
  await act(async () => { render(<App />) })
  const labels = /^(Нужен ваш ответ|В работе|Идёт интеграция|Ждёт интеграции)$/
  expect(boardArea().getAllByText(labels, { selector: '.dispatch-tone' }).map(mark => mark.textContent))
    .toEqual(['Идёт интеграция', 'Ждёт интеграции', 'Нужен ваш ответ'])
})

test('панель диспетчера называет место в очереди и объясняет, что происходит при интеграции', async () => {
  const { dashboard } = mockDispatcher()
  const [first, second] = dashboard.projects[0].runs
  Object.assign(first, { question: null, dialogue: [], state: 'idle', display_state: 'idle',
                         integration: { state: 'waiting', position: 1, holder: 'TASK-009' } })
  Object.assign(second, { state: 'running', display_state: 'running',
                          integration: { state: 'active', position: 0, holder: 'TASK-009', branch: 'release/next' } })
  const panel = await openDispatcher()
  expect(panel.getAllByText('Ждёт интеграции').length).toBeGreaterThan(0)
  expect(panel.getAllByText('Идёт интеграция').length).toBeGreaterThan(0)
  expect(panel.getByText('Место в очереди на интеграцию: 1. Сейчас идёт интеграция TASK-009.')).toBeTruthy()
  fireEvent.click(panel.getByRole('button', { name: /Другой этап работы/ }))
  expect(panel.getByText('Исполнитель объединяет правки с release/next и проверяет их.')).toBeTruthy()
})

test('метка остановки поручения исчезает независимо от меток задачи', async () => {
  let dispatch = { dispatch_recovery: true }
  const changed = mockNetwork({
    active: project,
    boardResponse: {
      ok: true,
      json: async () => ({
        config: { autonomy_enabled: true },
        columns: [{ title: 'В работе', status: 'development', groups: [{
          tasks: [{
            id: 'TASK-042', title: 'Поручение', stalled: true,
            blocked_by: ['TASK-013'], paused: 'Ждём публикации', ...dispatch,
          }],
        }] }],
      }),
    },
  })
  await act(async () => { render(<App />) })
  const dispatchLabels = /^(Нужен ваш ответ|В работе|Готово к проверке|Ход остановился)$/
  expect(boardArea().queryAllByText(dispatchLabels, { selector: '.dispatch-tone' })).toHaveLength(1)
  expect(boardArea().getByText('Ход остановился')).toBeTruthy()

  dispatch = {}
  await act(async () => changed())
  expect(boardArea().queryAllByText(dispatchLabels, { selector: '.dispatch-tone' })).toHaveLength(0)
  expect(boardArea().getByTitle('Ждёт: TASK-013')).toBeTruthy()
  expect(boardArea().getByTitle('Пауза: Ждём публикации')).toBeTruthy()
})

test('метки блокировки и паузы обновляются на открытой доске', async () => {
  let stall = { stalled: true, blocked_by: ['TASK-013', 'TASK-016'] }
  const changed = mockNetwork({
    active: project,
    boardResponse: {
      ok: true,
      json: async () => ({
        columns: [{ title: 'To Do', status: 'todo', groups: [{
          tasks: [{ id: 'TASK-014', title: 'Зависимая', ...stall }],
        }] }],
      }),
    },
  })
  await act(async () => { render(<App />) })
  expect(boardArea().getByTitle('Ждёт: TASK-013, TASK-016')).toBeTruthy()

  stall = { stalled: true, blocked_by: ['TASK-016'] }
  await act(async () => changed())
  expect(boardArea().queryByTitle('Ждёт: TASK-013, TASK-016')).toBeNull()
  expect(boardArea().getByTitle('Ждёт: TASK-016')).toBeTruthy()

  stall = { stalled: true, paused: 'Ждём публикации' }
  await act(async () => changed())
  expect(boardArea().queryByTitle('Ждёт: TASK-016')).toBeNull()
  expect(boardArea().getByTitle('Пауза: Ждём публикации')).toBeTruthy()

  stall = {}
  await act(async () => changed())
  expect(boardArea().queryByTitle('Пауза: Ждём публикации')).toBeNull()
  expect(boardArea().getByText('Зависимая')).toBeTruthy()

  stall = { stalled: true, blocked_by: ['TASK-013'] }
  await act(async () => changed())
  expect(boardArea().getByTitle('Ждёт: TASK-013')).toBeTruthy()
})

test('метка выполнения поручения обновляется на превью без перезагрузки', async () => {
  let running = false
  const changed = mockNetwork({
    active: project,
    boardResponse: {
      ok: true,
      json: async () => ({
        columns: [{ title: 'В работе', status: 'development', groups: [{
          tasks: [
            { id: 'TASK-042', title: 'Поручение', dispatch_running: running },
            { id: 'TASK-043', title: 'Другая задача' },
          ],
        }] }],
      }),
    },
  })
  await act(async () => { render(<App />) })
  expect(boardArea().getByText('Поручение')).toBeTruthy()
  expect(boardArea().queryByText('В работе', { selector: '.dispatch-tone' })).toBeNull()
  running = true
  await act(async () => changed())
  const task = boardArea().getByRole('button', { name: /Поручение/ })
  expect(within(task).getByText('В работе', { selector: '.dispatch-tone' })).toBeTruthy()
  expect(boardArea().getAllByText('В работе', { selector: '.dispatch-tone' })).toHaveLength(1)
  running = false
  await act(async () => changed())
  expect(boardArea().queryByText('В работе', { selector: '.dispatch-tone' })).toBeNull()
})

test('готовность появляется на превью без перезагрузки и исчезает после проверки', async () => {
  let ready = false
  let status = 'testing'
  const changed = mockNetwork({
    active: project,
    boardResponse: {
      ok: true,
      json: async () => ({
        config: { autonomy_enabled: true },
        columns: [{ title: 'На проверке', status, groups: [{
          tasks: [{ id: 'TASK-042', title: 'Пример', dispatch_ready: ready }],
        }] }],
      }),
    },
  })
  await act(async () => { render(<App />) })
  expect(boardArea().queryByText('Готово к проверке')).toBeNull()
  ready = true
  await act(async () => changed())
  expect(boardArea().getByText('Готово к проверке')).toBeTruthy()
  ready = false
  status = 'done'
  await act(async () => changed())
  expect(boardArea().queryByText('Готово к проверке')).toBeNull()
})

test('из шапки открываются сведения о Taskmark, Escape закрывает окно', async () => {
  mockNetwork({ active: project, version: '1.42.0' })
  await act(async () => { render(<App />) })

  fireEvent.click(header().getByRole('button', { name: 'О проекте' }))

  const about = within(screen.getByRole('dialog', { name: 'О проекте' }))
  expect(about.getByText('Taskmark')).toBeTruthy()
  expect(about.getByText('Версия 1.42.0')).toBeTruthy()
  expect(about.getByRole('link', { name: 'Исходный код' }).href)
    .toBe('https://github.com/3al/taskmark')
  expect(about.getByText(/^Бесплатно для людей и компаний любого размера, включая автономный режим/)).toBeTruthy()
  expect(about.getByText(/^Нельзя коммерчески предлагать другим/)).toBeTruthy()
  expect(about.getByText(/условия следующих версий могут отличаться/)).toBeTruthy()
  const license = about.getByRole('button', { name: 'Business Source License 1.1' })
  await act(async () => { fireEvent.click(license) })
  const text = await about.findByRole('region', { name: 'Текст лицензии' })
  // Параметры — отдельные абзацы, обязательства — список: отступ в файле сделал бы из них код
  const paragraphs = [...text.querySelectorAll('p')].map((p) => p.textContent)
  for (const name of ['Licensor', 'Licensed Work', 'Additional Use Grant', 'Change Date', 'Change License']) {
    expect(paragraphs.filter((p) => p.startsWith(`${name}: `))).toHaveLength(1)
  }
  expect(within(text).getAllByRole('listitem')).toHaveLength(4)
  expect(text.querySelector('pre')).toBeNull()
  expect(about.queryByRole('link', { name: 'Исходный код' })).toBeNull()

  fireEvent.click(about.getByRole('button', { name: 'Назад к сведениям о проекте' }))
  expect(about.queryByRole('region', { name: 'Текст лицензии' })).toBeNull()
  expect(about.getByText('Taskmark')).toBeTruthy()
  expect(about.getByText('Поддержать проект')).toBeTruthy()
  expect(about.getByRole('link', { name: 'Исходный код' }).href)
    .toBe('https://github.com/3al/taskmark')

  fireEvent.keyDown(window, { key: 'Escape' })
  expect(screen.queryByRole('dialog', { name: 'О проекте' })).toBeNull()
})

test('окно без сведений о версии и логотипе показывает информацию и поддержку', async () => {
  mockNetwork()
  await act(async () => { render(<App />) })

  fireEvent.click(header().getByRole('button', { name: 'О проекте' }))

  const about = within(screen.getByRole('dialog', { name: 'О проекте' }))
  expect(about.getByText('Taskmark')).toBeTruthy()
  expect(about.queryByText(/^Версия /)).toBeNull()
  expect(about.getByRole('link', { name: /CloudTips/ })).toBeTruthy()
})

test('CloudTips первый и доступен с QR-кодом, открытие окна не вызывает запросов', async () => {
  mockNetwork({ active: project })
  await act(async () => { render(<App />) })
  fetch.mockClear()

  await act(async () => {
    fireEvent.click(header().getByRole('button', { name: 'О проекте' }))
  })

  const about = within(screen.getByRole('dialog', { name: 'О проекте' }))
  const cloudTips = about.getByRole('link', { name: /CloudTips/ })
  const boosty = about.getByRole('link', { name: /Boosty/ })
  expect(cloudTips.href).toBe('https://pay.cloudtips.ru/p/e9624676')
  expect(boosty.href).toBe('https://boosty.to/3al/donate')
  expect(cloudTips.compareDocumentPosition(boosty) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(about.getByRole('img', { name: 'QR-код CloudTips' }).getAttribute('src')).toBeTruthy()
  expect(fetch).not.toHaveBeenCalled()
})

test('панель показывает ход исполнителя и пометку в списке поручений', async () => {
  const { dashboard } = mockDispatcher()
  const now = Date.now() / 1000
  const activity = { started: now - 1445, acted: now - 1085, checked: now, command: 'полный прогон тестов',
    programs: true, mark: 'long' }
  Object.assign(dashboard.projects[0].runs[0], { state: 'running', display_state: 'running', question: null, activity })
  const panel = await openDispatcher()
  expect(panel.getByText('Работает 24 мин, последнее действие 18 мин назад: полный прогон тестов')).toBeTruthy()
  expect(panel.getAllByText('Долгая команда')).toHaveLength(2)
  expect(panel.getByText('Программы команды работают.')).toBeTruthy()
})

test('панель пишет о свежем действии «только что»', async () => {
  const { dashboard } = mockDispatcher()
  const now = Date.now() / 1000
  Object.assign(dashboard.projects[0].runs[0], { state: 'running', display_state: 'running', question: null,
    activity: { started: now - 20, acted: now - 5, checked: now, command: null, programs: null, mark: null } })
  const panel = await openDispatcher()
  expect(panel.getByText('Работает меньше минуты, последнее действие только что')).toBeTruthy()
})

test('остановка выдачи показывает среду, причины, действие и полный список файлов', async () => {
  const { dashboard } = mockDispatcher()
  const project = dashboard.projects[0]
  project.environment_problems = [{
    harness: 'Codex',
    reasons: ['Не хватает: a, b, c, d, e.', 'Повреждены: set_status.py.'],
    hints: ['Исправьте файл и повторите.'],
  }]
  const panel = await openDispatcher()
  expect(panel.getByText('Новые задачи для Codex не запустятся')).toBeTruthy()
  expect(panel.getByText(/Не хватает: a, b, c и ещё 2/)).toBeTruthy()
  expect(panel.getByText('Повреждены: set_status.py.')).toBeTruthy()
  expect(panel.getByText('Исправьте файл и повторите.')).toBeTruthy()
  act(() => panel.getByRole('button', { name: 'Все файлы' }).focus())
  expect(hintText()).toContain('Не хватает: a, b, c, d, e.')
  project.environment_problems = []
  await waitFor(() => expect(panel.queryByText(/не запустятся/)).toBeNull(), { timeout: 6000 })
}, 10000)

test('ждущее обновление окружения видно под названием проекта, пока баннер не применён', async () => {
  const { dashboard } = mockDispatcher()
  dashboard.projects[0].update_waiting = { Скрипты: ['set_status.py'], Хуки: ['claude/work-hint.py'] }
  const panel = await openDispatcher()
  expect(panel.getByText('Обновление окружения ждёт')).toBeTruthy()
  act(() => panel.getByRole('button', { name: 'Об обновлении окружения' }).focus())
  expect(hintText()).toMatch(/Работе не мешает.*баннере на доске проекта/)
  expect(hintText()).toContain('Скрипты: set_status.py')
  expect(hintText()).toContain('Хуки: claude/work-hint.py')
  dashboard.projects[0].update_waiting = null
  await waitFor(() => expect(panel.queryByText('Обновление окружения ждёт')).toBeNull(), { timeout: 6000 })
}, 10000)

test('Ждут вас — вопрос, препятствие и сдачи по времени, без автоматического ожидания', async () => {
  const { dashboard } = mockDispatcher()
  const p = dashboard.projects[0]
  const [question, ready] = p.runs
  question.display_state = 'question'
  p.autonomy = false
  Object.assign(ready, { waiting_since: '2026-01-02T03:04:00Z' })
  p.runs.unshift({ ...ready, task_id: 'TASK-010', run_id: 10, waiting_since: '2026-01-03T03:04:00Z' },
    { ...ready, task_id: 'TASK-011', run_id: 11, state: 'idle', display_state: 'idle', obstacle: 'Нет доступа' },
    { ...ready, task_id: 'TASK-012', run_id: 12, state: 'idle', display_state: 'limit', recovery: { reason: 'limit' } })
  const panel = await openDispatcher()
  const list = within(panel.getByRole('region', { name: 'Ждут вас' }))
  expect(list.getByText('Ждут вас: 4')).toBeTruthy()
  expect(list.getAllByRole('button').map(el => el.textContent.slice(0, 8))).toEqual(['TASK-007', 'TASK-011', 'TASK-009', 'TASK-010'])
  expect(panel.getByText(/Автономный режим выключен/)).toBeTruthy()
  fireEvent.click(list.getByRole('button', { name: /TASK-011/ }))
  expect(panel.getByText('Нет доступа')).toBeTruthy()
  expect(panel.getByText('Нужно ваше решение')).toBeTruthy()
  const first = list.getByRole('button', { name: /TASK-007/, description: 'Проверить руководство' })
  expect(first.title).toBe('Проверить руководство')
  fireEvent.click(first)
  await waitFor(() => expect(document.activeElement.tagName).toBe('TEXTAREA'))
})

test('все состояния совпадают по цвету на плашке, в сводке и в списке «Ждут вас»', async () => {
  const { dashboard } = mockDispatcher()
  const project = dashboard.projects[0]
  const [sample] = project.runs
  const cases = [
    ['queued', 'В очереди на запуск', 'neutral', '1 ждёт'],
    ['starting', 'Запускается', 'blue', '1 работает'],
    ['running', 'В работе', 'blue', '1 работает'],
    ['running', 'На доработке', 'blue', '1 работает', false, { revision: true }],
    ['idle', 'Ждёт следующего шага', 'neutral', '1 ждёт'],
    ['suspended', 'Приостановлено', 'neutral', '1 ждёт'],
    ['returning', 'Ожидает доработки', 'neutral', '1 ждёт'],
    ['return_failed', 'Доработка не началась', 'red', '1 остановка', true, { state: 'ready' }],
    ['unknown', 'Состояние неизвестно', 'neutral', '1 ждёт'],
    ['reconcile', 'Уточняем состояние', 'neutral', '1 ждёт'],
    ['reconcile', 'Уточняем состояние', 'neutral', '1 ждёт', false, { next_probe: 2000000000 }],
    ['question', 'Нужен ваш ответ', 'amber', '1 вопрос', true, { question: 'Продолжать?' }],
    ['input', 'Ждёт ввода', 'amber', '1 требует внимания', true],
    ['interrupted', 'Ход прервался', 'red', '1 остановка', true, { recovery: { owner: 'human' } }],
    ['stopped', 'Ход остановлен', 'amber', '1 требует внимания', true, { recovery: { owner: 'human' } }],
    ['limit', 'Лимит исчерпан', 'red-outline', '1 стоит: лимит исчерпан', false, { recovery: { owner: 'dispatcher' } }],
    ['limit', 'Лимит · ждёт вас', 'amber', '1 требует внимания', true, { recovery: { owner: 'human' } }],
    ['limit_wait', 'Ждёт лимита', 'red-outline', '1 стоит: лимит исчерпан'],
    ['network', 'Ждёт сети', 'red-outline', '1 стоит: нет сети'],
    ['obstacle', 'Есть препятствие', 'red', '1 остановка', true, { state: 'idle', obstacle: 'Нет доступа' }],
    ['failed', 'Запуск остановлен', 'red', '1 остановка', true],
    ['halted', 'Ход остановился', 'red', '1 остановка', true, { state: 'idle', detail: 'Работа не запустилась' }],
    ['reply_failed', 'Ответ не доставлен', 'red', '1 остановка', true, { reply_delivery: 'failed' }],
    ['ready', 'Готово к проверке', 'green', '1 готово к проверке', true],
    ['working', 'В работе', 'blue', '1 работает'],
    ['waiting', 'Ждёт ответа', 'amber', '1 вопрос', true, { question: 'Продолжать?' }],
    ['running', 'Идёт интеграция', 'blue', '1 работает', false, { integration: { state: 'active' } }],
    ['running', 'Ждёт интеграции', 'neutral', '1 ждёт', false, { integration: { state: 'waiting' } }],
    ['place', 'Ждёт TASK-007', 'neutral', '1 ждёт', false, { waits: { kind: 'place', task_id: 'TASK-007' } }],
    ['reply_pending', 'Ответ ожидает доставки', 'neutral', '1 ждёт', false, { reply_delivery: 'pending' }],
    ['running', 'Ответ передан', 'blue', '1 работает', false, { reply_delivery: 'delivered' }],
  ]
  project.runs = cases.map(([state, , , , , fields], index) => ({
    ...sample, run_id: 100 + index, task_id: `TASK-${100 + index}`, title: `Работа №${index + 1}`,
    state, display_state: state, question: null, can_reply: false, ...fields,
    participants: [{ ...sample.participants[0], session_id: `lead-${index}`, name: `Ведущий №${index + 1}` }],
  }))

  const panel = await openDispatcher()
  fireEvent.click(panel.getByText('По ведущим'))
  const waiting = within(panel.getByRole('region', { name: 'Ждут вас' }))
  for (const [index, [, label, tone, count, inWaiting]] of cases.entries()) {
    const run = project.runs[index]
    const row = panel.getByRole('button', { name: new RegExp(run.task_id), pressed: index === 0 })
      .closest('.dispatcher-assignment')
    const badge = within(row).getByText(label)
    expect(badge.dataset.tone, run.title).toBe(tone)
    const summary = row.closest('.dispatcher-leader').querySelector('.dispatcher-leader-count')
    expect(within(summary).getByText(count).closest('[data-tone]').dataset.tone, run.title).toBe(tone)
    const entry = waiting.queryByRole('button', { name: new RegExp(run.task_id) })
    if (inWaiting) expect(within(entry).getByText(label).dataset.tone, run.title).toBe(tone)
    else expect(entry, run.title).toBeNull()
  }
})

test('сводка объединяет простой по причине и сроку, отмена лимита требует действия', async () => {
  const { dashboard, changed } = mockDispatcher()
  const project = dashboard.projects[0]
  const [sample] = project.runs
  vi.spyOn(Date, 'now').mockReturnValue(new Date(2026, 11, 31, 23, 50).getTime())
  const today = new Date(2026, 11, 31, 23, 59, 41).getTime() / 1000
  const after = days => new Date(2026, 11, 31 + days, 0, 10, 59).getTime() / 1000
  const limit = { state: 'idle', question: null, display_state: 'limit', recovery: { owner: 'dispatcher' } }
  project.runs = [
    { ...limit, limit_until: today, next_probe: today },
    { ...limit, display_state: 'limit_wait', waits: { kind: 'limit', until: today } },
    ...[1, 2, 5, 21].map(days => ({ ...limit, limit_until: after(days), next_probe: after(days) })),
    { ...limit, limit_until: null, next_probe: today },
    { ...limit, display_state: 'network', recovery: null, next_probe: today },
  ].map((fields, index) => ({ ...sample, run_id: 100 + index, task_id: `TASK-${100 + index}`, ...fields }))

  try {
    const panel = await openDispatcher()
    fireEvent.click(panel.getByText('По ведущим'))
    const summary = within(panel.getByText('План работ').closest('summary'))
    const rows = () => summary.queryAllByText(/стоит:|стоят:/).map(label => {
      const group = label.closest('[data-tone]')
      expect(group.dataset.tone).toBe('red-outline')
      return [label.textContent, group.querySelector('.dispatcher-leader-stop-time')?.textContent]
    })
    expect(rows()).toEqual([
      ['2 стоят: лимит исчерпан', 'вернётся в 23:59'],
      ['1 стоит: лимит исчерпан', 'вернётся завтра в 00:10'],
      ['1 стоит: лимит исчерпан', 'вернётся 02.01 в 00:10, через 2 дня'],
      ['1 стоит: лимит исчерпан', 'вернётся 05.01 в 00:10, через 5 дней'],
      ['1 стоит: лимит исчерпан', 'вернётся 21.01 в 00:10, через 21 день'],
      ['1 стоит: лимит исчерпан', undefined],
      ['1 стоит: нет сети', 'повтор в 23:59'],
    ])
    fireEvent.click(panel.getByRole('button', { name: /TASK-105/, pressed: false }))
    expect(within(panel.getByRole('article')).getByText('Лимит вернётся 21.01 в 00:10, через 21 день, затем работа продолжится сама.')).toBeTruthy()

    expect(panel.queryByRole('region', { name: 'Ждут вас' })).toBeNull()
    Object.assign(project.runs[0], { recovery: { owner: 'human' }, limit_until: null, next_probe: null })
    await act(async () => changed())
    const waiting = within(await panel.findByRole('region', { name: 'Ждут вас' }))
    expect(waiting.getByText('Лимит · ждёт вас').dataset.tone).toBe('amber')
    expect(summary.getByText('1 требует внимания').closest('[data-tone]').dataset.tone).toBe('amber')
    expect(rows()[0]).toEqual(['1 стоит: лимит исчерпан', 'вернётся в 23:59'])
  } finally {
    vi.restoreAllMocks()
  }
})

test.each(['По задачам', 'По ведущим'])('%s: отдельные поручения меняют порядок без потери выбора', async grouping => {
  const { dashboard, changed } = mockDispatcher()
  const p = dashboard.projects[0]
  const [work, ready] = p.runs
  Object.assign(work, { question: null, display_state: 'running' })
  const waiting = { ...work, run_id: 14, task_id: 'TASK-014', title: 'Ждущая задача', display_state: 'returning' }
  p.runs = [ready, waiting, work]
  const panel = await openDispatcher()
  fireEvent.click(panel.getByText(grouping))
  const rows = () => panel.getAllByRole('button', { name: /Ждущая задача|Проверить руководство|Другой этап работы/ })
  expect(rows()[0].getAttribute('aria-pressed')).toBe('false')
  fireEvent.click(rows()[0])
  waiting.display_state = 'running'
  work.display_state = 'returning'
  await act(async () => changed())
  await waitFor(() => expect(rows()[1].getAttribute('aria-pressed')).toBe('true'))
  expect(panel.getByRole('heading', { name: 'Проверить руководство' })).toBeTruthy()
})

test('Остановку разбирает ведущий, затем ожидание проверки заканчивается', async () => {
  const { dashboard, changed } = mockDispatcher()
  const p = dashboard.projects[0]
  const run = p.runs[0]
  Object.assign(run, { question: null, state: 'idle', obstacle: 'Нет доступа\nОшибка 403', recovery: { owner: 'lead' } })
  const panel = await openDispatcher()
  expect(panel.getByText('Разбирается ведущий')).toBeTruthy()
  expect(panel.getByText('Ошибка 403').closest('details').open).toBe(false)
  expect(panel.getByText('Ждут вас: 1')).toBeTruthy()
  p.runs.pop()
  Object.assign(run, { state: 'running', recovery: null, obstacle: null })
  await act(async () => changed())
  await waitFor(() => expect(panel.queryByRole('region', { name: 'Ждут вас' })).toBeNull())
  expect(panel.queryByText('Нет доступа')).toBeNull()
})

test.each([
  ['сдача', { state: 'ready' }, 'Готово к проверке'],
  ['неудачный возврат', { state: 'ready', display_state: 'return_failed' }, 'Доработка не началась'],
  ['вопрос', { question: 'Продолжать?', display_state: 'question' }, 'Нужен ваш ответ'],
  ['ответ не доставлен', { question: 'Продолжать?', reply_delivery: 'failed', display_state: 'reply_failed' }, 'Ответ не доставлен'],
  ['прерывание с ведущим', { display_state: 'interrupted', recovery: { owner: 'lead' } }, null],
  ['прерывание без ведущего', { display_state: 'interrupted', recovery: { owner: 'human' } }, 'Ход прервался'],
  ['лимит', { display_state: 'limit', recovery: { owner: 'dispatcher', reason: 'limit' } }, null],
  ['сеть', { display_state: 'network', waits: { kind: 'network' } }, null],
  ['очередь интеграции', { integration: { state: 'waiting', position: 2 } }, null],
  ['ожидает доработки', { state: 'returning' }, null],
  ['пауза', { state: 'suspended' }, null],
  ['неудачный запуск', { state: 'failed', detail: 'Не запущено' }, 'Запуск остановлен'],
  ['403 после сверки', { state: 'failed', detail: '403 Forbidden: Access denied',
    last_probe: 1000, next_probe: null }, 'Запуск остановлен'],
  ['запрос разрешения', { state: 'input', recovery: { owner: 'human', reason: 'approval' } }, 'Ждёт ввода'],
])('Ждут вас — состояние: %s', async (_, fields, label) => {
  const { dashboard } = mockDispatcher()
  const p = dashboard.projects[0]
  p.runs = [{ ...p.runs[0], state: 'idle', question: null, ...fields }]
  const panel = await openDispatcher()
  const list = panel.queryByRole('region', { name: 'Ждут вас' })
  if (!label) return expect(list).toBeNull()
  expect(within(list).getByText(label)).toBeTruthy()
  if (fields.display_state === 'return_failed') {
    fireEvent.click(panel.getByText('По ведущим'))
    expect(panel.getByText('1 остановка')).toBeTruthy()
    expect(panel.queryByText('1 готово к проверке')).toBeNull()
  }
})

test('Ждут вас — без времени сохраняется порядок после датированных строк', async () => {
  const { dashboard } = mockDispatcher()
  const p = dashboard.projects[0]
  p.runs = [8, 7, 9].map(id => ({ ...p.runs[1], task_id: 'TASK-00' + id, run_id: id,
    waiting_since: id === 9 ? '2026-01-02T03:04:00Z' : null }))
  const panel = await openDispatcher()
  const list = within(panel.getByRole('region', { name: 'Ждут вас' }))
  expect(list.getAllByRole('button').map(el => el.textContent.slice(0, 8))).toEqual(['TASK-009', 'TASK-008', 'TASK-007'])
})
