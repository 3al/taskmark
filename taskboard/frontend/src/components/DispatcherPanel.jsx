import { dispatchAttention } from '../dispatchAttention'
import { assignmentLabel, badgeState, inRevision, stateLabel, STOP_STATES } from '../dispatchPresentation'
import Obstacle from './Obstacle'
import ReadyReport from './ReadyReport'
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import ProbeTimes from './ProbeTimes'
import TurnActivity, { ACTIVITY_MARKS } from './TurnActivity'
import { api } from '../api'
import LeadTransfer, { shortId } from './LeadTransfer'
import Hint from './Hint'
import CopyButton, { useCopy } from './CopyButton.jsx'
import { PauseMark } from './TaskCard'
import { integrationText } from '../integration'
import { chatOpening, harnessName } from '../harness'
import { REPLY_DELIVERY, REPLY_FAILED_NEXT } from '../replyDelivery'
import DispatchDialogue, { hasDispatchDialogue } from './DispatchDialogue'
import EntryText from './EntryText'
import { applyPlace, atEnd, ExpandButton, ExpandedHeading, readPlace, useExpandedView } from './ExpandedView'
import RoleIcon from './RoleIcon'
import './DispatcherPanel.css'

const QUEUE_MODES = {
  once: ['Режим: отдельные поручения',
    'Каждую задачу вы поручаете отдельно. Для запуска очереди попросите ведущего разобрать её автоматически или с подтверждением.'],
  automatic: ['Режим: автоматическая очередь',
    'Диспетчер запускает доступные задачи по порядку To Do в согласованных границах. Управляйте очередью через ведущий чат.'],
  confirm: ['Режим: очередь с подтверждением',
    'Перед запуском каждой следующей задачи ведущий просит подтверждение. Подтвердите задачу или измените проход в чате ведущего.'],
}

const VIEWS = [['history', 'События'], ['dialogue', 'Диалог'], ['folder', 'Папка']]
const STAGE_STATES = {
  done: 'Пройдено',
  working: 'Идёт работа',
  interrupted: 'Ход прервался',
  pending: 'Текущий этап',
  future: 'Предстоит',
}

const PLURAL_RULES = new Intl.PluralRules('ru')
const TIME = new Intl.DateTimeFormat('ru', { hour: '2-digit', minute: '2-digit' })
const DATE = new Intl.DateTimeFormat('ru', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })

function countText(count, one, few, many) {
  const form = PLURAL_RULES.select(count)
  return `${count} ${form === 'one' ? one : form === 'few' ? few : many}`
}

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
  return <span className={`dispatcher-badge dispatcher-badge--${tone} dispatch-tone dispatch-surface`} data-tone={tone}>{children}</span>
}

function AnswerButton({ className, tone, onAnswer, children }) {
  return (
    <button type="button" className={`${className} dispatcher-badge-action${tone ? ' dispatch-tone dispatch-surface' : ''}`} data-tone={tone}
            title="Открыть диалог и ответить" onClick={onAnswer}>{children}</button>
  )
}

// С onAnswer плашка открытого вопроса становится кнопкой перехода к ответу
function StateBadge({ state, waits, revision = false, onAnswer }) {
  const { label, tone } = stateLabel(revision && state === 'running' ? 'revision' : state, waits)
  if (['question', 'waiting'].includes(state) && onAnswer) {
    return <AnswerButton tone={tone} className={`dispatcher-badge dispatcher-badge--${tone}`} onAnswer={onAnswer}>{label}</AnswerButton>
  }
  return <Badge tone={tone}>{label}</Badge>
}

const PASS_MODES = { automatic: 'автоматический', confirm: 'с подтверждением' }
const stateOf = run => run.display_state || run.state

function showsStateWithReply(run) {
  return !['running', 'revision', 'idle', 'reply_pending', 'reply_failed'].includes(badgeState(run))
}

function replyBadge(run) {
  return run.reply_delivery ? assignmentLabel(run) : null
}

function participantState(person, run) {
  if (person.role !== 'executor') return person.state
  if (stateOf(run) === 'question') return 'waiting'
  return run.reply_delivery && person.state === 'waiting' ? 'idle' : person.state
}

function AssignmentBadges({ run, onAnswer }) {
  const reply = REPLY_DELIVERY[run.reply_delivery]
  return <>
    {(!reply || showsStateWithReply(run)) && (
      <StateBadge state={badgeState(run)} waits={run.waits} onAnswer={onAnswer} />
    )}
    {reply && <Badge tone={reply.tone}>{reply.label}</Badge>}
  </>
}

// Итог выдачи использует те же подписи, что и плашки поручений.
function leftover(taken) {
  const groups = new Map()
  for (const run of inPassOrder(taken)) {
    const { label, tone } = assignmentLabel(run)
    const group = groups.get(label) || { tone, ids: [] }
    group.ids.push(run.task_id)
    groups.set(label, group)
  }
  return [...groups].map(([label, { tone, ids }], index) => (
    <span key={label}>{index > 0 && '. '}<span className="dispatch-tone" data-tone={tone}>{label}</span> {ids.join(', ')}</span>
  ))
}

function moment(seconds) {
  const date = new Date(seconds * 1000)
  const time = date.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
  if (date.toDateString() === new Date().toDateString()) return `В ${time}`
  return `${date.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit' })} в ${time}`
}

// Когда лимит вернётся и что начнётся первым. Сам лимит назван на плашке задачи
function limitText({ until, known, task_id, more }) {
  const when = moment(until)
  if (task_id) {
    return `${when} ${known ? 'продолжится' : 'попробуем продолжить'} ${task_id}${more ? ', затем новые задачи' : ''}`
  }
  if (!more) return null
  return `${when} ${known ? 'начнутся новые задачи' : 'попробуем начать следующую задачу'}`
}

// Что держит проход. Обычный ход словом не называем
function passStatus({ state, detail, candidate, occupant, pause }, runs, taken) {
  const busy = occupant && runs.find(run => run.run_id === occupant.run_id)
  const limit = pause && limitText(pause)
  if (state === 'finished') {
    return taken.every(run => stateOf(run) === 'ready')
      ? { text: <span className="dispatch-tone" data-tone={stateLabel('ready').tone}>Все задачи готовы к проверке</span> }
      : { text: <>Выдача закончена. {leftover(taken)}</> }
  }
  if (state === 'paused') {
    const reason = detail?.replace(/^Выдача приостановлена\.\s*/, '')
    return { warn: true, text: 'Приостановлен. ' + (reason
      || (occupant ? 'Текущая задача завершится, новые не начнутся' : 'Новые задачи не начнутся')) }
  }
  if (state === 'confirming') {
    const now = occupant && `. Сейчас ${busy && inRevision(busy) ? 'дорабатывается' : 'выполняется'} ${occupant.task_id}`
    return { warn: true, text: `Следующая ${candidate}, нужно ваше согласие${now || ''}${limit ? `. ${limit}` : ''}` }
  }
  if (state === 'approved') {
    return { text: `Запуск ${candidate} подтверждён` + (occupant ? `. Ожидается завершение ${occupant.task_id}` : '')
      + (limit ? `. ${limit}` : '') }
  }
  if (limit) return { warn: true, text: limit }
  if (detail) return { warn: true, text: detail }
  if (occupant && !taken.some(run => run.run_id === occupant.run_id)) {
    return { text: `Следующая начнётся после ${occupant.task_id}` }
  }
  return null
}

