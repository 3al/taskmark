# -*- coding: utf-8 -*-
"""Запуск локальных плагинов через публичный OpenCode V2 Plugin API.

SDK подменяется только минимальным ``Plugin.define``: сам плагин загружается
настоящим Node, регистрирует хуки в тестовом контексте и читает события через
тот же асинхронный итератор, который предоставляет OpenCode.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

NODE = shutil.which("node")

_RUNNER = r"""
import childProcess from "node:child_process"
import { syncBuiltinESMExports } from "node:module"

// Плагин отсоединяет процессы и не ждёт их, а тест убирает за собой папку,
// которую они держат: раннер запоминает каждый и выходит после последнего.
const children = []
const spawn = childProcess.spawn
childProcess.spawn = (...args) => {
  const child = spawn(...args)
  const exited = new Promise((resolve) => {
    child.once("exit", resolve)
    child.once("error", resolve)
  })
  children.push({ child, exited })
  return child
}
syncBuiltinESMExports()

const [plugin, dir, eventsJson, delayText, operation, sessionInfo] = process.argv.slice(2)
const state = { events: JSON.parse(eventsJson), hooks: {} }
const delay = Number(delayText)

const register = (domain) => async (name, callback) => {
  const key = `${domain}.${name}`
  state.hooks[key] = callback
  return { dispose: async () => { delete state.hooks[key] } }
}

const ctx = {
  location: {
    directory: dir,
    project: { directory: dir, canonical: dir },
  },
  event: {
    subscribe({ signal } = {}) {
      let finished
      state.done = new Promise((resolve) => { finished = resolve })
      return {
        async *[Symbol.asyncIterator]() {
          try {
            for (const event of state.events) {
              if (signal?.aborted) return
              yield event
              if (delay) await new Promise((resolve) => setTimeout(resolve, delay))
            }
          } finally {
            finished()
          }
        },
      }
    },
  },
  shell: { hook: register("shell") },
  tool: { hook: register("tool") },
  model: {
    list: async () => [
      { providerID: "kimi-code", id: "k3.1-pro", name: "Kimi K3.1 Pro" },
      { providerID: "other", id: "old", name: "Old Model" },
    ],
  },
  session: {
    get: async () => JSON.parse(sessionInfo || "{}"),
  },
}

const url = new URL("file:///" + plugin.replace(/\\/g, "/"))
const definition = (await import(url)).default
if (!definition?.id || typeof definition.setup !== "function") {
  throw new Error("V2 default plugin definition is missing")
}
const cleanup = await definition.setup(ctx)
// Подписка запускается из setup отдельной корутиной; дать ей начаться и
// дождаться конца конечного тестового потока, не выгружая плагин раньше времени.
await new Promise((resolve) => setTimeout(resolve, 0))
if (state.done) await state.done
let result
if (operation) {
  const run = new Function("ctx", "state", "dir",
    `"use strict"; return (async () => { ${operation} })()`)
  result = await run(ctx, state, dir)
}
console.log(JSON.stringify({ hooks: Object.keys(state.hooks), result }))
if (cleanup) await cleanup()
// Неудачный запуск добавляет в список следующую попытку, поэтому обход по месту
for (const { child, exited } of children) {
  child.ref()
  await exited
}
"""


def run_v2_plugin(root: Path, source: Path, events: list[dict] | None = None,
                  operation: str = "", delay: int = 0,
                  cwd: Path | None = None,
                  session_info: dict | None = None) -> subprocess.CompletedProcess:
    """Загрузить копию плагина и вернуть результат запуска Node.

    Возврат означает, что вышли и процессы, запущенные плагином через ``spawn``.

    Копия нужна, чтобы разрешение ``@opencode/plugin`` шло через временный
    ``node_modules``, а не через зависимости разрабатываемого репозитория.
    """
    root.mkdir(parents=True, exist_ok=True)
    plugin = root / f"{source.stem}.mjs"
    shutil.copyfile(source, plugin)

    sdk = root / "node_modules" / "@opencode" / "plugin"
    sdk.mkdir(parents=True, exist_ok=True)
    (sdk / "package.json").write_text(
        json.dumps({"name": "@opencode/plugin", "type": "module",
                    "exports": "./index.js"}),
        encoding="utf-8")
    (sdk / "index.js").write_text(
        "export const Plugin = { define: (definition) => definition }\n",
        encoding="utf-8")

    runner = root / "opencode-v2-runner.mjs"
    runner.write_text(_RUNNER, encoding="utf-8")
    return subprocess.run(
        [str(NODE), str(runner), str(plugin), str(root), json.dumps(events or []),
         str(delay), operation, json.dumps(session_info or {})],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
        cwd=str(cwd or root.parent))


def payload(done: subprocess.CompletedProcess) -> dict:
    """Разобрать единственную JSON-строку результата тестового раннера."""
    return json.loads(done.stdout.strip().splitlines()[-1])
