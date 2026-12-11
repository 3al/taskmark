import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import CopyButton from './CopyButton'
import DispatchDialogue from './DispatchDialogue'
import './DispatcherPanel.css'

const STATES = {
  queued: ['В очереди на запуск', 'neutral'],
  starting: ['Запускается', 'blue'],
  running: ['В работе', 'blue'],
  idle: ['Ждёт следующего шага', 'neutral'],
  unknown: ['Состояние неизвестно', 'neutral'],
  reconcile: ['Сверяет состояние', 'amber'],
  question: ['Нужен ваш ответ', 'amber'],
  input: ['Ждёт ввода', 'amber'],
  interrupted: ['Ход прервался', 'red'],
  stopped: ['Ход остановлен', 'amber'],
  failed: ['Запуск или ход завершился ошибкой', 'red'],
  ready: ['Готово к проверке', 'green'],
  working: ['Работает', 'blue'],
  waiting: ['Ждёт ответа', 'amber'],
}

const QUEUE_STATES = {
  idle: 'Ждёт нового поручения',
  confirming: 'Ждёт согласия на следующую задачу',
  paused: 'Запуск следующих задач приостановлен',
  active: 'Идёт проход по очереди',
}

const STAGE_STATES = {
  done: 'Пройдено',
  working: 'Идёт работа',
  interrupted: 'Ход прервался',
  pending: 'Текущий этап',
  future: 'Предстоит',
}

const CONTROL = 'rounded-lg border border-zinc-700 px-3 py-1.5 text-xs font-medium hover:border-zinc-500 aria-pressed:border-sky-500/60 aria-pressed:bg-sky-950 aria-pressed:text-sky-100'
const BLOCK = 'min-w-0 rounded-xl border border-zinc-800 bg-zinc-900/65 p-4'
const TIME = new Intl.DateTimeFormat('ru', { hour: '2-digit', minute: '2-digit' })
const DATE = new Intl.DateTimeFormat('ru', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })

function elapsed(since) {
  const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(since)) / 60000))
  if (!minutes) return 'меньше минуты'
  const hours = Math.floor(minutes / 60)
  const days = Math.floor(hours / 24)
  return [days && `${days} дн.`, hours % 24 && `${hours % 24} ч`, minutes % 60 && `${minutes % 60} мин`]
    .filter(Boolean).join(' ')
}

function Timestamp({ value, date = false }) {
  return value
    ? <time className="shrink-0 text-xs tabular-nums text-zinc-400" dateTime={value}>
        {(date ? DATE : TIME).format(new Date(value))}
      </time>
    : null
}

function Badge({ tone = 'neutral', children }) {
  return <span className={`dispatcher-badge dispatcher-badge--${tone}`}>{children}</span>
}

function StateBadge({ state, revision = false }) {
  const [label, tone] = STATES[state] || STATES.unknown
  return <Badge tone={tone}>{revision && state === 'running' ? 'На доработке' : label}</Badge>
}

function Hint({ label, children }) {
  const [open, setOpen] = useState(false)
  return (
    <span className="dispatcher-hint">
      <button type="button" className="dispatcher-hint-button" aria-label={label}
              aria-expanded={open} onClick={() => setOpen(!open)} onBlur={() => setOpen(false)}>ⓘ</button>
      {open && <span role="tooltip" className="dispatcher-tooltip">{children}</span>}
    </span>
  )
}

function Queue({ queue }) {
  return (
    <div className="mt-2 text-sm text-zinc-300">
      <p className="mb-1.5 text-xs text-zinc-400">
        {QUEUE_STATES[queue.state] || QUEUE_STATES.idle}
        {queue.state === 'active' && queue.mode === 'automatic' && (
          <Hint label="О проходе по очереди">
            Диспетчер сам запускает доступные задачи из согласованного списка по текущему порядку To Do.
          </Hint>
        )}
      </p>
      {queue.detail && <p className="mb-1.5 text-xs text-zinc-400">{queue.detail}</p>}
      <details className="rounded-lg border border-dashed border-zinc-700 px-2.5 py-1.5">
        <summary className="cursor-pointer rounded text-xs">
          To Do · {queue.total || 0} · доступно {queue.available || 0} · стоят {queue.stalled || 0}
        </summary>
        {queue.tasks.length ? (
          <ol className="mt-2 list-decimal space-y-1.5 pl-5 text-xs">
            {queue.tasks.map(task => (
              <li key={task.id}>
                <span className="font-mono text-zinc-400">{task.id}</span> · {task.title}
                {task.paused && <Badge tone="amber"><span aria-hidden="true">⏸ </span>На паузе · {task.paused}</Badge>}
                {!!task.blocked_by?.length && <Badge tone="amber">Ждёт {task.blocked_by.join(', ')}</Badge>}
              </li>
            ))}
          </ol>
        ) : <p className="mt-2 text-xs text-zinc-400">Очередь пуста</p>}
      </details>
    </div>
  )
}

