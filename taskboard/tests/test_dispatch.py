"""Поручение через публичные операции Taskmark и внешний клиент Codex."""

from __future__ import annotations

from contextlib import closing, ExitStack, redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException, Request

from backend import app as api, config, dispatch, dispatch_codex, registry
from backend.notes import append_note


class CodexFixture:
    def __init__(self):
        self.threads = {}
        self.sent = []
        self.lose_response = False
        self.suppress_turn = False

    def start_thread(self, cwd):
        session = f"session-{len(self.threads) + 1}"
        self.threads[session] = {"cwd": str(cwd), "turns": [], "status": {"type": "idle"}}
        return session

    def start_turn(self, session, prompt):
        self.sent.append((session, prompt))
        if not self.suppress_turn:
            self.turn(session, "first", "inProgress")
        if self.lose_response:
            raise dispatch_codex.Unavailable
        return "first"

    def turn(self, session, turn_id, status):
        thread = self.threads[session]
        thread["status"] = {"type": "active" if status == "inProgress" else "idle"}
        if thread["turns"] and thread["turns"][-1]["id"] == turn_id:
            thread["turns"][-1]["status"] = status
        else:
            thread["turns"].append({"id": turn_id, "status": status})

    def read(self, session):
        return self.threads[session]


class DispatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.data = self.home / "state"
        self.codex_home = self.home / "codex"
        self.codex_home.mkdir()
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(patch.multiple(config, GLOBAL_DIR=self.data, GLOBAL_CONFIG_FILE=self.data / "config.json"))
        contexts.enter_context(patch.multiple(registry, GLOBAL_DIR=self.data, PROJECTS_FILE=self.data / "projects.json"))
        contexts.enter_context(patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}))
        self.path = self.data / "dispatch.sqlite3"
        contexts.enter_context(patch.object(dispatch.store, "path", self.path))
        contexts.enter_context(patch.object(dispatch, "process", dispatch.Process()))
        self.popen = contexts.enter_context(patch("backend.dispatch.subprocess.Popen"))
        self.popen.return_value.poll.return_value = None
        self.tasks = self.project("проект", activate=True)
        self.second = self.project("второй")
        self.write_trust(self.tasks.parent, self.second.parent)
        self.task("TASK-042")
        self.task("TASK-041")
        self.codex = CodexFixture()
        self.worker = dispatch.Worker(dispatch.store, self.codex)
        self.request = Request({"type": "http", "scheme": "http", "path": "/api/dispatch/TASK-042",
                                "headers": [(b"host", b"127.0.0.1"), (b"x-taskmark-dispatch", b"local")],
                                "client": ("127.0.0.1", 1)})

    def project(self, name, activate=False):
        tasks = self.home / name / "tasks"
        tasks.mkdir(parents=True)
        config.save_project_config(tasks, {"pipeline": ["backlog", "todo", "development", "testing", "done"],
                                           "actions": {"create": "backlog", "pick": "todo", "start": "development"}})
        registry.register_project(tasks, name, activate)
        return tasks

    def write_trust(self, *roots):
        (self.codex_home / "config.toml").write_text("\n".join(
            f"[projects.{json.dumps(root.as_posix(), ensure_ascii=False)}]\ntrust_level = 'trusted'"
            for root in roots), encoding="utf-8")

    def task(self, task_id, status="todo", extra=""):
        path = self.tasks / f"{task_id}-fixture.md"
        path.write_text(f"---\nid: {task_id}\ntitle: Проверка\nstatus: {status}\n{extra}---\n\n## Комментарии\n",
                        encoding="utf-8")
        return path

    def request_run(self, operation="start", text="", source="sender", task_id="TASK-042", **fields):
        return api.api_dispatch_request(task_id, api.DispatchIn(tasks_dir=str(self.tasks), session_id=source,
                                                               operation=operation, text=text, **fields), self.request)

    def enable(self):
        return api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": True}))

    def state(self):
        return api.api_task("TASK-042")["dispatch"]

    def launch(self):
        self.enable()
        self.request_run(text="Возьми TASK-042")
        self.worker.tick()
        return self.state()["session_id"]

    def command(self, *args, source="sender"):
        script = Path(__file__).resolve().parents[1] / "templates/tasks/set_status.py"
        stdout = StringIO()

        def send(request, timeout):
            task_id = request.full_url.rsplit("/", 1)[-1]
            body = api.DispatchIn(**json.loads(request.data))
            result = api.api_dispatch_request(task_id, body, self.request)
            return BytesIO(json.dumps(result, ensure_ascii=False).encode("utf-8"))

        with ExitStack() as context:
            context.enter_context(redirect_stdout(stdout))
            context.enter_context(patch.object(sys, "argv",
                [str(script), "dispatch", *args, "--tasks-dir", str(self.tasks)]))
            context.enter_context(patch.dict(os.environ, {"CODEX_SESSION_ID": "", "CODEX_THREAD_ID": source}))
            context.enter_context(patch("urllib.request.urlopen", send))
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(result.exception.code, 0)
        return json.loads(stdout.getvalue())

    def test_project_opt_in_starts_one_worker_and_restarts(self):
        self.assertFalse(api.api_get_config()["autonomy_enabled"])
        dispatch.process.reconcile()
        self.popen.assert_not_called()
        self.assertTrue(self.enable()["config"]["autonomy_enabled"])
        registry.activate_project("второй")
        self.assertFalse(api.api_get_config()["autonomy_enabled"])
        self.enable()
        self.popen.assert_called_once()
        self.assertIsNotNone(dispatch.process.child)
        dispatch.process.stop()
        dispatch.process.reconcile()
        self.assertEqual(self.popen.call_count, 2)

    def test_dispatches_only_explicit_task_in_registered_trusted_checkout(self):
        self.assertEqual(self.request_run()["route"], "local")
        self.worker.tick()
        self.assertEqual(self.codex.sent, [])
        self.enable()
        self.worker.tick()
        self.assertEqual(self.codex.sent, [])
        registry.activate_project("второй")
        self.assertEqual(self.request_run(text="Возьми TASK-042")["route"], "dispatcher")
        self.worker.tick()
        self.request_run(text="Повтор доставки TASK-042")
        self.worker.tick()
        registry.activate_project("проект")
        run = self.state()
        self.assertIsNone(api.api_task("TASK-041")["dispatch"])
        self.assertEqual(run["cwd"], str(self.tasks.parent))
        self.assertEqual(list(self.codex.threads.values())[0]["cwd"], run["cwd"])
        self.assertEqual(len(self.codex.sent), 1)
        self.assertIn("Возьми TASK-042", self.codex.sent[0][1])
        self.assertEqual(self.request_run(source=run["session_id"])["route"], "local")

    def test_blocks_untrusted_or_stalled_tasks_and_a_second_task_in_the_same_checkout(self):
        self.enable()
        self.write_trust(self.second.parent)
        with self.assertRaisesRegex(HTTPException, "доверенной"):
            self.request_run()
        self.write_trust(self.tasks.parent)
        self.task("TASK-042", extra="paused: Ждём решение\n")
        with self.assertRaisesRegex(HTTPException, "паузе"):
            self.request_run()
        self.task("TASK-042")
        self.request_run()
        with self.assertRaisesRegex(HTTPException, "выполняется TASK-042"):
            self.request_run(task_id="TASK-041")

    def test_command_saves_origin_and_context_and_returns_same_run_in_another_chat(self):
        self.enable()
        initial = self.command("start", "TASK-042", "Возьми TASK-042", "--context",
                               "Согласовали синий. Ссылка: docs/help.md", "--constraints",
                               "Проверить на Windows", "--only-task", "TASK-042")["dispatch"]
        self.worker.tick()
        self.task("TASK-042", "testing")
        repeated = self.command("start", "TASK-042", "Возьми TASK-042", source="other-chat")["dispatch"]
        reopened = self.command("status", "TASK-042", source="other-chat")["dispatch"]
        self.assertEqual(repeated["run_id"], initial["run_id"])
        self.assertEqual(reopened["session_id"], repeated["session_id"])
        self.assertEqual(reopened["source_session_id"], "sender")
        self.assertEqual(reopened["context"], "Согласовали синий. Ссылка: docs/help.md")
        self.assertEqual(reopened["constraints"], "Проверить на Windows")
        self.assertEqual(len(self.codex.sent), 1)
        self.assertIn(reopened["context"], self.codex.sent[0][1])
        self.assertIn(reopened["constraints"], self.codex.sent[0][1])

    def test_direct_command_and_busy_checkout(self):
        self.enable()
        self.assertEqual(self.command("start", "TASK-042", "--local")["route"], "local")
        self.worker.tick()
        self.assertEqual(self.codex.sent, [])
        self.request_run(task_id="TASK-041")
        with self.assertRaisesRegex(HTTPException, "выполняется TASK-041"):
            self.request_run(local=True)

    def test_scope_and_changes_before_launch_stop_the_requested_run(self):
        self.enable()
        with self.assertRaisesRegex(HTTPException, "границ"):
            self.request_run(allowed_task_id="TASK-041")
        self.assertIsNone(self.state())

        self.request_run()
        self.task("TASK-042", extra="paused: Ждём решение\n")
        self.worker.tick()
        restarted = dispatch.Worker(dispatch.Store(self.path), self.codex)
        restarted.tick()
        failed = self.request_run("status")["dispatch"]
        self.assertEqual(failed["state"], "failed")
        self.assertIn("паузе", failed["detail"])
        self.assertEqual(self.codex.sent, [])
        self.assertEqual([event["kind"] for event in failed["events"]], ["blocked"])
        self.assertEqual(self.request_run("status")["dispatch"]["events"], failed["events"])

    def test_existing_database_without_source_preserves_question_and_session(self):
        self.enable()
        session = self.codex.start_thread(self.tasks.parent)
        self.codex.turn(session, "first", "completed")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE dispatch_runs (
                    id INTEGER PRIMARY KEY, tasks_dir TEXT NOT NULL, task_id TEXT NOT NULL,
                    cwd TEXT NOT NULL, harness TEXT NOT NULL, request TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', session_id TEXT, turn_id TEXT,
                    question_id TEXT, question TEXT, checks TEXT, detail TEXT
                )
            """)
            db.execute("""
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, request, state,
                                           session_id, question_id, question)
                VALUES (?, 'TASK-042', ?, 'codex', '', 'idle', ?, 'old-question', 'Какой цвет?')
            """, (str(self.tasks), str(self.tasks.parent), session))
        restarted = dispatch.Worker(dispatch.Store(self.path), self.codex)
        restarted.tick()
        run = self.request_run("status", source="other-chat")["dispatch"]
        self.assertIsNone(run["source_session_id"])
        self.assertEqual(run["state"], "waiting")
        self.assertEqual(run["session_id"], session)
        self.assertEqual(run["cwd"], str(self.tasks.parent))
        self.assertEqual(run["question"], "Какой цвет?")
        self.assertEqual(self.codex.sent, [])
        append_note(self.task("TASK-042", "development"), "Берём синий", "Codex")
        self.request_run("resolve", "Берём синий", session, question_id="old-question")
        self.assertIsNone(self.state()["question"])

    def test_submit_rejects_an_http_origin_outside_local_board(self):
        self.enable()
        self.request = Request({**self.request.scope, "headers": [(b"host", b"external.example"),
                                                                  (b"x-taskmark-dispatch", b"local")]})
        with self.assertRaises(HTTPException) as error:
            self.request_run()
        self.assertEqual(error.exception.status_code, 403)
        self.assertIsNone(self.state())

    def test_backlog_refusal_does_not_create_run_or_move_task(self):
        self.enable()
        card = self.task("TASK-042", "backlog")
        before = card.read_bytes()
        with self.assertRaisesRegex(HTTPException, "из очереди или рабочего статуса"):
            self.request_run()
        self.worker.tick()
        self.assertEqual(self.codex.sent, [])
        self.assertEqual(card.read_bytes(), before)
        self.assertIsNone(self.state())

    def test_open_question_is_on_board_only_for_enabled_project_and_updates_live(self):
        session = self.launch()
        (self.tasks / "board.md").write_text(
            "## Backlog\n\n## To Do\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n", encoding="utf-8")
        (self.second / "board.md").write_text(
            "## Backlog\n\n## To Do\n\n- TASK-042 · [Второй](TASK-042-fixture.md)\n", encoding="utf-8")
        (self.second / "TASK-042-fixture.md").write_bytes(
            (self.tasks / "TASK-042-fixture.md").read_bytes())

        def board_marker():
            return next(task.get("dispatch_question", False)
                        for col in api.api_board()["columns"] for group in col["groups"]
                        for task in group["tasks"] if task["id"] == "TASK-042")

        events = api.watcher.subscribe()
        self.addCleanup(api.watcher.unsubscribe, events)
        self.assertFalse(board_marker())
        question = self.request_run("question", "Какой цвет?", session)["dispatch"]
        self.assertTrue(board_marker())
        self.assertEqual(events.get_nowait(), "changed")
        registry.activate_project("второй")
        self.enable()
        self.assertFalse(board_marker())
        registry.activate_project("проект")
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.assertFalse(board_marker())
        self.assertEqual(api.api_dispatch_state("TASK-042")["dispatch"], None)
        self.assertTrue(self.request_run("status")["dispatch"]["question"])
        self.enable()
        self.assertTrue(board_marker())
        while not events.empty():
            events.get_nowait()

        append_note(self.task("TASK-042"), "Берём синий", "Codex")
        self.request_run("resolve", "Берём синий", session, question_id=question["question_id"],
                         question_version=question["question_version"])
        self.assertFalse(board_marker())
        self.assertEqual(events.get_nowait(), "changed")

    def test_saved_question_survives_worker_restart_followups_and_an_ordinary_answer(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        self.request_run("question", "Какой цвет используем?", session, request_id="first-question")
        restarted = dispatch.Worker(dispatch.Store(self.path), self.codex)
        restarted.tick()
        waiting = self.state()
        self.assertEqual(waiting["state"], "waiting")
        self.assertEqual(waiting["session_id"], session)
        self.assertEqual(waiting["cwd"], str(self.tasks.parent))
        self.assertEqual(waiting["question"], "Какой цвет используем?")
        self.assertEqual(len(self.codex.sent), 1)

        self.codex.turn(session, "terminal-turn", "inProgress")
        restarted.tick()
        self.assertEqual(self.state()["state"], "running")
        self.request_run("question", "Какой оттенок?", session, request_id="clarification")
        self.codex.turn(session, "terminal-turn", "completed")
        restarted.tick()
        self.assertEqual(self.state()["state"], "waiting")
        self.assertEqual(self.state()["question_id"], waiting["question_id"])
        self.assertEqual(self.state()["question"], "Какой оттенок?")
        question_version = self.state()["question_version"]
        self.assertNotEqual(question_version, waiting["question_version"])
        self.request_run("question", "Какой цвет используем?", session, request_id="first-question")
        self.request_run("question", "Какой оттенок?", session, request_id="clarification")
        restored = self.request_run("status", source="other-chat")["dispatch"]
        self.assertEqual(restored["question"], "Какой оттенок?")
        self.assertEqual([event["id"] for event in restored["events"]],
                         [waiting["question_version"], question_version])
        self.assertTrue(all(event["run_id"] == restored["run_id"] for event in restored["events"]))

        with self.assertRaisesRegex(HTTPException, "комментарий"):
            self.request_run("resolve", "Берём синий", session, question_id=waiting["question_id"],
                             question_version=question_version)
        append_note(self.task("TASK-042", "development"), "Берём синий", "Codex")
        with self.assertRaisesRegex(HTTPException, "вопрос уже изменился"):
            self.request_run("resolve", "Берём синий", session, question_id=waiting["question_id"],
                             question_version=waiting["question_version"])
        self.request_run("resolve", "Берём синий", session, question_id=waiting["question_id"],
                         question_version=question_version)
        self.assertIsNone(self.state()["question"])
        self.assertIn("Берём синий", api.api_task("TASK-042")["body"])

    def test_lost_start_response_recovers_live_turn_without_resending(self):
        self.codex.lose_response = True
        session = self.launch()
        self.assertEqual(self.state()["state"], "reconcile")
        restarted = dispatch.Worker(dispatch.Store(self.path), self.codex)
        restarted.tick()
        restarted.tick()
        self.assertEqual(self.state()["state"], "running")
        self.assertEqual(self.state()["session_id"], session)
        self.assertEqual(len(self.codex.sent), 1)

    def test_unobserved_start_is_never_replayed_automatically(self):
        self.codex.lose_response = self.codex.suppress_turn = True
        self.launch()
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.state()["state"], "reconcile")
        self.assertEqual(len(self.codex.sent), 1)

    def test_ready_needs_completed_turn_checks_and_testing(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        self.task("TASK-042", "development")
        self.request_run("checked", "unittest: 7 успешно", session)
        self.worker.tick()
        self.assertEqual(self.state()["state"], "idle")
        self.task("TASK-042", "testing")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")
        self.assertEqual(self.state()["checks"], "unittest: 7 успешно")
        result = self.request_run("status")["dispatch"]
        self.assertEqual([event["kind"] for event in result["events"]], ["ready"])
        self.assertEqual(result["events"][0]["text"], result["checks"])
        dispatch.Worker(dispatch.Store(self.path), self.codex).tick()
        self.assertEqual(self.request_run("status")["dispatch"]["events"], result["events"])

    def test_ready_board_marker_requires_enabled_project_and_review_column(self):
        session = self.launch()
        board_file = self.tasks / "board.md"
        row = "- TASK-042 · [Проверка](TASK-042-fixture.md)\n"
        board_file.write_text(f"## Backlog\n\n## Testing\n\n{row}", encoding="utf-8")
        self.task("TASK-042", "testing")

        def board_marker():
            return next(task.get("dispatch_ready", False)
                        for column in api.api_board()["columns"] for group in column["groups"]
                        for task in group["tasks"] if task["id"] == "TASK-042")

        published = []
        self.worker.on_change = lambda: published.append(board_marker())
        self.assertFalse(board_marker())
        self.request_run("checked", "Проверки прошли", session)
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertTrue(board_marker())
        self.assertEqual(published, [True])
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.assertFalse(board_marker())
        self.enable()
        self.assertTrue(board_marker())
        self.task("TASK-042", "done")
        board_file.write_text(f"## Backlog\n\n## Done\n\n{row}", encoding="utf-8")
        self.assertFalse(board_marker())
        self.assertIsNone(self.state())
        self.assertIsNone(api.api_dispatch_state("TASK-042")["dispatch"])
        self.assertEqual(self.request_run("status")["dispatch"]["state"], "ready")

    def test_pause_frees_checkout_after_turn_and_preserves_session_for_existing_database(self):
        session = self.launch()
        self.request_run("question", "Продолжить сейчас?", session)
        # Индекс версии 1 ещё считает закрытое на паузе поручение активным.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP INDEX dispatch_one_per_cwd")
            db.execute("""
                CREATE UNIQUE INDEX dispatch_one_per_cwd ON dispatch_runs(cwd)
                WHERE state NOT IN ('ready', 'failed')
            """)
            db.execute("PRAGMA user_version = 1")

        self.task("TASK-042", "development", extra="paused: Ждём решение\n")
        self.worker.tick()
        with self.assertRaisesRegex(HTTPException, "выполняется TASK-042"):
            self.request_run(task_id="TASK-041")

        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        run = self.request_run("status")["dispatch"]
        self.assertEqual(run["state"], "paused")
        self.assertEqual(run["detail"], "Ждём решение")
        self.assertEqual(run["session_id"], session)
        self.assertIsNone(run["question"])
        self.assertEqual([event["kind"] for event in run["events"]], ["question", "paused"])
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.assertEqual(self.request_run(task_id="TASK-041")["route"], "local")
        self.enable()
        self.task("TASK-042", "development")
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 1)
        self.assertEqual(self.request_run(task_id="TASK-041")["route"], "dispatcher")

    def test_terminal_status_frees_checkout_only_after_worker_stops(self):
        config.save_project_config(self.tasks, {"pipeline": ["backlog", "todo", "development", "testing",
                                                             "done", "cancelled"]})
        for terminal in ("cancelled", "done"):
            with self.subTest(terminal=terminal):
                self.task("TASK-042")
                session = self.launch()
                self.task("TASK-042", terminal)
                self.worker.tick()
                with self.assertRaisesRegex(HTTPException, "выполняется TASK-042"):
                    self.request_run(task_id="TASK-041", local=True)

                self.codex.turn(session, "first", "completed")
                with patch.object(self.codex, "read", side_effect=dispatch_codex.Unavailable):
                    self.worker.tick()
                with self.assertRaisesRegex(HTTPException, "выполняется TASK-042"):
                    self.request_run(task_id="TASK-041", local=True)

                self.worker.tick()
                run = self.request_run("status")["dispatch"]
                self.assertEqual(run["state"], "closed")
                self.assertEqual(run["session_id"], session)
                self.assertEqual([event["kind"] for event in run["events"]], ["closed"])
                self.assertEqual(self.request_run(task_id="TASK-041", local=True)["route"], "local")

    def test_testing_without_checks_or_completed_turn_is_not_ready(self):
        session = self.launch()
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "idle")
        self.request_run("checked", "Проверки прошли", session)
        self.codex.turn(session, "next", "failed")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "idle")
        self.assertIn("ошибкой", self.state()["detail"])
