"""Готовая команда терминала, которая открывает чат из поручения.

Claude Code ищет переписку по папке запуска, поэтому `/resume ID` внутри чата
другой папки её не находит. Команда содержит личную настройку запуска: отдаём
её только интерфейсу доски, в ответы скриптам агентов она не входит.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shlex

from backend import config


def _powershell(value: str) -> str:
    # Точку в аргументе с дефисом Windows PowerShell принял бы за границу слова
    if re.fullmatch(r"-[\w-]*|[\w\\/:.][\w\\/:.-]*", value):
        return value
    # Типографские кавычки PowerShell считает обычными
    return "'" + re.sub("(['‘’‚‛])", r"\1\1", value) + "'"


def _command(harness: str, session: str, folder: Path, windows: bool) -> str:
    program = [*config.launch_command(harness), "--resume", session]
    if not windows:
        return f"cd {shlex.quote(str(folder))} && {shlex.join(program)}"
    words = " ".join(map(_powershell, program))
    if words.startswith("'"):
        words = "& " + words
    path = "'" + re.sub("(['‘’‚‛])", r"\1\1", str(folder)) + "'"
    # Квадратные скобки обычный cd принимает за шаблон
    return f"cd {'-LiteralPath ' if '[' in path else ''}{path}; {words}"


def chat_command(harness: str | None, session: str | None, *folders: Path, windows: bool = os.name == "nt") -> dict | None:
    """Команда для первой существующей папки. None — среда открывает чат через /resume."""
    if harness != "claude" or not session:
        return None
    folder = next((path for path in folders if path.is_dir()), folders[-1])
    return {"command": _command(harness, session, folder, windows),
            "terminal": "PowerShell" if windows else "терминал"}


def run_commands(run: dict) -> dict:
    """Команды открытия обоих чатов поручения."""
    project = Path(run["tasks_dir"]).parent
    # Задачу «в этом чате» ведёт чат, начатый в основной папке проекта
    folders = [project] if run["kind"] == "local" else [Path(run["cwd"]), project]
    return {"executor_open": chat_command(run["harness"], run["session_id"], *folders),
            "lead_open": chat_command(run["lead_harness"], run["source_session_id"], project)}
