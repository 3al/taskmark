"""Исполнитель Claude Code: настоящие дочерние процессы, подставной только сам CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from backend.agents import LaunchFailed, Message, NotSent, Rejected
from backend.agents import claude as claude_agent
from backend.agents.claude import Claude
from backend.agents.claude_executor import ClaudeExecutor

FAKE = Path(__file__).with_name("fake_claude.py")
HOOK = Path(__file__).parents[1] / "templates/agentic/.claude/hooks/dispatch-chat.py"


def read_history(file):
    """Переписка, которую подставной Claude Code в этот момент может заменять: Windows тогда отказывает в чтении."""
    for attempt in range(10):
        try:
            return json.loads(file.read_text("utf-8"))
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(.02)


class ClaudeAgentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        self.home, self.cwd, self.root = (self.dir / name for name in ("home", "копия", "agents"))
        self.home.mkdir()
        self.cwd.mkdir()
        env = patch.dict(os.environ, {"FAKE_CLAUDE_HOME": str(self.home), "TASKMARK_AGENTS_DIR": str(self.root)})
        env.start()
        os.environ.pop("CLAUDE_CONFIG_DIR", None)  # Настоящие журналы запустившего тесты не читаются.
        self.addCleanup(env.stop)
        self.addCleanup(self.finish)
        self.claude = self.adapter()
        self.address = self.claude.open(self.cwd)

    def finish(self):
        (self.home / "release").touch()
        for holder in claude_agent._holders:
            holder.wait(10)

    def adapter(self, command=None):
        return Claude(self.root, command or [sys.executable, str(FAKE)])

    def send(self, text, mid=None, adapter=None, **fields):
        message = Message(mid or str(uuid4()), text, **fields)
        return message, (adapter or self.claude).send(self.address, message)

    def wait(self, check, seconds=15):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            value = check()
            if value:
                return value
            time.sleep(.05)
        self.fail("Состояние не наступило: " + repr(self.claude.snapshot(self.address)))

    def stage(self, message, *stages):
        def check():
            state = self.claude.snapshot(self.address).messages[message.id]
            return state if state.stage in stages else None
        return self.wait(check)

    def transcript(self):
        file = self.home / f"{self.address.session}.json"
        try:
            return read_history(file)
        except FileNotFoundError:
            return []

    def test_history_is_read_while_it_is_being_replaced(self):
        file = self.home / f"{self.address.session}.json"
        file.write_text('[{"text": "готово"}]', encoding="utf-8")
        with patch.object(Path, "read_text", side_effect=[PermissionError, PermissionError, '[{"text": "готово"}]']):
            self.assertEqual(self.transcript(), [{"text": "готово"}])
        with patch.object(Path, "read_text", side_effect=PermissionError("нет прав")), self.assertRaises(PermissionError):
            self.transcript()

    def hook(self, mode, event="", background=False, code=0, **payload):
        body = {"session_id": self.address.session, "hook_event_name": event, **payload}
        process = subprocess.Popen([sys.executable, str(HOOK), mode], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env={**os.environ, "CLAUDE_PID": str(os.getpid())})
        self.addCleanup(lambda: (process.poll() is None and process.kill(), process.wait(),
                                 process.stdout.close(), process.stderr.close()))
        process.stdin.write(json.dumps(body).encode())
        process.stdin.close()
        process.stdin = None
        if background:
            return process
        self.assertEqual(process.wait(10), code)
        return process.stderr.read().decode("utf-8")

    def test_suite_ignores_the_turn_of_its_own_session(self):
        code = "import os, tests; print(os.environ.get('TASKMARK_AGENT_TURN'))"
        done = subprocess.run([sys.executable, "-c", code], cwd=FAKE.parents[1], capture_output=True,
                              text=True, env={**os.environ, "TASKMARK_AGENT_TURN": "ход-исполнителя"})
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "None"), done.stderr)

    def test_messages_continue_one_session_in_one_folder(self):
        first, sent = self.send('Начни "работу" → сейчас\nвторая строка')
        self.assertEqual(sent.outcome, "accepted")
        self.assertEqual(self.stage(first, "done").answer, "ответ 1")
        for number, text in ((2, "Ответ: синий"), (3, "Возврат с проверки")):
            message, _ = self.send(text, model="opus", effort="high")
            state = self.stage(message, "done")
            self.assertEqual((state.answer, state.model), (f"ответ {number}", "claude-opus-5-6"))
        history = self.transcript()
        self.assertEqual([item["text"] for item in history],
                         [first.text, "Ответ: синий", "Возврат с проверки"])
        self.assertEqual({Path(item["cwd"]).resolve() for item in history}, {self.cwd})
        self.assertIn("opus", history[-1]["args"])
        self.assertEqual(self.claude.snapshot(self.address).state, "idle")

    def test_work_survives_taskmark_restart(self):
        mid = str(uuid4())
        code = ("import sys; from pathlib import Path; from backend.agents import Address, Message; "
                "from backend.agents.claude import Claude; a = sys.argv; "
                "c = Claude(Path(a[1]), [sys.executable, a[2]]); "
                "print(c.send(Address('claude', c.connection, a[3], Path(a[4])), Message(a[5], 'РАБОТАЙ')).outcome, flush=True); "
                "sys.stdin.read()")
        parent = subprocess.Popen([sys.executable, "-c", code, str(self.root), str(FAKE), self.address.session,
                                   str(self.cwd), mid], cwd=FAKE.parents[1], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.assertEqual(parent.stdout.readline().strip(), b"accepted")
        self.stage(Message(mid, ""), "running")
        parent.kill()
        parent.communicate()
        restarted = self.claude = self.adapter()
        self.assertEqual(restarted.snapshot(self.address).state, "working")
        (self.home / "release").touch()
        self.assertEqual(self.stage(Message(mid, ""), "done").answer, "ответ 1")

    def test_interrupted_work_is_not_reported_as_done(self):
        message, _ = self.send("ОБРЫВ")
        self.stage(message, "interrupted")
        self.assertEqual(self.send("ОБРЫВ", message.id)[1].outcome, "accepted")
        time.sleep(.3)
        self.assertEqual(self.stage(message, "interrupted").stage, "interrupted")
        self.assertEqual(len(self.transcript()), 1)
        following, _ = self.send("Продолжи с сохранённого шага")
        self.assertEqual(self.stage(following, "done").answer, "ответ 2")

    def test_repeated_request_runs_once_and_other_message_waits(self):
        message, _ = self.send("РАБОТАЙ")
        self.stage(message, "running")
        self.assertEqual(self.send("РАБОТАЙ", message.id)[1].outcome, "accepted")
        other, sent = self.send("Другое")
        self.assertEqual((sent.outcome, sent.reason), ("not_sent", "busy"))
        (self.home / "release").touch()
        self.stage(message, "done")
        self.assertEqual(self.send("РАБОТАЙ", message.id)[1].outcome, "accepted")
        self.assertEqual(self.send("подмена", message.id)[1].outcome, "rejected")
        self.assertEqual(self.send(other.text, other.id)[1].outcome, "accepted")
        self.stage(other, "done")
        self.assertEqual(len(self.transcript()), 2)

    def test_lost_stream_is_checked_with_the_same_id(self):
        message, _ = self.send("Первое")
        self.stage(message, "done")
        self.finish()  # Держатель ещё мог дочитывать поток.
        for file in self.root.rglob("out.jsonl"):
            file.write_text(json.dumps({"type": "command_lifecycle", "command_uuid": message.id,
                                        "state": "started"}) + "\n")
        self.assertEqual(self.stage(message, "unknown").stage, "unknown")
        self.assertEqual(self.send("Первое", message.id)[1].outcome, "accepted")
        self.stage(message, "interrupted")
        self.assertEqual(len(self.transcript()), 1)

    def test_denial_limit_and_failed_launch_have_reasons(self):
        denied, _ = self.send("ОТКАЗ")
        state = self.stage(denied, "done")
        self.assertEqual(state.denied, ("Bash",))
        limited, _ = self.send("ЛИМИТ")
        state = self.stage(limited, "failed")
        self.assertEqual((state.reason, state.resets_at), ("limit", 4102444800))
        broken, _ = self.send("НЕ_ЗАПУСТИЛСЯ")
        state = self.stage(broken, "not_started")
        self.assertIn("Команда запуска недоступна", state.detail)
        time.sleep(.3)
        self.assertEqual(len(self.transcript()), 2)
        (self.home / "fixed").touch()
        self.assertEqual(self.send(broken.text, broken.id)[1].outcome, "accepted")
        self.stage(broken, "done")

    def test_missing_launch_command_has_no_fallback(self):
        adapter = self.adapter([str(self.dir / "нет-такой-команды")])
        with patch("shutil.which", side_effect=lambda name, **_: None if "нет" in name else sys.executable):
            self.assertIn("нет-такой-команды", adapter.check(self.cwd))
            _, sent = self.send("Начни", adapter=adapter)
        self.assertEqual((sent.outcome, sent.reason), ("not_sent", "launch"))
        self.assertEqual(self.transcript(), [])

    def test_executor_does_not_inherit_another_chat(self):
        foreign = {"CODEX_THREAD_ID": "lead", "CLAUDE_CODE_SESSION_ID": "lead", "CLAUDECODE": "1",
                   "TASKMARK_EXECUTOR": "codex:чужой", "CLAUDE_CONFIG_DIR": "личный профиль"}
        with patch.dict(os.environ, foreign):
            message, _ = self.send("Начни")
            self.stage(message, "done")
        env = self.transcript()[0]["env"]
        self.assertFalse({"CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE"} & env.keys())
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], "личный профиль")
        self.assertEqual(env["TASKMARK_EXECUTOR"], f"claude:{self.address.session}")

    @unittest.skipUnless(os.name == "nt", "окно консоли создаёт только Windows")
    def test_background_work_opens_no_console_window(self):
        import ctypes
        from ctypes import wintypes

        user, seen = ctypes.WinDLL("user32"), set()

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(window, _):
            if user.IsWindowVisible(window):
                name, title = ctypes.create_unicode_buffer(64), ctypes.create_unicode_buffer(260)
                user.GetClassNameW(window, name, 64)
                user.GetWindowTextW(window, title, 260)
                if name.value == "ConsoleWindowClass" and Path(title.value).name.startswith("python"):
                    seen.add(window)
            return True

        user.EnumWindows(visit, 0)
        before = set(seen)
        message, _ = self.send("Начни")
        end = time.monotonic() + 15
        while self.claude.snapshot(self.address).messages[message.id].stage != "done":
            self.assertLess(time.monotonic(), end)
            user.EnumWindows(visit, 0)
        self.assertEqual(seen - before, set())

    def test_stop_ends_only_the_named_work(self):
        message, _ = self.send("РАБОТАЙ")
        self.stage(message, "running")
        self.assertEqual(self.claude.stop(self.address, str(uuid4())), "not_running")
        self.assertEqual(self.claude.snapshot(self.address).state, "working")
        self.assertEqual(self.claude.stop(self.address, message.id), "stopped")
        self.assertEqual(self.stage(message, "interrupted").reason, "stopped")
        self.assertEqual(self.claude.stop(self.address, message.id), "not_running")

    def test_board_answer_is_the_same_user_message_with_chat_open_or_closed(self):
        first, _ = self.send("Задай вопрос")
        self.stage(first, "done")
        for number, source in ((2, "resume"), (3, None)):
            self.hook("event", "SessionStart", source="resume") if source else self.hook("event", "SessionEnd")
            answer, sent = self.send("Да, согласую сценарии")
            self.assertEqual(sent.outcome, "accepted")
            self.assertEqual(self.stage(answer, "done").answer, f"ответ {number}")
        self.assertEqual([item["text"] for item in self.transcript()[1:]], ["Да, согласую сценарии"] * 2)

    def test_board_answer_waits_for_the_turn_in_open_chat(self):
        self.hook("event", "SessionStart", source="startup")
        self.hook("event", "UserPromptSubmit", prompt="вопрос человека", prompt_id="p1")
        self.assertEqual(self.claude.snapshot(self.address).state, "working")
        answer, sent = self.send("Ответ с доски")
        self.assertEqual((sent.outcome, sent.reason), ("not_sent", "busy"))
        self.hook("event", "Stop", prompt_id="p1")
        self.assertEqual(self.claude.snapshot(self.address).state, "idle")
        self.assertEqual(self.send(answer.text, answer.id)[1].outcome, "accepted")

    def test_window_opened_while_finished_work_exits_is_not_outdated(self):
        """Ответ уже в переписке, а процесс ещё закрывается: окно открыли с полной перепиской."""
        (self.home / "slow_exit").touch()
        first, _ = self.send("Задай вопрос")
        self.stage(first, "done")
        self.hook("event", "SessionStart", source="resume")
        self.hook("event", "UserPromptSubmit", prompt="сразу", prompt_id="p1")
        self.hook("event", "Stop", prompt_id="p1")
        self.finish()
        self.hook("event", "UserPromptSubmit", prompt="позже", prompt_id="p2")
        self.assertEqual(self.claude.snapshot(self.address).state, "working")

    def test_open_window_does_not_continue_an_outdated_conversation(self):
        first, _ = self.send("Задай вопрос")
        self.stage(first, "done")
        self.hook("event", "SessionStart", source="resume")
        event, _ = self.send("Уведомление", origin="system")
        waiter = self.hook("wait", "UserPromptSubmit", background=True)
        self.assertEqual(waiter.wait(10), 2)
        self.hook("event", "UserPromptSubmit", prompt=f"[taskmark:{event.id}]", prompt_id="p1")
        self.hook("event", "Stop", prompt_id="p1")
        answer, _ = self.send("РАБОТАЙ")
        self.stage(answer, "running")
        self.assertIn("работает", self.hook("event", "UserPromptSubmit", prompt="ещё", prompt_id="p2", code=2))
        (self.home / "release").touch()
        self.stage(answer, "done")
        self.assertEqual(self.claude.snapshot(self.address).state, "idle")
        self.assertIn(f"/resume {self.address.session}",
                      self.hook("event", "UserPromptSubmit", prompt="ещё", prompt_id="p3", code=2))
        self.assertEqual(self.claude.snapshot(self.address).state, "idle")
        self.hook("event", "SessionStart", source="resume")
        self.hook("event", "UserPromptSubmit", prompt="ещё", prompt_id="p4")
        self.assertEqual(self.claude.snapshot(self.address).state, "working")

    def test_event_wakes_idle_chat_and_is_confirmed_by_the_chat(self):
        self.hook("event", "SessionStart", source="startup")
        self.hook("event", "UserPromptSubmit", prompt="работа", prompt_id="p1")
        event, sent = self.send("Исполнитель сдал работу", origin="system")
        self.assertEqual(sent.outcome, "accepted")
        waiter = self.hook("wait", "Stop", background=True)
        time.sleep(.8)
        self.assertIsNone(waiter.poll(), "занятый чат прерван")
        self.hook("event", "Stop", prompt_id="p1")
        self.assertEqual(waiter.wait(10), 2)
        text = waiter.stderr.read().decode("utf-8")
        self.assertIn(event.text, text)
        self.assertEqual(self.claude.snapshot(self.address).messages[event.id].stage, "accepted")
        self.hook("event", "UserPromptSubmit", prompt=text, prompt_id="p2")
        self.assertEqual(self.claude.snapshot(self.address).messages[event.id].stage, "running")
        self.hook("event", "Stop", prompt_id="p2", last_assistant_message="Сообщил", model="claude-test")
        state = self.claude.snapshot(self.address).messages[event.id]
        self.assertEqual((state.stage, state.answer), ("done", "Сообщил"))

    def test_event_returns_to_inbox_when_chat_closes_before_showing_it(self):
        self.hook("event", "SessionStart", source="startup")
        event, _ = self.send("Исполнитель задал вопрос", origin="system")
        self.assertEqual(self.hook("wait", "Stop", background=True).wait(10), 2)
        self.hook("event", "SessionEnd", reason="other")
        waiter = self.hook("wait", "SessionStart", background=True)
        self.assertEqual(waiter.wait(10), 0)
        self.hook("event", "SessionStart", source="resume")
        waiter = self.hook("wait", "SessionStart", background=True)
        self.assertEqual(waiter.wait(10), 2)
        self.assertIn(event.text, waiter.stderr.read().decode("utf-8"))

    def test_waiter_stops_with_chat_and_ignores_unknown_sessions(self):
        self.hook("event", "SessionStart", source="startup")
        first = self.hook("wait", "SessionStart", background=True)
        time.sleep(.5)
        second = self.hook("wait", "Stop", background=True)
        self.assertEqual(first.wait(10), 0)
        self.assertIsNone(second.poll())
        self.hook("event", "SessionEnd", reason="other")
        self.assertEqual(second.wait(10), 0)
        self.hook("event", "SessionStart", source="startup", session_id=str(uuid4()))
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def executor(self):
        agent = ClaudeExecutor(self.claude)
        session = agent.start_session(self.cwd)
        self.address = self.claude.open(self.cwd, session)
        (self.root / session / "created").unlink()  # open() считает переданную сессию уже созданной.
        return agent, session

    def turn(self, agent, session, state):
        def check():
            turn = agent.read(session).latest
            return turn if turn.state == state else None
        return self.wait(check)

    def test_executor_finds_its_turn_and_repeats_nothing(self):
        agent, session = self.executor()
        self.assertEqual(agent.read(session).turns, ())
        first = agent.send(session, "РАБОТАЙ")
        self.assertEqual(self.turn(agent, session, "running").id, first)
        self.assertEqual(agent.send(session, "РАБОТАЙ"), first)
        with self.assertRaises(NotSent):
            agent.send(session, "Ответ")
        (self.home / "release").touch()
        self.turn(agent, session, "completed")
        second = agent.send(session, "Ответ")
        self.turn(agent, session, "completed")
        restarted = ClaudeExecutor(self.adapter()).read(session)
        self.assertEqual([turn.id for turn in restarted.turns], [first, second])
        self.assertEqual(restarted.input_turn("РАБОТАЙ").id, first)
        self.assertIsNone(restarted.input_turn("Не отправлялось"))
        self.assertEqual((restarted.state, restarted.cwd, restarted.model[0]), ("idle", self.cwd, "claude-test"))
        self.assertEqual(len(self.transcript()), 2)

    def test_executor_reports_why_work_stopped(self):
        agent, session = self.executor()
        agent.send(session, "ОБРЫВ")
        self.turn(agent, session, "interrupted")
        agent.send(session, "ОТКАЗ")
        turn = self.turn(agent, session, "completed")
        self.assertTrue(turn.declined)
        self.assertIn("Bash", turn.cause)
        agent.send(session, "ЛИМИТ")
        turn = self.turn(agent, session, "failed")
        self.assertTrue(turn.limit)
        reset, scope, detail = agent.limit(turn, time.time())
        self.assertGreater(reset, 4102444800)
        self.assertEqual(agent.check_limit(scope, reset), (True, None, scope))
        self.assertIn(time.strftime("%d.%m.%Y %H:%M", time.localtime(4102444800)), detail)
        agent.send(session, "НЕ_ЗАПУСТИЛСЯ")
        self.wait(lambda: "Команда запуска недоступна" in agent.read(session).latest.cause)
        self.assertEqual(agent.read(session).latest.state, "failed")

    def test_executor_message_waits_for_the_turn_in_open_chat_and_gets_an_answer(self):
        agent, session = self.executor()
        self.hook("event", "SessionStart", source="startup")
        self.hook("event", "UserPromptSubmit", prompt="Вопрос из окна", prompt_id="p1")
        first = self.turn(agent, session, "running").id
        message = {"id": "m1", "text": "Как дела?", "consultation": 0}
        with self.assertRaises(NotSent):
            agent.send_message(session, message, first)
        self.hook("event", "Stop", prompt_id="p1")
        self.turn(agent, session, "completed")
        mid = agent.send_message(session, message)
        turn = self.turn(agent, session, "completed")
        snapshot = agent.read(session)
        self.assertEqual(snapshot.message_turn(message, None), mid)
        self.assertIsNone(snapshot.message_turn(message, first))
        self.assertEqual(snapshot.message_output(turn, message, [message]), [("message_answer", mid, "ответ 1")])

    def test_added_message_is_not_sent_twice(self):
        work, _ = self.send("РАБОТАЙ")
        self.stage(work, "running")
        extra = Message(str(uuid4()), "Дополнение")
        self.wait(lambda: self.claude.add(self.address, work.id, extra))
        self.assertTrue(self.adapter().add(self.address, work.id, extra))
        (self.home / "step").touch()
        self.wait(lambda: self.claude.added(self.address, work.id)[extra.id].state == "accepted")
        self.assertTrue(self.claude.add(self.address, work.id, extra))
        (self.home / "release").touch()
        self.stage(work, "done")
        self.assertEqual(self.transcript()[0]["added"], ["Дополнение"])

    def test_read_only_turn_without_the_option_changes_nothing(self):
        self.stage(self.send("Работа")[0], "done")
        self.wait(lambda: self.claude.snapshot(self.address).state == "idle")
        (self.home / "no_tools_option").touch()
        question, _ = self.send("Вопрос", read_only=True)
        state = self.stage(question, "failed")
        self.assertEqual(state.reason, "read_only")
        self.assertIn("--tools", state.detail)
        self.assertEqual(len(self.transcript()), 1)

    def test_unavailable_probe_is_not_repeated_at_once(self):
        def outcome():
            result = self.claude.probe_read_only()[0]
            return result if result != "checking" else None
        (self.home / "offline").write_text("Нет сети", "utf-8")
        self.assertEqual(self.wait(outcome), "unavailable")
        (self.home / "offline").unlink()
        self.assertEqual(self.claude.probe_read_only()[0], "unavailable")
        self.claude._probe_after = 0
        self.assertEqual(self.wait(outcome), "confirmed")
        self.assertEqual((self.home / "probes").read_text("utf-8"), "/cost\n")

    def test_work_finished_in_open_chat_replaces_the_interrupted_turn(self):
        agent, session = self.executor()
        agent.send(session, "ОБРЫВ")
        self.turn(agent, session, "interrupted")
        self.hook("event", "SessionStart", source="resume")
        self.hook("event", "UserPromptSubmit", prompt="продолжай", prompt_id="p1")
        chat = self.turn(agent, session, "running")
        self.assertEqual(agent.read(session).state, "working")
        with self.assertRaises(Rejected):
            agent.interrupt(session, chat.id)
        self.hook("event", "Stop", prompt_id="p1", last_assistant_message="Готово")
        self.assertEqual(self.turn(agent, session, "completed").id, chat.id)
        self.hook("event", "UserPromptSubmit", prompt="ещё", prompt_id="p2")
        self.hook("event", "SessionEnd", reason="other")
        self.turn(agent, session, "interrupted")

    def test_executor_uses_personal_launch_command(self):
        with patch("backend.config.launch_command", return_value=[str(self.dir / "нет-команды")]):
            with self.assertRaisesRegex(LaunchFailed, "нет-команды"):
                ClaudeExecutor(Claude(self.root)).start_session(self.cwd)
        with self.assertRaises(Rejected):
            ClaudeExecutor(self.claude).read(str(uuid4()))


if __name__ == "__main__":
    unittest.main()
