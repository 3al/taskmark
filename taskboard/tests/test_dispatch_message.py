"""Сообщение ведущего исполнителю: команда скрипта, доставка и диалог."""

from contextlib import redirect_stderr
from io import BytesIO, StringIO, TextIOWrapper
import json
import sys
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend import dispatch, dispatch_overview
from backend.agents import Rejected
from backend.agents.codex import CodexAgent
from tests import test_claude_agent, test_dispatch, test_dispatch_claude

Base = test_dispatch.DispatchTest
TEXT = 'Кнопку назови "Готово".\n\nВторая строка — без изменений.'


class LeadMessageTest(unittest.TestCase):
    project, write_trust, task, setUp = Base.project, Base.write_trust, Base.task, Base.setUp
    request_run, enable, state, git = Base.request_run, Base.enable, Base.state, Base.git
    launch, command, run_script = Base.launch, Base.command, Base.run_script
    send_reply, send_message = Base.send_reply, Base.send_message
    open_reply_target = Base.open_reply_target
    cancel_fixture, task_status = Base.cancel_fixture, Base.task_status

    def message(self, text="Проверь и узкий экран", key="m1", **options):
        return self.command("message", "TASK-042", text, "--request-id", key, **options)["message"]

    def refused(self, *args, source="sender", **options):
        """Причина отказа. Исполнитель при этом ничего не получает."""
        errors = StringIO()
        with redirect_stderr(errors):
            try:
                self.run_script("dispatch", *args, source=source, expected_exit=1, **options)
            except HTTPException as exc:
                return exc.detail
        self.assertTrue(errors.getvalue())
        return errors.getvalue()

    def undelivered(self, source="sender"):
        return [event for event in self.command("inbox", source=source)["events"]
                if event["kind"] == "message_undelivered"]

    def test_message_joins_the_turn_and_shows_its_delivery(self):
        session = self.launch()
        sent = self.message()
        self.assertEqual((sent["state"], sent["delivery"]), ("queued", "ожидает доставки"))
        self.send_message(self.state(), text="Сообщение с доски")
        self.worker.tick()
        self.worker.tick()
        self.worker.tick()
        self.assertEqual([(s, t) for s, t, _ in self.codex.steered], [(session, "first")] * 2)
        prompt = self.codex.steered[0][-1]
        self.assertIn("Проверь и узкий экран", prompt)
        self.assertIn("не решение пользователя", prompt)
        self.assertNotIn("ведущего", self.codex.steered[1][-1])
        [shown] = self.command("status", "TASK-042")["dispatch"]["messages"]
        self.assertEqual((shown["text"], shown["delivery"]), ("Проверь и узкий экран", "доставлено"))

        expected = [("Проверь и узкий экран", "lead"), ("Сообщение с доски", "board")]
        panel = next(run for project in dispatch_overview.overview()["projects"] for run in project["runs"])
        for dialogue in (self.state()["dialogue"], panel["dialogue"]):
            self.assertEqual([(row["text"], row["source"]) for row in dialogue], expected)

    def test_open_question_stays_open(self):
        session = self.launch()
        question = self.open_reply_target(session)
        self.message()
        self.worker.tick()
        self.worker.tick()
        run = self.state()
        self.assertEqual((run["question_id"], run["can_reply"]), (question["question_id"], True))
        self.assertIn("не закрывает открытый вопрос", self.codex.steered[0][-1])
        self.assertEqual(self.send_reply(question)["state"], "queued")

    def test_only_the_current_lead_can_send(self):
        session = self.launch()
        for source, options in (("stranger", {}), (session, {}),
                                ("sender", {"environment": {"TASKMARK_EXECUTOR": f"codex:{session}"}})):
            with self.subTest(source=source, **options):
                reason = self.refused("message", "TASK-042", "Текст", "--request-id", "x", source=source, **options)
                self.assertRegex(reason, "ведущ|Исполнителю")
        view = self.command("transfer", source="heir")
        keys = ",".join(item["key"] for item in view["items"])
        token = self.command("transfer", "--items", keys, source="heir")["token"]
        self.command("transfer", "--items", keys, "--confirm", token, source="heir")
        self.assertIn("ведущ", self.refused("message", "TASK-042", "Текст", "--request-id", "x"))
        self.worker.tick()
        self.assertEqual(self.codex.steered, [])
        self.assertEqual(self.message(source="heir")["state"], "queued")

    def test_refusal_names_the_state(self):
        self.enable()
        self.request_run(text="Возьми TASK-042")
        send = ("message", "TASK-042", "Текст", "--request-id", "x")
        self.assertIn("ещё не начал", self.refused(*send))
        self.worker.tick()
        self.task("TASK-042", "development", "paused: ждём макет\n")
        self.assertIn("на паузе", self.refused(*send))
        self.task("TASK-042", "testing")
        self.assertIn("dispatch return TASK-042", self.refused(*send))
        self.task("TASK-042", "done")
        self.assertIn("закрыта", self.refused(*send))
        self.assertEqual(self.state()["dialogue"], [])

    def test_refusal_without_executor_or_address(self):
        self.enable()
        self.command("start", "TASK-042", "Возьми", "--local")
        self.assertIn("сам", self.refused("message", "TASK-042", "Текст", "--request-id", "x"))
        self.assertIn("идентификатор", self.refused("message", "TASK-042", "Текст"))
        self.assertIn("ведущий чат", self.refused("message", "TASK-042", "Текст", "--request-id", "x", source=""))

    def test_repeat_sends_once_after_restart(self):
        self.launch()
        first = self.message()
        self.codex.lose_response = True
        self.worker.tick()
        self.codex.lose_response = False
        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        self.worker.tick()
        self.worker.tick()
        again = self.message()
        self.assertEqual((again["id"], again["delivery"]), (first["id"], "доставлено"))
        self.assertEqual(len(self.codex.steered), 1)
        self.assertIn("идентификатор", self.refused("message", "TASK-042", "Другой", "--request-id", "m1"))

    def test_lead_learns_about_undelivered_message(self):
        session = self.launch()
        self.codex.steer_error = True
        self.message()
        self.send_message(self.state(), text="Сообщение с доски")
        self.worker.tick()
        self.task("TASK-042", status="done")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.worker.tick()
        [event] = self.undelivered()
        self.assertIn("Проверь и узкий экран", event["text"])
        self.assertIn("dispatch return", event["instruction"])
        self.assertEqual({row["state"] for row in self.state()["dialogue"]}, {"failed"})
        self.assertEqual(self.message()["delivery"], "не доставлено")

    def test_message_missing_the_work_becomes_a_question(self):
        session = self.launch()
        self.codex.steer_error = True
        sent = self.message()
        self.worker.tick()
        self.task("TASK-042", "development")
        self.request_run("checked", "Проверено", session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(self.codex.consultations, [(session, sent["id"])])
        self.assertIn("не решение пользователя", self.codex.sent[-1][1])
        self.assertEqual((self.state()["state"], self.task_status("TASK-042"), self.undelivered()),
                         ("ready", "testing", []))

    def test_undelivered_message_does_not_look_like_new_work(self):
        session = self.launch()
        self.codex.steer_error = True
        self.message()
        self.task("TASK-042", "development")
        self.request_run("checked", "Проверено", session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.codex.consultation_error = Rejected("Режим чтения недоступен.")
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")
        self.assertEqual(len(self.undelivered()), 1)
        panel = next(run for project in dispatch_overview.overview()["projects"] for run in project["runs"])
        self.assertNotIn("Проверь и узкий экран", json.dumps(panel["events"], ensure_ascii=False))
        current = [stage for stage in panel["stages"] if stage["status"] != "done"][0]
        self.assertTrue(current["id"].startswith("review-"), panel["stages"])

    def test_existing_messages_stay_from_the_board(self):
        self.launch()
        self.send_message(self.state(), text="Прежнее")
        with dispatch.store.connection() as db:
            test_dispatch.DispatchTest.become_old(db, 19)
            db.execute("ALTER TABLE dispatch_messages DROP COLUMN source")
        self.assertEqual([row["source"] for row in self.state()["dialogue"]], ["board"])
        self.assertEqual(self.message()["state"], "queued")

    def test_schema_upgrade_keeps_the_undelivered_event(self):
        """Обновление, которое пересоздаёт таблицы, не ломается о триггер и не теряет его."""
        session = self.launch()
        self.codex.steer_error = True
        self.message()
        with dispatch.store.connection() as db:
            # Версия 3: события пересоздаются, хотя триггер в базе уже есть.
            test_dispatch.DispatchTest.remove_history_migration(db)
            for column in ("queue_id", "recovery_event", "manual_stop_turn"):
                if column == "queue_id":
                    db.execute("DROP INDEX dispatch_runs_queue")
                db.execute(f"ALTER TABLE dispatch_runs DROP COLUMN {column}")
            db.execute("PRAGMA user_version = 3")
        self.assertEqual(self.state()["dialogue"][0]["state"], "queued")
        with dispatch.store.connection() as db:
            # Пересозданная таблица сообщений забрала бы триггер с собой.
            db.execute("DROP TRIGGER dispatch_undelivered_message")
        with patch.object(dispatch, "SCHEMA", dispatch.SCHEMA + 1):
            self.assertEqual(self.state()["dialogue"][0]["state"], "queued")
        self.task("TASK-042", status="done")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertEqual(len(self.undelivered()), 1)

    def test_text_from_file_and_standard_input(self):
        session = self.launch()
        path = self.home / "текст.md"
        for number, encoding in enumerate(("utf-8", "utf-8-sig", "utf-16")):
            path.write_bytes(TEXT.replace("\n", "\r\n").encode(encoding))
            sent = self.command("message", "TASK-042", "--text-file", str(path), "--request-id", f"f{number}")
            self.assertEqual(sent["message"]["text"], TEXT)
        with patch.object(sys, "stdin", TextIOWrapper(BytesIO(TEXT.encode("utf-8")), encoding="ascii")):
            sent = self.command("message", "TASK-042", "--text-file", "-", "--request-id", "stdin")
        self.assertEqual(sent["message"]["text"], TEXT)

        question = self.open_reply_target(session)
        path.write_text(TEXT, encoding="utf-8")
        reply = self.command("reply", "TASK-042", "--text-file", str(path), "--run-id", str(question["run_id"]),
                             "--executor-session-id", session, "--question-id", question["question_id"],
                             "--question-version", str(question["question_version"]), "--request-id", "r1")
        self.assertEqual(reply["reply"]["text"], TEXT)

    def test_return_takes_remarks_from_file(self):
        session = self.launch()
        self.task("TASK-042", "development")
        self.request_run("checked", "Проверено", session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        path = self.home / "замечания.md"
        path.write_text(TEXT, encoding="utf-8")
        self.command("return", "TASK-042", "--text-file", str(path), "--request-id", "back")
        self.worker.tick()
        self.assertIn(TEXT, self.codex.sent[-1][1])

    def test_unusable_text_is_refused_before_sending(self):
        self.launch()
        path = self.home / "текст.md"
        send = ("message", "TASK-042", "--request-id", "x", "--text-file", str(path))
        self.assertIn("Не удалось прочитать", self.refused(*send))
        path.write_text(" \n", encoding="utf-8")
        self.assertIn("пуст", self.refused(*send))
        path.write_bytes("Привет".encode("cp1251"))
        self.assertIn("UTF-8", self.refused(*send))
        path.write_text("я" * 4001, encoding="utf-8")
        self.assertIn("4000", self.refused(*send))
        path.write_text("Текст", encoding="utf-8")
        self.assertIn("один раз", self.refused("message", "TASK-042", "Ещё текст", *send[2:]))
        self.assertEqual(self.state()["dialogue"], [])


del Base  # Иначе раннер соберёт чужие тесты второй раз.


class ClaudeLeadMessageTest(unittest.TestCase):
    """Обе стороны поручения работают в Claude Code."""

    for _name in ("project", "write_trust", "task", "request_run", "enable", "state", "git", "run_script",
                  "cancel_fixture", "task_status", "setUp", "finish", "release", "restart",
                  "until", "lead", "script"):
        locals()[_name] = getattr(test_dispatch_claude.ClaudeDispatchTest, _name)

    def test_message_joins_the_turn(self):
        self.lead()
        self.script("start", "TASK-042", "РАБОТАЙ")
        run = self.until(lambda run: run["state"] == "running" and run["session_id"])
        self.script("message", "TASK-042", "Проверь и узкий экран", "--request-id", "m1")
        for _ in range(3):
            self.worker.tick()
        [waiting] = self.script("status", "TASK-042")["dispatch"]["messages"]
        self.assertEqual(waiting["delivery"], "ожидает доставки")
        (self.fake / "step").touch()
        self.until(lambda run: run["dialogue"][0].get("state") == "delivered")
        self.assertEqual(self.state()["dialogue"][0]["source"], "lead")
        self.assertEqual(self.script("message", "TASK-042", "Проверь и узкий экран",
                                     "--request-id", "m1")["message"]["delivery"], "доставлено")
        self.release()
        self.until(lambda run: any(row["kind"] == "agent" for row in run["dialogue"]))
        turns = test_claude_agent.read_history(self.fake / f"{run['session_id']}.json")
        self.assertEqual([len(turn["added"]) for turn in turns], [1])
        self.assertIn("не решение пользователя", turns[0]["added"][0])


if __name__ == "__main__":
    unittest.main()
