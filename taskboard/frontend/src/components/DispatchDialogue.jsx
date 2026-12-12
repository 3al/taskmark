import { useEffect, useId, useRef, useState } from 'react'
import { api } from '../api'

const REPLY_LABELS = {
  queued: 'Принято, ждём свободного хода Codex',
  verifying: 'Сверяем доставку',
  delivered: 'Доставлено',
  failed: 'Codex отклонил ответ',
  superseded: 'Вопрос изменился до доставки',
}

function ReplyForm({ taskId, project, run, onAccepted, showLabel }) {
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
      const { reply } = await api.dispatchReply(taskId, project, {
        run_id: run.run_id,
        session_id: run.session_id,
        question_id: run.question_id,
        question_version: run.question_version,
        ...attempt.current,
      })
      onAccepted({ ...reply, kind: 'reply' })
    } catch (failure) {
      setError(failure.message)
    } finally {
      setSending(false)
    }
  }

  return (
    <form onSubmit={submit} className="space-y-2 border-t border-zinc-700 p-3">
      {showLabel && <label htmlFor={field}>Ответ исполнителю · {taskId}</label>}
      <textarea id={field} aria-label="Ваш ответ" placeholder="Ваш ответ" value={text} rows={2} maxLength={4000}
                onChange={(event) => setText(event.target.value)} disabled={sending}
                className="block w-full resize-y rounded border border-zinc-700 bg-zinc-900 p-2 text-zinc-100
                           placeholder:text-zinc-500 focus:border-amber-400 focus:outline-none" />
      {error && <p role="alert" className="text-red-300">{error}</p>}
      <button type="submit" disabled={sending || !text.trim()}
              className="rounded border border-amber-500/60 bg-amber-500/10 px-3 py-1.5 text-amber-200
                         enabled:hover:bg-amber-500/20 disabled:opacity-50">
        {sending ? 'Отправляем…' : 'Ответить исполнителю'}
      </button>
    </form>
  )
}

export default function DispatchDialogue({ taskId, project, run, canReply, showHeader = true }) {
  const [accepted, setAccepted] = useState(null)
  const log = useRef(null)
  const history = run.dialogue || []
  const entries = accepted && !history.some((entry) => entry.id === accepted.id)
    ? history.flatMap((entry) => entry.kind === 'question' && entry.id === accepted.question_version
      ? [entry, accepted] : [entry])
    : history
  const answered = entries.some((entry) => entry.kind === 'reply' && entry.question_version === run.question_version)
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight
  }, [entries.length])

  return (
    <div className="dispatcher-thread overflow-hidden rounded-md border border-zinc-700 bg-zinc-950 font-mono text-xs">
      {showHeader && <div className="flex flex-wrap gap-x-3 gap-y-1 border-b border-zinc-700 bg-zinc-900 px-3 py-2">
        <span className="font-semibold text-zinc-100">Codex</span>
        <span className="break-all text-zinc-400">{run.session_id}</span>
      </div>}
      <ol ref={log} aria-label="Диалог с исполнителем" aria-live="polite"
          className="max-h-64 space-y-3 overflow-y-auto p-3">
        {entries.map((entry) => (
          <li key={entry.id}>
            <div className="flex flex-wrap gap-x-2">
              <span className={entry.kind === 'question' ? 'text-amber-300' : 'text-sky-300'}>
                {entry.kind === 'question' ? (showHeader ? 'Агент' : 'Исполнитель') : 'Вы'}
              </span>
              {entry.state && <span className="text-zinc-400">{REPLY_LABELS[entry.state]}</span>}
            </div>
            <p className="mt-1 whitespace-pre-wrap break-words text-zinc-200">{entry.text}</p>
          </li>
        ))}
      </ol>
      {canReply && !answered && (
        <ReplyForm key={run.question_version} taskId={taskId} project={project} run={run}
                   showLabel={!showHeader} onAccepted={setAccepted} />
      )}
    </div>
  )
}
