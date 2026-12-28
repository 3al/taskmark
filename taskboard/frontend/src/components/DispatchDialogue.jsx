import { Fragment, useEffect, useId, useRef, useState } from 'react'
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

function DispatchForm({ taskId, project, run, onAccepted, canReply, canMessage }) {
  const field = useId()
  const menuId = useId()
  const [text, setText] = useState('')
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const [menuOpen, setMenuOpen] = useState(false)
  const attempts = useRef(new Map())
  const menuButton = useRef(null)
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
              setMenuOpen(false)
              menuButton.current?.focus()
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

function DialogueEntries({ entries, agent, openQuestion, summarizedReply, resend, label = 'Диалог с исполнителем' }) {
  const log = useRef(null)
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight
  }, [entries.length])

  let day = null
  return (
    <ol ref={log} aria-label={label} aria-live="polite" className="max-h-64 overflow-y-auto pb-1">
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

export default function DispatchDialogue({ taskId, project, run, showHeader = true, collapsePrevious = false }) {
  const [accepted, setAccepted] = useState([])
  const agent = harnessName(run.harness)
  const history = run.dialogue || []
  const entries = [...history, ...accepted.filter((entry) => !history.some((row) => row.id === entry.id))]
  const answered = entries.some((entry) => entry.kind === 'reply' && entry.question_version === run.question_version)
  const canReply = run.can_reply && !answered
  const canMessage = run.can_message
  const previous = run.previous_dialogue || []
  const onAccepted = (entry) => setAccepted((old) =>
    [...old.filter((row) => row.id !== entry.id && !history.some((saved) => saved.id === row.id)), entry])

  return (
    <div className="dispatcher-thread overflow-hidden rounded-md border border-[#2f2f36] bg-[#0b0b0d] font-mono text-[13px] leading-[1.55] text-[#dedee3]">
      {showHeader && <div className="flex flex-wrap gap-x-3 gap-y-1 border-b border-zinc-700 bg-[#191919] px-3 py-2">
        <span className="font-semibold text-zinc-100">{agent}</span>
        <span className="break-all text-zinc-400">{run.session_id}</span>
      </div>}
      {previous.length > 0 && (
        <details className="border-b border-zinc-700" open={!collapsePrevious}>
          <summary className="cursor-pointer px-3 py-2 text-zinc-400">Сообщения предыдущих поручений</summary>
          <DialogueEntries entries={previous} agent={agent} label="Диалог предыдущих поручений" />
        </details>
      )}
      {entries.length > 0 && (
        <DialogueEntries entries={entries} agent={agent}
                         openQuestion={run.question && !run.reply_delivery && !answered ? run.question_version : null}
                         summarizedReply={run.reply_delivery ? run.question_version : null}
                         resend={canMessage ? { taskId, project, run, onAccepted } : null} />
      )}
      {run.consultation_notice && (
        <p role="status" className="border-t border-[#2f2f36] p-3 text-zinc-300">{run.consultation_notice}</p>
      )}
      {(canReply || canMessage) && (
        <DispatchForm taskId={taskId} project={project} run={run}
                      canReply={canReply} canMessage={canMessage} onAccepted={onAccepted} />
      )}
    </div>
  )
}
