// Окно задачи: сценарии КОГДА/ТОГДА в «Критериях приёмки» выделены блоком.
// Подменяется только сеть (fetch): тело задачи — в том виде, в каком его
// пишет скилл scenarios, остальные запросы окна получают пустой ответ
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import TaskModal from './TaskModal'

const BODY = `## Описание

Текст задачи с **жирным акцентом**.

| Поле | Значение |
|---|---|
| Результат | Материал |

### Критерии приёмки

- **КОГДА-то** обычный пункт критериев, не сценарий

#### Сценарий: тест сначала падает

- **КОГДА** по сценарию пишется автотест
- **ТОГДА** он падает до реализации
- **И** в трассе отмечено, что падал
- *Проверка: автотест через экран — \`npm test\`*

Проектов без галочки ничего из этого не касается.

#### Трасса

Граница — экран окна задачи.

- Сценарий «тест сначала падает» → ТОГДА автотестом: \`TaskModal.test.jsx\`, падал до кода

## Комментарии

- обычный комментарий`

function serve(url) {
  const path = new URL(url, 'http://test').pathname
  if (path === '/api/task/TASK-001') {
    return {
      id: 'TASK-001',
      meta: { id: 'TASK-001', title: 'Задача', status: 'development' },
      body: BODY,
      sections: [],
    }
  }
  return {}
}

beforeEach(() => {
  Element.prototype.scrollIntoView = () => {}
  vi.stubGlobal('fetch', vi.fn(async (url) => ({
    ok: true, status: 200, statusText: '', json: async () => serve(url),
  })))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const open = () => render(<TaskModal taskId="TASK-001" project="p" onClose={() => {}} />)

test('тильда в пустых полях карточки не отображается как значение', async () => {
  fetch.mockImplementation(async url => {
    const task = serve(url)
    return { ok: true, json: async () => task.meta ? {
      ...task,
      meta: { ...task.meta, due: '~', epic: '~', assignee: '~', author: '~', cancel_reason: '~' },
    } : task }
  })

  open()
  const due = await screen.findByTitle('Срок задачи')
  expect({
    due: due.textContent,
    canAssignEpic: Boolean(screen.queryByTitle('Назначить эпик')),
    assignee: screen.queryByTitle('Кто занимается задачей на этом этапе')?.textContent,
    author: Boolean(screen.queryByText(/автор:/)),
    cancellation: Boolean(screen.queryByText(/отменена:/)),
    tildes: screen.queryAllByText('~').length,
  }).toEqual({ due: 'без срока', canAssignEpic: true, assignee: undefined,
    author: false, cancellation: false, tildes: 0 })

  fireEvent.click(screen.getByTitle('Назначить эпик'))
  expect(screen.getByPlaceholderText('Эпик — Jira-ключ').value).toBe('')
  expect(screen.queryByRole('button', { name: 'снять эпик' })).toBeNull()
})

test('заголовок в блоке кода на тильдах не разделяет описание карточки', async () => {
  const description = 'До примера.\n\n~~~md\n## Комментарии\nСтрока примера.\n~~~\n\nПосле примера.'
  const comments = 'Комментарий к задаче.'
  fetch.mockImplementation(async url => ({ ok: true, json: async () => ({
    ...serve(url),
    body: `## Описание\n\n${description}\n\n## Комментарии\n\n${comments}`,
    sections: [
      { key: 'description', heading: '## Описание', text: description },
      { key: 'comments', heading: '## Комментарии', text: comments },
    ],
  }) }))

  open()
  const heading = await screen.findByRole('heading', { name: /^Описание/ })
  const section = within(heading.closest('.md-block'))
  expect(section.getByText(/## Комментарии/, { selector: 'pre code' })).toBeTruthy()
  expect(section.getByText('После примера.')).toBeTruthy()
  expect(section.queryByText(comments)).toBeNull()
  const commentHeading = screen.getByRole('heading', { name: /^Комментарии/ })
  expect(within(commentHeading.closest('.md-block')).getByText(comments)).toBeTruthy()
})

async function expandSection() {
  const toggle = await waitFor(() => {
    const button = document.querySelector('section[aria-label] > button[aria-expanded="false"]')
    expect(button).toBeTruthy()
    return button
  })
  fireEvent.click(toggle)
}

test('сохранённая связь с готовым блокером видна в карточке', async () => {
  const stall = { blocked_by_tasks: [{
    id: 'TASK-002', found: true, title: 'Готовый блокер', resolved: true, ready: true,
  }] }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), stall }),
  }))

  open()

  expect(await screen.findByText('— сейчас не блокирует')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'TASK-002' })).toBeTruthy()
})

test('остановка показывает причину и помогает открыть текущий ведущий чат', async () => {
  const dispatch = {
    state: 'idle', harness: 'codex', session_id: 'executor-session', source_session_id: 'lead-session',
    detail: 'Ход Codex завершился ошибкой.',
    recovery: {
      reason: 'failed', owner: 'human', text: 'Ход Codex завершился ошибкой.',
      next_step: 'Откройте текущий ведущий чат и попросите разобрать остановку.',
    },
  }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }),
  }))
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  render(<TaskModal taskId="TASK-001" project="p" onClose={() => {}} />)
  const block = await screen.findByRole('region', { name: 'Разбор остановки' })
  expect(within(block).getByText(dispatch.recovery.text)).toBeTruthy()
  expect(within(block).getByText(dispatch.recovery.next_step)).toBeTruthy()
  fireEvent.click(within(block).getByRole('button', { name: /^Ведущий/ }))
  await waitFor(() => expect(writeText).toHaveBeenCalledWith('/resume lead-session'))
})

test('поручение показывает открытый вопрос и копирует команду именно его сессии', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
  const dispatch = { state: 'waiting', harness: 'codex', session_id: 'session-local',
                     cwd: 'D:\\work\\project', question: 'Какой цвет используем?' }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }),
  }))
  try {
    open()
    expect(await screen.findByText('Ответьте в Codex')).toBeTruthy()
    expect(screen.getByText('Какой цвет используем?')).toBeTruthy()
    expect(screen.getByText(dispatch.cwd)).toBeTruthy()
    expect(screen.getByTitle('Скопировать /resume исполнителя и вставить в Codex')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /^Исполнитель/ }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('/resume session-local'))
  } finally {
    delete navigator.clipboard
  }
})

test('карточка отправляет первое сообщение и восстанавливает состояния доставки и реакцию', async () => {
  let dispatch = { state: 'running', harness: 'codex', run_id: 7, session_id: 'executor',
                   can_message: true, dialogue: [] }
  const sent = []
  fetch.mockImplementation(async (url, options) => {
    if (url === '/api/dispatch/TASK-001/message?project=p') {
      sent.push(JSON.parse(options.body))
      const message = { kind: 'message', id: 'm1', text: sent[0].text, state: 'queued' }
      dispatch = { ...dispatch, dialogue: [message] }
      return { ok: true, json: async () => ({ message }) }
    }
    return { ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }) }
  })

  const view = open()
  await expandSection()
  fireEvent.change(await screen.findByRole('textbox', { name: 'Сообщение исполнителю' }),
    { target: { value: 'Покажи промежуточный результат' } })
  fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }))
  expect(await screen.findByText('ожидает доставки')).toBeTruthy()
  expect(sent).toEqual([{ run_id: 7, session_id: 'executor', request_id: expect.any(String),
                         text: 'Покажи промежуточный результат' }])

  view.unmount()
  const waiting = open()
  await expandSection()
  expect(await screen.findByText('ожидает доставки')).toBeTruthy()
  waiting.unmount()
  const [message] = dispatch.dialogue
  dispatch = { ...dispatch, dialogue: [{ ...message, state: 'delivered' },
                                       { kind: 'reaction', id: 'r1', text: 'Понял, покажу.' }] }
  const delivered = open()
  await expandSection()
  expect(await screen.findByText('Понял, покажу.')).toBeTruthy()
  const deliveredRow = screen.getByText('Покажи промежуточный результат').closest('.thread-entry')
  expect(within(deliveredRow).getByRole('img', { name: 'Доставлено' }).title).toBe('Доставлено')
  expect(within(screen.getByText('Понял, покажу.').closest('.thread-entry')).queryByRole('img')).toBeNull()
  expect(screen.queryByText(/доставлено/i)).toBeNull()
  delivered.unmount()

  dispatch = { ...dispatch, run_id: 8, session_id: 'replacement', dialogue: [],
               previous_dialogue: [{ ...message, state: 'failed' }] }
  open()
  await expandSection()
  const previous = await screen.findByText('Сообщения предыдущих поручений')
  expect(previous.parentElement.open).toBe(false)
  fireEvent.click(previous)
  expect(await screen.findByText('не доставлено')).toBeTruthy()
})

