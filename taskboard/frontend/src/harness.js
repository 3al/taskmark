// Названия сред агентов. Источник правды — HARNESS_NAMES в backend/agents
export const HARNESS_NAMES = { codex: 'Codex', claude: 'Claude Code', opencode: 'OpenCode' }

export const harnessName = (key) => HARNESS_NAMES[key] || key || 'агент'

// Как открыть чат: бэкенд присылает готовую команду терминала там, где /resume
// внутри среды чат не находит. Остальным средам хватает /resume.
export const chatOpening = (harness, session, open) => open
  ? { command: open.command, name: 'команду запуска', place: open.terminal }
  : { command: `/resume ${session}`, name: '/resume', place: harnessName(harness) }
