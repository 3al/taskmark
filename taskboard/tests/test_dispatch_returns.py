"""Возврат с проверки: ожидание исполнителя, порядок, отзыв и задача без поручения."""

from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend import app as api, config, dispatch, dispatch_codex
from backend.agents.codex import CodexAgent
from tests import test_dispatch

Base = test_dispatch.DispatchTest


class DispatchReturnTest(unittest.TestCase):
    project, write_trust, task = Base.project, Base.write_trust, Base.task
    request_run, enable, git = Base.request_run, Base.enable, Base.git
    command, run_script = Base.command, Base.run_script
    queue_board, queue_command, start_queue = Base.queue_board, Base.queue_command, Base.start_queue
    queue_handoff, tick_queue = Base.queue_handoff, Base.tick_queue

    def setUp(self):
        test_dispatch.DispatchTest.setUp(self)
        self.task("TASK-043")
        self.queue_board("TASK-041", "TASK-042", "TASK-043")
        self.enable()

    def run_of(self, task_id):
        return self.request_run("status", task_id=task_id)["dispatch"]

    def card(self, task_id):
        return api.api_task(task_id)

    def deliver(self, task_id, *, integrate=False):
        """Поручение выполнено и сдано на проверку. Правки вносятся в ветку, только если это важно тесту."""
        self.request_run(task_id=task_id)
        self.worker.tick()
        if integrate:
            self.queue_handoff(task_id, f"{task_id}.txt")
            self.finish_turn(task_id)
        else:
            self.hand_over(task_id)
        self.assertEqual(self.run_of(task_id)["state"], "ready")
        return self.run_of(task_id)["session_id"]

    def finish_turn(self, task_id):
        run = self.run_of(task_id)
        self.codex.turn(run["session_id"], run["turn_id"], "completed")
        self.worker.tick()

    def hand_over(self, task_id):
        self.request_run("checked", "Проверено", source=self.run_of(task_id)["session_id"], task_id=task_id)
        self.task(task_id, "testing")
        self.finish_turn(task_id)

    def redeliver(self, task_id):
        """Исполнитель доработал замечания и сдал задачу снова."""
        run = self.run_of(task_id)
        session = run["session_id"]
        if self.request_run("status", task_id=task_id)["workspace"]["phase"] != "published":
            self.hand_over(task_id)
            return
        self.run_script(task_id, "development", "--via", "fix-task", source=session)
        with (Path(run["cwd"]) / f"{task_id}.txt").open("a", encoding="utf-8") as stream:
            stream.write("доработка\n")
        for operation, detail in [("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                  ("delivered", "Рабочая версия")]:
            self.request_run(operation, detail, source=session, task_id=task_id)
        self.run_script(task_id, "testing", "--via", "handoff-task", source=session)
        self.finish_turn(task_id)

    def give_back(self, task_id, text, key, *options, source="sender"):
        return self.command("return", task_id, text, "--request-id", key, *options, source=source)

    def refuse(self, operation, text="", task_id="TASK-042", **fields):
        with self.assertRaises(HTTPException) as caught:
            self.request_run(operation, text, task_id=task_id, **fields)
        return caught.exception.detail

    def sent_to(self, session):
        return [text for target, text in self.codex.sent if target == session]

    def panel(self, task_id):
        projects = api.api_dispatch_overview()["projects"]
        return next(run for project in projects for run in project["runs"] if run["task_id"] == task_id)

    def restart(self):
        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})

    def test_returns_wait_for_busy_project_and_start_in_order_of_arrival(self):
        first, second = self.deliver("TASK-041"), self.deliver("TASK-042")
        self.request_run(task_id="TASK-043")
        self.worker.tick()
        current = self.run_of("TASK-043")
        # Второе поручение вернули раньше первого.
        self.give_back("TASK-042", "Поправь цвет", "r2")
        self.give_back("TASK-041", "Поправь текст", "r1")
        self.tick_queue()

        for task_id, session in (("TASK-041", first), ("TASK-042", second)):
            run = self.run_of(task_id)
            self.assertEqual((run["state"], run["session_id"]), ("returning", session))
            self.assertIn("TASK-043", run["detail"])
            self.assertEqual(self.card(task_id)["meta"]["status"], "testing")
            self.assertEqual(self.panel(task_id)["display_state"], "returning")
        self.assertEqual((self.run_of("TASK-043")["state"], self.codex.interruptions), (current["state"], []))
        self.assertIn("доработк", self.refuse("confirm", "Всё хорошо", "TASK-041"))
        self.assertEqual(len(self.codex.sent), 3)

        self.hand_over("TASK-043")
        self.tick_queue()
        self.assertIn("Поправь цвет", self.sent_to(second)[-1])
        self.assertEqual(self.run_of("TASK-041")["state"], "returning")
        self.redeliver("TASK-042")
        self.tick_queue()
        self.assertIn("Поправь текст", self.sent_to(first)[-1])
        self.assertEqual(len(self.codex.threads), 3)

    def test_returns_go_before_new_tasks_of_automatic_pass(self):
        returned = self.deliver("TASK-041")
        paused = self.deliver("TASK-042")
        self.task("TASK-044")
        self.queue_board("TASK-043", "TASK-044")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        self.give_back("TASK-042", "Первое замечание", "r2")
        self.give_back("TASK-041", "Второе замечание", "r1")
        self.task("TASK-042", "testing", "paused: ждём макет\n")
        self.queue_handoff("TASK-043", "third.txt")
        self.finish_turn("TASK-043")
        self.tick_queue()
        self.assertEqual(self.run_of("TASK-041")["state"], "running")
        self.assertIn("ждём макет", self.run_of("TASK-042")["detail"])
        self.assertIsNone(self.run_of("TASK-044"))
        self.queue_board("TASK-044")
        with (self.tasks / "board.md").open("a", encoding="utf-8") as board:
            board.write("\n- TASK-041 · [Проверка](TASK-041-fixture.md)\n")
        self.redeliver("TASK-041")
        self.tick_queue()
        # Возврат на паузе новую задачу не держит.
        self.assertEqual(self.run_of("TASK-044")["state"], "running")
        self.assertEqual((len(self.sent_to(returned)), len(self.sent_to(paused))), (2, 1))

    def test_shown_proposal_and_consent_survive_returns(self):
        session = self.deliver("TASK-041", integrate=True)
        self.queue_board("TASK-042")
        with (self.tasks / "board.md").open("a", encoding="utf-8") as board:
            board.write("\n- TASK-041 · [Проверка](TASK-041-fixture.md)\n")
        plan = self.start_queue("confirm", all_tasks=True)
        self.tick_queue()
        proposal = self.queue_command("status")["proposal"]
        self.assertEqual(proposal["task_id"], "TASK-042")

        def shown():
            queue = next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")["queue"]
            return queue["state"], queue["candidate"], (queue["occupant"] or {}).get("task_id"), queue["request"]

        self.assertEqual(shown(), ("confirming", "TASK-042", None, "Разбери очередь"))
        self.give_back("TASK-041", "Замечание", "r1")
        self.worker.tick()
        self.assertEqual(self.run_of("TASK-041")["state"], "running")
        self.assertEqual(self.queue_command("status")["proposal"], proposal)
        self.assertEqual(shown()[:3], ("confirming", "TASK-042", "TASK-041"))
        self.queue_command("approve", queue_id=plan["id"], proposal_id=proposal["id"], request_id="yes")
        self.tick_queue()
        self.assertEqual(shown()[:3], ("approved", "TASK-042", "TASK-041"))
        self.assertIsNone(self.run_of("TASK-042"))
        self.redeliver("TASK-041")
        self.tick_queue()
        self.assertEqual(self.run_of("TASK-042")["state"], "running")
        self.assertEqual(len(self.sent_to(session)), 2)

    def test_new_assignment_does_not_overtake_waiting_return(self):
        self.deliver("TASK-041")
        self.give_back("TASK-041", "Замечание", "r1")
        self.assertIn("TASK-041", self.refuse("start"))

    def test_waiting_return_survives_restart_and_repeat(self):
        session = self.deliver("TASK-041")
        self.request_run()
        self.worker.tick()
        accepted = self.give_back("TASK-041", "Замечание", "r1")["action"]
        self.tick_queue()
        self.restart()
        self.tick_queue()
        self.assertEqual(self.give_back("TASK-041", "Замечание", "r1")["action"]["id"], accepted["id"])
        self.assertEqual(self.run_of("TASK-041")["state"], "returning")
        self.hand_over("TASK-042")
        self.tick_queue()
        self.restart()
        self.tick_queue()
        repeated = self.give_back("TASK-041", "Замечание", "r1")
        self.assertEqual((repeated["action"]["id"], repeated["dispatch"]["state"]), (accepted["id"], "running"))
        self.assertEqual(len(self.sent_to(session)), 2)

    def test_additional_remarks_join_the_waiting_return(self):
        first, second = self.deliver("TASK-041"), self.deliver("TASK-042")
        self.request_run(task_id="TASK-043")
        self.worker.tick()
        accepted = self.give_back("TASK-041", "Первое", "a")["action"]
        self.give_back("TASK-042", "Чужое", "b")
        for _ in range(2):
            self.assertEqual(self.give_back("TASK-041", "Второе", "c")["action"]["id"], accepted["id"])
        self.assertIn("идентификатор", self.refuse("return", "Другое", "TASK-041", request_id="c"))
        self.hand_over("TASK-043")
        self.tick_queue()
        message = self.sent_to(first)[-1]
        self.assertLess(message.index("Первое"), message.index("Второе"))
        self.assertEqual(message.count("Второе"), 1)
        self.assertEqual(len(self.sent_to(second)), 1)

    def test_waiting_return_can_be_withdrawn(self):
        session = self.deliver("TASK-041")
        self.request_run()
        self.worker.tick()
        self.give_back("TASK-041", "Замечание", "r1")
        for _ in range(2):
            self.command("withdraw", "TASK-041", "--request-id", "w1")
        self.assertEqual(self.run_of("TASK-041")["state"], "ready")
        events = self.panel("TASK-041")["events"]
        self.assertIn("return_withdrawn", [event["kind"] for event in events])
        self.hand_over("TASK-042")
        self.tick_queue()
        self.assertEqual(len(self.sent_to(session)), 1)
        self.assertEqual(self.card("TASK-041")["meta"]["status"], "testing")
        # После отзыва задачу можно вернуть снова, а начатую доработку отозвать нельзя.
        self.give_back("TASK-041", "Новое замечание", "r2")
        self.worker.tick()
        self.assertIn("началась", self.refuse("withdraw", task_id="TASK-041", request_id="w2"))
        self.assertNotIn("\nЗамечание", self.sent_to(session)[-1])

    def test_withdrawn_task_can_be_accepted(self):
        self.deliver("TASK-041", integrate=True)
        self.give_back("TASK-041", "Замечание", "r1")
        self.command("withdraw", "TASK-041", "--request-id", "w1")
        self.request_run("confirm", "Всё хорошо", task_id="TASK-041")
        self.assertEqual(self.request_run("status", task_id="TASK-041")["workspace"]["phase"], "confirmed")

    def test_unavailable_session_shows_reason_and_replacement_needs_consent(self):
        session = self.deliver("TASK-041", integrate=True)
        other = self.deliver("TASK-042")
        cwd = self.run_of("TASK-041")["cwd"]
        thread = self.codex.threads.pop(session)
        self.give_back("TASK-041", "Замечание", "r1")
        self.give_back("TASK-042", "Другое", "r2")
        self.tick_queue()
        view = self.panel("TASK-041")
        self.assertEqual(view["display_state"], "return_failed")
        self.assertIn("недоступен", view["detail"])
        failure = next(e for e in reversed(view["events"]) if e["kind"] == "blocked")
        self.assertEqual(view["waiting_since"], failure["occurred_at"])
        blocked = [event for event in self.command("inbox")["events"] if event["kind"] == "blocked"]
        self.assertEqual([event["task_id"] for event in blocked], ["TASK-041"])
        dispatch.store.record_blocked(view["run_id"], "Другая ошибка", "later-error")
        self.assertEqual(self.panel("TASK-041")["waiting_since"], failure["occurred_at"])
        self.assertIn("Другое", self.sent_to(other)[-1])
        self.redeliver("TASK-042")
        self.tick_queue()
        self.assertEqual(len(self.codex.threads), 1)  # Сам диспетчер исполнителя не меняет.

        self.codex.threads[session] = thread
        thread["id"] = session
        with patch.object(self.codex, "start_thread", return_value="replacement"):
            self.codex.threads["replacement"] = {"cwd": cwd, "turns": [], "status": {"type": "idle"}}
            self.give_back("TASK-041", "", "r3", "--new-executor")
            self.tick_queue()
        run = self.run_of("TASK-041")
        self.assertEqual((run["state"], run["session_id"], run["cwd"]), ("running", "replacement", cwd))
        self.assertIn("Замечание", self.sent_to("replacement")[-1])
        self.assertEqual(len(self.sent_to(session)), 1)
        self.redeliver("TASK-041")
        self.assertEqual(self.run_of("TASK-041")["state"], "ready")

    def test_failed_return_is_repeated_with_saved_remarks(self):
        session = self.deliver("TASK-041")
        thread = self.codex.threads.pop(session)
        self.give_back("TASK-041", "Замечание", "r1")
        self.worker.tick()
        self.codex.threads[session] = thread
        self.give_back("TASK-041", "Ещё одно", "r2")
        self.worker.tick()
        message = self.sent_to(session)[-1]
        self.assertLess(message.index("Замечание"), message.index("Ещё одно"))

    def put_card(self, status="testing"):
        """Задачу сделали в обычном чате, поручения у неё не было."""
        self.task("TASK-042", status)
        section = {"testing": "Testing", "development": "Development"}[status]
        self.queue_board("TASK-043")
        board = self.tasks / "board.md"
        board.write_text(board.read_text(encoding="utf-8").replace(
            f"## {section}\n\n_(нет)_", f"## {section}\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)"),
            encoding="utf-8")

    def section_of(self, task_id):
        section = ""
        for line in (self.tasks / "board.md").read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                section = line[3:]
            elif task_id in line:
                return section

    def test_task_without_assignment_returns_past_the_queue(self):
        self.put_card()
        self.give_back("TASK-042", "Поправь отступ", "r1")
        self.assertEqual((self.card("TASK-042")["meta"]["status"], self.section_of("TASK-042")),
                         ("development", "Development"))
        self.assertNotIn("To Do", (self.tasks / "TASK-042-fixture.md").read_text(encoding="utf-8"))
        self.give_back("TASK-042", "Поправь отступ", "r1")
        self.tick_queue()
        run = self.run_of("TASK-042")
        self.assertEqual(run["state"], "running")
        self.assertTrue(Path(run["cwd"]).is_dir())
        [message] = self.sent_to(run["session_id"])
        self.assertIn("Поправь отступ", message)
        self.assertIn("fix-task", message)

    def test_task_without_assignment_waits_and_can_be_withdrawn(self):
        self.request_run(task_id="TASK-041")
        self.worker.tick()
        self.put_card()
        self.give_back("TASK-042", "Поправь отступ", "r1")
        self.give_back("TASK-042", "И цвет", "r2")
        self.tick_queue()
        self.assertEqual(self.panel("TASK-042")["display_state"], "returning")
        self.assertEqual(len(self.codex.sent), 1)
        self.command("withdraw", "TASK-042", "--request-id", "w1")
        self.assertEqual((self.card("TASK-042")["meta"]["status"], self.section_of("TASK-042")),
                         ("testing", "Testing"))
        status = self.request_run("status")
        self.assertEqual((status["dispatch"]["state"], status["workspace"]), ("closed", None))
        # Без рабочей папки приёмку ведут обычным порядком.
        self.run_script("TASK-042", "done", "--via", "finalize-task")
        self.assertEqual(self.card("TASK-042")["meta"]["status"], "done")

    def test_task_without_assignment_is_refused_with_uncommitted_changes(self):
        self.put_card()
        new = self.tasks.parent / "черновик.txt"
        for change in (new, self.tasks.parent / "message.txt"):
            before = change.read_text(encoding="utf-8") if change.exists() else None
            change.write_text("не закоммичено", encoding="utf-8")
            detail = self.refuse("return", "Замечание", request_id="r1")
            self.assertIn(change.name, detail)
            self.assertIsNone(self.run_of("TASK-042"))
            self.assertEqual(self.card("TASK-042")["meta"]["status"], "testing")
            change.unlink() if before is None else self.git("checkout", "--", change.name)

    def test_working_task_without_assignment_needs_answer_first(self):
        self.put_card("development")
        detail = self.refuse("return", "Замечание", request_id="r1")
        self.assertIn("другой чат", detail)
        self.assertIsNone(self.run_of("TASK-042"))
        self.give_back("TASK-042", "Замечание", "r1", "--no-other-chat")
        self.worker.tick()
        self.assertEqual(self.run_of("TASK-042")["state"], "running")

    def test_failed_start_of_return_keeps_remarks(self):
        self.put_card()
        self.give_back("TASK-042", "Поправь отступ", "r1")
        with patch.object(self.codex, "start_thread", side_effect=dispatch_codex.Unavailable):
            self.worker.tick()
        self.assertEqual(self.run_of("TASK-042")["state"], "failed")
        self.give_back("TASK-042", "", "r2")
        self.worker.tick()
        run = self.run_of("TASK-042")
        self.assertEqual(run["state"], "running")
        self.assertIn("Поправь отступ", self.sent_to(run["session_id"])[-1])

    def test_only_checked_or_working_task_without_assignment_can_be_returned(self):
        self.assertIn("проверк", self.refuse("return", "Замечание", request_id="r1"))
        config.save_project_config(self.tasks, {"autonomy_enabled": False})
        self.put_card()
        self.assertIn("выключен", self.refuse("return", "Замечание", request_id="r1"))


del Base  # Иначе загрузчик соберёт чужой класс второй раз.


if __name__ == "__main__":
    unittest.main()
