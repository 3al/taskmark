"""Поручение исполнителю Claude Code через API. Подставной только сам CLI."""

import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend import app as api, dispatch
from backend.agents import claude as claude_agent
from backend.agents.claude import Claude
from backend.agents.claude_executor import ClaudeExecutor
from backend.agents.codex import CodexAgent
from backend.notes import append_note
from tests import test_claude_agent, test_dispatch

Base = test_dispatch.DispatchTest


class ClaudeDispatchTest(unittest.TestCase):
    project, write_trust, task = Base.project, Base.write_trust, Base.task
    request_run, enable, state, git = Base.request_run, Base.enable, Base.state, Base.git
    send_reply, send_message, run_script = Base.send_reply, Base.send_message, Base.run_script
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

    def test_claude_code_does_not_lead_yet(self):
        self.enable()
        with self.assertRaises(HTTPException):
            self.request_run(harness="claude")
        with self.assertRaisesRegex(HTTPException, "Ведущий чат в Claude Code"):
            self.start_queue(all_tasks=True, harness="claude")


del Base  # Иначе раннер ещё раз соберёт отсюда все тесты диспетчера.


def claude_busy(*_args, **_kwargs):
    from backend.agents import SessionBusy
    raise SessionBusy("занят")


if __name__ == "__main__":
    unittest.main()
