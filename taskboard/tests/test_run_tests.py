"""Запускатель полного прогона: деление на части, сторож времени, бюджет.

Каждая проверка запускает `tools/run_tests.py` на маленьком временном наборе,
как это делает человек, и смотрит на код возврата и вывод.
"""

from __future__ import annotations

from functools import lru_cache
import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
SCRIPT = TESTS.parents[1] / "tools/run_tests.py"
_folder = tempfile.TemporaryDirectory(prefix="taskmark-run-tests-", ignore_cleanup_errors=True)


def _run(top: Path, *args: str, script: Path = SCRIPT) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(script), "--top", str(top), "--jobs", "2", *args],
                          capture_output=True, encoding="utf-8", timeout=100,
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          cwd=root, check=True, capture_output=True, encoding="utf-8").stdout.strip()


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
        done = _run(self.top, *args)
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
        warned = self.run_tests("--slow", "0.4", "--budget", "0.1", "--warn-time", code=0)
        self.assertRegex(warned, r"Предупреждение, долгие тесты: 1.*\n.*test_long")
        self.assertIn("Предупреждение: полный набор занял", warned)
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

    def path_in_tests(self, path: str) -> str:
        """PATH, который достался тестам, когда прогон запустили с таким."""
        self.module("path", """
            import os
            from pathlib import Path
            class Folders(unittest.TestCase):
                def test_path(self): Path(__file__).with_name("path.txt").write_text(os.environ["PATH"], "utf-8")
            """)
        with patch.dict(os.environ, {"PATH": path}):
            self.run_tests("test_path", code=0)
        return (self.top / "tests/path.txt").read_text("utf-8")

    @unittest.skipUnless(os.name == "nt", "посредник перед Git есть только в Windows")
    def test_git_is_started_without_the_wrapper(self) -> None:
        root = self.top / "Мой Git"
        for folder in ("cmd", "clangarm64/bin", "clangarm64/libexec/git-core", "usr/bin"):
            (root / folder).mkdir(parents=True)
        wrapper, direct, helpers = str(root / "cmd"), str(root / "clangarm64/bin"), str(root / "usr/bin")
        (root / "cmd/git.cmd").write_text('@echo off\nchcp 65001 >nul\necho %~dp0../clangarm64/libexec/git-core\n', "utf-8")
        before, after = r"C:\Windows\System32", r"C:\Windows"
        path = os.pathsep.join([before, wrapper, after])

        self.assertEqual(self.path_in_tests(path), path, "самого Git в папке нет")
        (root / "clangarm64/bin/git.exe").touch()
        entries = self.path_in_tests(path).split(os.pathsep)
        self.assertEqual([os.path.normpath(entry) for entry in entries], [before, direct, wrapper, after, helpers])
        (root / "usr/bin").rmdir()
        self.assertEqual(self.path_in_tests(path), path, "без usr/bin не работает git push")

    def test_path_stays_the_same_when_there_is_nothing_to_replace(self) -> None:
        paths = [os.path.dirname(sys.executable)]
        if os.name != "nt":
            paths.append(os.environ["PATH"])
        for path in paths:
            self.assertEqual(self.path_in_tests(path), path)


