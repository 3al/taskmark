"""Расход ходов исполнителей в базе диспетчера и фактический уровень рассуждений в подписях участников."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from backend import app as api, dispatch, dispatch_usage
from backend.agents.codex import CodexAgent
from backend.agents.journal import LastRecord
from tests import test_dispatch, test_dispatch_claude, test_dispatch_model

Base = test_dispatch.DispatchTest
Claude = test_dispatch_claude.ClaudeDispatchTest
Model = test_dispatch_model.ModelTest
SECRET = "СЕКРЕТ D:/личное/ключ.txt"


def counts(total):
    return {"input_tokens": total - 10, "cached_input_tokens": 5, "output_tokens": 10, "total_tokens": total}


class Rollout:
    """Файл сессии Codex 0.180.0, как его пишет сама служба."""

    def __init__(self, home, session, number=1, **meta):
        folder = home / "sessions/2026/12/29"
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / f"rollout-2026-12-29T10-00-{number:02}-{session}.jsonl"
        self.total = 0
        self.write("session_meta", id=session, cli_version="0.180.0", cwd=SECRET, base_instructions={"text": SECRET}, **meta)

    def write(self, kind, **payload):
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"timestamp": "2099-12-29T10:00:00.000Z", "type": kind, "payload": payload},
                                  ensure_ascii=False) + "\n")

    def begin(self, turn, model="gpt-6.2-sol", effort="high", started=4102444800, **extra):
        self.write("event_msg", type="task_started", turn_id=turn, started_at=started, model_context_window=475000, **extra)
        self.write("turn_context", turn_id=turn, model=model, effort=effort, cwd=SECRET, **extra)

    def spend(self, turn, *responses, limits=None, **extra):
        self.write("response_item", type="message", content=[{"type": "output_text", "text": SECRET}])
        spent = 0
        for used, tokens in enumerate(responses, 1):
            spent, self.total = spent + tokens, self.total + tokens
            self.write("token_usage_record", turn_id=turn, usage=counts(tokens), turn_token_usage=counts(spent),
                       thread_token_usage=counts(self.total), **extra)
            self.write("event_msg", type="token_count", rate_limits=limits or {
                "limit_id": "codex", "primary": {"used_percent": used * 10.0, "window_minutes": 300, "resets_at": 4102444800},
                "secondary": None, "credits": {"balance": "0"}})

    def end(self, turn, kind="task_complete", error=None, **extra):
        self.write("event_msg", type=kind, turn_id=turn, completed_at=4102444900, error=error,
                   last_agent_message=SECRET, **extra)


class UsageTest(unittest.TestCase):
    project, write_trust, task, git = Base.project, Base.write_trust, Base.task, Base.git
    request_run, enable, state = Base.request_run, Base.enable, Base.state
    run_script, send_reply, send_message = Base.run_script, Base.send_reply, Base.send_message
    become_old = staticmethod(Base.become_old)
    finish, release, until, transcript = Claude.finish, Claude.release, Claude.until, Claude.transcript
    hook, lead = Claude.hook, Claude.lead
    setUp, start, command = Model.setUp, Model.start, Model.command
    answer, deliver = Model.answer, Model.deliver

    def restart(self):
        test_dispatch_model.ModelTest.restart(self)
        self.collector = dispatch_usage.Collector(dispatch.Store(self.path), self.worker.agents)

    def collect(self):
        while self.collector.step():
            pass
        return self.rows()

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            found = [dict(row) for row in db.execute("SELECT * FROM dispatch_turn_usage ORDER BY started_at, rowid")]
        self.assertNotIn("СЕКРЕТ", json.dumps(found, ensure_ascii=False))
        for row in found:
            for key in ("tokens", "models", "session_tokens", "context", "limits"):
                row[key] = json.loads(row[key]) if row[key] else None
        return found

    def sessions(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT session_id, turns, skipped, problem FROM dispatch_usage_sessions ORDER BY rowid").fetchall()

    def codex_run(self):
        """Поручение Codex и файл его сессии."""
        run = self.start("codex")
        rollout = Rollout(self.codex_home, run["session_id"])
        self.codex.threads[run["session_id"]]["path"] = str(rollout.path)
        return run, rollout

    def label(self, role="executor"):
        self.worker.tick()
        self.worker.observe_leads()
        [run] = api.api_dispatch_overview()["projects"][0]["runs"]
        return next(person["label"] for person in run["participants"] if person["role"] == role)

    def test_claude_turns_keep_their_own_model_level_and_usage(self):
        (self.fake / "helper").touch()
        run = self.start("claude", "--model", "opus", "--effort", "high")
        self.until(lambda run: run["state"] == "idle")
        [first] = self.collect()
        self.assertEqual((first["run_id"], first["harness"], first["turn_id"], first["outcome"], first["version"]),
                         (run["run_id"], "claude", self.state()["turn_id"], "completed", "2.1.354"))
        self.assertEqual((first["model"], first["effort"], first["source"], first["nested"], first["consultation"]),
                         ("claude-opus-5-6", "high", "result.usage", 1, 0))
        self.assertLessEqual(first["started_at"], first["ended_at"])
        usage = {"input_tokens": 2, "cache_read_input_tokens": 100, "output_tokens": 40}
        self.assertEqual((first["tokens"], first["context"]), ([usage], {"iterations": usage, "contextWindow": 200000}))
        self.assertEqual([window["unifiedWindows"]["five_hour"] for window in first["limits"]],
                         [{"utilization": used, "resetsAt": 4102444800} for used in (.1, .25)])
        self.assertEqual(first["models"][0]["claude-haiku-5-5"], {"inputTokens": 7, "outputTokens": 9})

        self.command("resume", "TASK-042", "--model", "sonnet", "--effort", "medium", "--request-id", "r1")
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "idle")
        self.deliver(run["session_id"])
        self.send_message(self.until(lambda run: run["consultation"]))
        self.until(lambda run: any("ответ 3" in str(item) for item in run["dialogue"]))
        rows = self.collect()
        self.assertEqual([(row["model"], row["effort"], row["consultation"]) for row in rows], [
            ("claude-opus-5-6", "high", 0), ("claude-sonnet-5-6", "medium", 0), ("claude-sonnet-5-6", "medium", 1)])
        for name in ("inputTokens", "outputTokens"):
            self.assertEqual(rows[-1]["session_tokens"]["claude-sonnet-5-6"][name],
                             sum(row["models"][0]["claude-sonnet-5-6"][name] for row in rows[1:]))
        self.restart()
        with dispatch.store.connection() as db:
            db.execute("DELETE FROM dispatch_usage_sessions")  # Прошлое собирается ещё раз.
        self.assertEqual(self.collect(), rows)

    def test_interrupted_claude_turn_takes_answers_from_the_journal(self):
        (self.fake / "hold").touch()
        self.start("claude")
        run = self.until(lambda run: (run["activity"] or {}).get("command"))
        self.assertEqual(self.collect(), [])
        self.worker.agents["claude"].interrupt(run["session_id"], run["turn_id"])
        self.until(lambda run: run["state"] not in {"running", "reconcile"})
        [row] = self.collect()
        self.assertEqual((row["outcome"], row["source"], row["session_tokens"]), ("interrupted", "message.usage", None))
        self.assertEqual(row["tokens"], [{"input_tokens": 2, "cache_read_input_tokens": 100, "output_tokens": 40}])

    def test_turn_in_an_open_window_is_kept_without_usage(self):
        """Человек продолжил сессию исполнителя сам: расход такого хода среда не называет."""
        run = self.start("claude")
        self.until(lambda run: run["state"] == "idle")
        self.hook("event", "SessionStart", source="resume")
        self.hook("event", "UserPromptSubmit", prompt=SECRET)
        self.hook("event", "Stop", model="claude-opus-5-6", effort={"level": "high"}, last_assistant_message=SECRET)
        row = self.collect()[-1]
        self.assertEqual((row["run_id"], row["outcome"], row["model"], row["effort"], row["tokens"], row["source"]),
                         (run["run_id"], "completed", "claude-opus-5-6", "high", None, None))

    def test_codex_turns_and_nested_agents_are_separate(self):
        run, rollout = self.codex_run()
        rollout.begin("first")
        rollout.spend("first", 100, 200, limits=None)
        nested = Rollout(self.codex_home, "guard", 2, parent_thread_id=run["session_id"], source={"subagent": {"other": "guardian"}})
        nested.begin("check", "codex-auto-review", "low", root_turn_id="first")
        nested.spend("check", 50, root_turn_id="first")
        nested.end("check", root_turn_id="first")
        Rollout(self.codex_home, "stranger", 3, parent_thread_id="other").begin("foreign")
        rollout.end("first")
        rollout.begin("second", "gpt-6.3-astra", "low")
        rollout.spend("second", 300)
        rollout.end("second", error={"message": SECRET, "codex_error_info": "usage_limit_exceeded"})
        self.answer()
        self.until(lambda run: run["state"] == "idle")
        rows = {row["turn_id"]: row for row in self.collect()}
        self.assertEqual({turn: (row["model"], row["effort"], row["outcome"], row["agent"], row["parent_turn"], row["run_id"])
                          for turn, row in rows.items()}, {
            "first": ("gpt-6.2-sol", "high", "completed", None, None, run["run_id"]),
            "second": ("gpt-6.3-astra", "low", "limit", None, None, run["run_id"]),
            "check": ("codex-auto-review", "low", "completed", "guardian", "first", run["run_id"])})
        first = rows["first"]
        self.assertEqual((first["tokens"], first["source"]), ([counts(300)], "token_usage_record.turn_token_usage"))
        self.assertEqual(first["context"], {"model_context_window": 475000, "usage": counts(200)})
        self.assertEqual([item["primary"]["used_percent"] for item in first["limits"]], [10, 20])
        self.assertEqual((first["started_at"], first["ended_at"], first["version"]), (4102444800, 4102444900, "0.180.0"))
        self.assertEqual(sum(rows[turn]["tokens"][0]["total_tokens"] for turn in ("first", "second")),
                         rows["second"]["session_tokens"]["total_tokens"])

    def test_chat_that_works_itself_is_not_collected(self):
        """Чат забрал задачу себе: дальше в его сессии идёт и посторонняя переписка."""
        run, rollout = self.codex_run()
        for number, turn in enumerate(("first", "own")):
            rollout.begin(turn, started=1000 + number * 1000)
            rollout.spend(turn, 100)
            rollout.end(turn)
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_events SET occurred_at = '1970-01-01T00:16:00+00:00' WHERE kind = 'launch'")
            db.execute("UPDATE dispatch_runs SET state = 'ready'")
            other = db.execute("""
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, request, state, session_id, kind)
                VALUES (?, 'TASK-042', '', 'codex', '', 'ready', ?, 'local')
            """, (str(self.tasks), run["session_id"])).lastrowid
        with dispatch.store.connection() as db:  # У прежних поручений даты выдачи нет, границей служит ход.
            db.execute("UPDATE dispatch_runs SET turn_id = 'own' WHERE id = ?", (other,))
        self.assertEqual([row["turn_id"] for row in self.collect()], ["first"])
        self.assertEqual(self.sessions(), [(run["session_id"], 1, 1, None)])

    def test_foreign_text_and_changed_fields_do_not_reach_the_base(self):
        strange = {"input_tokens": 7, "note": SECRET, SECRET: 5, "flag": True, "list": [SECRET], "output_tokens": SECRET,
                   "inner": {"path": SECRET, "count": 3}}
        clean = {"input_tokens": 7, "inner": {"count": 3}}
        (self.fake / "changed").write_text(json.dumps({"usage": strange, "modelUsage": {SECRET: strange, "m": strange},
                                                       "model_usage_since_last_result": SECRET, "subagent_stats": None}), "utf-8")
        (self.fake / "limits").write_text(json.dumps(strange), "utf-8")
        self.start("claude")
        self.until(lambda run: run["state"] == "idle")
        [row] = self.collect()
        self.assertEqual((row["tokens"], row["session_tokens"], row["limits"]), ([clean], {"m": clean}, [clean, clean]))
        self.assertEqual((row["models"], row["nested"], row["effort"]), (None, None, None))

        self.command("replace", "TASK-042", "--executor", "codex", "--request-id", "r1")
        run = self.until(lambda run: run["harness"] == "codex" and run["turn_id"])
        rollout = Rollout(self.codex_home, run["session_id"], source=SECRET)
        rollout.write("turn_context", turn_id="first", model=[SECRET], effort=SECRET)
        rollout.write("token_usage_record", turn_id="first", usage=None, turn_token_usage=strange)
        rollout.write("event_msg", type="token_count", rate_limits=strange)
        rollout.write("event_msg", type="task_complete", turn_id="first", completed_at=SECRET, error=SECRET)
        with rollout.path.open("ab") as file:
            file.write(b'[]\n"task_complete"\n{"type": "event_msg", "payload": "task_complete"}\n{"token_count')
        self.answer()
        self.until(lambda run: run["state"] == "idle")
        row = self.collect()[-1]
        self.assertEqual((row["harness"], row["tokens"], row["limits"], row["context"]), ("codex", [clean], [clean], None))
        self.assertEqual((row["model"], row["effort"], row["outcome"]), (None, None, "failed"))

    def test_unreadable_files_leave_the_work_alone(self):
        run = self.start("codex")
        self.answer()
        self.until(lambda run: run["state"] == "idle")
        self.assertEqual(self.collect(), [])
        self.assertEqual(self.sessions(), [(run["session_id"], 0, 0, "missing")])
        rollout = Rollout(self.codex_home, run["session_id"])
        with patch.object(CodexAgent, "usage", side_effect=KeyError(SECRET)):
            self.assertEqual(self.collect(), [])
        self.assertEqual(self.sessions(), [(run["session_id"], 0, 0, "KeyError")])
        self.deliver(run["session_id"])
        with patch.object(CodexAgent, "usage", side_effect=PermissionError(SECRET)):  # Файл занят, хотя ходов больше не будет.
            dispatch.store.update(run["run_id"], state="closed")
            self.restart()
            self.assertEqual(self.collect(), [])
        self.restart()
        rollout.begin("first")
        rollout.end("first")
        self.assertEqual([(row["model"], row["tokens"]) for row in self.collect()], [("gpt-6.2-sol", None)])

    def test_previous_base_is_kept_and_past_work_is_collected(self):
        run, rollout = self.codex_run()
        rollout.begin("first")
        rollout.spend("first", 100)
        rollout.end("first")
        self.answer()
        self.until(lambda run: run["state"] == "idle")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                INSERT INTO dispatch_runs (tasks_dir, task_id, cwd, harness, request, state, session_id)
                VALUES (?, 'TASK-041', '', 'codex', '', 'closed', 'gone')
            """, (str(self.tasks),))
            db.execute("DROP TRIGGER dispatch_usage_again")
            db.execute("DROP TABLE dispatch_turn_usage")
            db.execute("DROP TABLE dispatch_usage_sessions")
            self.become_old(db, 25)
            before = db.execute("SELECT * FROM dispatch_runs").fetchall(), db.execute("SELECT * FROM dispatch_events").fetchall()
        rows = self.collect()
        self.assertEqual([(row["turn_id"], row["tokens"]) for row in rows], [("first", [counts(100)])])
        self.assertEqual(sorted(self.sessions()), [("gone", 0, 0, "missing"), (run["session_id"], 1, 0, None)])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual((db.execute("SELECT * FROM dispatch_runs").fetchall(),
                              db.execute("SELECT * FROM dispatch_events").fetchall()), before)

    def test_resumed_work_is_collected_after_the_session_was_closed(self):
        run, rollout = self.codex_run()
        rollout.begin("first")
        rollout.end("first")
        dispatch.store.update(run["run_id"], state="failed")
        self.assertEqual(len(self.collect()), 1)
        rollout.begin("second")
        rollout.end("second")
        self.assertEqual(len(self.collect()), 1)  # Закрытые поручения не перечитываются.
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET state = 'running'")
        self.assertEqual(len(self.collect()), 1)  # Ход идёт.
        with dispatch.store.connection() as db:
            db.execute("UPDATE dispatch_runs SET state = 'ready'")
        self.assertEqual(len(self.collect()), 2)

    def test_claude_executor_label_follows_the_actual_level(self):
        (self.fake / "effort").write_text("medium", "utf-8")
        run = self.start("claude", "--model", "opus")
        self.until(lambda run: run["state"] == "idle")
        self.assertEqual(self.label(), "Claude Code · Opus 5.6 · Medium")
        journal = self.fake / "projects/copy" / f"{run['session_id']}.jsonl"
        answer = json.loads(journal.read_text("utf-8").splitlines()[-1])
        with journal.open("a", encoding="utf-8") as file:
            for changes in ({"effort": "low"}, {"effort": "max", "isSidechain": True}, {"type": "user", "effort": "max"}):
                file.write(json.dumps({**answer, **changes}) + "\n")
        self.assertEqual(self.label(), "Claude Code · Opus 5.6 · Low")
        self.command("resume", "TASK-042", "--effort", "high", "--request-id", "r1")
        self.until(lambda run: len(self.transcript()) == 2 and run["state"] == "idle")
        with journal.open("a", encoding="utf-8") as file:
            file.write(json.dumps({**json.loads(journal.read_text("utf-8").splitlines()[-1]), "effort": "medium"}) + "\n")
        self.assertEqual(self.label(), "Claude Code · Opus 5.6 · Medium (выбрано: High)")

    def test_changed_level_is_confirmed_only_by_the_new_turn(self):
        """Ответ уже виден в потоке, а в журнале ещё прошлый ход: прежний уровень новому не приписывается."""
        run = self.start("claude", "--model", "opus", "--effort", "low")
        self.until(lambda run: run["state"] == "idle")
        journal = self.fake / "projects/copy" / f"{run['session_id']}.jsonl"
        (self.fake / "hold").touch()
        (self.fake / "late").touch()
        self.command("resume", "TASK-042", "--effort", "high", "--request-id", "r1")
        self.until(lambda run: len(self.transcript()) == 2 and (run["activity"] or {}).get("command"))
        self.assertEqual(self.label(), "Claude Code · Opus · High (выбрано)")
        with journal.open("ab") as file:
            file.write(journal.with_suffix(".late").read_bytes())
        self.assertEqual(self.label(), "Claude Code · Opus 5.6 · High")
        [event] = test_dispatch_model.ModelTest.events(self, "Модель исполнителя")
        self.assertEqual(event, "Модель исполнителя: Claude Code · Opus 5.6 · Low → Claude Code · Opus 5.6 · High")

    def test_claude_lead_label_follows_the_chat(self):
        chat = self.lead()
        self.command_from(chat)
        self.assertEqual(self.label("lead"), "Claude Code")

        def turn(level, **payload):
            self.hook("event", "UserPromptSubmit", prompt="вопрос")
            self.hook("event", "Stop", model="claude-opus-5-6", last_assistant_message="ответ", **payload)
            self.assertEqual(self.label("lead"), "Claude Code · Opus 5.6" + level)

        turn("")
        turn(" · High", effort={"level": "high"})
        turn(" · Medium", effort={"level": "medium"})
        journal = self.data / "chat.jsonl"
        journal.write_text("".join(json.dumps(item) + "\n" for item in (
            {"type": "assistant", "effort": "low"}, {"type": "assistant", "effort": "max", "isSidechain": True},
            {"type": "user", "message": {"content": '"effort"'}})), "utf-8")
        turn(" · Low", transcript_path=str(journal))
        turn(" · Low", transcript_path=str(self.data / "нет"))

    def command_from(self, chat):
        self.run_script("dispatch", "start", "TASK-042", "Возьми TASK-042", "--executor", "codex", environment={
            "CODEX_THREAD_ID": "", "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": chat})

    def test_codex_labels_follow_the_last_turn(self):
        run, rollout = self.codex_run()
        thread = self.codex.threads[run["session_id"]]
        thread.pop("model"), thread.pop("reasoningEffort")  # Служба называет их не всегда.
        self.assertEqual(self.label(), "Codex · Astra 6.3 · Low")
        rollout.begin("first", "gpt-6.2-sol", "high")
        self.assertEqual(self.label(), "Codex · Sol 6.2 · High")
        rollout.begin("first", "gpt-6.2-sol", "low")
        self.assertEqual(self.label(), "Codex · Sol 6.2 · Low")
        rollout.begin("later", "gpt-6.3-astra", "high")  # Служба этого хода ещё не показала.
        self.assertEqual(self.label(), "Codex · Sol 6.2 · Low")

        lead = Rollout(self.codex_home, "sender")
        self.codex.threads["sender"] = {"id": "sender", "cwd": str(self.tasks.parent), "status": {"type": "idle"},
                                        "turns": [], "path": str(lead.path), "model": "gpt-6.2-sol"}
        for level in ("high", "low"):
            lead.begin(level, "gpt-6.2-sol", level)
            self.assertEqual(self.label("lead"), f"Codex · Sol 6.2 · {level.capitalize()}")


