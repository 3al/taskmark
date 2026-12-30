import { useEffect, useState } from 'react'

import { playNotice } from '../sound'
import { api } from '../api'
import PipelineEditor from './PipelineEditor'

// Вкладки окна настроек. Реестр, а не россыпь JSX: добавить группу — дописать
// строку, и она встанет и в список слева, и в переключение содержимого.
// scope — уровень влияния: 'project' пишется в <проект>/tasks/.taskboard.json,
// 'global' — в ~/.taskboard/config.json и действует во всех проектах.
// Он же решает спор «куда положить»: настройка живёт там, где её слой
const TABS = [
  { key: 'tool', title: 'Общие', scope: 'global' },
  { key: 'agentic', title: 'Агенты', scope: 'project' },
  { key: 'board', title: 'Вид доски', scope: 'global' },
  { key: 'lifecycle', title: 'Жизненный цикл', scope: 'project' },
  { key: 'release', title: 'Выпуск', scope: 'project' },
  { key: 'telegram', title: 'Telegram', scope: 'global' },
]

// Выбранная вкладка живёт в localStorage: это привычка человека, а не свойство
// проекта, и гонять её через конфиг незачем. Ключ поэтому **один на все
// проекты** — в отличие от порядка колонок, который лежит в том же хранилище,
// но своим ключом на каждый проект: там вид зависит от того, что за доска
const TAB_KEY = 'taskboard:settingsTab'

const SCOPE_NOTE = {
  project: 'Настройки этого проекта · tasks/.taskboard.json',
  global: 'Общие для всех проектов · ~/.taskboard/config.json',
}

// Пароль в адресе прокси показывается звёздочками: логин с паролем живут прямо
// в строке (`socks5://имя:пароль@хост:порт`), и окно показывало их всякому, кто
// смотрит в этот экран. Прячется **только** пароль — по схеме и хосту человек
// узнаёт свой прокси, а без этого поле превращается в нечитаемую кашу
const maskProxy = (value) => {
  const scheme = value.indexOf('://')
  const at = value.lastIndexOf('@')
  if (scheme < 0 || at < scheme) return value
  const colon = value.indexOf(':', scheme + 3)
  if (colon < 0 || colon > at) return value
  return `${value.slice(0, colon + 1)}••••••${value.slice(at)}`
}

