import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, test } from 'vitest'
import DispatchDialogue from './DispatchDialogue'

afterEach(cleanup)

function setScrollGeometry(element, clientHeight, scrollHeight, scrollTop = 0) {
  const geometry = { scrollHeight }
  Object.defineProperties(element, {
    clientHeight: { get: () => clientHeight },
    scrollHeight: { get: () => geometry.scrollHeight },
    scrollTop: {
      get: () => scrollTop,
      set: (value) => { scrollTop = Math.max(0, Math.min(value, geometry.scrollHeight - clientHeight)) },
    },
  })
  return geometry
}

test.each([
  ['внизу', 400, 300, 450, 550],
  ['в середине', 170, 170, 170, 170],
])('при чтении %s размер окна и новая реплика сохраняют место', (_label, start, expanded, afterAppend, collapsed) => {
  const question = { kind: 'question', id: 1, text: 'Какой цвет используем?' }
  const component = (dialogue) => <DispatchDialogue taskId="TASK-001" title="Задача"
    run={{ harness: 'codex', dialogue }} />
  const { rerender } = render(component([question]))
  const log = screen.getByRole('list', { name: 'Диалог с исполнителем' })
  const compact = setScrollGeometry(log, 100, 500, start)
  const history = setScrollGeometry(log.parentElement, 200, 500)
  fireEvent.scroll(log)
  fireEvent.click(screen.getByRole('button', { name: 'Развернуть диалог' }))
  expect(log.parentElement.scrollTop).toBe(expanded)
  compact.scrollHeight = history.scrollHeight = 650
  rerender(component([question, { kind: 'agent', id: 2, text: 'Новая реплика' }]))
  expect(log.parentElement.scrollTop).toBe(afterAppend)
  fireEvent.click(screen.getByRole('button', { name: 'Свернуть' }))
  expect(log.scrollTop).toBe(collapsed)
})

test('диалог без ввода разворачивает сообщения предыдущих поручений', () => {
  render(<DispatchDialogue taskId="TASK-001" title="Задача" collapsePrevious run={{
    harness: 'codex', previous_dialogue: [{ id: 1, kind: 'agent', text: 'Ответ предыдущего исполнителя' }],
  }} />)
  fireEvent.click(screen.getByRole('button', { name: 'Развернуть диалог' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Развёрнутый диалог' }))
  expect(dialog.queryByRole('textbox')).toBeNull()
  const summary = dialog.getByText('Сообщения предыдущих поручений')
  expect(summary.parentElement.open).toBe(false)
  fireEvent.click(summary)
  expect(dialog.getByRole('list', { name: 'Диалог предыдущих поручений' }).textContent)
    .toContain('Ответ предыдущего исполнителя')
  fireEvent.click(dialog.getByRole('button', { name: 'Свернуть' }))
  expect(summary.parentElement.open).toBe(true)
})
