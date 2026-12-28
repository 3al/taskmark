import { Fragment, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import ReactMarkdown from 'react-markdown'
import { api } from '../api'
import Hint from './Hint'
import { harnessName } from '../harness'
import { mdComponents } from '../markdown'
import { moment } from '../when'

const replyLabels = (agent) => ({
  queued: `принято, ждём свободного хода ${agent}`,
  verifying: 'сверяем доставку',
  failed: `${agent} отклонил ответ`,
  superseded: 'вопрос изменился до доставки',
  unknown: 'неизвестно, дошло ли',
})

const MESSAGE_LABELS = {
  queued: 'ожидает доставки',
  verifying: 'ожидает доставки',
  failed: 'не доставлено',
  unknown: 'неизвестно, дошло ли',
}

const UNDELIVERED = ['failed', 'superseded']

export const dialogueMarkdown = {
  ...mdComponents,
  a: ({ href, children }) => (
    /^https?:\/\//i.test(href || '')
      ? <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>
      : <span>{children}</span>
  ),
  img: ({ alt }) => <span>{alt}</span>,
}

export function hasDispatchDialogue(run) {
  return Boolean(run.can_message || run.can_reply || run.consultation_notice || run.dialogue?.length || run.previous_dialogue?.length)
}

function DispatchForm({ taskId, project, run, onAccepted, canReply, canMessage,
                        menuOpen, setMenuOpen, menuButton, closeMenu }) {
  const field = useId()
  const menuId = useId()
  const [text, setText] = useState('')
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const attempts = useRef(new Map())
  const replyAction = Boolean((run.question && !run.reply_delivery) || canReply)

  async function send(reply) {
    const answer = text.trim()
    if (!answer || sending || (reply ? !canReply : !canMessage)) return
    const key = JSON.stringify([reply ? run.question_version : null, answer])
    if (!attempts.current.has(key)) {
      attempts.current.set(key, crypto.getRandomValues(new Uint32Array(4)).join('-'))
    }
    setMenuOpen(false)
    setSending(true)
    setError('')
    try {
      const address = {
        run_id: run.run_id,
        session_id: run.session_id || '',
        text: answer,
        request_id: attempts.current.get(key),
      }
      if (reply) {
        const { reply: accepted } = await api.dispatchReply(taskId, project, {
          ...address, question_id: run.question_id, question_version: run.question_version,
        })
        onAccepted({ ...accepted, kind: 'reply' })
      } else {
        const { message } = await api.dispatchMessage(taskId, project, address)
        onAccepted({ ...message, kind: 'message' })
      }
      attempts.current.delete(key)
      setText('')
    } catch (failure) {
      setError(failure.message)
    } finally {
      setSending(false)
    }
  }

  const buttonLabel = replyAction ? 'Ответить на вопрос' : 'Отправить сообщение'
  return (
    <form onSubmit={(event) => { event.preventDefault(); send(replyAction) }}
          onKeyDown={(event) => {
            if (event.key === 'Escape' && menuOpen) {
              event.stopPropagation()
              closeMenu()
            }
          }} className="space-y-2 border-t border-[#2f2f36] p-3">
      <label htmlFor={field}>Сообщение исполнителю</label>
      {run.consultation && <p className="text-zinc-400">Консультация · Только чтение</p>}
      <textarea id={field}
                value={text} rows={2} maxLength={4000}
                onChange={(event) => setText(event.target.value)} disabled={sending}
                className="block w-full resize-y rounded border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-zinc-100
                           placeholder:text-zinc-500 focus:border-amber-400 focus:outline-none" />
      {error && <p role="alert" className="text-red-300">{error}</p>}
      <div className="flex items-center gap-1">
        <button type="submit" disabled={sending || !text.trim() || (replyAction && !canReply)}
                className="rounded border border-[#b4831e] bg-[#2a2110] px-3 py-1 text-amber-200
                           enabled:hover:bg-amber-500/20 disabled:opacity-50">
          {sending ? 'Отправляем…' : buttonLabel}
        </button>
        {replyAction && canMessage && (
          <button ref={menuButton} type="button" aria-label="Действия с сообщением"
                  aria-expanded={menuOpen} aria-controls={menuId} disabled={sending}
                  className="rounded border border-[#b4831e] bg-[#2a2110] px-2 py-1 text-amber-200 hover:bg-amber-500/20"
                  onClick={() => setMenuOpen(!menuOpen)}>
            <span aria-hidden="true">▾</span>
          </button>
        )}
      </div>
      {menuOpen && replyAction && canMessage && (
        <div id={menuId}>
          <button type="button" disabled={sending || !text.trim()} onClick={() => send(false)}
                  className="rounded border border-zinc-700 px-3 py-1 text-zinc-200 enabled:hover:bg-zinc-800 disabled:opacity-50">
            Отправить без закрытия вопроса
          </button>
        </div>
      )}
    </form>
  )
}

// Состояние сообщения приходит с доски, поэтому повтор уходит с ID, производным от исходного:
// второе нажатие и вторая вкладка не создадут ещё одну копию.
function ResendButton({ taskId, project, run, entry, onAccepted }) {
  const [state, setState] = useState('')
  async function resend() {
    setState('sending')
    try {
      const { message } = await api.dispatchMessage(taskId, project, {
        run_id: run.run_id, session_id: run.session_id || '', text: entry.text, request_id: `resend-${entry.id}`,
      })
      setState('sent')
      onAccepted({ ...message, kind: 'message' })
    } catch (failure) {
      setState(failure.message)
    }
  }
  if (state === 'sent') return null
  return (
    <>
      <Hint label="Отправить ещё раз" symbol={state === 'sending' ? 'Отправляем…' : 'Отправить ещё раз'} compact
            className="resend-button" onActivate={() => { if (state !== 'sending') resend() }}>
        Исполнитель может получить сообщение дважды
      </Hint>
      {state && state !== 'sending' && <span role="alert" className="entry-mark text-red-300">{state}</span>}
    </>
  )
}

const AUTHORS = {
  agent: { label: 'Исполнитель', role: 'role-executor' },
  lead: { label: 'Ведущий', role: 'role-lead' },
  user: { label: 'Вы', role: 'role-user' },
}

function entryAuthor(entry) {
  if (entry.source === 'lead') return AUTHORS.lead
  return ['question', 'reaction', 'agent'].includes(entry.kind) ? AUTHORS.agent : AUTHORS.user
}

function DialogueEntries({ entries, agent, openQuestion, summarizedReply, resend, log, onScroll,
                           label = 'Диалог с исполнителем' }) {
  let day = null
  return (
    <ol ref={log} aria-label={label} aria-live="polite" onScroll={onScroll}
        className="dispatch-dialogue-entries max-h-64 overflow-y-auto pb-1">
      {entries.map((entry) => {
        const author = entryAuthor(entry)
        const reply = entry.kind === 'reply'
        const message = entry.kind === 'message'
        const delivered = (reply || message) && entry.state === 'delivered'
        const summarized = reply && entry.question_version === summarizedReply && entry.state !== 'unknown'
        const state = message ? MESSAGE_LABELS[entry.state] : reply && !summarized && replyLabels(agent)[entry.state]
        const at = moment(entry.occurred_at)
        // Реплика без времени остаётся в текущем дне: своего у неё нет
        const newDay = at && at.day !== day
        if (newDay) day = at.day
        return (
          <Fragment key={entry.id}>
            {newDay && <li className="day-divider">{at.day}</li>}
            <li className={`thread-entry ${author.role}`}>
              <div className="flex flex-wrap items-baseline gap-x-2">
                <span className="inline-flex items-baseline gap-x-2">
                  <span className="role-name">{author.label}</span>
                  {at && <time className="entry-time" dateTime={at.iso} title={at.full}>{at.time}</time>}
                  {delivered && (
                    <span className="entry-mark text-zinc-400" role="img" aria-label="Доставлено" title="Доставлено">✓</span>
                  )}
                </span>
                {entry.source === 'telegram' && <span className="entry-mark text-zinc-400">Из Telegram</span>}
                {entry.kind === 'question' && entry.id === openQuestion && (
                  <span className="entry-mark text-amber-300">вопрос</span>
                )}
                {state && (
                  <span className={`entry-mark ${UNDELIVERED.includes(entry.state) ? 'text-rose-300' : 'text-zinc-400'}`}>{state}</span>
                )}
                {/* Своё дополнение повторяет сам ведущий: с доски оно ушло бы от имени пользователя */}
                {resend && entry.kind === 'message' && entry.state === 'unknown' && !entry.resent && entry.source !== 'lead' && (
                  <ResendButton {...resend} entry={entry} />
                )}
                {entry.detail && <span className="entry-mark text-zinc-400">{entry.detail}</span>}
              </div>
              <div className="dispatch-entry-text md-body break-words">
                <ReactMarkdown skipHtml components={dialogueMarkdown}>{entry.text}</ReactMarkdown>
              </div>
            </li>
          </Fragment>
        )
      })}
    </ol>
  )
}

function atEnd(scroller) {
  return scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2
}

function readingAnchor(scroller) {
  const { top } = scroller.getBoundingClientRect()
  const blocks = scroller.querySelectorAll('.dispatch-entry-text :is(p, li, pre, th, td, h1, h2, h3, h4, h5, h6)')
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
    return { block, range, gap: range.getBoundingClientRect().top - top }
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

function DialogueButton({ button, expanded, controls, onClick }) {
  const label = expanded ? 'Свернуть' : 'Развернуть диалог'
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

export default function DispatchDialogue({ taskId, title, project, run, compactActionHost, collapsePrevious = false }) {
  const [accepted, setAccepted] = useState([])
  const [expanded, setExpanded] = useState(false)
  const [menuOpen, setMenuOpen] = useState(false)
  const controls = useId()
  const slot = useRef(null)
  const thread = useRef(null)
  const conversation = useRef(null)
  const currentLog = useRef(null)
  const previousLog = useRef(null)
  const lastList = useRef(null)
  const followEnd = useRef(true)
  const position = useRef(null)
  const restored = useRef(null)
  const hostScroll = useRef([])
  const expandButton = useRef(null)
  const collapseButton = useRef(null)
  const menuButton = useRef(null)
  const agent = harnessName(run.harness)
  const history = run.dialogue || []
  const entries = [...history, ...accepted.filter((entry) => !history.some((row) => row.id === entry.id))]
  const hasEntries = entries.length > 0
  const answered = entries.some((entry) => entry.kind === 'reply' && entry.question_version === run.question_version)
  const canReply = run.can_reply && !answered
  const canMessage = run.can_message
  const canOpenMenu = canMessage && Boolean((run.question && !run.reply_delivery) || canReply)
  const previous = run.previous_dialogue || []
  const onAccepted = (entry) => setAccepted((old) =>
    [...old.filter((row) => row.id !== entry.id && !history.some((saved) => saved.id === row.id)), entry])

  function rememberScroll(event) {
    const scroller = event.currentTarget
    if (restored.current?.scroller === scroller && restored.current.scrollTop === scroller.scrollTop) return
    restored.current = null
    if (scroller !== conversation.current) lastList.current = scroller
    followEnd.current = scroller !== previousLog.current && atEnd(scroller)
  }

  function scrollToLatest(scroller) {
    scroller.scrollTop = scroller.scrollHeight
    restored.current = { scroller, scrollTop: scroller.scrollTop, anchor: null }
  }

  function closeMenu() {
    setMenuOpen(false)
    menuButton.current?.focus({ preventScroll: true })
  }

  function changeMode() {
    const archive = previousLog.current
    const compact = lastList.current === archive && archive?.closest('details').open
      ? archive : currentLog.current || archive
    const scroller = expanded ? conversation.current : compact
    const remembered = restored.current
    const anchor = remembered?.scroller === scroller && remembered.scrollTop === scroller.scrollTop
      ? remembered.anchor : null
    const bottom = scroller && !anchor && compact !== archive && atEnd(scroller)
    position.current = { anchor: !bottom && scroller ? anchor || readingAnchor(scroller) : null, compact, bottom }
    if (!expanded) {
      slot.current.style.minHeight = `${slot.current.offsetHeight}px`
      // Высота карточки может увеличиться и ограничить её прежнюю прокрутку.
      hostScroll.current = ['.task-content', '.dispatcher-task', '.dispatcher-layout']
        .map(selector => slot.current.closest(selector)).filter(Boolean)
        .map(element => [element, element.scrollTop])
    }
    setMenuOpen(false)
    setExpanded(!expanded)
  }

  useLayoutEffect(() => {
    const pending = position.current
    if (pending) {
      const archive = previousLog.current
      const anchoredArchive = pending.anchor?.block && archive?.contains(pending.anchor.block)
      const scroller = expanded ? conversation.current : anchoredArchive ? archive : pending.compact
      restored.current = null
      if (scroller && pending.bottom) scrollToLatest(scroller)
      if (scroller && pending.anchor) {
        restoreReading(scroller, pending.anchor)
        restored.current = { scroller, scrollTop: scroller.scrollTop, anchor: pending.anchor }
      }
      followEnd.current = Boolean(pending.bottom)
      lastList.current = scroller === archive ? archive : null
      position.current = null
      if (!expanded) {
        slot.current.style.minHeight = ''
        for (const [element, top] of hostScroll.current) element.scrollTop = top
        hostScroll.current = []
      }
      (expanded ? collapseButton : expandButton).current?.focus({ preventScroll: true })
    } else if (followEnd.current) {
      const scroller = expanded ? conversation.current : currentLog.current
      if (scroller) scrollToLatest(scroller)
    }
  }, [expanded, entries.length])

  useLayoutEffect(() => {
    if (expanded && (!thread.current.contains(document.activeElement) || document.activeElement.disabled)) {
      collapseButton.current?.focus({ preventScroll: true })
    }
  }, [expanded, canReply, canMessage])

  useEffect(() => {
    const scroller = expanded ? conversation.current : currentLog.current
    if (!scroller || typeof ResizeObserver === 'undefined') return
    // Секция карточки может открыться уже после загрузки переписки.
    const observer = new ResizeObserver(() => {
      if (followEnd.current) scrollToLatest(scroller)
    })
    observer.observe(scroller)
    if (currentLog.current?.lastElementChild) observer.observe(currentLog.current.lastElementChild)
    return () => observer.disconnect()
  }, [expanded, hasEntries, entries.length])

  useEffect(() => {
    if (!expanded) return
    function onKeyDown(event) {
      if (thread.current.closest('[hidden], [aria-hidden="true"], [data-dialogue-covered="true"]')) return
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        if (menuOpen && canOpenMenu) closeMenu()
        else changeMode()
      }
      if (event.key === 'Tab') {
        const targets = [...thread.current.querySelectorAll('button, a[href], textarea, summary, [tabindex="0"]')]
          .filter(element => !element.disabled && !element.closest('details:not([open]) > :not(summary)'))
        const first = targets[0]
        const last = targets.at(-1)
        if (!thread.current.contains(event.target) || event.target === (event.shiftKey ? first : last)) {
          event.preventDefault()
          event.stopPropagation()
          const next = event.shiftKey ? last : first
          next.focus()
        }
      }
    }
    // Щелчок по тексту может вернуть фокус в body. Esc всё равно закрывает диалог.
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  })

  const expand = <DialogueButton button={expandButton} controls={controls} expanded={false} onClick={changeMode} />
  return (
    <div ref={slot} className="dispatch-dialogue-slot">
      <div ref={thread} role={expanded ? 'dialog' : undefined}
           aria-label={expanded ? 'Развёрнутый диалог' : undefined} aria-modal={expanded || undefined}
           className={`dispatcher-thread overflow-hidden rounded-md border border-[#2f2f36] bg-[#0b0b0d] font-mono text-[13px] leading-[1.55] text-[#dedee3]${expanded ? ' dispatch-dialogue-expanded' : ''}`}>
        {expanded ? <div className="dispatch-dialogue-heading">
          <strong className="shrink-0 text-zinc-100">{taskId}</strong>
          <span className="min-w-0 flex-1 truncate" title={title}>{title}</span>
          <span className="shrink-0 text-zinc-400">{agent}</span>
          <DialogueButton button={collapseButton} expanded controls={controls} onClick={changeMode} />
        </div> : compactActionHost === undefined ? (
          <div className="dispatch-dialogue-heading">
            <span className="shrink-0 font-semibold text-zinc-100">{agent}</span>
            {run.session_id && <span className="min-w-0 break-all text-zinc-400">{run.session_id}</span>}
            {expand}
          </div>
        ) : compactActionHost && createPortal(expand, compactActionHost)}
        <div ref={conversation} id={controls} onScroll={expanded ? rememberScroll : undefined}
             tabIndex={expanded ? 0 : undefined} className="dispatch-dialogue-conversation">
          {previous.length > 0 && (
            <details className="border-b border-zinc-700" open={!collapsePrevious}>
              <summary className="cursor-pointer px-3 py-2 text-zinc-400">Сообщения предыдущих поручений</summary>
              <DialogueEntries entries={previous} agent={agent} log={previousLog}
                               onScroll={expanded ? undefined : rememberScroll} label="Диалог предыдущих поручений" />
            </details>
          )}
          {hasEntries && (
            <DialogueEntries entries={entries} agent={agent} log={currentLog} onScroll={expanded ? undefined : rememberScroll}
                             openQuestion={run.question && !run.reply_delivery && !answered ? run.question_version : null}
                             summarizedReply={run.reply_delivery ? run.question_version : null}
                             resend={canMessage ? { taskId, project, run, onAccepted } : null} />
          )}
        </div>
        {run.consultation_notice && (
          <p role="status" className="border-t border-[#2f2f36] p-3 text-zinc-300">{run.consultation_notice}</p>
        )}
        {(canReply || canMessage) && (
          <DispatchForm taskId={taskId} project={project} run={run} closeMenu={closeMenu} menuButton={menuButton}
                        menuOpen={menuOpen && canOpenMenu} setMenuOpen={setMenuOpen}
                        canReply={canReply} canMessage={canMessage} onAccepted={onAccepted} />
        )}
      </div>
    </div>
  )
}
