"""Ждущее обновление окружения и выдача поручений: что мешает работе, а что нет."""

import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from backend import app as api, baseline, config, dispatch, env_fitness, scaffold
from tests import test_dispatch, test_dispatch_claude

Base = test_dispatch.DispatchTest
Claude = test_dispatch_claude.ClaudeDispatchTest


class Project:
    """Проект с развёрнутым окружением, которое можно состарить."""
    project, write_trust, task = Base.project, Base.write_trust, Base.task
    request_run, enable, state, git = Base.request_run, Base.enable, Base.state, Base.git
    disable, run_script, command = Base.disable, Base.run_script, Base.command
    queue_board, queue_command, start_queue = Base.queue_board, Base.queue_command, Base.start_queue
    tick_queue = Base.tick_queue
    harness = "codex"

    @property
    def folder(self):
        return self.tasks.parent

    @property
    def rules(self):
        return {"codex": "AGENTS.md", "claude": "CLAUDE.md"}[self.harness]

    def deploy(self):
        api.api_scaffold(api.ScaffoldIn(harnesses={self.harness: True}))
        self.git("add", self.rules)
        self.git("commit", "-m", "Правила")

    def target(self, part, name):
        cfg = config.load_project_config(self.tasks)
        return next(path for found, path, _ in scaffold.part_targets(self.folder, part, cfg) if found == name)

    def age(self, part, name, change=None, own=""):
        """Развёрнутый элемент остался от прошлой поставки. own — ещё и правка пользователя."""
        path = self.target(part, name)
        whole = path.read_text("utf-8")
        text = scaffold._current_text(part, path)
        old = change(text) if change else text + "\n# Строка прошлой версии\n"
        self.assertNotEqual(old, text)
        baseline.write(self.folder, part, name, old, config.load_project_config(self.tasks))
        path.write_text(whole.replace(text, old + own), encoding="utf-8")
        return path

    def forget(self, part, name):
        """Файла не было в прошлой поставке."""
        self.target(part, name).unlink()
        (self.tasks / ".taskboard/baseline" / part / name).unlink()

    def age_everything(self):
        aged = [self.age("status_script", "set_status.py"), self.age("rules", self.rules),
                self.age("skills", "start-task"), self.age("hooks", f"{self.harness}/work-hint.py")]
        self.git("commit", "-am", "Прежние правила")
        return {path: path.read_bytes() for path in aged}

    def panel(self):
        return next(p for p in api.api_dispatch_overview()["projects"] if p["name"] == "проект")

    def waiting(self):
        return self.panel()["update_waiting"]

    def refused(self, *parts):
        self.request_run(text="Возьми TASK-042")
        self.worker.tick()
        run = self.state()
        self.assertEqual((run["state"], run["session_id"]), ("failed", None), run)
        for part in parts:
            self.assertIn(part, run["detail"])
        self.assertNotIn("Попросите", run["detail"])
        self.assertIsNone(self.waiting())
        warning, = self.panel()["environment_problems"]
        for line in warning["reasons"] + warning["hints"]:
            self.assertIn(line, run["detail"])
        self.assertTrue(warning["reasons"])
        return run["detail"]


