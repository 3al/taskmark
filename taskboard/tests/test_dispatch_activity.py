"""Долгие и молчащие ходы исполнителя: пометки, события ведущему и подпись команды."""

import json
import time
import unittest
from unittest.mock import patch

from backend import app as api, dispatch
from backend.agents import claude as claude_agent
from tests import test_dispatch, test_dispatch_claude


class Clock:
    """Время диспетчера. Опрос идёт каждую минуту, как при работающей доске."""

    def start_clock(self):
        self.shift = 0
        clock = patch.object(dispatch, "time", lambda: time.time() + self.shift)
        clock.start()
        self.addCleanup(clock.stop)

    def minutes(self, count):
        for _ in range(count):
            self.shift += 60
            self.worker.tick()

    def activity(self):
        return self.request_run("status")["dispatch"]["activity"]

    def alarms(self):
        return [event["kind"] for event in self.request_run("status")["dispatch"]["events"]
                if event["kind"] in ("turn_silent", "turn_long")]


class CodexActivityTest(Clock, unittest.TestCase):
    project = test_dispatch.DispatchTest.project
    write_trust = test_dispatch.DispatchTest.write_trust
    task = test_dispatch.DispatchTest.task
    request_run = test_dispatch.DispatchTest.request_run
    enable = test_dispatch.DispatchTest.enable
    state = test_dispatch.DispatchTest.state
    git = test_dispatch.DispatchTest.git

    def setUp(self):
        test_dispatch.DispatchTest.setUp(self)
        self.start_clock()
        self.session = test_dispatch.DispatchTest.launch(self)
        self.turn = self.codex.threads[self.session]["turns"][-1]
        self.turn["startedAt"] = int(time.time())
        self.worker.tick()

    def item(self, **fields):
        self.turn["items"].append({"type": "commandExecution", "id": f"item-{len(self.turn['items'])}",
                                   "command": "deploy --token СЕКРЕТ", "status": "inProgress", **fields})

    def test_turn_time_and_last_action_are_visible_without_command_text(self):
        self.minutes(4)
        self.item()
        self.minutes(5)
        card = api.api_task("TASK-042")["dispatch"]["activity"]
        panel = api.api_dispatch_overview()["projects"][0]["runs"][0]["activity"]
        for view in (card, panel):
            now = time.time() + self.shift
            self.assertAlmostEqual(now - view["started"], 9 * 60, delta=20)
            self.assertAlmostEqual(now - view["acted"], 4 * 60, delta=20)
            self.assertEqual((view["command"], view["programs"], view["mark"]), ("выполняет команду", None, None))
        self.assertNotIn("СЕКРЕТ", json.dumps(self.request_run("status"), ensure_ascii=False))

    def test_tool_without_description(self):
        self.item(type="mcpToolCall")
        self.minutes(1)
        self.assertEqual(api.api_task("TASK-042")["dispatch"]["activity"]["command"], "использует инструмент")

    def test_silent_turn_reports_once_and_again_only_when_silence_doubles(self):
        self.minutes(9)
        self.assertEqual((self.alarms(), self.activity()["mark"]), ([], None))
        self.minutes(2)
        self.assertEqual((self.alarms(), self.activity()["mark"]), (["turn_silent"], "silent"))
        payload = json.loads(self.codex.notifications[-1][1]) if self.codex.notifications else None
        self.assertIsNone(payload, "ведущий чат ещё не открыт")
        self.minutes(7)
        self.worker = dispatch.Worker(dispatch.Store(self.path), self.worker.agents)
        self.minutes(1)
        self.assertEqual(self.alarms(), ["turn_silent"])
        self.minutes(2)
        self.assertEqual(self.alarms(), ["turn_silent"] * 2)
        self.assertEqual((self.codex.interruptions, len(self.codex.sent)), ([], 1))

    def test_command_with_unknown_programs_waits_for_the_long_threshold(self):
        self.item()
        self.minutes(14)
        self.assertEqual(self.alarms(), [])
        self.minutes(2)
        self.assertEqual((self.alarms(), self.activity()["mark"]), (["turn_long"], "long"))
        event = self.request_run("status")["dispatch"]["events"][-1]["text"]
        self.assertIn("Работают ли её программы, неизвестно", event)
        self.minutes(13)
        self.assertEqual(self.alarms(), ["turn_long"])
        self.minutes(3)
        self.assertEqual(self.alarms(), ["turn_long"] * 2)

    def test_new_action_removes_the_mark_and_the_unseen_event(self):
        self.minutes(11)
        self.item(status="completed")
        self.minutes(1)
        self.assertIsNone(self.activity()["mark"])
        self.assertEqual(self.request_run("inbox")["events"], [])
        self.minutes(11)
        self.assertEqual(self.alarms(), ["turn_silent"] * 2)
        self.assertEqual([event["kind"] for event in self.request_run("inbox")["events"]], ["turn_silent"])
        self.codex.turn(self.session, "first", "completed")
        self.worker.tick()
        self.assertEqual(self.request_run("inbox")["events"], [])
        self.assertIsNone(self.activity())

    def test_open_free_lead_gets_the_event_with_a_task_to_investigate(self):
        self.codex.threads["sender"] = {"cwd": str(self.tasks.parent), "turns": [], "status": {"type": "idle"}}
        self.minutes(20)
        self.assertEqual(len(self.codex.notifications), 1)
        lead, body = self.codex.notifications[0]
        payload = json.loads(body)
        self.assertEqual((lead, payload["kind"], payload["task_id"]), ("sender", "turn_silent", "TASK-042"))
        self.assertIn("Нет признаков жизни", payload["text"])
        self.assertIn("--note", payload["instruction"])
        self.assertIn("ход не прерывай", payload["instruction"])

    def test_waiting_turn_is_not_watched(self):
        thread = self.codex.threads[self.session]
        with self.subTest("вопрос"):
            asked = self.request_run("question", "Какой цвет?", self.session, request_id="q1")["dispatch"]
            self.minutes(40)
            self.assertEqual((self.alarms(), self.activity()["mark"]), ([], None))
            with dispatch.store.connection() as db:
                db.execute("UPDATE dispatch_runs SET question_id = NULL, question = NULL WHERE id = ?",
                           (asked["run_id"],))
            self.minutes(5)
            self.assertEqual(self.alarms(), [], "ожидание ответа не входит в молчание")
        with self.subTest("ввод"):
            thread["status"] = {"type": "active", "activeFlags": ["waitingOnApproval"]}
            self.minutes(40)
            self.assertEqual(self.alarms(), [])
            thread["status"] = {"type": "active"}
        with self.subTest("пауза"):
            self.task("TASK-042", "development", extra="paused: Ждём решение\n")
            self.minutes(40)
            self.assertEqual(self.alarms(), [])

    def test_event_calls_a_fresh_action_recent(self):
        self.item()
        self.minutes(15)
        self.turn["items"].append({"type": "agentMessage", "id": "message", "text": "Жду тесты"})
        self.minutes(1)
        event = self.request_run("status")["dispatch"]["events"][-1]["text"]
        self.assertIn("последнее действие только что", event)
        self.assertNotIn(" 0 мин", event)

    def test_lost_connection_does_not_repeat_the_event(self):
        self.minutes(11)
        with patch.object(self.codex, "read", side_effect=test_dispatch.dispatch_codex.Unavailable):
            self.minutes(2)
        self.shift += 300
        self.minutes(2)
        self.assertEqual(self.state()["state"], "running")
        self.assertEqual(self.alarms(), ["turn_silent"])

    def test_assignment_asks_to_record_progress_and_long_checks(self):
        prompt = self.codex.sent[0][1]
        self.assertIn("--note", prompt)
        self.assertIn("начало долгой проверки", prompt)