// Модалка настроек. Свойства инструмента (порт, вид карточки) живут в
// глобальном ~/.taskboard/config.json, настройки проекта (жизненный цикл,
// среды, скрипт выпуска) — в <проект>/tasks/.taskboard.json
export default function SettingsModal({ onClose, onSaved, onOpenHelp, initialTab }) {
  // Ключ мог остаться от вкладки, которой больше нет, — тогда открываем первую.
  // `initialTab` важнее сохранённой: окно открыли ради конкретной настройки, и
  // высадить человека на прошлой вкладке значит заставить искать самому
  const [tab, setTab] = useState(() => {
    if (TABS.some((t) => t.key === initialTab)) return initialTab
    const saved = localStorage.getItem(TAB_KEY)
    return TABS.some((t) => t.key === saved) ? saved : TABS[0].key
  })

  const openTab = (key) => {
    setTab(key)
    localStorage.setItem(TAB_KEY, key)
  }
  const [config, setConfig] = useState(null)
  const [original, setOriginal] = useState(null)
  const [readiness, setReadiness] = useState(null)
  const [lastFailure, setLastFailure] = useState(null)
  const [retry, setRetry] = useState(0)
  const [branches, setBranches] = useState([])
  const [currentBranch, setCurrentBranch] = useState('')
  const [previousBranch, setPreviousBranch] = useState('')
  const [focusField, setFocusField] = useState('')
  const goToBranch = (key, id) => {
    setFocusField(id)
    openTab(key)
  }
  useEffect(() => {
    if (focusField) {
      document.getElementById(focusField)?.focus()
      setFocusField('')
    }
  }, [focusField, tab])
  const enabled = config?.autonomy_enabled
  const integration = (config?.integration_branch || '').trim()
  const branch = config?.autonomy_branch || ''
  const suggested = branches.includes(previousBranch) ? previousBranch : currentBranch
  const offerBranch = !integration && !branch && branches.includes(suggested)
  const previousError = lastFailure?.target === (integration || branch) && lastFailure.error
  const branchMessage = integration
    ? `Настроена интеграционная ветка ${integration}. Правки сначала будут попадать в нее.`
    : branch ? `Правки попадут в ветку «${branch}».` : 'Подтвердите предложенную ветку или выберите другую.'
  const needsCheck = enabled && (!integration && !branch || !original?.autonomy_enabled ||
    integration !== (original.integration_branch || '').trim() || branch !== (original.autonomy_branch || ''))

  useEffect(() => {
    setReadiness(null)
    if (typeof enabled !== 'boolean') return
    let active = true
    const showResult = result => {
      if (!active) return
      setLastFailure(result.error ? { target: integration || branch, error: result.error } : null)
      setReadiness(result)
    }
    api.checkAutonomy({ integration_branch: integration, autonomy_branch: branch })
      .then(result => {
        if (!active) return
        setBranches(result.branches || [])
        setCurrentBranch(result.current || '')
        showResult(result)
      })
      .catch(error => showResult({ error: error.message }))
    return () => { active = false }
  }, [enabled, integration, branch, retry])
  const [pipeline, setPipelineState] = useState(null)
  const [catalog, setCatalog] = useState([])
  const [sources, setSources] = useState([])
  // Переопределения подписей приезжают вместе с готовым маршрутом; null —
  // пользователь их не менял, и трогать сохранённые не нужно
  const [statusesOverride, setStatusesOverride] = useState(null)
  // Требования этапов правятся тем же редактором; null — не трогали
  const [requiresOverride, setRequiresOverride] = useState(null)
  // Этапы, спрашивающие исполнителя; null — галочек не трогали, и проект
  // остаётся на умолчаниях поставки (ревью и тестирование)
  const [assigneeStatuses, setAssigneeStatuses] = useState(null)
  const [notifyStatuses, setNotifyStatuses] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  // Ошибка настройки относится к конкретному вводу: общий текст внизу
  // прокручиваемой вкладки человек не видит рядом с тем, что исправляет.
  const [fieldErrors, setFieldErrors] = useState({})
  // Выполненные миграции после сохранения (переименования в проекте)
  const [migrations, setMigrations] = useState(null)
  // Действие с сервером: 'restart' | 'stop' | null (после вызова эндпоинта)
  const [serverAction, setServerAction] = useState(null)

  // Ждём, пока сервер поднимется после перезапуска, затем перезагружаем страницу
  useEffect(() => {
    const onKey = (e) => e.key === 'Escape' && !busy && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, busy])

  const restartServer = async () => {
    setServerAction('restart')
    try { await api.restartServer() } catch { /* сервер уже умер — это норма */ }
    for (let i = 0; i < 60; i++) {
      await new Promise((r) => setTimeout(r, 1000))
      try {
        await api.health()
        location.reload()
        return
      } catch { /* ещё не поднялся */ }
    }
    setError('Сервер не поднялся после перезапуска')
    setServerAction(null)
  }

  const stopServer = async () => {
    setServerAction('stop')
    try { await api.stopServer() } catch { /* сервер уже умер — это норма */ }
    // Проверяем, что сервер действительно умер (были случаи «мягкой» остановки)
    for (let i = 0; i < 8; i++) {
      await new Promise((r) => setTimeout(r, 700))
      try {
        await api.health()
      } catch {
        return // не отвечает — умер, остаётся заглушка
      }
    }
    setError('Сервер не остановился — завершите процесс вручную: lsof -ti:8765 | xargs kill')
    setServerAction(null)
  }

  useEffect(() => {
    api.getConfig().then(data => {
      setOriginal(data)
      setConfig(data)
    }).catch((e) => setError(e.message))
    api.pipeline()
      .then((data) => {
        setPipelineState({ pipeline: data.pipeline, actions: data.actions })
        setCatalog(data.catalog || [])
      })
      .catch(() => { /* нет активного проекта — редактор просто не покажем */ })
    api.pipelineSources()
      .then((data) => setSources(data.items || []))
      .catch(() => { /* без источников редактор работает как раньше */ })
  }, [])

  const set = (key, value) => {
    setConfig({ ...config, [key]: value })
    // У составной настройки поля названы «ключ.часть»
    const own = (name) => name === key || name.startsWith(key + '.')
    if (Object.keys(fieldErrors).some(own)) {
      setFieldErrors((current) => Object.fromEntries(
        Object.entries(current).filter(([name]) => !own(name))))
    }
  }

  // Телеграм: чаты и проекты нужны только на своей вкладке — грузим при заходе,
  // а не при открытии окна. Имя бота живёт до закрытия окна: это ответ на
  // нажатие «Проверить», а не сохранённая настройка
  const [botName, setBotName] = useState(null)
  const [botError, setBotError] = useState(null)
  // Проверка через прокси занимает секунды: без этого кнопка молчит, и человек
  // жмёт её повторно
  const [botChecking, setBotChecking] = useState(false)
  // Показ пароля прокси: человек либо правит поле (тогда он и так его видит),
  // либо держит глазок. Оба состояния разовые — в конфиг не идут
  const [proxyFocus, setProxyFocus] = useState(false)
  const [proxyPeek, setProxyPeek] = useState(false)
  const [telegramChats, setTelegramChats] = useState([])
  const [projectNames, setProjectNames] = useState([])

  useEffect(() => {
    if (tab !== 'telegram') return
    // Список чатов спрашиваем повторно, пока вкладка открыта: человеку сказано
    // «напишите в чат — он появится здесь», и появиться он должен сам, а не
    // после закрытия и открытия окна
    const load = () => api.telegramChats()
      .then((data) => setTelegramChats(data.chats || []))
      .catch(() => { /* возможность выключена — список просто пуст */ })
    load()
    const timer = setInterval(load, 3000)
    api.projects()
      .then((data) => setProjectNames((data.projects || []).map((p) => p.name)))
      .catch(() => { /* без реестра выбирать не из чего */ })
    return () => clearInterval(timer)
  }, [tab])

  // Автозапуск: состояние читается с диска, а не из конфига — запись живёт в
  // папке автозагрузки, и её могли убрать мимо Taskmark
  const [autostart, setAutostart] = useState(null)
  // null — изменение не запрошено. Отдельный черновик не скрывает реальное
  // отключение Windows, пока человек не сохранит форму.
  const [autostartDraft, setAutostartDraft] = useState(null)

  useEffect(() => {
    if (tab !== 'tool' && tab !== 'telegram') return
    api.autostart().then(setAutostart).catch(() => { /* не отвечает — не покажем */ })
  }, [tab])

  const toggleAutostart = (enabled, force = false) => {
    setAutostartDraft(force || enabled !== !!autostart?.enabled ? enabled : null)
  }

  const checkTelegram = async () => {
    setBotName(null)
    setBotError(null)
    setBotChecking(true)
    // Проверяем **то, чем бот ходит сейчас**: при снятой галочке — напрямую, а
    // не тем, что осталось написано в погашенных полях
    const routed = config.telegram_route !== false
    try {
      const result = await api.telegramCheck(config.telegram_token || '',
                                             routed ? config.telegram_proxy || '' : '',
                                             routed ? config.telegram_api_root || '' : '')
      setBotName(result.username)
    } catch (e) {
      setBotError(e.message)
    } finally {
      setBotChecking(false)
    }
  }

  // Привязка хранится строкой или списком: у большинства чат ведёт в один
  // проект, и заставлять их видеть список незачем. Первый — тот, куда задача
  // идёт без уточнения; остальные достаются суффиксом хэштега
  const chatBinding = (id) => {
    const value = (config.telegram_chats || {})[String(id)]
    if (!value) return []
    return Array.isArray(value) ? value.filter(Boolean) : [value]
  }

  const writeBinding = (id, names) => {
    const chats = { ...(config.telegram_chats || {}) }
    if (!names.length) delete chats[String(id)]
    else chats[String(id)] = names.length === 1 ? names[0] : names
    set('telegram_chats', chats)
  }

  // Показываем и те чаты, которых бот в этой сессии не видел, но которые уже
  // настроены: иначе сохранённая привязка невидима и нередактируема, а человек
  // решает, что настройки пропали
  const visibleChats = () => {
    const seen = telegramChats.map((chat) => ({ ...chat, id: String(chat.id) }))
    const known = new Set(seen.map((chat) => chat.id))
    const configured = Object.keys(config.telegram_chats || {})
      .filter((id) => !known.has(id))
      .map((id) => ({ id, title: '' }))
    return [...seen, ...configured]
  }

  // Основной проект: в него задача идёт, когда в сообщении ничего не уточнили
  const bindChat = (id, name) => {
    const rest = chatBinding(id).filter((item) => item !== name).slice(1)
    writeBinding(id, name ? [name, ...rest] : [])
  }

  // Дополнительные: доступны из этого чата суффиксом `#задача-Имя`
  const toggleExtraProject = (id, name) => {
    const [main, ...rest] = chatBinding(id)
    if (!main) return
    const next = rest.includes(name)
      ? rest.filter((item) => item !== name)
      : [...rest, name]
    writeBinding(id, [main, ...next])
  }

  // Выключение статуса с задачами: куда их девать — решает пользователь
  const [removals, setRemovals] = useState(null)
  const [moves, setMoves] = useState({})
  // Включённое требование действует задним числом: показываем цену до сохранения
  const [gated, setGated] = useState(null)

  const handleSaveError = (error) => {
    const fields = error.details?.fields
    if (fields && typeof fields === 'object' && Object.keys(fields).length) {
      setFieldErrors(fields)
      if (Object.keys(fields).some((key) => key.startsWith('card_'))) openTab('board')
      if (Object.keys(fields).some((key) => key.startsWith('launch_commands'))) openTab('agentic')
      return
    }
    setError(error.message)
  }

  const updates = () => ({
    port: Number(config.port) || 8765,
    dnd_full_board: !!config.dnd_full_board,
    delete_tasks: !!config.delete_tasks,
    release_script: (config.release_script || '').trim(),
    // Пустая строка — выбор «схема выключена», а не «не задано»
    integration_branch: (config.integration_branch ?? '').trim(),
    // Размеры превью: пустое поле — «не меняли», иначе бэкенд получит ноль
    ...Object.fromEntries(['card_title_size', 'card_title_lines', 'card_meta_size',
      'card_stale_days', 'card_fresh_minutes']
      .filter((k) => config[k] !== '' && config[k] != null)
      .map((k) => [k, Number(config[k])])),
    // Переключатели, а не числа: пустого значения у них не бывает
    card_show_type: config.card_show_type !== false,
    card_show_progress: config.card_show_progress !== false,
    hide_empty_columns: !!config.hide_empty_columns,
    // Выключатели источников уведомлений: бэкенд оставит из них только
    // выключенные известные виды
    notice_sources: config.notice_sources || {},
    // Кто ждёт закрытия вместо таймера: бэкенд оставит только отличия от
    // умолчания поставки
    notice_sticky: config.notice_sticky || {},
    // Кто звучит: бэкенд оставит только включённые виды — умолчание тишина
    notice_sound: config.notice_sound || {},
    // Пустое поле — «не меняли»: бэкенд иначе получит ноль и уведомления
    // перестанут гаснуть сами
    ...(config.notice_seconds === '' || config.notice_seconds == null
      ? {} : { notice_seconds: Number(config.notice_seconds) }),
    ...(config.notice_volume === '' || config.notice_volume == null
      ? {} : { notice_volume: Number(config.notice_volume) }),
    ...(config.notice_idle_minutes === '' || config.notice_idle_minutes == null
      ? {} : { notice_idle_minutes: Number(config.notice_idle_minutes) }),
    // Не выбраны — не подменяем «не спрашивали» на «обе среды не нужны»
    ...(config.harnesses ? { harnesses: config.harnesses } : {}),
    ...(typeof config.autonomy_enabled === 'boolean' ? { autonomy_enabled: config.autonomy_enabled } : {}),
    ...(branch !== (original?.autonomy_branch || '') ? { autonomy_branch: branch } : {}),
    launch_commands: config.launch_commands || {},
    vault: !!config.vault,
    review_sources: !!config.review_sources,
    scenarios: !!config.scenarios,
    telegram: !!config.telegram,
    telegram_token: (config.telegram_token || '').trim(),
    telegram_route: config.telegram_route !== false,
    telegram_proxy: (config.telegram_proxy || '').trim(),
    telegram_api_root: (config.telegram_api_root || '').trim(),
    telegram_username: (config.telegram_username || '').trim().replace(/^@/, ''),
    telegram_chats: config.telegram_chats || {},
    // Лестница напоминаний: три поля формы — один список в конфиге. Пустое
    // поле означает «этой границы нет», все пустые — «не напоминать»
    telegram_due_days: (Array.isArray(config.telegram_due_days)
      ? config.telegram_due_days : [config.telegram_due_days])
      .map((n) => Number(n))
      .filter((n) => Number.isInteger(n) && n > 0 && n <= 365)
      .filter((n, i, all) => all.indexOf(n) === i)
      .sort((a, b) => b - a),
    telegram_overdue_repeat: config.telegram_overdue_repeat || 'daily',
    ...(pipeline ? {
      pipeline: pipeline.pipeline.map((s) => s.key),
      actions: pipeline.actions,
    } : {}),
    ...(statusesOverride !== null ? { statuses: statusesOverride } : {}),
    // Требования — ключ верхнего уровня, а не внутри `statuses`: вложенное
    // затирается применением источника пайплайна
    ...(requiresOverride !== null ? { requires: requiresOverride } : {}),
    // Этапы с исполнителем — список ключей, а не флаг внутри `statuses`: тот
    // затирается применением готового маршрута, а галочки к маршруту не
    // относятся
    ...(assigneeStatuses !== null ? { assignee_statuses: assigneeStatuses } : {}),
    ...(notifyStatuses !== null ? { notify_statuses: notifyStatuses } : {}),
  })

  // Задержку простоя читает хук Claude Code: в проекте, где эта среда выключена,
  // настройка ничего не обещает, и поля там нет. Выключенной среду делает только
  // снятая галочка — ключа может не быть вовсе (среды не выбирали, проект не
  // открыт), и тогда прятать не по чему. Значение остаётся общим для всех
  // проектов: сервер один на реестр, и спрятанное поле — не сброшенное
  const claudeOff = config?.harnesses?.claude === false

  // Сначала спрашиваем бэкенд, не осиротеют ли задачи выключаемых статусов
  const check = async () => {
    setBusy(true)
    setError(null)
    setFieldErrors({})
    try {
      const preview = await api.previewConfig(updates())
      if (preview.removals?.length) {
        setRemovals(preview.removals)
        // Ключ — заголовок раздела: у осиротевшего раздела статуса может не быть
        setMoves(Object.fromEntries(preview.removals.map((r) => [r.section, r.suggested])))
        return
      }
      // Требование действует задним числом: живые задачи, прошедшие этап раньше,
      // упрутся на следующем шаге вперёд. Это то, ради чего механизм заводился,
      // но человек должен увидеть цену до нажатия, а не узнать от агента через день
      if (preview.gated?.length) {
        setGated(preview.gated)
        return
      }
      await save()
    } catch (e) {
      handleSaveError(e)
    } finally {
      setBusy(false)
    }
  }

  const save = async (withMoves = undefined) => {
    setBusy(true)
    setError(null)
    setFieldErrors({})
    try {
      const result = await api.saveConfig(updates(), withMoves)
      onSaved(result.config)
      if (autostartDraft !== null) {
        try {
          setAutostart(await api.setAutostart(autostartDraft))
          setAutostartDraft(null)
        } catch (e) {
          // Основные поля уже сохранены; окно остаётся открытым и позволяет
          // повторить применение автозапуска, сохраняя выбранный черновик.
          setError(`Настройки сохранены, но автозапуск не изменён: ${e.message}`)
          return
        }
      }
      setRemovals(null)
      // Переименования запускают миграции в проекте — показываем что произошло
      if (result.migrations?.length) {
        setMigrations(result.migrations)
      } else {
        onClose()
      }
    } catch (e) {
      handleSaveError(e)
    } finally {
      setBusy(false)
    }
  }

  const field = 'w-full bg-zinc-800 border border-zinc-700 rounded-lg px-3 py-2 text-sm focus:outline-none focus:border-sky-500'
  // То же поле, но без ширины: приписать к `field` свою `w-44` нельзя —
  // конфликт разрешается порядком правил в CSS, а не в строке класса,
  // и `w-full` побеждает, схлопывая соседей в ноль
  const narrowField = 'bg-zinc-800 border border-zinc-700 rounded-lg px-3 py-2 text-sm focus:outline-none focus:border-sky-500'
  const label = 'block text-xs text-zinc-400 mb-1'
  // Строки считаются на **каждом** рендере, а конфиг приезжает запросом: на
  // первом проходе его ещё нет, и обращение к полю роняло всё окно — отсюда `?.`.
  // Прятать нечего, если пароля в адресе нет: маска совпадает с самим адресом
  const proxyText = config?.telegram_proxy || ''
  const proxySecret = maskProxy(proxyText) !== proxyText
  // Настоящий адрес виден, пока человек **в поле** — править вслепую нельзя, —
  // или пока держит глазок. Ушёл из поля: снова маска, в том числе и для
  // вставленного только что адреса
  const proxyOpen = !proxySecret || proxyFocus || proxyPeek
  const routeOff = config?.telegram_route === false

  return (
    <div className="fixed inset-0 bg-black/60 backdrop-blur-sm flex items-center justify-center z-50 p-4">
      {/* Высота формы фиксирована, а не подстраивается под вкладку: иначе окно
          прыгает при каждом переключении. Короткие состояния (перезапуск,
          миграции, вопрос про задачи) растягивать незачем — им max-h */}
      {/* Ширина рассчитана на самую тесную форму — требования этапа: там в строку
          идут проверка, её параметр, формулировка и служебное имя */}
      <div className={`bg-zinc-900 border border-zinc-700 rounded-2xl w-full max-w-4xl overflow-hidden flex flex-col shadow-2xl ${
        serverAction || removals || migrations ? 'max-h-[90vh]' : 'h-[min(90vh,640px)]'
      }`}>
        <div className="px-5 py-4 border-b border-zinc-800 text-lg font-semibold">
          {serverAction === 'restart' ? 'Перезапуск сервера' :
           serverAction === 'stop' ? 'Сервер остановлен' :
           migrations ? 'Настройки сохранены' :
           removals ? 'Куда перенести задачи?' :
           gated ? 'Кого коснётся требование' : 'Настройки'}
        </div>

        {serverAction === 'restart' ? (
          <div className="px-5 py-8 text-sm text-zinc-300 text-center">
            Сервер перезапускается, страница обновится автоматически…
          </div>
        ) : serverAction === 'stop' ? (
          <div className="px-5 py-8 space-y-2 text-center">
            <div className="text-sm text-zinc-300">Сервер остановлен. Эту вкладку можно закрыть.</div>
            <div className="text-xs text-zinc-500">Запуск: py taskboard.py</div>
          </div>
        ) : removals ? (
          <>
            <div className="px-5 py-4 space-y-3">
              <div className="text-sm text-zinc-300">
                Эти статусы выключаются, но в их разделах остались задачи.
                Выберите, куда их перенести — доска и frontmatter поедут вместе.
              </div>
              {removals.map((r) => (
                <div key={r.section} className="space-y-1">
                  <span className="block text-xs text-zinc-400">
                    {r.label} — задач: {r.count}
                  </span>
                  <select
                    className={field}
                    value={moves[r.section] || ''}
                    onChange={(e) => setMoves({ ...moves, [r.section]: e.target.value })}
                  >
                    {(pipeline?.pipeline || []).map((s) => (
                      <option key={s.key} value={s.key}>{s.label}</option>
                    ))}
                  </select>
                </div>
              ))}
              {error && <div className="text-sm text-rose-400">{error}</div>}
            </div>
            <div className="px-5 py-4 border-t border-zinc-800 flex justify-end gap-2">
              <button
                onClick={() => setRemovals(null)}
                className="px-4 py-2 text-sm text-zinc-400 hover:text-zinc-200"
              >
                Отмена
              </button>
              <button
                onClick={() => save(moves)}
                disabled={busy}
                className="px-4 py-2 text-sm font-medium bg-sky-600 hover:bg-sky-500 rounded-lg disabled:opacity-50"
              >
                {busy ? 'Переношу…' : 'Перенести и сохранить'}
              </button>
            </div>
          </>
        ) : gated ? (
          <>
            {/* Цена включения требования: оно действует задним числом, и задачи,
                прошедшие этап раньше, упрутся на следующем шаге вперёд. Это не
                ошибка настройки, а её смысл — но узнавать об этом человек должен
                здесь, а не от агента через день */}
            <div className="px-5 py-4 space-y-3">
              <div className="text-sm text-zinc-300">
                Требование распространяется и на задачи, которые этот этап уже
                прошли. Вот кого оно коснётся:
              </div>
              <div className="space-y-1 max-h-64 overflow-y-auto">
                {gated.map((t) => (
                  <div key={t.id} className="text-xs flex gap-2">
                    <span className={`shrink-0 ${t.when === 'now' ? 'text-amber-300' : 'text-zinc-400'}`}>
                      {t.id}
                    </span>
                    <span className="text-zinc-400 truncate">{t.title}</span>
                    {/* Когда именно требование их коснётся: у прошедших этап
                        значок долга появится сразу, у стоящих на нём — при уходе.
                        Иначе предупреждение и доска показывают разные числа */}
                    <span className="ml-auto shrink-0 text-[10px] text-zinc-400 border border-zinc-700 rounded px-1">
                      {t.when === 'now' ? 'долг сразу' : 'при уходе с этапа'}
                    </span>
                    <span className="text-zinc-400 shrink-0">
                      {t.requirements.join('; ')}
                    </span>
                  </div>
                ))}
              </div>
              {/* Экран должен отвечать на «и что мне теперь делать»: без этого
                  список задач читается угрозой, и включать требование не хочется */}
              <div className="text-xs text-zinc-400 space-y-1 border-t border-zinc-800 pt-3">
                <div>
                  На вашу работу это не влияет: карточки переносятся как раньше.
                  Значок `⚠` на карточке появится у тех, кто этап уже прошёл;
                  у остальных — когда они с него уйдут.
                </div>
                <div>
                  Взявшись за такую задачу, агент либо выполнит требование, либо
                  отметит, что к этой задаче оно не относится, — и в обоих случаях
                  запишет это в задачу.
                </div>
                <div>Передумаете — снимите требование, и долг исчезнет: он не хранится, а считается.</div>
              </div>
              {error && <div className="text-sm text-rose-400">{error}</div>}
            </div>
            <div className="px-5 py-4 border-t border-zinc-800 flex justify-end gap-2">
              <button onClick={() => setGated(null)}
                      className="px-4 py-2 text-sm text-zinc-400 hover:text-zinc-200">
                Отмена
              </button>
              <button onClick={() => { setGated(null); save() }} disabled={busy}
                      className="px-4 py-2 text-sm font-medium bg-sky-600 hover:bg-sky-500 rounded-lg disabled:opacity-50">
                {busy ? 'Сохраняю…' : 'Включить требование'}
              </button>
            </div>
          </>
        ) : migrations ? (
          <>
            <div className="px-5 py-4 space-y-2">
              <div className="text-sm text-zinc-300">Выполненные миграции в проекте:</div>
              {migrations.map((m, i) => (
                <div key={i} className="text-sm text-emerald-300">✓ {m}</div>
              ))}
            </div>
            <div className="px-5 py-4 border-t border-zinc-800 flex justify-end">
              <button
                onClick={onClose}
                className="px-4 py-2 text-sm font-medium bg-sky-600 hover:bg-sky-500 rounded-lg"
              >
                OK
              </button>
            </div>
          </>
        ) : (
          <div className="flex min-h-0 flex-1">
            {/* Список вкладок слева: с ростом числа групп окно не удлиняется */}
            <nav className="w-44 shrink-0 border-r border-zinc-800 p-2 space-y-1 overflow-y-auto">
              {TABS.map((t) => (
                <button
                  key={t.key}
                  onClick={() => openTab(t.key)}
                  className={`w-full text-left px-3 py-2 rounded-lg text-sm ${
                    tab === t.key
                      ? 'bg-zinc-800 text-zinc-100'
                      : 'text-zinc-400 hover:text-zinc-200 hover:bg-zinc-800/50'
                  }`}
                >
                  {t.title}
                  <span className="block text-[10px] text-zinc-400">
                    {t.scope === 'project' ? 'проект' : 'глобально'}
                  </span>
                </button>
              ))}
            </nav>

            <div className="flex min-w-0 flex-1 flex-col">
        <div className="px-5 py-4 space-y-4 overflow-y-auto flex-1">
          {!config && !error && <div className="text-sm text-zinc-400">Загрузка…</div>}

          {config && (
            <>
              {/* Уровень влияния — словами, а не только подписью во вкладке:
                  «где это сохранится» пользователь спрашивает именно тут */}
              <div className="text-[11px] text-zinc-400">
                {SCOPE_NOTE[TABS.find((t) => t.key === tab)?.scope]}
              </div>

              {tab === 'board' && (
                <>
                  {/* Превью задачи. Границы приходят с бэкенда (card_limits) — он же
                      их и проверяет: числа, вписанные сюда руками, разъехались бы
                      с проверкой при первой правке диапазона */}
                  <div>
                    <span className={label}>Превью задачи на доске</span>
                    <div className="grid grid-cols-3 gap-3">
                      {[['card_title_size', 'Заголовок, px'],
                        ['card_title_lines', 'Строк заголовка'],
                        ['card_meta_size', 'Метаданные, px']].map(([key, title]) => {
                        const [low, high] = config.card_limits?.[key] || []
                        const value = config[key]
                        const bad = value !== '' && (Number(value) < low || Number(value) > high)
                        return (
                          <div key={key}>
                            <span className={label}>{title}</span>
                            <input
                              className={`${field} ${bad ? 'border-rose-500' : ''}`}
                              type="number"
                              min={low}
                              max={high}
                              value={value ?? ''}
                              onChange={(e) => set(key, e.target.value)}
                            />
                            <span className="block text-[11px] text-zinc-400 mt-1">
                              от {low} до {high}
                            </span>
                          </div>
                        )
                      })}
                    </div>
                    {/* Порог залежалости — тоже число с границами, но своё поле:
                        в ряду размеров оно читалось бы как ещё один «px».
                        Настройка проектная, в отличие от размеров: неделя без
                        движения в одном репозитории норма, в другом — беда */}
                    {(() => {
                      const [low, high] = config.card_limits?.card_stale_days || []
                      const value = config.card_stale_days
                      const number = Number(value)
                      const bad = value !== '' && (!Number.isInteger(number) || number < low || number > high)
                      const ageError = fieldErrors.card_stale_days
                      return (
                        <div className="mt-3">
                          <span className={label}>
                            Показывать возраст задачи после стольки дней в статусе
                          </span>
                          <input
                            className={`${field} ${bad ? 'border-rose-500' : ''}`}
                            type="number"
                            min={low}
                            max={high}
                            value={value ?? ''}
                            onChange={(e) => set('card_stale_days', e.target.value)}
                          />
                          <span className={`block text-[11px] mt-1 ${bad || ageError ? 'text-rose-400' : 'text-zinc-400'}`}>
                            {ageError || (bad
                              ? `Допустимо 0 или от 1 до ${high}`
                              : `возраст показывается нижней строкой превью; 0 — не показывать возраст, от 1 до ${high}`)}
                          </span>
                        </div>
                      )
                    })()}
                    {/* Свежесть — про минуты, а не про дни, поэтому поле своё.
                        Переключателя показа у неё нет: ноль минут и означает
                        «не подсвечивать» — два ответа на один вопрос спорили бы */}
                    {(() => {
                      const [low, high] = config.card_limits?.card_fresh_minutes || []
                      const value = config.card_fresh_minutes
                      const bad = value !== '' && (Number(value) < low || Number(value) > high)
                      return (
                        <div className="mt-3">
                          <span className={label}>
                            Подсвечивать задачи, которые правили последние столько минут
                          </span>
                          <input
                            className={`${field} ${bad ? 'border-rose-500' : ''}`}
                            type="number"
                            min={low}
                            max={high}
                            value={value ?? ''}
                            onChange={(e) => set('card_fresh_minutes', e.target.value)}
                          />
                          <span className="block text-[11px] text-zinc-400 mt-1">
                            видно, над чем работают прямо сейчас; 0 — не подсвечивать
                          </span>
                        </div>
                      )
                    })()}
                    {/* Метка типа — не размер, но живёт там же: это про то, что
                        видно на превью. По умолчанию включена */}
                    <label className="flex items-start gap-2 text-sm cursor-pointer select-none mt-3">
                      <input
                        type="checkbox"
                        checked={config.card_show_type !== false}
                        onChange={(e) => set('card_show_type', e.target.checked)}
                        className="mt-0.5 accent-sky-500"
                      />
                      <span>
                        Метка типа задачи
                        <div className="text-[11px] text-zinc-400">
                          кружок с буквой в правом верхнем углу превью; в открытой
                          задаче тип виден всегда
                        </div>
                      </span>
                    </label>
                    {/* Прогресс плана: тоже про то, что видно на превью, и тоже
                        включён по умолчанию. Полоска есть только у задач с
                        секцией «Чеклист» */}
                    <label className="flex items-start gap-2 text-sm cursor-pointer select-none mt-3">
                      <input
                        type="checkbox"
                        checked={config.card_show_progress !== false}
                        onChange={(e) => set('card_show_progress', e.target.checked)}
                        className="mt-0.5 accent-sky-500"
                      />
                      <span>
                        Прогресс плана работы
                        <div className="text-[11px] text-zinc-400">
                          полоска в середине нижней строки превью — у задач,
                          где агент завёл чеклист
                        </div>
                      </span>
                    </label>
                    {/* Пустая колонка занимает место, пока в ней ничего нет. Выключено
                        по умолчанию: колонка, пропавшая сама, читается как поломка,
                        поэтому прятать их — осознанный выбор человека */}
                    <label className="flex items-start gap-2 text-sm cursor-pointer select-none mt-3">
                      <input
                        type="checkbox"
                        checked={!!config.hide_empty_columns}
                        onChange={(e) => set('hide_empty_columns', e.target.checked)}
                        className="mt-0.5 accent-sky-500"
                      />
                      <span>
                        Сворачивать пустые колонки
                        <div className="text-[11px] text-zinc-400">
                          колонка без задач становится узкой полосой и разворачивается
                          сама, когда в ней появляется задача; любую другую сворачивает
                          клик по её шапке
                        </div>
                      </span>
                    </label>
                  </div>

                  {/* Источники уведомлений. Список приходит с бэкенда
                      (notice_kinds) — реестр видов живёт в службе, и второй
                      перечень здесь разошёлся бы с ним молча. Хранятся только
                      выключенные: вид, которого в настройках нет, говорит */}
                  <div className="mt-6">
                    <span className={label}>Всплывающие уведомления</span>
                    <div className="text-[11px] text-zinc-400 mb-2">
                      сообщения в правом верхнем углу доски: о чём говорить, а о чём молчать
                    </div>
                    {/* Время показа: границы приходят с бэкенда, он же их и
                        проверяет. Наведение мыши таймер останавливает при любом
                        значении, поэтому ноль здесь — не «мгновенно», а «ждать
                        крестика» */}
                    {/* Задержка простоя стоит рядом: её читает хук Claude Code
                        из того же глобального конфига. В проекте без этой среды
                        поля нет (`claudeOff`) */}
                    <div className="flex flex-wrap gap-x-6 mb-3">
                      {[
                        { key: 'notice_seconds', title: 'Показывать, сек',
                          zero: 'не гасить, пока не закроете' },
                        { key: 'notice_idle_minutes', title: 'Простой терминала, мин',
                          zero: 'звать сразу',
                          claude: true,
                          hint: 'Через сколько минут ожидания ввода в Claude Code '
                            + 'звать «Claude ждёт вашего ответа». Вопрос и запрос '
                            + 'разрешения зовут сразу.' },
                      ].filter((item) => !item.claude || !claudeOff).map((item) => {
                        const [low, high] = config[`${item.key}_range`] || []
                        const value = config[item.key]
                        const bad = value !== '' && (Number(value) < low || Number(value) > high)
                        return (
                          <div key={item.key} className="w-48">
                            <span
                              className={`${label} ${item.hint ? 'cursor-help' : ''}`}
                              title={item.hint}
                            >
                              {item.title}
                            </span>
                            <input
                              className={`${field} ${bad ? 'border-rose-500' : ''}`}
                              type="number"
                              min={low}
                              max={high}
                              value={value ?? ''}
                              onChange={(e) => set(item.key, e.target.value)}
                            />
                            <span className="block text-[11px] text-zinc-400 mt-1">
                              от {low} до {high}; 0 — {item.zero}
                            </span>
                          </div>
                        )
                      })}
                    </div>
                    {/* Три столбца: сам источник и две его настройки.
                        Подписи — заголовки столбцов, а не повтор в каждой
                        строке: одна и та же надпись трижды читается как три
                        разных пункта */}
                    <div className="grid w-max grid-cols-[auto_auto_auto] items-center gap-x-8 gap-y-2">
                      <span className="text-[11px] text-zinc-400">Источник</span>
                      <span
                        title={'Уведомления этого источника не гаснут по таймеру — '
                          + 'висят, пока не закроете крестиком. Пригодится, если '
                          + 'источник присылает их пачкой и стопку не успеть прочесть.'}
                        className="text-[11px] text-zinc-400 cursor-help"
                      >
                        ждут закрытия
                      </span>
                      <span
                        title={'Уведомления этого источника звучат коротким сигналом. '
                          + 'Браузер не пустит звук, пока вы ни разу не щёлкнули по '
                          + 'странице после её загрузки — первое уведомление в свежей '
                          + 'вкладке может прийти молча.'}
                        className="text-[11px] text-zinc-400 cursor-help"
                      >
                        звук
                      </span>
                      {(config.notice_kinds || []).map((source) => [
                        <label
                          key={`${source.kind}-on`}
                          className="flex items-center gap-2 text-sm cursor-pointer select-none"
                        >
                          <input
                            type="checkbox"
                            checked={(config.notice_sources || {})[source.kind] !== false}
                            onChange={(e) => set('notice_sources', {
                              ...(config.notice_sources || {}),
                              [source.kind]: e.target.checked,
                            })}
                            className="accent-sky-500"
                          />
                          <span>{source.label}</span>
                        </label>,
                        <label
                          key={`${source.kind}-sticky`}
                          title={'Уведомления этого источника не гаснут по таймеру — '
                            + 'висят, пока не закроете крестиком. Пригодится, если '
                            + 'источник присылает их пачкой и стопку не успеть прочесть.'}
                          className="flex justify-center cursor-pointer select-none"
                        >
                          <input
                            type="checkbox"
                            checked={!!(config.notice_sticky || {})[source.kind]}
                            onChange={(e) => set('notice_sticky', {
                              ...(config.notice_sticky || {}),
                              [source.kind]: e.target.checked,
                            })}
                            className="accent-sky-500"
                          />
                        </label>,
                        <label
                          key={`${source.kind}-sound`}
                          title={'Уведомления этого источника звучат коротким сигналом. '
                            + 'Браузер не пустит звук, пока вы ни разу не щёлкнули по '
                            + 'странице после её загрузки.'}
                          className="flex justify-center cursor-pointer select-none"
                        >
                          <input
                            type="checkbox"
                            checked={!!(config.notice_sound || {})[source.kind]}
                            onChange={(e) => set('notice_sound', {
                              ...(config.notice_sound || {}),
                              [source.kind]: e.target.checked,
                            })}
                            className="accent-sky-500"
                          />
                        </label>,
                      ])}
                    </div>
                    {/* Громкость одна на все источники: звук здесь — сигнал
                        «посмотри на доску», а не голос конкретного повода.
                        Регулятор не прячется, когда звук нигде не включён:
                        исчезнувший элемент выглядит поломкой, а погасший
                        объясняет сам себя подписью */}
                    {(() => {
                      const anySound = Object.values(config.notice_sound || {})
                        .some(Boolean)
                      const [low, high] = config.notice_volume_range || [0, 100]
                      const volume = config.notice_volume ?? 50
                      return (
                        <div className="mt-3 w-64">
                          <span className={label}>
                            Громкость{anySound ? ' \u2014 ' + volume + '%' : ''}
                          </span>
                          <input
                            type="range"
                            min={low}
                            max={high}
                            value={volume}
                            disabled={!anySound}
                            onChange={(e) => set('notice_volume', Number(e.target.value))}
                            onMouseUp={(e) => playNotice(Number(e.target.value))}
                            onKeyUp={(e) => playNotice(Number(e.target.value))}
                            onTouchEnd={(e) => playNotice(volume)}
                            className="w-full accent-sky-500 disabled:opacity-40"
                          />
                          <span className="block text-[11px] text-zinc-400 mt-1">
                            {anySound
                              ? 'общая для всех источников со звуком; отпустите ползунок — прозвучит сигнал'
                              : 'включите звук хотя бы одному источнику'}
                          </span>
                        </div>
                      )
                    })()}
                  </div>
                </>
              )}

              {/* Состав агентского окружения проверяется по выбранным средам:
                  выключенная среда молчит, включённая — требует полного набора */}
              {tab === 'agentic' && (
                <div>
                  <span className={label}>Среды агентов</span>
                  {/* Шаг между пунктами вкладки один — 20px. Под средой в него
                      вписана строка для отказа, поэтому место под неё не выделяется */}
                  <div className="space-y-0.5">
                    {[['claude', 'Claude Code', '.claude/skills · CLAUDE.md'],
                      ['opencode', 'OpenCode', '.opencode/commands · AGENTS.md'],
                      ['codex', 'Codex', '.codex/skills · .codex/hooks.json · AGENTS.md']].map(
                      ([key, title, where]) => (
                        <div key={key}>
                        <label className="flex items-start gap-2 text-sm cursor-pointer select-none">
                          <input
                            type="checkbox"
                            checked={!!config.harnesses?.[key]}
                            onChange={(e) => set('harnesses', {
                              ...(config.harnesses || {}), [key]: e.target.checked,
                            })}
                            className="mt-0.5 accent-sky-500"
                          />
                          <span>
                            {title}
                            <div className="text-[11px] text-zinc-400">{where}</div>
                          </span>
                        </label>
                        {/* Поле есть у сред, которые Taskmark умеет запускать сам */}
                        {key !== 'opencode' && (
                          <label className="ml-5 mt-0.5 flex items-center gap-1.5 text-[11px] text-zinc-400"
                            title="Имя программы из PATH или полный путь. Личная настройка этой машины для всех проектов. Пусто — штатная команда.">
                            команда запуска harness
                            <input value={config.launch_commands?.[key] || ''}
                              aria-label={`Команда запуска ${title}`}
                              placeholder={`${key} или полный путь`}
                              aria-invalid={!!fieldErrors[`launch_commands.${key}`]}
                              aria-describedby={fieldErrors[`launch_commands.${key}`] ? `launch-error-${key}` : undefined}
                              onChange={(e) => set('launch_commands', {
                                ...(config.launch_commands || {}), [key]: e.target.value,
                              })}
                              className="min-w-0 flex-1 max-w-xs rounded border border-zinc-700 bg-zinc-900 px-1.5 py-0.5 font-mono text-zinc-200 focus:outline-none focus:border-sky-500" />
                          </label>
                        )}
                        <div id={`launch-error-${key}`} className="ml-5 mt-0.5 min-h-4 text-[11px] leading-4 text-rose-400">
                          {fieldErrors[`launch_commands.${key}`]}
                        </div>
                        </div>
                      ))}
                  </div>
                  {typeof config.autonomy_enabled === 'boolean' && (
                    <label className="flex items-start gap-2 text-sm cursor-pointer select-none mt-0.5">
                      <input type="checkbox" checked={config.autonomy_enabled}
                        onChange={(e) => set('autonomy_enabled', e.target.checked)}
                        className="mt-0.5 accent-sky-500" />
                      <span className="min-w-0 [overflow-wrap:anywhere]">
                        <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
                          Автономный режим
                          <span className="rounded bg-sky-500/15 px-1.5 py-0.5 text-xs text-sky-300">
                            Ранний доступ
                          </span>
                        </span>
                        <span className="block text-[11px] text-zinc-400">
                          Чат поручает задачи отдельным агентам: одну или всю очередь. Доступен в Codex и Claude Code.
                        </span>
                        <span className="mt-1 block text-[11px] leading-4 text-white">
                          Сейчас режим бесплатный. Позже он может стать платным, доска останется бесплатной.
                        </span>
                      </span>
                    </label>
                  )}
                  {typeof enabled === 'boolean' && (
                    <div className="ml-6 mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] font-normal text-zinc-400 break-words">
                      {!integration && (
                        <select id="autonomy-branch" aria-label="Ветка для поручений" value={branch} disabled={!enabled}
                          onChange={e => set('autonomy_branch', e.target.value)}
                          className="w-52 max-w-full rounded border border-zinc-700 bg-zinc-900 p-1 disabled:opacity-50">
                          <option value="">Выберите ветку для поручений</option>
                          {branches.map(name => <option key={name} value={name}>{name}</option>)}
                        </select>
                      )}
                      <div className="grid min-w-0 max-w-full flex-auto basis-48">
                        {/* На узком экране учитываем перенос итоговой подписи и во время проверки. */}
                        {(!enabled || !readiness) && <span aria-hidden="true"
                          className="invisible col-start-1 row-start-1 min-w-0">
                          {previousError || branchMessage}
                          {previousError && <>{' '}<span className="inline-block">Повторить проверку</span></>}
                          {offerBranch && <span className="ml-1 inline-block max-w-full">Использовать «{suggested}»</span>}
                        </span>}
                        <div className="col-start-1 row-start-1 min-w-0" aria-live="polite">
                          {!enabled && 'Автономный режим выключен.'}
                          {enabled && !readiness && 'Проверяем Git и папку задач…'}
                          {enabled && readiness?.ready && <span className="text-emerald-400">{branchMessage}</span>}
                          {enabled && readiness?.error && <>
                            <span className="text-amber-400">{readiness.error}</span>{' '}
                            <button className="text-sky-400 hover:underline" onClick={() => setRetry(n => n + 1)}>
                              Повторить проверку
                            </button>
                          </>}
                          {enabled && readiness && !readiness.ready && !readiness.error && branchMessage}
                          {offerBranch && (
                            <button disabled={!enabled || !readiness} className="ml-1 max-w-full text-sky-400 disabled:opacity-50"
                              onClick={() => set('autonomy_branch', suggested)}>
                              Использовать «{suggested}»
                            </button>
                          )}
                        </div>
                      </div>
                      {integration && <button className="text-sky-400 hover:underline"
                        onClick={() => goToBranch('release', 'integration-branch')}>Изменить</button>}
                    </div>
                  )}
                  {/* Среда сама сообщает, ждёт ли она человека. У выключенного режима
                      место строки сохраняется, чтобы настройки ниже не сдвигались */}
                  {typeof enabled === 'boolean' && (config.approval_checks || [])
                    .filter(({ harness, automatic }) => automatic !== true && config.harnesses?.[harness])
                    .map(({ harness, name, automatic }) => (
                      <div key={harness} aria-hidden={!enabled} className={`ml-6 mt-1 text-[11px] leading-4 ${
                        automatic === false ? 'text-amber-400' : 'text-zinc-400'} ${enabled ? '' : 'invisible'}`}>
                        {name} {automatic === false ? 'будет' : 'может'} ждать вашего разрешения на команды.{' '}
                        {onOpenHelp && (
                          <button className="text-sky-400 hover:underline"
                            onClick={() => onOpenHelp('autonomy#настройка-разрешений')}>Как сделать автономнее</button>
                        )}
                      </div>
                    ))}
                  {/* Волт — часть окружения, а не среда: спрашивается тем же
                      диалогом, но передумать можно только здесь */}
                  <label className="flex items-start gap-2 text-sm cursor-pointer select-none mt-5">
                    <input
                      type="checkbox"
                      checked={!!config.vault}
                      onChange={(e) => set('vault', e.target.checked)}
                      className="mt-0.5 accent-sky-500"
                    />
                    <span>
                      Knowledge Vault
                      <div className="text-[11px] text-zinc-400">
                        vault/ — внешняя память проекта: скилл write-vault, шаблоны заметок,
                        блоки про волт в скиллах и правилах
                      </div>
                    </span>
                  </label>
                  {/* Ходить ли агенту в чужой форж — решение человека: наличие
                      MCP-инструмента об этом не говорит */}
                  <label className="flex items-start gap-2 text-sm cursor-pointer select-none mt-5">
                    <input
                      type="checkbox"
                      checked={!!config.review_sources}
                      onChange={(e) => set('review_sources', e.target.checked)}
                      className="mt-0.5 accent-sky-500"
                    />
                    <span>
                      Внешние источники ревью
                      <div className="text-[11px] text-zinc-400">
                        скилл review-task берёт предмет из merge request через
                        MCP-инструменты окружения; выключено — этих шагов в скилле нет
                      </div>
                    </span>
                  </label>
                  {/* Согласование результата до кода меняет порядок работы —
                      включает его человек, а не поставка */}
                  <label className="flex items-start gap-2 text-sm cursor-pointer select-none mt-5">
                    <input
                      type="checkbox"
                      checked={!!config.scenarios}
                      onChange={(e) => set('scenarios', e.target.checked)}
                      className="mt-0.5 accent-sky-500"
                    />
                    <span>
                      Сценарии до кода
                      <div className="text-[11px] text-zinc-400">
                        скилл scenarios: агент описывает результат задачи сценариями
                        КОГДА/ТОГДА и согласует их до кода, при сдаче — трасса к тестам
                        {onOpenHelp && (
                          <button type="button" className="ml-1 text-sky-500 hover:text-sky-400"
                                  onClick={(e) => { e.preventDefault(); onOpenHelp('agentic#сценарии-до-кода') }}>
                            подробнее
                          </button>
                        )}
                      </div>
                    </span>
                  </label>
                  <div className="text-[11px] text-zinc-400 mt-5">
                    Недостающее развернётся кнопками на баннере. Скиллы лежат одной
                    копией, пока средам хватает общего каталога: OpenCode читает
                    и .claude/skills. Codex её не читает — с ним появляется вторая
                    копия в .codex/skills
                    {onOpenHelp && (
                      <button className="ml-1 text-sky-500 hover:text-sky-400"
                              onClick={() => onOpenHelp('agentic')}>подробнее</button>
                    )}
                  </div>
                </div>
              )}

              {tab === 'lifecycle' && (
                <>
                  {/* Перетаскивание — правило движения задач, поэтому живёт рядом
                      с маршрутом, а не среди свойств внешнего вида */}
                  <label className="flex items-center gap-2 text-sm cursor-pointer select-none">
                    <input
                      type="checkbox"
                      checked={!!config.dnd_full_board}
                      onChange={(e) => set('dnd_full_board', e.target.checked)}
                      className="accent-sky-500"
                    />
                    DnD по всей доске (иначе мышью — только приём задач ↔ очередь)
                  </label>

                  {/* Удаление необратимо и трогает файлы пользователя, поэтому
                      выключено по умолчанию: крестика на карточках просто нет */}
                  <label className="flex items-start gap-2 text-sm cursor-pointer select-none">
                    <input
                      type="checkbox"
                      checked={!!config.delete_tasks}
                      onChange={(e) => set('delete_tasks', e.target.checked)}
                      className="mt-0.5 accent-sky-500"
                    />
                    <span>
                      Удаление задач крестиком
                      <div className="text-[11px] text-zinc-400">
                        крестик в углу превью убирает задачу с доски и удаляет её файл;
                        спрашивает подтверждение
                      </div>
                    </span>
                  </label>

                  {pipeline && (
                    <div className="border-t border-zinc-800 pt-4">
                      <div className="text-sm font-medium mb-2">Жизненный цикл задачи</div>
                      <PipelineEditor
                        pipeline={pipeline.pipeline}
                        actions={pipeline.actions}
                        catalog={catalog}
                        sources={sources}
                        requires={requiresOverride ?? config.requires ?? {}}
                        predicates={config.predicates}
                        telegram={!!config.telegram}
                        onOpenHelp={onOpenHelp}
                        onChange={({ pipeline: next, actions: nextActions, statuses,
                                     requires, assigneeStatuses: nextAssignees,
                                     notifyStatuses: nextNotify }) => {
                          setPipelineState({ pipeline: next, actions: nextActions })
                          if (statuses !== undefined) setStatusesOverride(statuses)
                          if (requires !== undefined) setRequiresOverride(requires)
                          if (nextAssignees !== undefined) setAssigneeStatuses(nextAssignees)
                          if (nextNotify !== undefined) setNotifyStatuses(nextNotify)
                        }}
                      />
                    </div>
                  )}
                </>
              )}

              {/* Скрипт выпуска пишет пользователь, и его может не быть вовсе —
                  поэтому отдельная вкладка, а не поле среди свойств проекта */}
              {tab === 'release' && (
                <div>
                  <span className={label}>Скрипт выпуска версии</span>
                  <input
                    className={field}
                    placeholder="не настроен"
                    value={config.release_script || ''}
                    onChange={(e) => set('release_script', e.target.value)}
                  />
                  <div className="text-[11px] text-zinc-400 mt-1">
                    Путь к вашему скрипту в проекте, например <code>tools/release.py</code>.
                    Пусто — подготовка выпуска доводится до changelog, а выпускаете вы сами.
                    {onOpenHelp && (
                      <button
                        className="ml-1 text-sky-500 hover:text-sky-400"
                        onClick={() => onOpenHelp('release#свой-скрипт-выпуска')}
                      >
                        подробнее
                      </button>
                    )}
                  </div>

                  <span className={`${label} mt-4`}>Интеграционная ветка</span>
                  <select id="integration-branch" aria-label="Интеграционная ветка" className={field}
                    value={integration} onChange={(e) => {
                      if (!e.target.value) setPreviousBranch(integration)
                      set('integration_branch', e.target.value)
                    }}>
                    <option value="">Не настроена</option>
                    {integration && !branches.includes(integration) &&
                      <option disabled value={integration}>{integration} (недоступна)</option>}
                    {branches.map(name => <option key={name} value={name}>{name}</option>)}
                  </select>
                  {enabled && !integration && (!branch || readiness?.error) && (
                    <div className="mt-1 text-[11px] text-amber-400">
                      Для сохранения с включённой автономностью нужна доступная ветка для поручений.{' '}
                      <button className="text-sky-400 hover:underline"
                        onClick={() => goToBranch('agentic', 'autonomy-branch')}>Выбрать в «Агентах»</button>
                    </div>
                  )}
                  <div className="text-[11px] text-zinc-400 mt-1">
                    Ветка, куда коммитится проверенное. В выпуск попадают только коммиты
                    отобранных задач. При выборе «Не настроена» выпускается вся текущая ветка
                    без отбора коммитов задач.
                    {onOpenHelp && (
                      <button
                        className="ml-1 text-sky-500 hover:text-sky-400"
                        onClick={() => onOpenHelp('release#интеграционная-ветка')}
                      >
                        подробнее
                      </button>
                    )}
                  </div>
                </div>
              )}

              {tab === 'telegram' && (
                <>
                  {/* Три шага, а не инструкция простынёй: каждый говорит, что
                      сделать, и отвечает, сделано ли. Длинный текст — в справке */}
                  <label className="flex items-center gap-2 text-sm">
                    <input
                      type="checkbox"
                      className="accent-sky-500"
                      checked={!!config.telegram}
                      onChange={(e) => set('telegram', e.target.checked)}
                    />
                    Заводить задачи из чата
                  </label>

                  {config.telegram && autostart && !autostart.enabled && (
                    <div className="text-[11px] text-amber-400/90 border border-amber-900/40 bg-amber-950/20 rounded-lg px-3 py-2">
                      Taskmark не запускается при входе в систему. Пока он выключен,
                      задачи из чата не заводятся, а телеграм хранит непрочитанное
                      около суток
                      {autostart.supported ? (
                        <button
                          onClick={() => toggleAutostart(true)}
                          disabled={busy}
                          className="ml-1 text-sky-400 hover:text-sky-300"
                        >
                          Включить автозапуск
                        </button>
                      ) : (
                        <button
                          onClick={() => openTab('tool')}
                          className="ml-1 text-sky-400 hover:text-sky-300"
                        >
                          Как включить
                        </button>
                      )}
                      {autostartDraft === true && (
                        <div className="mt-1">Автозапуск включится после «Сохранить».</div>
                      )}
                    </div>
                  )}

                  {config.telegram && (
                    <>
                      <div className="border-t border-zinc-800 pt-4">
                        <span className={label}>1. Бот</span>
                        <div className="flex gap-2">
                          <input
                            className={field}
                            type="password"
                            placeholder="токен от @BotFather"
                            value={config.telegram_token || ''}
                            onChange={(e) => set('telegram_token', e.target.value)}
                          />
                          <button
                            onClick={checkTelegram}
                            disabled={botChecking}
                            className="px-3 py-2 text-sm bg-zinc-800 hover:bg-zinc-700 border border-zinc-700 rounded-lg shrink-0 disabled:opacity-50"
                          >
                            {botChecking ? 'Проверяю…' : 'Проверить'}
                          </button>
                        </div>
                        {botName && (
                          <div className="text-[11px] text-emerald-400 mt-1">@{botName} на связи</div>
                        )}
                        {botError && (
                          <div className="text-[11px] text-rose-400 mt-1">{botError}</div>
                        )}
                        <div className="text-[11px] text-zinc-400 mt-1">
                          У @BotFather: /newbot → выключить Group Privacy → добавить бота в чат
                          {onOpenHelp && (
                            <button
                              onClick={() => onOpenHelp('telegram#как-включить')}
                              className="ml-1 text-sky-500 hover:text-sky-400"
                            >
                              Подробнее
                            </button>
                          )}
                        </div>
                        {/* Кликается сама галочка с подписью, а не полоса во всю
                            ширину: промах мимо текста не должен переключать путь */}
                        <label className="inline-flex items-center gap-2 text-sm mt-3 cursor-pointer">
                          <input
                            type="checkbox"
                            checked={!routeOff}
                            onChange={(e) => set('telegram_route', e.target.checked)}
                            className="accent-sky-500"
                          />
                          Свой путь до Telegram
                        </label>
                        <div className="text-[11px] text-zinc-400">
                          прокси и свой адрес Bot API. Снимите — бот пойдёт
                          напрямую, а адреса останутся на месте
                        </div>
                        <div className={routeOff ? 'opacity-40' : ''}>
                          <div className="relative mt-2">
                            <input
                              className={`${field} ${proxySecret ? 'pr-10' : ''}`}
                              placeholder="прокси: socks5://хост:порт — если Telegram недоступен напрямую"
                              disabled={routeOff}
                              value={proxyOpen ? proxyText : maskProxy(proxyText)}
                              onFocus={() => setProxyFocus(true)}
                              onBlur={() => setProxyFocus(false)}
                              onChange={(e) => set('telegram_proxy', e.target.value)}
                            />
                            {/* Глазок показывает пароль, пока его держат: снятая
                                на секунду маска не остаётся снятой насовсем.
                                Фокус у поля не отбираем — иначе показ выбрасывал
                                бы человека из строки, которую он правит */}
                            {proxySecret && !routeOff && (
                              <button
                                type="button"
                                tabIndex={-1}
                                title="Показать пароль, пока держите"
                                onMouseDown={(e) => { e.preventDefault(); setProxyPeek(true) }}
                                onMouseUp={() => setProxyPeek(false)}
                                onMouseLeave={() => setProxyPeek(false)}
                                onTouchStart={() => setProxyPeek(true)}
                                onTouchEnd={() => setProxyPeek(false)}
                                className="absolute right-2 top-1/2 -translate-y-1/2 text-zinc-400 hover:text-zinc-300"
                              >
                                <svg viewBox="0 0 16 16" className="w-4 h-4" fill="none" stroke="currentColor" strokeWidth="1.5">
                                  <path d="M1.5 8s2.4-4.5 6.5-4.5S14.5 8 14.5 8 12.1 12.5 8 12.5 1.5 8 1.5 8Z" />
                                  <circle cx="8" cy="8" r="2" />
                                </svg>
                              </button>
                            )}
                          </div>
                          <input
                            className={`${field} mt-2`}
                            placeholder="свой адрес Bot API: https://ваш.домен — вместо api.telegram.org"
                            disabled={routeOff}
                            value={config.telegram_api_root || ''}
                            onChange={(e) => set('telegram_api_root', e.target.value)}
                          />
                        </div>
                      </div>

                      <div className="border-t border-zinc-800 pt-4">
                        <span className={label}>2. Ваш ник в телеграме</span>
                        <input
                          className={field}
                          placeholder="ivanov"
                          value={config.telegram_username || ''}
                          onChange={(e) => set('telegram_username', e.target.value)}
                        />
                        <div className="text-[11px] text-zinc-400 mt-1">
                          Задача заводится, только если тегнули вас
                        </div>
                      </div>

                      <div className="border-t border-zinc-800 pt-4">
                        <span className={label}>3. Из какого чата — в какой проект</span>
                        {visibleChats().length === 0 ? (
                          <div className="text-[11px] text-zinc-400">
                            Чатов пока не видно. Бот узнаёт о чате, когда в нём пишут, —
                            отправьте туда любое сообщение, и чат появится в списке
                          </div>
                        ) : (
                          <>
                          {/* Карточка на чат, а не таблица из двух колонок: в широком
                              окне колонки разъезжаются к краям, и без линеек строка
                              перестаёт читаться как одно целое */}
                          <div className="space-y-2">
                            {visibleChats().map((chat) => {
                              const [main, ...extra] = chatBinding(chat.id)
                              return (
                                <div
                                  key={chat.id}
                                  className="rounded-lg border border-zinc-800 bg-zinc-900/40 p-3"
                                >
                                  <div className="text-sm text-zinc-200 truncate">
                                    {chat.title || `Чат ${chat.id}`}
                                  </div>
                                  <div className="flex items-center gap-2 mt-2">
                                    <span className="text-[11px] text-zinc-400 shrink-0">
                                      задачи отсюда →
                                    </span>
                                    <select
                                      className={`${narrowField} flex-1 min-w-0`}
                                      value={main || ''}
                                      onChange={(e) => bindChat(chat.id, e.target.value)}
                                    >
                                      <option value="">не заводить</option>
                                      {projectNames.map((name) => (
                                        <option key={name} value={name}>{name}</option>
                                      ))}
                                    </select>
                                  </div>
                                  {/* Ещё проекты — только когда есть из чего выбирать:
                                      у большинства чат ведёт в один, и лишний ряд
                                      кнопок им ни о чём не говорит */}
                                  {main && projectNames.length > 1 && (
                                    <div className="flex flex-wrap items-center gap-1 mt-2">
                                      <span className="text-[11px] text-zinc-400 mr-1">
                                        и по суффиксу:
                                      </span>
                                      {projectNames.filter((name) => name !== main).map((name) => (
                                        <button
                                          key={name}
                                          onClick={() => toggleExtraProject(chat.id, name)}
                                          className={`px-2 py-0.5 text-[11px] rounded-full border ${
                                            extra.includes(name)
                                              ? 'bg-sky-900/40 border-sky-700 text-sky-200'
                                              : 'border-zinc-700 text-zinc-400 hover:text-zinc-300'
                                          }`}
                                        >
                                          {name}
                                        </button>
                                      ))}
                                    </div>
                                  )}
                                </div>
                              )
                            })}
                          </div>
                          {visibleChats().some((chat) => chatBinding(chat.id).length > 1) && (
                            <div className="text-[11px] text-zinc-400 mt-2">
                              В основной проект задача идёт без уточнения, в остальные — через
                              #{config.telegram_tag || 'задача'}-Имя
                            </div>
                          )}
                          </>
                        )}
                        <div className="text-[11px] text-zinc-400 mt-2">
                          Сообщение в чате: #{config.telegram_tag || 'задача'} Текст задачи @
                          {config.telegram_username || 'ваш_ник'}
                        </div>
                      </div>

                      {/* Напоминание — про срок, а не про заведение задач, поэтому
                          отдельным шагом. Границ несколько: одно окно обслуживает
                          только один горизонт, а лестница даёт задаче ровно те
                          границы, которые она реально пересекает. Пустое поле и
                          есть выключатель — переключатель рядом спорил бы с ним */}
                      <div className="border-t border-zinc-800 pt-4">
                        <span className={label}>4. Напоминать о сроке за столько дней</span>
                        {/* Три поля, а не строка через запятую: границ немного и
                            все они — маленькие целые числа, то есть ровно то, что
                            набирают крутилкой. Пустое поле означает «этой границы
                            нет» — так одна и та же клетка отвечает и за значение,
                            и за отказ от него */}
                        {(() => {
                          // Одиночное число — форма прежних версий: показываем
                          // его границей, а не пустотой «напоминаний нет»
                          const saved = config.telegram_due_days
                          const ladder = Array.isArray(saved)
                            ? saved : (saved ? [saved] : [])
                          const at = (i) => ladder[i] ?? ''
                          const put = (i, value) => {
                            const next = [at(0), at(1), at(2)]
                            next[i] = value === '' ? '' : Number(value)
                            set('telegram_due_days', next)
                          }
                          return (
                            <div className="flex items-center gap-2">
                              {[0, 1, 2].map((i) => (
                                <input
                                  key={i}
                                  className={`${narrowField} w-20`}
                                  type="number"
                                  min={1}
                                  max={365}
                                  placeholder="—"
                                  value={at(i)}
                                  onChange={(e) => put(i, e.target.value)}
                                />
                              ))}
                            </div>
                          )
                        })()}
                        <div className="text-[11px] text-zinc-400 mt-1">
                          бот напомнит в чат по задачам, заведённым оттуда, и тегнет
                          причастных. Задача проходит только те границы, до которых
                          дожила: на две недели — все три, на день — последнюю.
                          Очистите поле, чтобы убрать границу; все пустые — не
                          напоминать вовсе
                        </div>
                      </div>

                      <div className="border-t border-zinc-800 pt-4">
                        <span className={label}>5. Повторять напоминание о просрочке</span>
                        <select
                          className={`${narrowField} w-48`}
                          value={config.telegram_overdue_repeat || 'daily'}
                          onChange={(e) => set('telegram_overdue_repeat', e.target.value)}
                        >
                          <option value="daily">раз в день</option>
                          <option value="weekly">раз в неделю</option>
                          <option value="once">только один раз</option>
                        </select>
                        <div className="text-[11px] text-zinc-400 mt-1">
                          бот пишет со следующего дня после срока. Перенесённый
                          срок начинает новую серию напоминаний
                        </div>
                      </div>
                    </>
                  )}
                </>
              )}

              {tab === 'tool' && (
                <>
                  {/* Полей с именами системных артефактов здесь нет и не должно
                      быть: `board.md`, `create_task.py`, `set_status.py`, `logs/` —
                      константы поставки, а не настройка. Переименование доезжало до
                      данных, но не до текстов скиллов и правил, где эти имена
                      зашиты, — и человек получал агента, зовущего несуществующий
                      файл. Значения живут в `DEFAULTS` (backend/config.py) */}
                  <div>
                    <span className={label}>Порт (применится после перезапуска сервера)</span>
                    <input
                      className={field}
                      type="number"
                      value={config.port}
                      onChange={(e) => set('port', e.target.value)}
                    />
                  </div>

                  {autostart && (
                    <div className="border-t border-zinc-800 pt-4">
                      <span className={label}>Автозапуск</span>
                      {autostart.supported ? (
                        <>
                          <label className="flex items-center gap-2 text-sm">
                            <input
                              type="checkbox"
                              className="accent-sky-500"
                              checked={autostartDraft ?? !!autostart.enabled}
                              disabled={busy}
                              onChange={(e) => toggleAutostart(e.target.checked)}
                            />
                            Запускать при входе в систему
                          </label>
                          <div className="text-[11px] text-zinc-400 mt-1">
                            Пока Taskmark не запущен, фоновое не работает: ни проверка
                            обновлений, ни задачи из чата
                          </div>
                          {autostartDraft !== null && (
                            <div className="text-[11px] text-zinc-400 mt-1">
                              Изменение автозапуска применится после «Сохранить».
                            </div>
                          )}
                          {autostart.warning && (
                            <div role="status" className="text-[11px] text-amber-400 mt-2">
                              {autostart.warning}
                            </div>
                          )}
                          {autostart.stale && (
                            <div className="text-[11px] text-amber-400 mt-2">
                              Запись автозагрузки ведёт в другую папку — при входе в
                              систему запустится не этот Taskmark
                              <button
                                onClick={() => toggleAutostart(true, true)}
                                disabled={busy}
                                className="ml-1 text-sky-500 hover:text-sky-400"
                              >
                                Обновить запись
                              </button>
                            </div>
                          )}
                        </>
                      ) : (
                        <div className="text-[11px] text-zinc-400">{autostart.hint}</div>
                      )}
                    </div>
                  )}

                  <div className="border-t border-zinc-800 pt-4">
                    <span className={label}>Сервер</span>
                    <div className="flex gap-2">
                      <button
                        onClick={restartServer}
                        className="px-3 py-2 text-sm bg-zinc-800 hover:bg-zinc-700 border border-zinc-700 rounded-lg"
                      >
                        Перезапустить
                      </button>
                      <button
                        onClick={stopServer}
                        className="px-3 py-2 text-sm bg-zinc-800 hover:bg-rose-900/40 border border-zinc-700 hover:border-rose-800 rounded-lg"
                      >
                        Остановить
                      </button>
                    </div>
                    <div className="text-[11px] text-zinc-400 mt-1">
                      Перезапуск применяет смену порта и перечитывает конфиги
                    </div>
                    <a
                      href="/docs"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-block mt-2 text-sm text-sky-500 hover:text-sky-400"
                    >
                      Документация API
                    </a>
                  </div>
                </>
              )}
            </>
          )}

        </div>

        {/* Кнопки сохранения общие для всех вкладок: конфиг уходит целиком,
            и «сохранил на одной вкладке, потерял на другой» невозможно */}
        <div className="px-5 py-4 border-t border-zinc-800 flex items-center justify-end gap-2">
          {/* Вне прокрутки: отказ виден с любого места формы */}
          {error && <div role="alert" className="mr-auto min-w-0 break-words text-[11px] text-rose-400">{error}</div>}
          <button onClick={onClose} className="px-4 py-2 text-sm text-zinc-400 hover:text-zinc-200">
            Отмена
          </button>
          <button
            onClick={check}
            disabled={busy || !config || (needsCheck && !readiness?.ready)}
            className="px-4 py-2 text-sm font-medium bg-sky-600 hover:bg-sky-500 disabled:opacity-50 rounded-lg"
          >
            {busy ? 'Сохраняю…' : 'Сохранить'}
          </button>
        </div>
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