function Assignment({ project, run, selected, onSelect, showProject }) {
  const revision = run.stages.some(step => step.id.startsWith('revision-') && step.status !== 'done')
  return (
    <button type="button" className="dispatcher-assignment" aria-pressed={selected}
            onClick={() => onSelect(run.run_id)}>
      <span className="font-mono text-xs text-zinc-400">
        {showProject ? `${project} · ` : ''}{run.task_id}
      </span>
      <strong className="text-sm font-semibold [overflow-wrap:anywhere]">{run.title}</strong>
      <StateBadge state={run.display_state || run.state} revision={revision} />
    </button>
  )
}

function groupByLead(projects) {
  const groups = new Map()
  for (const project of projects) {
    for (const run of project.runs) {
      const lead = run.participants.find(participant => participant.role === 'lead')
      const key = lead?.session_id || project.name
      if (!groups.has(key)) groups.set(key, { key, lead, assignments: [], executors: new Map() })
      const group = groups.get(key)
      group.assignments.push({ project: project.name, run })
      for (const person of run.participants) {
        if (person.role === 'executor' && person.session_id) {
          group.executors.set(person.session_id, person.state)
        }
      }
    }
  }
  return [...groups.values()]
}

function LeadGroup({ group, selected, onSelect }) {
  const states = [...group.executors.values()]
  const working = states.filter(state => state === 'working').length
  const waiting = states.filter(state => state === 'waiting').length
  const idle = states.filter(state => state === 'idle').length
  const lead = group.lead
  return (
    <details className={BLOCK} open={group.assignments.some(({ run }) => run.run_id === selected) || undefined}>
      <summary className="cursor-pointer rounded text-sm font-semibold">
        {lead?.session_id ? <>Ведущий <span className="font-mono text-xs text-zinc-400"
                                            title={lead.session_id}>{lead.session_id.slice(-8)}</span></>
          : 'Ведущий неизвестен'}
        <span className="ml-1.5 text-xs font-normal text-zinc-400">· исполнителей {states.length}</span>
      </summary>
      <p className="my-2 flex flex-wrap gap-1">
        {working > 0 && <Badge tone="blue">Работают {working}</Badge>}
        {waiting > 0 && <Badge tone="amber">Ждут ответа {waiting}</Badge>}
        {idle > 0 && <Badge>Без активного хода {idle}</Badge>}
        {states.length > working + waiting + idle && <Badge>Неизвестно {states.length - working - waiting - idle}</Badge>}
      </p>
      <div className="grid gap-1.5">
        {group.assignments.map(({ project, run }) => (
          <Assignment key={run.run_id} project={project} run={run} selected={run.run_id === selected}
                      onSelect={onSelect} showProject />
        ))}
      </div>
    </details>
  )
}

function Progress({ stages, selected, onSelect }) {
  return (
    <section className={BLOCK} aria-label="Ход поручения">
      <h3 className="mb-3 text-sm font-semibold">Ход поручения</h3>
      <ol className="dispatcher-stages">
        {stages.map(step => (
          <li key={step.id} className={`dispatcher-stage dispatcher-stage--${step.status}`}>
            <button type="button" className="dispatcher-stage-button" aria-pressed={selected === step.id}
                    onClick={() => onSelect(step.id)}>
              <span className="dispatcher-stage-dot" aria-hidden="true">
                {step.status === 'done' ? '✓' : step.status === 'interrupted' ? '!' : ''}
              </span>
              <span className="block font-semibold">{step.label}</span>
              <span className="block text-xs">{STAGE_STATES[step.status]}</span>
              <Timestamp value={step.occurred_at} />
            </button>
          </li>
        ))}
      </ol>
    </section>
  )
}

