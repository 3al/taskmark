"""Один локальный диспетчер Codex и долговечное состояние поручений."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
from subprocess import Popen
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from backend import config, dispatch_codex, dispatch_git, registry
from backend.notes import LEGACY_NOTES_SECTION, NOTES_SECTION, append_note
from backend.proc import no_window_flags
from backend.requirements import confirm_requirements
from backend.stall import stall_details, stall_of
from backend.statuses import Pipeline, is_terminal, load_pipeline
from backend.task_parser import find_task_file, parse_task, replace_section, section_body


SETTING = "autonomy_enabled"
FINISHED_STATES = ("ready", "failed", "paused", "closed")
FINISHED = f"state IN {FINISHED_STATES}"
CHANGE_SIGNAL = b"changed\n"
LEAD_EVENTS = ("question", "ready", "blocked", "failed", "paused", "summary", "reply")
LEAD_ACTIONS = {"refresh", "resume", "return"}


class DispatchError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def enabled(tasks_dir: Path) -> bool:
    return config.stored_project_config(tasks_dir).get(SETTING) is True


def _review_status(pipeline: Pipeline) -> str | None:
    return "testing" if pipeline.has("testing") else pipeline.next_expected(pipeline.action("start"))


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.executescript(f"""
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
            """)
            if db.execute("PRAGMA user_version").fetchone()[0] < 3:
                # Бэкенд и дочерний диспетчер могут одновременно открыть старую базу.
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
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
                    db.execute("PRAGMA user_version = 3")
                db.commit()
            yield db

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
                events = db.execute("""
                    SELECT id, run_id, kind, text, question_id FROM dispatch_events
                    WHERE run_id = ? ORDER BY id
                """, (run["id"],))
                run["events"] = [dict(event, tasks_dir=run["tasks_dir"], task_id=task_id) for event in events]
                run["replies"] = [dict(reply) for reply in db.execute("""
                    SELECT * FROM dispatch_replies WHERE run_id = ? ORDER BY question_version
                """, (run["id"],))]
                action = db.execute("""
                    SELECT id, kind, state, detail, turn_id FROM dispatch_lead_actions
                    WHERE run_id = ? ORDER BY rowid DESC LIMIT 1
                """, (run["id"],)).fetchone()
                run["lead_action"] = dict(action) if action else None
            return run

    def accept_reply(self, tasks_dir: Path, task_id: str, run_id: int, session_id: str,
                     question_id: str, version: int, source: str, request_id: str, text: str,
                     refusal: DispatchError | None) -> dict:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? AND id = ?
            """, (str(tasks_dir), task_id, run_id)).fetchone()
            if not run or run["session_id"] != session_id or run["harness"] != "codex":
                raise DispatchError("Адрес поручения или сессии Codex изменился.")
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
            return reply

    def pending_replies(self, run_id: int) -> list[dict]:
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM dispatch_replies WHERE run_id = ? AND state IN ('queued', 'verifying')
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

    def active(self) -> list[dict]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT * FROM dispatch_runs WHERE NOT ({FINISHED}) ORDER BY id
            """)]

    def board_markers(self, tasks_dir: Path) -> dict[str, tuple[str, bool]]:
        if not self.path.is_file():
            return {}
        with self.connection() as db:
            return {row["task_id"]: (row["state"], bool(row["has_question"])) for row in db.execute(f"""
                SELECT task_id, state, question_id IS NOT NULL AND NOT ({FINISHED}) AS has_question
                FROM dispatch_runs
                WHERE id IN (SELECT MAX(id) FROM dispatch_runs WHERE tasks_dir = ? GROUP BY task_id)
                  AND (state IN ('ready', 'running') OR (question_id IS NOT NULL AND NOT ({FINISHED})))
            """, (str(tasks_dir),))}

    @staticmethod
    def _active_in(db, tasks_dir: Path, task_id: str) -> dict | None:
        row = db.execute(f"""
            SELECT * FROM dispatch_runs WHERE (tasks_dir = ? OR cwd = ?) AND NOT ({FINISHED})
            AND (kind <> 'discard' OR task_id = ?)
            ORDER BY (task_id = ?) DESC, id LIMIT 1
        """, (str(tasks_dir), str(tasks_dir.parent), task_id, task_id)).fetchone()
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

    def enqueue(self, tasks_dir: Path, task_id: str, source: str, text: str, context: str,
                constraints: str, work: dict, *, local: bool = False) -> dict:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = self._active_in(db, tasks_dir, task_id)
            if existing:
                return existing
            item = db.execute("""
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, source_session_id,
                                           request, context, constraints, state, session_id, kind)
                VALUES (?, ?, ?, 'codex', ?, ?, ?, ?, ?, ?, ?)
            """, (str(tasks_dir), task_id, work["cwd"], source, text, context, constraints,
                  "running" if local else "queued", source if local else None,
                  "local" if local else "development"))
            return dict(db.execute("SELECT * FROM dispatch_runs WHERE id = ?", (item.lastrowid,)).fetchone())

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

    def prepare_workspace(self, tasks_dir: Path, task_id: str) -> dict:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            work = self._workspace(db, tasks_dir, task_id)
            if work is None:
                configured = config.load_project_config(tasks_dir).get("integration_branch")
                key = f"{task_id}-{uuid4().hex[:12]}"
                cwd, target, base = dispatch_git.plan(tasks_dir, (configured or "").strip(), key)
                db.execute("""
                    INSERT INTO dispatch_workspaces (tasks_dir, task_id, cwd, branch, base, target)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (str(tasks_dir), task_id, str(cwd), f"taskmark/{key}", base, target))
                # После аварии повтор узнает выданные Git-ветку и путь.
                db.commit()
                db.execute("BEGIN IMMEDIATE")
                work = self._workspace(db, tasks_dir, task_id)
            if work["phase"] not in DELIVERY_PHASES | {"working", "ready", "blocked"}:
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
            return work

    def change_workspace(self, work: dict, **fields) -> bool:
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.connection() as db:
            item = db.execute(f"""
                UPDATE dispatch_workspaces SET {assignments}
                WHERE tasks_dir = ? AND task_id = ? AND phase = ?
            """, (*fields.values(), work["tasks_dir"], work["task_id"], work["phase"]))
            return item.rowcount > 0

    def pending_workspaces(self) -> list[dict]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM dispatch_workspaces
                WHERE phase IN ('accepted', 'applying', 'conflict', 'cleaning')
                ORDER BY tasks_dir, task_id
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
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, source_session_id,
                                           request, session_id, prior_turn_id, kind)
                VALUES (?, ?, ?, 'codex', ?, ?, ?, ?, 'discard')
            """, (tasks_dir, task_id, work["cwd"], previous["source_session_id"], reason,
                  previous["session_id"] if reusable else None, previous["turn_id"] if reusable else None))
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
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, source_session_id,
                                           request, context, constraints, session_id, prior_turn_id, kind)
                VALUES (?, ?, ?, 'codex', ?, ?, ?, ?, ?, ?, 'conflict')
            """, (str(tasks_dir), task_id, work["cwd"], row["source_session_id"],
                  row["request"], row["context"], row["constraints"],
                  row["session_id"] if reusable else None, row["turn_id"] if reusable else None))
            db.execute("""
                UPDATE dispatch_workspaces SET phase = 'resolving', detail = NULL
                WHERE tasks_dir = ? AND task_id = ? AND phase = 'conflict'
            """, (str(tasks_dir), task_id))
            return True

    def update(self, run_id: int, **fields) -> bool:
        # Имена столбцов задаёт только диспетчер. Полученные данные идут параметрами.
        assignments = ", ".join(f"{field} = ?" for field in fields)
        with self.connection() as db:
            item = db.execute(f"UPDATE dispatch_runs SET {assignments} WHERE id = ? AND NOT ({FINISHED})",
                              (*fields.values(), run_id))
            return item.rowcount > 0

    @staticmethod
    def _event(db, run_id: int, kind: str, text: str, question_id: str | None = None,
               request_id: str | None = None) -> int:
        event_id = db.execute("""
            INSERT INTO dispatch_events (run_id, kind, text, question_id, request_id)
            VALUES (?, ?, ?, ?, ?)
        """, (run_id, kind, text, question_id, request_id)).lastrowid
        if kind in LEAD_EVENTS:
            db.execute("""
                INSERT INTO dispatch_lead_delivery (event_id)
                SELECT ? FROM dispatch_runs WHERE id = ? AND source_session_id IS NOT NULL
                    AND source_session_id IS NOT session_id AND kind = 'development'
            """, (event_id, run_id))
        return event_id

    @staticmethod
    def _lead_events(db, where: str, args: tuple) -> list[dict]:
        return [dict(row) for row in db.execute(f"""
            SELECT event.id, event.run_id, event.kind, event.text, event.question_id,
                   run.source_session_id, run.session_id, run.tasks_dir, run.task_id, run.cwd,
                   delivery.state AS delivery,
                   reply.source AS reply_source, reply.state AS reply_state,
                   reply.question_version AS reply_version
            FROM dispatch_lead_delivery delivery JOIN dispatch_events event ON event.id = delivery.event_id
            JOIN dispatch_runs run ON run.id = event.run_id
            LEFT JOIN dispatch_replies reply ON event.kind = 'reply' AND reply.id = event.request_id
            WHERE ({where}) AND (event.kind <> 'question' OR event.id = run.question_version)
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
                run.tasks_dir = ? AND run.source_session_id = ? AND delivery.state IN ('queued', 'inbox')
            """, (str(tasks_dir), source))
            db.executemany("UPDATE dispatch_lead_delivery SET state = 'inbox' WHERE event_id = ?",
                           ((event["id"],) for event in events))
            return events

    def move_lead_event(self, event_id: int, before: str, after: str) -> bool:
        with self.connection() as db:
            item = db.execute("UPDATE dispatch_lead_delivery SET state = ? WHERE event_id = ? AND state = ?",
                              (after, event_id, before))
            return bool(item.rowcount)

    def seen_lead_event(self, tasks_dir: Path, task_id: str, source: str, event_id: int) -> None:
        with self.connection() as db:
            item = db.execute("""
                UPDATE dispatch_lead_delivery SET state = 'seen' WHERE event_id = ?
                AND state IN ('inbox', 'seen') AND event_id IN (
                    SELECT event.id FROM dispatch_events event JOIN dispatch_runs run ON run.id = event.run_id
                    WHERE run.tasks_dir = ? AND run.task_id = ? AND run.source_session_id = ?
                )
            """, (event_id, str(tasks_dir), task_id, source))
            if not item.rowcount:
                raise DispatchError("Событие отсутствует во входящих этого ведущего чата.", 404)

    def queue_lead_action(self, run: dict, kind: str, text: str, request_id: str, stage: str,
                          pipeline: Pipeline) -> dict:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("""
                SELECT * FROM dispatch_runs WHERE tasks_dir = ? AND task_id = ? ORDER BY id DESC LIMIT 1
            """, (run["tasks_dir"], run["task_id"])).fetchone()
            if latest["id"] != run["id"]:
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
            pending = db.execute(f"""
                SELECT {fields} FROM dispatch_lead_actions WHERE run_id = ?
                AND (state IN ('queued', 'verifying') OR (kind = 'refresh' AND state = 'started'))
                ORDER BY rowid DESC LIMIT 1
            """, (run["id"],)).fetchone()
            if pending:
                if pending["kind"] == kind and (kind != "return" or pending["text"] == text):
                    return dict(pending)
                raise DispatchError("Для поручения уже ждёт выполнения другой запрос.")
            if kind == "return" and (run["state"] != "ready" or stage != _review_status(pipeline)):
                raise DispatchError("Замечания можно передать после сдачи задачи на проверку.")
            if kind == "resume" and (run["state"] in {"ready", "closed", "paused"}
                                     or stage not in {pipeline.action("start"), pipeline.action("pick")}):
                raise DispatchError("Возобновить можно прерванное или действующее поручение на рабочем этапе.")
            if kind == "refresh" and run["state"] in FINISHED_STATES:
                raise DispatchError("У завершившего работу исполнителя доступна сохранённая сводка.")
            self._active_in(db, Path(run["tasks_dir"]), run["task_id"])
            action_id = uuid4().hex
            db.execute("""
                INSERT INTO dispatch_lead_actions (id, run_id, kind, request_id, text, prior_state)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (action_id, run["id"], kind, request_id, text, run["state"]))
            if run["state"] in FINISHED_STATES:
                db.execute("UPDATE dispatch_runs SET state = 'reconcile', detail = NULL WHERE id = ?", (run["id"],))
            return dict(db.execute(f"SELECT {fields} FROM dispatch_lead_actions WHERE id = ?",
                                   (action_id,)).fetchone())

    def active_lead_action(self, run_id: int) -> dict | None:
        with self.connection() as db:
            row = db.execute("""
                SELECT * FROM dispatch_lead_actions WHERE run_id = ? AND state IN ('queued', 'verifying', 'started')
                ORDER BY rowid DESC LIMIT 1
            """, (run_id,)).fetchone()
            return dict(row) if row else None

    def update_lead_action(self, action: dict, state: str, turn_id: str | None = None,
                           detail: str | None = None) -> bool:
        with self.connection() as db:
            item = db.execute("""
                UPDATE dispatch_lead_actions SET state = ?, turn_id = ?, detail = ?
                WHERE id = ? AND state = ?
            """, (state, turn_id, detail, action["id"], action["state"]))
            if item.rowcount and state == "failed":
                if action["prior_state"] in FINISHED_STATES:
                    db.execute("UPDATE dispatch_runs SET state = ?, detail = ? WHERE id = ?",
                               (action["prior_state"], detail, action["run_id"]))
                self._event(db, action["run_id"], "blocked", detail)
            if item.rowcount and state == "started" and action["kind"] == "return":
                db.execute("UPDATE dispatch_runs SET checks = NULL WHERE id = ?", (action["run_id"],))
                db.execute("""
                    UPDATE dispatch_workspaces SET phase = 'published', detail = NULL
                    WHERE phase = 'delivered' AND (tasks_dir, task_id) IN (
                        SELECT tasks_dir, task_id FROM dispatch_runs WHERE id = ?
                    )
                """, (action["run_id"],))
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

    def open_question(self, run_id: int, text: str, request_id: str = "") -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute(f"""
                SELECT question, question_id FROM dispatch_runs WHERE id = ? AND NOT ({FINISHED})
            """, (run_id,)).fetchone()
            if run is None:
                raise DispatchError("Поручение уже завершено.")
            if request_id:
                previous = db.execute("""
                    SELECT text FROM dispatch_events WHERE run_id = ? AND kind = 'question' AND request_id = ?
                """, (run_id, request_id)).fetchone()
                if previous is not None:
                    if previous["text"] != text:
                        raise DispatchError("Этот идентификатор уже использован для другого вопроса.")
                    return
            elif run["question"] == text:
                return
            question_id = run["question_id"] or uuid4().hex
            version = self._event(db, run_id, "question", text, question_id, request_id or None)
            self._expire_queued_replies(db, run_id)
            db.execute("""
                UPDATE dispatch_runs SET question = ?, question_id = ?, question_version = ?
                WHERE id = ?
            """, (text, question_id, version, run_id))

    def fail(self, run_id: int, detail: str) -> None:
        with self.connection() as db:
            item = db.execute(f"""
                UPDATE dispatch_runs SET state = 'failed', detail = ?
                WHERE id = ? AND NOT ({FINISHED})
            """, (detail, run_id))
            if item.rowcount:
                self._expire_queued_replies(db, run_id)
                self._event(db, run_id, "blocked", detail)

    def worker_ready(self, run_id: int) -> bool:
        with self.connection() as db:
            item = db.execute(f"""
                UPDATE dispatch_runs SET state = 'ready', detail = NULL
                WHERE id = ? AND checks IS NOT NULL AND question_id IS NULL AND NOT ({FINISHED})
            """, (run_id,))
            if not item.rowcount:
                return False
            checks = db.execute("SELECT checks FROM dispatch_runs WHERE id = ?", (run_id,)).fetchone()["checks"]
            summary = db.execute("""
                SELECT text FROM dispatch_events WHERE run_id = ? AND kind = 'result'
                AND id > COALESCE((SELECT MAX(id) FROM dispatch_events WHERE run_id = ? AND kind = 'ready'), 0)
                ORDER BY id DESC LIMIT 1
            """, (run_id, run_id)).fetchone()
            self._event(db, run_id, "ready", f"{summary['text']}\n\n{checks}" if summary else checks)
            return True

    def record_result(self, run_id: int, text: str) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("""
                SELECT kind, text FROM dispatch_events WHERE run_id = ? AND kind IN ('ready', 'result')
                ORDER BY id DESC LIMIT 1
            """, (run_id,)).fetchone()
            if not latest or (latest["kind"], latest["text"]) != ("result", text):
                self._event(db, run_id, "result", text)

    def record_blocked(self, run_id: int, text: str, request_id: str) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("""
                SELECT text FROM dispatch_events WHERE run_id = ? AND kind = 'blocked' AND request_id = ?
            """, (run_id, request_id)).fetchone()
            if not previous:
                self._event(db, run_id, "blocked", text, request_id=request_id)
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

    def resolve(self, run_id: int, question_id: str, question_version: int | None) -> None:
        with self.connection() as db:
            item = db.execute(f"""
                UPDATE dispatch_runs SET question = NULL, question_id = NULL, question_version = NULL
                WHERE id = ? AND question_id = ? AND question_version IS ? AND NOT ({FINISHED})
            """, (run_id, question_id, question_version))
            if not item.rowcount:
                raise DispatchError("Открытый вопрос уже изменился.")
            self._expire_queued_replies(db, run_id)


store = Store(config.GLOBAL_DIR / "dispatch.sqlite3")
_delivery_lock = Lock()
DELIVERY_PHASES = {
    "delivery_staging", "delivery_opening", "delivery_conflict", "prepared", "publishing", "published",
    "delivered", "confirmed",
}


def snapshot(run: dict | None) -> dict | None:
    if not run:
        return None
    state = run["state"]
    if state in {"idle", "input"} and run["question"]:
        state = "waiting"
    return {"state": state, "run_id": run["id"], **{key: run[key] for key in (
        "harness", "cwd", "session_id", "source_session_id", "question_id", "question_version", "kind",
        "question", "checks", "detail",
    )}}


def status(tasks_dir: Path, task_id: str) -> dict:
    run = store.find(tasks_dir, task_id, with_events=True)
    work = workspace_status(tasks_dir, task_id)
    if run is None:
        return {"dispatch": None, "workspace": work}
    return {"workspace": work, "dispatch": {**snapshot(run), **{key: run[key] for key in (
        "request", "context", "constraints", "events", "replies", "lead_action",
    )}, "summary": next((event for event in reversed(run["events"]) if event["kind"] == "summary"), None),
        "result": next((event for event in reversed(run["events"]) if event["kind"] == "ready"), None)}}


def lead_payload(event: dict) -> dict:
    card = find_task_file(Path(event["tasks_dir"]), event["task_id"])
    payload = {key: event[key] for key in
               ("id", "run_id", "kind", "text", "tasks_dir", "task_id", "cwd", "session_id")}
    payload["card"] = str(card) if card else None
    if event["kind"] == "question":
        payload.update(question_id=event["question_id"], question_version=event["id"])
    elif event["kind"] == "reply":
        payload.update(source=event["reply_source"], state=event["reply_state"],
                       question_version=event["reply_version"])
    return payload


def lead_command(tasks_dir: Path, task_id: str, source: str, operation: str,
                 text: str, request_id: str, event_id: int | None) -> dict:
    if not source:
        raise DispatchError("Откройте ведущий чат Codex в папке проекта.", 403)
    if operation == "inbox":
        return {"events": [lead_payload(event) for event in store.read_inbox(tasks_dir, source)]}
    if operation == "seen":
        if not event_id:
            raise DispatchError("Укажите идентификатор события.", 400)
        store.seen_lead_event(tasks_dir, task_id, source, event_id)
        return {"ok": True}
    run = store.find(tasks_dir, task_id)
    if not run or run["source_session_id"] != source or run["kind"] != "development":
        raise DispatchError("Команда доступна в исходном ведущем чате поручения.", 403)
    if not run["session_id"]:
        raise DispatchError("Сессия исполнителя ещё не открылась. Проверьте состояние поручения.")
    if not request_id.strip() or (operation == "return" and not text.strip()):
        raise DispatchError("Укажите идентификатор запроса, а при возврате также замечания.", 400)
    task = parse_task(tasks_dir, task_id)
    if not task or stall_of(task["meta"])["paused"]:
        raise DispatchError("Карточка отсутствует или задача на паузе.")
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    with _delivery_lock:
        work = store.workspace(tasks_dir, task_id)
        if not work or not Path(run["cwd"]).is_dir() or work["cwd"] != run["cwd"]:
            raise DispatchError("Исходная рабочая папка исполнителя недоступна.")
        if operation == "return" and work["phase"] in {"confirmed", "cleaning", "integrated"}:
            raise DispatchError("Рабочая версия уже принята.")
        action = store.queue_lead_action(run, operation, text.strip(), request_id.strip(),
                                         task["meta"].get("status", ""), pipeline)
    try:
        process.ensure()
    except OSError:
        pass  # Запрос сохранён и доступен после восстановления диспетчера.
    return {"action": action, **status(tasks_dir, task_id)}


def _workspace_session(work: dict, run: dict | None) -> str | None:
    if run and run["harness"] == "codex" and run["cwd"] == work["cwd"]:
        return run["session_id"]
    return None


def workspace_status(tasks_dir: Path, task_id: str) -> dict | None:
    work = store.workspace(tasks_dir, task_id)
    if work is None:
        return None
    result = {key: work[key] for key in ("cwd", "branch", "phase", "detail", "integration_commit")}
    if work["phase"] in {"cleaning", "integrated"}:
        session = _workspace_session(work, store.find(tasks_dir, task_id))
        if session:
            result["session_id"] = session
    return result


def visible_state(tasks_dir: Path, task_id: str, *, task_status: str | None = None,
                  pipeline: Pipeline | None = None) -> dict | None:
    try:
        record = store.find(tasks_dir.resolve(), task_id, with_events=True)
        run = snapshot(record)
        if not run or run["state"] != "ready":
            if run and run["state"] not in FINISHED_STATES:
                # Версия вопроса также задаёт место пары реплик в диалоге.
                replies = {reply["question_version"]: reply for reply in record["replies"]}
                dialogue = []
                for event in record["events"]:
                    if event["kind"] == "question":
                        version = event["id"]
                        dialogue.append({"kind": "question", "id": version, "text": event["text"]})
                        if version in replies:
                            reply = replies[version]
                            dialogue.append({"kind": "reply", **{key: reply[key] for key in
                                             ("id", "text", "state", "question_version")}})
                # В старых базах открытый вопрос мог предшествовать журналу.
                if run["question"] and not any(entry["id"] == run["question_version"] for entry in dialogue):
                    dialogue.append({"kind": "question", "id": run["question_version"], "text": run["question"]})
                run["dialogue"] = dialogue
            return run
        if task_status is None:
            task = parse_task(tasks_dir, task_id)
            task_status = task["meta"].get("status", "") if task else ""
        pipeline = pipeline or load_pipeline(config.load_project_config(tasks_dir))
        return run if task_status == _review_status(pipeline) else None
    except (OSError, sqlite3.Error):
        return None


def send_reply(tasks_dir: Path, task_id: str, run_id: int | None, session_id: str,
               question_id: str, version: int | None, source: str, request_id: str, text: str) -> dict:
    if not (run_id and session_id and question_id and version):
        raise DispatchError("Укажите поручение, сессию и актуальную версию вопроса.", 400)
    if not (request_id.strip() and text.strip()) or source not in {"board", "lead", "telegram"}:
        raise DispatchError("Укажите текст, источник и идентификатор запроса.", 400)
    refusal = None
    task = parse_task(tasks_dir, task_id)
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    if not task or is_terminal(pipeline, task["meta"].get("status", "")) or stall_of(task["meta"])["paused"]:
        refusal = DispatchError("Поручение закрыто или приостановлено.")
    elif source == "board" and not enabled(tasks_dir):
        refusal = DispatchError("Автономный режим Codex выключен.", 403)
    reply = store.accept_reply(tasks_dir, task_id, run_id, session_id, question_id, version,
                               source, request_id, text.strip(), refusal)
    try:
        process.ensure()
    except OSError:
        # Запись уже принята. Диспетчер доставит её, когда снова запустится.
        pass
    return {"reply": reply}


def annotate_board(tasks_dir: Path, board: dict, pipeline: Pipeline) -> None:
    try:
        markers = store.board_markers(tasks_dir.resolve())
    except (OSError, sqlite3.Error):
        return
    if not markers:
        return
    review = _review_status(pipeline)
    for column in board["columns"]:
        for group in column["groups"]:
            for task in group["tasks"]:
                state, has_question = markers.get(task["id"], (None, False))
                if state == "running":
                    task["dispatch_running"] = True
                if has_question:
                    task["dispatch_question"] = True
                if state == "ready" and column["status"] == review:
                    task["dispatch_ready"] = True


def _task_for_start(tasks_dir: Path, task_id: str, *, returning: bool = False,
                    pipeline: Pipeline | None = None) -> dict:
    task = parse_task(tasks_dir, task_id)
    if not task or task["meta"].get("id") != task_id:
        raise DispatchError(f"Задача {task_id} не найдена.", 404)
    pipeline = pipeline or load_pipeline(config.load_project_config(tasks_dir))
    meta = task["meta"]
    allowed = {pipeline.action("pick"), pipeline.action("start")}
    if returning:
        allowed.add(_review_status(pipeline))
    if meta.get("status") not in allowed:
        raise DispatchError("Поручение можно дать задаче из очереди или рабочего статуса.")
    stalled = stall_details(tasks_dir, meta, pipeline)
    for blocker in stalled["blocked_by_tasks"]:
        if blocker["cancelled"]:
            continue
        work = store.workspace(tasks_dir, blocker["id"])
        if work and work["phase"] not in {"published", "delivered", "confirmed", "integrated", "cleaning"}:
            raise DispatchError(f"Задача {task_id} ждёт интеграции {blocker['id']}.")
    if stalled["stalled"] and not stalled["stale"]:
        raise DispatchError(f"Задача {task_id} на паузе или ждёт снятия блокировки.")
    return task


def submit(tasks_dir: Path, task_id: str, source: str, text: str, *, local: bool = False,
           context: str = "", constraints: str = "", allowed_task_id: str = "") -> dict:
    if allowed_task_id and task_id != allowed_task_id:
        raise DispatchError(f"Поручение выходит за границы работы. Согласована задача {allowed_task_id}.")
    run = store.active_in(tasks_dir, task_id)
    work = store.workspace(tasks_dir, task_id)
    if run is None:
        if work is None and not enabled(tasks_dir):
            return {"route": "local"}
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        task = _task_for_start(tasks_dir, task_id, returning=local and work is not None, pipeline=pipeline)
        # Задача в работе без выделенной копии ведётся в основной папке.
        if work is None and task["meta"].get("status") == pipeline.action("start"):
            return {"route": "local"}
        if not source or not dispatch_codex.trusted(tasks_dir.parent):
            raise DispatchError("Для поручения откройте Codex в доверенной папке проекта.")
        try:
            work = store.prepare_workspace(tasks_dir, task_id)
            run = store.enqueue(tasks_dir, task_id, source, text, context, constraints, work, local=local)
        except (OSError, dispatch_git.WorkspaceError) as exc:
            raise DispatchError(f"Не удалось выделить рабочую папку. {exc}") from exc
    if source and run["session_id"] == source:
        if work is not None:
            try:
                process.ensure()
            except OSError as exc:
                raise DispatchError("Рабочая папка сохранена. Диспетчер недоступен.", 503) from exc
            return {"route": "local", "cwd": work["cwd"], "branch": work["branch"]}
        return {"route": "local"}  # Поручение, выданное до появления рабочих копий.
    try:
        process.ensure()
    except OSError as exc:
        raise DispatchError("Поручение сохранено. Диспетчер недоступен, проверьте карточку.", 503) from exc
    return {"route": "dispatcher", "dispatch": snapshot(run)}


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
    store.change_workspace(work, phase=next_phase, detail=None)
    return {"workspace": workspace_status(tasks_dir, task_id)}


def _ensure_integration_worker() -> None:
    try:
        process.ensure()
    except OSError as exc:
        raise DispatchError("Диспетчер недоступен. Повторите действие.", 503) from exc


def check_handoff(tasks_dir: Path, task_id: str, target: str, pipeline: Pipeline | None = None) -> None:
    pipeline = pipeline or load_pipeline(config.load_project_config(tasks_dir))
    review = _review_status(pipeline)
    if not review or (target != review and (target not in pipeline.forward(review) or pipeline.is_offramp(target))):
        return
    task = parse_task(tasks_dir, task_id)
    if not task:
        return
    stage = task["meta"].get("status", "")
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


def _record_delivery(work: dict) -> None:
    record = dict(work)
    if work["integration_commit"] == work["merge_tip"]:
        record["integration_commit"] = None
    _record_integration(record)
    store.change_workspace(work, phase="published", detail=None)


def _publish_delivery(work: dict, run: dict) -> None:
    if work["phase"] == "published":
        return
    if work["phase"] not in {"prepared", "publishing"} or not run["checks"]:
        raise DispatchError("Сначала подготовьте и проверьте объединённый результат.")
    if dispatch_git.snapshot(work) != work["review_tree"]:
        raise DispatchError("Правки изменились после подготовки. Повторите подготовку и проверки.")
    if work["phase"] == "prepared":
        store.change_workspace(work, phase="publishing", detail=None)
        work = {**work, "phase": "publishing"}
    dispatch_git.apply(work)
    _record_delivery(work)


def _set_delivery_ready(work: dict, run: dict, text: str) -> None:
    if work["phase"] == "delivered":
        return
    if work["phase"] != "published" or not text or not run["checks"]:
        raise DispatchError("Укажите, где и как проверить подготовленную рабочую версию.")
    root = Path(work["tasks_dir"]).parent
    if dispatch_git.head(root, work["target"]) != work["integration_commit"]:
        raise DispatchError("Интеграционная ветка изменилась. Подготовьте версию заново.")
    if (dispatch_git.registered_worktrees(root).get(work["target"]) == root
            and dispatch_git.value(root, "status", "--porcelain", "--untracked-files=no")):
        raise DispatchError("В интеграционной рабочей папке изменились отслеживаемые файлы.")
    store.update(run["id"], checks=f"{run['checks']}\n{text}")
    store.change_workspace(work, phase="delivered", detail=text)


def delivery_command(tasks_dir: Path, task_id: str, source: str, operation: str, text: str) -> dict:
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
                if work["phase"] == "confirmed":
                    return status(tasks_dir, task_id)
                if work["phase"] != "delivered" or stage != review or not text:
                    raise DispatchError("Подтверждается готовая рабочая версия на этапе проверки.")
                decision = " ".join(text.split())
                notes = section_body(task["body"], NOTES_SECTION) or section_body(task["body"], LEGACY_NOTES_SECTION) or ""
                if not any(line.endswith((" · " + decision, " — " + decision)) for line in notes.splitlines()):
                    append_note(Path(tasks_dir) / task["file"], decision, "человек")
                store.change_workspace(work, phase="confirmed")
            elif work["phase"] in {"confirmed", "integrated"} and review and stage in pipeline.forward(review):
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
                _prepare_delivery(work, run)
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
    if operation == "question":
        store.open_question(run["id"], text.strip(), request_id)
    elif operation == "resolve":
        task = parse_task(tasks_dir, task_id)
        body = task["body"] if task else ""
        notes = section_body(body, NOTES_SECTION) or section_body(body, LEGACY_NOTES_SECTION) or ""
        decision = " ".join(text.split())
        if not any(line.split(" · ", 2)[-1] == decision for line in notes.splitlines()):
            raise DispatchError("Сначала запишите принятое решение в комментарий задачи.")
        store.resolve(run["id"], question_id, question_version)
    elif operation == "summary":
        store.record_summary(run["id"], request_id, text.strip())
    elif operation == "result":
        store.record_result(run["id"], text.strip())
    elif operation == "blocked":
        if not request_id:
            raise DispatchError("Укажите идентификатор сообщения о блокировке.", 400)
        store.record_blocked(run["id"], text.strip(), request_id)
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
            else:
                store.change_workspace(work, review_tree=tree)
        if not store.update(run["id"], checks=text.strip()):
            raise DispatchError("Поручение уже завершено.")
    elif operation in {"reconciled", "recheck"}:
        if run["kind"] != "conflict" or run["question_id"]:
            raise DispatchError("Завершить можно разбор конфликта без открытых вопросов.")
        if not store.update(run["id"], checks=text.strip(), resolution=operation):
            raise DispatchError("Поручение уже завершено.")
    elif operation == "cleanup_report":
        if run["kind"] != "discard" or not store.update(run["id"], checks=text.strip()):
            raise DispatchError("Команда доступна действующему исполнителю очистки.")
    return {"dispatch": snapshot(store.find(tasks_dir, task_id))}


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
            f"Если нужно выбрать поведение, сохрани вопрос через `py {command} question {task_id} "
            '"текст" --request-id ID`. После ответа запиши его дословно в комментарии и закрой '
            f"вопрос через `py {command} resolve {task_id}` с текущими ID и версией. "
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
        f"Перед вопросом сохрани его командой `py {command} question {task_id} \"текст\" --request-id ID`. "
        "Для каждого вопроса или уточнения используй новый ID, при повторе команды используй тот же ID. "
        "Задай вопрос обычной репликой в этой сессии. "
        "Решения в границах поручения принимай самостоятельно и значимое записывай в карточку. "
        f"Если работа встала, сохрани причину для ведущего через `py {command} blocked {task_id} "
        '"причина" --request-id ID`. '
        f"Открытый вопрос можно прочитать через `py {command} status {task_id}`. "
        "Если нужен встречный вопрос, сохрани его текст той же командой question. "
        "Когда пользователь действительно принял решение, запиши дословную строку в комментарий задачи "
        f"и вызови `py {command} resolve {task_id} \"та же строка\" --question-id ID --question-version ВЕРСИЯ`, "
        "взяв question_id и question_version из текущего состояния. "
        f"После успешных проверок перед сдачей запиши их результат через `py {command} checked {task_id} \"проверки\"`. "
        f"Перед сменой статуса на Testing запиши короткий итог для ведущего через "
        f"`py {command} result {task_id} \"что сделано и что осталось проверить\"`. "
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


class Worker:
    def __init__(self, state: Store, codex: dispatch_codex.Codex,
                 on_change: Callable[[], None] | None = None):
        self.store = state
        self.codex = codex
        self.on_change = on_change
        self.discard_retry: dict[tuple[str, str], float] = {}

    def tick(self) -> None:
        for work in self.store.pending_workspaces():
            if not _is_offramp(work):
                self._integrate(work)
        for run in self.store.active():
            if run["state"] == "queued":
                self._start(run)
            else:
                self._observe(run)
        self._deliver_lead_events()
        for work in self.store.idle_workspaces():
            if _is_offramp(work) and registry.find_project(Path(work["tasks_dir"])):
                self._discard_cancelled(work)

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

    def _start(self, run: dict) -> None:
        run_id = run["id"]
        cwd = Path(run["cwd"])
        tasks_dir = Path(run["tasks_dir"])
        conflict = run["kind"] == "conflict"
        work = self.store.workspace(tasks_dir, run["task_id"])
        try:
            if not registry.find_project(tasks_dir) or not dispatch_codex.trusted(tasks_dir.parent):
                raise DispatchError("Проект должен быть зарегистрирован и доверен в Codex.")
            if work:
                dispatch_git.verify(work)
            if run["kind"] == "discard":
                if not work or work["phase"] != "discard_blocked" or not _is_offramp(work):
                    raise DispatchError("Карточка больше не ждёт очистки после отмены.")
            elif conflict:
                if not work or work["phase"] != "resolving" or not self._on_review(work):
                    raise DispatchError("Карточка больше не ждёт разрешения конфликта.")
            else:
                _task_for_start(tasks_dir, run["task_id"])
            session = run["session_id"]
            if session:
                if self.codex.read(session).get("status", {}).get("type") == "notLoaded":
                    self.codex.resume_thread(session)
            else:
                session = self.codex.start_thread(cwd)
        except (DispatchError, dispatch_git.WorkspaceError) as exc:
            self._fail(run, str(exc))
            return
        except (dispatch_codex.Rejected, dispatch_codex.Unavailable):
            self._fail(run, "Не удалось открыть сессию в локальном Codex App Server.")
            return
        # Запись до отправки сохраняет инвариант при выключении процесса и при
        # потере ответа. Восстановление читается только через thread/read.
        self.store.update(run_id, state="starting", session_id=session, detail=None)
        try:
            turn_id = self.codex.start_turn(session, _prompt(run))
        except dispatch_codex.Rejected:
            self._fail(run, "Codex отклонил запуск хода.")
        except dispatch_codex.Unavailable:
            self.store.update(run_id, state="reconcile", detail="Сверяем запуск с сессией Codex.")
        else:
            self._update_state(run, "running", turn_id=turn_id)

    def _update_state(self, run: dict, state: str, **fields) -> None:
        updated = self.store.update(run["id"], state=state, **fields)
        if updated and (state == "running") != (run["state"] == "running") and self.on_change is not None:
            self.on_change()

    def _observe(self, run: dict) -> None:
        run_id = run["id"]
        try:
            thread = self.codex.read(run["session_id"])
        except dispatch_codex.Rejected as exc:
            action = self.store.active_lead_action(run_id)
            if action and action["state"] == "queued":
                self.store.update_lead_action(action, "failed", detail=f"Codex не открыл исходную сессию. {exc}")
            self._update_state(run, "reconcile", detail="Codex не открыл исходную сессию.")
            return
        except dispatch_codex.Unavailable:
            action = self.store.active_lead_action(run_id)
            if action and action["state"] == "queued" and action["kind"] in {"resume", "return"}:
                self.store.update_lead_action(action, "failed", detail="Общий Codex App Server недоступен.")
            self._update_state(run, "reconcile", detail="Ждём доступа к сессии Codex.")
            return
        cwd = thread.get("cwd")
        project_cwd = Path(run["tasks_dir"]).parent
        valid = {Path(run["cwd"]), project_cwd} if run["kind"] == "local" else {Path(run["cwd"])}
        if not cwd or Path(cwd).resolve() not in valid:
            action = self.store.active_lead_action(run_id)
            if action and action["state"] == "queued":
                self.store.update_lead_action(action, "failed", detail="Рабочая папка сессии Codex изменилась.")
            self._update_state(run, "reconcile", detail="Рабочая папка сессии изменилась.")
            return
        self._deliver_replies(run, thread)
        if self._deliver_lead_action(run, thread):
            return
        turns = thread.get("turns") or []
        if not turns:
            self._update_state(run, "reconcile", detail="Сверяем запуск с сессией Codex.")
            return
        turn = turns[-1]
        if run["kind"] in {"conflict", "discard"} and turn["id"] == run["prior_turn_id"]:
            detail = "Сверяем запуск разбора рабочей папки." if run["kind"] == "discard" else "Сверяем запуск разбора конфликта."
            self._update_state(run, "reconcile", detail=detail)
            return
        status = thread.get("status") or {}
        if status.get("type") == "active":
            flags = status.get("activeFlags") or []
            waiting = "waitingOnUserInput" in flags or "waitingOnApproval" in flags
            self._update_state(run, "input" if waiting else "running", turn_id=turn["id"], detail=None)
            return
        tasks_dir = Path(run["tasks_dir"])
        task = parse_task(tasks_dir, run["task_id"])
        if not task:
            self.store.fail(run_id, "Карточка поручения удалена.")
            if run["state"] == "running" and self.on_change is not None:
                self.on_change()
            return
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        outcome = turn.get("status")
        if (status.get("type") in {"idle", "notLoaded"}
                and outcome in {"completed", "failed", "interrupted"}
                and self._finish_stopped(run, task["meta"], pipeline, outcome)):
            if self.on_change is not None:
                self.on_change()
            return
        detail = {"failed": "Ход Codex завершился ошибкой.", "interrupted": "Ход Codex прерван."}.get(outcome)
        if outcome == "inProgress":
            self._update_state(run, "reconcile", detail="Сверяем незавершённый ход Codex.")
        elif run["kind"] == "conflict" and not run["question_id"]:
            self._fail(run, detail or "Разбор конфликта завершился без проверенного результата.")
        elif outcome in {"failed", "interrupted"} and not run["question_id"] and Path(run["cwd"]) != project_cwd:
            if self.store.finish_early(run_id, "failed", detail) and self.on_change is not None:
                self.on_change()
        else:
            self._update_state(run, "idle", turn_id=turn["id"], detail=detail)

    def _deliver_lead_events(self) -> None:
        for event in self.store.pending_lead_events():
            lead = event["source_session_id"]
            state = event["delivery"]
            try:
                thread = self.codex.read(lead)
            except dispatch_codex.Rejected:
                self.store.move_lead_event(event["id"], "queued", "inbox")
                continue
            except dispatch_codex.Unavailable:
                continue  # Входящие доступны и без локального App Server.
            status = (thread.get("status") or {}).get("type")
            if state == "verifying":
                turn = self._find_lead_event(thread, event)
                if turn and turn.get("status") == "completed" and any(
                        item.get("type") == "agentMessage" and item.get("phase") != "commentary"
                        and item.get("text") for item in turn.get("items", ())):
                    self.store.move_lead_event(event["id"], state, "seen")
                elif status in {"idle", "notLoaded"} and (not turn or turn.get("status") != "inProgress"):
                    self.store.move_lead_event(event["id"], state, "inbox")
                continue
            if status == "notLoaded":
                self.store.move_lead_event(event["id"], state, "inbox")
                continue
            cwd = thread.get("cwd")
            if status != "idle" or not cwd or not Path(cwd).resolve().is_relative_to(Path(event["tasks_dir"]).parent):
                continue
            if not self.store.move_lead_event(event["id"], state, "verifying"):
                continue
            payload = lead_payload(event)
            payload["instruction"] = (
                "Это запись Taskmark для ведущего чата. Сверь её с поручением и сообщи пользователю. "
                "Для вопроса вынеси на решение только то, что требует человека. Для сдачи укажи карточку, "
                "сделанное, проверки, рабочую версию и пошаговую приёмку. "
                "Решения и приёмку записывай только после ответа пользователя."
            )
            try:
                self.codex.send_event(lead, json.dumps(payload, ensure_ascii=False))
            except dispatch_codex.Rejected:
                self.store.move_lead_event(event["id"], "verifying", "inbox")
            except dispatch_codex.Unavailable:
                pass  # Исход асинхронно сверяется по записи в исходной сессии.

    @staticmethod
    def _find_lead_event(thread: dict, event: dict) -> dict | None:
        for turn in reversed(thread.get("turns", ())):
            for item in turn.get("items", ()):
                if (item.get("type"), item.get("namespace"), item.get("name")) != (
                        "functionCallOutput", "taskmark", "taskmark_event"):
                    continue
                try:
                    payload = json.loads(item.get("output"))
                except (ValueError, TypeError):
                    continue
                if isinstance(payload, dict) and all(payload.get(key) == event[key] for key in
                                                     ("tasks_dir", "run_id", "id")):
                    return turn
        return None

    @staticmethod
    def _lead_prompt(run: dict, action: dict) -> str:
        task_id = run["task_id"]
        if action["kind"] == "refresh":
            instruction = (
                "Дай короткую сводку о сделанном, текущем шаге и препятствиях. "
                f'Сохрани её через `py tasks/set_status.py dispatch summary {task_id} "сводка" '
                f'--request-id {action["id"]}` и закончи ход. Используй python3 на macOS/Linux.'
            )
        elif action["kind"] == "return":
            instruction = ("Пользователь вернул задачу с проверки. Примени скилл fix-task в этой сессии "
                           "и исходной рабочей папке. Замечания пользователя:\n" + action["text"])
        else:
            instruction = ("Пользователь просит продолжить прерванную работу в этой сессии. "
                           "Сверь карточку, имеющиеся правки и открытый вопрос. Продолжай с сохранённого шага.")
        return f"Taskmark, запрос {action['id']} по {task_id}.\n\n{instruction}"

    def _deliver_lead_action(self, run: dict, thread: dict) -> bool:
        action = self.store.active_lead_action(run["id"])
        if not action:
            return False
        turns = thread.get("turns") or []
        latest = turns[-1] if turns else {}
        status = (thread.get("status") or {}).get("type")
        kind = action["kind"]
        message = self._lead_prompt(run, action)
        state = action["state"]
        if state == "verifying":
            if dispatch_codex.has_user_input(thread, message):
                turn = next(turn for turn in reversed(turns)
                            if dispatch_codex.has_user_input({"turns": [turn]}, message))
                self.store.update_lead_action(action, "started", turn["id"])
                return False
            self._update_state(run, "reconcile", detail="Сверяем продолжение с исходной сессией Codex.")
            return True
        if state == "started":
            if status not in {"idle", "notLoaded"}:
                return False
            if kind == "refresh":
                self.store.update_lead_action(action, "failed", action["turn_id"],
                                              "Ход Codex завершился без сохранённой сводки.")
            else:
                self.store.update_lead_action(action, "completed", action["turn_id"])
            return False
        if status == "active":
            if kind == "resume":
                self.store.update_lead_action(action, "observing", latest.get("id"))
            return False
        if self.store.pending_replies(run["id"]):
            return True
        if status not in {"idle", "notLoaded"} or latest.get("status") == "inProgress":
            return False
        try:
            if status == "notLoaded":
                self.codex.resume_thread(run["session_id"])
                return True
            if not self.store.update_lead_action(action, "verifying"):
                return True
            action["state"] = "verifying"
            turn_id = self.codex.start_turn(run["session_id"], message)
        except dispatch_codex.Rejected as exc:
            self.store.update_lead_action(action, "failed", detail=f"Codex отклонил запрос. {exc}")
        except dispatch_codex.Unavailable:
            if action["state"] == "queued":
                self.store.update_lead_action(action, "failed", detail="Общий Codex App Server недоступен.")
            else:
                self._update_state(run, "reconcile", detail="Сверяем продолжение с исходной сессией Codex.")
        else:
            self.store.update_lead_action(action, "started", turn_id)
            self._update_state(run, "running", turn_id=turn_id, detail=None)
        return True

    def _deliver_replies(self, run: dict, thread: dict) -> None:
        for reply in self.store.pending_replies(run["id"]):
            message = dispatch_codex.reply_input(reply)
            if reply["state"] == "verifying":
                if dispatch_codex.has_user_input(thread, message):
                    if self.store.set_reply_state(reply, "delivered") and self.on_change is not None:
                        self.on_change()
                continue
            status = (thread.get("status") or {}).get("type")
            tasks_dir = Path(run["tasks_dir"])
            task = parse_task(tasks_dir, run["task_id"])
            pipeline = load_pipeline(config.load_project_config(tasks_dir))
            if not task or is_terminal(pipeline, task["meta"].get("status", "")) or stall_of(task["meta"])["paused"]:
                continue
            if status == "notLoaded":
                try:
                    self.codex.resume_thread(run["session_id"])
                except (dispatch_codex.Rejected, dispatch_codex.Unavailable):
                    pass
                continue
            if status != "idle" or not self.store.claim_reply(reply):
                continue
            try:
                self.codex.start_turn(run["session_id"], message)
            except dispatch_codex.Rejected:
                self.store.set_reply_state(reply, "failed")
            except dispatch_codex.Unavailable:
                pass  # Исход неизвестен. Сверяем запись, не отправляя второй раз.
            if self.on_change is not None:
                self.on_change()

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
            elif (work is None or work["phase"] in {"delivered", "confirmed", "cleaning", "integrated"}
                  or (work["phase"] not in DELIVERY_PHASES and work["review_tree"])):
                if work and work["phase"] == "working":
                    self.store.change_workspace(work, phase="ready", detail=None)
                if self.store.worker_ready(run_id):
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
            return self.store.finish_early(run_id, "paused", paused)
        return False

    @staticmethod
    def _on_review(work: dict) -> bool:
        tasks_dir = Path(work["tasks_dir"])
        task = parse_task(tasks_dir, work["task_id"])
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        return bool(task and task["meta"].get("status") == _review_status(pipeline)
                    and not stall_of(task["meta"])["paused"])

    def _fail(self, run: dict, detail: str) -> None:
        self.store.fail(run["id"], detail)
        if run["kind"] == "conflict":
            work = self.store.workspace(Path(run["tasks_dir"]), run["task_id"])
            if work:
                self.store.change_workspace(work, phase="conflict_blocked", detail=detail)
        if self.on_change is not None:
            self.on_change()

    def _cleanup_codex_status(self, work: dict) -> str | None:
        session = _workspace_session(work, self.store.find(Path(work["tasks_dir"]), work["task_id"]))
        if not session:
            return None
        try:
            thread = self.codex.read(session, include_turns=False)
        except (dispatch_codex.Unavailable, dispatch_codex.Rejected):
            return None
        cwd = thread.get("cwd")
        if cwd and Path(cwd).resolve() == Path(work["cwd"]):
            return (thread.get("status") or {}).get("type")
        return None

    def _cleanup_accepted(self, work: dict) -> None:
        # thread/read сохраняет исходную сессию и не подписывается на неё.
        codex_status = self._cleanup_codex_status(work)
        if codex_status == "active":
            phase, detail = "cleaning", "Очистка ждёт завершения хода Codex в исходной сессии."
        else:
            try:
                dispatch_git.cleanup(work)
            except dispatch_git.CleanupPending as exc:
                phase, detail = "cleaning", str(exc)
                if codex_status == "idle":
                    detail = ("Сессия Codex этой задачи ещё открыта. Если она удерживает рабочую папку, "
                              "закройте подключение к ней. Очистка продолжится после освобождения папки.")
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
                self.store.change_workspace(work, phase="cleaning", detail=None)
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
                    self.store.change_workspace(work, phase="cleaning", detail=None, integration_commit=None)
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
            Thread(target=self._listen, args=(self.child.stdout,), daemon=True).start()

    def _listen(self, stream) -> None:
        with stream:
            for line in stream:
                if line == CHANGE_SIGNAL and self.on_change is not None:
                    self.on_change()

    def reconcile(self) -> None:
        tasks_dirs = {project["tasks_dir"] for project in registry.list_projects().get("projects", [])}
        if (any(enabled(Path(tasks_dir)) for tasks_dir in tasks_dirs) or store.active() or store.pending_workspaces()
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

    worker = Worker(store, dispatch_codex.Codex(), on_change=notify_change)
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