test('карточка форматирует реплику и показывает локальную ссылку путём', async () => {
  const text = '[TASK-369](<D:/taskboard/tasks/TASK-369-отправлять-сообщения.md>) возвращена в Development.\n\n' +
    '1. **Общий диалог.**\n2. Сохранены ответы.\n\n<img src="file:///C:/test.png" onerror="alert(1)">'
  const question = '**Согласуете обновлённые сценарии?**\n\nПункты 1–4 без изменений.\n\n' +
    '5. **Проход без активных поручений**\n   - Новые поручения добавляются в ту же группу.'
  const dispatch = { state: 'running', harness: 'codex', run_id: 7, session_id: 'executor',
                     can_message: true, dialogue: [
                       { kind: 'question', id: 'question', text: question },
                       { kind: 'agent', id: 'markdown', text },
                     ] }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }),
  }))

  open()
  await expandSection()
  const thread = await screen.findByRole('list', { name: 'Диалог с исполнителем' })
  expect(within(thread).getByText('Общий диалог.').tagName).toBe('STRONG')
  expect(thread.querySelector('ol[start="5"] strong').textContent).toBe('Проход без активных поручений')
  expect(thread.querySelector('ol[start="5"] ul').textContent).toContain('Новые поручения')
  expect(within(thread).getByText('Пункты 1–4 без изменений.').tagName).toBe('P')
  expect(within(thread).getByText('Общий диалог.').closest('ol')?.children).toHaveLength(2)
  expect(within(thread).getByText('TASK-369').closest('a')).toBeNull()
  expect(within(thread).getByText('D:\\taskboard\\tasks\\TASK-369-отправлять-сообщения.md')).toBeTruthy()
  expect(thread.querySelector('img')).toBeNull()
})

test('карточка отправляет ответ в указанную сессию и восстанавливает историю с уточнением', async () => {
  const firstQuestion = { kind: 'question', id: 11, text: 'Какой цвет используем?' }
  const followup = { kind: 'question', id: 12, text: 'Какой оттенок?' }
  let dispatch = { state: 'waiting', harness: 'codex', run_id: 7, session_id: 'session-local',
                   can_message: true, can_reply: true, question: firstQuestion.text, question_id: 'q1',
                   question_version: 11, dialogue: [firstQuestion] }
  const sent = []
  const messages = []
  fetch.mockImplementation(async (url, options) => {
    if (url === '/api/dispatch/TASK-001/message?project=p') {
      const request = JSON.parse(options.body)
      messages.push(request)
      const message = { kind: 'message', id: 'm1', text: request.text, state: 'queued' }
      dispatch = { ...dispatch, dialogue: [...dispatch.dialogue, message] }
      return { ok: true, json: async () => ({ message }) }
    }
    if (url === '/api/dispatch/TASK-001/reply?project=p') {
      const request = JSON.parse(options.body)
      sent.push(request)
      const reply = { kind: 'reply', id: `a${sent.length}`, question_version: request.question_version,
                      text: request.text, state: 'verifying' }
      const delivered = { ...reply, state: 'delivered' }
      dispatch = sent.length === 1
        ? { ...dispatch, question: followup.text, question_version: 12,
            dialogue: [...dispatch.dialogue, delivered, followup] }
        : { ...dispatch, question: null, question_version: null, can_reply: false,
            dialogue: [...dispatch.dialogue, delivered] }
      return { ok: true, json: async () => ({ reply }) }
    }
    return { ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }) }
  })

  const view = open()
  expect(await screen.findByText('session-local')).toBeTruthy()
  const readyQuestion = screen.getByRole('region', { name: 'Открытый вопрос' })
  expect(within(readyQuestion).getAllByRole('textbox')).toHaveLength(1)
  const input = within(readyQuestion).getByRole('textbox', { name: 'Сообщение исполнителю' })
  fireEvent.change(input, { target: { value: 'Покажи образец' } })
  fireEvent.click(screen.getByRole('button', { name: 'Действия с сообщением' }))
  fireEvent.click(screen.getByRole('button', { name: 'Отправить без закрытия вопроса' }))
  expect(await screen.findByText('Покажи образец')).toBeTruthy()
  expect(messages).toEqual([{ run_id: 7, session_id: 'session-local', text: 'Покажи образец',
                             request_id: expect.any(String) }])
  expect(screen.getByText('Какой цвет используем?')).toBeTruthy()
  expect(input.value).toBe('')
  fireEvent.change(input, { target: { value: 'Синий' } })
  fireEvent.click(screen.getByRole('button', { name: 'Ответить на вопрос' }))
  expect(await screen.findByText('сверяем доставку')).toBeTruthy()
  expect(sent).toEqual([{ run_id: 7, session_id: 'session-local', question_id: 'q1',
                          question_version: 11, text: 'Синий', request_id: expect.any(String) }])

  expect(await screen.findByText('Какой оттенок?', {}, { timeout: 3500 })).toBeTruthy()
  expect(screen.getByRole('textbox', { name: 'Сообщение исполнителю' }).value).toBe('')
  fireEvent.change(screen.getByRole('textbox', { name: 'Сообщение исполнителю' }), { target: { value: 'Лазурный' } })
  fireEvent.click(screen.getByRole('button', { name: 'Ответить на вопрос' }))
  expect(await screen.findByText('Лазурный')).toBeTruthy()
  expect(sent[1]).toMatchObject({ question_version: 12, session_id: 'session-local', text: 'Лазурный' })

  view.unmount()
  open()
  expect(await screen.findByText('Какой оттенок?')).toBeTruthy()
  expect(screen.getByText('Какой цвет используем?')).toBeTruthy()
  expect(screen.getByText('Синий')).toBeTruthy()
  expect(screen.queryByText(/доставлено/i)).toBeNull()
  expect(screen.queryByRole('button', { name: 'Ответить на вопрос' })).toBeNull()
  expect(screen.getAllByText('Исполнитель')).toHaveLength(2)
  expect(screen.getAllByText('Вы')).toHaveLength(3)
})

