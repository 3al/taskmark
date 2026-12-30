"""Проект, открытый через ссылку на папку, работает так же, как по настоящему пути."""

from __future__ import annotations

import json
from pathlib import Path
import queue
import tempfile
import time
import unittest

from watchdog.events import FileModifiedEvent

from backend import app as api, dispatch, dispatch_git, registry
from backend.watcher import TasksWatcher, _Handler
from tests import test_dispatch
from tests.test_project_from_cwd import load_launcher


class LinkedProjectTest(unittest.TestCase):
    project = test_dispatch.DispatchTest.project
    write_trust = test_dispatch.DispatchTest.write_trust
    task = test_dispatch.DispatchTest.task
    enable = test_dispatch.DispatchTest.enable
    request_run = test_dispatch.DispatchTest.request_run

    def setUp(self) -> None:
        test_dispatch.DispatchTest.setUp(self)
        link = self.home / "ссылка"
        dispatch_git._link_tasks(link, self.tasks.parent)
        self.addCleanup(dispatch_git._unlink_tasks, link)
        self.real, self.tasks = self.tasks, link / "tasks"

    def test_board_keeps_one_project(self) -> None:
        self.assertEqual(load_launcher().resolve_tasks_dir(None, self.tasks.parent), (self.real, ""))
        self.assertEqual(registry.register_project(self.tasks)["name"], "проект")
        self.assertEqual(len(registry.list_projects()["projects"]), 2)

    def test_moved_project_with_link_in_the_old_place_stays_available(self) -> None:
        """Папку перенесли, на прежнем месте оставили ссылку: в реестре записан путь по ней."""
        saved = json.loads(registry.PROJECTS_FILE.read_text("utf-8"))
        saved["projects"][0]["tasks_dir"] = str(self.tasks)
        registry.PROJECTS_FILE.write_text(json.dumps(saved), encoding="utf-8")
        self.assertEqual(registry.register_project(self.real)["name"], "проект", "проект задвоился")
        self.enable()
        self.assertTrue(api.api_autonomy_check(api.ConfigIn(updates={}))["ready"])
        self.request_run()
        self.worker.tick()
        run = api.api_task("TASK-042")["dispatch"]
        self.assertEqual(run["state"], "running", run["detail"])

    def test_assignment_is_given_and_found(self) -> None:
        self.enable()
        self.request_run()
        self.worker.tick()
        run = self.request_run("status")["dispatch"]
        self.assertEqual(run["state"], "running", run["detail"])
        self.assertEqual(dispatch.store.find(self.real, "TASK-042")["id"], run["run_id"])
        self.assertTrue(Path(run["cwd"]).is_relative_to(self.real.parent))


class LinkedFolderEventsTest(unittest.TestCase):
    """Система называет в событии настоящий путь, а наблюдают папку по ссылке."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.real, self.link = root / "real", root / "link"
        self.skill = self.real / ".claude/skills/start-task/SKILL.md"
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text("исходный", encoding="utf-8")
        (self.real / "tasks").mkdir()
        dispatch_git._link_tasks(self.link, self.real)
        self.addCleanup(dispatch_git._unlink_tasks, self.link)

    def test_skill_in_hidden_folder_is_not_taken_for_service_file(self) -> None:
        seen = []
        handler = _Handler(lambda: seen.append(1), None, str(self.link / ".claude/skills"))
        handler.on_any_event(FileModifiedEvent(str(self.skill)))
        self.assertEqual(len(seen), 1, "правка скилла пропала")
        handler.on_any_event(FileModifiedEvent(str(self.skill.parent / ".cache/x")))
        self.assertEqual(len(seen), 1, "служебная папка внутри наблюдаемой по-прежнему пропускается")

    def test_edit_reaches_the_board(self) -> None:
        watcher = TasksWatcher(debounce_sec=0.05, monitor_sec=0.2)
        events = watcher.subscribe()
        watcher.watch(self.link / "tasks")
        self.addCleanup(watcher.shutdown)
        time.sleep(0.2)
        self.skill.write_text("новый", encoding="utf-8")
        try:
            self.assertEqual(events.get(timeout=5), "changed")
        except queue.Empty:
            self.fail("правка скилла не дошла до доски")


if __name__ == "__main__":
    unittest.main()
