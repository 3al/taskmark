import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'

// Диалог и события разворачиваются на всю панель одинаково: здесь кнопка, верхняя строка, клавиши и место чтения.

const READING_BLOCKS = '.dispatch-entry-text :is(p, li, pre, th, td, h1, h2, h3, h4, h5, h6),'
  + '.dispatcher-event-body :is(small, span, p, li, pre, th, td, h1, h2, h3, h4, h5, h6, summary, details)'

export function atEnd(scroller) {
  return scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2
}

function readingAnchor(scroller) {
  const { top } = scroller.getBoundingClientRect()
  const blocks = scroller.querySelectorAll(READING_BLOCKS)
  const block = [...blocks].find(element => element.getBoundingClientRect().bottom > top + 1)
  if (!block) return { scrollTop: scroller.scrollTop }
  const rect = block.getBoundingClientRect()
  const y = Math.max(top, rect.top) + 2
  const x = rect.left + 2
  const document = scroller.ownerDocument
  let range = document.caretRangeFromPoint?.(x, y)
  if (!range) {
    const caret = document.caretPositionFromPoint?.(x, y)
    if (caret) {
      range = document.createRange()
      range.setStart(caret.offsetNode, caret.offset)
      range.collapse(true)
    }
  }
  if (range && block.contains(range.startContainer)) {
    // На пустой строке кода у точки нет размеров, их даёт сам перенос строки
    if (!range.getBoundingClientRect().height && range.startOffset < range.startContainer.length) {
      range.setEnd(range.startContainer, range.startOffset + 1)
    }
    const point = range.getBoundingClientRect()
    if (point.height) return { block, range, gap: point.top - top }
  }
  return { block, gap: rect.top - top }
}

function restoreReading(scroller, anchor) {
  if (!anchor.block || !scroller.contains(anchor.block)) {
    scroller.scrollTop = anchor.scrollTop ?? 0
    return
  }
  const rect = (anchor.range || anchor.block).getBoundingClientRect()
  scroller.scrollTop += rect.top - scroller.getBoundingClientRect().top - anchor.gap
}

// restored — место, которое вернул applyPlace. Пока его не прокрутили, повторная смена режима берёт прежний фрагмент
export function readPlace(scroller, restored, canFollow) {
  if (!scroller) return { anchor: null, bottom: false }
  const anchor = restored?.scroller === scroller && restored.scrollTop === scroller.scrollTop ? restored.anchor : null
  const bottom = !anchor && canFollow && atEnd(scroller)
  return { anchor: bottom ? null : anchor || readingAnchor(scroller), bottom }
}

export function applyPlace(scroller, { anchor = null, bottom }) {
  if (!scroller) return null
  if (bottom) scroller.scrollTop = scroller.scrollHeight
  else if (anchor) restoreReading(scroller, anchor)
  return { scroller, scrollTop: scroller.scrollTop, anchor }
}

// frame — раскрываемый блок. Его родитель держит место в обычном виде, пока блок лежит поверх панели.
export function useExpandedView(onEscape) {
  const [expanded, setExpanded] = useState(false)
  const controls = useId()
  const frame = useRef(null)
  const expandButton = useRef(null)
  const collapseButton = useRef(null)
  const hostScroll = useRef(null)

  function toggle() {
    if (!expanded) {
      const holder = frame.current.parentElement
      holder.style.minHeight = `${holder.offsetHeight}px`
      // Высота карточки может увеличиться и ограничить её прежнюю прокрутку.
      hostScroll.current = ['.task-content', '.dispatcher-task', '.dispatcher-layout']
        .map(selector => holder.closest(selector)).filter(Boolean)
        .map(element => [element, element.scrollTop])
    }
    setExpanded(!expanded)
  }

  useLayoutEffect(() => {
    if (expanded) {
      collapseButton.current?.focus({ preventScroll: true })
      const holder = frame.current.parentElement
      // Блок могут убрать, не сворачивая, а его родитель останется
      return () => { holder.style.minHeight = '' }
    }
    if (!hostScroll.current) return
    for (const [element, top] of hostScroll.current) element.scrollTop = top
    hostScroll.current = null
    expandButton.current?.focus({ preventScroll: true })
  }, [expanded])

  useEffect(() => {
    if (!expanded) return
    function onKeyDown(event) {
      const block = frame.current
      if (block.closest('[hidden], [aria-hidden="true"], [data-dialogue-covered="true"]')) return
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        onEscape()
      }
      if (event.key === 'Tab') {
        const targets = [...block.querySelectorAll('button, a[href], textarea, summary, [tabindex="0"]')]
          .filter(element => !element.disabled && !element.closest('details:not([open]) > :not(summary)'))
        const first = targets[0]
        const last = targets.at(-1)
        if (!block.contains(event.target) || event.target === (event.shiftKey ? first : last)) {
          event.preventDefault()
          event.stopPropagation()
          const next = event.shiftKey ? last : first
          next.focus()
        }
      }
    }
    // Щелчок по тексту может вернуть фокус в body. Esc всё равно сворачивает блок.
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  })

  return { expanded, toggle, controls, frame, expandButton, collapseButton }
}

function ToggleButton({ button, expanded, controls, label, onClick }) {
  return (
    <button ref={button} type="button" className="dispatch-dialogue-toggle" aria-label={label} title={label}
            aria-expanded={expanded} aria-controls={controls} onClick={onClick}>
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6"
           strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d={expanded ? 'M9 3v6H3m12 12v-6h6' : 'M14 4h6v6M4 14v6h6m10-16-6 6M4 20l6-6'} />
      </svg>
      <span>{label}</span>
    </button>
  )
}

export function ExpandButton({ view, label, onClick }) {
  return <ToggleButton button={view.expandButton} expanded={false} controls={view.controls} label={label} onClick={onClick} />
}

export function ExpandedHeading({ taskId, title, agent, view, onCollapse }) {
  return (
    <div className="dispatch-dialogue-heading font-mono text-[13px] leading-[1.55] text-[#dedee3]">
      <strong className="shrink-0 text-zinc-100">{taskId}</strong>
      <span className="min-w-0 flex-1 truncate" title={title}>{title}</span>
      <span className="shrink-0 text-zinc-400">{agent}</span>
      <ToggleButton button={view.collapseButton} expanded controls={view.controls} label="Свернуть" onClick={onCollapse} />
    </div>
  )
}
