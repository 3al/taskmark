"""Общая подготовка окружения для всех тестов.

Taskmark и его скрипты ищут личные настройки, реестр и базу диспетчера от
домашней папки. Подмена стоит здесь, до первого импорта backend: забытая в
одном наборе, она открывала рабочую базу того, кто запускал тесты.

Временная папка берётся настоящим путём: на macOS она лежит за ссылкой, в Windows
бывает записана коротким именем, а реестр проектов хранит настоящие пути. Проект,
открытый через ссылку, проверяет `test_linked_project`.

Метка хода исполнителя убирается там же: с ней хук чата Claude Code молчит,
и тесты ведущего чата падали бы у исполнителя, запустившего их из своей сессии.

Git в тестах запускается без флага скрытого окна, если консоль уже есть: с ним
Windows создаёт новую консоль на каждый запуск, и тот идёт вдвое дольше. Сам
флаг проверяет `test_no_console_window`.
"""

import os
from pathlib import Path
import tempfile

tempfile.tempdir = os.path.realpath(tempfile.gettempdir())
_real = Path.home()
_home = tempfile.TemporaryDirectory(prefix="taskmark-tests-", ignore_cleanup_errors=True)
# Настройки Git остаются прежними, иначе изменятся автор и переводы строк.
os.environ.setdefault("GIT_CONFIG_GLOBAL", str(_real / ".gitconfig"))
os.environ["HOME"] = os.environ["USERPROFILE"] = _home.name
os.environ.pop("TASKMARK_AGENT_TURN", None)

from backend import proc  # noqa: E402  домашняя папка уже подменена


def _has_console() -> bool:
    if os.name != "nt":
        return False
    import ctypes
    return bool(ctypes.windll.kernel32.GetConsoleCP())


if _has_console():
    proc.NO_WINDOW = 0
