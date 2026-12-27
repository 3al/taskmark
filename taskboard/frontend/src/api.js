// Клиент API Taskmark

// Проект этой вкладки: называется в каждом запросе. «Активный» в реестре один
// на машину и переключается из любой вкладки — опираться на него значило бы
// писать туда, куда смотрит соседняя (TASK-071)
let tabProject = null
let onUnknownProject = null

export function setTabProject(name) { tabProject = name || null }
export function getTabProject() { return tabProject }
// Проект вкладки убрали из списка: решает App, куда ей теперь смотреть
export function handleUnknownProject(handler) { onUnknownProject = handler }

function withProject(url) {
  if (!tabProject || !url.startsWith('/api/')) return url
  const [path, query = ''] = url.split('?')
  const params = new URLSearchParams(query)
  if (!params.has('project')) params.set('project', tabProject)
  return `${path}?${params}`
}

async function request(url, options = {}) {
  const res = await fetch(withProject(url), {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  })
  if (!res.ok) {
    let detail = res.statusText
    let payload = null
    try {
      const data = await res.json()
      payload = data.detail
      detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)
    } catch { /* игнорируем */ }
    const error = new Error(detail)
    // Структурированный отказ (например, «нужно подтверждение переноса»)
    // должен доезжать до места вызова, а не превращаться в текст ошибки
    if (payload && typeof payload === 'object') {
      error.code = payload.code
      error.message = payload.message || detail
      error.details = payload
    }
    if (error.code === 'unknown_project') onUnknownProject?.(tabProject)
    throw error
  }
  return res.json()
}