function PassTasks({ label, className, tasks, onOpen }) {
  if (!tasks.length) return null
  return (
    <details className={`dispatcher-pass-tasks ${className || ''}`}>
      <summary>{label}: {tasks.length}</summary>
      <ul>
        {tasks.map(task => (
          <li key={task.id}>
            <TaskLink id={task.id} onOpen={onOpen} />
            <span>{task.title}</span>
            {task.state === 'other' && <small>{task.detail}</small>}
          </li>
        ))}
      </ul>
    </details>
  )
}

// Деления полосы: принятые, сданные, остальные взятые, затем не взятые
function passSteps(members, taken) {
  const runs = new Map(taken.map(run => [run.task_id, run]))
  const steps = members.map(({ id, state, detail }) => {
    const run = runs.get(id)
    if (state === 'accepted') return { id, order: 0, tone: 'accepted', label: 'Принята' }
    if (!run) return { id, order: 3, label: state === 'waiting' ? 'Не взята' : detail }
    return { id, order: badgeState(run) === 'ready' ? 1 : 2, ...assignmentLabel(run) }
  })
  return steps.sort((a, b) => a.order - b.order)
}

function PassHint({ pass }) {
  return <Hint label="О проходе">
    {pass.request && <span className="dispatcher-pass-request">Исходная просьба: {pass.request}</span>}
    {QUEUE_MODES[pass.mode][1]}
    {pass.lead_transfers?.map(event => (
      <span className="dispatcher-pass-transfer" key={event.id}>
        <Timestamp value={event.occurred_at} date />{' · '}<span>{event.text}</span>
      </span>
    ))}
  </Hint>
}

// Блок прохода одинаков в обеих группировках: взятые задачи внутри, остальные остаются в To Do
function QueuePass({ pass, runs, onOpen, onShowQueue, children }) {
  const { id, all_tasks, members, counts, started, max_tasks } = pass.composition
  const status = passStatus(pass, runs, pass.taken)
  const launches = `запусков ${started}${max_tasks != null ? ` из ${max_tasks}` : ''}`
  const summary = all_tasks ? `Вся очередь · ${launches}`
    : `Принято ${counts.accepted} из ${members.length}${max_tasks != null ? ` · ${launches}` : ''}`
  const visible = new Set(runs.map(run => run.task_id))
  const waiting = members.filter(task => task.state === 'waiting').length
  return (
    <section className="dispatcher-pass" aria-label={`Проход №${id}`}>
      <header>
        <div className="dispatcher-pass-title">
          <strong>Проход №{id}</strong>
          <span>{PASS_MODES[pass.mode]}</span>
          <PassHint pass={pass} />
          {pass.executor_label && <span>Исполнитель — {pass.executor_label}</span>}
        </div>
        {!all_tasks && (
          <div role="group" aria-label="Состояния задач прохода" className="dispatcher-pass-bar">
            {passSteps(members, pass.taken).map(step => (
              <Hint key={step.id} compact label={`${step.id}: ${step.label}`} symbol={<i className={step.tone ? 'dispatch-tone' : undefined} data-tone={step.tone} />}>
                {step.id} · {step.label}
              </Hint>
            ))}
          </div>
        )}
        <p>{summary}</p>
        {status && <p className={status.warn ? 'dispatcher-pass-warning' : undefined}>{status.text}</p>}
      </header>
      {children}
      <PassTasks label="✓ Принятые" className="dispatcher-pass-accepted" onOpen={onOpen}
                 tasks={members.filter(task => task.state === 'accepted')} />
      <PassTasks label="Вне To Do" onOpen={onOpen}
                 tasks={members.filter(task => task.state === 'other' && !visible.has(task.id))} />
      {pass.state !== 'finished' && (all_tasks || waiting > 0) && (
        <button type="button" className="dispatcher-pass-more" onClick={onShowQueue}>
          {all_tasks ? 'Очередь To Do' : `Ещё ${waiting} в To Do`} <span aria-hidden="true">↓</span>
        </button>
      )}
    </section>
  )
}

function TaskLink({ id, onOpen }) {
  return (
    <button type="button" className="dispatcher-task-link" aria-label={`Открыть ${id}`}
            aria-haspopup="dialog" onClick={() => onOpen(id)}>
      {id.replace(/^TASK-/, '')}
    </button>
  )
}

function QueueTasks({ tasks, candidate, onOpen }) {
  return (
    <ol>
      {tasks.map(task => (
        <li key={task.id} data-next={task.id === candidate || undefined}>
          <TaskLink id={task.id} onOpen={onOpen} />
          <span>{task.title}</span>
          <span className="dispatcher-marks">
            {!!task.blocked_by?.length && <Hint label="Блокировка" symbol="⛔" className="dispatcher-block-mark">
              Ждёт {task.blocked_by.join(', ')}
            </Hint>}
            {task.paused && <Hint label="Пауза" symbol={<PauseMark />}>
              {task.paused}
            </Hint>}
          </span>
        </li>
      ))}
    </ol>
  )
}

// Проходы проекта с их поручениями: сначала идущий, за ним законченные, где ещё не всё принято.
// Разовый запуск выглядит как отдельное поручение.
function projectPasses({ queue, finished = [], runs }) {
  let free = runs
  return [queue, ...finished].filter(pass => pass.composition && pass.mode !== 'once').map(pass => {
    const members = new Map(pass.composition.members.map(task => [task.id, task]))
    const taken = free.filter(run => {
      const member = members.get(run.task_id)
      return member && member.state !== 'waiting' && (pass.state !== 'finished' || member.run_id === run.run_id)
    })
    free = free.filter(run => !taken.includes(run))
    return { ...pass, taken }
  })
}

// Порядок в блоке прохода: работа, вопросы к человеку, сбои, прочее ожидание, сданные
const PASS_ORDER = [
  ['running', 'revision', 'starting', 'integration_active'],
  ['question', 'input', 'limit_manual'],
  STOP_STATES,
]

function inPassOrder(runs) {
  const rank = run => {
    const state = badgeState(run)
    const index = PASS_ORDER.findIndex(states => states.includes(state))
    return state === 'ready' ? PASS_ORDER.length + 1 : index < 0 ? PASS_ORDER.length : index
  }
  // Сданная раньше стоит выше. Время последней сдачи хранит этап проверки
  const handed = run => Date.parse(run.stages
    .filter(step => step.id.startsWith('review-') && step.status !== 'future').at(-1)?.occurred_at) || 0
  return [...runs].sort((a, b) => rank(a) - rank(b) || (badgeState(a) === 'ready' ? handed(a) - handed(b) : 0))
}

const leadOf = run => run.participants.find(person => person.role === 'lead')

function WaitingList({ assignments, multiple, onSelect, onAnswer }) {
  // Обзор обновляется каждые четыре секунды, вместе с ним и длительность ожидания.
  const items = []
  for (const target of assignments) {
    const { run } = target
    const { human, question } = dispatchAttention(run)
    const rank = question ? 0 : human ? 1 : stateOf(run) === 'ready' ? 2 : null
    const since = Date.parse(run.waiting_since)
    if (rank !== null) items.push({ target, rank, since: Number.isFinite(since) ? since : Infinity })
  }
  if (!items.length) return null
  items.sort((a, b) => a.rank - b.rank || (a.since === b.since ? 0 : a.since - b.since))
  return (
    <section className="dispatcher-waiting" aria-label="Ждут вас">
      <h4>Ждут вас: {items.length}</h4>
      {items.map(({ target, rank, since }) => {
        const { run, project } = target
        const { label, tone } = assignmentLabel(run)
        const duration = Number.isFinite(since) ? elapsed(run.waiting_since).replace('меньше минуты', '< 1 мин') : ''
        return <button type="button" key={run.run_id} title={run.title}
                       onClick={() => rank === 0 ? onAnswer(target) : onSelect(target)}>
          <span>{run.task_id}</span><span className="dispatch-tone" data-tone={tone}>{label}</span><time>{duration}</time>
          {multiple && <small>{project}</small>}
        </button>
      })}
    </section>
  )
}

