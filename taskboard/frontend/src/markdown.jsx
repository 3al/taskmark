// Плагины и переопределения рендера markdown для файлов задач и справки.

import { statusStyleByLabel } from './statuses'
import { moment } from './when'

function MarkdownLink({ node, href, children, ...props }) {
  const external = /^(?:https?:)?\/\//i.test(href || '')
  return <a {...props} href={href}
    target={external ? '_blank' : props.target}
    rel={external ? 'noopener noreferrer' : props.rel}>{children}</a>
}

// Широкий блок должен ехать сам, а не тащить за собой текст: обёртка просит
// ширину по содержимому (окно под неё растёт), а упёршись в свой предел —
// прокручивается. Объект общий и неизменяемый: новый на каждый рендер
// заставлял react-markdown пересобирать всё дерево заново
export const mdComponents = {
  a: MarkdownLink,
  table: ({ node, ...props }) => (
    <div className="md-scroll-x"><table {...props} /></div>
  ),
}

// Задача ссылается относительно tasks/, лог — относительно tasks/logs/.
// Только имена файлов одного уровня: внешние адреса и пути за пределы
// каталога остаются обычными ссылками, а не запросами к API логов.
function linkedLog(href, relative) {
  if (!href || /[:?#\\]/.test(href)) return null
  let path
  try { path = decodeURIComponent(href) } catch { return null }
  if (/[:?#\\\x00-\x1f]/.test(path)) return null
  const explicit = path.match(/^(?:\.\/|\/)?(?:tasks\/)?logs\/([^/]+)$/)
  const sibling = relative && path.match(/^(?:\.\/)?([^/]+)$/)
  const name = (explicit || sibling)?.[1]
  return name && name !== '.' && name !== '..' ? name : null
}

export function logMarkdownComponents(onOpenLog, relative = false) {
  if (!onOpenLog) return mdComponents
  return {
    ...mdComponents,
    a: ({ node, href, children, ...props }) => {
      const name = linkedLog(href, relative)
      return <MarkdownLink {...props} href={href} onClick={name ? (event) => {
        event.preventDefault()
        onOpenLog(name)
      } : undefined}>{children}</MarkdownLink>
    },
  }
}

// Строка комментария: «**2026-07-28 21:05** · Claude Opus 5 · суть». Шаблон узкий
// (жирная дата со временем в начале пункта), поэтому обычные списки описаний
// под него не попадают и остаются как есть.
const NOTE_DATE = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/
// Хвост метки: « · Подпись · » до начала сути
const NOTE_AUTHOR = /^\s*·\s*([^·]+?)\s*·\s*/
// Роль и режим дописывает set_status.py: у комментария в скобках, у перехода и
// чужого решения — через запятую внутри скобок. В старых записях режим
// бывает и в имени модели, поэтому метки снимаются с конца, пока они есть
const NOTE_LABELS = '(?:(?:ведущий|исполнитель)(?:, автономный режим (?:включён|выключен))?'
  + '|автономный режим (?:включён|выключен))'
const NOTE_LABELS_TAIL = new RegExp(`(?:,\\s*${NOTE_LABELS}|\\s*\\(${NOTE_LABELS}\\))$`)
const NOTE_DECISION = /^решение (пользователя|ведущего)(?: \(записал (.+)\))?$/
// Кем подписано действие по задаче — источником, а не моделью. Зеркало
// TRANSITION_RE в backend/notes.py: там же сказано, почему одной стрелки для
// опознания перехода мало и почему содержимое скобок не разбирается (имя модели
// задаёт человек, и скобки внутри него законны)
const MOVE_SOURCE = /^(доска|скрипт(?: вручную)?)(?: \(([^·]+)\))?$/
const MOVE_TEXT = /^([^·→,«»]+) → ([^·→,«»]+)$/
const ROLE_CLASS = { ведущий: 'role-lead', исполнитель: 'role-executor' }
const BLOCK_TAG = /^(?:p|ul|ol|pre|blockquote|table|div|hr|h[1-6])$/

function textOf(node) {
  if (node.type === 'text') return node.value
  return (node.children || []).map(textOf).join('')
}

const element = (tagName, className, children, properties = {}) => ({
  type: 'element', tagName, properties: { ...properties, className },
  children: children.map((child) => (typeof child === 'string' ? { type: 'text', value: child } : child)),
})

function splitLabels(text) {
  let [name, role, mode] = [text, null, null]
  for (let m; (m = NOTE_LABELS_TAIL.exec(name)); name = name.slice(0, m.index)) {
    role ||= /ведущий|исполнитель/.exec(m[0])?.[0]
    mode ||= /включён|выключен/.exec(m[0])?.[0]
  }
  return { name, role, mode }
}

// Подпись → что показать: имя с цветом роли, приглушённое уточнение и режим
// проекта на момент записи. Чего в подписи нет, то остаётся неизвестным
function readSignature(signature) {
  const decision = NOTE_DECISION.exec(signature)
  if (decision) {
    const { name, role, mode } = splitLabels(decision[2] || '')
    const writer = role || name
    return { label: `решение ${decision[1]}`, detail: writer && `записал ${writer}`,
             color: decision[1] === 'ведущего' ? 'role-lead' : 'role-user', mode }
  }
  const source = MOVE_SOURCE.exec(signature)
  if (source) {
    const { mode } = splitLabels(source[2] || '')
    return { label: source[1], color: 'role-system', mode, source: source[1] }
  }
  const { name, role, mode } = splitLabels(signature)
  return role ? { label: role, detail: name, color: ROLE_CLASS[role], mode }
    : { label: name, color: 'role-unknown', mode }
}

// Перевод статуса — событие, а не мысль агента: статусы красятся цветом своих колонок
function moveChips(text) {
  const m = MOVE_TEXT.exec(text.trim())
  if (!m) return null
  const chip = (label) => {
    const style = statusStyleByLabel(label)
    return element('span', style ? ['status-chip', style.header] : ['status-chip'], [label])
  }
  return [chip(m[1]), ' → ', chip(m[2])]
}

function readNote(li) {
  if (li.type !== 'element' || li.tagName !== 'li') return null
  // В «просторном» списке содержимое обёрнуто в <p>
  const loose = li.children?.[0]?.tagName === 'p'
  const [head, ...rest] = (loose ? li.children[0] : li).children || []
  if (head?.tagName !== 'strong') return null
  const date = textOf(head).trim()
  if (!NOTE_DATE.test(date)) return null

  let signature = ''
  if (rest[0]?.type === 'text') {
    const m = NOTE_AUTHOR.exec(rest[0].value)
    signature = m?.[1] || ''
    rest[0] = { ...rest[0], value: rest[0].value.slice(m ? m[0].length : 0).replace(/^\s*·\s*/, '') }
  }
  const block = loose ? -1 : rest.findIndex((node) => BLOCK_TAG.test(node.tagName))
  const text = block < 0 ? rest : rest.slice(0, block)
  return { date, signature, text, tail: loose ? li.children.slice(1) : block < 0 ? [] : rest.slice(block) }
}

// Комментарии карточки: над текстом время, автор цветом своей роли и модель, день
// и смена автономного режима — разделителями. Полная подпись остаётся в подсказке,
// файл задачи не меняется.
export function rehypeNotes() {
  return (tree) => {
    let day = null
    let mode = null

    const row = (note) => {
      const { label, detail, color, source, mode: noted } = readSignature(note.signature)
      const at = moment(note.date.replace(' ', 'T'))
      const rows = []
      if (at && at.day !== day) {
        day = at.day
        rows.push(element('li', ['day-divider'], [day]))
      }
      // Где режим неизвестен, смены не видно: сравниваем с последним известным
      if (noted && mode && noted !== mode) {
        rows.push(element('li', ['mode-divider'], [`автономный режим ${noted}`]))
      }
      mode = noted || mode

      const chips = source && note.text.every((node) => node.type === 'text')
        ? moveChips(note.text.map(textOf).join('')) : null
      const head = [element('time', ['entry-time'], [at ? at.time : note.date], at ? { dateTime: at.iso, title: at.full } : {})]
      if (label) head.push(element('span', ['role-name'], [label]))
      if (detail) head.push(element('span', ['note-detail'], [detail]))
      const oneLine = chips || source?.startsWith('скрипт')
      rows.push(element('li', ['note', color, ...(oneLine ? ['note-line'] : [])], [
        element('div', ['note-head'], head, { title: note.signature || undefined }),
        element('p', [], chips || note.text),
        ...note.tail,
      ]))
      return rows
    }

    const visit = (node) => {
      for (const child of node.children || []) {
        if (child.type !== 'element' || child.tagName === 'li') continue
        // Смена режима считается внутри своей секции
        if (child.tagName === 'h2') mode = null
        const notes = child.tagName === 'ul' ? child.children.map(readNote) : []
        if (notes.some(Boolean)) {
          // Дата закрепляется в пределах своего списка, поэтому у каждого она своя
          day = null
          child.properties = { ...child.properties, className: ['notes'] }
          child.children = child.children.flatMap((item, i) => (notes[i] ? row(notes[i]) : [item]))
        } else {
          visit(child)
        }
      }
    }
    visit(tree)
  }
}

// Сценарий КОГДА/ТОГДА — «#### Сценарий: …» и его список (формат скилла
// scenarios). Среди остальных критериев он теряется, поэтому при рендере
// заголовок со списком уезжают в один блок, а ключевые слова строк получают
// свой класс. Файл задачи не меняется — только отображение.
const SCENARIO_HEAD = /^Сценарий(:|\s|$)/
const TRACE_HEAD = /^Трасса$/
const SCENARIO_KW = /^(КОГДА|ТОГДА|И)$/
const CHECK_LINE = /^Проверка:/
const HEADING = /^h[1-6]$/

const isBlank = (node) => node.type === 'text' && !node.value.trim()

// Строки сценария: ведущее **КОГДА/И/ТОГДА** — ключевое слово, *Проверка: …* —
// служебная строка способа проверки
function markScenarioList(list) {
  for (const li of list.children || []) {
    if (li.type !== 'element' || li.tagName !== 'li') continue
    const host = li.children?.[0]?.tagName === 'p' ? li.children[0] : li
    const head = (host.children || []).find((c) => !isBlank(c))
    if (head?.type !== 'element') continue
    if (head.tagName === 'strong' && SCENARIO_KW.test(textOf(head).trim())) {
      head.properties = { ...head.properties, className: ['scenario-kw'] }
    } else if (head.tagName === 'em' && CHECK_LINE.test(textOf(head).trim())) {
      li.properties = { ...li.properties, className: ['scenario-check'] }
    }
  }
}

// Сценарий забирает только свои списки: абзац после него — уже общий текст
// критериев. Трасса тянется до следующего заголовка: у неё бывает вводный абзац
export function rehypeScenarios() {
  return (tree) => {
    const out = []
    const nodes = tree.children || []
    for (let i = 0; i < nodes.length; i++) {
      const node = nodes[i]
      const title = node.type === 'element' && node.tagName === 'h4' ? textOf(node).trim() : ''
      const scenario = SCENARIO_HEAD.test(title)
      if (!scenario && !TRACE_HEAD.test(title)) { out.push(node); continue }

      const children = [node]
      let j = i + 1
      for (; j < nodes.length; j++) {
        const next = nodes[j]
        if (isBlank(next)) { children.push(next); continue }
        if (next.type !== 'element') break
        if (scenario ? !['ul', 'ol'].includes(next.tagName)
                     : HEADING.test(next.tagName) || next.tagName === 'hr') break
        if (scenario) markScenarioList(next)
        children.push(next)
      }
      out.push({ type: 'element', tagName: 'div',
                 properties: { className: [scenario ? 'md-scenario' : 'md-trace'] }, children })
      i = j - 1
    }
    tree.children = out
  }
}
