/**
 * Плагин opencode: сказать агенту, что коммит — уже уход из работы.
 *
 * Скрипт задач видит только собственные вызовы, а коммит, push и запрос на
 * слияние проходят мимо него: работа уезжает наружу, пока задача числится в
 * разработке, и передача не случается. Плагин видит сам вызов инструмента.
 *
 * Решение принимает не он: есть ли задача в работе и что сказать — отвечает
 * `tasks/set_status.py --work-hint`. Здесь только повод спросить и место, куда
 * положить ответ. Иначе одно правило пришлось бы писать дважды — тут и в хуке
 * соседней среды.
 *
 * Подсказка, а не запрет: коммит в середине работы законен, и блокировка учила
 * бы её обходить. Поэтому V2-хук `execute.after` и дописывание к результату,
 * а не исключение из `execute.before`.
 */
import { Plugin } from "@opencode/plugin"
import { spawnSync } from "node:child_process"
import { existsSync } from "node:fs"
import { join } from "node:path"

// Что считается уходом работы наружу
const OUTBOUND = /\bgit\s+(commit|push)\b/

// Питон зовут по-разному: лаунчера `py` может не быть, `python3` — не везде
const PYTHONS = process.platform === "win32"
  ? ["py", "python", "python3"]
  : ["python3", "python"]

function askScript(root, command) {
  const script = join(root, "tasks", "set_status.py")
  if (!existsSync(script)) return ""
  for (const python of PYTHONS) {
    // Просим скрипт печатать UTF-8: на Windows он иначе ответит в кодировке
    // консоли, и русская подсказка приедет кракозябрами
    const done = spawnSync(python, [script, "--work-hint"], {
      input: command,
      encoding: "utf8",
      timeout: 20000,
      env: { ...process.env, PYTHONIOENCODING: "utf-8", TASKMARK_HINT_STDIN: "1" },
    })
    if (done.error || done.status !== 0 || !done.stdout) continue
    try {
      return JSON.parse(done.stdout).hint || ""
    } catch {
      return ""
    }
  }
  return ""
}

function appendHint(result, hint) {
  const addition = `\n\n[taskboard] ${hint}`
  // V2 допускает и текст, и массив частей: сохраняем уже возвращённые данные
  if (typeof result.content === "string") {
    result.content += addition
  } else if (Array.isArray(result.content)) {
    result.content = [...result.content, { type: "text", text: `[taskboard] ${hint}` }]
  } else if (typeof result.output === "string") {
    result.output += addition
  } else {
    result.content = `[taskboard] ${hint}`
  }
}

export default Plugin.define({
  id: "taskboard.work-hint",
  async setup(ctx) {
    const root = ctx.location.directory || process.cwd()
    await ctx.tool.hook("execute.after", (event) => {
      if (event.status !== "completed") return
      if (event.tool !== "shell") return
      const command = String(event.input?.command || "")
      if (!OUTBOUND.test(command)) return

      const hint = askScript(root, command)
      if (!hint) return

      // Дописываем к результату инструмента: агент читает его сразу за вызовом
      appendHint(event.result, hint)
    })
  },
})
