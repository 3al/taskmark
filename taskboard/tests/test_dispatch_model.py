"""Модель и уровень рассуждений исполнителя: выбор, сохранение, отказ среды и показ."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend import app as api, dispatch, dispatch_choice, dispatch_codex
from backend.agents import Rejected
from backend.agents.codex import CodexAgent
from backend.notes import append_note
from tests import test_dispatch, test_dispatch_claude

Base = test_dispatch.DispatchTest
Claude = test_dispatch_claude.ClaudeDispatchTest


class ModelCodex(test_dispatch.CodexFixture):
    """Служба со списком моделей. Проверяет выбор сам клиент, подменены только её ответы."""
    check_choice, _catalog = dispatch_codex.Codex.check_choice, dispatch_codex.Codex._catalog

    def __init__(self):
        super().__init__()
        self.known = {"gpt-6.2-sol": ["low", "high"], "gpt-6.3-astra": ["low"]}
        self.provider = None
        self.chosen = []

    def _rpc(self, method, params):
        if self.known is None:
            raise Rejected("Method not found")
        if method == "config/read":
            return {"config": {"model_provider": self.provider}}
        return {"data": [{"model": name, "supportedReasoningEfforts": [{"reasoningEffort": level} for level in levels]}
                         for name, levels in self.known.items()]}

    def start_thread(self, cwd):
        session = super().start_thread(cwd)
        self.settle(session, {"model": "gpt-6.3-astra", "effort": "low"})
        return session

    def settle(self, session, choice):
        thread = self.threads[session]
        thread["model"] = choice.get("model", thread.get("model"))
        thread["reasoningEffort"] = choice.get("effort", thread.get("reasoningEffort"))
        self.models[session] = thread["model"], thread["reasoningEffort"]

    def start_turn(self, session, prompt, *, choice=None, **options):
        turn = super().start_turn(session, prompt, **options)
        self.chosen.append(choice)
        self.settle(session, choice or {})
        return turn

    def start_consultation(self, session, message, choice=None):
        self.chosen.append(choice)
        return super().start_consultation(session, message)


class ModelTest(unittest.TestCase):
    project, write_trust, task = Base.project, Base.write_trust, Base.task
    request_run, enable, state, git = Base.request_run, Base.enable, Base.state, Base.git
    run_script, send_reply, send_message = Base.run_script, Base.send_reply, Base.send_message
    queue_board, queue_command = Base.queue_board, Base.queue_command
    finish, release, until, ask = Claude.finish, Claude.release, Claude.until, Claude.ask
    transcript = Claude.transcript

    def setUp(self):
        test_dispatch_claude.ClaudeDispatchTest.setUp(self)
        self.enable()

    def restart(self):
        if not isinstance(self.codex, ModelCodex):
            self.codex = ModelCodex()
        test_dispatch_claude.ClaudeDispatchTest.restart(self)

    def start(self, harness, *options):
        self.run_script("dispatch", "start", "TASK-042", "Возьми TASK-042", "--executor", harness, *options)
        self.worker.tick()
        run = self.state()
        if harness == "claude" and run["session_id"]:
            self.address = type("Address", (), {"session": run["session_id"]})
            self.home = self.fake
        return run

    def command(self, *args):
        return self.run_script("dispatch", *args)

    def refusal(self, operation, text="", **fields):
        with self.assertRaises(HTTPException) as caught:
            self.request_run(operation, text, **fields)
        return caught.exception.detail

    def options(self, turn=-1):
        args = self.transcript()[turn]["args"]
        return {name: args[args.index(name) + 1] for name in ("--model", "--effort") if name in args}

    def person(self):
        run = api.api_dispatch_overview()["projects"][0]["runs"][0]
        return next(person for person in run["participants"] if person["role"] == "executor")

    def label(self):
        """Подпись одна и та же в карточке и в диспетчере."""
        card = self.state()["executor"]
        self.assertEqual(self.person()["label"], card)
        return card

    def events(self, part):
        run = api.api_dispatch_overview()["projects"][0]["runs"][0]
        return [event["text"] for event in run["events"] if part in event["text"]]

    def answer(self):
        """Codex ответил и закончил ход."""
        run = self.state()
        self.codex.threads[run["session_id"]]["turns"][-1].setdefault("items", []).append(
            {"type": "agentMessage", "id": "a", "text": "готово"})
        self.codex.turn(run["session_id"], run["turn_id"], "completed")

    def deliver(self, session):
        (Path(self.state()["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
        self.task("TASK-042", "development")
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, session)
        self.task("TASK-042", "testing")
        if self.state()["harness"] == "codex":
            self.answer()
        return self.until(lambda run: run["state"] == "ready")

    def test_codex_works_on_the_chosen_model_from_first_turn_to_return(self):
        run = self.start("codex", "--model", "gpt-6.2-sol", "--effort", "high")
        chosen = {"model": "gpt-6.2-sol", "effort": "high"}
        self.assertEqual(self.codex.chosen, [chosen])
        self.assertEqual(self.label(), "Codex · Sol 6.2 · High")
        question = self.ask(run["session_id"])
        self.answer()
        self.until(lambda run: run["state"] == "waiting")
        self.send_reply(question)
        self.until(lambda run: len(self.codex.chosen) == 2)
        question = self.state()
        append_note(self.task("TASK-042", "development"), "Берём синий", "человек")
        self.request_run("resolve", "Берём синий", run["session_id"], question_id=question["question_id"],
                         question_version=question["question_version"])
        self.deliver(run["session_id"])
        self.command("return", "TASK-042", "Поправь отступ", "--effort", "low", "--request-id", "r1")
        self.until(lambda run: len(self.codex.chosen) == 3)
        self.assertEqual(self.codex.chosen, [chosen, chosen, {"model": "gpt-6.2-sol", "effort": "low"}])
        self.answer()
        self.until(lambda run: self.events("Модель исполнителя"))
        self.assertEqual(self.events("Модель исполнителя"),
                         ["Модель исполнителя: Codex · Sol 6.2 · High → Codex · Sol 6.2 · Low"])

    def test_claude_gets_the_choice_with_every_turn(self):
        run = self.start("claude", "--model", "sonnet", "--effort", "high")
        self.until(lambda run: run["state"] == "idle")
        chosen = {"--model": "sonnet", "--effort": "high"}
        self.assertEqual(self.options(), chosen)
        self.assertEqual(self.label(), "Claude Code · Sonnet 5.6 · High")
        self.send_reply(self.ask(run["session_id"]))
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "waiting")
        self.assertEqual(self.options(), chosen)
        question = self.state()
        append_note(self.task("TASK-042", "development"), "Берём синий", "человек")
        self.request_run("resolve", "Берём синий", run["session_id"], question_id=question["question_id"],
                         question_version=question["question_version"])
        self.deliver(run["session_id"])
        self.command("return", "TASK-042", "Поправь отступ", "--model", "opus", "--request-id", "r1")
        self.until(lambda run: len(self.transcript()) == 3 and run["state"] == "idle")
        self.assertEqual(self.options(), {"--model": "opus", "--effort": "high"})
        self.assertEqual(self.label(), "Claude Code · Opus 5.6 · High")
        self.assertIsNone(self.state()["checks"])

    def test_executor_without_a_choice_uses_environment_settings(self):
        self.start("codex")
        self.assertEqual((self.codex.chosen, self.label()), ([None], "Codex · Astra 6.3 · Low"))

    def test_unknown_model_is_named_as_unknown_until_the_first_answer(self):
        self.start("claude")
        self.assertEqual(self.label(), "Claude Code · модель уточняется")
        self.until(lambda run: run["state"] == "idle")
        self.assertEqual((self.options(), self.label()), ({}, "Claude Code · claude-test"))

    def test_chosen_model_is_shown_until_the_first_answer(self):
        self.enable()
        self.run_script("dispatch", "start", "TASK-042", "Возьми TASK-042", "--executor", "claude",
                        "--model", "sonnet", "--effort", "high")
        self.assertEqual(self.label(), "Claude Code · Sonnet · High (выбрано)")

    def test_codex_refuses_before_the_work_and_names_what_is_available(self):
        run = self.start("codex", "--model", "gpt-6.2-sol", "--effort", "turbo")
        self.assertEqual((run["state"], run["detail"]), ("failed", (
            "Codex не принял выбор: у модели gpt-6.2-sol нет уровня «turbo». Доступны: low, high. Работа не начата. "
            "Попросите ведущего выдать поручение снова с другой моделью или уровнем.")))
        self.assertEqual(self.codex.sent, [])
        self.assertIn(run["detail"], [event["text"] for event in self.command_json("inbox")["events"]])
        run = self.start("codex", "--model", "no-such-model")
        self.assertIn("модель no-such-model недоступна. Доступны: gpt-6.2-sol, gpt-6.3-astra.", run["detail"])
        self.assertEqual(api.api_task("TASK-042")["meta"]["status"], "todo")
        self.assertEqual(self.start("codex", "--model", "gpt-6.2-sol")["state"], "running")

    def test_model_of_another_provider_is_checked_by_codex_itself(self):
        self.codex.provider = "local"
        self.assertEqual(self.start("codex", "--model", "my/model")["state"], "running")

    def command_json(self, *args):

        return json.loads(self.command(*args))

    def test_claude_refusal_does_not_start_the_work(self):
        for options, reason in ((("--model", "no-such-model"), "issue with the selected model"),
                                (("--model", "sonnet", "--effort", "turbo"), "Valid values: low, medium, high.")):
            with self.subTest(options=options):
                self.start("claude", *options)
                run = self.until(lambda run: run["state"] == "failed")
                self.assertIn(reason, run["detail"])
                self.assertIn("Работа не начата. Попросите ведущего выдать поручение снова", run["detail"])
                self.assertIn("(выбрано)", run["executor"])
        (self.fake / "no_effort_option").touch()  # Прежняя версия среды уровень не принимает.
        self.start("claude", "--effort", "low")
        self.assertIn("unknown option '--effort'", self.until(lambda run: run["state"] == "failed")["detail"])
        self.start("claude", "--model", "sonnet")
        self.until(lambda run: run["state"] == "idle")

    def test_refusal_after_delivery_keeps_the_work_and_the_former_choice(self):
        self.refuse_after_delivery("codex", "gpt-6.2-sol")

    def test_claude_refusal_after_delivery_keeps_the_work_and_the_former_choice(self):
        self.refuse_after_delivery("claude", "sonnet")

    def refuse_after_delivery(self, harness, first, bad="no-such-model"):
        run = self.start(harness, "--model", first)
        if harness == "claude":
            self.until(lambda run: run["state"] == "idle")
        self.deliver(run["session_id"])
        run = self.until(lambda run: run["consultation"])
        known = self.codex.known.pop(first, None)
        (self.fake / "withdrawn").write_text(first)
        self.send_message(run)
        run = self.until(lambda run: any("не принял выбор" in (item.get("detail") or "")
                                         for item in run["dialogue"]))
        self.assertIn("попросите ведущего вернуть задачу с другой моделью", str(run["dialogue"]))
        self.assertEqual((run["state"], run["checks"]), ("ready", "Проверено\nДоска запущена"))
        self.codex.known[first] = known
        (self.fake / "withdrawn").unlink()
        self.command("return", "TASK-042", "Поправь отступ", "--model", bad, "--request-id", f"{harness}1")
        run = self.until(lambda run: run["state"] == "ready" and run["detail"])
        self.assertIn("Доработка не начата, замечания сохранены.", run["detail"])
        self.assertEqual((run["checks"], self.label().split(" · ")[1]),
                         ("Проверено\nДоска запущена", "Sol 6.2" if harness == "codex" else "Sonnet 5.6"))
        self.assertEqual(dispatch.store.workspace(self.tasks, "TASK-042")["phase"], "delivered")
        self.command("return", "TASK-042", "И цвет", "--request-id", f"{harness}2")
        self.until(lambda run: run["state"] != "ready" and not run["detail"] and run["turn_id"])
        if harness == "claude":
            self.until(lambda run: len(self.transcript()) == 4)
        sent = self.codex.sent[-1][1] if harness == "codex" else self.transcript()[-1]["text"]
        self.assertIn("Поправь отступ\n\nИ цвет", sent)

    def test_reply_survives_when_codex_stops_accepting_the_model(self):
        run = self.start("codex", "--model", "gpt-6.2-sol")
        self.task("TASK-042", "development")
        question = self.ask(run["session_id"])
        self.answer()
        self.until(lambda run: run["state"] == "waiting")
        del self.codex.known["gpt-6.2-sol"]
        self.send_reply(question)
        run = self.until(lambda run: "недоступна" in (run["detail"] or ""))
        self.assertIn("правки и ответы сохранены. Попросите ведущего продолжить работу", run["detail"])
        for _ in range(3):
            self.worker.tick()
        self.assertEqual((len(self.codex.sent), self.state()["question"]), (1, "Какой цвет?"))
        self.assertEqual(self.refusal("refresh", request_id="s1"), run["detail"])
        self.command("resume", "TASK-042", "--model", "gpt-6.3-astra", "--request-id", "m1")
        self.until(lambda run: len(self.codex.sent) == 2)
        self.assertIn("Берём синий", self.codex.sent[1][1])
        self.assertEqual(self.codex.chosen[1], {"model": "gpt-6.3-astra"})
        self.until(lambda run: run["state"] == "running" and not run["detail"])

    def test_message_and_continuation_wait_for_another_model(self):
        """Codex отказал уже после отправки, затем названа ещё одна негодная модель."""
        run = self.start("codex", "--model", "gpt-6.2-sol")
        self.task("TASK-042", "development")
        self.ask(run["session_id"])
        self.answer()
        waiting = self.until(lambda run: run["state"] == "waiting")
        known = self.codex.known.pop("gpt-6.2-sol")
        self.send_message(waiting)
        self.until(lambda run: "недоступна" in (run["detail"] or ""))
        self.assertEqual(len(self.codex.sent), 1)
        self.codex.known["gpt-6.2-sol"] = known
        self.command("resume", "TASK-042", "--request-id", "m1")
        run = self.until(lambda run: len(self.codex.sent) == 2 and run["state"] == "running")
        self.until(lambda run: self.codex.steered)
        self.assertIn("Нужна короткая сводка", self.codex.steered[0][2])
        self.codex.turn(run["session_id"], run["turn_id"], "failed")
        self.codex.threads[run["session_id"]]["turns"][-1]["error"] = {
            "codexErrorInfo": "modelNotFound", "message": "The model is not supported"}
        self.until(lambda run: "The model is not supported" in (run["detail"] or ""))
        self.command("resume", "TASK-042", "--model", "no-such-model", "--request-id", "m2")
        self.until(lambda run: "модель no-such-model недоступна" in (run["detail"] or ""))
        self.assertEqual(len(self.codex.sent), 2)
        self.command("resume", "TASK-042", "--model", "gpt-6.3-astra", "--request-id", "m3")
        self.until(lambda run: len(self.codex.sent) == 3)
        self.assertIn("Предыдущее сообщение в этой сессии осталось без ответа", self.codex.sent[2][1])
        self.assertEqual(self.codex.chosen[2], {"model": "gpt-6.3-astra"})

    def test_limit_recovery_does_not_continue_on_a_model_that_is_gone(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            run = self.start("codex", "--model", "gpt-6.2-sol")
            self.task("TASK-042", "development")
            self.codex.turn(run["session_id"], run["turn_id"], "failed")
            self.codex.threads[run["session_id"]]["turns"][-1]["error"] = {
                "codexErrorInfo": "usageLimitExceeded", "resetsAt": 1200}
            self.codex.rate_limits = lambda: {"rateLimits": {"primary": {"usedPercent": 0}}}
            self.worker.tick()
            self.codex.known.pop("gpt-6.2-sol")
            clock.return_value = 1200
            self.worker.tick()
            self.worker.tick()
        self.assertEqual(len(self.codex.sent), 1)
        self.assertIn("Попросите ведущего продолжить работу с другой моделью", self.state()["detail"])

    def test_human_continues_refused_work_in_the_chat(self):
        run = self.start("codex", "--model", "gpt-6.2-sol")
        self.task("TASK-042", "development")
        question = self.ask(run["session_id"])
        self.answer()
        self.until(lambda run: run["state"] == "waiting")
        self.codex.known.pop("gpt-6.2-sol")
        self.send_reply(question)
        self.until(lambda run: "недоступна" in (run["detail"] or ""))
        self.codex.turn(run["session_id"], "own", "inProgress")
        self.until(lambda run: run["state"] == "running" and not run["detail"])

    def test_reply_survives_when_claude_stops_accepting_the_model(self):
        run = self.start("claude", "--model", "sonnet")
        self.until(lambda run: run["state"] == "idle")
        self.task("TASK-042", "development")
        (self.fake / "withdrawn").write_text("sonnet")
        self.send_reply(self.ask(run["session_id"]))
        run = self.until(lambda run: "не принял выбор" in (run["detail"] or ""))
        self.assertEqual((run["state"], run["question"]), ("waiting", "Какой цвет?"))
        self.restart()
        self.worker.tick()
        self.command("resume", "TASK-042", "--model", "opus", "--request-id", "m1")
        self.until(lambda run: len(self.transcript()) == 3 and run["state"] == "waiting" and not run["detail"])
        self.assertEqual(self.options(), {"--model": "opus"})
        self.assertIn("Берём синий", self.transcript()[1]["text"])
        self.assertIn("Предыдущее сообщение в этой сессии осталось без ответа", self.transcript()[2]["text"])

    def test_working_on_another_model_is_visible(self):
        (self.fake / "overloaded").write_text("claude-sonnet-5-6")
        self.start("claude", "--model", "opus", "--effort", "high")
        self.until(lambda run: run["state"] == "idle")
        self.assertEqual(self.label(), "Claude Code · Sonnet 5.6 · High (выбрано: Opus)")
        self.assertEqual(self.events("Выбрана модель"), ["Выбрана модель Opus, исполнитель работает на Sonnet 5.6."])

    def test_helper_model_is_not_the_executor_model(self):
        (self.fake / "helper").touch()
        self.start("claude", "--model", "sonnet")
        self.until(lambda run: run["state"] == "idle")
        self.assertEqual((self.label(), self.events("Выбрана модель")), ("Claude Code · Sonnet 5.6", []))

    def test_replacement_keeps_the_choice_only_inside_one_environment(self):
        for target, options, expected in (("codex", (), {"model": "gpt-6.2-sol", "effort": "high"}),
                                          ("claude", (), {}),
                                          ("claude", ("--model", "opus"), {"--model": "opus"})):
            with self.subTest(target=target, options=options):
                self.task("TASK-042")
                with dispatch.store.connection() as db:
                    db.execute("UPDATE dispatch_runs SET state = 'closed'")
                run = self.start("codex", "--model", "gpt-6.2-sol", "--effort", "high")
                self.task("TASK-042", "development")
                self.codex.turn(run["session_id"], run["turn_id"], "interrupted")
                self.until(lambda run: run["state"] in {"failed", "idle"})
                self.command("replace", "TASK-042", "--executor", target, *options, "--request-id", f"{target}{options}")
                new = self.until(lambda new: new["run_id"] != run["run_id"] and new["turn_id"])
                if target == "codex":
                    self.assertEqual(self.codex.chosen[-1], expected)
                    continue
                self.address, self.home = type("Address", (), {"session": new["session_id"]}), self.fake
                self.until(lambda run: self.transcript())
                self.assertEqual(self.options(), expected)

    def test_new_executor_of_returned_work_gets_the_named_model(self):
        run = self.start("codex", "--model", "gpt-6.2-sol")
        self.deliver(run["session_id"])
        self.command("replace", "TASK-042", "--executor", "claude", "--model", "opus", "--request-id", "p1")
        self.command("return", "TASK-042", "Поправь отступ", "--effort", "low", "--request-id", "r1")
        new = self.until(lambda new: new["harness"] == "claude" and new["turn_id"])
        self.address, self.home = type("Address", (), {"session": new["session_id"]}), self.fake
        self.until(lambda run: self.transcript())
        self.assertEqual(self.options(), {"--model": "opus", "--effort": "low"})

    def test_choice_is_refused_where_it_cannot_work(self):
        self.assertIn("В своём чате их меняет человек", self.refusal("start", "Возьми", local=True, model="sonnet"))
        for field in ("model", "effort"):
            self.assertIn("без пробелов", self.refusal("start", "Возьми", **{field: "a & b"}))
        self.assertIn("при выдаче", self.refusal("message", "Текст", model="sonnet", request_id="x"))
        run = self.start("codex", "--model", "gpt-6.2-sol")
        self.task("TASK-042", "development")
        self.assertIn("уже поручена", self.refusal("start", "Возьми", model="gpt-6.3-astra"))
        self.assertEqual(self.request_run("start", "Возьми", model="gpt-6.2-sol")["dispatch"]["run_id"], run["run_id"])
        self.assertIn("Сначала остановите", self.refusal("resume", model="gpt-6.3-astra", request_id="x"))
        self.assertIn("Исполнитель остаётся прежним", self.refusal(
            "replace", executor_harness="same", model="gpt-6.3-astra", request_id="x"))

    def test_old_codex_without_a_model_list_checks_the_model_itself(self):
        self.codex.known = None
        self.assertEqual(self.start("codex", "--model", "gpt-6.2-sol")["state"], "running")

    def test_other_level_is_shown_next_to_the_chosen_one(self):
        run = {"harness": "codex", "state": "running", "model": "gpt-6.2-sol", "effort": "high", "choice_before": None}
        self.assertEqual(dispatch_choice.label(run, {"model": "gpt-6.2-sol", "reasoning_effort": "low"}),
                         "Codex · Sol 6.2 · Low (выбрано: High)")

    def test_codex_receives_the_choice_with_the_turn(self):
        client, calls = dispatch_codex.Codex(), []
        client._rpc = lambda method, params: calls.append(params) or {"turn": {"id": "t"}}
        client.start_turn("s", "Возьми", choice={"model": "gpt-6.2-sol", "effort": "high"})
        client.start_consultation("s", {"id": "m", "text": "Как проверить?", "consultation": True},
                                  {"effort": "high"})
        self.assertEqual([(call.get("model"), call["effort"]) for call in calls],
                         [("gpt-6.2-sol", "high"), (None, "high")])
        self.assertEqual(client.models["s"], ("gpt-6.2-sol", "high"))

    def test_pass_uses_environment_settings_and_takes_no_model(self):
        self.queue_board("TASK-042")
        self.run_script("dispatch", "queue", "start", "Разбери", "--mode", "automatic", "--all",
                        "--model", "gpt-6.2-sol", "--request-id", "q1", expected_exit=2)
        self.queue_command("start", text="Разбери", mode="automatic", all_tasks=True, request_id="q1")
        self.until(lambda run: run["turn_id"])
        self.assertEqual(self.codex.chosen, [None])


del Base, Claude  # Иначе раннер ещё раз соберёт отсюда чужие тесты.


if __name__ == "__main__":
    unittest.main()
