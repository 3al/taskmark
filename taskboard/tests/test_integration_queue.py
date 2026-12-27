"""Очередь на перенос правок в интеграционную ветку: API сдачи и диспетчер."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import unittest

from fastapi import HTTPException

from backend import app as api, config, dispatch
from backend.agents.codex import CodexAgent
from tests import test_dispatch
from tests.slow import slow

Base = test_dispatch.DispatchTest
FIRST, SECOND, THIRD = "TASK-042", "TASK-041", "TASK-043"


class IntegrationQueueTest(unittest.TestCase):
    for name in ("project", "write_trust", "task", "request_run", "enable", "git", "command", "run_script",
                 "queue_board", "queue_command", "start_queue", "tick_queue"):
        locals()[name] = getattr(Base, name)
    del name

    def setUp(self):
        test_dispatch.DispatchTest.setUp(self)
        self.enable()
        self.sessions, self.folders = {}, {}

    def executors(self, *task_ids):
        """Несколько исполнителей проекта с непересекающимися правками.

        Одновременный запуск диспетчер пока не выдаёт, поэтому предыдущие
        поручения на время запуска записаны приостановленными.
        """
        for task_id in task_ids:
            if self.sessions:
                self.set_state("suspended", "running")
            self.task(task_id)
            self.request_run(text="Возьми", task_id=task_id)
            self.worker.tick()
            run = self.dispatch(task_id)
            self.assertEqual(run["state"], "running")
            self.sessions[task_id], self.folders[task_id] = run["session_id"], Path(run["cwd"])
            self.task(task_id, "development")
            (self.folders[task_id] / f"{task_id}.txt").write_text("правка\n", encoding="utf-8")
        self.set_state("running", "suspended")

    def set_state(self, state, current):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dispatch_runs SET state = ? WHERE state = ?", (state, current))

    def dispatch(self, task_id):
        return self.request_run("status", task_id=task_id)["dispatch"]

    def deliver(self, operation, task_id, text=""):
        return self.request_run(operation, text, source=self.sessions[task_id], task_id=task_id)

    def place(self, task_id):
        """Состояние, место и задача, которая вносит правки, в ответе команды."""
        found = self.request_run("status", task_id=task_id)["workspace"].get("integration")
        return found and (found["state"], found["position"], found["holder"])

    def finish_turn(self, task_id, status="completed"):
        turn = self.codex.threads[self.sessions[task_id]]["turns"][-1]
        self.codex.turn(self.sessions[task_id], turn["id"], status)

    def ticks(self, count=3):
        for _ in range(count):
            self.worker.tick()

    def wakeups(self, task_id):
        return [text for session, text in self.codex.sent
                if session == self.sessions[task_id] and "очередь на интеграцию" in text]

    def complete_delivery(self, task_id):
        self.deliver("checked", task_id, "Проверено")
        self.deliver("integrate", task_id)
        self.deliver("delivered", task_id, "Доска запущена")

    def tree(self, task_id):
        return self.git("status", "--porcelain", cwd=self.folders[task_id]), \
            self.git("rev-parse", "HEAD", cwd=self.folders[task_id])

    def test_busy_queue_reports_place_and_changes_nothing(self):
        self.executors(FIRST, SECOND, THIRD)
        self.assertEqual(self.deliver("prepare", FIRST)["workspace"]["phase"], "prepared")
        before, tip = self.tree(SECOND), self.git("rev-parse", "dev")

        answer = self.deliver("prepare", SECOND)
        self.assertEqual(answer["workspace"]["phase"], "working")
        self.assertIn(FIRST, answer["guidance"])
        self.assertIn("Место в очереди: 1", answer["guidance"])
        self.assertIn("закончите ход", answer["guidance"].lower())
        self.deliver("prepare", THIRD)
        self.deliver("prepare", SECOND)

        self.assertEqual(self.place(FIRST), ("active", 0, FIRST))
        self.assertEqual(self.place(SECOND), ("waiting", 1, FIRST))
        self.assertEqual(self.place(THIRD), ("waiting", 2, FIRST))
        self.assertEqual((self.tree(SECOND), self.git("rev-parse", "dev")), (before, tip))
        for operation in ("integrate", "delivered"):
            with self.subTest(operation=operation), self.assertRaises(HTTPException):
                self.deliver(operation, SECOND, "Доска запущена")
        self.assertEqual(self.git("rev-parse", "dev"), tip)

    def test_next_executor_is_woken_once_and_builds_on_previous_result(self):
        self.executors(FIRST, SECOND, THIRD)
        self.deliver("prepare", FIRST)
        self.deliver("prepare", SECOND)
        self.deliver("prepare", THIRD)
        self.finish_turn(SECOND)
        self.finish_turn(THIRD)
        self.ticks()
        self.assertEqual(self.dispatch(SECOND)["state"], "idle")
        self.assertEqual(self.wakeups(SECOND), [])

        self.deliver("checked", FIRST, "Проверено")
        self.deliver("integrate", FIRST)
        self.ticks()
        self.assertEqual(self.wakeups(SECOND), [])  # Рабочая версия первой задачи ещё готовится.
        self.deliver("delivered", FIRST, "Доска запущена")
        self.ticks(5)
        self.assertEqual(len(self.wakeups(SECOND)), 1)
        self.assertEqual(self.wakeups(THIRD), [])

        self.assertEqual(self.deliver("prepare", SECOND)["workspace"]["phase"], "prepared")
        self.assertTrue((self.folders[SECOND] / f"{FIRST}.txt").is_file())
        self.complete_delivery(SECOND)
        self.assertEqual(self.git("show", f"dev:{FIRST}.txt"), "правка")
        self.assertEqual(self.git("show", f"dev:{SECOND}.txt"), "правка")
        self.ticks()
        self.assertEqual((len(self.wakeups(SECOND)), len(self.wakeups(THIRD))), (1, 1))

    def test_waiting_in_a_queue_pass_is_not_reported_as_a_stop(self):
        self.queue_board(FIRST)
        self.start_queue(all_tasks=True)
        self.tick_queue()
        self.sessions[FIRST] = self.dispatch(FIRST)["session_id"]
        self.folders[FIRST] = Path(self.dispatch(FIRST)["cwd"])
        self.task(FIRST, "development")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dispatch_runs SET state = 'suspended'")
            db.execute("UPDATE dispatch_queues SET state = 'finished'")
        self.executors(SECOND)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dispatch_queues SET state = 'active'")
        self.deliver("prepare", SECOND)
        self.deliver("prepare", FIRST)
        self.finish_turn(FIRST)
        self.ticks()
        waiting = self.dispatch(FIRST)
        self.assertEqual((waiting["state"], waiting["recovery"]), ("idle", None))
        self.assertEqual([event["kind"] for event in waiting["events"]], [])

    def test_conflict_opens_in_the_task_folder_and_keeps_the_branch(self):
        self.executors(FIRST, SECOND, THIRD)
        for task_id in (FIRST, SECOND):
            (self.folders[task_id] / "message.txt").write_text(f"{task_id}\n", encoding="utf-8")
        self.deliver("prepare", FIRST)
        self.deliver("prepare", SECOND)
        self.deliver("prepare", THIRD)
        self.finish_turn(SECOND)
        self.finish_turn(THIRD)
        self.complete_delivery(FIRST)
        self.ticks()
        tip = self.git("rev-parse", "dev")

        self.assertEqual(self.deliver("prepare", SECOND)["workspace"]["phase"], "delivery_conflict")
        change = self.folders[SECOND] / "message.txt"
        self.assertIn("<<<<<<<", change.read_text(encoding="utf-8"))
        self.ticks()
        self.assertEqual(self.git("rev-parse", "dev"), tip)
        self.assertEqual(self.wakeups(THIRD), [])
        self.assertEqual(self.place(THIRD), ("waiting", 1, SECOND))

        change.write_text(f"{FIRST}\n{SECOND}\n", encoding="utf-8")
        self.assertEqual(self.deliver("prepare", SECOND)["workspace"]["phase"], "prepared")
        self.complete_delivery(SECOND)
        self.assertEqual(self.git("show", "dev:message.txt"), f"{FIRST}\n{SECOND}")

    def check_place_is_passed_after(self, stop):
        self.executors(FIRST, SECOND)
        self.deliver("prepare", FIRST)
        self.deliver("checked", FIRST, "Проверено")
        self.deliver("prepare", SECOND)
        self.finish_turn(SECOND)
        stop()
        self.ticks(4)
        self.assertEqual(self.place(SECOND), ("active", 0, SECOND))
        self.assertIsNone(self.place(FIRST))
        self.assertEqual(len(self.wakeups(SECOND)), 1)

    def test_question_passes_the_place(self):
        self.check_place_is_passed_after(lambda: self.deliver("question", FIRST, "Какой вариант?"))

    def test_pause_passes_the_place(self):
        def pause():
            self.task(FIRST, "development", "paused: Ждём решение\n")
            self.finish_turn(FIRST)

        self.check_place_is_passed_after(pause)

    def test_usage_limit_passes_the_place(self):
        def limit():
            self.finish_turn(FIRST, "failed")
            self.codex.threads[self.sessions[FIRST]]["turns"][-1]["error"] = {
                "message": "Usage limit reached", "codexErrorInfo": "usageLimitExceeded"}

        self.check_place_is_passed_after(limit)

    def test_interruption_passes_the_place(self):
        self.check_place_is_passed_after(lambda: self.finish_turn(FIRST, "interrupted"))

    def test_turn_without_delivery_passes_the_place(self):
        self.check_place_is_passed_after(lambda: self.finish_turn(FIRST))

    @slow("три исполнителя подряд сдают работу через настоящий Git, порядок сдачи и проверяется")
    def test_returned_executor_joins_the_end_and_repeats_the_check(self):
        self.executors(FIRST, SECOND, THIRD)
        self.deliver("prepare", FIRST)
        self.deliver("checked", FIRST, "Проверено")
        self.deliver("prepare", SECOND)
        self.deliver("prepare", THIRD)
        self.finish_turn(SECOND)
        self.finish_turn(THIRD)
        question = self.deliver("question", FIRST, "Какой вариант?")["dispatch"]
        self.ticks()
        test_dispatch.append_note(self.tasks / f"{FIRST}-fixture.md", "Первый")
        self.request_run("resolve", "Первый", source=self.sessions[FIRST], task_id=FIRST,
                         question_id=question["question_id"], question_version=question["question_version"])

        with self.assertRaisesRegex(HTTPException, "dispatch prepare"):
            self.deliver("integrate", FIRST)
        with self.assertRaisesRegex(HTTPException, "dispatch prepare"):
            self.deliver("checked", FIRST, "Без объединения")
        self.deliver("prepare", FIRST)
        self.assertEqual(self.place(FIRST), ("waiting", 2, SECOND))
        self.finish_turn(FIRST)
        for task_id in (SECOND, THIRD):
            self.ticks()
            self.deliver("prepare", task_id)
            self.complete_delivery(task_id)
        self.ticks()
        self.assertEqual(len(self.wakeups(FIRST)), 1)
        self.deliver("prepare", FIRST)
        self.assertTrue((self.folders[FIRST] / f"{THIRD}.txt").is_file())
        with self.assertRaises(HTTPException):
            self.deliver("integrate", FIRST)
        self.complete_delivery(FIRST)

    def test_executor_stopped_after_its_commit_delivers_on_the_fresh_branch(self):
        self.executors(FIRST, SECOND)
        self.deliver("prepare", FIRST)
        self.deliver("checked", FIRST, "Проверено")
        self.deliver("integrate", FIRST)
        own = self.git("rev-parse", "dev")
        self.deliver("prepare", SECOND)
        self.finish_turn(SECOND)
        self.finish_turn(FIRST)
        self.ticks()
        self.deliver("prepare", SECOND)
        self.complete_delivery(SECOND)
        other = self.git("rev-parse", "dev")
        self.assertNotEqual(other, own)

        with self.assertRaises(HTTPException):
            self.deliver("delivered", FIRST, "Доска запущена")
        self.assertEqual(self.deliver("prepare", FIRST)["workspace"]["phase"], "prepared")
        self.assertEqual(self.place(FIRST), ("active", 0, FIRST))
        self.assertTrue((self.folders[FIRST] / f"{SECOND}.txt").is_file())
        with self.assertRaises(HTTPException):
            self.deliver("integrate", FIRST)
        self.complete_delivery(FIRST)

        self.assertEqual(self.git("rev-parse", "dev"), other)  # Второго коммита задачи нет.
        card = (self.tasks / f"{FIRST}-fixture.md").read_text(encoding="utf-8")
        history = [line for line in card.split("## История коммитов")[1].splitlines() if line.startswith("- `")]
        self.assertEqual(len(history), 1)
        self.assertIn(self.git("rev-parse", "--short=7", own), history[0])
        self.assertEqual(self.request_run("status", task_id=FIRST)["workspace"]["phase"], "delivered")

    def test_conflict_interrupted_by_a_question_is_merged_with_the_new_tip(self):
        self.executors(FIRST, SECOND)
        change = self.folders[FIRST] / "message.txt"
        change.write_text("задача\n", encoding="utf-8")
        (self.tasks.parent / "message.txt").write_text("ветка\n", encoding="utf-8")
        self.git("commit", "-am", "Правка ветки")
        self.assertEqual(self.deliver("prepare", FIRST)["workspace"]["phase"], "delivery_conflict")
        self.deliver("prepare", SECOND)
        self.finish_turn(SECOND)
        question = self.deliver("question", FIRST, "Какой вариант?")["dispatch"]
        self.ticks()
        self.deliver("prepare", SECOND)
        self.complete_delivery(SECOND)
        test_dispatch.append_note(self.tasks / f"{FIRST}-fixture.md", "Оба")
        self.request_run("resolve", "Оба", source=self.sessions[FIRST], task_id=FIRST,
                         question_id=question["question_id"], question_version=question["question_version"])
        change.write_text("ветка\nзадача\n", encoding="utf-8")

        self.assertEqual(self.deliver("prepare", FIRST)["workspace"]["phase"], "prepared")
        self.assertTrue((self.folders[FIRST] / f"{SECOND}.txt").is_file())
        self.complete_delivery(FIRST)
        self.assertEqual(self.git("show", "dev:message.txt"), "ветка\nзадача")

    def test_same_file_changed_in_different_places_is_merged_without_a_conflict(self):
        lines = [f"строка {number}" for number in range(12)]
        source = self.tasks.parent / "message.txt"
        source.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.git("commit", "-am", "Длинный файл")
        self.executors(FIRST, SECOND)
        for task_id, number in ((FIRST, 0), (SECOND, 11)):
            text = "\n".join([*lines[:number], task_id, *lines[number + 1:]]) + "\n"
            (self.folders[task_id] / "message.txt").write_text(text, encoding="utf-8")
        for task_id in (FIRST, SECOND):
            self.assertEqual(self.deliver("prepare", task_id)["workspace"]["phase"], "prepared")
            self.complete_delivery(task_id)
        self.assertEqual(self.git("show", "dev:message.txt").splitlines(), [FIRST, *lines[1:11], SECOND])

    def test_woken_executor_that_ignores_the_place_does_not_hold_it(self):
        self.executors(FIRST, SECOND, THIRD)
        self.deliver("prepare", FIRST)
        self.deliver("prepare", SECOND)
        self.deliver("prepare", THIRD)
        self.finish_turn(SECOND)
        self.finish_turn(THIRD)
        self.complete_delivery(FIRST)
        self.ticks()
        self.assertEqual(len(self.wakeups(SECOND)), 1)
        self.finish_turn(SECOND)
        self.ticks(4)
        self.assertIsNone(self.place(SECOND))
        self.assertEqual(len(self.wakeups(THIRD)), 1)

    def test_permission_request_gives_the_place_away_only_when_it_is_needed(self):
        self.executors(FIRST, SECOND)
        self.deliver("prepare", FIRST)
        self.codex.threads[self.sessions[FIRST]]["status"] = {
            "type": "active", "activeFlags": ["waitingOnApproval"]}
        self.ticks()
        self.assertEqual(self.dispatch(FIRST)["state"], "input")
        self.assertEqual(self.place(FIRST), ("active", 0, FIRST))
        self.deliver("prepare", SECOND)
        self.assertEqual(self.place(SECOND), ("active", 0, SECOND))
        self.assertIsNone(self.place(FIRST))

    def test_paused_waiting_task_is_not_woken(self):
        self.executors(FIRST, SECOND)
        self.deliver("prepare", FIRST)
        self.deliver("prepare", SECOND)
        self.finish_turn(SECOND)
        self.ticks()
        self.task(SECOND, "development", "paused: Ждём решение\n")
        self.complete_delivery(FIRST)
        self.ticks(4)
        self.assertEqual(self.wakeups(SECOND), [])
        self.assertIsNone(self.place(SECOND))
        self.assertEqual(self.dispatch(SECOND)["state"], "suspended")

    def test_unavailable_waiting_session_keeps_its_place_for_later(self):
        self.executors(FIRST, SECOND, THIRD)
        self.deliver("prepare", FIRST)
        self.deliver("prepare", SECOND)
        self.deliver("prepare", THIRD)
        self.finish_turn(SECOND)
        self.finish_turn(THIRD)
        self.ticks()
        thread = self.codex.threads.pop(self.sessions[SECOND])
        self.ticks()
        self.complete_delivery(FIRST)
        self.ticks()
        self.assertEqual((len(self.wakeups(SECOND)), len(self.wakeups(THIRD))), (0, 1))
        self.codex.threads[self.sessions[SECOND]] = thread
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dispatch_runs SET next_probe = 0 WHERE next_probe IS NOT NULL")
        self.deliver("prepare", THIRD)
        self.complete_delivery(THIRD)
        self.ticks(4)
        self.assertEqual(len(self.wakeups(SECOND)), 1)

    def test_restart_keeps_order_and_does_not_repeat_the_wakeup(self):
        self.executors(FIRST, SECOND, THIRD)
        self.deliver("prepare", FIRST)
        self.deliver("prepare", SECOND)
        self.deliver("prepare", THIRD)
        self.finish_turn(SECOND)
        self.finish_turn(THIRD)
        self.ticks()

        def restart():
            self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})

        restart()
        self.ticks()
        self.assertEqual([self.place(t) for t in (FIRST, SECOND, THIRD)],
                         [("active", 0, FIRST), ("waiting", 1, FIRST), ("waiting", 2, FIRST)])
        self.complete_delivery(FIRST)
        self.codex.lose_response = True  # Taskmark закрыли до подтверждения отправки.
        self.ticks()
        self.codex.lose_response = False
        restart()
        self.ticks(4)
        self.assertEqual((len(self.wakeups(SECOND)), len(self.wakeups(THIRD))), (1, 0))
        self.assertEqual(self.place(THIRD), ("waiting", 1, SECOND))
        self.assertEqual(self.dispatch(SECOND)["state"], "running")

    def test_place_is_visible_on_board_card_and_panel(self):
        self.executors(FIRST, SECOND)
        self.deliver("prepare", FIRST)
        self.deliver("prepare", SECOND)
        self.finish_turn(SECOND)
        self.ticks()
        (self.tasks / "board.md").write_text(
            "## Backlog\n\n_(нет)_\n\n## To Do\n\n_(нет)_\n\n## Development\n\n" + "".join(f"- {t} · [Проверка]({t}-fixture.md)\n" for t in (FIRST, SECOND))
            + "\n## Testing\n\n_(нет)_\n\n## Done\n\n_(нет)_\n", encoding="utf-8")
        cards = {task["id"]: task for column in api.api_board()["columns"]
                 for group in column["groups"] for task in group["tasks"]}
        self.assertEqual([cards[t].get("dispatch_integration") for t in (FIRST, SECOND)], ["active", "waiting"])

        runs = {run["task_id"]: run for run in api.api_dispatch_overview()["projects"][0]["runs"]}
        for shown in (runs[SECOND], api.api_task(SECOND)["dispatch"], api.api_dispatch_state(SECOND)["dispatch"]):
            self.assertEqual(shown["integration"], {"state": "waiting", "position": 1, "holder": FIRST,
                                                    "branch": "dev"})
        self.assertEqual(runs[FIRST]["integration"]["state"], "active")

        self.complete_delivery(FIRST)
        self.assertIsNone(api.api_task(FIRST)["dispatch"]["integration"])

    def test_accepted_snapshot_waits_for_the_current_delivery(self):
        self.executors(FIRST, SECOND)
        self.deliver("checked", SECOND, "Проверено")
        self.task(SECOND, "testing")
        self.finish_turn(SECOND)
        self.ticks()
        self.deliver("prepare", FIRST)
        tip = self.git("rev-parse", "dev")
        self.request_run("accept", "Проверено", task_id=SECOND)
        self.ticks()
        self.assertEqual(self.git("rev-parse", "dev"), tip)
        self.complete_delivery(FIRST)
        self.ticks()
        self.assertEqual(self.git("show", f"dev:{SECOND}.txt"), "правка")

    def test_delivery_started_before_the_queue_can_be_finished(self):
        self.executors(FIRST)
        self.deliver("prepare", FIRST)
        self.deliver("checked", FIRST, "Проверено")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE dispatch_integrations")
            test_dispatch.DispatchTest.become_old(db, 15)  # База прежней версии: очереди в ней ещё не было.
        self.deliver("integrate", FIRST)
        self.deliver("delivered", FIRST, "Доска запущена")
        self.assertEqual(self.git("show", f"dev:{FIRST}.txt"), "правка")

    def test_projects_have_separate_queues(self):
        self.executors(FIRST)
        self.deliver("prepare", FIRST)
        config.save_project_config(self.second, {"autonomy_enabled": True})
        (self.second / "TASK-007-fixture.md").write_text(
            "---\nid: TASK-007\ntitle: Другая\nstatus: todo\n---\n", encoding="utf-8")

        def run(operation, text="", source="sender"):
            return api.api_dispatch_request("TASK-007", api.DispatchIn(
                tasks_dir=str(self.second), session_id=source, operation=operation, text=text), self.request)

        run("start", "Возьми")
        self.ticks(1)
        session = run("status")["dispatch"]["session_id"]
        card = self.second / "TASK-007-fixture.md"
        card.write_text(card.read_text(encoding="utf-8").replace("status: todo", "status: development"),
                        encoding="utf-8")
        self.assertEqual(run("prepare", source=session)["workspace"]["phase"], "prepared")


del Base  # Иначе раннер ещё раз соберёт отсюда все тесты диспетчера.


if __name__ == "__main__":
    unittest.main()