class WaitingUpdateTest(Project, unittest.TestCase):
    setUp = Base.setUp

    def previous_scenarios(self):
        config.save_project_config(self.tasks, {"scenarios": True})
        self.enable()
        self.deploy()
        scaffold.refresh_agentic(self.folder, "skills", names=["scenarios"], cfg=config.load_project_config(self.tasks))
        old = (Path(__file__).parent / "fixtures/scenarios-9a4e36b.md").read_text("utf-8")
        self.age("skills", "scenarios", lambda _: old)

    def test_previous_scenarios_allows_start(self):
        self.previous_scenarios()
        self.request_run(text="TASK-042")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "running", self.state()["detail"])
        self.assertIn("scenarios", self.waiting()["Навыки"])

    def test_work_goes_on_with_previous_files(self):
        self.enable()
        self.deploy()
        before = self.age_everything()
        self.forget("skills", "write-handoff")
        self.forget("hooks", "codex/dispatch-inbox.py")
        hooks = self.folder / ".codex/hooks.json"
        data = json.loads(hooks.read_text("utf-8"))
        data["hooks"]["UserPromptSubmit"] = [
            item for item in data["hooks"]["UserPromptSubmit"] if "dispatch-inbox" not in json.dumps(item)]
        hooks.write_text(json.dumps(data), encoding="utf-8")
        before[hooks] = hooks.read_bytes()

        self.request_run(text="Возьми TASK-042")
        self.worker.tick()
        run = self.state()
        self.assertEqual(run["state"], "running", run)
        # Копия не ссылается на обработчик, которого в проекте ещё нет.
        copy = Path(run["cwd"]) / ".codex/hooks.json"
        self.assertNotIn("dispatch-inbox", copy.read_text("utf-8"))
        self.assertIn("work-hint", copy.read_text("utf-8"))

        self.codex.turn(run["session_id"], run["turn_id"], "interrupted")
        self.worker.tick()
        self.command("resume", "TASK-042", "--request-id", "go")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "running", self.state())
        self.assertEqual(len(self.codex.sent), 2)
        self.assertNotIn("dispatch-inbox", copy.read_text("utf-8"))
        self.assertEqual({path: path.read_bytes() for path in before}, before)

        shown = self.waiting()
        self.assertEqual(shown["Скрипты"], ["set_status.py"])
        self.assertEqual(shown["Правила"], ["AGENTS.md"])
        self.assertEqual(shown["Навыки"], ["write-handoff", "start-task"])
        self.assertEqual(shown["Хуки"], ["codex/dispatch-inbox.py", "codex/work-hint.py"])
        self.assertTrue(api.api_agentic_stale()["items"])

    def hand_over(self, run):
        self.task("TASK-042", "development")
        (Path(run["cwd"]) / "message.txt").write_text("правка\n", encoding="utf-8")
        for operation, text in (("prepare", ""), ("checked", "Проверено"), ("integrate", ""),
                                ("delivered", "Доска запущена")):
            self.request_run(operation, text, run["session_id"])
        self.task("TASK-042", "testing")
        self.codex.turn(run["session_id"], run["turn_id"], "completed")

    def test_return_goes_on_with_previous_files(self):
        self.previous_scenarios()
        self.request_run(text="Возьми TASK-042")
        self.worker.tick()
        run = self.state()
        self.hand_over(run)
        self.worker.tick()
        self.age_everything()
        self.command("return", "TASK-042", "Ещё раз", "--request-id", "back")
        self.tick_queue()
        self.assertEqual(len(self.codex.sent), 2, self.state())

    def test_banner_applied_during_a_pass(self):
        self.enable()
        self.deploy()
        script = self.age("status_script", "set_status.py")
        self.queue_board("TASK-042", "TASK-041")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        run = self.state()
        self.assertEqual(run["state"], "running", run)
        self.assertEqual(self.waiting(), {"Скрипты": ["set_status.py"]})
        api.api_agentic_resolve(api.ResolveIn(part="status_script", name="set_status.py", action="template"))
        self.assertIsNone(self.waiting())
        self.assertNotIn("прошлой версии", script.read_text("utf-8"))
        self.hand_over(run)
        self.queue_board("TASK-041")
        self.tick_queue()
        following = api.api_task("TASK-041")["dispatch"]
        self.assertEqual(following["state"], "running", following)

    def test_own_edits_with_an_update_do_not_stop_work(self):
        self.enable()
        self.deploy()
        path = self.age("skills", "handoff-task", own="\nСвой шаг проекта\n")
        self.request_run(text="Возьми TASK-042")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "running", self.state())
        self.assertIn("Свой шаг проекта", path.read_text("utf-8"))

    def test_deleted_file_stops_work(self):
        self.enable()
        self.deploy()
        self.target("skills", "start-task").unlink()
        self.refused("Не хватает: start-task.", "Примените обновление в баннере на доске.")
        api.api_scaffold(api.ScaffoldIn(parts=["skills"]))
        self.assertFalse(self.panel()["environment_problems"])

    def test_unreadable_rules_are_reported_before_start(self):
        self.enable()
        self.deploy()
        (self.folder / self.rules).write_bytes(b"\xff")
        warning, = self.panel()["environment_problems"]
        self.assertEqual(warning["reasons"], ["Повреждены: AGENTS.md."])
        self.assertEqual(warning["hints"], ["Исправьте файл и повторите."])
        self.refused("Повреждены: AGENTS.md.", "Исправьте файл и повторите.")

    def test_manual_repair_after_cache_expires(self):
        self.enable()
        self.deploy()
        path = self.target("skills", "start-task")
        original = path.read_bytes()
        path.write_bytes(b"")
        with patch.object(env_fitness, "time") as clock:
            clock.monotonic.return_value = 100
            warning, = self.panel()["environment_problems"]
            self.assertIsNone(warning["harness"])
            self.assertEqual(warning["reasons"], ["Повреждены: start-task."])
            path.write_bytes(original)
            clock.monotonic.return_value = 111
            self.assertFalse(self.panel()["environment_problems"])

    def test_deleted_hook_records_stop_work(self):
        self.enable()
        self.deploy()
        (self.folder / ".codex/hooks.json").write_text("{}", encoding="utf-8")
        self.refused(".codex/hooks.json", "Проверьте баннеры на доске.")

    def test_damaged_files_stop_work(self):
        self.enable()
        self.deploy()
        hook, skill = self.target("hooks", "codex/work-hint.py"), self.target("skills", "fix-task")
        hook.write_text("def broken(:\n", encoding="utf-8")
        skill.write_text("<<<<<<< в проекте\nа\n=======\nб\n>>>>>>> шаблон\n", encoding="utf-8")
        self.target("skills", "start-task").write_text("\n", encoding="utf-8")
        detail = self.refused("Повреждены: ", "codex/work-hint.py", "fix-task", "start-task",
                              "Исправьте файл и повторите.")
        self.assertNotIn("баннер", detail)

    def test_damaged_file_with_an_update_leads_to_the_banner(self):
        self.enable()
        self.deploy()
        self.age("status_script", "set_status.py", own="\ndef broken(:\n")
        detail = self.refused("Повреждены: set_status.py.", "Проверьте баннеры на доске.")
        self.assertNotIn("не знает команд", detail)

    def test_script_without_needed_commands_stops_work(self):
        self.enable()
        self.deploy()
        self.age("status_script", "set_status.py",
                 lambda text: text.replace('"integrate", "delivered", "confirm"', '"confirm"'))
        self.refused("Скрипт set_status.py не знает команд: integrate, delivered.",
                     "Примените обновление в баннере на доске и повторите.")

    def test_enabled_mode_waits_for_the_banner(self):
        self.deploy()
        self.age("rules", "AGENTS.md")
        self.git("commit", "-am", "Прежние правила")
        self.enable()
        self.refused("Написаны для выключенного автономного режима: ", "AGENTS.md",
                     "Примените обновление в баннере на доске и повторите.")

    def test_enabled_mode_without_baseline_waits_for_rules(self):
        self.deploy()
        (self.tasks / ".taskboard/baseline").rename(self.tasks / ".taskboard/old")
        self.enable()
        self.refused("Написаны для выключенного автономного режима: AGENTS.md.")

    def test_only_old_rules_harness_waits(self):
        api.api_scaffold(api.ScaffoldIn(harnesses={"codex": True, "claude": True}))
        self.enable()
        api.api_scaffold(api.ScaffoldIn(parts=["rules"], names=["AGENTS.md"]))
        self.git("add", "AGENTS.md", "CLAUDE.md")
        self.git("commit", "-m", "Обновлены только правила Codex")
        warning, = self.panel()["environment_problems"]
        self.assertEqual(warning["harness"], "Claude Code")
        self.assertEqual(warning["reasons"], ["Написаны для выключенного автономного режима: CLAUDE.md."])
        self.request_run(text="TASK-042")
        self.worker.tick()
        self.assertEqual(self.state()["state"], "running", self.state()["detail"])

    def test_previous_scenarios_queue_without_baseline(self):
        self.previous_scenarios()
        (self.tasks / ".taskboard/baseline").rename(self.tasks / ".taskboard/old")
        self.queue_board("TASK-042")
        self.start_queue(all_tasks=True)
        self.tick_queue()
        self.assertEqual(self.state()["state"], "running", self.state()["detail"])

    def test_needed_commands_cover_the_executor_prompt(self):
        self.enable()
        self.request_run(text="Возьми TASK-042")
        self.worker.tick()
        named = set(re.findall(r"dispatch ([a-z_]+)", self.codex.sent[0][1]))
        self.assertLessEqual({"checked", "prepare", "integrate", "delivered", "result"}, named)
        self.assertLessEqual(named, set(env_fitness.EXECUTOR_COMMANDS))
        script = test_dispatch.STATUS_SCRIPT.read_text("utf-8")
        self.assertEqual(env_fitness.missing_commands(script), [])


