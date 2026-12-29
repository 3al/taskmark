"""Ведущий отвечает на вопросы исполнителей сам: разрешение прохода и подпись решений."""

import json
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend import app as api, config, dispatch
from backend.agents.codex import CodexAgent
from tests import test_dispatch

Base = test_dispatch.DispatchTest
CLAUDE = {"CODEX_THREAD_ID": "", "CLAUDECODE": "1"}
GRANTED = "Пользователь разрешил тебе отвечать на вопросы исполнителей этого прохода"


class LeadAnswersTest(unittest.TestCase):
    project, write_trust, task = Base.project, Base.write_trust, Base.task
    request_run, enable, git, state = Base.request_run, Base.enable, Base.git, Base.state
    command, run_script, queue_board = Base.command, Base.run_script, Base.queue_board
    queue_command, start_queue, tick_queue = Base.queue_command, Base.start_queue, Base.tick_queue
    queue_handoff, launch, feed = Base.queue_handoff, Base.launch, Base.feed
    dispatch_history, open_reply_target = Base.dispatch_history, Base.open_reply_target
    delivered_to_lead = Base.delivered_to_lead

    def setUp(self):
        test_dispatch.DispatchTest.setUp(self)
        self.queue_board("TASK-042", "TASK-041")
        self.enable()

    def queue(self, operation, *args, source="sender"):
        return self.command("queue", operation, *args, source=source)["queue"]

    def start(self, *args, request_id="start"):
        queue = self.queue("start", "Разбери очередь", "--mode", "automatic", "--all",
                           "--request-id", request_id, *args)
        self.tick_queue()
        return queue["id"]

    def ask(self, text="Менять порядок?", request_id="q1"):
        session = self.state()["session_id"]
        target = self.open_reply_target(session, text, request_id)
        self.codex.turn(session, self.codex.threads[session]["turns"][-1]["id"], "completed")
        return session, target

    def question(self, source="sender"):
        """Вопрос, как его получает ведущий."""
        return next(event for event in self.command("inbox", source=source)["events"] if event["kind"] == "question")

    def reply(self, target, text, *args, source="sender"):
        return self.command("reply", "TASK-042", text, "--run-id", str(target["run_id"]),
                            "--executor-session-id", target["session_id"], "--question-id", target["question_id"],
                            "--question-version", str(target["question_version"]), "--request-id", "answer",
                            *args, source=source)

    def card(self):
        return (self.tasks / "TASK-042-fixture.md").read_text(encoding="utf-8")

    def test_pass_goes_on_after_the_lead_answers_himself(self):
        number = self.start("--lead-answers")
        self.assertTrue(self.queue("status")["lead_answers"])
        session, target = self.ask()
        instruction = self.question()["instruction"]
        for part in (GRANTED, "--from-lead", "основание", "новый вид экрана", "расширение задачи",
                     "Приёмку это разрешение не даёт"):
            self.assertIn(part, instruction)

        self.reply(target, "Порядок прежний. Основание: критерий 2.", "--from-lead")
        self.worker.tick()
        sent = self.codex.sent[-1]
        self.assertEqual(sent[0], session)
        self.assertIn("Решение ведущего.\n\nПорядок прежний. Основание: критерий 2.", sent[1])
        self.assertIn("--from-lead", sent[1])
        self.assertNotIn("--from-user", sent[1])

        decision = "Порядок прежний. Основание: критерий 2 карточки"
        self.run_script("TASK-042", "--note", decision, "--from-lead", "--agent", "Codex", source=session)
        self.request_run("resolve", decision, session, question_id=target["question_id"],
                         question_version=target["question_version"])
        self.assertIn(f" · решение ведущего (записал Codex, исполнитель, автономный режим включён) · {decision}\n",
                      self.card())
        self.assertNotIn("решение пользователя", self.card())
        self.assertIn(("Диспетчер", "Ответил ведущий по вашему разрешению.", decision), self.feed())
        self.assertNotIn(decision, [text for _, text, _ in self.feed()], "решение показано один раз")

        self.queue_handoff("TASK-042", "first.txt")
        self.codex.turn(session, self.codex.threads[session]["turns"][-1]["id"], "completed")
        self.tick_queue()
        current = self.queue("status")
        self.assertEqual((current["id"], current["current"]["task_id"]), (number, "TASK-041"))

    def test_scenarios_are_named_only_where_they_are_on(self):
        self.start("--lead-answers")
        self.ask()
        self.assertNotRegex(self.question()["instruction"], "(?i)сценари")
        config.save_project_config(self.tasks, {"scenarios": True})
        self.assertIn("согласуй план и сценарии", self.question()["instruction"])

    def test_without_permission_nothing_changes(self):
        self.codex.threads["sender"] = {"cwd": str(self.tasks.parent), "turns": [], "status": {"type": "idle"}}
        self.start()
        self.assertFalse(self.queue("status")["lead_answers"])
        session, target = self.ask()
        self.worker.tick()
        self.assertIn("Решения и приёмку записывай только после ответа пользователя.", self.codex.notifications[-1][1])
        self.assertNotIn(GRANTED, self.codex.notifications[-1][1])
        self.reply(target, "Да")
        self.worker.tick()
        self.assertNotIn("Решение ведущего", self.codex.sent[-1][1])
        self.assertIn(("Диспетчер", "Получен ответ через ведущего.", None), self.feed())

    def test_open_chat_gets_the_permission_with_the_event(self):
        self.codex.threads["sender"] = {"cwd": str(self.tasks.parent), "turns": [], "status": {"type": "idle"}}
        self.start("--lead-answers")
        self.ask()
        self.worker.tick()
        self.assertIn(GRANTED, self.codex.notifications[-1][1])
        self.codex.turn("sender", "notice-1", "completed")
        self.request_run("blocked", "Нет доступа", self.state()["session_id"], request_id="b1")
        self.tick_queue()
        payload = self.codex.notifications[-1][1]
        self.assertIn("Приёмку записывай только после ответа или по прямому поручению пользователя.", payload)
        self.assertNotIn("Решения и приёмку", payload)

    def test_permission_is_given_and_revoked_during_the_pass(self):
        number = self.start()
        self.ask()
        self.assertNotIn("instruction", self.question())
        change = ("--queue-id", str(number), "--request-id")
        self.assertTrue(self.queue("lead-answers", *change, "give")["lead_answers"])
        self.assertIn(GRANTED, self.question()["instruction"])
        self.assertFalse(self.queue("user-answers", *change, "take")["lead_answers"])
        self.assertNotIn("instruction", self.question())
        self.assertFalse(self.queue("lead-answers", *change, "give")["lead_answers"], "повтор запроса ничего не меняет")

    def test_permission_ends_with_the_pass(self):
        number = self.start("--lead-answers")
        self.ask()
        self.queue("finish", "--queue-id", str(number), "--request-id", "end")
        self.assertFalse(self.queue("status")["lead_answers"])
        self.assertNotIn("instruction", self.question())
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET state = 'closed'")
        self.start(request_id="next")
        self.assertFalse(self.queue("status")["lead_answers"])

    def test_permission_key_belongs_to_the_start(self):
        number = self.start()
        with self.assertRaisesRegex(HTTPException, "lead-answers"):
            self.queue("pause", "--queue-id", str(number), "--request-id", "p", "--lead-answers")

    def test_new_lead_from_another_harness_sees_the_permission(self):
        self.start("--lead-answers")
        self.ask()
        new = {**CLAUDE, "CLAUDE_CODE_SESSION_ID": "new"}
        call = lambda *args: json.loads(self.run_script("dispatch", *args, environment=new))
        with patch.dict(dispatch.ADAPTERS, {"claude": CodexAgent}):
            preview = call("transfer")
            call("transfer", "--items", preview["items"][0]["key"], "--confirm", preview["token"])
            self.assertTrue(call("queue", "status")["queue"]["lead_answers"])
            found = call("inbox", "--interrupted")
        question = next(event for event in found["events"] if event["kind"] == "question")
        self.assertIn(GRANTED, question["instruction"])
        self.assertIn("Пользователь разрешил тебе отвечать на вопросы исполнителей.", found["summary"])

    def test_decision_without_a_reply_keeps_its_author(self):
        session = self.launch()
        target = self.open_reply_target(session)
        self.run_script("TASK-042", "--note", "Цвет прежний", "--from-lead", "--agent", "Codex", source=session)
        self.request_run("resolve", "Цвет прежний", session, question_id=target["question_id"],
                         question_version=target["question_version"])
        self.assertEqual(self.feed()[-1], ("Исполнитель", "Решение ведущего: Цвет прежний", None))

    def test_answer_to_a_stopped_turn_is_not_called_a_user_decision(self):
        """Вопрос ведущий сохранил сам, а затем получил поручение решить его."""
        self.start("--lead-answers")
        session, target = self.ask()
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_events SET kind = 'recovery_question' WHERE id = ?",
                       (target["question_version"],))
        self.assertNotIn("instruction", self.question(), "этот вопрос ведущий задал человеку")
        self.reply(target, "Продолжай", "--from-lead")
        self.worker.tick()
        self.assertIn("Решение ведущего.\n\nПродолжай", self.codex.sent[-1][1])
        self.assertNotIn("согласовал с человеком", self.codex.sent[-1][1])
        self.assertNotIn("--from-user", self.codex.sent[-1][1])

    def test_acceptance_by_the_lead_is_signed_apart(self):
        config.save_project_config(self.tasks, {"requires": {"testing": [
            {"id": "verified", "check": "confirm", "ask": "проверку подтвердил человек"}]}})
        self.delivered_to_lead()
        text = "Прогон прошёл, снимки сверены"
        self.run_script("TASK-042", "--confirm", "verified", text, "--from-lead", "--agent", "Codex")
        self.command("confirm", "TASK-042", text, "--from-lead")
        line = f"· требование «проверку подтвердил человек» закрыл ведущий по поручению пользователя — {text}\n"
        self.assertEqual(self.card().count(line), 1)
        self.assertEqual(self.card().count(text), 1, "второй записи о той же приёмке нет")
        self.assertIn("confirmed: verified", self.card())
        accepted = next(event for event in self.dispatch_history()["events"] if event["kind"] == "accepted")
        self.assertEqual(accepted["text"], "Ведущий подтвердил приёмку по поручению пользователя. Чат Codex.")

    def test_acceptance_note_names_the_lead(self):
        self.delivered_to_lead()
        self.command("confirm", "TASK-042", "Сверил снимки", "--from-lead")
        self.assertIn(" · ведущий (Codex) · Сверил снимки\n", self.card())

    def test_signature_key_needs_its_text(self):
        for args in (("TASK-042", "testing", "--from-lead", "--agent", "A"),
                     ("TASK-042", "--note", "Да", "--from-lead", "--from-user", "--agent", "A"),
                     ("dispatch", "message", "TASK-042", "Да", "--from-lead", "--request-id", "1")):
            with self.subTest(args=args):
                self.run_script(*args, expected_exit=2)


del Base  # Иначе набор соберёт чужие тесты второй раз.
