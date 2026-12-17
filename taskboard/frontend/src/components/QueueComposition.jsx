import './QueueComposition.css'

// Сводка и строки берутся из одного снимка обзора. Для живой очереди
// длина списка на экране не задаёт размер всего прохода.
export default function QueueComposition({ composition, expanded, onExpand }) {
  const { counts, members, all_tasks, max_tasks, started } = composition
  return <div className="queue-composition">
    <div className="queue-composition-stats">
      {all_tasks ? <>
        <strong>Вся живая очередь</strong>
        <span>Запусков: {started}</span>
      </> : <>
        <strong>Разрешено задач: {members.length}</strong>
        <span>Принято: {counts.accepted}</span>
        <span>Открыто: {counts.open}</span>
        <span>Ожидают: {counts.waiting}</span>
        {counts.other > 0 && <span>Другие состояния: {counts.other}</span>}
      </>}
      {max_tasks != null && <span>Лимит запусков: {max_tasks}</span>}
    </div>
    {!counts.open && <p>Сейчас нет открытых поручений</p>}
    <details open={expanded} onToggle={event => onExpand?.(event.currentTarget.open)}>
      <summary>Состав прохода{all_tasks && ' на данный момент'}</summary>
      {members.length ? <ul>
        {members.map(task => <li key={task.id}>
          <div>{task.id}{task.title && task.title !== task.id && ' · ' + task.title}</div>
          <span>{task.detail}</span>
        </li>)}
      </ul> : <p>Очередь пуста</p>}
    </details>
  </div>
}
