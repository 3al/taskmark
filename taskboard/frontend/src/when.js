// Дата и время записи. Диалог поручения и комментарии карточки показывают их
// одинаково: рядом с автором время, день в разделителе, полная дата в подсказке.

const TIME = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit' })
const DAY = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'long' })
const DATED_DAY = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'long' })
const FULL = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'long', timeStyle: 'short' })
const DAYS = new Intl.DateTimeFormat('ru-RU', { day: '2-digit', month: '2-digit' })
const DAY_FORMS = { one: 'день', few: 'дня', many: 'дней' }
const PLURAL_RULES = new Intl.PluralRules('ru')

function calendarDay(date) {
  return Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / 86400000
}

export function deadline(seconds) {
  const date = new Date(seconds * 1000)
  const time = TIME.format(date)
  const days = calendarDay(date) - calendarDay(new Date(Date.now()))
  if (!days) return `в ${time}`
  if (days === 1) return `завтра в ${time}`
  const offset = days > 1 ? `, через ${days} ${DAY_FORMS[PLURAL_RULES.select(days)]}` : ''
  return `${DAYS.format(date)} в ${time}${offset}`
}

// null — время неизвестно, и показывать нечего
export function moment(value) {
  const date = new Date(value || NaN)
  if (Number.isNaN(date.getTime())) return null
  // Год нужен, только если он не текущий
  const day = date.getFullYear() === new Date().getFullYear() ? DAY : DATED_DAY
  return { time: TIME.format(date), day: day.format(date), full: FULL.format(date), iso: date.toISOString() }
}
