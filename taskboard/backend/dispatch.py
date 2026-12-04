"""Один локальный диспетчер Codex и долговечное состояние поручений."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event, Lock, Thread
from uuid import uuid4

from backend import config, dispatch_codex, registry
from backend.notes import LEGACY_NOTES_SECTION, NOTES_SECTION
from backend.proc import no_window_flags
from backend.stall import stall_details, stall_of
from backend.statuses import Pipeline, is_terminal, load_pipeline
from backend.task_parser import parse_task, section_body


SETTING = "autonomy_enabled"
FINISHED_STATES = ("ready", "failed", "paused", "closed")
FINISHED = f"state IN {FINISHED_STATES}"
CHANGE_SIGNAL = b"changed\n"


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
            """)
            if db.execute("PRAGMA user_version").fetchone()[0] < 2:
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
                    db.execute("PRAGMA user_version = 2")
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
            return run

    def active(self) -> list[dict]:
        if not self.path.is_file():
            return []
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT * FROM dispatch_runs WHERE NOT ({FINISHED}) ORDER BY id
            """)]

    def board_markers(self, tasks_dir: Path) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        with self.connection() as db:
            return {row["task_id"]: row["marker"] for row in db.execute(f"""
                SELECT task_id, CASE WHEN state = 'ready' THEN 'ready' ELSE 'question' END AS marker
                FROM dispatch_runs
                WHERE id IN (SELECT MAX(id) FROM dispatch_runs WHERE tasks_dir = ? GROUP BY task_id)
                  AND (state = 'ready' OR (question_id IS NOT NULL AND NOT ({FINISHED})))
            """, (str(tasks_dir),))}

    @staticmethod
    def _active_in(db, tasks_dir: Path, task_id: str) -> dict | None:
        row = db.execute(f"SELECT * FROM dispatch_runs WHERE cwd = ? AND NOT ({FINISHED})",
                         (str(tasks_dir.parent),)).fetchone()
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
                constraints: str) -> dict:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = self._active_in(db, tasks_dir, task_id)
            if existing:
                return existing
            item = db.execute("""
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, source_session_id,
                                           request, context, constraints)
                VALUES (?, ?, ?, 'codex', ?, ?, ?, ?)
            """, (str(tasks_dir), task_id, str(tasks_dir.parent), source, text, context, constraints))
            return dict(db.execute("SELECT * FROM dispatch_runs WHERE id = ?", (item.lastrowid,)).fetchone())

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
        return db.execute("""
            INSERT INTO dispatch_events (run_id, kind, text, question_id, request_id)
            VALUES (?, ?, ?, ?, ?)
        """, (run_id, kind, text, question_id, request_id)).lastrowid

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
            self._event(db, run_id, "ready", checks)
            return True

    def finish_early(self, run_id: int, state: str, detail: str) -> bool:
        with self.connection() as db:
            item = db.execute(f"""
                UPDATE dispatch_runs SET state = ?, detail = ?, question = NULL, question_id = NULL,
                                         question_version = NULL
                WHERE id = ? AND NOT ({FINISHED})
            """, (state, detail, run_id))
            if not item.rowcount:
                return False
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


store = Store(config.GLOBAL_DIR / "dispatch.sqlite3")


def snapshot(run: dict | None) -> dict | None:
    if not run:
        return None
    state = run["state"]
    if state in {"idle", "input"} and run["question"]:
        state = "waiting"
    return {"state": state, "run_id": run["id"], **{key: run[key] for key in (
        "harness", "cwd", "session_id", "source_session_id", "question_id", "question_version",
        "question", "checks", "detail",
    )}}


def status(tasks_dir: Path, task_id: str) -> dict:
    run = store.find(tasks_dir, task_id, with_events=True)
    if run is None:
        return {"dispatch": None}
    return {"dispatch": {**snapshot(run), **{key: run[key] for key in (
        "request", "context", "constraints", "events",
    )}}}


def visible_state(tasks_dir: Path, task_id: str, *, task_status: str | None = None,
                  pipeline: Pipeline | None = None) -> dict | None:
    try:
        run = snapshot(store.find(tasks_dir.resolve(), task_id))
        if not run or run["state"] != "ready":
            return run
        if task_status is None:
            task = parse_task(tasks_dir, task_id)
            task_status = task["meta"].get("status", "") if task else ""
        pipeline = pipeline or load_pipeline(config.load_project_config(tasks_dir))
        return run if task_status == _review_status(pipeline) else None
    except (OSError, sqlite3.Error):
        return None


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
                marker = markers.get(task["id"])
                if marker == "question":
                    task["dispatch_question"] = True
                elif marker == "ready" and column["status"] == review:
                    task["dispatch_ready"] = True


def _task_for_start(tasks_dir: Path, task_id: str) -> dict:
    task = parse_task(tasks_dir, task_id)
    if not task or task["meta"].get("id") != task_id:
        raise DispatchError(f"Задача {task_id} не найдена.", 404)
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    meta = task["meta"]
    if meta.get("status") not in {pipeline.action("pick"), pipeline.action("start")}:
        raise DispatchError("Поручение можно дать задаче из очереди или рабочего статуса.")
    stalled = stall_details(tasks_dir, meta, pipeline)
    if stalled["stalled"] and not stalled["stale"]:
        raise DispatchError(f"Задача {task_id} на паузе или ждёт снятия блокировки.")
    return task


def submit(tasks_dir: Path, task_id: str, source: str, text: str, *, local: bool = False,
           context: str = "", constraints: str = "", allowed_task_id: str = "") -> dict:
    if allowed_task_id and task_id != allowed_task_id:
        raise DispatchError(f"Поручение выходит за границы работы. Согласована задача {allowed_task_id}.")
    run = store.active_in(tasks_dir, task_id)
    if run is None:
        if local or not enabled(tasks_dir):
            return {"route": "local"}
        if not source or not dispatch_codex.trusted(tasks_dir.parent):
            raise DispatchError("Для поручения откройте Codex в доверенной папке проекта.")
        _task_for_start(tasks_dir, task_id)
        run = store.enqueue(tasks_dir, task_id, source, text, context, constraints)
    if source and run["session_id"] == source:
        return {"route": "local"}  # Исполнитель открывает тот же скилл в своём ходе.
    try:
        process.ensure()
    except OSError as exc:
        raise DispatchError("Поручение сохранено. Диспетчер недоступен, проверьте карточку.", 503) from exc
    return {"route": "dispatcher", "dispatch": snapshot(run)}


def agent_update(tasks_dir: Path, task_id: str, source: str, operation: str,
                 text: str = "", question_id: str = "", question_version: int | None = None,
                 request_id: str = "") -> dict:
    run = store.find(tasks_dir, task_id)
    if not source or not run or run["session_id"] != source or run["state"] in FINISHED_STATES:
        raise DispatchError("Команда доступна в сессии, которой поручена эта задача.", 403)
    if not text.strip():
        raise DispatchError("Укажите текст вопроса, решения или проверок.", 400)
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
    elif operation == "checked":
        if not store.update(run["id"], checks=text.strip()):
            raise DispatchError("Поручение уже завершено.")
    return {"dispatch": snapshot(store.find(tasks_dir, task_id))}


def _prompt(run: dict) -> str:
    task_id = run["task_id"]
    command = f"tasks/set_status.py dispatch"
    instructions = (
        f"Пользователь поручил тебе выполнить ровно {task_id} в этом проекте. "
        "Прочитай проектные инструкции и веди задачу обычными скиллами до передачи человеку. "
        "Ты уже исполнитель поручения. Сохраняй работу в этой сессии, не передавай её диспетчеру заново. "
        f"Перед вопросом сохрани его командой `py {command} question {task_id} \"текст\" --request-id ID`. "
        "Для каждого вопроса или уточнения используй новый ID, при повторе команды используй тот же ID. "
        "Задай вопрос обычной репликой в этой сессии. "
        f"Открытый вопрос можно прочитать через `py {command} status {task_id}`. "
        "Если нужен встречный вопрос, сохрани его текст той же командой question. "
        "Когда пользователь действительно принял решение, запиши дословную строку в комментарий задачи "
        f"и вызови `py {command} resolve {task_id} \"та же строка\" --question-id ID --question-version ВЕРСИЯ`, "
        "взяв question_id и question_version из текущего состояния. "
        f"После успешных проверок перед сдачей запиши их результат через `py {command} checked {task_id} \"проверки\"`. "
        "На macOS/Linux используй python3, на Windows при отсутствии py используй python. "
        "Приёмку выполняет человек. После сдачи остановись.\n\n"
        f"Поручение пользователя: {run['request']}"
    )
    if run["constraints"]:
        instructions += f"\n\nГраницы работы: {run['constraints']}"
    if run["context"]:
        instructions += f"\n\nДоговорённости и ссылки по задаче: {run['context']}"
    return instructions


class Worker:
    def __init__(self, state: Store, codex: dispatch_codex.Codex,
                 on_change: Callable[[], None] | None = None):
        self.store = state
        self.codex = codex
        self.on_change = on_change

    def tick(self) -> None:
        for run in self.store.active():
            if run["state"] == "queued":
                self._start(run)
            else:
                self._observe(run)

    def _start(self, run: dict) -> None:
        run_id = run["id"]
        cwd = Path(run["cwd"])
        tasks_dir = Path(run["tasks_dir"])
        try:
            if not registry.find_project(tasks_dir) or not enabled(tasks_dir) or not dispatch_codex.trusted(cwd):
                raise DispatchError("Проект должен быть зарегистрирован, включён и доверен в Codex.")
            _task_for_start(tasks_dir, run["task_id"])
            session = self.codex.start_thread(cwd)
        except DispatchError as exc:
            self.store.fail(run_id, str(exc))
            return
        except (dispatch_codex.Rejected, dispatch_codex.Unavailable):
            self.store.fail(run_id, "Не удалось открыть сессию в локальном Codex App Server.")
            return
        # Запись до отправки сохраняет инвариант при выключении процесса и при
        # потере ответа. Восстановление читается только через thread/read.
        self.store.update(run_id, state="starting", session_id=session, detail=None)
        try:
            turn_id = self.codex.start_turn(session, _prompt(run))
        except dispatch_codex.Rejected:
            self.store.fail(run_id, "Codex отклонил запуск хода.")
        except dispatch_codex.Unavailable:
            self.store.update(run_id, state="reconcile", detail="Сверяем запуск с сессией Codex.")
        else:
            self.store.update(run_id, state="running", turn_id=turn_id)

    def _observe(self, run: dict) -> None:
        run_id = run["id"]
        try:
            thread = self.codex.read(run["session_id"])
        except (dispatch_codex.Rejected, dispatch_codex.Unavailable):
            self.store.update(run_id, state="reconcile", detail="Ждём доступа к сессии Codex.")
            return
        cwd = thread.get("cwd")
        if not cwd or Path(cwd).resolve() != Path(run["cwd"]):
            self.store.update(run_id, state="reconcile", detail="Рабочая папка сессии изменилась.")
            return
        turns = thread.get("turns") or []
        if not turns:
            self.store.update(run_id, state="reconcile", detail="Сверяем запуск с сессией Codex.")
            return
        turn = turns[-1]
        status = thread.get("status") or {}
        if status.get("type") == "active":
            flags = status.get("activeFlags") or []
            waiting = "waitingOnUserInput" in flags or "waitingOnApproval" in flags
            self.store.update(run_id, state="input" if waiting else "running", turn_id=turn["id"], detail=None)
            return
        tasks_dir = Path(run["tasks_dir"])
        task = parse_task(tasks_dir, run["task_id"])
        if not task:
            self.store.fail(run_id, "Карточка поручения удалена.")
            return
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        outcome = turn.get("status")
        if (status.get("type") in {"idle", "notLoaded"}
                and outcome in {"completed", "failed", "interrupted"}
                and self._finish_stopped(run_id, task["meta"], pipeline, outcome)):
            if self.on_change is not None:
                self.on_change()
            return
        detail = {"failed": "Ход Codex завершился ошибкой.", "interrupted": "Ход Codex прерван."}.get(outcome)
        if outcome == "inProgress":
            self.store.update(run_id, state="reconcile", detail="Сверяем незавершённый ход Codex.")
        else:
            self.store.update(run_id, state="idle", turn_id=turn["id"], detail=detail)

    def _finish_stopped(self, run_id: int, meta: dict, pipeline: Pipeline, outcome: str) -> bool:
        status = meta.get("status", "")
        paused = stall_of(meta)["paused"]
        if outcome == "completed" and status == _review_status(pipeline) and not paused:
            if self.store.worker_ready(run_id):
                return True
        if is_terminal(pipeline, status):
            label = pipeline.label_of(status)
            return self.store.finish_early(run_id, "closed", f"Состояние задачи: {label}.")
        if paused:
            return self.store.finish_early(run_id, "paused", paused)
        return False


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
            self.child = subprocess.Popen(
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
        projects = registry.list_projects().get("projects", [])
        if any(enabled(Path(project["tasks_dir"])) for project in projects) or store.active():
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
