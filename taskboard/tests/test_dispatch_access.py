"""Права исполнителя Codex: общие папки задачи открыты, остальное решает человек."""

from pathlib import Path
import unittest
from unittest.mock import patch

from backend import app as api, config, dispatch, dispatch_codex, dispatch_git
from backend.agents.codex import CodexAgent
from tests import test_dispatch

Base = test_dispatch.DispatchTest
WORKSPACE = {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False,
             "excludeTmpdirEnvVar": False, "excludeSlashTmp": False}


class Service(dispatch_codex.Codex):
    """Служба Codex на уровне протокола: права держатся, пока сессия загружена."""

    def __init__(self, sandbox=WORKSPACE, profile=":workspace", accepts_folders=True):
        super().__init__()
        self.fixture = test_dispatch.CodexFixture()
        self.default, self.profile, self.accepts_folders = sandbox, profile, accepts_folders
        self.current = {}
        self.turns = []

    def unload(self, session):
        self.fixture.threads[session]["status"] = {"type": "notLoaded"}
        self.current.pop(session)

    def _access(self, session):
        return {"sandbox": self.current.setdefault(session, self.default), "approvalPolicy": "on-request",
                "activePermissionProfile": {"id": self.profile} if self.profile else None}

    def _rpc(self, method, params, **_):
        threads, session = self.fixture.threads, params.get("threadId")
        if method == "thread/start":
            session = self.fixture.start_thread(params["cwd"])
            return {"thread": {"id": session}, **self._access(session)}
        if method == "thread/read":
            return {"thread": self.fixture.read(session, include_turns=params["includeTurns"])}
        if method == "thread/resume":
            if not threads[session]["turns"]:
                raise dispatch_codex.Rejected("no rollout found for thread id")
            if threads[session]["status"]["type"] == "notLoaded":
                self.fixture.resume_thread(session)
            return {"thread": threads[session], **self._access(session)}
        if method == "turn/start":
            policy = params.get("sandboxPolicy")
            if policy and policy.get("writableRoots") and not self.accepts_folders:
                raise dispatch_codex.Rejected("invalid sandboxPolicy")
            if policy:
                self.current[session] = policy
            self.turns.append((params["input"][0]["text"], self._access(session)["sandbox"], policy))
            return {"turn": {"id": self.fixture.start_turn(session, params["input"][0]["text"],
                                                          message_id=params.get("clientUserMessageId"))}}
        if method == "account/rateLimits/read":
            return {}
        raise AssertionError(method)


