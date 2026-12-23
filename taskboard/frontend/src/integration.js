export const INTEGRATION_LABELS = { active: 'Идёт интеграция', waiting: 'Ждёт интеграции' }

// Что происходит с задачей при интеграции: её очередь или место в ожидании
export function integrationText(place) {
  if (!place) return null
  if (place.state === 'active') return `Идёт интеграция: объединяет правки с ${place.branch} и проверяет.`
  const holder = place.holder ? ` Сейчас идёт интеграция ${place.holder}.` : ''
  return `Место в очереди на интеграцию: ${place.position}.${holder}`
}
