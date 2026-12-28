import { dispatchAttention } from '../dispatchAttention'

export default function Obstacle({ run }) {
  const [reason, ...details] = run.obstacle.split(/\r?\n/)
  return <div className="break-words">
    <p>{reason}</p>
    <p>{dispatchAttention(run).human ? 'Нужно ваше решение' : 'Разбирается ведущий'}</p>
    {details.length > 0 && <details>
      <summary>Подробности</summary>
      <p className="whitespace-pre-wrap">{details.join('\n')}</p>
    </details>}
  </div>
}