function sendDispatch(id, project, operation, payload) {
  return request(`/api/dispatch/${encodeURIComponent(id)}/${operation}?project=${encodeURIComponent(project || '')}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Taskmark-Dispatch': 'board' },
    body: JSON.stringify(payload),
  })
}

export const api = {
  health: () => request('/api/health'),
  board: () => request('/api/board'),
  task: (id) => request(`/api/task/${id}`),
  transfer: (data) => request('/api/dispatch/transfer', {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Taskmark-Dispatch': 'board' },
    body: JSON.stringify(data),
  }),
  dispatchOverview: (signal) => request('/api/dispatch/overview', { signal }),
  wakeDispatch: () => request('/api/dispatch/wake', { method: 'POST' }),
  cancelLimit: (id, project, payload) => sendDispatch(id, project, 'cancel-limit', payload),
  dispatch: (id, project, signal) => request(`/api/dispatch/${encodeURIComponent(id)}?project=${encodeURIComponent(project || '')}`, { signal }),
  dispatchReply: (id, project, payload) => sendDispatch(id, project, 'reply', payload),
  dispatchMessage: (id, project, payload) => sendDispatch(id, project, 'message', payload),
  brainstorm: (id, project, signal) =>
    request(`/api/brainstorm/${encodeURIComponent(id)}?project=${encodeURIComponent(project)}`,
            { signal }),
  brainstorms: (project, signal) =>
    request(`/api/brainstorm?project=${encodeURIComponent(project)}`, { signal }),
  projects: () => request('/api/projects'),
  registerProject: (tasksDir, name) =>
    request('/api/projects', {
      method: 'POST',
      body: JSON.stringify({ tasks_dir: tasksDir, name: name || null }),
    }),
  activateProject: (name) =>
    request('/api/projects/activate', { method: 'POST', body: JSON.stringify({ name }) }),
  removeProject: (name) => request(`/api/projects/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  createTask: (payload) => request('/api/tasks', { method: 'POST', body: JSON.stringify(payload) }),
  // confirm — стоящую задачу берут в работу: без признака сервер откажет;
  // reason — причина съезда с маршрута (отмены), без неё он тоже откажет
  moveTask: (id, toSection, position = null, afterTaskId = null, group = null,
             confirm = false, reason = null) =>
    request(`/api/tasks/${id}/move`, {
      method: 'POST',
      body: JSON.stringify({ to_section: toSection, position,
                             after_task_id: afterTaskId, group, confirm, reason }),
    }),
  // С каким долгом задача окажется в разделе: спрашивается до переноса, чтобы
  // цену движения человек видел заранее. Вопрос, а не действие — ничего не пишет
  moveDebt: (id, toSection) =>
    request(`/api/tasks/${id}/move-debt?section=${encodeURIComponent(toSection)}`),
  // Подтверждение требований этапа человеком: только предикат confirm — он и
  // означает «человек сказал». Остальное закрывается работой, а не нажатием
  confirmRequirements: (id, ids, section = null) =>
    request(`/api/tasks/${id}/confirm`, {
      method: 'POST', body: JSON.stringify({ ids, section }),
    }),
  // Подпапки каталога для выбора корня проекта мышью: путь к папке браузер не
  // отдаёт, поэтому файловую систему показывает сервер
  browseDirs: (path = '') => request(`/api/fs/dirs?path=${encodeURIComponent(path)}`),
  ensureQueue: () => request('/api/queue/ensure', { method: 'POST' }),
  // Разделы под статусы маршрута, которых нет на доске: без них у статуса
  // нет колонки, а задача в нём на доске не показывается
  ensureSections: () => request('/api/board/sections/ensure', { method: 'POST' }),
  repairPlan: () => request('/api/board/repair'),
  repairApply: () => request('/api/board/repair', { method: 'POST' }),
  scaffold: (options) => request('/api/scaffold', { method: 'POST', body: JSON.stringify(options) }),
  // Дописывает в требования проекта исключения по типу задачи, появившиеся
  // в поставке позже. Правит только их — остальное в requires писал человек
  applyRequiresExceptions: () => request('/api/requires/exceptions', { method: 'POST' }),
  // Отмечает типы просмотренными. Ничего не настраивает: требования правит
  // человек, а отметка лишь гасит повторный вопрос
  markTypesReviewed: () => request('/api/requires/types-reviewed', { method: 'POST' }),
  agenticStale: () => request('/api/agentic/stale'),
  agenticDiff: (part, name) =>
    request(`/api/agentic/diff?part=${encodeURIComponent(part)}&name=${encodeURIComponent(name)}`),
  // Исход расхождения выбирает пользователь: merge — слить, template — взять
  // шаблон, keep — оставить свою версию (файл не трогаем, элемент затихает)
  // Удаление лишнего: скилла выключенной возможности и его обёртки opencode.
  // Отдельно от resolve — там три исхода расхождения, здесь файла быть не должно
  agenticRemove: (part, name) =>
    request('/api/agentic/remove', {
      method: 'POST', body: JSON.stringify({ part, name }),
    }),
  agenticResolve: (part, name, action) =>
    request('/api/agentic/resolve', {
      method: 'POST',
      body: JSON.stringify({ part, name, action }),
    }),
  getConfig: () => request('/api/config'),
  checkAutonomy: (updates) => request('/api/config/autonomy', {
    method: 'POST', body: JSON.stringify({ updates }),
  }),
  pipeline: () => request('/api/pipeline'),
  pipelineSources: () => request('/api/pipeline/sources'),
  // Известные исполнители: список общий для всех проектов машины и
  // пополняется по ходу — новое имя запоминает сама правка задачи
  assignees: () => request('/api/assignees'),
  epics: () => request('/api/epics'),
  // Состав эпика: задачи в порядке маршрута проекта + имя из реестра
  epicTasks: (key) => request(`/api/epics/${encodeURIComponent(key)}/tasks`),
  // Срез по полю задачи (автор, исполнитель): имя — параметром запроса, в нём
  // пробелы и кириллица
  taskSlice: (field, value) =>
    request(`/api/slice?field=${encodeURIComponent(field)}&value=${encodeURIComponent(value)}`),
  // blockerFor — кем можно заблокировать эту задачу (список считает бэкенд)
  tasksList: (blockerFor = '') =>
    request(`/api/tasks/list${blockerFor ? `?blocker_for=${encodeURIComponent(blockerFor)}` : ''}`),
  deleteTaskPlan: (id) => request(`/api/tasks/${encodeURIComponent(id)}/delete-plan`),
  deleteTask: (id) =>
    request(`/api/tasks/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  // Комментарий с доски: отдельный вызов, а не правка секции — строку собирает
  // бэкенд, и время в ней системное
  addComment: (id, text) =>
    request(`/api/tasks/${encodeURIComponent(id)}/comment`,
            { method: 'POST', body: JSON.stringify({ text }) }),
  // Файл задачи в файловом менеджере системы, с выделением
  revealTask: (id) =>
    request(`/api/tasks/${encodeURIComponent(id)}/reveal`, { method: 'POST' }),
  updateTask: (id, updates) =>
    request(`/api/tasks/${id}`, { method: 'PATCH', body: JSON.stringify(updates) }),
  criteriaPresets: () => request('/api/criteria-presets'),
  saveCriteriaPreset: (text) =>
    request('/api/criteria-presets', { method: 'POST', body: JSON.stringify({ text }) }),
  deleteCriteriaPreset: (text) =>
    request('/api/criteria-presets', { method: 'DELETE', body: JSON.stringify({ text }) }),
  // Автозапуск при входе в систему: состояние и переключение
  autostart: () => request('/api/autostart'),
  setAutostart: (enabled) =>
    request('/api/autostart', { method: 'POST', body: JSON.stringify({ enabled }) }),
  // Проверка токена бота: человек видит имя своего бота до сохранения
  // Прокси идёт вместе с токеном: проверка мимо него отвечала бы про другой путь
  telegramCheck: (token, proxy, apiRoot) =>
    request('/api/telegram/check', {
      method: 'POST',
      body: JSON.stringify({ token, proxy, api_root: apiRoot }),
    }),
  // Чаты, которые бот увидел: выбор по имени вместо охоты за отрицательным id
  telegramChats: () => request('/api/telegram/chats'),
  saveConfig: (updates, moves) =>
    request('/api/config', { method: 'POST', body: JSON.stringify({ updates, moves }) }),
  previewConfig: (updates) =>
    request('/api/config/preview', { method: 'POST', body: JSON.stringify({ updates }) }),
  search: (q) => request(`/api/search?q=${encodeURIComponent(q)}`),
  help: () => request('/api/help'),
  helpSection: (id) => request(`/api/help/${encodeURIComponent(id)}`),
  helpSearch: (q) => request(`/api/help/search?q=${encodeURIComponent(q)}`),
  logs: () => request('/api/logs'),
  logsSearch: (q) => request(`/api/logs/search?q=${encodeURIComponent(q)}`),
  log: (name) => request(`/api/logs/${encodeURIComponent(name)}`),
  stopServer: () => request('/api/server/stop', { method: 'POST' }),
  restartServer: () => request('/api/server/restart', { method: 'POST' }),
  // Обновления: status читает кэш и в сеть не ходит, check — ходит,
  // и само нажатие кнопки считается согласием на запрос
  updateStatus: () => request('/api/update/status'),
  updateCheck: () => request('/api/update/check', { method: 'POST' }),
  // Применение обновления: plan говорит, можно ли и почему нет; apply выходит
  // из сервера, дальше работает лаунчер
  updatePlan: () => request('/api/update/plan'),
  updateApply: () => request('/api/update/apply', { method: 'POST' }),
  updateSeen: () => request('/api/update/seen', { method: 'POST' }),
  // Без since — весь файл; с ним — только версии новее указанной, то есть
  // всё, что пользователь пропустил, а не одна последняя. limit ограничивает
  // выдачу свежими: пропустивший два десятка выпусков получил бы стену текста
  changelog: (since, limit) => {
    const q = new URLSearchParams()
    if (since) q.set('since_version', since)
    if (limit) q.set('limit', String(limit))
    const s = q.toString()
    return request('/api/changelog' + (s ? `?${s}` : ''))
  },
}

// Подписка на живые обновления (SSE)
export function subscribeChanges(onChange, onUpdate, onNotice, onDismiss, onBuild) {
  const source = new EventSource('/api/events')
  let opened = false
  // Переподключение после обрыва (перезапуск сервера, сон машины): события,
  // случившиеся в разрыве, потеряны — перечитываем состояние сами, иначе
  // доска и баннеры застывают до ручного F5
  source.onopen = () => {
    if (opened) onChange()
    opened = true
  }
  source.onmessage = (event) => {
    // По одному каналу едут правки файлов задач (слово `changed`) и
    // уведомления службы (объект). Строку от объекта отличаем по первому
    // символу: разбирать `changed` как JSON незачем, а ловить исключение
    // на каждом событии правки — тем более
    if (event.data?.[0] === '{') {
      let notice = null
      try {
        notice = JSON.parse(event.data)
      } catch {
        return  // чужая или битая строка: доске она ничем не мешает
      }
      // Отзыв: повод отпал, и карточки с этой меткой пора убрать. Едет тем
      // же каналом и отличается словом события — второго соединения ради
      // одного объекта заводить незачем
      if (notice?.event === 'build') {
        onBuild?.(notice.version)
        return
      }
      if (notice?.event === 'notice_dismiss') {
        if (notice.key) onDismiss?.(notice.key)
        return
      }
      if (notice?.event !== 'notice') return
      // Точка «доступна новая версия» — второй показ того же события, а не
      // отдельная сигнализация: канал у них общий
      if (notice.kind === 'update') onUpdate?.()
      onNotice?.(notice)
      return
    }
    if (event.data === 'changed') onChange()
  }
  return () => source.close()
}