@lru_cache(maxsize=None)
def _project() -> Path:
    """Репозиторий с маленьким набором, для которого полный прогон уже записал карту."""
    root = Path(_folder.name) / "project"
    top = root / "taskboard"
    (top / "tests").mkdir(parents=True)
    (top / "tests/__init__.py").touch()
    shutil.copy(TESTS / "slow.py", top / "tests")
    files = {
        "backend/__init__.py": "",
        "backend/app.py": """
            LIMIT = 10

            def shared(value):
                if value > LIMIT:
                    return LIMIT
                return value

            def other():
                return 1

            def alone():
                return 2

            def upgrade(version):
                steps = []
                if version < 1:
                    steps.append("первый")
                if version < 2:
                    steps.append("второй")

                # Итог
                return steps

            NAMES = [
                "один",
                "два",
            ]

            def count_names():
                return len(NAMES)
            """,
        "templates/tool.py": """
            import sys

            def answer():
                return "да"

            def unused():
                return "нет"

            if sys.argv[1:] == ["answer"]:
                print(answer())
            """,
        "notes.md": "первая строка\n",
        "tests/test_shared.py": "import unittest\nfrom backend import app\n\nclass Shared(unittest.TestCase):\n" + "".join(
            f"    def test_{number}(self): self.assertEqual(app.shared({number}), {number})\n" for number in range(8)),
        "tests/test_rest.py": """
            import shutil, subprocess, sys, tempfile, unittest
            from pathlib import Path
            from backend import app

            TOP = Path(__file__).resolve().parents[1]

            class Rest(unittest.TestCase):
                def test_other(self): self.assertEqual(app.other(), 1)
                def test_limit(self): self.assertEqual(app.shared(99), 10)
                def test_notes(self): self.assertIn("строка", (TOP / "notes.md").read_text("utf-8"))
                def test_tool(self):
                    with tempfile.TemporaryDirectory() as folder:
                        copy = shutil.copy(TOP / "templates/tool.py", folder)
                        done = subprocess.run([sys.executable, copy, "answer"], capture_output=True)
                    self.assertEqual(done.returncode, 0)
            """,
        # Два исполнителя без общего предка: диспетчер зовёт их методы по имени
        "backend/agents.py": """
            class First:
                def label(self):
                    return "первый"

                def send(self):
                    return "отправлено"

            class Second:
                def label(self):
                    return "второй"
            """,
        "backend/calls.py": """
            def deliver(agent):
                agent.label()
                if hasattr(agent, "send"):
                    return agent.send()
                return "нет связи"

            def drop(queue):
                queue.close()
            """,
        "tests/test_agents.py": """
            import unittest
            from backend import agents, calls

            class Queue:
                def close(self): pass

            class Agents(unittest.TestCase):
                def test_first(self): self.assertEqual(calls.deliver(agents.First()), "отправлено")
                def test_second(self): self.assertEqual(calls.deliver(agents.Second()), "нет связи")
                def test_label(self): self.assertEqual(agents.Second().label(), "второй")
                def test_drop(self): self.assertIsNone(calls.drop(Queue()))
            """,
        # Текст поставки: одни тесты читают его содержание, другие только разворачивают
        "templates/rules.md": "# Правила\n\nПеред сдачей прочитай карточку ещё раз и сверь каждый пункт с результатом.\n",
        "templates/short.md": "Коротко.\n",
        "templates/hook.py": "print('хук')\n",
        "backend/deploy.py": """
            from pathlib import Path

            TEMPLATES = Path(__file__).resolve().parents[1] / "templates"

            def render(name="rules.md"):
                return (TEMPLATES / name).read_text("utf-8").replace("# Правила", "# Правила проекта")

            def deploy(folder, name="rules.md"):
                (Path(folder) / "RULES.md").write_text(render(name), "utf-8")
                return True
            """,
        "tests/test_texts.py": """
            import re, tempfile, unittest
            from pathlib import Path
            from backend import deploy

            class Texts(unittest.TestCase):
                def setUp(self):
                    folder = tempfile.TemporaryDirectory()
                    self.addCleanup(folder.cleanup)
                    self.root = Path(folder.name)
                    deploy.deploy(self.root)

                def test_copy(self): self.assertNotIn("старое", (self.root / "RULES.md").read_text("utf-8"))
                def test_opened(self):
                    with open(self.root / "RULES.md", encoding="utf-8") as file:
                        self.assertTrue(file.readline())
                def test_returned(self): self.assertEqual(re.findall("старое", deploy.render()), [])
            """ + "".join(f"""
                def test_deploy_{number}(self): self.assertTrue((self.root / "RULES.md").is_file())""" for number in range(9)) + """

            class Short(unittest.TestCase):""" + "".join(f"""
                def test_short_{number}(self): self.assertTrue(deploy.deploy(tempfile.mkdtemp(), "short.md"))""" for number in range(7)) + """

            class Hook(unittest.TestCase):""" + "".join(f"""
                def test_hook_{number}(self): self.assertTrue(deploy.deploy(tempfile.mkdtemp(), "hook.py"))""" for number in range(7)) + """
            """,
        # Новая база проходит все версии, поэтому строки у старой базы те же, что у остальных
        "tests/test_base.py": "import time, unittest\nfrom backend import app\n\nclass Base(unittest.TestCase):\n" + "".join(
            f"    def test_fresh_{number}(self): self.assertEqual(len(app.upgrade(0)), 2)\n" for number in range(12)) + (
            "    def test_old(self):\n        app.upgrade(0)\n        time.sleep(0.3)\n\n        # Прежняя версия\n"
            "        self.assertEqual(app.upgrade(1), ['второй'])\n"
            "    def test_names(self): self.assertEqual(app.count_names(), 2)\n"),
        "tests/test_strange.py": """
            import subprocess, sys, unittest

            class Strange(unittest.TestCase):
                def test_unknown(self): subprocess.run([sys.executable, "-I", "-c", "pass"], check=True)
            """,
    }
    for name, text in files.items():
        path = top / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    _git(root, "init", "--initial-branch=dev", "--template=")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "Основа")
    done = _run(top, "--all")
    assert done.returncode == 0, done.stdout + done.stderr
    return root