class WaitingUpdateClaudeTest(Project, unittest.TestCase):
    setUp, finish, release, restart, until = (Claude.setUp, Claude.finish, Claude.release, Claude.restart,
                                              Claude.until)
    hook, transcript = Claude.hook, Claude.transcript
    harness = "claude"

    def test_work_goes_on_with_previous_files(self):
        self.enable()
        self.deploy()
        before = self.age_everything()
        self.request_run(text="Возьми TASK-042", executor_harness="claude")
        run = self.until(lambda run: run["state"] in {"running", "idle", "failed"})
        self.assertNotEqual(run["state"], "failed", run)
        self.assertTrue(run["session_id"])
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_script_that_does_not_know_claude_stops_work(self):
        self.enable()
        self.deploy()
        self.age("status_script", "set_status.py", lambda text: text.replace("TASKMARK_EXECUTOR", "OLD_NAME"))
        self.request_run(text="Возьми TASK-042", executor_harness="claude")
        run = self.until(lambda run: run["state"] == "failed")
        reason = "Скрипт set_status.py не умеет работать с исполнителем Claude Code."
        self.assertIn(reason, run["detail"])
        self.assertIn(reason, self.panel()["environment_problems"][0]["reasons"])


del Base, Claude  # Иначе раннер ещё раз соберёт отсюда чужие тесты.


if __name__ == "__main__":
    unittest.main()
