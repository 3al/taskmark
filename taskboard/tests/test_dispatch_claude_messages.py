"""Сообщения исполнителю Claude Code во время работы и вопросы после сдачи."""

import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend import app as api, dispatch, dispatch_codex
from backend.agents import claude as claude_agent
from tests import test_dispatch_claude

CHECKING = "Проверяем, может ли Claude Code ответить, не меняя файлы…"
UNCONFIRMED = "Claude Code не подтвердил, что ответит без правки файлов. Спросите ведущего."
UNAVAILABLE = "Claude Code сейчас недоступен. Поле появится, когда он ответит."


class ClaudeMessagesTest(unittest.TestCase):
    for _name in ("project", "write_trust", "task", "request_run", "enable", "state", "git", "run_script",
                  "send_message", "cancel_fixture", "task_status", "setUp", "finish", "release", "restart",
                  "until", "launch", "transcript"):
        locals()[_name] = getattr(test_dispatch_claude.ClaudeDispatchTest, _name)

    def flag(self, name, text=""):
        (self.fake / name).write_text(text, encoding="utf-8")

    def row(self, text):
        return next(row for row in self.state()["dialogue"] if row["text"] == text)

    def surfaces(self):
        """Карточка и диспетчер обязаны показывать одно и то же."""
        run, panel = self.state(), api.api_dispatch_overview()["projects"][0]["runs"][0]
        fields = ("can_message", "consultation", "consultation_notice", "dialogue")
        self.assertEqual([run[key] for key in fields], [panel[key] for key in fields])
        return run["can_message"], run["consultation_notice"]

    def working(self):
        session = self.launch("РАБОТАЙ")
        self.until(lambda run: run["state"] == "running" and self.transcript())
        return session

    def hand_over(self, session):
        self.task("TASK-042", "development")
        (Path(self.state()["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, session)
        self.task("TASK-042", "testing")

    def tick(self):
        self.worker.read_only_due = 0
        self.worker.tick()

    def handed(self, field=True):
        """Сданная работа. Поле для вопроса появляется само, когда режим чтения подтверждён."""
        session = self.launch()
        self.until(lambda run: run["state"] == "idle")
        self.hand_over(session)
        self.until(lambda run: run["state"] == "ready" and (run["can_message"] or not field))
        return session

    def ask(self, text="Почему кнопка синяя?", key="ask-1"):
        self.send_message(self.state(), request_id=key, text=text)

    def assert_kept(self, checks="Проверено\nДоска запущена"):
        run = self.state()
        self.assertEqual((self.task_status("TASK-042"), run["state"], run["checks"]), ("testing", "ready", checks))

    def test_message_joins_the_current_turn_once(self):
        self.working()
        self.send_message(self.state(), text="Проверь узкий экран")
        self.until(lambda run: run["dialogue"][0]["state"] == "verifying")
        self.restart()
        self.worker.tick()
        self.assertEqual(self.row("Проверь узкий экран")["state"], "verifying")
        self.flag("step")
        self.until(lambda run: any(row["kind"] == "reaction" for row in run["dialogue"]))
        self.assertEqual(self.state()["state"], "running")
        self.assertEqual([(row["kind"], row["text"], row.get("state")) for row in self.state()["dialogue"]],
                         [("message", "Проверь узкий экран", "delivered"),
                          ("reaction", "отклик на Проверь узкий экран", None)])
        self.surfaces()
        self.release()
        self.until(lambda run: run["state"] == "idle")
        [turn] = self.transcript()
        self.assertEqual(len(turn["added"]), 1)
        self.assertEqual(self.state()["dialogue"][-1]["text"], "ответ 1")

    def test_messages_keep_their_order(self):
        self.working()
        for number in ("Первое", "Второе"):
            self.send_message(self.state(), request_id=number, text=number)
        for number in range(2):
            self.until(lambda run: run["dialogue"][0]["state"] != "queued")
            self.flag("step")
            self.until(lambda run: len([row for row in run["dialogue"] if row["kind"] == "reaction"]) > number)
        self.assertEqual([text.splitlines()[-1] for text in self.transcript()[0]["added"]], ["Первое", "Второе"])

    def test_message_missing_the_turn_comes_next(self):
        self.working()
        self.send_message(self.state(), text="Поздно")
        self.release()
        self.until(lambda run: run["dialogue"][-1]["kind"] == "agent" and run["state"] == "idle")
        texts = [text for turn in self.transcript() for text in (turn["text"], *turn.get("added", ()))]
        self.assertEqual(len([text for text in texts if "Поздно" in text]), 1)
        self.assertEqual(self.row("Поздно")["state"], "delivered")

    def test_message_becomes_a_question_after_handing_over(self):
        session = self.working()
        self.send_message(self.state(), text="Поменяй цвет")
        self.until(lambda run: run["dialogue"][0]["state"] == "verifying")
        time.sleep(.2)  # Держатель передал сообщение среде, но команда ещё идёт.
        self.flag("handover")
        self.until(lambda run: run["dialogue"][0]["state"] == "queued")
        self.hand_over(session)
        self.flag("handed")
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(self.row("Поменяй цвет")["state"], "queued")
        self.release()
        self.until(lambda run: run["dialogue"][-1]["kind"] == "agent")
        work, question = self.transcript()
        self.assertNotIn("added", work)
        self.assertIn("Поменяй цвет", question["text"])
        self.assertIn("только для чтения", question["text"])
        self.assertIn("--tools", question["args"])
        self.assertEqual(self.row("Поменяй цвет")["state"], "delivered")
        self.assert_kept()

    def test_question_is_answered_read_only_and_return_restores_rights(self):
        session = self.handed()
        self.assertEqual(self.surfaces(), (True, None))
        self.assertEqual((self.fake / "probes").read_text("utf-8"), "/cost\n")
        self.ask()
        with patch.object(dispatch, "READ_ONLY_POLL", 0):
            self.until(lambda run: run["dialogue"][-1]["kind"] == "agent")
        self.assertEqual(self.state()["dialogue"][-1]["text"], "ответ 2")
        self.surfaces()
        self.assert_kept()
        args = self.transcript()[1]["args"]
        self.assertEqual(args[args.index("--tools") + 1], "Read,Grep,Glob")
        self.assertEqual(args[args.index("--resume") + 1], session)
        self.assertEqual((self.fake / "probes").read_text("utf-8").count("/cost"), 1)

        self.request_run("return", "Исправь отступ", request_id="r1")
        self.until(lambda run: len(self.transcript()) == 3)
        self.assertNotIn("--tools", self.transcript()[2]["args"])
        self.assertEqual(self.state()["session_id"], session)

    def field_returns(self, name):
        self.flag(name)
        self.handed(field=False)
        self.until(lambda run: run["consultation_notice"] == UNCONFIRMED)
        self.assertEqual(self.surfaces(), (False, UNCONFIRMED))
        with self.assertRaisesRegex(HTTPException, "не подтвердил"):
            self.ask()
        (self.fake / name).unlink()
        self.tick()
        self.assertEqual(self.surfaces(), (False, UNCONFIRMED))
        self.worker.read_only_due = 0
        with patch.object(dispatch, "READ_ONLY_RETRY", 0), patch.object(dispatch, "READ_ONLY_POLL", 0):
            self.until(lambda run: run["can_message"])
        self.assertEqual(self.surfaces(), (True, None))

    def test_field_returns_after_the_option_appears(self):
        self.field_returns("no_tools_option")

    def test_field_returns_when_extra_tools_are_gone(self):
        self.field_returns("extra_tools")

    def test_unexpected_tools_stop_the_answer(self):
        self.handed()
        self.flag("extra_tools")
        self.flag("hold")
        self.ask()
        self.until(lambda run: run["dialogue"][0]["state"] == "failed")
        self.assertEqual(self.row("Почему кнопка синяя?")["detail"], UNCONFIRMED)
        self.assertEqual(self.surfaces(), (False, UNCONFIRMED))
        self.assert_kept()

    def test_field_waits_while_claude_code_is_missing(self):
        with patch.object(claude_agent.Claude, "_command", return_value=None):
            dispatch.store.set_read_only("claude", "confirmed", "прежняя")
            self.assertEqual(self.worker._read_only_state("claude"), "unavailable")
        self.assertEqual(dispatch.store.read_only("claude")["state"], "unavailable")

    def test_unanswered_question_names_the_reason(self):
        self.handed()
        for number, (name, content, reason) in enumerate((
                ("limit", json.dumps({"resetsAt": 4102444800}), "Исполнитель не ответил. Лимит исчерпан."),
                ("offline", "Подключение разорвано", "Исполнитель не ответил. "),
                ("no_api", "API Error: Connection error.", "Исполнитель не ответил. Нет связи с Claude Code."))):
            with self.subTest(name):
                self.flag(name, content)
                self.ask(f"Вопрос {number}", f"ask-{number}")
                self.until(lambda run: self.row(f"Вопрос {number}").get("detail"))
                self.assertTrue(self.row(f"Вопрос {number}")["detail"].startswith(reason))
                self.assert_kept()
                (self.fake / name).unlink()
        self.assertTrue(self.surfaces()[0])
        self.ask("Ещё раз", "again")
        self.until(lambda run: run["dialogue"][-1]["kind"] == "agent")
        self.request_run("return", "Исправь", request_id="r1")
        self.until(lambda run: run["state"] != "ready")


if __name__ == "__main__":
    unittest.main()
