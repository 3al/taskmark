import { useEffect, useRef, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import cloudTipsQr from '../assets/cloudtips-qr.png'
import { mdComponents } from '../markdown'

const repository = 'https://github.com/3al/taskmark'
const cloudTips = 'https://pay.cloudtips.ru/p/e9624676'
const boosty = 'https://boosty.to/3al/donate'
const textLink = 'text-sky-400 underline underline-offset-4 hover:text-sky-300'

export default function AboutModal({ version, logo, onClose }) {
  const closeButton = useRef(null)
  const dialog = useRef(null)
  const licenseButton = useRef(null)
  const backButton = useRef(null)
  const licenseWasOpen = useRef(false)
  const [license, setLicense] = useState(null)
  const [licenseLoading, setLicenseLoading] = useState(false)
  const [licenseError, setLicenseError] = useState('')

  const showLicense = async () => {
    setLicenseLoading(true)
    setLicenseError('')
    try {
      const response = await fetch('/api/license')
      if (!response.ok) throw new Error('license request failed')
      setLicense(await response.text())
    } catch {
      setLicenseError('Не удалось загрузить лицензию.')
    } finally {
      setLicenseLoading(false)
    }
  }

  useEffect(() => {
    const previousFocus = document.activeElement
    closeButton.current.focus()
    return () => previousFocus?.focus()
  }, [])

  useEffect(() => {
    const open = license !== null
    if (open) backButton.current?.focus()
    else if (licenseWasOpen.current) licenseButton.current?.focus()
    licenseWasOpen.current = open
  }, [license])

  useEffect(() => {
    const onKey = (e) => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const keepFocus = (event) => {
    if (event.key !== 'Tab') return
    const items = dialog.current?.querySelectorAll('a[href], button:not([disabled])')
    if (!items?.length) return
    const first = items[0]
    const last = items[items.length - 1]
    if (document.activeElement === (event.shiftKey ? first : last)) {
      event.preventDefault()
      const next = event.shiftKey ? last : first
      next.focus()
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-sm">
      <section
        ref={dialog}
        role="dialog"
        aria-modal="true"
        aria-labelledby="about-title"
        onKeyDown={keepFocus}
        className="max-h-full w-full max-w-lg overflow-y-auto rounded-2xl border border-zinc-700 bg-zinc-900 shadow-2xl"
      >
        <div className="flex items-center justify-between border-b border-zinc-800 px-5 py-3">
          <h2 id="about-title" className="text-lg">О проекте</h2>
          <button
            ref={closeButton}
            type="button"
            onClick={onClose}
            title="Закрыть (Esc)"
            aria-label="Закрыть"
            className="rounded-md px-2 text-xl leading-none text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200"
          >
            ×
          </button>
        </div>

        <div className="space-y-5 p-5">
          {license !== null ? (
            <>
              <button
                ref={backButton}
                type="button"
                aria-label="Назад к сведениям о проекте"
                onClick={() => setLicense(null)}
                className="rounded-lg px-3 py-2 text-sm text-sky-400 hover:bg-zinc-800 hover:text-sky-300"
              >
                ← Назад к сведениям о проекте
              </button>
              <section aria-label="Текст лицензии" className="md-body md-tint-zinc text-sm">
                <ReactMarkdown remarkPlugins={[remarkGfm]} components={mdComponents}>
                  {license}
                </ReactMarkdown>
              </section>
            </>
          ) : (
            <>
              <div className="flex items-center gap-3">
                {logo && <img src={logo} alt="" width="40" height="40" className="shrink-0" />}
                <div>
                  <h3 className="text-2xl font-bold tracking-tight">Taskmark</h3>
                  {version && <p className="text-sm text-zinc-400">Версия {version}</p>}
                </div>
              </div>

              <p className="text-sm text-zinc-300">
                Канбан-доска для вас и ваших ИИ-агентов. Задачи хранятся в Markdown-файлах проекта.
              </p>

              <div className="space-y-2 text-sm">
                <p className="text-zinc-300">
                  Бесплатно для людей и компаний любого размера, включая автономный режим.
                </p>
                <p className="text-zinc-300">
                  Нельзя коммерчески предлагать другим продукт или сервис на основе Taskmark, который с ним конкурирует.
                </p>
                <p className="text-zinc-300">
                  Это условия установленной версии, условия следующих версий могут отличаться. Полный текст:{' '}
                  <button
                    ref={licenseButton}
                    type="button"
                    className={textLink}
                    onClick={showLicense}
                    disabled={licenseLoading}
                    aria-busy={licenseLoading}
                  >
                    {licenseLoading ? 'Загрузка лицензии…' : 'Business Source License 1.1'}
                  </button>.
                </p>
                <a className={textLink} href={repository} target="_blank" rel="noopener noreferrer">Исходный код</a>
              </div>

              {licenseError && <p role="alert" className="text-sm text-rose-400">{licenseError}</p>}

              <section className="space-y-3 border-t border-zinc-800 pt-4">
                <h3 className="text-base">Поддержать проект</h3>
                <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-3 sm:flex sm:gap-4">
                  <div className="flex flex-col items-start gap-3 text-sm">
                    <a
                      href={cloudTips}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="rounded-lg bg-sky-700 px-3 py-2 text-white hover:bg-sky-600"
                    >
                      Чаевые через CloudTips
                    </a>
                    <a className={textLink} href={boosty} target="_blank" rel="noopener noreferrer">
                      Поддержать на Boosty
                    </a>
                  </div>
                  <img
                    src={cloudTipsQr}
                    alt="QR-код CloudTips"
                    width="144"
                    height="144"
                    className="h-28 w-28 rounded-lg sm:h-36 sm:w-36"
                  />
                </div>
              </section>
            </>
          )}
        </div>
      </section>
    </div>
  )
}
