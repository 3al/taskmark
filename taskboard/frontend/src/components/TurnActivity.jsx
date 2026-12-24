import { useEffect, useState } from 'react'

export const ACTIVITY_MARKS = { silent: 'Нет признаков жизни', long: 'Долгая команда' }
// Диспетчер обновляет сведения каждые несколько секунд. Старше — он стоит.
const STALE = 60

function duration(seconds) {
  if (seconds < 60) return 'меньше минуты'
  const total = Math.floor(seconds / 60)
  const hours = Math.floor(total / 60)
  return hours ? `${hours} ч ${total % 60} мин` : `${total} мин`
}

function ago(seconds) {
  return seconds < 60 ? 'только что' : `${duration(seconds)} назад`
}

function programs(activity) {
  if (!activity.command || !activity.mark) return null
  if (activity.programs === null) return 'Работают ли программы команды, неизвестно.'
  return activity.programs ? 'Программы команды работают.' : 'Программы команды сейчас не работают.'
}

export default function TurnActivity({ activity }) {
  const [now, setNow] = useState(() => Date.now() / 1000)
  useEffect(() => {
    setNow(Date.now() / 1000)
    const timer = setInterval(() => setNow(Date.now() / 1000), 15000)
    return () => clearInterval(timer)
  }, [activity.checked])
  const stale = now - activity.checked > STALE
  const moment = stale ? activity.checked : now
  const worked = activity.started ? `Работает ${duration(moment - activity.started)}` : 'Начало хода неизвестно'
  const acted = activity.acted ? `последнее действие ${ago(moment - activity.acted)}`
    : 'время последнего действия неизвестно'
  const state = programs(activity)
  return (
    <div className="text-sm tabular-nums">
      <p className="break-words">{worked}, {acted}{activity.command ? `: ${activity.command}` : ''}</p>
      {state && <p>{state}</p>}
      {stale && <p>Сведения на {new Date(activity.checked * 1000).toLocaleTimeString('ru-RU')}, диспетчер их не обновляет.</p>}
    </div>
  )
}
