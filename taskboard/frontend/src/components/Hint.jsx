import { useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

// Пояснение открывает только сам значок: подпись строки ставится рядом, вне Hint.
// symbol заменяет ⓘ другим значком, onActivate отдаёт нажатие действию, compact — короткая подпись по ширине текста.
export default function Hint({ label, symbol, compact, className = '', children, onActivate }) {
  const [hint, setHint] = useState(null)
  const button = useRef(null)
  const pointer = useRef('')
  const timeout = useRef(null)
  const id = useId()
  function show(trigger) {
    clearTimeout(timeout.current)
    setHint({ trigger, rect: button.current.getBoundingClientRect() })
  }
  function close() {
    clearTimeout(timeout.current)
    setHint(null)
  }
  // Открытое фокусом или касанием пояснение проходящий указатель не перехватывает
  function enter() {
    clearTimeout(timeout.current)
    if (!hint) show('hover')
  }
  function leave() {
    if (hint?.trigger !== 'hover') return
    // Короткие подписи стоят вплотную: соседняя не должна застать прежнюю
    if (compact) close()
    else timeout.current = setTimeout(close, 120)
  }
  useEffect(() => {
    if (!hint) return
    const dismissOutside = event => {
      if (!button.current?.contains(event.target) && !document.getElementById(id)?.contains(event.target)) close()
    }
    // При наведении фокус вне значка, поэтому Escape ловится раньше обработчиков окна
    const dismissKey = event => {
      if (event.key !== 'Escape') return
      event.stopPropagation()
      close()
    }
    window.addEventListener('keydown', dismissKey, true)
    window.addEventListener('pointerdown', dismissOutside)
    window.addEventListener('scroll', close, true)
    window.addEventListener('resize', close)
    return () => {
      clearTimeout(timeout.current)
      window.removeEventListener('keydown', dismissKey, true)
      window.removeEventListener('pointerdown', dismissOutside)
      window.removeEventListener('scroll', close, true)
      window.removeEventListener('resize', close)
    }
  }, [hint, id])
  const room = Math.min(250, window.innerWidth - 16)
  return (
    <>
      <button type="button" ref={button} className={`dispatcher-hint-button ${className}`} aria-label={label}
              aria-describedby={hint ? id : undefined} onPointerDown={event => { pointer.current = event.pointerType }}
              onPointerEnter={event => { if (event.pointerType === 'mouse') enter() }}
              onPointerLeave={leave} onFocus={() => { if (pointer.current !== 'touch') show('focus') }}
              onBlur={() => { pointer.current = ''; close() }}
              onClick={() => {
                if (onActivate) { close(); onActivate() }
                else if (hint?.trigger === 'tap') close()
                else show('tap')
              }}>
        {symbol ? <span aria-hidden="true" className="inline-flex">{symbol}</span> : (
          <svg width="15" height="15" aria-hidden="true" viewBox="0 0 16 16" fill="none">
            <circle cx="8" cy="8" r="6.5" stroke="currentColor" strokeWidth="1.25" />
            <circle cx="8" cy="5" r="1" fill="currentColor" />
            <path d="M8 7.5v4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
          </svg>
        )}
      </button>
      {hint && createPortal(
        <span id={id} role="tooltip" className="dispatcher-tooltip"
              onPointerEnter={() => clearTimeout(timeout.current)} onPointerLeave={leave}
              style={{ width: compact ? 'max-content' : room, maxWidth: room,
                left: Math.max(8, Math.min(hint.rect.left, window.innerWidth - room - 8)),
                ...(window.innerHeight - hint.rect.bottom < 120
                  ? { bottom: window.innerHeight - hint.rect.top + 4 }
                  : { top: hint.rect.bottom + 4 }) }}>{children}</span>,
        document.body,
      )}
    </>
  )
}
