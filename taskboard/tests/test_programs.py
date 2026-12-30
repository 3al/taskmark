"""Работа программ хода по показаниям Linux и macOS: разницу двух замеров даёт только работа."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from backend.agents import programs


class LinuxTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.proc = Path(temp.name)
        (self.proc / "stat").write_text("cpu  1 2 3\nbtime 1700000000\n", encoding="utf-8")
        for pid, parent, used in ((10, 1, 900), (20, 10, 5), (30, 20, 7), (40, 1, 900)):
            self.process(pid, parent, used)

    def process(self, pid: int, parent: int, used: int) -> None:
        folder = self.proc / str(pid)
        folder.mkdir(exist_ok=True)
        # Скобки и пробелы в имени программы не сдвигают поля
        fields = ["S", str(parent), *["0"] * 9, str(used - 1), "1", *["0"] * 6, str(pid * 100), "0"]
        (folder / "stat").write_text(f"{pid} (my (app) x) {' '.join(fields)}\n", encoding="utf-8")

    def measure(self) -> dict:
        return programs._linux(10, self.proc, tick=100)

    def test_only_descendants_with_exact_times(self) -> None:
        self.assertEqual(self.measure(), {20: (1700000020.0, .05), 30: (1700000030.0, .07)})

    def test_waiting_program_looks_the_same_in_every_measurement(self) -> None:
        before = self.measure()
        self.process(20, 10, 9)
        after = self.measure()
        self.assertEqual(after[30], before[30])
        self.assertAlmostEqual(after[20][1] - before[20][1], .04)

    def test_vanished_process_is_skipped(self) -> None:
        (self.proc / "20/stat").unlink()
        self.assertEqual(self.measure(), {})


class PsTest(unittest.TestCase):
    LISTING = ("   10     1 Wed Dec 30 12:00:00 2026       0:09.00\n"
               "   20    10 Wed Dec 30 12:00:01 2026       1:02.50\n"
               "   30    20 Wed Dec 30 12:00:02 2026     1:00:00.25\n"
               "   40     1 Wed Dec 30 12:00:03 2026       0:01.00\n")

    def measure(self, moment: float) -> dict:
        done = subprocess.CompletedProcess([], 0, stdout=self.LISTING)
        with patch.object(programs.subprocess, "run", return_value=done), patch.object(time, "time", return_value=moment):
            return programs._ps(10)

    def test_waiting_program_looks_the_same_in_every_measurement(self) -> None:
        started = time.mktime((2026, 12, 30, 12, 0, 1, 0, 0, -1))
        first = self.measure(started + 10.2)
        self.assertEqual(first, {20: (started, 62.5), 30: (started + 1, 3600.25)})
        self.assertEqual(self.measure(started + 20.9), first)


if __name__ == "__main__":
    unittest.main()