test('приостановленное поручение показывает причину', async () => {
  const dispatch = { state: 'suspended', harness: 'codex', session_id: 'exec', source_session_id: 'lead',
    lead_harness: 'claude', run_id: 1, detail: 'Продолжится после TASK-002.' }
  fetch.mockImplementation(async (url) => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  open()
  await expandSection()
  await screen.findByText('Приостановлено')
  expect(screen.getByText('Продолжится после TASK-002.')).toBeTruthy()
  expect(screen.getByText('Ведущий · Claude Code')).toBeTruthy()
})

test('при выключенной автономности на вопрос начатого поручения можно ответить', async () => {
  const dispatch = { state: 'waiting', harness: 'codex', run_id: 7, session_id: 'session-local', can_reply: true, can_message: true,
                     question: 'Какой цвет используем?', question_id: 'q1', question_version: 11,
                     dialogue: [{ kind: 'question', id: 11, text: 'Какой цвет используем?' }] }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: false }),
  }))
  open()
  expect(await screen.findByText(dispatch.question)).toBeTruthy()
  expect(screen.getByRole('textbox', { name: 'Сообщение исполнителю' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Ответить на вопрос' })).toBeTruthy()
})

test('диалог карточки сворачивается по Esc с сохранением черновика', async () => {
  const dispatch = { state: 'waiting', harness: 'codex', run_id: 7, session_id: 'exec',
    can_reply: true, can_message: true, question: 'Подходит синий?', question_version: 11,
    dialogue: [{ kind: 'question', id: 11, text: 'Подходит синий?' }] }
  fetch.mockImplementation(async url => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  const close = vi.fn()
  render(<TaskModal taskId="TASK-001" project="p" onClose={close} />)
  const expand = await screen.findByRole('button', { name: 'Развернуть диалог' })
  fireEvent.click(expand)
  const dialog = within(screen.getByRole('dialog', { name: 'Развёрнутый диалог' }))
  const collapse = dialog.getByRole('button', { name: 'Свернуть' })
  expect(document.activeElement).toBe(collapse)
  expect(dialog.getByText('TASK-001')).toBeTruthy()
  expect(dialog.getByText('Задача')).toBeTruthy()
  const input = dialog.getByRole('textbox')
  input.focus()
  fireEvent.change(input, { target: { value: 'Синий подходит' } })
  const menu = dialog.getByRole('button', { name: 'Действия с сообщением' })
  fireEvent.click(menu)
  fireEvent.keyDown(menu, { key: 'Escape' })
  expect(dialog.queryByRole('button', { name: 'Отправить без закрытия вопроса' })).toBeNull()
  expect(document.activeElement).toBe(menu)
  input.focus()
  fireEvent.keyDown(input, { key: 'Escape' })
  expect(screen.queryByRole('dialog', { name: 'Развёрнутый диалог' })).toBeNull()
  expect(screen.getByRole('textbox', { name: 'Сообщение исполнителю' }).value).toBe('Синий подходит')
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Развернуть диалог' }))
  expect(close).not.toHaveBeenCalled()
  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  expect(close).toHaveBeenCalledOnce()
})

test('раскрытая переписка карточки остаётся открытой после закрытия вопроса и при консультации', async () => {
  let dispatch = { state: 'waiting', harness: 'codex', run_id: 7, session_id: 'exec',
    can_reply: true, can_message: true, question: 'Подходит синий?', question_version: 11,
    dialogue: [{ kind: 'question', id: 11, text: 'Подходит синий?' }] }
  fetch.mockImplementation(async url => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  try {
    open()
    await act(async () => {})
    fireEvent.click(screen.getByRole('button', { name: 'Развернуть диалог' }))
    const dialog = within(screen.getByRole('dialog', { name: 'Развёрнутый диалог' }))
    fireEvent.change(dialog.getByRole('textbox'), { target: { value: 'Черновик' } })
    dispatch = { ...dispatch, state: 'running', can_reply: false, question: null }
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(dialog.getByRole('button', { name: 'Отправить сообщение' })).toBeTruthy()
    expect(dialog.getByRole('textbox').value).toBe('Черновик')
    dispatch = { ...dispatch, state: 'ready', consultation: true }
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(dialog.getByText('Консультация · Только чтение')).toBeTruthy()
    expect(dialog.getByRole('textbox').value).toBe('Черновик')
    fireEvent.change(dialog.getByRole('textbox'), { target: { value: '' } })
    dispatch = { ...dispatch, can_message: false, consultation: false, consultation_notice: 'Консультация недоступна' }
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(dialog.getByText('Консультация недоступна')).toBeTruthy()
    expect(dialog.queryByRole('textbox')).toBeNull()
    expect(screen.getByRole('dialog', { name: 'Развёрнутый диалог' })).toBeTruthy()
  } finally {
    vi.useRealTimers()
  }
})

test.each([
  ['pending', false, 'Ответ ожидает доставки'],
  ['delivered', false, 'Ответ передан'],
  ['delivered', true, 'Ход прервался'],
  ['failed', false, 'Ответ не доставлен'],
])('карточка показывает отправку ответа (%s, прерывание %s)', async (delivery, interrupted, label) => {
  const dispatch = {
    state: 'waiting', harness: 'codex', run_id: 7, session_id: 'session-local', can_reply: false, can_message: true,
    question: 'Какой цвет используем?', question_id: 'q1', question_version: 11,
    reply_delivery: delivery, reply_interrupted: interrupted,
    reply_detail: delivery === 'failed' ? 'Codex не открыл исходный чат.' : null,
    dialogue: [
      { kind: 'question', id: 11, text: 'Какой цвет используем?' },
      { kind: 'reply', id: 'a1', question_version: 11, text: 'Синий',
        state: delivery === 'pending' ? 'queued' : delivery },
    ],
  }
  fetch.mockImplementation(async url => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  open()
  const heading = await screen.findByText(label)
  expect(heading.closest('button').getAttribute('aria-expanded')).toBe(String(interrupted || delivery === 'failed'))
  if (heading.closest('button').getAttribute('aria-expanded') === 'false') fireEvent.click(heading)
  const reply = within(screen.getByText('Синий').closest('.thread-entry'))
  if (delivery === 'delivered') {
    expect(reply.getByRole('img', { name: 'Доставлено' }).textContent).toBe('✓')
  } else {
    expect(reply.queryByRole('img', { name: 'Доставлено' })).toBeNull()
    expect(reply.queryByText(/ждём свободного хода|отклонил ответ/)).toBeNull()
  }
  expect(screen.queryByText('Открытый вопрос')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Ответить на вопрос' })).toBeNull()
  if (interrupted) expect(screen.getByText('Ответ передан')).toBeTruthy()
  if (delivery === 'failed') {
    expect(screen.getByText('Codex не открыл исходный чат.')).toBeTruthy()
    expect(screen.getByText('Откройте чат исполнителя и отправьте ответ там.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Исполнитель · Codex' })).toBeTruthy()
  }
})

test('на проверке причина стоит на месте поля, пока режим чтения не подтверждён', async () => {
  const notice = 'Codex не подтвердил, что ответит без правки файлов. Спросите ведущего.'
  let dispatch = { state: 'ready', harness: 'codex', run_id: 7, session_id: 'session-local',
                   can_message: false, consultation: false, consultation_notice: notice, dialogue: [], result: 'Готово.' }
  fetch.mockImplementation(async (url) => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  const view = open()
  const dialogue = await screen.findByRole('region', { name: 'Диалог с исполнителем' })
  await expandSection()
  expect(within(dialogue).getByRole('status').textContent).toBe(notice)
  expect(within(dialogue).queryByRole('textbox')).toBeNull()
  expect(within(dialogue).queryByRole('button', { name: 'Отправить сообщение' })).toBeNull()

  view.unmount()
  dispatch = { ...dispatch, can_message: true, consultation: true, consultation_notice: null }
  open()
  await expandSection()
  expect(await screen.findByText('Консультация · Только чтение')).toBeTruthy()
  expect(screen.getByRole('textbox', { name: 'Сообщение исполнителю' })).toBeTruthy()
  expect(screen.queryByText(notice)).toBeNull()
})

test('сообщение с неизвестным исходом повторяет только пользователь', async () => {
  const lost = { kind: 'message', id: 'm1', source: 'board', text: 'Проверь узкий экран', state: 'unknown' }
  const lead = { kind: 'message', id: 'm2', source: 'lead', text: 'Уточнение', state: 'unknown' }
  const dispatch = { state: 'running', harness: 'codex', run_id: 7, session_id: 'session-local',
                     can_message: true, dialogue: [lost, lead] }
  const sent = []
  fetch.mockImplementation(async (url, options) => {
    if (url === '/api/dispatch/TASK-001/message?project=p') {
      sent.push(JSON.parse(options.body))
      return { ok: true, json: async () => ({ message: { id: 'm3', text: lost.text, state: 'queued' } }) }
    }
    return { ok: true, json: async () => ({ ...serve(url), dispatch }) }
  })
  open()
  await expandSection()
  expect(await screen.findAllByText('неизвестно, дошло ли')).toHaveLength(2)
  const button = screen.getByRole('button', { name: 'Отправить ещё раз' })
  fireEvent.focus(button)
  const hint = screen.getByRole('tooltip')
  expect(hint.textContent).toBe('Исполнитель может получить сообщение дважды')
  expect(button.getAttribute('aria-describedby')).toBe(hint.id)
  expect(sent).toEqual([])
  fireEvent.click(button)
  expect(await screen.findByText('ожидает доставки')).toBeTruthy()
  expect(sent).toEqual([{ run_id: 7, session_id: 'session-local', text: lost.text, request_id: 'resend-m1' }])
  expect(screen.queryByRole('button', { name: 'Отправить ещё раз' })).toBeNull()
})

test('на проверке отчёт и диалог сворачиваются независимо и сохраняют черновик', async () => {
  const dispatch = { state: 'ready', harness: 'codex', session_id: 'session-local',
                     can_message: true, consultation: true,
                     dialogue: [{ kind: 'agent', id: 21, text: 'Уже ответил на первый вопрос.' },
                                { kind: 'message', id: 'm1', text: 'Что проверять?', state: 'delivered' }],
                     result: 'Общий диалог готов для проверки.',
                     checks: 'Проверены запуск и восстановление', cwd: 'D:\\work\\project' }
  const workspace = { phase: 'delivered', detail: 'Откройте рабочую доску', cwd: dispatch.cwd }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, workspace, dispatch_enabled: true }),
  }))
  open()
  const readyBlock = await screen.findByRole('region', { name: 'Готово к проверке' })
  const dialogue = screen.getByRole('region', { name: 'Диалог с исполнителем' })
  expect(readyBlock.nextElementSibling).toBe(dialogue)
  expect([...readyBlock.parentElement.classList]).toEqual(expect.arrayContaining(['w-0', 'min-w-full', 'grid-cols-1']))
  expect(readyBlock.dataset.tone).toBe('green')
  for (const text of [dispatch.result, dispatch.checks, workspace.detail]) {
    expect(within(readyBlock).getByText(text)).toBeTruthy()
  }
  expect(within(readyBlock).queryByRole('textbox')).toBeNull()
  const toggle = within(dialogue).getByRole('button', { name: 'Диалог с исполнителем' })
  expect(toggle.getAttribute('aria-expanded')).toBe('false')
  fireEvent.click(toggle)
  const field = within(dialogue).getByRole('textbox', { name: 'Сообщение исполнителю' })
  expect(within(dialogue).getByText('Консультация · Только чтение')).toBeTruthy()
  expect(within(readyBlock).getByText(dispatch.cwd)).toBeTruthy()
  expect(screen.getByRole('button', { name: /^Исполнитель/ })).toBeTruthy()
  const log = within(dialogue).getByRole('list', { name: 'Диалог с исполнителем' })
  expect(within(log).getByText('Исполнитель').closest('li').className).toBe('thread-entry role-executor')
  expect(within(log).getByText('Вы').closest('li').className).toBe('thread-entry role-user')

  const readyToggle = within(readyBlock).getByRole('button', { name: 'Готово к проверке' })
  const dialogueToggle = within(dialogue).getByRole('button', { name: 'Диалог с исполнителем' })
  fireEvent.change(field, { target: { value: 'С чего начать проверку?' } })
  fireEvent.click(readyToggle)
  expect(within(readyBlock).queryByText(workspace.detail)).toBeNull()
  expect(within(dialogue).getByRole('textbox').value).toBe('С чего начать проверку?')
  fireEvent.click(dialogueToggle)
  expect(within(dialogue).queryByRole('textbox')).toBeNull()
  fireEvent.click(readyToggle)
  expect(within(readyBlock).getByText(workspace.detail)).toBeTruthy()
  expect(within(dialogue).queryByRole('textbox')).toBeNull()
  fireEvent.click(dialogueToggle)
  expect(within(dialogue).getByRole('textbox').value).toBe('С чего начать проверку?')
  expect(within(dialogue).getByText('Уже ответил на первый вопрос.')).toBeTruthy()
  expect(within(dialogue).getByRole('button', { name: 'Отправить сообщение' }).disabled).toBe(false)
})