function Participants({ people, displayState }) {
  return (
    <section className={BLOCK} aria-label="Участники">
      <h3 className="mb-2 text-sm font-semibold">Участники</h3>
      <ul className="grid gap-2 sm:grid-cols-2">
        {people.map(person => {
          const role = person.role === 'lead' ? 'Ведущий' : 'Исполнитель'
          let state = person.state
          if (person.role === 'executor' && ['question', 'input', 'interrupted', 'stopped', 'ready'].includes(displayState)) {
            state = displayState === 'question' ? 'waiting' : displayState
          }
          return (
            <li key={`${person.role}:${person.session_id}`}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-zinc-800 bg-zinc-950/50 px-3 py-2 text-xs">
              <span><strong className="mr-2">{role}</strong><span className="text-zinc-400">{person.model}</span></span>
              <StateBadge state={state} />
            </li>
          )
        })}
      </ul>
    </section>
  )
}

function History({ run, stage, onShowAll }) {
  const events = stage ? run.events.filter(event => event.stage === stage.id) : run.events
  return (
    <section aria-label="События поручения">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold">{stage?.label || 'История поручения'}</h4>
        <span className="inline-flex items-center gap-1">
          <button type="button" className={CONTROL} aria-pressed={!stage} onClick={onShowAll}>
            Все события поручения
          </button>
          <Hint label="О событиях поручения">
            История от запуска до текущего этапа, включая остановки и повторные сдачи.
          </Hint>
        </span>
      </div>
      {events.length ? (
        <ol className="divide-y divide-zinc-800" aria-live="polite">
          {events.map(event => (
            <li key={event.id} className="grid grid-cols-[5.5rem_1fr] gap-3 py-2 text-sm">
              {event.occurred_at ? <Timestamp value={event.occurred_at} date />
                : <span className="text-xs text-zinc-500">Без даты</span>}
              <span className="whitespace-pre-wrap break-words text-zinc-300">{event.text}</span>
            </li>
          ))}
        </ol>
      ) : <p className="text-sm text-zinc-400">На этом этапе пока нет событий.</p>}
    </section>
  )
}

function Dialogue({ run, project }) {
  const [role, setRole] = useState(run.session_id ? 'executor' : 'lead')
  const session = role === 'lead' ? run.source_session_id : run.session_id
  return (
    <section aria-label="Диалог">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <label className="flex items-center gap-2 text-sm text-zinc-300">
          Чат
          <select value={role} onChange={event => setRole(event.target.value)} className={`bg-zinc-950 ${CONTROL}`}>
            <option value="executor" disabled={!run.session_id}>Исполнитель</option>
            <option value="lead" disabled={!run.source_session_id}>Ведущий</option>
          </select>
        </label>
        {session && (
          <CopyButton key={session} text={`/resume ${session}`} className="border border-zinc-700"
                      title="Скопировать команду открытия чата" label="Скопировать команду открытия чата" />
        )}
      </div>
      {role === 'executor' && (run.dialogue?.length || run.can_reply)
        ? <DispatchDialogue taskId={run.task_id} project={project} run={run} canReply={run.can_reply} showHeader={false} />
        : <p className="text-sm text-zinc-400">
            {role === 'lead' && session ? 'История доступна в чате ведущего.' : 'Переписки по поручению пока нет.'}
          </p>}
    </section>
  )
}

