"""Вопрос о сданной работе и судьба сообщений, которые не нашлись в истории Codex."""

import os
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend import app as api, dispatch, dispatch_codex
from backend.agents.codex import CodexAgent
from tests import test_dispatch

Base = test_dispatch.DispatchTest
CHECKING = "Проверяем, может ли Codex ответить, не меняя файлы…"
UNCONFIRMED = "Codex не подтвердил, что ответит без правки файлов. Спросите ведущего."
UNAVAILABLE = "Codex сейчас недоступен. Поле появится, когда он ответит."


class QuestionsTest(unittest.TestCase):
    project, write_trust, task, setUp = Base.project, Base.write_trust, Base.task, Base.setUp
    request_run, enable, state, git = Base.request_run, Base.enable, Base.state, Base.git
    launch, command, run_script = Base.launch, Base.command, Base.run_script
    send_message, task_status = Base.send_message, Base.task_status
    cancel_fixture, ready_for_consultation = Base.cancel_fixture, Base.ready_for_consultation

    def tick(self, polls=True):
        """Опрос, перед которым прошло время между сверками службы."""
        if polls:
            self.worker.read_only_due = 0
            self.worker.unknown_due.clear()
        self.worker.tick()

    def surfaces(self):
        """Карточка и диспетчер обязаны показывать одно и то же."""
        run, panel = self.state(), api.api_dispatch_overview()["projects"][0]["runs"][0]
        fields = ("can_message", "consultation", "consultation_notice")
        self.assertEqual([run[key] for key in fields], [panel[key] for key in fields])
        return run["can_message"], run["consultation_notice"]

    def messages(self):
        return {row["text"]: row for row in self.state()["dialogue"] if row["kind"] == "message"}

    def test_version_does_not_matter(self):
        for number, server in enumerate(("codex-tui/0.177.4", "codex-tui/0.180.0", "codex-tui/7.0.0-beta", "другое имя")):
            with self.subTest(server=server):
                if number:
                    self.codex.server = server
                    self.tick()
                else:
                    self.codex.server = server
                    session = self.ready_for_consultation()
                self.assertEqual(self.surfaces(), (True, None))
                self.assertEqual(self.codex.read_only_checks, number + 1)
                message = self.send_message(self.state(), request_id=server, text=server)
                self.worker.tick()
                self.assertEqual(self.codex.consultations[-1], (session, message["id"]))
                self.codex.turn(session, self.codex.threads[session]["turns"][-1]["id"], "completed")
                self.worker.tick()
                self.assertEqual((self.task_status("TASK-042"), self.state()["state"]), ("testing", "ready"))
        self.tick()
        self.assertEqual(self.codex.read_only_checks, 4)

    def test_reason_replaces_the_field_until_codex_confirms(self):
        self.codex.server = None
        self.ready_for_consultation()
        self.assertEqual(self.surfaces(), (False, UNAVAILABLE))
        with self.assertRaisesRegex(HTTPException, "сейчас недоступен"):
            self.send_message(self.state())

        self.codex.server = "codex/1"
        self.codex.read_only_error = dispatch_codex.Rejected("Пробная команда записала файл в режиме чтения.")
        self.tick()
        self.assertEqual(self.surfaces(), (False, UNCONFIRMED))
        self.assertIn("записала файл", self.command("status", "TASK-042")["dispatch"]["read_only"]["detail"])
        self.tick()
        self.assertEqual(self.codex.read_only_checks, 1)

        self.codex.read_only_error = None
        with patch.object(dispatch, "READ_ONLY_RETRY", 0):
            self.tick()
        self.assertEqual(self.surfaces(), (True, None))

        dispatch.store.forget_read_only("codex")
        self.assertEqual(self.surfaces(), (False, CHECKING))

    def test_service_changed_after_the_question_was_sent(self):
        self.ready_for_consultation()
        self.send_message(self.state(), text="Первый")
        self.codex.server = None
        self.tick(polls=False)
        self.assertEqual(self.messages()["Первый"]["state"], "queued")
        self.codex.server, self.codex.read_only_error = "codex/2", dispatch_codex.Rejected("нет")
        self.tick(polls=False)
        row = self.messages()["Первый"]
        self.assertEqual((row["state"], row["detail"]), ("failed", UNCONFIRMED))
        self.assertEqual(self.codex.consultations, [])

    def lost_message(self, view="summary", source="board"):
        """Codex принял сообщение, а после обрыва вернул ход без него."""
        session = self.launch()
        if source == "lead":
            self.command("message", "TASK-042", "Уточнение", "--request-id", "m1")
        else:
            self.send_message(self.state(), text="Уточнение")
        self.codex.lose_response = True
        self.worker.tick()
        self.codex.lose_response = False
        turn = self.codex.threads[session]["turns"][0]
        hidden, turn["items"], turn["itemsView"] = turn["items"], [], view
        self.codex.turn(session, "first", "completed")
        return session, turn, hidden

    def test_incomplete_history_does_not_send_twice(self):
        for view in ("summary", "notLoaded"):
            with self.subTest(view=view):
                if view == "notLoaded":
                    self.doCleanups()
                    self.setUp()
                session, turn, hidden = self.lost_message(view)
                self.worker.tick()
                self.assertEqual(self.messages()["Уточнение"]["state"], "verifying")
                with patch.object(dispatch, "MESSAGE_GRACE", 0):
                    self.worker.tick()
                self.worker.tick()
                self.assertEqual(self.messages()["Уточнение"]["state"], "unknown")
                self.assertEqual((len(self.codex.steered), len(self.codex.sent)), (1, 1))

                again = self.send_message(self.state(), text="Уточнение",
                                          request_id=f"resend-{self.messages()['Уточнение']['id']}")
                rows = [row for row in self.state()["dialogue"] if row["kind"] == "message"]
                self.assertEqual([row.get("resent") for row in rows], [True, None])
                self.worker.tick()
                self.assertIn(again["id"], self.codex.sent[-1][1])

                turn.update(items=hidden, itemsView="full")
                self.worker.tick()
                self.worker.tick()
                self.assertEqual({row["state"] for row in self.state()["dialogue"] if row["kind"] == "message"},
                                 {"delivered"})

    def test_complete_history_without_the_message_sends_it_again(self):
        self.lost_message("full")
        self.worker.tick()
        self.worker.tick()
        self.worker.tick()
        self.assertEqual((len(self.codex.steered), len(self.codex.sent)), (1, 2))
        self.assertEqual(self.messages()["Уточнение"]["state"], "delivered")

    def test_lead_decides_about_its_own_message(self):
        self.lost_message(source="lead")
        with patch.object(dispatch, "MESSAGE_GRACE", 0):
            self.worker.tick()
        [event] = [row for row in self.command("inbox", source="sender")["events"] if row["kind"] == "message_undelivered"]
        self.assertIn("Неизвестно, дошло ли", event["text"])
        self.assertIn("Уточнение", event["text"])
        self.assertIn("дважды", event["instruction"])
        [shown] = self.command("status", "TASK-042")["dispatch"]["messages"]
        self.assertEqual(shown["delivery"], "неизвестно, дошло ли")

    def test_unknown_question_does_not_hold_the_task(self):
        session = self.ready_for_consultation()
        self.send_message(self.state(), text="Вопрос")
        self.codex.lose_response = self.codex.suppress_turn = True
        self.worker.tick()
        self.codex.lose_response = self.codex.suppress_turn = False
        self.worker.tick()
        with self.assertRaisesRegex(HTTPException, "консультации"):
            self.request_run("return", "Исправить", request_id="early")
        thread = self.codex.threads.pop(session)  # Служба не отвечает, историю не прочитать.
        with patch.object(dispatch, "MESSAGE_GRACE", 0):
            self.worker.tick()
        self.assertEqual(self.messages()["Вопрос"]["state"], "unknown")
        self.codex.threads[session] = thread
        following = self.send_message(self.state(), text="Следующий", request_id="next")
        self.worker.tick()
        self.assertEqual([mid for _, mid in self.codex.consultations][1:], [following["id"]])
        self.codex.turn(session, thread["turns"][-1]["id"], "completed")
        self.worker.tick()
        self.request_run("return", "Исправить", request_id="late")
        self.worker.tick()
        self.assertEqual(self.codex.permission_updates, [(session, self.codex.consultation_permissions(session))])


    def test_unknown_question_is_found_later(self):
        session = self.ready_for_consultation()
        self.send_message(self.state(), text="Вопрос")
        self.codex.lose_response = True
        self.worker.tick()
        self.codex.lose_response = False
        turn = self.codex.threads[session]["turns"][-1]
        hidden, turn["items"], turn["itemsView"] = turn["items"], [], "summary"
        self.codex.turn(session, turn["id"], "completed")
        with patch.object(dispatch, "MESSAGE_GRACE", 0):
            self.worker.tick()
        self.assertEqual(self.messages()["Вопрос"]["state"], "unknown")
        self.worker.tick()  # Дальше история читается реже, чем идёт опрос.
        turn.update(items=hidden, itemsView="full")
        self.worker.tick()
        self.assertEqual(self.messages()["Вопрос"]["state"], "unknown")
        self.tick()
        self.assertEqual(self.messages()["Вопрос"]["state"], "delivered")
        self.assertEqual(len(self.codex.consultations), 1)

    def test_message_is_not_lost_silently_while_codex_is_down(self):
        session = self.launch()
        self.send_message(self.state(), text="Уточнение")
        self.codex.lose_response = True
        self.worker.tick()
        self.codex.threads.pop(session)
        with patch.object(dispatch, "MESSAGE_GRACE", 0):
            self.worker.tick()
        self.assertEqual(self.messages()["Уточнение"]["state"], "unknown")


