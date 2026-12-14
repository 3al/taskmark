import { useEffect, useId, useRef, useState } from 'react'
import { api } from '../api'

const REPLY_LABELS = {
  queued: 'Принято, ждём свободного хода Codex',
  verifying: 'Сверяем доставку',
  delivered: 'Доставлено',
  failed: 'Codex отклонил ответ',
  superseded: 'Вопрос изменился до доставки',
}

const MESSAGE_LABELS = {
  queued: 'Ожидает доставки',
  verifying: 'Ожидает доставки',
  delivered: 'Доставлено',
  failed: 'Не доставлено',
}

function DispatchForm({ taskId, project, run, onAccepted, showLabel, reply }) {
  const field = useId()
  const [text, setText] = useState('')
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const attempt = useRef(null)

  async function submit(event) {
    event.preventDefault()
    const answer = text.trim()
    if (!answer || sending) return
    if (attempt.current?.text !== answer) {
      attempt.current = {
        text: answer,
        request_id: crypto.getRandomValues(new Uint32Array(4)).join('-'),
      }
    }
    setSending(true)
    setError('')
    try {
      const address = {
        run_id: run.run_id,
        session_id: run.session_id,
        ...attempt.current,
      }
      if (reply) {
        const { reply: accepted } = await api.dispatchReply(taskId, project, {
          ...address, question_id: run.question_id, question_version: run.question_version,
        })
        onAccepted({ ...accepted, kind: 'reply' })
      } else {
        const { message } = await api.dispatchMessage(taskId, project, address)
        onAccepted({ ...message, kind: 'message' })
        attempt.current = null
        setText('')
      }
    } catch (failure) {
      setError(failure.message)
    } finally {
      setSending(false)
    }
  }

  const fieldLabel = reply ? 'Ваш ответ' : 'Сообщение исполнителю'
  const buttonLabel = reply ? 'Ответить на вопрос' : 'Отправить сообщение'
  return (
    <form onSubmit={submit} className="space-y-2 border-t border-zinc-700 p-3">
      {showLabel && <label htmlFor={field}>{reply ? `Ответ исполнителю · ${taskId}` : fieldLabel}</label>}
      <textarea id={field} aria-label={fieldLabel} placeholder={reply ? fieldLabel : undefined}
                value={text} rows={2} maxLength={4000}
                onChange={(event) => setText(event.target.value)} disabled={sending}
                className="block w-full resize-y rounded border border-zinc-700 bg-zinc-900 p-2 text-zinc-100
                           placeholder:text-zinc-500 focus:border-amber-400 focus:outline-none" />
      {error && <p role="alert" className="text-red-300">{error}</p>}
      <button type="submit" disabled={sending || !text.trim()}
              className="rounded border border-amber-500/60 bg-amber-500/10 px-3 py-1.5 text-amber-200
                         enabled:hover:bg-amber-500/20 disabled:opacity-50">
        {sending ? 'Отправляем…' : buttonLabel}
      </button>
    </form>
  )
}

function DialogueEntries({ entries, showHeader, label = 'Диалог с исполнителем' }) {
  const log = useRef(null)
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight
  }, [entries.length])

  return (
    <ol ref={log} aria-label={label} aria-live="polite" className="max-h-64 space-y-3 overflow-y-auto p-3">
      {entries.map((entry) => {
        const fromAgent = ['question', 'reaction', 'agent'].includes(entry.kind)
        const state = (entry.kind === 'message' ? MESSAGE_LABELS : REPLY_LABELS)[entry.state]
        return (
          <li key={entry.id}>
            <div className="flex flex-wrap gap-x-2">
              <span className={fromAgent ? 'text-amber-300' : 'text-sky-300'}>
                {fromAgent ? (showHeader ? 'Агент' : 'Исполнитель') : 'Вы'}
              </span>
              {state && <span className="text-zinc-400">{state}</span>}
            </div>
            <p className="mt-1 whitespace-pre-wrap break-words text-zinc-200">{entry.text}</p>
          </li>
        )
      })}
    </ol>
  )
}

export default function DispatchDialogue({ taskId, project, run, canReply, canMessage, showHeader = true }) {
  const [accepted, setAccepted] = useState([])
  const history = run.dialogue || []
  const entries = [...history, ...accepted.filter((entry) => !history.some((row) => row.id === entry.id))]
  const answered = entries.some((entry) => entry.kind === 'reply' && entry.question_version === run.question_version)
  const previous = run.previous_dialogue || []
  const onAccepted = (entry) => setAccepted((old) =>
    [...old.filter((row) => row.id !== entry.id && !history.some((saved) => saved.id === row.id)), entry])

  return (
    <div className="dispatcher-thread overflow-hidden rounded-md border border-zinc-700 bg-zinc-950 font-mono text-xs">
      {showHeader && <div className="flex flex-wrap gap-x-3 gap-y-1 border-b border-zinc-700 bg-zinc-900 px-3 py-2">
        <span className="font-semibold text-zinc-100">Codex</span>
        <span className="break-all text-zinc-400">{run.session_id}</span>
      </div>}
      {previous.length > 0 && (
        <details className="border-b border-zinc-700" open>
          <summary className="cursor-pointer px-3 py-2 text-zinc-400">Сообщения предыдущих поручений</summary>
          <DialogueEntries entries={previous} showHeader={showHeader} label="Диалог предыдущих поручений" />
        </details>
      )}
      {entries.length > 0 && <DialogueEntries entries={entries} showHeader={showHeader} />}
      {canReply && !answered && (
        <DispatchForm key={`reply-${run.question_version}`} taskId={taskId} project={project} run={run}
                      reply showLabel={!showHeader} onAccepted={onAccepted} />
      )}
      {canMessage && <DispatchForm key="message" taskId={taskId} project={project} run={run}
                                   showLabel onAccepted={onAccepted} />}
    </div>
  )
}