function AssignmentDetails({ project, run, onOpenTask }) {
  const [selectedStage, setSelectedStage] = useState(null)
  const [view, setView] = useState('history')
  const state = run.display_state || run.state
  const stage = selectedStage === 'all' ? null
    : run.stages.find(step => step.id === selectedStage) || run.stages.filter(step => step.status !== 'future').at(-1)
  function chooseStage(id) {
    setSelectedStage(id)
    setView('history')
  }
  return (
    <article className="grid min-w-0 content-start gap-3">
      <header className="flex flex-wrap items-center justify-between gap-3 px-1 pb-1">
        <div>
          <span className="text-xs font-medium text-sky-300">{project} · {run.task_id}</span>
          <h3 className="mt-1 text-xl font-semibold text-zinc-50">{run.title}</h3>
        </div>
        <button type="button" className={CONTROL} onClick={() => onOpenTask(project, run.task_id)}>
          Открыть карточку
        </button>
      </header>
      {(run.question || run.recovery?.text || run.detail || state === 'ready') && (
        <div className="flex flex-wrap items-start gap-2 rounded-lg border border-zinc-800 px-3 py-2 text-sm">
          <StateBadge state={state} />
          <p className="min-w-0 flex-1 whitespace-pre-wrap break-words text-zinc-300">
            {run.question || run.recovery?.text || run.detail || run.checks}
          </p>
        </div>
      )}
      <Progress stages={run.stages} selected={stage?.id} onSelect={chooseStage} />
      <Participants people={run.participants} displayState={state} />
      <div className={BLOCK}>
        <fieldset className="mb-3 flex flex-wrap gap-1 border-b border-zinc-800 pb-2">
          <legend className="sr-only">Детали поручения</legend>
          {[['history', 'События'], ['dialogue', 'Диалог'], ['folder', 'Папка']].map(([key, label]) => (
            <button key={key} type="button" className={CONTROL} aria-pressed={view === key}
                    onClick={() => setView(key)}>{label}</button>
          ))}
        </fieldset>
        {view === 'history' && <History run={run} stage={stage} onShowAll={() => setSelectedStage('all')} />}
        {view === 'dialogue' && <Dialogue run={run} project={project} />}
        {view === 'folder' && <section aria-label="Рабочая папка">
          {run.cwd ? <code className="text-sm [overflow-wrap:anywhere]">{run.cwd}</code>
            : <p className="text-sm text-zinc-400">Рабочая папка пока неизвестна.</p>}
        </section>}
      </div>
    </article>
  )
}

function Workspaces({ folders, onOpenTask }) {
  return (
    <section id="dispatcher-workspaces" className={`mt-4 ${BLOCK}`} aria-label="Рабочие папки после приёмки">
      <h3 className="mb-2 text-sm font-semibold">Рабочие папки после приёмки</h3>
      <ul className="divide-y divide-zinc-800">
        {folders.map(folder => (
          <li key={folder.cwd} className="grid gap-1.5 py-2 text-sm sm:grid-cols-[1fr_auto]">
            <div>
              <button type="button" className="font-semibold text-sky-200 hover:underline"
                      onClick={() => onOpenTask(folder.project, folder.task_id)}>{folder.project} · {folder.task_id}</button>
              <p className="mt-1 text-zinc-300">
                {folder.detail || (folder.phase === 'confirmed' ? 'Ждёт перехода задачи на следующий этап.' : 'Ждёт очистки.')}
              </p>
            </div>
            <Badge tone="amber">{folder.accepted_at ? `Ждёт ${elapsed(folder.accepted_at)}` : 'Время приёмки неизвестно'}</Badge>
            <code className="text-xs text-zinc-400 [overflow-wrap:anywhere] sm:col-span-2">{folder.cwd}</code>
          </li>
        ))}
      </ul>
    </section>
  )
}

