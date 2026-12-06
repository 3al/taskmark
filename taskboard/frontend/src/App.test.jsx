import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import App from './App'
import { setTabProject } from './api'

const project = { name: 'Демо-проект', tasks_dir: '/demo/tasks' }
const loading = 'Загрузка проектов…'
const noProject = '— проект не выбран —'
const boardLoading = 'Загрузка доски…'
const boardUnavailable = 'Доска недоступна'

const jsonResponse = (data) => ({ ok: true, json: async () => data })

function mockNetwork({
  active = null, pendingProjects = null, boardResponse = jsonResponse({ columns: [] }), version,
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
      case '/api/update/status':
        return jsonResponse({ update_available: false })
      case '/api/brainstorm':
        return jsonResponse({ items: [], results: {} })
      default:
        throw new Error(`Неожиданный запрос в тесте: ${url}`)
    }
  }))
  return () => connection.onmessage({ data: 'changed' })
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  setTabProject(null)
  window.history.replaceState(null, '', window.location.pathname)
  localStorage.clear()
})

const header = () => within(screen.getByRole('banner'))
const boardArea = () => within(screen.getByRole('main'))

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

test('открытый вопрос появляется на превью и исчезает после обновления доски', async () => {
  let questionOpen = false
  const changed = mockNetwork({
    active: project,
    boardResponse: {
      ok: true,
      json: async () => ({
        config: { autonomy_enabled: true },
        columns: [{ title: 'В работе', status: 'development', groups: [{
          tasks: [{ id: 'TASK-042', title: 'Пример', dispatch_question: questionOpen }],
        }] }],
      }),
    },
  })
  await act(async () => { render(<App />) })
  expect(boardArea().getByText('Пример')).toBeTruthy()
  expect(boardArea().queryByText('Есть вопрос')).toBeNull()
  questionOpen = true
  await act(async () => changed())
  expect(boardArea().getByText('Есть вопрос')).toBeTruthy()
  questionOpen = false
  await act(async () => changed())
  expect(boardArea().queryByText('Есть вопрос')).toBeNull()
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
  expect(boardArea().queryByText('Агент работает')).toBeNull()
  running = true
  await act(async () => changed())
  const task = boardArea().getByRole('button', { name: /Поручение/ })
  expect(within(task).getByText('Агент работает')).toBeTruthy()
  expect(boardArea().getAllByText('Агент работает')).toHaveLength(1)
  running = false
  await act(async () => changed())
  expect(boardArea().queryByText('Агент работает')).toBeNull()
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
  expect(about.getByRole('link', { name: 'PolyForm Small Business 1.0.0' }).href)
    .toBe('https://github.com/3al/taskmark/blob/main/LICENSE')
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