test.each([
  ['готовое поручение скрыто', null],
  ['поручение закрыто', { state: 'closed', harness: 'codex', session_id: 'accepted-session' }],
])('после очистки из карточки можно открыть историю сессии (%s)', async (_label, dispatch) => {
  const cwd = 'D:\\work\\project\\task-folder'
  const workspace = { phase: 'integrated', detail: null, cwd, session_id: 'accepted-session' }
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, workspace }),
  }))
  try {
    open()
    await expandSection()
    const panel = await screen.findByRole('region', { name: 'Рабочая копия задачи' })
    expect(within(panel).queryByText(cwd)).toBeNull()
    expect(within(panel).getByText(/из основной папки проекта/)).toBeTruthy()
    fireEvent.click(within(panel).getByRole('button', { name: 'Скопировать /resume' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('/resume accepted-session'))
  } finally {
    delete navigator.clipboard
  }
})

test.each([
  ['прежний ответ API', 'delivered', true],
  ['ответ API с отдельной инструкцией', 'delivered', false],
  ['проверка подтверждена', 'confirmed', true],
])('готовое поручение объединяет проверки и рабочую версию в одном блоке (%s)', async (_label, phase, repeated) => {
  const checks = 'Результаты тестов: 24 прошли'
  const instructions = 'Откройте готовый билд'
  const cwd = 'D:\\work\\project\\task-folder'
  const dispatch = { state: 'ready', harness: 'codex', session_id: 'session-local', cwd,
                     checks: repeated ? `${checks}\n${instructions}` : checks }
  const workspace = { phase, detail: instructions, cwd }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => {
      const task = serve(url)
      return { ...task, meta: { ...task.meta, status: 'testing' },
               dispatch, workspace, dispatch_enabled: false }
    },
  }))
  open()
  const readyBlock = await screen.findByRole('region', { name: 'Готово к проверке' })
  expect(screen.queryByRole('region', { name: 'Рабочая копия задачи' })).toBeNull()
  expect(within(readyBlock).getByText(checks)).toBeTruthy()
  expect(within(readyBlock).getByText(instructions)).toBeTruthy()
  expect(readyBlock.textContent.split(instructions)).toHaveLength(2)
  expect(within(readyBlock).getByText(cwd)).toBeTruthy()
  expect(within(readyBlock).getByRole('button', { name: /^Исполнитель/ })).toBeTruthy()
  if (phase === 'confirmed') expect(within(readyBlock).getByText('Проверка подтверждена')).toBeTruthy()

  const toggle = within(readyBlock).getByRole('button', { name: 'Готово к проверке' })
  fireEvent.click(toggle)
  expect(within(readyBlock).queryByText(checks)).toBeNull()
  expect(within(readyBlock).queryByText(instructions)).toBeNull()
  fireEvent.click(toggle)
  expect(within(readyBlock).getByText(checks)).toBeTruthy()
  expect(within(readyBlock).getByText(instructions)).toBeTruthy()
})

test.each([
  ['Открытый вопрос', { state: 'waiting', question: 'Какой цвет используем?' }, 'Нужен ваш ответ', 'Какой цвет используем?'],
  ['Фоновое поручение', { state: 'running', detail: 'Работа над задачей' }, 'В работе', 'Работа над задачей'],
  ['Готово к проверке', { state: 'ready', checks: 'Все проверки прошли' }, 'Готово к проверке', 'Все проверки прошли'],
])('под блокировками и паузой можно независимо свернуть блок «%s» и рабочую копию', async (
  label, run, heading, content,
) => {
  const dispatch = { ...run, harness: 'codex', session_id: 'session-local' }
  const workspace = { phase: 'delivery_conflict', cwd: 'D:\\work\\project\\task-folder',
                      detail: 'Нужно объединить две правки' }
  const stall = { blocked_by_tasks: [{ id: 'TASK-002', found: true, title: 'Задача-блокер' }],
                  paused: 'Ждём решения', can_set: true }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, workspace, stall }),
  }))
  open()
  const panel = await screen.findByRole('region', { name: label })
  const workPanel = screen.getByRole('region', { name: 'Рабочая копия задачи' })
  for (const control of [screen.getByTitle('Снять блокировку'), screen.getByTitle('Снять паузу'),
                         screen.getByRole('button', { name: 'изменить паузу' })]) {
    expect(control.compareDocumentPosition(panel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(control.compareDocumentPosition(workPanel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  }
  const toggle = within(panel).getByRole('button', { name: heading })
  const toggleWork = within(workPanel).getByRole('button', { name: 'Исполнитель разбирает конфликт' })
  expect(toggleWork.getAttribute('aria-expanded')).toBe('false')
  fireEvent.click(toggleWork)
  if (run.state === 'running') {
    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    fireEvent.click(toggle)
  }
  expect(toggle.getAttribute('aria-expanded')).toBe('true')

  fireEvent.click(toggle)
  expect(toggle.getAttribute('aria-expanded')).toBe('false')
  expect(within(panel).queryByText(content)).toBeNull()
  expect(within(panel).queryByRole('button', { name: /^Исполнитель/ })).toBeNull()
  expect(toggleWork.getAttribute('aria-expanded')).toBe('true')
  expect(within(workPanel).getByText(workspace.detail)).toBeTruthy()

  fireEvent.click(toggleWork)
  expect(toggleWork.getAttribute('aria-expanded')).toBe('false')
  expect(within(workPanel).queryByText(workspace.detail)).toBeNull()
  fireEvent.click(toggle)
  expect(within(panel).getByText(content)).toBeTruthy()
  expect(within(panel).getByRole('button', { name: /^Исполнитель/ })).toBeTruthy()
  expect(toggleWork.getAttribute('aria-expanded')).toBe('false')

  fireEvent.click(toggleWork)
  expect(within(workPanel).getByText(workspace.detail)).toBeTruthy()
  expect(within(workPanel).getByText(workspace.cwd)).toBeTruthy()
})

test('карточка показывает рабочую папку и автоматический разбор конфликта при сдаче', async () => {
  const workspace = { phase: 'delivery_conflict', cwd: 'D:\\work\\project\\task-folder' }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), workspace, dispatch_enabled: true }),
  }))
  open()
  await expandSection()
  expect(await screen.findByText(workspace.cwd)).toBeTruthy()
  expect(screen.getByText('Исполнитель разбирает конфликт')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Принять правки' })).toBeNull()
})

test.each([
  ['idle', { state: 'waiting', position: 2, holder: 'TASK-041' }, 'Ждёт интеграции',
    'Место в очереди на интеграцию: 2. Сейчас идёт интеграция TASK-041.'],
  ['running', { state: 'active', position: 0, holder: 'TASK-042', branch: 'release/next' }, 'Идёт интеграция',
    'Исполнитель объединяет правки с release/next и проверяет их.'],
])('карточка показывает место в очереди на интеграцию (%s)', async (state, integration, heading, text) => {
  const dispatch = { state, integration, harness: 'codex', session_id: 'session-local' }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }),
  }))
  open()
  await expandSection()
  const panel = await screen.findByRole('region', { name: 'Фоновое поручение' })
  expect(within(panel).getByRole('button', { name: heading })).toBeTruthy()
  expect(within(panel).getByText(text)).toBeTruthy()
})