@unittest.skipUnless(hasattr(sys, "monitoring"), "карту связей пишет Python 3.12 и новее")
class SelectionTest(unittest.TestCase):
    """Какие тесты идут перед сдачей задачи."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "project"
        shutil.copytree(_project(), self.root)
        self.top = self.root / "taskboard"
        _git(self.root, "switch", "-c", "task")

    def edit(self, name: str, old: str, new: str) -> None:
        path = self.top / name
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old, new, 1), encoding="utf-8")

    def run_tests(self, *args: str, code: int = 0) -> str:
        done = _run(self.top, *args)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout

    def test_changed_line_is_checked_by_several_tests_and_the_rest_is_named(self) -> None:
        self.edit("backend/app.py", "    return value", "    return value + 0")
        output = self.run_tests("--extra", "0")
        self.assertIn("   5  проходят через изменённые строки", output)
        self.assertIn("   1  связь с кодом неизвестна", output)
        self.assertIn("Не запускаются: 51.", output)
        self.assertIn("Весь набор пройдёт в фоне после сдачи", output)
        self.assertIn("тестов 6,", output)
        self.assertIn("   8  проходят через изменённые строки", self.run_tests(), "на дешёвые тесты время есть")

        # Поломка видна сразу, закоммичена она или нет
        self.edit("backend/app.py", "    return value + 0", "    return value + 1")
        _git(self.root, "commit", "-am", "Правка задачи")
        self.assertIn("упало 5", self.run_tests("--extra", "0", code=1))

    def test_constant_is_checked_where_it_is_used(self) -> None:
        self.edit("backend/app.py", "LIMIT = 10", "LIMIT = 11")
        self.assertIn("test_limit", self.run_tests(code=1))

    def test_new_and_changed_tests_run_and_unchecked_lines_are_named(self) -> None:
        self.edit("backend/app.py", "    return 2", "    value = 3\n    return value")
        self.edit("tests/test_rest.py", "app.other(), 1)", "app.other(), 1, 'другое')\n    def shared(self): pass")
        (self.top / "tests/test_new.py").write_text(
            "import unittest\nclass New(unittest.TestCase):\n    def test_new(self): pass\n", encoding="utf-8")
        output = self.run_tests()
        self.assertIn("   1  новые или без записи в карте", output)
        # Новый метод теста зовётся как функция app.shared: связь по имени остаётся в своём файле (test_limit),
        # тесты test_shared.py она не притягивает
        self.assertIn("   2  новые или изменённые", output)
        self.assertNotIn("проходят через изменённые строки\n", output)
        self.assertIn("не выполнил ни один запущенный тест:\n  taskboard/backend/app.py: 12–13", output)
        self.assertIn("тестов 4,", output)

    def test_new_method_of_a_new_class_does_not_touch_calls_with_the_same_name(self) -> None:
        self.edit("backend/app.py", "def other():", "class Channel:\n    def close(self):\n        pass\n\ndef other():")
        output = self.run_tests("--extra", "0")
        self.assertNotIn("проходят через изменённые строки\n", output)
        self.assertIn("тестов 1,", output, "только тест с неизвестной связью")

    def test_new_method_is_checked_where_it_is_called_by_name(self) -> None:
        # Общего предка нет: Second теперь тоже умеет send, и диспетчер зовёт его
        self.edit("backend/agents.py", '        return "второй"', '        return "второй"\n\n    def send(self):\n        return 1 / 0')
        output = self.run_tests("--extra", "0", code=1)
        self.assertRegex(output, "УПАЛ .*test_second")
        self.assertIn("упало 1,", output)

        # Имя ходовое, но с этим классом такие вызовы не встречаются
        _git(self.root, "checkout", ".")
        self.edit("backend/agents.py", '        return "второй"', '        return "второй"\n\n    def close(self):\n        pass')
        output = self.run_tests("--extra", "0", "--timings", str(self.root / "times.json"))
        self.assertFalse([name for name in json.loads((self.root / "times.json").read_text("utf-8")) if "test_drop" in name])

    def test_shipped_text_is_checked_by_tests_of_its_content_and_several_that_deploy_it(self) -> None:
        self.edit("templates/rules.md", "ещё раз", "снова")
        output = self.run_tests("--timings", str(self.root / "times.json"))
        names = [name.rpartition(".")[2] for name in json.loads((self.root / "times.json").read_text("utf-8"))]
        self.assertLessEqual({"test_copy", "test_opened", "test_returned"}, set(names))
        self.assertEqual(sum(name.startswith("test_deploy_") for name in names), 5)
        self.assertIn("taskboard/templates/rules.md: содержание проверяют 3, ещё 4 только разворачивают файл и не "
                      "запускаются, хватит 5 таких тестов", output)

        # Поломка содержания видна, даже если проверяют, что фразы нет
        self.edit("templates/rules.md", "снова", "старое")
        output = self.run_tests(code=1)
        self.assertIn("упало 2,", output)
        self.assertRegex(output, "УПАЛ .*test_copy")
        self.assertRegex(output, "УПАЛ .*test_returned")

    def test_text_too_short_to_recognize_is_checked_by_everyone_who_read_it(self) -> None:
        self.edit("templates/short.md", "Коротко", "Кратко")
        self.assertIn("   7  читают изменённые файлы", self.run_tests())

    def test_script_installed_by_the_project_is_checked_by_several_tests(self) -> None:
        # Инструменты лежат в самом проекте, как в настоящем репозитории: их кадры в стеке за код проекта не считаются
        _git(self.root, "switch", "dev")
        shutil.copytree(SCRIPT.parent, self.root / "tools", ignore=shutil.ignore_patterns("__pycache__"))
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-m", "Инструменты")
        script = self.root / "tools/run_tests.py"
        self.assertEqual(_run(self.top, "--all", script=script).returncode, 0)
        _git(self.root, "switch", "-c", "next")
        self.edit("templates/hook.py", "хук", "другой")
        output = _run(self.top, "--extra", "0", script=script).stdout
        self.assertIn("   5  проходят через изменённые строки", output)
        self.assertNotIn("читают изменённые файлы", output)

    BREAK_OLD = ('steps.append("второй")', 'steps.append("второй" if steps else 0)')

    @unittest.skipUnless(hasattr(getattr(sys, "monitoring", None) and sys.monitoring.events, "BRANCH_LEFT"),
                         "этот Python не сообщает направление ветвлений")
    def test_rare_path_through_common_code_is_checked(self) -> None:
        self.edit("backend/app.py", *self.BREAK_OLD)
        output = self.run_tests("--extra", "0", code=1)
        self.assertIn("   1  проходят изменённую функцию не так, как почти все", output)
        self.assertRegex(output, "УПАЛ .*test_old")
        self.assertIn("упало 1,", output)

        # Удалённая строка ведёт туда же
        _git(self.root, "checkout", ".")
        self.edit("backend/app.py", '    if version < 2:\n        steps.append("второй")\n', "")
        self.assertRegex(self.run_tests("--extra", "0", code=1), "УПАЛ .*test_old")

    def test_map_without_paths_still_selects_by_lines(self) -> None:
        path = self.root / ".git/taskmark-tests/map.json.gz"
        stored = json.loads(gzip.decompress(path.read_bytes()))
        for test in stored["tests"].values():
            test.pop("left", None), test.pop("right", None)
        path.write_bytes(gzip.compress(json.dumps(stored).encode()))
        self.edit("backend/app.py", *self.BREAK_OLD)
        output = self.run_tests("--extra", "0")
        self.assertIn("   5  проходят через изменённые строки", output)
        self.assertNotIn("не так, как почти все", output)

    def test_line_added_to_or_removed_from_a_list_is_checked_where_the_list_is_used(self) -> None:
        self.edit("backend/app.py", '    "два",\n', '    "два",\n    "три",\n')
        self.assertRegex(self.run_tests(code=1), "УПАЛ .*test_names")
        _git(self.root, "checkout", ".")
        self.edit("backend/app.py", '    "два",\n', "")
        self.assertRegex(self.run_tests(code=1), "УПАЛ .*test_names")

    def test_code_added_between_blank_line_and_comment_is_checked(self) -> None:
        self.edit("backend/app.py", "    # Итог", "    steps.clear()\n    # Итог")
        self.assertIn("test_fresh", self.run_tests(code=1))
        _git(self.root, "checkout", ".")
        self.edit("tests/test_base.py", "        # Прежняя", "        self.fail('изменён')\n        # Прежняя")
        output = self.run_tests(code=1)
        self.assertIn("   1  новые или изменённые", output)
        self.assertRegex(output, "УПАЛ .*test_old")

    def test_file_with_only_added_lines_is_not_called_unrelated(self) -> None:
        self.edit("tests/test_rest.py", "    def test_notes", "    def test_added(self): self.fail('новый')\n    def test_notes")
        self.edit("backend/app.py", "def alone():", "def added():\n    return 4\n\ndef alone():")
        output = self.run_tests(code=1)
        self.assertRegex(output, "УПАЛ .*test_added")
        self.assertNotIn("Ни один тест не связан", output)
        self.assertIn("не выполнил ни один запущенный тест:\n  taskboard/backend/app.py: 12", output)

    def test_files_and_programs_lead_to_their_tests(self) -> None:
        self.edit("notes.md", "первая", "другая")
        self.edit("templates/tool.py", '"да"', "1 / 0")
        output = self.run_tests(code=1)
        self.assertIn("test_tool", output)
        self.assertIn("   1  читают изменённые файлы", output)
        self.assertIn("тестов 3,", output)

        _git(self.root, "checkout", ".")
        (self.top / "unread.md").write_text("текст", encoding="utf-8")
        _git(self.root, "add", ".")
        self.edit("templates/tool.py", '"нет"', '"никогда"')
        output = self.run_tests()
        self.assertIn("не выполнил ни один запущенный тест:\n  taskboard/templates/tool.py: 7", output)

    def test_suite_growth_does_not_change_the_choice(self) -> None:
        _git(self.root, "switch", "dev")
        (self.top / "tests/test_many.py").write_text(
            "import unittest\nclass Many(unittest.TestCase):\n"
            + "".join(f"    def test_{number}(self): pass\n" for number in range(100)), encoding="utf-8")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-m", "Сотня тестов")
        self.assertIn("тестов 157,", self.run_tests("--all"))
        _git(self.root, "switch", "-c", "next")
        self.edit("backend/app.py", "    return value", "    return value + 0")
        output = self.run_tests("--extra", "0")
        self.assertIn("Не запускаются: 151.", output)
        self.assertIn("тестов 6,", output)

    def deliver(self, message: str) -> None:
        """Внести в `dev` чужую готовую задачу и вернуться к своей копии."""
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-m", message)
        _git(self.root, "switch", "task")

    def take_in(self) -> None:
        """Объединить копию с `dev`, как `dispatch prepare`: файлы новые, а HEAD и история прежние."""
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "merge", "--no-ff", "--no-commit", "dev"], cwd=self.root, capture_output=True)
        _git(self.root, "merge", "--quit")

    def test_changes_that_came_from_dev_are_not_changes_of_the_task(self) -> None:
        _git(self.root, "switch", "dev")
        self.edit("backend/app.py", "LIMIT = 10", "LIMIT = 10 + 0")
        (self.top / "tests/__init__.py").write_text("COMMON = 1\n", encoding="utf-8")
        (self.root / "tools").mkdir()
        (self.root / "tools/run_trace.py").write_text("NEW = 1\n", encoding="utf-8")
        self.deliver("Чужая задача: инструменты прогона")
        _git(self.root, "switch", "dev")
        self.edit("notes.md", "первая", "чужая")
        self.deliver("Ещё одна чужая задача")

        self.edit("backend/app.py", "    return 1", "    return 1 + 0")
        _git(self.root, "commit", "-am", "Рабочий снимок")
        self.take_in()
        output = self.run_tests()
        self.assertNotIn("Полный набор", output)
        self.assertIn("тестов 2,", output, "свой тест строки и тест с неизвестной связью")
        self.assertIn("+ 0", (self.top / "backend/app.py").read_text(encoding="utf-8").split("def ")[0], "код объединён")

        # Задачу внесли и вернули: проверяется только доработка, новые файлы копии остаются без индекса
        (self.top / "extra.py").write_text("VALUE = 1\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-m", "Снимок сдачи")
        _git(self.root, "branch", "-f", "dev", _git(
            self.root, "commit-tree", "HEAD^{tree}", "-p", "dev", "-m", "Задача внесена"))
        _git(self.root, "reset", "--mixed", "HEAD~2")
        self.assertIn("Правок относительно интеграционной ветки нет", self.run_tests())
        self.edit("backend/app.py", "    return 1 + 0", "    return 3")
        output = self.run_tests(code=1)
        self.assertIn("тестов 2, упало 1", output)
        self.assertIn("test_other", output)

    def test_lines_edited_while_resolving_a_conflict_belong_to_the_task(self) -> None:
        _git(self.root, "switch", "dev")
        self.edit("backend/app.py", "    return 1", "    return 1 + 0")
        (self.top / "tests/__init__.py").write_text("COMMON = 1\n", encoding="utf-8")
        self.deliver("Чужая задача")
        self.edit("backend/app.py", "    return 1", "    return 0 + 1")
        _git(self.root, "commit", "-am", "Рабочий снимок")
        self.take_in()
        path = self.top / "backend/app.py"
        text = path.read_text(encoding="utf-8")
        self.assertIn("<<<<<<<", text)
        path.write_text(text[:text.index("<<<<<<<")] + "    return 5\n" + text[text.index(">>>>>>>"):].split("\n", 1)[1],
                        encoding="utf-8")
        output = self.run_tests(code=1)
        self.assertNotIn("Полный набор", output)
        self.assertIn("тестов 2, упало 1", output)
        self.assertIn("test_other", output)

    def test_without_a_map_the_whole_suite_runs(self) -> None:
        (self.root / ".git/taskmark-tests/map.json.gz").unlink()
        self.edit("backend/app.py", "    return value", "    return value + 0")
        output = self.run_tests()
        self.assertIn("Полный набор: карты связей ещё нет", output)
        self.assertIn("тестов 57,", output)


if __name__ == "__main__":
    unittest.main()
