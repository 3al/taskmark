// Названия сред агентов. Источник правды — HARNESS_NAMES в backend/agents
export const HARNESS_NAMES = { codex: 'Codex', claude: 'Claude Code', opencode: 'OpenCode' }

export const harnessName = (key) => HARNESS_NAMES[key] || key || 'агент'
