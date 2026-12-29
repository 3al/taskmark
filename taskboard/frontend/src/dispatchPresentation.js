import { dispatchAttention, stopLabels } from './dispatchAttention'
import { INTEGRATION_LABELS } from './integration'
import { REPLY_DELIVERY } from './replyDelivery'

const STATES = {
  queued: ['В очереди на запуск', 'neutral'],
  starting: ['Запускается', 'blue'],
  running: ['В работе', 'blue'],
  revision: ['На доработке', 'blue'],
  idle: ['Ждёт следующего шага', 'neutral'],
  suspended: ['Приостановлено', 'neutral'],
  returning: ['Ожидает доработки', 'neutral'],
  return_failed: ['Доработка не началась', 'red'],
  unknown: ['Состояние неизвестно', 'neutral'],
  reconcile: ['Уточняем состояние', 'neutral'],
  question: ['Нужен ваш ответ', 'amber'],
  input: ['Ждёт ввода', 'amber'],
  interrupted: ['Ход прервался', 'red'],
  stopped: ['Ход остановлен', 'amber'],
  limit: ['Лимит исчерпан', 'red-outline'],
  limit_manual: ['Лимит · ждёт вас', 'amber'],
  limit_wait: ['Ждёт лимита', 'red-outline'],
  network: ['Ждёт сети', 'red-outline'],
  ...Object.fromEntries(Object.entries(stopLabels).map(([key, label]) => [key, [label, 'red']])),
  ready: ['Готово к проверке', 'green'],
  working: ['В работе', 'blue'],
  waiting: ['Ждёт ответа', 'amber'],
  integration_active: [INTEGRATION_LABELS.active, 'blue'],
  integration_waiting: [INTEGRATION_LABELS.waiting, 'neutral'],
  reply_pending: [REPLY_DELIVERY.pending.label, REPLY_DELIVERY.pending.tone],
  reply_failed: [REPLY_DELIVERY.failed.label, REPLY_DELIVERY.failed.tone],
}

export const STOP_STATES = [...Object.keys(stopLabels), 'return_failed', 'interrupted', 'stopped', 'reply_failed']

export const inRevision = run => run.stages?.some(step => step.id.startsWith('revision-') && step.status !== 'done')

export function badgeState(run) {
  const { stop, question, failedReply } = dispatchAttention(run)
  const state = run.display_state || run.state
  if (failedReply) return 'reply_failed'
  if (run.reply_interrupted || state === 'interrupted') return 'interrupted'
  if (stop && ['idle', 'failed'].includes(state)) return stop
  if (question && run.display_state !== 'waiting') return 'question'
  if (run.waits?.kind === 'limit') return 'limit_wait'
  if (run.waits) return run.waits.kind
  if (state === 'limit' || run.recovery?.reason === 'limit') {
    return run.recovery?.owner === 'human' ? 'limit_manual' : 'limit'
  }
  if (run.recovery?.reason === 'stopped') return 'stopped'
  if (['approval', 'input'].includes(run.recovery?.reason)) return 'input'
  if (run.reply_delivery === 'pending') return 'reply_pending'
  if (state === 'waiting' && run.reply_delivery === 'delivered') return 'idle'
  if (run.integration && ['running', 'idle'].includes(state)) return `integration_${run.integration.state}`
  if (state === 'running' && (run.revision || inRevision(run))) return 'revision'
  if (state === 'idle' && run.recovery) return 'halted'
  return state
}

export function stateLabel(state, waits) {
  const [label, tone] = state === 'place' && waits?.task_id
    ? [`Ждёт ${waits.task_id}`, 'neutral'] : STATES[state] || STATES.unknown
  return { label, tone }
}

export function assignmentLabel(run) {
  const state = badgeState(run)
  const appearance = stateLabel(state, run.waits)
  const reply = REPLY_DELIVERY[run.reply_delivery]
  if (!reply || state === 'reply_failed' || state === 'reply_pending') return appearance
  if (['running', 'revision', 'idle'].includes(state)) return reply
  return { ...appearance, label: `${appearance.label} · ${reply.label}` }
}
