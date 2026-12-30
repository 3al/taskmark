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

    def vault(self, enabled=True):
        (self.root / "tasks/.taskboard.json").write_text(json.dumps({"vault": enabled}))
        (self.root / "vault/SYS").mkdir(parents=True)
        (self.root / "vault/SYS/rules").write_text("rules")
        (self.root / ".gitignore").write_text("/vault/\n")
        return self.cwd / "vault"

    def test_vault_accept(self):
        vault = self.vault()
        dg.provision(self.work)
        self.assertEqual((vault / "SYS/rules").read_text(), "rules")
        (vault / "note").write_text("shared")
        self.assertEqual((self.root / "vault/note").read_text(), "shared")
        self.work["review_tree"] = dg.snapshot(self.work)
        self.assertEqual(self.work["review_tree"], dg.value(self.root, "rev-parse", "HEAD^{tree}"))
        dg.cleanup(self.work)
        self.assertFalse(self.cwd.exists())
        self.assertEqual((self.root / "vault/note").read_text(), "shared")

    def test_vault_cancel(self):
        vault = self.vault()
        dg.provision(self.work)
        (vault / "note").write_text("saved")
        dg.discard_cancelled(self.work)
        self.assertFalse(self.cwd.exists())
        self.assertEqual((self.root / "vault/note").read_text(), "saved")

    def test_vault_disabled(self):
        vault = self.vault(False)
        dg.provision(self.work)
        self.assertFalse(os.path.lexists(vault))

    def test_vault_tracked(self):
        vault = self.vault()
        dg.git(self.root, "add", "-f", "vault/SYS/rules")
        dg.git(self.root, "-c", "user.name=test", "-c", "user.email=t@example.org",
               "commit", "-m", "tracked")
        self.work["base"] = dg.head(self.root)
        dg.provision(self.work)
        self.assertEqual(vault.resolve(), vault)
        self.assertEqual((vault / "SYS/rules").read_text(), "rules")

    def test_vault_conflict(self):
        vault = self.vault()
        dg.git(self.root, "worktree", "add", "-b", self.work["branch"], str(self.cwd))
        vault.write_text("foreign")
        with self.assertRaisesRegex(dg.WorkspaceError, "vault"):
            dg.provision(self.work)
        self.assertEqual(vault.read_text(), "foreign")

    def test_vault_denied(self):
        vault = self.vault()
        create = dg._link_tasks
        def guarded(path, target):
            if path == vault:
                raise PermissionError(str(path))
            create(path, target)
        with patch.object(dg, "_link_tasks", guarded), self.assertRaisesRegex(dg.WorkspaceError, "vault"):
            dg.provision(self.work)
        self.assertFalse(os.path.lexists(vault))
        self.assertEqual((self.root / "vault/SYS/rules").read_text(), "rules")

    def test_vault_readonly(self):
        vault = self.vault()
        original = self.root / "vault/SYS/rules"
        original.chmod(0o444)
        self.addCleanup(original.chmod, 0o644)
        dg.provision(self.work)
        if os.name != "nt" and os.geteuid() == 0:
            self.skipTest("root может писать в защищённый файл")
        with self.assertRaises(PermissionError):
            (vault / "SYS/rules").write_text("changed")
        self.assertEqual(original.read_text(), "rules")

    def test_vault_replaced(self):
        vault = self.vault()
        dg.provision(self.work)
        dg._unlink_tasks(vault)
        other = self.root / ".codex/private"
        dg._link_tasks(vault, other)
        with self.assertRaises(dg.WorkspaceError):
            dg.discard_cancelled(self.work)
        self.assertEqual(vault.resolve(), other)
        self.assertTrue((other / "helper.py").exists())
        self.assertEqual((self.root / "vault/SYS/rules").read_text(), "rules")

    def outdated(self):
        """Копия, созданная до появления записи о входящих ведущего."""
        old = tuple(spec for spec in scaffold.HOOK_REGISTRATIONS["codex"] if spec["script"] != "dispatch-inbox.py")
        with patch.dict(scaffold.HOOK_REGISTRATIONS, codex=old):
            dg.provision(self.work)
        self.assertFalse(scaffold.hook_registered(self.cwd, "codex"))
        return self.cwd / ".codex/hooks.json"

    def test_outdated_registration_is_completed_and_copy_is_still_cleaned(self):
        self.outdated()
        dg.verify(self.work, refresh=True)
        self.assertTrue(scaffold.hook_registered(self.cwd, "codex"))
        self.work["review_tree"] = dg.snapshot(self.work)
        dg.cleanup(self.work)
        self.assertFalse(self.cwd.exists())

    def test_own_edits_of_registration_survive_update_and_cleanup(self):
        hooks = self.outdated()
        data = json.loads(hooks.read_text("utf-8"))
        hooks.write_text(json.dumps({**data, "own": 1}), encoding="utf-8")
        dg.verify(self.work, refresh=True)
        self.assertTrue(scaffold.hook_registered(self.cwd, "codex"))
        self.work["review_tree"] = dg.snapshot(self.work)
        with self.assertRaisesRegex(dg.WorkspaceError, "hooks.json"):
            dg.cleanup(self.work)
        self.assertEqual(json.loads(hooks.read_text("utf-8"))["own"], 1)

    def test_interrupted_registration_update_is_not_a_foreign_edit(self):
        self.outdated()
        write, record = Path.write_text, "taskmark-env.json"

        def stop(path, *args, **kwargs):
            if path.name == record:
                raise OSError("питание пропало")
            return write(path, *args, **kwargs)

        with patch.object(Path, "write_text", stop), self.assertRaises(dg.WorkspaceError):
            dg.verify(self.work, refresh=True)
        dg.verify(self.work)
        self.work["review_tree"] = dg.snapshot(self.work)
        dg.cleanup(self.work)
        self.assertFalse(self.cwd.exists())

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
            module, function = Path, "symlink_to"
        create = getattr(module, function)

        def denied(first, second, *args, **kwargs):
            # CreateJunction(цель, ссылка), но ссылка.symlink_to(цель)
            if Path(second if os.name == "nt" else first).name == "skills":
                raise PermissionError("test")
            return create(first, second, *args, **kwargs)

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
