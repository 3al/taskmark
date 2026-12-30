"""Полный прогон запоминается вместе с кодом, на котором он прошёл.

Скрипт `run-check --task` запускается настоящим процессом во временном проекте,
как это делает исполнитель. Команда тестов оставляет след, по нему видно,
запускалась ли она.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest

from tests.check_command import run_check
from tests.git_sample import repository

SCRIPT = Path(__file__).resolve().parents[1] / "templates/tasks/set_status.py"
COMMAND = "import os, sys; open(os.environ['TRACE'], 'a').write('x'); exec(os.environ.get('EXTRA', ''))"


class Server(BaseHTTPRequestHandler):
    """Доска, которая принимает любой запрос диспетчеру."""

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"accepted": true}')

    def log_message(self, *args) -> None:
        pass


class RunCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "project"
        repository(self.root)
        self.tasks = self.root / "tasks"
        self.tasks.mkdir()
        self.card = self.tasks / "TASK-042-fixture.md"
        self.card.write_text("---\nid: TASK-042\ntitle: Проверка\nstatus: development\n---\n\n## Комментарии\n",
                             encoding="utf-8")
        self.trace = self.home / "trace"

    def script(self, *args: str, code: int = 0, extra: str = "") -> str:
        session = ("CODEX_SESSION_ID", "CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID",
                   "OPENCODE_SESSION_ID", "TASKMARK_EXECUTOR")
        env = {**{key: value for key, value in os.environ.items() if key not in session},
               "HOME": str(self.home), "USERPROFILE": str(self.home), "TRACE": str(self.trace), "EXTRA": extra}
        done = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=self.root, env=env,
                              capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def check(self, *options: str, code: int = 0, extra: str = "", command: str = COMMAND) -> str:
        return self.script("run-check", "--task", "TASK-042", "--tasks-dir", str(self.tasks), *options,
                           "--", sys.executable, "-c", command, code=code, extra=extra)

    def runs(self) -> int:
        return len(self.trace.read_text()) if self.trace.exists() else 0

    def test_expired_time_names_the_place_and_the_output(self) -> None:
        with self.assertRaises(AssertionError) as caught:
            run_check(self.root, sys.executable, "-c", "import time; print('step 1', flush=True); time.sleep(60)", timeout=8)
        last = str(caught.exception).splitlines()[-1]
        self.assertRegex(last, r"Срок 8 с истёк\. set_status\.py: строка \d+, \w+\. Команда вывела: step 1$")

    def test_same_code_is_not_checked_twice(self) -> None:
        self.check()
        card = self.card.read_text(encoding="utf-8")
        self.assertIn("Полный прогон прошёл", card)
        self.assertIn(sys.executable, card)

        output = self.check()
        self.assertEqual(self.runs(), 1)
        self.assertIn("уже прошла", output)
        # Коммит тех же файлов и записи в карточке код не меняют
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "Пусто"], cwd=self.root, check=True)
        self.script("TASK-042", "--note", "заметка", "--agent", "Модель", "--tasks-dir", str(self.tasks))
        self.check()
        self.assertEqual(self.runs(), 1)
        self.check("--again")
        self.assertEqual(self.runs(), 2)
        self.check(command=COMMAND + " ")
        self.assertEqual(self.runs(), 3, "другая команда — другой прогон")

    def test_any_change_of_files_requires_a_new_run(self) -> None:
        added = self.root / "новый.txt"
        changes = (lambda: (self.root / "message.txt").write_text("правка\n", encoding="utf-8"),
                   lambda: added.write_text("новый\n", encoding="utf-8"),
                   added.unlink)
        self.check()
        for number, change in enumerate(changes, 2):
            change()
            self.check()
            self.assertEqual(self.runs(), number)
        self.check()
        self.assertEqual(self.runs(), 4)

    def test_unsuccessful_run_is_not_remembered(self) -> None:
        self.check(code=3, extra="sys.exit(3)")
        self.check("--timeout", "2", code=124, extra="import time; time.sleep(20)")
        self.assertIn("изменился", self.check(extra="open('message.txt', 'a').write('changed')"))
        self.assertNotIn("Полный прогон прошёл", self.card.read_text(encoding="utf-8"))
        self.check()
        self.assertEqual(self.runs(), 4)
        # Провал на том же коде отменяет прежний успех
        self.check("--again", code=3, extra="sys.exit(3)")
        self.check()
        self.assertEqual(self.runs(), 6)

    def test_delivery_is_refused_only_for_a_run_on_other_code(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), Server)
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        (self.home / ".taskboard").mkdir()
        (self.home / ".taskboard/config.json").write_text(json.dumps({"port": server.server_port}), encoding="utf-8")
        checked = ("dispatch", "checked", "TASK-042", "Проверено", "--tasks-dir", str(self.tasks))

        self.assertIn("accepted", self.script(*checked))
        self.check()
        self.assertIn("accepted", self.script(*checked))
        (self.root / "message.txt").write_text("правка\n", encoding="utf-8")
        output = self.script(*checked, code=1)
        self.assertIn("другом коде", output)
        self.assertNotIn("accepted", output)
        self.check()
        self.assertIn("accepted", self.script(*checked))

    def test_without_git_the_command_still_runs(self) -> None:
        (self.root / ".git").rename(self.home / "moved")
        self.assertIn("не удалось", self.check())
        self.check()
        self.assertEqual(self.runs(), 2)


if __name__ == "__main__":
    unittest.main()
