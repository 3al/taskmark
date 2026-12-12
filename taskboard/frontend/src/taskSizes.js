// Размеры задачи: подписи и стили метки.
//
// Дубль каталога из backend/config.py (`TASK_SIZES`) — как палитры статусов и
// типов: классы Tailwind собираются статически, поэтому `text-${color}` не
// сработал бы. Согласованность списков проверяет тест test_task_size.py.
//
// Размер — оценка объёма («браться ли за это сейчас»), а не вид работы: за
// «что это за работа» отвечает тип. Цвет усиливает градацию объёма: спокойный
// зелёный S, голубой M, предупреждающий янтарный L и красный XL. В списке
// выбора и на превью используются одни и те же цвета.
export const TASK_SIZES = {
  S: {
    label: 'S', hint: 'мелкая правка, один заход',
    mark: 'text-emerald-400', badge: 'border-emerald-700/60 text-emerald-300',
  },
  M: {
    label: 'M', hint: 'обычная задача на сессию',
    mark: 'text-sky-400', badge: 'border-sky-700/60 text-sky-300',
  },
  L: {
    label: 'L', hint: 'несколько сессий, лучше с планом',
    mark: 'text-amber-400', badge: 'border-amber-700/60 text-amber-300',
  },
  XL: {
    label: 'XL', hint: 'стоит разбить на задачи',
    mark: 'text-rose-400', badge: 'border-rose-700/60 text-rose-300',
  },
}

// Регистр приводим здесь: доска присылает канон, а окно задачи читает
// frontmatter, который правят руками — `size: l` это тот же размер
export function taskSize(key) {
  return TASK_SIZES[String(key || '').trim().toUpperCase()] || null
}

export const SIZE_KEYS = Object.keys(TASK_SIZES)
