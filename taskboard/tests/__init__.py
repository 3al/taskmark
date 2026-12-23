"""Общая подготовка окружения для всех тестов.

Taskmark и его скрипты ищут личные настройки, реестр и базу диспетчера от
домашней папки. Подмена стоит здесь, до первого импорта backend: забытая в
одном наборе, она открывала рабочую базу того, кто запускал тесты.

Метка хода исполнителя убирается там же: с ней хук чата Claude Code молчит,
и тесты ведущего чата падали бы у исполнителя, запустившего их из своей сессии.
"""

import os
from pathlib import Path
import tempfile

_real = Path.home()
_home = tempfile.TemporaryDirectory(prefix="taskmark-tests-", ignore_cleanup_errors=True)
# Настройки Git остаются прежними, иначе изменятся автор и переводы строк.
os.environ.setdefault("GIT_CONFIG_GLOBAL", str(_real / ".gitconfig"))
os.environ["HOME"] = os.environ["USERPROFILE"] = _home.name
os.environ.pop("TASKMARK_AGENT_TURN", None)
