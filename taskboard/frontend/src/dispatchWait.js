import { badgeState } from './dispatchPresentation'
import { deadline } from './when'

const CANCELLED = 'Автопродолжение отменено.'
export const LIMIT_CANCELLED = `${CANCELLED} Попросите ведущего продолжить задачу.`

export function waitExplanation(run) {
  const state = badgeState(run)
  if (state === 'limit_manual' && run.detail?.endsWith(CANCELLED)) return LIMIT_CANCELLED
  if (!run.next_probe) return null
  if (state === 'network') return `После сбоя сети запуск повторится ${deadline(run.next_probe)}.`
  if (state !== 'limit') return null
  return run.limit_until
    ? `Лимит вернётся ${deadline(run.limit_until)}, затем работа продолжится сама.`
    : `Когда вернётся лимит, неизвестно. Следующая проверка ${deadline(run.next_probe)}.`
}