del Base, Claude, Model  # Иначе раннер ещё раз соберёт отсюда чужие тесты.


class LastRecordTest(unittest.TestCase):
    def test_growing_file_is_not_read_again(self):
        with tempfile.TemporaryDirectory() as folder:
            path, read = Path(folder) / "chat.jsonl", []
            line = (json.dumps({"type": "user", "text": "ж" * 3000}) + "\n").encode()
            path.write_bytes(b'{"type": "assistant", "n": 1}\n' + line * 100 + b'{"type": "assistant", "n": 2}\n' + line * 50)
            real = Path.open

            def opened(self, *args, **options):
                stream = real(self, *args, **options)
                if "wb" in (*args, *options.values()):
                    return stream
                before = stream.read

                class Counted:
                    seek = stream.seek
                    __enter__ = lambda counted: counted
                    __exit__ = lambda counted, *error: stream.close()

                    def read(counted, size):
                        read.append(size)
                        return before(size)
                return Counted()

            last = LastRecord(b'"assistant"', lambda item: item.get("n"))
            with patch.object(Path, "open", opened), patch("backend.agents.journal.BLOCK", 100_000):
                self.assertEqual(last.read(path), 2)
                self.assertLess(sum(read), path.stat().st_size)
                read.clear()
                self.assertEqual((last.read(path), read), (2, []))
                added = b'{"type": "assistant", "n": 3}\n{"type": "assis'
                with real(path, "ab") as file:
                    file.write(added)
                self.assertEqual((last.read(path), read), (3, [len(added)]))
                with real(path, "ab") as file:
                    file.write(b'tant", "n": 4}\n')
                self.assertEqual(last.read(path), 4)
                path.write_bytes(b'{"type": "assistant", "n": 5}\n')  # Файл начали заново.
                self.assertEqual(last.read(path), 5)
                path.unlink()
                self.assertIsNone(last.read(path))


if __name__ == "__main__":
    unittest.main()
