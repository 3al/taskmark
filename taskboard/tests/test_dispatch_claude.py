"""Поручение исполнителю Claude Code через API. Подставной только сам CLI."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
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
        os.environ.pop("CLAUDE_CONFIG_DIR", None)  # Настоящие журналы запустившего тесты не читаются.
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
        target = self.ask(session)
        target["executor_session_id"] = target.pop("session_id")
        self.request_run("reply", "Берём синий", request_id="lead-answer", **target)
        self.until(lambda run: len(self.transcript()) == 2 and run.get("reply_delivery") == "delivered")
        self.assertIn("Берём синий", self.transcript()[1]["text"])
        question = self.state()
        self.assertEqual(question["reply_delivery"], "delivered")
        self.assertFalse(question["can_reply"])
        panel = api.api_dispatch_overview()["projects"][0]["runs"][0]
        self.assertEqual(panel["reply_delivery"], "delivered")
        self.assertNotEqual(panel["display_state"], "question")
        append_note(self.task("TASK-042", "development"), "Берём синий", "человек")
        self.request_run("resolve", "Берём синий", session, question_id=question["question_id"],
                         question_version=question["question_version"])
        (cwd / "message.txt").write_text("правка\n", encoding="utf-8")
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, session)
        self.task("TASK-042", "testing")
        self.until(lambda run: run["state"] == "ready")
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

    def test_own_rules_edit_does_not_stop_the_work(self):
        rules = self.tasks.parent / "CLAUDE.md"
        rules.write_text("Правила проекта\n", encoding="utf-8")
        self.git("add", "CLAUDE.md")
        self.git("commit", "-m", "Правила")
        session = self.launch("ОБРЫВ")
        cwd = Path(self.until(lambda run: run["state"] == "failed")["cwd"])
        (cwd / "CLAUDE.md").write_text("Правила проекта\nКоманда из задачи\n", encoding="utf-8")
        self.task("TASK-042", "development")
        self.request_run("resume", request_id="own-rules")
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "idle")
        self.send_reply(self.ask(session))
        self.until(lambda run: len(self.transcript()) == 3 and run["state"] == "waiting")
        self.assertEqual(self.state()["session_id"], session)
        self.assertIn("Команда из задачи", (cwd / "CLAUDE.md").read_text(encoding="utf-8"))

    def test_outdated_rules_are_updated_before_the_next_turn(self):
        rules = self.tasks.parent / "CLAUDE.md"
        rules.write_text("Правила проекта\n", encoding="utf-8")
        self.git("add", "CLAUDE.md")
        self.git("commit", "-m", "Правила")
        session = self.launch("ОБРЫВ")
        cwd = Path(self.until(lambda run: run["state"] == "failed")["cwd"])
        self.task("TASK-042", "development")
        rules.write_text("Новые правила\n", encoding="utf-8")
        self.request_run("resume", request_id="new-rules")
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "idle")
        self.assertEqual((cwd / "CLAUDE.md").read_text(encoding="utf-8"), "Новые правила\n")
        note = "файлы из основной папки: CLAUDE.md.\nПеречитай эти файлы целиком"
        self.assertIn(note, self.transcript()[1]["text"])
        self.send_reply(self.ask(session))
        self.until(lambda run: len(self.transcript()) == 3 and run["state"] == "waiting")
        self.assertNotIn("Перечитай эти файлы", self.transcript()[2]["text"])
        self.assertEqual(self.state()["session_id"], session)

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
                self.close_all()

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
        text = waiter.stderr.read().decode("utf-8").replace("\r\n", "\n")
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
        self.assertEqual(self.script("inbox", "--interrupted")["summary"],
                         "В работе:\n- TASK-042 · Проверка. Её выполняет этот чат.")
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

    def opened(self, source="resume"):
        """Человек снова открыл чат. Возвращает ожидание, которое может начать ход."""
        self.hook("event", "SessionStart", source=source)
        return self.hook("wait", "SessionStart", background=True)

    def assert_silent(self, waiter, reason):
        time.sleep(3.5)
        self.assertIsNone(waiter.poll(), reason)

    def assert_no_summary(self, reason):
        """Чат открыли, и начинать ход нечем: ожидание решило молчать и дождалось обычного события."""
        inbox = self.root / self.chat / "chat/inbox"
        inbox.mkdir(exist_ok=True)
        waiter = self.opened()
        (inbox / "probe.json").write_text(json.dumps({"text": "Обычное событие"}), encoding="utf-8")
        # Входящие чата ожидание читает только после решения о сводке, поэтому её текст пришёл бы первым.
        self.assertEqual(waiter.wait(15), 2, reason)
        self.assertEqual(waiter.stderr.read().decode("utf-8").strip(), "[taskmark:probe] Обычное событие", reason)
        (inbox.parent / "taken/probe.json").unlink()

    def summary_mark(self):
        """Отметка чата о выданной сводке."""
        return json.loads((self.root / self.chat / "chat/summary.json").read_text("utf-8"))

    def cut_chat(self):
        """Чат закрыли посреди хода, в котором он поручил задачу. Возвращает сессию исполнителя."""
        self.lead()
        self.serve()
        self.script("start", "TASK-042", "Возьми")
        session = self.until(lambda run: run["state"] == "idle")["session_id"]
        self.hook("event", "SessionEnd", reason="other")
        return session

    def summary_given(self):
        """Чат снова открыт и сводку об оборванном ходе уже получил, см. `summary_mark`."""
        self.hook("event", "SessionStart", source="resume")
        folder = self.root / self.chat / "chat"
        [turn] = (folder / "turns").glob("*.json")
        (folder / "summary.json").write_text(json.dumps({"turn": turn.stem, "process": self.chat_process()}),
                                             encoding="utf-8")

    def chat_process(self):
        return json.loads((self.root / self.chat / "chat/state.json").read_text("utf-8"))["process"]

    def cut_turn(self, **fields):
        """Поправить запись последнего хода чата."""
        path = max((self.root / self.chat / "chat/turns").glob("*.json"),
                   key=lambda item: json.loads(item.read_text("utf-8"))["started"])
        path.write_text(json.dumps({**json.loads(path.read_text("utf-8")), **fields}), encoding="utf-8")

    def test_chat_closed_in_the_middle_of_a_turn_continues_itself(self):
        self.lead()
        self.serve()
        self.script("start", "TASK-042", "Возьми")
        session = self.until(lambda run: run["state"] == "idle")["session_id"]
        with dispatch.store.connection() as db:  # Сданная работа другого ведущего.
            db.execute("""
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, request, state, source_session_id)
                VALUES (?, 'TASK-041', 'чужая', 'codex', 'Возьми', 'ready', 'other')""", (str(self.tasks),))
        self.task("TASK-041", "testing")
        self.ask(session)
        self.hook("event", "SessionEnd", reason="other")
        self.until(lambda run: self.delivery()[-1][1] == "inbox")
        waiter = self.opened()
        self.assertEqual(waiter.wait(15), 2, "ход начинается без реплики пользователя")
        text = waiter.stderr.read().decode("utf-8").replace("\r\n", "\n")
        self.assertIn("не закончился. Продолжи работу сейчас", text)
        self.assertIn("не слова пользователя", text)
        self.assertRegex(text, r"Ждут ответа:\n- TASK-042 · Проверка\.")
        self.assertIn('"kind": "question"', text, "накопленные события приходят в том же сообщении")
        self.assertNotIn("TASK-041", text)
        self.assertNotIn("олного прогона", text, "в проекте фонового прогона нет")
        [turn] = (self.root / self.chat / "chat/turns").glob("*.json")
        self.assertEqual(self.summary_mark(), {"turn": turn.stem, "process": self.chat_process()})

    def test_chat_crashed_during_the_continued_turn_continues_again(self):
        self.cut_chat()
        self.summary_given()
        # Окно закрыли аварийно посреди хода со сводкой: SessionEnd не пришёл, процесса больше нет.
        self.hook("event", "UserPromptSubmit", prompt="Входящие Taskmark для ведущего чата.", prompt_id="p1")
        state = self.root / self.chat / "chat/state.json"
        state.write_text(json.dumps({**json.loads(state.read_text("utf-8")),
                                     "process": {"pid": os.getpid(), "started": "0"}}), encoding="utf-8")
        text = self.show(self.opened(), "p2")
        self.assertIn("Продолжи работу сейчас", text)

    def test_chat_with_a_finished_turn_and_seen_events_stays_silent(self):
        self.ask(self.cut_chat())
        self.until(lambda run: self.delivery()[-1][1] == "inbox")
        self.hook("event", "SessionStart", source="resume")
        self.hook("event", "UserPromptSubmit", prompt="Входящие Taskmark для ведущего чата.", prompt_id="p1")
        self.hook("event", "Stop", prompt_id="p1", last_assistant_message="Сообщил")
        event, = self.script("inbox")["events"]
        self.script("seen", "TASK-042", "--event-id", str(event["id"]))
        self.hook("event", "SessionEnd", reason="other")
        self.assert_no_summary("ход завершён, сводка не нужна")

    def full_run(self, kind, tip, text):
        """Исход фонового полного прогона."""
        run_id = self.state()["run_id"]
        with dispatch.store.connection() as db:
            dispatch.store._fact(db, run_id, kind, text, tip)

    def test_summary_names_delivered_work_and_the_last_full_run(self):
        self.lead()
        self.script("start", "TASK-042", "Возьми")
        session = self.until(lambda run: run["state"] == "idle")["session_id"]
        self.task("TASK-042", "development")
        (Path(self.state()["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
        self.request_run("result", "Готово", session)
        self.deliver(session)
        self.task("TASK-042", "testing")
        self.until(lambda run: run["state"] == "ready")
        for event in self.script("inbox")["events"]:
            self.script("seen", "TASK-042", "--event-id", str(event["id"]))

        self.assertEqual(self.script("inbox", "--interrupted")["summary"],
                         "Сдано и не принято:\n- TASK-042 · Проверка.", "фонового прогона в проекте нет")
        self.full_run("full_run_failed", "a" * 40, "Полный прогон провален. Внесены: TASK-041.")
        self.assertIn("Сдано и не принято:\n- TASK-042 · Проверка. Итога полного прогона ещё нет.",
                      self.script("inbox", "--interrupted")["summary"])
        self.full_run("full_run_failed", "b" * 40, "Полный прогон провален. Внесены: TASK-042.")
        self.assertIn("Полный прогон провален (bbbbbbb, ", self.script("inbox", "--interrupted")["summary"])
        self.full_run("full_run_passed", "c" * 40, "Полный прогон прошёл. Ждут приёмки: TASK-041, TASK-042.")
        found = self.script("inbox", "--interrupted")
        self.assertIn("Полный прогон прошёл (ccccccc, ", found["summary"])
        self.assertEqual((found["events"], found["open"]), ([], True))

        self.script("confirm", "TASK-042", "Принято")
        self.assertEqual(self.script("inbox", "--interrupted"),
                         {"events": [], "summary": "Открытых поручений у этого чата нет.", "open": False})

    def test_opened_chat_gets_the_summary_of_delivered_work(self):
        self.lead()
        self.serve()
        self.script("start", "TASK-042", "Возьми")
        self.until(lambda run: run["state"] == "idle")
        self.task("TASK-042", "testing")
        with dispatch.store.connection() as db:  # Настоящую сдачу проверяет тест сводки выше.
            db.execute("UPDATE dispatch_runs SET state = 'ready'")
        self.full_run("full_run_passed", "c" * 40, "Полный прогон прошёл. Ждут приёмки: TASK-041, TASK-042.")
        self.hook("event", "StopFailure", prompt_id="p0")  # Ход кончился ошибкой, чат закрыли.
        self.hook("event", "SessionEnd", reason="other")
        text = self.show(self.opened(), "p1")
        self.assertIn("Сдано и не принято:\n- TASK-042 · Проверка. Полный прогон прошёл (ccccccc, ", text)
        self.assertNotIn("События в JSON", text)

    def test_chat_closed_while_recording_acceptance_finishes_it(self):
        self.cut_chat()
        self.hook("event", "SessionStart", source="resume")
        self.hook("event", "UserPromptSubmit", prompt="Принято", prompt_id="p2")
        with dispatch.store.connection() as db:  # Ответ доски после настоящей приёмки проверяет тест сводки выше.
            db.execute("UPDATE dispatch_runs SET state = 'closed'")
        self.hook("event", "SessionEnd", reason="other")
        text = self.show(self.opened(), "p3")
        self.assertIn("Продолжи работу сейчас", text)
        self.assertIn("Открытых поручений у этого чата нет", text)

    def test_long_interrupted_chat_reports_and_asks(self):
        self.lead()
        self.serve()
        self.script("start", "TASK-042", "Возьми")
        self.until(lambda run: run["state"] == "idle")
        self.hook("event", "SessionEnd", reason="other")
        self.cut_turn(started=time.time() - 25 * 3600)
        text = self.show(self.opened(), "p1")
        self.assertIn("TASK-042 · Проверка", text)
        self.assertIn("спроси, продолжать ли", text)
        self.assertIn("ничего не доделывай", text)
        self.assertNotIn("Продолжи работу сейчас", text)

        self.hook("event", "UserPromptSubmit", prompt="Дальше", prompt_id="p2")
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET state = 'closed'")
        self.hook("event", "SessionEnd", reason="other")
        self.cut_turn(started=time.time() - 25 * 3600)
        self.assert_silent(self.opened(), "сообщать нечего")

    def test_former_lead_does_not_continue_transferred_work(self):
        self.lead()
        self.serve()
        self.script("start", "TASK-042", "Возьми")
        self.until(lambda run: run["state"] == "idle")
        self.hook("event", "SessionEnd", reason="other")
        self.assertIn("TASK-042", self.script("inbox", "--interrupted")["summary"])
        self.take_over(self.codex_script, "--executor", "same")
        self.assert_silent(self.opened(), "работу ведёт другой чат")
        process = self.hook("event", "UserPromptSubmit", background=True, prompt="Привет", prompt_id="p1")
        self.assertEqual((process.wait(15), process.stdout.read()), (0, b""))
        self.hook("event", "SessionEnd", reason="other")
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET state = 'closed'")
        self.script("start", "TASK-041", "Возьми другую")
        self.assertRegex(self.show(self.opened(), "p2"), r"В работе:\n- TASK-041")

    def test_person_who_writes_first_gets_the_summary_with_the_answer(self):
        self.lead()
        self.serve()
        self.script("start", "TASK-042", "Возьми")
        self.until(lambda run: run["state"] == "idle")
        self.hook("event", "SessionEnd", reason="other")

        def reply(prompt):
            process = self.hook("event", "UserPromptSubmit", background=True, prompt=prompt, prompt_id=prompt)
            self.assertEqual(process.wait(15), 0)
            return process.stdout.read().decode("utf-8")

        self.hook("event", "SessionStart", source="resume")
        context = json.loads(reply("Что нового?"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("TASK-042 · Проверка", context)
        self.assertIn("вместе с ответом", context)
        self.assertEqual(reply("Стоп, другое"), "", "прерванный Esc ход в открытом чате сводки не даёт")
        waiter = self.opened("compact")
        self.assert_silent(waiter, "сжатие посреди хода обрывом не считается")
        self.hook("event", "Stop", prompt_id="Стоп, другое")
        self.assert_silent(waiter, "и после хода сводки нет")

    def test_chat_opens_twice_but_gets_one_summary(self):
        self.cut_chat()
        first = self.opened("startup")
        time.sleep(.5)
        second = self.opened()
        self.assertEqual(sorted([first.wait(15), second.wait(15)]), [0, 2])
        [turn] = (self.root / self.chat / "chat/turns").glob("*.json")
        self.assertEqual(self.summary_mark(), {"turn": turn.stem, "process": self.chat_process()})

    def test_late_opening_does_not_repeat_the_summary(self):
        self.cut_chat()
        self.summary_given()
        # Хук сработал ещё раз, пока среда начинает ход со сводкой.
        self.assert_no_summary("сводка уже отдана")

    def test_finished_turn_with_the_summary_is_not_reported_again(self):
        self.cut_chat()
        self.summary_given()
        self.hook("event", "UserPromptSubmit", prompt="Входящие Taskmark для ведущего чата.", prompt_id="p1")
        self.hook("event", "SessionStart", source="resume")
        self.hook("event", "Stop", prompt_id="p1")
        self.hook("event", "SessionEnd", reason="other")
        self.assert_no_summary("ход со сводкой завершён")

    def test_chat_continues_itself_when_the_board_is_off(self):
        self.lead()
        self.serve()
        self.script("start", "TASK-042", "Возьми")
        self.until(lambda run: run["state"] == "idle")
        self.hook("event", "SessionEnd", reason="other")
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        config.save_project_config(self.tasks, {"port": port})
        text = self.show(self.opened(), "p1")
        self.assertIn("Продолжи работу сейчас", text)
        self.assertIn("Taskmark сейчас не отвечает, поэтому сводки поручений нет", text)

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

        # Принятую задачу дорабатывает новый исполнитель в новой папке.
        self.queue_board("TASK-042")
        self.script("return", "TASK-042", "Поправь цвет", "--request-id", "r2")
        fresh = self.until(lambda run: run["session_id"] and run["session_id"] != session)
        self.assertEqual((fresh["harness"], fresh["lead_harness"]), ("claude", "claude"))
        self.assertNotEqual(fresh["cwd"], run["cwd"])
        self.address = type("Address", (), {"session": fresh["session_id"]})
        self.until(lambda run: len(self.transcript()) == 1)
        self.assertIn("Поправь цвет", self.transcript()[0]["text"])
        self.assertEqual((Path(fresh["cwd"]) / "message.txt").read_text(encoding="utf-8"), "правка\n")

    def close_all(self):
        """Следующий случай начинается без прежних поручений и лимитов."""
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET state = 'closed'")
            db.execute("DELETE FROM dispatch_limits")

    def limit(self, **info):
        """Пока файл на месте, каждый ход подставного Claude Code упирается в лимит."""
        (self.fake / "limit").write_text(json.dumps(info), encoding="utf-8")

    def panel(self):
        return api.api_dispatch_overview()["projects"][0]["runs"][0]

    def at(self, moment):
        clock = patch.object(dispatch, "time", return_value=moment)
        clock.start()
        self.addCleanup(clock.stop)
        return clock

    def limited(self, reset):
        self.limit(resetsAt=reset)
        session = self.launch()
        self.until(lambda run: run["recovery"])
        self.task("TASK-042", "development")
        return session

    def ticks(self):
        for _ in range(5):
            self.worker.tick()
            time.sleep(.05)

    def test_limit_continues_once_in_same_session(self):
        reset = int(time.time()) + 3600
        session = self.limited(reset)
        shown = self.panel()
        self.assertIn(time.strftime("%d.%m.%Y %H:%M", time.localtime(reset)), shown["detail"])
        self.assertGreaterEqual(shown["next_probe"], reset)
        self.ticks()
        self.assertEqual(len(self.transcript()), 1)
        # Лимит ещё действует: среда назвала новый срок.
        self.limit(resetsAt=reset + 3600)
        clock = self.at(shown["next_probe"])
        self.until(lambda run: len(self.transcript()) == 2 and run["recovery"])
        self.ticks()
        self.assertEqual(len(self.transcript()), 2)
        later = self.panel()["next_probe"]
        self.assertGreaterEqual(later, reset + 3600)
        clock.stop()
        (self.fake / "limit").unlink()
        self.restart()
        self.at(later)
        self.until(lambda run: len(self.transcript()) == 3 and run["state"] == "idle")
        self.restart()
        self.ticks()
        history = self.transcript()
        self.assertEqual(len(history), 3)
        self.assertIn("Лимит Claude Code восстановлен", history[2]["text"])
        self.assertEqual(self.state()["session_id"], session)

    def test_limit_restored_while_board_was_off(self):
        reset = int(time.time()) + 3600
        self.limit(resetsAt=reset)
        self.launch()
        for holder in claude_agent._holders:
            holder.wait(10)
        self.task("TASK-042", "development")
        (self.fake / "limit").unlink()
        self.restart()
        self.at(reset + 7200)
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "idle")

    def test_limit_waits_for_the_longest_window(self):
        reset = int(time.time()) + 3600
        self.limit(resetsAt=reset, unifiedWindows={
            "five_hour": {"status": "rejected", "resetsAt": reset},
            "seven_day": {"status": "rejected", "resetsAt": reset + 9000}})
        self.launch()
        self.until(lambda run: run["recovery"])
        self.assertGreaterEqual(self.panel()["next_probe"], reset + 9000)

    def test_limit_does_not_continue_against_user(self):
        for name in ("отмена", "пауза", "вопрос"):
            with self.subTest(name):
                reset = int(time.time()) + 3600
                session = self.limited(reset)
                due = self.panel()["next_probe"]
                if name == "отмена":
                    dispatch.store.cancel_limit(self.tasks, "TASK-042", self.state()["run_id"],
                                                self.state()["recovery"]["id"])
                elif name == "пауза":
                    self.task("TASK-042", "development", extra="paused: Ждём решение\n")
                else:
                    self.ask(session)
                (self.fake / "limit").unlink()
                clock = self.at(due)
                self.ticks()
                clock.stop()
                self.assertEqual(len(self.transcript()), 1)
                self.close_all()
                self.task("TASK-042")

    def test_limit_without_reset_is_probed_every_half_hour(self):
        for info in ({}, {"resetsAt": int(time.time()) - 60}):
            with self.subTest(info):
                self.limit(**info)
                self.launch()
                self.until(lambda run: run["recovery"])
                self.task("TASK-042", "development")
                self.assertIn("Срок неизвестен", self.panel()["detail"])
                self.assertIn("раз в 30 минут", self.panel()["recovery"]["next_step"])
                for sent in (2, 3):
                    due = self.panel()["next_probe"]
                    clock = self.at(due - 1)
                    self.ticks()
                    clock.stop()
                    self.assertEqual(len(self.transcript()), sent - 1)
                    if sent == 3:
                        (self.fake / "limit").unlink()
                    clock = self.at(due)
                    self.until(lambda run: len(self.transcript()) == sent
                               and (run["state"] == "idle" and bool(run["recovery"]) == (sent == 2)))
                    clock.stop()
                    if sent == 2:
                        self.assertEqual(self.panel()["next_probe"], due + 1800)
                # Ведущего зовут один раз, неудачная проба ему не нужна.
                stops = [item for item in self.delivery() if item[0] == "recovery_limit"]
                self.assertEqual([state == "expired" for _, state in stops][-2:], [False, True])
                self.close_all()
                self.task("TASK-042")

    PROXY = "Ошибка прокси: Tunnel connection failed: 502 Bad Gateway"

    def offline(self, text=PROXY, name="offline"):
        (self.fake / name).write_text(text, encoding="utf-8")

    def attempts(self):
        folder = self.root / self.state()["session_id"] / "messages"
        return len(list(folder.glob("*/[0-9]*")))

    def network_wait(self):
        return self.until(lambda run: run["waits"] == {"kind": "network"})

    def test_launch_is_repeated_until_the_network_returns(self):
        self.offline()
        start = int(time.time())
        clock = self.at(start)
        self.launch()
        run = self.network_wait()
        for count, pause in enumerate((60, 120, 300, 600, 900, 900), 1):
            due = self.panel()["next_probe"]
            self.assertEqual(due, start + pause)
            self.assertEqual((self.attempts(), self.panel()["display_state"]), (count, "network"))
            self.assertIn(f"502 Bad Gateway. Следующая попытка в {time.strftime('%H:%M', time.localtime(due))}.",
                          self.state()["detail"])
            clock.stop()
            clock = self.at(due - 1)
            self.ticks()
            self.assertEqual(self.attempts(), count)
            clock.stop()
            self.restart()
            clock, start = self.at(due), due
            if count == 6:
                (self.fake / "offline").unlink()
                break
            self.until(lambda run: self.attempts() == count + 1 and run["waits"])
        # Ведущего зовут один раз, когда сети нет уже полчаса.
        self.assertEqual([kind for kind, _ in self.delivery()], ["blocked"])
        done = self.until(lambda run: run["state"] == "idle" and not run["waits"])
        self.assertEqual(done["session_id"], run["session_id"])
        self.assertEqual(len(self.transcript()), 1)

    def test_lost_connection_to_the_service_is_repeated_without_wrapper(self):
        for text in ("API Error: Connection error.", "API Error: Unable to connect to API (ENOTFOUND)"):
            with self.subTest(text):
                self.offline(text, "no_api")
                self.launch()
                self.network_wait()
                due = self.panel()["next_probe"]
                self.assertEqual(len(self.transcript()), 1)
                (self.fake / "no_api").unlink()
                clock = self.at(due)
                self.until(lambda run: run["state"] == "idle" and not run["waits"])
                clock.stop()
                self.assertEqual(len(self.transcript()), 2)
                self.assertIn("не было связи. Выполни его", self.transcript()[1]["text"])
                self.close_all()

    def test_other_launch_failures_stop_at_once(self):
        for text in ("Ошибка прокси: Tunnel connection failed: 407 Proxy Authentication Required",
                     "Ошибка прокси: Выходной IP отличается от ожидаемого", "Что-то пошло не так"):
            with self.subTest(text):
                self.offline(text)
                self.launch()
                run = self.until(lambda run: run["state"] == "failed")
                self.assertIn(text, run["detail"])
                self.at(time.time() + 9000)
                self.ticks()
                self.assertEqual(self.attempts(), 1)
                self.close_all()

    def test_person_ends_or_hurries_waiting_for_network(self):
        self.offline()
        self.launch()
        self.network_wait()
        self.task("TASK-042", "development", extra="paused: Ждём\n")
        self.until(lambda run: run["state"] == "suspended")
        clock = self.at(time.time() + 9000)
        self.ticks()
        self.assertEqual(self.attempts(), 1)
        clock.stop()
        self.task("TASK-042", "development")
        self.until(lambda run: self.attempts() == 2 and run["waits"])
        (self.fake / "offline").unlink()
        self.request_run("resume", "Уточнение после сбоя", request_id="hurry")
        self.until(lambda run: len(self.transcript()) == 1 and run["state"] == "idle" and not run["waits"])
        self.assertIn("Возьми TASK-042", self.transcript()[0]["text"])
        self.assertIn("Уточнение после сбоя", self.transcript()[0]["text"])

    def test_queue_keeps_the_place_and_stop_ends_retries(self):
        self.lead()
        self.queue_board("TASK-042", "TASK-041")
        self.offline()
        queue = self.script("queue", "start", "Разбери", "--mode", "automatic", "--all", "--request-id", "q1")["queue"]
        run = self.network_wait()
        self.ticks()
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["dispatch"])
        self.script("queue", "stop", "--queue-id", str(queue["id"]), "--run-id", str(run["run_id"]),
                    "--turn-id", run["turn_id"], "--request-id", "q2")
        self.until(lambda run: (run["recovery"] or {}).get("reason") == "stopped")
        self.at(time.time() + 9000)
        self.ticks()
        self.assertEqual(self.attempts(), 1)

    def test_limit_stops_the_pass_but_not_the_other_harness(self):
        self.lead()
        self.queue_board("TASK-042", "TASK-041")
        self.task("TASK-043")
        reset = int(time.time()) + 3600
        self.limit(resetsAt=reset)
        self.script("queue", "start", "Разбери", "--mode", "automatic", "--all", "--request-id", "q1")
        first = self.until(lambda run: run["recovery"])
        self.task("TASK-042", "development")
        self.ticks()
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["dispatch"])
        queue = api.api_dispatch_overview()["projects"][0]["queue"]
        due = self.panel()["next_probe"]
        self.assertEqual(queue["pause"], {"until": due, "known": True, "task_id": "TASK-042", "more": True})
        self.assertEqual(queue["composition"]["started"], 1)

        self.request_run(task_id="TASK-043", source="codex-lead")
        self.worker.tick()
        other = self.request_run("status", task_id="TASK-043")["dispatch"]
        self.assertEqual((other["harness"], other["state"]), ("codex", "running"))

        (self.fake / "limit").unlink()
        self.at(due)
        self.ticks()
        waiting = next(run for run in api.api_dispatch_overview()["projects"][0]["runs"] if run["task_id"] == "TASK-042")
        self.assertEqual((waiting["display_state"], waiting["waits"], waiting["detail"]),
                         ("place", {"kind": "place", "task_id": "TASK-043"}, "Продолжится после TASK-043."))
        self.assertNotIn("Лимит исчерпан", str(self.state()))
        self.assertIsNone(api.api_dispatch_overview()["projects"][0]["queue"]["pause"])
        self.task("TASK-043", "done")
        self.codex.turn(other["session_id"], other["turn_id"], "completed")
        self.address, self.home = type("Address", (), {"session": first["session_id"]}), self.fake
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "idle")
        self.ticks()
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["dispatch"])

    def test_return_waits_for_limit_and_continues_from_review(self):
        session = self.launch()
        self.until(lambda run: run["state"] == "idle")
        self.task("TASK-042", "development")
        (Path(self.state()["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, session)
        self.task("TASK-042", "testing")
        self.until(lambda run: run["state"] == "ready")
        reset = int(time.time()) + 3600
        dispatch.store.set_limit("claude", reset)
        self.request_run("return", "Исправь отступ", request_id="r1")
        self.ticks()
        run = self.state()
        self.assertEqual((run["state"], run["waits"], self.panel()["display_state"]),
                         ("returning", {"kind": "limit"}, "limit_wait"))
        self.assertIn("Доработка начнётся после восстановления лимита Claude Code, ожидается "
                      + time.strftime("%d.%m.%Y %H:%M", time.localtime(reset)), run["detail"])
        self.assertEqual(len(self.transcript()), 1)
        # Доработка началась и сразу упёрлась в лимит, карточка осталась на проверке.
        self.limit(resetsAt=reset + 3600)
        clock = self.at(reset)
        self.until(lambda run: len(self.transcript()) == 2 and run["recovery"])
        clock.stop()
        (self.fake / "limit").unlink()
        self.at(self.panel()["next_probe"])
        self.until(lambda run: len(self.transcript()) == 3)
        self.assertIn("Лимит Claude Code восстановлен", self.transcript()[2]["text"])

    def test_limit_does_not_restart_work_that_was_handed_over(self):
        self.limited(int(time.time()) + 3600)
        self.task("TASK-042", "testing")
        (self.fake / "limit").unlink()
        self.at(self.panel()["next_probe"])
        self.ticks()
        self.assertEqual(len(self.transcript()), 1)

    def test_limit_waits_for_a_chat_that_became_busy(self):
        reset = int(time.time()) + 3600
        self.limited(reset)
        (self.fake / "limit").unlink()
        self.at(self.panel()["next_probe"])
        with patch.object(ClaudeExecutor, "send", side_effect=claude_busy):
            self.worker.tick()
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "idle")

    def test_queue_goes_in_order_and_stops_on_command(self):
        chat = self.lead()
        self.queue_board("TASK-041", "TASK-042")
        queue = self.script("queue", "start", "РАБОТАЙ", "--mode", "automatic", "--all", "--request-id", "q1")["queue"]
        end = time.monotonic() + 15
        view = queue
        while not (view["current"] and view["current"].get("turn_id")) and time.monotonic() < end:
            self.worker.tick()
            view = self.script("queue", "status")["queue"]
        current = view["current"]
        run = dispatch.store.find(self.tasks, "TASK-041")
        self.assertEqual((run["state"], run["id"], self.state()), ("running", current["run_id"], None))
        (Path(run["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
        # Подставной чат записывает ход не сразу. Остановленный раньше, он истории не оставит.
        while not (self.fake / f"{run['session_id']}.json").exists() and time.monotonic() < end:
            time.sleep(.05)
        self.script("queue", "stop", "--queue-id", str(queue["id"]), "--run-id", str(current["run_id"]),
                    "--turn-id", current["turn_id"], "--request-id", "q2")
        while not (run["detail"] or "").startswith("Ход остановлен") and time.monotonic() < end + 15:
            self.worker.tick()
            time.sleep(.05)
            run = dispatch.store.find(self.tasks, "TASK-041")
        self.assertIn("Ход остановлен", run["detail"])
        self.release()
        self.ticks()
        self.assertEqual((Path(run["cwd"]) / "message.txt").read_text("utf-8"), "правка\n")
        history = json.loads((self.fake / f"{run['session_id']}.json").read_text("utf-8"))
        self.assertEqual(len(history), 1)
        self.assertIsNone(self.state())
        self.assertEqual(self.script("queue", "status")["queue"]["state"], "paused")
        # Продолжение, сдача и следующая задача по порядку.
        self.task("TASK-041", "development")
        self.script("resume", "TASK-041", "--request-id", "r1")
        while dispatch.store.find(self.tasks, "TASK-041")["turn_id"] == run["turn_id"] and time.monotonic() < end + 30:
            self.worker.tick()
            time.sleep(.05)
        self.script("queue", "resume", "--queue-id", str(queue["id"]), "--request-id", "q3")
        self.ticks()
        self.assertIsNone(self.state(), "следующая задача ждёт сдачи предыдущей")
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, run["session_id"], task_id="TASK-041")
        self.task("TASK-041", "testing")
        self.queue_board("TASK-042")
        self.until(lambda run: run["session_id"])
        self.assertEqual(self.state()["source_session_id"], chat)

    def test_lead_continues_interrupted_queue_task_once(self):
        self.lead()
        self.queue_board("TASK-042")
        self.script("queue", "start", "ОБРЫВ", "--mode", "automatic", "--all", "--request-id", "q1")
        run = self.until(lambda run: run["recovery"])
        self.restart()
        self.task("TASK-042", "development")
        self.address = type("Address", (), {"session": run["session_id"]})
        self.home = self.fake
        for _ in range(2):
            self.script("resume", "TASK-042", "Доделай", "--event-id", str(run["recovery"]["id"]),
                        "--request-id", "r1")
            self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "idle")
        self.ticks()
        history = self.transcript()
        self.assertEqual(len(history), 2)
        self.assertIn("Доделай", history[1]["text"])
        self.assertNotIn("Возьми", history[1]["text"])
        self.assertEqual({item["cwd"] for item in history}, {run["cwd"]})

    def codex_script(self, *args, source="sender"):
        return json.loads(self.run_script("dispatch", *args, source=source))

    def take_over(self, call, *options):
        """Показать состав и принять его после согласия человека."""
        preview = call("transfer")
        keys = ",".join(item["key"] for item in preview["items"])
        self.assertTrue(keys, "передавать нечего")
        preview = call("transfer", "--items", keys)
        self.assertTrue(call("transfer", "--items", keys, "--confirm", preview["token"], *options)["transferred"])

    def test_control_moves_between_harnesses_and_back(self):
        chat = self.lead()
        self.request_run(text="Возьми", executor_harness="claude")
        session = self.until(lambda run: run["state"] == "idle")["session_id"]
        self.ask(session)
        self.assertEqual(self.script("transfer")["items"][0]["task"], "TASK-042")
        self.assertEqual(self.state()["source_session_id"], "sender", "просмотр ведущего не меняет")
        self.take_over(self.script)
        run = self.state()
        self.assertEqual((run["source_session_id"], run["lead_harness"], run["session_id"]),
                         (chat, "claude", session))
        self.assertEqual(self.codex_script("inbox")["events"], [])
        with self.assertRaises(HTTPException):
            self.codex_script("refresh", "TASK-042", "--request-id", "old")
        self.hook("event", "Stop", prompt_id="p0")
        self.worker.tick()  # Событие выдано чату, но показать его он не успел.
        self.assertEqual(self.delivery()[-1][1], "verifying")
        self.take_over(self.codex_script, "--executor", "same")
        run = self.state()
        self.assertEqual((run["source_session_id"], run["lead_harness"], run["session_id"]),
                         ("sender", "codex", session))
        waiter = self.hook("wait", "Stop", background=True)
        time.sleep(1)
        self.assertIsNone(waiter.poll(), "прежний ведущий события больше не получает")
        self.assertEqual([event["kind"] for event in self.codex_script("inbox")["events"]], ["question"])
        with self.assertRaises(HTTPException):
            self.script("refresh", "TASK-042", "--request-id", "old")

    def deliver_itself(self, call, session):
        """Чат берёт задачу себе и сдаёт её на проверку."""
        cwd = Path(call("start", "TASK-042", "Возьми", "--local")["cwd"])
        self.worker.tick()
        self.task("TASK-042", "development")
        (cwd / "message.txt").write_text("правка\n", encoding="utf-8")
        self.request_run("result", "Готов парсер", session)
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, session)
        self.task("TASK-042", "testing")
        return cwd

    def test_finished_work_of_unavailable_codex_chat_is_accepted_in_claude_code(self):
        chat = self.lead()
        self.codex.threads["sender"] = {"id": "sender", "cwd": str(self.tasks.parent), "status": {"type": "idle"},
                                        "turns": [{"id": "own", "status": "completed", "items": []}]}
        cwd = self.deliver_itself(self.codex_script, "sender")
        self.until(lambda run: run["state"] == "ready")
        project = api.api_dispatch_overview()["projects"][0]
        self.assertEqual([item["source"] for item in project["transfer"]["items"]], ["sender"])
        self.assertEqual(project["runs"][0]["participants"][0]["session_id"], "sender")
        self.codex.threads.clear()
        with self.assertRaises(HTTPException):
            self.script("confirm", "TASK-042", "Проверил")
        self.take_over(self.script)
        event, = self.script("inbox")["events"]
        self.assertEqual(event["kind"], "ready")
        self.assertIn("Готов парсер", event["text"])
        with self.assertRaisesRegex(HTTPException, "действующий ведущий"):
            self.codex_script("confirm", "TASK-042", "Проверил")
        self.script("confirm", "TASK-042", "Проверил")
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "confirmed")
        self.task("TASK-042", "done")
        self.script("cleanup", "TASK-042")
        end = time.monotonic() + 15
        while cwd.exists() and time.monotonic() < end:
            self.worker.tick()
        self.assertFalse(cwd.exists())
        self.assertEqual(dispatch.store.find(self.tasks, "TASK-042")["source_session_id"], chat)

    def test_work_of_chat_broken_right_after_delivery_is_accepted_in_codex(self):
        chat = self.lead()
        self.deliver_itself(self.script, chat)
        self.hook("event", "StopFailure", prompt_id="p0")  # Лимит сразу после сдачи.
        self.until(lambda run: run["state"] == "failed")
        self.take_over(self.codex_script)
        self.assertEqual(self.state()["state"], "ready")
        self.assertIn("Проверено", self.codex_script("inbox")["events"][0]["text"])
        with self.assertRaisesRegex(HTTPException, "действующий ведущий"):
            self.script("confirm", "TASK-042", "Проверил")
        self.codex_script("confirm", "TASK-042", "Проверил")
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "confirmed")

    def test_new_lead_reworks_finished_work_itself(self):
        chat = self.lead()
        cwd = self.deliver_itself(self.script, chat)
        self.hook("event", "Stop", prompt_id="p0", last_assistant_message="Сдал")
        self.until(lambda run: run["state"] == "ready")
        self.take_over(self.codex_script)
        with self.assertRaisesRegex(HTTPException, "dispatch start TASK-042 --local"):
            self.codex_script("return", "TASK-042", "Исправь отступ", "--request-id", "r1")
        answer = self.codex_script("start", "TASK-042", "Исправь отступ", "--local")
        self.assertEqual((answer["route"], Path(answer["cwd"])), ("local", cwd))
        self.assertEqual((cwd / "message.txt").read_text("utf-8"), "правка\n")
        self.assertEqual(self.state()["session_id"], "sender")

    def test_unfinished_work_of_chat_is_not_transferred(self):
        self.lead()
        self.script("start", "TASK-042", "Возьми", "--local")
        self.assertEqual(self.codex_script("transfer")["items"], [])

    def deliver(self, session):
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, session)
        self.task("TASK-042", "testing")
        self.until(lambda run: run["state"] == "ready")

    def run_copied(self, command, home, posix="sh"):
        """Вставить команду в терминал текущей системы из посторонней папки."""
        shell = (["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command]
                 if os.name == "nt" else [posix, "-c", command])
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
        self.check_copied_command()

    @unittest.skipUnless(os.name != "nt" and shutil.which("zsh"), "нет zsh, стандартной оболочки терминала macOS")
    def test_copied_command_opens_chat_in_zsh(self):
        self.check_copied_command("zsh")

    def check_copied_command(self, *shell):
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
        cwd, args = self.run_copied(card["executor_open"]["command"], home, *shell)
        self.assertEqual((Path(cwd).resolve(), args), (Path(run["cwd"]).resolve(), [*own, run["session_id"]]))
        cwd, args = self.run_copied(card["lead_open"]["command"], home, *shell)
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
        summary = self.script("inbox", "--interrupted")["summary"]
        self.assertIn("- TASK-042 · Проверка. Ход исполнителя остановился, причина в dispatch status TASK-042.", summary)
        self.assertIn(f"- Проход по очереди №{queue['id']}, на паузе.", summary)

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
