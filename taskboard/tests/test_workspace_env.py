"""Общее окружение на настоящих Git worktree, без пользовательских сред."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from backend import dispatch_git as dg, scaffold


class WorkspaceEnvTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name).resolve()
        tasks = root / "tasks"
        tasks.mkdir()
        dg.git(root, "init", "-b", "dev")
        (root / "AGENTS.md").write_text("v1")
        dg.git(root, "add", "AGENTS.md")
        dg.git(root, "-c", "user.name=test", "-c", "user.email=t@example.org", "commit", "-m", "base")
        cfg = {"harnesses": {"codex": True, "opencode": True, "claude": False}}
        (tasks / ".taskboard.json").write_text(json.dumps(cfg))
        self.paths = [".codex/skills", ".codex/hooks", ".opencode/commands",
                      ".opencode/skills", ".opencode/plugin"]
        for name in self.paths + [".claude/skills", ".codex/private"]:
            directory = root / name
            directory.mkdir(parents=True)
            (directory.parent / ".gitignore").write_text("*\n")
            (directory / "helper.py").write_text("print('ok')")
        scaffold.register_hook(root, cfg)
        settings = root / ".codex/hooks.json"
        data = json.loads(settings.read_text(encoding="utf-8"))
        data["secret"] = "private"
        settings.write_text(json.dumps(data))
        self.cwd, target, base = dg.plan(tasks, "dev", "test")
        self.work = dict(tasks_dir=str(tasks), cwd=str(self.cwd), target=target,
                         branch="taskmark/test", base=base, integration_commit=None)

    def test_roundtrip(self):
        dg.provision(self.work)
        dg.provision(self.work)
        for name in self.paths:
            self.assertEqual((self.cwd / name).resolve(), self.root / name)
            self.assertEqual(subprocess.check_output([sys.executable, name + "/helper.py"],
                                                    cwd=self.cwd).strip(), b"ok")
        self.assertFalse((self.cwd / ".claude").exists())
        self.assertFalse((self.cwd / ".codex/private").exists())
        self.assertTrue(scaffold.hook_registered(self.cwd, "codex"))
        self.assertNotIn("private", (self.cwd / ".codex/hooks.json").read_text())
        self.work["review_tree"] = dg.snapshot(self.work)
        self.assertEqual(self.work["review_tree"], dg.value(self.root, "rev-parse", "HEAD^{tree}"))
        dg.cleanup(self.work)
        self.assertFalse(self.cwd.exists())
        for name in self.paths:
            self.assertTrue((self.root / name / "helper.py").exists())

    def test_changed_link(self):
        dg.provision(self.work)
        link = self.cwd / self.paths[0]
        dg._unlink_tasks(link)
        dg._link_tasks(link, self.root / ".codex/private")
        with self.assertRaises(dg.WorkspaceError):
            dg.discard_cancelled(self.work)
        self.assertTrue((link / "helper.py").exists())

    def test_permission(self):
        if os.name == "nt":
            import _winapi
            module, function = _winapi, "CreateJunction"
        else:
            module, function = os, "symlink"
        create = getattr(module, function)

        def denied(target, path, *args, **kwargs):
            if Path(path).name == "skills":
                raise PermissionError("test")
            return create(target, path, *args, **kwargs)

        with patch.object(module, function, denied), self.assertRaises(dg.WorkspaceError):
            dg.provision(self.work)
        self.assertTrue((self.root / self.paths[0] / "helper.py").exists())

    def test_conflict_preserves_foreign_file(self):
        dg.git(self.root, "worktree", "add", "-b", self.work["branch"], str(self.cwd))
        (self.cwd / ".codex").mkdir()
        (self.cwd / ".codex/skills").write_text("foreign")
        with self.assertRaises(dg.WorkspaceError):
            dg.provision(self.work)
        self.assertEqual((self.cwd / ".codex/skills").read_text(), "foreign")

    def test_foreign_registration_preserved(self):
        dg.provision(self.work)
        settings = self.cwd / ".codex/hooks.json"
        settings.write_text("foreign")
        with self.assertRaises(dg.WorkspaceError):
            dg.discard_cancelled(self.work)
        self.assertEqual(settings.read_text(), "foreign")

    def test_cancel_with_ignored_parent(self):
        (self.root / ".gitignore").write_text(".codex/\n")
        dg.git(self.root, "add", ".gitignore")
        dg.git(self.root, "-c", "user.name=test", "-c", "user.email=t@example.org",
               "commit", "-m", "ignore")
        self.work["base"] = dg.head(self.root)
        dg.provision(self.work)
        foreign = self.cwd / ".codex/local"
        foreign.write_text("mine")
        with self.assertRaises(dg.WorkspaceError):
            dg.discard_cancelled(self.work)
        self.assertEqual(foreign.read_text(), "mine")
        foreign.unlink()
        dg.discard_cancelled(self.work)
        self.assertFalse(self.cwd.exists())

    def test_unignored_skills_skipped(self):
        (self.root / ".opencode/.gitignore").unlink()
        dg.provision(self.work)
        self.assertFalse((self.cwd / ".opencode/skills").exists())

    def test_registered_command_runs_in_each_folder(self):
        # Проверяем именно запуск команды. Доверие и событие проверяются в клиенте.
        script = self.root / ".codex/hooks/work-hint.py"
        script.write_text("from pathlib import Path\nPath('fired').touch()")
        dg.provision(self.work)
        for folder in (self.root, self.cwd):
            config = json.loads((folder / ".codex/hooks.json").read_text())
            command = config["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
            self.assertEqual(command.split()[1:], [".codex/hooks/work-hint.py"])
            subprocess.run([sys.executable, *command.split()[1:]], cwd=folder, check=True)
            self.assertTrue((folder / "fired").exists())
