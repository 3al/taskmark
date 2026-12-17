import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { api } from '../api'
import QueueComposition from './QueueComposition'

export function shortId(id) {
  return id.length > 16 ? id.slice(0, 8) + '…' + id.slice(-4) : id
}

function Chat({ label, name, id }) {
  return <div className="transfer-chat">
    <span>{label}</span>
    <details>
      <summary>{name || shortId(id)}</summary>
      <code>{id}</code>
    </details>
  </div>
}

function TargetHint({ harness }) {
  if (harness === 'codex') return <p id="transfer-hint">
    В новом чате Codex попросите «Покажи значение <code>CODEX_THREAD_ID</code> этой сессии».
  </p>
  return <p id="transfer-hint">Укажите ID чата, открытого в папке проекта.</p>
}

function taskLabel(task, titles) {
  const title = titles?.[task]
  return title && title !== task ? task + ' · ' + title : task
}

function Item({ item, titles, composition, checked, onChange }) {
  const title = item.queue ? 'Проход №' + item.queue : taskLabel(item.task, titles)
  return <div className="transfer-item">
    {onChange ? <label>
      <input type="checkbox" checked={checked} onChange={onChange} />
      {title}
    </label> : <strong>{title}</strong>}
    {item.queue && (composition?.id === item.queue
      ? <QueueComposition composition={composition} />
      : item.runs.map(run =>
        <div className="transfer-child" key={run.id}>{taskLabel(run.task, titles)}</div>))}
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
  const [keys, setKeys] = useState([])
  const [preview, setPreview] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const project = group.projects[index]
  const { titles, harness } = project.transfer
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
  useEffect(() => {
    body.current.scrollTop = 0
    if (preview || error) body.current.focus()
  }, [preview, error])

  async function submit() {
    setBusy(true)
    setError('')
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
        setPreview(result)
      }
    } catch (e) {
      setError(e.message)
      setPreview(null)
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
          checked={keys.includes(item.key)} onChange={event => setKeys(event.target.checked
            ? [...keys, item.key] : keys.filter(key => key !== item.key))} />)}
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
      {error && <p role="alert" className="dispatcher-error">{error}</p>}
      <div className="transfer-row">
        {group.projects.length > 1 && !preview
          ? <select aria-label="Проект" disabled={busy} value={index} onChange={e => {
              setIndex(Number(e.target.value)); setKeys([]); setTarget(''); setError('')
            }}>
              {group.projects.map((p, i) => <option key={p.name} value={i}>{p.name}</option>)}
            </select>
          : <strong>{project.name}</strong>}
        <Chat label="Текущий ведущий" name={group.name} id={group.id} />
      </div>
      {preview ? <>
        <Chat label="Новый ведущий" name={preview.target_name} id={preview.target} />
        <section>
          <h3>Что перейдёт новому ведущему</h3>
          <div className="transfer-box">
            {preview.items.map(item => <Item key={item.key} item={item} titles={titles} composition={project.queue?.composition} />)}
          </div>
        </section>
        <p>Новый ведущий получит открытые вопросы и непрочитанные события. Прежний потеряет управление выбранными поручениями. Исполнители продолжат работу в тех же сессиях.</p>
      </> : <fieldset disabled={busy}>
        <label htmlFor="transfer-target">ID нового чата</label>
        <input id="transfer-target" type="text" aria-describedby="transfer-hint" value={target}
               onChange={e => setTarget(e.target.value)} />
        <TargetHint harness={harness} />
        {section(true, 'Активные проходы', 'Проход передаётся целиком. Новый ведущий получит открытые поручения и будущие задачи по правилам прохода. Принятые задачи останутся в истории.')}
        {section(false, 'Отдельные поручения', 'Можно выбрать каждое по отдельности.')}
      </fieldset>}
    </div>
    <footer>
      {!preview && <p>Смена ведущего потребует подтверждения</p>}
      <button type="button" disabled={busy} onClick={() => preview ? setPreview(null) : onClose(false)}>
        {preview ? 'Назад' : 'Отмена'}
      </button>
      <button type="button" disabled={busy || !target.trim() || !keys.length} onClick={submit}>
        {preview ? 'Сменить ведущего' : 'Предпросмотр'}
      </button>
    </footer>
  </dialog>
}
