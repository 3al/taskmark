import { useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { api } from '../api'
import CopyButton from './CopyButton'
import QueueComposition from './QueueComposition'

export function shortId(id) {
  return id.length > 16 ? id.slice(0, 8) + '…' + id.slice(-4) : id
}

function Chat({ label, name, id }) {
  const hint = useId()
  const [popup, setPopup] = useState(null)
  function show(event) {
    const trigger = event.currentTarget
    const dialog = trigger.closest('dialog')
    const bounds = dialog.getBoundingClientRect()
    const rect = trigger.getBoundingClientRect()
    setPopup({ dialog, top: rect.bottom - bounds.top + 4 })
  }
  useLayoutEffect(() => {
    if (!popup) return
    const hide = () => setPopup(null)
    const escape = event => {
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        hide()
      }
    }
    const node = popup.dialog
    node.addEventListener('keydown', escape, true)
    node.addEventListener('scroll', hide, true)
    window.addEventListener('resize', hide)
    return () => {
      node.removeEventListener('keydown', escape, true)
      node.removeEventListener('scroll', hide, true)
      window.removeEventListener('resize', hide)
    }
  }, [popup])
  return <div className="transfer-chat">
    <span>{label}</span>
    <span className="transfer-address" tabIndex={0} aria-describedby={popup ? hint : undefined}
          onMouseEnter={show} onFocus={show} onBlur={() => setPopup(null)}
          onMouseLeave={() => setPopup(null)}>{name || shortId(id)}</span>
    {popup && createPortal(
      <code className="transfer-tooltip" id={hint} role="tooltip" style={{ top: popup.top }}>{id}</code>,
      popup.dialog)}
  </div>
}

// Незнакомый чат Claude Code по одному ID не проверить, поэтому управление он принимает сам
function TakeOver({ items }) {
  if (!items.length) return <p>Отметьте поручения и проходы, чтобы получить фразу для нового чата.</p>
  const phrase = 'Прими управление: ' + items.map(item => item.queue ? 'проход №' + item.queue : item.task).join(', ')
  return <>
    <p>Откройте новый чат Claude Code в папке проекта и вставьте фразу. Он покажет состав и дождётся вашего согласия.</p>
    <p className="transfer-phrase">
      <code>{phrase}</code>
      <CopyButton key={phrase} text={phrase} label="Скопировать фразу" title="Скопировать фразу для нового чата" />
    </p>
  </>
}

function taskLabel(task, titles) {
  const title = titles?.[task]
  return title && title !== task ? task + ' · ' + title : task
}

function Item({ item, titles, composition, checked, onChange, expanded, onExpand, executors }) {
  const title = item.queue ? 'Проход №' + item.queue : taskLabel(item.task, titles)
  return <div className="transfer-item">
    {onChange ? <label>
      <input type="checkbox" checked={checked} onChange={onChange} />
      {title}
    </label> : <strong>{title}</strong>}
    {item.queue && (composition?.id === item.queue
      ? <QueueComposition composition={composition} expanded={expanded} onExpand={onExpand} />
      : item.runs.map(run =>
        <div className="transfer-child" key={run.id}>{taskLabel(run.task, titles)}</div>))}
    {/* Кто продолжит работу. Для прохода с раскрытым составом задачу называем в строке */}
    {executors && item.runs?.map(run => run.executor &&
      <div className="transfer-child" key={'executor-' + run.id}>
        {item.queue ? run.task + ': ' + run.executor.text : run.executor.text}
      </div>)}
  </div>
}

export function TransferHistory({ project }) {
  const history = project.transfer?.history
  if (!history?.length) return null
  return <details className="transfer-history">
    <summary>История передач</summary>
    {history.map(entry => <div key={entry.id}>
      <strong>{new Date(entry.time).toLocaleString('ru-RU')}</strong>
      <div>{entry.previous.join(', ')} → {entry.target}</div>
      {entry.items.map(item => <Item key={item.key} item={item} />)}
    </div>)}
  </details>
}

