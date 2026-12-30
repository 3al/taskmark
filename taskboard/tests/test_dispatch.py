"""Поручение через публичные операции Taskmark и внешний клиент Codex."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack, redirect_stderr, redirect_stdout
from functools import lru_cache
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
from threading import Barrier
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException, Request

from backend import app as api, config, dispatch, dispatch_codex, dispatch_git, registry
from backend.agents.codex import CodexAgent
from backend.notes import append_note
from backend.statuses import PRESETS
from tests import script_copy
from tests.git_sample import repository


STATUS_SCRIPT = Path(__file__).resolve().parents[1] / "templates/tasks/set_status.py"
DISPATCH_SKILLS = {
    "start-task": "Поручение с выделенной папкой",
    "fix-task": "dispatch start",
    "handoff-task": "dispatch prepare",
    "finalize-task": "dispatch confirm",
    "read-handoff": "dispatch transfer",
    "write-handoff": "dispatch transfer",
}


@unittest.skipUnless(os.name == "nt", "Процессы удерживают рабочие каталоги на Windows")
class CheckProcessTest(unittest.TestCase):
    def test_child_processes_end_with_the_check(self):
        project_command = """
import os
from pathlib import Path
import subprocess
import sys
import time

scratch = Path(os.environ["TASKMARK_CHECK_DIR"])
child = subprocess.Popen(
    [sys.executable, "-c", "from pathlib import Path; import time; "
     "Path('ready').touch(); time.sleep(8)"],
    cwd=scratch, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
deadline = time.monotonic() + 4
while not (scratch / "ready").exists():
    if child.poll() is not None or time.monotonic() >= deadline:
        raise RuntimeError("Вспомогательный процесс не запустился")
    time.sleep(0.03)
print(scratch, flush=True)
if sys.argv[1] == "timeout":
    time.sleep(8)
"""
        for mode, options, expected in (("normal", [], 0), ("timeout", ["--timeout", "4"], 124)):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [sys.executable, str(STATUS_SCRIPT), "run-check", *options, "--",
                     sys.executable, "-c", project_command, mode],
                    capture_output=True, encoding="utf-8", timeout=15,
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertTrue(result.stdout.strip(), result.stderr)
                self.assertFalse(Path(result.stdout.strip()).exists())


@lru_cache(maxsize=None)
def compiled(script, changed):
    return compile(Path(script).read_bytes(), script, "exec")


def run_main(script):
    """Выполнить скрипт как программу. Разбор кода дорог, поэтому он один на файл."""
    code = compiled(str(script), Path(script).stat().st_mtime_ns)
    module = ModuleType("__main__")
    module.__file__ = str(script)
    with patch.dict(sys.modules, {"__main__": module}):
        exec(code, module.__dict__)


class CodexFixture:
    def loaded(self):
        return os.getpid(), list(self.threads)

    def __init__(self):
        self.models = {}
        self.threads = {}
        self.sent = []
        self.notifications = []
        self.lose_response = False
        self.suppress_turn = False
        self.interruptions = []
        self.start_error = None
        self.steered = []
        self.steer_error = False
        self.consultations = []
        self.consultation_error = None
        self.permission_updates = []
        self.server = "codex-tui/0.180.0"
        self.read_only_error = None
        self.read_only_checks = 0

    def identity(self):
        if self.server is None:
            raise dispatch_codex.NotSent
        return self.server

    def confirm_read_only(self):
        self.read_only_checks += 1
        if self.read_only_error:
            raise self.read_only_error

    def start_thread(self, cwd):
        session = f"session-{len(self.threads) + 1}"
        self.threads[session] = {"cwd": str(cwd), "turns": [], "status": {"type": "idle"}}
        return session

    def start_turn(self, session, prompt, *, message_id=None, permissions=None, folders=()):
        if self.start_error:
            raise dispatch_codex.Rejected(self.start_error)
        self.sent.append((session, prompt))
        if permissions:
            self.permission_updates.append((session, permissions))
        turns = self.threads[session]["turns"]
        turn_id = f"turn-{len(turns) + 1}" if turns else "first"
        if not self.suppress_turn:
            self.turn(session, turn_id, "inProgress")
            self.threads[session]["turns"][-1]["items"] = [
                {"type": "userMessage", "clientId": message_id, "content": [{"type": "text", "text": prompt}]},
            ]
        if self.lose_response:
            raise dispatch_codex.Unavailable
        return turn_id

    def consultation_permissions(self, session, folders=()):
        return {"sandboxPolicy": {"type": "workspaceWrite"}, "approvalPolicy": "on-request"}

    def start_consultation(self, session, message):
        if self.consultation_error:
            raise self.consultation_error
        self.consultations.append((session, message["id"]))
        return self.start_turn(session, dispatch_codex.message_input(message), message_id=message["id"])

    def rate_limits(self):
        return {}

    def turn(self, session, turn_id, status):
        thread = self.threads[session]
        thread["status"] = {"type": "active" if status == "inProgress" else "idle"}
        if thread["turns"] and thread["turns"][-1]["id"] == turn_id:
            thread["turns"][-1]["status"] = status
        else:
            thread["turns"].append({"id": turn_id, "status": status})

    def steer(self, session, turn_id, prompt, message_id):
        thread = self.threads[session]
        turn = thread["turns"][-1]
        if self.steer_error or thread["status"]["type"] != "active" or turn["id"] != turn_id:
            raise dispatch_codex.Rejected("Активный ход недоступен.")
        self.steered.append((session, turn_id, prompt))
        turn.setdefault("items", []).append({
            "type": "userMessage", "clientId": message_id, "content": [{"type": "text", "text": prompt}],
        })
        if self.lose_response:
            raise dispatch_codex.Unavailable
        return turn_id

    def read(self, session, *, include_turns=True):
        if session not in self.threads:
            raise dispatch_codex.Unavailable
        thread = self.threads[session]
        return thread if include_turns else {**thread, "turns": []}

    def resume_thread(self, session):
        self.threads[session]["status"] = {"type": "idle"}

    def interrupt(self, session, turn_id):
        self.interruptions.append((session, turn_id))
        self.turn(session, turn_id, "interrupted")

    def send_event(self, session, payload):
        self.notifications.append((session, payload))
        turn_id = f"notice-{len(self.notifications)}"
        self.turn(session, turn_id, "inProgress")
        self.threads[session]["turns"][-1]["items"] = [
            {"type": "functionCallOutput", "namespace": "taskmark", "name": "taskmark_event",
             "output": payload},
            {"type": "agentMessage", "text": "Я получил событие Taskmark."},
        ]
        if self.lose_response:
            raise dispatch_codex.Unavailable
        return turn_id


class DispatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.data = self.home / ".taskboard"
        self.codex_home = self.home / "codex"
        self.codex_home.mkdir()
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(patch.multiple(config, GLOBAL_DIR=self.data, GLOBAL_CONFIG_FILE=self.data / "config.json"))
        contexts.enter_context(patch.multiple(registry, GLOBAL_DIR=self.data, PROJECTS_FILE=self.data / "projects.json"))
        contexts.enter_context(patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}))
        self.path = self.data / "dispatch.sqlite3"
        contexts.enter_context(patch.object(dispatch.store, "path", self.path))
        contexts.enter_context(patch.object(dispatch, "process", dispatch.Process()))
        self.popen = contexts.enter_context(patch("backend.dispatch.Popen"))
        self.popen.return_value.poll.return_value = None
        self.tasks = self.project("проект", activate=True)
        self.second = self.project("второй")
        self.write_trust(self.tasks.parent, self.second.parent)
        self.task("TASK-042")
        self.task("TASK-041")
        self.codex = CodexFixture()
        self.worker = dispatch.Worker(dispatch.store, {"codex": CodexAgent(self.codex)})
        self.request = Request({"type": "http", "scheme": "http", "path": "/api/dispatch/TASK-042",
                                "headers": [(b"host", b"127.0.0.1"), (b"x-taskmark-dispatch", b"local")],
                                "client": ("127.0.0.1", 1)})

    def project(self, name, activate=False):
        tasks = self.home / name / "tasks"
        tasks.mkdir(parents=True)
        script_copy.install(STATUS_SCRIPT, tasks)
        root = tasks.parent
        repository(root)
        config.save_project_config(tasks, {"pipeline": ["backlog", "todo", "development", "testing", "done"],
                                           "actions": {"create": "backlog", "pick": "todo", "start": "development"}})
        registry.register_project(tasks, name, activate)
        return tasks

    def write_trust(self, *roots):
        (self.codex_home / "config.toml").write_text("\n".join(
            f"[projects.{json.dumps(root.as_posix(), ensure_ascii=False)}]\ntrust_level = 'trusted'"
            for root in roots), encoding="utf-8")

    def task(self, task_id, status="todo", extra=""):
        path = self.tasks / f"{task_id}-fixture.md"
        path.write_text(f"---\nid: {task_id}\ntitle: Проверка\nstatus: {status}\n{extra}---\n\n## Комментарии\n",
                        encoding="utf-8")
        return path

    def request_run(self, operation="start", text="", source="sender", task_id="TASK-042", **fields):
        return api.api_dispatch_request(task_id, api.DispatchIn(tasks_dir=str(self.tasks), session_id=source,
                                                               operation=operation, text=text, **fields), self.request)

    def enable(self):
        return api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": True}))

    def test_autonomy_readiness(self):
        self.git("branch", "main")
        self.git("branch", "taskmark/TASK-123-123456789abc")
        before = self.git("branch", "--list")
        check = api.api_autonomy_check(api.ConfigIn(updates={}))
        self.assertEqual(check["target"], "dev")
        self.assertEqual(check["branches"], ["dev", "main"])
        self.assertTrue(check["ready"])
        config.save_project_config(self.tasks, {"integration_branch": "", "release_script": ""})
        check = api.api_autonomy_check(api.ConfigIn(updates={}))
        self.assertFalse(check["ready"])
        self.assertEqual(check["current"], "dev")
        self.assertIn("main", check["branches"])
        self.assertEqual(check["branches"], ["dev", "main"])
        self.assertEqual(before, self.git("branch", "--list"))
        self.assertFalse(self.path.exists())
        with self.assertRaises(HTTPException):
            self.enable()
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": True, "autonomy_branch": "main"}))
        work = dispatch.store.prepare_workspace(self.tasks, "TASK-042")
        self.assertEqual(work["target"], "refs/heads/main")
        api.api_save_config(api.ConfigIn(updates={"autonomy_branch": "dev"}))
        self.assertEqual(dispatch.store.prepare_workspace(self.tasks, "TASK-042")["target"], work["target"])
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.assertEqual(api.api_get_config()["integration_branch"], "")
        self.assertEqual(api.api_get_config()["release_script"], "")

    def approvals(self):
        return {item["harness"]: item["automatic"] for item in api.api_get_config()["approval_checks"]}

    def test_settings_tell_who_answers_codex_requests(self):
        user = self.codex_home / "config.toml"
        trust = user.read_text(encoding="utf-8")
        project = self.tasks.parent / ".codex" / "config.toml"
        project.parent.mkdir()
        asks, checks = 'approvals_reviewer = "user"\n', 'approvals_reviewer = "auto_review"\n'
        never, full = 'approval_policy = "never"\n', 'sandbox_mode = "danger-full-access"\n'
        granular = 'approval_policy = { granular = { sandbox_approval = true } }\n'
        for settings, own, expected in (
            (asks, None, False),
            ('approval_policy = "on-request"\n' + asks, None, False),
            (checks, None, True),
            (granular + checks, None, True),
            (never + asks, None, True),
            (full + asks, None, True),
            ('default_permissions = ":danger-full-access"\n', None, True),
            ("", None, None),
            ('approval_policy = "on-request"\n', None, None),
            (granular + asks, None, None),
            ('approvals_reviewer = "новый"\n', None, None),
            ("approvals_reviewer = \n", None, None),
            # Настройки проекта сильнее пользовательских
            (checks, asks, False),
            (asks, checks, True),
            (asks, "", False),
            (checks, "не toml", None),
            (full + asks, 'default_permissions = ":workspace"\n', None),
            # Выбранный профиль понимают только прежние версии Codex
            ('profile = "p"\n' + checks + "[profiles.p]\n" + asks, None, None),
            ('profile = "p"\n' + checks + "[profiles.p]\nmodel = 'm'\n", None, True),
        ):
            with self.subTest(settings=settings, own=own):
                user.write_text(settings + trust, encoding="utf-8")
                project.unlink(missing_ok=True)
                if own is not None:
                    project.write_text(own, encoding="utf-8")
                self.assertIs(self.approvals()["codex"], expected)
                self.assertIs(self.approvals()["claude"], True)

    def test_unreadable_codex_settings_are_unknown(self):
        user = self.codex_home / "config.toml"
        user.write_text('approvals_reviewer = "auto_review"\n', encoding="utf-8")
        # Ключи команды запуска могут подменить любую настройку
        config.save_global_config({"launch_commands": {"codex": "codex --profile работа"}})
        self.assertIsNone(self.approvals()["codex"])
        config.save_global_config({"launch_commands": {"codex": "обёртка"}})
        self.assertIs(self.approvals()["codex"], True)
        user.unlink()
        self.assertIsNone(self.approvals()["codex"])
        user.mkdir()
        self.assertIsNone(self.approvals()["codex"])

    def test_untrusted_project_settings_are_ignored(self):
        (self.codex_home / "config.toml").write_text('approvals_reviewer = "user"\n', encoding="utf-8")
        project = self.tasks.parent / ".codex" / "config.toml"
        project.parent.mkdir()
        project.write_text('approvals_reviewer = "auto_review"\n', encoding="utf-8")
        self.assertIs(self.approvals()["codex"], False)

    def test_autonomy_saved_while_codex_asks(self):
        user = self.codex_home / "config.toml"
        for settings in ('approvals_reviewer = "user"\n', "не toml"):
            user.write_text(settings, encoding="utf-8")
            api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
            self.enable()
            self.assertTrue(api.api_get_config()["autonomy_enabled"])
            self.assertEqual(user.read_text(encoding="utf-8"), settings)

    def test_new_harness_reports_its_own_approvals(self):
        adapter = Mock(automatic_approvals=Mock(return_value=False))
        with patch.dict(dispatch.ADAPTERS, {"opencode": adapter}):
            found = api.api_get_config()["approval_checks"]
        self.assertIn({"harness": "opencode", "name": "OpenCode", "automatic": False}, found)
        adapter.automatic_approvals.assert_called_once_with(self.tasks.parent)

    def test_autonomy_missing_branch(self):
        self.git("branch", "other")
        config.save_project_config(self.tasks, {"integration_branch": "other"})
        self.enable()
        self.git("branch", "-d", "other")
        check = api.api_autonomy_check(api.ConfigIn(updates={}))
        self.assertIn("other", check["error"])
        with self.assertRaisesRegex(dispatch.dispatch_git.WorkspaceError, "other"):
            dispatch.store.prepare_workspace(self.tasks, "TASK-042")
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.assertEqual(api.api_get_config()["integration_branch"], "other")

    def test_autonomy_rejects_tracked_tasks_and_missing_git(self):
        body = api.ConfigIn(updates={})
        with patch("backend.dispatch_git.subprocess.run", side_effect=FileNotFoundError):
            self.assertIn("PATH", api.api_autonomy_check(body)["error"])
        self.git("add", "-f", "tasks/set_status.py")
        self.assertIn("папку задач", api.api_autonomy_check(body)["error"])
        with self.assertRaises(HTTPException):
            self.enable()
        self.assertFalse(api.api_get_config()["autonomy_enabled"])
        self.git("restore", "--staged", "tasks/set_status.py")
        self.assertTrue(api.api_autonomy_check(body)["ready"])

    def queue_board(self, *task_ids, tasks=None):
        (tasks or self.tasks).joinpath("board.md").write_text(
            "## To Do\n\n" + "".join(f"- {task_id} · [Проверка]({task_id}-fixture.md)\n"
                                      for task_id in task_ids)
            + "\n## Development\n\n_(нет)_\n\n## Testing\n\n_(нет)_\n\n## Done\n\n_(нет)_\n",
            encoding="utf-8",
        )

    def queue_command(self, operation, *, tasks=None, source="sender", **fields):
        request = Request({**self.request.scope, "path": "/api/dispatch/queue/control"})
        return api.api_dispatch_queue(api.DispatchQueueIn(
            tasks_dir=str(tasks or self.tasks), session_id=source, operation=operation, **fields,
        ), request)["queue"]

    def start_queue(self, mode="automatic", tasks=None, source="sender", **fields):
        self.enable()
        return self.queue_command("start", tasks=tasks, source=source, mode=mode,
                                  request_id="start", text="Разбери очередь", **fields)

    def tick_queue(self):
        for _ in range(3):
            self.worker.tick()

    def test_overview_reads_all_enabled_projects_and_live_queue(self):
        self.enable()
        config.save_project_config(self.second, {"autonomy_enabled": True})
        self.project("ручной")
        self.task("TASK-042", extra="paused: Ждём решение\n")
        self.queue_board("TASK-042", "TASK-041")
        self.start_queue(mode="confirm", all_tasks=True)
        self.tick_queue()

        projects = {p["name"]: p for p in api.api_dispatch_overview()["projects"]}
        self.assertEqual(set(projects), {"проект", "второй"})
        first = projects["проект"]
        self.assertEqual((first["queue"]["total"], first["queue"]["available"], first["queue"]["stalled"]),
                         (2, 1, 1))
        self.assertEqual(first["queue"]["state"], "confirming")
        self.assertEqual(first["queue"]["tasks"][0]["paused"], "Ждём решение")
        self.assertEqual(projects["второй"]["queue"]["state"], "idle")

        self.task("TASK-042")
        self.task("TASK-043")
        self.queue_board("TASK-043", "TASK-041", "TASK-042")
        queue = next(p["queue"] for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")
        self.assertEqual([entry["id"] for entry in queue["tasks"]], ["TASK-043", "TASK-041", "TASK-042"])
        self.assertEqual((queue["available"], queue["stalled"]), (3, 0))

    def test_project_list_reports_dispatcher_availability_for_all_projects(self):
        self.assertFalse(api.api_projects()["dispatcher_available"])
        config.save_project_config(self.second, {"autonomy_enabled": True})
        self.assertEqual(api.api_projects()["active"], "проект")
        self.assertTrue(api.api_projects()["dispatcher_available"])
        config.save_project_config(self.second, {"autonomy_enabled": False})
        self.assertFalse(api.api_projects()["dispatcher_available"])

    def test_notes_are_bound_to_project_and_run_at_write_time(self):
        session = self.launch()
        first = self.state()["run_id"]
        self.run_script("TASK-042", "--note", "Первый", "--agent", "A", source=session)
        api.api_add_comment("TASK-042", api.CommentIn(text="С доски"))
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.run_script("TASK-042", "--note", "Режим выключен", "--agent", "B", source=session)
        dispatch.store.finish_early(first, "failed", "Прервано")
        self.enable()
        for tasks, label in ((self.tasks, "Второй"), (self.second, "Параллельный")):
            with patch.object(self, "tasks", tasks):
                self.task("TASK-042")
                run = dispatch.store.enqueue(tasks, "TASK-042", "sender", "", "", "", {"cwd": str(tasks.parent)})
                dispatch.store.update(run["id"], state="running", turn_id=label, session_id=label)
                self.run_script("TASK-042", "--note", label, "--agent", "A")
                self.run_script("TASK-042", "--note", "Чужой", "--agent", "A", source=session)
        events = self.dispatch_history()["events"]
        notes = [e for e in events if e["kind"].endswith("_note")]
        self.assertEqual([e["text"] for e in notes], ["Первый", "Режим выключен", "Второй"])
        self.assertEqual([e["run_id"] == first for e in notes], [True, True, False])
        self.assertNotIn("С доски", [e["text"] for e in events])

    def test_board_reply_and_repeated_report_on_revision(self):
        session = self.launch()
        target = self.open_reply_target(session)
        self.send_reply(target)
        self.send_reply(target)
        dispatch.store.resolve(target["run_id"], target["question_id"], target["question_version"])
        for index in range(3):
            self.run_script("TASK-042", "--note", "Сборка готова", "--agent", "A", source=session)
            self.request_run("result", "Сборка готова", source=session)
            if index < 2:
                with dispatch.store.connection() as db:
                    dispatch.Store._event(db, target["run_id"], "ready", "Сборка готова\n\nПроверено")
                    dispatch.Store._event(db, target["run_id"], "returned", "Исправить")
        events = api.api_dispatch_overview()["projects"][0]["runs"][0]["events"]
        [answer] = [e for e in events if e["kind"] == "reply"]
        self.assertEqual((answer["source"], answer["text"], answer["stage"]),
                         ("Диспетчер", "Получен ответ с доски.", "work"))
        self.assertNotIn("Берём синий", str(events))
        reports = [e for e in events if "Сборка готова" in e["text"]]
        self.assertEqual(len(reports), 3)
        self.assertEqual(len({e["stage"] for e in reports}), 3)

    def test_obstacle_source_and_environment_details(self):
        session = self.launch()
        run = self.state()["run_id"]
        detail = ("Не удалось проверить окружение: Проверьте окружение проекта.\nСкрипты: set_status.py.\n"
                  "Проверьте баннеры на доске.")
        self.request_run("refresh", request_id="refresh-383")
        action = dispatch.store.active_lead_action(run)
        dispatch.store.update_lead_action(action, "failed", detail=detail)
        self.request_run("blocked", "Ожидаю данные", session, request_id="executor")
        dispatch.store.record_blocked(run, "Ошибка доставки", "delivery")
        def obstacles():
            return [e for e in self.dispatch_history()["events"] if e["kind"] == "blocked"]

        service, executor, delivery = obstacles()
        self.assertEqual([e["role"] for e in obstacles()], ["service", "executor", "service"])
        self.assertTrue(all(e["important"] for e in obstacles()))
        self.assertEqual(service["details"], detail)
        self.assertIn("сводку", service["text"])
        self.assertIn("баннер", service["action"])
        self.assertNotIn("action", executor)
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_events SET origin = NULL WHERE run_id = ?", (run,))
            self.become_old(db, 11)
        self.assertEqual([e["source"] for e in obstacles()],
                         ["Диспетчер", "Источник неизвестен", "Источник неизвестен"])

    def feed(self):
        return [(e["source"], e["text"], e.get("decision")) for e in self.dispatch_history()["events"]]

    def test_dispatcher_signs_every_service_event(self):
        session = self.launch()
        run = self.state()["run_id"]
        with dispatch.store.connection() as db:
            for kind in ("launch", "work_started", "resumed", "executor_replaced", "environment_updated", "paused",
                         "closed", "failed", "interruption", "recovery_limit", "recovery_stopped", "turn_silent",
                         "queue_issue_paused", "queue_issue_resumed", "accepted", "completed", "return_withdrawn"):
                dispatch.Store._event(db, run, kind, "Служебное " + kind)
            for kind in ("reply", "lead_reply", "telegram_reply"):
                dispatch.Store._event(db, run, kind, "Служебное")
            # Старый отказ без ID и автора: исполнитель без ID записать его не может.
            dispatch.Store._event(db, run, "blocked", "Служебное blocked")
            first = db.execute("SELECT MAX(id) FROM dispatch_events").fetchone()[0]
        events = [e for e in self.dispatch_history()["events"]
                  if e["text"].startswith(("Служебное", "Получен ответ"))]
        self.assertEqual(len(events), 21)
        self.assertEqual({(e["role"], e["source"]) for e in events}, {("service", "Диспетчер")})
        self.assertIn("Получен ответ через Telegram.", [e["text"] for e in events])

        with dispatch.store.connection() as db:
            dispatch.Store._event(db, run, "return_queued", "Возврат ждёт исполнителя.\nИсправь цвет")
            dispatch.Store._event(db, run, "return_added", "Замечания к возврату дополнены.\nИ размер")
            dispatch.Store._event(db, run, "ready", "Проверено на доске")
        self.request_run("blocked", "Нет доступа", session, request_id="own")
        added = [e for e in self.dispatch_history()["events"] if int(str(e["id"]).split("-")[0]) > first]
        self.assertEqual([(e["source"], e["text"]) for e in added], [
            ("Диспетчер", "Возврат ждёт исполнителя."), ("Ведущий", "Исправь цвет"),
            ("Диспетчер", "Замечания к возврату дополнены."), ("Ведущий", "И размер"),
            ("Диспетчер", "Передано на проверку."), ("Исполнитель", "Проверено на доске"),
            ("Исполнитель", "Нет доступа")])
        self.assertEqual(len({e["id"] for e in added}), 7)

    def decide(self, session, target, decision, *, signed=True):
        self.run_script("TASK-042", "--note", decision, "--agent", "A", *(["--from-user"] if signed else []),
                        source=session)
        self.request_run("resolve", decision, session, question_id=target["question_id"],
                         question_version=target["question_version"])

    def test_decision_is_shown_once_with_its_answer(self):
        session = self.launch()
        target = self.open_reply_target(session)
        self.send_reply(target, text="да")
        self.run_script("TASK-042", "--note", "Пока жду, сверил цвета", "--agent", "A", source=session)
        self.decide(session, target, "Согласован синий фон")
        self.assertEqual(self.feed()[-2:], [
            ("Диспетчер", "Получен ответ с доски.", "Согласован синий фон"),
            ("Исполнитель", "Пока жду, сверил цвета", None)])

        # Дословная копия ответа смысла решения не подтверждает.
        target = self.open_reply_target(session, "Продолжать?", "q2")
        self.send_reply(target, "reply-2", "да")
        self.decide(session, target, "да", signed=False)
        self.assertEqual(self.feed()[-1], ("Диспетчер", "Получен ответ с доски.", None))

        # Решение из чата исполнителя: ответа через Taskmark не было.
        target = self.open_reply_target(session, "Какой размер?", "q3")
        self.decide(session, target, "Размер прежний")
        self.assertEqual(self.feed()[-1], ("Исполнитель", "Решение пользователя: Размер прежний", None))
        with self.assertRaises(HTTPException):
            self.decide(session, target, "Другой размер")

    def test_old_repeated_answer_is_hidden_only_next_to_it(self):
        session = self.launch()
        target = self.open_reply_target(session)
        self.send_reply(target, text="да")
        run = target["run_id"]
        with dispatch.store.connection() as db:
            add = lambda kind, text: dispatch.Store._event(db, run, kind, text)
            add("recovery_limit", "Лимит исчерпан.")
            add("resumed", "Поручение возобновлено.")
            add("executor_note", "да")
            add("executor_note", "Сборка готова")
            add("executor_note", "Да")
            add("ready", "Проверено")
            add("returned", "Исправить")
            add("executor_note", "да")
        self.assertEqual([text for source, text, _ in self.feed() if source == "Исполнитель"],
                         ["Какой цвет?", "Сборка готова", "Да", "Проверено", "да"])

        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_events SET text = 'Решение пользователя: согласован синий' "
                       "WHERE id = (SELECT MIN(id) FROM dispatch_events WHERE run_id = ? AND text = 'да' "
                       "AND kind = 'executor_note')", (run,))
        feed = self.feed()
        self.assertIn(("Диспетчер", "Получен ответ с доски.", "согласован синий"), feed)
        self.assertNotIn("Решение пользователя", str(feed))

    def test_return_to_handoff_reads_in_order_through_limit(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.launch()
            self.task("TASK-042", "testing")
            self.request_run("checked", "Проверено", source=session)
            self.codex.turn(session, "first", "completed")
            self.worker.tick()
            self.request_run("return", "Исправь цвет", request_id="return-1")
            self.worker.tick()
            self.task("TASK-042", "development")
            target = self.open_reply_target(session)
            self.codex.turn(session, self.state()["turn_id"], "completed")
            self.worker.tick()
            self.send_reply(target, text="да")
            self.worker.tick()
            self.worker.tick()
            self.codex.rate_limits = lambda: {"rateLimits": {"primary": {"usedPercent": 0}}}
            self.codex.turn(session, self.state()["turn_id"], "failed")
            self.codex.threads[session]["turns"][-1]["error"] = {
                "codexErrorInfo": "usageLimitExceeded", "resetsAt": 1200}
            self.worker.tick()
            clock.return_value = 1300
            self.worker.tick()
            self.assertEqual(self.state()["state"], "running")
            self.decide(session, target, "Согласован синий фон")
            self.run_script("TASK-042", "--note", "Цвет исправлен", "--agent", "A", source=session)
            self.request_run("checked", "Повторно проверено", source=session)
            self.request_run("result", "Фон синий", source=session)
            self.task("TASK-042", "testing")
            self.codex.turn(session, self.state()["turn_id"], "completed")
            self.worker.tick()
        events = self.dispatch_history()["events"]
        start = next(i for i, e in enumerate(events) if e["kind"] == "returned")
        self.assertEqual([e["kind"] for e in events[start:]], [
            "returned", "question", "reply", "recovery_limit", "resumed", "executor_note", "checked", "result",
            "ready"])
        self.assertEqual(events[start + 2]["decision"], "Согласован синий фон")
        self.assertEqual(sorted(e["occurred_at"] for e in events), [e["occurred_at"] for e in events])

    def test_run_started_by_return_has_no_empty_work_stage(self):
        self.launch()
        (self.tasks / "board.md").write_text(
            "## Backlog\n\n## Development\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n", encoding="utf-8")
        run = self.state()["run_id"]
        with dispatch.store.connection() as db:
            db.execute("DELETE FROM dispatch_events WHERE run_id = ? AND kind = 'work_started'", (run,))
            dispatch.Store._event(db, run, "executor_replaced", "Исполнитель сменился")
            dispatch.Store._event(db, run, "returned", "Исправить")
            dispatch.Store._event(db, run, "work_started", "Исполнитель начал работу.")

        def stages():
            return [s["label"] for s in api.api_dispatch_overview()["projects"][0]["runs"][0]["stages"]]

        self.assertEqual(stages(), ["Запуск", "Доработка", "Повторная проверка", "Принято"])
        task = next(task for column in api.api_board()["columns"] for group in column["groups"]
                    for task in group["tasks"] if task["id"] == "TASK-042")
        self.assertTrue(task["dispatch_marker"]["revision"])
        with dispatch.store.connection() as db:
            dispatch.Store._event(db, run, "ready", "Проверено")
        self.assertEqual(stages(), ["Запуск", "Доработка", "Повторная проверка", "Принято"])

        # В старом поручении начало работы не записано, но до возврата его сдавали.
        with dispatch.store.connection() as db:
            db.execute("DELETE FROM dispatch_events WHERE run_id = ? AND kind <> 'launch'", (run,))
            dispatch.Store._event(db, run, "ready", "Проверено")
            dispatch.Store._event(db, run, "returned", "Исправить")
        self.assertEqual(stages(), ["Запуск", "Работа", "Проверка", "Доработка", "Повторная проверка", "Принято"])

    def test_obstacle_in_card_and_overview_until_resume(self):
        session = self.launch()
        self.task("TASK-042", "development")
        (self.tasks / "board.md").write_text(
            "## Backlog\n\n## Development\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n", encoding="utf-8")
        self.request_run("blocked", "Отказ: <html><style>body{color:red}</style><body>403 Forbidden</body></html>",
                         session, request_id="obstacle")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        def current():
            return api.api_dispatch_overview()["projects"][0]["runs"][0]
        def board_state():
            return next(task["dispatch_marker"]["display_state"] for column in api.api_board()["columns"]
                        for group in column["groups"] for task in group["tasks"] if task["id"] == "TASK-042")
        self.assertEqual(current()["obstacle"], "Отказ: 403 Forbidden")
        self.assertEqual(board_state(), "obstacle")
        self.assertEqual(dispatch.visible_state(self.tasks, "TASK-042")["obstacle"], current()["obstacle"])
        self.assertEqual(current()["events"][-1]["text"], "Отказ: 403 Forbidden")
        self.request_run("resume", request_id="resume-479")
        self.worker.tick()
        self.assertFalse(current().get("obstacle"))
        self.codex.turn(session, self.state()["turn_id"], "completed")
        self.worker.tick()
        self.assertEqual(current()["state"], "idle")
        self.assertEqual(board_state(), "idle")
        self.assertFalse(current().get("obstacle"))
        self.assertFalse(dispatch.visible_state(self.tasks, "TASK-042").get("obstacle"))

    def test_progress_after_observing_resumed_turn(self):
        session = self.launch()
        self.task("TASK-042", "development")
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        self.codex.turn(session, "external", "inProgress")
        self.request_run("resume", request_id="resume-383")
        self.worker.tick()
        dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()
        self.run_script("TASK-042", "--note", "Сборка снова работает", "--agent", "A", source=session)
        self.run_script("TASK-042", "--note", "Личное", "--agent", "A", source="other")
        self.run_script("TASK-042", "--note", "Сверил сборку", "--agent", "B")
        self.run_script("TASK-042", "--size", "M", "--agent", "A", source=session)
        events = api.api_dispatch_overview()["projects"][0]["runs"][0]["events"]
        self.assertEqual([e["kind"] for e in events], [
            "launch", "work_started", "failed", "resumed", "executor_note", "lead_note", "script_note"])
        self.assertEqual([e["source"] for e in events[-3:]], ["Исполнитель", "Ведущий", "Скрипт"])
        person = api.api_dispatch_overview()["projects"][0]["runs"][0]["participants"][1]
        self.assertEqual(person["detail"], "Сборка снова работает")
        self.assertEqual(person["detail_at"], events[-3]["occurred_at"])
        # У нового хода уже есть время запуска, но ещё нет своей заметки.
        with patch.object(dispatch.dispatch_activity, "view", return_value={"started": 4102444800}):
            new_turn = api.api_dispatch_overview()["projects"][0]["runs"][0]
        self.assertIsNone(new_turn["participants"][1]["detail"])
        self.assertEqual(events[-3]["text"], "Сборка снова работает")
        self.assertTrue(all(e["occurred_at"] and e["stage"] == "work" for e in events[-4:]))

    def test_lead_reply_history_without_delivery_or_invented_date(self):
        session = self.launch()
        target = self.open_reply_target(session)
        self.command("reply", "TASK-042", "Ответ", "--request-id", "r",
                     "--run-id", str(target["run_id"]), "--executor-session-id", session,
                     "--question-id", target["question_id"], "--question-version", str(target["question_version"]))

        def answer():
            events = api.api_dispatch_overview()["projects"][0]["runs"][0]["events"]
            [reply] = [e for e in events if e["kind"] == "lead_reply"]
            self.assertEqual((reply["role"], reply["source"], reply["text"]),
                             ("service", "Диспетчер", "Получен ответ через ведущего."))
            self.assertEqual(reply["stage"], events[-2]["stage"])
            return reply

        reply = answer()
        self.assertTrue(reply["occurred_at"])
        with dispatch.store.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM dispatch_lead_delivery WHERE event_id = ?",
                                        (reply["id"],)).fetchone())
            db.execute("DELETE FROM dispatch_events WHERE id = ?", (reply["id"],))
        self.assertIsNone(answer()["occurred_at"])

    def test_overview_counts_observed_chats_and_preserves_return_history(self):
        self.codex.start_thread(self.tasks.parent)
        lead = "session-1"
        self.enable()
        self.request_run(source=lead)
        self.worker.tick()
        session = self.state()["session_id"]
        self.codex.turn(lead, "lead-turn", "inProgress")
        self.codex.threads[lead]["model"] = "Модель ведущего"
        self.codex.threads[lead]["reasoningEffort"] = "high"
        self.codex.threads[lead]["name"] = "План работ"
        self.worker.tick()
        self.worker.observe_leads()
        dashboard = api.api_dispatch_overview()
        assignment = dashboard["projects"][0]["runs"][0]
        self.assertEqual(dashboard["working_agents"], 2)
        self.assertEqual({p["role"]: p["state"] for p in assignment["participants"]},
                         {"lead": "working", "executor": "working"})
        self.assertEqual(assignment["participants"][0]["model"], "Модель ведущего")
        self.assertEqual(assignment["participants"][0]["reasoning_effort"], "high")
        self.assertIsNone(assignment["participants"][1]["reasoning_effort"])
        self.assertEqual(assignment["participants"][0]["chat_name"], "План работ")
        self.assertIsNone(assignment["participants"][1]["detail"])

        self.codex.threads[lead]["model"] = "Другая модель"
        del self.codex.threads[lead]["reasoningEffort"]
        self.worker.observe_leads()
        updated_lead = api.api_dispatch_overview()["projects"][0]["runs"][0]["participants"][0]
        self.assertEqual(updated_lead["model"], "Другая модель")
        self.assertIsNone(updated_lead["reasoning_effort"])

        executor_thread = self.codex.threads.pop(session)
        self.worker.tick()
        unknown = api.api_dispatch_overview()["projects"][0]["runs"][0]["participants"][1]
        self.assertEqual((unknown["state"], unknown["detail"]),
                         ("unknown", "Состояние исполнителя не подтверждено"))
        self.codex.threads[session] = executor_thread
        with patch.object(dispatch, "time", return_value=self.state()["next_probe"]):
            self.worker.tick()

        self.task("TASK-042", "development")
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        self.request_run("resume", source=lead, request_id="resume-1")
        self.worker.tick()
        self.request_run("checked", "Проверено", source=session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "turn-2", "completed")
        self.worker.tick()
        self.request_run("return", "Исправь замечание", source=lead, request_id="return-1")
        self.worker.tick()
        self.request_run("checked", "Повторно проверено", source=session)
        self.codex.turn(session, "turn-3", "completed")
        self.worker.tick()
        self.worker.tick()

        events = self.dispatch_history()["events"]
        self.assertEqual([event["kind"] for event in events],
                         ["launch", "work_started", "failed", "resumed", "checked", "ready", "returned",
                          "checked", "ready"])
        self.assertTrue(all(event["occurred_at"] and event["project"] == "проект"
                            and event["task_id"] == "TASK-042" and event["run_id"] == assignment["run_id"]
                            for event in events))
        counts = api.api_dispatch_statistics("2000-01-01T00:00:00Z", "2100-01-01T00:00:00Z")
        self.assertEqual(counts, {"ready": 1, "accepted": 0, "completed": 0})

    def dispatch_history(self):
        return api.api_dispatch_history("TASK-042", project="проект")

    @staticmethod
    def become_old(db, version):
        """Сделать из новой базы базу прежней версии: триггера версии 20 в ней ещё не было."""
        db.execute("DROP TRIGGER dispatch_undelivered_message")
        db.execute(f"PRAGMA user_version = {version}")

    @staticmethod
    def remove_history_migration(db):
        db.execute("DROP INDEX dispatch_dated_events")
        db.execute("DROP INDEX dispatch_event_run")
        db.execute("DROP TABLE dispatch_participants")
        db.execute("ALTER TABLE dispatch_events DROP COLUMN occurred_at")
        db.execute("ALTER TABLE dispatch_runs DROP COLUMN route_status")

    def test_history_upgrade_preserves_event_order_without_assigning_old_dates(self):
        session = self.launch()
        self.request_run("question", "Первый вопрос", source=session, request_id="first-question")
        self.request_run("question", "Уточнение", source=session, request_id="clarify")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM dispatch_events WHERE kind IN ('launch', 'work_started')")
            self.remove_history_migration(db)
            self.become_old(db, 5)

        old_history = self.dispatch_history()["events"]
        self.assertEqual([event["text"] for event in old_history], ["Первый вопрос", "Уточнение"])
        self.assertEqual([event["occurred_at"] for event in old_history], [None, None])
        self.request_run("question", "Новый вопрос", source=session, request_id="new-question")
        upgraded = self.dispatch_history()["events"]
        self.assertEqual(upgraded[:-1], old_history)
        self.assertTrue(upgraded[-1]["occurred_at"])

    def test_overview_shows_accepted_folder_and_statistics_ignore_undated_events(self):
        cwd, _ = self.confirmed_workspace()
        self.command("cleanup", "TASK-042", source="reviewer")
        with patch.object(dispatch_git, "cleanup", side_effect=dispatch_git.CleanupPending(dispatch_git.CLEANUP_BUSY_DETAIL)):
            self.worker.tick()
            self.worker.tick()

        [folder] = api.api_dispatch_overview()["workspaces"]
        self.assertEqual((folder["project"], folder["task_id"], folder["cwd"]),
                         ("проект", "TASK-042", str(cwd)))
        self.assertTrue(folder["accepted_at"])
        self.assertEqual(folder["detail"],
                         "Рабочая папка занята. Taskmark повторит очистку, когда она освободится")
        events = self.dispatch_history()["events"]
        self.assertEqual([event["kind"] for event in events if event["kind"] in {"accepted", "completed"}],
                         ["accepted", "completed"])
        beginning, end = "2000-01-01T00:00:00Z", "2100-01-01T00:00:00Z"
        self.assertEqual(api.api_dispatch_statistics(beginning, end), {"ready": 1, "accepted": 1, "completed": 1})
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dispatch_events SET occurred_at = NULL WHERE kind = 'ready'")
        self.assertEqual(api.api_dispatch_statistics(beginning, end), {"ready": 0, "accepted": 1, "completed": 1})
        self.assertEqual([event["id"] for event in self.dispatch_history()["events"]],
                         [event["id"] for event in events])

    def queue_handoff(self, task_id, filename):
        current = self.request_run("status", task_id=task_id)
        session = current["dispatch"]["session_id"]
        cwd = Path(current["workspace"]["cwd"])
        self.run_script(task_id, "development", "--via", "start-task", source=session)
        (cwd / filename).write_text(task_id, encoding="utf-8")
        for operation, detail in [("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                  ("delivered", "Рабочая версия в интеграционной папке")]:
            self.request_run(operation, detail, source=session, task_id=task_id)
        self.run_script(task_id, "testing", "--via", "handoff-task", source=session)
        return session, cwd

    def test_queue_executor_choice(self):
        self.enable()
        self.queue_board("TASK-042")
        with patch.dict(dispatch.ADAPTERS, {"claude": CodexAgent}):
            queue = self.command("queue", "start", "Взять", "--mode", "automatic", "--all",
                                 "--executor", "claude", "--request-id", "one")["queue"]
            self.assertEqual(queue["executor"], "Claude Code")
            with self.assertRaises(HTTPException):
                self.queue_command("start", mode="automatic", all_tasks=True, text="Взять", request_id="one")
            with patch.object(dispatch.Store, "_limit_hold", side_effect=lambda db, h:
                              {"until": 1200, "known": True, "probing": False} if h == "claude" else None):
                dispatch.store.advance_queue(queue["id"])
                self.assertEqual(self.queue_command("status")["limit"]["until"], 1200)
                self.assertIsNone(self.queue_command("status")["current"])
            view = api.api_dispatch_overview()["projects"][0]["queue"]
            self.assertEqual(view["executor_label"], "Claude Code")
            with patch.object(dispatch.Store, "_limit_hold", side_effect=lambda db, h:
                              {"until": 1200, "known": True, "probing": False} if h == "codex" else None):
                dispatch.store.advance_queue(queue["id"])
            self.assertEqual(self.state()["harness"], "claude")

    def test_queue_executor_trust(self):
        self.queue_board("TASK-042")
        with patch.dict(dispatch.ADAPTERS):
            del dispatch.ADAPTERS["claude"]
            with self.assertRaises(HTTPException) as error:
                self.start_queue(all_tasks=True, executor_harness="claude")
            self.assertEqual(error.exception.detail, "Исполнитель Claude Code пока недоступен.")
        with patch.object(dispatch.ADAPTERS["claude"], "trusted", return_value=False) as trust:
            with self.assertRaises(HTTPException) as error:
                self.start_queue(all_tasks=True, executor_harness="claude")
            self.assertIn("Claude Code не доверяет", error.exception.detail)
            trust.return_value = True
            queue = self.start_queue(all_tasks=True, executor_harness="claude")
            with self.assertRaises(HTTPException) as error:
                self.queue_command("pause", queue_id=queue["id"], executor_harness="codex", request_id="other")
            self.assertIn("Завершите проход", error.exception.detail)
            trust.return_value = False
            dispatch.store.advance_queue(queue["id"])
            self.assertEqual(self.queue_command("status")["detail"],
                             "Выдача приостановлена. Claude Code не доверяет папке проекта.")

    def test_queue_executor_follows_lead(self):
        from backend.dispatch_transfer import transfer
        self.queue_board("TASK-042")
        queue = self.start_queue(all_tasks=True)
        preview = transfer(self.tasks, "new", harness="claude")
        transfer(self.tasks, "new", [preview["items"][0]["key"]], preview["token"], harness="claude")
        with patch.dict(dispatch.ADAPTERS, {"claude": CodexAgent}):
            dispatch.store.advance_queue(queue["id"])
        self.assertEqual(self.state()["harness"], "claude")

    def test_queue_executor_transfer(self):
        from backend.dispatch_transfer import transfer
        self.queue_board("TASK-042", "TASK-041")
        queue = self.start_queue(all_tasks=True, executor_harness="codex")
        self.assertFalse(api.api_dispatch_overview()["projects"][0]["queue"]["executor_label"])
        self.tick_queue()
        self.queue_command("pause", queue_id=queue["id"], request_id="pause")
        session, _ = self.queue_handoff("TASK-042", "work.txt")
        self.codex.turn(session, "first", "completed")
        self.tick_queue()
        preview = transfer(self.tasks, "new", harness="claude")
        item = preview["items"][0]
        self.assertIn("прежний исполнитель Codex", item["runs"][0]["executor"]["text"])
        override = transfer(self.tasks, "new", harness="claude", executor="claude")
        self.assertIn("новый исполнитель Claude Code", override["items"][0]["runs"][0]["executor"]["text"])
        transfer(self.tasks, "new", [item["key"]], preview["token"], harness="claude")
        self.assertEqual(api.api_dispatch_overview()["projects"][0]["queue"]["executor_label"], "Codex")
        dispatch.store.queue_control(self.tasks, "new", "resume", queue["id"], "resume", None, None, "")
        dispatch.store.advance_queue(queue["id"])
        run = dispatch.store.active_in(self.tasks, "TASK-041")
        self.assertEqual((run["lead_harness"], run["harness"]), ("claude", "codex"))

    def test_queue_once_uses_first_eligible_and_ends_on_handoff(self):
        self.task("TASK-043", extra="paused: ждём\n")
        self.queue_board("TASK-043", "TASK-041", "TASK-042")
        self.enable()
        queue = self.command("queue", "start", "Возьми следующую", "--mode", "once",
                             "--all", "--request-id", "once")["queue"]
        self.tick_queue()
        self.assertIsNone(self.request_run("status", task_id="TASK-043")["dispatch"])
        session, _ = self.queue_handoff("TASK-041", "first.txt")
        self.tick_queue()
        self.assertIsNone(self.request_run("status")["dispatch"])
        self.codex.turn(session, "first", "completed")
        self.tick_queue()
        final = self.queue_command("status")
        self.assertEqual((final["id"], final["state"], final["started"]), (queue["id"], "finished", 1))
        self.assertIsNone(self.request_run("status")["dispatch"])
        repeated = self.command("queue", "start", "Возьми следующую", "--mode", "once",
                                "--all", "--request-id", "once")["queue"]
        self.assertEqual(repeated["id"], queue["id"])

    def test_queue_reads_new_cards_and_reports_separate_handoffs_before_finishing(self):
        self.queue_board("TASK-042")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        first_session, first = self.queue_handoff("TASK-042", "first.txt")
        self.queue_board("TASK-041")
        self.codex.turn(first_session, "first", "completed")
        self.tick_queue()
        second_session, second = self.queue_handoff("TASK-041", "second.txt")
        self.assertNotEqual(first, second)
        self.assertEqual((second / "first.txt").read_text(encoding="utf-8"), "TASK-042")
        self.assertFalse((first / "second.txt").exists())
        self.assertEqual(self.git("diff", "--name-only", "dev~1", "dev"), "second.txt")
        self.assertEqual(self.git("diff", "--name-only", "dev~2", "dev~1"), "first.txt")
        self.codex.turn(second_session, "first", "completed")
        self.tick_queue()
        self.assertEqual(self.queue_command("status")["state"], "finished")
        inbox = self.command("inbox")["events"]
        self.assertEqual([event["task_id"] for event in inbox if event["kind"] == "ready"],
                         ["TASK-042", "TASK-041"])
        completed = next(event for event in inbox if event["kind"] == "queue_issued")
        self.assertIn("Выдача закончена", completed["text"])
        self.assertIn("Ещё не приняты: TASK-042, TASK-041.", completed["text"])
        self.assertNotIn("Проход завершён", completed["text"])
        self.command("seen", "queue", "--event-id", str(completed["id"]))
        self.assertNotIn(completed["id"], [event["id"] for event in self.command("inbox")["events"]])

        def passes():
            project = next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")
            self.assertIsNone(project["queue"]["composition"])
            return [(item["state"], item["lead"], {row["id"]: row["state"] for row in item["composition"]["members"]})
                    for item in project["finished"]]

        self.assertEqual(passes(), [("finished", "sender", {"TASK-042": "open", "TASK-041": "open"})])
        self.request_run("confirm", "Первую проверил")
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "confirmed")
        self.assertEqual(passes(), [("finished", "sender", {"TASK-042": "accepted", "TASK-041": "open"})])
        self.assertEqual(self.request_run("status", task_id="TASK-041")["workspace"]["phase"], "delivered")
        self.task("TASK-044")
        self.queue_board("TASK-044")
        self.tick_queue()
        self.assertIsNone(self.request_run("status", task_id="TASK-044")["dispatch"])

        def finals():
            return [event["text"] for event in self.command("inbox")["events"] if event["kind"] == "queue_finished"]

        self.assertEqual(finals(), [])
        self.request_run("confirm", "Вторую проверил", task_id="TASK-041")
        self.tick_queue()
        self.assertEqual(finals(), ["Проход завершён. Все задачи приняты."])
        self.assertEqual(api.api_dispatch_overview()["projects"][0]["finished"], [])

    def test_queue_skips_outside_scope_and_stops_at_limit(self):
        self.task("TASK-043")
        self.queue_board("TASK-042", "TASK-041", "TASK-043")
        self.start_queue(allowed_task_ids=["TASK-041", "TASK-043"], max_tasks=1)
        self.tick_queue()
        self.assertIsNone(self.request_run("status")["dispatch"])
        session, _ = self.queue_handoff("TASK-041", "only.txt")
        self.codex.turn(session, "first", "completed")
        self.tick_queue()
        self.assertEqual(self.queue_command("status")["state"], "finished")
        self.assertIsNone(self.request_run("status", task_id="TASK-043")["dispatch"])

    def test_queue_approval_is_rechecked_and_other_project_can_run(self):
        self.queue_board("TASK-042", "TASK-041")
        plan = self.start_queue("confirm", all_tasks=True)
        self.tick_queue()
        first = self.queue_command("status")["proposal"]
        self.assertEqual(first["task_id"], "TASK-042")
        self.assertIsNone(self.request_run("status")["dispatch"])
        inbox = self.command("inbox")["events"]
        proposal = next(event for event in inbox if event["kind"] == "queue_proposal")
        self.assertEqual((proposal["id"], proposal["queue_id"]), (first["id"], plan["id"]))
        self.command("seen", proposal["task_id"], "--event-id", str(proposal["id"]))
        config.save_project_config(self.second, {"autonomy_enabled": True})
        (self.second / "TASK-051-fixture.md").write_text(
            "---\nid: TASK-051\nstatus: todo\n---\n", encoding="utf-8",
        )
        self.queue_board("TASK-051", tasks=self.second)
        self.start_queue("once", self.second, "second-lead", all_tasks=True)
        self.queue_board("TASK-041", "TASK-042")
        self.queue_command("approve", queue_id=plan["id"], proposal_id=first["id"], request_id="old")
        self.tick_queue()
        proposal = self.queue_command("status")["proposal"]
        self.assertEqual(proposal["task_id"], "TASK-041")
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["dispatch"])
        shown = next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")["queue"]
        self.assertEqual((shown["state"], shown["candidate"]), ("confirming", "TASK-041"))
        other = api.api_dispatch_request("TASK-051", api.DispatchIn(
            tasks_dir=str(self.second), operation="status",
        ), self.request)
        self.assertEqual(other["dispatch"]["state"], "running")
        with self.assertRaises(HTTPException):
            self.queue_command("approve", source="another-chat", queue_id=plan["id"],
                               proposal_id=proposal["id"], request_id="unauthorized")
        self.queue_command("approve", queue_id=plan["id"], proposal_id=proposal["id"], request_id="yes")
        self.queue_command("approve", queue_id=plan["id"], proposal_id=proposal["id"], request_id="yes")
        self.tick_queue()
        session = self.request_run("status", task_id="TASK-041")["dispatch"]["session_id"]
        self.request_run("question", "Нужен ответ", task_id="TASK-041", source=session)
        self.codex.turn(session, "first", "completed")
        self.tick_queue()
        self.assertIsNone(self.request_run("status")["dispatch"])

    def test_queue_stops_after_current_task_when_disabled(self):
        self.queue_board("TASK-042", "TASK-041")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        run = self.request_run("status")["dispatch"]
        session = run["session_id"]
        self.disable()
        self.task("TASK-042", "development")
        (Path(run["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
        self.request_run("prepare", source=session)
        self.request_run("checked", "Проверки прошли", session)
        self.request_run("integrate", source=session)
        self.request_run("delivered", "Доска запущена", session)
        self.task("TASK-042", "testing")
        self.queue_board("TASK-041")
        self.codex.turn(session, "first", "completed")
        self.tick_queue()
        self.assertEqual(self.request_run("status")["dispatch"]["state"], "ready")
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["dispatch"])
        queue = self.queue_command("status")
        self.assertEqual(queue["state"], "paused")
        self.assertIn("автономность", queue["detail"])
        self.assertEqual(len(self.codex.sent), 1)

    def test_queue_rechecks_order_after_opening_executor_session(self):
        self.queue_board("TASK-042", "TASK-041")
        self.start_queue(all_tasks=True)
        self.worker.tick()
        original_start = self.codex.start_thread

        def reorder(cwd):
            self.queue_board("TASK-041", "TASK-042")
            return original_start(cwd)

        with patch.object(self.codex, "start_thread", side_effect=reorder):
            self.worker.tick()
        self.assertEqual(self.codex.sent, [])
        self.tick_queue()
        self.assertEqual(self.request_run("status", task_id="TASK-041")["dispatch"]["state"], "running")
        self.assertEqual(self.queue_command("status")["started"], 1)

    def test_queue_pause_survives_restart_and_stop_targets_only_current_turn(self):
        self.queue_board("TASK-042", "TASK-041")
        plan = self.start_queue(all_tasks=True)
        self.tick_queue()
        session, first = self.queue_handoff("TASK-042", "first.txt")
        self.queue_command("pause", queue_id=plan["id"], request_id="pause")
        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        self.assertEqual(self.codex.threads[session]["turns"][-1]["status"], "inProgress")
        self.codex.turn(session, "first", "completed")
        self.tick_queue()
        self.assertEqual(self.queue_command("status")["state"], "paused")
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["dispatch"])
        self.queue_command("resume", queue_id=plan["id"], request_id="resume")
        self.tick_queue()
        run = self.request_run("status", task_id="TASK-041")["dispatch"]
        (Path(run["cwd"]) / "work.txt").write_text("правка", encoding="utf-8")
        with self.assertRaises(HTTPException):
            self.queue_command("stop", queue_id=plan["id"], run_id=run["run_id"], turn_id="устаревший",
                               request_id="old-stop")
        self.queue_command("stop", queue_id=plan["id"], run_id=run["run_id"], turn_id=run["turn_id"],
                           request_id="stop")
        self.tick_queue()
        self.assertEqual(self.codex.interruptions, [(run["session_id"], "first")])
        self.assertTrue((Path(run["cwd"]) / "work.txt").is_file())
        self.assertTrue((first / "first.txt").is_file())
        self.assertEqual(self.queue_command("status")["state"], "paused")
        self.request_run("resume", request_id="resume-turn", task_id="TASK-041")
        self.tick_queue()
        resumed = self.request_run("status", task_id="TASK-041")["dispatch"]
        self.assertEqual((resumed["state"], resumed["session_id"], resumed["cwd"]),
                         ("running", run["session_id"], run["cwd"]))

    def test_queue_recovery_reopens_unloaded_lead_and_continues_same_run_once(self):
        self.queue_board("TASK-042", "TASK-041")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        original = self.state()
        session = original["session_id"]
        self.task("TASK-042", "development")
        self.codex.threads["sender"] = {"cwd": str(self.tasks.parent), "turns": [], "status": {"type": "notLoaded"}}
        self.codex.turn(session, original["turn_id"], "interrupted")
        self.codex.threads[session]["status"] = {"type": "notLoaded"}
        self.tick_queue()
        lead, payload = self.codex.notifications[-1]
        event = json.loads(payload)
        self.assertEqual((lead, event["kind"], event["run_id"]), ("sender", "recovery_interrupted", original["run_id"]))
        self.assertEqual(self.state()["recovery"]["id"], event["id"])
        self.assertEqual(self.queue_command("status")["state"], "active")
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["dispatch"])

        args = ("resume", "TASK-042", "Продолжи с локальной проверкой.", "--event-id", str(event["id"]),
                "--request-id", "recovery-one")
        accepted = self.command(*args)["action"]
        self.worker.tick()  # Загружаем исходную сессию исполнителя.
        self.codex.lose_response = True
        self.worker.tick()
        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        self.worker.tick()
        repeat = self.command(*args[:-1], "recovery-duplicate")
        self.assertEqual(repeat["action"]["id"], accepted["id"])
        updated = self.state()
        self.assertEqual(tuple(updated[key] for key in ("run_id", "session_id", "cwd")),
                         tuple(original[key] for key in ("run_id", "session_id", "cwd")))
        self.assertEqual(len(self.codex.sent), 2)
        self.assertIn("Продолжи с локальной проверкой.", self.codex.sent[-1][1])
        self.assertIn("отклонённое", self.codex.sent[-1][1])
        self.queue_handoff("TASK-042", "recovered.txt")
        self.codex.turn(session, "turn-2", "completed")
        self.tick_queue()
        self.assertEqual(self.state()["state"], "ready")
        self.assertEqual(self.queue_command("status")["current"]["task_id"], "TASK-041")

    def test_queue_recovery_falls_back_to_board_and_answers_only_current_question(self):
        self.queue_board("TASK-042")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        original = self.state()
        session = original["session_id"]
        self.task("TASK-042", "development")
        self.codex.turn(session, original["turn_id"], "failed")
        self.tick_queue()
        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        self.worker.tick()
        recovery = self.state()["recovery"]
        self.assertEqual(recovery["owner"], "human")
        self.assertIn("ведущий чат", recovery["next_step"])
        self.assertIn(recovery["id"], [event["id"] for event in self.command("inbox")["events"]])
        first = self.command("question", "TASK-042", "Использовать данные А или Б?",
                             "--event-id", str(recovery["id"]), "--request-id", "choice")["dispatch"]
        second = self.command("question", "TASK-042", "Использовать тестовые данные А или Б?",
                              "--event-id", str(recovery["id"]), "--request-id", "choice-v2")["dispatch"]
        self.assertIn("TASK-042", self.state()["question"])
        self.assertIn("Б", self.state()["question"])
        board_request = Request({**self.request.scope, "headers": [(b"x-taskmark-dispatch", b"board")]})

        def answer(question, request_id):
            return api.api_dispatch_reply("TASK-042", api.DispatchReplyIn(
                run_id=original["run_id"], session_id=session, question_id=question["question_id"],
                question_version=question["question_version"], request_id=request_id, text="Б",
            ), board_request)

        with self.assertRaises(HTTPException) as stale:
            answer(first, "old-answer")
        self.assertEqual(stale.exception.status_code, 409)
        answer(second, "current-answer")
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2)
        self.assertEqual(self.codex.sent[-1][0], session)
        self.assertIn("Использовать тестовые данные А или Б?", self.codex.sent[-1][1])
        self.assertEqual(self.command("status", "TASK-042")["dispatch"]["replies"][-1]["state"], "delivered")

    def test_queue_recovery_waits_for_permission_or_usage_limit(self):
        self.queue_board("TASK-042")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        original = self.state()
        session = original["session_id"]
        self.task("TASK-042", "development")
        self.codex.threads[session]["status"]["activeFlags"] = ["waitingOnApproval"]
        self.worker.tick()
        waiting = self.state()["recovery"]
        self.assertEqual(waiting["reason"], "approval")
        self.assertIn("запрос разрешения", waiting["next_step"])
        with self.assertRaises(HTTPException):
            self.request_run("resume", "Продолжи", event_id=waiting["id"], request_id="pending")
        self.codex.turn(session, original["turn_id"], "failed")
        self.codex.threads[session]["turns"][-1]["error"] = {"codexErrorInfo": "usageLimitExceeded"}
        self.worker.tick()
        limited = self.state()["recovery"]
        self.assertEqual(limited["reason"], "limit")
        self.assertNotEqual(limited["id"], waiting["id"])
        with self.assertRaises(HTTPException):
            self.request_run("resume", "Продолжи", event_id=limited["id"], request_id="limited")
        self.assertEqual(len(self.codex.sent), 1)

    def test_queue_composition_shows_current_reply_and_interruption(self):
        self.queue_board("TASK-042")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        original = self.state()
        session = original["session_id"]
        self.task("TASK-042", "development")
        target = self.open_reply_target(session)

        def queue_detail():
            project = api.api_dispatch_overview()["projects"][0]
            member, = project["queue"]["composition"]["members"]
            return member["detail"]

        self.assertEqual(queue_detail(), "Ждёт ответа")
        self.send_reply(target)
        self.assertEqual(queue_detail(), "Ответ ожидает доставки")
        self.codex.turn(session, original["turn_id"], "completed")
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(queue_detail(), "Ответ передан")

        self.codex.turn(session, self.state()["turn_id"], "interrupted")
        self.worker.tick()
        self.assertEqual(queue_detail(), "Ход прервался · Ответ передан")
        self.assertNotIn("Ответьте на открытый вопрос", self.state()["recovery"]["next_step"])

    def test_queue_recovery_does_not_override_explicit_stop_even_after_resuming_queue(self):
        self.queue_board("TASK-042", "TASK-041")
        plan = self.start_queue(all_tasks=True)
        self.tick_queue()
        original = self.state()
        self.queue_command("stop", queue_id=plan["id"], run_id=original["run_id"],
                           turn_id=original["turn_id"], request_id="stop")
        # Команда остановки могла быть сохранена до обновления диспетчера.
        with closing(sqlite3.connect(self.path)) as db, db:
            self.remove_history_migration(db)
            db.execute("ALTER TABLE dispatch_runs DROP COLUMN recovery_event")
            db.execute("ALTER TABLE dispatch_runs DROP COLUMN manual_stop_turn")
            self.become_old(db, 4)
        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        self.tick_queue()
        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        stopped = self.state()["recovery"]
        self.assertEqual(stopped["reason"], "stopped")
        self.queue_command("resume", queue_id=plan["id"], request_id="resume-queue")
        with self.assertRaises(HTTPException):
            self.request_run("resume", "Продолжи", event_id=stopped["id"], request_id="try-recovery")
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 1)
        self.request_run("resume", request_id="resume-task")
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2)

    def test_queue_recovery_leaves_an_unconfirmed_new_turn_for_reconciliation(self):
        self.queue_board("TASK-042")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        original = self.state()
        self.codex.turn(original["session_id"], original["turn_id"], "interrupted")
        self.worker.tick()
        event = self.state()["recovery"]["id"]
        args = ("resume", "TASK-042", "Проверь локальный файл.", "--event-id", str(event), "--request-id", "lost")
        self.command(*args)
        self.codex.lose_response = self.codex.suppress_turn = True
        self.worker.tick()
        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        self.worker.tick()
        self.assertEqual(self.state()["recovery"]["reason"], "uncertain")
        self.assertEqual(self.command(*args)["action"]["state"], "verifying")
        with self.assertRaises(HTTPException):
            self.request_run("resume", request_id="different-request")
        self.assertEqual(len(self.codex.sent), 2)

    def test_queue_recovery_reports_busy_executor_without_replaying_work(self):
        self.queue_board("TASK-042")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        original = self.state()
        session = original["session_id"]
        self.codex.turn(session, original["turn_id"], "interrupted")
        self.worker.tick()
        recovery = self.state()["recovery"]
        self.request_run("resume", "Проверь локальный файл.", event_id=recovery["id"], request_id="busy")
        self.codex.start_error = "thread already has an active writer"
        self.tick_queue()
        busy = self.state()["recovery"]
        self.assertEqual(busy["reason"], "busy")
        self.assertIn("Закройте подключение", busy["next_step"])
        self.assertEqual(len(self.codex.sent), 1)
        self.codex.start_error = None
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 1)
        self.request_run("resume", request_id="released")
        self.worker.tick()
        self.assertEqual(self.codex.sent[-1][0], session)

    def state(self):
        return api.api_task("TASK-042")["dispatch"]

    def test_dispatcher_route_separates_harness(self):
        self.enable()
        for args in [("--list",), ("--targets", "TASK-042")]:
            route = json.loads(self.run_script(*args))["start_route"]
            self.assertEqual((route["route"], route["harness"]), ("dispatcher", "codex"))
            self.assertIn("dispatch start", route["guidance"])

    def test_environment_lists_all_groups(self):
        self.deployed_codex()
        root = self.tasks.parent
        skills = sorted((root / ".codex/skills").glob("*/SKILL.md"))[:6]
        self.assertEqual(len(skills), 6)
        for path in skills + [root / "AGENTS.md", self.tasks / "set_status.py"]:
            path.unlink()
        self.worker.tick()
        self.assertFalse(self.codex.sent)
        detail = self.state()["detail"]
        for name in [p.parent.name for p in skills] + ["AGENTS.md", "set_status.py"]:
            self.assertIn(name, detail)

    def refused_environment(self):
        api.api_scaffold(api.ScaffoldIn(harnesses={"codex": True}))
        self.git("add", "AGENTS.md")
        self.git("commit", "-m", "Локальные правила")
        self.enable()
        self.request_run(text="Возьми TASK-042")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "failed")
        for component in ("AGENTS.md", "Написаны для выключенного автономного режима"):
            self.assertIn(component, self.state()["detail"])
        cwd = Path(self.state()["cwd"])
        api.api_scaffold(api.ScaffoldIn(parts=["skills", "rules"]))
        self.git("commit", "-am", "Правила после баннера")
        return cwd

    def test_environment_retry_updates_clean_copy(self):
        cwd = self.refused_environment()
        self.request_run(text="Повтор")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "running", self.state())
        self.assertEqual(Path(self.state()["cwd"]), cwd)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=cwd), self.git("rev-parse", "dev"))
        self.assertEqual(dispatch.store.workspace(self.tasks, "TASK-042")["base"], self.git("rev-parse", "dev"))

    def test_environment_retry_preserves_changes(self):
        cwd = self.refused_environment()
        for name in ("notes.txt", "ignored.txt", "message.txt"):
            with self.subTest(name=name):
                if name == "ignored.txt":
                    with (self.tasks.parent / ".git/info/exclude").open("a") as stream:
                        stream.write("\n/ignored.txt\n")
                path = cwd / name
                original = path.read_bytes() if path.exists() else None
                path.write_bytes(b"personal")
                before = self.git("rev-parse", "HEAD", cwd=cwd)
                with self.assertRaisesRegex(HTTPException, "файл|правк"):
                    self.request_run(text="Повтор")
                self.assertEqual(path.read_bytes(), b"personal")
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=cwd), before)
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)
        self.git("commit", "--allow-empty", "-m", "Свой коммит", cwd=cwd)
        before = self.git("rev-parse", "HEAD", cwd=cwd)
        with self.assertRaisesRegex(HTTPException, "коммит"):
            self.request_run(text="Повтор")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=cwd), before)
        self.assertFalse(self.codex.sent)

    def test_route_changed_before_worker_start(self):
        self.enable()
        self.request_run(text="Возьми TASK-042")
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.worker.tick()
        self.assertFalse(self.codex.sent)
        self.assertIn("режим", self.state()["detail"])

    def test_local_dispatch_requires_current_script(self):
        self.enable()
        (self.tasks / "set_status.py").unlink()
        with self.assertRaisesRegex(HTTPException, "set_status.py"):
            self.request_run(local=True)
        self.assertIsNone(self.request_run("status")["dispatch"])

    def test_rules_changed_before_resume(self):
        rules = self.tasks.parent / "AGENTS.md"
        rules.write_text("Правила проекта", encoding="utf-8")
        self.git("add", "AGENTS.md")
        self.git("commit", "-m", "Правила")
        session = self.launch()
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        self.command("resume", "TASK-042", "--request-id", "resume-stale")
        rules.write_text("Новые правила", encoding="utf-8")
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2)
        self.assertEqual((Path(self.state()["cwd"]) / "AGENTS.md").read_text(encoding="utf-8"), "Новые правила")

    def deployed_codex(self):
        self.enable()
        api.api_scaffold(api.ScaffoldIn(harnesses={"codex": True}))
        self.git("add", "AGENTS.md")
        self.git("commit", "-m", "Правила")
        self.request_run(text="Возьми TASK-042")

    def test_deployed_codex_launch_and_resume(self):
        self.deployed_codex()
        self.worker.tick()
        session = self.state()["session_id"]
        self.assertTrue(session, self.state())
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        self.command("resume", "TASK-042", "--request-id", "resume-current")
        self.worker.tick()
        self.assertEqual([s for s, _ in self.codex.sent], [session, session])
        for _, prompt in self.codex.sent:
            self.assertIn("AGENTS.md целиком", prompt)

    def launch_with_rules(self):
        """Поручение начато, а правила обеих сред лежат в Git проекта."""
        self.rules = {name: "Правила проекта\n\nПервое\n\nПоследнее\n" for name in ("AGENTS.md", "CLAUDE.md")}
        for name, text in self.rules.items():
            (self.tasks.parent / name).write_text(text, encoding="utf-8")
        self.git("add", *self.rules)
        self.git("commit", "-m", "Правила")
        session = self.launch()
        return session, Path(self.state()["cwd"])

    def edit_rules(self, folder, name="AGENTS.md", old="Последнее", new="Команда из задачи"):
        path = folder / name
        text = path.read_text(encoding="utf-8").replace(old, new)
        path.write_text(text, encoding="utf-8")
        return text

    def resume_stopped(self, session, key):
        """Прервать текущий ход и попросить продолжить."""
        self.codex.turn(session, self.state()["turn_id"], "interrupted")
        self.codex.threads[session]["turns"][-1]["error"] = {"message": "Сессия потеряла связь."}
        self.worker.tick()
        self.command("resume", "TASK-042", "--request-id", key)
        self.worker.tick()
        return self.command("status", "TASK-042")["dispatch"]

    def test_own_rules_edit_survives_stop_pause_and_question(self):
        session, cwd = self.launch_with_rules()
        edited = {name: self.edit_rules(cwd, name) for name in self.rules}
        self.assertEqual(self.resume_stopped(session, "own")["state"], "running")
        self.assertEqual(len(self.codex.sent), 2)

        self.pause()
        self.codex.turn(session, self.state()["turn_id"], "completed")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "suspended")
        self.pause(None)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(len(self.codex.sent), 3, self.state())

        self.codex.turn(session, self.state()["turn_id"], "completed")
        self.send_reply(self.open_reply_target(session))
        for _ in range(3):
            self.worker.tick()
        self.assertEqual([to for to, _ in self.codex.sent], [session] * 4)
        self.assertEqual({name: (cwd / name).read_text(encoding="utf-8") for name in edited}, edited)

    def test_own_rules_edit_survives_limit(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session, cwd = self.launch_with_rules()
            edited = self.edit_rules(cwd)
            self.codex.turn(session, "first", "failed")
            self.codex.threads[session]["turns"][-1]["error"] = {
                "codexErrorInfo": "usageLimitExceeded", "resetsAt": 1200}
            self.codex.rate_limits = lambda: {"rateLimits": {"primary": {"usedPercent": 0}}}
            self.worker.tick()
            clock.return_value = 1200
            self.worker.tick()
            self.worker.tick()
        self.assertEqual([to for to, _ in self.codex.sent], [session, session], self.state())
        self.assertEqual((cwd / "AGENTS.md").read_text(encoding="utf-8"), edited)

    def test_own_rules_edit_survives_delivery_and_return(self):
        session, cwd = self.launch_with_rules()
        self.edit_rules(cwd)
        # Соседняя задача успела обновить те же правила: подготовка объединит обе правки.
        self.edit_rules(self.tasks.parent, old="Первое", new="Правка соседа")
        self.git("commit", "-am", "Правила соседа")
        self.task("TASK-042", "development")
        self.request_run("prepare", source=session)
        both = (cwd / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Правка соседа", both)
        self.assertEqual(self.resume_stopped(session, "prepared")["state"], "running")
        self.assertEqual(len(self.codex.sent), 2)
        # Остановка освободила место в очереди на интеграцию.
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""), ("delivered", "Доска запущена")):
            self.request_run(operation, text, session)
        self.codex.turn(session, self.state()["turn_id"], "completed")
        self.task("TASK-042", "testing")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")
        # Возврат: исполнитель правит принятые правила ещё раз, и ход снова прерывают.
        self.command("return", "TASK-042", "Уточни команду", "--request-id", "return-1")
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 3, self.state())
        self.task("TASK-042", "development")
        edited = self.edit_rules(cwd, old="Команда из задачи", new="Уточнённая команда")
        self.assertEqual(self.resume_stopped(session, "after-return")["state"], "running")
        self.assertEqual([to for to, _ in self.codex.sent], [session] * 4)
        self.assertEqual((cwd / "AGENTS.md").read_text(encoding="utf-8"), edited)

    def read(self, folder, name="AGENTS.md"):
        return (folder / name).read_text(encoding="utf-8")

    def updates(self):
        return [item["text"] for item in self.dispatch_history()["events"] if item["kind"] == "environment_updated"]

    def deliver(self, session):
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""), ("delivered", "Доска запущена")):
            self.request_run(operation, text, session)

    def hand_over(self, session):
        self.task("TASK-042", "development")
        self.deliver(session)
        self.codex.turn(session, self.state()["turn_id"], "completed")
        self.task("TASK-042", "testing")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")

    def task_changes(self):
        """Файлы, которые коммит сдачи добавил к ветке проекта."""
        return self.git("diff", "--name-only", "dev^", "dev").splitlines()

    def test_returned_copy_gets_new_rules_and_executor_rereads_them(self):
        session, cwd = self.launch_with_rules()
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        self.hand_over(session)
        fresh = self.edit_rules(self.tasks.parent)
        self.git("commit", "-am", "Новые правила")
        self.command("return", "TASK-042", "Уточни текст", "--request-id", "return-1")
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2, self.state())
        self.assertEqual(self.read(cwd), fresh)
        self.assertEqual(self.read(cwd, "message.txt"), "правка задачи\n")
        self.assertEqual(self.updates(), ["Taskmark обновил в рабочей копии файлы из основной папки: AGENTS.md."])
        self.assertIn(self.updates()[0], json.dumps(self.command("status", "TASK-042"), ensure_ascii=False))
        prompt = self.codex.sent[1][1]
        self.assertIn(self.updates()[0] + "\nПеречитай эти файлы целиком", prompt)
        # Правила больше не менялись: следующее сообщение указания не повторяет.
        self.task("TASK-042", "development")
        self.assertEqual(self.resume_stopped(session, "again")["state"], "running")
        self.assertNotIn("Перечитай эти файлы", self.codex.sent[2][1])
        self.assertEqual(len(self.updates()), 1)
        (cwd / "message.txt").write_text("доработка\n", encoding="utf-8")
        self.deliver(session)
        self.assertEqual(self.task_changes(), ["message.txt"])

    def test_outdated_rules_update_after_stop_pause_and_question(self):
        session, cwd = self.launch_with_rules()
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")

        def refreshed(step):
            self.assertEqual(len(self.codex.sent), step, self.state())
            self.assertEqual({name: self.read(cwd, name) for name in self.rules},
                             {name: self.read(self.tasks.parent, name) for name in self.rules})
            self.assertIn("Перечитай эти файлы", self.codex.sent[-1][1])
            self.assertEqual(self.read(cwd, "message.txt"), "правка задачи\n")

        self.edit_rules(self.tasks.parent, new="После остановки")
        self.assertEqual(self.resume_stopped(session, "stopped")["state"], "running")
        refreshed(2)

        self.pause()
        self.codex.turn(session, self.state()["turn_id"], "completed")
        self.worker.tick()
        self.edit_rules(self.tasks.parent, "CLAUDE.md", new="После паузы")
        self.pause(None)
        self.tick_queue()
        refreshed(3)

        self.codex.turn(session, self.state()["turn_id"], "completed")
        target = self.open_reply_target(session)
        self.edit_rules(self.tasks.parent, old="После остановки", new="После вопроса")
        self.send_reply(target)
        self.tick_queue()
        refreshed(4)
        self.assertIn("Берём синий", self.codex.sent[-1][1])
        self.assertEqual({to for to, _ in self.codex.sent}, {session})

    def test_outdated_rules_update_after_limit(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session, cwd = self.launch_with_rules()
            self.codex.turn(session, "first", "failed")
            self.codex.threads[session]["turns"][-1]["error"] = {
                "codexErrorInfo": "usageLimitExceeded", "resetsAt": 1200}
            self.codex.rate_limits = lambda: {"rateLimits": {"primary": {"usedPercent": 0}}}
            self.worker.tick()
            fresh = self.edit_rules(self.tasks.parent)
            clock.return_value = 1200
            self.worker.tick()
            self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2, self.state())
        self.assertEqual(self.read(cwd), fresh)
        self.assertIn("Перечитай эти файлы", self.codex.sent[1][1])

    def test_lost_confirmation_after_update_is_not_sent_twice(self):
        session, cwd = self.launch_with_rules()
        self.edit_rules(self.tasks.parent)
        self.codex.lose_response = True
        self.resume_stopped(session, "lost")
        self.codex.lose_response = False
        self.tick_queue()
        self.assertEqual(self.state()["state"], "running")
        self.assertEqual(len(self.codex.sent), 2)

    def test_uncommitted_and_cancelled_rules_stay_out_of_the_task_commit(self):
        session, cwd = self.launch_with_rules()
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        fresh = self.edit_rules(self.tasks.parent, old="Первое", new="Из баннера")
        self.assertEqual(self.resume_stopped(session, "banner")["state"], "running")
        self.assertEqual(self.read(cwd), fresh)
        self.task("TASK-042", "development")
        self.request_run("prepare", source=session)
        self.request_run("checked", "Проверено", session)
        with self.assertRaisesRegex(HTTPException, "незакоммиченные правки"):
            self.request_run("integrate", source=session)
        # Обновление передумали применять: в коммит задачи оно не просочилось.
        self.git("restore", "AGENTS.md")
        self.request_run("integrate", source=session)
        self.assertEqual(self.task_changes(), ["message.txt"])
        self.assertEqual(self.git("show", "dev:AGENTS.md"), self.rules["AGENTS.md"].strip())

    def deliver_own_lines(self, take_update):
        session, cwd = self.launch_with_rules()
        self.edit_rules(self.tasks.parent, old="Первое", new="Из баннера")
        self.resume_stopped(session, "banner")
        self.edit_rules(cwd)
        # Своя правка поверх обновления продолжению не мешает.
        self.assertEqual(self.resume_stopped(session, "own")["state"], "running")
        self.assertEqual(len(self.codex.sent), 3, self.state())
        self.git(*take_update)
        self.task("TASK-042", "development")
        self.deliver(session)
        changed = [line for line in self.git("diff", "-U0", "dev^", "dev").splitlines()
                   if line[0] in "+-" and line[:3] not in ("+++", "---")]
        self.assertEqual(changed, ["-Последнее", "+Команда из задачи"])

    def test_only_own_lines_of_an_updated_file_reach_the_task_commit(self):
        self.deliver_own_lines(("restore", "AGENTS.md"))

    def test_only_own_lines_reach_the_task_commit_after_the_update_is_committed(self):
        self.deliver_own_lines(("commit", "-am", "Новые правила"))

    def test_conflict_keeps_transferred_rules_out_of_the_result(self):
        session, cwd = self.launch_with_rules()
        self.edit_rules(self.tasks.parent, old="Первое", new="Из баннера")
        self.resume_stopped(session, "banner")
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        self.git("restore", "AGENTS.md")
        (self.tasks.parent / "message.txt").write_text("правка соседа\n", encoding="utf-8")
        self.git("commit", "-am", "Сосед")
        self.task("TASK-042", "development")
        answer = self.request_run("prepare", source=session)
        self.assertEqual(answer["workspace"]["phase"], "delivery_conflict")
        (cwd / "message.txt").write_text("обе правки\n", encoding="utf-8")
        self.deliver(session)
        self.assertEqual(self.task_changes(), ["message.txt"])

    def test_cancelled_task_with_transferred_rules_is_cleaned(self):
        session, cwd = self.launch_with_rules()
        self.edit_rules(self.tasks.parent)
        self.resume_stopped(session, "banner")
        self.codex.turn(session, self.state()["turn_id"], "completed")
        self.worker.tick()
        self.cancel_fixture()
        self.tick_queue()
        self.assertFalse(cwd.exists(), self.command("status", "TASK-042"))

    def test_local_return_updates_rules(self):
        session, cwd = self.launch_with_rules()
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        self.hand_over(session)
        fresh = self.edit_rules(self.tasks.parent)
        self.git("commit", "-am", "Новые правила")
        returned = self.request_run(local=True, source="other-chat")
        self.assertEqual(returned["route"], "local")
        self.assertIn("AGENTS.md", returned["guidance"])
        self.assertEqual(self.read(cwd), fresh)
        self.assertEqual(len(self.updates()), 1)

    def test_tracked_environment_follows_the_banner(self):
        root = self.tasks.parent
        self.enable()
        api.api_scaffold(api.ScaffoldIn(harnesses={"codex": True}))
        for folder in (root, root / ".codex"):
            (folder / ".gitignore").write_text("/tasks/\n" if folder == root else "", encoding="utf-8")
        skill = ".codex/skills/start-task/SKILL.md"
        new = ".codex/skills/fix-task/SKILL.md"
        gone = ".codex/skills/write-vault/SKILL.md"
        hook = next((root / ".codex/hooks").glob("*.py")).relative_to(root).as_posix()
        actual = {name: (root / name).read_bytes() for name in (skill, new, hook, ".codex/hooks.json")}
        # Копия создаётся от версии до баннера: старые навык и хук, лишний навык, нет регистрации.
        self.git("add", "-A")
        self.git("commit", "-m", "Окружение в Git")
        self.request_run(text="Возьми TASK-042")
        self.worker.tick()
        session, cwd = self.state()["session_id"], Path(self.state()["cwd"])
        self.assertFalse((cwd / ".codex/skills").is_symlink())
        for name in (skill, hook):
            (cwd / name).write_text("старая версия\n", encoding="utf-8")
        (cwd / ".codex/hooks.json").write_text("{}\n", encoding="utf-8")
        (cwd / new).unlink()
        (cwd / gone).parent.mkdir(exist_ok=True)
        (cwd / gone).write_text("лишний навык\n", encoding="utf-8")
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-m", "Версия до баннера", cwd=cwd)
        old = self.git("rev-parse", "HEAD", cwd=cwd)
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_workspaces SET base = ?", (old,))
        self.git("reset", "--mixed", old)
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")

        self.assertEqual(self.resume_stopped(session, "banner")["state"], "running", self.state())
        for name, content in actual.items():
            self.assertEqual((cwd / name).read_bytes(), content, name)
        self.assertFalse((cwd / gone).exists())
        for name in (*actual, gone):
            self.assertIn(name, self.updates()[0])
            self.assertIn(name, self.codex.sent[-1][1])
        self.git("add", "-A")
        self.git("commit", "-m", "Баннер")
        self.task("TASK-042", "development")
        self.deliver(session)
        self.assertEqual(self.task_changes(), ["message.txt"])

        # Навык изменили обе стороны: правки целы, ход остановлен.
        self.codex.turn(session, self.state()["turn_id"], "completed")
        self.task("TASK-042", "testing")
        self.worker.tick()
        self.command("return", "TASK-042", "Ещё", "--request-id", "return-skill")
        self.worker.tick()
        self.task("TASK-042", "development")
        with (cwd / skill).open("a", encoding="utf-8") as stream:
            stream.write("\nправка задачи\n")
        edited = self.read(cwd, skill)
        sent = len(self.codex.sent)
        self.assertEqual(self.resume_stopped(session, "own-skill")["state"], "running")
        self.assertEqual(len(self.codex.sent), sent + 1)
        with patch.object(dispatch.dispatch_git.scaffold, "environment_issues", return_value=[]):
            with (root / skill).open("a", encoding="utf-8") as stream:
                stream.write("\nправка проекта\n")
            shown = json.dumps(self.resume_stopped(session, "both-skill"), ensure_ascii=False)
        self.assertIn(f"Изменились и в задаче, и в основной папке: {skill}.", shown)
        self.assertEqual(len(self.codex.sent), sent + 1)
        self.assertEqual(self.read(cwd, skill), edited)

    def test_delivered_result_is_not_updated(self):
        session, cwd = self.launch_with_rules()
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        self.hand_over(session)
        self.edit_rules(self.tasks.parent)
        self.git("commit", "-am", "Новые правила")
        self.tick_queue()
        self.assertEqual(self.read(cwd), self.rules["AGENTS.md"])
        self.assertEqual(self.updates(), [])

    def test_open_conflict_names_outdated_files_without_banners(self):
        session, cwd = self.launch_with_rules()
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        (self.tasks.parent / "message.txt").write_text("правка соседа\n", encoding="utf-8")
        self.git("commit", "-am", "Сосед")
        self.task("TASK-042", "development")
        self.request_run("prepare", source=session)
        self.edit_rules(self.tasks.parent)
        # Панель диспетчера показывает причину и не отправляет к баннерам.
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.request_run("refresh", request_id="refresh-stale")
        self.worker.tick()
        event = [item for item in self.dispatch_history()["events"] if item["kind"] == "blocked"][-1]
        self.assertIn("Устарели в рабочей папке: AGENTS.md.", event["details"])
        self.assertNotIn("CLAUDE.md", event["details"])
        self.assertNotIn("баннер", (event["action"] + event["details"]).lower())
        self.assertEqual(len(self.codex.sent), 1)
        self.assertEqual(self.read(cwd), self.rules["AGENTS.md"])
        self.assertEqual(self.updates(), [])

    def test_rules_changed_on_both_sides_continue_after_merge(self):
        session, cwd = self.launch_with_rules()
        edited = self.edit_rules(cwd)
        self.edit_rules(self.tasks.parent, new="Правка проекта")
        self.git("commit", "-am", "Новые правила")
        shown = json.dumps(self.resume_stopped(session, "both"), ensure_ascii=False)
        self.assertEqual(len(self.codex.sent), 1)
        self.assertIn("Изменились и в задаче, и в основной папке: AGENTS.md.", shown)
        self.assertIn("«dev»", shown)
        self.assertNotIn("баннер", shown.lower())
        self.assertEqual((cwd / "AGENTS.md").read_text(encoding="utf-8"), edited)
        # Следующий шаг из сообщения: коммит в ветке задачи и слияние с разбором конфликта.
        self.git("commit", "-am", "Правка задачи", cwd=cwd)
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "dev", cwd=cwd)
        merged = self.rules["AGENTS.md"].replace("Последнее", "Правка проекта и команда из задачи")
        (cwd / "AGENTS.md").write_text(merged, encoding="utf-8")
        self.git("commit", "-am", "Слияние", cwd=cwd)
        self.command("resume", "TASK-042", "--request-id", "merged")
        self.worker.tick()
        self.assertEqual([to for to, _ in self.codex.sent], [session, session], self.state())
        # Сдача не заставляет разбирать тот же конфликт второй раз.
        self.task("TASK-042", "development")
        self.assertEqual(self.request_run("prepare", source=session)["workspace"]["phase"], "prepared")
        self.assertEqual((cwd / "AGENTS.md").read_text(encoding="utf-8"), merged)

    def test_own_rules_edit_survives_mode_switch(self):
        self.deployed_codex()
        self.worker.tick()
        session, cwd = self.state()["session_id"], Path(self.state()["cwd"])
        with (cwd / "AGENTS.md").open("a", encoding="utf-8") as stream:
            stream.write("\nКоманда из задачи\n")
        edited = (cwd / "AGENTS.md").read_bytes()
        self.disable()
        for item in api.api_agentic_stale()["items"]:
            api.api_agentic_resolve(api.ResolveIn(part=item["part"], name=item["name"], action="template"))
        self.assertEqual(self.resume_stopped(session, "mode")["state"], "running")
        self.assertEqual([to for to, _ in self.codex.sent], [session, session])
        self.assertEqual((cwd / "AGENTS.md").read_bytes(), edited)

    def test_missing_skill_before_launch(self):
        self.deployed_codex()
        (self.tasks.parent / ".codex/skills/start-task/SKILL.md").unlink()
        self.worker.tick()
        self.assertFalse(self.codex.sent)
        self.assertIn("start-task", self.state()["detail"])
        self.assertIn("Примените обновление в баннере на доске.", self.state()["detail"])

    def test_stale_rules_after_switch(self):
        api.api_scaffold(api.ScaffoldIn(harnesses={"codex": True}))
        rules = self.tasks.parent / "AGENTS.md"
        original = rules.read_bytes()
        self.git("add", "AGENTS.md")
        self.git("commit", "-m", "Локальные правила")
        self.enable()
        api.api_scaffold(api.ScaffoldIn(parts=["skills"]))
        self.request_run(text="Возьми TASK-042")
        self.worker.tick()
        self.assertFalse(self.codex.sent)
        self.assertIn("AGENTS.md", self.state()["detail"])
        self.assertEqual(rules.read_bytes(), original)

    def launch(self):
        self.enable()
        self.request_run(text="Возьми TASK-042")
        self.worker.tick()
        return self.state()["session_id"]

    def command(self, *args, source="sender"):
        return json.loads(self.run_script("dispatch", *args, source=source))

    def run_script(self, *args, source="sender", expected_exit=0, environment=None,
                   script=STATUS_SCRIPT):
        stdout = StringIO()

        def send(request, timeout):
            task_id = request.full_url.rsplit("/", 1)[-1]
            data = json.loads(request.data)
            if request.full_url.endswith("/transfer"):
                result = api.api_dispatch_transfer(api.TransferIn(**data), self.request)
            elif request.full_url.endswith("/queue/control"):
                result = api.api_dispatch_queue(api.DispatchQueueIn(**data), self.request)
            else:
                result = api.api_dispatch_request(task_id, api.DispatchIn(**data), self.request)
            return BytesIO(json.dumps(result, ensure_ascii=False).encode("utf-8"))

        with ExitStack() as context:
            context.enter_context(redirect_stdout(stdout))
            context.enter_context(patch.object(sys, "argv",
                [str(script), *args, "--tasks-dir", str(self.tasks)]))
            context.enter_context(patch.object(Path, "home", return_value=self.home))
            context.enter_context(patch.dict(os.environ, {
                "CODEX_SESSION_ID": "", "CODEX_THREAD_ID": source, "CLAUDECODE": "",
                "CLAUDE_CODE_SESSION_ID": "", "OPENCODE_SESSION_ID": "", "TASKMARK_EXECUTOR": "",
                **(environment or {}),
            }))
            context.enter_context(patch("urllib.request.urlopen", send))
            try:
                run_main(script)
            except SystemExit as result:
                self.assertEqual(result.code, expected_exit)
        return stdout.getvalue()

    def test_command_refuses_unsupported_harnesses_before_start(self):
        self.enable()
        self.queue_board("TASK-042")
        card = self.tasks / "TASK-042-fixture.md"
        board = self.tasks / "board.md"
        root = self.tasks.parent
        before = (card.read_bytes(), board.read_bytes(), self.git("status", "--porcelain", cwd=root))
        worktrees = self.git("worktree", "list", "--porcelain", cwd=root)
        self.assertIsNone(self.state())

        for harness, name in (("opencode", "OpenCode"),):
            for options in ((), ("--local",)):
                with self.subTest(harness=harness, options=options):
                    stderr = StringIO()
                    with redirect_stderr(stderr):
                        output = self.run_script("dispatch", "start", "TASK-042", "--harness",
                                                 harness, *options, expected_exit=1)
                    self.assertEqual(output, "")
                    self.assertIn(name, stderr.getvalue())
                    self.assertIn("Откройте Codex", stderr.getvalue())
                    self.assertIn("Claude Code либо выключите автономный режим и повторите поручение", stderr.getvalue())
                    self.assertEqual(
                        (card.read_bytes(), board.read_bytes(), self.git("status", "--porcelain", cwd=root)),
                        before,
                    )
                    self.assertIsNone(self.state())
                    self.assertIsNone(self.request_run("status")["workspace"])
                    self.assertEqual(self.git("worktree", "list", "--porcelain", cwd=root), worktrees)

    def test_command_allows_unsupported_harnesses_when_autonomy_is_off(self):
        config.save_project_config(self.tasks, {"autonomy_enabled": False})
        for harness in ("claude", "opencode"):
            with self.subTest(harness=harness):
                self.assertEqual(self.command("start", "TASK-042", "--harness", harness),
                                 {"route": "local"})
        self.assertIsNone(self.state())
        self.assertIsNone(self.request_run("status")["workspace"])

    def test_enabling_autonomy_in_an_open_session_blocks_direct_start(self):
        config.save_project_config(self.tasks, {"autonomy_enabled": False})
        api.api_scaffold(api.ScaffoldIn(harnesses={"claude": True, "opencode": True},
                                        parts=["skills", "rules", "status_script"]))
        script = self.tasks / "set_status.py"
        card = self.task("TASK-042", "backlog", "type: discussion\n")
        self.queue_board()
        board = self.tasks / "board.md"
        board.write_text(
            "## Backlog\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n\n"
            + board.read_text(encoding="utf-8"), encoding="utf-8",
        )
        root = self.tasks.parent
        worktrees = self.git("worktree", "list", "--porcelain", cwd=root)
        before = (card.read_bytes(), board.read_bytes())
        environments = (
            ({"OPENCODE_SESSION_ID": "ses-42"}, "OpenCode"),
            ({}, "этой среды"),
        )
        for environment, name in environments:
            with self.subTest(name=name, autonomy=False):
                reply = json.loads(self.run_script("--list", source="", environment=environment,
                                                   script=script))
                self.assertEqual(reply["start_route"]["route"], "local")

        self.enable()
        api.api_scaffold(api.ScaffoldIn(parts=["skills", "rules", "status_script"]))
        for environment, name in environments:
            with self.subTest(name=name, autonomy=True):
                stderr = StringIO()
                with redirect_stderr(stderr):
                    self.run_script("TASK-042", "development", "--via", "start-task",
                                    "--agent", "Codex", "--size", "M", source="",
                                    environment=environment, expected_exit=1, script=script)
                    self.run_script("dispatch", "start", "TASK-042", source="",
                                    environment=environment, expected_exit=1, script=script)
                self.assertIn(name, stderr.getvalue())
                self.assertIn("Откройте Codex", stderr.getvalue())
                for args in (("--list",), ("--targets", "TASK-042")):
                    reply = json.loads(self.run_script(*args, source="", environment=environment,
                                                       script=script))
                    self.assertEqual(reply["start_route"]["route"], "blocked")
                    self.assertIn(name, reply["start_route"]["guidance"])
                self.assertEqual((card.read_bytes(), board.read_bytes()), before)
                self.assertIsNone(self.state())
                self.assertIsNone(self.request_run("status")["workspace"])
                self.assertEqual(self.git("worktree", "list", "--porcelain", cwd=root), worktrees)

    def test_transition_uses_configured_start_and_refuses_inherited_codex_context(self):
        cfg = config.load_project_config(self.tasks)
        config.save_project_config(self.tasks, {
            "autonomy_enabled": True, "actions": {**cfg["actions"], "start": "testing"},
        })
        self.queue_board("TASK-042")
        stderr = StringIO()
        with redirect_stderr(stderr):
            self.run_script("TASK-042", "testing", "--via", "start-task",
                            environment={"OPENCODE_SESSION_ID": "ses-42"}, expected_exit=1)
        self.assertIn("OpenCode", stderr.getvalue())
        self.assertEqual(self.task_status("TASK-042"), "todo")

    def test_direct_command_preserves_manual_returns_and_disabled_mode(self):
        self.enable()
        self.queue_board("TASK-042", "TASK-041")
        self.run_script("TASK-042", "development", "--manual", "ручной перевод", source="")
        self.run_script("TASK-042", "testing", "--via", "handoff-task", source="")
        self.run_script("TASK-042", "development", "--via", "fix-task", source="")
        self.assertEqual(self.task_status("TASK-042"), "development")
        config.save_project_config(self.tasks, {"autonomy_enabled": False})
        self.run_script("TASK-041", "development", "--via", "start-task", source="",
                        environment={"OPENCODE_SESSION_ID": "ses-41"})
        self.assertEqual(self.task_status("TASK-041"), "development")

    def test_agent_notes_distinguish_dispatch_roles_for_same_model(self):
        executor = self.launch()
        self.queue_board("TASK-042")
        self.run_script("TASK-042", "--note", "поручил", "--agent", "Codex", source="sender")
        self.run_script("TASK-042", "development", "--via", "start-task",
                        "--note", "начал работу", "--agent", "Codex", source=executor)

        card = self.tasks / "TASK-042-fixture.md"
        notes = card.read_text(encoding="utf-8").split("## Комментарии\n", 1)[1]
        self.assertIn(" · Codex (ведущий, автономный режим включён) · поручил\n", notes)
        self.assertIn(" · Codex (исполнитель, автономный режим включён) · начал работу\n", notes)
        self.assertIn(" · скрипт (Codex, исполнитель, автономный режим включён) · To Do → Development\n", notes)

    def test_user_decision_is_signed_apart_from_the_agent_who_recorded_it(self):
        executor = self.launch()
        decision = "давай пока автоматические"
        for source in (executor, "sender", "other"):
            self.run_script("TASK-042", "--note", decision, "--from-user", "--agent", "Codex", source=source)

        card = self.tasks / "TASK-042-fixture.md"
        notes = card.read_text(encoding="utf-8").split("## Комментарии\n", 1)[1]
        for role in ("исполнитель, ", "ведущий, ", ""):
            self.assertIn(f" · решение пользователя (записал Codex, {role}автономный режим включён) · {decision}\n", notes)
        panel = [event["text"] for event in api.api_dispatch_overview()["projects"][0]["runs"][0]["events"]]
        self.assertIn(f"Решение пользователя: {decision}", panel)

        target = self.open_reply_target(executor)
        self.request_run("resolve", decision, executor, question_id=target["question_id"],
                         question_version=target["question_version"])
        self.assertIsNone(self.state()["question"])

    def test_from_user_needs_a_note(self):
        self.task("TASK-042")
        self.run_script("TASK-042", "development", "--from-user", "--agent", "Codex", expected_exit=2)
        self.assertEqual(self.task_status("TASK-042"), "todo")

    def test_agent_notes_keep_role_and_capture_mode_after_switch(self):
        executor = self.launch()
        self.run_script("TASK-042", "--note", "до переключения", "--agent", "Codex", source=executor)
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.run_script("TASK-042", "--note", "после переключения", "--agent", "Codex", source=executor)

        card = self.tasks / "TASK-042-fixture.md"
        notes = card.read_text(encoding="utf-8").split("## Комментарии\n", 1)[1]
        self.assertIn(" · Codex (исполнитель, автономный режим включён) · до переключения\n", notes)
        self.assertIn(" · Codex (исполнитель, автономный режим выключен) · после переключения\n", notes)

    def test_agent_notes_outside_dispatch_show_only_project_mode(self):
        executor = self.launch()
        for enabled, label in ((True, "включён"), (False, "выключен")):
            with self.subTest(enabled=enabled):
                api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": enabled}))
                self.run_script("TASK-042", "--note", "другой чат", "--agent", "Codex", source="other")
                self.run_script("TASK-041", "--note", "другая задача", "--agent", "Codex", source=executor)

                with_run = self.tasks / "TASK-042-fixture.md"
                without_run = self.tasks / "TASK-041-fixture.md"
                self.assertIn(f" · Codex (автономный режим {label}) · другой чат\n",
                              with_run.read_text(encoding="utf-8"))
                self.assertIn(f" · Codex (автономный режим {label}) · другая задача\n",
                              without_run.read_text(encoding="utf-8"))

    def test_agent_transitions_keep_script_source_roles_and_mode(self):
        executor = self.launch()
        self.queue_board("TASK-042")
        model = "Codex (GPT-6)"
        self.run_script("TASK-042", "development", "--via", "start-task", "--agent", model)
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.run_script("TASK-042", "todo", "--agent", model, source=executor)

        card = self.tasks / "TASK-042-fixture.md"
        notes = card.read_text(encoding="utf-8").split("## Комментарии\n", 1)[1]
        self.assertIn(f" · скрипт ({model}, ведущий, автономный режим включён) · To Do → Development\n", notes)
        self.assertIn(f" · скрипт ({model}, исполнитель, автономный режим выключен) · Development → To Do\n", notes)

    def test_agent_transition_outside_dispatch_keeps_script_source_and_mode(self):
        self.enable()
        self.queue_board("TASK-042")
        self.run_script("TASK-042", "development", "--via", "start-task", "--agent", "Codex")

        card = self.tasks / "TASK-042-fixture.md"
        notes = card.read_text(encoding="utf-8").split("## Комментарии\n", 1)[1]
        self.assertIn(" · скрипт (Codex, автономный режим включён) · To Do → Development\n", notes)

    def test_board_move_preserves_legacy_transition_and_uses_board_source(self):
        self.enable()
        self.queue_board("TASK-042")
        board = self.tasks / "board.md"
        board.write_text("## Backlog\n\n_(нет)_\n\n" + board.read_text(encoding="utf-8"), encoding="utf-8")
        card = self.tasks / "TASK-042-fixture.md"
        old = "- **2026-07-30 01:26** · скрипт (Codex (GPT-6)) · Backlog → To Do"
        with card.open("a", encoding="utf-8") as file:
            file.write(f"\n{old}\n")

        result = api.api_move("TASK-042", api.MoveIn(to_section="Development"))

        self.assertTrue(result["ok"])
        notes = card.read_text(encoding="utf-8").split("## Комментарии\n", 1)[1].strip().splitlines()
        self.assertEqual(len(notes), 2)
        self.assertEqual(notes[0], old)
        self.assertTrue(notes[1].endswith(" · доска · To Do → Development"), notes[1])

    def test_local_environment_preserves_release_and_assignee(self):
        release = next(preset for preset in PRESETS if preset["name"] == "С релизами")
        api.api_save_config(api.ConfigIn(updates={
            "pipeline": release["pipeline"], "actions": release["actions"],
            "integration_branch": "dev", "assignee_statuses": ["testing"],
        }))
        root = self.tasks.parent
        for harness, rules in (("claude", "CLAUDE.md"), ("codex", "AGENTS.md"),
                               ("opencode", "AGENTS.md")):
            with self.subTest(harness=harness):
                api.api_scaffold(api.ScaffoldIn(harnesses={harness: True}, parts=[
                    "board", "skills", "rules", "commands",
                ]))
                rules_text = (root / rules).read_text(encoding="utf-8")
                self.assertNotIn("dispatch queue", rules_text)
                if harness == "opencode":
                    self.assertIn(f"dispatch start TASK-NNN --harness {harness}", rules_text)
                self.assertNotIn("выделенной рабочей копии", rules_text)
                self.assertIn("Состояние обычной задачи", rules_text)
                self.assertIn("integration_branch", rules_text)
                for skill, cue in DISPATCH_SKILLS.items():
                    path = root / f".{harness}" / "skills" / skill / "SKILL.md"
                    content = path.read_text(encoding="utf-8")
                    self.assertNotIn(cue, content)
                    if skill in {"start-task", "fix-task", "finalize-task"}:
                        self.assertIn("integration_branch", content)
                    if skill in {"handoff-task", "finalize-task"}:
                        self.assertIn('--assignee "Имя"', content)
                if harness == "opencode":
                    for skill in DISPATCH_SKILLS:
                        command = root / ".opencode" / "commands" / f"{skill}.md"
                        self.assertIn(skill, command.read_text(encoding="utf-8"))
        targets = json.loads(self.run_script("--targets", "TASK-042", source=""))
        testing = next(stage for stage in targets["pipeline"] if stage["key"] == "testing")
        self.assertTrue(testing["assignee"])
        self.assertEqual(targets["integration_branch"], "dev")
        self.assertNotIn("workspace", targets)

    def test_switching_autonomy_offers_updates_in_both_directions(self):
        self.enable()
        api.api_scaffold(api.ScaffoldIn(harnesses={"claude": True, "codex": True, "opencode": True}))
        root = self.tasks.parent
        rules = ("AGENTS.md", "CLAUDE.md")
        skills = tuple(f"{prefix}{skill}" for prefix in ("", "codex/") for skill in DISPATCH_SKILLS)
        expected = {("rules", name) for name in rules} | {("skills", name) for name in skills}

        def banner():
            return {(item["part"], item["name"]) for item in api.api_agentic_stale()["items"]
                    if item["part"] in {"rules", "skills"}}

        def task_instructions():
            files = [root / name for name in rules]
            files.extend(root / f".{harness}" / "skills" / skill / "SKILL.md"
                         for harness in ("claude", "codex") for skill in DISPATCH_SKILLS)
            return [file.read_text(encoding="utf-8") for file in files]

        self.assertEqual(banner(), set())
        initial = task_instructions()
        self.assertTrue(all("<!-- autonomy -->" in text for text in initial))
        self.assertFalse(any("<!-- release -->" in text for text in initial))
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                before = task_instructions()
                api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": enabled}))
                report = api.api_board()["report"]
                codes = {item["code"] for item in report["degraded"]}
                self.assertTrue({"outdated_rules", "outdated_skills"} <= codes, codes)
                self.assertEqual(banner(), expected)
                self.assertEqual(task_instructions(), before)
                for part, name in sorted(expected):
                    api.api_agentic_resolve(api.ResolveIn(part=part, name=name, action="template"))
                updated = task_instructions()
                for text in updated:
                    self.assertEqual("<!-- autonomy -->" in text, enabled)
                self.assertEqual(banner(), set())
        self.assertEqual(task_instructions(), initial)

    def test_project_opt_in_starts_one_worker_and_restarts(self):
        self.assertFalse(api.api_get_config()["autonomy_enabled"])
        dispatch.process.reconcile()
        self.popen.assert_not_called()
        self.assertTrue(self.enable()["config"]["autonomy_enabled"])
        registry.activate_project("второй")
        self.assertFalse(api.api_get_config()["autonomy_enabled"])
        self.enable()
        self.popen.assert_called_once()
        self.assertIsNotNone(dispatch.process.child)
        dispatch.process.stop()
        dispatch.process.reconcile()
        self.assertEqual(self.popen.call_count, 2)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.tasks.parent, check=True,
                              capture_output=True, encoding="utf-8").stdout.strip()

    def test_git_does_not_read_dispatchers_open_stdin(self):
        executable = Path(sys.executable)
        if os.name == "nt":
            executable = executable.with_name("pythonw.exe")
        script = """
import sys
from pathlib import Path
from backend.dispatch_git import git, value

root = Path(sys.argv[1])
print(value(root, "hash-object", "--stdin"))
print(git(root, "hash-object", "--stdin", data="payload").stdout.strip())
"""
        expected = []
        sample = self.home / "git-input"
        for data in (b"", b"payload"):
            sample.write_bytes(data)
            expected.append(self.git("hash-object", str(sample)))

        with subprocess.Popen([str(executable), "-c", script, str(self.tasks.parent)],
                              cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") as child:
            try:
                # Служебный канал остаётся открытым, пока Git отвечает.
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate(timeout=10)
                self.fail("Git ожидает закрытия служебного stdin диспетчера.")
            output, error = child.communicate()
        self.assertEqual(child.returncode, 0, error)
        self.assertEqual(output.splitlines(), expected)

    def test_sequential_assignments_and_local_launch_use_separate_worktrees(self):
        session = self.launch()
        first = Path(self.state()["cwd"])
        (first / "message.txt").write_text("первое поручение\n", encoding="utf-8")
        self.request_run("checked", "Проверки прошли", source=session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        (self.tasks.parent / "message.txt").write_text("ручные правки\n", encoding="utf-8")
        local = self.command("start", "TASK-041", "--local", source="other-chat")
        other = Path(local["cwd"])
        self.assertNotEqual(first, other)
        self.assertEqual((other / "message.txt").read_text(encoding="utf-8"), "исходный файл\n")
        self.assertEqual((first / "message.txt").read_text(encoding="utf-8"), "первое поручение\n")
        self.assertEqual((other / "tasks").resolve(), self.tasks.resolve())
        self.assertEqual((self.tasks.parent / "message.txt").read_text(encoding="utf-8"), "ручные правки\n")

    def test_acceptance_integrates_only_the_reviewed_task(self):
        session = self.launch()
        first = Path(self.state()["cwd"])
        (first / "message.txt").write_text("проверенная правка\n", encoding="utf-8")
        self.request_run("checked", "Проверки прошли", source=session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.command("start", "TASK-041", "Возьми TASK-041", source="second-chat")
        other = Path(self.request_run("status", task_id="TASK-041")["dispatch"]["cwd"])
        (other / "message.txt").write_text("другая задача\n", encoding="utf-8")
        self.request_run("accept", "Проверено")
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(self.git("show", "dev:message.txt"), "проверенная правка")
        self.assertEqual((other / "message.txt").read_text(encoding="utf-8"), "другая задача\n")
        self.assertIn(self.git("rev-parse", "--short=7", "dev"),
                      self.tasks.joinpath("TASK-042-fixture.md").read_text(encoding="utf-8"))
        self.assertFalse(first.exists())

    def test_delivery_checks_current_base_and_keeps_workspace_until_human_confirmation(self):
        session = self.launch()
        exclude = self.tasks.parent / ".git" / "info" / "exclude"
        with exclude.open("a", encoding="utf-8") as file:
            file.write("/AGENTS.md\n/.codex/\n")
        api.api_scaffold(api.ScaffoldIn(harnesses={"codex": True}))
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        api.api_scaffold(api.ScaffoldIn(parts=["skills", "rules"]))
        self.task("TASK-042", "development")
        (self.tasks / "board.md").write_text(
            "## Development\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n\n"
            "## Testing\n\n_(нет)_\n\n## Done\n\n_(нет)_\n", encoding="utf-8"
        )
        cwd = Path(self.request_run("status")["workspace"]["cwd"])
        targets = json.loads(self.run_script("--targets", "TASK-042", source=session))
        self.assertEqual(targets["workspace"]["cwd"], str(cwd))
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        (self.tasks.parent / "upstream.txt").write_text("из dev\n", encoding="utf-8")
        self.git("add", "upstream.txt")
        self.git("commit", "-m", "Новая база")
        self.request_run("prepare", source=session)
        self.assertEqual((cwd / "upstream.txt").read_text(encoding="utf-8"), "из dev\n")
        with self.assertRaises(HTTPException):
            self.request_run("integrate", source=session)
        self.request_run("checked", "Объединённый результат проверен", source=session)
        self.assertEqual(self.git("status", "--short", "--untracked-files=all"), "")
        self.request_run("integrate", source=session)
        self.assertEqual(self.git("show", "dev:message.txt"), "правка задачи")
        self.assertEqual(self.task_status("TASK-042"), "development")
        self.assertIn(self.git("rev-parse", "--short=7", "dev"),
                      (self.tasks / "TASK-042-fixture.md").read_text(encoding="utf-8"))
        with self.assertRaisesRegex(HTTPException, "подготовьте рабочую версию"):
            self.run_script("TASK-042", "testing", "--via", "handoff-task", source=session)
        with self.assertRaises(HTTPException):
            self.request_run("cleanup", source="reviewer")
        self.request_run("delivered", "Билд в build/imagelib", source=session)
        self.run_script("TASK-042", "testing", "--via", "handoff-task", source=session)
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        status = self.request_run("status")
        report = "Объединённый результат проверен\nБилд в build/imagelib"
        self.assertEqual(status["dispatch"]["state"], "ready")
        self.assertEqual(status["dispatch"]["checks"], report)
        self.assertEqual(status["dispatch"]["events"][-1]["text"], report)
        self.assertEqual(status["workspace"]["detail"], "Билд в build/imagelib")
        self.assertTrue(cwd.exists())
        local = self.command("start", "TASK-041", "--local", source="other-chat")
        self.assertEqual(local, {"route": "local"})
        self.assertEqual((self.tasks.parent / "message.txt").read_text(encoding="utf-8"), "правка задачи\n")
        with self.assertRaisesRegex(HTTPException, "подтвердите в чате"):
            self.run_script("TASK-042", "done", "--via", "finalize-task", source="reviewer")
        targets = json.loads(self.run_script("--targets", "TASK-042", source="reviewer"))
        self.assertIn("dispatch confirm TASK-042", targets["workspace"]["guidance"])
        self.command("confirm", "TASK-042", "Проверил в билде")
        self.run_script("TASK-042", "done", "--via", "finalize-task", source="reviewer")
        targets = json.loads(self.run_script("--targets", "TASK-042", source="reviewer"))
        self.assertIn("dispatch cleanup TASK-042", targets["workspace"]["guidance"])
        self.command("cleanup", "TASK-042", source="reviewer")
        self.worker.tick()
        self.assertFalse(cwd.exists())

    def confirmed_workspace(self, check=None, *, resume=False):
        session = self.launch()
        if resume:
            self.codex.turn(session, "first", "interrupted")
            self.worker.tick()
            self.command("resume", "TASK-042", "--request-id", "before-cleanup")
            self.worker.tick()
            self.assertEqual(self.codex.sent[-1][0], session)
        workspace = self.command("status", "TASK-042")["workspace"]
        cwd = Path(workspace["cwd"])
        self.task("TASK-042", "development")
        (self.tasks / "board.md").write_text(
            "## Development\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n\n"
            "## Testing\n\n_(нет)_\n\n## Done\n\n_(нет)_\n", encoding="utf-8"
        )
        (cwd / "message.txt").write_text("принятая правка\n", encoding="utf-8")
        self.command("prepare", "TASK-042", source=session)
        if check is not None:
            check(cwd)
        self.command("checked", "TASK-042", "Проверено", source=session)
        self.command("integrate", "TASK-042", source=session)
        self.command("delivered", "TASK-042", "Доска запущена", source=session)
        self.run_script("TASK-042", "testing", "--via", "handoff-task", source=session)
        self.codex.turn(session, "turn-2" if resume else "first", "completed")
        self.worker.tick()
        self.command("confirm", "TASK-042", "Проверил в рабочей версии")
        self.run_script("TASK-042", "done", "--via", "finalize-task", source="reviewer")
        return cwd, workspace["branch"]

    @unittest.skipUnless(os.name == "nt", "Штатная приёмка с Git for Windows")
    def test_full_run_survives_preparation_until_foreign_changes_arrive(self):
        session = self.launch()
        cwd = Path(self.command("status", "TASK-042")["workspace"]["cwd"])
        self.task("TASK-042", "development")
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        trace = self.home / "trace"

        def full_run():
            result = subprocess.run(
                [sys.executable, str(STATUS_SCRIPT), "run-check", "--task", "TASK-042",
                 "--tasks-dir", str(self.tasks), "--",
                 sys.executable, "-c", f"open({str(trace)!r}, 'a').write('x')"],
                cwd=cwd, capture_output=True, encoding="utf-8", timeout=30,
                env={**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home)})
            self.assertEqual(result.returncode, 0, result.stderr)
            return len(trace.read_text())

        self.assertEqual(full_run(), 1)
        self.command("prepare", "TASK-042", source=session)
        self.assertEqual(full_run(), 1)
        self.command("checked", "TASK-042", "Проверено", source=session)

        (self.tasks.parent / "other.txt").write_text("чужая правка\n", encoding="utf-8")
        self.git("add", "other.txt")
        self.git("commit", "-m", "Соседняя задача")
        self.command("prepare", "TASK-042", source=session)
        self.assertTrue((cwd / "other.txt").exists())
        self.run_script("dispatch", "checked", "TASK-042", "Проверено", source=session, expected_exit=1)
        self.assertEqual(full_run(), 2)
        self.command("checked", "TASK-042", "Проверено", source=session)

    def test_project_checks_leave_workspace_ready_for_confirmed_cleanup(self):
        self.tasks = self.second
        registry.activate_project("второй")
        self.task("TASK-042")
        root = self.tasks.parent
        (root / ".gitignore").write_text("/tasks/\n/outbox/\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-m", "Исключения проекта")

        def check(cwd):
            # Подготовка и проверка этого проекта используют оболочку системы и свой каталог вывода.
            # Без командлетов: ради первого из них PowerShell перебирает все модули системы.
            project_command = ["powershell.exe", "-NoProfile", "-Command", (
                "$ErrorActionPreference = 'Stop'; [Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                "$base = if ($env:TASKMARK_CHECK_DIR) { $env:TASKMARK_CHECK_DIR } else { $PWD.Path }; "
                "$output = [IO.Directory]::CreateDirectory([IO.Path]::Combine($base, 'outbox')); "
                "$asset = [IO.Path]::Combine($output.FullName, 'prepared.index'); "
                "[IO.File]::WriteAllText($asset, [IO.File]::ReadAllText([IO.Path]::Combine($PWD.Path, 'message.txt'))); "
                "if (-not [IO.File]::ReadAllText($asset).Trim()) { exit 7 }; "
                "[Console]::WriteLine($output.FullName)"
            )] if os.name == "nt" else ["sh", "-c", (
                'set -e; output="${TASKMARK_CHECK_DIR:-$PWD}/outbox"; mkdir -p "$output"; '
                'cat message.txt > "$output/prepared.index"; test -s "$output/prepared.index" || exit 7; '
                'printf "%s\\n" "$output"'
            )]
            result = subprocess.run(
                [sys.executable, str(STATUS_SCRIPT), "run-check", "--", *project_command],
                cwd=cwd, capture_output=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            output = Path(result.stdout.strip())
            self.assertEqual(output.name, "outbox")
            self.assertFalse(output.is_relative_to(cwd))
            self.assertFalse(output.exists())

        cwd, branch = self.confirmed_workspace(check)
        accepted = self.git("rev-parse", "dev")
        self.command("cleanup", "TASK-042", source="reviewer")
        self.worker.tick()

        self.assertIsNone(self.command("status", "TASK-042")["workspace"]["detail"])
        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("branch", "--list", branch), "")
        self.assertEqual(self.git("rev-parse", "dev"), accepted)
        self.assertEqual(self.git("show", "dev:message.txt"), "принятая правка")
        self.assertTrue((self.tasks / "board.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Junction Git for Windows")
    def test_confirmed_cleanup_removes_worktree_with_shared_junction(self):
        cwd, branch = self.confirmed_workspace()
        # Общие карточки могут находиться в собственном репозитории.
        self.git("init", cwd=self.tasks)
        shared = cwd / "tasks"
        self.assertEqual(shared.lstat().st_reparse_tag, stat.IO_REPARSE_TAG_MOUNT_POINT)
        self.assertIn("!! tasks/", self.git("status", "--porcelain", "--ignored", cwd=cwd))
        accepted = self.git("rev-parse", "dev")

        self.command("cleanup", "TASK-042", source="reviewer")
        self.worker.tick()

        work = self.command("status", "TASK-042")["workspace"]
        self.assertIsNone(work["detail"])
        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("branch", "--list", branch), "")
        self.assertEqual(self.git("rev-parse", "dev"), accepted)
        self.assertEqual(self.git("show", "dev:message.txt"), "принятая правка")
        self.assertEqual(self.task_status("TASK-042"), "done")
        self.assertTrue((self.tasks / "board.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Junction Git for Windows")
    def test_confirmed_cleanup_preserves_local_files_and_replaced_junction(self):
        from _winapi import CreateJunction

        cwd, branch = self.confirmed_workspace()
        self.command("cleanup", "TASK-042", source="reviewer")

        def verify_preserved(path, detail):
            dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()
            self.assertIn(detail, self.command("status", "TASK-042")["workspace"]["detail"])
            self.assertEqual(path.read_text(encoding="utf-8"), "локальный файл")
            self.assertTrue(self.git("branch", "--list", branch))
            self.assertTrue((self.tasks / "board.md").is_file())

        ignored = cwd / "outbox" / "user-settings.txt"
        with (self.tasks.parent / ".git/info/exclude").open("a", encoding="utf-8") as file:
            file.write("/outbox/*.txt\n")
        ignored.parent.mkdir()
        ignored.write_text("локальный файл", encoding="utf-8")
        verify_preserved(ignored, "игнорируемые файлы")
        detail = self.command("status", "TASK-042")["workspace"]["detail"]
        self.assertIn("outbox/user-settings.txt", detail)
        self.assertNotIn("локальный файл", detail)
        ignored.unlink()
        ignored.parent.rmdir()

        untracked = cwd / "local.txt"
        untracked.write_text("локальный файл", encoding="utf-8")
        self.command("cleanup", "TASK-042", source="reviewer")
        verify_preserved(untracked, "правки после приёмки")
        self.assertIn("local.txt", self.command("status", "TASK-042")["workspace"]["detail"])
        untracked.unlink()

        shared = cwd / "tasks"
        shared.rmdir()
        shared.mkdir()
        local = shared / "local.txt"
        local.write_text("локальный файл", encoding="utf-8")
        self.command("cleanup", "TASK-042", source="reviewer")
        verify_preserved(local, "другая папка или ссылка")
        local.unlink()
        shared.rmdir()

        other = self.home / "other"
        other.mkdir()
        (other / "local.txt").write_text("локальный файл", encoding="utf-8")
        CreateJunction(str(other), str(shared))
        self.command("cleanup", "TASK-042", source="reviewer")
        verify_preserved(shared / "local.txt", "другая папка или ссылка")
        self.assertEqual(shared.resolve(), other)

    def ignore_locally(self, *patterns):
        with (self.tasks.parent / ".git/info/exclude").open("a", encoding="utf-8") as file:
            file.write("\n" + "\n".join(patterns) + "\n")

    def python_cache(self, cwd):
        """Кэш, который оставляют запуск Python и pytest."""
        self.ignore_locally("__pycache__", "*.pyc")
        files = {
            "pkg/__pycache__/module.cpython-314.pyc": "",
            "pkg/__pycache__/module.cpython-314.opt-1.pyc": "",
            ".pytest_cache/.gitignore": "# Created by pytest automatically.\n*\n",
            ".pytest_cache/CACHEDIR.TAG": "Signature: 8a477f597d28d172789f06886806bc55\n",
            ".pytest_cache/README.md": "# pytest cache directory #\n",
            ".pytest_cache/v/cache/nodeids": "[]",
        }
        for name, text in files.items():
            path = cwd / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return [cwd / name for name in files]

    def link_folder(self, path, target):
        if os.name == "nt":
            from _winapi import CreateJunction
            CreateJunction(str(target), str(path))
        else:
            path.symlink_to(target, target_is_directory=True)

    def unlink_folder(self, path):
        path.rmdir() if os.name == "nt" else path.unlink()

    def cleanup_detail(self):
        self.command("cleanup", "TASK-042", source="reviewer")
        self.worker.tick()
        return self.command("status", "TASK-042")["workspace"]["detail"]

    def test_confirmed_cleanup_removes_workspace_with_python_cache(self):
        cwd, branch = self.confirmed_workspace()
        self.python_cache(cwd)

        self.assertIsNone(self.cleanup_detail())

        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("branch", "--list", branch), "")
        self.assertEqual(self.git("show", "dev:message.txt"), "принятая правка")
        self.assertTrue((self.tasks / "board.md").is_file())

    def test_confirmed_cleanup_names_foreign_file_inside_cache(self):
        cwd, branch = self.confirmed_workspace()
        cache = self.python_cache(cwd)
        for name in ("pkg/__pycache__/.env", "pkg/__pycache__/nested/module.pyc",
                     ".pytest_cache/.env", ".pytest_cache/v/cache/local.db"):
            with self.subTest(name):
                foreign = cwd / name
                foreign.parent.mkdir(exist_ok=True)
                foreign.write_text("локальный файл", encoding="utf-8")

                self.assertIn(name, self.cleanup_detail() or "")

                self.assertEqual(foreign.read_text(encoding="utf-8"), "локальный файл")
                self.assertTrue(all(path.is_file() for path in cache))
                self.assertTrue(self.git("branch", "--list", branch))
                foreign.unlink()

    def test_confirmed_cleanup_keeps_other_ignored_paths_next_to_cache(self):
        cwd, _ = self.confirmed_workspace()
        cache = self.python_cache(cwd)
        self.ignore_locally("/.env", "node_modules/")
        for name, shown in (("web/node_modules/lib/index.js", "web/node_modules/"), (".env", ".env")):
            with self.subTest(name):
                local = cwd / name
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_text("локальный файл", encoding="utf-8")

                detail = self.cleanup_detail() or ""

                self.assertIn(f"'{shown}'", detail)
                self.assertNotIn("cache", detail)
                self.assertEqual(local.read_text(encoding="utf-8"), "локальный файл")
                self.assertTrue(all(path.is_file() for path in cache))
                local.unlink()
        (cwd / "web/node_modules/lib").rmdir()
        (cwd / "web/node_modules").rmdir()

        self.assertIsNone(self.cleanup_detail())
        self.assertFalse(cwd.exists())

    def test_confirmed_cleanup_does_not_follow_links_from_cache(self):
        cwd, _ = self.confirmed_workspace()
        self.ignore_locally("__pycache__")
        outside = self.home / "outside"
        (outside / "__pycache__").mkdir(parents=True)
        (cwd / "pkg/__pycache__").mkdir(parents=True)
        (cwd / "lib").mkdir()
        kept = [outside / "__pycache__/module.pyc", outside / "module.pyc"]
        for path in kept:
            path.write_text("чужой файл", encoding="utf-8")
        for name, target in (("lib/__pycache__", outside), ("pkg/__pycache__/link", outside),
                             ("linked", outside)):
            with self.subTest(name):
                link = cwd / name
                self.link_folder(link, target)

                self.assertIn(name, self.cleanup_detail() or "")

                self.assertEqual(link.resolve(), target.resolve())
                self.assertTrue(all(path.read_text(encoding="utf-8") == "чужой файл" for path in kept))
                self.unlink_folder(link)

    @unittest.skipUnless(os.name == "nt", "Блокировка рабочего каталога на Windows")
    def test_confirmed_cleanup_resumes_unregistered_directory_after_restart(self):
        cwd, branch = self.confirmed_workspace()
        session = self.command("status", "TASK-042")["dispatch"]["session_id"]
        self.codex.threads[session]["status"] = {"type": "notLoaded"}
        self.command("cleanup", "TASK-042", source="reviewer")
        # Windows удерживает рабочий каталог до выхода дочернего процесса.
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              cwd=cwd, stdin=subprocess.PIPE) as child:
            try:
                self.worker.tick()
                self.assertNotIn(str(cwd).replace("\\", "/"), self.git("worktree", "list", "--porcelain"))
                self.assertTrue(cwd.is_dir())
                self.assertTrue(self.git("branch", "--list", branch))
                self.assertIsNone(child.poll())
                delayed = self.command("status", "TASK-042")["workspace"]
            finally:
                child.communicate(timeout=10)

        dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()

        self.assertEqual(delayed["phase"], "cleaning")
        self.assertIn("Закройте приложение, которое её удерживает", delayed["detail"])
        self.assertIsNone(self.command("status", "TASK-042")["workspace"]["detail"])
        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("branch", "--list", branch), "")
        self.assertEqual(self.git("show", "dev:message.txt"), "принятая правка")
        self.assertTrue((self.tasks / "board.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Блокировка рабочего каталога на Windows")
    def test_confirmed_cleanup_waits_for_codex_and_preserves_session_history(self):
        cwd, branch = self.confirmed_workspace()
        session = self.command("status", "TASK-042")["dispatch"]["session_id"]
        self.request_run(text="Возьми TASK-041", task_id="TASK-041")
        self.worker.tick()
        another = self.request_run("status", task_id="TASK-041")["dispatch"]
        self.command("cleanup", "TASK-042", source="reviewer")
        # Один внешний процесс без дополнительного загрузчика venv.
        with subprocess.Popen([sys._base_executable, "-c", "import sys; sys.stdin.read()"],
                              cwd=cwd, stdin=subprocess.PIPE) as helper:
            try:
                self.worker.tick()
                delayed = api.api_task("TASK-042")["workspace"]
                self.assertEqual(delayed["phase"], "cleaning")
                self.assertIn(Path(sys._base_executable).name, delayed["detail"])
                self.assertNotIn("ещё открыта", delayed["detail"])
                self.assertIsNone(helper.poll())
                self.assertTrue(cwd.is_dir())
            finally:
                helper.communicate(timeout=10)
        self.codex.threads[session]["status"] = {"type": "notLoaded"}
        self.worker.tick()

        task = api.api_task("TASK-042")
        self.assertEqual(task["workspace"]["session_id"], session)
        self.assertIsNone(task["workspace"]["detail"])
        self.assertIsNone(task["dispatch"])
        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("branch", "--list", branch), "")
        self.assertEqual(self.git("show", "dev:message.txt"), "принятая правка")
        # Сведения об идущем ходе диспетчер обновляет сам.
        current = self.request_run("status", task_id="TASK-041")["dispatch"]
        self.assertEqual({**current, "activity": None}, {**another, "activity": None})
        self.assertEqual(self.codex.read(another["session_id"])["status"]["type"], "active")

    @unittest.skipUnless(os.name == "nt", "Помощник Codex на Windows")
    def test_idle_helper_released_only_for_unique_session(self):
        self.check_helper_cleanup(resume=False)

    @unittest.skipUnless(os.name == "nt", "Помощник Codex на Windows")
    def test_idle_helper_after_dispatch_resume(self):
        self.check_helper_cleanup(resume=True)

    def check_helper_cleanup(self, *, resume):
        runtime = Path(os.environ["LOCALAPPDATA"]) / "OpenAI/Codex/runtimes/cua_node"
        exe = next(runtime.glob("*/bin/node_repl.exe"), None)
        if not exe:
            self.skipTest("Нет локального помощника Codex")
        cwd, branch = self.confirmed_workspace(resume=resume)
        session = self.command("status", "TASK-042")["dispatch"]["session_id"]
        if not resume:
            self.codex.resume_thread(session)
        other = self.codex.start_thread(cwd)
        self.command("cleanup", "TASK-042", source="reviewer")
        with subprocess.Popen([exe], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as helper:
            try:
                self.worker.tick()
                self.assertIsNone(helper.poll())
                self.assertTrue(cwd.exists())
                self.codex.threads[other]["cwd"] = str(self.tasks.parent)
                self.worker.tick()
                self.assertFalse(cwd.exists())
                self.assertIsNotNone(helper.poll())
            finally:
                helper.communicate(timeout=10)
        self.assertEqual(self.git("branch", "--list", branch), "")
        self.assertEqual(self.git("show", "dev:message.txt"), "принятая правка")
        self.assertEqual(api.api_task("TASK-042")["workspace"]["session_id"], session)

    def test_confirmed_cleanup_keeps_workspace_until_a_new_turn_finishes(self):
        cwd, branch = self.confirmed_workspace()
        session = self.command("status", "TASK-042")["dispatch"]["session_id"]
        self.codex.turn(session, "new-turn", "inProgress")
        self.command("cleanup", "TASK-042", source="reviewer")
        self.worker.tick()

        delayed = api.api_task("TASK-042")["workspace"]
        self.assertEqual(delayed["phase"], "cleaning")
        self.assertIn("завершения хода Codex", delayed["detail"])
        self.assertTrue((cwd / "message.txt").is_file())
        self.assertTrue(self.git("branch", "--list", branch))
        self.codex.turn(session, "new-turn", "completed")
        self.worker.tick()
        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("branch", "--list", branch), "")

    def test_delivery_conflict_is_resolved_by_executor_before_testing(self):
        session = self.launch()
        self.task("TASK-042", "development")
        cwd = Path(self.state()["cwd"])
        change = cwd / "message.txt"
        change.write_text("правка задачи\n", encoding="utf-8")
        (self.tasks.parent / "message.txt").write_text("правка dev\n", encoding="utf-8")
        self.git("commit", "-am", "Правка dev")

        work = self.request_run("prepare", source=session)["workspace"]
        self.assertEqual(work["phase"], "delivery_conflict")
        self.assertIn("<<<<<<<", change.read_text(encoding="utf-8"))
        self.assertEqual(self.task_status("TASK-042"), "development")
        question = self.request_run("question", "Сохранить обе строки?", source=session)["dispatch"]
        with self.assertRaisesRegex(HTTPException, "без открытых вопросов"):
            self.request_run("prepare", source=session)
        append_note(self.tasks / "TASK-042-fixture.md", "Сохранить обе строки")
        self.request_run("resolve", "Сохранить обе строки", source=session,
                         question_id=question["question_id"], question_version=question["question_version"])
        change.write_text("правка dev\nправка задачи\n", encoding="utf-8")
        self.assertEqual(self.request_run("prepare", source=session)["workspace"]["phase"], "prepared")
        self.request_run("checked", "Объединённый результат проверен", source=session)
        self.request_run("integrate", source=session)
        self.request_run("delivered", "Запущена доска", source=session)
        self.assertEqual(self.git("show", "dev:message.txt"), "правка dev\nправка задачи")
        self.assertEqual(len(self.codex.sent), 1)

    def test_delivery_retry_preserves_dirty_checkout_and_requires_check_on_new_tip(self):
        session = self.launch()
        self.task("TASK-042", "development")
        cwd = Path(self.state()["cwd"])
        (cwd / "message.txt").write_text("сдаваемая правка\n", encoding="utf-8")
        self.request_run("prepare", source=session)
        self.request_run("checked", "Проверено", source=session)
        primary = self.tasks.parent / "manual.txt"
        primary.write_text("ручная правка\n", encoding="utf-8")
        with self.assertRaisesRegex(HTTPException, "незакоммиченные правки"):
            self.request_run("integrate", source=session)
        self.assertEqual(primary.read_text(encoding="utf-8"), "ручная правка\n")
        self.assertEqual(self.task_status("TASK-042"), "development")
        self.assertIn("незакоммиченные", self.request_run("status")["workspace"]["detail"])
        self.git("add", "manual.txt")
        self.git("commit", "-m", "Новая правка")
        with self.assertRaisesRegex(HTTPException, "ветка изменилась"):
            self.request_run("integrate", source=session)
        self.request_run("prepare", source=session)
        self.assertTrue((cwd / "manual.txt").is_file())
        with self.assertRaises(HTTPException):
            self.request_run("integrate", source=session)
        self.request_run("checked", "Проверено на новой базе", source=session)
        self.request_run("integrate", source=session)
        self.assertEqual(self.git("show", "dev:message.txt"), "сдаваемая правка")

    def task_status(self, task_id):
        return api.api_task(task_id)["meta"]["status"]

    def review_change(self):
        session = self.launch()
        cwd = Path(self.state()["cwd"])
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        self.request_run("checked", "Проверки прошли", source=session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        return session, cwd

    def test_integration_conflict_goes_back_to_the_agent_once_and_retries(self):
        session, cwd = self.review_change()
        (self.tasks.parent / "message.txt").write_text("параллельная правка\n", encoding="utf-8")
        self.git("commit", "-am", "Предыдущая приёмка")
        self.request_run("accept")
        self.worker.tick()
        restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        restarted.tick()
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "resolving")
        self.assertEqual(self.state()["session_id"], session)
        self.assertEqual(len(self.codex.sent), 2)
        self.assertIn("разобрать конфликт", self.codex.sent[-1][1])
        self.assertEqual(self.git("show", "dev:message.txt"), "параллельная правка")
        self.assertIn("<<<<<<<", (cwd / "message.txt").read_text(encoding="utf-8"))
        self.request_run("accept")
        restarted.tick()
        self.assertEqual(len(self.codex.sent), 2)

        (cwd / "message.txt").write_text("параллельная правка\nправка задачи\n", encoding="utf-8")
        self.request_run("reconciled", "Проверки повторно прошли", source=session)
        self.codex.turn(session, "turn-2", "completed")
        for _ in range(4):
            restarted.tick()
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "integrated")
        self.assertIn("правка задачи", self.git("show", "dev:message.txt"))

    def test_conflict_with_logic_question_requires_new_acceptance_for_changed_behavior(self):
        session, cwd = self.review_change()
        (self.tasks.parent / "message.txt").write_text("параллельная правка\n", encoding="utf-8")
        self.git("commit", "-am", "Предыдущая приёмка")
        self.request_run("accept")
        self.worker.tick()
        self.worker.tick()
        question = self.request_run("question", "Сохранить второй вариант?", source=session)["dispatch"]
        self.codex.turn(session, "turn-2", "completed")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "waiting")
        with self.assertRaisesRegex(HTTPException, "без открытых вопросов"):
            self.request_run("recheck", "Проверено", source=session)
        append_note(self.tasks / "TASK-042-fixture.md", "Сохранить второй вариант")
        self.request_run("resolve", "Сохранить второй вариант", source=session,
                         question_id=question["question_id"], question_version=question["question_version"])
        (cwd / "message.txt").write_text("второй вариант\n", encoding="utf-8")
        self.request_run("recheck", "Проверено", source=session)
        self.worker.tick()
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "ready")
        self.assertEqual(self.git("show", "dev:message.txt"), "параллельная правка")
        self.request_run("accept")
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(self.git("show", "dev:message.txt"), "второй вариант")

    def test_dirty_primary_checkout_blocks_acceptance_without_overwriting_files(self):
        _, cwd = self.review_change()
        primary = self.tasks.parent / "message.txt"
        primary.write_text("ручная правка\n", encoding="utf-8")
        self.request_run("accept")
        self.worker.tick()
        self.worker.tick()
        work = self.request_run("status")["workspace"]
        self.assertEqual(work["phase"], "blocked")
        self.assertIn("незакоммиченные правки", work["detail"])
        self.assertEqual(primary.read_text(encoding="utf-8"), "ручная правка\n")
        self.assertEqual((cwd / "message.txt").read_text(encoding="utf-8"), "правка задачи\n")
        self.assertEqual(self.git("show", "dev:message.txt"), "исходный файл")
        primary.write_text("исходный файл\n", encoding="utf-8")
        self.request_run("accept")
        self.worker.tick()
        self.assertEqual(self.git("show", "dev:message.txt"), "правка задачи")

    def test_cancelled_turn_preserves_changes_and_resumes_in_same_workspace(self):
        session = self.launch()
        cwd = Path(self.state()["cwd"])
        (cwd / "new.txt").write_text("Черновик", encoding="utf-8")
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        next_run = self.request_run(task_id="TASK-041")["dispatch"]
        self.assertFalse((Path(next_run["cwd"]) / "new.txt").exists())
        dispatch.store.fail(next_run["run_id"], "Конец тестового запуска")
        returned = self.request_run(local=True)
        self.assertEqual(Path(returned["cwd"]), cwd)
        self.assertEqual((cwd / "new.txt").read_text(encoding="utf-8"), "Черновик")

    def test_linked_blocker_can_release_dependency_after_integration(self):
        self.review_change()
        self.task("TASK-041", extra="blocked_by: TASK-042\n")
        with self.assertRaisesRegex(HTTPException, "ждёт интеграции TASK-042"):
            self.request_run(task_id="TASK-041")
        self.request_run("accept")
        for _ in range(3):
            self.worker.tick()
        self.task("TASK-042", "done")
        run = self.request_run(task_id="TASK-041")["dispatch"]
        self.assertEqual((Path(run["cwd"]) / "message.txt").read_text(encoding="utf-8"),
                         "правка задачи\n")

    def test_dispatches_only_explicit_task_in_registered_trusted_checkout(self):
        self.assertEqual(self.request_run()["route"], "local")
        self.worker.tick()
        self.assertEqual(self.codex.sent, [])
        self.enable()
        self.worker.tick()
        self.assertEqual(self.codex.sent, [])
        registry.activate_project("второй")
        self.assertEqual(self.request_run(text="Возьми TASK-042")["route"], "dispatcher")
        self.worker.tick()
        self.request_run(text="Повтор доставки TASK-042")
        self.worker.tick()
        registry.activate_project("проект")
        run = self.state()
        self.assertIsNone(api.api_task("TASK-041")["dispatch"])
        self.assertEqual((Path(run["cwd"]) / "tasks").resolve(), self.tasks.resolve())
        self.assertEqual(list(self.codex.threads.values())[0]["cwd"], run["cwd"])
        self.assertEqual(len(self.codex.sent), 1)
        self.assertIn("Возьми TASK-042", self.codex.sent[0][1])
        self.assertEqual(self.request_run(source=run["session_id"])["route"], "local")

    def test_blocks_untrusted_or_stalled_tasks_and_a_second_task_in_the_same_checkout(self):
        self.enable()
        self.write_trust(self.second.parent)
        with self.assertRaisesRegex(HTTPException, "доверенной"):
            self.request_run()
        self.write_trust(self.tasks.parent)
        self.task("TASK-042", extra="paused: Ждём решение\n")
        with self.assertRaisesRegex(HTTPException, "паузе"):
            self.request_run()
        self.task("TASK-042")
        self.request_run()
        with self.assertRaisesRegex(HTTPException, "выполняется TASK-042"):
            self.request_run(task_id="TASK-041")

    def test_command_saves_origin_and_context_and_returns_same_run_in_another_chat(self):
        self.enable()
        initial = self.command("start", "TASK-042", "Возьми TASK-042", "--context",
                               "Согласовали синий. Ссылка: docs/help.md", "--constraints",
                               "Проверить на Windows", "--only-task", "TASK-042")["dispatch"]
        self.worker.tick()
        self.task("TASK-042", "testing")
        repeated = self.command("start", "TASK-042", "Возьми TASK-042", source="other-chat")["dispatch"]
        reopened = self.command("status", "TASK-042", source="other-chat")["dispatch"]
        self.assertEqual(repeated["run_id"], initial["run_id"])
        self.assertEqual(reopened["session_id"], repeated["session_id"])
        self.assertEqual(reopened["source_session_id"], "sender")
        self.assertEqual(reopened["context"], "Согласовали синий. Ссылка: docs/help.md")
        self.assertEqual(reopened["constraints"], "Проверить на Windows")
        self.assertEqual(len(self.codex.sent), 1)
        self.assertIn(reopened["context"], self.codex.sent[0][1])
        self.assertIn(reopened["constraints"], self.codex.sent[0][1])

    def test_direct_command_and_busy_checkout(self):
        self.enable()
        self.request_run(task_id="TASK-041")
        with self.assertRaisesRegex(HTTPException, "выполняется TASK-041"):
            self.request_run(local=True)

    def test_started_local_task_stays_local_after_enabling_autonomy(self):
        self.assertEqual(self.command("start", "TASK-042"), {"route": "local"})
        self.task("TASK-042", "development")
        self.enable()

        self.assertEqual(self.command("start", "TASK-042"), {"route": "local"})
        self.assertIsNone(self.request_run("status")["workspace"])
        self.assertFalse((self.tasks.parent / ".taskmark-worktrees").exists())
        self.assertEqual(self.command("start", "TASK-041")["route"], "dispatcher")
        self.assertIsNotNone(self.request_run("status", task_id="TASK-041")["workspace"])

    def test_assigned_task_keeps_workspace_after_disabling_autonomy(self):
        self.enable()
        assigned = self.command("start", "TASK-042")["dispatch"]
        work = self.request_run("status")["workspace"]
        cwd = Path(work["cwd"])
        self.worker.tick()
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.worker.tick()
        run = self.request_run("status")["dispatch"]
        self.assertEqual(run["run_id"], assigned["run_id"])
        self.assertEqual(run["state"], "running")
        self.assertIsNotNone(run["session_id"])
        self.assertEqual(api.api_task("TASK-042")["workspace"]["branch"], work["branch"])

        self.task("TASK-042", "development", "paused: Ждём решение\n")
        path = cwd / "message.txt"
        path.write_text("локальная правка\n", encoding="utf-8")
        self.codex.turn(run["session_id"], "first", "completed")
        self.worker.tick()
        self.assertEqual(self.request_run("status")["dispatch"]["state"], "suspended")
        self.assertEqual(self.command("start", "TASK-041"), {"route": "local"})
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["workspace"])

        self.task("TASK-042", "development")
        resumed = self.command("start", "TASK-042")["dispatch"]
        self.assertEqual(resumed["cwd"], str(cwd))
        self.assertEqual(self.request_run("status")["workspace"]["branch"], work["branch"])
        self.assertEqual(path.read_text(encoding="utf-8"), "локальная правка\n")

    def test_scope_and_changes_before_launch_stop_the_requested_run(self):
        self.enable()
        with self.assertRaisesRegex(HTTPException, "границ"):
            self.request_run(allowed_task_id="TASK-041")
        self.assertIsNone(self.state())

        self.request_run()
        self.task("TASK-042", extra="paused: Ждём решение\n")
        self.worker.tick()
        restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        restarted.tick()
        failed = self.request_run("status")["dispatch"]
        self.assertEqual(failed["state"], "failed")
        self.assertIn("паузе", failed["detail"])
        self.assertEqual(self.codex.sent, [])
        self.assertEqual([event["kind"] for event in failed["events"]], ["blocked"])
        self.assertEqual(self.request_run("status")["dispatch"]["events"], failed["events"])

    def test_existing_database_without_source_preserves_question_and_session(self):
        self.enable()
        session = self.codex.start_thread(self.tasks.parent)
        self.codex.turn(session, "first", "completed")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE dispatch_runs (
                    id INTEGER PRIMARY KEY, tasks_dir TEXT NOT NULL, task_id TEXT NOT NULL,
                    cwd TEXT NOT NULL, harness TEXT NOT NULL, request TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', session_id TEXT, turn_id TEXT,
                    question_id TEXT, question TEXT, checks TEXT, detail TEXT
                )
            """)
            db.execute("""
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, request, state,
                                           session_id, question_id, question)
                VALUES (?, 'TASK-042', ?, 'codex', '', 'idle', ?, 'old-question', 'Какой цвет?')
            """, (str(self.tasks), str(self.tasks.parent), session))
        restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        restarted.tick()
        run = self.request_run("status", source="other-chat")["dispatch"]
        self.assertIsNone(run["source_session_id"])
        self.assertEqual(run["state"], "waiting")
        self.assertEqual(run["session_id"], session)
        self.assertEqual(run["cwd"], str(self.tasks.parent))
        self.assertEqual(run["question"], "Какой цвет?")
        self.assertEqual(self.codex.sent, [])
        append_note(self.task("TASK-042", "development"), "Берём синий", "Codex")
        self.request_run("resolve", "Берём синий", session, question_id="old-question")
        self.assertIsNone(self.state()["question"])

    def downgrade_to_13(self):
        """Вернуть схему, в которой среда ведущего ещё не записывалась."""
        with closing(sqlite3.connect(self.path)) as db, db:
            for table, column in (("dispatch_runs", "lead_harness"), ("dispatch_queues", "lead_harness"),
                                  ("dispatch_transfers", "target_harness")):
                db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            self.become_old(db, 13)

    def test_existing_assignments_belong_to_codex_on_both_sides(self):
        self.queue_board("TASK-042")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        with dispatch.store.connection() as db:
            before = [dict(row) for row in db.execute("SELECT * FROM dispatch_runs")]
            db.execute("INSERT INTO dispatch_transfers (tasks_dir, target, items) VALUES (?, 'old', '[]')",
                       (str(self.tasks),))
        self.assertEqual(len(before), 1)
        self.downgrade_to_13()
        with dispatch.store.connection() as db:
            self.assertEqual([dict(row) for row in db.execute("SELECT * FROM dispatch_runs")], before)
            self.assertEqual(db.execute("SELECT harness, lead_harness FROM dispatch_runs").fetchone()[:], ("codex", "codex"))
            self.assertEqual(db.execute("SELECT lead_harness FROM dispatch_queues").fetchone()[0], "codex")
            self.assertEqual(db.execute("SELECT target_harness FROM dispatch_transfers").fetchone()[0], "codex")
        run = api.api_dispatch_overview()["projects"][0]["runs"][0]
        self.assertEqual((run["harness"], run["lead_harness"]), ("codex", "codex"))
        self.assertEqual([person["harness"] for person in run["participants"]], ["codex", "codex"])

    def test_each_side_uses_its_own_harness(self):
        session = self.launch()
        lead = CodexFixture()
        for codex in (lead, self.codex):
            codex.threads["sender"] = {"cwd": str(self.tasks.parent), "turns": [], "status": {"type": "idle"}}
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET lead_harness = 'other'")
        self.worker = dispatch.Worker(dispatch.store, {"codex": CodexAgent(self.codex), "other": CodexAgent(lead)})
        self.request_run("question", "Какой цвет?", session, request_id="color")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertEqual([target for target, _ in lead.notifications], ["sender"])
        self.assertEqual(self.codex.notifications, [])
        with patch.object(self.codex, "read") as read:
            self.worker.observe_leads()
        read.assert_not_called()
        run = self.state()
        self.assertEqual((run["harness"], run["lead_harness"]), ("codex", "other"))

    def test_follow_up_assignment_keeps_both_harnesses(self):
        self.launch()
        work = dispatch.store.workspace(self.tasks, "TASK-042")
        for enqueue in (lambda: dispatch.store.enqueue_conflict(work),
                        lambda: dispatch.store.enqueue_discard(work, "Остались правки")):
            with self.subTest():
                with dispatch.store.connection() as db:
                    db.execute("UPDATE dispatch_runs SET state = 'closed', harness = 'first', lead_harness = 'second'")
                self.assertTrue(enqueue())
                run = dispatch.store.find(self.tasks, "TASK-042")
                self.assertIn(run["kind"], {"conflict", "discard"})
                self.assertEqual((run["harness"], run["lead_harness"]), ("first", "second"))

    def test_unknown_harness_does_not_stop_other_assignments(self):
        self.enable()
        self.request_run()
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET harness = 'future', lead_harness = 'future'")
        dispatch.store.enqueue(self.second, "TASK-042", "lead", "", "", "", {"cwd": str(self.second.parent)})
        (self.second / "TASK-042-fixture.md").write_text(
            "---\nid: TASK-042\ntitle: Проверка\nstatus: todo\n---\n", encoding="utf-8")
        self.worker.tick()
        self.worker.observe_leads()
        self.assertEqual(self.state()["state"], "queued")
        self.assertNotEqual(dispatch.store.find(self.second, "TASK-042")["state"], "queued")

    def delivered_to_lead(self):
        session = self.launch()
        cwd = Path(self.state()["cwd"])
        self.task("TASK-042", "development")
        (cwd / "message.txt").write_text("правка\n", encoding="utf-8")
        self.request_run("prepare", source=session)
        self.request_run("checked", "Проверено", source=session)
        self.request_run("integrate", source=session)
        self.request_run("delivered", "Доска запущена", source=session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        return session

    def test_only_current_lead_accepts_work(self):
        session = self.delivered_to_lead()
        dispatch.store.observe_participant("sender", "idle", chat_name="Разбор очереди")
        for operation in ("confirm", "accept"):
            for source in ("reviewer", session, ""):
                with self.subTest(operation=operation, source=source):
                    with self.assertRaises(HTTPException) as error:
                        self.request_run(operation, "Проверил", source=source)
                    self.assertEqual(error.exception.status_code, 403)
                    if source:
                        self.assertRegex(error.exception.detail, "Codex «Разбор очереди» .sender.*dispatch transfer")
        with self.assertRaises(HTTPException):
            self.request_run("confirm", "Проверил", harness="claude")
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "delivered")
        self.request_run("confirm", "Проверил")
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "confirmed")

    def test_lead_from_another_harness_accepts_work(self):
        self.delivered_to_lead()
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET source_session_id = 'claude-lead', lead_harness = 'claude'")
        with self.assertRaisesRegex(HTTPException, "Claude Code"):
            self.command("confirm", "TASK-042", "Проверил")
        self.run_script("dispatch", "confirm", "TASK-042", "Проверил в билде", environment={
            "CODEX_THREAD_ID": "", "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "claude-lead"})
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "confirmed")
        card = (self.tasks / "TASK-042-fixture.md").read_text(encoding="utf-8")
        self.assertRegex(card, r"человек \(Claude Code\) · Проверил в билде")
        accepted = next(event for event in api.api_dispatch_history("TASK-042", "проект")["events"]
                        if event["kind"] == "accepted")
        self.assertIn("Claude Code", accepted["text"])

    def test_executor_ignores_inherited_lead_session(self):
        session = self.launch()
        self.task("TASK-042", "development")
        # Процесс исполнителя запущен из ведущего чата и унаследовал его ID.
        executor = {"TASKMARK_EXECUTOR": f"codex:{session}"}
        def call(*args):
            return self.run_script("dispatch", *args, source="sender", environment=executor)
        question = "Какой цвет?"
        self.assertEqual(call("question", "TASK-042", question, "--request-id", "color"), question + "\n")
        self.assertEqual(self.state()["question"], question)
        self.assertEqual(json.loads(call("start", "TASK-042"))["route"], "local")
        for args in (("return", "TASK-042", "Ещё", "--request-id", "1"), ("resume", "TASK-042", "--request-id", "2"),
                     ("refresh", "TASK-042", "--request-id", "3"), ("inbox",), ("confirm", "TASK-042", "Принято"),
                     ("accept", "TASK-042", "Принято"), ("start", "TASK-041"),
                     ("question", "TASK-041", "Чужой вопрос", "--request-id", "4"),
                     ("transfer",), ("queue", "status")):
            with self.subTest(args=args):
                with self.assertRaises(HTTPException) as error:
                    call(*args)
                self.assertEqual(error.exception.status_code, 403)
                self.assertIn("Исполнителю", error.exception.detail)
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["dispatch"])

    def test_control_is_not_transferred_to_unsupported_harness(self):
        self.launch()
        opencode = {"CODEX_THREAD_ID": "", "OPENCODE_SESSION_ID": "ses-42"}
        with self.assertRaisesRegex(HTTPException, "OpenCode"):
            self.run_script("dispatch", "transfer", environment=opencode)
        with self.assertRaisesRegex(HTTPException, "OpenCode"):
            self.run_script("dispatch", "queue", "start", "Взять", "--mode", "once", "--all",
                            "--request-id", "one", environment=opencode)
        self.assertEqual(self.state()["source_session_id"], "sender")

    def launch_through(self, body, command=""):
        """Поручение через настоящий клиент Codex и команду запуска из личных настроек."""
        script = self.home / "моя обёртка.py"
        script.write_text(body, encoding="utf-8")
        # Штатная команда подставная: настоящий Codex тест не запускает никогда,
        # а отметка показывает, что вместо сбоя заданной команды её не зовут.
        standard = self.home / "bin"
        standard.mkdir(exist_ok=True)
        name, text = (("codex.cmd", "@echo x> \"%~dp0called\"\n@exit /b 0\n") if os.name == "nt"
                      else ("codex", '#!/bin/sh\necho x > "$(dirname "$0")/called"\n'))
        (standard / name).write_text(text, encoding="utf-8")
        (standard / name).chmod(0o755)
        self.enable()
        api.api_save_config(api.ConfigIn(updates={"launch_commands": {
            "codex": command or f'"{sys.executable}" "{script}" --мой'}}))
        self.request_run()
        with patch.dict(os.environ, {"PATH": str(standard) + os.pathsep + os.environ["PATH"]}):
            dispatch.Worker(dispatch.store, {"codex": CodexAgent()}).tick()
        self.assertFalse((standard / "called").exists())
        return self.request_run("status")["dispatch"]

    def test_failed_launch_command_stops_assignment_with_reason(self):
        run = self.launch_through("import sys\nsys.exit('Прокси недоступен')\n")
        self.assertEqual((run["state"], run["session_id"], run["turn_id"]), ("failed", None, None))
        self.assertIn("Команда запуска Codex", run["detail"])
        self.assertIn("Прокси недоступен", run["detail"])

    def test_launch_command_receives_service_start(self):
        self.launch_through("import json, pathlib, sys\n"
                            "pathlib.Path(__file__).with_suffix('.json').write_text(json.dumps(sys.argv[1:]), 'utf-8')\n")
        self.assertEqual(json.loads((self.home / "моя обёртка.json").read_text("utf-8")),
                         ["--мой", "app-server", "daemon", "start"])

    def test_missing_launch_command_stops_assignment_with_reason(self):
        run = self.launch_through("", "нет-такой-команды")
        self.assertEqual(run["state"], "failed")
        self.assertIn("Не найдена команда запуска Codex: нет-такой-команды", run["detail"])

    def test_launch_command_is_personal(self):
        api.api_save_config(api.ConfigIn(updates={"launch_commands": {"codex": "  моя команда ", "claude": ""}}))
        self.assertEqual(api.api_get_config()["launch_commands"], {"codex": "моя команда"})
        self.assertNotIn("launch_commands", config.stored_project_config(self.tasks))
        registry.activate_project("второй")
        self.assertEqual(api.api_get_config()["launch_commands"], {"codex": "моя команда"})
        # Проект не может подставить свою команду ни в запуск, ни в окно настроек.
        config.project_config_path(self.second).write_text(
            json.dumps({"launch_commands": {"codex": "чужая"}}), encoding="utf-8")
        self.assertEqual(api.api_get_config()["launch_commands"], {"codex": "моя команда"})
        self.assertEqual(config.launch_command("codex"), ["моя", "команда"])
        api.api_save_config(api.ConfigIn(updates={"launch_commands": {}}))
        self.assertEqual(config.launch_command("codex"), ["codex"])

    def test_launch_command_rejects_invalid_values(self):
        for value in ({"codex": 'codex "без пары'}, {"codex": 5}, {"codex": "a\nb"}, {"чужая": "x"}, "codex",
                      {"codex": "мои/codex.cmd --флаг"}, {"codex": "./codex"}):
            with self.subTest(value=value):
                with self.assertRaises(HTTPException) as error:
                    api.api_save_config(api.ConfigIn(updates={"launch_commands": value}))
                self.assertEqual(error.exception.status_code, 400)
        self.assertEqual(api.api_get_config()["launch_commands"], {})

    def test_states_name_harness_of_executor(self):
        self.queue_board("TASK-042")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET harness = 'claude'")
        self.worker = dispatch.Worker(dispatch.store, {"claude": CodexAgent(self.codex), "codex": CodexAgent(self.codex)})
        with patch.dict(dispatch.ADAPTERS, {"claude": CodexAgent}):
            session = self.state()["session_id"]
            self.codex.turn(session, "first", "interrupted")
            self.worker.tick()
            run = self.request_run("status")["dispatch"]
            self.assertEqual((run["harness"], run["lead_harness"]), ("claude", "codex"))
            self.assertIn("Ход Claude Code прерван", run["recovery"]["text"])
            self.codex.threads[session]["status"] = {"type": "active", "activeFlags": ["waitingOnApproval"]}
            self.codex.threads[session]["turns"][-1]["status"] = "inProgress"
            self.worker.tick()
            recovery = self.request_run("status")["dispatch"]["recovery"]
            self.assertIn("Claude Code ждёт решения", recovery["text"])
            self.assertIn("в Claude Code", recovery["next_step"])
            event = api.api_dispatch_overview()["projects"][0]["runs"][0]["events"][-1]
            self.assertEqual(event["text"], "Claude Code ждёт решения по разрешению.")
        self.assertNotIn("Codex", json.dumps([recovery, event], ensure_ascii=False))

    def test_submit_rejects_an_http_origin_outside_local_board(self):
        self.enable()
        self.request = Request({**self.request.scope, "headers": [(b"host", b"external.example"),
                                                                  (b"x-taskmark-dispatch", b"local")]})
        with self.assertRaises(HTTPException) as error:
            self.request_run()
        self.assertEqual(error.exception.status_code, 403)
        self.assertIsNone(self.state())

    def test_backlog_refusal_does_not_create_run_or_move_task(self):
        self.enable()
        card = self.task("TASK-042", "backlog")
        before = card.read_bytes()
        with self.assertRaisesRegex(HTTPException, "из очереди или рабочего статуса"):
            self.request_run()
        self.worker.tick()
        self.assertEqual(self.codex.sent, [])
        self.assertEqual(card.read_bytes(), before)
        self.assertIsNone(self.state())

    def test_open_question_stays_on_its_project_board_and_updates_live(self):
        session = self.launch()
        self.codex.threads["sender"] = {
            "status": {"type": "idle"}, "model": "gpt-6.2-sol", "reasoningEffort": "high",
        }
        self.codex.threads[session].update(model="gpt-6.3-astra", reasoningEffort="low")
        self.worker.observe_leads()
        self.worker.tick()
        (self.tasks / "board.md").write_text(
            "## Backlog\n\n## To Do\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n", encoding="utf-8")
        (self.second / "board.md").write_text(
            "## Backlog\n\n## To Do\n\n- TASK-042 · [Второй](TASK-042-fixture.md)\n", encoding="utf-8")
        (self.second / "TASK-042-fixture.md").write_bytes(
            (self.tasks / "TASK-042-fixture.md").read_bytes())

        def board_marker():
            return next(task.get("dispatch_question", False)
                        for col in api.api_board()["columns"] for group in col["groups"]
                        for task in group["tasks"] if task["id"] == "TASK-042")

        events = api.watcher.subscribe()
        self.addCleanup(api.watcher.unsubscribe, events)

        def updates():
            return [events.get_nowait() for _ in range(events.qsize())]

        def assert_question_notice(agent):
            messages = updates()
            self.assertIn("changed", messages)
            notices = [json.loads(message) for message in messages if message.startswith("{")]
            self.assertEqual(len(notices), 1)
            notice = notices[0]
            self.assertEqual((notice["event"], notice["kind"]), ("notice", "agent"))
            self.assertEqual((notice["project"], notice["task"]), ("проект", "TASK-042"))
            self.assertIn("TASK-042", notice["text"])
            self.assertEqual(notice.get("agent"), agent)

        self.assertFalse(board_marker())
        question = self.request_run("question", "Какой цвет?", session, request_id="q1")["dispatch"]
        self.assertTrue(board_marker())
        self.assertEqual(api.api_dispatch_state("TASK-042")["dispatch"]["question"], "Какой цвет?")
        assert_question_notice("Codex (Astra 6.3 Low)")
        self.request_run("question", "Какой цвет?", session, request_id="q1")
        self.assertFalse(any(message.startswith("{") for message in updates()))
        registry.activate_project("второй")
        self.enable()
        self.assertFalse(board_marker())
        registry.activate_project("проект")
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.assertTrue(board_marker())
        self.assertEqual(api.api_dispatch_state("TASK-042")["dispatch"]["question"], "Какой цвет?")
        self.assertTrue(self.request_run("status")["dispatch"]["question"])
        self.enable()
        self.assertTrue(board_marker())
        while not events.empty():
            events.get_nowait()

        append_note(self.task("TASK-042"), "Берём синий", "Codex")
        self.request_run("resolve", "Берём синий", session, question_id=question["question_id"],
                         question_version=question["question_version"])
        self.assertFalse(board_marker())
        self.assertEqual(events.get_nowait(), "changed")
        self.codex.threads[session].update(model="gpt-6.2-sol", reasoningEffort=None)
        self.worker.tick()
        self.request_run("question", "Какой оттенок?", session, request_id="q2")
        self.assertTrue(board_marker())
        assert_question_notice("Codex (Sol 6.2)")

    def test_answer_delivery_updates_board_card_and_dispatcher_until_next_question(self):
        session = self.launch()
        (self.tasks / "board.md").write_text(
            "## Backlog\n\n## To Do\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n", encoding="utf-8")
        target = self.open_reply_target(session)

        def verify(delivery, state, *, asks=False):
            board = next(task for column in api.api_board()["columns"] for group in column["groups"]
                         for task in group["tasks"] if task["id"] == "TASK-042")
            panel = api.api_dispatch_overview()["projects"][0]["runs"][0]
            card = self.state()
            self.assertEqual(board.get("dispatch_reply_delivery"), delivery)
            self.assertEqual(bool(board.get("dispatch_question")), asks)
            self.assertEqual(panel["display_state"], state)
            for view in (panel, card):
                self.assertEqual(view.get("reply_delivery"), delivery)
                self.assertEqual(view["can_reply"], asks)
            self.assertEqual(bool(board.get("dispatch_reply_interrupted")), state == "interrupted")

        verify(None, "question", asks=True)
        self.send_reply(target)
        verify("pending", "reply_pending")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.worker.tick()
        verify("delivered", "running")
        self.assertEqual(self.request_run("status")["dispatch"]["question_version"], target["question_version"])

        self.codex.turn(session, self.state()["turn_id"], "interrupted")
        self.worker.tick()
        verify("delivered", "interrupted")
        self.assertTrue(self.state()["reply_interrupted"])

        updated = self.open_reply_target(session, text="Какой оттенок?", request_id="q2")
        verify(None, "question", asks=True)
        self.assertEqual(self.state()["question"], "Какой оттенок?")
        append_note(self.task("TASK-042"), "Согласован голубой", "человек")
        self.request_run("resolve", "Согласован голубой", session, question_id=updated["question_id"],
                         question_version=updated["question_version"])
        self.assertIsNone(self.state().get("reply_delivery"))
        self.assertFalse(self.state()["can_reply"])

    def test_dispatch_question_notice_without_known_executor_model(self):
        session = self.launch()
        self.codex.threads["sender"] = {
            "status": {"type": "idle"}, "model": "gpt-6.3-astra", "reasoningEffort": "low",
        }
        self.worker.observe_leads()
        events = api.watcher.subscribe()
        self.addCleanup(api.watcher.unsubscribe, events)

        self.request_run("question", "Какой цвет?", session, request_id="q1")

        messages = [events.get_nowait() for _ in range(events.qsize())]
        self.assertIn("changed", messages)
        notices = [json.loads(message) for message in messages if message.startswith("{")]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["kind"], "agent")
        self.assertIn("TASK-042", notices[0]["text"])
        self.assertNotIn("agent", notices[0])

    def test_agent_notice_disabled_keeps_dispatch_question_visible(self):
        session = self.launch()
        (self.tasks / "board.md").write_text(
            "## Backlog\n\n## To Do\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n", encoding="utf-8")
        config.save_global_config({"notice_sources": {"agent": False}})
        events = api.watcher.subscribe()
        self.addCleanup(api.watcher.unsubscribe, events)

        self.request_run("question", "Какой цвет?", session, request_id="q1")

        self.assertEqual(api.api_dispatch_state("TASK-042")["dispatch"]["question"], "Какой цвет?")
        task = next(task for col in api.api_board()["columns"] for group in col["groups"]
                    for task in group["tasks"] if task["id"] == "TASK-042")
        self.assertTrue(task["dispatch_question"])
        self.assertEqual(events.get_nowait(), "changed")
        self.assertTrue(events.empty())

    def test_running_board_marker_follows_worker_execution(self):
        (self.tasks / "board.md").write_text(
            "## Backlog\n\n## To Do\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n", encoding="utf-8")

        def board_marker():
            return next(task.get("dispatch_running", False)
                        for col in api.api_board()["columns"] for group in col["groups"]
                        for task in group["tasks"] if task["id"] == "TASK-042")

        updates = []
        self.worker.on_change = lambda: updates.append(board_marker())
        self.enable()
        self.request_run()
        self.assertFalse(board_marker())
        self.worker.tick()
        self.assertTrue(board_marker())
        self.assertEqual(updates, [True])

        session = self.state()["session_id"]
        self.codex.threads[session]["status"]["activeFlags"] = ["waitingOnUserInput"]
        self.worker.tick()
        self.assertFalse(board_marker())
        self.assertEqual(updates, [True, False])

        self.codex.turn(session, "first", "inProgress")
        self.worker.tick()
        self.worker.tick()
        self.assertTrue(board_marker())
        self.assertEqual(updates, [True, False, True])

        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertFalse(board_marker())
        self.assertEqual(updates, [True, False, True, False])

    def test_saved_question_survives_worker_restart_followups_and_an_ordinary_answer(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        self.request_run("question", "Какой цвет используем?", session, request_id="first-question")
        restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        restarted.tick()
        waiting = self.state()
        self.assertEqual(waiting["state"], "waiting")
        self.assertEqual(waiting["session_id"], session)
        self.assertEqual((Path(waiting["cwd"]) / "tasks").resolve(), self.tasks.resolve())
        self.assertEqual(waiting["question"], "Какой цвет используем?")
        self.assertEqual(len(self.codex.sent), 1)

        self.codex.turn(session, "terminal-turn", "inProgress")
        restarted.tick()
        self.assertEqual(self.state()["state"], "running")
        self.request_run("question", "Какой оттенок?", session, request_id="clarification")
        self.codex.turn(session, "terminal-turn", "completed")
        restarted.tick()
        self.assertEqual(self.state()["state"], "waiting")
        self.assertEqual(self.state()["question_id"], waiting["question_id"])
        self.assertEqual(self.state()["question"], "Какой оттенок?")
        question_version = self.state()["question_version"]
        self.assertNotEqual(question_version, waiting["question_version"])
        self.request_run("question", "Какой цвет используем?", session, request_id="first-question")
        self.request_run("question", "Какой оттенок?", session, request_id="clarification")
        restored = self.request_run("status", source="other-chat")["dispatch"]
        self.assertEqual(restored["question"], "Какой оттенок?")
        self.assertEqual([event["id"] for event in restored["events"]],
                         [waiting["question_version"], question_version])
        self.assertTrue(all(event["run_id"] == restored["run_id"] for event in restored["events"]))

        with self.assertRaisesRegex(HTTPException, "комментарий"):
            self.request_run("resolve", "Берём синий", session, question_id=waiting["question_id"],
                             question_version=question_version)
        append_note(self.task("TASK-042", "development"), "Берём синий", "Codex")
        with self.assertRaisesRegex(HTTPException, "вопрос уже изменился"):
            self.request_run("resolve", "Берём синий", session, question_id=waiting["question_id"],
                             question_version=waiting["question_version"])
        self.request_run("resolve", "Берём синий", session, question_id=waiting["question_id"],
                         question_version=question_version)
        self.assertIsNone(self.state()["question"])
        self.assertIn("Берём синий", api.api_task("TASK-042")["body"])

    def open_reply_target(self, session, text="Какой цвет?", request_id="q1"):
        question = self.request_run("question", text, session, request_id=request_id)["dispatch"]
        return {key: question[key] for key in ("run_id", "session_id", "question_id", "question_version")}

    def send_reply(self, target, request_id="reply-1", text="Берём синий"):
        body = api.DispatchReplyIn(**target, request_id=request_id, text=text)
        request = Request({**self.request.scope, "headers": [(b"x-taskmark-dispatch", b"board")]})
        return api.api_dispatch_reply("TASK-042", body, request)["reply"]

    def send_message(self, target, request_id="message-1", text="Нужна короткая сводка", source="board"):
        body = api.DispatchMessageIn(run_id=target["run_id"], session_id=target["session_id"],
                                     request_id=request_id, text=text)
        request = Request({**self.request.scope, "headers": [(b"x-taskmark-dispatch", source.encode())]})
        return api.api_dispatch_message("TASK-042", body, request)["message"]

    def test_free_message_appends_to_the_active_turn_and_keeps_reaction_and_result(self):
        session = self.launch()
        target = self.state()
        self.assertTrue(target["can_message"])
        self.assertEqual(target["dialogue"], [])
        turn = self.codex.threads[session]["turns"][0]
        turn["items"].append({"type": "agentMessage", "id": "before", "phase": "commentary", "text": "Ранее"})
        with self.assertRaises(HTTPException):
            self.send_message(target, source="local")
        with self.assertRaises(HTTPException):
            self.send_message({**target, "session_id": "another-session"})
        with self.assertRaises(HTTPException):
            self.send_message(target, text="   ")
        registry.activate_project("второй")
        try:
            with self.assertRaises(HTTPException):
                self.send_message(target)
        finally:
            registry.activate_project("проект")

        message = self.send_message(target)
        self.assertEqual(message["state"], "queued")
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 1)
        self.assertEqual(self.codex.interruptions, [])
        self.assertEqual([(s, t) for s, t, _ in self.codex.steered], [(session, turn["id"])])
        turn["items"].extend([
            {"type": "agentMessage", "id": "reaction", "phase": "commentary",
             "text": "Реакция на сообщение из карточки: Принял, проверю."},
            {"type": "agentMessage", "id": "progress", "phase": "commentary", "text": "Служебный ход работы"},
        ])
        self.worker.tick()
        self.assertEqual([(row["kind"], row["text"]) for row in self.state()["dialogue"]],
                         [("message", message["text"]), ("reaction", "Принял, проверю.")])
        turn["items"].append({"type": "agentMessage", "id": "result", "phase": "final_answer", "text": "Сводка готова."})
        self.codex.turn(session, turn["id"], "completed")
        self.worker.tick()
        self.worker.tick()
        dialog = api.api_dispatch_state("TASK-042")["dispatch"]["dialogue"]
        self.assertEqual([(row["kind"], row["text"]) for row in dialog],
                         [("message", message["text"]), ("reaction", "Принял, проверю."), ("agent", "Сводка готова.")])
        self.assertEqual(dialog[0]["state"], "delivered")

    def test_free_messages_wait_reconcile_and_preserve_an_open_question(self):
        session = self.launch()
        question = self.open_reply_target(session)
        first = self.send_message(question)
        second = self.send_message(question, request_id="message-2")
        self.assertNotEqual(first["id"], second["id"])
        with self.assertRaises(HTTPException):
            self.send_message(question, text="Другой текст")
        self.codex.steer_error = True
        self.worker.tick()
        self.assertEqual(self.send_message(question)["state"], "queued")
        self.assertEqual(self.state()["question_version"], question["question_version"])

        self.codex.steer_error = False
        self.codex.lose_response = True
        self.worker.tick()
        self.assertEqual(self.send_message(question)["state"], "verifying")
        self.codex.lose_response = False
        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(len(self.codex.steered), 2)
        self.assertIn(first["id"], self.codex.steered[0][-1])
        self.assertIn(second["id"], self.codex.steered[1][-1])
        self.assertEqual(self.send_message(question)["state"], "delivered")
        self.assertEqual(self.state()["question_id"], question["question_id"])
        self.send_reply(question)
        self.assertEqual([row["kind"] for row in self.state()["dialogue"]],
                         ["question", "message", "message", "reply"])

    def test_queued_message_remains_in_card_after_run_closes_and_is_replaced(self):
        session = self.launch()
        target = self.state()
        self.send_message(target)
        self.task("TASK-042", status="done")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertEqual(self.state()["dialogue"][0]["state"], "failed")
        self.assertFalse(self.state()["can_message"])
        self.task("TASK-042", status="todo")
        self.request_run(text="Возьми TASK-042", source="another-lead")
        self.worker.tick()
        replacement = self.state()
        self.assertNotEqual(replacement["session_id"], session)
        self.assertEqual(replacement["previous_dialogue"][0]["state"], "failed")
        self.assertTrue(replacement["previous_dialogue"][0]["occurred_at"])
        self.assertEqual(self.codex.steered, [])
        self.assertEqual(len(self.codex.sent), 2)

    def test_idle_message_starts_a_turn_in_the_same_session_after_addressed_reply(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        question = self.open_reply_target(session)
        self.send_reply(question)
        message = self.send_message(question)
        self.worker.tick()
        self.assertIn("Адресный ответ Taskmark", self.codex.sent[-1][1])
        self.assertEqual(len(self.codex.sent), 2)
        self.assertEqual(self.send_message(question)["state"], "queued")

        self.codex.turn(session, "turn-2", "completed")
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 3)
        self.assertEqual(self.codex.sent[-1][0], session)
        self.assertIn(message["id"], self.codex.sent[-1][1])
        self.worker.tick()
        self.assertEqual(self.send_message(question)["state"], "delivered")
        self.assertEqual(self.state()["question_id"], question["question_id"])

    def test_active_turn_changes_before_message_delivery(self):
        session = self.launch()
        target = self.state()
        self.send_message(target)
        self.codex.steer_error = True
        self.worker.tick()
        self.assertEqual(self.send_message(target)["state"], "queued")
        self.codex.turn(session, "first", "completed")
        self.codex.turn(session, "second", "inProgress")
        self.codex.steer_error = False
        self.worker.tick()
        self.assertEqual([(sid, turn) for sid, turn, _ in self.codex.steered], [(session, "second")])
        self.worker.tick()
        self.assertEqual(self.send_message(target)["state"], "delivered")

    def test_existing_free_message_is_preserved_when_upgrading_consultations(self):
        session = self.launch()
        target = self.state()
        accepted = self.send_message(target, text="Покажи промежуточный результат")
        with closing(sqlite3.connect(self.path)) as db, db:
            self.become_old(db, 8)
            db.execute("ALTER TABLE dispatch_messages DROP COLUMN consultation")
            db.execute("ALTER TABLE dispatch_messages DROP COLUMN detail")
            db.execute("DROP TABLE dispatch_consultation_permissions")

        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        [entry] = self.state()["dialogue"]
        self.assertTrue(entry.pop("occurred_at"))
        self.assertEqual(entry, accepted)
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.send_message(target, text=accepted["text"])["state"], "delivered")
        self.assertEqual([(sid, turn) for sid, turn, _ in self.codex.steered], [(session, "first")])
        self.assertEqual(self.codex.consultations, [])

    def ready_for_consultation(self):
        session = self.launch()
        self.task("TASK-042", "development")
        self.request_run("checked", "Готово к проверке", session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")
        return session

    def test_consultation_preserves_testing_and_uses_same_dialogue_on_both_surfaces(self):
        session = self.ready_for_consultation()
        run = self.state()
        panel = api.api_dispatch_overview()["projects"][0]["runs"][0]
        self.assertEqual((run["can_message"], panel["can_message"], panel["can_reply"]), (True, True, False))
        accepted = self.send_message(run, text="Поясните шаги проверки")
        self.worker.tick()
        self.assertEqual(self.codex.consultations, [(session, accepted["id"])])
        turn = self.codex.threads[session]["turns"][-1]
        self.assertEqual(self.state()["state"], "ready")
        with self.assertRaises(HTTPException):
            self.request_run("return", "Исправить", request_id="while-consulting")
        with self.assertRaisesRegex(HTTPException, "консультации"):
            self.request_run("accept")
        with self.assertRaisesRegex(HTTPException, "консультации"):
            self.request_run("gate", "development", source="reviewer")
        turn["items"].append({"type": "agentMessage", "id": "answer", "phase": "final_answer",
                              "text": '{"answer_' + accepted["id"] + '":"Начните с первого шага."}'})
        self.codex.turn(session, turn["id"], "completed")
        dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()
        after = self.state()
        self.assertEqual((self.task_status("TASK-042"), after["state"], after["checks"]),
                         ("testing", "ready", "Готово к проверке"))
        self.assertEqual([row["text"] for row in after["dialogue"]],
                         ["Поясните шаги проверки", "Начните с первого шага."])
        self.assertEqual(api.api_dispatch_overview()["projects"][0]["runs"][0]["dialogue"], after["dialogue"])
        self.request_run("return", "Исправить", request_id="after-consulting")
        self.worker.tick()
        self.assertEqual(self.codex.permission_updates, [(session, self.codex.consultation_permissions(session))])

    def test_consultation_waits_for_safe_turn_and_is_not_delivered_after_return(self):
        session = self.ready_for_consultation()
        target = self.state()
        self.codex.turn(session, "external", "inProgress")
        first = self.send_message(target)
        self.worker.tick()
        self.assertEqual(self.send_message(target)["state"], "queued")
        self.assertEqual(self.codex.consultations, [])
        self.assertEqual(self.codex.steered, [])
        self.codex.turn(session, "external", "completed")
        self.codex.consultation_error = dispatch_codex.Rejected("Режим только для чтения недоступен.")
        self.worker.tick()
        self.assertEqual(self.send_message(target)["state"], "failed")
        self.assertIn("чтения", self.state()["dialogue"][0]["detail"])
        second = self.send_message(target, request_id="next")
        self.request_run("return", "Исправить", request_id="explicit-return")
        self.assertEqual(self.send_message(target, request_id="next")["state"], "failed")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.codex.consultations, [])

    def test_reply_waits_for_current_status_script(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        target = self.open_reply_target(session)
        self.send_reply(target)
        (self.tasks / "set_status.py").unlink()
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 1)
        self.assertIn("set_status.py", self.state()["detail"])
        self.assertEqual(self.state()["question_id"], target["question_id"])
        script_copy.install(STATUS_SCRIPT, self.tasks)
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2)

    def test_addressed_reply_is_persisted_before_delivery_and_only_once(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        target = self.open_reply_target(session)
        with self.assertRaises(HTTPException):
            self.send_reply({**target, "session_id": "another-session"})
        registry.activate_project("второй")
        with self.assertRaises(HTTPException):
            self.send_reply(target)
        registry.activate_project("проект")

        accepted = self.send_reply(target)
        self.assertEqual(len(self.codex.sent), 1)
        self.assertEqual(accepted["state"], "queued")
        self.assertEqual(accepted["source"], "board")
        from_lead = self.command(
            "reply", "TASK-042", "Берём зелёный", "--request-id", "reply-2",
            "--run-id", str(target["run_id"]), "--executor-session-id", session,
            "--question-id", target["question_id"], "--question-version", str(target["question_version"]),
            source="lead-session",
        )["reply"]
        self.assertEqual(from_lead, accepted)
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2)
        self.assertEqual(self.codex.sent[-1][0], session)
        self.worker.tick()
        delivered = self.send_reply(target)
        self.assertEqual(delivered["id"], accepted["id"])
        self.assertEqual(delivered["state"], "delivered")
        self.assertEqual(len(self.codex.sent), 2)
        self.assertEqual(self.request_run("status")["dispatch"]["replies"], [delivered])

    def test_followup_preserves_dialogue_and_refuses_a_late_answer(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        target = self.open_reply_target(session)
        self.send_reply(target)
        self.worker.tick()
        self.codex.turn(session, "turn-2", "completed")
        followup = self.open_reply_target(session, "Какой оттенок?", "q2")
        with self.assertRaises(HTTPException):
            self.send_reply(target, request_id="late")
        self.send_reply(followup, request_id="reply-2", text="Лазурный")
        self.worker.tick()
        self.worker.tick()
        dialog = api.api_dispatch_state("TASK-042")["dispatch"]["dialogue"]
        self.assertEqual([entry["text"] for entry in dialog],
                         ["Какой цвет?", "Берём синий", "Какой оттенок?", "Лазурный"])
        self.assertEqual([target for target, _ in self.codex.sent], [session, session, session])

    def test_dialogue_names_the_source_of_each_reply(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        for number, source in enumerate(("board", "lead", "telegram"), 1):
            target = self.open_reply_target(session, f"Вопрос {number}", f"q{number}")
            dispatch.send_reply(self.tasks, "TASK-042", target["run_id"], session, target["question_id"],
                                target["question_version"], source, f"reply-{number}", f"Ответ {number}", "sender")
        expected = [("question", None), ("reply", "board"), ("question", None), ("reply", "lead"),
                    ("question", None), ("reply", "telegram")]
        panel = api.api_dispatch_overview()["projects"][0]["runs"][0]
        for dialogue in (self.state()["dialogue"], panel["dialogue"]):
            self.assertEqual([(entry["kind"], entry.get("source")) for entry in dialogue], expected)

    def test_lead_and_telegram_replies_keep_their_place_and_time_on_both_surfaces(self):
        session = self.launch()
        for number, source in enumerate(("lead", "telegram"), 1):
            target = self.open_reply_target(session, f"Вопрос {number}", f"q{number}")
            self.send_message(self.state(), request_id=f"message-{number}", text=f"Уточнение {number}")
            dispatch.send_reply(self.tasks, "TASK-042", target["run_id"], session, target["question_id"],
                                target["question_version"], source, f"reply-{number}", f"Ответ {number}", "sender")
        card = self.state()
        panel = api.api_dispatch_overview()["projects"][0]["runs"][0]
        self.assertEqual([entry["text"] for entry in card["dialogue"]],
                         ["Вопрос 1", "Уточнение 1", "Ответ 1", "Вопрос 2", "Уточнение 2", "Ответ 2"])
        self.assertTrue(all(entry.get("occurred_at") for entry in card["dialogue"]))
        self.assertEqual(card["dialogue"], panel["dialogue"])
        # Команда ведущего по-прежнему не повторяет ответы в событиях.
        kinds = {event["kind"] for event in self.request_run("status")["dispatch"]["events"]}
        self.assertFalse(kinds & {"lead_reply", "telegram_reply"})

    def test_dialogue_reports_the_known_time_of_every_entry(self):
        session = self.launch()
        self.send_message(self.state())
        self.send_reply(self.open_reply_target(session))

        def times():
            panel = api.api_dispatch_overview()["projects"][0]["runs"][0]
            card = self.state()["dialogue"]
            self.assertEqual(panel["dialogue"], card)
            return {entry["kind"]: entry.get("occurred_at") for entry in card}

        with closing(sqlite3.connect(self.path)) as db, db:
            stored = dict(db.execute("SELECT kind, occurred_at FROM dispatch_events"))
        self.assertEqual(times(), {kind: stored[kind] for kind in ("message", "question", "reply")})
        self.assertTrue(all(times().values()))

        # Записи прежних версий хранились без времени.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dispatch_events SET occurred_at = NULL")
        self.assertEqual(times(), {"message": None, "question": None, "reply": None})

    def test_executor_is_told_to_record_the_decision_instead_of_a_copy(self):
        self.launch()
        prompts = [self.codex.sent[0][1]]
        run = dispatch.store.find(self.tasks, "TASK-042")
        for harness in ("codex", "claude"):
            for kind in ("development", "conflict"):
                prompts.append(dispatch._prompt({**run, "harness": harness, "kind": kind}))
        for prompt in prompts:
            decision = prompt.partition("запиши в карточку само решение")[2].partition("Этой записи достаточно")[0]
            self.assertIn("--from-user", decision)
            self.assertIn("не копию сообщения", decision)
            self.assertNotIn("дословн", decision)
            self.assertIn("Markdown из ответа команды дословно", prompt)
            self.assertIn("При повторе с тем же ID новой реплики нет", prompt)

    def test_simultaneous_replies_claim_one_slot_and_resolve_prevents_late_delivery(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        target = self.open_reply_target(session)
        barrier = Barrier(2, timeout=5)

        def board():
            barrier.wait()
            return self.send_reply(target)

        def lead():
            barrier.wait()
            return self.request_run(
                "reply", "Берём зелёный", request_id="other-reply", run_id=target["run_id"],
                executor_session_id=session, question_id=target["question_id"],
                question_version=target["question_version"],
            )["reply"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            board_reply, lead_reply = pool.submit(board), pool.submit(lead)
            self.assertEqual(board_reply.result(), lead_reply.result())

        decision = "В сессии выбрали голубой"
        append_note(self.task("TASK-042", "development"), decision, "Codex")
        self.request_run("resolve", decision, session, question_id=target["question_id"],
                         question_version=target["question_version"])
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 1)
        self.assertEqual(self.request_run("status")["dispatch"]["replies"][0]["state"], "superseded")

    def test_lost_reply_confirmation_requires_the_addressed_message(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        target = self.open_reply_target(session)
        self.codex.lose_response = self.codex.suppress_turn = True
        self.send_reply(target)
        self.worker.tick()
        self.codex.turn(session, "direct", "completed")
        self.codex.threads[session]["turns"][-1]["items"] = [
            {"type": "userMessage", "content": [{"type": "text", "text": "Берём синий"}]},
        ]
        restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        restarted.tick()
        self.assertEqual(self.send_reply(target)["state"], "verifying")
        self.assertEqual(len(self.codex.sent), 2)
        self.codex.threads[session]["turns"][-1]["items"].append(
            {"type": "userMessage", "content": [{"type": "text", "text": self.codex.sent[-1][1]}]},
        )
        restarted.tick()
        self.assertEqual(self.send_reply(target)["state"], "delivered")
        self.assertEqual(len(self.codex.sent), 2)

    def test_lost_start_response_recovers_live_turn_without_resending(self):
        self.codex.lose_response = True
        session = self.launch()
        self.assertEqual(self.state()["state"], "reconcile")
        restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        restarted.tick()
        restarted.tick()
        self.assertEqual(self.state()["state"], "running")
        self.assertEqual(self.state()["session_id"], session)
        self.assertEqual(len(self.codex.sent), 1)

    def test_unobserved_start_is_never_replayed_automatically(self):
        self.codex.lose_response = self.codex.suppress_turn = True
        self.launch()
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.state()["state"], "reconcile")
        self.assertEqual(len(self.codex.sent), 1)

    def test_probe_schedule_and_board_return(self):
        session = self.launch()
        thread = self.codex.threads.pop(session)
        with patch.object(dispatch, "time", return_value=1000) as clock:
            for delay in (5, 15, 30, 60, 120, 300, 300):
                self.worker.tick()
                run = self.state()
                self.assertEqual(run["last_probe"], clock.return_value)
                self.assertEqual(run["next_probe"], clock.return_value + delay)
                clock.return_value += delay
            clock.return_value -= 296
            self.codex.threads[session] = thread
            api.api_dispatch_wake()
            self.worker.tick()
            self.assertEqual(self.state()["state"], "reconcile")
            clock.return_value += 1
            api.api_dispatch_wake()
            api.api_dispatch_wake()
            self.worker.tick()
            self.assertEqual(self.state()["state"], "running")
            self.assertIsNone(self.state()["next_probe"])
            self.assertEqual(len(self.codex.sent), 1)

    def test_failed_turn_after_probe_stops_and_notifies_the_lead(self):
        session = self.launch()
        self.task("TASK-042", "development")
        thread = self.codex.threads.pop(session)
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.worker.tick()
            self.assertEqual((self.state()["state"], self.state()["next_probe"]), ("reconcile", 1005))
            self.codex.threads[session] = thread
            self.codex.turn(session, "first", "failed")
            thread["turns"][-1]["error"] = {"message": (
                "403 Forbidden: <html><style>body{display:none}</style>"
                "<body><h1>Access denied</h1><script>hidden()</script></body></html>"
            )}
            clock.return_value = 1005
            self.worker.tick()

        [failed] = [e for e in self.command("inbox")["events"] if e["kind"] == "failed"]
        self.assertIn("403 Forbidden: Access denied", failed["text"])
        self.assertNotIn("<", failed["text"])
        self.assertNotIn("hidden()", failed["text"])
        for view in (self.state(), self.limit_view(), api.api_dispatch_state("TASK-042")["dispatch"]):
            self.assertEqual(view["state"], "failed")
            self.assertIsNone(view["next_probe"])
            self.assertIsNone(view["waits"])

    def test_upgrade_clears_probes_only_for_finished_runs(self):
        self.launch()
        self.task("TASK-042", "development")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TRIGGER IF EXISTS dispatch_clear_finished_probe")
            self.become_old(db, 24)
            db.execute("""
                UPDATE dispatch_runs SET state = 'failed', detail = '403 Forbidden', next_probe = 1200
                WHERE task_id = 'TASK-042'
            """)
            for number, state in enumerate(("failed", "paused", "closed", "ready", "idle", "reconcile"), start=1):
                db.execute("""
                    INSERT INTO dispatch_runs (id, tasks_dir, task_id, cwd, harness, request, state, next_probe, probe_step)
                    VALUES (?, ?, ?, ?, 'codex', '', ?, 1200, 2)
                """, (number + 10, str(self.tasks), f"TASK-{number:03}",
                      str(self.tasks.parent / f"old-{number}"), state))

        for view in (self.limit_view(), api.api_dispatch_state("TASK-042")["dispatch"]):
            self.assertEqual((view["state"], view["detail"], view["next_probe"]), ("failed", "403 Forbidden", None))
        with dispatch.store.connection() as db:
            probes = {row["state"]: (row["next_probe"], row["probe_step"]) for row in db.execute(
                "SELECT state, next_probe, probe_step FROM dispatch_runs WHERE id > 10")}
        self.assertEqual(probes, dict.fromkeys(("failed", "paused", "closed", "ready"), (None, 0))
                         | dict.fromkeys(("idle", "reconcile"), (1200, 2)))

    def fail_limit(self, reset=1200):
        session = self.launch()
        self.codex.turn(session, "first", "failed")
        self.codex.threads[session]["turns"][-1]["error"] = {
            "codexErrorInfo": "usageLimitExceeded", "message": "Достигнут недельный лимит"}
        self.windows = {"primary": {"usedPercent": 20, "resetsAt": 1100},
                        "secondary": {"usedPercent": 100, "resetsAt": reset}}
        self.codex.rate_limits = lambda: {"rateLimitsByLimitId": {
            "codex": self.windows, "other": {"primary": {"usedPercent": 100, "resetsAt": 1050}}}}
        self.worker.tick()
        return session

    def limit_view(self):
        return api.api_dispatch_overview()["projects"][0]["runs"][0]

    def limit_after_reply(self, *, lead=False, newer=False):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        target = self.open_reply_target(session)
        if lead:
            self.request_run("reply", "Синий", **{k: v for k, v in target.items() if k != "session_id"},
                             executor_session_id=session, request_id="answer")
        else:
            self.send_reply(target)
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.request_run("status")["dispatch"]["replies"][0]["state"], "delivered")
        if newer:
            self.open_reply_target(session, "Какой оттенок?", "q2")
        self.codex.turn(session, self.state()["turn_id"], "failed")
        self.codex.threads[session]["turns"][-1]["error"] = {
            "codexErrorInfo": "usageLimitExceeded", "message": "Usage limit reached. Try again later.",
            "resetsAt": 1200}
        self.codex.rate_limits = lambda: {"rateLimits": {"primary": {"usedPercent": 0}}}
        self.worker.tick()
        return session

    def test_limit_board_reply_restart(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.limit_after_reply()
            run = self.limit_view()
            self.assertEqual(run["display_state"], "limit")
            self.assertEqual(run["next_probe"], 1200)
            self.assertFalse(run["can_reply"])
            self.assertEqual([x["kind"] for x in run["dialogue"]], ["question", "reply"])
            self.assertNotEqual(self.request_run("status")["dispatch"]["state"], "waiting")
            restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
            with patch.object(self.codex, "rate_limits", wraps=self.codex.rate_limits) as read:
                restarted.tick()
                read.assert_not_called()
            self.codex.lose_response = True
            clock.return_value = 1200
            restarted.tick()
            restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
            restarted.tick()
            restarted.tick()
            self.assertEqual(len(self.codex.sent), 3)
            self.assertEqual(self.codex.sent[-1][0], session)
            self.assertNotIn("Берём синий", self.codex.sent[-1][1])
            self.assertEqual(self.state()["state"], "running")

    def test_limit_delayed_confirmation(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.limit_after_reply()
            self.codex.lose_response = self.codex.suppress_turn = True
            clock.return_value = 1200
            self.worker.tick()
            restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
            restarted.tick()
            self.assertEqual(self.state()["next_probe"], 1205)
            self.codex.turn(session, "confirmed", "inProgress")
            self.codex.threads[session]["turns"][-1]["items"] = [
                {"type": "userMessage", "content": [{"type": "text", "text": self.codex.sent[-1][1]}]}]
            clock.return_value = 1205
            restarted.tick()
            self.assertEqual(self.state()["turn_id"], "confirmed")
            self.assertIsNone(self.state()["next_probe"])
            self.assertEqual(len(self.codex.sent), 3)

    def test_reply_confirmed_after_unavailable_session_continues(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.launch()
            self.codex.turn(session, "first", "completed")
            target = self.open_reply_target(session)
            self.codex.lose_response = True
            self.send_reply(target)
            self.worker.tick()
            with patch.object(self.codex, "read", side_effect=dispatch_codex.Unavailable):
                self.worker.tick()
            self.assertIsNotNone(self.state()["next_probe"])
            for moment in (1005, 1020, 1050):
                clock.return_value = moment
                self.worker.tick()
            self.assertEqual(self.request_run("status")["dispatch"]["replies"][0]["state"], "delivered")
            self.assertEqual(self.state()["state"], "running")
            self.assertEqual(len(self.codex.sent), 2)

    def test_limit_unverified_answer(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.launch()
            self.codex.turn(session, "first", "completed")
            target = self.open_reply_target(session)
            self.codex.lose_response = self.codex.suppress_turn = True
            self.send_reply(target)
            self.worker.tick()
            self.codex.turn(session, "direct", "failed")
            self.codex.threads[session]["turns"][-1]["error"] = {
                "codexErrorInfo": "usageLimitExceeded", "resetsAt": 1200}
            self.worker.tick()
            clock.return_value = 1200
            self.worker.tick()
            self.assertEqual(self.limit_view()["question_version"], target["question_version"])
            self.assertIsNone(self.limit_view()["next_probe"])
            self.assertEqual(len(self.codex.sent), 2)

    def test_limit_lead_reply_history(self):
        with patch.object(dispatch, "time", return_value=1000):
            self.limit_after_reply(lead=True)
            run = self.limit_view()
            event = next(e for e in run["events"] if e["kind"] == "recovery_limit")
            self.assertNotIn("Usage", event["text"])
            self.assertIn("Лимит", event["text"])
            self.assertIn("1970", event["text"])
            self.assertEqual(event["details"], "Usage limit reached. Try again later.")
            self.assertEqual(event["source"], "Диспетчер")
            self.assertTrue(event["important"])
            self.assertEqual(run["next_probe"], 1200)
            self.assertNotIn("Usage", run["detail"])

    def test_limit_newer_question(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.limit_after_reply(newer=True)
            clock.return_value = 1300
            self.worker.tick()
            run = self.limit_view()
            self.assertEqual(run["question"], "Какой оттенок?")
            self.assertIsNone(run["next_probe"])
            self.assertEqual(len(self.codex.sent), 2)

    def test_limit_late_probe_cancelled(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.fail_limit()
            run = self.limit_view()
            def cancel():
                req = Request({**self.request.scope, "headers": [(b"x-taskmark-dispatch", b"board")]})
                body = api.CancelLimitIn(run_id=run["run_id"], event_id=run["recovery"]["id"])
                api.api_cancel_limit("TASK-042", body, req)
                return {"rateLimits": {"secondary": {"usedPercent": 0}}}

            self.codex.rate_limits = cancel
            clock.return_value = 1200
            self.worker.tick()
            dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()
            self.assertIn("отменено", self.limit_view()["detail"])
            self.assertIsNone(self.limit_view()["next_probe"])
            self.assertEqual(len(self.codex.sent), 1)

    def test_limit_recheck(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.fail_limit()
            event = next(e for e in self.limit_view()["events"] if e["kind"] == "recovery_limit")
            self.assertIn("недельный", event["details"])
            self.assertNotIn("недельный", self.state()["detail"])
            self.assertEqual(self.state()["limit_until"], 1200)
            self.assertEqual(self.state()["next_probe"], 1200)
            self.assertEqual(self.limit_view()["next_probe"], 1200)
            api.api_dispatch_wake()
            with patch.object(self.codex, "rate_limits", wraps=self.codex.rate_limits) as read:
                self.worker.tick()
                read.assert_not_called()
            clock.return_value = 1200
            self.windows["secondary"]["resetsAt"] = 1400
            self.worker.tick()
            self.assertEqual(self.limit_view()["next_probe"], 1400)
            self.assertIn("Лимит ещё не восстановлен", self.limit_view()["detail"])
            self.assertIn("Лимит ещё не восстановлен", self.request_run("status")["dispatch"]["recovery"]["text"])
            self.assertEqual(len(self.codex.sent), 1)
            clock.return_value = 1400
            self.windows["secondary"]["usedPercent"] = 0
            self.worker.tick()
            self.worker.tick()
            self.assertEqual(len(self.codex.sent), 2)
            self.assertEqual(self.codex.sent[-1][0], session)
            self.assertIsNone(self.state()["recovery"])

    def test_limit_cancel(self):
        (self.tasks / "board.md").write_text(
            "## Backlog\n\n## To Do\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n", encoding="utf-8")
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.fail_limit()
            run = self.limit_view()
            self.assertEqual(run["limit_until"], run["next_probe"])
            req = Request({**self.request.scope, "headers": [(b"x-taskmark-dispatch", b"board")]})
            body = api.CancelLimitIn(run_id=run["run_id"], event_id=run["recovery"]["id"])
            api.api_cancel_limit("TASK-042", body, req)
            self.assertIsNone(self.limit_view()["next_probe"])
            self.assertIsNone(self.state()["limit_until"])
            self.assertIsNone(self.state()["next_probe"])
            self.assertIn("отменено", self.state()["detail"])
            self.assertIn("отменено", self.limit_view()["detail"])
            self.assertEqual(self.limit_view()["recovery"]["owner"], "human")
            task = next(task for column in api.api_board()["columns"] for group in column["groups"]
                        for task in group["tasks"] if task["id"] == "TASK-042")
            marker = task["dispatch_marker"]
            self.assertEqual(marker["display_state"], "limit")
            self.assertEqual(marker["recovery"]["owner"], "human")
            self.windows["secondary"]["usedPercent"] = 0
            clock.return_value = 1500
            self.worker.tick()
            self.assertEqual(len(self.codex.sent), 1)

    def disable(self):
        return api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))

    def resume_after_limit_when_disabled(self, before_failure):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.launch()
            if before_failure:
                self.disable()
            self.codex.turn(session, "first", "failed")
            self.codex.threads[session]["turns"][-1]["error"] = {
                "codexErrorInfo": "usageLimitExceeded", "resetsAt": 1200}
            self.codex.rate_limits = lambda: {"rateLimits": {"primary": {"usedPercent": 0}}}
            self.worker.tick()
            self.disable()
            self.assertEqual(self.limit_view()["next_probe"], 1200)
            self.worker.tick()
            self.assertEqual(len(self.codex.sent), 1)
            clock.return_value = 1200
            for _ in range(3):
                self.worker.tick()
            self.assertEqual([to for to, _ in self.codex.sent], [session, session])

    def test_limit_disabled(self):
        self.resume_after_limit_when_disabled(before_failure=False)

    def test_limit_after_disabling(self):
        self.resume_after_limit_when_disabled(before_failure=True)

    def test_limit_can_be_cancelled_when_disabled(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.fail_limit()
            self.disable()
            run = self.limit_view()
            req = Request({**self.request.scope, "headers": [(b"x-taskmark-dispatch", b"board")]})
            api.api_cancel_limit("TASK-042", api.CancelLimitIn(run_id=run["run_id"],
                                                               event_id=run["recovery"]["id"]), req)
            self.windows["secondary"]["usedPercent"] = 0
            clock.return_value = 1500
            self.worker.tick()
            self.assertEqual(len(self.codex.sent), 1)

    def test_reply_and_message_reach_started_run_when_disabled(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        target = self.open_reply_target(session)
        self.disable()
        shown = self.state()
        self.assertTrue(shown["can_reply"])
        self.assertTrue(shown["can_message"])
        self.send_reply(target)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual([to for to, _ in self.codex.sent], [session, session])
        self.assertIn("Берём синий", self.codex.sent[-1][1])
        self.codex.turn(session, self.state()["turn_id"], "completed")
        target = self.open_reply_target(session, "Какой оттенок?", "q2")
        self.request_run("reply", "Лазурный", **{k: v for k, v in target.items() if k != "session_id"},
                         executor_session_id=session, request_id="lead-reply")
        for _ in range(3):
            self.worker.tick()
        self.assertEqual([to for to, _ in self.codex.sent], [session] * 3)
        self.assertIn("Лазурный", self.codex.sent[-1][1])
        self.send_message(self.state())
        self.worker.tick()
        self.assertIn("Нужна короткая сводка", self.codex.steered[-1][2])

    def test_started_run_resumes_when_disabled(self):
        session = self.launch()
        cwd = self.state()["cwd"]
        self.disable()
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        self.command("resume", "TASK-042", "--request-id", "resume-off")
        self.worker.tick()
        self.assertEqual([to for to, _ in self.codex.sent], [session, session])
        self.pause()
        self.codex.turn(session, self.state()["turn_id"], "completed")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "suspended")
        self.pause(None)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual([to for to, _ in self.codex.sent], [session] * 3)
        self.assertEqual((self.state()["state"], self.state()["cwd"]), ("running", cwd))

    def test_unstarted_retry_stays_refused_when_disabled(self):
        self.enable()
        self.request_run(text="Возьми TASK-042")
        self.disable()
        self.worker.tick()
        self.request_run(text="Повтор")
        self.worker.tick()
        self.assertFalse(self.codex.sent)
        self.assertIn("режим", self.state()["detail"])

    def test_mode_rules_do_not_stop_started_run(self):
        self.deployed_codex()
        self.worker.tick()
        session = self.state()["session_id"]
        rules = self.tasks.parent / "AGENTS.md"
        initial = rules.read_text(encoding="utf-8")

        def resume(key):
            self.codex.turn(session, self.state()["turn_id"], "interrupted")
            self.worker.tick()
            self.command("resume", "TASK-042", "--request-id", key)
            self.worker.tick()
            return len(self.codex.sent)

        self.disable()
        self.assertEqual(resume("before-banner"), 2, self.state())
        for item in api.api_agentic_stale()["items"]:
            api.api_agentic_resolve(api.ResolveIn(part=item["part"], name=item["name"], action="template"))
        self.assertNotEqual(rules.read_text(encoding="utf-8"), initial)
        self.assertEqual(resume("after-banner"), 3, self.state())
        self.assertEqual({to for to, _ in self.codex.sent}, {session})
        changed = rules.read_text(encoding="utf-8")
        for key, text in (("outside", "Своё правило\n" + changed),
                          ("inside", changed.replace("# TASK MANAGEMENT", "# TASK MANAGEMENT\n\nСвоё правило", 1))):
            with self.subTest(change=key):
                self.assertNotEqual(text, changed)
                rules.write_text(text, encoding="utf-8")
                sent = len(self.codex.sent)
                self.assertEqual(resume(key), sent + 1)
                self.assertEqual((Path(self.state()["cwd"]) / "AGENTS.md").read_text(encoding="utf-8"), text)

    def test_dispatcher_stays_visible_until_run_closes(self):
        session = self.launch()
        self.disable()

        def visible():
            projects = api.api_dispatch_overview()["projects"]
            self.assertEqual(api.api_projects()["dispatcher_available"], bool(projects))
            return [(p["name"], [run["task_id"] for run in p["runs"]]) for p in projects]

        shown = [("проект", ["TASK-042"])]
        self.assertEqual(visible(), shown)
        self.assertFalse(api.api_dispatch_overview()["projects"][0]["transfer"]["items"])
        self.request_run("checked", "Проверки прошли", session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertEqual(visible(), shown)
        self.task("TASK-042", "done")
        self.worker.tick()
        self.assertEqual(visible(), [])

    def pause(self, reason="Ждём решение", task_id="TASK-042"):
        self.task(task_id, "development", f"paused: {reason}\n" if reason else "")

    def test_paused_assignment_continues_in_same_session(self):
        session = self.launch()
        before = self.request_run("status")["dispatch"]
        self.pause()
        self.worker.tick()
        self.assertEqual(self.state()["state"], "running")  # Начатый ход заканчивается.
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        run = self.state()
        self.assertEqual((run["state"], run["detail"], run["can_message"]), ("suspended", "Ждём решение", False))
        other = self.request_run(task_id="TASK-041")
        self.assertEqual(other["route"], "dispatcher")
        self.worker.tick()
        self.pause(None)
        self.worker.tick()
        self.assertEqual(self.state()["state"], "suspended")
        self.assertIn("TASK-041", self.state()["detail"])
        self.assertEqual(len(self.codex.sent), 2)
        other = self.request_run("status", task_id="TASK-041")["dispatch"]
        self.task("TASK-041", "done")
        self.codex.turn(other["session_id"], other["turn_id"], "completed")
        for _ in range(3):
            self.worker.tick()
        run = self.request_run("status")["dispatch"]
        self.assertEqual((run["state"], run["run_id"], run["session_id"], run["cwd"]),
                         ("running", before["run_id"], session, before["cwd"]))
        self.assertEqual([target for target, _ in self.codex.sent].count(session), 2)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(len(self.codex.sent), 3)

    def test_lost_confirmation_after_pause_does_not_repeat(self):
        session = self.launch()
        self.pause()
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.codex.lose_response = True
        self.pause(None)
        self.worker.tick()
        self.worker = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(self.state()["state"], "running")
        self.assertEqual(len(self.codex.sent), 2)

    def test_answer_during_pause_arrives_after_it(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        target = self.open_reply_target(session)
        self.pause()
        self.worker.tick()
        run = self.state()
        self.assertEqual((run["state"], run["question"], run["can_reply"]), ("suspended", "Какой цвет?", True))
        self.assertEqual(self.send_reply(target)["state"], "queued")
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 1)
        self.pause(None)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2)
        self.assertIn("Берём синий", self.codex.sent[-1][1])

    def test_unanswered_question_survives_pause(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        self.open_reply_target(session)
        self.pause()
        self.worker.tick()
        self.pause(None)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual((self.state()["state"], self.state()["question"]), ("waiting", "Какой цвет?"))
        self.assertEqual(len(self.codex.sent), 1)

    def test_limited_task_continues_before_waiting_ones(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.fail_limit()
            other = self.request_run(task_id="TASK-041")["dispatch"]
            self.assertEqual((other["state"], other["waits"]), ("suspended", {"kind": "limit"}))
            config.save_project_config(self.second, {"autonomy_enabled": True})
            (self.second / "TASK-051-fixture.md").write_text("---\nid: TASK-051\nstatus: todo\n---\n", encoding="utf-8")
            api.api_dispatch_request("TASK-051", api.DispatchIn(
                tasks_dir=str(self.second), session_id="second-lead", operation="start", text="Возьми"), self.request)
            self.tick_queue()
            self.assertEqual(len(self.codex.sent), 1)
            # Лимит ещё действует: ждут все, время новое.
            clock.return_value = 1200
            self.windows["secondary"]["resetsAt"] = 1400
            self.tick_queue()
            self.assertEqual(len(self.codex.sent), 1)
            self.windows["secondary"]["usedPercent"] = 0
            clock.return_value = 1400
            self.tick_queue()
            self.assertEqual([to for to, _ in self.codex.sent], [session, session])
            waiting = self.request_run("status", task_id="TASK-041")["dispatch"]
            self.assertEqual(waiting["waits"], {"kind": "place", "task_id": "TASK-042"})
            # Проба прошла, другой проект больше не ждёт.
            clock.return_value = 1400 + 61
            self.tick_queue()
            self.assertEqual(dispatch.store.find(self.second, "TASK-051")["state"], "running")
            self.task("TASK-042", "done")
            self.codex.turn(session, self.state()["turn_id"], "completed")
            self.tick_queue()
            self.assertEqual(self.request_run("status", task_id="TASK-041")["dispatch"]["state"], "running")

    def test_chosen_task_of_the_pass_waits_for_limit_and_returns(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.queue_board("TASK-042", "TASK-041")
            plan = self.start_queue(all_tasks=True)
            self.worker.tick()
            self.assertEqual(self.state()["state"], "queued")
            dispatch.store.set_limit("codex", 1200)  # Лимит исчерпал исполнитель другого проекта.
            self.tick_queue()
            self.assertEqual((self.state()["state"], self.state()["waits"]), ("suspended", {"kind": "limit"}))
            self.assertEqual(self.queue_command("status")["started"], 0)
            self.assertEqual(self.codex.sent, [])
            clock.return_value = 1200
            self.tick_queue()
            self.assertEqual(self.state()["state"], "running")
            self.assertEqual(self.queue_command("status")["current"]["task_id"], "TASK-042")
            self.assertEqual(len(self.codex.sent), 1)
            self.assertEqual(self.queue_command("status")["id"], plan["id"])

    def test_approved_launch_waits_for_limit(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.queue_board("TASK-042")
            plan = self.start_queue("confirm", all_tasks=True)
            self.tick_queue()
            proposal = self.queue_command("status")["proposal"]
            dispatch.store.set_limit("codex", 1200)
            self.queue_command("approve", queue_id=plan["id"], proposal_id=proposal["id"], request_id="yes")
            self.tick_queue()
            self.assertIsNone(self.request_run("status")["dispatch"])
            clock.return_value = 1200
            self.tick_queue()
            self.assertEqual(self.state()["state"], "running")

    def test_paused_card_at_limit_still_holds_other_tasks(self):
        with patch.object(dispatch, "time", return_value=1000):
            session = self.launch()
            self.pause()
            self.codex.turn(session, "first", "failed")
            self.codex.threads[session]["turns"][-1]["error"] = {
                "codexErrorInfo": "usageLimitExceeded", "resetsAt": 1200}
            self.worker.tick()
            self.assertEqual(self.state()["state"], "suspended")
            self.request_run(task_id="TASK-041")
            self.tick_queue()
            self.assertEqual(len(self.codex.sent), 1)

    def test_question_after_past_limit_keeps_project_busy(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.fail_limit()
            self.windows["secondary"]["usedPercent"] = 0
            clock.return_value = 1500
            self.worker.tick()
            self.worker.tick()
            self.open_reply_target(session)
            self.codex.turn(session, self.state()["turn_id"], "completed")
            self.worker.tick()
            self.assertEqual(self.request_run("status")["dispatch"]["state"], "waiting")
            with self.assertRaises(HTTPException) as refused:
                self.request_run(task_id="TASK-041")
            self.assertIn("TASK-042", refused.exception.detail)

    def test_queue_waits_for_answer_after_past_limit(self):
        self.queue_board("TASK-042", "TASK-041")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        first = self.state()
        with dispatch.store.connection() as db:
            dispatch.Store._event(db, first["run_id"], "recovery_limit", "Лимит исчерпан.")
        self.open_reply_target(first["session_id"])
        self.codex.turn(first["session_id"], first["turn_id"], "completed")
        self.tick_queue()
        self.assertEqual(self.queue_command("status")["current"]["task_id"], "TASK-042")
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["dispatch"])

    def test_pause_at_limit_waits_for_both(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.fail_limit()
            self.pause()
            self.worker.tick()
            self.assertEqual(self.state()["state"], "suspended")
            self.windows["secondary"]["usedPercent"] = 0
            clock.return_value = 1500
            self.worker.tick()
            self.assertEqual(len(self.codex.sent), 1)
            self.pause(None)
            for _ in range(3):
                self.worker.tick()
            self.assertEqual([target for target, _ in self.codex.sent], [session, session])

    def test_pause_removed_before_limit_returns(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.fail_limit()
            self.pause()
            self.worker.tick()
            self.pause(None)
            self.worker.tick()
            self.assertEqual(self.limit_view()["display_state"], "limit")
            self.assertEqual(len(self.codex.sent), 1)
            self.windows["secondary"]["usedPercent"] = 0
            clock.return_value = 1500
            self.worker.tick()
            self.assertEqual(len(self.codex.sent), 2)

    def test_limit_without_reset_can_be_paused_and_cancelled(self):
        self.fail_limit(None)
        self.pause()
        self.worker.tick()
        self.assertEqual(self.state()["state"], "suspended")
        self.task("TASK-042", "cancelled")
        config.save_project_config(self.tasks, {"pipeline": ["backlog", "todo", "development", "testing", "done",
                                                            "cancelled"]})
        self.worker.tick()
        run = self.request_run("status")["dispatch"]
        self.assertEqual(run["state"], "closed")
        self.worker.tick()
        self.assertEqual(len([s for s in self.codex.sent if "Возьми TASK-042" in s[1]]), 1)

    def test_queue_goes_on_without_paused_task_and_takes_it_back(self):
        self.queue_board("TASK-042", "TASK-041")
        self.task("TASK-043")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        first = self.state()
        self.pause()
        self.codex.turn(first["session_id"], first["turn_id"], "completed")
        self.tick_queue()
        second = self.request_run("status", task_id="TASK-041")["dispatch"]
        self.assertEqual(second["state"], "running")
        self.queue_board("TASK-043")
        self.pause(None)
        self.tick_queue()
        self.assertEqual(self.state()["state"], "suspended")
        self.task("TASK-041", "testing")
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET state = 'ready' WHERE id = ?", (second["run_id"],))
        self.codex.turn(second["session_id"], second["turn_id"], "completed")
        self.tick_queue()
        self.assertEqual(self.state()["state"], "running")
        self.assertIsNone(self.request_run("status", task_id="TASK-043")["dispatch"])
        self.assertEqual(self.queue_command("status")["current"]["task_id"], "TASK-042")

    def pause_in_queue(self):
        """Проход, единственная задача которого ждёт ответа и стоит на паузе."""
        self.queue_board("TASK-042")
        plan = self.start_queue(allowed_task_ids=["TASK-042"])
        self.tick_queue()
        run = self.state()
        self.queue_board()
        target = self.open_reply_target(run["session_id"])
        self.codex.turn(run["session_id"], run["turn_id"], "completed")
        self.tick_queue()
        self.pause()
        self.tick_queue()
        self.assertEqual(self.state()["state"], "suspended")
        return plan, run, target

    def test_queue_waits_for_its_paused_task(self):
        plan, run, target = self.pause_in_queue()
        queue = self.queue_command("status")
        self.assertEqual((queue["state"], queue["current"]), ("active", None))
        self.assertIn("TASK-042", queue["detail"])
        self.assertIn("Ждём решение", queue["detail"])
        self.assertEqual(api.api_dispatch_overview()["projects"][0]["queue"]["detail"], queue["detail"])

        self.pause(None)
        self.tick_queue()
        queue = self.queue_command("status")
        self.assertEqual((queue["current"]["task_id"], queue["detail"]), ("TASK-042", None))
        self.send_reply(target)
        self.tick_queue()
        current = self.queue_command("status")["current"]
        self.assertEqual((current["state"], current["session_id"]), ("running", run["session_id"]))
        stopped = self.queue_command("stop", queue_id=plan["id"], run_id=current["run_id"],
                                     turn_id=current["turn_id"], request_id="stop-after-pause")
        self.assertEqual(stopped["state"], "paused")

    def test_queue_finishes_when_its_paused_task_is_cancelled(self):
        self.pause_in_queue()
        config.save_project_config(self.tasks, {"pipeline": ["backlog", "todo", "development", "testing", "done",
                                                            "cancelled"], "autonomy_enabled": True})
        self.task("TASK-042", "cancelled")
        self.tick_queue()
        self.assertEqual(self.queue_command("status")["state"], "finished")

    def test_queue_waits_for_its_task_at_limit(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.queue_board("TASK-042")
            self.start_queue(allowed_task_ids=["TASK-042"], max_tasks=1)
            self.tick_queue()
            run = self.state()
            self.queue_board()
            self.codex.turn(run["session_id"], run["turn_id"], "failed")
            self.codex.threads[run["session_id"]]["turns"][-1]["error"] = {
                "codexErrorInfo": "usageLimitExceeded", "message": "Лимит", "resetsAt": 1200}
            windows = {"primary": {"usedPercent": 100, "resetsAt": 1200}}
            self.codex.rate_limits = lambda: {"rateLimits": windows}
            self.tick_queue()
            queue = self.queue_command("status")
            self.assertEqual((queue["state"], queue["current"]), ("active", None))
            self.assertEqual(queue["detail"], "Проход ждёт TASK-042.")
            self.assertEqual(queue["limit"], {"until": 1200, "known": True, "task_id": "TASK-042"})
            windows["primary"]["usedPercent"] = 0
            clock.return_value = 1500
            self.tick_queue()
            self.assertEqual(self.queue_command("status")["current"]["task_id"], "TASK-042")

    def test_waiting_queue_does_not_block_other_assignments(self):
        plan, _, _ = self.pause_in_queue()
        self.request_run(task_id="TASK-041")
        self.worker.tick()
        other = self.request_run("status", task_id="TASK-041")["dispatch"]
        self.assertEqual(other["state"], "running")
        self.assertEqual(self.queue_command("status", queue_id=plan["id"])["state"], "active")
        self.task("TASK-041", "done")
        self.codex.turn(other["session_id"], other["turn_id"], "completed")
        self.tick_queue()

        self.task("TASK-043")
        self.queue_board("TASK-043")
        fresh = self.queue_command("start", mode="automatic", request_id="next", text="Возьми", all_tasks=True)
        self.assertNotEqual(fresh["id"], plan["id"])
        self.assertEqual(self.queue_command("status", queue_id=plan["id"])["state"], "finished")
        self.assertEqual(self.state()["state"], "suspended")

    def test_paused_assignment_moves_to_new_lead(self):
        session = self.launch()
        self.pause()
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        shown = api.api_dispatch_transfer(api.TransferIn(tasks_dir=str(self.tasks), session_id="new-lead"), self.request)
        keys = [item["key"] for item in shown["items"]]
        self.assertEqual([item["task"] for item in shown["items"]], ["TASK-042"])
        shown = api.api_dispatch_transfer(api.TransferIn(tasks_dir=str(self.tasks), session_id="new-lead", items=keys),
                                          self.request)
        api.api_dispatch_transfer(api.TransferIn(tasks_dir=str(self.tasks), session_id="new-lead", items=keys,
                                                 confirm=shown["token"]), self.request)
        self.assertEqual(self.state()["source_session_id"], "new-lead")

    def test_other_assignment_does_not_block_ordinary_work(self):
        self.launch()
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.assertEqual(self.command("start", "TASK-041"), {"route": "local"})
        self.assertIsNone(self.request_run("status", task_id="TASK-041")["workspace"])

    def test_limit_stale_or_busy(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.fail_limit()
            self.windows["secondary"]["usedPercent"] = 0
            self.codex.turn(session, "another", "inProgress")
            clock.return_value = 1200
            self.worker.tick()
            self.assertIn("занята", self.limit_view()["detail"])
            self.assertIsNone(self.limit_view()["next_probe"])
            self.assertEqual(len(self.codex.sent), 1)

    def test_limit_question(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.fail_limit()
            self.request_run("question", "Продолжать?", source=session, request_id="q-limit")
            self.windows["secondary"]["usedPercent"] = 0
            clock.return_value = 1200
            self.worker.tick()
            self.assertIsNone(self.limit_view()["next_probe"])
            self.assertEqual(len(self.codex.sent), 1)

    def test_limit_restart_after_lost_response(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.fail_limit()
            self.windows["secondary"]["usedPercent"] = 0
            self.codex.lose_response = True
            clock.return_value = 1200
            self.worker.tick()
            restarted = dispatch.Worker(dispatch.store, {"codex": CodexAgent(self.codex)})
            restarted.tick()
            restarted.tick()
            self.assertEqual(self.state()["state"], "running")
            self.assertEqual(self.state()["session_id"], session)
            self.assertEqual(len(self.codex.sent), 2)

    def test_limit_unconfirmed_recovery(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.fail_limit()
            del self.windows["secondary"]
            clock.return_value = 1200
            self.worker.tick()
            self.assertIn("Срок неизвестен", self.limit_view()["detail"])
            self.assertEqual(self.limit_view()["next_probe"], 3000)
            self.assertIsNone(self.state()["limit_until"])
            self.assertEqual(self.state()["next_probe"], 3000)
            self.assertEqual(len(self.codex.sent), 1)
            # Сведений о лимите по-прежнему нет: пробуем сами.
            clock.return_value = 3000
            self.worker.tick()
            self.assertEqual(len(self.codex.sent), 2)

    def test_limit_direct_reset_and_unavailable(self):
        with patch.object(dispatch, "time", return_value=1000) as clock:
            session = self.launch()
            self.codex.turn(session, "first", "failed")
            self.codex.threads[session]["turns"][-1]["error"] = {
                "codexErrorInfo": "usageLimitExceeded", "resetsAt": 1300}
            with patch.object(self.codex, "rate_limits", side_effect=dispatch_codex.Unavailable) as read:
                self.worker.tick()
                self.assertEqual(self.limit_view()["next_probe"], 1300)
                read.assert_not_called()
                clock.return_value = 1300
                self.worker.tick()
                self.worker.tick()
                read.assert_called_once()
            self.assertIn("Срок неизвестен", self.limit_view()["detail"])
            self.assertEqual(self.limit_view()["next_probe"], 3100)
            self.assertEqual(len(self.codex.sent), 1)

    def test_limit_queue_manual_stop(self):
        self.queue_board("TASK-042")
        plan = self.start_queue(all_tasks=True)
        self.tick_queue()
        run = self.state()
        self.queue_command("stop", queue_id=plan["id"], run_id=run["run_id"],
                           turn_id=run["turn_id"], request_id="stop-at-limit")
        session = run["session_id"]
        self.codex.turn(session, run["turn_id"], "failed")
        self.codex.threads[session]["turns"][-1]["error"] = {
            "codexErrorInfo": "usageLimitExceeded", "resetsAt": 2000000000}
        self.worker.tick()
        self.assertEqual(self.limit_view()["recovery"]["reason"], "stopped")
        self.assertIsNone(self.limit_view()["next_probe"])
        self.assertEqual(len(self.codex.sent), 1)

    def test_limit_missing_reset(self):
        with patch.object(dispatch, "time", return_value=1000):
            self.fail_limit(None)
        event = next(e for e in self.limit_view()["events"] if e["kind"] == "recovery_limit")
        self.assertIn("недельный", event["details"])
        self.assertIn("Срок неизвестен", self.limit_view()["detail"])
        self.assertEqual(self.limit_view()["next_probe"], 2800)

    def test_failure_reason(self):
        session = self.launch()
        self.codex.turn(session, "first", "failed")
        self.codex.threads[session]["turns"][-1]["error"] = {"message": "Соединение потеряно"}
        self.worker.tick()
        self.assertIn("Соединение потеряно", self.request_run("status")["dispatch"]["detail"])
        self.assertNotIn("лимит", self.state()["detail"])

    def test_probe_limit_stops_polling(self):
        session = self.launch()
        self.codex.turn(session, "first", "failed")
        self.codex.threads[session]["turns"][-1]["error"] = {"codexErrorInfo": "usageLimitExceeded"}
        self.worker.tick()
        self.assertIn("Лимит исчерпан", self.state()["detail"])
        self.assertIn("Срок неизвестен", self.request_run("status")["dispatch"]["detail"])
        with patch.object(self.codex, "read", wraps=self.codex.read) as read:
            api.api_dispatch_wake()
            self.worker.tick()
            self.assertFalse(any(call.args[0] == session for call in read.call_args_list))
        self.assertEqual(self.state()["recovery"]["reason"], "limit")
        self.assertEqual(api.api_dispatch_overview()["projects"][0]["runs"][0]["display_state"], "limit")
        self.request_run("resume", "После лимита", request_id="after-limit")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "running")
        self.assertIn("После лимита", self.codex.sent[-1][1])
        self.assertIsNone(self.state()["recovery"])

    def test_probe_queue_backoff_survives_restart(self):
        self.queue_board("TASK-042", "TASK-041")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        session = self.state()["session_id"]
        thread = self.codex.threads.pop(session)
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.worker.tick()
            clock.return_value += 5
            self.worker.tick()
            restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
            clock.return_value += 6
            api.api_dispatch_wake()
            restarted.tick()
            self.assertEqual(self.state()["next_probe"], 1041)
            self.codex.threads[session] = thread
            self.codex.turn(session, self.state()["turn_id"], "failed")
            thread["turns"][-1]["error"] = {"kind": "limit", "resetsAt": "19:30"}
            clock.return_value += 30
            restarted.tick()
            self.assertIn("19:30", self.request_run("status")["dispatch"]["detail"])
            card = self.state()
            self.assertEqual(card["next_probe"], 2841)
            self.assertIsNone(card["limit_until"])
            self.assertEqual(len(self.codex.sent), 1)

    def test_probe_does_not_replace_newer_turn(self):
        session = self.launch()
        self.codex.turn(session, "first", "interrupted")
        response = self.codex.threads[session]
        run_id = self.state()["run_id"]

        def late_read(name, **kwargs):
            self.assertEqual(name, session)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE dispatch_runs SET turn_id = 'new' WHERE id = ?", (run_id,))
            return response

        with patch.object(self.codex, "read", side_effect=late_read):
            self.worker.tick()
        self.assertEqual((self.state()["state"], self.state()["turn_id"]), ("running", "new"))

    def delivered_for_probe(self, before_delivery=None, files=("message.txt",)):
        session = self.launch()
        self.task("TASK-042", "development")
        cwd = Path(self.state()["cwd"])
        for name in files:
            path = cwd / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Правка", encoding="utf-8")
        self.request_run("prepare", source=session)
        self.request_run("checked", "Проверено", source=session)
        self.request_run("integrate", source=session)
        if before_delivery:
            before_delivery()
        self.request_run("delivered", "Рабочая версия", source=session)
        self.task("TASK-042", "testing")
        return session

    def test_forward_delivery(self):
        session = self.delivered_for_probe(lambda: self.git("commit", "--allow-empty", "-m", "Другой"))
        self.request_run("result", "## Что изменилось\nТекст", session)
        (self.tasks.parent / "message.txt").write_text("Ещё", encoding="utf-8")
        self.git("commit", "-am", "Пересечение")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")
        commit = self.git("rev-parse", "HEAD")
        ready, = [e for e in self.request_run("status")["dispatch"]["events"] if e["kind"] == "ready"]
        self.assertEqual(ready["text"], (
            f"## Что изменилось\nКоммит {commit[:7]} также изменил message.txt. Перепроверьте эти файлы.\n\n"
            "Текст\n\n## Как проверить\nРабочая версия\n\n## Технические подробности\n"
            "Проверено\nКоммит: " + self.git("rev-parse", "HEAD~2")))
        cwd = Path(self.state()["cwd"])
        self.request_run("confirm", "Проверено")
        self.task("TASK-042", "done")
        self.request_run("cleanup")
        self.worker.tick()
        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("show", "HEAD:message.txt"), "Ещё")

    def test_warning_before_plain_report(self):
        session = self.delivered_for_probe()
        self.request_run("result", "Длинная мысль\nпродолжается здесь.", session)
        (self.tasks.parent / "message.txt").write_text("Ещё", encoding="utf-8")
        self.git("commit", "-am", "Пересечение")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        ready, = [e for e in self.request_run("status")["dispatch"]["events"] if e["kind"] == "ready"]
        self.assertEqual(ready["text"], (
            f"Коммит {self.git('rev-parse', 'HEAD')[:7]} также изменил message.txt. Перепроверьте эти файлы.\n\n"
            "Длинная мысль\nпродолжается здесь.\n\nПроверено\nРабочая версия"))

    def test_delivery_warning_ignores_dist(self):
        name = "taskboard/frontend/dist/index.html"
        session = self.delivered_for_probe(files=(name,))
        (self.tasks.parent / name).write_text("Сборка", encoding="utf-8")
        self.git("commit", "-am", "Пересборка")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")
        ready, = [e for e in self.request_run("status")["dispatch"]["events"] if e["kind"] == "ready"]
        self.assertNotIn(name, ready["text"])
        self.assertNotIn(self.git("rev-parse", "HEAD")[:7], ready["text"])

    def test_missing_before_acceptance(self):
        self.delivered_to_lead()
        commit = self.git("rev-parse", "HEAD")
        self.git("checkout", "-B", "dev", "HEAD^")
        for operation in ("confirm", "return"):
            with self.assertRaisesRegex(HTTPException, "git merge " + commit):
                self.request_run(operation, "Проверка", request_id=operation)
        self.assertTrue(Path(self.state()["cwd"]).exists())
        self.git("merge", commit)
        self.request_run("confirm", "Проверено")

    def test_resume_with_question(self):
        session = self.launch()
        target = self.open_reply_target(session, text="Какой цвет?")
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        self.request_run("resume", "Сверь размеры", request_id="resume-q")
        self.worker.tick()
        self.assertIn("Сверь размеры", self.codex.sent[-1][1])
        self.assertEqual(self.state()["question_id"], target["question_id"])
        self.assertIsNone(self.state().get("reply_delivery"))
        entries = api.api_dispatch_overview()["projects"][0]["runs"][0]["dialogue"]
        self.assertEqual([(e["kind"], e["text"]) for e in entries],
                         [("question", "Какой цвет?"), ("message", "Сверь размеры")])

    def test_return_after_forward_delivery(self):
        session = self.delivered_for_probe()
        (self.tasks.parent / "other.txt").write_text("Другая задача", encoding="utf-8")
        self.git("add", "other.txt")
        self.git("commit", "-m", "Другой")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        events = self.request_run("status")["dispatch"]["events"]
        ready, = [e for e in events if e["kind"] == "ready"]
        self.assertNotIn("other.txt", ready["text"])
        self.request_run("return", "Исправить", request_id="back")
        self.worker.tick()
        self.task("TASK-042", "development")
        cwd = Path(self.state()["cwd"])
        (cwd / "message.txt").write_text("Исправлено", encoding="utf-8")
        self.request_run("prepare", source=session)
        self.assertEqual((cwd / "other.txt").read_text("utf-8"), "Другая задача")

    def test_resume_instruction(self):
        session = self.launch()
        for operation in ("resume", "refresh"):
            with self.assertRaises(HTTPException) as error:
                self.request_run(operation, "Уточнение", request_id="busy")
            self.assertIn("dispatch message", str(error.exception.detail))
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        def resume(text):
            return self.request_run("resume", text, request_id="again")["action"]
        action = resume("Проверь ещё")
        self.worker.tick()
        self.assertEqual(resume("Проверь ещё")["id"], action["id"])
        with self.assertRaises(HTTPException):
            resume("Другое")
        self.assertIn("Ведущий", self.codex.sent[-1][1])
        self.assertEqual(sum(p.count("Проверь ещё") for _, p in self.codex.sent), 1)
        self.assertTrue(any(e.get("source") == "lead" and e["text"] == "Проверь ещё"
                            for e in self.state()["dialogue"]))

    def test_refused_resume_instruction(self):
        session = self.launch()
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        self.request_run("resume", "Проверь ещё", request_id="refused")
        self.codex.start_error = "Отказ"
        self.worker.tick()
        events = self.request_run("status")["dispatch"]["events"]
        self.assertTrue(any(e["kind"] == "blocked" and "Текст продолжения не доставлен" in e["text"]
                            for e in events))

    def test_resume_instruction_races_with_manual_start(self):
        session = self.launch()
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        self.task("TASK-042", "development", extra="paused: Ждём\n")
        with self.assertRaisesRegex(HTTPException, "dispatch message"):
            self.request_run("resume", "Дополнение", request_id="later")
        self.task("TASK-042", "development")
        self.request_run("resume", "Дополнение", request_id="later")
        self.codex.turn(session, "manual", "inProgress")
        self.worker.tick()
        action = self.request_run("status")["dispatch"]["lead_action"]
        self.assertEqual(action["state"], "failed")
        self.assertIn("не доставлен", action["detail"])
        self.assertEqual(self.state()["state"], "running")
        self.assertEqual(len(self.codex.sent), 1)

    def test_ready_report_includes_delivery_once_and_saved_commit(self):
        session = self.delivered_for_probe()
        self.request_run("result", "## Что изменилось\nПоследняя доработка", session)
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        text = self.state()["report"]
        self.assertIn("## Как проверить\nРабочая версия", text)
        self.assertEqual(text.count("Рабочая версия"), 1)
        self.assertIn("## Технические подробности\nПроверено", text)
        self.assertIn(self.git("rev-parse", "dev"), text)

    def test_probe_rejects_stale_delivery_and_wrong_address(self):
        session = self.delivered_for_probe()
        self.codex.turn(session, "first", "completed")
        self.codex.threads[session]["id"] = "other"
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.worker.tick()
            self.assertIn("другой сессии", self.state()["detail"])
            self.codex.threads[session]["id"] = session
            self.codex.turn(session, "other", "completed")
            clock.return_value += 5
            self.worker.tick()
            self.assertEqual(self.state()["turn_id"], "first")
            self.assertIn("другому ходу", self.state()["detail"])
            self.codex.threads[session]["turns"].pop()
            commit = self.git("rev-parse", "HEAD")
            self.git("checkout", "-B", "dev", "HEAD^")
            self.git("commit", "--allow-empty", "-m", "Другая версия")
            clock.return_value += 15
            self.worker.tick()
        self.assertIn("git merge " + commit, self.state()["detail"])
        events = self.request_run("status")["dispatch"]["events"]
        self.assertTrue(any(e["kind"] == "blocked" and "git merge " + commit in e["text"] for e in events))
        self.assertNotEqual(self.state()["state"], "ready")
        self.git("merge", commit)
        self.request_run("resume", request_id="restored")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")

    def test_probe_recovers_existing_failed_delivery(self):
        session = self.delivered_for_probe()
        self.codex.turn(session, "first", "completed")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE dispatch_runs SET state='failed', detail='Ход Codex прерван.'")
            self.become_old(db, 9)
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")
        self.assertEqual(len(self.codex.sent), 1)

    def test_probe_recovers_delivered_interruption(self):
        session = self.delivered_for_probe()
        self.codex.turn(session, "first", "interrupted")
        with patch.object(dispatch, "time", return_value=1000) as clock:
            self.worker.tick()
            self.codex.turn(session, "first", "completed")
            clock.return_value += 5
            self.worker.tick()
            self.worker.tick()
        result = self.request_run("status")["dispatch"]
        self.assertEqual(result["state"], "ready")
        self.assertEqual(sum(e["kind"] == "ready" for e in result["events"]), 1)
        self.assertTrue(any("прерван" in e["text"] for e in result["events"]))
        self.assertEqual(len(self.codex.sent), 1)

    def test_ready_needs_completed_turn_checks_and_testing(self):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        self.task("TASK-042", "development")
        self.request_run("checked", "unittest: 7 успешно", session)
        self.worker.tick()
        self.assertEqual(self.state()["state"], "idle")
        self.task("TASK-042", "testing")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")
        self.assertEqual(self.state()["checks"], "unittest: 7 успешно")
        result = self.request_run("status")["dispatch"]
        self.assertEqual([event["kind"] for event in result["events"]], ["ready"])
        self.assertEqual(result["events"][0]["text"], result["checks"])
        dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()
        self.assertEqual(self.request_run("status")["dispatch"]["events"], result["events"])

    def test_ready_report_is_shared_by_card_lead_and_events(self):
        session = self.launch()
        self.task("TASK-042", "development")
        report = "## Что изменилось\nПанель\n\n## Как проверить\n1. Откройте панель — видны проекты."
        self.request_run("result", report, session)
        self.request_run("checked", "Vitest 12", session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        text = self.request_run("status")["dispatch"]["result"]["text"]
        self.assertEqual(text, report + "\n\n## Технические подробности\nVitest 12")
        self.assertEqual(api.api_dispatch_state("TASK-042")["dispatch"]["report"], text)
        events = api.api_dispatch_overview()["projects"][0]["runs"][0]["events"]
        self.assertEqual([e["text"] for e in events if "Откройте панель" in e["text"]], [text])
        self.assertEqual(sum("Vitest 12" in e["text"] for e in events), 1)

    def test_ready_card_shows_saved_result_and_checks_separately(self):
        session = self.launch()
        self.task("TASK-042", "development")
        self.request_run("result", "Общий диалог готов для проверки.", session)
        self.request_run("checked", "Проверки прошли.", session)
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()

        for ready in (self.state(), api.api_dispatch_state("TASK-042")["dispatch"]):
            self.assertEqual(ready["state"], "ready")
            self.assertEqual(ready["result"], "Общий диалог готов для проверки.")
            self.assertEqual(ready["checks"], "Проверки прошли.")

    def test_ready_board_marker_stays_visible_until_leaving_review_column(self):
        session = self.launch()
        board_file = self.tasks / "board.md"
        row = "- TASK-042 · [Проверка](TASK-042-fixture.md)\n"
        board_file.write_text(f"## Backlog\n\n## Testing\n\n{row}", encoding="utf-8")
        self.task("TASK-042", "testing")

        def board_marker():
            return next(task.get("dispatch_ready", False)
                        for column in api.api_board()["columns"] for group in column["groups"]
                        for task in group["tasks"] if task["id"] == "TASK-042")

        # Первая проверка режима чтения обновляет экран отдельно, здесь важна только метка.
        dispatch.store.set_read_only("codex", "confirmed", self.codex.server)
        published = []
        self.worker.on_change = lambda: published.append(board_marker())
        self.assertFalse(board_marker())
        self.request_run("checked", "Проверки прошли", session)
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertTrue(board_marker())
        self.assertEqual(published, [True])
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.assertTrue(board_marker())
        self.enable()
        self.assertTrue(board_marker())
        self.task("TASK-042", "done")
        board_file.write_text(f"## Backlog\n\n## Done\n\n{row}", encoding="utf-8")
        self.assertFalse(board_marker())
        self.assertIsNone(self.state())
        self.assertIsNone(api.api_dispatch_state("TASK-042")["dispatch"])
        self.assertEqual(self.request_run("status")["dispatch"]["state"], "ready")

    def test_lead_delivery_reconciles_lost_confirmation_and_uses_inbox_when_unloaded(self):
        session = self.launch()
        self.codex.threads["sender"] = {"cwd": str(self.tasks.parent), "turns": [], "status": {"type": "idle"}}
        question = self.open_reply_target(session)
        self.codex.lose_response = True
        self.worker.tick()
        self.assertEqual(len(self.codex.notifications), 1)
        lead, payload = self.codex.notifications[0]
        self.assertEqual(lead, "sender")
        self.assertIn(f'"id": {question["question_version"]}', payload)
        self.assertNotIn("Какой цвет?", json.dumps(self.command("inbox", source="other"), ensure_ascii=False))

        self.codex.lose_response = False
        self.codex.turn("sender", "notice-1", "completed")
        restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        restarted.tick()
        self.assertEqual(self.command("inbox")["events"], [])
        self.assertEqual(len(self.codex.notifications), 1)

        self.codex.threads["sender"]["status"] = {"type": "notLoaded"}
        next_question = self.open_reply_target(session, "Какой оттенок?", "q2")
        restarted.tick()
        events = self.command("inbox")["events"]
        self.assertEqual([(item["id"], item["text"]) for item in events],
                         [(next_question["question_version"], "Какой оттенок?")])
        self.command("seen", "TASK-042", "--event-id", str(events[0]["id"]))
        self.assertEqual(self.command("inbox")["events"], [])

    def test_transfer_excludes_old_cards_without_events(self):
        self.enable()
        config.save_project_config(self.tasks, {"pipeline": ["backlog", "todo", "development", "testing",
                                                              "ready_for_release", "done"]})
        with dispatch.store.connection() as db:
            for i, stage in enumerate(["ready_for_release"] * 11 + ["cancelled"] * 4 + ["done"]):
                task = f"TASK-{300+i}"
                self.task(task, stage)
                db.execute("""INSERT INTO dispatch_runs
                    (tasks_dir, task_id, cwd, harness, request, state, source_session_id)
                    VALUES (?, ?, ?, 'codex', '{}', 'ready', ?)""",
                           (str(self.tasks), task, str(self.tasks.parent), f"old-{i % 9}"))
        project = next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")
        self.assertEqual(project["runs"], [])
        self.assertEqual(project["transfer"]["items"], [])
        self.assertEqual(self.command("transfer", source="new")["items"], [])
        draft = self.home / "draft.md"
        draft.write_text("Контекст", encoding="utf-8")
        self.run_script("--handoff-write", str(draft))
        handoff = json.loads(self.run_script("--handoff-read", source="new"))
        self.assertFalse(handoff.get("transfer", {}).get("items"))

    def test_transfer_rechecks_cards_before_confirmation(self):
        self.launch()
        self.task("TASK-041", "testing")
        with dispatch.store.connection() as db:
            db.execute("""INSERT INTO dispatch_runs
                (tasks_dir, task_id, cwd, harness, request, state, source_session_id)
                VALUES (?, 'TASK-041', ?, 'codex', '{}', 'ready', 'sender')""",
                       (str(self.tasks), str(self.tasks.parent)))
        preview = self.command("transfer", source="new")
        keys = [item["key"] for item in preview["items"]]
        self.assertEqual(len(keys), 2)
        self.task("TASK-042", "done")
        with self.assertRaises(HTTPException):
            self.command("transfer", "--items", ",".join(keys), "--confirm", preview["token"], source="new")
        self.assertEqual(self.state()["source_session_id"], "sender")
        remaining = self.command("transfer", source="new")
        self.assertEqual(remaining["history"], [])
        self.assertEqual([item["task"] for item in remaining["items"]], ["TASK-041"])

    def test_transfer_handoff(self):
        session = self.launch()
        question = self.open_reply_target(session)
        draft = self.home / "draft.md"
        draft.write_text("Контекст", encoding="utf-8")
        self.run_script("--handoff-write", str(draft))
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        disabled = json.loads(self.run_script("--handoff-read", source="new"))
        self.assertNotIn("transfer", disabled)
        self.assertIn("Контекст", disabled["body"])
        self.enable()
        preview = json.loads(self.run_script("--handoff-read", source="new"))["transfer"]
        self.assertEqual(preview["items"][0]["task"], "TASK-042")
        project = next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")
        self.assertEqual(project["transfer"]["titles"]["TASK-042"], "Проверка")
        self.assertEqual(self.state()["source_session_id"], "sender")
        args = ("transfer", "--items", preview["items"][0]["key"], "--confirm", preview["token"])
        self.command(*args, source="new")
        with self.assertRaises(HTTPException):
            self.command(*args, source="new")
        self.assertEqual(self.state()["session_id"], session)
        self.assertFalse(self.command("inbox")["events"])
        self.assertEqual(self.command("inbox", source="new")["events"][0]["question_id"], question["question_id"])
        question["executor_session_id"] = question.pop("session_id")
        with self.assertRaises(HTTPException):
            self.request_run("reply", "Да", request_id="old", **question)
        self.request_run("reply", "Да", source="new", request_id="new", **question)
        self.assertEqual(self.command("transfer", source="new")["history"][0]["previous"], ["sender"])
        project = next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")
        self.assertNotIn("history", project["transfer"])
        [event] = [row for row in project["runs"][0]["events"] if row["kind"] == "lead_transferred"]
        self.assertEqual(event["text"], "Ведущий сменился: sender → new.")
        self.assertEqual(event["source"], "Диспетчер")

    def test_overview_places_old_transfers_in_order_only_in_the_member_run(self):
        self.enable()
        old_choice = "Если вернёте на доработку, её сделает новый исполнитель Claude Code."
        with dispatch.store.connection() as db:
            for i, task in enumerate(("TASK-041", "TASK-042"), start=1):
                self.task(task, "development")
                db.execute("""INSERT INTO dispatch_runs
                    (id, tasks_dir, task_id, cwd, harness, request, state, source_session_id)
                    VALUES (?, ?, ?, ?, 'codex', '{}', 'running', 'last')""",
                           (i, str(self.tasks), task, str(self.tasks.parent / task)))
            db.execute("UPDATE dispatch_runs SET state = 'closed' WHERE id = 1")
            db.execute("""INSERT INTO dispatch_runs
                (id, tasks_dir, task_id, cwd, harness, request, state, source_session_id, previous_run)
                VALUES (3, ?, 'TASK-041', ?, 'claude', '{}', 'running', 'last', 1)""",
                       (str(self.tasks), str(self.tasks.parent / "TASK-041")))
            for source, target, when in (
                ("first", "middle", "2026-12-17T17:00:01.000Z"),
                ("middle", "last", "2026-12-19T17:00:02.000Z"),
            ):
                member = {"id": 1, "task": "TASK-041"}
                if source == "first":
                    member["executor"] = {
                        "situation": "delivered", "new": True, "harness": "claude",
                        "text": old_choice,
                    }
                    db.execute("""INSERT INTO dispatch_events (run_id, kind, occurred_at, text, request_id)
                                  VALUES (1, 'executor_replaced', '2026-12-17T17:00:01.000234+00:00', ?, 'old')""",
                               (old_choice,))
                else:
                    member["executor"] = {"situation": "standing", "new": True, "harness": "claude"}
                db.execute("""INSERT INTO dispatch_transfers (tasks_dir, target, created, items)
                              VALUES (?, ?, ?, ?)""",
                           (str(self.tasks), target, when, json.dumps([
                               {"key": "q13", "queue": 13, "source": source, "runs": [member]},
                           ])))
            db.execute("""INSERT INTO dispatch_events (run_id, kind, occurred_at, text, request_id)
                          VALUES (1, 'executor_replaced', '2026-12-18T10:00:00+00:00', ?, 'standalone')""",
                       (old_choice,))
            immediate = "Исполнитель сменился: Codex → Claude Code. Рабочая папка прежняя."
            db.execute("""INSERT INTO dispatch_events (run_id, kind, occurred_at, text, request_id)
                          VALUES (3, 'executor_replaced', '2026-12-19T17:00:01.995000+00:00', ?, 'old-2')""",
                       (immediate,))
        project = next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")
        by_task = {run["task_id"]: run["events"] for run in project["runs"]}
        self.assertEqual([event["text"] for event in by_task["TASK-041"]], [
            "Ведущий сменился: first → middle.",
            old_choice,
            "Ведущий сменился: middle → last.",
        ])
        self.assertEqual(by_task["TASK-041"][0]["executor_change"],
                         "Для доработки выбран новый исполнитель Claude Code.")
        self.assertEqual(by_task["TASK-041"][1]["kind"], "executor_replaced")
        self.assertEqual(by_task["TASK-041"][-1]["executor_change"], immediate)
        self.assertEqual(by_task["TASK-042"], [])

    def test_transfer_target_errors(self):
        self.enable()
        request = Request({**self.request.scope, "headers": [(b"x-taskmark-dispatch", b"board")]})
        body = api.TransferIn(tasks_dir=str(self.tasks), session_id="bad id")
        with self.assertRaises(HTTPException) as error:
            api.api_dispatch_transfer(body, request)
        self.assertEqual(error.exception.detail["code"], "transfer_target")
        body.session_id = "another"
        with patch.object(dispatch_codex.Codex, "read", return_value={"cwd": str(self.second.parent)}):
            with self.assertRaises(HTTPException) as error:
                api.api_dispatch_transfer(body, request)
        self.assertEqual(error.exception.detail["code"], "transfer_target")
        with patch.object(dispatch_codex.Codex, "read", side_effect=dispatch_codex.Unavailable()):
            with self.assertRaises(HTTPException) as error:
                api.api_dispatch_transfer(body, request)
        self.assertIsInstance(error.exception.detail, str)

    def test_transfer_board_and_return(self):
        session = self.launch()
        original = self.state()
        self.task("TASK-042", "development")
        self.command("checked", "TASK-042", "Проверено", source=session)
        self.codex.turn(session, "first", "completed")
        self.task("TASK-042", "testing")
        self.worker.tick()
        request = Request({**self.request.scope, "headers": [(b"x-taskmark-dispatch", b"board")]})
        body = api.TransferIn(tasks_dir=str(self.tasks), session_id="new")
        with patch.object(dispatch_codex.Codex, "read", return_value={"cwd": str(self.tasks.parent)}):
            preview = api.api_dispatch_transfer(body, request)
            body.items = [preview["items"][0]["key"]]
            body.confirm = preview["token"]
            api.api_dispatch_transfer(body, request)
        with self.assertRaises(HTTPException):
            self.command("return", "TASK-042", "Ещё", "--request-id", "old")
        with self.assertRaisesRegex(HTTPException, "действующий ведущий.*new"):
            self.request_run("confirm", "Принял")
        self.command("return", "TASK-042", "Ещё", "--request-id", "new", source="new")
        self.worker.tick()
        state = self.state()
        for key in ("run_id", "session_id", "cwd"):
            self.assertEqual(state[key], original[key])
        self.assertEqual(state["state"], "running")

    def test_transfer_fixed_composition(self):
        ids = [f"TASK-{i:03}" for i in range(41, 56)]
        for task_id in ids[2:]:
            self.task(task_id, extra="blocked_by: TASK-042\n" if task_id == "TASK-043" else "")
        self.queue_board(*ids)
        plan = self.start_queue(allowed_task_ids=ids)
        self.tick_queue()

        def project():
            return next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")

        # Поручение уже выдано, а карточка ещё лежит в To Do
        queue = project()["queue"]
        self.assertEqual([task["id"] for task in queue["tasks"]], ids[1:])
        self.assertEqual((queue["total"], queue["available"], queue["stalled"]), (14, 13, 1))
        session, _ = self.queue_handoff(ids[0], "first.txt")
        self.codex.turn(session, "first", "completed")
        self.tick_queue()

        def composition():
            return project()["queue"]["composition"]

        self.assertEqual(composition()["counts"]["accepted"], 0)
        self.request_run("confirm", "Проверил", task_id=ids[0])
        view = composition()
        self.assertEqual(view["counts"], {"accepted": 1, "open": 1, "waiting": 13})
        self.assertEqual(view["started"], 2)
        self.assertEqual({row["id"] for row in view["members"]}, set(ids))
        self.assertIn("TASK-042", next(row for row in view["members"] if row["id"] == "TASK-043")["detail"])
        self.assertEqual(self.command("transfer", source="new")["items"][0]["runs"][0]["task"], "TASK-042")
        self.queue_command("finish", queue_id=plan["id"], request_id="finish")
        [finished] = project()["finished"]
        self.assertEqual({row["id"]: row["state"] for row in finished["composition"]["members"]},
                         {ids[0]: "accepted", ids[1]: "open"})
        self.assertNotIn(ids[1], [task["id"] for task in project()["queue"]["tasks"]])

    def test_transfer_live_composition(self):
        self.queue_board("TASK-041")
        self.start_queue(all_tasks=True, max_tasks=4)
        self.tick_queue()
        project = next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")
        view = project["queue"]["composition"]
        self.assertTrue(view["all_tasks"])
        self.assertEqual((view["started"], view["max_tasks"]), (1, 4))
        self.assertNotIn("total", view)

    def test_transfer_queue(self):
        self.enable()
        self.queue_board("TASK-042")
        self.command("queue", "start", "Взять", "--mode", "once", "--all", "--request-id", "one")
        preview = self.command("transfer", source="new")
        key = preview["items"][0]["key"]
        self.command("transfer", "--items", key, "--confirm", preview["token"], source="new")
        self.assertIsNone(self.command("queue", "status")["queue"])
        self.assertEqual(self.command("queue", "status", source="new")["queue"]["state"], "active")
        project = next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")
        [event] = project["queue"]["lead_transfers"]
        self.assertEqual(event["text"], "Ведущий сменился: sender → new.")
        self.tick_queue()
        self.assertEqual(self.state()["source_session_id"], "new")
        project = next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")
        self.assertNotIn("lead_transferred", [event["kind"] for event in project["runs"][0]["events"]])

    def test_transfer_active_queue_rechecks_members_and_accepts_work(self):
        self.queue_board("TASK-042")
        self.start_queue(all_tasks=True)
        before = self.command("transfer", source="new")
        key = before["items"][0]["key"]
        self.tick_queue()
        with self.assertRaises(HTTPException):
            self.command("transfer", "--items", key, "--confirm", before["token"], source="new")
        active = self.command("transfer", source="new")
        self.assertEqual(active["items"][0]["runs"][0]["task"], "TASK-042")
        self.command("transfer", "--items", key, "--confirm", active["token"], source="new")
        session, _ = self.queue_handoff("TASK-042", "work.txt")
        self.codex.turn(session, "first", "completed")
        self.tick_queue()
        self.assertFalse(self.command("inbox")["events"])
        self.assertIn("ready", [e["kind"] for e in self.command("inbox", source="new")["events"]])
        self.request_run("confirm", "Проверил", source="new")
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "confirmed")

    def test_transfer_disabled(self):
        with self.assertRaises(HTTPException) as error:
            self.command("transfer")
        self.assertEqual(error.exception.status_code, 403)

    def test_lead_handoff_and_board_reply_stay_with_the_original_chat(self):
        session = self.launch()
        with self.assertRaisesRegex(HTTPException, "уже выполняется TASK-042"):
            self.request_run(source="another", task_id="TASK-041")
        question = self.open_reply_target(session)
        accepted = self.send_reply(question)
        self.assertEqual(accepted["source"], "board")
        inbox = self.command("inbox")["events"]
        reply = next(event for event in inbox if event["kind"] == "reply")
        self.assertEqual((reply["source"], reply["text"], reply["question_version"]),
                         ("board", accepted["text"], question["question_version"]))
        for event in inbox:
            self.command("seen", "TASK-042", "--event-id", str(event["id"]))
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.worker.tick()
        append_note(self.task("TASK-042", "development"), accepted["text"], "Codex")
        self.request_run("resolve", accepted["text"], session, question_id=question["question_id"],
                         question_version=question["question_version"])
        self.command("result", "TASK-042", "Обновлён парсер", source=session)
        self.command("checked", "TASK-042", "Проверки прошли\nЗапустите рабочую версию", source=session)
        self.codex.turn(session, "turn-2", "completed")
        self.task("TASK-042", "testing")
        self.worker.tick()
        ready, = self.command("inbox")["events"]
        self.assertEqual(ready["kind"], "ready")
        self.assertIn("Обновлён парсер", ready["text"])
        self.assertIn("Запустите рабочую версию", ready["text"])
        self.assertTrue(ready["card"].endswith("TASK-042-fixture.md"))
        with self.assertRaisesRegex(HTTPException, "отсутствует во входящих"):
            self.request_run("seen", source="another", event_id=ready["id"])
        self.request_run(source="another", task_id="TASK-041")
        self.worker.tick()
        another_session = self.request_run("status", source="another", task_id="TASK-041")["dispatch"]["session_id"]
        self.command("blocked", "TASK-041", "Не хватает вводных данных", "--request-id", "blocked-1",
                     source=another_session)
        second, = self.command("inbox", source="another")["events"]
        self.assertEqual((second["task_id"], second["kind"]), ("TASK-041", "blocked"))
        self.assertEqual(self.command("inbox")["events"], [ready])

    def test_codex_lead_learns_about_passed_full_run(self):
        self.codex.threads["sender"] = {"cwd": str(self.tasks.parent), "turns": [], "status": {"type": "idle"}}
        self.launch()

        def passed(tip):
            with dispatch.store.connection() as db:
                run = db.execute("SELECT MAX(id) FROM dispatch_runs").fetchone()[0]
                event = dispatch.store._event(db, run, "full_run_passed", f"Полный прогон прошёл ({tip}).", request_id=tip)
                db.execute("INSERT INTO dispatch_lead_delivery (event_id) VALUES (?)", (event,))
            self.worker.tick()

        passed("загружен")
        [(session, payload)] = self.codex.notifications
        payload = json.loads(payload)
        self.assertEqual((session, payload["kind"]), ("sender", "full_run_passed"))
        self.assertIn("не заменяет приёмку", payload["instruction"])
        self.codex.turn("sender", "notice-1", "completed")
        self.worker.tick()
        self.codex.threads["sender"]["status"] = {"type": "notLoaded"}
        passed("выгружен")
        self.assertEqual(len(self.codex.notifications), 1, "закрытый чат сам хода не начинает")
        [event] = self.command("inbox")["events"]
        self.assertIn("выгружен", event["text"])

    def test_markdown_question_survives_file_event_and_dialogue(self):
        session = self.launch()
        text = ('**Согласуете обновлённые сценарии TASK-422?**\n\n'
                'Пункты 1–4 без изменений.\n\n'
                '5. **Проход без активных поручений**\n'
                '   - Убираем раздел «Другие передачи».\n'
                '   - Новые поручения добавляются в ту же группу без дублей.\n\n'
                'Проверим через API и компонентные тесты.')
        source = self.home / "question.md"
        source.write_bytes(text.replace("\n", "\r\n").encode("utf-8-sig"))
        command = ("dispatch", "question", "TASK-042", "--text-file", str(source),
                   "--request-id", "markdown-question")
        self.assertEqual(self.run_script(*command, source=session), text + "\n")
        self.assertEqual(self.run_script(*command, source=session), "")

        [event] = self.command("inbox")["events"]
        self.assertEqual((event["kind"], event["text"]), ("question", text))
        for read in (lambda: api.api_task("TASK-042")["dispatch"],
                     lambda: api.api_dispatch_overview()["projects"][0]["runs"][0]):
            for _ in range(2):
                [entry] = read()["dialogue"]
                self.assertEqual((entry["kind"], entry["text"]), ("question", text))

        updated_text = '5. **Новый вариант**\n   - Оставляем раздел.'
        self.assertEqual(self.run_script("dispatch", "question", "TASK-042", updated_text,
                                         "--request-id", "clarification", source=session), updated_text + "\n")
        self.assertEqual(self.run_script(*command, source=session), "")
        updated = self.state()
        self.assertEqual(updated["question"], updated_text)
        self.assertEqual(updated["question_id"], event["question_id"])
        self.assertNotEqual(updated["question_version"], event["id"])
        target = {key: updated[key] for key in ("run_id", "session_id", "question_id", "question_version")}
        with self.assertRaisesRegex(HTTPException, "вопрос уже изменился"):
            self.send_reply({**target, "question_version": event["id"]})
        self.send_reply(target)

    def test_interruption_after_saving_question_leaves_one_answerable_question(self):
        session = self.launch()
        target = self.open_reply_target(session, text="Используем синий цвет?")
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        for read in (lambda: api.api_task("TASK-042")["dispatch"],
                     lambda: api.api_dispatch_overview()["projects"][0]["runs"][0]):
            [entry] = read()["dialogue"]
            self.assertEqual((entry["kind"], entry["text"]), ("question", "Используем синий цвет?"))

        self.send_reply(target)
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2)
        self.assertEqual(self.codex.sent[-1][0], session)
        self.assertEqual(self.state()["reply_delivery"], "delivered")

    def test_lead_status_reads_saved_summary_and_queues_a_fresh_one_once(self):
        session = self.launch()
        first = self.command("refresh", "TASK-042", "--request-id", "refresh-1")["action"]
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 1)
        repeat = self.command("refresh", "TASK-042", "--request-id", "refresh-2")["action"]
        self.assertEqual(first["id"], repeat["id"])
        self.assertEqual(self.command("status", "TASK-042")["dispatch"]["lead_action"]["state"], "queued")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2)
        text = '**Парсер готов.**\n\nПроверяю доставку.\n\n- Вопрос\n- Ответ'
        source = self.home / "summary.md"
        source.write_text(text, encoding="utf-8")
        self.command("summary", "TASK-042", "--text-file", str(source),
                     "--request-id", first["id"], source=session)
        self.assertEqual(self.command("status", "TASK-042")["dispatch"]["summary"]["text"], text)
        self.assertEqual(len(self.codex.sent), 2)
        [event] = self.command("inbox")["events"]
        self.assertEqual((event["kind"], event["text"]), ("summary", text))
        for run in (api.api_task("TASK-042")["dispatch"], api.api_dispatch_overview()["projects"][0]["runs"][0]):
            [entry] = run["dialogue"]
            self.assertEqual((entry["kind"], entry["text"]), ("agent", text))

    def finish_turn(self, session, status="development"):
        self.task("TASK-042", status)
        self.codex.turn(session, self.state()["turn_id"], "completed")
        self.worker.tick()
        self.worker.tick()

    def lead_events(self, *kinds):
        return [(e["kind"], e["text"]) for e in self.command("inbox")["events"] if e["kind"] in kinds]

    def break_environment(self, cwd):
        """Правила изменились и в задаче, и в проекте: новый ход начинать нельзя."""
        self.edit_rules(cwd, new="Правка задачи")
        self.edit_rules(self.tasks.parent, new="Правка проекта")

    def check_handover_closes_summary_request(self, result):
        session, cwd = self.launch_with_rules()
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        self.task("TASK-042", "development")
        self.command("refresh", "TASK-042", "--request-id", "refresh-66")
        self.worker.tick()
        self.deliver(session)
        self.edit_rules(self.tasks.parent)
        if result:
            self.command("result", "TASK-042", result, source=session)
        self.finish_turn(session, "testing")
        run = self.command("status", "TASK-042")["dispatch"]
        self.assertEqual((run["state"], run["lead_action"]["state"]), ("ready", "completed"))
        [(kind, text)] = self.lead_events("ready", "summary", "blocked")
        self.assertEqual(kind, "ready")
        self.assertIn(result or "Проверено", text)
        self.assertEqual(len(self.codex.sent), 1)

    def test_handover_with_result_closes_waiting_summary_request(self):
        self.check_handover_closes_summary_request("Парсер готов")

    def test_handover_without_result_closes_waiting_summary_request(self):
        self.check_handover_closes_summary_request("")

    def test_result_without_handover_answers_waiting_summary_request(self):
        session, cwd = self.launch_with_rules()
        self.command("refresh", "TASK-042", "--request-id", "refresh-1")
        self.command("result", "TASK-042", "Черновик", source=session)
        self.command("result", "TASK-042", "Парсер готов", source=session)
        self.break_environment(cwd)
        self.finish_turn(session)
        run = self.command("status", "TASK-042")["dispatch"]
        self.assertEqual(run["lead_action"]["state"], "completed")
        self.assertEqual(run["summary"]["text"], "Парсер готов")
        self.assertEqual(self.lead_events("ready", "summary", "blocked"), [("summary", "Парсер готов")])
        self.assertEqual(len(self.codex.sent), 1)

    def test_result_given_in_summary_turn_answers_the_request(self):
        session = self.launch()
        self.command("refresh", "TASK-042", "--request-id", "refresh-1")
        self.finish_turn(session)
        self.assertEqual(len(self.codex.sent), 2)
        # Проверки записаны, но задача ещё в работе: отчёта о сдаче не будет.
        self.command("checked", "TASK-042", "Проверено", source=session)
        self.command("result", "TASK-042", "Парсер готов", source=session)
        self.finish_turn(session)
        self.assertEqual(self.command("status", "TASK-042")["dispatch"]["lead_action"]["state"], "completed")
        self.assertEqual(self.lead_events("ready", "summary", "blocked"), [("summary", "Парсер готов")])
        self.assertEqual(len(self.codex.sent), 2)

    def test_earlier_result_does_not_answer_summary_request(self):
        session, cwd = self.launch_with_rules()
        (cwd / "message.txt").write_text("правка задачи\n", encoding="utf-8")
        self.command("result", "TASK-042", "Первый итог", source=session)
        # Итог этого же хода передан до запроса.
        first = self.command("refresh", "TASK-042", "--request-id", "refresh-1")["action"]
        self.finish_turn(session)
        self.assertEqual(len(self.codex.sent), 2)
        self.command("summary", "TASK-042", "Свежая сводка", "--request-id", first["id"], source=session)
        # Итог сдачи передан до возврата.
        self.command("result", "TASK-042", "Итог сдачи", source=session)
        self.hand_over(session)
        self.command("return", "TASK-042", "Исправить", "--request-id", "return-1")
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 3)
        second = self.command("refresh", "TASK-042", "--request-id", "refresh-2")["action"]
        self.finish_turn(session)
        self.assertEqual(len(self.codex.sent), 4)
        self.assertIn(second["id"], self.codex.sent[-1][1])
        self.assertEqual(self.lead_events("summary"), [("summary", "Свежая сводка")])

    def test_result_of_another_run_does_not_answer_summary_request(self):
        session = self.launch()
        first = self.command("refresh", "TASK-042", "--request-id", "refresh-1")["action"]
        other = dispatch.store.enqueue(self.second, "TASK-042", "sender", "", "", "", {"cwd": str(self.second.parent)})
        dispatch.store.update(other["id"], state="running", turn_id="other", session_id="other")
        with patch.object(self, "tasks", self.second):
            self.task("TASK-042", "development")
            self.command("result", "TASK-042", "Чужой итог", source="other")
        self.finish_turn(session)
        self.assertEqual([to for to, _ in self.codex.sent].count(session), 2)
        self.assertIn(first["id"], self.codex.sent[-1][1])
        self.assertEqual(self.lead_events("summary"), [])

    def test_summary_request_without_result_reports_environment(self):
        session, cwd = self.launch_with_rules()
        self.command("refresh", "TASK-042", "--request-id", "refresh-1")
        self.break_environment(cwd)
        self.finish_turn(session)
        self.assertEqual(self.command("status", "TASK-042")["dispatch"]["lead_action"]["state"], "failed")
        [(_, text)] = self.lead_events("blocked", "summary")
        self.assertIn("Не удалось проверить окружение", text)
        self.assertEqual(len(self.codex.sent), 1)

    def unloaded_delivery(self, kind):
        session = self.launch()
        self.codex.turn(session, "first", "completed")
        self.codex.turn(session, "second", "completed")
        if kind == "return":
            self.command("checked", "TASK-042", "Проверено", source=session)
            self.task("TASK-042", "testing")
            self.worker.tick()
            self.assertEqual(self.state()["state"], "ready")
            self.command("return", "TASK-042", "Замечание", "--request-id", "return-unloaded")
            self.assertEqual(self.state()["state"], "returning")
        else:
            target = self.open_reply_target(session)
            self.send_reply(target)
        self.codex.threads[session]["status"] = {"type": "notLoaded"}
        return self.state()

    def check_unloaded_delivery(self, kind):
        original = self.unloaded_delivery(kind)
        session = original["session_id"]
        counts = []
        with patch.object(self.codex, "resume_thread", wraps=self.codex.resume_thread) as resume:
            for _ in range(3):
                self.worker.tick()
                counts.append(len(self.codex.sent) - 1)
                # Между опросами Codex может снова выгрузить простаивающую сессию.
                thread = self.codex.threads[session]
                if thread["status"]["type"] == "idle":
                    thread["status"] = {"type": "notLoaded"}
            self.assertEqual(counts, [1, 1, 1])
            resume.assert_called_once_with(session)
        after = self.request_run("status")["dispatch"]
        for key in ("run_id", "session_id", "cwd"):
            self.assertEqual(after[key], original[key])
        self.assertEqual((after["state"], after["turn_id"]), ("running", "turn-3"))
        self.assertEqual(len(self.codex.sent), 2)
        self.assertEqual(self.codex.sent[-1][0], session)
        self.assertIn("Замечание" if kind == "return" else "Берём синий", self.codex.sent[-1][1])
        if kind == "reply":
            self.assertEqual(after["replies"][0]["state"], "delivered")

    def test_unloaded_return_progresses_once(self):
        self.check_unloaded_delivery("return")

    def test_unloaded_reply_progresses_once(self):
        self.check_unloaded_delivery("reply")

    def check_unloaded_lost_confirmation(self, kind):
        original = self.unloaded_delivery(kind)
        self.codex.lose_response = True
        self.worker.tick()
        self.assertEqual(len(self.codex.sent), 2)
        self.codex.lose_response = False
        self.worker.tick()
        self.worker.tick()
        info = self.request_run("status")["dispatch"]
        self.assertEqual(info["session_id"], original["session_id"])
        self.assertEqual((info["state"], info["turn_id"]), ("running", "turn-3"))
        if kind == "return":
            self.assertEqual(info["lead_action"]["state"], "started")
        else:
            self.assertEqual(info["replies"][0]["state"], "delivered")
        self.assertEqual(len(self.codex.sent), 2)

    def test_unloaded_return_lost_confirmation(self):
        self.check_unloaded_lost_confirmation("return")

    def test_unloaded_reply_lost_confirmation(self):
        self.check_unloaded_lost_confirmation("reply")

    def test_unloaded_return_stops_on_changed_turn(self):
        self.unloaded_delivery("return")

        def changed(session):
            self.codex.turn(session, "other", "completed")

        with patch.object(self.codex, "resume_thread", side_effect=changed):
            self.worker.tick()
            self.worker.tick()
        action = self.request_run("status")["dispatch"]["lead_action"]
        self.assertEqual(action["state"], "failed")
        self.assertIn("изменился", action["detail"])
        self.assertEqual(len(self.codex.sent), 1)

    def test_unloaded_return_reports_still_unloaded(self):
        self.unloaded_delivery("return")
        with patch.object(self.codex, "resume_thread") as resume:
            for _ in range(3):
                self.worker.tick()
            self.assertEqual(resume.call_count, 1)
        info = self.request_run("status")["dispatch"]
        self.assertEqual(info["lead_action"]["state"], "failed")
        self.assertIn("notLoaded", info["lead_action"]["detail"])
        self.assertEqual(len(self.codex.sent), 1)
        (self.tasks / "board.md").write_text(
            "## Backlog\n\n## Testing\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n", encoding="utf-8")
        task = next(task for column in api.api_board()["columns"] for group in column["groups"]
                    for task in group["tasks"] if task["id"] == "TASK-042")
        self.assertEqual(task["dispatch_marker"]["display_state"], "return_failed")
        self.assertEqual(api.api_dispatch_state("TASK-042")["dispatch"]["display_state"], "return_failed")

    def test_unloaded_reply_reports_resume_refusal(self):
        self.unloaded_delivery("reply")
        with patch.object(self.codex, "resume_thread", side_effect=dispatch_codex.Rejected("занято")) as resume:
            for _ in range(3):
                self.worker.tick()
            self.assertEqual(resume.call_count, 1)
        info = self.request_run("status")["dispatch"]
        self.assertEqual(info["replies"][0]["state"], "failed")
        self.assertTrue(any(e["kind"] == "blocked" and "занято" in e["text"] for e in info["events"]))
        self.assertEqual(len(self.codex.sent), 1)

        card = self.state()
        self.assertEqual(card.get("reply_delivery"), "failed")
        self.assertFalse(card["can_reply"])
        self.assertEqual(card["session_id"], info["session_id"])
        self.assertIn("занято", card["reply_detail"])
        panel = api.api_dispatch_overview()["projects"][0]["runs"][0]
        self.assertEqual(panel["display_state"], "reply_failed")
        target = {key: info[key] for key in ("run_id", "session_id", "question_id", "question_version")}
        self.assertEqual(self.send_reply(target, request_id="repeat")["state"], "failed")
        # Ответ обычной репликой в исходном открытом чате остаётся доступен.
        session = info["session_id"]
        self.codex.start_turn(session, "Берём синий")
        self.worker.tick()
        append_note(self.task("TASK-042"), "Согласован синий", "человек")
        self.request_run("resolve", "Согласован синий", session, question_id=info["question_id"],
                         question_version=info["question_version"])
        self.assertIsNone(self.state().get("reply_delivery"))
        self.assertIsNone(self.state()["question"])
        self.assertEqual(self.request_run("status")["dispatch"]["replies"][0]["state"], "failed")

    def test_lead_resumes_interrupted_turn_and_returns_review_in_the_same_workspace(self):
        self.resume_and_return(self.launch())

    def test_started_run_is_returned_and_delivered_when_disabled(self):
        session = self.launch()
        self.disable()
        self.resume_and_return(session)

    def resume_and_return(self, session):
        original = self.command("status", "TASK-042")["dispatch"]
        self.codex.turn(session, "first", "interrupted")
        self.worker.tick()
        resume = self.command("resume", "TASK-042", "--request-id", "resume-1")["action"]
        self.worker.tick()
        self.assertEqual(self.command("resume", "TASK-042", "--request-id", "resume-1")["action"]["id"],
                         resume["id"])
        self.assertEqual(self.codex.sent[-1][0], session)
        self.assertEqual(len(self.codex.threads), 1)

        self.task("TASK-042", "development")
        self.command("checked", "TASK-042", "Проверки прошли", source=session)
        self.codex.turn(session, "turn-2", "completed")
        self.task("TASK-042", "testing")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "ready")
        self.command("return", "TASK-042", "Проверь повторную сдачу", "--request-id", "return-1")
        self.worker.tick()
        state = self.command("status", "TASK-042")["dispatch"]
        self.assertEqual((state["run_id"], state["session_id"], state["cwd"]),
                         (original["run_id"], session, original["cwd"]))
        self.assertEqual(state["state"], "running")
        self.assertIn("Проверь повторную сдачу", self.codex.sent[-1][1])
        self.task("TASK-042", "development")
        self.command("result", "TASK-042", "Замечания исправлены", source=session)
        self.command("checked", "TASK-042", "Повторные проверки прошли", source=session)
        self.codex.turn(session, "turn-3", "completed")
        self.task("TASK-042", "testing")
        self.worker.tick()
        results = [event for event in self.command("inbox")["events"] if event["kind"] == "ready"]
        self.assertEqual(len(results), 2)
        self.assertIn("Замечания исправлены", results[-1]["text"])
        self.assertNotEqual(results[0]["id"], results[1]["id"])

    def test_lead_resumes_failed_turn_once_even_when_confirmation_is_lost(self):
        session = self.launch()
        self.task("TASK-042", "development")
        original = self.command("status", "TASK-042")["dispatch"]
        self.codex.turn(session, "first", "failed")
        self.worker.tick()
        self.assertEqual(self.command("status", "TASK-042")["dispatch"]["state"], "failed")
        action = ("resume", "TASK-042", "Продолжай после сбоя", "--request-id", "after-limit")
        accepted = self.command(*action)["action"]
        self.codex.lose_response = True
        self.worker.tick()
        self.assertEqual(self.command(*action)["action"]["state"], "verifying")
        restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        restarted.tick()
        repeat = self.command(*action)
        self.assertEqual((repeat["action"]["id"], repeat["action"]["turn_id"]), (accepted["id"], "turn-2"))
        for key in ("run_id", "source_session_id", "session_id", "cwd"):
            self.assertEqual(repeat["dispatch"][key], original[key])
        self.assertEqual(len(self.codex.threads), 1)
        self.assertEqual(len(self.codex.sent), 2)

    def test_pause_frees_checkout_after_turn_and_preserves_session_for_existing_database(self):
        session = self.launch()
        workspace = self.request_run("status")["workspace"]
        cwd = Path(workspace["cwd"])
        self.request_run("question", "Продолжить сейчас?", session)
        # Индекс версии 1 ещё считает закрытое на паузе поручение активным.
        with closing(sqlite3.connect(self.path)) as db, db:
            self.remove_history_migration(db)
            db.execute("DROP INDEX dispatch_one_per_cwd")
            db.execute("""
                CREATE UNIQUE INDEX dispatch_one_per_cwd ON dispatch_runs(cwd)
                WHERE state NOT IN ('ready', 'failed')
            """)
            for column in ("kind", "resolution", "prior_turn_id", "recovery_event", "manual_stop_turn"):
                db.execute(f"ALTER TABLE dispatch_runs DROP COLUMN {column}")
            db.execute("DROP INDEX dispatch_runs_queue")
            db.execute("ALTER TABLE dispatch_runs DROP COLUMN queue_id")
            self.become_old(db, 1)

        self.task("TASK-042", "development", extra="paused: Ждём решение\n")
        self.worker.tick()
        with self.assertRaisesRegex(HTTPException, "выполняется TASK-042"):
            self.request_run(task_id="TASK-041")

        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        run = self.request_run("status")["dispatch"]
        self.assertEqual(run["state"], "suspended")
        self.assertEqual(run["detail"], "Ждём решение")
        self.assertEqual(run["session_id"], session)
        self.assertEqual(run["question"], "Продолжить сейчас?")
        self.assertEqual([event["kind"] for event in run["events"]], ["question", "paused"])
        self.assertTrue(cwd.is_dir())
        self.assertIn(workspace["branch"], self.git("branch", "--list", workspace["branch"]))
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.assertEqual(self.request_run(task_id="TASK-041")["route"], "local")
        self.enable()
        self.assertEqual(self.request_run(task_id="TASK-041")["route"], "dispatcher")
        self.task("TASK-042", "development")
        self.worker.tick()
        self.assertIn("TASK-041", self.state()["detail"])
        self.assertEqual([target for target, _ in self.codex.sent].count(session), 1)

    def test_terminal_status_frees_checkout_only_after_worker_stops(self):
        config.save_project_config(self.tasks, {"pipeline": ["backlog", "todo", "development", "testing",
                                                             "done", "cancelled"]})
        for terminal in ("done", "cancelled"):
            with self.subTest(terminal=terminal):
                self.task("TASK-042")
                session = self.launch()
                self.task("TASK-042", terminal)
                self.worker.tick()
                with self.assertRaisesRegex(HTTPException, "выполняется TASK-042"):
                    self.request_run(task_id="TASK-041", local=True)

                self.codex.turn(session, "first", "completed")
                with patch.object(self.codex, "read", side_effect=dispatch_codex.Unavailable):
                    self.worker.tick()
                with self.assertRaisesRegex(HTTPException, "выполняется TASK-042"):
                    self.request_run(task_id="TASK-041", local=True)

                retry_at = self.request_run("status")["dispatch"]["next_probe"]
                with patch.object(dispatch, "time", return_value=retry_at):
                    self.worker.tick()
                run = self.request_run("status")["dispatch"]
                self.assertEqual(run["state"], "closed")
                self.assertEqual(run["session_id"], session)
                self.assertEqual([event["kind"] for event in run["events"]], ["closed"])
                next_run = self.request_run(task_id="TASK-041")["dispatch"]
                dispatch.store.fail(next_run["run_id"], "Конец тестового запуска")

    def cancel_fixture(self):
        config.save_project_config(self.tasks, {"pipeline": ["backlog", "todo", "development", "testing",
                                                             "done", "cancelled"]})
        if self.task_status("TASK-042") != "development":
            self.task("TASK-042", "development")
        (self.tasks / "board.md").write_text(
            "## Development\n\n- TASK-042 · [Проверка](TASK-042-fixture.md)\n\n"
            "## Cancelled\n\n_(нет)_\n", encoding="utf-8"
        )
        self.run_script("TASK-042", "cancelled", "--reason", "Проверка отмены", "--via", "finalize-task")

    def reproduce_ignored_shared_junction(self, cwd):
        if os.name == "nt":
            self.git("init", cwd=self.tasks)
            shared = cwd / "tasks"
            self.assertEqual(shared.lstat().st_reparse_tag, stat.IO_REPARSE_TAG_MOUNT_POINT)
            self.assertEqual(shared.resolve(), self.tasks)
            self.assertIn("!! tasks/", self.git("status", "--porcelain", "--ignored", cwd=cwd).splitlines())

    def test_cancelled_workspace_waits_for_completed_turn_then_cleans_up_after_restart(self):
        session = self.launch()
        workspace = self.request_run("status")["workspace"]
        cwd = Path(workspace["cwd"])
        self.reproduce_ignored_shared_junction(cwd)
        run_id = self.state()["run_id"]
        self.cancel_fixture()
        task = self.tasks / "TASK-042-fixture.md"
        cancelled_card = task.read_bytes()
        self.worker.tick()
        self.assertTrue(cwd.is_dir())
        self.codex.turn(session, "first", "interrupted")
        dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()
        state = self.request_run("status")
        self.assertEqual(state["workspace"]["phase"], "discarded")
        self.assertEqual(state["dispatch"]["run_id"], run_id)
        self.assertEqual(state["dispatch"]["session_id"], session)
        self.assertEqual(state["dispatch"]["state"], "closed")
        self.assertEqual([event["kind"] for event in state["dispatch"]["events"]], ["closed"])
        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("branch", "--list", workspace["branch"]), "")
        self.assertEqual(task.read_bytes(), cancelled_card)
        self.assertTrue((self.tasks / "board.md").is_file())

    def test_cancelled_workspace_preserves_files_and_unsaved_commits_then_retries(self):
        session = self.launch()
        workspace = self.request_run("status")["workspace"]
        cwd = Path(workspace["cwd"])
        self.reproduce_ignored_shared_junction(cwd)
        path = cwd / "message.txt"
        path.write_text("локальная правка\n", encoding="utf-8")
        self.cancel_fixture()
        self.codex.turn(session, "first", "completed")
        with patch("backend.dispatch.monotonic", side_effect=[0, 6, 12, 18]):
            self.worker.tick()
            status = self.request_run("status")["workspace"]
            self.assertEqual(status["phase"], "discard_blocked")
            self.assertIn("незакоммиченные правки", status["detail"])
            self.assertEqual(path.read_text(encoding="utf-8"), "локальная правка\n")
            cleanup_run = self.request_run("status")["dispatch"]
            self.assertEqual(cleanup_run["kind"], "discard")
            self.assertEqual(cleanup_run["state"], "queued")
            self.worker.tick()
            self.assertEqual(self.request_run("status")["dispatch"]["session_id"], session)
            self.assertIn("незакоммиченные правки", self.codex.sent[-1][1])
            self.assertIn("конечный статус", self.codex.sent[-1][1])

            self.git("commit", "-am", "Сохраняемая правка", cwd=cwd)
            exclude = self.tasks.parent / ".git/info/exclude"
            with exclude.open("a", encoding="utf-8") as file:
                file.write("\n/scratch.cache\n")
            local = cwd / "scratch.cache"
            local.write_text("локальный файл", encoding="utf-8")
            self.request_run("cleanup_report", "Архив ещё требует разбора.", source=session)
            self.codex.turn(session, "turn-2", "completed")
            self.worker.tick()
            self.assertIn("игнорируемые", self.request_run("status")["workspace"]["detail"])
            self.assertIn("Архив ещё требует разбора", self.request_run("status")["workspace"]["detail"])
            self.assertEqual(local.read_text(encoding="utf-8"), "локальный файл")
            tip = self.git("rev-parse", "HEAD", cwd=cwd)
            self.assertEqual(self.git("rev-parse", workspace["branch"]), tip)
            self.assertEqual((cwd / "tasks").resolve(), self.tasks)
            local.unlink()
            self.worker.tick()
            self.assertIn("коммиты", self.request_run("status")["workspace"]["detail"])
            self.assertEqual(self.git("rev-parse", workspace["branch"]), tip)
            self.git("branch", "keep-task-result", tip)
            self.worker.tick()
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "discarded")
        self.assertEqual(self.request_run("status")["dispatch"]["run_id"], cleanup_run["run_id"])
        self.assertEqual(len(self.codex.sent), 2)
        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("show", "keep-task-result:message.txt"), "локальная правка")

    def test_cancelled_workspace_names_ignored_file_next_to_python_cache(self):
        session = self.launch()
        cwd = Path(self.request_run("status")["workspace"]["cwd"])
        cache = self.python_cache(cwd)
        self.ignore_locally("/.env")
        local = cwd / ".env"
        local.write_text("локальный файл", encoding="utf-8")
        self.cancel_fixture()
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        blocked = self.request_run("status")["workspace"]
        self.assertEqual(blocked["phase"], "discard_blocked")
        self.assertIn("'.env'", blocked["detail"])
        self.assertEqual(local.read_text(encoding="utf-8"), "локальный файл")
        self.assertTrue(all(path.is_file() for path in cache))

    def test_cancelled_workspace_with_only_python_cache_is_removed_at_once(self):
        session = self.launch()
        cwd = Path(self.request_run("status")["workspace"]["cwd"])
        self.python_cache(cwd)
        self.cancel_fixture()
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        state = self.request_run("status")
        self.assertEqual(state["workspace"]["phase"], "discarded")
        self.assertNotEqual(state["dispatch"]["kind"], "discard")
        self.assertFalse(cwd.exists())

    def test_cleanup_agent_saves_files_and_does_not_hold_other_tasks(self):
        session = self.launch()
        workspace = self.request_run("status")["workspace"]
        cwd = Path(workspace["cwd"])
        (cwd / "message.txt").write_text("сохранил исполнитель\n", encoding="utf-8")
        self.cancel_fixture()
        api.api_save_config(api.ConfigIn(updates={"autonomy_enabled": False}))
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        agent = self.request_run("status")["dispatch"]
        restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        restarted.tick()
        self.assertEqual(self.request_run(task_id="TASK-041"), {"route": "local"})
        self.enable()
        other = self.request_run(task_id="TASK-041")["dispatch"]
        self.assertEqual(other["state"], "queued")

        self.git("commit", "-am", "Сохранённые правки", cwd=cwd)
        self.git("branch", "saved-by-executor", self.git("rev-parse", "HEAD", cwd=cwd))
        restarted.tick()
        self.assertTrue(cwd.is_dir())
        self.request_run("cleanup_report", "Сохранил правку в saved-by-executor.", source=session)
        self.codex.turn(session, "turn-2", "completed")
        restarted.tick()
        status = self.request_run("status")
        self.assertEqual(status["dispatch"]["run_id"], agent["run_id"])
        self.assertEqual(status["workspace"]["phase"], "discarded")
        self.assertEqual(self.task_status("TASK-042"), "cancelled")
        self.assertEqual(self.git("show", "saved-by-executor:message.txt"), "сохранил исполнитель")
        self.assertFalse(cwd.exists())

    def test_restarted_worker_cleans_legacy_record_with_manually_removed_workspace(self):
        session = self.launch()
        workspace = self.request_run("status")["workspace"]
        cwd = Path(workspace["cwd"])
        self.cancel_fixture()
        dispatch.store.finish_early(self.state()["run_id"], "closed", "Отменено")
        if os.name == "nt":
            (cwd / "tasks").rmdir()
        else:
            (cwd / "tasks").unlink()
        self.git("worktree", "remove", str(cwd))
        dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()
        state = self.request_run("status")
        self.assertEqual(state["workspace"]["phase"], "discarded")
        self.assertEqual(state["dispatch"]["session_id"], session)
        self.assertEqual(self.git("branch", "--list", workspace["branch"]), "")
        self.assertTrue((self.tasks / "TASK-042-fixture.md").is_file())

    def test_cancelled_workspace_removes_stale_git_registration_of_missing_directory(self):
        session = self.launch()
        workspace = self.request_run("status")["workspace"]
        cwd = Path(workspace["cwd"])
        self.cancel_fixture()
        self.codex.turn(session, "first", "completed")
        if os.name == "nt":
            (cwd / "tasks").rmdir()
        else:
            (cwd / "tasks").unlink()
        cwd.rename(self.home / "manually-saved-workspace")
        self.assertIn(workspace["branch"], self.git("worktree", "list", "--porcelain"))

        dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "discarded")
        self.assertNotIn(workspace["branch"], self.git("worktree", "list", "--porcelain"))
        self.assertTrue((self.home / "manually-saved-workspace/message.txt").is_file())

    def leave_cancelled_workspace_directory(self, *, saved_tip=True):
        session = self.launch()
        workspace = self.request_run("status")["workspace"]
        cwd = Path(workspace["cwd"])
        if not saved_tip:
            (cwd / "message.txt").write_text("только во временной ветке\n", encoding="utf-8")
            self.git("commit", "-am", "Локальный коммит", cwd=cwd)
        self.cancel_fixture()
        run_id = self.state()["run_id"]
        dispatch.store.finish_early(run_id, "closed", "Отменено")
        if os.name == "nt":
            (cwd / "tasks").rmdir()
        else:
            (cwd / "tasks").unlink()
        self.git("worktree", "remove", str(cwd))
        cwd.mkdir()
        return cwd, workspace["branch"], run_id, session

    def check_restarted_worker_cleans_residual_directory(self, *, shared_link):
        cwd, branch, run_id, session = self.leave_cancelled_workspace_directory()
        self.assertNotIn(branch, self.git("worktree", "list", "--porcelain"))
        if shared_link:
            dispatch_git._link_tasks(cwd / "tasks", self.tasks)
        task = self.tasks / "TASK-042-fixture.md"
        original = task.read_bytes()

        dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()

        state = self.request_run("status")
        self.assertEqual(state["workspace"]["phase"], "discarded")
        self.assertEqual(state["dispatch"]["run_id"], run_id)
        self.assertEqual(state["dispatch"]["session_id"], session)
        self.assertEqual(state["dispatch"]["state"], "closed")
        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("branch", "--list", branch), "")
        self.assertEqual(task.read_bytes(), original)

    def test_restarted_worker_cleans_residual_directory_with_tasks_link(self):
        self.check_restarted_worker_cleans_residual_directory(shared_link=True)

    def test_restarted_worker_cleans_empty_residual_directory(self):
        self.check_restarted_worker_cleans_residual_directory(shared_link=False)

    @patch("backend.dispatch.monotonic", side_effect=[0, 6, 12, 18])
    def test_restarted_worker_preserves_unexpected_residual_contents(self, _clock):
        cwd, branch, _, _ = self.leave_cancelled_workspace_directory()
        shared = cwd / "tasks"
        restarted = dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)})
        shared.mkdir()
        restarted.tick()
        status = self.request_run("status")["workspace"]
        self.assertEqual(status["phase"], "discard_blocked")
        self.assertIn("другая папка или ссылка", status["detail"])
        self.assertTrue(shared.is_dir())
        shared.rmdir()
        other = self.home / "other-tasks"
        other.mkdir()
        dispatch_git._link_tasks(shared, other)
        restarted.tick()
        status = self.request_run("status")["workspace"]
        self.assertEqual(status["phase"], "discard_blocked")
        self.assertIn("другая папка или ссылка", status["detail"])
        self.assertEqual(shared.resolve(), other.resolve())
        dispatch_git._unlink_tasks(shared)
        dispatch_git._link_tasks(shared, self.tasks)
        local = cwd / "local.txt"
        local.write_text("локальный файл", encoding="utf-8")

        restarted.tick()

        status = self.request_run("status")["workspace"]
        self.assertEqual(status["phase"], "discard_blocked")
        self.assertIn("посторонние файлы", status["detail"])
        self.assertEqual(local.read_text(encoding="utf-8"), "локальный файл")
        self.assertEqual(shared.resolve(), self.tasks.resolve())
        self.assertEqual(self.git("rev-parse", branch), self.git("rev-parse", "dev"))
        local.unlink()
        restarted.tick()
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "discarded")

    def test_restarted_worker_preserves_residual_directory_with_unsaved_tip(self):
        cwd, branch, _, _ = self.leave_cancelled_workspace_directory(saved_tip=False)
        dispatch_git._link_tasks(cwd / "tasks", self.tasks)
        tip = self.git("rev-parse", branch)
        self.assertNotEqual(tip, self.git("rev-parse", "dev"))

        dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()

        status = self.request_run("status")["workspace"]
        self.assertEqual(status["phase"], "discard_blocked")
        self.assertIn("коммиты", status["detail"])
        self.assertEqual((cwd / "tasks").resolve(), self.tasks.resolve())
        self.assertEqual(self.git("rev-parse", branch), tip)

    def test_restarted_worker_preserves_residual_directory_registered_with_detached_head(self):
        self.launch()
        workspace = self.request_run("status")["workspace"]
        cwd = Path(workspace["cwd"])
        self.git("switch", "--detach", cwd=cwd)
        # Git ещё перечисляет регистрацию, даже если на диске нет входа в неё.
        (cwd / ".git").rename(self.home / "detached-git-marker")
        (cwd / "message.txt").unlink()
        self.assertIn("detached", self.git("worktree", "list", "--porcelain"))
        self.cancel_fixture()
        dispatch.store.finish_early(self.state()["run_id"], "closed", "Отменено")

        dispatch.Worker(dispatch.Store(self.path), {"codex": CodexAgent(self.codex)}).tick()

        status = self.request_run("status")["workspace"]
        self.assertEqual(status["phase"], "discard_blocked")
        self.assertIn("регистрация", status["detail"])
        self.assertEqual((cwd / "tasks").resolve(), self.tasks.resolve())
        self.assertEqual(self.git("rev-parse", workspace["branch"]), self.git("rev-parse", "dev"))

    def test_cancelled_workspace_cleans_copy_of_already_integrated_changes(self):
        session = self.launch()
        self.task("TASK-042", "development")
        workspace = self.request_run("status")["workspace"]
        cwd = Path(workspace["cwd"])
        self.reproduce_ignored_shared_junction(cwd)
        (cwd / "message.txt").write_text("сохранено в dev\n", encoding="utf-8")
        self.request_run("prepare", source=session)
        self.request_run("checked", "Проверено", source=session)
        self.request_run("integrate", source=session)
        commit = self.git("rev-parse", "--short=7", "dev")

        self.cancel_fixture()
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertEqual(self.request_run("status")["workspace"]["phase"], "discarded")
        self.assertEqual(self.git("show", "dev:message.txt"), "сохранено в dev")
        self.assertIn(commit, (self.tasks / "TASK-042-fixture.md").read_text(encoding="utf-8"))
        self.assertFalse(cwd.exists())
        self.assertEqual(self.git("branch", "--list", workspace["branch"]), "")

    def test_testing_without_checks_or_completed_turn_is_not_ready(self):
        session = self.launch()
        self.task("TASK-042", "testing")
        self.codex.turn(session, "first", "completed")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "idle")
        self.request_run("checked", "Проверки прошли", session)
        self.codex.turn(session, "next", "failed")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "failed")
        self.assertIn("ошибкой", self.state()["detail"])
