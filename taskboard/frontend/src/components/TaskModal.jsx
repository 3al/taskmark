import { dispatchAttention, stopLabels } from '../dispatchAttention'
import Obstacle from './Obstacle'
import ReadyReport from './ReadyReport'
import { Fragment, useEffect, useLayoutEffect, useId, useMemo, useRef, useState } from 'react'
import BrainstormActivity from './BrainstormActivity'
import ProbeTimes from './ProbeTimes'
import TurnActivity, { ACTIVITY_MARKS } from './TurnActivity'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { api } from '../api'
import { statusLabel, statusStyle } from '../statuses'
import { TASK_TYPES, taskType } from '../taskTypes'
import { TASK_SIZES, taskSize } from '../taskSizes'
import { highlight, rehypeHighlight } from '../highlight'
import { logMarkdownComponents, rehypeNotes, rehypeScenarios } from '../markdown'
import { INLINE_FIELD } from '../fields'
import { useListKeys } from '../listKeys'
import { taskBody, taskCopyText } from '../taskText'
import AssigneeField from './AssigneeField'
import CopyButton from './CopyButton'
import { HARNESS_NAMES, chatOpening, harnessName } from '../harness'
import DispatchDialogue, { hasDispatchDialogue } from './DispatchDialogue'
import EpicField from './EpicField'
import MarkdownEditor from './MarkdownEditor'
import ReasonPrompt from './ReasonPrompt'
import TaskPicker from './TaskPicker'
import { INTEGRATION_LABELS, integrationText } from '../integration'
import { REPLY_DELIVERY, REPLY_FAILED_NEXT } from '../replyDelivery'

// Типографика заголовка — одна и та же в просмотре и в правке: любой разнобой
// в размере, начертании или межстрочном интервале превращается в скачок высоты
// шапки при входе в редактирование
const TITLE_TEXT = 'text-xl font-semibold text-zinc-300 leading-snug break-words'

// Кнопки правки простоя — в оформлении самого окна: заливка акцентным синим
// спорит с цветом статуса в шапке и тянет на себя внимание сильнее задачи
const STALL_BUTTON =
  'shrink-0 px-2 py-1 text-xs rounded-lg border border-zinc-700 text-zinc-300 ' +
  'hover:border-zinc-500 hover:bg-zinc-800 disabled:opacity-40 ' +
  'disabled:hover:border-zinc-700 disabled:hover:bg-transparent transition'

// Кнопки правки названия — inline сразу за последним символом, но нулевой
// ширины и высоты: в поток они не попадают, поэтому текст переносится ровно
// так же, как без них, а выглядят приклеенными к концу строки — в том числе
// перенесённой. `visible` и `z-10` нужны в режиме правки: держатель едет
// внутри невидимого двойника текста, а сверху лежит поле ввода
function TitleActions({ children }) {
  return (
    <span className="visible relative z-10 inline-block w-0 h-0 align-baseline">
      <span className="absolute left-1.5 top-[-0.32em] -translate-y-1/2 flex items-center gap-1">
        {children}
      </span>
    </span>
  )
}