function EnvironmentProblem({ problem }) {
  const { harness, reasons, hints } = problem
  return (
    <div className="dispatcher-problem">
      <strong>{harness ? `Новые задачи для ${harness} не запустятся` : 'Новые задачи не запустятся'}</strong>
      {reasons.map(reason => {
        const names = reason.split(', ')
        return names.length > 3 ? (
          <p key={reason}>{names.slice(0, 3).join(', ')} и&nbsp;ещё&nbsp;{names.length - 3}
            <Hint label="Все файлы">{reason}</Hint>
          </p>
        ) : <p key={reason}>{reason}</p>
      })}
      {hints.map(hint => <p key={hint}>{hint}</p>)}
    </div>
  )
}

function ProjectSection({ project, grouping, transfers, onTransfer, selected, onSelect, onAnswer, onOpenTask }) {
  const { queue, runs, name } = project
  const [onlyPass, setOnlyPass] = useState(false)
  const list = useRef(null)
  const bracket = useRef(null)
  const passes = projectPasses(project)
  const active = passes.find(pass => pass.state !== 'finished')
  const limited = active && !active.composition.all_tasks
  const unclaimed = new Set(limited ? active.composition.members.filter(task => task.state === 'waiting').map(task => task.id) : [])
  const own = queue.tasks.filter(task => unclaimed.has(task.id))
  const rest = queue.tasks.filter(task => !unclaimed.has(task.id))
  const filtered = limited && onlyPass
  const [mode, description] = QUEUE_MODES[queue.mode] || QUEUE_MODES.once
  const open = id => onOpenTask(name, id)
  function showQueue() {
    list.current.open = true
    list.current.querySelector('summary').focus({ preventScroll: true })
    ;(bracket.current || list.current).scrollIntoView({ block: 'start' })
  }
  const assignments = items => items.map(run => (
    <Assignment key={run.run_id} project={name} run={run} selected={run.run_id === selected}
                onSelect={onSelect} onAnswer={onAnswer} />
  ))
  // Поручения, чей проход стоит в этом же списке, лежат внутри его блока
  const content = (shownPasses, shownRuns) => {
    const inside = new Set(shownPasses.flatMap(pass => pass.taken))
    const separate = shownRuns.filter(run => !inside.has(run))
    return <>
      {shownPasses.map(pass => {
        const taken = pass.taken.filter(run => shownRuns.includes(run))
        return (
          <QueuePass key={pass.composition.id} pass={pass} runs={runs} onOpen={open} onShowQueue={showQueue}>
            {taken.length > 0 && <div className="dispatcher-pass-runs">{assignments(inPassOrder(taken))}</div>}
          </QueuePass>
        )
      })}
      {separate.length > 0 && <>
        {shownPasses.length > 0 && <h5>Отдельные поручения</h5>}
        {assignments(inPassOrder(separate))}
      </>}
    </>
  }
  return (
    <section className="dispatcher-project">
      <h4>{name}</h4>
      {project.autonomy === false && <p className="dispatcher-disabled">
        Автономный режим выключен. Начатые задачи завершаются, новые не запускаются.
      </p>}
      {project.environment_problems?.map(problem => (
        <EnvironmentProblem key={problem.harness || 'all'} problem={problem} />
      ))}
      {project.update_waiting && (
        <p className="dispatcher-mode dispatcher-update">Обновление окружения ждёт<Hint label="Об обновлении окружения">
          Работе не мешает: задачи идут на прежних файлах. Применить обновление можно в баннере на доске проекта.
          {Object.entries(project.update_waiting).map(([group, names]) => (
            <span key={group} className="dispatcher-update-files">{group}: {names.join(', ')}</span>
          ))}
        </Hint></p>
      )}
      {!active && (!passes.length || queue.composition) && <>
        <p className="dispatcher-mode">{mode}<Hint label="О режиме запуска">{description}</Hint>
          {queue.mode === 'once' && queue.lead_transfers?.length > 0 && <PassHint pass={queue} />}
        </p>
        {queue.state === 'paused' && <p className="dispatcher-queue-state">Запуск приостановлен</p>}
        {queue.detail && <p className="dispatcher-queue-state">{queue.detail}</p>}
      </>}
      {grouping === 'leads' ? groupByLead(project, passes).map(group => (
        <LeadGroup key={group.key} group={group} project={project} transfer={transfers.get(group.id)}
                   onTransfer={onTransfer}>
          {content(group.passes, group.runs)}
        </LeadGroup>
      )) : content(passes, runs)}
      <details ref={list} className="dispatcher-queue">
        <summary>
          To Do <span>{countText(queue.total || 0, 'задача', 'задачи', 'задач')}</span>
        </summary>
        <p>Доступно {queue.available || 0} · стоят {queue.stalled || 0}</p>
        {limited && (
          <div role="group" aria-label="Задачи в списке To Do" className="dispatcher-grouping">
            <button type="button" className="dispatcher-control" aria-pressed={!onlyPass}
                    onClick={() => setOnlyPass(false)}>Вся очередь</button>
            <button type="button" className="dispatcher-control" aria-pressed={onlyPass}
                    onClick={() => setOnlyPass(true)}>Только задачи прохода</button>
          </div>
        )}
        {own.length > 0 && (filtered
          ? <QueueTasks tasks={own} candidate={queue.candidate} onOpen={open} />
          : <div ref={bracket} role="group" aria-label={`Проход №${active.composition.id} в To Do`} className="dispatcher-bracket">
              <b aria-hidden="true">Проход №{active.composition.id}</b>
              <QueueTasks tasks={own} candidate={queue.candidate} onOpen={open} />
            </div>)}
        {!filtered && rest.length > 0 && <QueueTasks tasks={rest} candidate={queue.candidate} onOpen={open} />}
        {(filtered ? !own.length : !queue.tasks.length) && (
          <p className="mt-2 text-xs text-zinc-400">{filtered ? 'В To Do нет задач прохода' : 'Очередь пуста'}</p>
        )}
      </details>
    </section>
  )
}

function CopyNumber({ text, title, children }) {
  const [copied, copy] = useCopy(text)
  return (
    <>
      <button type="button" className="dispatcher-run-number" title={title} onClick={copy}>{children}</button>
      <span role="status" className="dispatcher-run-copied">
        {copied && <><span aria-hidden="true">✓ </span><span>Скопировано</span></>}
      </span>
    </>
  )
}

function RunNumber({ id }) {
  return <CopyNumber text={String(id)} title="Скопировать номер поручения">Поручение №{id}</CopyNumber>
}

