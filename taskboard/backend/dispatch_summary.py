"""Сводка для ведущего чата, чей прошлый ход оборвался.

Собирается из сохранённого состояния в момент открытия чата и ничего не меняет.
Указание, что с ней делать, добавляет хук `dispatch-chat.py`: он знает, когда оборвался ход.
"""

from datetime import datetime
import json
from pathlib import Path
import re

from backend import config, dispatch
from backend.statuses import load_pipeline
from backend.task_parser import parse_task

FULL_RUN = {"full_run_passed": "прошёл", "full_run_failed": "провален"}
QUESTION = {"question", "reply_failed", "input"}
STATES = {
    "queued": "Ждёт запуска", "returning": "Возвращена, ждёт исполнителя", dispatch.SUSPENDED: "На паузе",
    "limit": "Исчерпан лимит исполнителя", "limit_wait": "Ждёт восстановления лимита",
    "network": "Исполнитель ждёт сети", "place": "Ждёт, когда освободится проект",
    "reply_pending": "Ответ на вопрос передаётся исполнителю", "running": "Исполнитель работает",
    "reconcile": "Состояние исполнителя сверяется",
}
STOPPED = "Ход исполнителя остановился, причина в dispatch status {task}"


def _outcome(db, tasks_dir: str, task_id: str) -> str:
    """Последний полный прогон, в который вошла эта сдача. Без фонового прогона в проекте — пусто."""
    marks = ", ".join("?" * len(FULL_RUN))
    runs = db.execute(f"""
        SELECT event.id, event.kind, event.text, event.request_id, event.occurred_at
        FROM dispatch_events event JOIN dispatch_runs run ON run.id = event.run_id
        WHERE run.tasks_dir = ? AND event.kind IN ({marks}) ORDER BY event.id DESC
    """, (tasks_dir, *FULL_RUN)).fetchall()
    if not runs:
        return ""
    returned = db.execute("""
        SELECT MAX(event.id) FROM dispatch_events event JOIN dispatch_runs run ON run.id = event.run_id
        WHERE run.tasks_dir = ? AND run.task_id = ? AND event.kind = 'returned'
    """, (tasks_dir, task_id)).fetchone()[0] or 0
    for run in runs:
        if run["id"] > returned and re.search(rf"\b{task_id}\b", run["text"]):
            when = datetime.fromisoformat(run["occurred_at"]).astimezone()
            return f" Полный прогон {FULL_RUN[run['kind']]} ({run['request_id'][:7]}, {when:%d.%m %H:%M})."
    return " Итога полного прогона ещё нет."


def _handed_over(db, tasks_dir: str, source: str) -> bool:
    """Поручения этого чата принял другой ведущий, и с тех пор чат ничего не поручал и не принимал."""
    for row in db.execute("SELECT created, items FROM dispatch_transfers WHERE tasks_dir = ? ORDER BY id DESC",
                          (tasks_dir,)):
        if any(item["source"] == source for item in json.loads(row["items"])):
            return not db.execute("""
                SELECT 1 FROM dispatch_events event JOIN dispatch_runs run ON run.id = event.run_id
                WHERE run.tasks_dir = ? AND run.source_session_id = ?
                  AND event.kind IN ('launch', 'returned', 'accepted')
                  AND julianday(event.occurred_at) > julianday(?) LIMIT 1
            """, (tasks_dir, source, row["created"])).fetchone()
    return False


def summary(tasks_dir: Path, source: str) -> dict:
    """Текст сводки и есть ли у чата открытые поручения. Текст пуст, если работу ведёт уже другой чат."""
    if not dispatch.store.path.is_file():
        return {"summary": "", "open": False}
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    groups = {"Сдано и не принято": [], "В работе": [], "Ждут ответа": []}
    markers = dispatch.store.board_markers(tasks_dir)
    with dispatch.store.connection() as db:
        for task_id, run in sorted(markers.items()):
            if run["source_session_id"] != source:
                continue
            card = parse_task(tasks_dir, task_id)
            if not card or not dispatch.assignment_open(pipeline, card["meta"].get("status", ""), run["state"]):
                continue
            line = f"- {task_id} · {card['meta'].get('title') or 'без названия'}."
            state = run["display_state"]
            if state in {"ready", "return_failed"}:
                line += _outcome(db, str(tasks_dir), task_id)
                if state == "return_failed":
                    line += f" Возврат на доработку не удался, причина в dispatch status {task_id}."
                groups["Сдано и не принято"].append(line)
            elif state in QUESTION:
                groups["Ждут ответа"].append(f"{line} Вопрос в dispatch status {task_id}.")
            elif run["kind"] == "local" and run["session_id"] == source:
                groups["В работе"].append(f"{line} Её выполняет этот чат.")
            else:
                groups["В работе"].append(f"{line} {STATES.get(state, STOPPED).format(task=task_id)}.")
        for queue in db.execute("""
            SELECT id, state, lead_answers FROM dispatch_queues WHERE tasks_dir = ? AND source_session_id = ? AND state <> 'finished'
        """, (str(tasks_dir), source)):
            pause = ", на паузе" if queue["state"] == "paused" else ""
            groups["В работе"].append(f"- Проход по очереди №{queue['id']}{pause}. Подробности в dispatch queue status."
                                      + (" Пользователь разрешил тебе отвечать на вопросы исполнителей."
                                         if queue["lead_answers"] else ""))
        found = [f"{title}:\n" + "\n".join(lines) for title, lines in groups.items() if lines]
        if not found and _handed_over(db, str(tasks_dir), source):
            return {"summary": "", "open": False}
    return {"summary": "\n\n".join(found) or "Открытых поручений у этого чата нет.", "open": bool(found)}
