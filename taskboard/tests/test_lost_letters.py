"""Текст, в котором оболочка заменила буквы знаками вопроса, команды не принимают."""

from contextlib import redirect_stderr
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from backend import dispatch
from tests import test_dispatch

Base = test_dispatch.DispatchTest
RULES = Path(__file__).resolve().parent.parent / "templates" / "agentic" / "rules_section.md"

# Начало вопроса, который пришёл ведущему в поручении №132.
RUN_132 = """?????????? ???????? TASK-506 ? ???????????? **?????????? ??????? ????????**?

????????? ????????? ??????? ????? ??????? ???????????? Claude Code. ????? ??????? ??????? ???, ??? ?????? ????? ???? ?????????.

#### ????????: ???????

- **?????** Codex ??? Claude Code ????????? ??????? ??? ?????????
- *????????: ????????? ????????? ? ???????? ? `py tools/run_tests.py test_dispatch_activity`.*"""
LOST = (RUN_132, "????? ??????", "??? ??", "???????", "TASK-506 ???????? ??????")
ORDINARY = (
    "Почему упало???", "Why??? Really ??? Sure ???", "???",
    "const a = b ?? c ?? d", "WHERE id IN (?, ?, ?)",
    "Смотри TASK-???", "TASK-???", "from ????-??-?? to ????-??-??", "files ????.log and ??.txt",
    "| name | ???? | ???? |", "Пришёл текст «?????????? ????????»",
    "Output: `?????????? ????????`", "Output:\n\n```\n?????????? ????????\n```",
)


class LostLettersTest(unittest.TestCase):
    project, write_trust, task, setUp = Base.project, Base.write_trust, Base.task, Base.setUp
    request_run, enable, state, git = Base.request_run, Base.enable, Base.state, Base.git
    launch, command, run_script = Base.launch, Base.command, Base.run_script
    open_reply_target = Base.open_reply_target
    cancel_fixture, task_status = Base.cancel_fixture, Base.task_status

    def files(self):
        return {path: hash(path.read_bytes()) for path in self.tasks.rglob("*") if path.is_file()}

    def events(self):
        with dispatch.store.connection() as db:
            return [tuple(row) for row in db.execute("SELECT id, kind, text FROM dispatch_events ORDER BY id")]

    def refused(self, *args, source="sender"):
        """Причина отказа. Карточка, доска и журнал поручений остаются прежними."""
        before = self.files(), self.events()
        errors = StringIO()
        with redirect_stderr(errors):
            output = self.run_script(*args, source=source, expected_exit=1)
        self.assertEqual((self.files(), self.events()), before)
        reason = errors.getvalue() or output  # Отказ черновика хэндоффа печатается в stdout.
        self.assertIn("знаки вопроса", reason)
        return reason

    def test_dispatch_refuses_text_without_letters(self):
        session = self.launch()
        question = self.open_reply_target(session)
        for operation in ("question", "summary", "result", "checked", "delivered", "blocked", "resolve"):
            with self.subTest(operation=operation):
                self.refused("dispatch", operation, "TASK-042", RUN_132, "--request-id", "x", source=session)
        for operation in ("message", "reply", "return", "confirm", "resume"):
            with self.subTest(operation=operation):
                self.refused("dispatch", operation, "TASK-042", RUN_132, "--request-id", "x")
        self.assertEqual(self.state()["question_id"], question["question_id"])

    def test_start_refuses_every_text(self):
        self.launch()
        for command in (("start", "TASK-043"), ("queue", "start")):
            for fields in ((RUN_132,), ("Возьми", "--context", RUN_132), ("Возьми", "--constraints", RUN_132)):
                with self.subTest(command=command, fields=fields[:-1]):
                    tail = ("--mode", "once", "--all", "--request-id", "x") if command[0] == "queue" else ()
                    self.refused("dispatch", *command, *fields, *tail)

    def test_card_refuses_text_without_letters(self):
        self.launch()
        card = ("TASK-042", "--agent", "Модель")
        for extra in (("--note", RUN_132), ("testing", "--manual", "вручную", "--note", RUN_132),
                      ("--confirm", "verified", RUN_132), ("testing", "--manual", RUN_132),
                      ("cancelled", "--reason", RUN_132), ("--pause", RUN_132)):
            with self.subTest(extra=extra[:-1]):
                self.refused(card[0], *extra, *card[1:])
        draft = self.home / "черновик.md"
        draft.write_text(RUN_132, encoding="utf-8")
        self.refused("--handoff-write", str(draft))

    def test_refusal_is_the_same_for_file_and_standard_input(self):
        self.launch()
        path = self.home / "текст.md"
        send = ("dispatch", "message", "TASK-042", "--request-id", "x")
        for text in LOST:
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                reasons = [self.refused(*send[:3], text, *send[3:]), self.refused(*send, "--text-file", str(path))]
                with patch.object(sys, "stdin", TextIOWrapper(BytesIO(text.encode()), encoding="ascii")):
                    reasons.append(self.refused(*send, "--text-file", "-"))
                self.assertEqual(len(set(reasons)), 1)

    def test_refusal_names_the_next_step(self):
        self.launch()
        reason = self.refused("TASK-042", "--note", RUN_132, "--agent", "Модель")
        for part in ("Ничего не записано", "UTF-8", "PowerShell", "повторите команду", "обратные кавычки"):
            self.assertIn(part, reason)

    def test_corrected_question_goes_through_with_the_same_request(self):
        session = self.launch()
        send = ("dispatch", "question", "TASK-042", "--request-id", "q1", "--text-file")
        path = self.home / "вопрос.md"
        path.write_text(RUN_132, encoding="utf-8")
        self.refused(*send, str(path), source=session)
        path.write_text("Согласуете сценарии?", encoding="utf-8")
        self.assertIn("Согласуете сценарии?", self.run_script(*send, str(path), source=session))
        self.assertEqual([text for _, kind, text in self.events() if kind == "question"], ["Согласуете сценарии?"])

    def test_ordinary_question_marks_are_accepted(self):
        self.launch()
        card = next(self.tasks.glob("TASK-042*.md"))
        for number, text in enumerate(ORDINARY):
            with self.subTest(text=text):
                sent = self.command("message", "TASK-042", text, "--request-id", f"m{number}")
                self.assertEqual(sent["message"]["text"], text)
                self.run_script("TASK-042", "--note", text, "--agent", "Модель")
                self.assertIn(" ".join(text.split()), card.read_text(encoding="utf-8"))

    def test_hint_next_to_text_file_warns_about_powershell(self):
        self.launch()
        prompt = self.codex.sent[-1][1]
        rules = RULES.read_text(encoding="utf-8").split("**Многострочный текст.**")[1].split("\n- **")[0]
        for text in (prompt, rules):
            self.assertIn("--text-file", text)
            self.assertIn("Set-Content -Encoding utf8", text)


del Base  # Иначе раннер соберёт чужие тесты второй раз.


if __name__ == "__main__":
    unittest.main()
