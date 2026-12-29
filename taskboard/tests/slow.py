"""Метка теста, который дорог по конструкции.

Сторож времени (`tools/run_tests.py`) проваливает прогон из-за теста дольше
порога, фоновый прогон о нём предупреждает. Если стоимость неустранима,
исключение записывают в коде с причиной:

    @slow("настоящий сервер стартует три раза, это и проверяется")
    def test_restart(self): ...
"""

from __future__ import annotations


def slow(reason: str):
    """Разрешить тесту или классу тестов идти дольше порога. Причина обязательна."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError('у метки slow нет причины, нужно @slow("почему тест дорог")')

    def mark(target):
        target.slow_reason = reason.strip()
        return target

    return mark
