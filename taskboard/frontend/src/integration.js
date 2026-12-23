export const INTEGRATION_LABELS = { active: 'Вносит правки', waiting: 'Ждёт интеграции' }

// Кто сейчас вносит правки в интеграционную ветку и какой по счёту ждёт задача
export function integrationText(place) {
  if (!place) return null
  if (place.state === 'active') return 'Вносит правки в интеграционную ветку.'
  const holder = place.holder ? ` Сейчас правки вносит ${place.holder}.` : ''
  return `Место в очереди на интеграцию: ${place.position}.${holder}`
}
