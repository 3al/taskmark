"""Входящие Taskmark в ответе хука UserPromptSubmit."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.script_copy import install

HOOK = Path(__file__).resolve().parents[1] / "templates/agentic/.codex/hooks/dispatch-inbox.py"
EVENTS = [{"id": 13, "task_id": "TASK-042", "kind": "question", "text": "Как проверить?"}]


class CodexInboxHookTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tasks = self.root / "tasks"
        self.tasks.mkdir()
        hooks = self.root / ".codex" / "hooks"
        hooks.mkdir(parents=True)
        install(HOOK, hooks)
        self.hook = hooks / HOOK.name
        # Подменяем CLI за границей хука. Никакой базы диспетчера не требуется.
        (self.tasks / "set_status.py").write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "Path('called').write_text(os.environ.get('CODEX_SESSION_ID', ''), encoding='utf-8')\n"
            "assert sys.argv[1:] == ['dispatch', 'inbox']\n"
            f"assert Path.cwd() == Path({str(self.root)!r})\n"
            "assert os.environ['CODEX_SESSION_ID'] == 'lead-from-event'\n"
            f"print(json.dumps({{'events': {EVENTS!r}}}, ensure_ascii=False))\n",
            encoding="utf-8",
        )

    def run_hook(self, event_name: str) -> str:
        result = subprocess.run(
            [sys.executable, str(self.hook)],
            input=json.dumps({"session_id": "lead-from-event", "hook_event_name": event_name}),
            text=True, encoding="utf-8", capture_output=True, timeout=6, cwd=self.tasks,
            env=dict(os.environ, CODEX_SESSION_ID="other-session", PYTHONIOENCODING="utf-8"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_submit_delivers_inbox_for_session_from_event(self) -> None:
        raw = self.run_hook("UserPromptSubmit")
        self.assertTrue(raw, "хук не вернул входящие ведущего")
        result = json.loads(raw)
        output = result["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        instructions, events = output["additionalContext"].rsplit("\n", 1)
        self.assertIn("dispatch seen TASK-NNN --event-id ID", instructions)
        self.assertEqual(json.loads(events), EVENTS)

    def test_other_event_does_not_read_inbox(self) -> None:
        self.assertEqual(self.run_hook("Stop"), "")
        self.assertFalse((self.root / "called").exists())
        self.assertFalse((self.tasks / "called").exists())