class Server:
    """Служба Codex на уровне протокола для проверки режима чтения."""

    def __init__(self, writes=False, joins=False, runs=True, known=True, broken_cleanup=False):
        self.broken_cleanup = broken_cleanup
        self.writes, self.joins, self.runs, self.known, self.calls = writes, joins, runs, known, []

    def __call__(self, _channel, _number, method, params):
        self.calls.append((method, params))
        if self.broken_cleanup and method in {"turn/interrupt", "thread/unsubscribe"}:
            raise OSError
        if method == "initialize":
            return {"userAgent": "любая версия"}
        if method == "command/exec":
            if self.writes:
                (Path(params["cwd"]) / "probe").touch()
            return {"exitCode": 1, "stdout": "started\n" if self.runs else "", "stderr": ""}
        if method == "config/read":
            return {"config": {"mcp_servers": {"своя": {}}}}
        if method == "thread/start":
            return {"thread": {"id": "probe"}}
        if method == "turn/start":
            if not self.known:
                raise dispatch_codex.Rejected("unknown variant `readOnly`")
            if not self.joins and sum(name == method for name, _ in self.calls) > 1:
                raise dispatch_codex.Rejected("ActiveTurnOutputSchemaMismatch")
            return {"turn": {"id": "turn"}}
        return {}