// Заголовок редактируемой секции рисуем сами, а не отдаём в markdown: кнопка
// правки должна стоять сразу за последним словом («Описание ✎»), как у названия
// задачи, а внутрь тега, собранного react-markdown, её не положить. Стили те же —
// `.md-body h2/h3` из index.css
function SectionHeading({ heading, query, children }) {
  const level = heading.length - heading.replace(/^#+/, '').length
  const Tag = `h${Math.min(6, Math.max(1, level))}`
  const text = heading.replace(/^#+\s*/, '')
  return <Tag>{query ? highlight(text, query) : text}{children}</Tag>
}

// Тело задачи режется на блоки по редактируемым секциям: заголовки и ключи
// приходят с бэкенда — структуру файла знает он, здесь её остаётся применить.
// Граница секции — заголовок своего или более высокого уровня либо начало
// соседней редактируемой секции (зеркало task_parser.section_bounds): иначе
// «## Описание» обрывалось бы на первом же `### Что делаем`
// Копия текста, где содержимое блоков кода заменено пробелами: длина и
// переносы сохраняются, поэтому найденный по маске индекс годится для
// исходного текста. Зеркало `task_parser.mask_code_fences` — описание задачи
// сплошь и рядом показывает фрагмент доски, и строка `## Release Notes` внутри
// примера не должна обрывать секцию (TASK-120)
const FENCE = /^ {0,3}(`{3,}|~{3,})/

export function maskCodeFences(text) {
  let fence = null
  return (text || '').split('\n').map((line) => {
    const match = FENCE.exec(line)
    if (fence === null) {
      if (!match) return line
      fence = match[1][0]
      return ' '.repeat(line.length)
    }
    // Закрывает забор того же вида; незакрытый маскирует всё до конца текста —
    // ровно так же его понимает и markdown
    if (match && match[1][0] === fence && !line.split(fence).join('').trim()) fence = null
    return ' '.repeat(line.length)
  }).join('\n')
}

export function splitSections(body, sections) {
  const blocks = []
  const headings = (sections || []).map((s) => s.heading)
  let rest = body || ''
  for (const section of sections || []) {
    const masked = maskCodeFences(rest)
    const at = masked.indexOf(`${section.heading}\n`)
    if (at < 0) continue
    const before = rest.slice(0, at)
    if (before.trim()) blocks.push({ type: 'md', text: before })

    const from = at + section.heading.length + 1
    const tail = masked.slice(from)
    const level = section.heading.length - section.heading.replace(/^#+/, '').length
    const stops = []
    const higher = tail.match(new RegExp(`^#{1,${level}} `, 'm'))
    if (higher) stops.push(higher.index)
    for (const other of headings) {
      if (other === section.heading) continue
      const idx = tail.indexOf(`${other}\n`)
      if (idx >= 0) stops.push(idx)
    }
    const to = stops.length ? from + Math.min(...stops) : rest.length
    blocks.push({
      type: 'section',
      key: section.key,
      heading: section.heading,
      text: rest.slice(from, to).trim(),
      // Правим сырой текст файла, а не очищенный от комментариев рендер
      raw: section.text ?? '',
    })
    rest = rest.slice(to)
  }
  if (rest.trim()) blocks.push({ type: 'md', text: rest })
  return blocks
}

// Модалка с полным содержимым задачи (рендер markdown).
// query — активный поиск: совпадения подсвечиваются прямо в тексте задачи.
// onOpenTask — переход к другой задаче (номер блокера кликабелен),
// onChanged — простой поменялся: доске нужно перечитать карточки
const dispatchLabel = (state, agent) => ({
  queued: 'Поручение принято',
  starting: `Запускается ${agent}`,
  running: `${agent} выполняет поручение`,
  input: `${agent} ждёт ответа в терминале`,
  idle: `Ход ${agent} завершён`,
  suspended: 'Поручение приостановлено',
  returning: 'Ожидает доработки',
  reconcile: `Ожидание сверки с ${agent}`,
  ready: 'Готово к проверке',
  failed: 'Запуск остановлен',
}[state])

function DispatchSection({ label, heading, status, colors, keepMounted = false, attention = false,
                           stateKey = heading, actionSlot, children }) {
  const content = useRef(null)
  const [expanded, setExpanded] = useState(attention)
  useLayoutEffect(() => {
    if (attention) setExpanded(true)
    else if (!content.current?.querySelector('.dispatch-dialogue-expanded')
             && !content.current?.querySelector('textarea')?.value) setExpanded(false)
  }, [stateKey, attention])
  const contentId = useId()
  return (
    <section aria-label={label} className={`min-w-0 rounded-lg border text-sm ${colors}${actionSlot ? ' dispatch-section-action' : ''}`}>
      <button
        type="button"
        aria-expanded={expanded}
        aria-controls={contentId}
        onClick={() => setExpanded(!expanded)}
        className="flex w-full items-center gap-2 rounded-lg px-3 py-2.5 text-left font-medium hover:bg-white/5"
      >
        <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden="true"
             className={`size-3.5 shrink-0 transition-transform ${expanded ? 'rotate-90' : ''}`}>
          <path d="m6 4 4 4-4 4" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
        <span className="flex min-w-0 flex-wrap items-baseline gap-x-2">
          <span>{heading}</span>
          {status && <span className="text-xs font-normal text-zinc-400">{status}</span>}
        </span>
      </button>
      {actionSlot && <div ref={actionSlot} className="dispatch-section-action-slot" />}
      <div ref={content} id={contentId} hidden={!expanded} className="col-span-full space-y-1.5 px-3 pb-2.5">
        {(expanded || keepMounted) && children}
      </div>
    </section>
  )
}

function DispatchStatus({ run, showPath, reviewWorkspace, taskId, title, project }) {
  const [dialogueActions, setDialogueActions] = useState(null)
  if (!run) return null
  if (run.state === 'paused' || run.state === 'closed') {
    if (!run.dialogue?.length && !run.previous_dialogue?.length) return null
    return (
      <DispatchSection label="Сообщения исполнителю" heading="Сообщения исполнителю"
                       actionSlot={setDialogueActions} colors="border-zinc-700 bg-zinc-800/50 text-zinc-100">
        <DispatchDialogue collapsePrevious key={run.run_id} run={run} taskId={taskId} title={title}
                          compactActionHost={dialogueActions} />
      </DispatchSection>
    )
  }
  const agent = harnessName(run.harness)
  const canResume = run.harness in HARNESS_NAMES && run.session_id
  const lead = chatOpening(run.lead_harness, run.source_session_id, run.lead_open)
  const executor = chatOpening(run.harness, run.session_id, run.executor_open)
  const hasLead = run.source_session_id && run.source_session_id !== run.session_id
  const reply = REPLY_DELIVERY[run.reply_delivery]
  const { failedReply, question: hasQuestion, human: attention, stop } = dispatchAttention(run)
  const canAnswer = hasQuestion && run.state === 'waiting' && canResume
  const recovery = run.recovery
  const canReply = run.can_reply
  const hasDialogue = hasDispatchDialogue(run)
  const isReady = run.state === 'ready'
  const instructions = reviewWorkspace?.detail
  const cwd = reviewWorkspace?.cwd || (showPath ? run.cwd : null)
  let checks = run.checks
  if (instructions && checks) {
    // В сохранённых поручениях инструкция могла быть добавлена к отчёту.
    const suffix = `\n${instructions}`
    if (checks === instructions) checks = null
    else if (checks.endsWith(suffix)) checks = checks.slice(0, -suffix.length)
  }
  const label = hasQuestion ? 'Открытый вопрос' : recovery ? 'Разбор остановки' : 'Фоновое поручение'
  const heading = run.reply_interrupted ? 'Ход прервался'
    : stop ? stopLabels[stop]
    : reply && (!recovery || failedReply) ? reply.label
    : hasQuestion ? (canAnswer && !canReply ? `Ответьте в ${agent}` : label)
    : run.state === 'reconcile' && run.next_probe ? 'Уточняем состояние'
    : run.waits ? ({ limit: 'Ждёт лимита', network: 'Ждёт сети' }[run.waits.kind] || `Ждёт ${run.waits.task_id}`)
    : recovery?.reason === 'limit' ? 'Лимит исчерпан'
    : recovery ? label
    : run.state === 'idle' && run.integration ? INTEGRATION_LABELS[run.integration.state]
    : dispatchLabel(run.state, agent) || label
  const colors = failedReply || run.reply_interrupted ? 'border-rose-400/50 bg-rose-500/10 text-rose-200'
    : attention ? 'border-amber-400/50 bg-amber-500/10 text-amber-200'
      : 'border-zinc-700 bg-zinc-800/50 text-zinc-100'
  const reason = run.reply_detail || run.detail || recovery?.text
  const dialogueLabel = 'Диалог с исполнителем'
  const report = isReady && run.report
  const details = (
    <>
      {run.executor && <p className="break-words text-zinc-300">Исполнитель: {run.executor}</p>}
      {!report && isReady && run.result && (
        <p className="whitespace-pre-wrap break-words text-zinc-200">{run.result}</p>
      )}
      {!report && isReady && checks && (
        <p className="whitespace-pre-wrap break-words text-zinc-200">{checks}</p>
      )}
      {!report && instructions && (
        <p className="whitespace-pre-wrap break-words text-zinc-200">{instructions}</p>
      )}
      {reviewWorkspace?.phase === 'confirmed' && (
        <p className="text-zinc-300">{WORKSPACE_LABELS.confirmed}</p>
      )}
      <ProbeTimes run={run} />
      {run.activity?.mark && <p className="font-medium text-amber-200">{ACTIVITY_MARKS[run.activity.mark]}</p>}
      {run.activity && <TurnActivity activity={run.activity} />}
      {run.integration && <p className="text-zinc-200">{integrationText(run.integration)}</p>}
      {/* Причину, уже названную заголовком, не повторяем */}
      {stop === 'obstacle' ? <Obstacle run={run} /> : reason && reason.replace(/\.$/, '') !== heading && (
        <p className="whitespace-pre-wrap break-words text-zinc-400">{reason}</p>
      )}
      {failedReply ? <p className="text-zinc-200">{REPLY_FAILED_NEXT}</p>
        : recovery && !hasQuestion && <p className="text-zinc-200">{recovery.next_step}</p>}
      {cwd && <p className="break-all font-mono text-xs text-zinc-400">{cwd}</p>}
      {(canResume || hasLead) && (
        <div role="group" aria-label="Открыть чат" className="flex flex-wrap items-center gap-1.5 text-xs text-zinc-400">
          <span>Открыть чат:</span>
          {hasLead && (
            <CopyButton text={lead.command} label={`Ведущий · ${harnessName(run.lead_harness)}`}
                        title={`Скопировать ${lead.name} ведущего и вставить в ${lead.place}`}
                        className="border border-zinc-700" />
          )}
          {canResume && (
            <CopyButton text={executor.command} label={`Исполнитель · ${agent}`}
                        title={`Скопировать ${executor.name} исполнителя и вставить в ${executor.place}`}
                        className="border border-zinc-700" />
          )}
        </div>
      )}
    </>
  )

  return (
    <>
      {isReady && (
        <DispatchSection attention key="review" label={dispatchLabel('ready')} heading={dispatchLabel('ready')}
                         colors="border-emerald-400/50 bg-emerald-500/10 text-emerald-200">
          {report ? <ReadyReport text={report}>{details}</ReadyReport> : details}
        </DispatchSection>
      )}
      {(!isReady || hasDialogue) && (
        <DispatchSection key="dialogue" label={isReady ? dialogueLabel : label}
                         heading={isReady ? dialogueLabel : heading} colors={colors}
                         attention={!isReady && attention}
                         stateKey={JSON.stringify([run.run_id, run.state, heading, run.question_version, run.question, run.recovery?.id])} keepMounted={hasDialogue}
                         status={reply && heading !== reply.label ? reply.label
                           : hasQuestion && !canAnswer ? dispatchLabel(run.state, agent) : null}>
          {hasDialogue
            ? <DispatchDialogue collapsePrevious key={run.run_id} taskId={taskId} title={title} project={project} run={run} />
            : run.question && <p className="whitespace-pre-wrap break-words text-zinc-200">{run.question}</p>}
          {!isReady && details}
        </DispatchSection>
      )}
    </>
  )
}

const WORKSPACE_LABELS = {
  working: 'Рабочая копия задачи',
  ready: 'Правки на проверке',
  accepted: 'Правки приняты',
  applying: 'Правки вносятся в интеграционную ветку',
  conflict: 'Конфликт передаётся агенту',
  resolving: 'Агент разбирает конфликт',
  delivery_opening: 'Открывается конфликт интеграции',
  delivery_conflict: 'Исполнитель разбирает конфликт',
  delivery_staging: 'Подготавливается объединённая версия',
  prepared: 'Исполнитель проверяет объединённые правки',
  publishing: 'Правки вносятся в интеграционную ветку',
  published: 'Исполнитель готовит рабочую версию',
  delivered: 'Рабочая версия готова к проверке',
  confirmed: 'Проверка подтверждена',
  conflict_blocked: 'Разбор конфликта остановлен',
  blocked: 'Интеграция ожидает',
  cleaning: 'Правки внесены, папка проверяется',
  integrated: 'Правки в интеграционной ветке',
  discarding: 'Идёт очистка рабочей копии',
  discard_blocked: 'Очистка рабочей копии отложена',
  discarded: 'Рабочая копия и временная ветка удалены',
}

function WorkspaceStatus({ workspace, showSession }) {
  const { phase, detail, cwd, session_id: session } = workspace
  const agent = harnessName(workspace.harness)
  const opening = chatOpening(workspace.harness, session, workspace.executor_open)
  return (
    <DispatchSection label="Рабочая копия задачи" heading={WORKSPACE_LABELS[phase] || 'Рабочая копия задачи'}
                     colors="border-zinc-700">
      {detail && <p className="whitespace-pre-wrap break-words text-zinc-300">{detail}</p>}
      {((phase !== 'integrated' && phase !== 'discarded') || detail) && (
        <p className="break-all font-mono text-xs text-zinc-400">{cwd}</p>
      )}
      {showSession && session && (
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <CopyButton text={opening.command} title={`Скопировать ${opening.name}`}
                      label={`Скопировать ${opening.name}`} className="border border-zinc-600" />
          <span className="text-xs text-zinc-400">
            {workspace.executor_open
              ? `Чтобы открыть историю, вставьте команду в ${opening.place}.`
              : `Чтобы открыть историю, вставьте команду в ${agent}, запущенный из основной папки проекта. Если ${agent} спросит, выберите текущую папку.`}
          </span>
        </div>
      )}
    </DispatchSection>
  )
}

export default function TaskModal({ taskId, project, autonomyEnabled, query, onOpenTask, onOpenEpic, onOpenSlice, onChanged,
                                    onCopy, onBack, backTo, onClose, brainstormResult, onOpenLog, covered = false }) {
  const markdownComponents = useMemo(() => logMarkdownComponents(onOpenLog), [onOpenLog])
  const [task, setTask] = useState(null)
  const [error, setError] = useState(null)
  // Чистку тела и сборку копируемого текста держит общий модуль: то же самое
  // копирует контекстное меню карточки, и две формулы разошлись бы молча
  const body = useMemo(() => taskBody(task), [task])
  // Плагин пересобираем только при смене запроса: иначе react-markdown
  // перерисовывает всё дерево на каждый рендер модалки
  const rehypePlugins = useMemo(
    () => (query?.trim()
      ? [rehypeNotes, rehypeScenarios, rehypeHighlight(query)]
      : [rehypeNotes, rehypeScenarios]),
    [query],
  )
  // Оттенок шапки модалки в цвет статуса задачи (применится после загрузки)
  const style = statusStyle(task?.meta?.status)

  // Inline-редактирование названия. Требование к вёрстке: переключение
  // просмотр ⇄ правка не должно шевелить шапку. Поэтому поле не приносит в
  // поток ни отступов, ни рамки — рамка рисуется outline'ом (он вне потока),
  // а размер полю задаёт невидимый двойник текста: он переносится ровно так
  // же, как обычный заголовок, значит высота совпадает и на многострочных
  const [editing, setEditing] = useState(false)
  const [editTitle, setEditTitle] = useState('')
  const [saving, setSaving] = useState(false)
  const [titleError, setTitleError] = useState(null)

  const startEdit = () => {
    if (!task?.meta) return
    setEditTitle(task.meta.title || '')
    setTitleError(null)
    setEditing(true)
  }

  const cancelEdit = () => {
    setEditing(false)
    setTitleError(null)
  }

  const saveTitle = async () => {
    const trimmed = editTitle.trim()
    if (!trimmed || trimmed === task?.meta?.title) {
      cancelEdit()
      return
    }
    setSaving(true)
    try {
      // Сервер нормализует название (пробелы), поэтому берём его ответ
      const saved = await api.updateTask(taskId, { title: trimmed })
      setTask({ ...task, meta: { ...task.meta, title: saved?.title || trimmed } })
      setEditing(false)
      setTitleError(null)
    } catch (e) {
      // Правку не теряем: поле остаётся открытым с введённым текстом
      setTitleError(e.message || 'Не удалось переименовать задачу')
    } finally {
      setSaving(false)
    }
  }

  // Правка текста задачи: описание и критерии — отдельные секции, каждая со
  // своим карандашом. Правится **сырой markdown файла**, без автопреобразований:
  // в окне почти всегда открывают уже оформленное агентом описание, где перенос
  // внутри абзаца — часть оформления. Предпросмотр показывает результат разметки
  // до сохранения, чтобы поломка была видна сразу
  const blocks = useMemo(() => splitSections(body, task?.sections), [body, task])
  const [editSection, setEditSection] = useState(null)
  const [sectionText, setSectionText] = useState('')
  const [sectionPreview, setSectionPreview] = useState(false)
  const [sectionSaving, setSectionSaving] = useState(false)
  const [sectionError, setSectionError] = useState(null)

  const startSection = (block) => {
    setEditSection(block.key)
    setSectionText(block.raw)
    setSectionPreview(false)
    setSectionError(null)
  }

  const cancelSection = () => {
    setEditSection(null)
    setSectionError(null)
  }

  const saveSection = async () => {
    setSectionSaving(true)
    try {
      await api.updateTask(taskId, { [editSection]: sectionText })
      // Ответ описывает правку, а не задачу целиком: перечитываем, чтобы тело
      // и границы секций пересобрались из файла
      setTask(await api.task(taskId))
      setEditSection(null)
      setSectionError(null)
    } catch (e) {
      // Правку не теряем: поле остаётся открытым с введённым текстом
      setSectionError(e.message || 'Не удалось сохранить текст')
    } finally {
      setSectionSaving(false)
    }
  }

  // Тип задачи правится тут же: список открывается по клику на метке
  const [typePicker, setTypePicker] = useState(false)
  const [typeSaving, setTypeSaving] = useState(false)
  // Клик мимо списка ловит подложка под ним (см. разметку), а не слушатель на
  // окне: слушатель на mousedown успевал закрыть список до того, как до фона
  // модалки доходил click, — и фон, уже не видя открытого списка, закрывал
  // задачу целиком

  const pickType = async (key) => {
    setTypePicker(false)
    if (key === task?.meta?.type) return
    setTypeSaving(true)
    try {
      await api.updateTask(taskId, { type: key })
      // Ответ PATCH описывает правку, а не задачу целиком — перечитываем
      setTask(await api.task(taskId))
      onChanged?.()
    } catch (e) {
      setError(e.message)
    } finally {
      setTypeSaving(false)
    }
  }

  // Стрелки, Enter и Esc — общие для всех списков интерфейса. Нажатие приходит
  // от метки-кнопки: фокус после клика остаётся на ней
  const typeKeys = useListKeys({
    items: Object.keys(TASK_TYPES), open: typePicker,
    onPick: pickType, onClose: () => setTypePicker(false),
  })

  // Размер задачи — там же и так же, но со снятием: оценка бывает неверной, и
  // способ убрать её обязан быть. Пустая строка на бэкенде значит «снять»
  const [sizePicker, setSizePicker] = useState(false)
  const [sizeSaving, setSizeSaving] = useState(false)

  const pickSize = async (key) => {
    setSizePicker(false)
    const current = taskSize(task?.meta?.size)?.label || ''
    if (key === current) return
    setSizeSaving(true)
    try {
      await api.updateTask(taskId, { size: key })
      setTask(await api.task(taskId))
      onChanged?.()
    } catch (e) {
      setError(e.message)
    } finally {
      setSizeSaving(false)
    }
  }

  // «Снять оценку» — такая же строка списка, как размеры: иначе по ней нельзя
  // пройти стрелками и выбрать Enter
  const sizeOptions = [...Object.keys(TASK_SIZES),
                       ...(taskSize(task?.meta?.size) ? [''] : [])]
  const sizeKeys = useListKeys({
    items: sizeOptions, open: sizePicker,
    onPick: pickSize, onClose: () => setSizePicker(false),
  })

  // Срок задачи. Списка тут быть не может — значение непрерывное, поэтому
  // вместо выбора обычное поле даты: календарь рисует браузер, и своего мы
  // не заводим. Пустая строка на бэкенде значит «снять», как и у размера
  const [duePicker, setDuePicker] = useState(false)
  const [dueSaving, setDueSaving] = useState(false)
  // Пустое поле во frontmatter — это `~`, а не отсутствие ключа: метка «до ~»
  // выглядела бы поломкой
  const dueValue = task?.meta?.due && task.meta.due !== '~' ? task.meta.due : ''

  const saveDue = async (value) => {
    if ((value || '') === dueValue) { setDuePicker(false); return }
    setDueSaving(true)
    try {
      await api.updateTask(taskId, { due: value })
      setTask(await api.task(taskId))
      onChanged?.()
      setDuePicker(false)
    } catch (e) {
      setError(e.message)
    } finally {
      setDueSaving(false)
    }
  }

  // Исполнитель: кто занимается задачей на этапе проверки. Поле есть не в
  // каждом статусе — спрашивает ли этап исполнителя, говорит бэкенд
  // (`can_assign`): правило одно, и считать его здесь заново значило бы
  // разойтись с ним при первой же правке пайплайна
  const [assigneeSaving, setAssigneeSaving] = useState(false)

  const pickAssignee = async (name) => {
    setAssigneeSaving(true)
    try {
      await api.updateTask(taskId, { assignee: name })
      setTask(await api.task(taskId))
      onChanged?.()
    } catch (e) {
      setError(e.message)
    } finally {
      setAssigneeSaving(false)
    }
  }

  // Эпик: чем задача является частью. Правится тем же полем, что и в форме
  // создания, — ключ выбирают из реестра, для нового спрашивается имя.
  // Форма открывается по кнопке: у большинства задач эпика нет вовсе
  const [epicForm, setEpicForm] = useState(false)
  const [epicText, setEpicText] = useState('')
  const [epicKey, setEpicKey] = useState('')
  const [epicName, setEpicName] = useState('')
  const [epicSaving, setEpicSaving] = useState(false)

  const openEpicForm = () => {
    const current = task?.meta?.epic
    setEpicText(current && current !== '~' ? current : '')
    setEpicKey(current && current !== '~' ? current : '')
    setEpicName('')
    setEpicForm(true)
  }

  // Ключ разбирает поле; незнакомый ключ уходит текстом — форму проверит бэкенд,
  // он же и знает, какую запись реестр сможет прочитать обратно
  const saveEpic = async (value) => {
    const key = value !== undefined ? value : (epicKey || epicText.trim())
    setEpicSaving(true)
    try {
      await api.updateTask(taskId, { epic: key, epic_name: epicName.trim() })
      setTask(await api.task(taskId))
      setEpicForm(false)
      onChanged?.()
    } catch (e) {
      setError(e.message)
    } finally {
      setEpicSaving(false)
    }
  }

  // Комментарий с доски: строка в хронологию задачи. Время ставит бэкенд, и
  // это часть смысла — выдуманное время ломает порядок сильнее, чем пропуск
  const [commentForm, setCommentForm] = useState(false)
  const [commentBusy, setCommentBusy] = useState(false)
  const [commentError, setCommentError] = useState(null)

  const addComment = async (text) => {
    setCommentBusy(true)
    setCommentError(null)
    try {
      await api.addComment(taskId, text)
      setTask(await api.task(taskId))
      setCommentForm(false)
      onChanged?.()
    } catch (e) {
      setCommentError(e.message)
    } finally {
      setCommentBusy(false)
    }
  }

  // Файл задачи в файловом менеджере: окно открывает сервер, он же на этой
  // машине. Ответ — только успех или причина отказа
  const [revealError, setRevealError] = useState(null)
  useEffect(() => { setRevealError(null) }, [taskId])

  const revealFile = async () => {
    setRevealError(null)
    try {
      await api.revealTask(taskId)
    } catch (e) {
      setRevealError(e.message)
    }
  }

  // Простой задачи: что показываем и что правим. Форма ввода открывается по
  // кнопке — панель не должна занимать место, пока задача никого не ждёт
  const stall = task?.stall
  const [stallForm, setStallForm] = useState(null) // 'pause' | 'block'
  // Номер в поле и выбранная задача: блокировать можно только существующую,
  // поэтому решает не текст, а то, нашлась ли задача в проекте
  const [blockId, setBlockId] = useState('')
  const [blockTask, setBlockTask] = useState(null)
  const [stallBusy, setStallBusy] = useState(false)
  const [stallError, setStallError] = useState(null)

  const patchStall = async (updates) => {
    setStallBusy(true)
    setStallError(null)
    try {
      await api.updateTask(taskId, updates)
      // Ответ PATCH описывает правку, а не задачу целиком: перечитываем — так
      // подтянутся и заголовки блокеров, и обратные ссылки
      setTask(await api.task(taskId))
      setStallForm(null)
      setBlockId('')
      setBlockTask(null)
      onChanged?.()
    } catch (e) {
      setStallError(e.message)
    } finally {
      setStallBusy(false)
    }
  }

  // За раз добавляется одна задача: несколько номеров в одном поле подсказки
  // подобрать не помогут, а «мусор через пробел» превращался в блокеров-призраков
  const addBlocker = () => {
    if (!blockTask) return
    patchStall({ blocked_by: [...(stall?.blocked_by || []), blockTask.id] })
  }

  const dropBlocker = (id) =>
    patchStall({ blocked_by: (stall?.blocked_by || []).filter((b) => b !== id) })

  useEffect(() => {
    setTask(null)
    setError(null)
    setEditing(false)
    setTitleError(null)
    setStallForm(null)
    setStallError(null)
    setBlockId('')
    setTypePicker(false)
    setEpicForm(false)
    setCommentForm(false)
    setCommentError(null)
    let active = true
    api.task(taskId).then((value) => { if (active) setTask(value) })
      .catch((e) => { if (active) setError(e.message) })
    return () => { active = false }
  }, [taskId, project])

  const trackDispatch = (autonomyEnabled ?? task?.dispatch_enabled) || Boolean(task?.dispatch || task?.workspace)
  const dispatchRun = task?.dispatch
  const showWorkspaceSession = !dispatchRun?.session_id || ['paused', 'closed'].includes(dispatchRun.state)
  const reviewWorkspace = task?.dispatch?.state === 'ready' &&
    ['delivered', 'confirmed'].includes(task?.workspace?.phase) ? task.workspace : null
  useEffect(() => {
    if (!trackDispatch) return
    const request = new AbortController()
    let timer
    const refresh = async () => {
      try {
        const { dispatch, workspace } = await api.dispatch(taskId, project, request.signal)
        if (!request.signal.aborted) setTask((current) => current && { ...current, dispatch, workspace })
      } catch { /* следующий опрос восстановит состояние после перезапуска */ }
      if (!request.signal.aborted) timer = setTimeout(refresh, 2000)
    }
    timer = setTimeout(refresh, 2000)
    return () => { request.abort(); clearTimeout(timer) }
  }, [taskId, project, trackDispatch])

  // Esc забирает открытая правка: закрыть окно поверх набранного текста —
  // потерять его молча. Первый Esc сворачивает правку, второй закрывает окно.
  // Слушатель нужен и здесь, а не только в поле: в режиме предпросмотра
  // фокуса на textarea нет, и нажатие уходит прямо в окно
  useEffect(() => {
    const onKey = (e) => {
      if (e.key !== 'Escape' || covered) return
      if (editSection) { cancelSection(); return }
      // Открытый список типов Esc тоже забирает: он перекрывает шапку,
      // и закрыть окно вместе с ним значило бы промахнуться мимо задачи
      if (typePicker) { setTypePicker(false); return }
      // Форма эпика — с полем ввода: закрыть окно поверх набранного ключа
      // значит потерять его молча. Форма комментария гасит Esc у себя
      if (epicForm) { setEpicForm(false); return }
      onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, editSection, typePicker, epicForm, covered])

  return (
    <div
      className="fixed inset-0 bg-black/60 backdrop-blur-sm flex items-center justify-center z-50 p-4"
      // Пока идёт правка, окно закрывается только явно: промах мышью мимо
      // карточки не должен уносить набранный текст. Открытый список типов
      // сюда не доходит — его клик забирает собственная подложка
      onClick={() => { if (!editSection) onClose() }}
    >
      {/* Ширина по содержимому: обычная задача остаётся стандартной ширины, а
          широкая таблица раздвигает окно до края экрана вместо того, чтобы
          уезжать за него вместе со всем текстом. Шапка, блоки поручения и текст
          в расчёт не входят (w-0 min-w-full, .task-content), поэтому ширина
          обычного окна не зависит от названия и длины строк */}
      <div
        className="bg-zinc-900 border border-zinc-700 rounded-2xl w-fit min-w-[min(55.1875rem,92vw)] max-w-[92vw] max-h-[85vh] flex flex-col shadow-2xl overflow-hidden relative task-dialogue-host dispatch-dialogue-host"
        data-dialogue-covered={covered || undefined}
        onClick={(e) => e.stopPropagation()}
      >
        <div className={`flex w-0 min-w-full items-start gap-3 px-5 py-4 border-b ${style.modalHeader}`}>
          {/* Длинное название переносится по словам и не доходит до кнопок */}
          <div className="min-w-0 flex-1 max-w-[44rem]">
            {/* Рамка правки рисуется вплотную над строкой номера — на время
                правки уводим её на пару пикселей вверх. Это transform: в поток
                он не попадает, поэтому высота шапки не меняется */}
            <div className={`flex items-center gap-2 text-xs font-mono text-zinc-400
              transition-transform ${editing ? '-translate-y-0.5' : ''}`}>
              {/* Ушли по номеру блокера — должен быть путь обратно: иначе
                  переход в один конец, и открытую задачу приходится искать заново */}
              {onBack && (
                <button
                  onClick={onBack}
                  className="text-zinc-400 hover:text-zinc-200 transition"
                  title={backTo ? `Назад к ${backTo}` : 'Назад'}
                >
                  ←
                </button>
              )}
              {taskId}
              {/* Номер нужен отдельно от содержимого постоянно — им зовут
                  агента, его пишут в коммит. Кнопка тут же, ростом со шрифт
                  номера: выделять его мышью каждый раз незачем */}
              <CopyButton text={taskId} size="sm" className="-ml-1"
                          title="Скопировать номер задачи" />
            </div>
            {/* Эпик — над названием, а не в мета-строке: там он стоял наравне
                со статусом и датой, хотя это поле другого рода. Те описывают
                саму задачу, а эпик говорит, частью чего она является, — контекст
                по логике чтения идёт до заголовка. Без рамки и приглушённо:
                бейдж добавил бы веса, а спорить с названием эпик не должен */}
            {/* Задача без эпика показывает пунктирную кнопку — иначе назначить
                эпик было бы нечем: поле есть только в форме создания */}
            {task?.meta && !epicForm && (
              <div className="mb-0.5 flex max-w-full items-baseline gap-1.5 text-xs">
                {task.meta.epic && task.meta.epic !== '~' ? (
                  <>
                    <button
                      type="button"
                      onClick={() => onOpenEpic?.(task.meta.epic)}
                      className="flex min-w-0 items-baseline gap-1.5 text-zinc-400
                        transition hover:text-zinc-300"
                      title={`Задачи эпика ${task.meta.epic}`}>
                      <span className="font-mono">{task.meta.epic}</span>
                      {task.epic_name && <span className="truncate">{task.epic_name}</span>}
                    </button>
                    <button
                      type="button"
                      onClick={openEpicForm}
                      className="shrink-0 text-zinc-500 transition hover:text-zinc-300"
                      title="Изменить эпик"
                    >✎</button>
                  </>
                ) : (
                  <button
                    type="button"
                    onClick={openEpicForm}
                    className="text-zinc-500 transition hover:text-zinc-400"
                    title="Назначить эпик"
                  >+ эпик</button>
                )}
              </div>
            )}
            {epicForm && (
              <div className="mb-1 space-y-1">
                <div className="flex items-center gap-2">
                  <EpicField
                    value={epicText}
                    name={epicName}
                    onChange={(text, key) => { setEpicText(text); setEpicKey(key) }}
                    onNameChange={setEpicName}
                    placeholder="Эпик — Jira-ключ"
                    autoFocus
                  />
                  <button
                    onClick={() => saveEpic()}
                    disabled={epicSaving}
                    className="shrink-0 w-6 h-6 flex items-center justify-center text-base
                      text-zinc-400 hover:text-emerald-400 disabled:opacity-40"
                    title="Сохранить"
                  >✓</button>
                  <button
                    onClick={() => setEpicForm(false)}
                    className="shrink-0 w-6 h-6 flex items-center justify-center text-base
                      text-zinc-400 hover:text-rose-400"
                    title="Отменить (Esc)"
                  >✕</button>
                </div>
                {task?.meta?.epic && task.meta.epic !== '~' && (
                  <button
                    onClick={() => saveEpic('')}
                    disabled={epicSaving}
                    className="text-[11px] text-zinc-400 transition hover:text-zinc-300
                      disabled:opacity-40">
                    снять эпик
                  </button>
                )}
              </div>
            )}
            {/* Кнопки лежат на нулевой ширине сразу за последним символом, а
                место под них справа держит распорка — в поток они не попадают
                ни в одном из режимов, поэтому текст переносится одинаково */}
            <div className="group flex items-start gap-2">
              <div className="min-w-0 flex-1">
                <div className="relative w-fit max-w-full">
                  {editing ? (
                    <>
                      {/* Двойник в потоке задаёт коробке размер, поле лежит
                          поверх него — оба переносят текст одинаково. Кнопки
                          едут внутри двойника: он и знает, где кончился текст */}
                      <span className={`${TITLE_TEXT} block whitespace-pre-wrap invisible`}>
                        {/* хвостовой zero-width: пустое поле не должно схлопываться в ноль */}
                        <span aria-hidden="true">{editTitle + '\u200b'}</span>
                        <TitleActions>
                          <button
                            onClick={saveTitle}
                            disabled={saving}
                            className="w-6 h-6 flex items-center justify-center text-base text-zinc-400 hover:text-emerald-400"
                            title="Сохранить (Enter)"
                          >✓</button>
                          <button
                            onClick={cancelEdit}
                            className="w-6 h-6 flex items-center justify-center text-base text-zinc-400 hover:text-rose-400"
                            title="Отменить (Esc)"
                          >✕</button>
                        </TitleActions>
                      </span>
                      <textarea
                        className={`${TITLE_TEXT} absolute inset-0 p-0 border-0 bg-transparent resize-none overflow-hidden
                          rounded-sm outline outline-1 outline-offset-2 outline-zinc-500 focus:outline-zinc-400`}
                        value={editTitle}
                        // Название — одна строка: перенос из вставки схлопываем,
                        // иначе он разорвёт и frontmatter, и строку доски
                        onChange={(e) => setEditTitle(e.target.value.replace(/\s*\n\s*/g, ' '))}
                        onFocus={(e) => e.target.setSelectionRange(e.target.value.length, e.target.value.length)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); if (!saving) saveTitle() }
                          // Esc гасим здесь: иначе слушатель окна закроет всю модалку
                          if (e.key === 'Escape') { e.stopPropagation(); cancelEdit() }
                        }}
                        autoFocus
                      />
                    </>
                  ) : (
                    <div className={`${TITLE_TEXT} cursor-text`} onClick={startEdit}>
                      {task?.meta?.title ? highlight(task.meta.title, query) : '…'}
                      {task?.meta && (
                        <TitleActions>
                          <button
                            onClick={startEdit}
                            className="w-6 h-6 flex items-center justify-center text-base text-zinc-500 hover:text-zinc-300
                              opacity-0 group-hover:opacity-100 focus:opacity-100 transition-opacity"
                            title="Изменить название"
                          >✎</button>
                        </TitleActions>
                      )}
                    </div>
                  )}
                </div>
              </div>
              {/* распорка: кнопкам за концом длинной строки нужно место, иначе
                  они налезут на кнопку копирования */}
              <div className="shrink-0 w-14" aria-hidden="true" />
            </div>
            {task?.meta && (
              <div className="text-xs text-zinc-400 mt-1 flex items-center gap-2 flex-wrap">
                {/* На превью тип — кружок с буквой (места там на один знак),
                    здесь он подписан полностью: окно и открывают, чтобы понять,
                    что это за задача. Клик по метке меняет тип: список тут же,
                    цветными метками — выбирают глазами, а не по названию.
                    Задача без типа показывает пустую метку, иначе поставить его
                    было бы нечем */}
                <span className="relative" onKeyDown={typeKeys.onKeyDown}>
                  <button
                    type="button"
                    onClick={() => setTypePicker((v) => !v)}
                    disabled={typeSaving}
                    title="Сменить тип задачи"
                    className={`px-1.5 py-px rounded border text-[10px] transition
                      hover:brightness-125 disabled:opacity-60
                      ${taskType(task.meta.type)?.badge
                        || 'border-dashed border-zinc-700 text-zinc-400'}`}>
                    {taskType(task.meta.type)?.label || 'без типа'}
                  </button>
                  {typePicker && (
                    <>
                    {/* Подложка на весь экран: любой клик мимо списка гасится
                        здесь и дальше не идёт — ни к фону модалки, ни к тексту
                        задачи. Она же закрывает список повторным кликом по метке */}
                    <span className="fixed inset-0 z-40"
                          onClick={(e) => { e.stopPropagation(); setTypePicker(false) }} />
                    <span className="absolute left-0 top-full mt-1 z-50 flex flex-col gap-1
                      rounded-lg border border-zinc-700 bg-zinc-900 p-1.5 shadow-xl">
                      {Object.entries(TASK_TYPES).map(([key, meta], i) => (
                        <button
                          key={key}
                          type="button"
                          onClick={() => pickType(key)}
                          onMouseEnter={() => typeKeys.setActive(i)}
                          className={`px-1.5 py-px rounded border text-[10px] text-left
                            whitespace-nowrap transition ${meta.badge}
                            ${i === typeKeys.active ? 'brightness-125' : ''}
                            ${key === task.meta.type ? 'ring-1 ring-zinc-500' : ''}`}>
                          {meta.label}
                        </button>
                      ))}
                    </span>
                    </>
                  )}
                </span>
                {/* Размер задачи: та же метка-кнопка, что у типа. Оценка есть
                    не у каждой задачи, поэтому у пустой метка пунктирная —
                    ею же оценку и ставят */}
                <span className="relative" onKeyDown={sizeKeys.onKeyDown}>
                  <button
                    type="button"
                    onClick={() => setSizePicker((v) => !v)}
                    disabled={sizeSaving}
                    title="Оценить объём задачи"
                    className={`px-1.5 py-px rounded border text-[10px] transition
                      hover:brightness-125 disabled:opacity-60
                      ${taskSize(task.meta.size)?.badge
                        || 'border-dashed border-zinc-700 text-zinc-400'}`}>
                    {taskSize(task.meta.size)?.label || 'без размера'}
                  </button>
                  {sizePicker && (
                    <>
                    <span className="fixed inset-0 z-40"
                          onClick={(e) => { e.stopPropagation(); setSizePicker(false) }} />
                    <span className="absolute left-0 top-full mt-1 z-50 flex flex-col gap-1
                      rounded-lg border border-zinc-700 bg-zinc-900 p-1.5 shadow-xl">
                      {Object.entries(TASK_SIZES).map(([key, meta], i) => (
                        <button
                          key={key}
                          type="button"
                          onClick={() => pickSize(key)}
                          onMouseEnter={() => sizeKeys.setActive(i)}
                          className={`px-1.5 py-px rounded border text-[10px] text-left
                            whitespace-nowrap transition ${meta.badge}
                            ${i === sizeKeys.active ? 'brightness-125' : ''}
                            ${key === taskSize(task.meta.size)?.label
                              ? 'ring-1 ring-zinc-500' : ''}`}>
                          {meta.label} — {meta.hint}
                        </button>
                      ))}
                      {/* Снять оценку: поставленная наугад хуже отсутствующей */}
                      {taskSize(task.meta.size) && (
                        <button
                          type="button"
                          onClick={() => pickSize('')}
                          onMouseEnter={() => sizeKeys.setActive(sizeOptions.length - 1)}
                          className={`px-1.5 py-px rounded border border-dashed border-zinc-700
                            text-[10px] text-left whitespace-nowrap transition
                            ${sizeKeys.active === sizeOptions.length - 1
                              ? 'text-zinc-300' : 'text-zinc-400'}`}>
                          снять оценку
                        </button>
                      )}
                    </span>
                    </>
                  )}
                </span>
                {/* Срок: та же метка-кнопка, что у типа и размера. Срока нет
                    у большинства задач, поэтому у пустой метка пунктирная —
                    ею же срок и ставят */}
                <span className="relative">
                  <button
                    type="button"
                    onClick={() => setDuePicker((v) => !v)}
                    disabled={dueSaving}
                    title="Срок задачи"
                    className={`px-1.5 py-px rounded border text-[10px] transition
                      hover:brightness-125 disabled:opacity-60
                      ${dueValue
                        ? 'border-zinc-600 text-zinc-300'
                        : 'border-dashed border-zinc-700 text-zinc-400'}`}>
                    {dueValue ? `до ${dueValue}` : 'без срока'}
                  </button>
                  {duePicker && (
                    <>
                    <span className="fixed inset-0 z-40"
                          onClick={(e) => { e.stopPropagation(); setDuePicker(false) }} />
                    <span className="absolute left-0 top-full mt-1 z-50 flex items-center gap-1
                      rounded-lg border border-zinc-700 bg-zinc-900 p-1.5 shadow-xl">
                      <input
                        type="date"
                        defaultValue={dueValue}
                        autoFocus
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') saveDue(e.currentTarget.value)
                          if (e.key === 'Escape') setDuePicker(false)
                        }}
                        onBlur={(e) => saveDue(e.currentTarget.value)}
                        className="bg-zinc-800 border border-zinc-700 rounded px-1.5 py-px
                          text-[11px] text-zinc-200" />
                      {/* Снять срок: задача без срока — норма, и способ
                          передумать обязан быть */}
                      {dueValue && (
                        <button
                          type="button"
                          onMouseDown={(e) => e.preventDefault()}
                          onClick={() => saveDue('')}
                          className="px-1.5 py-px rounded border border-dashed border-zinc-700
                            text-[10px] text-zinc-400 hover:text-zinc-300 whitespace-nowrap">
                          снять срок
                        </button>
                      )}
                    </span>
                    </>
                  )}
                </span>
                {/* Исполнитель: показываем там, где этап его спрашивает, и там,
                    где имя уже стоит, — иначе назначение, пережившее перенос
                    карточки, исчезло бы из виду, оставшись в файле */}
                {(task.can_assign
                  || (task.meta.assignee && task.meta.assignee !== '~')) && (
                  <AssigneeField
                    value={task.meta.assignee === '~' ? '' : (task.meta.assignee || '')}
                    busy={assigneeSaving}
                    onPick={pickAssignee}
                    onOpen={onOpenSlice ? (name) => onOpenSlice('assignee', name) : undefined}
                  />
                )}
                {/* Статус — в цвет заголовка своей колонки на доске (ключ `header`):
                    шрифт и размер мета-строки прежние, отличается только цвет */}
                <span>
                статус: <span className={style.header}>{task.meta.status || '—'}</span> · создана: {task.meta.created || '—'}
                {/* Автор — рядом с датой создания: оба отвечают на вопрос
                    происхождения задачи. У заведённых до появления поля его
                    нет — тогда молчим, а не показываем прочерк на пустом месте.
                    Имя кликабельно: открывает все задачи этого автора */}
                {task.meta.author && task.meta.author !== '~' && (
                  <> · автор: <button
                    type="button"
                    onClick={() => onOpenSlice?.('author', task.meta.author)}
                    className="text-zinc-300 transition hover:text-zinc-100 hover:underline"
                    title={`Задачи автора ${task.meta.author}`}
                  >{task.meta.author}</button></>
                )}
                </span>
              </div>
            )}
            {titleError && <div className="text-xs text-rose-400 mt-1">{titleError}</div>}

            {/* Причина отмены: спрашивается один раз при переводе и остаётся
                в файле навсегда — из съезда не возвращаются */}
            {task?.meta?.cancel_reason && task.meta.cancel_reason !== '~' && (
              <div className="text-xs text-zinc-400 mt-1">
                отменена: <span className="text-zinc-400">{task.meta.cancel_reason}</span>
              </div>
            )}

            {/* Простой: почему задача стоит и как это снять. Блокировка живёт
                двумя концами, но правится одним вызовом — см. backend/stall.py */}
            {task && (
              <div className="mt-2 space-y-1">
                {stall?.blocked_by_tasks?.map((b) => (
                  <div key={b.id} className="flex items-center gap-2 text-xs">
                    {/* Связь с готовым блокером остаётся видна и после разблокировки. */}
                    <span className={`shrink-0 ${b.resolved || stall?.stale
                      ? 'text-zinc-400 grayscale opacity-80' : 'text-rose-400/90'}`}>
                      {b.ready ? 'связь' : '⛔ ждёт'}
                    </span>
                    {/* Номер блокера — в цвет маркера на превью: на доске и в
                        карточке это одно и то же, разный цвет читался бы как
                        разные вещи. Блокировка красная, пауза жёлтая — иначе
                        два разных состояния сливаются в одно пятно */}
                    <button
                      onClick={() => onOpenTask?.(b.id)}
                      className={`font-mono shrink-0 ${b.resolved
                        ? 'text-zinc-400 hover:text-zinc-200'
                        : 'text-rose-400/90 hover:text-rose-300'}`}
                      title="Открыть блокирующую задачу"
                    >
                      {b.id}
                    </button>
                    {b.found ? (
                      <span className="text-zinc-400 truncate">
                        {b.title}
                        {b.status && <> · {statusLabel(b.status)}</>}
                      </span>
                    ) : (
                      <span className="text-rose-400/80 shrink-0">задача не найдена</span>
                    )}
                    {/* Подпись вне обрезки длинного заголовка блокера. */}
                    {(b.resolved || stall?.stale) && (
                      <span className="shrink-0 text-emerald-400/80">
                        {b.ready ? '— сейчас не блокирует' : '— можно снимать'}
                      </span>
                    )}
                    <button
                      onClick={() => dropBlocker(b.id)}
                      disabled={stallBusy}
                      className="ml-1 text-zinc-500 hover:text-zinc-300 shrink-0 disabled:opacity-40"
                      title="Снять блокировку"
                    >
                      ✕
                    </button>
                  </div>
                ))}

                {stall?.paused && (
                  <div className="flex items-center gap-2 text-xs">
                    <span className={`shrink-0 ${stall.stale
                      ? 'text-zinc-400 grayscale opacity-80' : 'text-amber-300/80'}`}>
                      ⏸ пауза
                    </span>
                    <span className="text-zinc-400 truncate" title={stall.paused}>
                      {stall.paused}
                    </span>
                    {stall.stale && (
                      <span className="shrink-0 text-emerald-400/80">— можно снимать</span>
                    )}
                    <button
                      onClick={() => patchStall({ paused: '' })}
                      disabled={stallBusy}
                      className="text-zinc-500 hover:text-zinc-300 shrink-0 disabled:opacity-40"
                      title="Снять паузу"
                    >
                      ✕
                    </button>
                  </div>
                )}

                {/* Долг этапа: что задача прошла, не закрыв. Считается по её
                    положению и требованиям проекта, поэтому во frontmatter его
                    нет — там лежат только факты (`confirmed`, `waived`).
                    Гасит его агент: --confirm либо --waive с причиной */}
                {task?.debt?.length > 0 && (
                  <div className="flex items-start gap-2 text-xs">
                    <span className="shrink-0 text-amber-300/80">⚠ долг</span>
                    <span className="text-zinc-400 min-w-0">
                      {task.debt.map((d) => d.text).join('; ')}
                    </span>
                  </div>
                )}

                {/* Списанные требования: причина каждого — строкой в комментариях */}
                {task?.waived?.length > 0 && (
                  <div className="flex items-start gap-2 text-xs">
                    <span className="shrink-0 text-rose-400/80">⚠ списано</span>
                    <span className="text-zinc-400 min-w-0">
                      {task.waived.map((w) => w.text).join('; ')}
                    </span>
                  </div>
                )}

                {task?.old_marks?.map((id) => (
                  <div key={id} className="text-xs text-zinc-400 break-words">
                    Требования {id} больше нет в маршруте. Старая отметка ничему не мешает, снять её может агент.
                  </div>
                ))}

                {/* Кого держит эта задача — справочно: снимают блокировку с той
                    стороны, где она объявлена. Номер открывается кликом так же,
                    как у блокера: зависимость читают с обоих концов, и ходить по
                    ней в одну сторону — половина связи. Заголовок держим в
                    подсказке, а не в строке: список тут бывает длинным, и
                    справочная строка не должна спорить с причиной простоя */}
                {stall?.blocks_tasks?.length > 0 && (
                  <div className="text-xs text-zinc-500">
                    держит:{' '}
                    {stall.blocks_tasks.map((b, i) => (
                      <Fragment key={b.id}>
                        {i > 0 && ', '}
                        {b.found ? (
                          <button
                            onClick={() => onOpenTask?.(b.id)}
                            className="font-mono text-zinc-400 hover:text-zinc-300"
                            title={`Открыть: ${b.title}`}
                          >
                            {b.id}
                          </button>
                        ) : (
                          /* Подписи «задача не найдена» в этой строке нет — значит
                             битую ссылку от рабочей не отличить, пока по ней не
                             кликнули. Поэтому ссылкой она и не притворяется */
                          <span className="font-mono" title="Задача не найдена">{b.id}</span>
                        )}
                      </Fragment>
                    ))}
                  </div>
                )}

                {stallForm === 'pause' && (
                  <ReasonPrompt
                    label="Пауза:"
                    placeholder="ждём ответ контрагента"
                    value={stall?.paused || ''}
                    busy={stallBusy}
                    buttonClassName={STALL_BUTTON}
                    onSubmit={(reason) => patchStall({ paused: reason })}
                    onCancel={() => setStallForm(null)}
                  />
                )}

                {/* Форма блокировки повторяет форму паузы: подпись, поле той же
                    высоты, кнопка, отмена. Разная конструкция у двух соседних
                    полей читается как разный смысл, хотя действие одно */}
                {/* Место под подпись об ошибке держим всегда, пока форма открыта:
                    сама подпись лежит вне потока и иначе наезжает на границу шапки */}
                {stallForm === 'block' && (
                  <div className="flex items-center gap-2 pb-4">
                    <span className="text-xs text-zinc-400 shrink-0">Ждёт:</span>
                    {/* Кандидатов считает бэкенд: без завершённых, отменённых
                        и тех, кто сам ждёт эту задачу (иначе цикл) */}
                    <TaskPicker
                      className="flex-1 min-w-0"
                      inputClassName={INLINE_FIELD}
                      value={blockId}
                      onChange={(v, found) => { setBlockId(v); setBlockTask(found) }}
                      onEnter={addBlocker}
                      onEscape={() => { setStallForm(null); setBlockId(''); setBlockTask(null) }}
                      blockerFor={taskId}
                      placeholder="TASK-NNN"
                      autoFocus
                    />
                    <button
                      onClick={addBlocker}
                      disabled={stallBusy || !blockTask}
                      className={STALL_BUTTON}
                    >
                      Заблокировать
                    </button>
                    <button
                      onClick={() => { setStallForm(null); setBlockId(''); setBlockTask(null) }}
                      className="shrink-0 px-1.5 py-1 text-xs text-zinc-400 hover:text-zinc-200 transition"
                      title="Отменить (Esc)"
                    >
                      ✕
                    </button>
                  </div>
                )}

                {/* В терминальном статусе простой не ставится вовсе — кнопок
                    просто нет: подпись про недоступное действие только шумит */}
                {!stallForm && stall?.can_set && (
                  <div className="flex items-center gap-3 text-[11px] text-zinc-400">
                    <button className="hover:text-zinc-300 transition"
                            onClick={() => setStallForm('block')}>
                      + блокировка
                    </button>
                    <button className="hover:text-zinc-300 transition"
                            onClick={() => setStallForm('pause')}>
                      {stall?.paused ? 'изменить паузу' : '+ пауза'}
                    </button>
                  </div>
                )}

                {stallError && <div className="text-xs text-rose-400">{stallError}</div>}
              </div>
            )}
          </div>
          {/* Копия задачи — рядом с копированием содержимого: оба про «взять
              это ещё раз», и оба нужны из открытой задачи, где текст перед
              глазами. Соседняя кнопка кладёт текст в буфер, эта заводит работу */}
          {task && onCopy && (
            <button
              onClick={() => onCopy(taskId)}
              className="ml-auto inline-flex items-center justify-center w-5 h-5 shrink-0 rounded transition
                text-zinc-400 hover:text-zinc-300 hover:bg-zinc-700/60"
              title="Создать копию задачи"
            >
              <svg viewBox="0 0 16 16" className="w-3.5 h-3.5" fill="none"
                   stroke="currentColor" strokeWidth="1.5">
                <rect x="2.5" y="2.5" width="8" height="9" rx="1.5" />
                <path d="M12.5 8v6M9.5 11h6" />
              </svg>
            </button>
          )}
          {task && (
            <button
              onClick={revealFile}
              className={`${onCopy ? '' : 'ml-auto'} inline-flex items-center justify-center w-5 h-5 shrink-0 rounded transition
                text-zinc-400 hover:text-zinc-300 hover:bg-zinc-700/60`}
              title="Показать файл в папке"
            >
              <svg viewBox="0 0 16 16" className="w-3.5 h-3.5" fill="none"
                   stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round">
                <path d="M1.5 4.5v8a1 1 0 0 0 1 1h11a1 1 0 0 0 1-1v-6.5a1 1 0 0 0-1-1H7.5L6 3.5H2.5a1 1 0 0 0-1 1z" />
              </svg>
            </button>
          )}
          {task && (
            <CopyButton
              text={taskCopyText(task, taskId)}
              title="Копировать содержимое задачи"
            />
          )}
          <button
            onClick={onClose}
            className={`${task ? '' : 'ml-auto'} text-zinc-400 hover:text-zinc-200 text-xl leading-none px-2`}
            title="Закрыть (Esc)"
          >
            ×
          </button>
        </div>

        <div className="w-0 min-w-full shrink-0">
          <BrainstormActivity key={`${project}:${taskId}`} taskId={taskId} project={project}
                              result={brainstormResult} onOpenLog={onOpenLog} />
        </div>
        <div className="task-content min-h-0 overflow-y-auto px-5 py-4 text-sm">
          <div key={`${project}:${taskId}`}
               className="mb-4 grid w-0 min-w-full grid-cols-1 gap-3 empty:hidden">
            <DispatchStatus run={task?.dispatch} showPath={!task?.workspace || Boolean(reviewWorkspace)}
              reviewWorkspace={reviewWorkspace} taskId={taskId} title={task?.meta?.title} project={project} />
            {task?.workspace && !reviewWorkspace && (
              <WorkspaceStatus workspace={task.workspace} showSession={showWorkspaceSession} />
            )}
          </div>
          <div className={`md-body ${style.mdTint}`}>
            {error && <div className="text-rose-400">{error}</div>}
            {revealError && <div className="text-xs text-rose-400 mb-2">{revealError}</div>}
            {!task && !error && <div className="text-zinc-400">Загрузка…</div>}
            {task && blocks.map((block, i) => (
              <div key={i} className="md-block group relative">
                {block.type === 'section' && editSection === block.key ? (
                  <>
                    <SectionHeading heading={block.heading} />
                    {/* Поле той же ширины, что и текст: раздвигать под правку
                        окно незачем, вырастает только высота */}
                    <MarkdownEditor
                      value={sectionText}
                      onChange={setSectionText}
                      onSave={saveSection}
                      onCancel={cancelSection}
                      saving={sectionSaving}
                      error={sectionError}
                      preview={sectionPreview}
                      onPreviewChange={setSectionPreview}
                      onOpenLog={onOpenLog}
                      minRows={10}
                    />
                  </>
                ) : (
                  <>
                    {/* Карандаш стоит вплотную за словом заголовка — как у названия
                        задачи. Клик по самому тексту правку не открывает: описание
                        читают и копируют кусками, перехваченный клик мешал бы */}
                    {block.type === 'section' && (
                      <SectionHeading heading={block.heading} query={query}>
                        {!editSection && (
                          <TitleActions>
                            <button
                              onClick={() => startSection(block)}
                              className="w-6 h-6 flex items-center justify-center text-base text-zinc-500
                                hover:text-zinc-300 opacity-0 group-hover:opacity-100 focus:opacity-100
                                transition-opacity"
                              title="Изменить текст"
                            >✎</button>
                          </TitleActions>
                        )}
                      </SectionHeading>
                    )}
                    <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={rehypePlugins}
                                   components={markdownComponents}>
                      {block.text}
                    </ReactMarkdown>
                  </>
                )}
              </div>
            ))}

            {/* Комментарий человека — в конец хронологии, а не правкой секции:
                строку собирает бэкенд, и время в ней системное. Форма внизу тела,
                под самой секцией «Комментарии», где её и ищут */}
            {task && (
              <div className="mt-4 border-t border-zinc-800 pt-3">
                {commentForm ? (
                  <ReasonPrompt
                    label="Комментарий:"
                    placeholder="проверил локально, замечаний нет"
                    submitLabel="Добавить"
                    busy={commentBusy}
                    onSubmit={addComment}
                    onCancel={() => { setCommentForm(false); setCommentError(null) }}
                  />
                ) : (
                  <button
                    onClick={() => setCommentForm(true)}
                    className="text-[11px] text-zinc-400 transition hover:text-zinc-300">
                    + комментарий
                  </button>
                )}
                {commentError && (
                  <div className="mt-1 text-xs text-rose-400">{commentError}</div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