export default function DispatcherPanel({ revision, onClose, onOpenTask, covered }) {
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [actionError, setActionError] = useState('')
  const [grouping, setGrouping] = useState('tasks')
  const [selection, setSelection] = useState(null)
  const close = useRef(null)
  const panel = useRef(null)
  useEffect(() => {
    const previous = document.activeElement
    close.current?.focus()
    return () => previous?.focus()
  }, [])
  useEffect(() => {
    const onKey = event => {
      if (covered) return
      if (event.key === 'Escape') onClose()
      if (event.key === 'Tab') {
        const items = [...(panel.current?.querySelectorAll('button, a[href], select, textarea, summary') || [])]
          .filter(item => !item.disabled && !item.closest('details:not([open]) > :not(summary)'))
        if (!items.length) return
        const first = items[0]
        const last = items[items.length - 1]
        if (!panel.current.contains(document.activeElement)
            || (event.shiftKey ? document.activeElement === first : document.activeElement === last)) {
          event.preventDefault()
          const next = event.shiftKey ? last : first
          next.focus()
        }
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, covered])
  useEffect(() => {
    const request = new AbortController()
    let timer
    async function refresh() {
      try {
        const next = await api.dispatchOverview(request.signal)
        if (!request.signal.aborted) {
          setData(next)
          setError('')
        }
      } catch (failure) {
        if (!request.signal.aborted) setError(failure.message)
      }
      if (!request.signal.aborted) timer = setTimeout(refresh, 4000)
    }
    refresh()
    return () => { request.abort(); clearTimeout(timer) }
  }, [revision])

  const projects = data?.projects || []
  const assignments = projects.flatMap(project => project.runs.map(run => ({ project: project.name, run })))
  const selected = assignments.find(({ run }) => run.run_id === selection) || assignments[0]
  const folders = data?.workspaces || []
  const service = data?.service
  async function openCard(project, taskId) {
    setActionError('')
    try {
      await onOpenTask(project, taskId)
    } catch (failure) {
      setActionError(failure.message)
    }
  }
  return (
    <div className="dispatcher-backdrop" onMouseDown={event => { if (event.target === event.currentTarget) onClose() }}>
      <section ref={panel} role="dialog" aria-modal={!covered} aria-hidden={covered || undefined}
               aria-labelledby="dispatcher-title" className="dispatcher-panel">
        <header className="flex flex-wrap items-center justify-between gap-3 border-b border-zinc-800 pb-4">
          <h2 id="dispatcher-title" className="text-2xl font-semibold tracking-tight text-zinc-50">Диспетчер</h2>
          <div className="flex flex-wrap items-center gap-2">
            {data && (
              <span className="inline-flex items-center gap-1">
                <Badge tone="blue">Работают агенты · {data.working_agents}</Badge>
                <Hint label="Кого учитывает счётчик">
                  Ведущие и исполнители, у которых видна активная работа. Каждый чат учитывается один раз.
                </Hint>
              </span>
            )}
            {folders.length > 0 && <a className="dispatcher-badge dispatcher-badge--amber hover:underline"
                                     href="#dispatcher-workspaces">Папок после приёмки · {folders.length}</a>}
            <button type="button" ref={close} className={CONTROL} onClick={onClose}>Закрыть диспетчер</button>
          </div>
        </header>
        {error && <p role="alert" className="mb-2 mt-3 rounded bg-rose-950 p-2 text-sm text-rose-200">{error}</p>}
        {actionError && <p role="alert" className="mb-2 mt-3 rounded bg-rose-950 p-2 text-sm text-rose-200">{actionError}</p>}
        {!data && !error && <p className="mt-4 text-sm text-zinc-400">Загрузка поручений…</p>}
        {!!projects.length && (
          <div className="dispatcher-layout">
            <aside aria-label="Поручения и очереди проектов" className="min-w-0">
              <h3 className="mb-2 text-sm font-semibold">Поручения</h3>
              <div role="group" aria-label="Группировка поручений" className="mb-3 flex flex-wrap gap-1">
                <button type="button" className={CONTROL} aria-pressed={grouping === 'tasks'}
                        onClick={() => setGrouping('tasks')}>По задачам</button>
                <button type="button" className={CONTROL} aria-pressed={grouping === 'leads'}
                        onClick={() => setGrouping('leads')}>По ведущим</button>
              </div>
              <div className="grid gap-2">
                {grouping === 'leads' && groupByLead(projects).map(group => (
                  <LeadGroup key={group.key} group={group} selected={selected?.run.run_id} onSelect={setSelection} />
                ))}
                {projects.map(project => (
                  <section key={project.name} className={BLOCK}>
                    <h4 className="mb-1 text-sm font-semibold">{project.name}</h4>
                    {grouping === 'tasks' && <div className="grid gap-1.5">
                      {project.runs.map(run => <Assignment key={run.run_id} project={project.name} run={run}
                                                          selected={run.run_id === selected?.run.run_id}
                                                          onSelect={setSelection} />)}
                    </div>}
                    <Queue queue={project.queue} />
                  </section>
                ))}
              </div>
            </aside>
            {selected ? <AssignmentDetails key={selected.run.run_id} {...selected} onOpenTask={openCard} />
              : <p className={`text-sm text-zinc-400 ${BLOCK}`}>Текущих поручений нет.</p>}
          </div>
        )}
        {data && !projects.length && <p className="my-4 text-sm text-zinc-400">Нет проектов с включённым автономным режимом.</p>}
        {folders.length > 0 && <Workspaces folders={folders} onOpenTask={openCard} />}
        {service && (
          <footer aria-label="Состояние диспетчера" className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-1
                 border-t border-zinc-800 pt-3 text-xs text-zinc-400">
            <strong className={service.running ? 'text-emerald-300' : 'text-zinc-300'}>
              <span aria-hidden="true">● </span>{service.running ? 'Диспетчер работает' : 'Диспетчер остановлен'}
            </strong>
            {service.started_at && <>
              <span>Запущен в <Timestamp value={service.started_at} /></span>
              <span>С запуска {elapsed(service.started_at)}</span>
            </>}
          </footer>
        )}
      </section>
    </div>
  )
}