// Кнопка выбора лежит поверх строки: плашка вопроса — самостоятельная кнопка, вложить её нельзя
function Assignment({ project, run, selected, onSelect, onAnswer }) {
  const revision = inRevision(run)
  const content = useId()
  const reply = replyBadge(run)
  return (
    <div className="dispatcher-assignment" data-selected={selected || undefined}>
      <button type="button" className="dispatcher-assignment-select" aria-pressed={selected} aria-labelledby={content}
              onClick={() => onSelect({ project, run })} />
      <div id={content} className="contents">
        <span className="dispatcher-code">{run.task_id}</span>
        <strong>{run.title}</strong>
        {reply ? (!selected && <Badge tone={reply.tone}>{reply.label}</Badge>)
          : <StateBadge state={badgeState(run)} waits={run.waits} revision={revision}
                        onAnswer={() => onAnswer({ project, run })} />}
        {run.participants.some(person => person.detail === 'Состояние исполнителя не подтверждено') && (
          <span className="dispatcher-assignment-detail">Состояние исполнителя не подтверждено</span>
        )}
        {run.activity?.mark && (
          <span className="dispatcher-assignment-mark">{ACTIVITY_MARKS[run.activity.mark]}</span>
        )}
      </div>
    </div>
  )
}

function transferGroups(projects) {
  const groups = new Map()
  for (const project of projects) {
    for (const item of project.transfer?.items || []) {
      const id = item.source
      if (!groups.has(id)) groups.set(id, { id, projects: [] })
      const group = groups.get(id)
      group.name ||= project.transfer.leaders?.[id]
      if (!group.projects.includes(project)) group.projects.push(project)
    }
  }
  return groups
}

function ChangeLead({ group, onSelect }) {
  const arrows = <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor"
                      strokeWidth="1.25" strokeLinecap="round" strokeLinejoin="round">
    <path d="M2 5h12m-3-3 3 3-3 3M14 11H2m3-3-3 3 3 3" />
  </svg>
  return <Hint label={'Сменить ведущего · ' + (group.name || shortId(group.id))} symbol={<><RoleIcon role="lead" />{arrows}</>} className="transfer-icon"
               onActivate={() => onSelect(group)}>
    Сменить ведущего для выбранных поручений и проходов
  </Hint>
}

// Ведущие одного проекта. Проход стоит у своего ведущего, даже если поручений в нём нет
function groupByLead(project, passes) {
  const groups = new Map()
  function getGroup(id) {
    if (!groups.has(id)) groups.set(id, { key: id || 'project', id, passes: [], runs: [] })
    return groups.get(id)
  }
  for (const pass of passes) {
    // Поручения законченного прохода могли передать другому чату
    const leads = pass.taken.map(run => leadOf(run)?.session_id)
    const id = pass.state === 'finished' && !leads.includes(pass.lead) ? leads[0] : pass.lead
    getGroup(id).passes.push(pass)
  }
  if (project.queue.composition && project.queue.mode === 'once') getGroup(project.queue.lead).once = project.queue
  for (const run of project.runs) {
    const lead = leadOf(run)
    const group = getGroup(lead?.session_id)
    group.name ||= lead?.name || lead?.chat_name
    group.runs.push(run)
  }
  return [...groups.values()]
}

function LeadPass({ pass: { composition, state, candidate, executor_label } }) {
  const progress = composition.all_tasks ? `запусков: ${composition.started}`
    : `принято ${composition.counts.accepted} из ${composition.members.length}`
  const status = state === 'confirming' ? ` · Ожидает подтверждения ${candidate || ''}`
    : state === 'paused' ? ' · Приостановлен' : ''
  const executor = executor_label ? ` · Исполнитель — ${executor_label}` : ''
  return <span className="dispatcher-leader-activity">Проход №{composition.id} · {progress}{status}{executor}</span>
}

const SUMMARY_FORMS = {
  blue: ['работает', 'работают', 'работают'],
  green: ['готово к проверке', 'готовы к проверке', 'готовы к проверке'],
  question: ['вопрос', 'вопроса', 'вопросов'],
  amber: ['требует внимания', 'требуют внимания', 'требуют внимания'],
  red: ['остановка', 'остановки', 'остановок'],
  'red-outline': ['стоит', 'стоят', 'стоят'],
  neutral: ['ждёт', 'ждут', 'ждут'],
}

function calendarDay(date) {
  return Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / 86400000
}

function deadline(seconds) {
  const date = new Date(seconds * 1000)
  const time = TIME.format(date)
  const days = calendarDay(date) - calendarDay(new Date(Date.now()))
  if (!days) return `в ${time}`
  if (days === 1) return `завтра в ${time}`
  const day = date.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit' })
  const offset = days > 1 ? `, через ${countText(days, 'день', 'дня', 'дней')}` : ''
  return `${day} в ${time}${offset}`
}

function stopDescription(state, run) {
  if (state === 'network') return { reason: 'нет сети', when: run.next_probe ? `повтор ${deadline(run.next_probe)}` : '' }
  const until = state === 'limit_wait' ? run.waits?.until : run.limit_until
  return { reason: 'лимит исчерпан', when: until ? `вернётся ${deadline(until)}` : '' }
}

function LeadGroup({ group, project, transfer, onTransfer, children }) {
  const [open, setOpen] = useState(true)
  const counts = new Map()
  for (const run of inPassOrder(group.runs)) {
    const state = badgeState(run)
    const { tone } = assignmentLabel(run)
    const category = tone === 'amber' && ['question', 'waiting'].includes(state) ? 'question' : tone
    const { reason, when } = tone === 'red-outline' ? stopDescription(state, run) : {}
    const key = JSON.stringify([category, reason, when])
    const item = counts.get(key) || { category, tone, reason, when, count: 0 }
    item.count++
    counts.set(key, item)
  }
  const name = group.name || transfer?.name
  // Ведущий бывает в нескольких проектах, окно открывается на том, откуда его вызвали
  const target = transfer?.projects.includes(project)
    && { ...transfer, name, projects: [project, ...transfer.projects.filter(item => item !== project)] }
  return (
    <div className="transfer-leader">
      {target && <ChangeLead group={target} onSelect={onTransfer} />}
      <details className="dispatcher-leader" open={open} onToggle={event => setOpen(event.currentTarget.open)}>
        <summary>
          <strong>{name || 'Ведущий · ' + (group.id ? shortId(group.id) : project.name)}</strong>
          <span className="dispatcher-leader-count">
            {!counts.size && 'Нет поручений'}
            {[...counts].map(([key, { category, tone, reason, when, count }]) => (
              <span key={key} className="dispatch-tone" data-tone={tone}>
                <span>{countText(count, ...SUMMARY_FORMS[category])}{reason && `: ${reason}`}</span>
                {when && <span className="dispatcher-leader-stop-time">{when}</span>}
              </span>
            ))}
          </span>
          {/* В раскрытой группе то же самое показывает шапка блока */}
          {!open && group.passes.map(pass => <LeadPass key={pass.composition.id} pass={pass} />)}
          {group.once && <LeadPass pass={group.once} />}
        </summary>
        <div>{children}</div>
      </details>
    </div>
  )
}

