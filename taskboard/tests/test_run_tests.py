"""Запускатель полного прогона: деление на части, сторож времени, бюджет.

Каждая проверка запускает `tools/run_tests.py` на маленьком временном наборе,
как это делает человек, и смотрит на код возврата и вывод.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

TESTS = Path(__file__).resolve().parent
SCRIPT = TESTS.parents[1] / "tools/run_tests.py"


class RunTestsTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name)
        (self.top / "tests").mkdir()
        (self.top / "tests/__init__.py").touch()
        shutil.copy(TESTS / "slow.py", self.top / "tests")

    def module(self, name: str, body: str) -> None:
        text = "import time, unittest\nfrom tests.slow import slow\n" + textwrap.dedent(body)
        (self.top / f"tests/test_{name}.py").write_text(text, encoding="utf-8")

    def run_tests(self, *args: str, code: int) -> str:
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "--top", str(self.top), "--jobs", "2", *args],
            capture_output=True, encoding="utf-8", timeout=100, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout

    def ending(self, output: str) -> str:
        """Последние строки: их видно, даже если вывод обрезан."""
        return "\n".join(output.rstrip().splitlines()[-6:])

    def test_all_parts_run_and_failures_are_shown(self) -> None:
        self.module("good", """
            class Good(unittest.TestCase):
                def test_pass(self): pass
                @unittest.skip("нет программы")
                def test_skip(self): pass
            """)
        self.assertIn("ПРОГОН УСПЕШЕН: тестов 2, упало 0, пропущено 1", self.run_tests(code=0))

        self.module("bad", """
            class Bad(unittest.TestCase):
                def test_sub(self):
                    for number in range(3):
                        with self.subTest(number=number):
                            self.assertNotEqual(number, 1, "единица не подходит")
            class Setup(unittest.TestCase):
                @classmethod
                def setUpClass(cls): raise RuntimeError("класс не подготовлен")
                def test_never(self): pass
            """)
        self.module("broken", "import missing_module_name")
        output = self.run_tests(code=1)
        for text in ("tests.test_bad.Bad.test_sub", "единица не подходит", "класс не подготовлен",
                     "missing_module_name", "УПАЛ", "ПРОГОН ПРОВАЛЕН"):
            self.assertIn(text, output)
        for text in ("упал", "test_sub", "missing_module_name"):
            self.assertIn(text, self.ending(output))
        self.assertIn("тестов 1,", self.run_tests("test_good.Good.test_pass", code=0))

    def test_slow_test_fails_the_run_unless_the_reason_is_written(self) -> None:
        self.module("time", """
            class Time(unittest.TestCase):
                def setUp(self): time.sleep(0.6)
                def test_long(self): pass
            class Marked(unittest.TestCase):
                @slow("ждёт настоящий таймер")
                def test_reason(self): time.sleep(0.6)
            """)
        output = self.run_tests("--slow", "0.4", "--slowest", "5", code=1)
        self.assertIn("ДОЛГИЕ ТЕСТЫ: 1, порог 0.4 с", output)
        self.assertIn('@slow("почему он дорог")', output)
        self.assertIn("[ждёт настоящий таймер]", output)
        self.assertRegex(self.ending(self.run_tests("test_long", "--slow", "0.4", code=1)),
                         r"дольше 0\.4 с.*test_long")
        self.run_tests("Marked", "--slow", "0.4", code=0)

        self.module("time", """
            class Marked(unittest.TestCase):
                @slow(" ")
                def test_reason(self): pass
            """)
        self.assertIn("у метки slow нет причины", self.run_tests(code=1))

    def test_load_of_the_machine_does_not_make_a_test_slow(self) -> None:
        """Долгим тест считается, только если остался долгим при повторе в одиночку."""
        self.module("load", """
            from pathlib import Path
            class Load(unittest.TestCase):
                def test_once(self):
                    mark = Path(__file__).with_name("mark")
                    if not mark.exists():
                        mark.touch()
                        time.sleep(0.8)
            """)
        output = self.run_tests("--slow", "0.5", code=0)
        self.assertIn("Перемеряю в одиночку: 1", output)

    def test_hung_and_crashed_tests_do_not_stop_the_others(self) -> None:
        self.module("hang", """
            import os
            class Hang(unittest.TestCase):
                def test_a_hang(self): self.wait_forever()
                def test_b_crash(self): os._exit(3)
                def test_c_after(self): print("дальше")
                def wait_forever(self): time.sleep(600)
            """)
        self.module("other", """
            class Other(unittest.TestCase):
                def test_other(self): pass
            """)
        output = self.run_tests("--hang", "2", code=1)
        self.assertIn("Тест завис и оборван через 2 с", output)
        self.assertIn("in wait_forever", output)
        self.assertIn("Процесс с тестом неожиданно завершился", output)
        self.assertIn("тестов 2, упало 2", output)
        self.assertRegex(self.ending(output), r"test_a_hang.*завис")

    def test_budget_covers_the_whole_run(self) -> None:
        self.module("sum", """
            class Sum(unittest.TestCase):
                def test_one(self): time.sleep(0.3)
                def test_two(self): time.sleep(0.3)
            """)
        output = self.run_tests("--slow", "5", "--budget", "0.5", code=1)
        self.assertIn("БЮДЖЕТ ПРЕВЫШЕН", output)
        self.assertRegex(self.ending(output), r"бюджет 0\.5 с.*\n.*test_(one|two)")
        self.assertIn("долгих 0", output)
        self.assertNotIn("БЮДЖЕТ", self.run_tests("test_sum", "--budget", "0.5", code=0))

    def test_dispatcher_tests_run_only_when_the_change_concerns_it(self) -> None:
        repo, self.top = self.top, self.top / "taskboard"
        self.top.mkdir()
        (repo / "tests").rename(self.top / "tests")
        for name in ("dispatch", "other"):
            self.module(name, """
                class Some(unittest.TestCase):
                    def test_it(self): pass
                """)
        backend = self.top / "backend"
        backend.mkdir()
        api = "def api_board():\n    return 1\n" + "\n" * 9 + "def api_dispatch():\n    return 1\n"
        (backend / "app.py").write_text(api, encoding="utf-8")

        def git(*args: str) -> None:
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                           cwd=repo, check=True, capture_output=True)

        git("init", "--initial-branch=dev")
        git("add", ".")
        git("commit", "-m", "Основа")
        git("switch", "-c", "task")
        skipped = "Не запускались тесты диспетчера: 1. Изменённые файлы его не касаются"

        (backend / "app.py").write_text(api.replace("1", "2", 1), encoding="utf-8")
        output = self.run_tests(code=0)
        self.assertIn(skipped, output)
        self.assertIn("тестов 1,", output)
        self.assertIn("Полный набор: ключ --all", self.run_tests("--all", code=0))
        self.assertIn("тестов 1,", self.run_tests("test_dispatch", code=0))

        (backend / "app.py").write_text(api.replace("return 1\n", "return 2\n"), encoding="utf-8")
        git("commit", "-am", "Правка задачи")
        self.assertIn("изменения в taskboard/backend/app.py касаются диспетчера", self.run_tests(code=0))
        git("switch", "dev")
        self.assertIn(skipped, self.run_tests(code=0))
        (backend / "dispatch_git.py").touch()
        output = self.run_tests(code=0)
        self.assertIn("изменён taskboard/backend/dispatch_git.py", output)
        self.assertIn("тестов 2,", output)

    def test_process_that_dies_at_start_is_reported_at_once(self) -> None:
        self.module("start", """
            import os
            class Start(unittest.TestCase):
                @classmethod
                def setUpClass(cls): os._exit(3)
                def test_it(self): pass
            """)
        self.assertIn("неожиданно завершился", self.run_tests("--hang", "60", code=1))

    def test_test_collected_twice_fails_the_run(self) -> None:
        self.module("first", """
            class First(unittest.TestCase):
                def test_it(self): pass
            """)
        self.module("second", "from tests.test_first import First")
        output = self.run_tests(code=1)
        self.assertIn("СОБРАНЫ ДВАЖДЫ: 1", output)
        self.assertNotIn("Тестов: ", output, "прогон остановлен до запуска тестов")
        self.assertIn("test_first.First.test_it", self.ending(output))


if __name__ == "__main__":
    unittest.main()
