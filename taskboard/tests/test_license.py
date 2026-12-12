# -*- coding: utf-8 -*-
"""Локальная лицензия, открываемая из окна «О проекте» (TASK-380)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import app  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent.parent


class LicenseTest(unittest.TestCase):
    def test_returns_the_installed_license_as_utf8_text(self) -> None:
        response = app.api_license()

        self.assertEqual(200, response.status_code)
        self.assertEqual((ROOT / "LICENSE").read_text(encoding="utf-8"),
                         response.body.decode("utf-8"))
        self.assertEqual("text/plain; charset=utf-8", response.headers["content-type"])


if __name__ == "__main__":
    unittest.main()
