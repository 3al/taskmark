// Дата и время записи. Диалог поручения и комментарии карточки показывают их
// одинаково: рядом с автором время, день в разделителе, полная дата в подсказке.

const TIME = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit' })
const DAY = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'long' })
const DATED_DAY = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'long' })
const FULL = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'long', timeStyle: 'short' })

// null — время неизвестно, и показывать нечего
export function moment(value) {
  const date = new Date(value || NaN)
  if (Number.isNaN(date.getTime())) return null
  // Год нужен, только если он не текущий
  const day = date.getFullYear() === new Date().getFullYear() ? DAY : DATED_DAY
  return { time: TIME.format(date), day: day.format(date), full: FULL.format(date), iso: date.toISOString() }
}
