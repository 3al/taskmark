# -*- coding: utf-8 -*-
"""Ожидание фоновых процессов, которые запускают хуки сред.

Хук отсоединяет процесс и сразу выходит, поэтому конец хука ещё не значит, что
папка проекта свободна: на Windows рабочую папку живого процесса не удалить.
Хук запускается через этот файл, номера отсоединённых процессов
записываются в журнал, а тест ждёт их выхода до уборки своей папки.
"""

from __future__ import annotations

import os
import runpy
import signal
import subprocess
import sys
import time
from pathlib import Path

# Запас на загруженную машину: обычно процессы выходят за доли секунды
WAIT = 60


def hook_command(hook: Path, log: Path) -> list[str]:
    """Команда запуска хука с записью отсоединённых процессов в журнал."""
    return [sys.executable, str(Path(__file__).resolve()), str(log), str(hook)]


def wait_background(log: Path, timeout: float = WAIT) -> None:
    """Дождаться выхода всех процессов из журнала."""
    if not log.is_file():
        return
    deadline = time.monotonic() + timeout
    for pid in log.read_text(encoding="utf-8").split():
        if not _wait_exit(int(pid), deadline):
            raise AssertionError(f"фоновый процесс {pid} не завершился")


def stop_background(log: Path) -> None:
    """Прервать процессы из журнала, результат которых тесту уже не нужен."""
    if not log.is_file():
        return
    for pid in log.read_text(encoding="utf-8").split():
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass  # процесс уже вышел
    wait_background(log)


def _wait_exit(pid: int, deadline: float) -> bool:
    if os.name != "nt":
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    synchronize, invalid_parameter, signaled = 0x00100000, 87, 0
    handle = kernel.OpenProcess(synchronize, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == invalid_parameter:
            return True  # процесса с таким номером уже нет
        raise ctypes.WinError(error)
    try:
        left = max(0, int((deadline - time.monotonic()) * 1000))
        return kernel.WaitForSingleObject(handle, left) == signaled
    finally:
        kernel.CloseHandle(handle)


def _run_hook(log: Path, hook: Path) -> None:
    """Выполнить хук как отдельный скрипт, записывая отсоединённые процессы."""
    detached = getattr(subprocess, "DETACHED_PROCESS", 0)

    class RecordedPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            if (kwargs.get("start_new_session")
                    or kwargs.get("creationflags", 0) & detached):
                with log.open("a", encoding="utf-8") as out:
                    out.write(f"{self.pid}\n")

    subprocess.Popen = RecordedPopen
    sys.argv = [str(hook)]
    sys.path[0] = str(hook.parent)
    runpy.run_path(str(hook), run_name="__main__")


if __name__ == "__main__":
    _run_hook(Path(sys.argv[1]), Path(sys.argv[2]))
