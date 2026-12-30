"""Полный прогон в фоне после сдачи: одна проверка на несколько сдач, уступка, событие ведущему.

Каждая проверка запускает настоящий `tools/background_tests.py` или
`tools/run_tests.py` на маленьком проекте во временной папке.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from backend import dispatch

TOOLS = Path(__file__).resolve().parents[2] / "tools"
GOOD = "import unittest\nclass Good(unittest.TestCase):\n    def test_good(self): pass\n"
BAD = "import unittest\nclass Bad(unittest.TestCase):\n    def test_bad(self): self.fail('сломано')\n"


class BackgroundCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "проект"
        self.shared = self.root / ".git/taskmark-tests"
        self.env = {**os.environ, "PYTHONIOENCODING": "utf-8", "HOME": str(self.home), "USERPROFILE": str(self.home)}
        shutil.copytree(TOOLS, self.root / "tools", ignore=shutil.ignore_patterns("__pycache__"))
        (self.root / "taskboard/tests").mkdir(parents=True)
        (self.root / "taskboard/tests/__init__.py").touch()
        self.git("init", "--initial-branch=dev", "--template=")
        self.deliver("TASK-001", "good", GOOD)

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=self.root,
                              check=True, capture_output=True, encoding="utf-8").stdout.strip()

    def deliver(self, task: str, name: str, text: str) -> str:
        """Внести в ветку проекта готовую задачу."""
        (self.root / f"taskboard/tests/test_{name}.py").write_text(textwrap.dedent(text), encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", f"{task}: правки к проверке")
        return self.git("rev-parse", "HEAD")

    def command(self, *args: str) -> list[str]:
        return [sys.executable, str(self.root / "tools/background_tests.py"), *args]

    def call(self, *args: str, code: int = 0) -> str:
        done = subprocess.run(self.command(*args), env=self.env, capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout

    def state(self) -> dict:
        try:
            return json.loads((self.shared / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def until(self, ready, what: str) -> None:
        deadline = time.monotonic() + 40
        while not ready():
            if time.monotonic() > deadline:
                self.fail(f"Не дождались: {what}. Состояние: {self.state()}")
            time.sleep(0.1)


class DeliveryTest(BackgroundCase):
    def test_deliveries_in_a_row_are_checked_by_one_run(self) -> None:
        self.assertIn("поставлен в фон", self.call("--quiet", "3"))
        self.assertIn("ещё впереди", self.call("--status", code=1), "команда не ждёт прогона")
        self.call("--quiet", "3")
        tip = self.deliver("TASK-002", "more", GOOD.replace("Good", "More"))
        self.until(lambda: self.state().get("passed") == tip, "прогон обеих сдач")
        self.until(lambda: "прошёл" in subprocess.run(self.command("--status"), env=self.env, capture_output=True,
                                                    encoding="utf-8").stdout, "итог")
        self.assertEqual((self.shared / "watcher.log").read_text(encoding="utf-8").count("прогон "), 1)
        self.assertIn("тестов 2,", (self.shared / "last.log").read_text(encoding="utf-8"))
        # Связи тестов с кодом пишет Python 3.12 и новее
        self.assertEqual((self.shared / "map.json.gz").is_file(), hasattr(sys, "monitoring"), "карта для следующих задач")
        self.assertEqual(self.git("worktree", "list").count("\n"), 0, "рабочих копий в проекте не прибавилось")
        self.assertIn("прошёл на текущем коде", self.call())

    def test_lead_learns_which_tasks_came_since_the_last_success(self) -> None:
        self.call("--watch", "--quiet", "0.1")
        store, tasks = dispatch.Store(self.home / ".taskboard/dispatch.sqlite3"), self.root / "tasks"
        for number, (task, lead) in enumerate((("TASK-001", "прежний"), ("TASK-002", "ведущий"), ("TASK-003", "ведущий"))):
            store.enqueue(tasks, task, lead, "Возьми", "", "", {"cwd": str(self.home / str(number))}, lead_harness="claude")
            with store.connection() as db:
                db.execute("UPDATE dispatch_runs SET state = 'ready'")
        self.deliver("TASK-002", "bad", BAD)
        self.deliver("TASK-003", "more", GOOD.replace("Good", "More"))
        self.assertIn("провален", self.call("--watch", "--quiet", "0.1"))

        self.assertEqual(store.read_inbox(tasks, "прежний"), [])
        events = store.read_inbox(tasks, "ведущий")
        self.assertEqual(len(events), 1, "одно событие на чат")
        self.assertEqual(events[0]["task_id"], "TASK-003")
        self.assertIn("упало тестов: 1 (test_bad)", events[0]["text"])
        self.assertIn("TASK-002, TASK-003", events[0]["text"])
        self.assertNotIn("TASK-001", events[0]["text"])
        self.assertIn("test_bad", dispatch.lead_payload(events[0])["text"])
        self.assertIn("провален", self.call("--status", code=1))

    def test_lead_learns_that_unaccepted_work_passed(self) -> None:
        self.call("--watch", "--quiet", "0.1")
        store, tasks = dispatch.Store(self.home / ".taskboard/dispatch.sqlite3"), self.root / "tasks"
        # Состояние поручения, этап рабочей папки, есть ли приёмка
        cases = {"TASK-002": ("ведущий", "ready", "delivered", False), "TASK-003": ("ведущий", "ready", "delivered", False),
                 "TASK-004": ("ведущий", "running", "published", False), "TASK-005": ("ведущий", "ready", "confirmed", True),
                 "TASK-006": ("ведущий", "returning", "delivered", False), "TASK-007": ("другой", "ready", "delivered", False),
                 "TASK-008": ("третий", "ready", "integrated", True), "TASK-009": ("третий", "running", "working", False)}
        for task, (lead, state, phase, accepted) in cases.items():
            cwd = str(self.home / task)
            run = store.enqueue(tasks, task, lead, "Возьми", "", "", {"cwd": cwd},
                                lead_harness="codex" if lead == "другой" else "claude")
            with store.connection() as db:
                db.execute("UPDATE dispatch_runs SET state = 'ready', checks = 'Прошли' WHERE id = ?", (run["id"],))
                db.execute("""
                    INSERT OR REPLACE INTO dispatch_workspaces (tasks_dir, task_id, cwd, branch, base, target, phase)
                    VALUES (?, ?, ?, 'b', 'c', 'dev', ?)""", (str(tasks), task, cwd, phase))
                if accepted:
                    store._fact(db, run["id"], "accepted", "Принято", "accepted")
            tip = self.deliver(task, task[-3:], GOOD.replace("Good", f"Good{task[-3:]}"))
        with store.connection() as db:  # Идущее поручение занимает проект, поэтому состояния ставим после выдачи.
            db.executemany("UPDATE dispatch_runs SET state = ? WHERE task_id = ?",
                           [(state, task) for task, (_, state, _, _) in cases.items()])
        self.call("--watch", "--quiet", "0.1")

        self.assertEqual(self.state()["passed"], tip)
        event, = store.read_inbox(tasks, "ведущий")
        self.assertEqual((event["kind"], event["text"]), ("full_run_passed", (
            f"Полный прогон тестов на dev ({tip[:7]}) прошёл. Сданы и ждут приёмки: TASK-002, TASK-003. "
            "Внесена, но ещё не сдана: TASK-004.")))
        payload = dispatch.lead_payload(event)
        self.assertIn("не заменяет приёмку", payload["instruction"])
        event, = store.read_inbox(tasks, "другой")
        self.assertTrue(event["text"].endswith("Сдана и ждёт приёмки: TASK-007."), event["text"])
        self.assertEqual(store.read_inbox(tasks, "третий"), [], "непринятых сдач нет")

    def test_slow_test_is_named_in_status_and_does_not_hide_the_result(self) -> None:
        script = self.root / "tools/run_tests.py"
        script.write_text(script.read_text(encoding="utf-8").replace("SLOW = 15.0", "SLOW = 0.4"), encoding="utf-8")
        store, tasks = dispatch.Store(self.home / ".taskboard/dispatch.sqlite3"), self.root / "tasks"
        store.enqueue(tasks, "TASK-002", "ведущий", "Возьми", "", "", {"cwd": str(self.home)}, lead_harness="claude")
        with store.connection() as db:
            db.execute("UPDATE dispatch_runs SET state = 'ready', checks = 'Прошли'")
            db.execute("""
                INSERT OR REPLACE INTO dispatch_workspaces (tasks_dir, task_id, cwd, branch, base, target, phase)
                VALUES (?, 'TASK-002', ?, 'b', 'c', 'dev', 'delivered')""", (str(tasks), str(self.home)))
        tip = self.deliver("TASK-002", "slow", """
            import time, unittest
            class Slow(unittest.TestCase):
                def test_slow(self): time.sleep(0.6)
            """)
        self.call("--watch", "--quiet", "0.1")
        self.assertEqual(self.state()["passed"], tip)
        self.assertEqual([event["kind"] for event in store.read_inbox(tasks, "ведущий")], ["full_run_passed"])
        self.assertRegex(self.call("--status"), r"прошёл на текущем коде.* Дольше 15 с: .*test_slow")

        self.deliver("TASK-003", "bad", BAD)
        self.assertIn("провален: упало тестов: 1 (test_bad). Внесены", self.call("--watch", "--quiet", "0.1"))
        self.assertRegex(self.call("--status", code=1), r"провален: упало тестов: 1 \(test_bad\)\. Дольше 15 с: .*test_slow")


class YieldTest(BackgroundCase):
    def background(self, *args: str) -> subprocess.Popen:
        self.shared.joinpath("runs").mkdir(parents=True, exist_ok=True)
        log = open(self.home / "out.log", "w", encoding="utf-8")
        self.addCleanup(log.close)
        process = subprocess.Popen(
            [sys.executable, str(self.root / "tools/run_tests.py"), "--background", "--shared", str(self.shared),
             "--jobs", "2", *args], env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def output(self) -> str:
        return (self.home / "out.log").read_text(encoding="utf-8")

    def test_background_run_waits_for_ordinary_tests_and_continues(self) -> None:
        marks = self.home / "marks"
        marks.mkdir()
        self.deliver("TASK-002", "many", f"""
            import time, unittest
            from pathlib import Path

            class Many(unittest.TestCase):
                def setUp(self):
                    with open(Path({str(marks)!r}) / self._testMethodName, "a") as file:
                        file.write("x")
                    time.sleep(0.4)
            """ + "".join(f"\n                def test_{number:02}(self): pass" for number in range(16)))
        process = self.background()
        self.until(lambda: len(list(marks.iterdir())) >= 2, "начало фонового прогона")
        # Обычный прогон в этой же папке: держит отметку, пока идёт его тест
        (self.root / "taskboard/tests/test_long.py").write_text(textwrap.dedent(f"""
            import time, unittest
            from pathlib import Path
            class Long(unittest.TestCase):
                def test_long(self):
                    time.sleep(1.5)
                    first = len(list(Path({str(marks)!r}).iterdir()))
                    time.sleep(1.5)
                    self.assertEqual(len(list(Path({str(marks)!r}).iterdir())), first, "фон не уступил")
                    self.assertLess(first, 16, "проверять уже нечего")
            """), encoding="utf-8")
        done = subprocess.run([sys.executable, str(self.root / "tools/run_tests.py"), "test_long"], env=self.env,
                              capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(process.wait(40), 0, self.output())
        self.assertIn("Пауза: идёт обычный прогон", self.output())
        self.assertIn("Продолжаю.", self.output())
        self.assertEqual({path.read_text() for path in marks.iterdir()}, {"x"}, "каждый тест выполнен один раз")
        self.assertEqual(len(list(marks.iterdir())), 16)

    def test_budget_only_warns_and_unstable_test_is_repeated(self) -> None:
        self.deliver("TASK-002", "unstable", f"""
            import unittest
            from pathlib import Path
            class Unstable(unittest.TestCase):
                def test_once(self):
                    mark = Path({str(self.home / 'once')!r})
                    if not mark.exists():
                        mark.touch()
                        self.fail("первый раз")
            """)
        self.assertEqual(self.background("--budget", "0.1").wait(40), 0, self.output())
        self.assertIn("Предупреждение: полный набор занял", self.output())
        self.assertIn("НЕСТАБИЛЬНЫЕ, упали и прошли при повторе: 1", self.output())
        self.deliver("TASK-003", "slow", "import time, unittest\nclass Slow(unittest.TestCase):\n"
                                         "    def test_slow(self): time.sleep(0.6)\n")
        self.assertEqual(self.background("--slow", "0.4").wait(40), 0, "долгий тест фоновый прогон не проваливает")
        self.assertRegex(self.output(), r"Предупреждение, долгие тесты: \d+, порог 0\.4 с\n(.*\n)*?.*Slow\.test_slow")
        self.assertIn("ПРОГОН УСПЕШЕН", self.output())
        self.deliver("TASK-004", "bad", BAD)
        self.assertEqual(self.background("--slow", "0.4").wait(40), 1, "упавший тест проваливает прогон и рядом с долгим")
        causes = self.output().partition("Причины провала:")[2]
        self.assertIn("test_bad", causes)
        self.assertNotIn("test_slow", causes)


if __name__ == "__main__":
    unittest.main()
