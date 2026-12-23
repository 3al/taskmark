"""Адаптер Codex: ответы App Server становятся общим снимком сессии."""

import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from backend import dispatch_codex
from backend.agents import Busy, NotSent, Rejected
from backend.agents.codex import CodexAgent


class CodexAgentTest(unittest.TestCase):
    def setUp(self):
        self.client = Mock(models={})
        self.agent = CodexAgent(self.client)

    def read(self, **thread):
        self.client.read.return_value = thread
        return self.agent.read("session")

    def test_session_states(self):
        for status, expected in (
            ({"type": "idle"}, ("idle", True, "", False)),
            ({"type": "notLoaded"}, ("idle", False, "", False)),
            ({"type": "systemError"}, ("unavailable", True, "", False)),
            ({"type": "новое"}, ("unknown", True, "", False)),
            (None, ("unknown", True, "", False)),
            ({"type": "active"}, ("working", True, "", True)),
            ({"type": "active", "activeFlags": ["waitingOnUserInput"]}, ("waiting", True, "input", True)),
            ({"type": "active", "activeFlags": ["waitingOnUserInput", "waitingOnApproval"]},
             ("waiting", True, "approval", True)),
        ):
            with self.subTest(status=status):
                snapshot = self.read(status=status)
                self.assertEqual((snapshot.state, snapshot.loaded, snapshot.waiting, snapshot.active), expected)

    def test_session_without_details(self):
        snapshot = self.read()
        self.assertEqual((snapshot.session, snapshot.cwd, snapshot.name, snapshot.turns), ("session", None, "", ()))
        self.assertEqual((snapshot.latest.id, snapshot.latest.state), (None, ""))

    def test_turn_outcomes(self):
        for raw, expected in (
            ({"status": "inProgress"}, ("running", False, "", False, False)),
            ({"status": "completed", "items": [{"type": "agentMessage", "text": "Готово"}]},
             ("completed", False, "", False, True)),
            ({"status": "completed", "items": [{"type": "agentMessage", "phase": "commentary", "text": "Иду"}]},
             ("completed", False, "", False, False)),
            ({"status": "interrupted", "items": [{"type": "commandExecution", "status": "declined"}]},
             ("interrupted", False, "", True, False)),
            ({"status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}},
             ("failed", True, "", False, False)),
            ({"status": "failed", "error": "сеть  недоступна"}, ("failed", False, "сеть недоступна", False, False)),
            ({"status": "новое"}, ("", False, "", False, False)),
        ):
            with self.subTest(raw=raw):
                turn = self.read(turns=[{"id": "turn", **raw}]).latest
                self.assertEqual((turn.state, turn.limit, turn.cause, turn.declined, turn.answered), expected)

    def test_busy_session(self):
        self.client.read.side_effect = Rejected("Thread has an Active Writer")
        with self.assertRaisesRegex(Busy, "Active Writer"):
            self.agent.read("session")
        self.client.read.side_effect = Rejected("нет сессии")
        with self.assertRaises(Rejected) as caught:
            self.agent.read("session")
        self.assertNotIsInstance(caught.exception, Busy)

    def test_consultation_can_be_repeated_only_when_busy(self):
        self.client.start_consultation.side_effect = Rejected("NotIdle")
        with self.assertRaises(NotSent):
            self.agent.start_consultation("session", {"id": "1"})
        self.client.start_consultation.side_effect = Rejected("нет прав")
        with self.assertRaisesRegex(Rejected, "нет прав"):
            self.agent.start_consultation("session", {"id": "1"})

    def test_load_rejects_changed_session(self):
        folder = str(Path.cwd())
        original = {"id": "session", "cwd": folder, "status": {"type": "notLoaded"},
                    "turns": [{"id": "turn", "status": "completed"}]}
        ready = {**original, "status": {"type": "idle"}}
        before = self.read(**original)
        self.client.read.return_value = ready
        self.agent.load_unchanged("session", before)
        for change, reason in (
            ({"status": {"type": "active"}}, r"не готова \(active\)"),
            ({"status": {"type": "notLoaded"}}, r"не готова \(notLoaded\)"),
            ({"id": "другая"}, "другую сессию"),
            ({"cwd": str(Path.cwd().parent)}, "рабочая папка"),
            ({"turns": [{"id": "новый", "status": "completed"}]}, "последний ход"),
        ):
            with self.subTest(change=change):
                self.client.read.return_value = {**ready, **change}
                with self.assertRaisesRegex(Rejected, reason):
                    self.agent.load_unchanged("session", before)

    def test_model_survives_reads_without_effort(self):
        self.client.models["session"] = ("gpt", "high")
        self.assertEqual(self.agent.model("session", self.read()), ("gpt", "high"))
        self.assertEqual(self.agent.model("session", self.read(model="gpt")), ("gpt", "high"))
        self.assertEqual(self.agent.model("session", self.read(model="новая")), ("новая", None))
        self.assertEqual(self.agent.model("session"), ("новая", None))

    def test_service_does_not_inherit_chat_of_taskmark(self):
        foreign = {"CODEX_SESSION_ID": "lead", "CLAUDECODE": "1", "TASKMARK_EXECUTOR": "claude:lead",
                   "CODEX_HOME": "профиль"}
        codex = dispatch_codex.Codex()
        with (patch.dict(os.environ, foreign), patch.object(dispatch_codex, "_socket_path", return_value=Path("нет")),
              patch.object(dispatch_codex.shutil, "which", return_value="codex"),
              patch.object(dispatch_codex.subprocess, "run", return_value=Mock(returncode=0)) as run,
              patch.object(codex, "_rpc", return_value={"thread": {"id": "new"}})):
            self.assertEqual(codex.start_thread(Path.cwd()), "new")
        env = run.call_args.kwargs["env"]
        self.assertFalse({"CODEX_SESSION_ID", "CLAUDECODE", "TASKMARK_EXECUTOR"} & env.keys())
        self.assertEqual(env["CODEX_HOME"], "профиль")


if __name__ == "__main__":
    unittest.main()