function StageRing({ stages, selected, anchor, onClose, onSelect, onAnswer }) {
  const dialog = useRef(null)
  const [index, setIndex] = useState(Math.max(0, stages.findIndex(step => step.id === selected)))
  const active = stages[Math.min(index, stages.length - 1)]
  useEffect(() => {
    const popup = dialog.current
    const trigger = anchor.current
    function layout() {
      const box = trigger.getBoundingClientRect()
      const radius = Math.min(Math.max(112, stages.length * 7.7), Math.min(innerWidth, innerHeight) / 2 - 34)
      const edge = radius + 32
      const clamp = (value, limit) => Math.max(edge, Math.min(value, limit - edge))
      popup.style.setProperty('--x', clamp(box.left + box.width / 2, innerWidth) + 'px')
      popup.style.setProperty('--y', clamp(box.top + box.height / 2, innerHeight) + 'px')
      popup.style.setProperty('--r', radius + 'px')
      popup.style.setProperty('--size', Math.min(40, 2 * radius * Math.sin(Math.PI / stages.length) - 6) + 'px')
    }
    layout()
    if (popup.showModal) popup.showModal()
    else popup.open = true
    popup.querySelector('[data-dot][tabindex="0"]').focus()
    window.addEventListener('resize', layout)
    return () => {
      window.removeEventListener('resize', layout)
      popup.close?.()
      trigger.focus({ preventScroll: true })
    }
  }, [anchor, stages.length])

  function navigate(event) {
    event.stopPropagation()
    if (event.key === 'Escape') {
      event.preventDefault()
      onClose()
    }
    const delta = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key]
    if (!delta) return
    event.preventDefault()
    dialog.current.querySelectorAll('[data-dot]')[(index + delta + stages.length) % stages.length].focus()
  }
  return createPortal(
    <dialog ref={dialog} className="dispatcher-ring" aria-label="Все этапы поручения"
            onKeyDown={navigate} onCancel={onClose} onClick={event => { if (event.target === dialog.current) onClose() }}>
      <div className="dispatcher-orbit">
        <div className="dispatcher-hub" data-status={active.status} aria-live="polite">
          <small>Этап {index + 1} из {stages.length}</small>
          <strong>{active.label}</strong>
          <span>{active.answer
            ? <AnswerButton className="dispatcher-stage-answer" onAnswer={() => { onClose(); onAnswer() }}>{active.qualifier}</AnswerButton>
            : active.qualifier || STAGE_STATES[active.status]}{active.occurred_at && <> · <Timestamp value={active.occurred_at} /></>}</span>
          <button type="button" onClick={onClose}>Закрыть</button>
        </div>
        {stages.map((step, i) => {
          const angle = 2 * Math.PI * i / stages.length
          const future = step.status === 'future'
          const chosen = step.id === selected
          return <button type="button" key={step.id} data-dot="" data-status={step.status}
                         aria-label={`Этап ${i + 1}, ${step.label}, ${step.qualifier || STAGE_STATES[step.status]}`}
                         aria-disabled={future} aria-pressed={chosen} tabIndex={step === active ? 0 : -1}
                         style={{ '--dx': Math.sin(angle), '--dy': -Math.cos(angle), '--delay': i * 9 + 'ms' }}
                         onFocus={() => setIndex(i)} onPointerEnter={() => setIndex(i)}
                         onClick={() => {
                           setIndex(i)
                           if (!future) { onClose(); onSelect(step.id) }
                         }}>
            {i + 1}
            {chosen && (
              <svg className="dispatcher-selection" viewBox="0 0 16 16" aria-hidden="true">
                <path d="M4 8l2.6 2.6L12 5" fill="none" stroke="currentColor"
                      strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            )}
          </button>
        })}
      </div>
    </dialog>, document.body)
}

function stageDescription(step) {
  return [...new Set([step.label, STAGE_STATES[step.status], step.qualifier,
    step.occurred_at && TIME.format(new Date(step.occurred_at))].filter(Boolean))].join(' · ')
}

function StageCaption({ step, compact }) {
  if (compact) return <strong>{step.label}</strong>
  return <>
    <strong>{step.label}</strong>
    {!step.qualifier && <span className="sr-only">{STAGE_STATES[step.status]}</span>}
    <Timestamp value={step.occurred_at} />
    {step.qualifier && !step.answer && <span className="dispatcher-stage-qualifier">{step.qualifier}</span>}
  </>
}

// compact — та же цепочка одной строкой над развёрнутыми событиями
function Progress({ stages, selected, onSelect, onShowAll, onAnswer, state, replyDelivery, compact = false }) {
  const steps = stages.map(step => {
    const current = step.status === 'working' || step.status === 'pending'
    const answer = !step.qualifier && current && state === 'question'
    const qualifier = step.qualifier || (step.status === 'interrupted' && !replyDelivery ? STAGE_STATES.interrupted
      : answer ? stateLabel('waiting').label
        : current && ['input', 'stopped', 'reconcile', 'ready'].includes(state) ? stateLabel(state).label : null)
    return { ...step, qualifier, answer }
  })
  const [expanded, setExpanded] = useState(false)
  const anchor = useRef(null)
  const currentIndex = steps.findIndex(step => step.status !== 'done')
  const hidden = steps.length > 6 && currentIndex > 1 ? steps.slice(1, currentIndex) : []
  const chain = hidden.length ? [steps[0], null, ...steps.slice(currentIndex)] : steps
  const visible = compact ? chain.filter(step => step?.status !== 'future') : chain
  const picked = hidden.find(step => step.id === selected)
  return (
    <section className={compact ? 'dispatcher-track' : 'dispatcher-block dispatcher-progress'}
             aria-label={compact ? 'Этапы поручения' : 'Ход поручения'}>
      {compact ? (
        <button type="button" className="dispatcher-control" aria-pressed={!selected} onClick={onShowAll}
                aria-label="Все события" title="Все события">
          Все<span> события</span>
        </button>
      ) : <h4>Ход поручения</h4>}
      <ol className="dispatcher-stages" style={{ '--step-count': visible.length || 1 }}>
        {visible.map(step => {
          if (!step) return (
            <li key="stack" className="dispatcher-stage dispatcher-stage--done">
              <button type="button" ref={anchor} className="dispatcher-stage-button" aria-pressed={!!picked}
                      title={picked && stageDescription(picked)} aria-haspopup="dialog"
                      aria-label={`Все этапы, скрыто ${hidden.length}${picked ? ', ' + stageDescription(picked) : ''}`}
                      onClick={() => setExpanded(true)}>
                <span className="dispatcher-stage-dot dispatcher-stack">{hidden.length}</span>
                {picked ? <StageCaption step={picked} compact={compact} /> : <strong>{countText(hidden.length, 'этап', 'этапа', 'этапов')}</strong>}
              </button>
            </li>
          )
          const current = step.status === 'working' || step.status === 'pending'
          return (
            <li key={step.id} className={`dispatcher-stage dispatcher-stage--${step.status}`}
                aria-current={current || step.status === 'interrupted' ? 'step' : undefined}>
              <button type="button" className="dispatcher-stage-button" aria-pressed={selected === step.id}
                      title={stageDescription(step)} disabled={step.status === 'future'} onClick={() => onSelect(step.id)}>
                <span className="dispatcher-stage-dot" aria-hidden="true">
                  {step.status === 'done' ? '✓' : step.status === 'interrupted' ? '!' : current ? '•' : ''}
                </span>
                <StageCaption step={step} compact={compact} />
              </button>
              {step.answer && (
                <AnswerButton className="dispatcher-stage-qualifier dispatcher-stage-answer" onAnswer={onAnswer}
                              tone={compact ? stateLabel('waiting').tone : undefined}>
                  {step.qualifier}
                </AnswerButton>
              )}
            </li>
          )
        })}
      </ol>
      {expanded && hidden.length > 0 && (
        <StageRing stages={steps} selected={selected || steps[currentIndex].id} anchor={anchor}
                   onSelect={onSelect} onAnswer={onAnswer} onClose={() => setExpanded(false)} />
      )}
    </section>
  )
}

