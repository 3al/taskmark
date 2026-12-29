"""Кнопки сервера через HTTP и настоящую смену процессов."""

import http.client
import json
import os
import shutil
import site
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from tests.background import hook_command, stop_background


class ServerLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="taskmark-lifecycle-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tasks = self.root / "tasks"
        self.tasks.mkdir()
        (self.tasks / "board.md").write_text("# Доска\n", encoding="utf-8")
        self.state = self.root / ".taskboard"
        self.children = self.root / "children"
        sample = self.root / "server_lifecycle_sample.py"
        shutil.copyfile(Path(__file__).with_name(sample.name), sample)
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            self.port = available.getsockname()[1]
        self.assertNotEqual(self.port, 8765, "порт рабочей доски")

        # Отдельный профиль для обеих генераций и зависимости раннера для
        # базового Python без процесса-редиректора venv на Windows.
        tool = Path(__file__).resolve().parents[1]
        env = dict(os.environ, HOME=temp.name, USERPROFILE=temp.name,
                   TASKMARK_LIFECYCLE_TEST_LAUNCHER=str(tool.parent / "taskboard.py"),
                   TASKMARK_LIFECYCLE_TEST_PORT=str(self.port))
        env.pop("TASKBOARD_SUPERVISED", None)
        env["PYTHONPATH"] = os.pathsep.join([
            str(tool), *site.getsitepackages(),
            env.get("PYTHONPATH", ""),
        ])
        cmd = hook_command(sample, self.children)
        cmd[0] = getattr(sys, "_base_executable", sys.executable)
        self.addCleanup(stop_background, self.children)
        self.server = subprocess.Popen(
            cmd, env=env, cwd=self.root, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.addCleanup(self.stop_initial_process)
        self.first = self.wait_instance()

    def stop_initial_process(self) -> None:
        if self.server.poll() is None:
            self.server.kill()
        self.server.wait(timeout=3)

    def request(self, method: str, path: str) -> tuple[int, dict]:
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=1)) as conn:
            conn.request(method, path)
            response = conn.getresponse()
            return response.status, json.loads(response.read())

    def wait_instance(self, previous: int | None = None) -> int:
        deadline = time.monotonic() + 7
        while time.monotonic() < deadline:
            try:
                status, body = self.request("GET", "/api/_test/instance")
            except (OSError, http.client.HTTPException):
                time.sleep(0.05)
                continue
            self.assertEqual(status, 200, body)
            self.assertEqual(Path(body["project"]), self.tasks)
            if body["pid"] != previous:
                return body["pid"]
            time.sleep(0.05)
        log = self.state / f"server_{self.port}.log"
        diagnostic = log.read_text(encoding="utf-8") if log.exists() else ""
        self.fail(f"Сервер не поднялся после запуска или перезапуска.\n{diagnostic}")

    def test_stop_exits_and_leaves_stop_marker(self) -> None:
        self.assertEqual(self.request("POST", "/api/server/stop"), (200, {"ok": True, "action": "stop"}))
        self.assertEqual(self.server.wait(timeout=4), 43)
        self.assertEqual((self.state / f"stop_{self.port}.flag").read_text(encoding="utf-8"), "stop")
        self.assertFalse(self.children.exists(), "остановка запустила новый процесс")

    def test_restart_serves_project_in_a_new_process(self) -> None:
        self.assertEqual(self.request("POST", "/api/server/restart"),
                         (200, {"ok": True, "action": "restart"}))
        self.assertEqual(self.server.wait(timeout=4), 42)
        self.wait_instance(previous=self.first)

    def test_update_applies_after_old_process_exits_and_serves_again(self) -> None:
        self.assertEqual(self.request("POST", "/api/update/apply"),
                         (200, {"ok": True, "version": "99.0.0", "tag": "v99.0.0"}))
        self.assertEqual(self.server.wait(timeout=4), 42)
        self.wait_instance(previous=self.first)
        receipt = json.loads((self.root / "applied.json").read_text(encoding="utf-8"))
        self.assertIsNone(receipt["old_server"], "обновление застало работающий старый сервер")
        self.assertEqual(receipt["request"]["tag"], "v99.0.0")
        self.assertEqual(receipt["request"]["head"], "old-head")
        self.assertFalse((self.state / "update_apply.json").exists(), "запрос остался для следующего запуска")
