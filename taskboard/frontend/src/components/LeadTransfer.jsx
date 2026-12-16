import { useState } from 'react'
import { api } from '../api'

function describe(item) {
  if (!item.queue) return item.task
  const tasks = item.runs.map(run => run.task).join(', ')
  return 'Проход №' + item.queue + (tasks ? ' · ' + tasks : '')
}

export default function LeadTransfer({ project }) {
  const [form, setForm] = useState(null)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const { items, history } = project.transfer
  const preview = form?.preview

  async function submit() {
    setBusy(true)
    setError('')
    try {
      const result = await api.transfer({
        tasks_dir: project.tasks_dir, session_id: form.target.trim(),
        items: form.keys, confirm: preview?.token || '',
      })
      if (result.transferred) {
        setMessage('Управление передано')
        setForm(null)
      } else if (result.items.length !== form.keys.length) {
        setError('Состав изменился. Выберите поручения заново.')
        setForm(null)
      } else {
        setForm({ ...form, preview: result })
      }
    } catch (e) {
      setError(e.message)
      setForm({ ...form, preview: null })
    } finally {
      setBusy(false)
    }
  }

  return <div className="dispatcher-transfer">
    {items.length > 0 && !form && <button className="dispatcher-control" type="button" onClick={() => {
      setForm({ keys: [], target: '' })
      setMessage('')
      setError('')
    }}>Принять управление</button>}
    {form && <fieldset disabled={busy}>
      <legend>{project.name}</legend>
      {preview ? preview.items.map(item => <div key={item.key}>
        <strong>{describe(item)}</strong>
        <div>{item.source} → {preview.target}</div>
      </div>) : <>
        <label>ID нового чата Codex
          <input type="text" value={form.target}
                 onChange={event => setForm({ ...form, target: event.target.value })} />
        </label>
        {items.map(item => <label key={item.key}>
          <input type="checkbox" checked={form.keys.includes(item.key)}
                 onChange={event => setForm({ ...form, keys: event.target.checked
                   ? [...form.keys, item.key] : form.keys.filter(key => key !== item.key) })} />
          {' '}{describe(item)} · {item.source}
        </label>)}
      </>}
      <button type="button" className="dispatcher-control" onClick={submit}
              disabled={!form.target.trim() || !form.keys.length}>
        {preview ? 'Подтвердить передачу' : 'Проверить состав'}
      </button>
      <button type="button" className="dispatcher-control" onClick={() => { setForm(null); setError('') }}>
        Отмена
      </button>
    </fieldset>}
    {message && <p role="status">{message}</p>}
    {error && <p role="alert" className="dispatcher-error">{error}</p>}
    {history.length > 0 && <details>
      <summary>История передач</summary>
      {history.map(entry => <div key={entry.id}>
        <strong>{new Date(entry.time).toLocaleString('ru-RU')}</strong>
        {entry.items.map(item => <p key={item.key}>{describe(item)} · {item.source} → {entry.target}</p>)}
      </div>)}
    </details>}
  </div>
}
