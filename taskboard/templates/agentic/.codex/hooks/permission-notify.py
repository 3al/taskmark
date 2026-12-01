"""Сообщить доске, что Codex ждёт человека: разрешения или ответа на вопрос.

PermissionRequest запускает наблюдателя App Server. Само событие приходит
до выбора, кому решать, и не подтверждает, что в терминале открылся диалог.
Вопрос через request_user_input обслуживают PreToolUse и PostToolUse.
Реплика человека снимает сообщения сессии, Stop и Interrupt снимают вопрос.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


QUESTION = "Codex ждёт вашего ответа: задан вопрос"
DISMISS_EVENTS = {"UserPromptSubmit", "Stop", "Interrupt"}
SESSION_VAR = "CODEX_SESSION_ID"


def _project_root(payload: dict) -> Path | None:
    start = Path(payload.get("cwd") or Path.cwd()).resolve()
    for candidate in (start, *start.parents):
        if (candidate / "tasks" / "notify.py").is_file():
            return candidate
    return None


def _run(root: Path, args: list[str], session: str) -> None:
    """Позвать скрипт доски. Его отказ на работу среды не влияет."""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    if session:
        env[SESSION_VAR] = session
    try:
        subprocess.run(
            [sys.executable, str(root / "tasks" / "notify.py"), *args],
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError):
        return 0
    session = str(payload.get("session_id") or "")
    root = _project_root(payload)
    if root is None:
        return 0
    event = payload.get("hook_event_name")
    if event == "PermissionRequest" and session:
        try:
            from codex_approval import start_watch
            start_watch(root, session, str(payload.get("turn_id") or ""))
        except (ImportError, OSError, subprocess.SubprocessError):
            pass
    elif event in DISMISS_EVENTS:
        _run(root, ["--dismiss", "all" if event == "UserPromptSubmit" else "env"], session)
    elif payload.get("tool_name") == "request_user_input":
        if event == "PreToolUse":
            _run(root, [QUESTION, "--agent", "Codex", "--level", "info",
                        "--scope", "env"], session)
        elif event == "PostToolUse":
            _run(root, ["--dismiss", "env"], session)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