test('при остановке интеграции карточка показывает причину исполнителю', async () => {
  const workspace = { phase: 'publishing', cwd: 'D:\\work\\project\\task-folder',
                      detail: 'В основной папке есть незакоммиченные правки.' }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), workspace, dispatch_enabled: true }),
  }))
  open()
  await expandSection()
  expect(await screen.findByText(workspace.detail)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Повторить интеграцию' })).toBeNull()
})

test('готовая версия видна в карточке без кнопки интеграции', async () => {
  const workspace = { phase: 'delivered', cwd: 'D:\\work\\project\\task-folder',
                      detail: 'Рабочий билд в build/ImageLib.exe' }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), workspace, dispatch_enabled: true }),
  }))
  open()
  await expandSection()
  expect(await screen.findByText('Рабочая версия готова к проверке')).toBeTruthy()
  expect(screen.getByText(workspace.detail)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Принять правки' })).toBeNull()
})

test('при занятой папке карточка показывает владельца без предположений о вкладке', async () => {
  const detail = 'Очистка ждёт освобождения рабочей папки. Папку удерживает python.exe. Taskmark повторит очистку.'
  const workspace = { phase: 'cleaning', detail, cwd: '/repo/task', session_id: 'accepted-session' }
  fetch.mockImplementation(async url => ({ ok: true, json: async () => ({ ...serve(url), workspace }) }))
  open()
  await expandSection()
  expect(await screen.findByText(detail)).toBeTruthy()
  expect(screen.queryByText(/сессия.*ещё открыта/i)).toBeNull()
})

test.each([
  ['discard_blocked', 'Очистка рабочей копии отложена', 'В рабочей папке остались незакоммиченные правки.'],
  ['discarded', 'Рабочая копия и временная ветка удалены', null],
])('карточка отменённой задачи показывает состояние очистки %s', async (phase, label, detail) => {
  const cwd = 'D:\\work\\project\\task-folder'
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => {
      const task = serve(url)
      return { ...task, meta: { ...task.meta, status: 'cancelled' },
               workspace: { phase, detail, cwd }, dispatch_enabled: false }
    },
  }))
  open()
  await expandSection()
  expect(await screen.findByText(label)).toBeTruthy()
  if (detail) {
    expect(screen.getByText(detail)).toBeTruthy()
    expect(screen.getByText(cwd)).toBeTruthy()
  } else {
    expect(screen.queryByText(cwd)).toBeNull()
  }
})

test.each([
  { state: 'paused', status: 'development', reason: 'Ждём решения по названию', pause: true },
  { state: 'closed', status: 'cancelled', reason: 'Состояние задачи: Отменена.', pause: false },
])('карточка скрывает блок поручения в состоянии $state', async ({ state, status, reason, pause }) => {
  const dispatch = { state, harness: 'codex', session_id: 'session-local', detail: reason }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => {
      const task = serve(url)
      return { ...task, meta: { ...task.meta, status }, dispatch, dispatch_enabled: true,
               stall: { paused: pause ? reason : '' } }
    },
  }))
  open()
  await screen.findByText('обычный комментарий')
  expect(screen.queryByRole('region', { name: 'Фоновое поручение' })).toBeNull()
  expect(screen.queryByRole('button', { name: /^Исполнитель/ })).toBeNull()
  expect(screen.queryAllByText(reason)).toHaveLength(pause ? 1 : 0)
})

test('при подтверждённом лимите виден срок без расписания повторов', async () => {
  const dispatch = { state: 'idle', harness: 'codex', detail: 'Лимит исчерпан. Восстановление — 19:30',
    recovery: { reason: 'limit', text: 'Исчерпан лимит Codex.' } }
  fetch.mockImplementation(async url => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }),
  }))
  open()
  await expandSection()
  await screen.findByText('Лимит исчерпан')
  expect(screen.getByText(/Восстановление — 19:30/)).toBeTruthy()
  expect(screen.queryByText(/Следующая попытка/)).toBeNull()
})

test.each([
  ['известный срок', { limit_until: true }, 'Лимит вернётся в 17:30, затем работа продолжится сама.'],
  ['неизвестный срок', { limit_until: false }, 'Когда вернётся лимит, неизвестно. Следующая проверка в 17:30.'],
  ['лимит отменён', { cancelled: true }, 'Автопродолжение отменено. Попросите ведущего продолжить задачу.'],
  ['сбой сети', { network: true }, 'После сбоя сети запуск повторится в 17:30.'],
])('в блоке поручения в карточке одно пояснение ожидания: %s', async (_, mode, expected) => {
  const now = vi.spyOn(Date, 'now').mockReturnValue(new Date(2026, 11, 29, 17, 0).getTime())
  try {
    const due = new Date(2026, 11, 29, 17, 30).getTime() / 1000
    const detail = mode.limit_until || mode.cancelled
      ? 'Лимит исчерпан. Ожидаемое восстановление — 29.12.2026 17:30:00.'
      : 'Лимит исчерпан. Срок неизвестен.'
    const dispatch = mode.network ? {
      state: 'idle', display_state: 'network', harness: 'claude', waits: { kind: 'network' }, next_probe: due,
      detail: 'Не удалось подключиться. Следующая попытка в 17:30.',
    } : {
      state: 'idle', display_state: 'limit', harness: 'codex',
      next_probe: mode.cancelled ? null : due, limit_until: mode.limit_until ? due : null,
      detail: detail + (mode.cancelled ? ' Автопродолжение отменено.' : ''),
      recovery: { reason: 'limit', owner: mode.cancelled ? 'human' : 'dispatcher',
        next_step: 'После восстановления лимита диспетчер продолжит поручение.' },
    }
    fetch.mockImplementation(async url => ({
      ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }),
    }))
    open()
    if (!mode.cancelled) await expandSection()
    const text = await screen.findByText(expected)
    expect(screen.queryAllByText(/17:30/)).toEqual(mode.cancelled ? [] : [text])
    expect(screen.queryByText(dispatch.recovery?.next_step || /Не удалось подключиться/)).toBeNull()
  } finally {
    now.mockRestore()
  }
})

test.each([
  ['Ждёт лимита', { kind: 'limit' }, 'Доработка начнётся после восстановления лимита Claude Code, ожидается 25.12.2026 22:50.'],
  ['Ждёт сети', { kind: 'network' }, 'Claude Code не запустился. Ошибка прокси: 502 Bad Gateway. Следующая попытка в 23:07.'],
  ['Ждёт TASK-414', { kind: 'place', task_id: 'TASK-414' }, 'Продолжится после TASK-414.'],
])('карточка называет, чего ждёт поручение: %s', async (heading, waits, detail) => {
  const dispatch = { state: 'suspended', harness: 'claude', detail, waits,
    recovery: waits.kind === 'place' ? { reason: 'limit', text: detail } : null }
  fetch.mockImplementation(async url => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }),
  }))
  open()
  await expandSection()
  expect(await screen.findByText(heading)).toBeTruthy()
  expect(screen.getByText(detail)).toBeTruthy()
  expect(screen.queryByText('Лимит исчерпан')).toBeNull()
})

test('при потере связи видны сроки сверки для любого исполнителя', async () => {
  const dispatch = { state: 'reconcile', harness: 'opencode', last_probe: 1000, next_probe: 1300 }
  fetch.mockImplementation(async url => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }),
  }))
  open()
  await expandSection()
  await screen.findByText('Уточняем состояние')
  expect(screen.getByText(/Последняя попытка/)).toBeTruthy()
  expect(screen.getByText(/Следующая попытка/)).toBeTruthy()
})

test('при сверке с Codex в карточке остаётся сохранённый открытый вопрос', async () => {
  const dispatch = { state: 'reconcile', harness: 'codex', session_id: 'session-local',
                     question: 'Подходит синий?' }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }),
  }))
  open()
  await screen.findByText('Нужен ваш ответ')
  expect(screen.getByText(dispatch.question)).toBeTruthy()
  expect(screen.getByRole('button', { name: /^Исполнитель/ })).toBeTruthy()
})

test('переключатель автономности оставляет сохранённый вопрос и переход к исполнителю', async () => {
  const dispatch = { state: 'running', harness: 'codex', session_id: 'session-local',
                     question: 'Нужен выбор человека' }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), dispatch, dispatch_enabled: true }),
  }))
  const modal = (active) => <TaskModal taskId="TASK-001" project="p" onClose={() => {}}
                                      autonomyEnabled={active} />
  const { rerender } = render(modal(true))
  const question = await screen.findByText(dispatch.question)
  expect(question.closest('section')?.getAttribute('aria-label')).toBe('Открытый вопрос')
  rerender(modal(false))
  expect(screen.getByText(dispatch.question)).toBeTruthy()
  expect(screen.getByRole('button', { name: /^Исполнитель/ })).toBeTruthy()
})

