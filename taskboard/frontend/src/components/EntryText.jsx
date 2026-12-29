import ReactMarkdown, { defaultUrlTransform } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import CopyButton from './CopyButton'
import { mdComponents } from '../markdown'

// Разметка записей поручения одна для событий, диалога и отчёта о сдаче. Оформление — в index.css.

const DRIVE = /^\/?[a-z]:(?:[\\/]|%5c)/i
const PROTOCOL = /^[a-z][a-z\d+.-]+:/i

// Файл с диска браузер со страницы доски не откроет, поэтому вместо ссылки показываем путь.
function filePath(url) {
  if (!url || url.startsWith('#') || (PROTOCOL.test(url) && !/^file:/i.test(url))) return null
  let path = url
  try { path = decodeURIComponent(url) } catch { /* одиночный % в имени файла */ }
  path = path.replace(/^file:\/\//i, '')
  return DRIVE.test(path) ? path.replace(/^\//, '').replaceAll('/', '\\') : path
}

// Диск в начале пути react-markdown принимает за неизвестный протокол и стирает адрес.
const keepFiles = (url) => (DRIVE.test(url) || /^file:/i.test(url) ? url : defaultUrlTransform(url))

function FilePath({ path, children }) {
  return (
    <span className="entry-file">
      {children && children !== path && <>{children} </>}
      <span className="entry-file-path">{path}</span>
      <CopyButton text={path} size="sm" title="Скопировать путь" ariaLabel={`Скопировать путь ${path}`} />
    </span>
  )
}

const components = {
  ...mdComponents,
  a: ({ href, children }) => {
    if (/^https?:\/\//i.test(href || '')) {
      return <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>
    }
    const path = filePath(href)
    return path ? <FilePath path={path}>{children}</FilePath> : <span>{children}</span>
  },
  img: ({ src, alt }) => {
    const path = filePath(src)
    return path ? <FilePath path={path}>{alt}</FilePath> : <span>{alt}</span>
  },
  table: ({ node, ...props }) => <div className="md-scroll-x entry-table"><table {...props} /></div>,
}

// Код остаётся как есть (первая группа). Пути Windows, имена вида __init__ и маски *.py вне кода
// Markdown принял бы за экранирование и выделение.
const NOT_MARKUP = new RegExp([
  /(^```[^]*?^```|^(?: {4}|\t).*|`+[^`]+`+)/,
  /[a-z]:\\[^\s`*|<>"]+/,
  /(?<!\w)__[a-z]\w*__(?!\w)/,
  /(?<![^\s(/\\])\*(?=\.\w)/,
].map((part) => part.source).join('|'), 'gim')

const keepLiteral = (text) => text.replace(NOT_MARKUP, (found, code) => (
  code ? found : found.replace(/[\\*_~]/g, '\\$&')))

// Строка сразу под пунктом входит в его абзац. Перенос перед ней виден только внутри <p>,
// а в плотном списке его нет.
function keepItemLines() {
  return function visit(node) {
    for (const child of node.children || []) {
      if (child.type === 'listItem' && child.children[0]?.children?.some((part) => part.value?.includes('\n'))) {
        child.spread = true
      }
      visit(child)
    }
  }
}

const plugins = [[remarkGfm, { singleTilde: false }], keepItemLines]

export function EntryMarkdown({ text }) {
  return (
    <ReactMarkdown remarkPlugins={plugins} components={components} urlTransform={keepFiles}>
      {keepLiteral(text)}
    </ReactMarkdown>
  )
}

export default function EntryText({ text }) {
  return <div className="dispatch-entry-text md-body break-words"><EntryMarkdown text={text} /></div>
}