class ReadOnlyCheckTest(unittest.TestCase):
    def check(self, server):
        with (patch.object(dispatch_codex._transport, "connect"),
              patch.object(dispatch_codex.Codex, "_request", side_effect=server)):
            CodexAgent().confirm_read_only()

    def test_confirmed_by_behaviour(self):
        server = Server()
        self.check(server)
        calls = {method: params for method, params in server.calls}
        self.assertEqual(calls["command/exec"]["sandboxPolicy"]["type"], "readOnly")
        started = calls["thread/start"]
        self.assertTrue(started["ephemeral"])
        self.assertIn("127.0.0.1", started["config"]["model_providers"]["taskmark_probe"]["base_url"])
        self.assertEqual((started["config"]["notify"], started["config"]["mcp_servers"]), ([], {"своя": {"enabled": False}}))
        self.assertEqual(calls["turn/interrupt"], {"threadId": "probe", "turnId": "turn"})
        self.assertFalse(os.path.exists(calls["command/exec"]["cwd"]))

    def test_result_does_not_depend_on_cleanup(self):
        self.check(Server(broken_cleanup=True))

    def test_service_name_and_absence(self):
        with patch.object(dispatch_codex._transport, "connect"), patch.object(
                dispatch_codex.Codex, "_request", side_effect=Server()):
            self.assertEqual(CodexAgent().identity(), "любая версия")
        with patch.object(dispatch_codex._transport, "connect", side_effect=OSError), self.assertRaises(dispatch_codex.NotSent):
            CodexAgent().identity()

    def test_refused_when_protection_is_missing(self):
        for options, reason in (({"writes": True}, "записала файл"), ({"runs": False}, "не запустилась"),
                                ({"joins": True}, "чужой идущий ход"), ({"known": False}, "readOnly")):
            with self.subTest(options=options), self.assertRaisesRegex(dispatch_codex.Rejected, reason):
                self.check(Server(**options))


del Base  # Иначе раннер соберёт чужие тесты второй раз.

if __name__ == "__main__":
    unittest.main()
