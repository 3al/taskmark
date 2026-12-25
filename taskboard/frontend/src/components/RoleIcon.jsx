// Значок роли в поручении: один рисунок для «Участников» и шапки диалога.
// Роль рядом названа словом, поэтому для читалок экрана значок скрыт.
const ROLES = {
  lead: { path: 'M5 8h14M5 16h14M8 5v6M15 13v6', color: 'role-lead' },
  executor: { path: 'M4 6l6 6-6 6M13 18h7', color: 'role-executor' },
}

export default function RoleIcon({ role }) {
  const { path, color } = ROLES[role]
  return (
    <svg className={`role-icon ${color}`} width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor"
         strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <path d={path} />
    </svg>
  )
}
