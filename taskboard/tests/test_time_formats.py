"""Формат даты содержит только латиницу.

Python 3.10 на Windows переводит формат `strftime` в кодировку системы. Русская
буква в нём работает в русской Windows и роняет программу в западной, поэтому
ошибку ловит разбор кода, а не запуск.
"""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]


def formats(code: str):
    """Строки, которые уходят в форматирование даты: `strftime(...)` и `{дата:%d.%m}`."""
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            parts = node.args if name == "strftime" else ()
        elif isinstance(node, ast.FormattedValue) and node.format_spec:
            parts = [node.format_spec]
        else:
            continue
        for item in (item for part in parts for item in ast.walk(part)):
            if isinstance(item, ast.Constant) and isinstance(item.value, str) and "%" in item.value:
                yield node.lineno, item.value


class TimeFormatTest(unittest.TestCase):
    def test_search_sees_both_ways_to_format(self) -> None:
        code = 'time.strftime("%d в %H")\nf"{now:%d.%m в %H}"\nf"{now:%d} в {share:.0%}"\nprint("100 % готово")'
        self.assertEqual([text for _, text in formats(code) if not text.isascii()], ["%d в %H", "%d.%m в %H"])

    def test_formats_are_ascii(self) -> None:
        files = [ROOT / "taskboard.py", *(ROOT / "tools").glob("*.py"), *(ROOT / "taskboard/backend").rglob("*.py"),
                 *(ROOT / "taskboard/templates").rglob("*.py")]
        found = [(path, line, text) for path in files for line, text in formats(path.read_text(encoding="utf-8"))]
        self.assertGreater(len(found), 10, "поиск не нашёл известных форматов")
        self.assertEqual([f"{path.relative_to(ROOT)}:{line} {text}" for path, line, text in found if not text.isascii()], [])


if __name__ == "__main__":
    unittest.main()