export default function LeadTransfer({ group, onClose }) {
  const dialog = useRef(null)
  const body = useRef(null)
  const [index, setIndex] = useState(0)
  const [target, setTarget] = useState('')
  const [harness, setHarness] = useState('codex')
  const [keys, setKeys] = useState([])
  const [preview, setPreview] = useState(null)
  const list = useRef(null)
  const savedScroll = useRef({ body: 0, list: 0 })
  const [expanded, setExpanded] = useState(false)
  const [targetError, setTargetError] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const project = group.projects[index]
  const { titles } = project.transfer
  const items = project.transfer.items.filter(item => item.source === group.id)

  function matchesSelection(item) {
    const original = items.find(row => row.key === item.key)
    if (!original || item.source !== group.id || !keys.includes(item.key)) return false
    // За время выбора могло стартовать или уйти в историю поручение прохода.
    return !item.queue || (original.runs.length === item.runs.length &&
      original.runs.every((run, i) => run.id === item.runs[i].id))
  }

  useLayoutEffect(() => {
    const node = dialog.current
    if (node.showModal) node.showModal()
    else node.open = true
    return () => node.close?.()
  }, [])
  useLayoutEffect(() => {
    body.current.scrollTop = preview ? 0 : savedScroll.current.body
    list.current.scrollTop = preview ? 0 : savedScroll.current.list
    if (preview) body.current.focus({ preventScroll: true })
  }, [preview])

  function clearErrors() {
    setError('')
    setTargetError('')
  }

  async function submit() {
    clearErrors()
    if (target.trim() === group.id) {
      setTargetError('Укажите ID другого чата.')
      return
    }
    setBusy(true)
    try {
      const result = await api.transfer({
        tasks_dir: project.tasks_dir, session_id: target.trim(), items: keys,
        confirm: preview?.token || '',
      })
      if (result.transferred) {
        onClose(true)
      } else if (result.items.length !== keys.length ||
                 !result.items.every(matchesSelection)) {
        setError('Состав изменился. Откройте смену ведущего заново.')
      } else {
        savedScroll.current = { body: body.current.scrollTop, list: list.current.scrollTop }
        setPreview(result)
      }
    } catch (e) {
      if (e.code === 'transfer_target') {
        setTargetError(e.message)
        setPreview(null)
      } else {
        setError(e.message)
      }
    } finally {
      setBusy(false)
    }
  }

  function section(queue, heading, hint) {
    const list = items.filter(item => Boolean(item.queue) === queue)
    if (!list.length) return queue ? null : <section>
      <h3>{heading}</h3>
      <p>У этого ведущего в проекте нет поручений вне прохода.</p>
    </section>
    return <section>
      <h3>{heading}</h3>
      <p>{hint}</p>
      <div className="transfer-box">
        {list.map(item => <Item key={item.key} item={item} titles={titles} composition={project.queue?.composition}
          expanded={expanded} onExpand={setExpanded} checked={keys.includes(item.key)} onChange={event => {
            setError('')
            setKeys(event.target.checked ? [...keys, item.key] : keys.filter(key => key !== item.key))
          }} />)}
      </div>
    </section>
  }

  return <dialog ref={dialog} className="transfer-dialog" aria-labelledby="transfer-title"
    onCancel={event => { event.preventDefault(); if (!busy) onClose(false) }}>
    <header>
      <h2 id="transfer-title">Сменить ведущего</h2>
      <button type="button" disabled={busy} aria-label="Закрыть" onClick={() => onClose(false)}>×</button>
    </header>
    <div className="transfer-body" ref={body} tabIndex={-1}>
      <div className="transfer-row">
        {group.projects.length > 1 && !preview
          ? <select aria-label="Проект" disabled={busy} value={index} onChange={e => {
              setIndex(Number(e.target.value)); setKeys([]); setTarget(''); setExpanded(false); clearErrors()
            }}>
              {group.projects.map((p, i) => <option key={p.name} value={i}>{p.name}</option>)}
            </select>
          : <strong>{project.name}</strong>}
        <Chat label="Текущий ведущий" name={group.name} id={group.id} />
      </div>
      {preview ? <Chat label="Новый ведущий" name={preview.target_name} id={preview.target} />
        : <fieldset disabled={busy}>
          <label htmlFor="transfer-harness">Где открыт новый чат</label>
          <select id="transfer-harness" value={harness}
                  onChange={e => { setHarness(e.target.value); clearErrors() }}>
            <option value="codex">Codex</option>
            <option value="claude">Claude Code</option>
          </select>
          {harness === 'claude' ? <TakeOver items={items.filter(item => keys.includes(item.key))} /> : <>
          <label htmlFor="transfer-target">ID нового чата</label>
          <input id="transfer-target" type="text" aria-invalid={!!targetError}
                 aria-describedby={targetError ? 'transfer-target-error' : 'transfer-hint'} value={target}
                 onChange={e => { setTarget(e.target.value); clearErrors() }} />
          <div className="transfer-feedback">
            {targetError
              ? <p id="transfer-target-error" role="alert">{targetError}</p>
              : <p id="transfer-hint">
                В новом чате Codex попросите «Покажи значение <code>CODEX_THREAD_ID</code> этой сессии».
              </p>}
          </div>
          </>}
        </fieldset>}
      <div className="transfer-list" ref={list}>
        {preview ? <>
          <section>
            <h3>Что перейдёт новому ведущему</h3>
            <div className="transfer-box">
              {preview.items.map(item => <Item key={item.key} item={item} titles={titles} executors
                composition={project.queue?.composition} expanded={expanded} onExpand={setExpanded} />)}
            </div>
          </section>
          <p>Новый ведущий получит открытые вопросы и непрочитанные события. Прежний потеряет управление выбранными поручениями. Папки и правки останутся прежними.</p>
        </> : <fieldset disabled={busy}>
          {section(true, 'Активные проходы', 'Проход передаётся целиком. Новый ведущий получит открытые поручения и будущие задачи по правилам прохода. Принятые задачи останутся в истории.')}
          {section(false, 'Отдельные поручения', 'Можно выбрать каждое по отдельности.')}
        </fieldset>}
      </div>
    </div>
    <footer>
      {error ? <p role="alert" className="transfer-error">{error}</p>
        : <p>
          {targetError && <a className="transfer-field-link" href="#transfer-target" onClick={event => {
            event.preventDefault()
            document.getElementById('transfer-target').focus()
          }}>Исправьте ID нового чата</a>}
          <span className="transfer-reminder">
            {preview ? 'Проверьте выбор перед сменой ведущего'
              : harness === 'claude' ? 'Передачу подтвердите в новом чате' : 'Смена ведущего потребует подтверждения'}
          </span>
        </p>}
      <button type="button" disabled={busy} onClick={() => { clearErrors(); if (preview) setPreview(null); else onClose(false) }}>
        {preview ? 'Назад' : harness === 'claude' ? 'Закрыть' : 'Отмена'}
      </button>
      {harness === 'codex' && <button type="button" disabled={busy || !target.trim() || !keys.length} onClick={submit}>
        {preview ? 'Сменить ведущего' : 'Предпросмотр'}
      </button>}
    </footer>
  </dialog>
}