function Participants({ run, displayState, onAnswer }) {
  return (
    <section className="dispatcher-block dispatcher-people" aria-label="Участники">
      <h4>Участники</h4>
      <ul>
        {run.participants.map(person => {
          const role = person.role === 'lead' ? 'Ведущий' : 'Исполнитель'
          let state = participantState(person, run)
          const shownAbove = person.role === 'executor' && (dispatchAttention(run).stop ||
            (run.reply_delivery && STOP_STATES.includes(displayState)) || displayState === 'limit')
          if (person.role === 'executor' && ['question', 'input', 'interrupted', 'stopped', 'ready'].includes(displayState)) {
            state = displayState === 'question' ? 'waiting' : displayState
          }
          const integrating = person.role === 'executor' && badgeState(run).startsWith('integration_')
          return (
            <li key={`${person.role}:${person.session_id}`}>
              <div className="dispatcher-person-role">
                <RoleIcon role={person.role} />
                <strong>{role}</strong>{person.label && <span>{person.label}</span>}
              </div>
              {integrating ? <p>{integrationText(run.integration)}</p> : !shownAbove && (
                person.detail === 'Состояние исполнителя не подтверждено' ? <Badge>{person.detail}</Badge> : <>
                  <StateBadge state={state} onAnswer={person.role === 'executor' && displayState === 'question' ? onAnswer : undefined} />
                  {person.detail && <p>
                    {person.detail_at && <><Timestamp value={person.detail_at} /> · </>}{person.detail}
                  </p>}
                </>
              )}
            </li>
          )
        })}
      </ul>
    </section>
  )
}

function History({ run, stage, onShowAll, onExpand, progress }) {
  const events = stage ? run.events.filter(event => event.stage === stage.id) : run.events
  const days = new Set(run.events.filter(event => event.occurred_at)
    .map(event => new Date(event.occurred_at).toLocaleDateString('ru')))
  const showDate = days.size > 1
  const filter = stage?.id || 'all'
  const list = useRef(null)
  const place = useRef(null)
  const restored = useRef(null)
  const shown = useRef({})
  const view = useExpandedView(changeMode)
  const { expanded } = view
  // Сверяем до обновления DOM: новая запись отодвинет конец ленты
  const followEnd = expanded && list.current && atEnd(list.current)

  function changeMode() {
    // Лента, которая помещается целиком, остаётся на своём начале
    place.current = readPlace(list.current, restored.current, list.current?.scrollTop > 0)
    onExpand(!expanded)
    view.toggle()
  }

  useLayoutEffect(() => {
    if (!place.current) return
    restored.current = applyPlace(list.current, place.current)
    place.current = null
  }, [expanded])

  useLayoutEffect(() => {
    const scroller = list.current
    const added = shown.current.filter === filter && scroller?.children[shown.current.count]
    if (followEnd && added) {
      scroller.scrollTop += added.getBoundingClientRect().top - scroller.getBoundingClientRect().top
    }
    shown.current = { filter, count: events.length }
  }, [filter, events.length])

  return (
    <section ref={view.frame} id={view.controls} aria-label={expanded ? 'Развёрнутые события' : 'События поручения'}
             role={expanded ? 'dialog' : undefined} aria-modal={expanded || undefined}
             className={`dispatcher-inspector-view dispatcher-history${expanded ? ' dispatch-expanded' : ''}`}>
      {expanded ? <>
        <ExpandedHeading taskId={run.task_id} title={run.title} agent={harnessName(run.harness)}
                         view={view} onCollapse={changeMode} />
        <Progress {...progress} compact onShowAll={onShowAll} />
      </> : (
        <div className="dispatcher-history-heading">
          <h4>{stage?.label || 'История поручения'}</h4>
          <span>
            <button type="button" className="dispatcher-control" aria-pressed={!stage} onClick={onShowAll}>
              Все события поручения
            </button>
            <Hint label="О событиях поручения">
              История от запуска до текущего этапа, включая остановки, повторные сдачи и работу прежних исполнителей.
            </Hint>
            <ExpandButton view={view} label="Развернуть события" onClick={changeMode} />
          </span>
        </div>
      )}
      {events.length ? (
        <ol ref={list} key={filter} tabIndex={0} className={`dispatcher-events${showDate ? ' dispatcher-events--dated' : ''}`} aria-live="polite">
          {events.map(event => (
            <li key={event.id} data-role={event.role} data-important={event.important || undefined}>
              {event.occurred_at ? <Timestamp value={event.occurred_at} date={showDate} />
                : <span className="dispatcher-code">Без даты</span>}
              <div className="dispatcher-event-body">
                <small>
                  {[event.source || 'Источник неизвестен',
                    run.stages.find(step => step.id === event.stage)?.label].filter(Boolean).join(' · ')}
                  {event.run_id && event.run_id !== run.run_id && <> · <RunNumber id={event.run_id} /></>}
                </small>
                {event.important && <strong>Препятствие</strong>}
                {event.report ? <div className="dispatcher-event-report"><ReadyReport text={event.text} /></div>
                  : ['executor', 'lead'].includes(event.role) ? <EntryText text={event.text} />
                  : <span>{event.text}</span>}
                {event.executor_change && <p>{event.executor_change}</p>}
                {event.decision && <p className="dispatcher-decision">Решение: {event.decision}</p>}
                {event.action && <p>{event.action}</p>}
                {event.details && <details><summary>Подробности</summary>{event.details}</details>}
              </div>
            </li>
          ))}
        </ol>
      ) : <p>На этом этапе пока нет событий.</p>}
    </section>
  )
}

function Dialogue({ run, project, answering, onAnswerReady }) {
  const [role, setRole] = useState(run.session_id ? 'executor' : 'lead')
  const [dialogueActions, setDialogueActions] = useState(null)
  const view = useRef(null)
  useEffect(() => {
    if (!answering) return
    if (role !== 'executor') {
      setRole('executor')
      return
    }
    // Ответ уже отправлен — поля может не быть, тогда фокус получает сам диалог
    const target = view.current.querySelector('textarea') || view.current
    target.focus()
    onAnswerReady()
  }, [answering, role, onAnswerReady])
  const session = role === 'lead' ? run.source_session_id : run.session_id
  const harness = role === 'lead' ? run.lead_harness : run.harness
  const open = role === 'lead' ? run.lead_open : run.executor_open
  const opening = chatOpening(harness, session, open)
  const place = harness || open ? opening.place : null
  const copyAction = 'Скопировать команду открытия чата'
  const copyHint = place ? `${copyAction}. Вставьте её в ${place}` : copyAction
  const hasDialogue = role === 'executor' && hasDispatchDialogue(run)
  return (
    <section ref={view} tabIndex={-1} className="dispatcher-inspector-view dispatcher-dialogue" aria-label="Диалог">
      <div className="dispatcher-dialogue-header">
        <div className="dispatcher-dialogue-chats">
          <label>
            <RoleIcon role={role} />
            <span className="dispatcher-dialogue-chat-label">Чат</span>
            <select aria-label="Чат" value={role} onChange={event => setRole(event.target.value)}>
              <option value="executor" disabled={!run.session_id}>Исполнитель</option>
              <option value="lead" disabled={!run.source_session_id}>Ведущий</option>
            </select>
          </label>
          {session && (
            <CopyButton key={`${role}:${session}`} text={opening.command} className="dispatcher-control dispatcher-dialogue-copy"
                        title={copyHint} ariaLabel={copyHint} label={place ? `Команда для ${place}` : copyAction} />
          )}
        </div>
        {hasDialogue && <div ref={setDialogueActions} className="dispatcher-dialogue-action" />}
      </div>
      {hasDialogue
        ? <DispatchDialogue key={run.run_id} taskId={run.task_id} title={run.title} project={project} run={run}
                            compactActionHost={dialogueActions} />
        : <p>{role === 'lead' && session ? 'История доступна в чате ведущего.' : 'Переписки по поручению пока нет.'}</p>}
    </section>
  )
}

