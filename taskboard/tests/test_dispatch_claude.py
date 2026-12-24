"""Поручение исполнителю Claude Code через API. Подставной только сам CLI."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from threading import Thread
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException

from backend import app as api, config, dispatch
from backend.agents import claude as claude_agent
from backend.agents.claude import Claude
from backend.agents.claude_executor import ClaudeExecutor
from backend.agents.codex import CodexAgent
from backend.chat_open import chat_command
from backend.notes import append_note
from tests import test_claude_agent, test_dispatch

Base = test_dispatch.DispatchTest


class ClaudeDispatchTest(unittest.TestCase):
    project, write_trust, task = Base.project, Base.write_trust, Base.task
    request_run, enable, state, git = Base.request_run, Base.enable, Base.state, Base.git
    send_reply, send_message, run_script = Base.send_reply, Base.send_message, Base.run_script
    cancel_fixture, task_status = Base.cancel_fixture, Base.task_status
    queue_board, queue_command, start_queue = Base.queue_board, Base.queue_command, Base.start_queue
    hook, transcript = (test_claude_agent.ClaudeAgentTest.hook,
                        test_claude_agent.ClaudeAgentTest.transcript)

    def setUp(self):
        test_dispatch.DispatchTest.setUp(self)
        self.root, self.fake = self.data / "agents", self.data / "fake"
        self.fake.mkdir()
        env = patch.dict(os.environ, {"FAKE_CLAUDE_HOME": str(self.fake), "TASKMARK_AGENTS_DIR": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.finish)
        self.restart()

    def finish(self):
        self.release()
        for holder in claude_agent._holders:
            holder.wait(10)

    def release(self):
        (self.fake / "release").touch()

    def restart(self):
        """Новый процесс диспетчера: всё состояние он читает с диска."""
        command = [sys.executable, str(test_claude_agent.FAKE)]
        self.worker = dispatch.Worker(dispatch.Store(self.path), {
            "codex": CodexAgent(self.codex), "claude": ClaudeExecutor(Claude(self.root, command))})

    def until(self, check):
        end = time.monotonic() + 15
        while time.monotonic() < end:
            self.worker.tick()
            run = self.state()
            if run and check(run):
                return run
            time.sleep(.05)
        self.fail(f"Состояние не наступило: {self.state()}")

    def launch(self, text="Возьми TASK-042"):
        self.enable()
        self.request_run(text=text, executor_harness="claude")
        self.worker.tick()
        run = self.state()
        self.address = type("Address", (), {"session": run["session_id"]})
        self.home = self.fake
        return run["session_id"]

    def ask(self, session, request_id="q1"):
        run = self.request_run("question", "Какой цвет?", session, request_id=request_id)["dispatch"]
        return {key: run[key] for key in ("run_id", "session_id", "question_id", "question_version")}

    def test_waiting_executor_continues_its_session_when_the_place_is_free(self):
        session = self.launch()
        self.until(lambda run: run["state"] == "idle")
        self.task("TASK-042", "development")
        work = dispatch.store.workspace(self.tasks, "TASK-042")
        # Одновременный запуск диспетчер пока не выдаёт, соседняя сдача записана напрямую.
        with dispatch.store.connection() as db:
            other = db.execute("""
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, request, state, session_id)
                VALUES (?, 'TASK-041', 'other', 'another', '', 'running', 'other')
            """, (str(self.tasks),)).lastrowid
        self.assertTrue(dispatch.store.join_integration(work, {"id": other}))
        answer = self.request_run("prepare", source=session)
        self.assertEqual(answer["workspace"]["integration"],
                         {"state": "waiting", "position": 1, "holder": "TASK-041", "branch": "dev"})
        self.until(lambda run: run["state"] == "idle")
        self.assertEqual(len(self.transcript()), 1)

        dispatch.store.finish_integration({"id": other})
        # Быстрый ход мог уже закончиться к моменту, когда тест на него посмотрел.
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] in ("running", "idle"))
        self.restart()
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(len(self.transcript()), 2)
        self.assertIn("Подошла очередь на интеграцию", self.transcript()[1]["text"])

    def test_assignment_goes_from_launch_to_return_in_one_session(self):
        session = self.launch()
        run = self.until(lambda run: run["state"] == "idle")
        self.assertEqual((run["harness"], run["lead_harness"]), ("claude", "codex"))
        cwd = Path(run["cwd"])
        self.send_reply(self.ask(session))
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "waiting")
        self.assertIn("Берём синий", self.transcript()[1]["text"])
        question = self.state()
        append_note(self.task("TASK-042", "development"), "Берём синий", "человек")
        self.request_run("resolve", "Берём синий", session, question_id=question["question_id"],
                         question_version=question["question_version"])
        (cwd / "message.txt").write_text("правка\n", encoding="utf-8")
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, session)
        self.task("TASK-042", "testing")
        run = self.until(lambda run: run["state"] == "ready")
        self.assertFalse(run["can_message"], "консультации в Claude Code нет")
        self.request_run("return", "Исправь отступ", request_id="r1")
        self.until(lambda run: len(self.transcript()) == 3)
        history = self.transcript()
        self.assertIn("Исправь отступ", history[2]["text"])
        self.assertEqual({Path(item["cwd"]).resolve() for item in history}, {cwd.resolve()})
        self.assertEqual({item["env"]["TASKMARK_EXECUTOR"] for item in history}, {f"claude:{session}"})
        self.assertEqual(self.state()["session_id"], session)

    def test_restart_keeps_work_and_does_not_send_twice(self):
        self.launch("РАБОТАЙ")
        self.until(lambda run: run["state"] == "running")
        self.restart()
        self.assertEqual(self.until(lambda run: True)["state"], "running")
        self.release()
        for _ in claude_agent._holders:
            _.wait(10)
        self.restart()
        self.until(lambda run: run["state"] == "idle")
        self.assertEqual(len(self.transcript()), 1)

    def test_lost_confirmation_is_checked_without_second_launch(self):
        send = Claude.send

        def lose(agent, *args):
            send(agent, *args)
            raise dispatch.Unavailable("подтверждение потеряно")

        with patch.object(Claude, "send", lose):
            self.launch("ОБРЫВ")
            self.assertEqual(self.state()["state"], "reconcile")
        run = self.until(lambda run: "прерван" in (run["detail"] or ""))
        self.assertEqual(run["state"], "failed")
        self.assertEqual(len(self.transcript()), 1)

    def test_interrupted_work_continues_after_command(self):
        self.launch("ОБРЫВ")
        self.until(lambda run: run["state"] == "failed")
        self.task("TASK-042", "development")
        self.request_run("resume", request_id="again")
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "idle")
        self.assertIn("Продолжай с сохранённого шага", self.transcript()[1]["text"])

    def test_reasons_are_visible_and_nothing_is_repeated(self):
        for text, expected in (("ОТКАЗ", "Bash"), ("ЛИМИТ", "Лимит исчерпан"),
                               ("НЕ_ЗАПУСТИЛСЯ", "Команда запуска недоступна")):
            with self.subTest(text=text):
                self.launch(text)
                run = self.until(lambda run: expected in (run["detail"] or ""))
                self.assertNotEqual(run["state"], "ready")
                for _ in range(3):
                    self.worker.tick()
                folder = self.root / run["session_id"] / "messages"
                self.assertEqual(len(list(folder.glob("*/[0-9]*"))), 1)
                if text == "ЛИМИТ":
                    record = dispatch.store.find(self.tasks, "TASK-042")
                    self.assertIn(time.strftime("%d.%m.%Y", time.localtime(1797986400)), record["detail"])
                    self.assertIsNone(record["next_probe"])
                with dispatch.store.connection() as db:
                    db.execute("UPDATE dispatch_runs SET state = 'closed'")

    def test_missing_command_stops_assignment(self):
        self.worker.agents["claude"] = ClaudeExecutor(Claude(self.root, ["нет-такой-команды"]))
        self.enable()
        self.request_run(executor_harness="claude")
        self.worker.tick()
        self.assertIn("нет-такой-команды", self.state()["detail"])

    def test_answer_waits_for_open_chat_and_is_sent_once(self):
        session = self.launch()
        self.until(lambda run: run["state"] == "idle")
        target = self.ask(session)
        self.hook("event", "SessionStart", source="resume")
        self.hook("event", "UserPromptSubmit", prompt="подожди", prompt_id="p1")
        self.send_reply(target)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(len(self.transcript()), 1)
        self.hook("event", "Stop", prompt_id="p1")
        self.until(lambda run: len(self.transcript()) == 2)
        self.assertEqual(sum("Берём синий" in item["text"] for item in self.transcript()), 1)

    def test_answer_returns_to_queue_when_chat_becomes_busy(self):
        session = self.launch()
        self.until(lambda run: run["state"] == "idle")
        self.send_reply(self.ask(session))
        with patch.object(ClaudeExecutor, "send", side_effect=claude_busy):
            self.worker.tick()
        self.until(lambda run: len(self.transcript()) == 2)

    def test_message_waits_for_the_current_turn(self):
        self.launch("РАБОТАЙ")
        run = self.until(lambda run: run["state"] == "running")
        self.send_message(run)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(len(self.transcript()), 1)
        self.release()
        self.until(lambda run: any(item["text"] == "ответ 2" for item in run["dialogue"]))
        self.assertEqual(len(self.transcript()), 2)

    def test_executor_harness_defaults_to_lead_and_does_not_change(self):
        self.enable()
        with self.assertRaisesRegex(HTTPException, "OpenCode"):
            self.request_run(executor_harness="opencode")
        with self.assertRaises(HTTPException):
            self.request_run(executor_harness="claude", local=True)
        self.request_run()
        self.assertEqual(self.state()["harness"], "codex")
        with self.assertRaisesRegex(HTTPException, "Codex"):
            self.request_run(executor_harness="claude")

    def test_script_names_executor_harness(self):
        self.enable()
        self.run_script("dispatch", "start", "TASK-042", "Возьми", "--executor", "claude")
        self.assertEqual((self.state()["harness"], self.state()["lead_harness"]), ("claude", "codex"))

    def lead(self):
        """Открытый чат Claude Code посреди хода, хуки в нём ещё молчали."""
        self.root = self.data / "agents" / "claude"
        os.environ["TASKMARK_AGENTS_DIR"] = str(self.root)
        self.restart()
        self.chat = str(uuid4())
        self.address = type("Address", (), {"session": self.chat})
        (self.fake / f"{self.chat}.json").write_text("[]", encoding="utf-8")
        self.enable()
        return self.chat

    def script(self, *args):
        return json.loads(self.run_script("dispatch", *args, environment={
            "CODEX_THREAD_ID": "", "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": self.chat}))

    def lead_turns(self):
        return json.loads((self.fake / f"{self.chat}.json").read_text("utf-8"))

    def delivery(self):
        with dispatch.store.connection() as db:
            return [tuple(row) for row in db.execute("""
                SELECT event.kind, delivery.state FROM dispatch_lead_delivery delivery
                JOIN dispatch_events event ON event.id = delivery.event_id ORDER BY event.id""")]

    def show(self, waiter, prompt_id):
        """Среда будит чат текстом ожидания, чат отвечает."""
        self.assertEqual(waiter.wait(15), 2)
        text = waiter.stderr.read().decode("utf-8")
        self.hook("event", "UserPromptSubmit", prompt=text, prompt_id=prompt_id)
        self.hook("event", "Stop", prompt_id=prompt_id, last_assistant_message="Сообщил")
        return text

    def test_claude_code_chat_assigns_task_and_becomes_lead(self):
        chat = self.lead()
        self.assertEqual(self.script("start", "TASK-042", "Возьми TASK-042")["route"], "dispatcher")
        run = self.until(lambda run: run["state"] == "idle")
        self.assertEqual((run["harness"], run["lead_harness"], run["source_session_id"]), ("claude", "claude", chat))
        self.assertNotEqual(run["session_id"], chat)
        self.assertEqual(self.lead_turns(), [])
        route = json.loads(self.run_script("--list", environment={
            "CODEX_THREAD_ID": "", "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": chat}))["start_route"]
        self.assertEqual((route["route"], route["harness"]), ("dispatcher", "claude"))

    def test_claude_code_chat_names_codex_executor(self):
        self.lead()
        self.script("start", "TASK-042", "Возьми", "--executor", "codex")
        self.worker.tick()
        self.assertEqual((self.state()["harness"], self.state()["lead_harness"]), ("codex", "claude"))
        self.assertEqual(len(self.codex.sent), 1)

    def test_claude_code_chat_takes_task_itself(self):
        chat = self.lead()
        result = self.script("start", "TASK-042", "Возьми", "--local")
        self.assertEqual(result["route"], "local")
        self.assertTrue(Path(result["cwd"]).is_dir())
        self.assertEqual(self.until(lambda run: run["turn_id"])["state"], "running")
        self.assertEqual(self.state()["session_id"], chat)
        self.assertEqual(self.lead_turns(), [])

    def test_events_wake_open_chat_once_each(self):
        self.lead()
        self.script("start", "TASK-042", "Возьми")
        session = self.until(lambda run: run["state"] == "idle")["session_id"]
        self.request_run("blocked", "Нет доступа", session, request_id="b1")
        self.ask(session)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual({state for _, state in self.delivery()}, {"queued"}, "занятый чат ждёт конца хода")
        self.hook("event", "Stop", prompt_id="p0", last_assistant_message="Поручил")
        self.worker.tick()
        shown = [self.show(self.hook("wait", "Stop", background=True), f"p{number}") for number in (1, 2)]
        self.assertEqual([("Нет доступа" in text, "Какой цвет?" in text) for text in shown],
                         [(True, False), (False, True)])
        self.assertIn("не слова пользователя", shown[0])
        self.until(lambda run: {state for _, state in self.delivery()} == {"seen"})
        waiter = self.hook("wait", "Stop", background=True)
        for _ in range(3):
            self.worker.tick()
        time.sleep(.6)
        self.assertIsNone(waiter.poll())
        self.assertEqual(self.lead_turns(), [])

    def serve(self):
        """Доска для скрипта, который хук запускает отдельным процессом."""
        test = self

        class Board(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                reply = json.dumps(api.api_dispatch_request(
                    self.path.rsplit("/", 1)[-1], api.DispatchIn(**body), test.request)).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Board)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        config.save_project_config(self.tasks, {"port": server.server_port})
        hooks = self.tasks.parent / ".claude/hooks"
        shutil.copytree(test_claude_agent.HOOK.parent, hooks, ignore=shutil.ignore_patterns("__pycache__"))
        hook = patch.object(test_claude_agent, "HOOK", hooks / test_claude_agent.HOOK.name)
        hook.start()
        self.addCleanup(hook.stop)

    def test_events_of_closed_chat_are_shown_when_it_opens(self):
        self.lead()
        self.script("start", "TASK-042", "Возьми")
        self.hook("event", "Stop", prompt_id="p0", last_assistant_message="Поручил")
        session = self.until(lambda run: run["state"] == "idle")["session_id"]
        self.request_run("blocked", "Нет доступа", session, request_id="b1")
        self.worker.tick()  # Событие выдано чату, но показать его он не успел.
        self.assertEqual(self.delivery()[-1][1], "verifying")
        self.hook("event", "SessionEnd", reason="other")
        self.ask(session)
        self.until(lambda run: {state for _, state in self.delivery()} == {"inbox"})
        self.assertEqual(self.lead_turns(), [])
        self.serve()
        self.hook("event", "SessionStart", source="resume")
        waiter = self.hook("wait", "SessionStart", background=True)
        text = self.show(waiter, "p1")
        self.assertIn("Нет доступа", text)
        self.assertIn("Какой цвет?", text)
        event = self.script("inbox")["events"][0]
        self.script("seen", "TASK-042", "--event-id", str(event["id"]))
        process = self.hook("event", "UserPromptSubmit", background=True, prompt="Есть новости?", prompt_id="p2")
        self.assertEqual(process.wait(15), 0)
        context = json.loads(process.stdout.read())["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("Нет доступа", context)
        self.assertIn("Какой цвет?", context)

    def test_interrupted_showing_returns_event_to_inbox(self):
        self.lead()
        self.script("start", "TASK-042", "Возьми")
        self.hook("event", "Stop", prompt_id="p0")
        session = self.until(lambda run: run["state"] == "idle")["session_id"]
        self.ask(session)
        self.worker.tick()
        waiter = self.hook("wait", "Stop", background=True)
        self.assertEqual(waiter.wait(15), 2)
        self.hook("event", "UserPromptSubmit", prompt=waiter.stderr.read().decode("utf-8"), prompt_id="p1")
        self.hook("event", "UserPromptSubmit", prompt="стоп", prompt_id="p2")
        self.hook("event", "Stop", prompt_id="p2")
        self.until(lambda run: self.delivery()[-1][1] == "inbox")

    def test_lead_answers_returns_and_accepts(self):
        self.lead()
        self.script("start", "TASK-042", "Возьми")
        self.hook("event", "Stop", prompt_id="p0")
        run = self.until(lambda run: run["state"] == "idle")
        session, target = run["session_id"], self.ask(run["session_id"])
        self.script("reply", "TASK-042", "Берём синий", "--run-id", str(target["run_id"]),
                    "--executor-session-id", session, "--question-id", target["question_id"],
                    "--question-version", str(target["question_version"]), "--request-id", "a1")
        executor = type("Address", (), {"session": session})
        self.address, chat = executor, self.address
        self.home = self.fake
        self.until(lambda run: len(self.transcript()) == 2)
        append_note(self.task("TASK-042", "development"), "Берём синий", "человек")
        self.request_run("resolve", "Берём синий", session, question_id=target["question_id"],
                         question_version=target["question_version"])
        (Path(run["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
        self.deliver(session)
        self.script("return", "TASK-042", "Исправь отступ", "--request-id", "r1")
        self.until(lambda run: len(self.transcript()) == 3)
        self.assertIn("Исправь отступ", self.transcript()[2]["text"])
        self.task("TASK-042", "development")
        self.deliver(session)
        with self.assertRaises(HTTPException) as error:
            self.request_run("confirm", "Проверил", "чужой", harness="claude")
        self.assertEqual(error.exception.status_code, 403)
        self.script("confirm", "TASK-042", "Проверил")
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "confirmed")

    def deliver(self, session):
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, session)
        self.task("TASK-042", "testing")
        self.until(lambda run: run["state"] == "ready")

    def run_copied(self, command, home):
        """Вставить команду в терминал текущей системы из посторонней папки."""
        shell = (["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command]
                 if os.name == "nt" else ["sh", "-c", command])
        subprocess.run(shell, cwd=home, check=True, capture_output=True, timeout=60)
        return json.loads((home / "вызов.json").read_text("utf-8"))

    def cards(self):
        """Команды из карточки и из панели диспетчера."""
        card = api.api_dispatch_state("TASK-042")["dispatch"]
        [panel] = api.api_dispatch_overview()["projects"][0]["runs"]
        for key in ("lead_open", "executor_open"):
            self.assertEqual(card[key], panel[key])
        return card

    def test_copied_command_opens_chat_in_its_folder(self):
        chat = self.lead()
        self.script("start", "TASK-042", "Возьми")
        run = self.until(lambda run: run["session_id"])
        home = self.data / "папка с пробелом и 'кавычкой'"
        home.mkdir()
        program = home / "моя обёртка.py"
        program.write_text("import json, os, pathlib, sys\n"
                           "pathlib.Path(__file__).with_name('вызов.json').write_text("
                           "json.dumps([os.getcwd(), sys.argv[1:]]), 'utf-8')\n", encoding="utf-8")
        api.api_save_config(api.ConfigIn(updates={"launch_commands": {
            "claude": f'"{sys.executable}" "{program}" --мой "два слова" -a.b'}}))
        card = self.cards()
        self.assertEqual(card["executor_open"]["terminal"], "PowerShell" if os.name == "nt" else "терминал")
        own = ["--мой", "два слова", "-a.b", "--resume"]
        cwd, args = self.run_copied(card["executor_open"]["command"], home)
        self.assertEqual((Path(cwd).resolve(), args), (Path(run["cwd"]).resolve(), [*own, run["session_id"]]))
        cwd, args = self.run_copied(card["lead_open"]["command"], home)
        self.assertEqual((Path(cwd).resolve(), args), (self.tasks.parent.resolve(), [*own, chat]))
        # Личная команда нужна только человеку: агентам и в их журналы она не попадает
        self.assertNotIn("обёртка", json.dumps(self.request_run("status"), ensure_ascii=False))

    def assert_history_opens_from_project(self, run):
        cwd = Path(run["cwd"])
        end = time.monotonic() + 15
        while cwd.exists() and time.monotonic() < end:
            self.worker.tick()
            time.sleep(.05)
        self.assertFalse(cwd.exists())
        self.worker.tick()
        command = api.api_dispatch_state("TASK-042")["workspace"]["executor_open"]["command"]
        self.assertIn(str(self.tasks.parent), command)
        self.assertNotIn(cwd.name, command)
        self.assertTrue(command.endswith(f"claude --resume {run['session_id']}"), command)

    def test_history_of_accepted_task_opens_from_project(self):
        session = self.launch()
        run = self.until(lambda run: run["state"] == "idle")
        (Path(run["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
        self.task("TASK-042", "development")
        self.deliver(session)
        self.request_run("confirm", "Проверил")
        self.task("TASK-042", "done")
        self.request_run("cleanup", source="reviewer")
        self.assert_history_opens_from_project(run)

    def test_history_of_cancelled_task_opens_from_project(self):
        self.launch()
        run = self.until(lambda run: run["state"] == "idle")
        self.cancel_fixture()
        self.assert_history_opens_from_project(run)

    def test_codex_chat_has_no_terminal_command(self):
        self.enable()
        self.request_run(text="Возьми", executor_harness="claude")
        card = self.cards()
        self.assertIsNone(card["lead_open"])

    def test_open_command_text_for_each_system(self):
        folder = self.data / "it's [мой] проект"
        folder.mkdir()
        api.api_save_config(api.ConfigIn(updates={"launch_commands": {}}))
        self.assertEqual(chat_command("claude", "id-1", folder, windows=False)["command"],
                         f"cd {shlex.quote(str(folder))} && claude --resume id-1")
        quoted = str(folder).replace("'", "''")
        self.assertEqual(chat_command("claude", "id-1", folder, windows=True)["command"],
                         f"cd -LiteralPath '{quoted}'; claude --resume id-1")
        plain = self.data
        self.assertEqual(chat_command("claude", "id-1", plain, windows=True),
                         {"command": f"cd '{plain}'; claude --resume id-1", "terminal": "PowerShell"})

    def test_queue_from_claude_code_recovers_with_closed_chat(self):
        self.lead()
        self.queue_board("TASK-042", "TASK-041")
        queue = self.script("queue", "start", "Разбери очередь", "--mode", "automatic", "--all",
                            "--request-id", "q1")["queue"]
        self.hook("event", "SessionEnd", reason="other")
        run = self.until(lambda run: run["recovery"])
        self.assertEqual((run["harness"], run["lead_harness"]), ("claude", "claude"))
        self.assertIn("без сдачи", run["recovery"]["text"])
        end = time.monotonic() + 15
        while not self.lead_turns() and time.monotonic() < end:
            self.worker.tick()
            time.sleep(.05)
        turn, = self.lead_turns()
        self.assertIn("Разбери остановку как ведущий", turn["text"])
        self.assertNotIn("TASKMARK_EXECUTOR", turn["env"])
        self.until(lambda run: ("recovery_unfinished", "seen") in self.delivery())
        self.assertEqual(len(self.lead_turns()), 1)
        paused = self.script("queue", "pause", "--queue-id", str(queue["id"]), "--request-id", "q2")["queue"]
        self.assertEqual(paused["state"], "paused")
        self.assertIsNone(dispatch.store.find(self.tasks, "TASK-041"))

    def test_deployed_settings_wake_chat_only_when_it_is_free(self):
        api.api_scaffold(api.ScaffoldIn(harnesses={"claude": True}))
        path = self.tasks.parent / ".claude/settings.json"
        hooks = json.loads(path.read_text("utf-8"))["hooks"]
        waiting = {event for event, entries in hooks.items() for entry in entries for hook in entry["hooks"]
                   if hook.get("asyncRewake") and hook["command"].endswith("dispatch-chat.py\" wait")}
        self.assertEqual(waiting, {"SessionStart", "Stop"})
        before = path.read_bytes()
        api.api_scaffold(api.ScaffoldIn(harnesses={"claude": True}))
        self.assertEqual(path.read_bytes(), before)


del Base  # Иначе раннер ещё раз соберёт отсюда все тесты диспетчера.


def claude_busy(*_args, **_kwargs):
    from backend.agents import SessionBusy
    raise SessionBusy("занят")


if __name__ == "__main__":
    unittest.main()
