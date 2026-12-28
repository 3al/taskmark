import ReactMarkdown from 'react-markdown'
import { dialogueMarkdown } from './DispatchDialogue'

// Заголовки задаёт handoff-task. Технический текст внутри последнего раздела
// может содержать произвольные заголовки, его не разбираем.
export default function ReadyReport({ text, children }) {
  const marker = '\n\n## Технические подробности\n'
  const split = text.indexOf(marker)
  const sections = {}
  const parts = text.slice(0, split).split(/^## (Что изменилось|Ограничения|Не проверено|Как проверить|Автопроверки)\s*$/m)
  for (let i = 1; i < parts.length; i += 2) {
    const key = parts[i]
    sections[key] = [sections[key], parts[i + 1].trim()].filter(Boolean).join('\n')
  }
  const outcome = sections['Автопроверки'] || 'исход неизвестен'
  const passed = /^прошли(?:$|[.,: —])/i.test(outcome)
  const auto = <p className={passed ? 'text-zinc-300' : 'font-medium text-amber-200'}>Автопроверки — {outcome}</p>
  const markdown = value => <ReactMarkdown components={dialogueMarkdown}>{value}</ReactMarkdown>
  const steps = sections['Как проверить']
  return (
    <div className="space-y-3 break-words text-zinc-200 [overflow-wrap:anywhere] [&_ol]:list-decimal [&_ol]:pl-5 [&_ul]:list-disc [&_ul]:pl-5 [&_a]:underline">
      {['Что изменилось', 'Ограничения', 'Не проверено'].map(key => sections[key] && (
        <div key={key}>
          <h4 className={key === 'Что изменилось' ? 'font-medium' : 'font-medium text-amber-200'}>{key}</h4>
          {markdown(sections[key])}
        </div>
      ))}
      {!passed && auto}
      {steps ? <div>
        {!/^Ручная проверка не требуется\.?$/.test(steps) && <h4 className="font-medium">Как проверить</h4>}
        {markdown(steps)}
      </div> : <p className="text-amber-200">Шаги проверки не указаны</p>}
      {passed && auto}
      <details className="space-y-2 text-zinc-400">
        <summary className="cursor-pointer">Технические подробности</summary>
        <p className="whitespace-pre-wrap">{text.slice(split + marker.length)}</p>
        {children}
      </details>
    </div>
  )
}