class ExecutorAccessTest(unittest.TestCase):
    project, write_trust, task = Base.project, Base.write_trust, Base.task
    request_run, enable, git = Base.request_run, Base.enable, Base.git

    def setUp(self):
        test_dispatch.DispatchTest.setUp(self)
        self.root = self.tasks.parent
        self.enable()

    def serve(self, **options):
        self.service = Service(**options)
        socket = self.home / "socket"
        socket.touch()
        patcher = patch.object(dispatch_codex, "_socket_path", return_value=socket)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.worker = dispatch.Worker(dispatch.store, {"codex": CodexAgent(self.service)})
        self.request_run()
        self.worker.tick()
        run = self.run_state()
        self.assertEqual(run["state"], "running", run["detail"])
        return run

    def run_state(self):
        return self.request_run("status")["dispatch"]

    def opened(self):
        return {Path(path) for path in self.service.turns[-1][1].get("writableRoots", [])}

    def share_vault(self):
        with (self.root / ".gitignore").open("a", encoding="utf-8") as stream:
            stream.write("\n/vault/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-m", "Волт вне Git")
        (self.root / "vault/SYS").mkdir(parents=True)
        config.save_project_config(self.tasks, {"vault": True})

    def finish(self, status="completed"):
        run = self.run_state()
        self.service.fixture.turn(run["session_id"], run["turn_id"], status)
        self.worker.tick()

    def test_board_and_vault_are_open_and_project_is_closed(self):
        self.share_vault()
        outside = self.home / "журналы"
        outside.mkdir()
        dispatch_git._link_tasks(self.tasks / "outer", outside)
        for name in ("logs", "specs/env", "artifacts"):
            (self.tasks / name).mkdir(parents=True, exist_ok=True)
        run = self.serve()

        opened = self.opened()
        self.assertEqual(opened, {self.tasks, self.root / "vault"})
        shared = Path(run["cwd"]) / "tasks"
        for name in ("board.md", "logs/a.md", "specs/env/a.md", "artifacts/a.png"):
            self.assertTrue(any((shared / name).resolve().is_relative_to(path) for path in opened), name)
        for path in (self.root / "README.md", self.root / ".git/config", (shared / "outer/a.md").resolve()):
            self.assertFalse(any(path.is_relative_to(folder) for folder in opened), path)

    def test_replaced_link_does_not_open_another_folder(self):
        cwd, outside = self.home / "копия", self.home / "чужая"
        cwd.mkdir()
        outside.mkdir()
        dispatch_git._link_tasks(cwd / "tasks", outside)
        self.assertEqual(dispatch_git.shared_folders(cwd, self.tasks), ())
        service = Service()
        with patch.object(dispatch_codex, "_socket_path", return_value=self.tasks):
            session = service.start_thread(cwd)
        service.start_turn(session, "Работай")
        self.assertIsNone(service.turns[-1][2])

    def test_every_next_turn_keeps_access(self):
        run = self.serve()
        session = run["session_id"]
        self.finish("interrupted")
        for operation, unload in (("resume", False), ("resume", True)):
            with self.subTest(operation=operation, unload=unload):
                if unload:
                    self.service.unload(session)
                count = len(self.service.turns)
                self.request_run(operation, request_id=f"{operation}-{unload}")
                for _ in range(3):
                    self.worker.tick()
                self.assertEqual(len(self.service.turns), count + 1)
                self.assertEqual(self.opened(), {self.tasks})
                self.finish("interrupted")

    def test_return_after_unload_keeps_access(self):
        run = self.serve()
        self.request_run("checked", "Проверено", source=run["session_id"])
        self.task("TASK-042", "testing")
        self.finish()
        self.assertEqual(self.run_state()["state"], "ready")
        self.service.unload(run["session_id"])
        self.request_run("return", "Исправить", request_id="return")
        for _ in range(3):
            self.worker.tick()
        self.assertIn("Исправить", self.service.turns[-1][0])
        self.assertEqual(self.opened(), {self.tasks})

    def test_free_message_and_answer_keep_access(self):
        session = self.serve()["session_id"]
        agent = CodexAgent(self.service)
        self.finish("interrupted")
        self.service.unload(session)
        agent.load(session)
        agent.send_message(session, {"id": "m1", "text": "Уточнение"}, folders=(self.tasks,))
        self.assertEqual(self.opened(), {self.tasks})

    def test_consultation_returns_the_same_access(self):
        session = self.serve()["session_id"]
        agent = CodexAgent(self.service)
        self.service.unload(session)
        saved = agent.consultation_permissions(session, folders=(self.tasks,))
        self.service.current[session] = {"type": "readOnly", "networkAccess": False}
        agent.send(session, "Исправить", permissions=saved, folders=(self.tasks,))
        self.assertEqual(self.opened(), {self.tasks})

    def test_folders_chosen_by_the_user_are_kept(self):
        own = str(self.home / "своя")
        self.serve(sandbox={**WORKSPACE, "writableRoots": [own], "networkAccess": True})
        self.assertEqual(self.opened(), {Path(own), self.tasks})
        self.assertTrue(self.service.turns[-1][1]["networkAccess"])

    def test_other_access_modes_are_left_alone(self):
        for sandbox, profile in (({"type": "readOnly", "networkAccess": False}, ":read-only"),
                                 ({"type": "dangerFullAccess"}, None), (WORKSPACE, "свой")):
            with self.subTest(sandbox=sandbox["type"], profile=profile):
                service = Service(sandbox=sandbox, profile=profile)
                agent = CodexAgent(service)
                with patch.object(dispatch_codex, "_socket_path", return_value=self.tasks):
                    session = agent.start_session(self.root)
                for _ in range(2):
                    agent.send(session, "Работай", folders=(self.tasks,))
                self.assertEqual([policy for _, _, policy in service.turns], [None, None])

    def test_service_without_extra_folders_still_starts_the_task(self):
        self.serve(accepts_folders=False)
        self.assertEqual(len(self.service.turns), 1)
        self.assertEqual(self.opened(), set())

    def test_sandbox_refusal_is_explained_in_every_turn(self):
        self.serve()
        self.finish("interrupted")
        self.request_run("resume", request_id="resume")
        self.worker.tick()
        self.assertEqual(len(self.service.turns), 2)
        for text, _, _ in self.service.turns:
            self.assertIn("запроси разрешение Codex", text)

    def test_input_sent_by_previous_version_is_recognized(self):
        for suffix in ("", dispatch_codex.RULES, dispatch_codex.RULES_SUFFIX):
            thread = {"turns": [{"items": [{"type": "userMessage",
                                            "content": [{"type": "text", "text": "Работай" + suffix}]}]}]}
            self.assertTrue(dispatch_codex.has_user_input(thread, "Работай"))


del Base  # Иначе раннер соберёт тесты базового класса второй раз.


if __name__ == "__main__":
    unittest.main()
