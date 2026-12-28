"""Смена исполнителя вместе с передачей управления и отдельной просьбой."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend import app as api, dispatch, scaffold
from backend.notes import append_note
from tests import test_dispatch, test_dispatch_claude
from tests.slow import slow

Base = test_dispatch.DispatchTest
Claude = test_dispatch_claude.ClaudeDispatchTest


class ReplaceExecutorTest(unittest.TestCase):
    """Поручение ведёт и выполняет Codex, управление принимает чат Claude Code."""
    project, write_trust, task = Base.project, Base.write_trust, Base.task
    request_run, enable, state, git = Base.request_run, Base.enable, Base.state, Base.git
    run_script, send_reply = Base.run_script, Base.send_reply
    queue_board, queue_command, start_queue = Base.queue_board, Base.queue_command, Base.start_queue
    tick_queue = Base.tick_queue
    setUp, finish, release, restart, until = (Claude.setUp, Claude.finish, Claude.release, Claude.restart,
                                              Claude.until)
    lead, script, codex_script, hook = Claude.lead, Claude.script, Claude.codex_script, Claude.hook
    transcript = Claude.transcript

    def begin(self, **fields):
        """Codex начал работу и оставил в папке незакоммиченную правку."""
        self.lead()
        self.request_run(text="Возьми TASK-042", constraints="Без новых зависимостей",
                         context="Цвет из макета", **fields)
        self.worker.tick()
        run = self.state()
        self.task("TASK-042", "development")
        (Path(run["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
        return run

    def limit(self, run, reset=4102444800):
        self.codex.turn(run["session_id"], run["turn_id"], "failed")
        self.codex.threads[run["session_id"]]["turns"][-1]["error"] = {
            "codexErrorInfo": "usageLimitExceeded", "message": "Недельный лимит", "resetsAt": reset}
        return self.until(lambda run: (run["recovery"] or {}).get("reason") == "limit")

    def deliver(self):
        run = self.begin()
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, run["session_id"])
        self.task("TASK-042", "testing")
        self.codex.turn(run["session_id"], run["turn_id"], "completed")
        return self.until(lambda run: run["state"] == "ready")

    def ask(self, run):
        self.request_run("question", "Какой цвет?", run["session_id"], request_id="q1")
        self.codex.turn(run["session_id"], run["turn_id"], "completed")
        return self.until(lambda run: run["state"] == "waiting" and run["question_id"])

    def shown(self, call=None):
        """Состав, который чат показывает человеку, и текст о продолжении."""
        call = call or self.script
        preview = call("transfer", "--items", ",".join(item["key"] for item in call("transfer")["items"]))
        return preview, [run["executor"]["text"] for item in preview["items"] for run in item["runs"]]

    def take_over(self, *options, call=None):
        preview, _ = self.shown(call)
        return (call or self.script)("transfer", "--items", ",".join(item["key"] for item in preview["items"]),
                                     "--confirm", preview["token"], *options)

    def started(self):
        """Дождаться хода нового исполнителя Claude Code и вернуть его первое сообщение."""
        run = self.until(lambda run: run["harness"] == "claude" and run["session_id"] and run["turn_id"])
        self.address = type("Address", (), {"session": run["session_id"]})
        self.until(lambda run: self.sent())
        return run, self.sent()[0]["text"]

    def sent(self):
        with patch.object(self, "home", self.fake):
            return self.transcript()

    def feed(self):
        """Этапы и события, которые вкладка «События» показывает по всей задаче."""
        run = api.api_dispatch_overview()["projects"][0]["runs"][0]
        numbers = [event["id"] for event in run["events"]]
        self.assertEqual(len(numbers), len(set(numbers)))
        dates = [event["occurred_at"] for event in run["events"] if event["occurred_at"]]
        self.assertEqual(dates, sorted(dates))
        self.assertLessEqual({event["stage"] for event in run["events"]}, {step["id"] for step in run["stages"]})
        return run["stages"], run["events"]

    def texts(self, events, part):
        return [event["text"] for event in events if part in event["text"]]

    def test_delivered_work_is_reworked_by_new_executor_of_the_new_lead(self):
        old = self.deliver()
        _, texts = self.shown()
        self.assertEqual(texts, ["Если вернёте на доработку, её сделает новый исполнитель Claude Code."])
        self.take_over()
        _, events = self.feed()
        [transfer] = [event for event in events if event["kind"] == "lead_transferred"]
        self.assertTrue(transfer["text"].startswith("Ведущий сменился: Codex sender → Claude Code "))
        self.assertEqual(transfer["executor_change"], "Для доработки выбран новый исполнитель Claude Code.")
        self.assertEqual(transfer["stage"], "review-1")
        self.assertNotIn("executor_replaced", [event["kind"] for event in events])
        self.tick_queue()
        run = self.state()
        self.assertEqual((run["state"], run["source_session_id"], run["session_id"], run["harness"]),
                         ("ready", self.chat, old["session_id"], "codex"))
        (Path(old["cwd"]) / "draft.txt").write_text("черновик", encoding="utf-8")

        self.script("return", "TASK-042", "Поправь отступ", "--request-id", "r1")
        run, message = self.started()
        self.assertEqual(run["cwd"], old["cwd"])
        self.assertEqual((Path(run["cwd"]) / "draft.txt").read_text("utf-8"), "черновик")
        for part in ("Поправь отступ", "fix-task", "Без новых зависимостей", "Цвет из макета", "git diff"):
            self.assertIn(part, message)
        self.assertEqual(len(self.codex.sent), 1)
        stages, events = self.feed()
        self.assertEqual([step["label"] for step in stages],
                         ["Запуск", "Работа", "Проверка", "Доработка", "Повторная проверка", "Принято"])
        self.assertEqual(self.texts(events, "Исполнитель сменился"),
                         ["Исполнитель сменился: Codex → Claude Code. Рабочая папка прежняя."])
        self.assertEqual(len(self.texts(events, "Поправь отступ")), 1)
        self.assertEqual(len(self.texts(events, "Проверено")), 1)
        chosen = [event["kind"] for event in events if event["stage"] == stages[2]["id"]]
        self.assertIn("ready", chosen)
        self.assertNotIn("returned", chosen)

    def test_acceptance_opens_no_session(self):
        """Лимит кончился сразу после сдачи: дорабатывать нечего, работу просто принимают."""
        run = self.begin()
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, run["session_id"])
        self.task("TASK-042", "testing")
        self.limit(run)
        self.assertIn("Если вернёте", self.shown()[1][0])
        self.take_over()
        self.assertEqual((self.state()["state"], self.state()["session_id"]), ("ready", run["session_id"]))
        self.assertIn("ready", [event["kind"] for event in self.script("inbox")["events"]])
        self.script("confirm", "TASK-042", "Проверил, всё хорошо")
        self.tick_queue()
        with dispatch.store.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM dispatch_runs").fetchone()[0], 1)
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "confirmed")

    def test_limited_work_continues_at_once_and_old_session_stays_silent(self):
        old = self.begin()
        self.limit(old, reset=1)
        self.request_run("resume", "Уточнение ведущего", request_id="continued")
        with dispatch.store.connection() as db:  # Срок лимита вот-вот наступит.
            db.execute("UPDATE dispatch_runs SET next_probe = 1, limit_scope = 'codex'")
        _, texts = self.shown()
        self.assertEqual(texts, ["Работу продолжит новый исполнитель Claude Code."])
        # Прежнюю сессию открыл сам человек: двое одну папку не правят.
        self.codex.turn(old["session_id"], "own", "inProgress")
        self.take_over()
        self.tick_queue()
        self.assertIsNone(self.state()["session_id"])
        self.assertIn("ещё работает", self.state()["detail"])
        self.codex.turn(old["session_id"], "own", "completed")
        run, message = self.started()
        self.assertIn("Ведущий:", message)
        self.assertEqual(message.count("Уточнение ведущего"), 1)
        self.assertEqual(run["cwd"], old["cwd"])
        self.assertEqual((Path(run["cwd"]) / "message.txt").read_text("utf-8"), "правка\n")
        for part in ("Возьми TASK-042", "Без новых зависимостей", "Цвет из макета", "git diff"):
            self.assertIn(part, message)
        self.tick_queue()
        self.assertEqual(len(self.codex.sent), 1)
        with self.assertRaises(HTTPException):
            self.request_run("checked", "Готово", old["session_id"])

    def test_open_question_moves_to_the_new_executor(self):
        old = self.ask(self.begin())
        self.assertEqual(self.shown()[1], ["Работу продолжит новый исполнитель Claude Code."])
        self.take_over()
        self.assertEqual(self.state()["question"], "Какой цвет?")
        _, events = self.feed()
        [transfer] = [event for event in events if event["kind"] == "lead_transferred"]
        self.assertEqual(transfer["executor_change"],
                         "Исполнитель сменился: Codex → Claude Code. Рабочая папка прежняя.")
        self.assertNotIn("executor_replaced", [event["kind"] for event in events])
        event, = [event for event in self.script("inbox")["events"] if event["kind"] == "question"]
        run, message = self.started()
        self.assertIn("Какой цвет?", message)
        self.assertNotEqual(run["run_id"], old["run_id"])
        with self.assertRaises(HTTPException):  # Прежний адрес вопроса больше не действует.
            self.script("reply", "TASK-042", "Синий", "--run-id", str(old["run_id"]), "--executor-session-id",
                        old["session_id"], "--question-id", old["question_id"], "--question-version",
                        str(old["question_version"]), "--request-id", "late")
        self.script("reply", "TASK-042", "Берём синий", "--run-id", str(run["run_id"]), "--executor-session-id",
                    run["session_id"], "--question-id", run["question_id"], "--question-version",
                    str(run["question_version"]), "--request-id", "a1")
        self.until(lambda run: len(self.sent()) == 2)
        self.assertIn("Берём синий", self.sent()[1]["text"])
        self.assertEqual(len(self.codex.sent), 1)
        _, events = self.feed()
        self.assertEqual(self.texts(events, "Какой цвет?"), ["Какой цвет?"])
        self.assertEqual(self.texts(events, "Получен ответ"), ["Получен ответ через ведущего."])

    def test_answer_given_before_the_handover_is_not_lost(self):
        old = self.ask(self.begin())
        self.send_reply({key: old[key] for key in ("run_id", "session_id", "question_id", "question_version")},
                        text="Берём зелёный")
        self.take_over()
        self.started()
        self.until(lambda run: len(self.sent()) == 2)
        self.assertIn("Берём зелёный", self.sent()[1]["text"])
        run = self.state()
        append_note(self.tasks / "TASK-042-fixture.md", "Зелёный из палитры", "Claude")
        self.request_run("resolve", "Зелёный из палитры", run["session_id"], question_id=run["question_id"],
                         question_version=run["question_version"])
        _, events = self.feed()
        answers = [event for event in events if "Получен ответ" in event["text"]]
        self.assertEqual([(event["text"], event.get("decision")) for event in answers],
                         [("Получен ответ с доски.", "Зелёный из палитры")])

    def test_paused_card_is_continued_by_new_executor_after_the_pause(self):
        self.ask(self.begin())
        self.task("TASK-042", "development", "paused: ждём\n")
        old = self.until(lambda run: run["state"] == "suspended")
        self.assertEqual(self.shown()[1], ["После снятия паузы работу продолжит новый исполнитель Claude Code."])
        self.take_over()
        self.tick_queue()
        run = self.state()
        self.assertEqual((run["session_id"], run["cwd"]), (None, old["cwd"]))
        self.assertEqual(run["question"], "Какой цвет?")
        self.assertTrue(run["can_reply"])
        self.send_reply({key: run[key] or "" for key in
                         ("run_id", "session_id", "question_id", "question_version")}, text="Берём синий")
        self.task("TASK-042", "development")
        self.started()
        self.until(lambda run: len(self.sent()) == 2)
        self.assertIn("Берём синий", self.sent()[1]["text"])
        self.assertEqual(len(self.codex.sent), 1)

    def test_lead_continues_return_that_did_not_leave_review(self):
        self.deliver()
        self.request_run("return", "Исправь отступ", request_id="r1")
        run = self.until(lambda run: run["state"] == "running")
        self.limit(run)
        self.request_run("resume", request_id="again")
        self.until(lambda run: run["state"] == "running")
        self.assertEqual(len(self.codex.sent), 3)

    def test_replacement_waits_for_busy_project_and_goes_before_new_tasks(self):
        self.limit(self.begin())
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_limits SET until = 0")  # Лимит вернулся, но место занято.
        self.request_run(task_id="TASK-041")
        self.worker.tick()
        self.take_over_only("TASK-042")
        self.tick_queue()
        self.assertEqual(self.state()["session_id"], None)
        self.assertIn("TASK-041", self.state()["detail"])
        other = self.request_run("status", task_id="TASK-041")["dispatch"]
        self.task("TASK-041", "done")
        self.codex.turn(other["session_id"], other["turn_id"], "completed")
        self.started()

    def take_over_only(self, task_id, *options):
        key, = [item["key"] for item in self.script("transfer")["items"] if item.get("task") == task_id]
        preview = self.script("transfer", "--items", key)
        self.script("transfer", "--items", key, "--confirm", preview["token"], *options)

    def test_working_executor_and_executor_of_the_same_harness_stay(self):
        run = self.begin()
        self.assertEqual(self.shown()[1], ["Работу продолжит прежний исполнитель Codex."])
        with self.assertRaisesRegex(HTTPException, "остановите ход"):
            self.take_over("--executor", "claude")
        self.assertEqual(self.state()["source_session_id"], "sender")
        self.take_over()
        self.assertEqual([self.state()[key] for key in ("run_id", "session_id", "turn_id", "state")],
                         [run["run_id"], run["session_id"], run["turn_id"], "running"])
        self.ask(run)
        other = lambda *args: self.codex_script(*args, source="new-codex")
        self.assertEqual(self.shown(other)[1], ["Работу продолжит прежний исполнитель Codex."])
        self.take_over(call=other)
        self.assertEqual((self.state()["run_id"], self.state()["question"]), (run["run_id"], "Какой цвет?"))

    def test_failed_return_offers_new_executor_of_the_same_harness(self):
        old = self.deliver()
        self.codex.threads.pop(old["session_id"])
        self.request_run("return", "Замечание", request_id="r1")
        self.tick_queue()
        self.assertEqual(self.shown(lambda *args: self.codex_script(*args, source="new-codex"))[1],
                         ["Если вернёте на доработку, её сделает новый исполнитель Codex."])

    def test_named_choice_is_applied_without_second_consent(self):
        old = self.ask(self.begin())
        self.take_over("--executor", "same")
        self.tick_queue()
        self.assertEqual((self.state()["run_id"], self.state()["source_session_id"]), (old["run_id"], self.chat))
        self.script("replace", "TASK-042", "--executor", "codex", "--request-id", "x1")
        self.tick_queue()
        run = self.state()
        self.assertEqual(run["harness"], "codex")
        self.assertNotIn(run["session_id"], {None, old["session_id"]})

    def test_nothing_changes_without_consent_or_after_the_work_resumed(self):
        old = self.ask(self.begin())
        preview, _ = self.shown()
        self.tick_queue()
        self.assertEqual((self.state()["run_id"], self.state()["source_session_id"]), (old["run_id"], "sender"))
        self.codex.turn(old["session_id"], "again", "inProgress")
        self.worker.tick()
        with self.assertRaisesRegex(HTTPException, "изменились"):
            self.script("transfer", "--items", preview["items"][0]["key"], "--confirm", preview["token"])
        self.assertEqual((self.state()["run_id"], self.state()["source_session_id"]), (old["run_id"], "sender"))

    def test_lead_replaces_executor_by_one_request(self):
        old = self.deliver()
        replace = ("replace", "TASK-042", "--executor", "claude", "--request-id", "x1")
        self.codex_script(*replace)
        self.codex_script(*replace)
        self.assertEqual(self.state()["session_id"], old["session_id"])
        self.request_run("return", "Поправь отступ", request_id="r1")
        _, message = self.started()
        self.assertIn("Поправь отступ", message)
        with self.assertRaises(HTTPException):
            self.script("replace", "TASK-042", "--executor", "codex", "--request-id", "x2")

    def test_unfinished_remarks_and_answers_reach_the_new_executor(self):
        old = self.deliver()
        self.request_run("return", "Поправь отступ", request_id="r1")
        run = self.until(lambda run: run["state"] == "running")
        self.task("TASK-042", "development")
        self.limit(run)
        self.take_over()
        _, message = self.started()
        self.assertIn("Поправь отступ", message)
        self.assertEqual(self.state()["cwd"], old["cwd"])

    def test_failed_launch_keeps_the_handover_for_the_next_attempt(self):
        self.limit(self.begin())
        self.take_over()
        with patch.object(self.worker.agents["claude"], "start_session", side_effect=dispatch.Unavailable("нет")):
            self.until(lambda run: run["state"] == "failed")
        self.assertIn("новый исполнитель Claude Code", self.shown_to_self())
        for _ in range(2):  # Повтор с тем же ID второй раз не заменяет.
            self.script("replace", "TASK-042", "--request-id", "x1")
        with dispatch.store.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM dispatch_runs").fetchone()[0], 3)
        _, message = self.started()
        self.assertIn("вместо прежнего исполнителя", message)

    def outdate(self, begin):
        """Создать рабочую копию при прежней поставке, затем обновить основную папку, как это делает баннер."""
        root, harnesses = self.tasks.parent, {"codex": True, "claude": True}
        old = {key: tuple(spec for spec in specs if not spec["script"].startswith("dispatch-"))
               for key, specs in scaffold.HOOK_REGISTRATIONS.items()}
        with patch.object(scaffold, "HOOK_REGISTRATIONS", old):
            self.enable()
            api.api_scaffold(api.ScaffoldIn(harnesses=harnesses))
            self.git("add", "AGENTS.md", "CLAUDE.md")
            self.git("commit", "-m", "Правила")
            run = begin()
        cwd = Path(run["cwd"])
        for name in scaffold.HOOK_REGISTRATION_FILE.values():
            self.assertNotIn("dispatch-", (cwd / name).read_text("utf-8"))
        scaffold.register_hook(root, {"harnesses": harnesses})
        for name in ("AGENTS.md", "CLAUDE.md"):
            with (root / name).open("a", encoding="utf-8") as stream:
                stream.write("\nНовое правило проекта\n")
        return run, cwd

    def check_updated(self, cwd):
        for harness, name in scaffold.HOOK_REGISTRATION_FILE.items():
            self.assertTrue(scaffold.hook_registered(cwd, harness), name)
        for name in ("AGENTS.md", "CLAUDE.md"):
            self.assertIn("Новое правило проекта", (cwd / name).read_text("utf-8"))
        self.assertEqual((cwd / "message.txt").read_text("utf-8"), "правка\n")

    def test_claude_code_starts_in_an_outdated_copy_of_codex(self):
        run, cwd = self.outdate(self.begin)
        settings = cwd / ".claude/settings.json"
        data = json.loads(settings.read_text("utf-8"))
        own = {"matcher": "Edit", "hooks": [{"type": "command", "command": "py own.py"}]}
        data["hooks"]["Stop"].append(own)
        settings.write_text(json.dumps({**data, "model": "opus"}), encoding="utf-8")
        self.limit(run)
        self.take_over()
        _, message = self.started()
        self.check_updated(cwd)
        self.assertIn("файлы из основной папки: AGENTS.md, CLAUDE.md", message)
        data = json.loads(settings.read_text("utf-8"))
        self.assertEqual(data["model"], "opus")
        self.assertIn(own, data["hooks"]["Stop"])

    def test_codex_starts_in_an_outdated_copy_of_claude_code(self):
        def begin():
            self.lead()
            self.script("start", "TASK-042", "Возьми TASK-042")
            run = self.until(lambda run: run["state"] == "idle")
            self.task("TASK-042", "development")
            (Path(run["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
            return run

        _, cwd = self.outdate(begin)
        self.take_over(call=self.codex_script)
        self.until(lambda run: run["harness"] == "codex" and run["turn_id"])
        self.check_updated(cwd)
        (_, message), = self.codex.sent
        self.assertIn("файлы из основной папки: AGENTS.md, CLAUDE.md", message)

    @slow("сдача в настоящей рабочей копии Git, два отказа и повторный запуск с теми же замечаниями")
    def test_refused_launch_names_the_fix_and_is_repeated_with_the_same_remarks(self):
        run, cwd = self.outdate(self.deliver)
        settings = cwd / ".claude/settings.json"
        saved = settings.read_bytes()
        settings.write_text("{", encoding="utf-8")
        self.queue_board("TASK-041")
        board = self.tasks / "board.md"
        board.write_text(board.read_text("utf-8").replace(
            "## Testing\n\n_(нет)_", "## Testing\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)"), encoding="utf-8")
        self.take_over()
        self.script("return", "TASK-042", "Поправь отступ", "--request-id", "r1")
        failed = self.until(lambda run: run["state"] == "failed")
        self.assertIn(f"Исправьте JSON в {settings}", failed["detail"])
        self.assertNotIn("баннер", failed["detail"])
        self.script("replace", "TASK-042", "--executor", "claude", "--request-id", "x1")
        again = self.until(lambda run: run["state"] == "failed" and run["run_id"] != failed["run_id"])
        self.assertIn("Исправьте JSON", again["detail"])
        settings.write_bytes(saved)
        self.script("return", "TASK-042", "", "--request-id", "r2")
        run, message = self.started()
        self.assertEqual(Path(run["cwd"]), cwd)
        for part in ("Поправь отступ", "Без новых зависимостей", "Цвет из макета", "вместо прежнего исполнителя"):
            self.assertIn(part, message)
        # Два неудачных запуска не прерывают историю и не дробят доработку на этапы.
        stages, events = self.feed()
        self.assertEqual([step["label"] for step in stages],
                         ["Запуск", "Работа", "Проверка", "Доработка", "Повторная проверка", "Принято"])
        self.assertEqual(self.texts(events, "сполнител"), [
            "Исполнитель начал работу.",
            "Исполнитель сменился: Codex → Claude Code. Рабочая папка прежняя.",
            "Повторный запуск: исполнитель Claude Code. До него работал Codex.",
            "Повторный запуск: исполнитель Claude Code. До него работал Codex.",
            "Исполнитель начал работу."])
        self.assertEqual(len(self.texts(events, "Поправь отступ")), 1)
        self.assertEqual(sum(event["important"] for event in events), 2)
        counts = api.api_dispatch_statistics(start="2020-01-01T00:00:00Z", end="2100-01-01T00:00:00Z")
        self.assertEqual(counts["ready"], 1)

    def shown_to_self(self):
        chat, self.chat = self.chat, "11111111-1111-1111-1111-111111111111"
        try:
            return self.shown()[1][0]
        finally:
            self.chat = chat

    def test_replacement_keeps_its_place_in_the_queue_pass(self):
        self.lead()
        self.queue_board("TASK-042", "TASK-041")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        old = self.state()
        self.task("TASK-042", "development")
        self.queue_board("TASK-041")
        self.codex.turn(old["session_id"], old["turn_id"], "interrupted")
        self.until(lambda run: run["recovery"])
        self.take_over()
        self.started()
        queue = self.queue_command("status", source=self.chat)
        self.assertEqual((queue["current"]["task_id"], queue["started"]), ("TASK-042", 1))
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["dispatch"])


del Base, Claude  # Иначе загрузчик соберёт чужие классы второй раз.


if __name__ == "__main__":
    unittest.main()