test('таблица задачи остаётся в общей обёртке горизонтальной прокрутки', async () => {
  open()
  const table = await screen.findByRole('table')
  expect(table.parentElement.classList.contains('md-scroll-x')).toBe(true)
})

test('сценарий — отдельный блок: заголовок и его строки внутри, соседний текст снаружи', async () => {
  open()
  const heading = await screen.findByRole('heading', { name: 'Сценарий: тест сначала падает' })
  const block = heading.closest('.md-scenario')
  expect(block).not.toBeNull()
  expect(block.textContent).toContain('он падает до реализации')
  expect(block.textContent).not.toContain('Проектов без галочки')
  expect(screen.getByText(/обычный пункт критериев/).closest('.md-scenario')).toBeNull()
  expect(screen.getByText('Проектов без галочки ничего из этого не касается.').closest('.md-scenario')).toBeNull()
})

test('ключевые слова сценария выделены, обычный жирный текст — нет', async () => {
  open()
  await screen.findByRole('heading', { name: 'Сценарий: тест сначала падает' })
  const words = [...document.querySelectorAll('.scenario-kw')].map((el) => el.textContent)
  expect(words).toEqual(['КОГДА', 'ТОГДА', 'И'])
  expect(screen.getByText('жирным акцентом').classList.contains('scenario-kw')).toBe(false)
  expect(screen.getByText('КОГДА-то').classList.contains('scenario-kw')).toBe(false)
})

test('строка «Проверка» приглушена отдельным классом', async () => {
  open()
  const check = await screen.findByText(/Проверка: автотест через экран/)
  expect(check.closest('li').classList.contains('scenario-check')).toBe(true)
  expect(screen.getByText(/он падает до реализации/).closest('li').classList.contains('scenario-check')).toBe(false)
})

test('трасса — блок той же полосы до следующего заголовка', async () => {
  open()
  const heading = await screen.findByRole('heading', { name: 'Трасса' })
  const block = heading.closest('.md-trace')
  expect(block).not.toBeNull()
  expect(block.classList.contains('md-scenario')).toBe(false)
  expect(block.textContent).toContain('Граница — экран окна задачи.')
  expect(block.textContent).toContain('ТОГДА автотестом')
  expect(screen.getByText('обычный комментарий').closest('.md-trace')).toBeNull()
})

test.each([
  ['S', 'emerald'],
  ['M', 'sky'],
  ['L', 'amber'],
  ['XL', 'rose'],
])('список выбора окрашивает размер %s в согласованный цвет', async (size, color) => {
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => {
      const data = serve(url)
      if (new URL(url, 'http://test').pathname !== '/api/task/TASK-001') return data
      return { ...data, meta: { ...data.meta, size } }
    },
  }))
  open()
  fireEvent.click(await screen.findByRole('button', { name: size, exact: true }))
  const option = screen.getByRole('button', { name: new RegExp(`^${size} — `) })
  expect(option.classList.contains(`text-${color}-300`)).toBe(true)
  expect(option.textContent).toMatch(new RegExp(`^${size} — .+`))
})

test('у каждой стороны видна своя среда, а команда /resume говорит, куда её вставить', async () => {
  const dispatch = { state: 'waiting', harness: 'claude', lead_harness: 'codex', session_id: 'executor',
                     source_session_id: 'lead', question: 'Какой цвет?',
                     recovery: { reason: 'declined', owner: 'human', text: 'Остановка', next_step: 'Шаг' } }
  vi.stubGlobal('fetch', vi.fn(async (url) => ({ ok: true, json: async () =>
    String(url).includes('/dispatch/') ? { dispatch } : { id: 'TASK-042', meta: {}, body: '', dispatch } })))
  render(<TaskModal taskId="TASK-042" autonomyEnabled onClose={() => {}} />)
  expect(await screen.findByText('Ответьте в Claude Code')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Исполнитель · Claude Code' }).title)
    .toBe('Скопировать /resume исполнителя и вставить в Claude Code')
  expect(screen.getByRole('button', { name: 'Ведущий · Codex' }).title)
    .toBe('Скопировать /resume ведущего и вставить в Codex')
})

const terminal = (command) => ({ command, terminal: 'PowerShell' })

test('чат Claude Code открывает готовая команда терминала, чат Codex — /resume', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  const dispatch = { state: 'running', harness: 'claude', lead_harness: 'claude', session_id: 'executor',
                     source_session_id: 'lead', executor_open: terminal('команда исполнителя'),
                     lead_open: terminal('команда ведущего') }
  const show = (run) => {
    vi.stubGlobal('fetch', vi.fn(async (url) => ({ ok: true, json: async () =>
      String(url).includes('/dispatch/') ? { dispatch: run } : { id: 'TASK-042', meta: {}, body: '', dispatch: run } })))
    return render(<TaskModal taskId="TASK-042" autonomyEnabled onClose={() => {}} />)
  }
  const view = show(dispatch)
  await expandSection()
  const executor = await screen.findByRole('button', { name: 'Исполнитель · Claude Code' })
  expect(executor.title).toBe('Скопировать команду запуска исполнителя и вставить в PowerShell')
  fireEvent.click(executor)
  await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('команда исполнителя'))
  fireEvent.click(screen.getByRole('button', { name: 'Ведущий · Claude Code' }))
  await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('команда ведущего'))
  view.unmount()

  show({ ...dispatch, lead_harness: 'codex', lead_open: null })
  await expandSection()
  const lead = await screen.findByRole('button', { name: 'Ведущий · Codex' })
  expect(lead.title).toBe('Скопировать /resume ведущего и вставить в Codex')
  fireEvent.click(lead)
  await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('/resume lead'))
})

test('историю Claude Code после очистки открывает команда терминала', async () => {
  const workspace = { phase: 'integrated', detail: null, cwd: 'D:\\папка', session_id: 'accepted', harness: 'claude',
                      executor_open: terminal('команда истории') }
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  fetch.mockImplementation(async (url) => ({ ok: true, json: async () => ({ ...serve(url), dispatch: null, workspace }) }))
  open()
  await expandSection()
  const panel = await screen.findByRole('region', { name: 'Рабочая копия задачи' })
  expect(within(panel).getByText('Чтобы открыть историю, вставьте команду в PowerShell.')).toBeTruthy()
  fireEvent.click(within(panel).getByRole('button', { name: 'Скопировать команду запуска' }))
  await waitFor(() => expect(writeText).toHaveBeenCalledWith('команда истории'))
})

