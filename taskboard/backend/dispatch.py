"""Один локальный диспетчер Codex и долговечное состояние поручений."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from subprocess import Popen
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic, time
from uuid import uuid4

from backend import dispatch_display
from backend import config, dispatch_activity, dispatch_choice, dispatch_git, dispatch_limits, dispatch_network
from backend import dispatch_usage, notices, registry
from backend.agents import (HARNESS_NAMES, Busy, Checking, Choice, ChoiceRefused, LaunchFailed, NotSent, Rejected,
                            SessionBusy, Turn, Unavailable)
from backend.agents.claude_executor import ClaudeExecutor
from backend.agents.codex import CodexAgent, CodexSnapshot
from backend.board_parser import parse_board
from backend.chat_open import chat_command, run_commands
from backend.notes import LEGACY_NOTES_SECTION, NOTES_SECTION, SCRIPT_SOURCE, append_note
from backend.proc import no_window_flags
from backend.requirements import CONFIRMED_FIELD, confirm_requirements
from backend.queue_ops import move_task
from backend.stall import stall_details, stall_of
from backend.statuses import Pipeline, is_terminal, load_pipeline
from backend.task_parser import find_task_file, parse_task, replace_section, section_body, set_meta_fields


SETTING = "autonomy_enabled"
# Версия схемы базы поручений.
SCHEMA = 27
PROBE_DELAYS = (5, 15, 30, 60, 120, 300)
# После стольких неудачных сверок подряд место в очереди на интеграцию переходит ждущему.
INTEGRATION_PROBES = 3
FINISHED_STATES = ("ready", "failed", "paused", "closed")
FINISHED = f"state IN {FINISHED_STATES}"
# Пауза карточки. Поручение остаётся тем же: сессия, папка и вопрос сохраняются.
SUSPENDED = "suspended"
# Возврат принят и ждёт исполнителя. Замечания лежат в запросе ведущего.
RETURNING = "returning"
# Приостановленное человеком или лимитом и ждущее доработки проект не занимает.
# Пустой recovery_event проверяем явно: NULL IN (...) даёт NULL, и условие с NOT перестаёт быть истинным.
WAITS_LIMIT = ("(state = 'idle' AND recovery_event IS NOT NULL AND recovery_event IN "
               "(SELECT id FROM dispatch_events WHERE kind = 'recovery_limit'))")
OCCUPIES = f"(NOT ({FINISHED}) AND state NOT IN ('{SUSPENDED}', '{RETURNING}') AND NOT {WAITS_LIMIT})"
# Сообщение о долгом ходе верно, пока ход не сдвинулся и не ждёт ответа.
CURRENT_ACTIVITY = ("(event.id IS run.activity_event AND run.state IN ('running', 'reconcile') "
                    "AND run.question_id IS NULL)")
DIALOGUE_EVENTS = {"message", "message_reaction", "message_answer", "resume_instruction"}
CHANGE_SIGNAL = b"changed\n"
# Среда не приняла сообщение ведущего. Событие создаёт сама база: отметку «не доставлено»
# ставят и триггеры закрытия поручения, и доставка.
UNDELIVERED_MESSAGE = "message_undelivered"
MESSAGE_DELIVERY = {"queued": "ожидает доставки", "verifying": "ожидает доставки",
                    "delivered": "доставлено", "failed": "не доставлено", "unknown": "неизвестно, дошло ли"}
MESSAGE_GRACE = 30  # Сколько секунд искать отправленное сообщение в истории, прежде чем признать исход неизвестным.
READ_ONLY_POLL = 15  # Как часто сверять, та же ли служба отвечает.
READ_ONLY_RETRY = 300  # Через сколько повторить проверку, которую та же служба не прошла.
# Почему вопрос о сданной работе сейчас не задать. Записи о проверке нет — она ещё идёт.
READ_ONLY_NOTICES = {
    None: "Проверяем, может ли {agent} ответить, не меняя файлы…",
    "unconfirmed": "{agent} не подтвердил, что ответит без правки файлов. Спросите ведущего.",
    "unavailable": "{agent} сейчас недоступен. Поле появится, когда он ответит.",
}
LEAD_EVENTS = ("question", "ready", "blocked", "failed", "paused", "summary", "reply",
               *dispatch_activity.EVENTS)
PANEL_EVENTS = ("launch", "work_started", "resumed", "returned", "accepted", "completed",
                "return_queued", "return_added", "return_withdrawn", "executor_note", "lead_note", "script_note", "lead_reply", "telegram_reply", "checked",
                "queue_issue_paused", "queue_issue_resumed", "executor_replaced", "decision",
                "model_changed", "model_differs")
REPLY_EVENTS = ("reply", "lead_reply", "telegram_reply")
# Так tasks/set_status.py начинает в журнале запись, сделанную с --from-user.
USER_DECISION = "Решение пользователя: "
# То же для --from-lead.
LEAD_DECISION = "Решение ведущего: "
# Так начинается ответ исполнителю, который ведущий дал от своего имени.
LEAD_REPLY = "Решение ведущего.\n\n"
ENVIRONMENT_UPDATED = "environment_updated"
# Работа уже внесена в ветку проекта и принята человеком.
ACCEPTED_PHASES = ("confirmed", "cleaning", "integrated")
WORKSPACE_FIELDS = ("tasks_dir, task_id, cwd, branch, base, target, phase, detail, review_tree, source_commit, "
                    "merge_tip, integration_commit")
LEAD_ACTIONS = {"refresh", "resume", "return", "withdraw", "recover", "recover-question"}
# Пометка у запроса сводки: после него исполнитель уже передал итог, спрашивать заново не нужно.
RESULT_RECEIVED = "Исполнитель передал итог после запроса."
RECOVERY_PREFIX = "recovery_"
RECOVERY = {
    "approval": ("{agent} ждёт решения по разрешению.", "Откройте сессию исполнителя и ответьте на запрос разрешения в {agent}."),
    "input": ("{agent} ждёт ввода на активном ходе.", "Откройте сессию исполнителя и ответьте на запрос {agent}."),
    "interrupted": ("Ход {agent} прерван. Причина прерывания не подтверждена.", ""),
    "declined": ("В ходе {agent} отклонено действие.", ""),
    "failed": ("Ход {agent} завершился ошибкой.", ""),
    "unfinished": ("Ход {agent} завершился без сдачи задачи.", ""),
    "limit": ("Исчерпан лимит {agent}.", "Когда лимит станет доступен, попросите ведущего продолжить задачу."),
    "busy": ("Сессия исполнителя занята другим подключением.", "Закройте подключение к сессии исполнителя и попросите ведущего продолжить задачу."),
    "unavailable": ("Сессия исполнителя недоступна для сверки.", "Ведущий сверит исходный ход при восстановлении связи."),
    "uncertain": ("{agent} не подтвердил запуск нового хода.", "Откройте исходную сессию исполнителя и проверьте её историю."),
    "stopped": ("Ход остановлен по команде пользователя.", "Попросите ведущего продолжить задачу, когда будете готовы."),
}


def agent_name(run: dict, side: str = "harness") -> str:
    """Название среды исполнителя, а с side="lead_harness" — ведущего."""
    return HARNESS_NAMES.get(run[side], run[side])


def recovery_text(reason: str, run: dict) -> tuple[str, str]:
    """Причина остановки и следующий шаг словами для среды исполнителя."""
    text, action = RECOVERY.get(reason, ("", ""))
    return text.format(agent=agent_name(run)), action.format(agent=agent_name(run))


def turn_stopped(run: dict) -> bool:
    headline = (run["detail"] or "").partition(". ")[0].removesuffix(".")
    return headline in {f"Ход {agent_name(run)} завершился ошибкой", f"Ход {agent_name(run)} прерван"}


RECOVERABLE = {"interrupted", "declined", "failed", "unfinished"}
STOPPED_EVENTS = {RECOVERY_PREFIX + reason for reason in RECOVERABLE | {"stopped"}}
REPLY_DELIVERY = {"queued": "pending", "verifying": "pending", "delivered": "delivered", "failed": "failed"}
_CURRENT_REPLY_STATE = """(
    SELECT reply.state FROM dispatch_replies reply
    WHERE reply.run_id = run.id AND reply.question_id = run.question_id
    AND reply.question_version = run.question_version
)"""


def turn_interrupted(run: dict, reason: str | None) -> bool:
    return (reason in RECOVERABLE or bool(run["state"] == "failed" and run["turn_id"])
            or (run["state"] == "idle" and turn_stopped(run)))


def display_state(run: dict, delivery: str | None) -> str:
    state = run["state"]
    if run["question"] and not delivery:
        return "question"
    if delivery == "failed":
        return "reply_failed"
    if waits := dispatch_limits.waits(run):
        return "limit_wait" if waits["kind"] == "limit" else waits["kind"]
    reason = (run["recovery"] or {}).get("reason")
    if turn_interrupted(run, reason):
        return "interrupted"
    if reason in {"stopped", "limit"}:
        return reason
    if reason in {"approval", "input"}:
        return "input"
    if delivery == "pending":
        return "reply_pending"
    if state == "ready" and run.get("return_state") == "failed":
        return "return_failed"
    return state


def reply_delivery_view(run: dict) -> dict:
    """Состояние ответа только на действующую версию вопроса, без его закрытия."""
    if not run["question_id"] or run["state"] in FINISHED_STATES:
        return {}
    reply = next((reply for reply in run["replies"] if reply["question_id"] == run["question_id"]
                  and reply["question_version"] == run["question_version"]), None)
    if not reply or not (delivery := REPLY_DELIVERY.get(reply["state"])):
        return {}
    view = {"reply_delivery": delivery, "can_reply": False}
    if delivery == "failed":
        request = f"reply:{reply['id']}"
        view["reply_detail"] = next((event["text"] for event in reversed(run["events"])
                                     if event["kind"] == "blocked" and event["request_id"] == request), None)
    return view


# Среда каждой стороны хранится в поручении, работу с ней ведёт её адаптер.
ADAPTERS = {"codex": CodexAgent, "claude": ClaudeExecutor}
# Среды, чей чат может вести поручения. Исполнителем может быть любая из ADAPTERS.
LEAD_HARNESSES = {"codex", "claude"}
DEFAULT_HARNESS = "codex"
EXECUTOR_OPERATIONS = {"start", "question", "resolve", "checked", "reconciled", "recheck", "prepare", "integrate",
                       "delivered", "gate", "cleanup_report", "summary", "result", "blocked"}
TASK_ID = re.compile(r"TASK-[0-9]{3,}")
WORKSPACE_BUSY = "Рабочая папка занята. Taskmark повторит очистку, когда она освободится"


def event_time() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class DispatchError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def attach_lead(harness: str, session: str, tasks_dir: Path) -> None:
    """Подготовить ведущий чат к доставке событий."""
    try:
        ADAPTERS[harness]().attach(session, tasks_dir.parent)
    except (Rejected, Unavailable) as exc:
        raise DispatchError(str(exc)) from exc


def enabled(tasks_dir: Path) -> bool:
    return config.stored_project_config(tasks_dir).get(SETTING) is True


def approval_checks(root: Path) -> list[dict]:
    """Кто отвечает на запросы разрешений исполнителя: automatic False — человек, None — неизвестно."""
    return [{"harness": harness, "name": HARNESS_NAMES[harness], "automatic": adapter.automatic_approvals(root)}
            for harness, adapter in ADAPTERS.items()]


def _review_status(pipeline: Pipeline) -> str | None:
    return "testing" if pipeline.has("testing") else pipeline.next_expected(pipeline.action("start"))


def assignment_open(pipeline: Pipeline, stage: str, state: str) -> bool:
    """Сверяем запуск с карточкой даже при неполной истории событий."""
    review = _review_status(pipeline)
    if is_terminal(pipeline, stage) or (review and pipeline.is_forward(review, stage)):
        return False
    return state != "ready" or stage == review


def queue_executor(queue) -> str:
    return queue["executor_harness"] or queue["lead_harness"]


def _queue_access(tasks_dir: Path, executor: str) -> str:
    if executor not in ADAPTERS:
        return f"Исполнитель {HARNESS_NAMES[executor]} пока недоступен."
    if not ADAPTERS[executor].trusted(tasks_dir.parent):
        return f"{HARNESS_NAMES[executor]} не доверяет папке проекта."
    return ""


REPORT_START = "## Что изменилось\n"
REPORT_DETAILS = "\n\n## Технические подробности\n"


def is_report(text: str) -> bool:
    return text.startswith(REPORT_START) and REPORT_DETAILS in text


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            # Подключений сотни в минуту, поэтому готовую схему не пересоздаём. Новая таблица или столбец
            # требуют следующей версии, иначе существующая база их не получит.
            if db.execute("PRAGMA user_version").fetchone()[0] < SCHEMA:
                self._upgrade(db)
            yield db

    @staticmethod
    def _upgrade(db) -> None:
        """Создать схему или довести прежнюю до текущей."""
        db.executescript(f"""
            CREATE TABLE IF NOT EXISTS dispatch_transfers (
                id INTEGER PRIMARY KEY, tasks_dir TEXT NOT NULL, target TEXT NOT NULL,
                created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), items TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS dispatch_runs (
                id INTEGER PRIMARY KEY, tasks_dir TEXT NOT NULL, task_id TEXT NOT NULL,
                cwd TEXT NOT NULL, harness TEXT NOT NULL, request TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued', session_id TEXT, turn_id TEXT,
                question_id TEXT, question TEXT, checks TEXT, detail TEXT
            );
            CREATE INDEX IF NOT EXISTS dispatch_task ON dispatch_runs(tasks_dir, task_id, id);
            CREATE TABLE IF NOT EXISTS dispatch_events (
                id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES dispatch_runs(id),
                kind TEXT NOT NULL, text TEXT NOT NULL, question_id TEXT, request_id TEXT,
                UNIQUE(run_id, kind, request_id)
            );
            CREATE TABLE IF NOT EXISTS dispatch_replies (
                id TEXT PRIMARY KEY NOT NULL,
                run_id INTEGER NOT NULL REFERENCES dispatch_runs(id),
                question_id TEXT NOT NULL, question_version INTEGER NOT NULL,
                source TEXT NOT NULL, request_id TEXT NOT NULL, text TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued',
                UNIQUE(run_id, question_version), UNIQUE(run_id, source, request_id)
            );
            CREATE TABLE IF NOT EXISTS dispatch_messages (
                id TEXT PRIMARY KEY NOT NULL,
                run_id INTEGER NOT NULL REFERENCES dispatch_runs(id),
                session_id TEXT NOT NULL, request_id TEXT NOT NULL, text TEXT NOT NULL,
                event_id INTEGER NOT NULL UNIQUE REFERENCES dispatch_events(id),
                state TEXT NOT NULL DEFAULT 'queued',
                attempt_turn TEXT, delivery_turn TEXT, steered INTEGER NOT NULL DEFAULT 0,
                captured INTEGER NOT NULL DEFAULT 0,
                UNIQUE(run_id, request_id)
            );
            CREATE TRIGGER IF NOT EXISTS dispatch_replace_messages
            AFTER INSERT ON dispatch_runs
            BEGIN
                UPDATE dispatch_messages SET state = 'failed' WHERE state = 'queued' AND run_id IN (
                    SELECT id FROM dispatch_runs
                    WHERE tasks_dir = NEW.tasks_dir AND task_id = NEW.task_id AND id < NEW.id
                );
            END;
            CREATE TABLE IF NOT EXISTS dispatch_workspaces (
                tasks_dir TEXT NOT NULL, task_id TEXT NOT NULL, cwd TEXT NOT NULL UNIQUE,
                branch TEXT NOT NULL, base TEXT NOT NULL, target TEXT NOT NULL,
                phase TEXT NOT NULL DEFAULT 'working', detail TEXT, review_tree TEXT,
                source_commit TEXT, merge_tip TEXT, integration_commit TEXT,
                PRIMARY KEY (tasks_dir, task_id)
            );
            CREATE TABLE IF NOT EXISTS dispatch_lead_delivery (
                event_id INTEGER PRIMARY KEY REFERENCES dispatch_events(id),
                state TEXT NOT NULL DEFAULT 'queued'
            );
            CREATE TABLE IF NOT EXISTS dispatch_lead_actions (
                id TEXT PRIMARY KEY NOT NULL,
                run_id INTEGER NOT NULL REFERENCES dispatch_runs(id),
                kind TEXT NOT NULL, request_id TEXT NOT NULL, text TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued', detail TEXT, prior_state TEXT NOT NULL,
                turn_id TEXT,
                UNIQUE(run_id, kind, request_id)
            );
            CREATE TABLE IF NOT EXISTS dispatch_returns (
                run_id INTEGER NOT NULL REFERENCES dispatch_runs(id), request_id TEXT NOT NULL,
                action_id TEXT NOT NULL REFERENCES dispatch_lead_actions(id), text TEXT NOT NULL,
                stage TEXT NOT NULL, executor TEXT,
                PRIMARY KEY (run_id, request_id)
            );
            CREATE TABLE IF NOT EXISTS dispatch_queues (
                id INTEGER PRIMARY KEY,
                tasks_dir TEXT NOT NULL, source_session_id TEXT NOT NULL, request_id TEXT NOT NULL,
                mode TEXT NOT NULL, task_ids TEXT NOT NULL, max_tasks INTEGER,
                request TEXT NOT NULL, context TEXT NOT NULL, constraints TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'active', detail TEXT,
                candidate TEXT, proposal_id INTEGER, approved INTEGER NOT NULL DEFAULT 0,
                current_run INTEGER REFERENCES dispatch_runs(id), stop_turn TEXT,
                UNIQUE(tasks_dir, source_session_id, request_id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS dispatch_one_queue_per_project
                ON dispatch_queues(tasks_dir) WHERE state <> 'finished';
            CREATE TABLE IF NOT EXISTS dispatch_queue_commands (
                queue_id INTEGER NOT NULL REFERENCES dispatch_queues(id),
                request_id TEXT NOT NULL, command TEXT NOT NULL,
                PRIMARY KEY (queue_id, request_id)
            );
            CREATE TABLE IF NOT EXISTS dispatch_integrations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, tasks_dir TEXT NOT NULL, target TEXT NOT NULL,
                run_id INTEGER NOT NULL UNIQUE REFERENCES dispatch_runs(id),
                state TEXT NOT NULL DEFAULT 'waiting', action_id TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS dispatch_one_integration
                ON dispatch_integrations(tasks_dir, target) WHERE state <> 'waiting';
        """)
        # Бэкенд и дочерний диспетчер могут одновременно открыть старую базу.
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        # Триггеры ссылаются на несколько таблиц. Обновление может их пересоздать, поэтому на это время
        # триггеры снимаем, а в конце создаём заново: иначе они сорвали бы обновление или пропали с таблицей.
        db.execute("DROP TRIGGER IF EXISTS dispatch_undelivered_message")
        db.execute("DROP TRIGGER IF EXISTS dispatch_expire_messages")
        if version == 0:
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN source_session_id TEXT")
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN context TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN constraints TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN question_version INTEGER")
        if version < 2:
            db.execute("DROP INDEX IF EXISTS dispatch_one_per_cwd")
            db.execute(f"""
                CREATE UNIQUE INDEX dispatch_one_per_cwd ON dispatch_runs(cwd)
                WHERE NOT ({FINISHED})
            """)
        if version < 3:
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN kind TEXT NOT NULL DEFAULT 'development'")
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN resolution TEXT")
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN prior_turn_id TEXT")
        if version < 4:
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN queue_id INTEGER REFERENCES dispatch_queues(id)")
            db.execute("CREATE INDEX dispatch_runs_queue ON dispatch_runs(queue_id, id)")
            db.execute("""
                CREATE TABLE dispatch_events_new (
                    id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES dispatch_runs(id),
                    kind TEXT NOT NULL, text TEXT NOT NULL, question_id TEXT, request_id TEXT,
                    queue_id INTEGER REFERENCES dispatch_queues(id), task_id TEXT,
                    UNIQUE(run_id, kind, request_id),
                    CHECK ((run_id IS NULL) <> (queue_id IS NULL))
                )
            """)
            db.execute("""
                INSERT INTO dispatch_events_new (id, run_id, kind, text, question_id, request_id)
                SELECT id, run_id, kind, text, question_id, request_id FROM dispatch_events
            """)
            db.execute("DROP TABLE dispatch_events")
            db.execute("ALTER TABLE dispatch_events_new RENAME TO dispatch_events")
        if version < 5:
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN recovery_event INTEGER")
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN manual_stop_turn TEXT")
            db.execute("""
                UPDATE dispatch_runs SET manual_stop_turn = (
                    SELECT stop_turn FROM dispatch_queues WHERE current_run = dispatch_runs.id
                ) WHERE id IN (SELECT current_run FROM dispatch_queues WHERE stop_turn IS NOT NULL)
            """)
        if version < 6:
            db.execute("ALTER TABLE dispatch_events ADD COLUMN occurred_at TEXT")
            db.execute("ALTER TABLE dispatch_runs ADD COLUMN route_status TEXT")
            db.execute("""
                CREATE TABLE dispatch_participants (
                    session_id TEXT PRIMARY KEY NOT NULL, state TEXT NOT NULL,
                    model TEXT, observed_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE INDEX dispatch_event_run ON dispatch_events(run_id, id)
            """)
            db.execute("""
                CREATE INDEX dispatch_dated_events ON dispatch_events(kind, occurred_at)
                WHERE occurred_at IS NOT NULL
            """)
        if version < 7:
            db.execute("ALTER TABLE dispatch_participants ADD COLUMN chat_name TEXT")
        if version < 8:
            db.execute("ALTER TABLE dispatch_participants ADD COLUMN reasoning_effort TEXT")
        if version < 9:
            columns = {column["name"] for column in db.execute("PRAGMA table_info(dispatch_messages)")}
            if "consultation" not in columns:
                db.execute("ALTER TABLE dispatch_messages ADD COLUMN consultation INTEGER NOT NULL DEFAULT 0")
            if "detail" not in columns:
                db.execute("ALTER TABLE dispatch_messages ADD COLUMN detail TEXT")
            db.execute("""
                CREATE TABLE IF NOT EXISTS dispatch_consultation_permissions (
                    run_id INTEGER PRIMARY KEY REFERENCES dispatch_runs(id), permissions TEXT NOT NULL
                )
            """)
        if version < 10:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(dispatch_runs)")}
            if "last_probe" not in columns:
                db.execute("ALTER TABLE dispatch_runs ADD COLUMN last_probe REAL")
                db.execute("ALTER TABLE dispatch_runs ADD COLUMN next_probe REAL")
                db.execute("ALTER TABLE dispatch_runs ADD COLUMN probe_step INTEGER NOT NULL DEFAULT 0")
            # До появления сверки обрыв после поставки навсегда исключал
            # поручение из наблюдения. История отказа остаётся на месте.
            db.execute(f"""
                UPDATE dispatch_runs AS r SET state = 'reconcile'
                WHERE state = 'failed' AND detail = 'Ход Codex прерван.'
                  AND kind = 'development' AND session_id IS NOT NULL AND turn_id IS NOT NULL
                  AND checks IS NOT NULL AND manual_stop_turn IS NOT turn_id
                  AND EXISTS (SELECT 1 FROM dispatch_workspaces w WHERE w.tasks_dir = r.tasks_dir
                              AND w.task_id = r.task_id AND w.cwd = r.cwd AND w.phase = 'delivered')
                  AND NOT EXISTS (SELECT 1 FROM dispatch_runs n WHERE n.tasks_dir = r.tasks_dir
                                  AND n.task_id = r.task_id AND n.id > r.id)
                  AND NOT EXISTS (SELECT 1 FROM dispatch_runs WHERE cwd = r.cwd AND NOT ({FINISHED}))
            """)
        if version < 11:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(dispatch_runs)")}
            if "limit_scope" not in columns:
                db.execute("ALTER TABLE dispatch_runs ADD COLUMN limit_scope TEXT")
        if version < 12:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(dispatch_events)")}
            if "origin" not in columns:
                db.execute("ALTER TABLE dispatch_events ADD COLUMN origin TEXT")
            # Отказ запроса записывался вместе с событием без request_id.
            db.execute("""
                UPDATE dispatch_events SET origin = 'refresh'
                WHERE kind = 'blocked' AND request_id IS NULL AND origin IS NULL
                AND EXISTS (SELECT 1 FROM dispatch_lead_actions a
                    WHERE a.run_id = dispatch_events.run_id AND a.kind = 'refresh'
                    AND a.state = 'failed' AND a.detail = dispatch_events.text)
            """)
        if version < 13:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(dispatch_events)")}
            if "details" not in columns:
                db.execute("ALTER TABLE dispatch_events ADD COLUMN details TEXT")
        if version < 14:
            # До этой версии обе стороны поручения всегда работали в Codex.
            for table, column in (("dispatch_runs", "lead_harness"), ("dispatch_queues", "lead_harness"),
                                  ("dispatch_transfers", "target_harness")):
                if column not in {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL DEFAULT 'codex'")
        if version < 15:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(dispatch_runs)")}
            if "activity" not in columns:
                db.execute("ALTER TABLE dispatch_runs ADD COLUMN activity TEXT")
                db.execute("ALTER TABLE dispatch_runs ADD COLUMN activity_event INTEGER")
            # Сведения относятся к одному идущему ходу. Обрыв связи его не заканчивает.
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS dispatch_forget_activity
                AFTER UPDATE OF state, turn_id, session_id ON dispatch_runs
                WHEN NEW.state NOT IN ('running', 'reconcile') OR NEW.turn_id IS NOT OLD.turn_id
                    OR NEW.session_id IS NOT OLD.session_id
                BEGIN
                    UPDATE dispatch_runs SET activity = NULL, activity_event = NULL
                    WHERE id = NEW.id AND activity IS NOT NULL;
                END
            """)
        if version < 16:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(dispatch_runs)")}
            if "previous_run" not in columns:
                # Чью работу продолжает поручение и кому достанется доработка сданной.
                db.execute("ALTER TABLE dispatch_runs ADD COLUMN previous_run INTEGER")
                db.execute("ALTER TABLE dispatch_runs ADD COLUMN next_executor TEXT")
        if version < 17:
            db.execute("""
                CREATE TABLE IF NOT EXISTS dispatch_limits (
                    harness TEXT PRIMARY KEY, until REAL NOT NULL, known INTEGER NOT NULL,
                    probe_run INTEGER, probe_at REAL
                )
            """)
            # Поручения, которые уже ждут лимита, держат среду с первого запуска этой версии.
            db.execute(f"""
                INSERT OR IGNORE INTO dispatch_limits (harness, until, known)
                SELECT harness, MAX(next_probe), 1 FROM dispatch_runs
                WHERE {WAITS_LIMIT} AND next_probe IS NOT NULL GROUP BY harness
            """)
        if version < 18:
            # Возврат принятой задачи: какую работу продолжает поручение и как отменить возврат.
            db.execute("""
                CREATE TABLE IF NOT EXISTS dispatch_reopened (
                    run_id INTEGER PRIMARY KEY REFERENCES dispatch_runs(id),
                    accepted_run INTEGER REFERENCES dispatch_runs(id), accepted_cwd TEXT,
                    stage TEXT NOT NULL, confirmed TEXT NOT NULL, withdrawn INTEGER NOT NULL DEFAULT 0
                )
            """)
            # Прежние папки возвращённых задач. Их уборка идёт отдельно от новой работы.
            db.execute("""
                CREATE TABLE IF NOT EXISTS dispatch_retired_workspaces (
                    tasks_dir TEXT NOT NULL, task_id TEXT NOT NULL, cwd TEXT PRIMARY KEY NOT NULL,
                    branch TEXT NOT NULL, base TEXT NOT NULL, target TEXT NOT NULL,
                    phase TEXT NOT NULL, detail TEXT, review_tree TEXT,
                    source_commit TEXT, merge_tip TEXT, integration_commit TEXT
                )
            """)
        if version < 19:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(dispatch_runs)")}
            if "network" not in columns:
                db.execute("ALTER TABLE dispatch_runs ADD COLUMN network TEXT")
        if version < 20:
            columns = {column["name"] for column in db.execute("PRAGMA table_info(dispatch_messages)")}
            if "source" not in columns:
                db.execute("ALTER TABLE dispatch_messages ADD COLUMN source TEXT NOT NULL DEFAULT 'board'")
        if version < 21:
            db.execute("""
                CREATE TABLE IF NOT EXISTS dispatch_read_only (
                    harness TEXT PRIMARY KEY, state TEXT NOT NULL, identity TEXT NOT NULL,
                    detail TEXT NOT NULL, checked_at REAL NOT NULL
                )
            """)
        if version < 23:
            # Выбранные модель и уровень. NULL — как настроено в среде.
            columns = {row["name"] for row in db.execute("PRAGMA table_info(dispatch_runs)")}
            for column in ("model", "effort", "choice_before", "choice_refused", "next_choice"):
                if column not in columns:
                    db.execute(f"ALTER TABLE dispatch_runs ADD COLUMN {column} TEXT")
            if "requested_model" not in {row["name"] for row in db.execute("PRAGMA table_info(dispatch_participants)")}:
                db.execute("ALTER TABLE dispatch_participants ADD COLUMN requested_model TEXT")
        if version < 24:
            # Пустой выбор следует за ведущим, в том числе при передаче прохода.
            if "executor_harness" not in {row["name"] for row in db.execute("PRAGMA table_info(dispatch_queues)")}:
                db.execute("ALTER TABLE dispatch_queues ADD COLUMN executor_harness TEXT NOT NULL DEFAULT ''")
        if version < 25:
            # Запуск может завершить сверка, замена исполнителя или смена этапа карточки.
            db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS dispatch_clear_finished_probe
                AFTER UPDATE OF state, next_probe ON dispatch_runs
                WHEN NEW.{FINISHED} AND (NEW.next_probe IS NOT NULL OR NEW.probe_step <> 0 OR NEW.limit_scope IS NOT NULL)
                BEGIN
                    UPDATE dispatch_runs SET next_probe = NULL, probe_step = 0, limit_scope = NULL WHERE id = NEW.id;
                END
            """)
            db.execute(f"""
                UPDATE dispatch_runs SET next_probe = NULL, probe_step = 0, limit_scope = NULL
                WHERE {FINISHED} AND (next_probe IS NOT NULL OR probe_step <> 0 OR limit_scope IS NOT NULL)
            """)
        if version < 26:
            # Расход ходов исполнителей. Числа лежат в JSON под именами среды.
            db.execute("""
                CREATE TABLE IF NOT EXISTS dispatch_turn_usage (
                    harness TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                    run_id INTEGER NOT NULL REFERENCES dispatch_runs(id),
                    parent_turn TEXT, agent TEXT, consultation INTEGER NOT NULL DEFAULT 0,
                    started_at REAL, ended_at REAL, outcome TEXT, model TEXT, effort TEXT, version TEXT,
                    tokens TEXT, models TEXT, session_tokens TEXT, context TEXT, limits TEXT,
                    nested INTEGER, source TEXT,
                    PRIMARY KEY (harness, session_id, turn_id)
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS dispatch_usage_run ON dispatch_turn_usage(run_id)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS dispatch_usage_sessions (
                    harness TEXT NOT NULL, session_id TEXT NOT NULL, mark TEXT NOT NULL,
                    settled INTEGER NOT NULL, turns INTEGER NOT NULL, skipped INTEGER NOT NULL,
                    problem TEXT, collected_at TEXT NOT NULL,
                    PRIMARY KEY (harness, session_id)
                )
            """)
            # Возобновлённая сессия снова даёт расход.
            db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS dispatch_usage_again
                AFTER UPDATE OF state, session_id ON dispatch_runs
                WHEN NEW.session_id IS NOT NULL AND NOT (NEW.{FINISHED})
                BEGIN
                    UPDATE dispatch_usage_sessions SET settled = 0
                    WHERE harness = NEW.harness AND session_id = NEW.session_id AND settled;
                END
            """)
        if version < 27:
            # Пользователь разрешил ведущему отвечать на вопросы исполнителей этого прохода.
            if "lead_answers" not in {row["name"] for row in db.execute("PRAGMA table_info(dispatch_queues)")}:
                db.execute("ALTER TABLE dispatch_queues ADD COLUMN lead_answers INTEGER NOT NULL DEFAULT 0")
        # Не дошедшее до сдачи сообщение исполнитель получит вопросом о сданной работе.
        db.execute(f"""
            CREATE TRIGGER dispatch_expire_messages
            AFTER UPDATE OF state, session_id ON dispatch_runs
            WHEN NEW.{FINISHED} OR OLD.session_id IS NOT NEW.session_id
            BEGIN
                UPDATE dispatch_messages SET consultation = 1
                WHERE run_id = OLD.id AND state = 'queued'
                    AND NEW.state = 'ready' AND OLD.session_id IS NEW.session_id;
                UPDATE dispatch_messages SET state = 'failed'
                WHERE run_id = OLD.id AND state = 'queued'
                    AND NOT (NEW.state = 'ready' AND OLD.session_id IS NEW.session_id);
            END
        """)
        db.execute(f"""
            CREATE TRIGGER dispatch_undelivered_message
            AFTER UPDATE OF state ON dispatch_messages
            WHEN NEW.state IN ('failed', 'unknown') AND OLD.state <> NEW.state AND NEW.source = 'lead'
            BEGIN
                INSERT INTO dispatch_events (run_id, kind, text, request_id, occurred_at)
                VALUES (NEW.run_id, '{UNDELIVERED_MESSAGE}',
                        CASE NEW.state WHEN 'unknown' THEN 'Неизвестно, дошло ли сообщение ведущего до исполнителя.'
                            ELSE 'Сообщение ведущего исполнителю не доставлено.' END || COALESCE(' ' || NEW.detail, ''),
                        NEW.id, strftime('%Y-%m-%dT%H:%M:%f000+00:00', 'now'));
                INSERT INTO dispatch_lead_delivery (event_id)
                SELECT event.id FROM dispatch_events event JOIN dispatch_runs run ON run.id = event.run_id
                WHERE event.run_id = NEW.run_id AND event.kind = '{UNDELIVERED_MESSAGE}'
                    AND event.request_id = NEW.id AND run.source_session_id IS NOT NULL;
            END
        """)
        if version < SCHEMA:
            db.execute(f"PRAGMA user_version = {SCHEMA}")
        db.commit()

    def find(self, tasks_dir: Path, task_id: str, *, with_events: bool = False) -> dict | None:
        if not self.path.is_file():
            return None
        with self.connection() as db:
            if with_events:
                db.execute("BEGIN")
            row = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? ORDER BY id DESC LIMIT 1
            """, (str(tasks_dir), task_id)).fetchone()
            if row is None:
                return None
            run = dict(row)
            if with_events:
                # Начало следующего хода снимает препятствие, даже если само событие
                # видно только в панели. В историю карточки эти строки не добавляем.
                events = db.execute(f"""
                    SELECT id, run_id, kind, text, question_id, request_id, occurred_at, origin FROM dispatch_events
                    WHERE run_id = ? AND (kind NOT IN {PANEL_EVENTS} OR kind IN {dispatch_display.TURN_BOUNDARIES})
                    ORDER BY id
                """, (run["id"],))
                run["events"] = []
                for event in events:
                    if event["kind"] in PANEL_EVENTS:
                        run["turn_boundary"] = event["id"]
                    else:
                        run["events"].append(dict(event, tasks_dir=run["tasks_dir"], task_id=task_id))
                # Время и место ответа в диалоге. В events ответы ведущего и Telegram не входят.
                run["reply_events"] = [dict(event) for event in db.execute(f"""
                    SELECT id, kind, request_id, occurred_at FROM dispatch_events
                    WHERE run_id = ? AND kind IN {REPLY_EVENTS} ORDER BY id
                """, (run["id"],))]
                run["replies"] = [dict(reply) for reply in db.execute("""
                    SELECT * FROM dispatch_replies WHERE run_id = ? ORDER BY question_version
                """, (run["id"],))]
                run["messages"] = [dict(message) for message in db.execute("""
                    SELECT id, run_id, request_id, text, state, detail, source, event_id FROM dispatch_messages WHERE run_id = ?
                    ORDER BY event_id
                """, (run["id"],))]
                run["previous_dialogue"] = [dict(entry) for entry in db.execute("""
                    SELECT COALESCE(message.id, event.id) AS id, event.kind, event.text, message.state, message.detail,
                           message.source, event.occurred_at
                    FROM dispatch_events event JOIN dispatch_runs run ON run.id = event.run_id
                    LEFT JOIN dispatch_messages message ON message.event_id = event.id
                    WHERE run.tasks_dir = ? AND run.task_id = ? AND run.id <> ?
                    AND event.kind IN ('message', 'message_reaction', 'message_answer')
                    ORDER BY event.id
                """, (str(tasks_dir), task_id, run["id"]))]
                action = db.execute("""
                    SELECT id, kind, state, detail, turn_id FROM dispatch_lead_actions
                    WHERE run_id = ? ORDER BY rowid DESC LIMIT 1
                """, (run["id"],)).fetchone()
                run["lead_action"] = dict(action) if action else None
                run["recovery"] = self._recovery_view(db, run)
            return run

    def accept_reply(self, tasks_dir: Path, task_id: str, run_id: int, session_id: str,
                     question_id: str, version: int, source: str, request_id: str, text: str,
                     refusal: DispatchError | None, lead: str = "") -> dict:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? AND id = ?
            """, (str(tasks_dir), task_id, run_id)).fetchone()
            # У нового исполнителя сессия ещё не открыта, а вопрос прежнего уже ждёт ответа.
            if not run or (run["session_id"] or "") != session_id or run["harness"] not in ADAPTERS:
                raise DispatchError("Адрес поручения или сессии исполнителя изменился.")
            previous = db.execute("""
                SELECT * FROM dispatch_replies WHERE run_id = ? AND source = ? AND request_id = ?
            """, (run_id, source, request_id)).fetchone()
            if previous:
                if (previous["question_id"], previous["question_version"], previous["text"]) != (question_id, version, text):
                    raise DispatchError("Этот идентификатор уже использован для другого ответа.")
                return dict(previous)
            if refusal:
                raise refusal
            if (run["question_id"] != question_id or run["question_version"] != version
                    or run["state"] in FINISHED_STATES):
                raise DispatchError("Открытый вопрос уже изменился или закрыт.")
            existing = db.execute("""
                SELECT * FROM dispatch_replies WHERE run_id = ? AND question_version = ?
            """, (run_id, version)).fetchone()
            if existing:
                return dict(existing)
            if source == "lead" and run["source_session_id"] != lead:
                raise DispatchError("Ответ доступен только текущему ведущему.", 403)
            reply = {"id": uuid4().hex, "run_id": run_id, "question_id": question_id,
                     "question_version": version, "source": source, "request_id": request_id,
                     "text": text, "state": "queued"}
            db.execute("""
                INSERT INTO dispatch_replies
                    (id, run_id, question_id, question_version, source, request_id, text)
                VALUES (:id, :run_id, :question_id, :question_version, :source, :request_id, :text)
            """, reply)
            if source == "board":
                self._event(db, run_id, "reply", text, question_id, reply["id"])
            else:
                # Ведущий уже знает ответ. Ему не нужно новое входящее.
                self._event(db, run_id, f"{source}_reply", "Получен ответ.", question_id, reply["id"])
            return reply

    def pending_replies(self, run_id: int) -> list[dict]:
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT reply.*, question.kind AS question_kind, question.text AS question_text
                FROM dispatch_replies reply LEFT JOIN dispatch_events question ON question.id = reply.question_version
                WHERE reply.run_id = ? AND reply.state IN ('queued', 'verifying')
            """, (run_id,))]

    def claim_reply(self, reply: dict) -> bool:
        # После этого состояния выполняется максимум одна отправка, даже при
        # падении процесса между записью и запросом к Codex.
        with self.connection() as db:
            return bool(db.execute(f"""
                UPDATE dispatch_replies SET state = 'verifying'
                WHERE id = :id AND state = 'queued' AND EXISTS (
                    SELECT 1 FROM dispatch_runs WHERE id = :run_id AND NOT ({FINISHED})
                    AND question_id = :question_id AND question_version = :question_version
                    AND (COALESCE(:question_kind, '') <> 'recovery_question' OR manual_stop_turn IS NOT turn_id)
                )
            """, reply).rowcount)

    def set_reply_state(self, reply: dict, state: str) -> bool:
        with self.connection() as db:
            return bool(db.execute("""
                UPDATE dispatch_replies SET state = ? WHERE id = ? AND state = 'verifying'
            """, (state, reply["id"])).rowcount)

    @staticmethod
    def _expire_queued_replies(db, run_id: int) -> None:
        db.execute("""
            UPDATE dispatch_replies SET state = 'superseded' WHERE run_id = ? AND state = 'queued'
        """, (run_id,))

    def accept_message(self, tasks_dir: Path, task_id: str, run_id: int, session_id: str,
                       request_id: str, text: str, task: dict | None, pipeline: Pipeline) -> dict:
        """Принять сообщение с доски."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? AND id = ?
            """, (str(tasks_dir), task_id, run_id)).fetchone()
            if not run or run["harness"] not in ADAPTERS:
                raise DispatchError("Адрес поручения или сессии исполнителя изменился.")
            previous = db.execute("""
                SELECT * FROM dispatch_messages WHERE run_id = ? AND request_id = ?
            """, (run_id, request_id)).fetchone()
            if previous:
                if (previous["session_id"], previous["text"]) != (session_id, text):
                    raise DispatchError("Этот идентификатор уже использован для другого сообщения.")
                return dict(previous)
            latest = db.execute("""
                SELECT MAX(id) FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ?
            """, (str(tasks_dir), task_id)).fetchone()[0]
            if run_id != latest or run["session_id"] != session_id:
                raise DispatchError("Адрес поручения или сессии исполнителя изменился.")
            work = self._workspace(db, tasks_dir, task_id)
            controls = _dialogue_controls(run, task, pipeline, work["phase"] if work else None,
                                          self._read_only(db, run["harness"]))
            if not controls["can_message"]:
                raise DispatchError(controls["consultation_notice"] or "Поручение закрыто или приостановлено.")
            return self._add_message(db, run, request_id, text, "board", controls["consultation"])

    def accept_lead_message(self, tasks_dir: Path, task_id: str, lead: str, request_id: str, text: str,
                            task: dict | None, pipeline: Pipeline) -> dict:
        """Принять дополнение ведущего к текущему поручению задачи."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # Повтор узнаёт судьбу сообщения, даже если поручение уже сменилось.
            previous = db.execute("""
                SELECT message.* FROM dispatch_messages message JOIN dispatch_runs run ON run.id = message.run_id
                WHERE run.tasks_dir = ? AND run.task_id = ? AND run.source_session_id = ? AND message.request_id = ?
                ORDER BY message.event_id DESC LIMIT 1
            """, (str(tasks_dir), task_id, lead, request_id)).fetchone()
            if previous:
                if (previous["source"], previous["text"]) != ("lead", text):
                    raise DispatchError("Этот идентификатор уже использован для другого сообщения.")
                return dict(previous)
            run = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? ORDER BY id DESC LIMIT 1
            """, (str(tasks_dir), task_id)).fetchone()
            if refusal := _lead_message_refusal(run, task_id, lead, task, pipeline):
                raise refusal
            return self._add_message(db, run, request_id, text, "lead", False)

    def _add_message(self, db, run, request_id: str, text: str, source: str, consultation: bool) -> dict:
        message = {"id": uuid4().hex, "run_id": run["id"], "session_id": run["session_id"],
                   "request_id": request_id, "text": text, "state": "queued", "source": source,
                   "consultation": consultation}
        message["event_id"] = self._event(db, run["id"], "message", text, request_id=message["id"])
        db.execute("""
            INSERT INTO dispatch_messages (id, run_id, session_id, request_id, text, event_id, consultation, source)
            VALUES (:id, :run_id, :session_id, :request_id, :text, :event_id, :consultation, :source)
        """, message)
        return message

    def pending_messages(self, run_id: int) -> list[dict]:
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM dispatch_messages WHERE run_id = ? AND captured = 0
                AND state IN ('queued', 'verifying', 'unknown', 'delivered') ORDER BY event_id
            """, (run_id,))]

    def claim_message(self, message: dict, turn_id: str | None, steered: bool) -> bool:
        with self.connection() as db:
            return bool(db.execute(f"""
                UPDATE dispatch_messages SET state = 'verifying', attempt_turn = ?, steered = ?
                WHERE id = ? AND state = 'queued' AND EXISTS (
                    SELECT 1 FROM dispatch_runs run WHERE run.id = dispatch_messages.run_id
                    AND run.session_id = dispatch_messages.session_id
                    AND ((dispatch_messages.consultation = 0 AND NOT (run.{FINISHED}))
                         OR (dispatch_messages.consultation = 1 AND run.state = 'ready'
                             AND COALESCE((SELECT phase FROM dispatch_workspaces
                                           WHERE tasks_dir = run.tasks_dir AND task_id = run.task_id), 'ready')
                                 IN ('ready', 'delivered')))
                    AND (run.manual_stop_turn IS NULL OR run.manual_stop_turn IS NOT run.turn_id)
                    AND run.id = (SELECT MAX(id) FROM dispatch_runs
                                  WHERE tasks_dir = run.tasks_dir AND task_id = run.task_id)
                )
                AND NOT EXISTS (
                    SELECT 1 FROM dispatch_messages earlier WHERE earlier.run_id = dispatch_messages.run_id
                    AND earlier.session_id = dispatch_messages.session_id
                    AND earlier.event_id < dispatch_messages.event_id
                    AND (earlier.state IN ('queued', 'verifying')
                         OR (earlier.consultation = 1 AND earlier.state = 'delivered' AND earlier.captured = 0))
                )
            """, (turn_id, steered, message["id"])).rowcount)

    def update_message(self, message: dict, state: str, turn_id: str | None = None,
                       detail: str | None = None) -> bool:
        with self.connection() as db:
            # Между захватом и ответом Codex поручение могло закрыться.
            return bool(db.execute(f"""
                UPDATE dispatch_messages SET delivery_turn = ?, detail = ?, consultation = CASE
                    WHEN ? = 'queued' AND EXISTS (
                        SELECT 1 FROM dispatch_runs run
                        WHERE run.id = dispatch_messages.run_id AND run.state = 'ready'
                    ) THEN 1 ELSE consultation END, state = CASE
                    WHEN ? = 'queued' AND NOT EXISTS (
                        SELECT 1 FROM dispatch_runs run WHERE run.id = dispatch_messages.run_id
                        AND run.session_id = dispatch_messages.session_id
                        AND (NOT (run.{FINISHED}) OR run.state = 'ready')
                        AND run.id = (SELECT MAX(id) FROM dispatch_runs
                                      WHERE tasks_dir = run.tasks_dir AND task_id = run.task_id)
                    ) THEN 'failed' ELSE ? END
                WHERE id = ? AND (state = 'verifying' OR (state = 'unknown' AND ? = 'delivered'))
            """, (turn_id, detail, state, state, state, message["id"], state)).rowcount)

    def end_consultation(self, message: dict, state: str, detail: str) -> bool:
        """Записать, почему вопрос о сданной работе остался без ответа."""
        with self.connection() as db:
            return bool(db.execute("""
                UPDATE dispatch_messages SET state = ?, detail = ?, captured = 1
                WHERE id = ? AND state = 'delivered' AND captured = 0
            """, (state, detail, message["id"])).rowcount)

    @staticmethod
    def _read_only(db, harness: str) -> dict | None:
        row = db.execute("SELECT * FROM dispatch_read_only WHERE harness = ?", (harness,)).fetchone()
        return dict(row) if row else None

    def read_only(self, harness: str) -> dict | None:
        """Чем кончилась проверка режима чтения. None — её ещё не было."""
        with self.connection() as db:
            return self._read_only(db, harness)

    def set_read_only(self, harness: str, state: str, identity: str = "", detail: str = "") -> bool:
        """Записать итог проверки. Возвращает, изменилось ли то, что видит человек."""
        with self.connection() as db:
            previous = self._read_only(db, harness)
            db.execute("INSERT OR REPLACE INTO dispatch_read_only VALUES (?, ?, ?, ?, ?)",
                       (harness, state, identity, detail, time()))
            return not previous or previous["state"] != state

    def forget_read_only(self, harness: str) -> None:
        with self.connection() as db:
            db.execute("DELETE FROM dispatch_read_only WHERE harness = ?", (harness,))

    def ready_runs(self) -> list[dict]:
        """Сданные поручения, последние в своих задачах."""
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT run.*, work.phase FROM dispatch_runs run
                LEFT JOIN dispatch_workspaces work ON work.tasks_dir = run.tasks_dir AND work.task_id = run.task_id
                WHERE run.state = 'ready' AND run.id = (SELECT MAX(id) FROM dispatch_runs
                    WHERE tasks_dir = run.tasks_dir AND task_id = run.task_id)
            """)]

    def review_message_sessions(self) -> list[dict]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT run.id, run.harness, run.model, run.effort, run.kind, message.session_id, run.state, run.tasks_dir, run.task_id, run.cwd,
                    MIN(message.state = 'unknown') AS only_unknown
                FROM dispatch_messages message JOIN dispatch_runs run ON run.id = message.run_id
                WHERE message.captured = 0 AND (message.state IN ('verifying', 'delivered')
                    OR (message.state = 'queued' AND message.consultation = 1 AND run.state = 'ready')
                    OR (message.state = 'unknown' AND run.state = 'ready'))
                AND (run.{FINISHED} OR message.session_id IS NOT run.session_id OR run.id <> (
                    SELECT MAX(id) FROM dispatch_runs WHERE tasks_dir = run.tasks_dir AND task_id = run.task_id
                ))
                GROUP BY run.id, message.session_id
            """)]

    @staticmethod
    def _require_idle_consultation(db, run_id: int) -> None:
        if db.execute("""
            SELECT 1 FROM dispatch_messages WHERE run_id = ? AND consultation = 1
            AND captured = 0 AND state IN ('verifying', 'delivered') LIMIT 1
        """, (run_id,)).fetchone():
            raise DispatchError("Дождитесь завершения консультации и повторите действие.")

    @staticmethod
    def _end_consultation(db, run_id: int) -> None:
        Store._require_idle_consultation(db, run_id)
        db.execute("""
            UPDATE dispatch_messages SET state = 'failed'
            WHERE run_id = ? AND consultation = 1 AND state = 'queued'
        """, (run_id,))

    def require_idle_consultation(self, tasks_dir: Path, task_id: str) -> None:
        if not self.path.is_file():
            return
        with self.connection() as db:
            row = db.execute("""
                SELECT MAX(id) AS id FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ?
            """, (str(tasks_dir), task_id)).fetchone()
            if row["id"] is not None:
                self._require_idle_consultation(db, row["id"])

    def expire_consultations(self, run_id: int) -> None:
        with self.connection() as db:
            db.execute("""
                UPDATE dispatch_messages SET state = 'failed'
                WHERE run_id = ? AND consultation = 1 AND state = 'queued'
            """, (run_id,))

    def consultation_permissions(self, run_id: int) -> dict | None:
        with self.connection() as db:
            row = db.execute("SELECT permissions FROM dispatch_consultation_permissions WHERE run_id = ?",
                             (run_id,)).fetchone()
            return json.loads(row["permissions"]) if row else None

    def save_consultation_permissions(self, run_id: int, permissions: dict) -> None:
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO dispatch_consultation_permissions VALUES (?, ?)",
                       (run_id, json.dumps(permissions)))

    def capture_message_output(self, message: dict, turn: Turn, output: list[tuple]) -> bool:
        with self.connection() as db:
            changed = False
            for kind, item_id, content in output:
                key = json.dumps([message["session_id"], turn.id, item_id], separators=(",", ":"))
                changed |= self._fact(db, message["run_id"], kind, content, key)
            if turn.state in {"completed", "failed", "interrupted"}:
                db.execute("UPDATE dispatch_messages SET captured = 1 WHERE id = ?", (message["id"],))
            return changed

    def cancel_limit(self, tasks_dir: Path, task_id: str, run_id: int, event_id: int) -> None:
        with self.connection() as db:
            changed = db.execute("""
                UPDATE dispatch_runs SET next_probe = NULL, limit_scope = NULL,
                    detail = CASE WHEN detail GLOB 'Продолжится после *' THEN 'Автопродолжение отменено.'
                                  ELSE detail || ' Автопродолжение отменено.' END
                WHERE id = ? AND tasks_dir = ? AND task_id = ? AND state = 'idle'
                    AND recovery_event = ? AND next_probe IS NOT NULL AND limit_scope IS NOT NULL
            """, (run_id, str(tasks_dir.resolve()), task_id, event_id))
            if not changed.rowcount:
                raise DispatchError("Ожидание уже изменилось. Сверьте поручение в диспетчере.")

    def update_limit(self, run, detail, reset=None, scope=None):
        with self.connection() as db:
            return db.execute("""
                UPDATE dispatch_runs SET detail = ?, next_probe = ?, limit_scope = ?, last_probe = ?
                WHERE id = ? AND state = 'idle' AND recovery_event = ? AND turn_id = ?
                    AND session_id = ? AND next_probe = ? AND question_id IS NULL
            """, (detail, reset, scope, time(), run["id"], run["recovery_event"], run["turn_id"],
                  run["session_id"], run["next_probe"])).rowcount

    def claim_limit_resume(self, run):
        # Отмена и отправка конкурируют за одну запись. После захвата допустима
        # только сверка сообщения по его ID, даже при потере ответа turn/start.
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._occupied_by(db, run) or not self._return_to_queue(db, run):
                return None
            changed = db.execute("""
                UPDATE dispatch_runs SET state = 'reconcile', next_probe = NULL, limit_scope = NULL,
                    recovery_event = NULL, detail = 'Сверяем продолжение после восстановления лимита.'
                WHERE id = :id AND state = 'idle' AND session_id = :session_id AND turn_id = :turn_id
                  AND recovery_event = :recovery_event AND next_probe = :next_probe
                  AND question_id IS NULL AND manual_stop_turn IS NOT turn_id
                  AND NOT EXISTS (SELECT 1 FROM dispatch_runs WHERE tasks_dir = :tasks_dir
                                  AND task_id = :task_id AND id > :id)
                  AND (queue_id IS NULL OR EXISTS (SELECT 1 FROM dispatch_queues
                       WHERE id = :queue_id AND (state = 'finished' OR
                             (current_run = :id AND stop_turn IS NULL AND state = 'active'))))
                  AND NOT EXISTS (SELECT 1 FROM dispatch_lead_actions WHERE run_id = :id
                                  AND state IN ('queued', 'verifying', 'started'))
                  AND NOT EXISTS (SELECT 1 FROM dispatch_messages WHERE run_id = :id
                                  AND state IN ('queued', 'verifying'))
                  AND NOT EXISTS (SELECT 1 FROM dispatch_replies WHERE run_id = :id
                                  AND state IN ('queued', 'verifying'))
            """, run)
            if not changed.rowcount:
                return None
            action = {"id": uuid4().hex, "kind": "resume", "state": "verifying", "prior_state": "idle",
                      "request_id": "limit:" + str(run["recovery_event"]), "run_id": run["id"]}
            db.execute("""
                INSERT INTO dispatch_lead_actions (id, run_id, kind, request_id, text, prior_state, state)
                VALUES (:id, :run_id, :kind, :request_id, '', :prior_state, :state)
            """, action)
            return action

    def wake_probes(self, tasks_dir: Path) -> None:
        # Вкладки лишь приближают срок. Запрос выполняет единственный процесс диспетчера.
        if self.path.is_file():
            now = time()
            with self.connection() as db:
                db.execute("""
                    UPDATE dispatch_runs SET next_probe = ?
                    WHERE tasks_dir = ? AND state = 'reconcile' AND next_probe > ?
                    AND last_probe <= ?
                """, (now, str(tasks_dir.resolve()), now, now - PROBE_DELAYS[0]))

    def active(self, *, due_only: bool = False) -> list[dict]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT run.*, event.kind AS recovery_kind, EXISTS(
                    SELECT 1 FROM dispatch_queues queue WHERE queue.id = run.queue_id
                        AND queue.current_run = run.id AND queue.state <> 'finished'
                ) AS in_open_queue
                FROM dispatch_runs run LEFT JOIN dispatch_events event ON event.id = run.recovery_event
                WHERE NOT (run.{FINISHED}) AND (NOT ? OR
                    (COALESCE(run.next_probe, 0) <= ? AND
                     (event.kind IS NOT 'recovery_limit' OR run.state = 'reconcile' OR run.next_probe IS NOT NULL))
                    OR run.state = 'suspended'
                    OR EXISTS (SELECT 1 FROM dispatch_lead_actions a WHERE a.run_id = run.id AND a.state = 'queued')
                    OR EXISTS (SELECT 1 FROM dispatch_queues q WHERE q.current_run = run.id AND q.stop_turn IS NOT NULL)
                ) ORDER BY run.id
            """, (due_only, time()))]

    def waiting_limit(self) -> list[dict]:
        """Поручения, которые ждут лимита. Их сессию до срока не опрашивают."""
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                f"SELECT * FROM dispatch_runs WHERE {WAITS_LIMIT} AND kind = 'development' ORDER BY id")]

    def waiting_network(self) -> list[dict]:
        """Поручения, которые ждут следующей попытки запуска. Паузу и отмену карточки замечают сразу."""
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM dispatch_runs WHERE state = 'idle' AND network IS NOT NULL AND kind = 'development'")
                if dispatch_network.waits(row)]

    def wait_network(self, run: dict, turn: Turn) -> None:
        """Назначить следующую попытку запуска, сорвавшегося из-за сети."""
        now = time()
        with self.connection() as db:
            state = dispatch_network.after_failure(json.loads(run["network"] or "null"), turn.id, now)
            if state["step"] == 0:
                self._fact(db, run["id"], "network", f"{turn.cause} Taskmark повторит запуск сам.", turn.id)
            if not state["told"] and now - state["since"] >= dispatch_network.TELL_AFTER:
                state["told"] = True
                self._event(db, run["id"], "blocked", "Сеть не появилась за полчаса, работа не начинается. "
                            f"{turn.cause} Taskmark продолжает попытки сам.", origin="service")
            moment = now + dispatch_network.pause(state)
            db.execute(f"""
                UPDATE dispatch_runs SET state = 'idle', turn_id = ?, detail = ?, network = ?, next_probe = ?,
                    last_probe = ?, probe_step = 0, recovery_event = NULL WHERE id = ? AND NOT ({FINISHED})
            """, (turn.id, dispatch_network.description(turn.cause, moment), json.dumps(state), moment, now, run["id"]))

    def network_retried(self, run: dict, turn_id: str) -> None:
        """Попытка отправлена. Если сорвётся и она, счёт пауз продолжится."""
        with self.connection() as db:
            state = json.loads(run["network"] or "null")
            if state:
                db.execute("UPDATE dispatch_runs SET network = ? WHERE id = ?",
                           (json.dumps({**state, "turn": turn_id}), run["id"]))

    def suspend(self, run: dict, reason: str) -> bool:
        """Приостановить поручение после завершённого хода."""
        with self.connection() as db:
            again = db.execute(f"""
                UPDATE dispatch_runs SET detail = ? WHERE id = ? AND state = '{SUSPENDED}' AND detail IS NOT ?
            """, (reason, run["id"], reason))
            if again.rowcount:
                return True
            item = db.execute(f"""
                UPDATE dispatch_runs SET state = '{SUSPENDED}', detail = ?
                WHERE id = ? AND session_id IS ? AND turn_id IS ? AND state <> '{SUSPENDED}' AND NOT ({FINISHED})
            """, (reason, run["id"], run["session_id"], run["turn_id"]))
            if item.rowcount:
                self._event(db, run["id"], "paused", reason)
            return bool(item.rowcount)

    @staticmethod
    def _limit_hold(db, harness: str, run_id: int | None = None) -> dict | None:
        """Ожидание лимита среды или None, если работу можно начинать."""
        row = db.execute("SELECT * FROM dispatch_limits WHERE harness = ?", (harness,)).fetchone()
        now = time()
        if row is None:
            return None
        if row["until"] > now:
            return {**dict(row), "probing": False}
        if row["probe_at"] and row["probe_run"] != run_id and now < row["probe_at"] + dispatch_limits.PROBE_TIME:
            return {**dict(row), "probing": True}
        return None

    def limit_hold(self, harness: str, run_id: int | None = None) -> dict | None:
        with self.connection() as db:
            return self._limit_hold(db, harness, run_id)

    @staticmethod
    def _set_limit(db, harness: str, reset: float | None) -> dispatch_limits.Wait:
        """Лимит исчерпан: вся среда ждёт. Возвращает, до какого времени."""
        current = db.execute("SELECT * FROM dispatch_limits WHERE harness = ?", (harness,)).fetchone()
        wait = dispatch_limits.decide(reset, time(), current)
        db.execute("INSERT OR REPLACE INTO dispatch_limits (harness, until, known) VALUES (?, ?, ?)",
                   (harness, wait.until, wait.known))
        return wait

    def set_limit(self, harness: str, reset: float | None) -> dispatch_limits.Wait:
        with self.connection() as db:
            return self._set_limit(db, harness, reset)

    def probe_limit(self, run: dict, *, early: bool = False) -> None:
        """Первая работа после срока проверяет лимит. early — человек продолжил её раньше срока."""
        with self.connection() as db:
            db.execute("""
                UPDATE dispatch_limits SET until = MIN(until, ?), probe_run = ?, probe_at = ?
                WHERE harness = ? AND probe_at IS NULL AND (? OR until <= ?)
            """, (time(), run["id"], time(), run["harness"], early, time()))

    def hold_start(self, run_id: int, detail: str) -> bool:
        """Отложить поручение без хода. Проект оно не занимает."""
        with self.connection() as db:
            return bool(db.execute(f"UPDATE dispatch_runs SET state = '{SUSPENDED}', detail = ? "
                                   "WHERE id = ? AND state = 'queued'", (detail, run_id)).rowcount)

    @staticmethod
    def _due_first(db, run) -> str | None:
        """Задача этого проекта, срок лимита которой наступил. Она продолжается раньше остальных."""
        row = db.execute(f"""
            SELECT task_id FROM dispatch_runs WHERE tasks_dir = ? AND id <> ? AND {WAITS_LIMIT}
                AND kind = 'development' AND limit_scope IS NOT NULL AND next_probe <= ? ORDER BY id LIMIT 1
        """, (run["tasks_dir"], run["id"], time())).fetchone()
        return row["task_id"] if row else None

    def due_first(self, run: dict) -> str | None:
        with self.connection() as db:
            return self._due_first(db, run)

    @staticmethod
    def _queue_pause(db, queue) -> dict | None:
        """До какого времени проход ждёт лимита и какая задача продолжится первой."""
        hold = Store._limit_hold(db, queue_executor(queue))
        if queue["state"] != "active" or not hold or hold["probing"]:
            return None
        first = db.execute(f"""
            SELECT task_id FROM dispatch_runs WHERE tasks_dir = ? AND harness = ? AND {WAITS_LIMIT}
                AND kind = 'development' AND next_probe IS NOT NULL ORDER BY id LIMIT 1
        """, (queue["tasks_dir"], queue_executor(queue))).fetchone()
        return {"until": hold["until"], "known": bool(hold["known"]), "task_id": first and first["task_id"]}

    @staticmethod
    def _occupied_by(db, run) -> str | None:
        row = db.execute(f"""
            SELECT task_id FROM dispatch_runs WHERE tasks_dir = ? AND id <> ? AND {OCCUPIES} AND kind <> 'discard' LIMIT 1
        """, (run["tasks_dir"], run["id"])).fetchone()
        return row["task_id"] if row else None

    @staticmethod
    def _return_to_queue(db, run) -> bool:
        """Вернуть поручение текущим в его проход. False: выдача прохода на паузе."""
        queue = db.execute("SELECT * FROM dispatch_queues WHERE id = ? AND state <> 'finished'",
                           (run["queue_id"],)).fetchone()
        if queue is None or queue["current_run"] == run["id"]:
            return True
        if queue["state"] != "active":
            return False
        db.execute("UPDATE dispatch_queues SET current_run = ?, detail = NULL WHERE id = ?", (run["id"], queue["id"]))
        return True

    def take_place(self, run: dict) -> bool:
        """Занять проект для поручения, которое ждало лимита."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._occupied_by(db, run) or not self._return_to_queue(db, run):
                return False
            return bool(db.execute(f"UPDATE dispatch_runs SET state = 'reconcile' WHERE id = ? AND {WAITS_LIMIT}",
                                   (run["id"],)).rowcount)

    def unsuspend(self, run: dict) -> bool:
        """Продолжить поручение после снятия паузы или показать, чего оно ждёт."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if run["next_probe"] and run["limit_scope"]:
                # Пауза снята раньше, чем вернулся лимит. Дальше ждём только его.
                hold = self._limit_hold(db, run["harness"])
                shown = run["next_probe"] if not hold or hold["known"] else None
                return bool(db.execute(f"""
                    UPDATE dispatch_runs SET state = 'idle', detail = ? WHERE id = ? AND state = '{SUSPENDED}'
                """, (dispatch_limits.description(shown), run["id"])).rowcount)
            other = self._occupied_by(db, run) or self._due_first(db, run)
            if other or not self._return_to_queue(db, run):
                what = "Продолжится" if run["session_id"] or run["previous_run"] else "Работа начнётся"
                detail = f"{what} после {other}." if other else "Продолжится, когда возобновят выдачу прохода."
                return bool(db.execute(f"""
                    UPDATE dispatch_runs SET detail = ? WHERE id = ? AND state = '{SUSPENDED}' AND detail IS NOT ?
                """, (detail, run["id"], detail)).rowcount)
            if not run["session_id"]:
                # Замена исполнителя. Сессию откроет обычный запуск, вопрос прежнего ждёт в поручении.
                return bool(db.execute(f"""
                    UPDATE dispatch_runs SET state = 'queued', detail = NULL WHERE id = ? AND state = '{SUSPENDED}'
                """, (run["id"],)).rowcount)
            state = "idle" if run["question_id"] or run["choice_refused"] else "reconcile"
            changed = db.execute(f"""
                UPDATE dispatch_runs SET state = ?, detail = choice_refused, recovery_event = NULL, limit_scope = NULL,
                    next_probe = NULL WHERE id = ? AND state = '{SUSPENDED}'
            """, (state, run["id"]))
            pending = db.execute("""
                SELECT 1 FROM dispatch_lead_actions WHERE run_id = ? AND state IN ('queued', 'verifying', 'started')
            """, (run["id"],)).fetchone()
            if changed.rowcount and state == "reconcile" and not pending:
                pause = db.execute("SELECT MAX(id) FROM dispatch_events WHERE run_id = ? AND kind = 'paused'",
                                   (run["id"],)).fetchone()[0]
                db.execute("""
                    INSERT INTO dispatch_lead_actions (id, run_id, kind, request_id, text, prior_state)
                    VALUES (?, ?, 'resume', ?, '', 'idle')
                """, (uuid4().hex, run["id"], f"pause:{pause}"))
            return bool(changed.rowcount)

    @staticmethod
    def _awaits_place(db, tasks_dir: Path) -> bool:
        """Есть приостановленное поручение, которое пора продолжить раньше новой задачи."""
        if db.execute(f"""
            SELECT 1 FROM dispatch_runs run WHERE tasks_dir = ? AND {WAITS_LIMIT} AND (
                (limit_scope IS NOT NULL AND next_probe <= ?)
                OR EXISTS (SELECT 1 FROM dispatch_lead_actions a WHERE a.run_id = run.id AND a.state = 'queued')
                OR EXISTS (SELECT 1 FROM dispatch_replies r WHERE r.run_id = run.id AND r.state = 'queued'))
        """, (str(tasks_dir), time())).fetchone():
            return True
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        for run in db.execute(f"""
            SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND state = '{SUSPENDED}'
        """, (str(tasks_dir),)).fetchall():
            task = parse_task(tasks_dir, run["task_id"])
            if (not (run["next_probe"] and run["limit_scope"])
                    and not Store._limit_hold(db, run["harness"], run["id"]) and Store._may_resume(db, run, task, pipeline)
                    and (run["session_id"] or not _start_hold(tasks_dir, task, pipeline, "Работа"))):
                return True
        return False

    @staticmethod
    def _may_resume(db, run, task: dict | None, pipeline: Pipeline) -> bool:
        """Начатый возврат продолжают и с этапа проверки: карточку он мог не успеть перевести."""
        return _may_continue(task, pipeline) or bool(
            task and task["meta"].get("status") == _review_status(pipeline)
            and not stall_of(task["meta"])["paused"] and Store._return_begun(db, run))

    @staticmethod
    def _return_begun(db, run) -> bool:
        """Исполнитель получил замечания и ещё не сдал доработку."""
        last = {row["kind"]: row["id"] for row in db.execute("""
            SELECT kind, MAX(id) AS id FROM dispatch_events
            WHERE run_id = ? AND kind IN ('returned', 'ready') GROUP BY kind
        """, (run["id"],))}
        if "returned" not in last or run["session_id"] and last["returned"] < last.get("ready", 0):
            return False
        work = Store._workspace(db, run["tasks_dir"], run["task_id"])
        return not (run["checks"] and work and work["phase"] == "delivered")

    def may_resume(self, run: dict, task: dict | None, pipeline: Pipeline) -> bool:
        with self.connection() as db:
            return self._may_resume(db, run, task, pipeline)

    def board_markers(self, tasks_dir: Path) -> dict[str, dict]:
        if not self.path.is_file():
            return {}
        with self.connection() as db:
            db.execute("BEGIN")
            markers = {}
            runs = db.execute(f"""
                SELECT run.*,
                       question_id IS NOT NULL AND NOT ({FINISHED}) AS has_question,
                       {_CURRENT_REPLY_STATE} AS reply_state
                FROM dispatch_runs run
                WHERE id IN (SELECT MAX(id) FROM dispatch_runs WHERE tasks_dir = ?
                             AND kind <> 'discard' AND resolution IS NOT 'queue_invalidated' GROUP BY task_id)
                  AND state NOT IN ('paused', 'closed')
                  AND NOT EXISTS (SELECT 1 FROM dispatch_events event WHERE event.run_id = run.id
                                  AND event.kind IN ('accepted', 'completed'))
            """, (str(tasks_dir),))
            for row in runs:
                run = dict(row)
                run["recovery"] = self._recovery_view(db, run)
                if run["state"] == "ready" and (action := self._last_return(db, run["id"])):
                    run["return_state"] = action["state"]
                state = display_state(run, REPLY_DELIVERY.get(run["reply_state"]) if run["has_question"] else None)
                if state == "idle" and not run["next_probe"]:
                    event = db.execute(f"""
                        SELECT kind FROM dispatch_events WHERE run_id = ? AND
                        (kind IN {dispatch_display.TURN_BOUNDARIES} OR kind = 'blocked' AND origin = 'executor')
                        ORDER BY id DESC LIMIT 1
                    """, (run["id"],)).fetchone()
                    if event and event["kind"] == "blocked":
                        state = "obstacle"
                if state == "running" and self._return_begun(db, run):
                    run["revision"] = True
                run["display_state"] = state
                markers[run["task_id"]] = run
            return markers

    @staticmethod
    def _active_in(db, tasks_dir: Path, task_id: str) -> dict | None:
        row = db.execute(f"""
            SELECT * FROM dispatch_runs WHERE (tasks_dir = ? OR cwd = ?) AND NOT ({FINISHED})
            AND ((tasks_dir = ? AND task_id = ?) OR (kind <> 'discard' AND {OCCUPIES}))
            ORDER BY (task_id = ?) DESC, id LIMIT 1
        """, (str(tasks_dir), str(tasks_dir.parent), str(tasks_dir), task_id, task_id)).fetchone()
        if row is None:
            return None
        if row["tasks_dir"] != str(tasks_dir) or row["task_id"] != task_id:
            raise DispatchError(f"В этой папке уже выполняется {row['task_id']}.")
        return dict(row)

    def active_in(self, tasks_dir: Path, task_id: str) -> dict | None:
        if not self.path.is_file():
            return None
        with self.connection() as db:
            return self._active_in(db, tasks_dir, task_id)

    def is_assigned(self, tasks_dir: Path, task_id: str) -> bool:
        """Есть ли у самой задачи незавершённое поручение."""
        if not self.path.is_file():
            return False
        with self.connection() as db:
            return db.execute(f"SELECT 1 FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? AND NOT ({FINISHED})",
                              (str(tasks_dir), task_id)).fetchone() is not None

    def work_started(self, run: dict) -> bool:
        """Получал ли исполнитель хотя бы один ход в этой рабочей папке."""
        with self.connection() as db:
            return db.execute("""
                SELECT 1 FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? AND cwd = ?
                AND turn_id IS NOT NULL LIMIT 1
            """, (run["tasks_dir"], run["task_id"], run["cwd"])).fetchone() is not None

    def enqueue(self, tasks_dir: Path, task_id: str, source: str, text: str, context: str,
                constraints: str, work: dict, *, local: bool = False,
                lead_harness: str = DEFAULT_HARNESS, harness: str = "", choice: Choice = (None, None)) -> dict:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = self._active_in(db, tasks_dir, task_id)
            if existing:
                return existing
            if self._holding_queue(db, tasks_dir):
                raise DispatchError("Завершите или используйте текущий проход по очереди проекта.")
            run = self._enqueue(db, tasks_dir, task_id, source, text, context, constraints, work, local=local,
                                lead_harness=lead_harness, harness=harness, choice=choice)
            hold = None if local else self._limit_hold(db, run["harness"])
            if hold:
                run.update(state=SUSPENDED, detail=dispatch_limits.hold_text("Работа начнётся", agent_name(run), hold))
                db.execute("UPDATE dispatch_runs SET state = ?, detail = ? WHERE id = ?",
                           (run["state"], run["detail"], run["id"]))
            return run

    @staticmethod
    def _latest(db, tasks_dir: Path, task_id: str):
        return db.execute("""
            SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? ORDER BY id DESC LIMIT 1
        """, (str(tasks_dir), task_id)).fetchone()

    @staticmethod
    def _enqueue(db, tasks_dir: Path, task_id: str, source: str, text: str, context: str,
                 constraints: str, work: dict, *, local: bool = False, queue_id: int | None = None,
                 lead_harness: str, harness: str = "", previous_run: int | None = None,
                 choice: Choice = (None, None)) -> dict:
        latest = Store._latest(db, tasks_dir, task_id)
        # Замена не запустилась, работа прежнего ещё не принята.
        retried = (not local and not previous_run and latest and latest["state"] == "failed"
                   and latest["previous_run"] and not latest["session_id"])
        if retried:
            previous_run = latest["id"]
        # Исполнитель по умолчанию работает в той же среде, что и ведущий.
        item = db.execute("""
            INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, lead_harness, source_session_id,
                                       request, context, constraints, state, session_id, kind, queue_id, previous_run,
                                       model, effort)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (str(tasks_dir), task_id, work["cwd"], harness or lead_harness, lead_harness, source, text, context, constraints,
              "running" if local else "queued", source if local else None,
              "local" if local else "development", queue_id, previous_run, *choice))
        Store._event(db, item.lastrowid, "launch", "Поручение выдано.", request_id="launch")
        run = dict(db.execute("SELECT * FROM dispatch_runs WHERE id = ?", (item.lastrowid,)).fetchone())
        if retried:
            Store._replaced_event(db, latest, run, "launch")
        return run

    @staticmethod
    def _replaced_event(db, run, new, key: str) -> None:
        former = next((item for item in reversed(Store._predecessors(db, new)) if item["session_id"]), None)
        if run["session_id"] or run["state"] != "failed" or not former:
            text = f"Исполнитель сменился: {agent_name(former or run)} → {agent_name(new)}. Рабочая папка прежняя."
        else:
            text = f"Повторный запуск: исполнитель {agent_name(new)}. До него работал {agent_name(former)}."
        Store._fact(db, new["id"], "executor_replaced", text, key)

    @staticmethod
    def _predecessors(db, run) -> list[dict]:
        """Поручения прежних исполнителей этой работы, от первого к последнему."""
        chain = []
        while run["previous_run"]:
            run = db.execute("SELECT * FROM dispatch_runs WHERE id = ?", (run["previous_run"],)).fetchone()
            chain.insert(0, dict(run))
        return chain

    @staticmethod
    def _earlier(db, run) -> list[dict]:
        """Все поручения, работу которых продолжает это, в том числе принятые до возврата."""
        chain = []
        while run:
            former = Store._predecessors(db, run)
            chain[:0] = former
            first = former[0] if former else run
            link = db.execute("SELECT accepted_run FROM dispatch_reopened WHERE run_id = ?", (first["id"],)).fetchone()
            run = None
            if link and link["accepted_run"]:
                # Между приёмкой и этим поручением могли быть отозванные и неудавшиеся возвраты.
                between = [dict(row) for row in db.execute("""
                    SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? AND id >= ? AND id < ?
                    AND kind <> 'discard' ORDER BY id
                """, (first["tasks_dir"], first["task_id"], link["accepted_run"], first["id"]))]
                chain[:0] = between
                run = between[0]
        return chain

    @staticmethod
    def _reopened(db, run) -> dict | None:
        """Поручение, которым продолжилась принятая работа после возврата, или None."""
        row = db.execute("""
            SELECT later.* FROM dispatch_runs later
            LEFT JOIN dispatch_reopened link ON link.run_id = later.id
            WHERE later.tasks_dir = ? AND later.task_id = ? AND later.id > ? AND later.kind IN ('development', 'local')
              AND link.withdrawn IS NOT 1 AND EXISTS (
                  SELECT 1 FROM dispatch_reopened back JOIN dispatch_runs started ON started.id = back.run_id
                  WHERE back.withdrawn = 0 AND started.tasks_dir = later.tasks_dir
                    AND started.task_id = later.task_id AND started.id > ?)
            ORDER BY later.id DESC LIMIT 1
        """, (run["tasks_dir"], run["task_id"], run["id"], run["id"])).fetchone()
        return dict(row) if row else None

    def former_session(self, run: dict) -> dict | None:
        """Последний из прежних исполнителей, который успел открыть сессию."""
        if not run["previous_run"]:
            return None
        with self.connection() as db:
            return next((item for item in reversed(self._predecessors(db, run)) if item["session_id"]), None)

    def handover(self, run: dict) -> str:
        """Что новый исполнитель должен знать о работе прежнего."""
        if not run["previous_run"]:
            return ""
        with self.connection() as db:
            chain = self._predecessors(db, run)
            text = (
                f"\n\nТы продолжаешь эту задачу вместо прежнего исполнителя {agent_name(chain[-1])}. Его переписка тебе "
                "недоступна. Рабочая папка и ветка прежние, в папке могут быть незакоммиченные правки. Прочитай карточку "
                "с комментариями, сверь git status и git diff, сохрани сделанное и продолжай с того места, где работа "
                "остановилась. Если карточка уже в рабочем статусе, повторно её не бери.")
            marks = ", ".join("?" * len(chain))
            ids = [item["id"] for item in chain]
            orders = [row["text"] for row in db.execute(f"""
                SELECT text FROM dispatch_events WHERE run_id IN ({marks}) AND kind = 'returned'
                AND id > COALESCE((SELECT MAX(id) FROM dispatch_events WHERE run_id IN ({marks}) AND kind = 'ready'), 0)
                ORDER BY id
            """, (*ids, *ids))]
            orders += [row["text"] for row in db.execute(f"""
                SELECT text FROM dispatch_lead_actions WHERE run_id IN ({marks}) AND kind IN ('resume', 'recover')
                AND text <> '' ORDER BY rowid
            """, ids)]
            orders = [order for order in dict.fromkeys(orders) if order not in run["request"]]
            if orders:
                text += "\n\nУказания, которые прежний исполнитель мог не выполнить:\nВедущий:\n" + "\n\n".join(orders)
            answers = [f"Вопрос: {row['question']}\nОтвет: {row['text']}" for row in db.execute(f"""
                SELECT reply.text, COALESCE(question.text, '') AS question FROM dispatch_replies reply
                LEFT JOIN dispatch_events question ON question.id = reply.question_version
                WHERE reply.run_id IN ({marks}) AND reply.state <> 'superseded' ORDER BY reply.question_version
            """, ids)]
            if answers:
                text += "\n\nОтветы пользователя прежнему исполнителю:\n" + "\n\n".join(answers)
            if run["question"]:
                text += (
                    f"\n\nОткрытый вопрос прежнего исполнителя перешёл к тебе и уже сохранён:\n{run['question']}\n"
                    "Второй раз его не задавай. Изучи работу, сделай то, что от ответа не зависит, и заверши ход: "
                    "ответ придёт отдельным сообщением в эту сессию.")
            return text

    @staticmethod
    def _workspace(db, tasks_dir: Path, task_id: str) -> dict | None:
        row = db.execute(
            "SELECT * FROM dispatch_workspaces WHERE tasks_dir = ? AND task_id = ?",
            (str(tasks_dir), task_id),
        ).fetchone()
        return dict(row) if row else None

    def workspace(self, tasks_dir: Path, task_id: str) -> dict | None:
        if not self.path.is_file():
            return None
        with self.connection() as db:
            return self._workspace(db, tasks_dir, task_id)

    @staticmethod
    def _used(db, work: dict) -> bool:
        """Открывал ли исполнитель сессию в этой рабочей копии, в том числе в своём чате."""
        return db.execute("""
            SELECT 1 FROM dispatch_runs WHERE cwd = ?
            AND (session_id IS NOT NULL OR turn_id IS NOT NULL) LIMIT 1
        """, (work["cwd"],)).fetchone() is not None

    def workspace_used(self, work: dict) -> bool:
        with self.connection() as db:
            return self._used(db, work)

    def prepare_workspace(self, tasks_dir: Path, task_id: str) -> dict:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            work = self._workspace(db, tasks_dir, task_id)
            existing = work is not None
            if work is None:
                self._reserve_workspace(db, tasks_dir, task_id)
                # После аварии повтор узнает выданные Git-ветку и путь.
                db.commit()
                db.execute("BEGIN IMMEDIATE")
                work = self._workspace(db, tasks_dir, task_id)
            if work["phase"] in ACCEPTED_PHASES:
                raise DispatchError(f"{task_id} уже принята. Чтобы доработать её, верните задачу с замечаниями: "
                                    f'`py tasks/set_status.py dispatch return {task_id} "замечания" --request-id ID`.')
            if work["phase"] not in DELIVERY_PHASES | STARTABLE_WORKSPACES:
                raise DispatchError("Задача уже ожидает или завершила интеграцию.")
            if work["phase"] in {"ready", "blocked", "delivered", "confirmed"}:
                base = ((work["integration_commit"] or work["base"]) if work["phase"] == "delivered"
                        else work["base"])
                db.execute("""
                    UPDATE dispatch_workspaces SET phase = 'working', review_tree = NULL, detail = NULL,
                        source_commit = NULL, merge_tip = NULL, integration_commit = NULL, base = ?
                    WHERE tasks_dir = ? AND task_id = ?
                """, (base, str(tasks_dir), task_id))
            dispatch_git.provision(work)
            if existing and work["phase"] == "working":
                # Для --local отказ предшествует созданию запуска. В очереди
                # текущая строка уже создана, но ход ещё не выдан.
                prior = db.execute("""
                    SELECT state, resolution, detail FROM dispatch_runs
                    WHERE cwd = ? AND state != 'queued' ORDER BY id DESC LIMIT 1
                """, (work["cwd"],)).fetchone()
                if not self._used(db, work) and (not prior or (prior["state"] == "failed" and (
                        prior["resolution"] == "environment" or
                        (prior["detail"] or "").startswith("Не удалось проверить окружение:")))):
                    base = dispatch_git.refresh_unstarted(work)
                    db.execute("UPDATE dispatch_workspaces SET base = ? WHERE cwd = ?", (base, work["cwd"]))
                    work["base"] = base
            return work

    @staticmethod
    def _reserve_workspace(db, tasks_dir: Path, task_id: str) -> dict:
        configured = dispatch_git.target_branch(config.load_project_config(tasks_dir))
        key = f"{task_id}-{uuid4().hex[:12]}"
        cwd, target, base = dispatch_git.plan(tasks_dir, (configured or "").strip(), key)
        db.execute("""
            INSERT INTO dispatch_workspaces (tasks_dir, task_id, cwd, branch, base, target)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (str(tasks_dir), task_id, str(cwd), f"taskmark/{key}", base, target))
        return Store._workspace(db, tasks_dir, task_id)

    @staticmethod
    def _move_workspace(db, source: str, target: str, cwd: str) -> None:
        db.execute(f"INSERT OR REPLACE INTO {target} ({WORKSPACE_FIELDS}) "
                   f"SELECT {WORKSPACE_FIELDS} FROM {source} WHERE cwd = ?", (cwd,))
        db.execute(f"DELETE FROM {source} WHERE cwd = ?", (cwd,))

    @staticmethod
    def _retire_workspace(db, work: dict) -> None:
        """Освободить задаче место для новой папки. Прежняя убирается сама, сохранённая остаётся на диске."""
        if work["phase"] == "confirmed":
            db.execute("UPDATE dispatch_workspaces SET phase = 'cleaning', detail = NULL WHERE cwd = ?", (work["cwd"],))
        Store._move_workspace(db, "dispatch_workspaces", "dispatch_retired_workspaces", work["cwd"])

    def retry_retired(self, tasks_dir: Path, task_id: str) -> bool:
        """Повторить уборку прежних папок, которые сохранили из-за посторонних файлов."""
        with self.connection() as db:
            db.execute("""
                UPDATE dispatch_retired_workspaces SET phase = 'cleaning', detail = NULL
                WHERE tasks_dir = ? AND task_id = ? AND phase = 'integrated' AND detail IS NOT NULL
            """, (str(tasks_dir), task_id))
            return db.execute("""
                SELECT 1 FROM dispatch_retired_workspaces WHERE tasks_dir = ? AND task_id = ? AND phase = 'cleaning'
            """, (str(tasks_dir), task_id)).fetchone() is not None

    def workspace_run(self, work: dict) -> dict | None:
        """Последнее поручение, которое работало в этой папке."""
        with self.connection() as db:
            row = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? AND cwd = ? ORDER BY id DESC LIMIT 1
            """, (work["tasks_dir"], work["task_id"], work["cwd"])).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _drop_wakeup(db, entry) -> None:
        # Отправленное сообщение остаётся: его исход сверяется по истории сессии.
        db.execute("DELETE FROM dispatch_lead_actions WHERE id = ? AND state = 'queued'", (entry["action_id"],))

    @staticmethod
    def _leave_integration(db, entry) -> None:
        """Освободить место. Вернувшийся исполнитель проверяет объединение заново."""
        Store._drop_wakeup(db, entry)
        db.execute("DELETE FROM dispatch_integrations WHERE id = ?", (entry["id"],))
        if entry["state"] == "active":
            db.execute("UPDATE dispatch_runs SET checks = NULL WHERE id = ? AND state <> 'ready'", (entry["run_id"],))

    @staticmethod
    def _advance_integrations(db) -> bool:
        """Снять остановившихся с очереди и передать свободные места следующим.

        waiting — ждёт, called — место отдано и исполнителя будят, active — вносит правки.
        """
        before = db.total_changes
        for entry in db.execute("""
            SELECT entry.*, run.state AS run_state, run.question_id, run.recovery_event, run.probe_step,
                   action.state AS wakeup, EXISTS (
                       SELECT 1 FROM dispatch_integrations other WHERE other.state = 'waiting'
                       AND other.tasks_dir = entry.tasks_dir AND other.target = entry.target
                   ) AS wanted
            FROM dispatch_integrations entry JOIN dispatch_runs run ON run.id = entry.run_id
            LEFT JOIN dispatch_lead_actions action ON action.id = entry.action_id
            ORDER BY entry.id
        """).fetchall():
            idle = entry["run_state"] == "idle"
            stopped = (entry["run_state"] in {*FINISHED_STATES, SUSPENDED} or entry["question_id"] is not None
                       or (idle and entry["recovery_event"] is not None))
            if entry["state"] == "active":
                stopped = stopped or idle
            elif entry["state"] == "called":
                stopped = stopped or (idle and entry["wakeup"] not in {"queued", "verifying", "started"})
            # Ответа на запрос разрешения или связи с сессией можно ждать часами.
            # Место отдаём, только если оно кому-то нужно.
            stuck = entry["wanted"] and (entry["run_state"] == "input" or (
                entry["run_state"] == "reconcile" and entry["probe_step"] >= INTEGRATION_PROBES))
            if stopped or (stuck and entry["state"] == "active"):
                Store._leave_integration(db, entry)
            elif stuck and entry["state"] == "called":
                Store._drop_wakeup(db, entry)
                db.execute("UPDATE dispatch_integrations SET state = 'waiting', action_id = NULL WHERE id = ?",
                           (entry["id"],))
        for entry in db.execute("""
            SELECT MIN(entry.id) AS id, entry.run_id FROM dispatch_integrations entry
            JOIN dispatch_runs run ON run.id = entry.run_id
            WHERE entry.state = 'waiting' AND run.state IN ('idle', 'running') AND NOT EXISTS (
                SELECT 1 FROM dispatch_integrations other WHERE other.state <> 'waiting'
                AND other.tasks_dir = entry.tasks_dir AND other.target = entry.target)
            GROUP BY entry.tasks_dir, entry.target
        """).fetchall():
            action = uuid4().hex
            db.execute("""
                INSERT INTO dispatch_lead_actions (id, run_id, kind, request_id, text, prior_state)
                VALUES (?, ?, 'integrate', ?, '', 'idle')
            """, (action, entry["run_id"], action))
            db.execute("UPDATE dispatch_integrations SET state = 'called', action_id = ? WHERE id = ?",
                       (action, entry["id"]))
        return db.total_changes != before

    def advance_integrations(self) -> bool:
        if not self.path.is_file():
            return False
        with self.connection() as db:
            if not db.execute("SELECT 1 FROM dispatch_integrations LIMIT 1").fetchone():
                return False
            db.execute("BEGIN IMMEDIATE")
            return self._advance_integrations(db)

    def join_integration(self, work: dict, run: dict) -> bool:
        """Встать в очередь или занять своё место. False: правки вносит другая задача."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # Команда пришла из сессии: ход идёт, даже если опрос его ещё не увидел.
            db.execute(f"UPDATE dispatch_runs SET state = 'running' WHERE id = ? AND state IN ('idle', '{SUSPENDED}')",
                       (run["id"],))
            db.execute("""
                INSERT INTO dispatch_integrations (tasks_dir, target, run_id) VALUES (?, ?, ?)
                ON CONFLICT(run_id) DO NOTHING
            """, (work["tasks_dir"], work["target"], run["id"]))
            self._advance_integrations(db)
            entry = db.execute("SELECT * FROM dispatch_integrations WHERE run_id = ?", (run["id"],)).fetchone()
            if entry is None or entry["state"] == "waiting":
                return False
            if entry["state"] == "called":
                self._drop_wakeup(db, entry)
                db.execute("UPDATE dispatch_integrations SET state = 'active' WHERE id = ?", (entry["id"],))
                db.execute("UPDATE dispatch_runs SET checks = NULL WHERE id = ?", (run["id"],))
            return True

    def holds_integration(self, work: dict, run: dict) -> bool:
        """Есть ли место у задачи. Сдачу, начатую до появления очереди, принимаем на свободное."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            entry = db.execute("""
                SELECT * FROM dispatch_integrations WHERE tasks_dir = ? AND target = ?
                ORDER BY run_id = ? DESC, state = 'waiting' LIMIT 1
            """, (work["tasks_dir"], work["target"], run["id"])).fetchone()
            if entry:
                return entry["run_id"] == run["id"] and entry["state"] == "active"
            if not run["checks"]:
                return False
            db.execute("INSERT INTO dispatch_integrations (tasks_dir, target, run_id, state) VALUES (?, ?, ?, 'active')",
                       (work["tasks_dir"], work["target"], run["id"]))
            return True

    def finish_integration(self, run: dict) -> None:
        with self.connection() as db:
            db.execute("DELETE FROM dispatch_integrations WHERE run_id = ?", (run["id"],))

    def integration_busy(self, work: dict) -> bool:
        """Вносит ли правки в ветку этой задачи кто-то из исполнителей."""
        with self.connection() as db:
            return db.execute("""
                SELECT 1 FROM dispatch_integrations WHERE tasks_dir = ? AND target = ? AND state <> 'waiting'
            """, (work["tasks_dir"], work["target"])).fetchone() is not None

    def awaits_integration(self, run: dict) -> bool:
        """Закончил ли исполнитель ход в ожидании очереди."""
        with self.connection() as db:
            return db.execute("""
                SELECT 1 FROM dispatch_integrations entry
                LEFT JOIN dispatch_lead_actions action ON action.id = entry.action_id
                WHERE entry.run_id = ? AND (entry.state = 'waiting'
                    OR (entry.state = 'called' AND action.state = 'queued'))
            """, (run["id"],)).fetchone() is not None

    def integrations(self, tasks_dir: Path) -> dict[str, dict]:
        """Кто вносит правки и кто ждёт: состояние, место, номер задачи, занявшей ветку, и имя ветки."""
        if not self.path.is_file():
            return {}
        with self.connection() as db:
            rows = db.execute("""
                SELECT entry.target, entry.state, run.task_id FROM dispatch_integrations entry
                JOIN dispatch_runs run ON run.id = entry.run_id WHERE entry.tasks_dir = ? ORDER BY entry.id
            """, (str(tasks_dir),)).fetchall()
        holders = {row["target"]: row["task_id"] for row in rows if row["state"] != "waiting"}
        places: dict[str, int] = {}
        result = {}
        for row in rows:
            waiting = row["state"] == "waiting"
            if waiting:
                places[row["target"]] = places.get(row["target"], 0) + 1
            result[row["task_id"]] = {"state": "waiting" if waiting else "active",
                                      "position": places[row["target"]] if waiting else 0,
                                      "holder": holders.get(row["target"]),
                                      "branch": row["target"].removeprefix("refs/heads/")}
        return result

    def change_workspace(self, work: dict, *, record_acceptance: bool = False, accepted_in: str = "",
                         by_lead: bool = False, ending_review: int | None = None,
                         review_note: Callable[[], None] | None = None,
                         **fields) -> bool:
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.connection() as db:
            if ending_review is not None:
                db.execute("BEGIN IMMEDIATE")
                self._end_consultation(db, ending_review)
            item = db.execute(f"""
                UPDATE {"dispatch_retired_workspaces" if work.get("retired") else "dispatch_workspaces"}
                SET {assignments} WHERE tasks_dir = ? AND task_id = ? AND phase = ? AND cwd = ?
            """, (*fields.values(), work["tasks_dir"], work["task_id"], work["phase"], work["cwd"]))
            if item.rowcount and review_note is not None:
                review_note()
            if item.rowcount and record_acceptance:
                run = db.execute("""
                    SELECT id FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ?
                    AND kind IN ('development', 'local') ORDER BY id DESC LIMIT 1
                """, (work["tasks_dir"], work["task_id"])).fetchone()
                if run:
                    place = f" Чат {HARNESS_NAMES[accepted_in]}." if accepted_in else ""
                    text = "Ведущий подтвердил приёмку по поручению пользователя." if by_lead else "Человек подтвердил приёмку."
                    self._fact(db, run["id"], "accepted", f"{text}{place}", "accepted")
            return item.rowcount > 0

    def pending_workspaces(self) -> list[dict]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT {WORKSPACE_FIELDS}, 0 AS retired FROM dispatch_workspaces
                WHERE phase IN ('accepted', 'applying', 'conflict', 'cleaning')
                UNION ALL
                SELECT {WORKSPACE_FIELDS}, 1 FROM dispatch_retired_workspaces WHERE phase = 'cleaning'
                ORDER BY tasks_dir, task_id, retired
            """)]

    def idle_workspaces(self) -> list[dict]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT work.* FROM dispatch_workspaces AS work
                WHERE work.phase <> 'discarded'
                  AND (work.phase <> 'integrated' OR work.detail IS NOT NULL)
                  AND NOT EXISTS (
                      SELECT 1 FROM dispatch_runs AS run
                      WHERE run.tasks_dir = work.tasks_dir AND run.task_id = work.task_id
                        AND NOT ({FINISHED})
                  )
                ORDER BY work.tasks_dir, work.task_id
            """)]

    def enqueue_discard(self, work: dict, reason: str) -> bool:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            tasks_dir, task_id = work["tasks_dir"], work["task_id"]
            busy = db.execute(f"""
                SELECT 1 FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ?
                  AND (NOT ({FINISHED}) OR (cwd = ? AND kind = 'discard'))
            """, (tasks_dir, task_id, work["cwd"])).fetchone()
            if busy:
                return False
            previous = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? ORDER BY id DESC LIMIT 1
            """, (tasks_dir, task_id)).fetchone()
            if previous is None:
                return False
            reusable = previous["kind"] != "local" and previous["cwd"] == work["cwd"]
            db.execute("""
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, lead_harness, source_session_id,
                                           request, session_id, prior_turn_id, model, effort, kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discard')
            """, (tasks_dir, task_id, work["cwd"], previous["harness"], previous["lead_harness"],
                  previous["source_session_id"], reason,
                  previous["session_id"] if reusable else None, previous["turn_id"] if reusable else None,
                  previous["model"], previous["effort"]))
            return True

    def enqueue_conflict(self, work: dict) -> bool:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            tasks_dir, task_id = Path(work["tasks_dir"]), work["task_id"]
            busy = db.execute(f"""
                SELECT 1 FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? AND NOT ({FINISHED})
            """, (str(tasks_dir), task_id)).fetchone()
            if busy:
                return False
            row = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? ORDER BY id DESC LIMIT 1
            """, (str(tasks_dir), task_id)).fetchone()
            reusable = row["kind"] != "local" and row["cwd"] == work["cwd"]
            db.execute("""
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, lead_harness, source_session_id,
                                           request, context, constraints, session_id, prior_turn_id, model, effort, kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'conflict')
            """, (str(tasks_dir), task_id, work["cwd"], row["harness"], row["lead_harness"], row["source_session_id"],
                  row["request"], row["context"], row["constraints"],
                  row["session_id"] if reusable else None, row["turn_id"] if reusable else None, row["model"], row["effort"]))
            db.execute("""
                UPDATE dispatch_workspaces SET phase = 'resolving', detail = NULL
                WHERE tasks_dir = ? AND task_id = ? AND phase = 'conflict'
            """, (str(tasks_dir), task_id))
            return True

    def update(self, run_id: int, *, resumed: bool = False, checked: bool = False, **fields) -> bool:
        # Имена столбцов задаёт только диспетчер. Полученные данные идут параметрами.
        assignments = ", ".join(f"{field} = ?" for field in fields)
        with self.connection() as db:
            item = db.execute(f"UPDATE dispatch_runs SET {assignments} WHERE id = ? AND NOT ({FINISHED})",
                              (*fields.values(), run_id))
            if item.rowcount and checked:
                self._event(db, run_id, "checked", fields["checks"])
            if item.rowcount and fields.get("state") == "running" and fields.get("turn_id"):
                db.execute("""
                    INSERT INTO dispatch_events (run_id, kind, text, request_id, occurred_at)
                    SELECT ?, 'work_started', 'Исполнитель начал работу.', 'first', ?
                    WHERE EXISTS (SELECT 1 FROM dispatch_events WHERE run_id = ? AND kind = 'launch')
                    ON CONFLICT(run_id, kind, request_id) DO NOTHING
                """, (run_id, event_time(), run_id))
                if resumed:
                    self._fact(db, run_id, "resumed", "Поручение возобновлено.", fields["turn_id"])
            return item.rowcount > 0

    @staticmethod
    def _event(db, run_id: int, kind: str, text: str, question_id: str | None = None,
               request_id: str | None = None, *, origin: str | None = None,
               details: str | None = None) -> int:
        event_id = db.execute("""
            INSERT INTO dispatch_events (run_id, kind, text, question_id, request_id, occurred_at, origin, details)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (run_id, kind, text, question_id, request_id, event_time(), origin, details)).lastrowid
        if kind in LEAD_EVENTS or kind.startswith(RECOVERY_PREFIX):
            db.execute("""
                INSERT INTO dispatch_lead_delivery (event_id)
                SELECT ? FROM dispatch_runs WHERE id = ? AND source_session_id IS NOT NULL
                    AND source_session_id IS NOT session_id AND kind = 'development'
            """, (event_id, run_id))
        return event_id

    @staticmethod
    def _fact(db, run_id: int, kind: str, text: str, key: str) -> bool:
        return bool(db.execute("""
            INSERT INTO dispatch_events (run_id, kind, text, request_id, occurred_at)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT(run_id, kind, request_id) DO NOTHING
        """, (run_id, kind, text, key, event_time())).rowcount)

    def record_environment(self, run: dict, names: list[str]) -> None:
        with self.connection() as db:
            # Ход в ключе связывает обновление со следующим сообщением исполнителю.
            self._event(db, run["id"], ENVIRONMENT_UPDATED,
                        "Taskmark обновил в рабочей копии файлы из основной папки: " + ", ".join(names) + ".",
                        request_id=f"{run['turn_id']}:{uuid4().hex}")

    def environment_note(self, run_id: int, turn_id: str | None) -> str:
        """Указание исполнителю об обновлениях после хода turn_id."""
        with self.connection() as db:
            texts = [row["text"] for row in db.execute("""
                SELECT text FROM dispatch_events WHERE run_id = ? AND kind = ?
                AND substr(request_id, 1, length(?)) = ? ORDER BY id
            """, (run_id, ENVIRONMENT_UPDATED, f"{turn_id}:", f"{turn_id}:"))]
        return _environment_note(texts)

    def observe_participant(self, session: str, state: str, model: str | None = None,
                            chat_name: str | None = None, reasoning_effort: str | None = None,
                            requested_model: str | None = None) -> None:
        with self.connection() as db:
            db.execute("""
                INSERT INTO dispatch_participants (session_id, state, model, chat_name, observed_at, reasoning_effort,
                                                   requested_model)
                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET
                    state = excluded.state, model = COALESCE(excluded.model, model),
                    reasoning_effort = CASE WHEN excluded.model IS NOT NULL AND excluded.model IS NOT model
                        THEN excluded.reasoning_effort ELSE COALESCE(excluded.reasoning_effort, reasoning_effort) END,
                    chat_name = COALESCE(excluded.chat_name, chat_name),
                    requested_model = COALESCE(excluded.requested_model, requested_model),
                    observed_at = excluded.observed_at
            """, (session, state, model, chat_name, event_time(), reasoning_effort, requested_model))

    @staticmethod
    def _seen(db, session: str | None) -> dict | None:
        row = db.execute("SELECT * FROM dispatch_participants WHERE session_id = ?", (session,)).fetchone()
        return dict(row) if row else None

    def executor_label(self, run: dict) -> str:
        with self.connection() as db:
            return dispatch_choice.label(run, self._seen(db, run["session_id"]))

    @staticmethod
    def _choose(db, run, model: str | None, effort: str | None) -> None:
        """Записать новый выбор. Прежний хранится, пока исполнитель не начнёт работать на новом."""
        chosen = model or run["model"], effort or run["effort"]
        if chosen == (run["model"], run["effort"]):
            return
        before = run["choice_before"] or json.dumps({
            "model": run["model"], "effort": run["effort"], "turn": run["turn_id"],
            "label": dispatch_choice.label(run, Store._seen(db, run["session_id"]))}, ensure_ascii=False)
        db.execute("UPDATE dispatch_runs SET model = ?, effort = ?, choice_before = ? WHERE id = ?",
                   (*chosen, before, run["id"]))

    @staticmethod
    def _restore_choice(db, run_id: int) -> None:
        """Среда не приняла новый выбор, или возврат отозвали: действует прежний."""
        before = db.execute("SELECT choice_before FROM dispatch_runs WHERE id = ?", (run_id,)).fetchone()[0]
        if before:
            before = json.loads(before)
            db.execute("UPDATE dispatch_runs SET model = ?, effort = ?, choice_before = NULL WHERE id = ?",
                       (before["model"], before["effort"], run_id))

    def restore_choice(self, run_id: int) -> None:
        with self.connection() as db:
            self._restore_choice(db, run_id)

    def confirm_choice(self, run: dict, turn_id: str) -> bool:
        """Исполнитель начал работать на новом выборе."""
        before = json.loads(run["choice_before"])
        if turn_id == before["turn"]:
            return False
        with self.connection() as db:
            if not db.execute("UPDATE dispatch_runs SET choice_before = NULL WHERE id = ? AND choice_before = ?",
                              (run["id"], run["choice_before"])).rowcount:
                return False
            after = dispatch_choice.label({**run, "choice_before": None}, self._seen(db, run["session_id"]))
            if after != before["label"]:
                self._fact(db, run["id"], "model_changed", f"Модель исполнителя: {before['label']} → {after}", turn_id)
            return True

    def note_other_model(self, run: dict) -> bool:
        """Записать, что среда работает не на той модели, которую выбрали."""
        with self.connection() as db:
            seen = self._seen(db, run["session_id"]) or {}
            if not dispatch_choice.differs(run, seen):
                return False
            chosen, actual = map(dispatch_choice.model_name, (run["model"], seen["model"]))
            return self._fact(db, run["id"], "model_differs",
                              f"Выбрана модель {chosen}, исполнитель работает на {actual}.", f"{chosen}:{actual}")

    def refuse_choice(self, run_id: int, text: str) -> None:
        """Придержать начатую работу, пока ведущий не назовёт другой выбор."""
        with self.connection() as db:
            db.execute(f"""
                UPDATE dispatch_runs SET state = 'idle', detail = ?, choice_refused = ?, next_probe = NULL, probe_step = 0
                WHERE id = ? AND NOT ({FINISHED})
            """, (text, text, run_id))

    def participant_model(self, session: str) -> tuple[str | None, str | None]:
        with self.connection() as db:
            row = db.execute("""
                SELECT model, reasoning_effort FROM dispatch_participants WHERE session_id = ?
            """, (session,)).fetchone()
        return (row["model"], row["reasoning_effort"]) if row else (None, None)

    def participant_name(self, session: str) -> str | None:
        with self.connection() as db:
            row = db.execute("SELECT chat_name FROM dispatch_participants WHERE session_id = ?", (session,)).fetchone()
        return row["chat_name"] if row else None

    def lead_sessions(self) -> list[tuple[str, str]]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [tuple(row) for row in db.execute(f"""
                SELECT lead_harness, source_session_id FROM dispatch_runs AS run
                WHERE source_session_id IS NOT NULL AND source_session_id IS NOT session_id
                  AND id IN (SELECT MAX(id) FROM dispatch_runs WHERE kind <> 'discard'
                             AND resolution IS NOT 'queue_invalidated' GROUP BY tasks_dir, task_id)
                  AND (NOT ({FINISHED}) OR (
                    state = 'ready'
                    AND NOT EXISTS (SELECT 1 FROM dispatch_events WHERE run_id = run.id
                                    AND kind IN ('accepted', 'completed'))
                  ))
                UNION SELECT lead_harness, source_session_id FROM dispatch_queues WHERE state <> 'finished'
            """)]

    def usage_sessions(self) -> list[dict]:
        """Сессии исполнителей, где мог появиться расход. Свежие впереди: прошлое их не задержит.

        over — новых ходов не будет, эта сверка последняя. Идущий ход ждём до конца.
        """
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""
                WITH sessions AS (
                    SELECT harness, session_id, MAX(id) AS latest, MIN({FINISHED}) AS finished
                    FROM dispatch_runs WHERE session_id IS NOT NULL GROUP BY harness, session_id
                    HAVING MIN(kind = 'local') = 0 AND MIN({FINISHED} OR state IN ('idle', '{SUSPENDED}', '{RETURNING}'))
                )
                SELECT s.harness, s.session_id, seen.mark, s.finished AND NOT (
                    run.state = 'ready' AND NOT EXISTS (SELECT 1 FROM dispatch_events WHERE run_id = run.id
                                                        AND kind IN ('accepted', 'completed'))
                    AND NOT EXISTS (SELECT 1 FROM dispatch_runs newer WHERE newer.tasks_dir = run.tasks_dir
                                    AND newer.task_id = run.task_id AND newer.id > run.id)) AS over
                FROM sessions s JOIN dispatch_runs run ON run.id = s.latest
                LEFT JOIN dispatch_usage_sessions seen ON seen.harness = s.harness AND seen.session_id = s.session_id
                WHERE COALESCE(seen.settled, 0) = 0 ORDER BY s.latest DESC
            """)]

    def route_candidates(self) -> list[dict]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT id, tasks_dir, task_id, route_status,
                       EXISTS(SELECT 1 FROM dispatch_events WHERE run_id = run.id AND kind = 'launch') AS launched
                FROM dispatch_runs run
                WHERE id IN (SELECT MAX(id) FROM dispatch_runs WHERE kind IN ('development', 'local')
                             GROUP BY tasks_dir, task_id)
                  AND NOT EXISTS (SELECT 1 FROM dispatch_events WHERE run_id = run.id AND kind = 'completed')
            """)]

    def observe_route(self, run: dict, status: str, closed: bool, label: str) -> None:
        if status == run["route_status"]:
            return
        with self.connection() as db:
            updated = db.execute("""
                UPDATE dispatch_runs SET route_status = ? WHERE id = ? AND route_status IS ?
            """, (status, run["id"], run["route_status"]))
            if updated.rowcount and closed and (run["route_status"] or run["launched"]):
                self._fact(db, run["id"], "completed", f"Задача закрыта. Статус «{label}».", "closed")

    @staticmethod
    def _lead_events(db, where: str, args: tuple) -> list[dict]:
        return [dict(row) for row in db.execute(f"""
            SELECT event.id, event.run_id, event.kind, event.text, event.question_id,
                   COALESCE(run.source_session_id, queue.source_session_id) AS source_session_id,
                   COALESCE(run.lead_harness, queue.lead_harness) AS lead_harness,
                   run.session_id, COALESCE(run.tasks_dir, queue.tasks_dir) AS tasks_dir,
                   COALESCE(run.task_id, event.task_id, 'queue') AS task_id, run.cwd,
                   COALESCE(event.queue_id, run.queue_id) AS queue_id,
                   EXISTS (SELECT 1 FROM dispatch_queues pass WHERE pass.id = COALESCE(event.queue_id, run.queue_id)
                           AND pass.lead_answers AND pass.state <> 'finished') AS lead_answers,
                   delivery.state AS delivery,
                   reply.source AS reply_source, reply.state AS reply_state,
                   reply.question_version AS reply_version, message.text AS message_text, message.state AS message_state
            FROM dispatch_lead_delivery delivery JOIN dispatch_events event ON event.id = delivery.event_id
            LEFT JOIN dispatch_runs run ON run.id = event.run_id
            LEFT JOIN dispatch_queues queue ON queue.id = event.queue_id
            LEFT JOIN dispatch_replies reply ON event.kind = 'reply' AND reply.id = event.request_id
            LEFT JOIN dispatch_messages message
                ON event.kind = '{UNDELIVERED_MESSAGE}' AND message.id = event.request_id
            WHERE ({where}) AND (event.kind NOT IN ('question', 'recovery_question') OR event.id = run.question_version)
                AND (event.kind NOT GLOB 'recovery_*' OR event.kind = 'recovery_question'
                     OR (event.id = run.recovery_event AND NOT (run.{FINISHED})))
                AND (event.kind NOT IN {dispatch_activity.EVENTS} OR {CURRENT_ACTIVITY})
                AND (event.kind <> 'queue_proposal' OR
                     (queue.proposal_id = event.id AND queue.approved = 0 AND queue.state = 'active'))
            ORDER BY event.id
        """, args)]

    def pending_lead_events(self) -> list[dict]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return self._lead_events(db, "delivery.state IN ('queued', 'verifying')", ())

    def read_inbox(self, tasks_dir: Path, source: str) -> list[dict]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            events = self._lead_events(db, """
                COALESCE(run.tasks_dir, queue.tasks_dir) = ?
                AND COALESCE(run.source_session_id, queue.source_session_id) = ?
                AND delivery.state IN ('queued', 'inbox')
            """, (str(tasks_dir), source))
            db.executemany("UPDATE dispatch_lead_delivery SET state = 'inbox' WHERE event_id = ?",
                           ((event["id"],) for event in events))
            return events

    def move_lead_event(self, event_id: int, before: str, after: str, lead: str = "") -> bool:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if lead and not self._lead_events(db, """
                event.id = ? AND COALESCE(run.source_session_id, queue.source_session_id) = ?
            """, (event_id, lead)):
                return False
            item = db.execute("UPDATE dispatch_lead_delivery SET state = ? WHERE event_id = ? AND state = ?",
                              (after, event_id, before))
            return bool(item.rowcount)

    def save_activity(self, run: dict, activity: dict, kind: str | None = None, text: str = "") -> bool:
        """Сохранить наблюдение хода. С kind ещё и сообщить ведущему, если ход тот же."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM dispatch_runs WHERE id = ?", (run["id"],)).fetchone()
            if (not current or current["state"] != "running" or current["session_id"] != run["session_id"]
                    or current["turn_id"] != activity["turn"] or (kind and current["question_id"])):
                return False
            event_id = current["activity_event"] if activity["mark"] else None
            if kind:
                event_id = self._event(db, run["id"], kind, text)
            db.execute("UPDATE dispatch_runs SET activity = ?, activity_event = ? WHERE id = ?",
                       (json.dumps(activity, ensure_ascii=False), event_id, run["id"]))
            return True

    def activity_waits(self, event_id: int | None) -> bool:
        """Сообщение о ходе ведущий ещё не получил."""
        with self.connection() as db:
            return bool(db.execute("""
                SELECT 1 FROM dispatch_lead_delivery WHERE event_id = ? AND state IN ('queued', 'inbox')
            """, (event_id,)).fetchone())

    def expire_activity(self) -> list[dict]:
        """Снять сообщения о ходах, которые уже продолжились. Вернуть отданные ведущему чату."""
        if not self.path.is_file():
            return []
        with self.connection() as db:
            stale = [dict(row) for row in db.execute(f"""
                SELECT event.id, event.run_id, delivery.state, run.tasks_dir, run.lead_harness, run.source_session_id
                FROM dispatch_lead_delivery delivery JOIN dispatch_events event ON event.id = delivery.event_id
                JOIN dispatch_runs run ON run.id = event.run_id
                WHERE delivery.state IN ('queued', 'inbox', 'verifying')
                  AND event.kind IN {dispatch_activity.EVENTS} AND NOT {CURRENT_ACTIVITY}
            """)]
            db.executemany("UPDATE dispatch_lead_delivery SET state = 'expired' WHERE event_id = ? AND state = ?",
                           ((event["id"], event["state"]) for event in stale))
        return [event for event in stale if event["state"] == "verifying"]

    @staticmethod
    def _recovery_view(db, run) -> dict | None:
        if not run["recovery_event"] or run["state"] in {*FINISHED_STATES, SUSPENDED, RETURNING}:
            return None
        event = db.execute("""
            SELECT event.id, event.kind, event.text, delivery.state AS delivery
            FROM dispatch_events event LEFT JOIN dispatch_lead_delivery delivery ON delivery.event_id = event.id
            WHERE event.id = ?
        """, (run["recovery_event"],)).fetchone()
        reason = event["kind"].removeprefix(RECOVERY_PREFIX)
        next_step = recovery_text(reason, run)[1]
        owner = "lead"
        if run["question_id"] and not REPLY_DELIVERY.get(db.execute(
                f"SELECT {_CURRENT_REPLY_STATE} FROM dispatch_runs run WHERE id = ?", (run["id"],)
        ).fetchone()[0]):
            owner, next_step = "human", "Ответьте на открытый вопрос в карточке или ведущем чате."
        elif reason == "limit" and run["next_probe"] and run["state"] == "idle":
            owner = "dispatcher"
            if dispatch_limits.waits(run):
                next_step = "Работа продолжится сама, когда освободится проект."
            elif "Срок неизвестен" in (run["detail"] or ""):
                next_step = "Диспетчер раз в 30 минут пробует продолжить одну остановленную задачу."
            else:
                next_step = "После восстановления лимита диспетчер продолжит поручение."
        elif reason in {"approval", "input", "limit", "busy", "uncertain", "stopped"}:
            owner = "human"
        elif event["delivery"] == "inbox":
            owner, next_step = "human", "Откройте текущий ведущий чат и попросите разобрать остановку."
        elif not next_step:
            next_step = "Ведущий разбирает, как продолжить поручение."
        text = run["detail"] if reason == "limit" else event["text"]
        return {"id": event["id"], "reason": reason, "text": text, "owner": owner, "next_step": next_step}

    @staticmethod
    def _check_recovery(db, run, event_id: int, reasons: set[str]) -> None:
        if (not event_id or event_id != run["recovery_event"] or run["state"] in FINISHED_STATES
                or (run["manual_stop_turn"] and run["manual_stop_turn"] == run["turn_id"])):
            raise DispatchError("Сверьте актуальную остановку. Ход, остановленный пользователем, ждёт его команды.")
        recovery = Store._recovery_view(db, run)
        queue = db.execute("""
            SELECT 1 FROM dispatch_queues WHERE id = ? AND current_run = ? AND state <> 'finished' AND stop_turn IS NULL
        """, (run["queue_id"], run["id"])).fetchone()
        if not queue or recovery["reason"] not in reasons:
            raise DispatchError("Для этой остановки сначала выполните условие, указанное в карточке.")

    def record_recovery(self, run: dict, turn_id: str, reason: str, state: str, detail: str = "",
                        *, reset=None, scope=None, details=None) -> bool:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("""
                SELECT * FROM dispatch_runs WHERE id = ?
            """, (run["id"],)).fetchone()
            if (not current or current["state"] in FINISHED_STATES
                    or current["session_id"] != run["session_id"] or current["turn_id"] != run["turn_id"]):
                return False
            if current["manual_stop_turn"] == turn_id and state == "idle":
                reason, state, detail = "stopped", "idle", ""
            kind = RECOVERY_PREFIX + reason
            detail = detail or recovery_text(reason, current)[0]
            event = db.execute("""
                SELECT id FROM dispatch_events WHERE run_id = ? AND kind = ? AND request_id = ?
            """, (run["id"], kind, turn_id)).fetchone()
            wait = None
            if reason == "limit" and not event:
                probe = self._failed_probe(db, current, turn_id)
                wait = self._set_limit(db, current["harness"], reset)
                if wait.known and not reset:
                    detail = dispatch_limits.description(wait.until)
            event_id = event["id"] if event else self._event(
                db, run["id"], kind, detail, request_id=turn_id, details=details if reason == "limit" else None)
            if wait and probe and not wait.known:
                # Об этой остановке ведущий уже знает, следующая проба пройдёт без него.
                db.execute("UPDATE dispatch_lead_delivery SET state = 'expired' WHERE event_id = ?", (event_id,))
            unanswered = bool(current["question_id"])
            if reason == "limit" and unanswered and not event:
                # Ход с ответом мог оборваться до dispatch resolve. Снимаем только
                # доставленную версию, сохраняя обе реплики и адрес в истории.
                answered = db.execute("""
                    UPDATE dispatch_runs SET question = NULL, question_id = NULL, question_version = NULL
                    WHERE id = ? AND EXISTS (
                        SELECT 1 FROM dispatch_replies r WHERE r.run_id = dispatch_runs.id
                        AND r.question_id = dispatch_runs.question_id
                        AND r.question_version = dispatch_runs.question_version AND r.state = 'delivered')
                """, (run["id"],))
                unanswered = not answered.rowcount
            if reason == "limit" and (event or unanswered or current["kind"] != "development"):
                # Повторное наблюдение того же хода не переоткрывает отменённое ожидание.
                if current["recovery_event"] == event_id:
                    return False
                wait = None
            reset = wait.until if wait else None
            if not reset:
                scope = None
            if (current["recovery_event"], current["state"], current["detail"]) == (event_id, state, detail):
                return False
            db.execute("""
                UPDATE dispatch_runs SET state = ?, turn_id = ?, recovery_event = ?, detail = ?,
                    next_probe = ?, limit_scope = ?, probe_step = 0 WHERE id = ?
            """, (state, turn_id, event_id, detail, reset, scope, run["id"]))
            return True

    @staticmethod
    def _failed_probe(db, run, turn_id: str) -> bool:
        """Этот ход Taskmark начал сам, когда срок лимита был неизвестен."""
        return db.execute("""
            SELECT 1 FROM dispatch_lead_actions action JOIN dispatch_limits own ON own.harness = ? AND NOT own.known
            WHERE action.run_id = ? AND action.turn_id = ? AND action.request_id GLOB 'limit:*'
        """, (run["harness"], run["id"], turn_id)).fetchone() is not None

    def seen_lead_event(self, tasks_dir: Path, task_id: str, source: str, event_id: int) -> None:
        with self.connection() as db:
            item = db.execute("""
                UPDATE dispatch_lead_delivery SET state = 'seen' WHERE event_id = ?
                AND state IN ('inbox', 'seen', 'expired') AND event_id IN (
                    SELECT event.id FROM dispatch_events event
                    LEFT JOIN dispatch_runs run ON run.id = event.run_id
                    LEFT JOIN dispatch_queues queue ON queue.id = event.queue_id
                    WHERE COALESCE(run.tasks_dir, queue.tasks_dir) = ?
                    AND COALESCE(run.task_id, event.task_id, 'queue') = ?
                    AND COALESCE(run.source_session_id, queue.source_session_id) = ?
                )
            """, (event_id, str(tasks_dir), task_id, source))
            if not item.rowcount:
                raise DispatchError("Событие отсутствует во входящих этого ведущего чата.", 404)

    @staticmethod
    def _queue_event(db, queue_id: int, kind: str, text: str, task_id: str | None = None) -> int:
        event = db.execute("""
            INSERT INTO dispatch_events (queue_id, kind, text, task_id, occurred_at) VALUES (?, ?, ?, ?, ?)
        """, (queue_id, kind, text, task_id, event_time()))
        db.execute("INSERT INTO dispatch_lead_delivery (event_id) VALUES (?)", (event.lastrowid,))
        return event.lastrowid

    @staticmethod
    def _queue_history(db, queue_id: int) -> list:
        return db.execute("""
            SELECT * FROM dispatch_runs WHERE queue_id = ? AND resolution IS NOT 'queue_invalidated' ORDER BY id
        """, (queue_id,)).fetchall()

    @staticmethod
    def _queue_view(db, queue) -> dict:
        history = Store._queue_history(db, queue["id"])
        current = next((run for run in history if run["id"] == queue["current_run"]), None)
        proposal = None
        state = queue["state"]
        if state == "active" and queue["proposal_id"] and not queue["approved"]:
            proposal = {"id": queue["proposal_id"], "task_id": queue["candidate"]}
            state = "confirming"
        return {
            "id": queue["id"], "mode": queue["mode"], "state": state, "detail": queue["detail"],
            "max_tasks": queue["max_tasks"], "allowed_task_ids": json.loads(queue["task_ids"]),
            "started": sum(run_started(run) for run in history), "proposal": proposal,
            "executor": HARNESS_NAMES[queue_executor(queue)],
            "lead_answers": bool(queue["lead_answers"]) and queue["state"] != "finished",
            "limit": Store._queue_pause(db, queue),
            "current": ({"task_id": current["task_id"], **snapshot(current),
                         "recovery": Store._recovery_view(db, current)} if current else None),
        }

    @staticmethod
    def _open_queue(db, tasks_dir: Path):
        return db.execute("""
            SELECT * FROM dispatch_queues WHERE tasks_dir = ? AND state <> 'finished'
        """, (str(tasks_dir),)).fetchone()

    @staticmethod
    def _awaited_in_queue(db, queue_id: int):
        """Поручение прохода, которое на паузе или ждёт лимита и ещё вернётся в него."""
        return db.execute(f"""
            SELECT task_id, state, detail, recovery_event, next_probe FROM dispatch_runs WHERE queue_id = ?
                AND resolution IS NOT 'queue_invalidated' AND (state = '{SUSPENDED}' OR {WAITS_LIMIT})
            ORDER BY id LIMIT 1
        """, (queue_id,)).fetchone()

    @staticmethod
    def _holding_queue(db, tasks_dir: Path):
        """Проход, из-за которого отдельную задачу сейчас не выдать. Ждущий свою задачу или лимит не мешает."""
        queue = Store._open_queue(db, tasks_dir)
        if (queue and queue["state"] == "active" and queue["current_run"] is None and queue["candidate"] is None
                and (Store._awaited_in_queue(db, queue["id"]) or Store._limit_hold(db, queue_executor(queue)))):
            return None
        return queue

    def start_queue(self, tasks_dir: Path, source: str, request_id: str, mode: str, task_ids: list[str],
                    max_tasks: int | None, text: str, context: str, constraints: str,
                    lead_harness: str = DEFAULT_HARNESS, executor_harness: str = "", lead_answers: bool = False) -> dict:
        scope = json.dumps(task_ids)
        # Разрешение ведущему в сверку повтора не входит: его меняют и во время прохода.
        arguments = (mode, scope, max_tasks, text, context, constraints, executor_harness)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            queue = db.execute("""
                SELECT * FROM dispatch_queues WHERE tasks_dir = ? AND source_session_id = ? AND request_id = ?
            """, (str(tasks_dir), source, request_id)).fetchone()
            if queue:
                if arguments != tuple(queue[key] for key in
                                      ("mode", "task_ids", "max_tasks", "request", "context", "constraints", "executor_harness")):
                    raise DispatchError("Этот идентификатор уже использован для другого запроса.")
                return self._queue_view(db, queue)
            waiting = self._open_queue(db, tasks_dir)
            # Описание у идущего прохода есть, только когда выдавать нечего и он ждёт свою задачу.
            if waiting and (self._holding_queue(db, tasks_dir) or not waiting["detail"]
                            or not self._awaited_in_queue(db, waiting["id"])):
                raise DispatchError("Для проекта уже есть незавершённый проход по очереди.")
            if not enabled(tasks_dir) or not ADAPTERS[lead_harness].trusted(tasks_dir.parent):
                raise DispatchError("Включите автономность и откройте чат в доверенной папке проекта.")
            reason = _queue_access(tasks_dir, executor_harness or lead_harness)
            if reason:
                raise DispatchError(reason, 403)
            if waiting:
                task_id = self._awaited_in_queue(db, waiting["id"])["task_id"]
                self._finish_queue(db, waiting, f"Начат новый проход. {task_id} продолжится отдельным поручением.")
            item = db.execute("""
                INSERT INTO dispatch_queues (tasks_dir, lead_harness, source_session_id, request_id,
                                             mode, task_ids, max_tasks, request, context, constraints, executor_harness,
                                             lead_answers)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (str(tasks_dir), lead_harness, source, request_id, *arguments, lead_answers))
            return self._queue_view(db, db.execute("SELECT * FROM dispatch_queues WHERE id = ?",
                                                   (item.lastrowid,)).fetchone())

    def queue_control(self, tasks_dir: Path, source: str, operation: str, queue_id: int | None,
                      request_id: str, proposal_id: int | None, run_id: int | None,
                      turn_id: str) -> dict | None:
        if not self.path.is_file() and operation == "status":
            return None
        command = json.dumps((operation, proposal_id, run_id, turn_id))
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            queue = db.execute("""
                SELECT * FROM dispatch_queues WHERE tasks_dir = ? AND source_session_id = ?
                    AND (? IS NULL OR id = ?) ORDER BY id DESC LIMIT 1
            """, (str(tasks_dir), source, queue_id, queue_id)).fetchone()
            if operation == "status":
                return self._queue_view(db, queue) if queue else None
            if not queue:
                raise DispatchError("Проход доступен в текущем ведущем чате выбранного проекта.", 404)
            previous = db.execute("""
                SELECT command FROM dispatch_queue_commands WHERE queue_id = ? AND request_id = ?
            """, (queue_id, request_id)).fetchone()
            if previous:
                if previous["command"] != command:
                    raise DispatchError("Этот идентификатор уже использован для другого запроса.")
                return self._queue_view(db, queue)
            if queue["state"] == "finished":
                raise DispatchError("Выдача этого прохода закончена. Для новой выдачи нужно новое поручение.")
            if operation == "approve":
                if (queue["state"] != "active" or not proposal_id or proposal_id != queue["proposal_id"]
                        or queue["approved"]):
                    raise DispatchError("Предложение уже изменилось. Проверьте текущее состояние прохода.")
                db.execute("UPDATE dispatch_queues SET approved = 1 WHERE id = ?", (queue_id,))
            elif operation == "stop":
                run = db.execute("SELECT * FROM dispatch_runs WHERE id = ?", (queue["current_run"],)).fetchone()
                if (not run or run["id"] != run_id
                        or run["state"] not in {"running", "input"} and not dispatch_network.waits(run)
                        or not turn_id or run["turn_id"] != turn_id):
                    raise DispatchError("Указанный ход уже изменился или завершился. Проверьте состояние прохода.")
                db.execute("""
                    UPDATE dispatch_queues SET state = 'paused', stop_turn = ?, detail = ? WHERE id = ?
                """, (run["turn_id"], f"Остановка хода {run['task_id']} запрошена.", queue_id))
                db.execute("UPDATE dispatch_runs SET manual_stop_turn = ? WHERE id = ?", (turn_id, run_id))
            elif operation in {"pause", "resume"}:
                if operation == "resume" and queue["stop_turn"]:
                    raise DispatchError("Дождитесь подтверждения остановки хода.")
                state = "paused" if operation == "pause" else "active"
                if queue["state"] != state:
                    db.execute("""
                        UPDATE dispatch_queues SET state = ?, detail = NULL, candidate = NULL,
                            proposal_id = NULL, approved = 0 WHERE id = ?
                    """, (state, queue_id))
                    if queue["current_run"]:
                        kind = "queue_issue_paused" if state == "paused" else "queue_issue_resumed"
                        text = ("Запуск следующих задач приостановлен." if state == "paused"
                                else "Выдача следующих задач возобновлена.")
                        self._fact(db, queue["current_run"], kind, text, request_id)
            elif operation in {"lead-answers", "user-answers"}:
                db.execute("UPDATE dispatch_queues SET lead_answers = ? WHERE id = ?",
                           (operation == "lead-answers", queue_id))
            elif operation == "finish":
                if queue["stop_turn"]:
                    raise DispatchError("Дождитесь подтверждения остановки хода.")
                self._finish_queue(db, queue, "Причина: команда ведущего.")
            else:
                raise DispatchError("Неизвестная команда прохода.", 400)
            db.execute("INSERT INTO dispatch_queue_commands VALUES (?, ?, ?)", (queue_id, request_id, command))
            return self._queue_view(db, db.execute("SELECT * FROM dispatch_queues WHERE id = ?", (queue_id,)).fetchone())

    @staticmethod
    def _unaccepted(db, queue_id: int) -> list[str]:
        """Задачи прохода, которые человек ещё не принял."""
        return [row["task_id"] for row in db.execute("""
            SELECT task_id FROM dispatch_runs run WHERE queue_id = ? AND resolution IS NOT 'queue_invalidated'
                AND state NOT IN ('paused', 'closed')
                AND NOT EXISTS (SELECT 1 FROM dispatch_events event WHERE event.run_id = run.id
                                AND event.kind IN ('accepted', 'completed'))
                AND NOT EXISTS (SELECT 1 FROM dispatch_runs later WHERE later.tasks_dir = run.tasks_dir
                                AND later.task_id = run.task_id AND later.id > run.id)
            ORDER BY id
        """, (queue_id,))] + [run["task_id"] for run in Store._returned_to_work(db, queue_id)]

    @staticmethod
    def _returned_to_work(db, queue_id: int) -> list[dict]:
        """Возвращённые после приёмки задачи прохода, которые ещё не приняли снова."""
        again = [Store._reopened(db, run) for run in Store._queue_history(db, queue_id)]
        return [run for run in again if run and run["state"] not in {"paused", "closed"} and not Store._accepted(db, run)]

    @staticmethod
    def _accepted(db, run) -> bool:
        return db.execute("SELECT 1 FROM dispatch_events WHERE run_id = ? AND kind IN ('accepted', 'completed')",
                          (run["id"],)).fetchone() is not None

    @staticmethod
    def _finish_queue(db, queue, reason: str) -> None:
        """Закончить выдачу. Проход завершён, только когда приняты все его задачи."""
        db.execute(f"""
            UPDATE dispatch_runs SET state = 'closed', resolution = 'queue_invalidated'
            WHERE queue_id = ? AND previous_run IS NULL AND (
                (id = ? AND state = 'queued') OR (state = '{SUSPENDED}' AND session_id IS NULL AND NOT EXISTS (
                    SELECT 1 FROM dispatch_events event WHERE event.run_id = dispatch_runs.id AND event.kind = 'returned')))
        """, (queue["id"], queue["current_run"]))
        left = Store._unaccepted(db, queue["id"])
        detail = (f"Выдача закончена. {reason} Ещё не приняты: {', '.join(left)}." if left
                  else f"Проход завершён. {reason}")
        db.execute("""
            UPDATE dispatch_queues SET state = 'finished', detail = ?, current_run = NULL,
                candidate = NULL, proposal_id = NULL, approved = 0 WHERE id = ?
        """, (detail, queue["id"]))
        Store._queue_event(db, queue["id"], "queue_issued" if left else "queue_finished", detail)

    def complete_queues(self) -> bool:
        """Сообщить о проходах, в которых приняли последнюю задачу."""
        if not self.path.is_file():
            return False
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            done = [row["id"] for row in db.execute("""
                SELECT id FROM dispatch_queues queue WHERE state = 'finished' AND mode <> 'once'
                    AND EXISTS (SELECT 1 FROM dispatch_events WHERE queue_id = queue.id AND kind = 'queue_issued')
                    AND NOT EXISTS (SELECT 1 FROM dispatch_events WHERE queue_id = queue.id AND kind = 'queue_finished')
            """) if not self._unaccepted(db, row["id"])]
            for queue_id in done:
                closed = [run["task_id"] for run in self._queue_history(db, queue_id) if not db.execute("""
                    SELECT 1 FROM dispatch_events event JOIN dispatch_runs run ON run.id = event.run_id
                    WHERE run.tasks_dir = ? AND run.task_id = ? AND event.kind IN ('accepted', 'completed')
                """, (run["tasks_dir"], run["task_id"])).fetchone()]
                detail = "Проход завершён. " + (f"Без приёмки закрыты: {', '.join(closed)}." if closed
                                                else "Все задачи приняты.")
                db.execute("UPDATE dispatch_queues SET detail = ? WHERE id = ?", (detail, queue_id))
                self._queue_event(db, queue_id, "queue_finished", detail)
            return bool(done)

    @staticmethod
    def _end_queue(db, queue, reason: str) -> None:
        """Закончить выдачу или дождаться задачи прохода, которая на паузе или ждёт лимита."""
        run = Store._awaited_in_queue(db, queue["id"])
        if run is None:
            Store._finish_queue(db, queue, reason)
            return
        paused = run["state"] == SUSPENDED and not dispatch_limits.waits(run)
        waits = f"Проход ждёт {run['task_id']}" + (f", она на паузе: {run['detail']}" if paused else ".")
        if queue["current_run"] or queue["candidate"] or queue["detail"] != waits:
            db.execute("""
                UPDATE dispatch_queues SET detail = ?, current_run = NULL, candidate = NULL,
                    proposal_id = NULL, approved = 0 WHERE id = ?
            """, (waits, queue["id"]))

    def active_queues(self) -> list[int]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [row["id"] for row in db.execute("SELECT id FROM dispatch_queues WHERE state <> 'finished'")]

    def advance_queue(self, queue_id: int) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            queue = db.execute("SELECT * FROM dispatch_queues WHERE id = ?", (queue_id,)).fetchone()
            if queue["state"] == "finished":
                return
            tasks_dir = Path(queue["tasks_dir"])
            history = self._queue_history(db, queue_id)
            current = next((run for run in history if run["id"] == queue["current_run"]), None)
            # Приостановленное поручение проход не держит и вернётся в него само.
            held = current and db.execute(f"SELECT 1 FROM dispatch_runs WHERE id = ? AND {OCCUPIES}",
                                          (current["id"],)).fetchone()
            if current and (held or current["state"] in {"failed", "paused", "closed"}):
                if queue["state"] == "active" and current["state"] in {"failed", "paused", "closed"}:
                    detail = f"Выдача приостановлена. {current['task_id']} ждёт решения ведущего."
                    db.execute("UPDATE dispatch_queues SET state = 'paused', detail = ? WHERE id = ?",
                               (detail, queue_id))
                    self._queue_event(db, queue_id, "queue_paused", detail, current["task_id"])
                return
            if queue["state"] == "paused":
                return
            if queue["max_tasks"] is not None and len(history) >= queue["max_tasks"]:
                self._end_queue(db, queue, "Достигнут предел запусков.")
                return
            if current:
                db.execute("UPDATE dispatch_queues SET current_run = NULL WHERE id = ?", (queue_id,))
            executor = queue_executor(queue)
            reason = ("Проверьте регистрацию проекта и автономность."
                      if not registry.find_project(tasks_dir) or not enabled(tasks_dir)
                      else _queue_access(tasks_dir, executor))
            if reason:
                detail = f"Выдача приостановлена. {reason}"
                db.execute("UPDATE dispatch_queues SET state = 'paused', detail = ? WHERE id = ?",
                           (detail, queue_id))
                self._queue_event(db, queue_id, "queue_paused", detail)
                return
            if self._project_busy(db, tasks_dir) or self._awaits_place(db, tasks_dir):
                return
            candidate = _queue_candidate(db, queue, history)
            if not candidate:
                self._end_queue(db, queue, "В To Do нет доступных задач в заданных границах.")
                return
            if self._limit_hold(db, executor):
                # Предложение и согласие сохраняются, запуск ждёт лимита.
                if queue["detail"]:
                    db.execute("UPDATE dispatch_queues SET detail = NULL WHERE id = ?", (queue_id,))
                return
            task_id, title = candidate
            if queue["mode"] == "confirm":
                if queue["candidate"] != task_id:
                    proposal = self._queue_event(db, queue_id, "queue_proposal",
                                                 f"Подтвердите запуск {task_id} · {title}.", task_id)
                    db.execute("""
                        UPDATE dispatch_queues SET candidate = ?, proposal_id = ?, approved = 0, detail = NULL WHERE id = ?
                    """, (task_id, proposal, queue_id))
                    return
                if not queue["approved"]:
                    return
            try:
                work = self._workspace(db, tasks_dir, task_id)
                if work and work["phase"] not in STARTABLE_WORKSPACES:
                    return  # Сохранённая копия ещё нужна другой операции.
                work = work or self._reserve_workspace(db, tasks_dir, task_id)
            except (OSError, dispatch_git.WorkspaceError) as exc:
                detail = f"Выдача приостановлена. Не удалось выделить рабочую папку {task_id}. {exc}"
                db.execute("UPDATE dispatch_queues SET state = 'paused', detail = ? WHERE id = ?", (detail, queue_id))
                self._queue_event(db, queue_id, "queue_paused", detail, task_id)
                return
            scope = f"В этом поручении разрешена только задача {task_id}. Передай её на индивидуальную проверку."
            run = self._enqueue(db, tasks_dir, task_id, queue["source_session_id"], f"Возьми {task_id}.",
                                queue["context"], f"{scope}\n{queue['constraints']}".strip(), work, queue_id=queue_id,
                                lead_harness=queue["lead_harness"], harness=executor)
            db.execute("""
                UPDATE dispatch_queues SET current_run = ?, candidate = NULL, proposal_id = NULL, approved = 0, detail = NULL
                WHERE id = ?
            """, (run["id"], queue_id))

    @staticmethod
    def _occupant(db, tasks_dir: Path):
        """Поручение, из-за которого проект сейчас не принимает новую задачу."""
        return db.execute(f"""
            SELECT id, task_id FROM dispatch_runs WHERE (tasks_dir = ? OR cwd = ?) AND {OCCUPIES}
                AND kind <> 'discard' ORDER BY id LIMIT 1
        """, (str(tasks_dir), str(tasks_dir.parent))).fetchone()

    @staticmethod
    def _project_busy(db, tasks_dir: Path) -> bool:
        return Store._occupant(db, tasks_dir) is not None

    def check_queue_launch(self, run: dict, session: str | None = None) -> bool:
        """Сверить выбор, а с открытой сессией зафиксировать отправку до RPC."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            queue = db.execute("SELECT * FROM dispatch_queues WHERE id = ?", (run["queue_id"],)).fetchone()
            if queue["current_run"] != run["id"]:
                return False
            if queue["state"] == "paused":
                if session:
                    db.execute("UPDATE dispatch_runs SET session_id = ? WHERE id = ? AND state = 'queued'",
                               (session, run["id"]))
                return False
            tasks_dir = Path(queue["tasks_dir"])
            history = [item for item in self._queue_history(db, queue["id"]) if item["id"] != run["id"]]
            try:
                candidate = _queue_candidate(db, queue, history) if enabled(tasks_dir) else None
            except (OSError, UnicodeError):
                return False  # Следующий тик перечитает очередь, не выдавая задачу вслепую.
            if not candidate or candidate[0] != run["task_id"]:
                db.execute("""
                    UPDATE dispatch_runs SET state = 'closed', resolution = 'queue_invalidated'
                    WHERE id = ? AND state = 'queued'
                """, (run["id"],))
                db.execute("UPDATE dispatch_queues SET current_run = NULL WHERE id = ?", (queue["id"],))
                return False
            if session:
                changed = db.execute("""
                    UPDATE dispatch_runs SET state = 'starting', session_id = ?, detail = NULL
                    WHERE id = ? AND state = 'queued'
                """, (session, run["id"]))
                return bool(changed.rowcount)
            return True

    def queue_stop_target(self, run: dict) -> str | None:
        with self.connection() as db:
            target = db.execute("""
                SELECT stop_turn FROM dispatch_queues WHERE id = ? AND current_run = ?
            """, (run["queue_id"], run["id"])).fetchone()
            return target["stop_turn"] if target else None

    def finish_queue_stop(self, run: dict, target: str, detail: str) -> None:
        with self.connection() as db:
            changed = db.execute("""
                UPDATE dispatch_queues SET stop_turn = NULL, detail = ?
                WHERE id = ? AND current_run = ? AND stop_turn = ?
            """, (detail, run["queue_id"], run["id"], target))
            if changed.rowcount:
                self._queue_event(db, run["queue_id"], "queue_paused", detail, run["task_id"])

    def queue_lead_action(self, run: dict, kind: str, text: str, request_id: str, stage: str,
                          pipeline: Pipeline, event_id: int | None = None, choice: Choice = (None, None)) -> dict:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? ORDER BY id DESC LIMIT 1
            """, (run["tasks_dir"], run["task_id"])).fetchone()
            if latest["id"] != run["id"] or latest["source_session_id"] != run["source_session_id"]:
                raise DispatchError("Поручение изменилось. Сверьте его состояние.")
            run = latest
            fields = "id, kind, text, state, detail, turn_id"
            previous = db.execute(f"""
                SELECT {fields} FROM dispatch_lead_actions
                WHERE run_id = ? AND kind = ? AND request_id = ?
            """, (run["id"], kind, request_id)).fetchone()
            if previous:
                if previous["text"] != text:
                    raise DispatchError("Этот идентификатор уже использован для другого запроса.")
                return dict(previous)
            if kind == "recover":
                self._check_recovery(db, run, event_id, RECOVERABLE)
                if run["question_id"]:
                    raise DispatchError("Сначала ответьте на открытый вопрос.")
                if db.execute("""
                    SELECT 1 FROM dispatch_lead_actions WHERE run_id = ? AND kind = 'recover' LIMIT 1
                """, (run["id"],)).fetchone():
                    raise DispatchError("Ведущий уже пытался восстановить поручение. Согласуйте следующий шаг с человеком.")
            pending = db.execute(f"""
                SELECT {fields} FROM dispatch_lead_actions WHERE run_id = ?
                AND (state IN ('queued', 'verifying') OR (kind = 'refresh' AND state = 'started'))
                ORDER BY rowid DESC LIMIT 1
            """, (run["id"],)).fetchone()
            review = stage == _review_status(pipeline)
            resumable = (stage in {pipeline.action("start"), pipeline.action("pick")}
                         or review and self._return_begun(db, run))
            work = self._workspace(db, run["tasks_dir"], run["task_id"]) if review else None
            recheck = (kind == "resume" and review and run["state"] == "idle"
                       and work and work["phase"] == "delivered" and run["checks"])
            if kind == "resume" and text and (
                    pending or run["state"] not in {"idle", "failed"} or not resumable):
                raise DispatchError(f"Эта команда сейчас не принимает текст. Используйте dispatch message {run['task_id']}.")
            if any(choice) and run["state"] not in {"idle", "failed"}:
                raise DispatchError("Модель и уровень работающего исполнителя не меняются. Сначала остановите его ход, "
                                    "затем повторите команду.")
            if pending:
                if pending["kind"] == kind and not any(choice):
                    return dict(pending)
                raise DispatchError("Для поручения уже ждёт выполнения другой запрос.")
            if kind in {"resume", "recover"} and not recheck and (
                    run["state"] in {"ready", "closed", "paused"} or not resumable):
                raise DispatchError("Возобновить можно прерванное или действующее поручение на рабочем этапе.")
            if kind == "refresh" and run["state"] in FINISHED_STATES:
                raise DispatchError("У завершившего работу исполнителя доступна сохранённая сводка.")
            self._active_in(db, Path(run["tasks_dir"]), run["task_id"])
            if kind in {"resume", "recover"}:
                self._choose(db, run, *choice)
                db.execute("UPDATE dispatch_runs SET choice_refused = NULL WHERE id = ?", (run["id"],))
            elif run["choice_refused"]:
                raise DispatchError(run["choice_refused"])
            action_id = uuid4().hex
            db.execute("""
                INSERT INTO dispatch_lead_actions (id, run_id, kind, request_id, text, prior_state)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (action_id, run["id"], kind, request_id, text, run["state"]))
            if kind in {"resume", "recover"} and text:
                self._fact(db, run["id"], "resume_instruction", text, action_id)
            if recheck:
                # Ход уже завершён. Повторно сверяем его без нового сообщения исполнителю.
                db.execute("UPDATE dispatch_lead_actions SET state = 'observing' WHERE id = ?", (action_id,))
                db.execute("UPDATE dispatch_runs SET state = 'reconcile', next_probe = NULL WHERE id = ?", (run["id"],))
            if run["state"] in FINISHED_STATES:
                db.execute("UPDATE dispatch_runs SET state = 'reconcile', detail = NULL WHERE id = ?", (run["id"],))
            return dict(db.execute(f"SELECT {fields} FROM dispatch_lead_actions WHERE id = ?",
                                   (action_id,)).fetchone())

    @staticmethod
    def _choose_next(db, run, choice: Choice) -> None:
        """Выбор для нового исполнителя сданной работы. Он пригодится, если её вернут."""
        named = json.loads(run["next_choice"] or "[null, null]")
        db.execute("UPDATE dispatch_runs SET next_choice = ? WHERE id = ?",
                   (json.dumps([choice[0] or named[0], choice[1] or named[1]]), run["id"]))

    _RETURN_FIELDS = "id, kind, text, state, detail, turn_id"

    def saved_return(self, run_id: int, request_id: str, text: str) -> dict | None:
        """Возврат, в который этот запрос уже вошёл."""
        with self.connection() as db:
            row = db.execute("SELECT action_id, text FROM dispatch_returns WHERE run_id = ? AND request_id = ?",
                             (run_id, request_id)).fetchone()
            if row is None:
                return None
            if text and row["text"] != text:
                raise DispatchError("Этот идентификатор уже использован для другого запроса.")
            return dict(db.execute(f"SELECT {self._RETURN_FIELDS} FROM dispatch_lead_actions WHERE id = ?",
                                   (row["action_id"],)).fetchone())

    @staticmethod
    def _last_return(db, run_id: int):
        return db.execute("""
            SELECT * FROM dispatch_lead_actions WHERE run_id = ? AND kind = 'return' ORDER BY rowid DESC LIMIT 1
        """, (run_id,)).fetchone()

    def last_return(self, run_id: int) -> dict | None:
        with self.connection() as db:
            row = self._last_return(db, run_id)
            return dict(row) if row else None

    @staticmethod
    def _add_return(db, run_id: int, request_id: str, text: str, stage: str, prior_state: str,
                    executor: str | None = None) -> str:
        """Поставить возврат в ожидание. Порядок возвратов задаёт порядок этих записей."""
        action_id = uuid4().hex
        db.execute("""
            INSERT INTO dispatch_lead_actions (id, run_id, kind, request_id, text, prior_state)
            VALUES (?, ?, 'return', ?, ?, ?)
        """, (action_id, run_id, request_id, text, prior_state))
        db.execute("INSERT INTO dispatch_returns VALUES (?, ?, ?, ?, ?, ?)",
                   (run_id, request_id, action_id, text, stage, executor))
        db.execute(f"UPDATE dispatch_runs SET state = '{RETURNING}', detail = NULL WHERE id = ?", (run_id,))
        Store._fact(db, run_id, "return_queued", f"Возврат ждёт исполнителя.\n{text}", action_id)
        return action_id

    def queue_return(self, run: dict, text: str, request_id: str, stage: str, pipeline: Pipeline,
                     executor: str | None = None, choice: Choice = (None, None)) -> dict:
        """Принять замечания к сданной работе или дополнить возврат, который ещё ждёт."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? ORDER BY id DESC LIMIT 1
            """, (run["tasks_dir"], run["task_id"])).fetchone()
            if latest["id"] != run["id"] or latest["source_session_id"] != run["source_session_id"]:
                raise DispatchError("Поручение изменилось. Сверьте его состояние.")
            last = self._last_return(db, run["id"])
            failed = last and last["state"] == "failed" and latest["state"] == "ready"
            if executor:
                db.execute("UPDATE dispatch_runs SET next_executor = ? WHERE id = ?", (executor, run["id"]))
            if any(choice) and (executor or latest["next_executor"]):
                self._choose_next(db, latest, choice)
            else:
                self._choose(db, latest, *choice)
            if last and last["state"] == "queued" and latest["state"] in {RETURNING, "queued", "reconcile"}:
                if not text:
                    raise DispatchError("Укажите текст замечаний.", 400)
                action_id = last["id"]
                db.execute("UPDATE dispatch_lead_actions SET text = text || char(10, 10) || ? WHERE id = ?",
                           (text, action_id))
                db.execute("INSERT INTO dispatch_returns VALUES (?, ?, ?, ?, ?, NULL)",
                           (run["id"], request_id, action_id, text, stage))
                self._fact(db, run["id"], "return_added", f"Замечания к возврату дополнены.\n{text}",
                           f"{action_id}:{request_id}")
            else:
                if latest["state"] != "ready" or stage != _review_status(pipeline):
                    raise DispatchError("Замечания можно передать после сдачи задачи на проверку.")
                if failed and last["text"] not in text:
                    # Замечания неудавшегося возврата исполнитель ещё не видел.
                    text = f"{last['text']}\n\n{text}".strip()
                if not text:
                    raise DispatchError("Укажите текст замечаний.", 400)
                self._end_consultation(db, run["id"])
                action_id = self._add_return(db, run["id"], request_id, text, stage, "ready", executor)
            return dict(db.execute(f"SELECT {self._RETURN_FIELDS} FROM dispatch_lead_actions WHERE id = ?",
                                   (action_id,)).fetchone())

    def enqueue_returned(self, tasks_dir: Path, task_id: str, source: str, text: str, request_id: str, stage: str,
                         move: Callable[[], None], *, lead_harness: str, harness: str = "",
                         confirmed: str | None = None, choice: Choice = (None, None)) -> dict:
        """Поручение с замечаниями для задачи без исполнителя. confirmed — подтверждения принятой задачи."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            link = None
            if confirmed is not None:
                # Принятая работа закончена, даже если её последний ход остановил лимит.
                db.execute(f"""
                    UPDATE dispatch_runs SET state = 'closed' WHERE tasks_dir = ? AND task_id = ?
                    AND state IN ('idle', '{SUSPENDED}')
                """, (str(tasks_dir), task_id))
                former = db.execute("""
                    SELECT id, context, constraints, harness, model, effort FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ?
                    AND kind IN ('development', 'local') AND session_id IS NOT NULL ORDER BY id DESC LIMIT 1
                """, (str(tasks_dir), task_id)).fetchone()
                link = (former and former["id"], None, stage, confirmed)
            if db.execute(f"SELECT 1 FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? AND NOT ({FINISHED})",
                          (str(tasks_dir), task_id)).fetchone():
                raise DispatchError("Поручение изменилось. Сверьте его состояние.")
            # Папку создаст запуск: до него ветка проекта может уйти вперёд.
            work = self._workspace(db, tasks_dir, task_id)
            if link and work:
                link = (link[0], work["cwd"], *link[2:])
                self._retire_workspace(db, work)
                work = None
            work = work or self._reserve_workspace(db, tasks_dir, task_id)
            # Прежний запуск мог не открыть сессию. Договорённости и границы работы из него ещё в силе.
            latest = self._latest(db, tasks_dir, task_id)
            unopened = latest and latest["state"] == "failed" and not latest["session_id"]
            if unopened and not link:
                # Повтор неудавшегося возврата продолжает ту же принятую работу.
                link = db.execute("""
                    SELECT accepted_run, accepted_cwd, stage, confirmed FROM dispatch_reopened WHERE run_id = ?
                """, (latest["id"],)).fetchone()
            terms = former if confirmed is not None else latest if unopened else None
            context, constraints = (terms["context"], terms["constraints"]) if terms else ("", "")
            run = self._enqueue(db, tasks_dir, task_id, source, "Доработай задачу по замечаниям.", context,
                                constraints, work, lead_harness=lead_harness, harness=harness,
                                choice=dispatch_choice.merged(harness or lead_harness, terms, *choice))
            if link:
                db.execute("""
                    INSERT INTO dispatch_reopened (run_id, accepted_run, accepted_cwd, stage, confirmed)
                    VALUES (?, ?, ?, ?, ?)
                """, (run["id"], *link))
            action_id = self._add_return(db, run["id"], request_id, text, stage, "closed")
            move()  # Отказ доски отменяет и поручение.
            return dict(db.execute(f"SELECT {self._RETURN_FIELDS} FROM dispatch_lead_actions WHERE id = ?",
                                   (action_id,)).fetchone())

    @staticmethod
    def _undo_reopening(db, run, link) -> None:
        """Вернуть задаче принятую папку. Новую ещё не использовали."""
        db.execute("UPDATE dispatch_reopened SET withdrawn = 1 WHERE run_id = ?", (run["id"],))
        db.execute("UPDATE dispatch_reopened SET withdrawn = 1 WHERE accepted_run IS ? AND run_id IN ("
                   "SELECT id FROM dispatch_runs WHERE cwd = ?)", (link["accepted_run"], run["cwd"]))
        if Path(run["cwd"]).exists():
            # Папку успел создать неудавшийся запуск. Без правок она уберётся как принятая.
            db.execute("UPDATE dispatch_workspaces SET phase = 'cleaning', detail = NULL, review_tree = ? WHERE cwd = ?",
                       (dispatch_git.value(Path(run["tasks_dir"]).parent, "rev-parse", Store._workspace(
                           db, run["tasks_dir"], run["task_id"])["base"] + "^{tree}"), run["cwd"]))
            Store._move_workspace(db, "dispatch_workspaces", "dispatch_retired_workspaces", run["cwd"])
        else:
            db.execute("DELETE FROM dispatch_workspaces WHERE cwd = ?", (run["cwd"],))
        if link["accepted_cwd"]:
            Store._move_workspace(db, "dispatch_retired_workspaces", "dispatch_workspaces", link["accepted_cwd"])

    def withdraw_return(self, run: dict, move: Callable[[str, str], None]) -> dict:
        """Отозвать возврат, который исполнитель ещё не получил."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            action = self._last_return(db, run["id"])
            if not action:
                raise DispatchError("Возврата, который можно отозвать, нет.")
            if action["state"] not in {"queued", "withdrawn"}:
                raise DispatchError("Возврат не удался, отзывать нечего." if action["state"] == "failed"
                                    else "Доработка уже началась, отозвать возврат нельзя.")
            if action["state"] == "queued":
                db.execute("UPDATE dispatch_lead_actions SET state = 'withdrawn' WHERE id = ?", (action["id"],))
                self._restore_choice(db, run["id"])
                db.execute("UPDATE dispatch_runs SET state = ?, detail = NULL, next_probe = NULL WHERE id = ?",
                           (action["prior_state"], run["id"]))
                self._fact(db, run["id"], "return_withdrawn", "Возврат отозван до начала доработки.", action["id"])
                link = db.execute("SELECT * FROM dispatch_reopened WHERE run_id = ?", (run["id"],)).fetchone()
                if link and not run["session_id"]:
                    self._undo_reopening(db, run, link)
                    move(link["stage"], link["confirmed"])
                elif not run["session_id"]:
                    if not db.execute("SELECT 1 FROM dispatch_runs WHERE cwd = ? AND id <> ?",
                                      (run["cwd"], run["id"])).fetchone():
                        # Папку этого возврата ещё не создавали, приёмке она не нужна.
                        db.execute("DELETE FROM dispatch_workspaces WHERE cwd = ?", (run["cwd"],))
                    move(db.execute("SELECT stage FROM dispatch_returns WHERE action_id = ? ORDER BY rowid LIMIT 1",
                                    (action["id"],)).fetchone()["stage"], "")
            return dict(db.execute(f"SELECT {self._RETURN_FIELDS} FROM dispatch_lead_actions WHERE id = ?",
                                   (action["id"],)).fetchone())

    def waiting_returns(self, tasks_dir: Path | None = None) -> list[dict]:
        """Возвраты, которые ждут исполнителя, в порядке поступления."""
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT run.* FROM dispatch_runs run JOIN dispatch_lead_actions action ON action.run_id = run.id
                WHERE run.state = '{RETURNING}' AND action.kind = 'return' AND action.state = 'queued'
                  AND (? IS NULL OR run.tasks_dir = ?) ORDER BY action.rowid
            """, (tasks_dir and str(tasks_dir), tasks_dir and str(tasks_dir)))]

    def start_return(self, run: dict) -> str | None:
        """Занять проект для доработки. Возвращает номер задачи, которая его занимает."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if other := self._occupied_by(db, run):
                return other
            action = self._last_return(db, run["id"])
            if not action or action["state"] != "queued":
                return None  # Возврат только что отозвали.
            executor = self._return_executor(db, run, action)
            if run["session_id"] and not executor:
                db.execute(f"""
                    UPDATE dispatch_runs SET state = 'reconcile', detail = NULL, recovery_event = NULL
                    WHERE id = ? AND state = '{RETURNING}'
                """, (run["id"],))
                return None
            # Нового исполнителя вызывают первым ходом, замечания он получает в самом поручении.
            db.execute("UPDATE dispatch_lead_actions SET state = 'completed' WHERE id = ?", (action["id"],))
            request = (
                f"Доработай {run['task_id']} по замечаниям пользователя. Работу уже сдавали на проверку, её коммиты "
                "записаны в карточке. Применяй скилл fix-task: возврат согласован, даже если карточка уже в рабочем "
                f"статусе. Замечания пользователя:\n{action['text']}")
            if not executor and db.execute("SELECT 1 FROM dispatch_reopened WHERE run_id = ?", (run["id"],)).fetchone():
                request += ("\n\nЗадачу уже принимали, поэтому ты работаешь в новой рабочей папке от свежей ветки "
                            "проекта. Прежняя работа в ней уже есть, новые коммиты добавляй в карточку к прежним.")
            if executor:
                db.execute("UPDATE dispatch_runs SET state = 'ready', detail = NULL WHERE id = ?", (run["id"],))
                new = self._enqueue(db, Path(run["tasks_dir"]), run["task_id"], run["source_session_id"], request,
                                    run["context"], run["constraints"], run, lead_harness=run["lead_harness"],
                                    harness=executor, previous_run=run["id"], choice=dispatch_choice.merged(
                                        executor, run, *json.loads(run["next_choice"] or "[null, null]")))
                self._replaced_event(db, run, new, action["id"])
                # По записи видно, что поручение начато возвратом, а замечания остаются в его событиях.
                self._fact(db, new["id"], "returned", action["text"], action["id"])
            else:
                db.execute("UPDATE dispatch_runs SET state = 'queued', detail = NULL, request = ? WHERE id = ?",
                           (request, run["id"]))
                self._fact(db, run["id"], "returned", action["text"], action["id"])
            return None

    def return_executor(self, run: dict) -> str | None:
        """Среда нового исполнителя ожидающего возврата или None, если прежний остаётся."""
        with self.connection() as db:
            return self._return_executor(db, run, self._last_return(db, run["id"]))

    @staticmethod
    def _return_executor(db, run, action) -> str | None:
        """Среда нового исполнителя, если его согласовали. В возвратах прежних версий она записана у самого возврата."""
        return db.execute("""
            SELECT COALESCE(run.next_executor, item.executor) FROM dispatch_runs run
            LEFT JOIN dispatch_returns item ON item.action_id = ? AND item.executor IS NOT NULL
            WHERE run.id = ? LIMIT 1
        """, (action["id"], run["id"])).fetchone()[0]

    def started_by_return(self, run_id: int) -> str:
        """Замечания, с которых началось поручение. Пусто, если его выдали обычным порядком."""
        with self.connection() as db:
            row = db.execute("SELECT text FROM dispatch_events WHERE run_id = ? AND kind = 'returned' ORDER BY id LIMIT 1",
                             (run_id,)).fetchone()
            return row["text"] if row else ""

    def active_lead_action(self, run_id: int) -> dict | None:
        with self.connection() as db:
            row = db.execute("""
                SELECT * FROM dispatch_lead_actions WHERE run_id = ? AND state IN ('queued', 'verifying', 'started')
                ORDER BY rowid DESC LIMIT 1
            """, (run_id,)).fetchone()
            return dict(row) if row else None

    def update_lead_action(self, action: dict, state: str, turn_id: str | None = None,
                           detail: str | None = None) -> bool:
        if state == "failed" and action["kind"] in {"resume", "recover"} and action.get("text"):
            detail = f"Текст продолжения не доставлен. {detail}"
        with self.connection() as db:
            item = db.execute("""
                UPDATE dispatch_lead_actions SET state = ?, turn_id = ?, detail = ?
                WHERE id = ? AND state = ? AND (? IS NULL OR text = ?)
            """, (state, turn_id, detail, action["id"], action["state"], action.get("text"), action.get("text")))
            if item.rowcount and state == "failed":
                # Ход, начатый вручную до отправки resume, уже надо наблюдать.
                if action["prior_state"] in FINISHED_STATES and not (action["kind"] == "resume" and turn_id):
                    db.execute("UPDATE dispatch_runs SET state = ?, detail = ? WHERE id = ?",
                               (action["prior_state"], detail, action["run_id"]))
                self._event(db, action["run_id"], "blocked", detail,
                            origin="refresh" if action["kind"] == "refresh" else "service")
            if item.rowcount and state == "started" and action["kind"] == "return":
                self._fact(db, action["run_id"], "returned", action["text"], action["id"])
                db.execute("DELETE FROM dispatch_consultation_permissions WHERE run_id = ?", (action["run_id"],))
                db.execute("UPDATE dispatch_runs SET checks = NULL WHERE id = ?", (action["run_id"],))
                db.execute("""
                    UPDATE dispatch_workspaces SET phase = 'published', detail = NULL
                    WHERE phase = 'delivered' AND (tasks_dir, task_id) IN (
                        SELECT tasks_dir, task_id FROM dispatch_runs WHERE id = ?
                    )
                """, (action["run_id"],))
            if (item.rowcount and turn_id and action["kind"] in {"resume", "recover"}
                    and (state == "started" or (state == "observing" and action["prior_state"] == "failed"))):
                self._fact(db, action["run_id"], "resumed", "Поручение возобновлено.", turn_id)
            return bool(item.rowcount)

    def record_summary(self, run_id: int, action_id: str, text: str) -> None:
        with self.connection() as db:
            item = db.execute("""
                UPDATE dispatch_lead_actions SET state = 'completed' WHERE id = ? AND run_id = ?
                AND kind = 'refresh' AND state IN ('started', 'verifying')
            """, (action_id, run_id))
            if item.rowcount:
                self._event(db, run_id, "summary", text, request_id=action_id)
            elif not db.execute("""
                SELECT 1 FROM dispatch_events WHERE run_id = ? AND kind = 'summary' AND request_id = ? AND text = ?
            """, (run_id, action_id, text)).fetchone():
                raise DispatchError("Запрос сводки отсутствует или уже обработан.")

    def close_summary_request(self, action: dict, *, report: bool) -> None:
        """Закрыть запрос без нового хода. report — отдать ведущему сохранённый итог: отчёта о сдаче не будет."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute("""
                UPDATE dispatch_lead_actions SET state = 'completed', detail = NULL WHERE id = ? AND state = ?
            """, (action["id"], action["state"]))
            if item.rowcount and report:
                result = db.execute("""
                    SELECT text FROM dispatch_events WHERE run_id = ? AND kind = 'result' ORDER BY id DESC LIMIT 1
                """, (action["run_id"],)).fetchone()
                self._event(db, action["run_id"], "summary", result["text"], request_id=action["id"])

    def open_question(self, run_id: int, text: str, request_id: str = "", *, recovery_id: int | None = None) -> bool:
        """Сохранить версию вопроса и сообщить, появилась ли новая запись."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute(f"""
                SELECT * FROM dispatch_runs WHERE id = ? AND NOT ({FINISHED})
            """, (run_id,)).fetchone()
            if run is None:
                raise DispatchError("Поручение уже завершено.")
            kind = "recovery_question" if recovery_id is not None else "question"
            if request_id:
                previous = db.execute("""
                    SELECT text FROM dispatch_events WHERE run_id = ? AND kind = ? AND request_id = ?
                """, (run_id, kind, request_id)).fetchone()
                if previous is not None:
                    if previous["text"] != text:
                        raise DispatchError("Этот идентификатор уже использован для другого вопроса.")
                    return False
            elif run["question"] == text:
                return False
            if recovery_id is not None:
                self._check_recovery(db, run, recovery_id, RECOVERABLE)
                if db.execute("""
                    SELECT 1 FROM dispatch_lead_actions WHERE run_id = ? AND state IN ('queued', 'verifying', 'started')
                """, (run_id,)).fetchone():
                    raise DispatchError("Для поручения уже отправляется инструкция ведущего.")
            question_id = run["question_id"] or uuid4().hex
            version = self._event(db, run_id, kind, text, question_id, request_id or None)
            self._expire_queued_replies(db, run_id)
            if run["limit_scope"]:
                db.execute("UPDATE dispatch_runs SET next_probe = NULL, limit_scope = NULL WHERE id = ?", (run_id,))
            db.execute("""
                UPDATE dispatch_runs SET question = ?, question_id = ?, question_version = ?
                WHERE id = ?
            """, (text, question_id, version, run_id))
        return True

    def fail(self, run_id: int, detail: str, *, environment: bool = False) -> None:
        with self.connection() as db:
            item = db.execute(f"""
                UPDATE dispatch_runs SET state = 'failed', detail = ?,
                    resolution = CASE WHEN ? THEN 'environment' ELSE resolution END
                WHERE id = ? AND NOT ({FINISHED})
            """, (detail, environment, run_id))
            if item.rowcount:
                self._expire_queued_replies(db, run_id)
                self._event(db, run_id, "blocked", detail, origin="service")

    def worker_ready(self, run_id: int, *, observed: dict | None = None) -> bool:
        with self.connection() as db:
            if observed:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("""
                    SELECT 1 FROM dispatch_runs r WHERE id = ? AND session_id = ? AND turn_id IS ?
                    AND NOT EXISTS (SELECT 1 FROM dispatch_runs newer WHERE newer.tasks_dir = r.tasks_dir
                                    AND newer.task_id = r.task_id AND newer.id > r.id)
                """, (run_id, observed["session_id"], observed["turn_id"])).fetchone():
                    return False
            item = db.execute(f"""
                UPDATE dispatch_runs SET state = 'ready', detail = NULL, next_probe = NULL, probe_step = 0
                WHERE id = ? AND checks IS NOT NULL AND question_id IS NULL AND NOT ({FINISHED})
            """, (run_id,))
            if not item.rowcount:
                return False
            # Запрос мог остаться за другой командой ведущего. Отчёт о сдаче отвечает и на него.
            db.execute("""
                UPDATE dispatch_lead_actions SET state = 'completed', detail = NULL WHERE run_id = ?
                AND kind = 'refresh' AND state IN ('queued', 'verifying', 'started')
            """, (run_id,))
            self._ready_event(db, run_id, (observed or {}).get("delivery_warning", ""))
            return True

    @staticmethod
    def _ready_event(db, run_id: int, warning: str = "") -> int:
        checks = db.execute("SELECT checks FROM dispatch_runs WHERE id = ?", (run_id,)).fetchone()["checks"]
        summary = db.execute("""
            SELECT text FROM dispatch_events WHERE run_id = ? AND kind = 'result'
            AND id > COALESCE((SELECT MAX(id) FROM dispatch_events WHERE run_id = ? AND kind = 'ready'), 0)
            ORDER BY id DESC LIMIT 1
        """, (run_id, run_id)).fetchone()
        result = summary["text"] if summary else ""
        if result.startswith(REPORT_START):
            # delivered уже добавил инструкцию в checks ради старых клиентов.
            work = db.execute("""
                SELECT w.detail, w.integration_commit FROM dispatch_workspaces w
                JOIN dispatch_runs r ON r.tasks_dir = w.tasks_dir AND r.task_id = w.task_id
                WHERE r.id = ? AND w.phase IN ('delivered', 'confirmed')
            """, (run_id,)).fetchone()
            if work and work["detail"]:
                steps = work["detail"]
                checks = checks.removesuffix("\n" + steps)
                if steps not in result.partition("\n## Как проверить\n")[2]:
                    result += "\n\n## Как проверить\n" + steps
                if work["integration_commit"]:
                    checks += "\nКоммит: " + work["integration_commit"]
            text = result + REPORT_DETAILS + checks
        else:
            text = f"{result}\n\n{checks}" if result else checks
        if warning:
            heading = REPORT_START if text.startswith(REPORT_START) else ""
            text = heading + warning + "\n\n" + text.removeprefix(heading).lstrip("\n")
        return Store._event(db, run_id, "ready", text)

    @staticmethod
    def _transfer_own_work(db, run_id: int) -> None:
        """Передать сданную работу чата, который вёл задачу сам.

        Исход его хода больше не важен: чат мог исчерпать лимит сразу после сдачи.
        Новый ведущий получает сдачу событием, прежнему она событием не приходила.
        """
        run = db.execute("SELECT state FROM dispatch_runs WHERE id = ?", (run_id,)).fetchone()
        ready = db.execute("SELECT MAX(id) FROM dispatch_events WHERE run_id = ? AND kind = 'ready'",
                           (run_id,)).fetchone()[0]
        if run["state"] != "ready":
            db.execute("""
                UPDATE dispatch_runs SET state = 'ready', detail = NULL, recovery_event = NULL,
                    limit_scope = NULL, next_probe = NULL, probe_step = 0 WHERE id = ?
            """, (run_id,))
            ready = Store._ready_event(db, run_id)
        if ready:
            db.execute("INSERT OR IGNORE INTO dispatch_lead_delivery (event_id) VALUES (?)", (ready,))

    def record_result(self, run_id: int, text: str) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("""
                SELECT kind, text FROM dispatch_events WHERE run_id = ? AND kind IN ('ready', 'result')
                ORDER BY id DESC LIMIT 1
            """, (run_id,)).fetchone()
            if not latest or (latest["kind"], latest["text"]) != ("result", text):
                self._event(db, run_id, "result", text)
            db.execute("""
                UPDATE dispatch_lead_actions SET detail = ? WHERE run_id = ? AND kind = 'refresh'
                AND state IN ('queued', 'verifying', 'started')
            """, (RESULT_RECEIVED, run_id))

    def record_blocked(self, run_id: int, text: str, request_id: str, *, origin: str = "service") -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("""
                SELECT text FROM dispatch_events WHERE run_id = ? AND kind = 'blocked' AND request_id = ?
            """, (run_id, request_id)).fetchone()
            if not previous:
                self._event(db, run_id, "blocked", text, request_id=request_id, origin=origin)
            elif previous["text"] != text:
                raise DispatchError("Этот идентификатор уже использован для другой блокировки.")

    def finish_early(self, run_id: int, state: str, detail: str) -> bool:
        with self.connection() as db:
            item = db.execute(f"""
                UPDATE dispatch_runs SET state = ?, detail = ?, question = NULL, question_id = NULL,
                                         question_version = NULL
                WHERE id = ? AND NOT ({FINISHED})
            """, (state, detail, run_id))
            if not item.rowcount:
                return False
            self._expire_queued_replies(db, run_id)
            self._event(db, run_id, state, detail)
            return True

    def resolve(self, run_id: int, question_id: str, question_version: int | None, decision: str = "") -> None:
        """Закрыть вопрос и связать решение исполнителя с этой версией вопроса."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute(f"""
                UPDATE dispatch_runs SET question = NULL, question_id = NULL, question_version = NULL
                WHERE id = ? AND question_id = ? AND question_version IS ? AND NOT ({FINISHED})
            """, (run_id, question_id, question_version))
            # Лимит снимает отвеченный вопрос сам, а решение исполнитель записывает уже после возобновления.
            if not item.rowcount and not (decision and db.execute(f"""
                SELECT 1 FROM dispatch_runs WHERE id = ? AND question_id IS NULL AND NOT ({FINISHED})
                AND EXISTS (SELECT 1 FROM dispatch_replies reply WHERE reply.run_id = dispatch_runs.id
                            AND reply.question_id = ? AND reply.question_version = ? AND reply.state = 'delivered')
                AND NOT EXISTS (SELECT 1 FROM dispatch_events event WHERE event.run_id = dispatch_runs.id
                                AND event.kind = 'decision' AND event.request_id = ?)
            """, (run_id, question_id, question_version, str(question_version))).fetchone()):
                raise DispatchError("Открытый вопрос уже изменился.")
            self._expire_queued_replies(db, run_id)
            if decision and question_version is not None:
                self._link_decision(db, run_id, question_id, question_version, decision)

    @staticmethod
    def _link_decision(db, run_id: int, question_id: str, version: int, decision: str) -> None:
        """Комментарий с решением уже попал в журнал. Он становится решением по вопросу, а не второй записью."""
        note = db.execute("""
            SELECT id, text FROM dispatch_events WHERE run_id = ? AND kind = 'executor_note' AND id > ? AND text IN (?, ?, ?)
            ORDER BY id DESC LIMIT 1
        """, (run_id, version, decision, USER_DECISION + decision, LEAD_DECISION + decision)).fetchone()
        if note:
            if note["text"].startswith(LEAD_DECISION):
                decision = note["text"]  # Без подписи решение показалось бы решением пользователя.
            db.execute("""
                UPDATE dispatch_events SET kind = 'decision', text = ?, question_id = ?, request_id = ? WHERE id = ?
            """, (decision, question_id, str(version), note["id"]))
        else:
            Store._event(db, run_id, "decision", decision, question_id, str(version))


store = Store(config.GLOBAL_DIR / "dispatch.sqlite3")
_delivery_lock = Lock()
DELIVERY_PHASES = {
    "delivery_staging", "delivery_opening", "delivery_conflict", "prepared", "publishing", "published",
    "delivered", "confirmed",
}
STARTABLE_WORKSPACES = {"working", "ready", "blocked", "delivered", "confirmed"}
# Здесь окружение копии можно обновить: сданный результат и открытый конфликт не меняются.
UPDATABLE_WORKSPACES = {"working", "prepared", "publishing", "published", "discard_blocked"}


def run_started(run) -> bool:
    """Запускали ли поручение: в очереди и до восстановления лимита оно ещё не начиналось."""
    return run["state"] != "queued" and not (
        run["state"] == SUSPENDED and not run["session_id"] and not run["previous_run"])


def snapshot(run: dict | None) -> dict | None:
    if not run:
        return None
    state = run["state"]
    if state in {"idle", "input"} and run["question"]:
        state = "waiting"
    return {"state": state, "run_id": run["id"], **{key: run[key] for key in (
        "harness", "lead_harness", "cwd", "session_id", "source_session_id", "question_id", "question_version", "kind",
        "question", "checks", "detail", "turn_id", "last_probe", "next_probe",
    )}, "waits": dispatch_limits.waits(run), "activity": dispatch_activity.view(run)}


def status(tasks_dir: Path, task_id: str) -> dict:
    run = store.find(tasks_dir, task_id, with_events=True)
    work = workspace_status(tasks_dir, task_id)
    if run is None:
        return {"dispatch": None, "workspace": work}
    events = [{key: value for key, value in event.items() if key not in {"request_id", "origin"}}
              for event in run["events"] if event["kind"] not in DIALOGUE_EVENTS]
    return {"workspace": work, "dispatch": {**snapshot(run), **{key: run[key] for key in (
        "request", "context", "constraints", "replies", "lead_action", "recovery", "next_executor",
    )}, "messages": [lead_message(message) for message in run["messages"] if message["source"] == "lead"],
        "executor": store.executor_label(run), "events": events, "summary": next((event for event in reversed(events) if event["kind"] == "summary"), None),
        "result": next((event for event in reversed(events) if event["kind"] == "ready"), None),
        "read_only": store.read_only(run["harness"])}}


def lead_message(message: dict) -> dict:
    """Сообщение ведущего с состоянием доставки словами."""
    return {**{key: message[key] for key in ("id", "run_id", "text", "state")},
            "detail": message.get("detail"), "delivery": MESSAGE_DELIVERY[message["state"]]}


def _lead_may_answer(event: dict) -> bool:
    """Вопрос об остановке ведущий сохранил для человека, поэтому разрешение прохода к нему не относится."""
    return bool(event["lead_answers"]) and event["kind"] != "recovery_question"


def _lead_answers_instruction(tasks_dir: Path, task_id: str) -> str:
    plan = "план и сценарии" if config.load_project_config(tasks_dir).get("scenarios") else "план"
    return (
        "Это запись Taskmark, а не слова пользователя. Сверь её с поручением: "
        f"вопрос должен быть ещё открыт в dispatch status {task_id}. "
        "Пользователь разрешил тебе отвечать на вопросы исполнителей этого прохода. "
        "Если ответ следует из карточки или прежних решений пользователя, реши сам: ответь на вопрос, "
        f"согласуй {plan}. Отправь ответ через dispatch reply с ключом --from-lead, "
        "назови решение и основание: где это сказано. "
        "Пользователю оставь новый вид экрана, выбор между вариантами, который карточка не решает, "
        "расширение задачи и всё, в чём сомневаешься: задай ему вопрос как обычно. "
        "Приёмку это разрешение не даёт."
    )


def lead_payload(event: dict) -> dict:
    card = (find_task_file(Path(event["tasks_dir"]), event["task_id"])
            if TASK_ID.fullmatch(event["task_id"]) else None)
    payload = {key: event[key] for key in
               ("id", "run_id", "kind", "text", "tasks_dir", "task_id", "cwd", "session_id")}
    if event["kind"] in {"failed", "blocked", "recovery_limit", *STOPPED_EVENTS}:
        payload["text"] = dispatch_display.error_text(payload["text"])
    payload["card"] = str(card) if card else None
    if event["queue_id"] is not None:
        payload["queue_id"] = event["queue_id"]
    if event["kind"] in {"question", "recovery_question"}:
        payload["kind"] = "question"
        payload.update(question_id=event["question_id"], question_version=event["id"])
        if _lead_may_answer(event):
            payload["instruction"] = _lead_answers_instruction(Path(event["tasks_dir"]), event["task_id"])
    elif event["kind"] == "reply":
        payload.update(source=event["reply_source"], state=event["reply_state"],
                       question_version=event["reply_version"])
    elif event["kind"] == UNDELIVERED_MESSAGE:
        task_id = event["task_id"]
        payload["text"] = f"{event['text']}\n\n{event['message_text']}"
        payload["delivery"] = MESSAGE_DELIVERY[event["message_state"]]
        payload["instruction"] = (
            "Связь оборвалась или среда вернула историю не целиком, поэтому неизвестно, получил ли исполнитель "
            f"твоё сообщение. Taskmark его не повторит. Сверь dispatch status {task_id}: если там уже «доставлено», "
            "ничего не делай. Иначе посмотри по ответам и правкам исполнителя, учёл ли он сообщение. "
            "Нужно повторить — отправь его снова с новым ID: исполнитель может получить его дважды. "
            "Для этих команд используй py tasks/set_status.py (python3 на macOS и Linux). "
            "Пользователя зови, только когда нужно его решение."
        ) if event["message_state"] in {"unknown", "delivered"} else (
            "Исполнитель не получил твоё сообщение: поручение закончилось, сменилось или доставка не удалась. "
            f"Сверь dispatch status {task_id} и реши, нужно ли дополнение сейчас. Если работа сдана, "
            f'передай его замечанием: dispatch return {task_id} "замечания" --request-id ID. '
            "Если поручение ещё выполняется, отправь сообщение снова с новым ID. "
            "Для этих команд используй py tasks/set_status.py (python3 на macOS и Linux). "
            "Пользователя зови, только когда нужно его решение."
        )
    elif event["kind"] == "full_run_passed":
        payload["instruction"] = (
            "Это запись Taskmark, а не слова пользователя. Прогон подтверждает общий код этих задач и не заменяет "
            "приёмку. Если приёмка ждала прогона, продолжи её в пределах своих полномочий. "
            "Иначе коротко сообщи пользователю."
        )
    elif event["kind"] in dispatch_activity.EVENTS:
        task_id = event["task_id"]
        payload["instruction"] = (
            "Диспетчер заметил долгий ход исполнителя. Он его не прерывает: долгая работа не всегда зависание. "
            f"Сверь dispatch status {task_id}: поле activity показывает последнее действие, текущую команду "
            "и работу программ. Проверь сам, есть ли движение: правки в рабочей папке cwd, процессы исполнителя. "
            "Чужие процессы не завершай, ход не прерывай. "
            f'Запиши причину в события: py tasks/set_status.py {task_id} --note "причина" --agent "твоя модель" '
            "(python3 на macOS и Linux). Если движение есть, этого достаточно. "
            "Пользователя зови, только когда нужно его решение: работа встала или продолжать явно невыгодно. "
            "Тогда назови причину, варианты и свою рекомендацию и вызови tasks/notify.py с уровнем warning."
        )
    elif event["kind"].startswith(RECOVERY_PREFIX):
        task_id, event_id = event["task_id"], event["id"]
        payload["instruction"] = (
            "Разбери остановку как ведущий. Сверь dispatch status задачи и dispatch queue status, "
            "сравни ID остановки и поручения, прочитай согласованные границы. "
            "На активном запросе исполнителя, при исчерпанном лимите, занятой сессии, явной остановке "
            "или неизвестном исходе отправки сообщи условие продолжения, не запускай новый ход. "
            "Если остановка допускает восстановление и у тебя есть безопасный следующий шаг, выполни "
            f'dispatch resume {task_id} "конкретная инструкция" '
            f'--event-id {event_id} --request-id recovery-{event_id}. '
            "Не повторяй отклонённое или потенциально отклонённое действие и не обходи проверку разрешений. "
            "Если для следующего шага нужен человек, сохрани конкретный вопрос с вариантами через "
            f'dispatch question {task_id} "вопрос и варианты" '
            f'--event-id {event_id} --request-id recovery-question-{event_id}. '
            "Сообщи человеку следующий шаг и как ответить. "
            "Для этих команд используй py tasks/set_status.py (python3 на macOS и Linux). "
            "Пауза выдачи снимается только по отдельной команде пользователя."
        )
    return payload


def _start_hold(tasks_dir: Path, task: dict, pipeline: Pipeline, what: str = "Доработка") -> str | None:
    """Чего, кроме свободного проекта, ждёт возврат или замена исполнителя."""
    if paused := stall_of(task["meta"])["paused"]:
        return f"{what} начнётся после паузы: {paused}"
    stalled = stall_details(tasks_dir, task["meta"], pipeline)
    if stalled["stalled"] and not stalled["stale"]:
        return f"{what} ждёт {', '.join(stalled['blocked_by'])}."
    if task["meta"].get("status") not in {pipeline.action("start"), pipeline.action("pick"), _review_status(pipeline)}:
        return "Доработка начнётся, когда карточка вернётся на проверку или в работу."
    return None


def _check_waiting_returns(tasks_dir: Path, task_id: str) -> None:
    """Согласованные возвраты идут раньше новых поручений."""
    pipeline = None
    for run in store.waiting_returns(tasks_dir):
        pipeline = pipeline or load_pipeline(config.load_project_config(tasks_dir))
        task = parse_task(tasks_dir, run["task_id"])
        if run["task_id"] != task_id and task and not _start_hold(tasks_dir, task, pipeline):
            raise DispatchError(f"Сначала исполнитель доработает {run['task_id']}: этот возврат уже ждёт. "
                                "Повторите поручение после него.")


def _move_card(tasks_dir: Path, task_id: str, status: str) -> None:
    cfg = config.load_project_config(tasks_dir)
    try:
        result = move_task(tasks_dir, cfg, task_id, load_pipeline(cfg).section_of(status), 0,
                           author=f"{SCRIPT_SOURCE} (диспетчер)")
    except (OSError, UnicodeError) as exc:
        raise DispatchError(f"Не удалось перенести карточку. {exc}") from exc
    if not result["ok"]:
        raise DispatchError(f"Не удалось перенести карточку. {result['error']}")


def _accepted_card(pipeline: Pipeline, stage: str) -> bool:
    """Карточка прошла проверку. Съезд с маршрута тоже сюда попадает, причину отказа назовёт _check_reopening."""
    review = _review_status(pipeline)
    return bool(review and pipeline.is_forward(review, stage))


def _check_reopening(pipeline: Pipeline, task_id: str, stage: str, from_release: bool) -> None:
    """Можно ли вернуть принятую задачу. Выпущенное не переделывают, его дорабатывает новая задача."""
    if pipeline.is_offramp(stage):
        raise DispatchError(f"{task_id} отменена, вернуть её на доработку нельзя. Заведите новую задачу.")
    lock = pipeline.action("release_lock")
    if lock and pipeline.is_forward(lock, stage):
        raise DispatchError(f"{task_id} уже выпущена, вернуть её на доработку нельзя. Заведите новую задачу "
                            "с этими замечаниями. Запись о выпуске останется прежней.")
    if stage == lock and not from_release:
        raise DispatchError(
            f"{task_id} отобрана в выпуск, и он может быть уже собран. Тогда прежний код всё равно выйдет к "
            "пользователям, а доработка попадёт только в следующий выпуск. Предупредите об этом человека. "
            "Если он согласен вернуть задачу, повторите команду с ключом --from-release.")


def _restore_acceptance(tasks_dir: Path, task_id: str, stage: str, confirmed: str) -> None:
    """Вернуть карточку на этап до возврата. Прежние подтверждения человека снова действуют."""
    if parse_task(tasks_dir, task_id)["meta"].get("status") != stage:
        _move_card(tasks_dir, task_id, stage)
    if confirmed:
        path = find_task_file(tasks_dir, task_id)
        set_meta_fields(path, {CONFIRMED_FIELD: confirmed})
        append_note(path, "возврат отозван, прежние подтверждения снова действуют", f"{SCRIPT_SOURCE} (диспетчер)")


def _return_unassigned(tasks_dir: Path, task_id: str, source: str, text: str, request_id: str, *,
                       run: dict | None, harness: str, executor_harness: str, no_other_chat: bool,
                       from_release: bool, choice: Choice) -> dict:
    """Вернуть исполнителю задачу, у которой его нет: её делали без поручения или уже приняли."""
    if not enabled(tasks_dir):
        raise DispatchError("Автономный режим выключен. Доработайте задачу в этом чате скиллом fix-task.")
    if harness not in LEAD_HARNESSES or not ADAPTERS[harness].trusted(tasks_dir.parent):
        raise DispatchError("Для поручения откройте Codex или Claude Code в доверенной папке проекта.")
    unseen = store.started_by_return(run["id"]) if run and run["state"] == "failed" else ""
    if unseen and unseen not in text:
        # Запуск не удался, и прежних замечаний исполнитель ещё не видел.
        text = f"{unseen}\n\n{text}".strip()
    if not text:
        raise DispatchError("Укажите текст замечаний.", 400)
    task = parse_task(tasks_dir, task_id)
    if not task or stall_of(task["meta"])["paused"]:
        raise DispatchError("Карточка отсутствует или задача на паузе.")
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    stage, start = task["meta"].get("status", ""), pipeline.action("start")
    work = store.workspace(tasks_dir, task_id)
    accepted = bool(work and work["phase"] in ACCEPTED_PHASES) or _accepted_card(pipeline, stage)
    if accepted:
        _check_reopening(pipeline, task_id, stage, from_release)
        if work and work["phase"] not in ACCEPTED_PHASES:
            raise DispatchError(f"Правки {task_id} ещё не приняты. Верните карточку на проверку и повторите возврат.")
    elif stage not in {start, _review_status(pipeline)}:
        raise DispatchError("Вернуть исполнителю можно задачу на проверке или в рабочем статусе.")
    try:
        # У прежнего запуска своя копия, и правки основной папки ей не нужны.
        dirty = [] if work else dispatch_git.uncommitted(tasks_dir)
        if dirty:
            names = ", ".join(dirty[:3]) + (f" и ещё {len(dirty) - 3}" if len(dirty) > 3 else "")
            raise DispatchError(f"В основной папке есть незакоммиченные правки: {names}. Исполнитель работает в копии "
                                "от закоммиченной ветки и не увидит их. Закоммитьте правки и повторите возврат.")
        if stage == start and not no_other_chat and not (run and run["state"] == "failed"):
            raise DispatchError(
                f"{task_id} уже в рабочем статусе, а исполнителя у неё нет. Спросите человека, не работает ли над ней "
                "другой чат. Если нет, повторите команду с ключом --no-other-chat.")
        attach_lead(harness, source, tasks_dir)
        return store.enqueue_returned(
            tasks_dir, task_id, source, text, request_id, stage,
            lambda: stage == start or _move_card(tasks_dir, task_id, start),
            lead_harness=harness, harness=executor_harness,
            confirmed=str(task["meta"].get(CONFIRMED_FIELD) or "") if accepted else None, choice=choice)
    except (OSError, ValueError, dispatch_git.WorkspaceError) as exc:
        raise DispatchError(f"Не удалось выделить рабочую папку. {exc}") from exc


def return_command(tasks_dir: Path, task_id: str, source: str, operation: str, text: str, request_id: str, *,
                   harness: str = DEFAULT_HARNESS, executor_harness: str = "", new_executor: bool = False,
                   no_other_chat: bool = False, from_release: bool = False, choice: Choice = (None, None)) -> dict:
    """Вернуть задачу на доработку, дополнить возврат или отозвать его до начала."""
    text, request_id = text.strip(), request_id.strip()
    if not source:
        raise DispatchError("Откройте ведущий чат в папке проекта.", 403)
    if not request_id:
        raise DispatchError("Укажите идентификатор запроса.", 400)
    if executor_harness and executor_harness not in ADAPTERS:
        raise DispatchError(f"Исполнитель {HARNESS_NAMES[executor_harness]} пока недоступен.", 403)
    with _delivery_lock:
        run = store.find(tasks_dir, task_id)
        # Поручение, которое так и не дошло до сессии, прежним исполнителем не считается.
        unassigned = not run or (run["kind"] == "development" and not run["session_id"]
                                 and run["state"] in FINISHED_STATES)
        work = store.workspace(tasks_dir, task_id)
        stage = (parse_task(tasks_dir, task_id) or {"meta": {}})["meta"].get("status", "")
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        # Принятую работу продолжает новый исполнитель в новой папке.
        reopening = run and not unassigned and (work and work["phase"] in ACCEPTED_PHASES
                                                or _accepted_card(pipeline, stage))
        own = run and run["source_session_id"] == source and run["kind"] == "development"
        if operation == "withdraw":
            if not own:
                raise DispatchError("Команда доступна в текущем ведущем чате поручения.", 403)
            if not parse_task(tasks_dir, task_id):
                raise DispatchError("Карточка отсутствует.")
            try:
                action = store.withdraw_return(
                    run, lambda prior, confirmed: _restore_acceptance(tasks_dir, task_id, prior, confirmed))
            except (OSError, dispatch_git.WorkspaceError) as exc:
                raise DispatchError(f"Не удалось отозвать возврат. {exc}") from exc
        elif own and (saved := store.saved_return(run["id"], request_id, text)):
            action = saved
        elif unassigned or reopening:
            if reopening and run["state"] not in {*FINISHED_STATES, "idle", SUSPENDED}:
                raise DispatchError(f"Ход исполнителя {task_id} ещё не закончен. Повторите возврат, когда он завершится.")
            action = _return_unassigned(tasks_dir, task_id, source, text, request_id, run=run, harness=harness,
                                        executor_harness=executor_harness, no_other_chat=no_other_chat,
                                        from_release=from_release, choice=choice)
        else:
            check_return_lead(run, task_id, source)
            task = parse_task(tasks_dir, task_id)
            if not task or stall_of(task["meta"])["paused"]:
                raise DispatchError("Карточка отсутствует или задача на паузе.")
            if run["session_id"] and (not work or not Path(run["cwd"]).is_dir() or work["cwd"] != run["cwd"]):
                raise DispatchError("Исходная рабочая папка исполнителя недоступна.")
            if work and work["phase"] == "delivered" and run["state"] == "ready":
                _check_delivery(work, "dispatch return")
            action = store.queue_return(
                run, text, request_id, stage, pipeline,
                (executor_harness or run["harness"]) if new_executor else None, choice)
    try:
        process.ensure()
    except OSError:
        pass  # Запрос сохранён и доступен после восстановления диспетчера.
    return {"action": action, **status(tasks_dir, task_id)}


def check_return_lead(run: dict | None, task_id: str, source: str) -> None:
    if run and run["source_session_id"] == source and run["kind"] == "local":
        raise DispatchError(
            "Эту работу чат выполнял сам, без отдельного исполнителя, вернуть её ему нельзя. Доработайте её "
            f"в этом чате: `py tasks/set_status.py dispatch start {task_id} --local` (python3 на macOS/Linux). "
            "Папка и правки останутся прежними.")
    if not run or run["source_session_id"] != source or run["kind"] != "development":
        raise DispatchError("Команда доступна в текущем ведущем чате поручения.", 403)


def wake() -> None:
    """Разбудить диспетчер. Запрос уже сохранён и дождётся его, если запуск не удался."""
    try:
        process.ensure()
    except OSError:
        pass


def lead_command(tasks_dir: Path, task_id: str, source: str, operation: str,
                 text: str, request_id: str, event_id: int | None, choice: Choice = (None, None)) -> dict:
    if not source:
        raise DispatchError("Откройте ведущий чат в папке проекта.", 403)
    if operation == "inbox":
        return {"events": [lead_payload(event) for event in store.read_inbox(tasks_dir, source)]}
    if operation == "seen":
        if not event_id:
            raise DispatchError("Укажите идентификатор события.", 400)
        store.seen_lead_event(tasks_dir, task_id, source, event_id)
        return {"ok": True}
    run = store.find(tasks_dir, task_id)
    check_return_lead(run, task_id, source)
    if text.strip() and (operation == "refresh" or operation == "resume" and not run["session_id"]):
        raise DispatchError(f"Эта команда сейчас не принимает текст. Используйте dispatch message {task_id}.")
    if not run["session_id"]:
        raise DispatchError("Сессия исполнителя ещё не открылась. Проверьте состояние поручения.")
    if not request_id.strip() or (operation in {"recover", "recover-question"} and not text.strip()):
        raise DispatchError("Укажите идентификатор запроса и текст инструкции, замечаний или вопроса.", 400)
    if operation in {"recover", "recover-question"}:
        if not event_id:
            raise DispatchError("Укажите идентификатор остановки.", 400)
        if not ADAPTERS[run["harness"]].trusted(tasks_dir.parent):
            raise DispatchError("Для восстановления среда исполнителя должна доверять папке проекта.", 403)
    task = parse_task(tasks_dir, task_id)
    if not task or stall_of(task["meta"])["paused"]:
        if operation == "resume" and text.strip():
            raise DispatchError("Продолжение недоступно. Для дополнения используйте dispatch message.")
        raise DispatchError("Карточка отсутствует или задача на паузе.")
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    stage = task["meta"].get("status", "")
    if operation == "recover-question" and stage not in {pipeline.action("start"), pipeline.action("pick")}:
        raise DispatchError("Разобрать остановку можно только у поручения на рабочем этапе.")
    with _delivery_lock:
        work = store.workspace(tasks_dir, task_id)
        if not work or not Path(run["cwd"]).is_dir() or work["cwd"] != run["cwd"]:
            raise DispatchError("Исходная рабочая папка исполнителя недоступна.")
        if operation == "recover-question":
            record = store.find(tasks_dir, task_id, with_events=True)
            recovery = next((event for event in record["events"] if event["id"] == event_id
                             and event["kind"].removeprefix(RECOVERY_PREFIX) in RECOVERABLE), None)
            if not recovery:
                raise DispatchError("Остановка отсутствует в этом поручении.")
            prompt = (f"{tasks_dir.parent.name} · {task_id}\n{recovery['text']}\n\n{text.strip()}\n\n"
                      "Ответьте в карточке или в текущем ведущем чате.")
            store.open_question(run["id"], prompt, f"{event_id}:{request_id.strip()}", recovery_id=event_id)
            action = None
        else:
            action = store.queue_lead_action(
                run, operation, text.strip(), f"recovery:{event_id}" if operation == "recover" else request_id.strip(),
                stage, pipeline, event_id, choice,
            )
    try:
        process.ensure()
    except OSError:
        pass  # Запрос сохранён и доступен после восстановления диспетчера.
    result = status(tasks_dir, task_id)
    return {"action": action, **result} if action else result


def _workspace_session(work: dict, run: dict | None) -> str | None:
    if run and run["harness"] in ADAPTERS and run["cwd"] == work["cwd"]:
        return run["session_id"]
    return None


def workspace_status(tasks_dir: Path, task_id: str) -> dict | None:
    work = store.workspace(tasks_dir, task_id)
    if work is None:
        return None
    result = {key: work[key] for key in ("cwd", "branch", "phase", "detail", "integration_commit")}
    place = store.integrations(tasks_dir.resolve()).get(task_id)
    if place:
        result["integration"] = place
    if work["phase"] in {"cleaning", "integrated", "discarded"}:
        run = store.find(tasks_dir, task_id)
        session = _workspace_session(work, run)
        if session:
            result.update(session_id=session, harness=run["harness"])
    return result


def workspace_view(tasks_dir: Path, task_id: str) -> dict | None:
    """Рабочая копия для карточки: вместе с командой, открывающей историю исполнителя."""
    work = workspace_status(tasks_dir, task_id)
    if work and work.get("session_id"):
        work["executor_open"] = chat_command(work["harness"], work["session_id"],
                                             Path(work["cwd"]), tasks_dir.resolve().parent)
    return work


def _dialogue_entry(kind: str, entry: dict) -> dict:
    kind = {"message_reaction": "reaction", "message_answer": "agent", "summary": "agent"}.get(kind, kind)
    return {"kind": kind, "id": entry["id"], "text": entry["text"],
            **{key: entry[key] for key in ("state", "detail", "source", "occurred_at", "resent") if entry.get(key)}}


def dialogue_view(run: dict, events: list[dict], replies: list[dict], messages=(),
                  reply_events: list[dict] | None = None) -> list[dict]:
    reply_events = {event.get("request_id"): event for event in (events if reply_events is None else reply_events)
                    if event["kind"] in REPLY_EVENTS}
    requests = {message["request_id"] for message in messages}
    by_event = {message["event_id"]: {**message, "resent": f"resend-{message['id']}" in requests}
                for message in messages}
    dialogue = []
    for event in events:
        kind = event["kind"]
        event_id = event["id"]
        if kind in {"question", "recovery_question"}:
            # Вопрос о восстановлении задаёт ведущий, остальные — исполнитель.
            author = {"source": "lead"} if kind == "recovery_question" else {}
            dialogue.append(((event_id, 0), _dialogue_entry("question", {**event, **author})))
        elif kind == "summary":
            dialogue.append(((event_id, 0), _dialogue_entry(kind, event)))
        elif kind == "resume_instruction":
            dialogue.append(((event_id, 0), _dialogue_entry("message", {**event, "source": "lead"})))
        elif kind in DIALOGUE_EVENTS:
            entry = by_event.get(event_id) if kind == "message" else event
            if entry:
                dialogue.append(((event_id, 0), _dialogue_entry(kind, {**entry, "occurred_at": event["occurred_at"]})))
    for reply in replies:
        version = reply["question_version"]
        # Ответ без события остаётся без времени: придумывать его нельзя.
        event = reply_events.get(reply["id"], {"id": version, "occurred_at": None})
        entry = _dialogue_entry("reply", {**reply, "occurred_at": event["occurred_at"]})
        dialogue.append(((event["id"], 1), {**entry, "question_version": version}))
    # В старых базах открытый вопрос мог предшествовать журналу.
    version = run["question_version"]
    if run["question"] and not any(entry["kind"] == "question" and entry["id"] == version
                                   for _, entry in dialogue):
        question = {"kind": "question", "id": version, "text": run["question"]}
        dialogue.append(((version or 0, 0), question))
    return [entry for _, entry in sorted(dialogue, key=lambda pair: pair[0])]


def _awaits_questions(run, task: dict | None, pipeline: Pipeline, phase: str | None = None) -> bool:
    """Работа сдана на проверку, и её исполнителю можно задавать вопросы."""
    return bool(task and run["harness"] in ADAPTERS and ADAPTERS[run["harness"]].consultations and run["session_id"]
                and run["kind"] in {"development", "local"} and run["state"] == "ready"
                and task["meta"].get("status") == _review_status(pipeline)
                and not is_terminal(pipeline, task["meta"].get("status", ""))
                and not stall_of(task["meta"])["paused"] and phase in {None, "ready", "delivered"})


def _on_review(run: dict) -> bool:
    """То же для записи Store.ready_runs, карточка читается с диска."""
    tasks_dir = Path(run["tasks_dir"])
    return bool(registry.find_project(tasks_dir)) and _awaits_questions(
        run, parse_task(tasks_dir, run["task_id"]), load_pipeline(config.load_project_config(tasks_dir)), run["phase"])


def _dialogue_controls(run, task: dict | None, pipeline: Pipeline, phase: str | None = None,
                       read_only: dict | None = None) -> dict:
    # Ответ на вопрос сохраняется и во время паузы, исполнитель получит его после.
    answers = bool(task and run["harness"] in ADAPTERS
                   and not is_terminal(pipeline, task["meta"].get("status", "")))
    allowed = answers and run["session_id"] and not stall_of(task["meta"])["paused"] and run["state"] != SUSPENDED
    review = bool(task and task["meta"].get("status") == _review_status(pipeline))
    available_kind = run["kind"] in {"development", "local"}
    reviewing = _awaits_questions(run, task, pipeline, phase)
    checked = read_only["state"] if read_only else None
    consultation = reviewing and checked == "confirmed"
    active = allowed and run["state"] not in FINISHED_STATES
    return {"can_message": bool(consultation or (active and available_kind and not review)),
            "can_reply": bool(answers and run["state"] not in FINISHED_STATES
                              and run["question_id"] and run["question_version"]),
            "consultation": consultation,
            "consultation_notice": (READ_ONLY_NOTICES[checked].format(agent=agent_name(run))
                                    if reviewing and not consultation else None)}


def visible_state(tasks_dir: Path, task_id: str, *, task_status: str | None = None,
                  pipeline: Pipeline | None = None) -> dict | None:
    try:
        record = store.find(tasks_dir.resolve(), task_id, with_events=True)
        run = snapshot(record)
        if not run:
            return None
        run.update(run_commands(record))
        task = parse_task(tasks_dir, task_id)
        pipeline = pipeline or load_pipeline(config.load_project_config(tasks_dir))
        workspace = store.workspace(tasks_dir.resolve(), task_id) if run["state"] == "ready" else None
        controls = _dialogue_controls(record, task, pipeline, workspace["phase"] if workspace else None,
                                      store.read_only(record["harness"]))
        if run["state"] == "ready":
            if task_status is None:
                task_status = task["meta"].get("status", "") if task else ""
            if task_status != _review_status(pipeline):
                if not (record["messages"] or record["previous_dialogue"]):
                    return None
                run["state"] = "closed"
            else:
                # Итог относится к последней сдаче. После возврата новый
                # отчёт может содержать только проверки без отдельного итога.
                deliveries = [event for event in record["events"] if event["kind"] in {"result", "ready"}]
                if len(deliveries) >= 2 and deliveries[-1]["kind"] == "ready" and deliveries[-2]["kind"] == "result":
                    if is_report(deliveries[-1]["text"]):
                        run["report"] = deliveries[-1]["text"]
                    else:
                        run["result"] = deliveries[-2]["text"]
                returned = store.last_return(run["run_id"])
                record["return_state"] = returned and returned["state"]
        active = run["state"] not in FINISHED_STATES
        run["integration"] = store.integrations(tasks_dir.resolve()).get(task_id)
        if record["kind"] != "local":
            run["executor"] = store.executor_label(record)
        if active:
            run["recovery"] = record["recovery"]
        run.update(controls)
        run.update(reply_delivery_view(record))
        if run["state"] != "closed":
            run["display_state"] = display_state(record, run.get("reply_delivery"))
        if run.get("display_state") == "limit":
            run["limit_until"] = dispatch_limits.known_until(record)
        if run.get("display_state") == "running":
            with store.connection() as db:
                run["revision"] = store._return_begun(db, record)
        dispatch_display.show_failure(run, record)
        if run.get("reply_delivery") == "delivered":
            run["reply_interrupted"] = turn_interrupted(record, (record["recovery"] or {}).get("reason"))
        if active or run["state"] == "ready" or record["messages"]:
            browsing = active or run["state"] == "ready"
            events = record["events"] if browsing else [e for e in record["events"] if e["kind"] in DIALOGUE_EVENTS]
            source = run if browsing else {**run, "question": None}
            run["dialogue"] = dialogue_view(source, events, record["replies"] if browsing else [],
                                            record["messages"], record["reply_events"])
        if record["previous_dialogue"]:
            run["previous_dialogue"] = [_dialogue_entry(entry["kind"], entry) for entry in record["previous_dialogue"]]
        return run
    except (OSError, sqlite3.Error):
        return None


def send_reply(tasks_dir: Path, task_id: str, run_id: int | None, session_id: str,
               question_id: str, version: int | None, source: str, request_id: str, text: str, lead: str = "",
               by_lead: bool = False) -> dict:
    if not (run_id and question_id and version):
        raise DispatchError("Укажите поручение и актуальную версию вопроса.", 400)
    if not (request_id.strip() and text.strip()) or source not in {"board", "lead", "telegram"}:
        raise DispatchError("Укажите текст, источник и идентификатор запроса.", 400)
    refusal = None
    task = parse_task(tasks_dir, task_id)
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    if not task or is_terminal(pipeline, task["meta"].get("status", "")):
        refusal = DispatchError("Поручение закрыто.")
    reply = store.accept_reply(tasks_dir, task_id, run_id, session_id, question_id, version,
                               source, request_id, (LEAD_REPLY if by_lead else "") + text.strip(), refusal, lead)
    try:
        process.ensure()
    except OSError:
        # Запись уже принята. Диспетчер доставит её, когда снова запустится.
        pass
    return {"reply": reply}


def send_message(tasks_dir: Path, task_id: str, run_id: int, session_id: str,
                 request_id: str, text: str) -> dict:
    text = text.strip()
    request_id = request_id.strip()
    if not (text and request_id):
        raise DispatchError("Укажите текст сообщения и идентификатор запроса.", 400)
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    message = store.accept_message(tasks_dir.resolve(), task_id, run_id, session_id, request_id, text,
                                   parse_task(tasks_dir, task_id), pipeline)
    try:
        process.ensure()
    except OSError:
        pass  # Сообщение сохранено и доступно после восстановления диспетчера.
    return {"message": _dialogue_entry("message", message)}


def _lead_message_refusal(run, task_id: str, lead: str, task: dict | None,
                          pipeline: Pipeline) -> DispatchError | None:
    """Почему ведущий не может сейчас дополнить поручение."""
    if not run or run["source_session_id"] != lead or run["kind"] == "discard":
        return DispatchError("Сообщение исполнителю отправляет только действующий ведущий поручения.", 403)
    if run["kind"] == "local":
        return DispatchError("Эту работу ведущий чат выполняет сам, отдельного исполнителя у неё нет.")
    stage = task["meta"].get("status", "") if task else ""
    if not task or is_terminal(pipeline, stage):
        return DispatchError("Задача закрыта, сообщение исполнителю отправить нельзя.")
    if stall_of(task["meta"])["paused"] or run["state"] == SUSPENDED:
        return DispatchError("Задача на паузе. Отправьте сообщение после её снятия.")
    review = _review_status(pipeline)
    if stage == review or (review and pipeline.is_forward(review, stage)) or run["state"] in FINISHED_STATES:
        return DispatchError("Исполнитель уже закончил работу. Передайте замечания возвратом: "
                             f'dispatch return {task_id} "замечания" --request-id ID.')
    if not run["session_id"]:
        return DispatchError("Исполнитель ещё не начал работу. Повторите команду, когда он её начнёт.")
    if not _dialogue_controls(run, task, pipeline)["can_message"]:
        return DispatchError("Поручение сейчас не принимает сообщения. Сверьте его состояние.")
    return None


def send_lead_message(tasks_dir: Path, task_id: str, lead: str, request_id: str, text: str) -> dict:
    text, request_id = text.strip(), request_id.strip()
    if not lead:
        raise DispatchError("Откройте ведущий чат в папке проекта.", 403)
    if not (text and request_id):
        raise DispatchError("Укажите текст сообщения и идентификатор запроса.", 400)
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    message = store.accept_lead_message(tasks_dir.resolve(), task_id, lead, request_id, text,
                                        parse_task(tasks_dir, task_id), pipeline)
    wake()
    return {"message": lead_message(message)}


def annotate_board(tasks_dir: Path, board: dict, pipeline: Pipeline) -> None:
    try:
        markers = store.board_markers(tasks_dir.resolve())
        places = store.integrations(tasks_dir.resolve())
    except (OSError, sqlite3.Error):
        return
    if not markers and not places:
        return
    review = _review_status(pipeline)
    for column in board["columns"]:
        for group in column["groups"]:
            for task in group["tasks"]:
                marker = markers.get(task["id"], {})
                state = marker.get("state")
                if marker and not assignment_open(pipeline, column["status"], state):
                    continue
                if state == "running":
                    task["dispatch_running"] = True
                delivery = REPLY_DELIVERY.get(marker["reply_state"]) if marker.get("has_question") else None
                if delivery:
                    task["dispatch_reply_delivery"] = delivery
                    reason = (marker["recovery"] or {}).get("reason")
                    if delivery == "delivered" and turn_interrupted(marker, reason):
                        task["dispatch_reply_interrupted"] = True
                elif marker.get("has_question"):
                    task["dispatch_question"] = True
                if marker.get("recovery") and not task.get("dispatch_question"):
                    task["dispatch_recovery"] = True
                if task["id"] in places:
                    task["dispatch_integration"] = places[task["id"]]["state"]
                if state == "ready" and column["status"] == review:
                    task["dispatch_ready"] = True
                if marker:
                    recovery = marker["recovery"]
                    task["dispatch_marker"] = {
                        "state": state, "display_state": marker["display_state"],
                        "waits": dispatch_limits.waits(marker), "reply_delivery": delivery,
                        "detail": bool(marker["detail"]), "next_probe": marker["next_probe"],
                        "revision": marker.get("revision", False),
                        "recovery": {"owner": recovery["owner"], "reason": recovery["reason"]} if recovery else None,
                    }


def _may_continue(task: dict | None, pipeline: Pipeline) -> bool:
    return bool(task and not stall_of(task["meta"])["paused"] and task["meta"].get("status") in {
        pipeline.action("start"), pipeline.action("pick")})


def _task_for_start(tasks_dir: Path, task_id: str, *, returning: bool = False,
                    pipeline: Pipeline | None = None, queue_db: sqlite3.Connection | None = None) -> dict:
    task = parse_task(tasks_dir, task_id)
    if not task or task["meta"].get("id") != task_id:
        raise DispatchError(f"Задача {task_id} не найдена.", 404)
    pipeline = pipeline or load_pipeline(config.load_project_config(tasks_dir))
    meta = task["meta"]
    allowed = {pipeline.action("pick")}
    if queue_db is None:
        allowed.add(pipeline.action("start"))
    if returning:
        allowed.add(_review_status(pipeline))
    if meta.get("status") not in allowed:
        raise DispatchError("Поручение можно дать задаче из очереди или рабочего статуса.")
    stalled = stall_details(tasks_dir, meta, pipeline)
    for blocker in stalled["blocked_by_tasks"]:
        if blocker["cancelled"]:
            if queue_db is not None:
                raise DispatchError(f"Проверьте задачу {task_id} после отмены {blocker['id']}.")
            continue
        work = (store.workspace(tasks_dir, blocker["id"]) if queue_db is None
                else Store._workspace(queue_db, tasks_dir, blocker["id"]))
        if work and work["phase"] not in {"published", "delivered", "confirmed", "integrated", "cleaning"}:
            raise DispatchError(f"Задача {task_id} ждёт интеграции {blocker['id']}.")
    if stalled["stalled"] and not stalled["stale"]:
        raise DispatchError(f"Задача {task_id} на паузе или ждёт снятия блокировки.")
    return task


def _queue_candidate(db, queue, history) -> tuple[str, str] | None:
    tasks_dir = Path(queue["tasks_dir"])
    cfg = config.load_project_config(tasks_dir)
    pipeline = load_pipeline(cfg)
    allowed = set(json.loads(queue["task_ids"]))
    launched = {run["task_id"] for run in history}
    try:
        board = parse_board(tasks_dir / cfg["board_file"], pipeline)
    except FileNotFoundError:
        return None
    column = next((column for column in board["columns"] if column["status"] == pipeline.action("pick")), None)
    if column is None:
        return None
    for group in column["groups"]:
        for entry in group["tasks"]:
            task_id = entry["id"]
            if task_id in launched or (allowed and task_id not in allowed):
                continue
            try:
                task = _task_for_start(tasks_dir, task_id, pipeline=pipeline, queue_db=db)
            except DispatchError:
                continue
            return task_id, task["meta"].get("title") or entry["title"]
    return None


def queue_command(tasks_dir: Path, source: str, operation: str, *, request_id: str = "",
                  queue_id: int | None = None, mode: str | None = None, all_tasks: bool = False,
                  allowed_task_ids: list[str] | None = None, max_tasks: int | None = None,
                  proposal_id: int | None = None, run_id: int | None = None, turn_id: str = "",
                  text: str = "", context: str = "", constraints: str = "",
                  harness: str = DEFAULT_HARNESS, executor_harness: str = "", lead_answers: bool = False) -> dict:
    if lead_answers and operation != "start":
        raise DispatchError("Ключ --lead-answers нужен при запуске. В идущем проходе выполните dispatch queue lead-answers.", 400)
    if executor_harness and operation != "start":
        raise DispatchError("Среду исполнителя выбирают при запуске. Завершите проход и начните новый.", 400)
    if harness not in LEAD_HARNESSES:
        raise DispatchError(f"Ведущий чат в {HARNESS_NAMES[harness]} пока недоступен. Откройте Codex или Claude Code.", 403)
    if not source.strip():
        raise DispatchError("Откройте ведущий чат в папке проекта.", 403)
    if operation != "status" and not request_id.strip():
        raise DispatchError("Укажите идентификатор запроса.", 400)
    if operation == "start":
        ids = sorted(set(allowed_task_ids or ()))
        if all_tasks == bool(ids) or any(not TASK_ID.fullmatch(task_id) for task_id in ids):
            raise DispatchError("Разрешите всю To Do или явно укажите допустимые номера задач.", 400)
        if not mode or not text.strip() or (mode == "once" and max_tasks not in {None, 1}):
            raise DispatchError("Укажите режим и текст поручения. Для одной задачи предел равен одному.", 400)
        attach_lead(harness, source, tasks_dir)
        queue = store.start_queue(tasks_dir, source, request_id, mode, ids, 1 if mode == "once" else max_tasks,
                                  text, context, constraints, harness, executor_harness, lead_answers)
    else:
        if operation != "status" and queue_id is None:
            raise DispatchError("Укажите номер прохода из его текущего состояния.", 400)
        queue = store.queue_control(tasks_dir, source, operation, queue_id, request_id, proposal_id, run_id, turn_id)
    if operation != "status":
        try:
            process.ensure()
        except OSError as exc:
            raise DispatchError("Запрос сохранён. Локальный диспетчер недоступен.", 503) from exc
    return {"queue": queue}


def submit(tasks_dir: Path, task_id: str, source: str, text: str, *, local: bool = False,
           harness: str = DEFAULT_HARNESS, executor_harness: str = "",
           context: str = "", constraints: str = "", allowed_task_id: str = "", choice: Choice = (None, None)) -> dict:
    if allowed_task_id and task_id != allowed_task_id:
        raise DispatchError(f"Поручение выходит за границы работы. Согласована задача {allowed_task_id}.")
    if executor_harness and local:
        raise DispatchError("Среду исполнителя выбирают для отдельной сессии. Уберите --local или --executor.", 400)
    if any(choice) and local:
        raise DispatchError("Модель и уровень выбирают для отдельной сессии. В своём чате их меняет человек. "
                            "Уберите --local или --model и --effort.", 400)
    if executor_harness and executor_harness not in ADAPTERS:
        raise DispatchError(f"Исполнитель {HARNESS_NAMES[executor_harness]} пока недоступен.", 403)
    if (not enabled(tasks_dir) and not store.is_assigned(tasks_dir, task_id)
            and store.workspace(tasks_dir, task_id) is None):
        return {"route": "local"}  # Чужое поручение обычной работе в чате не мешает.
    run = store.active_in(tasks_dir, task_id)
    if run and executor_harness and run["harness"] != executor_harness:
        raise DispatchError(f"Задача уже поручена исполнителю {agent_name(run)}. Среда действующего поручения не меняется.")
    if run and dispatch_choice.merged(run["harness"], run, *choice) != (run["model"], run["effort"]):
        raise DispatchError("Задача уже поручена, и модель действующего поручения этой командой не меняется. Назовите "
                            "её при возврате или при продолжении остановленной работы.")
    work = store.workspace(tasks_dir, task_id)
    if run is None:
        if store.path.is_file():
            with store.connection() as db:
                if store._holding_queue(db, tasks_dir):
                    raise DispatchError("Завершите или используйте текущий проход по очереди проекта.")
        if work is None and not enabled(tasks_dir):
            return {"route": "local"}
        _check_waiting_returns(tasks_dir, task_id)
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        task = _task_for_start(tasks_dir, task_id, returning=local and work is not None, pipeline=pipeline)
        # Задача в работе без выделенной копии ведётся в основной папке.
        if work is None and task["meta"].get("status") == pipeline.action("start"):
            return {"route": "local"}
        if not source or harness not in LEAD_HARNESSES or not ADAPTERS[harness].trusted(tasks_dir.parent):
            raise DispatchError("Для поручения откройте Codex или Claude Code в доверенной папке проекта.")
        attach_lead(harness, source, tasks_dir)
        updated = []
        try:
            store.prepare_workspace(tasks_dir, task_id)
            work = store.workspace(tasks_dir, task_id)
            # У --local нет фонового запуска, который мог бы остановить выдачу.
            if local:
                updated = dispatch_git.check_instructions(
                    tasks_dir, Path(work["cwd"]), harness, work=work,
                    transfer=work["phase"] in UPDATABLE_WORKSPACES and store.workspace_used(work))
            run = store.enqueue(tasks_dir, task_id, source, text, context, constraints, work, local=local,
                                lead_harness=harness, harness=executor_harness, choice=choice)
        except (OSError, ValueError, dispatch_git.WorkspaceError) as exc:
            raise DispatchError(f"Не удалось выделить рабочую папку. {exc}") from exc
        if updated:
            store.record_environment(run, updated)
    if source and run["session_id"] == source:
        if work is not None:
            try:
                process.ensure()
            except OSError as exc:
                raise DispatchError("Рабочая папка сохранена. Диспетчер недоступен.", 503) from exc
            note = store.environment_note(run["id"], run["turn_id"]).strip()
            return {"route": "local", "cwd": work["cwd"], "branch": work["branch"],
                    **({"guidance": note} if note else {})}
        return {"route": "local"}  # Поручение, выданное до появления рабочих копий.
    if run["queue_id"] is not None and run["source_session_id"] != source:
        raise DispatchError("Задача уже выдана ведущему чату прохода по очереди.")
    try:
        process.ensure()
    except OSError as exc:
        raise DispatchError("Поручение сохранено. Диспетчер недоступен, проверьте карточку.", 503) from exc
    return {"route": "dispatcher", "dispatch": snapshot(run)}


def check_executor(run: dict | None, harness: str, session: str, operation: str) -> None:
    """Исполнитель с явным адресом работает только со своим поручением."""
    if operation == "status":
        return
    if (operation not in EXECUTOR_OPERATIONS or not run
            or (run["harness"], run["session_id"]) != (harness, session)):
        raise DispatchError("Исполнителю доступны только команды выданного ему поручения.", 403)


def check_lead(run: dict | None, harness: str, source: str) -> None:
    """Приёмку записывает только действующий ведущий, в какой бы среде он ни был."""
    if not run or not run["source_session_id"]:
        return  # У поручений первых версий адрес ведущего не сохранён.
    lead = run["source_session_id"]
    if (run["lead_harness"], lead) == (harness, source):
        return
    name = store.participant_name(lead)
    chat = f"{HARNESS_NAMES.get(run['lead_harness'], run['lead_harness'])} " + (f"«{name}» ({lead})" if name else lead)
    raise DispatchError(
        f"Проверку подтверждает действующий ведущий, чат {chat}. Чтобы принять работу в другом чате, "
        "сначала передайте ему управление. Выполните в нём `py tasks/set_status.py dispatch transfer` "
        "или откройте «Диспетчер → По ведущим → Сменить ведущего».", 403)


def check_former_lead(run: dict | None, source: str) -> None:
    # Очистку после приёмки может завершить любой чат, кроме передавшего управление:
    # принятое поручение уже не передать, и без ведущего папка осталась бы навсегда.
    if not run or run["source_session_id"] == source:
        return
    with store.connection() as db:
        rows = db.execute("SELECT items FROM dispatch_transfers WHERE tasks_dir = ?", (run["tasks_dir"],))
        ids = {run["id"], *(item["id"] for item in Store._predecessors(db, run))}
        if any(item["source"] == source and any(r["id"] in ids for r in item["runs"])
               for row in rows for item in json.loads(row["items"])):
            raise DispatchError("Управление передано другому ведущему.", 403)


def accept_workspace(tasks_dir: Path, task_id: str) -> dict:
    work = store.workspace(tasks_dir, task_id)
    if work is None:
        raise DispatchError("У задачи нет изолированной рабочей папки.", 404)
    if work["phase"] == "integrated" and work["detail"]:
        _ensure_integration_worker()
        store.change_workspace(work, phase="cleaning", detail=None)
        return {"workspace": workspace_status(tasks_dir, task_id)}
    if work["phase"] in {"accepted", "applying", "conflict", "resolving", "cleaning", "integrated"}:
        return {"workspace": workspace_status(tasks_dir, task_id)}
    task = parse_task(tasks_dir, task_id)
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    run = store.find(tasks_dir, task_id)
    if (not task or task["meta"].get("status") != _review_status(pipeline)
            or stall_of(task["meta"])["paused"] or not run or not work["review_tree"]):
        raise DispatchError("Принимать можно проверенный снимок задачи на этапе проверки.")
    if work["phase"] == "conflict_blocked" and run["state"] in FINISHED_STATES:
        next_phase = "conflict"
    elif work["phase"] in {"ready", "blocked"} and run["state"] == "ready":
        next_phase = "applying" if work["phase"] == "blocked" and work["integration_commit"] else "accepted"
    else:
        raise DispatchError("Задача ещё не готова к приёмке.")
    if next_phase == "applying":
        try:
            if dispatch_git.head(tasks_dir.parent, work["target"]) != work["merge_tip"]:
                next_phase = "accepted"
        except dispatch_git.WorkspaceError as exc:
            raise DispatchError(str(exc)) from exc
    _ensure_integration_worker()
    store.change_workspace(work, phase=next_phase, detail=None, ending_review=run["id"])
    return {"workspace": workspace_status(tasks_dir, task_id)}


def _ensure_integration_worker() -> None:
    try:
        process.ensure()
    except OSError as exc:
        raise DispatchError("Диспетчер недоступен. Повторите действие.", 503) from exc


def check_handoff(tasks_dir: Path, task_id: str, target: str, pipeline: Pipeline | None = None) -> None:
    pipeline = pipeline or load_pipeline(config.load_project_config(tasks_dir))
    review = _review_status(pipeline)
    if not review:
        return
    task = parse_task(tasks_dir, task_id)
    if not task:
        return
    stage = task["meta"].get("status", "")
    if stage == review and target != review:
        store.require_idle_consultation(tasks_dir, task_id)
    if target != review and (target not in pipeline.forward(review) or pipeline.is_offramp(target)):
        return
    work = store.workspace(tasks_dir, task_id)
    if not work:
        return
    if target == review and stage != review and work["phase"] not in {"delivered", "confirmed", "cleaning", "integrated"}:
        raise DispatchError("Сначала внесите правки в интеграционную ветку и подготовьте рабочую версию.")
    if stage == review and target != review and work["phase"] == "delivered":
        raise DispatchError("Проверку рабочей версии подтвердите в чате.")


def _prepare_delivery(work: dict, run: dict) -> None:
    phase = work["phase"]
    tasks_dir = Path(work["tasks_dir"])
    tip = dispatch_git.head(tasks_dir.parent, work["target"])
    if phase == "delivery_opening":
        dispatch_git.open_conflict(work)
        store.change_workspace(work, phase="delivery_conflict",
                               detail="Исполнитель разбирает конфликт в рабочей папке.")
        return
    if phase == "delivery_staging":
        tree = dispatch_git.stage_delivery(work)
        store.change_workspace(work, phase="prepared", base=work["merge_tip"], review_tree=tree, detail=None)
        _prepare_on_new_tip(work, run, tip)
        return
    if phase == "delivery_conflict":
        tree = dispatch_git.finish_conflict(work)
        merged_from = work["merge_tip"]
        cwd = Path(work["cwd"])
        target_tree = dispatch_git.value(cwd, "rev-parse", merged_from + "^{tree}")
        candidate = (merged_from if tree == target_tree else
                     dispatch_git.commit(cwd, tree, merged_from, f"{work['task_id']}: правки к проверке"))
        store.change_workspace(work, phase="prepared", base=merged_from, review_tree=tree,
                               integration_commit=candidate, detail=None)
        _prepare_on_new_tip(work, run, tip)
        return
    if phase == "published":
        work = {**work, "base": work["integration_commit"]}
    elif phase == "publishing":
        already_applied = dispatch_git.git(
            tasks_dir.parent, "merge-base", "--is-ancestor", work["integration_commit"], work["target"], check=False)
        if already_applied.returncode == 0:
            _record_delivery(work)
            return
    elif phase not in {"working", "ready", "blocked", "prepared"}:
        raise DispatchError("Рабочая копия уже передана на проверку.")

    tree = dispatch_git.snapshot(work)
    if phase == "prepared" and work["review_tree"] == tree and work["merge_tip"] == tip:
        return
    store.update(run["id"], checks=None)
    tip, source, merged = dispatch_git.prepare({**work, "review_tree": tree})
    if merged is None:
        store.change_workspace(work, phase="delivery_opening", review_tree=tree, merge_tip=tip,
                               source_commit=source, integration_commit=None, detail=None)
    else:
        cwd = Path(work["cwd"])
        target_tree = dispatch_git.value(cwd, "rev-parse", tip + "^{tree}")
        candidate = (tip if merged == target_tree else
                     dispatch_git.commit(cwd, merged, tip, f"{work['task_id']}: правки к проверке"))
        store.change_workspace(work, phase="delivery_staging", review_tree=tree, merge_tip=tip,
                               source_commit=source, integration_commit=candidate, detail=None)
    pending = store.workspace(tasks_dir, work["task_id"])
    _prepare_delivery(pending, run)


def _prepare_on_new_tip(work: dict, run: dict, tip: str) -> None:
    """Пока исполнитель стоял, место было у других: объединить правки с их результатом."""
    if work["merge_tip"] != tip:
        _prepare_delivery(store.workspace(Path(work["tasks_dir"]), work["task_id"]), run)


def _wait_guidance(place: dict | None) -> str:
    holder = f"Сейчас идёт интеграция {place['holder']}. " if place and place["holder"] else ""
    position = f"Место в очереди: {place['position']}. " if place else ""
    return (f"Задача ждёт интеграции. {holder}{position}Рабочая папка и ветка не изменились. "
            "Закончите ход без сдачи и смены статуса. Taskmark продолжит эту сессию, когда подойдёт очередь.")


def _record_delivery(work: dict) -> None:
    record = dict(work)
    if work["integration_commit"] == work["merge_tip"]:
        record["integration_commit"] = None
    _record_integration(record)
    store.change_workspace(work, phase="published", detail=None)


def _require_place(work: dict, run: dict) -> None:
    if not store.holds_integration(work, run):
        raise DispatchError("Место в очереди на интеграцию освобождено. "
                            "Повторите dispatch prepare и проверки объединённого результата.")


def _publish_delivery(work: dict, run: dict) -> None:
    if work["phase"] == "published":
        return
    if work["phase"] not in {"prepared", "publishing"} or not run["checks"]:
        if work["phase"] in {"prepared", "publishing"}:
            _require_place(work, run)
        raise DispatchError("Сначала подготовьте и проверьте объединённый результат.")
    _require_place(work, run)
    if dispatch_git.snapshot(work) != work["review_tree"]:
        raise DispatchError("Правки изменились после подготовки. Повторите подготовку и проверки.")
    if work["phase"] == "prepared":
        store.change_workspace(work, phase="publishing", detail=None)
        work = {**work, "phase": "publishing"}
    dispatch_git.apply(work)
    _record_delivery(work)


def _check_delivery(work: dict, command: str) -> None:
    try:
        dispatch_git.delivery_tip(work, "повторите " + command)
    except dispatch_git.WorkspaceError as exc:
        raise DispatchError(str(exc)) from exc


def _set_delivery_ready(work: dict, run: dict, text: str) -> None:
    if work["phase"] == "delivered":
        return
    if work["phase"] != "published" or not text or not run["checks"]:
        raise DispatchError("Укажите, где и как проверить подготовленную рабочую версию.")
    _require_place(work, run)
    root = Path(work["tasks_dir"]).parent
    dispatch_git.delivery_tip(work, "повторите dispatch delivered")
    if (dispatch_git.registered_worktrees(root).get(work["target"]) == root
            and dispatch_git.value(root, "status", "--porcelain", "--untracked-files=no")):
        raise DispatchError("В интеграционной рабочей папке изменились отслеживаемые файлы.")
    store.update(run["id"], checks=f"{run['checks']}\n{text}")
    store.change_workspace(work, phase="delivered", detail=text)
    store.finish_integration(run)


def delivery_command(tasks_dir: Path, task_id: str, source: str, operation: str, text: str,
                     harness: str = DEFAULT_HARNESS, by_lead: bool = False) -> dict:
    with _delivery_lock:
        work = store.workspace(tasks_dir, task_id)
        task = parse_task(tasks_dir, task_id)
        if not work or not task:
            raise DispatchError("У задачи нет изолированной рабочей папки.", 404)
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        review = _review_status(pipeline)
        stage = task["meta"].get("status", "")
        run = store.find(tasks_dir, task_id)
        if operation in {"confirm", "cleanup"}:
            if not source:
                raise DispatchError("Укажите сессию, в которой человек подтвердил проверку.", 403)
            if operation == "confirm":
                check_lead(run, harness, source)
                returned = store.last_return(run["id"]) if run else None
                if returned and returned["state"] in {"queued", "verifying"}:
                    raise DispatchError(f"{task_id} ждёт доработки по замечаниям. Чтобы принять её, сначала отзовите "
                                        f"возврат: `py tasks/set_status.py dispatch withdraw {task_id} --request-id ID`.")
                if work["phase"] == "confirmed":
                    return status(tasks_dir, task_id)
                if work["phase"] != "delivered" or stage != review or not text:
                    raise DispatchError("Подтверждается готовая рабочая версия на этапе проверки.")
                _check_delivery(work, "dispatch confirm")
                decision = " ".join(text.split())
                notes = section_body(task["body"], NOTES_SECTION) or section_body(task["body"], LEGACY_NOTES_SECTION) or ""
                def record_decision() -> None:
                    if not any(line.endswith((" · " + decision, " — " + decision)) for line in notes.splitlines()):
                        author = "ведущий" if by_lead else "человек"
                        append_note(Path(tasks_dir) / task["file"], decision, f"{author} ({HARNESS_NAMES[harness]})")

                store.change_workspace(work, phase="confirmed", record_acceptance=True, accepted_in=harness, by_lead=by_lead,
                                       ending_review=run["id"] if run else None, review_note=record_decision)
                return status(tasks_dir, task_id)
            check_former_lead(run, source)
            if store.retry_retired(tasks_dir, task_id):
                _ensure_integration_worker()
                if work["phase"] not in ACCEPTED_PHASES:
                    return status(tasks_dir, task_id)
            if work["phase"] in {"confirmed", "integrated"} and review and stage in pipeline.forward(review):
                _ensure_integration_worker()
                store.change_workspace(work, phase="cleaning", detail=None)
            elif work["phase"] != "cleaning":
                raise DispatchError("Очистка доступна после подтверждения проверки и перехода к следующему этапу.")
            return status(tasks_dir, task_id)
        if not run or not source or run["session_id"] != source or run["state"] in FINISHED_STATES:
            raise DispatchError("Команда доступна в сессии исполнителя.", 403)
        if stage != pipeline.action("start") or stall_of(task["meta"])["paused"] or run["question_id"]:
            raise DispatchError("Сдачу выполняет исполнитель из рабочего этапа без открытых вопросов.")
        try:
            if operation == "prepare":
                if work["phase"] not in (DELIVERY_PHASES | STARTABLE_WORKSPACES) - {"delivered", "confirmed"}:
                    raise DispatchError("Рабочая копия уже передана на проверку.")
                if not store.join_integration(work, run):
                    place = store.integrations(tasks_dir).get(task_id)
                    return {"guidance": _wait_guidance(place), **status(tasks_dir, task_id)}
                _prepare_delivery(work, store.find(tasks_dir, task_id))
            elif operation == "integrate":
                _publish_delivery(work, run)
            else:
                _set_delivery_ready(work, run, text)
        except (OSError, dispatch_git.WorkspaceError) as exc:
            current = store.workspace(tasks_dir, task_id)
            store.change_workspace(current, detail=str(exc))
            raise DispatchError(str(exc)) from exc
        return status(tasks_dir, task_id)


def agent_update(tasks_dir: Path, task_id: str, source: str, operation: str,
                 text: str = "", question_id: str = "", question_version: int | None = None,
                 request_id: str = "") -> dict:
    run = store.find(tasks_dir, task_id)
    if not source or not run or run["session_id"] != source or run["state"] in FINISHED_STATES:
        raise DispatchError("Команда доступна в сессии, которой поручена эта задача.", 403)
    if not text.strip():
        raise DispatchError("Укажите текст вопроса, решения или проверок.", 400)
    if run["kind"] == "discard" and operation != "cleanup_report":
        raise DispatchError("Исполнитель разбирает только остатки отменённого поручения.")
    question_markdown = None
    if operation == "question":
        question = text.strip()
        if store.open_question(run["id"], question, request_id):
            question_markdown = question
            project = registry.find_project(tasks_dir)
            model, effort = store.participant_model(source)
            notices.emit("agent", f"{task_id} · Исполнитель ждёт ответа",
                         project=project["name"] if project else "", task=task_id,
                         agent=ADAPTERS[run["harness"]].label(model, effort))
    elif operation == "resolve":
        task = parse_task(tasks_dir, task_id)
        body = task["body"] if task else ""
        notes = section_body(body, NOTES_SECTION) or section_body(body, LEGACY_NOTES_SECTION) or ""
        decision = " ".join(text.split())
        if not any(line.split(" · ", 2)[-1] == decision for line in notes.splitlines()):
            raise DispatchError("Сначала запишите принятое решение в комментарий задачи.")
        store.resolve(run["id"], question_id, question_version, decision)
    elif operation == "summary":
        store.record_summary(run["id"], request_id, text.strip())
    elif operation == "result":
        store.record_result(run["id"], text.strip())
    elif operation == "blocked":
        if not request_id:
            raise DispatchError("Укажите идентификатор сообщения о блокировке.", 400)
        store.record_blocked(run["id"], text.strip(), request_id, origin="executor")
    elif operation == "checked":
        work = store.workspace(tasks_dir, task_id)
        if work is not None and run["kind"] != "conflict":
            try:
                tree = dispatch_git.snapshot(work)
            except dispatch_git.WorkspaceError as exc:
                raise DispatchError(str(exc)) from exc
            if work["phase"] in DELIVERY_PHASES:
                if work["phase"] not in {"prepared", "publishing", "published"} or tree != work["review_tree"]:
                    raise DispatchError("Сначала подготовьте актуальную рабочую версию.")
                if not store.holds_integration(work, {**run, "checks": None}):
                    raise DispatchError("Место в очереди на интеграцию освобождено. Повторите dispatch prepare, "
                                        "затем проверки объединённого результата.")
            else:
                store.change_workspace(work, review_tree=tree)
        if not store.update(run["id"], checks=text.strip(), checked=True):
            raise DispatchError("Поручение уже завершено.")
    elif operation in {"reconciled", "recheck"}:
        if run["kind"] != "conflict" or run["question_id"]:
            raise DispatchError("Завершить можно разбор конфликта без открытых вопросов.")
        if not store.update(run["id"], checks=text.strip(), resolution=operation):
            raise DispatchError("Поручение уже завершено.")
    elif operation == "cleanup_report":
        if run["kind"] != "discard" or not store.update(run["id"], checks=text.strip()):
            raise DispatchError("Команда доступна действующему исполнителю очистки.")
    result = {"dispatch": snapshot(store.find(tasks_dir, task_id))}
    if operation == "question":
        result["question_markdown"] = question_markdown
    return result


def _decision_note(task_id: str) -> str:
    return (f'запиши в карточку само решение, а не копию сообщения: `py tasks/set_status.py {task_id} '
            '--note "решение" --from-user --agent "твоя модель"`. Бери только то, что относится к задаче, '
            "и ничего не добавляй от имени пользователя. На ответ «да» назови, что именно согласовано. "
            "Этой записи достаточно, второй раз о согласии не пиши")


def _lead_decision_note(task_id: str) -> str:
    return ("Это решение ведущего, а не слова пользователя. Оно действует как ответ на вопрос и как согласование. "
            f'Запиши решение и его основание в карточку: `py tasks/set_status.py {task_id} '
            '--note "решение. Основание: где это сказано" --from-lead --agent "твоя модель"`. '
            "Затем закрой вопрос той же строкой через dispatch resolve")


CHOICE_RETURN = "Чтобы продолжить, попросите ведущего вернуть задачу с другой моделью или уровнем."


def _choice(run: dict) -> Choice:
    return run["model"], run["effort"]


def _not_started(reason: str, returned: bool | str) -> str:
    step = "продолжить работу" if returned else "выдать поручение снова"
    return f"{reason} Работа не начата. Попросите ведущего {step} с другой моделью или уровнем."


def _shared_folders(run: dict) -> tuple[Path, ...]:
    return dispatch_git.shared_folders(Path(run["cwd"]), Path(run["tasks_dir"]))


def _question_instructions(task_id: str) -> str:
    return (
        f"Новый вопрос или уточнение сохрани через `py tasks/set_status.py dispatch question {task_id} "
        '"текст" --request-id ID` с новым ID. Для многострочного текста используй --text-file. '
        "В Windows PowerShell запиши файл инструментом правки или Set-Content -Encoding utf8: "
        "конвейер в программу заменит русские буквы на «?». "
        "Одной обычной репликой выведи только Markdown из ответа команды дословно "
        "(в JSON это поле question_markdown). При повторе с тем же ID новой реплики нет. "
        f"При восстановлении сверь вопрос и доставку ответа через `dispatch status {task_id}`. "
        "Если вопрос открыт и ответа нет, дай одну короткую строку со ссылкой на карточку. "
        "Если ответ доставлен, продолжай с ним. "
    )


def _prompt(run: dict) -> str:
    task_id = run["task_id"]
    command = f"tasks/set_status.py dispatch"
    if run["kind"] == "discard":
        return (
            f"Задача {task_id} отменена. Диспетчер поручил тебе только безопасную уборку "
            f"выделенной папки {run['cwd']}. Причина задержки: {run['request']}\n\n"
            "Проверь оставшиеся изменения. Сохрани нужные правки в обычной локальной ветке "
            "или теге, нужные локальные файлы — вне временной папки. Сохрани чужие "
            "правки и общую папку tasks/. Убери только свои заведомо временные файлы. "
            "Сохрани конечный статус карточки и основное рабочее дерево. "
            "Временную ветку и рабочую папку удалит Taskmark после окончания хода. "
            f"Запиши результат или причину задержки через `py {command} cleanup_report {task_id} \"итог\"`. "
            "На macOS/Linux используй python3, на Windows при отсутствии py используй python. "
            "Если безопасное сохранение невозможно, оставь файлы и запиши причину. "
            "После записи результата остановись."
        )
    if run["kind"] == "conflict":
        return (
            f"Пользователь принял результат {task_id}. Taskmark поручил тебе разобрать конфликт "
            f"интеграции в рабочей папке {run['cwd']}. Прочитай карточку в общей папке задач, "
            "сохрани принятое поведение и изменения интеграционной ветки. "
            "Разреши конфликт только здесь и запусти проверки. "
            "Индекс, слияние и коммит обработает Taskmark. "
            f"{_question_instructions(task_id)}"
            f"После ответа {_decision_note(task_id)}. Затем закрой вопрос через "
            f'`py {command} resolve {task_id} "та же строка"` с текущими ID и версией. '
            f"Если принятое поведение сохранилось, выполни `py {command} reconciled {task_id} "
            f'"проверки"`. Если поведение изменилось, выполни `py {command} recheck {task_id} '
            '"проверки"` для повторной приёмки. Не меняй статус карточки и основное рабочее дерево. '
            "На macOS/Linux используй python3, на Windows при отсутствии py используй python."
            f"\n\nПоручение пользователя: {run['request']}\n"
            f"Договорённости: {run['context']}\nГраницы работы: {run['constraints']}"
        )
    instructions = (
        f"Пользователь поручил тебе выполнить ровно {task_id} в этом проекте. "
        "Прочитай проектные инструкции и веди задачу обычными скиллами до передачи человеку. "
        "Ты уже исполнитель поручения. Сохраняй работу в этой сессии, не передавай её диспетчеру заново. "
        f"{_question_instructions(task_id)}"
        "Решения в границах поручения принимай самостоятельно и значимое записывай в карточку. "
        f'Записывай через `py tasks/set_status.py {task_id} --note "суть" --agent "твоя модель"` завершение '
        "каждой самостоятельной части и начало долгой проверки: что запущено и сколько примерно займёт. "
        f"Если работа встала, сохрани причину для ведущего через `py {command} blocked {task_id} "
        '"причина" --request-id ID`. '
        f"Когда пользователь действительно принял решение, {_decision_note(task_id)}. "
        f"Затем вызови `py {command} resolve {task_id} \"та же строка\" --question-id ID --question-version ВЕРСИЯ`, "
        "взяв question_id и question_version из текущего состояния. "
        "Если после лимита вопрос там уже снят, возьми их из самого ответа. "
        f"После успешных проверок перед сдачей запиши их результат через `py {command} checked {task_id} \"проверки\"`. "
        f"Перед сменой статуса на Testing запиши короткий итог для ведущего через "
        f"`py {command} result {task_id} \"что сделано и что осталось проверить\"`. "
        "В result используй --text-file с Markdown. Начни с отдельной строки «## Что изменилось», "
        "далее при наличии «## Ограничения», «## Не проверено», обязательно «## Автопроверки» "
        "(следующая строка начинается с «прошли», «упали», «не запускались» или «исход неизвестен»). "
        "Шаги с ожидаемыми результатами и ссылками передай один раз в delivered, "
        "без рабочей копии — в result под «## Как проверить». "
        "Технические подробности оставь в checked. "
        "На macOS/Linux используй python3, на Windows при отсутствии py используй python. "
        "Приёмку выполняет человек. После сдачи остановись.\n\n"
        f"Поручение пользователя: {run['request']}"
    )
    if run["constraints"]:
        instructions += f"\n\nГраницы работы: {run['constraints']}"
    if run["context"]:
        instructions += f"\n\nДоговорённости и ссылки по задаче: {run['context']}"
    if Path(run["cwd"]) != Path(run["tasks_dir"]).parent:
        instructions += (
            f"\n\nПравь код в выделенной папке {run['cwd']}, оставайся в выделенной ветке. "
            f"Папка tasks/ общая: {run['tasks_dir']}. "
            "Если скиллы развёрнуты в основной папке проекта, читай их оттуда. "
            f"До передачи в Testing выполни `py {command} prepare {task_id}`, "
            "разбери технические конфликты в рабочей папке и повтори подготовку. "
            f"Проверь объединённый результат, зафиксируй проверки через `dispatch checked`, "
            f"затем выполни `py {command} integrate {task_id}`. "
            "Подготовь рабочую версию по правилам проекта и проверь её. "
            f"Зафиксируй место и способ проверки через `py {command} delivered {task_id} \"где и как проверить\"`. "
            "Только после этого переводи задачу на проверку через handoff-task."
        )
    return instructions


def _record_integration(work: dict, *, legacy_acceptance: bool = False) -> None:
    tasks_dir = Path(work["tasks_dir"])
    root = tasks_dir.parent
    path = find_task_file(tasks_dir, work["task_id"])
    if path is None:
        raise DispatchError("Интеграция выполнена. Для записи коммита восстановите карточку задачи.")
    if work["integration_commit"]:
        content = path.read_text(encoding="utf-8")
        heading = "## История коммитов"
        history = section_body(content, heading)
        if history is None:
            content = content.rstrip() + f"\n\n{heading}\n"
            history = ""
        short = dispatch_git.value(root, "rev-parse", "--short=7", work["integration_commit"])
        message = dispatch_git.value(root, "log", "-1", "--format=%s", work["integration_commit"])
        line = f"- `{short}` {message}"
        entries = history.splitlines()
        if line not in entries:
            new_text = replace_section(content, heading, "\n".join([*entries, line]))
            path.write_text(new_text, encoding="utf-8", newline="")
    if legacy_acceptance:
        cfg = config.load_project_config(tasks_dir)
        confirm_requirements(tasks_dir, work["task_id"], ["verified"], cfg=cfg)


def _is_offramp(work: dict) -> bool:
    tasks_dir = Path(work["tasks_dir"])
    task = parse_task(tasks_dir, work["task_id"])
    if not task:
        return False
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    return pipeline.is_offramp(task["meta"].get("status", ""))


def _environment_note(texts: list[str]) -> str:
    if not texts:
        return ""
    return ("\n\n" + "\n".join(texts) + "\nПеречитай эти файлы целиком с диска до продолжения: прежние версии устарели. "
            "Это не правка задачи. Не отменяй и не коммить её, при сдаче Taskmark учтёт это сам.")


def _reply_text(reply: dict) -> str:
    # Среда может не вернуть ID сообщения после потери подтверждения,
    # поэтому попытка названа и в самом тексте.
    return (
        f"Адресный ответ Taskmark на вопрос {reply['question_id']}, версия {reply['question_version']} "
        f"(попытка {reply['id']}).\n\n"
        f"{reply['text']}"
    )


class Worker:
    def __init__(self, state: Store, agents: dict[str, CodexAgent],
                 on_change: Callable[[], None] | None = None):
        self.store = state
        self.agents = agents
        self.on_change = on_change
        self.discard_retry: dict[tuple[str, str], float] = {}
        self.missing: dict[str, float] = {}  # С какого времени отправленное сообщение не находится в истории.
        self.read_only_seen: tuple = ()
        self.read_only_due = 0.0
        self.unknown_due: dict[int, float] = {}

    def _agent(self, run: dict) -> CodexAgent:
        return self.agents[run["harness"]]

    def tick(self) -> None:
        for work in self.store.pending_workspaces():
            if work["phase"] != "cleaning" and self.store.integration_busy(work):
                continue  # Принятый снимок внесём, когда исполнитель закончит сдачу.
            if work["retired"] or not _is_offramp(work):
                self._integrate(work)
        for run in [*self.store.waiting_limit(), *self.store.waiting_network()]:
            self._follow_card(run)
        self._advance_returns()
        for run in self.store.active(due_only=True):
            if run["harness"] not in self.agents:
                continue  # Поручение создала более новая версия Taskmark.
            if run["state"] == SUSPENDED:
                self._follow_card(run)
                continue
            if run["state"] == RETURNING:
                continue
            if (run["state"] == "idle" and run["recovery_kind"] == "recovery_limit"
                    and run["next_probe"] and run["next_probe"] <= time() and run["limit_scope"]
                    and not self.store.active_lead_action(run["id"])):
                if self._check_limit(run) and self.on_change:
                    self.on_change()
            elif run["state"] == "queued":
                self._start(run)
            else:
                self._observe(run)
        if self.store.advance_integrations() and self.on_change:
            self.on_change()
        self._check_read_only()
        for session in self.store.review_message_sessions():
            if session["harness"] not in self.agents:
                continue
            if session["only_unknown"]:
                # Осталось ждать, не найдётся ли сообщение позже. Читать историю каждый раз незачем.
                if monotonic() < self.unknown_due.get(session["id"], 0):
                    continue
                self.unknown_due[session["id"]] = monotonic() + MESSAGE_GRACE
            self._observe_review_messages(session)
        # Ход мог закончиться на этом опросе. Возвраты занимают проект раньше очереди.
        self._advance_returns()
        for queue_id in self.store.active_queues():
            try:
                self.store.advance_queue(queue_id)
            except (OSError, UnicodeError):
                # Файлы очереди могли меняться. Другие проекты продолжат работу.
                continue
        if self.store.complete_queues() and self.on_change:
            self.on_change()
        self._deliver_lead_events()
        for work in self.store.idle_workspaces():
            if _is_offramp(work) and registry.find_project(Path(work["tasks_dir"])):
                self._discard_cancelled(work)
        self.observe_routes()

    def _check_read_only(self) -> None:
        """Держать ответ о режиме чтения свежим, пока есть работа, о которой можно спросить."""
        runs = self.store.ready_runs()
        if not runs:
            return
        seen = tuple(run["id"] for run in runs)
        if seen == self.read_only_seen and monotonic() < self.read_only_due:
            return
        self.read_only_seen, self.read_only_due = seen, monotonic() + READ_ONLY_POLL
        for harness in {run["harness"] for run in runs if run["harness"] in self.agents and _on_review(run)}:
            if self._read_only_state(harness) is None:
                self.read_only_due = 0.0  # Проба ещё идёт, итог забираем при следующем опросе.

    def _read_only_state(self, harness: str) -> str | None:
        """Подтверждает ли среда режим чтения сейчас. Проверяется служба, а не номер её версии.

        None — проверка ещё идёт. Человек до её конца видит прежний итог.
        """
        agent, known = self.agents[harness], self.store.read_only(harness)
        identity = detail = ""
        try:
            identity = agent.identity()
            if known and known["identity"] == identity and (
                    known["state"] == "confirmed"
                    or (known["state"] == "unconfirmed" and time() < known["checked_at"] + READ_ONLY_RETRY)):
                return known["state"]
            agent.confirm_read_only()
            state = "confirmed"
        except Checking:
            return None
        except Rejected as exc:
            state, detail = "unconfirmed", str(exc)
        except Unavailable:
            state = "unavailable"
        if self.store.set_read_only(harness, state, identity, detail) and self.on_change is not None:
            self.on_change()
        return state

    def _advance_returns(self) -> None:
        """Начать доработку, которой ничто не мешает, а остальным показать причину ожидания."""
        for run in self.store.waiting_returns():
            tasks_dir = Path(run["tasks_dir"])
            if run["harness"] not in self.agents or not registry.find_project(tasks_dir):
                continue
            try:
                task = parse_task(tasks_dir, run["task_id"])
                pipeline = load_pipeline(config.load_project_config(tasks_dir))
                if not task or is_terminal(pipeline, task["meta"].get("status", "")):
                    self._follow_card(run)
                    continue
                heir = self.store.return_executor(run)
                detail = _start_hold(tasks_dir, task, pipeline) or self._limit_text(
                    {**run, "harness": heir or run["harness"]}, "Доработка начнётся")
            except (OSError, UnicodeError):
                continue
            if detail is None:
                other = self.store.due_first(run) or self.store.start_return(run)
                detail = f"Доработка начнётся после {other}." if other else None
                if not other and not heir:  # Нового исполнителя проверит его запуск.
                    self.store.probe_limit(run)
            if detail and detail != run["detail"]:
                self.store.update(run["id"], detail=detail)
            if self.on_change and (detail is None or detail != run["detail"]):
                self.on_change()

    def _limit_text(self, run: dict, what: str) -> str | None:
        """Причина ждать, если среда исполнителя исчерпала лимит."""
        hold = self.store.limit_hold(run["harness"], run["id"])
        if hold and hold["probing"]:
            with self.store.connection() as db:
                if self.store._occupied_by(db, run):
                    return None  # Место занято: точнее назвать задачу, которая его занимает.
        return dispatch_limits.hold_text(what, agent_name(run), hold) if hold else None

    def _follow_card(self, run: dict) -> None:
        """Учесть паузу, её снятие и конец маршрута у поручения без идущего хода."""
        tasks_dir = Path(run["tasks_dir"])
        try:
            if not registry.find_project(tasks_dir):
                return
            task = parse_task(tasks_dir, run["task_id"])
            pipeline = load_pipeline(config.load_project_config(tasks_dir))
        except (OSError, UnicodeError):
            return
        paused = stall_of(task["meta"])["paused"] if task else None
        changed = False
        if not task:
            self.store.fail(run["id"], "Карточка поручения удалена.")
            changed = True
        elif is_terminal(pipeline, task["meta"].get("status", "")):
            changed = self.store.finish_early(
                run["id"], "closed", f"Состояние задачи: {pipeline.label_of(task['meta'].get('status', ''))}.")
        elif paused:
            changed = self.store.suspend(run, paused)
        elif run["state"] == SUSPENDED and not run["session_id"] and (
                hold := _start_hold(tasks_dir, task, pipeline, "Работа") or self._former_busy(run)
                or self._limit_text(run, "Работа начнётся")):
            changed = self.store.suspend(run, hold)
        elif run["state"] == SUSPENDED and self.store.may_resume(run, task, pipeline):
            own_limit = run["next_probe"] and run["limit_scope"]
            hold = (None if own_limit or run["question_id"] or not run["session_id"]
                    else self._limit_text(run, "Работа продолжится"))
            changed = self.store.suspend(run, hold) if hold else self.store.unsuspend(run)
        if changed and self.on_change is not None:
            self.on_change()

    def observe_routes(self) -> None:
        projects = {p["tasks_dir"] for p in registry.list_projects().get("projects", [])}
        pipelines = {}
        for run in self.store.route_candidates():
            tasks_dir = Path(run["tasks_dir"])
            if run["tasks_dir"] not in projects:
                continue
            try:
                task = parse_task(tasks_dir, run["task_id"])
                if not task:
                    continue
                if tasks_dir not in pipelines:
                    pipelines[tasks_dir] = load_pipeline(config.load_project_config(tasks_dir))
                pipeline = pipelines[tasks_dir]
                status = task["meta"].get("status", "")
                closed = is_terminal(pipeline, status) and not (pipeline.get(status) or {}).get("offramp")
                self.store.observe_route(run, status, closed, pipeline.label_of(status))
            except (OSError, UnicodeError):
                continue

    def observe_leads(self) -> None:
        for harness, session in self.store.lead_sessions():
            agent = self.agents.get(harness)
            if agent is None:
                continue
            try:
                snapshot = agent.read(session, turns=False)
            except (Rejected, Unavailable):
                self.store.observe_participant(session, "unknown")
            else:
                self._observe_participant(agent, session, snapshot)

    def _observe_participant(self, agent: CodexAgent, session: str, snapshot: CodexSnapshot) -> None:
        state = snapshot.state if snapshot.state != "unavailable" else "unknown"
        model, effort = agent.model(session, snapshot)
        self.store.observe_participant(session, state, model, snapshot.name or None, effort, snapshot.requested)

    def _discard_cancelled(self, work: dict) -> None:
        key = (work["tasks_dir"], work["task_id"])
        now = monotonic()
        if self.discard_retry.get(key, 0) > now:
            return
        if work["phase"] not in {"discarding", "discard_blocked"}:
            if not self.store.change_workspace(work, phase="discarding", detail=None):
                return
            work = {**work, "phase": "discarding", "detail": None}
        delegate = False
        try:
            dispatch_git.discard_cancelled(work)
        except (dispatch_git.WorkspaceError, OSError) as exc:
            phase, detail = "discard_blocked", str(exc)
            self.discard_retry[key] = now + 5
            delegate = isinstance(exc, dispatch_git.UnsavedWorkspace)
            run = self.store.find(Path(work["tasks_dir"]), work["task_id"])
            if run and run["kind"] == "discard" and run["checks"]:
                detail += f" {run['checks']}"
        else:
            phase, detail = "discarded", None
            self.discard_retry.pop(key, None)
        changed = (phase, detail) != (work["phase"], work["detail"])
        if changed and not self.store.change_workspace(work, phase=phase, detail=detail):
            return
        queued = delegate and self.store.enqueue_discard(work, detail)
        if (changed or queued) and self.on_change is not None:
            self.on_change()

    def _former_busy(self, run: dict) -> str | None:
        """Прежнюю сессию мог открыть и продолжить сам человек. Двое одну папку не правят."""
        former = self.store.former_session(run)
        if not former or former["harness"] not in self.agents:
            return None
        try:
            active = self._agent(former).read(former["session_id"], turns=False).active
        except (OSError, Rejected, Unavailable):
            return None  # Недоступная сессия и есть обычная причина замены.
        return (f"Прежний исполнитель {agent_name(former)} ещё работает. Новый начнёт, когда закончится его ход."
                if active else None)

    def _environment_problem(self, run: dict, *, returning: bool = False) -> str | None:
        """Сверить окружение перед ходом. Отставшие файлы начатой работы обновляются здесь же."""
        tasks = Path(run["tasks_dir"])
        try:
            # Переключатель управляет новыми поручениями, начатую работу доводим до конца.
            started = run["kind"] in {"conflict", "discard"} or self.store.work_started(run)
            if not started and not enabled(tasks):
                return "Автономный режим выключен. Сверьте маршрут через --list перед повтором."
            if not registry.find_project(tasks) or not self._agent(run).trusted(tasks.parent):
                return f"Проект должен быть зарегистрирован и доверен в {agent_name(run)}."
            work = self.store.workspace(tasks, run["task_id"])
            cwd = Path(run["cwd"])
            if work and dispatch_git.verify(work, refresh=True) != cwd:
                return "Рабочая папка поручения изменилась. Сверьте запуск."
            updatable = bool(started and work and (work["phase"] in UPDATABLE_WORKSPACES
                                                   or returning and work["phase"] == "delivered"))
            updated = dispatch_git.check_instructions(tasks, cwd, run["harness"], any_mode=started, work=work,
                                                      transfer=updatable)
            if updated:
                self.store.record_environment(run, updated)
                if self.on_change is not None:
                    self.on_change()
        except (dispatch_git.WorkspaceError, OSError, ValueError) as exc:
            return f"Не удалось проверить окружение: {exc}"
        return None

    def _start(self, run: dict) -> None:
        run_id = run["id"]
        cwd = Path(run["cwd"])
        tasks_dir = Path(run["tasks_dir"])
        conflict = run["kind"] == "conflict"
        # Работу прежнего исполнителя продолжают с её этапа, выбор из To Do к ней не относится.
        from_queue = run["queue_id"] is not None and not run["previous_run"]
        returned = not conflict and not from_queue and self.store.started_by_return(run_id)
        if hold := self._limit_text(run, "Доработка начнётся" if returned else "Работа начнётся"):
            changed = (self.store.hold_start(run_id, hold) if run["kind"] == "development"
                       else hold != run["detail"] and self.store.update(run_id, detail=hold))
            if changed and self.on_change:
                self.on_change()
            return
        if from_queue and not self.store.check_queue_launch(run):
            return
        work = self.store.workspace(tasks_dir, run["task_id"])
        try:
            if not registry.find_project(tasks_dir) or not self._agent(run).trusted(tasks_dir.parent):
                raise DispatchError(f"Проект должен быть зарегистрирован и доверен в {agent_name(run)}.")
            if from_queue or returned or run["previous_run"]:
                self.store.prepare_workspace(tasks_dir, run["task_id"])
            problem = self._environment_problem(run)
            if problem:
                self._fail(run, problem, environment=True)
                return
            if run["kind"] == "discard":
                if not work or work["phase"] != "discard_blocked" or not _is_offramp(work):
                    raise DispatchError("Карточка больше не ждёт очистки после отмены.")
            elif conflict:
                if not work or work["phase"] != "resolving" or not self._on_review(work):
                    raise DispatchError("Карточка больше не ждёт разрешения конфликта.")
            elif not from_queue:
                _task_for_start(tasks_dir, run["task_id"], returning=returned)
            session = run["session_id"]
            if session:
                if not self._agent(run).read(session).loaded:
                    self._agent(run).load(session)
            else:
                session = self._agent(run).start_session(cwd)
            self._agent(run).check_choice(session, _choice(run))
        except ChoiceRefused as exc:
            self._fail(run, _not_started(str(exc), returned))
            return
        except OSError as exc:
            if not from_queue and not returned and not run["previous_run"]:
                raise
            self._fail(run, str(exc))
            return
        except (DispatchError, dispatch_git.WorkspaceError) as exc:
            self._fail(run, str(exc))
            return
        except LaunchFailed as exc:
            self._fail(run, str(exc))
            return
        except (Rejected, Unavailable):
            self._fail(run, f"Не удалось открыть сессию {agent_name(run)}.")
            return
        # Пока Codex открывал сессию, пользователь мог переключить режим или применить баннер.
        problem = self._environment_problem(run)
        if problem:
            self._fail(run, problem, environment=True)
            return
        # Запись до отправки сохраняет инвариант при выключении процесса и при
        # потере ответа. Восстановление только читает сессию.
        if from_queue:
            if not self.store.check_queue_launch(run, session):
                return
        else:
            self.store.update(run_id, state="starting", session_id=session, detail=None)
        self.store.probe_limit(run)
        try:
            turn_id = self._agent(run).send(session, _prompt(run) + self.store.handover(run)
                                              + self.store.environment_note(run_id, run["turn_id"]),
                                              folders=_shared_folders(run), choice=_choice(run))
        except Rejected:
            self._fail(run, f"{agent_name(run)} отклонил запуск хода.")
        except Unavailable:
            self.store.update(run_id, state="reconcile", detail=f"Сверяем запуск с сессией {agent_name(run)}.")
        else:
            self._update_state(run, "running", turn_id=turn_id)
            model, effort = self._agent(run).model(session)
            self.store.observe_participant(session, "working", model, reasoning_effort=effort)

    def _update_state(self, run: dict, state: str, **fields) -> None:
        resumed = False
        if state != "reconcile" and run["next_probe"] is not None:
            fields.update(next_probe=None, probe_step=0)
            if run["recovery_kind"] == "recovery_unavailable":
                fields["recovery_event"] = None
        if state == "running":
            if run.get("recovery_kind") == "recovery_limit":
                self.store.probe_limit(run, early=True)
            fields["recovery_event"] = None
            fields["limit_scope"] = None
            interrupted = (run.get("recovery_kind") in STOPPED_EVENTS
                           or (run["turn_id"] is not None and run["manual_stop_turn"] == run["turn_id"])
                           or (run["state"] == "idle" and turn_stopped(run)))
            resumed = bool(interrupted and fields.get("turn_id") != run["turn_id"])
        updated = self.store.update(run["id"], state=state, resumed=resumed, **fields)
        if updated and self.on_change and (state != run["state"] or fields.get("next_probe")):
            self.on_change()

    def _retry(self, run: dict, detail: str) -> None:
        now = time()
        step = min(run["probe_step"], len(PROBE_DELAYS) - 1)
        self._update_state(run, "reconcile", detail=detail, last_probe=now,
                           next_probe=now + PROBE_DELAYS[step], probe_step=step + 1)

    def _delivery_mismatch(self, run: dict, turn: Turn, work: dict) -> bool:
        if turn.id != run["turn_id"]:
            self._retry(run, "Сдача относится к другому ходу.")
            return True
        if turn.state == "interrupted" and run["manual_stop_turn"] != turn.id:
            # Поставка и обрыв противоречат друг другу. Повторно запрашиваем
            # тот же ход один раз, даже если между ответами пропала связь.
            detail = "Ход прерван после поставки. Сверяем результат."
            with self.store.connection() as db:
                first = self.store._fact(db, run["id"], "interruption", detail, turn.id)
            if first:
                self._retry(run, detail)
                return True
        if turn.state != "completed":
            return False
        try:
            current = dispatch_git.delivery_tip(work, f"выполните dispatch resume {run['task_id']} --request-id ID")
        except dispatch_git.MissingDelivery as exc:
            self.store.record_blocked(run["id"], str(exc), f"delivery:{turn.id}:{work['integration_commit']}")
            self._update_state(run, "idle", detail=str(exc))
            return True
        except (OSError, dispatch_git.WorkspaceError):
            self._retry(run, "Не удалось проверить интеграционную ветку.")
            return True
        if work["cwd"] != run["cwd"]:
            self._update_state(run, "idle", detail="Папка поставки не совпадает с рабочей версией.")
            return True
        run["delivery_warning"] = dispatch_git.overlap_warning(work, current)
        return False

    def _record_recovery(self, run: dict, turn_id: str, reason: str, state: str = "idle",
                         detail: str = "") -> None:
        if self.store.record_recovery(run, turn_id, reason, state, detail) and self.on_change is not None:
            self.on_change()

    def _retry_launch(self, run: dict, turn: Turn) -> None:
        """Повторить запуск, который сорвался из-за сети, или назначить следующую попытку."""
        if not dispatch_network.waits(run):
            self.store.wait_network(run, turn)
        elif run["next_probe"] <= time():
            if problem := self._environment_problem(run):
                self._fail(run, problem, environment=True)
                return
            try:
                turn_id = self._agent(run).retry(run["session_id"], turn.id, choice=_choice(run))
            except (SessionBusy, Unavailable):
                return  # Сверим на следующем опросе.
            except Rejected as exc:
                self._fail(run, str(exc))
                return
            self.store.network_retried(run, turn_id)
            self._update_state(run, "running", turn_id=turn_id, detail=None)
        else:
            return
        if self.on_change is not None:
            self.on_change()

    def _check_limit(self, run: dict) -> bool:
        """Продолжить остановленное лимитом поручение, когда наступил срок. False: ничего не изменилось."""
        tasks = Path(run["tasks_dir"])

        def stop(reason):
            self.store.update_limit(run, f"Остановка по лимиту. {reason}")
            return True

        def wait(until, known, scope):
            return bool(self.store.update_limit(
                run, dispatch_limits.description(until if known else None, repeated=True), until, scope))

        hold = self.store.limit_hold(run["harness"], run["id"])
        if hold and not hold["probing"]:
            return wait(hold["until"], hold["known"], run["limit_scope"])
        with self.store.connection() as db:
            other = self.store._occupied_by(db, run)
        if other:
            # Продолжим, когда освободится проект. Проверка лимита подождёт.
            detail = f"Продолжится после {other}."
            return detail != run["detail"] and self.store.update(run["id"], detail=detail)
        if hold:
            return False
        if run["question_id"] or run["manual_stop_turn"] == run["turn_id"]:
            return stop("Автопродолжение недоступно.")
        available, reset, scope = self._agent(run).check_limit(run["limit_scope"], time())
        # Срока нет, и сведений о лимите тоже: проверить его можно только самой работой.
        guess = available is None and "Срок неизвестен" in (run["detail"] or "")
        if not available and not guess:
            return wait(*self.store.set_limit(run["harness"], reset), scope or run["limit_scope"])
        try:
            snapshot = self._agent(run).read(run["session_id"])
            turn = snapshot.latest
            if (snapshot.session != run["session_id"] or snapshot.cwd != Path(run["cwd"]).resolve()
                    or snapshot.state != "idle" or turn.id != run["turn_id"]
                    or turn.state not in {"failed", "interrupted"}):
                return stop("Сессия занята или исходный ход изменился. Сверьте поручение.")
            if not snapshot.loaded:
                self._resume_for_delivery(run, snapshot)
        except (Rejected, Unavailable):
            return stop("Не удалось подтвердить состояние исходной сессии.")
        task = parse_task(tasks, run["task_id"])
        pipeline = load_pipeline(config.load_project_config(tasks))
        if not self.store.may_resume(run, task, pipeline) or self._environment_problem(run):
            return stop("Сверьте этап задачи и окружение проекта.")
        action = self.store.claim_limit_resume(run)
        if not action:
            return stop("Состояние поручения изменилось. Проверьте его перед продолжением.")
        self.store.probe_limit(run)
        try:
            turn_id = self._agent(run).send(run["session_id"], self._lead_prompt(run, action, turn),
                                            folders=_shared_folders(run), choice=_choice(run))
        except ChoiceRefused as exc:
            self._refuse_choice(run, str(exc), action)
        except SessionBusy:
            self.store.update_lead_action(action, "queued")  # Отправим, когда чат закончит свой ход.
        except Unavailable:
            return True  # verifying продолжит сверку по сохранённому ID без повторной отправки.
        except Rejected as exc:
            self.store.update_lead_action(action, "failed", detail=f"{agent_name(run)} отклонил запрос. {exc}")
            self._update_state(run, "idle", detail=f"{agent_name(run)} отклонил запрос. {exc}",
                               recovery_event=run["recovery_event"])
        else:
            self.store.update_lead_action(action, "started", turn_id)
            self._update_state(run, "running", turn_id=turn_id, detail=None)
            self.store.observe_participant(run["session_id"], "working")
        return True

    def _observe(self, run: dict) -> None:
        run_id = run["id"]
        try:
            snapshot = self._agent(run).read(run["session_id"])
        except Rejected as exc:
            self._lose_messages(run)
            self.store.observe_participant(run["session_id"], "unknown")
            action = self.store.active_lead_action(run_id)
            if action and action["state"] == "queued" and action["kind"] != "integrate":
                self.store.update_lead_action(action, "failed", detail=f"{agent_name(run)} не открыл исходную сессию. {exc}")
            if run["in_open_queue"] and run["turn_id"]:
                reason = "busy" if isinstance(exc, Busy) else "unavailable"
                self._record_recovery(run, run["turn_id"], reason, "reconcile")
            self._retry(run, "Исполнитель не открыл исходную сессию.")
            return
        except Unavailable:
            self._lose_messages(run)
            self.store.observe_participant(run["session_id"], "unknown")
            action = self.store.active_lead_action(run_id)
            if action and action["state"] == "queued" and action["kind"] in {"resume", "return"}:
                self.store.update_lead_action(action, "failed", detail=f"{agent_name(run)} недоступен.")
            if run["in_open_queue"] and run["turn_id"] and not run["recovery_event"]:
                self._record_recovery(run, run["turn_id"], "unavailable", "reconcile")
            self._retry(run, "Ждём доступа к сессии исполнителя.")
            return
        # Во время чтения сессии мог измениться адрес поручения.
        current = self.store.find(Path(run["tasks_dir"]), run["task_id"])
        if not current or any(current[k] != run[k] for k in ("id", "session_id", "turn_id", "state")):
            return
        if snapshot.session != run["session_id"]:
            self._retry(run, "Ответ относится к другой сессии.")
            return
        project_cwd = Path(run["tasks_dir"]).parent
        valid = {Path(run["cwd"]), project_cwd} if run["kind"] == "local" else {Path(run["cwd"])}
        if snapshot.cwd not in valid:
            action = self.store.active_lead_action(run_id)
            if action and action["state"] == "queued":
                self.store.update_lead_action(action, "failed", detail=f"Рабочая папка сессии {agent_name(run)} изменилась.")
            self._retry(run, "Рабочая папка сессии изменилась.")
            return
        self._observe_participant(self._agent(run), run["session_id"], snapshot)
        message = self._observe_messages(run, snapshot)
        if self._settle_choice(run, snapshot):
            return
        if run["state"] == "idle" and run["recovery_kind"] == "recovery_limit" and not snapshot.active:
            # Ответ или команда ведущего продолжат работу, когда проект освободится.
            action = self.store.active_lead_action(run_id)
            if ((message or self.store.pending_replies(run_id) or (action and action["state"] == "queued"))
                    and not self.store.take_place(run)):
                return
        if run["queue_id"] is not None and self._interrupt_queue_turn(run, snapshot):
            return
        if self._deliver_replies(run, snapshot):
            return  # Снимок до отправки не должен затереть новый ход или причину отказа.
        if self._deliver_lead_action(run, snapshot):
            return
        if run["choice_before"]:
            self._settle_choice(run, snapshot)  # Быстрый возврат мог закончиться раньше, чем его подтвердили.
        if message and self._deliver_message(run, snapshot, message):
            return
        if not snapshot.turns:
            self._retry(run, "В сессии пока нет сведений о ходе.")
            return
        turn = snapshot.latest
        if run["turn_id"] and turn.id != run["turn_id"] and run["next_probe"] is not None:
            self._retry(run, "Ответ относится к другому ходу.")
            return
        if run["kind"] in {"conflict", "discard"} and turn.id == run["prior_turn_id"]:
            detail = "Сверяем запуск разбора рабочей папки." if run["kind"] == "discard" else "Сверяем запуск разбора конфликта."
            self._update_state(run, "reconcile", detail=detail)
            return
        if snapshot.active:
            if snapshot.waiting and run["in_open_queue"]:
                self._record_recovery(run, turn.id, snapshot.waiting, "input")
            else:
                self._update_state(run, "input" if snapshot.waiting else "running", turn_id=turn.id, detail=None)
                if not snapshot.waiting:
                    self._watch(run, snapshot)
            return
        tasks_dir = Path(run["tasks_dir"])
        task = parse_task(tasks_dir, run["task_id"])
        if not task:
            self.store.fail(run_id, "Карточка поручения удалена.")
            if run["state"] == "running" and self.on_change is not None:
                self.on_change()
            return
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        outcome = turn.state
        if snapshot.state != "idle" or outcome not in {
                "completed", "failed", "interrupted"}:
            self._retry(run, "Исполнитель пока не подтвердил состояние хода.")
            return
        if outcome != "completed" and turn.limit and (
                is_terminal(pipeline, task["meta"].get("status", "")) or stall_of(task["meta"])["paused"]):
            # Решение человека по карточке важнее ожидания лимита.
            if self._finish_stopped(run, task["meta"], pipeline, outcome):
                self.store.set_limit(run["harness"], self._agent(run).limit(turn, time())[0])
                if self.on_change is not None:
                    self.on_change()
            return
        if outcome != "completed" and turn.limit and run["manual_stop_turn"] != turn.id:
            reset, scope, detail = self._agent(run).limit(turn, time())
            if self.store.record_recovery(run, turn.id, "limit", "idle", detail,
                                          reset=reset, scope=scope,
                                          details=turn.cause or None) and self.on_change:
                self.on_change()
            return
        if (outcome == "failed" and turn.network and run["manual_stop_turn"] != turn.id
                and not is_terminal(pipeline, task["meta"].get("status", "")) and not stall_of(task["meta"])["paused"]):
            self._retry_launch(run, turn)
            return
        if (task["meta"].get("status") == _review_status(pipeline) and not stall_of(task["meta"])["paused"]
                and run["kind"] in {"development", "local"}):
            work = self.store.workspace(tasks_dir, run["task_id"])
            if work and work["phase"] == "delivered" and self._delivery_mismatch(run, turn, work):
                return
            if (outcome == "completed" and work and work["phase"] in DELIVERY_PHASES
                    and work["phase"] not in {"delivered", "confirmed"}):
                self._update_state(run, "idle", detail="Подготовка рабочей версии ещё не подтверждена.")
                return
        if self._finish_stopped(run, task["meta"], pipeline, outcome):
            if self.on_change is not None:
                self.on_change()
            return
        if outcome == "completed" and not run["question_id"] and self.store.awaits_integration(run):
            # Ход закончен по указанию Taskmark, разбирать ведущему нечего.
            self._update_state(run, "idle", turn_id=turn.id, detail=None, recovery_event=None)
            return
        detail = {"failed": f"Ход {agent_name(run)} завершился ошибкой.", "interrupted": f"Ход {agent_name(run)} прерван."}.get(outcome)
        if turn.cause and (detail or not run["question_id"]):
            detail = f"{detail} {turn.cause}" if detail else turn.cause
        if run["in_open_queue"]:
            if run["turn_id"] == turn.id and run["recovery_kind"] == "recovery_busy":
                return  # Подключившийся человек освобождает сессию или продолжает исходный ход.
            if run["question_id"] and outcome == "completed" and not run["recovery_event"]:
                self._update_state(run, "idle", turn_id=turn.id, detail=None)
                return
            if turn.declined:
                reason = "declined"
            else:
                reason = "unfinished" if outcome == "completed" else outcome
            self._record_recovery(run, turn.id, reason, detail=detail if turn.cause and detail else "")
            return
        if run["kind"] == "conflict" and not run["question_id"]:
            self._fail(run, detail or "Разбор конфликта завершился без проверенного результата.")
        elif outcome in {"failed", "interrupted"} and not run["question_id"] and Path(run["cwd"]) != project_cwd:
            if self.store.finish_early(run_id, "failed", detail) and self.on_change is not None:
                self.on_change()
        else:
            self._update_state(run, "idle", turn_id=turn.id, detail=detail)

    def _watch(self, run: dict, snapshot: CodexSnapshot) -> None:
        """Заметить долгий или молчащий ход. Сам ход диспетчер не трогает."""
        turn = snapshot.latest.id
        try:
            found = self._agent(run).activity(run["session_id"], snapshot)
        except (OSError, Rejected, Unavailable):
            return
        before = json.loads(run["activity"]) if run["activity"] and run["turn_id"] == turn else None
        now = time()
        state = dispatch_activity.observe(before, found, turn, now)
        held = bool(run["question_id"])
        if not held and dispatch_activity.due(state, now):
            # Карточку читаем, только когда есть о чём сообщить.
            task = parse_task(Path(run["tasks_dir"]), run["task_id"])
            held = not task or bool(stall_of(task["meta"])["paused"])
        kind = dispatch_activity.judge(
            state, now, held, lambda: self.store.activity_waits(run["activity_event"]))
        same = before and {**before, "checked": 0} == {**state, "checked": 0}
        if same and now - before["checked"] < dispatch_activity.SAVE_EVERY:
            return
        text = dispatch_activity.describe(state, now) if kind else ""
        if (self.store.save_activity(run, state, kind, text) and self.on_change
                and state["mark"] != (before or {}).get("mark")):
            self.on_change()

    def _interrupt_queue_turn(self, run: dict, snapshot: CodexSnapshot) -> bool:
        target = self.store.queue_stop_target(run)
        if not target:
            return False
        latest = snapshot.latest
        if latest.id != target or latest.state != "running":
            detail = (f"Ход {run['task_id']} прерван." if latest.state == "interrupted"
                      and latest.id == target else f"Адресованный ход {run['task_id']} уже завершился.")
            self.store.finish_queue_stop(run, target, detail)
            return False
        if not snapshot.active:
            return True  # Ещё нельзя подтвердить состояние конкретного хода.
        try:
            self._agent(run).interrupt(run["session_id"], target)
        except Unavailable:
            return True  # При повторе сверяем тот же ход.
        except Rejected as exc:
            self.store.finish_queue_stop(run, target, f"{agent_name(run)} отклонил остановку {run['task_id']}. {exc}")
        else:
            self.store.finish_queue_stop(run, target, f"{agent_name(run)} принял остановку {run['task_id']}.")
        return True

    def _deliver_lead_events(self) -> None:
        for event in self.store.expire_activity():
            agent = self.agents.get(event["lead_harness"])
            try:
                if agent:
                    agent.withdraw(event["source_session_id"], [event])
            except (OSError, Rejected, Unavailable):
                pass  # Чат уже недоступен, показывать событие некому.
        for event in self.store.pending_lead_events():
            agent = self.agents.get(event["lead_harness"])
            if agent is None:
                continue
            lead = event["source_session_id"]
            state = event["delivery"]
            recovery = (event["kind"].startswith(RECOVERY_PREFIX)
                        and event["kind"] != "recovery_question")
            try:
                snapshot = agent.read(lead)
            except Rejected:
                self._lead_inbox(event)
                continue
            except Unavailable:
                if recovery and state == "queued":
                    self._lead_inbox(event)
                continue  # Входящие доступны и без локального App Server.
            if state == "verifying":
                turn = snapshot.event_turn(event)
                if turn and turn.state == "completed" and turn.answered:
                    self.store.move_lead_event(event["id"], state, "seen", lead)
                elif snapshot.state == "idle" and (not turn or turn.state != "running"):
                    self._lead_inbox(event)
                continue
            cwd = snapshot.cwd
            in_project = cwd and cwd.is_relative_to(Path(event["tasks_dir"]).parent)
            if not snapshot.loaded and recovery and in_project:
                try:
                    agent.load(lead)
                    snapshot = agent.read(lead)
                except (Rejected, Unavailable):
                    self._lead_inbox(event)
                    continue
                in_project = snapshot.cwd == cwd
            if not snapshot.loaded or snapshot.state == "unavailable" or (recovery and not in_project):
                self._lead_inbox(event)
                continue
            if snapshot.state != "idle" or not in_project:
                continue
            if not self.store.move_lead_event(event["id"], state, "verifying", lead):
                continue
            payload = lead_payload(event)
            payload.setdefault("instruction", (
                "Это запись Taskmark для ведущего чата. Сверь её с поручением и сообщи пользователю. "
                "Для вопроса вынеси на решение только то, что требует человека. Для сдачи укажи карточку, "
                "сделанное, проверки, рабочую версию и пошаговую приёмку. "
                + ("Приёмку записывай только после ответа или по прямому поручению пользователя." if _lead_may_answer(event)
                   else "Решения и приёмку записывай только после ответа пользователя.")
            ))
            if event["kind"].startswith("queue_"):
                payload["instruction"] = (
                    "Это событие прохода по очереди. Сверь проект и номер прохода командой dispatch queue status. "
                    "Покажи текущее состояние. При актуальном предложении попроси пользователя подтвердить "
                    "указанную карточку. Сам не подтверждай запуск по событию."
                )
            try:
                agent.send_event(lead, payload)
            except Rejected:
                self._lead_inbox({**event, "delivery": "verifying"})
            except Unavailable:
                pass  # Исход асинхронно сверяется по записи в исходной сессии.

    def _lead_inbox(self, event: dict) -> None:
        if self.store.move_lead_event(event["id"], event["delivery"], "inbox", event["source_session_id"]) and self.on_change is not None:
            self.on_change()

    def _lead_prompt(self, run: dict, action: dict, previous: Turn | None = None) -> str:
        task_id = run["task_id"]
        if action["kind"] == "resume" and action["request_id"].startswith("limit:"):
            instruction = (f"Лимит {agent_name(run)} восстановлен. Продолжи в этой сессии с сохранённого шага. "
                           "Сверь карточку, имеющиеся правки и согласованные границы поручения. "
                           "Если это доработка по замечаниям и карточка ещё на проверке, начни со скилла fix-task.")
        elif action["kind"] == "integrate":
            instruction = (
                "Подошла очередь на интеграцию. До сдачи ветку проекта больше никто из исполнителей не меняет. "
                f"Выполни `py tasks/set_status.py dispatch prepare {task_id}`, проверь объединённый результат "
                "и продолжай сдачу по скиллу handoff-task. Если сдавать рано, закончи ход: очередь перейдёт дальше. "
                "Используй python3 на macOS/Linux."
            )
        elif action["kind"] == "refresh":
            instruction = (
                "Дай короткую сводку о сделанном, текущем шаге и препятствиях. "
                f'Сохрани её через `py tasks/set_status.py dispatch summary {task_id} "сводка" '
                f'--request-id {action["id"]}` и закончи ход. Используй python3 на macOS/Linux.'
            )
        elif action["kind"] == "return":
            instruction = ("Пользователь вернул задачу с проверки. Примени скилл fix-task в этой сессии "
                           "и исходной рабочей папке. Замечания пользователя:\n" + action["text"])
        elif action["kind"] == "recover":
            instruction = (
                "Ведущий поручает продолжить работу в согласованных границах. Сверь карточку и имеющиеся правки. "
                "Не повторяй отклонённое или потенциально отклонённое действие и не обходи запрос разрешения. "
                "Инструкция ведущего:\n" + action["text"]
            )
        else:
            instruction = ("Пользователь просит продолжить прерванную работу в этой сессии. "
                           "Сверь карточку, имеющиеся правки и открытый вопрос. Продолжай с сохранённого шага.")
        if action["kind"] == "resume":
            if previous and previous.unsent:
                instruction = previous.unsent + "\n\n" + instruction
            elif previous and (previous.network or previous.choice):
                instruction += " Выполни оставшееся без ответа предыдущее сообщение."
            if action.get("text"):
                instruction += "\n\nВедущий (это не ответ на открытый вопрос):\n" + action["text"]
        return f"Taskmark, запрос {action['id']} по {task_id}.\n\n{instruction}" + self.store.environment_note(
            run["id"], run["turn_id"])

    @staticmethod
    def _may_deliver(run: dict) -> bool:
        tasks_dir = Path(run["tasks_dir"])
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        return _may_continue(parse_task(tasks_dir, run["task_id"]), pipeline)

    def _resume_for_delivery(self, run: dict, snapshot: CodexSnapshot) -> None:
        """Сверить результат загрузки до захвата запроса и отправки."""
        self._agent(run).load_unchanged(run["session_id"], snapshot)
        problem = self._environment_problem(run)
        if problem:
            raise Rejected(problem)

    def _confirm_turn(self, run: dict, turn_id: str) -> None:
        """Ход начат нашей отправкой, хотя её подтверждение потерялось.

        Иначе сверка принимает его за чужой и откладывается без конца.
        """
        if run["turn_id"] != turn_id and self.store.update(run["id"], turn_id=turn_id):
            run["turn_id"] = turn_id

    def _refuse_choice(self, run: dict, reason: str, action: dict | None = None, *, turn: Turn | None = None) -> None:
        """Среда не приняла модель или уровень: работа стоит, всё сделанное и сказанное остаётся на месте."""
        self.store.restore_choice(run["id"])
        if action and action["kind"] == "return" and action["state"] != "started":
            self.store.update_lead_action(action, "failed", detail=(
                f"{reason} Доработка не начата, замечания сохранены. Попросите ведущего вернуть задачу "
                "с другой моделью или уровнем."))
        else:
            text = (f"{reason} Ход не начат, правки и ответы сохранены. Попросите ведущего продолжить работу "
                    "с другой моделью или уровнем.")
            if action:
                self.store.update_lead_action(action, "failed", turn and turn.id, text)
            else:
                self.store.record_blocked(run["id"], text, f"choice:{turn.id if turn else uuid4().hex}")
            self.store.refuse_choice(run["id"], text)
        if self.on_change is not None:
            self.on_change()

    def _settle_choice(self, run: dict, snapshot: CodexSnapshot) -> bool:
        """Сверить, на чём работает исполнитель. True: работа ждёт другого выбора."""
        turn = snapshot.latest
        current = turn.id is not None and turn.id == run["turn_id"]
        if run["choice_refused"]:
            if not snapshot.active and (current or not turn.id):
                return True
            self.store.update(run["id"], choice_refused=None)  # Человек продолжил работу в самой сессии.
            return False
        action = self.store.active_lead_action(run["id"])
        if action and (action["state"] == "queued" or (action["kind"], action["state"]) == ("return", "verifying")):
            return False  # Ход с новым выбором ещё не отправлен или не подтверждён.
        if not current:
            return False
        if turn.choice:
            if run["kind"] != "development" or not (action or any(item.begun for item in snapshot.turns)):
                self._fail(run, _not_started(turn.choice, self.store.started_by_return(run["id"])))
            else:
                self._refuse_choice(run, turn.choice, action, turn=turn)
            return True
        if turn.begun and turn.named:
            changed = bool(run["choice_before"]) and self.store.confirm_choice(run, turn.id)
            changed |= bool(run["model"]) and self.store.note_other_model(run)
            if changed and self.on_change is not None:
                self.on_change()
        return False

    def _handed_over(self, run: dict, turn: Turn) -> bool:
        """Ход закончился сдачей, отчёт о ней ведущий получит при этой же сверке."""
        if turn.state != "completed" or not run["checks"] or run["question_id"]:
            return False
        tasks_dir = Path(run["tasks_dir"])
        task = parse_task(tasks_dir, run["task_id"])
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        if (not task or task["meta"].get("status") != _review_status(pipeline)
                or stall_of(task["meta"])["paused"]):
            return False
        work = self.store.workspace(tasks_dir, run["task_id"])
        return not work or work["phase"] not in DELIVERY_PHASES - {"delivered", "confirmed"}

    def _answer_summary_request(self, run: dict, action: dict, turn: Turn) -> bool:
        """Закрыть запрос сводки отчётом о сдаче или итогом, который пришёл после запроса."""
        handed_over = self._handed_over(run, turn)
        if not handed_over and action["detail"] != RESULT_RECEIVED:
            return False
        self.store.close_summary_request(action, report=not handed_over)
        return True

    def _deliver_lead_action(self, run: dict, snapshot: CodexSnapshot) -> bool:
        action = self.store.active_lead_action(run["id"])
        if not action:
            return False
        latest = snapshot.latest
        kind = action["kind"]
        state = action["state"]
        if state == "verifying":
            previous = next((item for item in snapshot.turns if item.id == run["turn_id"]), None)
            turn = (next((item for item in snapshot.turns if item.id == action["turn_id"]), None)
                    or snapshot.input_turn(self._lead_prompt(run, action, previous)))
            if turn and kind == "return" and any(_choice(run)):
                # Возврат снимает сдачу. До первого ответа модель ещё может оказаться недоступной.
                if turn.choice:
                    self._refuse_choice(run, turn.choice, action)
                    return True
                if turn.state == "running" and not turn.begun:
                    self._confirm_turn(run, turn.id)
                    return False
            if turn:
                self.store.update_lead_action(action, "started", turn.id)
                self._confirm_turn(run, turn.id)
                return False
            if kind == "resume" and action["request_id"].startswith("limit:"):
                self._retry(run, f"{agent_name(run)} не подтвердил продолжение. Сверяем исходную сессию без повторной отправки.")
                return True
            if kind == "recover" and latest.id and latest.id != run["turn_id"]:
                self.store.update_lead_action(action, "observing", latest.id)
                return False
            if kind == "recover" and snapshot.state == "idle":
                self._record_recovery(run, run["turn_id"], "uncertain", "reconcile")
            else:
                self._update_state(run, "reconcile", detail=f"Сверяем продолжение с исходной сессией {agent_name(run)}.")
            return True
        if state == "started":
            if snapshot.state != "idle":
                return False
            if kind == "refresh" and self._answer_summary_request(run, action, latest):
                return False
            if kind == "refresh":
                self.store.update_lead_action(action, "failed", action["turn_id"],
                                              f"Ход {agent_name(run)} завершился без сохранённой сводки.")
            else:
                self.store.update_lead_action(action, "completed", action["turn_id"])
            return False
        if kind == "recover" and (run["recovery_event"] != int(action["request_id"].removeprefix("recovery:"))
                                  or run["manual_stop_turn"] == run["turn_id"]
                                  or latest.id != run["turn_id"]):
            self.store.update_lead_action(action, "failed", detail="Исходный ход изменился. Сверьте состояние поручения.")
            return False
        if kind == "integrate" and (run["question_id"] or not self._may_deliver(run)):
            return False  # Пауза или конец маршрута снимут задачу с очереди.
        if snapshot.active:
            if kind == "resume" and action["text"]:
                self.store.update_lead_action(action, "failed", latest.id,
                                              "Исполнитель уже работает. Используйте dispatch message.")
            elif kind in {"resume", "recover"}:
                self.store.update_lead_action(action, "observing", latest.id)
            return False
        if self.store.pending_replies(run["id"]):
            return True
        if snapshot.state != "idle" or latest.state == "running":
            return False
        if kind == "refresh" and self._answer_summary_request(run, action, latest):
            return False
        if kind == "recover":
            tasks_dir = Path(run["tasks_dir"])
            task = parse_task(tasks_dir, run["task_id"])
            if (not task or stall_of(task["meta"])["paused"] or not run["in_open_queue"]
                    or not self._agent(run).trusted(tasks_dir.parent)):
                self.store.update_lead_action(action, "failed", detail="Автономное продолжение стало недоступно.")
                return False
        problem = self._environment_problem(run, returning=kind == "return")
        if problem:
            self.store.update_lead_action(action, "failed", detail=problem)
            return False
        try:
            if not snapshot.loaded:
                if kind != "return":
                    self._agent(run).load(run["session_id"])
                    return True
                self._resume_for_delivery(run, snapshot)
            if not self.store.update_lead_action(action, "verifying"):
                return True
            action["state"] = "verifying"
            permissions = self.store.consultation_permissions(run["id"]) if kind == "return" else None
            if kind == "resume" and not action["text"] and (latest.network or latest.choice):
                # Прежнее сообщение исполнитель не выполнял: повторяем его, а не просьбу продолжить.
                turn_id = self._agent(run).retry(run["session_id"], latest.id, choice=_choice(run))
            else:
                turn_id = self._agent(run).send(run["session_id"], self._lead_prompt(run, action, latest),
                                                permissions=permissions, folders=_shared_folders(run),
                                                choice=_choice(run))
            if kind == "resume" and latest.network:
                self.store.network_retried(run, turn_id)
        except ChoiceRefused as exc:
            self._refuse_choice(run, str(exc), action)
        except SessionBusy:
            self.store.update_lead_action(action, "queued")
        except Rejected as exc:
            self.store.update_lead_action(action, "failed", detail=f"{agent_name(run)} отклонил запрос. {exc}")
            if run["in_open_queue"] and run["turn_id"] and isinstance(exc, Busy):
                self._record_recovery(run, run["turn_id"], "busy")
        except Unavailable:
            if action["state"] == "queued":
                self.store.update_lead_action(action, "failed", detail=f"{agent_name(run)} недоступен.")
            else:
                self._update_state(run, "reconcile", detail=f"Сверяем продолжение с исходной сессией {agent_name(run)}.")
        else:
            unproven = kind == "return" and any(_choice(run))
            self.store.update_lead_action(action, "verifying" if unproven else "started", turn_id)
            self._update_state(run, "running", turn_id=turn_id, detail=None)
            self.store.observe_participant(run["session_id"], "working")
        return True

    def _deliver_replies(self, run: dict, snapshot: CodexSnapshot) -> bool:
        for reply in self.store.pending_replies(run["id"]):
            message = _reply_text(reply)
            by_lead = reply["source"] == "lead" and reply["text"].startswith(LEAD_REPLY)
            if by_lead:
                message += f"\n\n{_lead_decision_note(run['task_id'])}."
            if reply["question_kind"] == "recovery_question":
                agreed = ("Ведущий решил, каким будет следующий шаг" if by_lead
                          else "Ведущий согласовал с человеком следующий шаг")
                record = "" if by_lead else f"Когда решение ясно, {_decision_note(run['task_id'])}. Затем закрой вопрос. "
                message = (
                    f"{agreed} для исходного поручения. "
                    "Сверь карточку, границы задачи и имеющиеся правки. "
                    f"{record}"
                    f"Учитывай ранее отклонённые действия и действующие ограничения {agent_name(run)}.\n\n"
                    f"Вопрос ведущего:\n{reply['question_text']}\n\n{message}"
                )
            if reply["state"] == "verifying":
                turn = snapshot.input_turn(message + self.store.environment_note(run["id"], run["turn_id"]))
                if turn:
                    if self.store.set_reply_state(reply, "delivered"):
                        self._confirm_turn(run, turn.id)
                        if self.on_change is not None:
                            self.on_change()
                continue
            tasks_dir = Path(run["tasks_dir"])
            task = parse_task(tasks_dir, run["task_id"])
            pipeline = load_pipeline(config.load_project_config(tasks_dir))
            if not task or is_terminal(pipeline, task["meta"].get("status", "")) or stall_of(task["meta"])["paused"]:
                continue
            if snapshot.state != "idle":
                continue
            problem = self._environment_problem(run)
            if problem:
                if run["detail"] != problem:
                    self.store.record_blocked(run["id"], problem, f"environment:{reply['id']}:{problem}")
                    self._update_state(run, "idle", detail=problem)
                return True
            claimed = False
            try:
                if not snapshot.loaded:
                    self._resume_for_delivery(run, snapshot)
                claimed = self.store.claim_reply(reply)
                if not claimed:
                    continue
                turn_id = self._agent(run).send(
                    run["session_id"], message + self.store.environment_note(run["id"], run["turn_id"]),
                    folders=_shared_folders(run), choice=_choice(run))
            except ChoiceRefused as exc:
                self.store.set_reply_state(reply, "queued")
                self._refuse_choice(run, str(exc))
                return True
            except SessionBusy:
                self.store.set_reply_state(reply, "queued")
                return True
            except Rejected as exc:
                if claimed or self.store.claim_reply(reply):
                    self.store.set_reply_state(reply, "failed")
                    detail = f"Не удалось передать ответ в исходную сессию {agent_name(run)}. {exc}"
                    self.store.record_blocked(run["id"], detail, f"reply:{reply['id']}")
                    self._update_state(run, "idle", detail=detail)
            except Unavailable:
                pass  # Исход неизвестен. Сверяем запись, не отправляя второй раз.
            else:
                self._update_state(run, "running", turn_id=turn_id, detail=None)
            if self.on_change is not None:
                self.on_change()
            return True
        return False

    def _observe_messages(self, run: dict, snapshot: CodexSnapshot, *, stale: bool = False) -> dict | None:
        messages = [row for row in self.store.pending_messages(run["id"]) if row["session_id"] == run["session_id"]]
        if not messages:
            return None
        turns = {turn.id: turn for turn in snapshot.turns}
        changed = False
        next_message = None
        for message in messages:
            state = message["state"]
            if state in {"verifying", "unknown"}:
                expected = message["delivery_turn"] or (message["attempt_turn"] if message["steered"] else None)
                note = "" if message["steered"] or message["consultation"] else self.store.environment_note(run["id"], message["attempt_turn"])
                accepted = snapshot.message_turn({**message, "text": message["text"] + note}, expected)
                if accepted:
                    self.missing.pop(message["id"], None)
                    changed |= self.store.update_message(message, "delivered", accepted)
                    message["delivery_turn"] = accepted
                    state = "delivered"
                elif state == "unknown":
                    continue  # Повтор уже решает человек или ведущий.
                else:
                    if snapshot.message_returned(message) or self._surely_missing(message, snapshot):
                        self.missing.pop(message["id"], None)
                        changed |= self.store.update_message(message, "failed" if stale else "queued")
                    elif snapshot.state == "idle" and self._lost(message):
                        changed = True
                        continue
                    # На следующей итерации захват снова проверит актуальную очередь.
                    if next_message is None:
                        next_message = message
                    continue
            if state == "queued" and next_message is None:
                next_message = message
            if state == "delivered" and (turn := turns.get(message["delivery_turn"])):
                output = snapshot.message_output(turn, message, messages)
                if message["consultation"] and not output and turn.state in {"failed", "interrupted"}:
                    self._end_consultation(run, message, turn)
                    changed = True
                    continue
                changed |= self.store.capture_message_output(message, turn, output)
        if changed and self.on_change is not None:
            self.on_change()
        return next_message if next_message and next_message["state"] == "queued" else None

    def _end_consultation(self, run: dict, message: dict, turn: Turn) -> None:
        """Вопрос о сданной работе остался без ответа: назвать причину человеку."""
        harness, agent = run["harness"], self._agent(run)
        if turn.refused:
            # Проба прошла, а ход остановлен: прежнему итогу верить нельзя.
            try:
                identity = agent.identity()
            except Unavailable:
                identity = ""
            self.store.set_read_only(harness, "unconfirmed", identity, turn.refused)
            self.store.end_consultation(message, "failed", READ_ONLY_NOTICES["unconfirmed"].format(agent=agent_name(run)))
            return
        if turn.limit:
            cause = agent.limit(turn, time())[2]
        elif turn.network:
            cause = f"Нет связи с {agent_name(run)}."
        elif turn.choice:
            cause = f"{turn.choice} {CHOICE_RETURN}"
        else:
            cause = turn.cause or ("Ход прерван." if turn.state == "interrupted" else "Ход завершился ошибкой.")
        self.store.end_consultation(message, "delivered", f"Исполнитель не ответил. {cause}")

    @staticmethod
    def _surely_missing(message: dict, snapshot: CodexSnapshot) -> bool:
        """Доказывает ли история, что исполнитель сообщения не получил.

        Отсутствие ввода в ещё идущем ходе или в ходе, который среда отдала не целиком, ничего не доказывает.
        """
        attempt = message["delivery_turn"] or message["attempt_turn"]
        index = next((i for i, turn in enumerate(snapshot.turns) if turn.id == attempt), None)
        if message["steered"] or message["delivery_turn"]:
            turn = snapshot.turns[index] if index is not None else Turn()
            return turn.state in {"completed", "failed", "interrupted"} and turn.complete
        later = snapshot.turns if index is None else snapshot.turns[index + 1:]
        return snapshot.state == "idle" and bool(later) and all(turn.complete for turn in later)

    def _lost(self, message: dict) -> bool:
        """Признать исход неизвестным, если сообщение долго не находится."""
        now = monotonic()
        if now - self.missing.setdefault(message["id"], now) < MESSAGE_GRACE:
            return False
        del self.missing[message["id"]]
        return self.store.update_message(message, "unknown", message["delivery_turn"])

    def _lose_messages(self, run: dict) -> None:
        """Историю прочитать не удалось: судьба отправленных сообщений остаётся неизвестной."""
        changed = [self._lost(message) for message in self.store.pending_messages(run["id"])
                   if message["state"] == "verifying"]
        if any(changed) and self.on_change is not None:
            self.on_change()

    def _observe_review_messages(self, run: dict) -> None:
        tasks_dir = Path(run["tasks_dir"])
        current = self.store.find(tasks_dir, run["task_id"])
        workspace = self.store.workspace(tasks_dir, run["task_id"])
        task = parse_task(tasks_dir, run["task_id"])
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        available = (current and current["id"] == run["id"] and current["session_id"] == run["session_id"]
                     and _awaits_questions(current, task, pipeline, workspace["phase"] if workspace else None))
        if not available:
            self.store.expire_consultations(run["id"])
        try:
            snapshot = self._agent(run).read(run["session_id"])
        except (Rejected, Unavailable):
            self._lose_messages(run)
            return
        message = self._observe_messages(run, snapshot, stale=not available)
        if available and message and message["consultation"]:
            self._deliver_consultation(run, snapshot, message)

    def _deliver_consultation(self, run: dict, snapshot: CodexSnapshot, message: dict) -> None:
        latest = snapshot.latest
        # Чат, который ведёт задачу сам, начат в папке проекта, а не в рабочей копии.
        folders = {Path(run["cwd"])} | ({Path(run["tasks_dir"]).parent} if run["kind"] == "local" else set())
        if snapshot.state != "idle" or latest.state == "running" or snapshot.cwd not in folders:
            return
        # Служба могла смениться после последней сверки.
        checked = self._read_only_state(run["harness"])
        if checked in {None, "unavailable"} or not self.store.claim_message(message, latest.id, False):
            return
        if checked != "confirmed":
            self.store.update_message(message, "failed", detail=READ_ONLY_NOTICES[checked].format(agent=agent_name(run)))
            if self.on_change is not None:
                self.on_change()
            return
        session_id = run["session_id"]
        if not snapshot.loaded or not self.store.consultation_permissions(run["id"]):
            try:
                permissions = self._agent(run).consultation_permissions(session_id, _shared_folders(run))
                self.store.save_consultation_permissions(run["id"], permissions)
            except Rejected as exc:
                self.store.update_message(message, "failed", detail=str(exc))
                if self.on_change is not None:
                    self.on_change()
                return
            except Unavailable:
                self.store.update_message(message, "queued")
                return
        try:
            turn_id = self._agent(run).start_consultation(session_id, message, choice=_choice(run))
        except ChoiceRefused as exc:
            self.store.update_message(message, "failed", detail=f"Исполнитель не ответил. {exc} {CHOICE_RETURN}")
        except NotSent:
            self.store.update_message(message, "queued")
            return
        except Rejected as exc:
            self.store.update_message(message, "failed", detail=str(exc))
            # Проверка прошла, а ход отклонён: прежнему итогу верить нельзя.
            self.store.forget_read_only(run["harness"])
            self._read_only_state(run["harness"])
        except Unavailable:
            pass  # Исход неизвестен. Сначала сверяем историю исходной сессии.
        else:
            self.store.update_message(message, "verifying", turn_id)
        if self.on_change is not None:
            self.on_change()

    def _deliver_message(self, run: dict, snapshot: CodexSnapshot, message: dict) -> bool:
        tasks_dir = Path(run["tasks_dir"])
        task = parse_task(tasks_dir, run["task_id"])
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        if message["consultation"] or not _dialogue_controls(run, task, pipeline)["can_message"]:
            return False
        turn = snapshot.latest
        active = snapshot.active
        if active:
            if turn.state != "running" or not turn.id or snapshot.waiting:
                return False
        else:
            if (turn.state == "running"
                    or any(reply["state"] == "queued" for reply in self.store.pending_replies(run["id"]))):
                return False
            problem = self._environment_problem(run)
            if problem:
                if self.store.claim_message(message, turn.id, active):
                    self.store.update_message(message, "failed", detail=problem)
                    self.store.record_blocked(run["id"], problem, f"environment:{message['id']}")
                return False
            if not snapshot.loaded:
                try:
                    self._agent(run).load(run["session_id"])
                except (Rejected, Unavailable):
                    pass
                return False
            if snapshot.state != "idle":
                return False
        if not self.store.claim_message(message, turn.id, active):
            return False
        session_id = message["session_id"]
        if not active:
            message = {**message, "text": message["text"] + self.store.environment_note(run["id"], turn.id)}
        try:
            turn_id = self._agent(run).send_message(session_id, message, turn.id if active else None,
                                                    folders=_shared_folders(run), choice=_choice(run))
        except ChoiceRefused as exc:
            self.store.update_message(message, "queued")
            self._refuse_choice(run, str(exc))
            return True
        except (Rejected, NotSent):
            self.store.update_message(message, "queued")
            return False  # Состояние хода перечитывается при следующей итерации.
        except Unavailable:
            # Запрос мог дойти до Codex. Сначала ищем его в истории исходной сессии.
            if self.on_change is not None:
                self.on_change()
        else:
            self.store.update_message(message, "verifying", turn_id)
            if self.on_change is not None:
                self.on_change()
            if not active:
                self._update_state(run, "running", turn_id=turn_id, detail=None)
        return not active

    def _finish_stopped(self, run: dict, meta: dict, pipeline: Pipeline, outcome: str) -> bool:
        run_id = run["id"]
        status = meta.get("status", "")
        paused = stall_of(meta)["paused"]
        work = self.store.workspace(Path(run["tasks_dir"]), run["task_id"])
        if outcome == "completed" and status == _review_status(pipeline) and not paused:
            if run["kind"] == "conflict":
                if run["resolution"] and not run["question_id"]:
                    try:
                        if work["phase"] == "resolving":
                            tree = dispatch_git.finish_conflict(work)
                            self.store.change_workspace(
                                work, phase="accepted" if run["resolution"] == "reconciled" else "ready",
                                review_tree=tree, base=work["merge_tip"], source_commit=None,
                                merge_tip=None, integration_commit=None,
                            )
                    except (OSError, dispatch_git.WorkspaceError) as exc:
                        self._fail(run, str(exc))
                        return True
                    return self.store.worker_ready(run_id)
            elif ((work and work["phase"] in {"delivered", "confirmed", "cleaning", "integrated"})
                  or (run["queue_id"] is None and
                      (work is None or (work["phase"] not in DELIVERY_PHASES and work["review_tree"])))):
                if work and work["phase"] == "working":
                    self.store.change_workspace(work, phase="ready", detail=None)
                if self.store.worker_ready(run_id, observed=run):
                    return True
        if is_terminal(pipeline, status):
            if work and run["kind"] == "conflict":
                self.store.change_workspace(work, phase="conflict_blocked", detail="Карточка закрыта.")
            label = pipeline.label_of(status)
            detail = run["checks"] if run["kind"] == "discard" else None
            return self.store.finish_early(run_id, "closed", detail or f"Состояние задачи: {label}.")
        if paused:
            if work and run["kind"] == "conflict":
                self.store.change_workspace(work, phase="conflict_blocked", detail=paused)
            if run["kind"] == "development":
                return self.store.suspend(run, paused)
            return self.store.finish_early(run_id, "paused", paused)
        return False

    @staticmethod
    def _on_review(work: dict) -> bool:
        tasks_dir = Path(work["tasks_dir"])
        task = parse_task(tasks_dir, work["task_id"])
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        return bool(task and task["meta"].get("status") == _review_status(pipeline)
                    and not stall_of(task["meta"])["paused"])

    def _fail(self, run: dict, detail: str, *, environment: bool = False) -> None:
        self.store.fail(run["id"], detail, environment=environment)
        if run["kind"] == "conflict":
            work = self.store.workspace(Path(run["tasks_dir"]), run["task_id"])
            if work:
                self.store.change_workspace(work, phase="conflict_blocked", detail=detail)
        if self.on_change is not None:
            self.on_change()

    def _workspace_snapshot(self, work: dict) -> CodexSnapshot | None:
        """Снимок исходной сессии, если она всё ещё относится к этой папке."""
        run = self.store.workspace_run(work)
        session = _workspace_session(work, run)
        if not session:
            return None
        try:
            snapshot = self._agent(run).read(session, turns=False)
        except (Unavailable, Rejected):
            return None
        return snapshot if snapshot.cwd == Path(work["cwd"]) else None

    def _idle_server(self, work: dict) -> int | None:
        run = self.store.workspace_run(work)
        session = _workspace_session(work, run)
        return self._agent(run).idle_server(session, Path(work["cwd"])) if session else None

    def _cleanup_accepted(self, work: dict) -> None:
        snapshot = self._workspace_snapshot(work)
        if snapshot and snapshot.active:
            run = self.store.workspace_run(work)
            phase, detail = "cleaning", f"Очистка ждёт завершения хода {agent_name(run)} в исходной сессии."
        else:
            try:
                dispatch_git.cleanup(work, idle_server=lambda: self._idle_server(work)
                                     if snapshot and snapshot.state == "idle" and snapshot.loaded else None)
            except dispatch_git.CleanupPending as exc:
                phase, detail = "cleaning", str(exc)
            except PermissionError:
                phase, detail = "cleaning", dispatch_git.CLEANUP_BUSY_DETAIL
            except (dispatch_git.WorkspaceError, OSError) as exc:
                phase, detail = "integrated", str(exc)
            else:
                phase, detail = "integrated", None
        if (phase, detail) != (work["phase"], work["detail"]):
            if self.store.change_workspace(work, phase=phase, detail=detail) and self.on_change is not None:
                self.on_change()

    def _integrate(self, work: dict) -> None:
        phase = work["phase"]
        if phase == "cleaning":
            self._cleanup_accepted(work)
            return
        try:
            if phase == "applying":
                if not self._on_review(work):
                    # Process can die between advancing Git and recording the commit.
                    root = Path(work["tasks_dir"]).parent
                    applies = dispatch_git.git(root, "merge-base", "--is-ancestor",
                                               work["integration_commit"], work["target"], check=False)
                    if applies.returncode:
                        raise DispatchError("Карточка больше не находится на проверке.")
                dispatch_git.apply(work)
                _record_integration(work, legacy_acceptance=True)
                self.store.change_workspace(work, phase="cleaning", detail=None, record_acceptance=True)
            elif not self._on_review(work):
                raise DispatchError("Карточка больше не находится на проверке.")
            elif phase == "conflict":
                dispatch_git.open_conflict(work)
                self.store.enqueue_conflict(work)
            else:
                tip, source, merged_tree = dispatch_git.prepare(work)
                if merged_tree is None:
                    self.store.change_workspace(work, phase="conflict", merge_tip=tip, source_commit=source)
                elif merged_tree == dispatch_git.value(Path(work["cwd"]), "rev-parse", tip + "^{tree}"):
                    _record_integration({**work, "integration_commit": None}, legacy_acceptance=True)
                    self.store.change_workspace(work, phase="cleaning", detail=None, integration_commit=None,
                                                record_acceptance=True)
                else:
                    commit = dispatch_git.commit(Path(work["cwd"]), merged_tree, tip,
                                                 f"{work['task_id']}: принятые правки")
                    self.store.change_workspace(work, phase="applying", merge_tip=tip,
                                                source_commit=source, integration_commit=commit)
        except (DispatchError, dispatch_git.WorkspaceError, OSError) as exc:
            self.store.change_workspace(work, phase="conflict_blocked" if phase == "conflict" else "blocked",
                                        detail=str(exc))
        if self.on_change is not None:
            self.on_change()


class Process:
    """Общий дочерний процесс. Закрытый stdin означает остановку Taskmark."""

    def __init__(self):
        self.lock = Lock()
        self.child = None
        self.started_at = None
        self.on_change: Callable[[], None] | None = None

    def ensure(self) -> None:
        with self.lock:
            if self.child is not None and self.child.poll() is None:
                return
            if self.child is not None:
                self.child.stdin.close()
            self.child = Popen(
                [sys.executable, "-m", "backend.dispatch"], cwd=Path(__file__).resolve().parents[1],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=no_window_flags(),
            )
            self.started_at = event_time()
            Thread(target=self._listen, args=(self.child.stdout,), daemon=True).start()

    def service(self) -> dict:
        with self.lock:
            running = self.child is not None and self.child.poll() is None
            return {"running": running, "started_at": self.started_at if running else None}

    def _listen(self, stream) -> None:
        with stream:
            for line in stream:
                if line == CHANGE_SIGNAL and self.on_change is not None:
                    self.on_change()

    def reconcile(self) -> None:
        tasks_dirs = {project["tasks_dir"] for project in registry.list_projects().get("projects", [])}
        if (any(enabled(Path(tasks_dir)) for tasks_dir in tasks_dirs) or store.active() or store.active_queues()
                or store.pending_workspaces() or store.review_message_sessions()
                or any(map(_on_review, store.ready_runs()))
                or store.pending_lead_events()
                or any(work["tasks_dir"] in tasks_dirs for work in store.idle_workspaces())):
            self.ensure()
        else:
            self.stop()

    def stop(self) -> None:
        with self.lock:
            if self.child is None:
                return
            self.child.stdin.close()
            try:
                self.child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.child.terminate()
                self.child.wait(timeout=2)
            self.child = None
            self.started_at = None


process = Process()


def _lock_file(stream) -> None:
    stream.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def main() -> None:
    stop = Event()

    def watch_parent():
        sys.stdin.buffer.read()
        stop.set()

    Thread(target=watch_parent, daemon=True).start()
    def notify_change():
        sys.stdout.buffer.write(CHANGE_SIGNAL)
        sys.stdout.buffer.flush()

    worker = Worker(store, {name: adapter() for name, adapter in ADAPTERS.items()}, on_change=notify_change)
    collector = dispatch_usage.Collector(store, {name: adapter() for name, adapter in ADAPTERS.items()})
    observer = Worker(store, {name: adapter() for name, adapter in ADAPTERS.items()})

    def observe_leads():
        while not stop.is_set():
            try:
                observer.observe_leads()
            except (OSError, sqlite3.Error):
                pass
            stop.wait(3)

    def collect_usage():
        """Отдельный поток: чтение файлов сред не задерживает поручения."""
        while not stop.is_set():
            stop.wait(dispatch_usage.BREATH if collector.step() else dispatch_usage.PAUSE)

    store.path.parent.mkdir(parents=True, exist_ok=True)
    # При аварийном завершении Taskmark предыдущее дочернее выполнение ещё
    # может выходить из RPC. Второй процесс ждёт освобождения системной блокировки.
    with store.path.with_suffix(".lock").open("a+b") as lock:
        while not stop.is_set():
            try:
                _lock_file(lock)
            except OSError:
                stop.wait(0.5)
                continue
            break
        Thread(target=observe_leads, daemon=True).start()
        Thread(target=collect_usage, daemon=True).start()
        while not stop.is_set():
            try:
                worker.tick()
            except (OSError, sqlite3.Error):
                # Папку проекта или файлы могли менять в этот момент. Следующий
                # проход читает сохранённое состояние и повторяет только сверку.
                pass
            stop.wait(1.5)


if __name__ == "__main__":
    main()
