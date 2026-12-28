// Общий признак для карточки, плашек и списка «Ждут вас».
export function dispatchAttention(run) {
  const failedReply = run.reply_delivery === 'failed'
  const question = !run.reply_delivery && Boolean(run.question || run.display_state === 'question')
  const stopped = !run.recovery && !run.waits && !run.integration && !run.next_probe &&
    (run.state === 'failed' || (run.state === 'idle' && Boolean(run.detail || run.obstacle)))
  // Возврат не начался, сама сдача по-прежнему доступна в карточке.
  const failedReturn = run.display_state === 'return_failed'
  const human = Boolean(failedReturn || stopped || failedReply || run.reply_interrupted || question || run.state === 'input'
    || (!run.waits && run.recovery?.owner === 'human' && !run.reply_delivery))
  let stop = null
  if (!question && !failedReply && !run.reply_interrupted) {
    if (run.obstacle) stop = 'obstacle'
    else if (stopped) stop = run.state === 'failed' ? 'failed' : 'halted'
  }
  return { human, stop, question, failedReply }
}

export const stopLabels = {
  obstacle: 'Есть препятствие',
  failed: 'Запуск остановлен',
  halted: 'Ход остановился',
}