test.each([
  ['обычный ход', { command: 'полный прогон тестов', programs: true, mark: null },
    'Работает 24 мин, последнее действие 9 мин назад: полный прогон тестов', null, null],
  ['молчит', { command: null, programs: false, mark: 'silent' },
    'Работает 24 мин, последнее действие 9 мин назад', 'Нет признаков жизни', null],
  ['долгая команда', { command: 'полный прогон тестов', programs: true, mark: 'long' },
    'Работает 24 мин, последнее действие 9 мин назад: полный прогон тестов', 'Долгая команда', 'Программы команды работают.'],
  ['начался только что', { started: 59, acted: 59 },
    'Работает меньше минуты, последнее действие только что', null, null],
  ['действует', { started: 12 * 60 + 5, acted: 30, command: 'полный прогон тестов' },
    'Работает 12 мин, последнее действие только что: полный прогон тестов', null, null],
  ['ровно минута', { started: 61, acted: 61 },
    'Работает 1 мин, последнее действие 1 мин назад', null, null],
  ['инструмент', { acted: 10, command: 'использует инструмент' },
    'Работает 24 мин, последнее действие только что: использует инструмент', null, null],
  ['фоновая команда', { acted: 10, command: 'выполняет фоновую команду' },
    'Работает 24 мин, последнее действие только что: выполняет фоновую команду', null, null],
  ['среда не сообщила', { acted: null, command: 'выполняет команду', programs: null, mark: 'long' },
    'Работает 24 мин, время последнего действия неизвестно: выполняет команду', 'Долгая команда',
    'Работают ли программы команды, неизвестно.'],
])('карточка показывает ход исполнителя: %s', async (name, fields, line, mark, programs) => {
  const now = Date.now() / 1000
  const dispatch = { state: 'running', harness: 'claude', run_id: 7, session_id: 'executor',
    activity: { command: null, programs: null, mark: null, checked: now, ...fields,
      started: now - (fields.started ?? 24 * 60 + 5),
      acted: fields.acted === null ? null : now - (fields.acted ?? 9 * 60 + 5) } }
  fetch.mockImplementation(async (url) => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  open()
  await expandSection()
  const panel = within(await screen.findByRole('region', { name: 'Фоновое поручение' }))
  expect(panel.getByText(line)).toBeTruthy()
  for (const label of ['Нет признаков жизни', 'Долгая команда']) {
    expect(Boolean(panel.queryByText(label))).toBe(label === mark)
  }
  if (programs) expect(panel.getByText(programs)).toBeTruthy()
  expect(panel.queryByText(/Сведения на/)).toBeNull()
})

test('карточка не наращивает время хода, когда диспетчер не обновляет сведения', async () => {
  const now = Date.now() / 1000
  const dispatch = { state: 'running', harness: 'claude', run_id: 7, session_id: 'executor',
    activity: { started: now - 1800, acted: now - 1300, checked: now - 1200, command: null, programs: null, mark: null } }
  fetch.mockImplementation(async (url) => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  open()
  await expandSection()
  expect(await screen.findByText('Работает 10 мин, последнее действие 1 мин назад')).toBeTruthy()
  expect(screen.getByText(/Сведения на .*диспетчер их не обновляет/)).toBeTruthy()
})

test('текст, диалог и правка раздела идут во всю ширину карточки, окно растёт только под таблицу', async () => {
  // Раскладку jsdom не считает, но каскад применяет: берём настоящие правила
  // ширины, директивы @apply браузерному разбору не мешают
  const style = document.createElement('style')
  style.textContent = readFileSync('src/index.css', 'utf8').replace(/@(tailwind|import|apply)[^;]*;/g, '')
  document.head.append(style)
  const dispatch = { state: 'running', harness: 'codex', session_id: 'session-local', can_message: true,
                     dialogue: [{ kind: 'agent', id: 1, text: 'Ответ исполнителя.' }] }
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({
      ...serve(url), dispatch, dispatch_enabled: true,
      sections: [{ key: 'description', heading: '## Описание', text: 'Текст задачи.' }],
    }),
  }))
  const width = (el) => {
    const { width: own, minWidth, maxWidth } = getComputedStyle(el)
    return [own, minWidth, maxWidth]
  }
  const fill = ['0px', '100%', '100%']
  try {
    open()
    const heading = await screen.findByRole('heading', { name: /^Сценарий:/ })
    for (const el of [
      heading.closest('.md-scenario'),
      screen.getByText('обычный комментарий').closest('ul'),
      screen.getByText('Ответ исполнителя.'),
    ]) expect(width(el)).toEqual(fill)
    expect(getComputedStyle(heading.closest('.md-block')).maxWidth).toBe('100%')
    // Таблица просит ширину по содержимому: под неё окно и растягивается
    expect(width(screen.getByRole('table').parentElement)).toEqual(['max-content', '', '100%'])
    fireEvent.click(screen.getByTitle('Изменить текст'))
    expect(width(document.querySelector('.md-block textarea'))).toEqual(fill)
  } finally {
    style.remove()
  }
})