class ClaudeActivityTest(Clock, unittest.TestCase):
    project = test_dispatch.DispatchTest.project
    write_trust = test_dispatch.DispatchTest.write_trust
    task = test_dispatch.DispatchTest.task
    request_run = test_dispatch.DispatchTest.request_run
    enable = test_dispatch.DispatchTest.enable
    state = test_dispatch.DispatchTest.state
    git = test_dispatch.DispatchTest.git
    finish = test_dispatch_claude.ClaudeDispatchTest.finish
    release = test_dispatch_claude.ClaudeDispatchTest.release
    restart = test_dispatch_claude.ClaudeDispatchTest.restart
    until = test_dispatch_claude.ClaudeDispatchTest.until
    launch = test_dispatch_claude.ClaudeDispatchTest.launch

    def setUp(self):
        test_dispatch_claude.ClaudeDispatchTest.setUp(self)
        self.start_clock()
        self.probe_every(.3)

    def probe_every(self, seconds):
        probe = patch.object(claude_agent, "PROGRAM_PROBE", seconds)
        probe.start()
        self.addCleanup(probe.stop)

    def begin(self, text):
        self.launch(text)
        self.until(lambda run: (run["activity"] or {}).get("command"))
        if "ЗАНЯТА" in text:
            self.until(lambda run: run["activity"]["programs"])

    def settle(self):
        """Дождаться двух замеров подряд, в которых программа уже только ждёт, и закрепить последний.

        Минуты ниже виртуальные. Один всплеск процессора у спящей программы за это
        время начал бы отсчёт молчания заново.
        """
        idle = 0
        for _ in range(60):
            time.sleep(.4)  # Замер не чаще PROGRAM_PROBE, поэтому каждый проход видит новый.
            idle = idle + 1 if self.until(lambda run: run["activity"])["activity"]["programs"] is False else 0
            if idle == 2:
                self.probe_every(3600)
                return
        self.fail("Программа не затихла")

    def work_minutes(self, count):
        for number in range(count):
            # На занятой машине работа программы видна не в каждом замере, а молчанием
            # диспетчер считает десять минут подряд без неё.
            if number % 4 == 0:
                self.until(lambda run: run["activity"]["programs"])
            time.sleep(.1)
            self.minutes(1)

    def test_busy_command_is_long_but_alive(self):
        self.begin("КОМАНДА ЗАНЯТА")
        self.assertEqual(self.activity()["command"], "полный прогон тестов")
        self.work_minutes(14)
        self.assertEqual(self.alarms(), [])
        self.work_minutes(2)
        self.assertEqual((self.alarms(), self.activity()["mark"]), (["turn_long"], "long"))
        self.assertIn("Ход жив, её программы работают", self.request_run("status")["dispatch"]["events"][-1]["text"])
        self.assertNotIn("СЕКРЕТ", json.dumps(self.request_run("status"), ensure_ascii=False))

    def test_command_that_stopped_working_becomes_silent(self):
        self.begin("КОМАНДА ЗАНЯТА")
        self.work_minutes(16)
        (self.fake / "quiet").touch()
        self.settle()
        self.minutes(12)
        self.assertEqual((self.alarms(), self.activity()["mark"]), (["turn_long", "turn_silent"], "silent"))

    def test_idle_command_is_silent_in_spite_of_heartbeats(self):
        self.begin("КОМАНДА")
        self.settle()
        self.minutes(9)
        self.assertEqual(self.alarms(), [])
        self.minutes(3)
        self.assertEqual((self.alarms(), self.activity()["mark"]), (["turn_silent"], "silent"))
        self.assertEqual(self.state()["state"], "running", "ход не прерван")
        self.release()
        self.until(lambda run: run["state"] != "running")
        self.assertIsNone(self.activity())

    def stream(self, *events):
        """Действие по записанному потоку хода."""
        return claude_agent._turn_activity([{"written_at": f"2026-12-24T10:{index:02}:00Z", **event}
                                            for index, event in enumerate(events)])[0]

    @staticmethod
    def call(tool, name="Bash", **given):
        return {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tool, "name": name, "input": given}]}}

    @staticmethod
    def result(tool):
        return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool}]}}

    def test_background_command_is_the_same_between_waits(self):
        begun = [self.call("a", command="СЕКРЕТ", description="полный прогон"),
                 {"type": "system", "subtype": "task_started", "task_id": "t1", "tool_use_id": "a",
                  "description": "СЕКРЕТ"},
                 self.result("a"), self.call("b", "Yield")]
        waiting = self.stream(*begun)
        between = self.stream(*begun, self.result("b"))
        for found in (waiting, between, self.stream(*begun, self.result("b"), self.call("c", "Yield"))):
            self.assertEqual((found.command, found.text, found.since), ("t1", "полный прогон", waiting.since))
        ended = self.stream(*begun, self.result("b"), {"type": "system", "subtype": "task_notification", "task_id": "t1"})
        self.assertEqual(ended.command, "")

    def test_background_command_without_description(self):
        started = {"type": "system", "subtype": "task_started", "task_id": "t1",
                   "tool_use_id": "a", "description": "СЕКРЕТ"}
        for calls in ([], [self.call("a", command="СЕКРЕТ"), self.result("a")]):
            with self.subTest(origin=bool(calls)):
                self.assertEqual(self.stream(*calls, started, self.call("b", "Yield")).text,
                                 "выполняет фоновую команду")

    def test_command_without_description_is_not_quoted(self):
        self.assertEqual(self.stream(self.call("a", command="СЕКРЕТ")).text, "выполняет команду")
        self.assertEqual(self.stream(self.call("a", "mcp__СЕКРЕТ__run")).text, "использует инструмент")
        self.assertEqual(self.stream(self.call("a", "Read", file_path="СЕКРЕТ")).text, "инструмент Read")


if __name__ == "__main__":
    unittest.main()