function limitReason(text) {
  return (text || '').replace(/^Лимит исчерпан\.?\s*/, '')
    .replace('Срок неизвестен.', 'Срок восстановления неизвестен.')
    .replace('Лимит ещё не восстановлен.', 'Лимит ещё не восстановился.')
    .replace(/Ожидаемое восстановление — (\d{2}\.\d{2}\.\d{4}) (\d\d:\d\d)(?::\d\d)?/, 'Восстановится $1 в $2')
}

function LimitWait({ project, run }) {
  const [pending, setPending] = useState(false)
  const [cancelled, setCancelled] = useState(false)
  const [error, setError] = useState('')
  async function cancel() {
    setPending(true)
    setError('')
    try {
      await api.cancelLimit(run.task_id, project, { run_id: run.run_id, event_id: run.recovery.id })
      setCancelled(true)
    } catch (failure) {
      setError(failure.message)
    } finally {
      setPending(false)
    }
  }
  if (cancelled) return <p role="status">Автопродолжение отменено.</p>
  return (
    <div>
      {run.next_probe * 1000 > Date.now() && (
        <p>Проверка и продолжение {deadline(run.next_probe)}.</p>
      )}
      <button type="button" className="dispatcher-control" disabled={pending} onClick={cancel}>
        Отменить автопродолжение
      </button>
      {error && <p role="alert">{error}</p>}
    </div>
  )
}

function AssignmentDetails({ project, run, onOpenTask, onAnswer, answering, onAnswerReady }) {
  const [selectedStage, setSelectedStage] = useState(null)
  // Этап, который читают в развёрнутой ленте. Поручение может уйти дальше, лента остаётся на нём
  const [heldStage, setHeldStage] = useState(null)
  const [view, setView] = useState('history')
  const viewGroup = useId()
  useEffect(() => {
    if (answering) setView('dialogue')
  }, [answering])
  const state = run.display_state || run.state
  const obstacle = dispatchAttention(run).stop === 'obstacle'
  const reason = run.reply_detail || (!run.reply_delivery && run.question) || (state !== 'ready' && run.detail) || run.recovery?.text
  const attention = state === 'limit' ? limitReason(reason) : reason
  const showAttention = obstacle || attention || run.integration || run.reply_delivery || ['ready', 'limit'].includes(state)
  const latest = run.stages.filter(step => step.status !== 'future').at(-1)
  const stage = selectedStage === 'all' ? null
    : run.stages.find(step => step.id === (selectedStage || heldStage)) || latest
  const answer = () => onAnswer({ project, run })
  function chooseStage(id) {
    setSelectedStage(id)
    setView('history')
  }
  // Невыбранный этап после сворачивания снова следует за поручением, если за время чтения оно не ушло дальше
  function holdStage(expanded) {
    setHeldStage(expanded ? stage?.id : null)
    if (!expanded && heldStage !== latest?.id) setSelectedStage(chosen => chosen || heldStage)
  }
  const progress = {
    stages: run.stages, selected: stage?.id, onSelect: chooseStage, state, replyDelivery: run.reply_delivery,
  }
  return (
    <article className="dispatcher-task">
      <header className="dispatcher-task-header">
        <div className="dispatcher-task-title">
          <span className="dispatcher-code">
            {project} · <CopyNumber key={run.task_id} text={run.task_id} title="Скопировать номер задачи">{run.task_id}</CopyNumber>
            {' · '}<RunNumber id={run.run_id} />
          </span>
          <h3>{run.title}</h3>
        </div>
        <div className="dispatcher-task-controls">
          <button type="button" className="dispatcher-control" onClick={() => onOpenTask(project, run.task_id)}>
            Открыть карточку
          </button>
          {showAttention && <AssignmentBadges run={run} onAnswer={answer} />}
        </div>
      </header>
      {showAttention && (
        <div className="dispatcher-task-attention">
          {obstacle ? <Obstacle run={run} /> : attention && <p>{attention}</p>}
          {run.reply_delivery === 'failed' && <p>{REPLY_FAILED_NEXT}</p>}
          <ProbeTimes run={run} />
          {state === 'limit' && run.next_probe && run.recovery && (
            <LimitWait key={`${run.recovery.id}-${run.next_probe}`} project={project} run={run} />
          )}
        </div>
      )}
      {run.activity && (
        <div className="dispatcher-activity">
          {run.activity.mark && <Badge tone="amber">{ACTIVITY_MARKS[run.activity.mark]}</Badge>}
          <TurnActivity activity={run.activity} />
        </div>
      )}
      <Progress {...progress} onAnswer={answer} />
      <Participants run={run} displayState={state} onAnswer={answer} />
      <div className="dispatcher-block dispatcher-inspector">
        <fieldset>
          <legend className="sr-only">Детали поручения</legend>
          {VIEWS.map(([key, label]) => (
            <label key={key}>
              <input type="radio" name={viewGroup} checked={view === key} onChange={() => setView(key)} />
              {label}
            </label>
          ))}
        </fieldset>
        {view === 'history' && <History run={run} stage={stage} onShowAll={() => setSelectedStage('all')}
                                        onExpand={holdStage} progress={{ ...progress, onAnswer: () => {
                                          holdStage(false)
                                          answer()
                                        } }} />}
        {view === 'dialogue' && <Dialogue run={run} project={project} answering={answering}
                                            onAnswerReady={onAnswerReady} />}
        {view === 'folder' && <section className="dispatcher-inspector-view" aria-label="Рабочая папка">
          {run.cwd ? <code className="dispatcher-code">{run.cwd}</code>
            : <p>Рабочая папка пока неизвестна.</p>}
        </section>}
      </div>
    </article>
  )
}

function Workspaces({ folders, onOpenTask, container }) {
  const first = folders[0]
  return (
    <details ref={container} id="dispatcher-workspaces" className="dispatcher-cleanup" aria-label="Рабочие папки после приёмки">
      <summary>
        Папки после приёмки · {folders.length}
        <span>{first.task_id}{first.accepted_at && ` · ${elapsed(first.accepted_at)}`}</span>
      </summary>
      <ul>
        {folders.map(folder => (
          <li key={folder.cwd} className="dispatcher-cleanup-row">
            <div>
              <button type="button" className="dispatcher-link"
                      onClick={() => onOpenTask(folder.project, folder.task_id)}>{folder.project} · {folder.task_id}</button>
              <p>
                {folder.detail || (folder.phase === 'confirmed' ? 'Ждёт перехода задачи на следующий этап.' : 'Ждёт очистки.')}
              </p>
            </div>
            <Badge tone="amber">{folder.accepted_at ? `Ждёт ${elapsed(folder.accepted_at)}` : 'Время приёмки неизвестно'}</Badge>
            <code className="dispatcher-code">{folder.cwd}</code>
          </li>
        ))}
      </ul>
    </details>
  )
}

