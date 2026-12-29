import { useEffect, useRef, useState } from 'react'

// Размеры кнопки: обычная стоит сама по себе, маленькая — в строке рядом с
// текстом (номер задачи), и там иконка должна быть ростом со шрифт, иначе она
// перетягивает строку на себя
const SIZES = {
  md: { box: 'w-5 h-5', icon: 'w-3.5 h-3.5' },
  sm: { box: 'w-4 h-4', icon: 'w-3 h-3' },
}

// Копирование в буфер с подтверждением на 1,2 секунды. При отказе браузера
// подтверждения нет
export function useCopy(text) {
  const [copied, setCopied] = useState(false)
  const timer = useRef(null)
  useEffect(() => () => clearTimeout(timer.current), [])

  const copy = async (e) => {
    e.stopPropagation()
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      clearTimeout(timer.current)
      timer.current = setTimeout(() => setCopied(false), 1200)
    } catch { setCopied(false) }
  }
  return [copied, copy]
}

// Маленькая кнопка-иконка «копировать в буфер» с галочкой-подтверждением
export default function CopyButton({ text, title = 'Скопировать', size = 'md',
                                     className = '', label = '', ariaLabel }) {
  const [copied, copy] = useCopy(text)
  const { box, icon } = SIZES[size] || SIZES.md

  return (
    <button
      onClick={copy}
      aria-label={copied ? undefined : ariaLabel}
      aria-live={label ? 'polite' : undefined}
      data-copy-label={label || undefined}
      data-copied={copied || undefined}
      title={copied ? 'Скопировано!' : title}
      className={`inline-flex items-center justify-center ${label ? 'gap-1.5 px-2 py-1 text-xs' : box} shrink-0 rounded transition
        ${copied ? 'text-emerald-400' : 'text-zinc-400 hover:text-zinc-300 hover:bg-zinc-700/60'}
        ${className}`}
    >
      {copied ? (
        <svg viewBox="0 0 16 16" className={icon} fill="none" stroke="currentColor" strokeWidth="2">
          <path d="M2.5 8.5l3.5 3.5 7-8" />
        </svg>
      ) : (
        <svg viewBox="0 0 16 16" className={icon} fill="none" stroke="currentColor" strokeWidth="1.5">
          <rect x="5.5" y="5.5" width="8" height="9" rx="1.5" />
          <path d="M10.5 5.5v-2A1.5 1.5 0 0 0 9 2H4a1.5 1.5 0 0 0-1.5 1.5V10A1.5 1.5 0 0 0 4 11.5h1.5" />
        </svg>
      )}
      {label && <span>{copied ? 'Скопировано' : label}</span>}
    </button>
  )
}
