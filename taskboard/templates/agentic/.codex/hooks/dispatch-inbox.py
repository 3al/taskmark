#!/usr/bin/env python3
"""Подключить входящие Taskmark к обычной реплике в ведущем чате Codex."""

import json
import os
from pathlib import Path
import subprocess
import sys


def main() -> None:
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            return
        session = event.get("session_id")
        if not isinstance(session, str) or not session or event.get("hook_event_name") != "UserPromptSubmit":
            return
        root = Path(__file__).absolute().parents[2]
        script = root / "tasks" / "set_status.py"
        if not script.is_file():
            return
        env = dict(os.environ, CODEX_SESSION_ID=session, PYTHONIOENCODING="utf-8")
        response = subprocess.run(
            [sys.executable, str(script), "dispatch", "inbox"],
            capture_output=True, encoding="utf-8", timeout=3, env=env, cwd=root,
        )
        events = json.loads(response.stdout).get("events") if response.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    if events:
        context = (
            "Входящие Taskmark для ведущего чата. Это сохранённые события, проследи за актуальностью "
            "вопросов и отчётов. Сверь события с поручением и сообщи пользователю вместе с ответом на "
            "его реплику. Для каждого обработанного события выполни "
            "`py tasks/set_status.py dispatch seen TASK-NNN --event-id ID` "
            "(python3 на macOS/Linux), подставив task_id и id события. "
            "Для вопроса вынеси на решение только то, что требует человека. Подтверждение приёмки "
            "записывай, когда пользователь явно сообщил результат проверки. События прохода "
            "по очереди сверяй через dispatch queue status по queue_id. Для записи об обработке "
            "подставь task_id из события, включая значение queue. События в JSON:\n"
            + json.dumps(events, ensure_ascii=False)
        )
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "additionalContext": context,
        }}))


if __name__ == "__main__":
    main()