test('у реплик видны время, день и пометка только у открытого вопроса', async () => {
  const year = new Date().getFullYear()
  const at = (day, hour, minute) => new Date(year, 2, day, hour, minute).toISOString()
  const dispatch = {
    state: 'waiting', harness: 'claude', run_id: 7, session_id: 'executor', can_reply: true, can_message: true,
    question: 'Какой оттенок?', question_id: 'q2', question_version: 15,
    dialogue: [
      { kind: 'question', id: 11, text: 'Какой цвет?', occurred_at: at(4, 23, 50) },
      { kind: 'reply', id: 'r1', question_version: 11, text: 'Синий', source: 'lead', state: 'delivered', occurred_at: at(4, 23, 58) },
      { kind: 'message', id: 'm0', text: 'Старая реплика', state: 'failed' },
      { kind: 'message', id: 'm1', text: 'как поживает?', state: 'queued', occurred_at: at(5, 0, 10) },
      { kind: 'question', id: 15, text: 'Какой оттенок?', occurred_at: at(5, 0, 12) },
    ],
  }
  fetch.mockImplementation(async (url) => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  open()
  const thread = await screen.findByRole('list', { name: 'Диалог с исполнителем' })
  const rows = [...thread.children].map((li) => (li.className === 'day-divider' ? li : li.firstElementChild).textContent)
  expect(rows).toEqual(['4 марта', 'Исполнитель23:50', 'Ведущий23:58✓', 'Выне доставлено', '5 марта',
                        'Вы00:10ожидает доставки', 'Исполнитель00:12вопрос'])
  expect(within(thread).getByText('23:50').title).toContain(`4 марта ${year}`)

  fireEvent.click(screen.getByRole('button', { name: 'Действия с сообщением' }))
  expect(screen.getByRole('button', { name: 'Отправить без закрытия вопроса' }).className).not.toContain('amber')
  expect(screen.getByRole('button', { name: 'Ответить на вопрос' }).className).toContain('amber')
})

async function showNotes(lines) {
  const body = `## Описание\n\n- **2020-01-01** обычный список\n\n## Комментарии\n\n${lines.join('\n')}\n\n## История коммитов\n`
  fetch.mockImplementation(async (url) => ({ ok: true, json: async () => ({ ...serve(url), body }) }))
  open()
  await screen.findByText('Комментарии')
  return document.querySelector('ul.notes')
}
const noteRows = (list) => [...list.children].map((li) => {
  const cells = li.classList.contains('note') ? [...li.firstElementChild.children, ...[...li.children].slice(1)] : [li]
  return cells.map((cell) => cell.textContent).join(' | ')
})

test('комментарии: роль цветом, модель рядом, режим и день разделителями', async () => {
  const year = new Date().getFullYear()
  const list = await showNotes([
    `- **${year}-03-04 22:57** · скрипт (Claude Opus 5.6, исполнитель, автономный режим включён) · Testing → Development`,
    `- **${year}-03-04 23:13** · Claude Opus 5.6 (исполнитель, автономный режим включён) · Готов разбор в \`dispatch.py\``,
    `- **${year}-03-04 23:20** · решение пользователя (записал Claude Opus 5.6, ведущий, автономный режим включён) · Оба места ведут к ответу.`,
    `- **${year}-03-05 00:02** · Codex (GPT-6) (ведущий, автономный режим выключен) · Проверил.`,
    `- **${year}-03-05 00:03** · скрипт вручную (Codex (GPT-6), автономный режим выключен) · Development → Testing`,
    `- **${year}-03-05 00:04** · решение пользователя (записал Claude Opus 5.6, автономный режим выключен) · Без роли.`,
    `- **${year}-03-05 00:05** · решение ведущего (записал Claude Opus 5.6, исполнитель, автономный режим выключен) · Порядок прежний.`,
  ])
  expect(noteRows(list)).toEqual([
    '4 марта',
    '22:57 | скрипт | Testing → Development',
    '23:13 | исполнитель | Claude Opus 5.6 | Готов разбор в dispatch.py',
    '23:20 | решение пользователя | записал ведущий | Оба места ведут к ответу.',
    '5 марта',
    'автономный режим выключен',
    '00:02 | ведущий | Codex (GPT-6) | Проверил.',
    '00:03 | скрипт вручную | Development → Testing',
    '00:04 | решение пользователя | записал Claude Opus 5.6 | Без роли.',
    '00:05 | решение ведущего | записал исполнитель | Порядок прежний.',
  ])
  const classOf = (text) => within(list).getByText(text).closest('li').className
  expect(classOf('исполнитель')).toBe('note role-executor')
  expect(classOf('ведущий')).toBe('note role-lead')
  expect(classOf('Без роли.')).toBe('note role-user')
  expect(classOf('решение ведущего')).toBe('note role-lead')
  expect(classOf('скрипт')).toBe('note role-system note-line')
  expect(within(list).getAllByText('Testing')[0].className).toContain('status-chip')
  expect(within(list).getByText('dispatch.py').tagName).toBe('CODE')
  // Полная подпись из файла остаётся под рукой
  expect(within(list).getByText('исполнитель').parentElement.title)
    .toBe('Claude Opus 5.6 (исполнитель, автономный режим включён)')
})

test('старые комментарии: неизвестные роль и режим не придуманы, вложенный текст цел', async () => {
  const list = await showNotes([
    '- **2020-07-28 14:32** · Claude Opus 5 · причина бага в парсере',
    '  - первая находка',
    '  - вторая находка',
    '- **2020-07-28 15:04** · доска · Development → Testing',
    '- **2020-07-28 15:05** · доска · проверил, замечаний нет',
    '- **2020-07-28 15:06** · Claude Opus 5.6 (автономный режим включён) (исполнитель, автономный режим включён) · Двойная метка.',
    '- **2020-07-28 15:07** · скрипт (Claude Opus 5) · секция → «Комментарии», миграция',
    '- **2020-07-28 15:08** · Codex (GPT-6) (автономный режим включён) · Только режим.',
    '- **2020-07-28 15:09** · запись без подписи',
    '- строка от руки',
  ])
  expect(noteRows(list)).toEqual([
    '28 июля 2020 г.',
    expect.stringMatching(/^14:32 \| Claude Opus 5 \| причина бага в парсере\s* \|/),
    '15:04 | доска | Development → Testing',
    '15:05 | доска | проверил, замечаний нет',
    '15:06 | исполнитель | Claude Opus 5.6 | Двойная метка.',
    '15:07 | скрипт | секция → «Комментарии», миграция',
    '15:08 | Codex (GPT-6) | Только режим.',
    '15:09 | запись без подписи',
    'строка от руки',
  ])
  expect(list.querySelectorAll('.role-unknown')).toHaveLength(3)
  expect(list.querySelectorAll('.role-unknown > ul > li')).toHaveLength(2)
  expect(within(list).getByText('проверил, замечаний нет').closest('li').className).toBe('note role-system')
  expect(document.querySelectorAll('.notes')).toHaveLength(1)
})

test('дата закреплена при прокрутке, текст комментариев тише подписи', async () => {
  // Каскад берём настоящий, директивы @apply разбору не мешают. Прокрутку jsdom не считает
  const style = document.createElement('style')
  style.textContent = readFileSync('src/index.css', 'utf8').replace(/@(tailwind|import|apply)[^;]*;/g, '')
  document.head.append(style)
  const dispatch = { state: 'running', harness: 'claude', run_id: 7, session_id: 'executor', can_message: true,
                     dialogue: [{ kind: 'agent', id: 1, text: 'Реплика.', occurred_at: '2020-07-28T10:00:00Z' }] }
  const body = `## Описание

Текст описания.

## Комментарии

- **2020-07-28 14:32** · Claude Opus 5 · первая запись
  - вложенный пункт

Абзац от руки.

- **2020-07-28 15:04** · решение пользователя (записал Claude Opus 5) · вторая запись`
  fetch.mockImplementation(async (url) => ({ ok: true, json: async () => ({ ...serve(url), body, dispatch }) }))
  const css = (el) => getComputedStyle(el)
  try {
    open()
    await screen.findByText('первая запись')
    // Список прерван абзацем: у продолжения дата своя, иначе закреплять было бы нечего
    const days = screen.getAllByText('28 июля 2020 г.')
    expect(days.map((el) => el.parentElement.className)).toEqual([expect.stringContaining('overflow-y-auto'), 'notes', 'notes'])
    for (const day of days) {
      expect(css(day).position).toBe('sticky')
      expect(css(day).backgroundColor).toMatch(/^rgb\(/)
    }
    const quiet = 'rgb(169, 169, 179)'
    for (const text of ['первая запись', 'вторая запись']) {
      expect([css(screen.getByText(text)).color, css(screen.getByText(text)).fontWeight]).toEqual([quiet, '400'])
    }
    expect(css(screen.getByText('вложенный пункт').parentElement).color).toBe(quiet)
    expect(css(screen.getByText('Текст описания.')).color).not.toBe(quiet)
    expect(css(screen.getByText('Реплика.')).color).not.toBe(quiet)
    expect(screen.getByText('Claude Opus 5').className).toBe('role-name')
  } finally {
    style.remove()
  }
})

test('старая отметка объясняет, кто может её снять', async () => {
  fetch.mockImplementation(async (url) => ({
    ok: true, json: async () => ({ ...serve(url), old_marks: ['commits'] }),
  }))
  open()
  expect(await screen.findByText('Требования commits больше нет в маршруте. Старая отметка ничему не мешает, снять её может агент.')).toBeTruthy()
})

test.each([
  ['running', 'Claude Code · Sonnet · High (выбрано)'],
  ['running', 'Claude Code · модель уточняется'],
  ['ready', 'Claude Code · Sonnet 5.6 · High (выбрано: Opus)'],
])('карточка называет исполнителя с моделью: %s, %s', async (state, executor) => {
  vi.stubGlobal('fetch', vi.fn(async (url) => ({
    ok: true, status: 200, statusText: '', json: async () => ({
      ...serve(url), dispatch: { state, harness: 'claude', session_id: 'executor-1', run_id: 1, executor },
    }),
  })))
  open()
  if (state === 'running') await expandSection()
  expect(await screen.findByText(`Исполнитель: ${executor}`)).toBeTruthy()
})

test.each(['упали', 'не запускались', '', 'прошли'])('отчёт с исходом «%s»', async outcome => {
  const report = '## Что изменилось\nПанель\n\n## Ограничения\n\n## Не проверено\nСеть\n\n' +
    '## Автопроверки\n' + outcome + '\n\n## Технические подробности\nVitest 12'
  const dispatch = { state: 'ready', report, checks: 'Vitest 12' }
  fetch.mockImplementation(async url => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  open()
  const block = within(await screen.findByRole('region', { name: 'Готово к проверке' }))
  const steps = block.getByText('Шаги проверки не указаны')
  const auto = block.getByText(/Автопроверки/)
  expect(auto.className.includes('amber')).toBe(outcome !== 'прошли')
  expect(Boolean(auto.compareDocumentPosition(steps) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(outcome !== 'прошли')
  expect(block.queryByText('Ограничения')).toBeNull()
  expect(block.getByText('Сеть')).toBeTruthy()
  const details = block.getByText('Технические подробности').parentElement
  expect(details.open).toBe(false)
  fireEvent.click(block.getByText('Технические подробности'))
  expect(details.open).toBe(true)
  expect(block.getAllByText('Vitest 12')).toHaveLength(1)
})

test('открытая карточка следует за вопросом и доставкой, сохраняя выбор и черновик', async () => {
  vi.useFakeTimers()
  try {
    let dispatch = { state: 'running', harness: 'codex', run_id: 7, can_message: true }
    fetch.mockImplementation(async url => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
    await act(async () => { open() })
    const update = async changes => {
      dispatch = { ...dispatch, ...changes }
      await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    }
    const toggle = screen.getByRole('button', { name: 'В работе' })
    const expanded = value => expect(toggle.getAttribute('aria-expanded')).toBe(String(value))
    expanded(false)
    await update({ state: 'waiting', question: 'Какой цвет?', question_version: 1, can_reply: true })
    expanded(true)
    fireEvent.click(toggle)
    await update({ detail: 'Уточнение' })
    expanded(false)
    await update({ question_version: 2 })
    expanded(true)
    await update({ reply_delivery: 'pending', can_reply: false })
    expanded(false)
    fireEvent.click(toggle)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Сохранить текст' } })
    await update({ reply_delivery: 'delivered' })
    expanded(true)
    expect(screen.getByRole('textbox').value).toBe('Сохранить текст')
  } finally {
    vi.useRealTimers()
  }
})

test.each([
  ['Запуск остановлен', { state: 'failed', detail: 'Codex не принял выбор' }, true, 'red'],
  ['Запуск остановлен', { state: 'failed', detail: '403 Forbidden: Access denied',
    last_probe: 1000, next_probe: null }, true, 'red'],
  ['Ход остановился', { detail: 'Нет доступа к npm' }, true, 'red'],
  ['Есть препятствие', { obstacle: 'Нет доступа к файлу', detail: 'Нет доступа к файлу' }, true, 'red'],
  ['Ждёт следующего шага', { detail: null }, false, 'neutral'],
  ['Ход остановился', { recovery: { owner: 'lead' } }, false, 'red'],
  ['Ждёт сети', { waits: { kind: 'network' } }, false, 'red-outline'],
  ['Ждёт лимита', { waits: { kind: 'limit' } }, false, 'red-outline'],
  ['Лимит · ждёт вас', { recovery: { reason: 'limit', owner: 'human' } }, true, 'amber'],
  ['В очереди на запуск', { state: 'queued' }, false, 'neutral'],
  ['Ждёт интеграции', { integration: { state: 'waiting' } }, false, 'neutral'],
  ['Идёт интеграция', { integration: { state: 'active' } }, false, 'blue'],
])('остановка и ожидание — %s', async (heading, fields, attention, tone) => {
  const dispatch = { state: 'idle', harness: 'codex', detail: 'Причина', ...fields }
  fetch.mockImplementation(async url => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  open()
  const button = await screen.findByRole('button', { name: heading })
  expect(button.getAttribute('aria-expanded')).toBe(String(attention))
  const section = button.closest('section')
  expect(section.dataset.tone).toBe(tone)
  if (attention) expect(within(section).getByText(dispatch.detail)).toBeTruthy()
})

test('неудачный возврат сохраняет отчёт о сдаче', async () => {
  const dispatch = { state: 'ready', display_state: 'return_failed',
    report: '## Что изменилось\nСводка готова\n\n## Автопроверки\nпрошли' }
  fetch.mockImplementation(async url => ({ ok: true, json: async () => ({ ...serve(url), dispatch }) }))
  open()
  const block = within(await screen.findByRole('region', { name: 'Готово к проверке' }))
  expect(block.getByText('Сводка готова')).toBeTruthy()
})
