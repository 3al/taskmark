"""Возврат уже принятой задачи: новая папка, выпуск, счётчики, отзыв и прежняя папка."""

from pathlib import Path
import unittest
from unittest.mock import patch

from backend import app as api, config, dispatch, dispatch_codex
from backend.queue_ops import move_task
from backend.requirements import confirm_requirements
from tests import test_dispatch, test_dispatch_returns

Base = test_dispatch_returns.DispatchReturnTest
PERIOD = ("2000-01-01T00:00:00Z", "2100-01-01T00:00:00Z")


class DispatchReopenTest(unittest.TestCase):
    project, write_trust, task = Base.project, Base.write_trust, Base.task
    request_run, enable, git = Base.request_run, Base.enable, Base.git
    command, run_script = Base.command, Base.run_script
    queue_command, start_queue = Base.queue_command, Base.start_queue
    queue_handoff, tick_queue = Base.queue_handoff, Base.tick_queue
    run_of, card, deliver, finish_turn = Base.run_of, Base.card, Base.deliver, Base.finish_turn
    give_back, refuse, sent_to = Base.give_back, Base.refuse, Base.sent_to
    panel, section_of = Base.panel, Base.section_of

    def setUp(self):
        test_dispatch.DispatchTest.setUp(self)
        config.save_project_config(self.tasks, {
            "pipeline": ["backlog", "todo", "development", "testing", "ready_for_release", "release_notes",
                         "to_release", "done", "cancelled"],
            "actions": {"create": "backlog", "pick": "todo", "start": "development",
                        "release_draft": "release_notes", "release_lock": "to_release"},
            "requires": {"testing": [{"id": "verified", "check": "confirm", "ask": "проверку подтвердил человек"}]}})
        self.task("TASK-043")
        self.queue_board("TASK-041", "TASK-042", "TASK-043")
        self.enable()

    def queue_board(self, *task_ids):
        test_dispatch.DispatchTest.queue_board(self, *task_ids)
        with (self.tasks / "board.md").open("a", encoding="utf-8") as board:
            for section in ("Ready for Release", "Release Notes", "To Release", "Cancelled"):
                board.write(f"\n## {section}\n\n_(нет)_\n")

    def status(self, task_id="TASK-042"):
        return self.card(task_id)["meta"]["status"]

    def move(self, task_id, status):
        """Карточку перенёс человек на доске."""
        dispatch._move_card(self.tasks, task_id, status)

    def accept(self, task_id="TASK-042", *, clean=True, source="sender"):
        self.command("confirm", task_id, "Проверил", source=source)
        confirm_requirements(self.tasks, task_id, ["verified"], cfg=config.load_project_config(self.tasks))
        self.move(task_id, "ready_for_release")
        if clean:
            self.command("cleanup", task_id, source=source)
            self.worker.tick()

    def accepted(self, task_id="TASK-042", **options):
        self.deliver(task_id, integrate=True)
        cwd = Path(self.run_of(task_id)["cwd"])
        self.accept(task_id, **options)
        return cwd

    def rework(self, task_id="TASK-042"):
        """Доработка новым исполнителем до сдачи на проверку."""
        run = self.run_of(task_id)
        session, cwd = run["session_id"], Path(run["cwd"])
        with (cwd / f"{task_id}.txt").open("a", encoding="utf-8") as stream:
            stream.write("доработка\n")
        for operation, detail in [("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                  ("delivered", "Рабочая версия")]:
            self.request_run(operation, detail, source=session, task_id=task_id)
        self.run_script(task_id, "testing", "--via", "handoff-task", source=session)
        self.finish_turn(task_id)

    def hand_in(self, task_id="TASK-042", *, finish=True):
        """Сдача без правок и переноса в ветку. Перенос дороже всего остального и нужен не каждому тесту."""
        run = self.run_of(task_id)
        self.request_run("checked", "Проверено", source=run["session_id"], task_id=task_id)
        dispatch.store.change_workspace(dispatch.store.workspace(self.tasks, task_id), phase="delivered",
                                        integration_commit=self.git("rev-parse", "dev"),
                                        review_tree=self.git("rev-parse", "dev^{tree}"))
        if self.status(task_id) == "todo":
            self.move(task_id, "development")
        self.move(task_id, "testing")
        if finish:
            self.finish_turn(task_id)
            self.assertEqual(self.run_of(task_id)["state"], "ready")

    def quickly_accepted(self):
        self.request_run()
        self.worker.tick()
        self.hand_in()
        self.accept(clean=False)

    def commits(self, task_id="TASK-042"):
        text = (self.tasks / f"{task_id}-fixture.md").read_text(encoding="utf-8")
        return [line for line in text.partition("## История коммитов")[2].splitlines() if line.startswith("- `")]

    def folders(self):
        return api.api_dispatch_overview()["workspaces"]

    def test_accepted_task_starts_again_in_fresh_copy(self):
        self.request_run(task_id="TASK-042", constraints="Без push", context="Цвет синий")
        old = self.accepted()
        former = self.run_of("TASK-042")
        self.assertFalse(old.exists())
        (self.tasks.parent / "later.txt").write_text("позже", encoding="utf-8")
        self.git("add", "later.txt")
        self.git("commit", "-m", "позже")

        self.give_back("TASK-042", "Поправь отступ", "r1", source="other")
        self.assertEqual((self.status(), self.section_of("TASK-042")), ("development", "Development"))
        self.give_back("TASK-042", "Поправь отступ", "r1", source="other")
        self.worker.tick()

        run = self.run_of("TASK-042")
        self.assertEqual((run["state"], run["source_session_id"]), ("running", "other"))
        self.assertNotEqual((run["session_id"], run["cwd"]), (former["session_id"], former["cwd"]))
        self.assertTrue((Path(run["cwd"]) / "later.txt").is_file())
        self.assertTrue((Path(run["cwd"]) / "TASK-042.txt").is_file())
        [message] = self.sent_to(run["session_id"])
        for part in ("Поправь отступ", "fix-task", "Без push", "Цвет синий", "новой рабочей папке"):
            self.assertIn(part, message)

    def test_history_continues_and_acceptance_repeats(self):
        self.accepted(clean=False)
        first = self.commits()
        self.give_back("TASK-042", "Поправь отступ", "r1")
        self.worker.tick()
        self.rework()

        view = self.panel("TASK-042")
        self.assertEqual([step["label"] for step in view["stages"]],
                         ["Запуск", "Работа", "Проверка", "Принято", "Доработка", "Повторная проверка", "Принято"])
        self.assertEqual(view["stages"][3]["qualifier"], "Вернули на доработку")
        self.assertEqual(len({step["id"] for step in view["stages"]}), 7)
        self.assertEqual(len({event["id"] for event in view["events"]}), len(view["events"]))
        kinds = [event["kind"] for event in view["events"]
                 if event["kind"] in {"work_started", "ready", "accepted", "returned"}]
        self.assertEqual(kinds, ["work_started", "ready", "accepted", "returned", "work_started", "ready"])

        run = self.run_of("TASK-042")
        self.accept()
        self.assertFalse(Path(run["cwd"]).exists())
        self.assertEqual(self.folders(), [])
        self.assertEqual(self.commits()[:len(first)], first)
        self.assertEqual(len(self.commits()), len(first) + 1)
        self.assertEqual(api.api_dispatch_statistics(*PERIOD)["accepted"], 1)

    def test_task_can_be_reopened_again(self):
        self.quickly_accepted()
        self.give_back("TASK-042", "Поправь отступ", "r1")
        self.worker.tick()
        self.hand_in()
        self.accept(clean=False)
        self.give_back("TASK-042", "Ещё раз", "r3")
        self.worker.tick()
        self.assertEqual([step["label"] for step in self.panel("TASK-042")["stages"]],
                         ["Запуск", "Работа", "Проверка", "Принято", "Доработка", "Повторная проверка", "Принято",
                          "Доработка", "Повторная проверка", "Принято"])

    def test_release_stages_allow_return_and_approved_one_needs_consent(self):
        self.accepted()
        path = self.tasks / "TASK-042-fixture.md"
        for index, stage in enumerate(("ready_for_release", "release_notes", "to_release")):
            self.move("TASK-042", stage)
            text = path.read_text(encoding="utf-8").replace("## Комментарии",
                                                            "## Изменение для пользователя\n\nОтступ ровный\n\n## Комментарии", 1)
            path.write_text(text, encoding="utf-8")
            options = []
            if stage == "to_release":
                before = path.read_text(encoding="utf-8")
                self.assertIn("собран", self.refuse("return", "Поправь", request_id=f"r{index}"))
                self.assertEqual((path.read_text(encoding="utf-8"), self.section_of("TASK-042")),
                                 (before, "To Release"))
                options = ["--from-release"]
            self.give_back("TASK-042", "Поправь", f"r{index}", *options)
            self.assertEqual(self.status(), "development")
            self.assertIn("Отступ ровный", path.read_text(encoding="utf-8"))
            self.command("withdraw", "TASK-042", "--request-id", f"w{index}")
            self.assertEqual(self.status(), stage)

    def test_released_and_cancelled_tasks_stay_closed(self):
        self.accepted()
        for stage, reason in (("done", "выпущена"), ("cancelled", "отменена")):
            move_task(self.tasks, config.load_project_config(self.tasks), "TASK-042",
                      {"done": "Done", "cancelled": "Cancelled"}[stage], 0, reason="не нужна")
            before = (self.tasks / "TASK-042-fixture.md").read_text(encoding="utf-8")
            detail = self.refuse("return", "Поправь", request_id=stage)
            self.assertIn(reason, detail)
            self.assertIn("новую задачу", detail)
            self.assertEqual((self.tasks / "TASK-042-fixture.md").read_text(encoding="utf-8"), before)

    def test_done_without_release_stages_can_be_returned(self):
        config.save_project_config(self.tasks, {
            "pipeline": ["backlog", "todo", "development", "testing", "done"],
            "actions": {"create": "backlog", "pick": "todo", "start": "development"}})
        self.deliver("TASK-042", integrate=True)
        self.command("confirm", "TASK-042", "Проверил")
        self.move("TASK-042", "done")
        self.command("cleanup", "TASK-042")
        self.worker.tick()
        self.give_back("TASK-042", "Поправь отступ", "r1")
        self.worker.tick()
        self.assertEqual((self.status(), self.run_of("TASK-042")["state"]), ("development", "running"))

    def test_busy_project_holds_return_and_withdrawal_restores_acceptance(self):
        old = self.accepted()
        confirmed = self.card("TASK-042")["meta"].get("confirmed")
        self.assertIn("verified", str(confirmed))
        self.request_run(task_id="TASK-041")
        self.worker.tick()
        self.give_back("TASK-042", "Поправь отступ", "r1")
        self.give_back("TASK-042", "И цвет", "r2")
        self.tick_queue()
        self.assertNotIn("verified", str(self.card("TASK-042")["meta"].get("confirmed")))
        view = self.panel("TASK-042")
        self.assertEqual(view["display_state"], "returning")
        self.assertIn("TASK-041", view["detail"])
        self.assertEqual(api.api_dispatch_statistics(*PERIOD)["accepted"], 0)

        self.command("withdraw", "TASK-042", "--request-id", "w1")
        self.assertEqual((self.status(), self.section_of("TASK-042")), ("ready_for_release", "Ready for Release"))
        self.assertEqual(self.card("TASK-042")["meta"].get("confirmed"), confirmed)
        status = self.request_run("status")["workspace"]
        self.assertEqual((status["cwd"], status["phase"]), (str(old), "integrated"))
        self.assertEqual(api.api_dispatch_statistics(*PERIOD)["accepted"], 1)
        self.assertNotIn("TASK-042", [run["task_id"] for project in api.api_dispatch_overview()["projects"]
                                      for run in project["runs"]])
        # После отзыва задачу можно вернуть снова.
        self.give_back("TASK-042", "Всё же поправь", "r3")
        self.finish_other("TASK-041")
        self.tick_queue()
        run = self.run_of("TASK-042")
        self.assertEqual(run["state"], "running")
        self.assertIn("Всё же поправь", self.sent_to(run["session_id"])[0])

    def finish_other(self, task_id):
        self.request_run("checked", "Проверено", source=self.run_of(task_id)["session_id"], task_id=task_id)
        self.task(task_id, "testing")
        self.finish_turn(task_id)

    def test_leftover_folder_is_kept_and_work_does_not_wait(self):
        self.deliver("TASK-042", integrate=True)
        old = Path(self.run_of("TASK-042")["cwd"])
        ignores = (old / ".gitignore").read_bytes()
        (old / ".gitignore").write_text("*.local\n", encoding="utf-8")
        (old / "заметки.local").write_text("моё", encoding="utf-8")
        self.accept()
        self.assertTrue(old.exists())
        self.give_back("TASK-042", "Поправь отступ", "r1")
        self.tick_queue()
        run = self.run_of("TASK-042")
        self.assertEqual(run["state"], "running")
        self.assertNotEqual(run["cwd"], str(old))
        self.assertEqual((old / "заметки.local").read_text(encoding="utf-8"), "моё")
        [folder] = self.folders()
        self.assertEqual(folder["cwd"], str(old))
        self.assertTrue(folder["detail"])
        self.assertTrue(folder["accepted_at"])
        self.assertEqual(self.panel("TASK-042")["display_state"], "running")

        # Файл убрали: повторная просьба об уборке заканчивает её, доработка идёт дальше.
        (old / "заметки.local").unlink()
        (old / ".gitignore").write_bytes(ignores)
        self.command("cleanup", "TASK-042")
        self.tick_queue()
        self.assertEqual(self.folders(), [])
        self.assertFalse(old.exists())
        self.assertEqual(self.run_of("TASK-042")["state"], "running")

    def test_cleanup_in_progress_continues_beside_new_work(self):
        old = self.accepted(clean=False)
        self.give_back("TASK-042", "Поправь отступ", "r1")
        with patch.object(dispatch.dispatch_git, "cleanup",
                          side_effect=dispatch.dispatch_git.CleanupPending(dispatch.dispatch_git.CLEANUP_BUSY_DETAIL)):
            self.tick_queue()
        self.assertEqual([folder["cwd"] for folder in self.folders()], [str(old)])
        self.assertEqual(self.run_of("TASK-042")["state"], "running")
        self.tick_queue()
        self.assertFalse(old.exists())
        self.assertEqual(self.folders(), [])
        self.assertTrue(Path(self.run_of("TASK-042")["cwd"]).is_dir())

    def pass_view(self):
        [project] = api.api_dispatch_overview()["projects"]
        return next((item for item in (project["queue"], *project["finished"]) if item["composition"]), None)

    def handed_in_pass(self, *task_ids):
        """Проход, все задачи которого взяты и сданы на проверку."""
        self.start_queue(allowed_task_ids=list(task_ids))
        for task_id in task_ids:
            self.tick_queue()
            self.hand_in(task_id)
        self.tick_queue()

    def test_pass_counter_follows_return_of_accepted_task(self):
        self.handed_in_pass("TASK-041", "TASK-042")
        self.accept("TASK-041", clean=False)
        before = self.pass_view()["composition"]
        self.assertEqual((before["counts"]["accepted"], before["started"]), (1, 2))

        self.give_back("TASK-041", "Поправь отступ", "r1")
        self.tick_queue()
        composition = self.pass_view()["composition"]
        self.assertEqual((composition["counts"]["accepted"], composition["started"]), (0, 2))
        member = next(item for item in composition["members"] if item["id"] == "TASK-041")
        self.assertEqual((member["state"], member["run_id"]), ("open", self.run_of("TASK-041")["run_id"]))

        # Приёмка соседней задачи не возвращает прежнюю приёмку этой.
        self.accept("TASK-042", clean=False)
        self.assertEqual(self.pass_view()["composition"]["counts"]["accepted"], 1)

    def test_pass_waits_for_new_acceptance_of_returned_task(self):
        self.handed_in_pass("TASK-041")
        self.accept("TASK-041", clean=False)
        self.give_back("TASK-041", "Поправь отступ", "r1")
        self.tick_queue()
        # Проход не объявляет, что приняты все задачи, пока возвращённую не примут снова.
        self.assertEqual(self.pass_view()["composition"]["counts"]["accepted"], 0)
        self.assertFalse(self.finished_events())
        self.hand_in("TASK-041")
        self.tick_queue()
        self.assertIsNotNone(self.pass_view())
        self.assertFalse(self.finished_events())
        self.accept("TASK-041", clean=False)
        self.tick_queue()
        self.assertEqual(len(self.finished_events()), 1)

    def test_return_does_not_bring_finished_pass_back(self):
        self.handed_in_pass("TASK-042")
        self.accept("TASK-042", clean=False)
        self.tick_queue()
        self.assertEqual(len(self.finished_events()), 1)
        self.assertIsNone(self.pass_view())
        self.give_back("TASK-042", "Поправь цвет", "r2")
        self.tick_queue()
        self.assertIsNone(self.pass_view())
        self.assertEqual(self.panel("TASK-042")["display_state"], "running")
        self.assertEqual(len(self.finished_events()), 1)

    def finished_events(self):
        return [event for event in self.command("inbox")["events"] if event["kind"] == "queue_finished"]

    def test_failed_start_keeps_link_to_accepted_work(self):
        self.accepted()
        self.give_back("TASK-042", "Поправь отступ", "r1")
        with patch.object(self.codex, "start_thread", side_effect=dispatch_codex.Unavailable):
            self.worker.tick()
        self.assertEqual(self.run_of("TASK-042")["state"], "failed")
        self.give_back("TASK-042", "", "r2")
        self.command("withdraw", "TASK-042", "--request-id", "w1")
        self.assertEqual((self.status(), self.request_run("status")["workspace"]["phase"]),
                         ("ready_for_release", "integrated"))
        self.worker.tick()
        self.assertEqual(self.folders(), [])
        self.assertEqual([path.name for path in (self.tasks.parent / ".taskmark-worktrees").iterdir()], [])

    def test_usual_return_after_reopening_can_be_withdrawn(self):
        self.quickly_accepted()
        self.give_back("TASK-042", "Поправь отступ", "r1")
        self.worker.tick()
        self.hand_in()
        cwd = self.run_of("TASK-042")["cwd"]
        self.give_back("TASK-042", "Ещё цвет", "r2")
        self.command("withdraw", "TASK-042", "--request-id", "w2")
        self.assertEqual((self.status(), self.run_of("TASK-042")["state"]), ("testing", "ready"))
        self.assertEqual(self.request_run("status")["workspace"]["cwd"], cwd)
        self.assertTrue(Path(cwd).is_dir())
        self.accept()
        self.assertFalse(Path(cwd).exists())

    def test_unfinished_turn_and_unaccepted_work_are_refused(self):
        self.request_run(task_id="TASK-042")
        self.worker.tick()
        self.hand_in(finish=False)
        self.command("confirm", "TASK-042", "Проверил")
        self.assertIn("не закончен", self.refuse("return", "Поправь", request_id="r1"))
        self.assertEqual(self.status(), "testing")
        self.finish_turn("TASK-042")
        self.give_back("TASK-042", "Поправь отступ", "r2")
        self.worker.tick()
        self.hand_in()
        # Карточку сдвинули файлом, хотя работу ещё не приняли.
        self.move("TASK-042", "ready_for_release")
        self.assertIn("не приняты", self.refuse("return", "Поправь", request_id="r3"))

    def test_accepted_task_without_assignment_is_returned(self):
        self.task("TASK-042", "testing")
        self.move("TASK-042", "ready_for_release")
        self.give_back("TASK-042", "Поправь отступ", "r1")
        self.worker.tick()
        run = self.run_of("TASK-042")
        self.assertEqual((self.status(), run["state"]), ("development", "running"))

    def test_new_assignment_of_accepted_task_names_the_way_back(self):
        self.accepted()
        self.move("TASK-042", "todo")
        detail = self.refuse("start")
        self.assertIn("принята", detail)
        self.assertIn("dispatch return TASK-042", detail)


del Base  # Иначе загрузчик соберёт чужой класс второй раз.


if __name__ == "__main__":
    unittest.main()