export default function DispatcherPanel({ open, revision, onToggle, onOpenTask, covered }) {
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [actionError, setActionError] = useState('')
  const [transfer, setTransfer] = useState(null)
  const [transferred, setTransferred] = useState(false)
  const [grouping, setGrouping] = useState('tasks')
  const [selection, setSelection] = useState(null)
  // Поручение, для которого просили открыть поле ответа. Снимается, как только фокус поставлен
  const [answering, setAnswering] = useState(null)
  const clearAnswering = useCallback(() => setAnswering(null), [])
  const tab = useRef(null)
  const drawer = useRef(null)
  const cleanup = useRef(null)
  useEffect(() => {
    if (!open || covered) setTransfer(null)
    if (!open || covered || transfer) return
    const onKey = event => {
      if (event.key === 'Escape') {
        onToggle(false)
        tab.current?.focus()
      }
      if (event.key === 'Tab' && !drawer.current.querySelector('.dispatch-expanded')) {
        const items = [...drawer.current.querySelectorAll('button, a[href], input, select, textarea, summary, [tabindex="0"]')]
          .filter(item => !item.disabled && !item.closest('details:not([open]) > :not(summary)'))
        if (!items.length) return
        const first = items[0]
        const last = items[items.length - 1]
        if (!drawer.current.contains(document.activeElement)
            || (event.shiftKey ? document.activeElement === first : document.activeElement === last)) {
          event.preventDefault()
          const next = event.shiftKey ? last : first
          next.focus()
        }
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onToggle, covered, transfer])
  useEffect(() => {
    if (!open) return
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
  }, [open, revision, transferred])

  const projects = data?.projects || []
  const transfers = transferGroups(projects)
  function openTransfer(group) {
    setTransferred(false)
    setTransfer(group)
  }
  const assignments = projects.flatMap(project => project.runs.map(run => ({ project: project.name, run })))
  // Новый запуск получает новый номер, но выбранной остаётся та же задача
  const selected = assignments.find(({ run }) => run.run_id === selection?.run.run_id)
    || assignments.find(({ project, run }) => project === selection?.project && run.task_id === selection.run.task_id)
    || assignments[0]
  const folders = data?.workspaces || []
  const service = data?.service
  const inactive = !open || covered
  function openAnswer(target) {
    setSelection(target)
    setAnswering(target.run.run_id)
  }
  async function openCard(project, taskId) {
    setActionError('')
    try {
      await onOpenTask(project, taskId)
    } catch (failure) {
      setActionError(failure.message)
    }
  }
  return (
    <>
      {open && <div className="dispatcher-backdrop" onMouseDown={() => {
        onToggle(false)
        tab.current?.focus()
      }} />}
      <section ref={drawer} role={open ? 'dialog' : undefined} aria-modal={open && !covered ? true : undefined}
               aria-hidden={covered || undefined} aria-labelledby={open ? 'dispatcher-title' : undefined}
               className="dispatcher-drawer dispatch-dialogue-host" data-open={open}>
        <button type="button" ref={tab} className="dispatcher-tab" aria-expanded={open} aria-controls="dispatcher-panel"
                aria-label={open ? 'Свернуть диспетчер' : 'Диспетчер'} onClick={() => onToggle(!open)}>
          <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor"
               strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="m9 6 6 6-6 6" />
          </svg>
          <span className="dispatcher-tab-caption" aria-hidden="true">Диспетчер</span>
        </button>
        <div id="dispatcher-panel" className="dispatcher-panel" aria-hidden={inactive || undefined}
             inert={inactive ? '' : undefined}>
          <header className="dispatcher-overview">
            <h2 id="dispatcher-title">Диспетчер</h2>
            <div className="dispatcher-summary">
              {data && (
                <span className="dispatcher-badge dispatcher-badge--blue">
                  {countText(data.working_agents, 'агент работает', 'агента работают', 'агентов работают')}
                  <Hint label="Кого учитывает счётчик">
                    Ведущие и исполнители, у которых видна активная работа. Каждый чат учитывается один раз.
                  </Hint>
                </span>
              )}
              {folders.length > 0 && <button type="button" className="dispatcher-badge dispatcher-badge--amber underline"
                                       aria-controls="dispatcher-workspaces" onClick={() => {
                                         cleanup.current.open = true
                                         cleanup.current.querySelector('summary').focus()
                                       }}>
                <svg width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2"
                     viewBox="0 0 24 24" aria-hidden="true"><path d="M3 5h7l2 2h9v12H3z" /></svg>
                {countText(folders.length, 'папка ждёт очистки', 'папки ждут очистки', 'папок ждут очистки')}
              </button>}
            </div>
          </header>
          <div role="region" aria-label="Содержимое диспетчера" className="dispatcher-viewport">
            {error && <p role="alert" className="dispatcher-error">{error}</p>}
            {actionError && <p role="alert" className="dispatcher-error">{actionError}</p>}
            {!data && !error && <p className="dispatcher-empty">Загрузка поручений…</p>}
            {!!projects.length && (
              <div className="dispatcher-layout">
                <aside aria-label="Поручения и очереди проектов" className="dispatcher-projects">
                  <h3>Поручения</h3>
                  <div role="group" aria-label="Группировка поручений" className="dispatcher-grouping">
                    <button type="button" className="dispatcher-control" aria-pressed={grouping === 'tasks'}
                            onClick={() => setGrouping('tasks')}>По задачам</button>
                    <button type="button" className="dispatcher-control" aria-pressed={grouping === 'leads'}
                            onClick={() => setGrouping('leads')}>По ведущим</button>
                  </div>
                  <div>
                    {transferred && <p role="status">Управление передано</p>}
                    <WaitingList assignments={assignments} multiple={projects.length > 1}
                                 onSelect={setSelection} onAnswer={openAnswer} />
                    {projects.map(project => (
                      <ProjectSection key={project.name} project={project} grouping={grouping} transfers={transfers}
                                      onTransfer={openTransfer} selected={selected?.run.run_id}
                                      onSelect={setSelection} onAnswer={openAnswer} onOpenTask={openCard} />
                    ))}
                  </div>
                </aside>
                {selected ? <AssignmentDetails key={selected.run.run_id} {...selected} onOpenTask={openCard}
                                                onAnswer={openAnswer} answering={answering === selected.run.run_id}
                                                onAnswerReady={clearAnswering} />
                  : <p className="dispatcher-empty">Текущих поручений нет.</p>}
              </div>
            )}
            {data && !projects.length && <p className="dispatcher-empty">Нет проектов с включённым автономным режимом.</p>}
            {folders.length > 0 && <Workspaces folders={folders} onOpenTask={openCard} container={cleanup} />}
          </div>
          {transfer && <LeadTransfer group={transfer} onClose={done => {
            setTransfer(null)
            setTransferred(done)
          }} />}
          <footer aria-label="Состояние диспетчера" className="dispatcher-service">
            <strong>
              <span className="dispatcher-service-dot" data-running={Boolean(service?.running)} aria-hidden="true" />
              {service ? service.running ? 'Диспетчер работает' : 'Диспетчер остановлен' : 'Состояние службы уточняется'}
            </strong>
            {service?.started_at && <>
              <span>Запущен в <Timestamp value={service.started_at} /></span>
              <span>С запуска {elapsed(service.started_at)}</span>
            </>}
          </footer>
        </div>
      </section>
    </>
  )
}
