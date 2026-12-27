// Состояние отправки ответа на текущую версию вопроса.
export const REPLY_DELIVERY = {
  pending: { label: 'Ответ ожидает доставки', tone: 'neutral' },
  delivered: { label: 'Ответ передан', tone: 'blue' },
  failed: { label: 'Ответ не доставлен', tone: 'red' },
}

export const REPLY_FAILED_NEXT = 'Откройте чат исполнителя и отправьте ответ там.'
