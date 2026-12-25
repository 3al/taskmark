import { useEffect, useId, useRef, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import { api } from '../api'
import { harnessName } from '../harness'
import { mdComponents } from '../markdown'

const replyLabels = (agent) => ({
  queued: `Принято, ждём свободного хода ${agent}`,
  verifying: 'Сверяем доставку',
  delivered: 'Доставлено',
  failed: `${agent} отклонил ответ`,
  superseded: 'Вопрос изменился до доставки',
})

const MESSAGE_LABELS = {
  queued: 'Ожидает доставки',
  verifying: 'Ожидает доставки',
  delivered: 'Доставлено',
  failed: 'Не доставлено',
}

const dialogueMarkdown = {
  ...mdComponents,
  a: ({ href, children }) => (
    /^https?:\/\//i.test(href || '')
      ? <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>
      : <span>{children}</span>
  ),
  img: ({ alt }) => <span>{alt}</span>,
}

export function hasDispatchDialogue(run) {
  return Boolean(run.can_message || run.can_reply || run.dialogue?.length || run.previous_dialogue?.length)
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
  const replyAction = Boolean(run.question || canReply)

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
          }} className="space-y-2 border-t border-zinc-700 p-3">
      <label htmlFor={field}>Сообщение исполнителю</label>
      {run.consultation && <p className="text-zinc-400">Консультация · Только чтение</p>}
      <textarea id={field}
                value={text} rows={2} maxLength={4000}
                onChange={(event) => setText(event.target.value)} disabled={sending}
                className="block w-full resize-y rounded border border-zinc-700 bg-zinc-900 p-2 text-zinc-100
                           placeholder:text-zinc-500 focus:border-amber-400 focus:outline-none" />
      {error && <p role="alert" className="text-red-300">{error}</p>}
      <div className="flex items-center gap-1">
        <button type="submit" disabled={sending || !text.trim() || (replyAction && !canReply)}
                className="rounded border border-amber-500/60 bg-amber-500/10 px-3 py-1.5 text-amber-200
                           enabled:hover:bg-amber-500/20 disabled:opacity-50">
          {sending ? 'Отправляем…' : buttonLabel}
        </button>
        {replyAction && canMessage && (
          <button ref={menuButton} type="button" aria-label="Действия с сообщением"
                  aria-expanded={menuOpen} aria-controls={menuId} disabled={sending}
                  className="rounded border border-amber-500/60 px-2 py-1.5 text-amber-200 hover:bg-amber-500/20"
                  onClick={() => setMenuOpen(!menuOpen)}>
            <span aria-hidden="true">▾</span>
          </button>
        )}
      </div>
      {menuOpen && replyAction && canMessage && (
        <div id={menuId}>
          <button type="button" disabled={sending || !text.trim()} onClick={() => send(false)}
                  className="rounded border border-zinc-700 px-3 py-1.5 text-zinc-100 hover:bg-zinc-800 disabled:opacity-50">
            Отправить без закрытия вопроса
          </button>
        </div>
      )}
    </form>
  )
}

const AUTHORS = {
  agent: { label: 'Агент', block: 'bg-[#191919]', text: 'text-[#fcd566]' },
  lead: { label: 'Ведущий', block: 'bg-[#251c33]', text: 'text-[#c4a0ff]' },
  user: { label: 'Вы', block: 'bg-[#122536]', text: 'text-[#7dd3fc]' },
}

function entryAuthor(entry) {
  if (entry.source === 'lead') return AUTHORS.lead
  return ['question', 'reaction', 'agent'].includes(entry.kind) ? AUTHORS.agent : AUTHORS.user
}

function DialogueEntries({ entries, agent, label = 'Диалог с исполнителем' }) {
  const log = useRef(null)
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight
  }, [entries.length])

  return (
    <ol ref={log} aria-label={label} aria-live="polite" className="max-h-64 space-y-2 overflow-y-auto p-2.5">
      {entries.map((entry) => {
        const author = entryAuthor(entry)
        const state = (entry.kind === 'message' ? MESSAGE_LABELS : replyLabels(agent))[entry.state]
        return (
          <li key={entry.id} className={`rounded-md px-3 py-2 ${author.block}`}>
            <div className="flex flex-wrap gap-x-2">
              <span className={`font-semibold ${author.text}`}>{author.label}</span>
              {entry.source === 'telegram' && <span className="text-zinc-400">Из Telegram</span>}
              {state && <span className="text-zinc-400">{state}</span>}
              {entry.detail && <span className="text-zinc-400">{entry.detail}</span>}
            </div>
            <div className="dispatch-entry-text md-body mt-1 break-words text-[#dedee3]">
              <ReactMarkdown skipHtml components={dialogueMarkdown}>{entry.text}</ReactMarkdown>
            </div>
          </li>
        )
      })}
    </ol>
  )
}

export default function DispatchDialogue({ taskId, project, run, showHeader = true }) {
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
    <div className="dispatcher-thread overflow-hidden rounded-md border border-zinc-700 bg-[#0b0b0b] font-mono text-[13px] leading-relaxed">
      {showHeader && <div className="flex flex-wrap gap-x-3 gap-y-1 border-b border-zinc-700 bg-[#191919] px-3 py-2">
        <span className="font-semibold text-zinc-100">{agent}</span>
        <span className="break-all text-zinc-400">{run.session_id}</span>
      </div>}
      {previous.length > 0 && (
        <details className="border-b border-zinc-700" open>
          <summary className="cursor-pointer px-3 py-2 text-zinc-400">Сообщения предыдущих поручений</summary>
          <DialogueEntries entries={previous} agent={agent} label="Диалог предыдущих поручений" />
        </details>
      )}
      {entries.length > 0 && <DialogueEntries entries={entries} agent={agent} />}
      {(canReply || canMessage) && (
        <DispatchForm taskId={taskId} project={project} run={run}
                      canReply={canReply} canMessage={canMessage} onAccepted={onAccepted} />
      )}
    </div>
  )
}
