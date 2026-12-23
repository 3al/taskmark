"""Процессы и файлы состояния, общие для адаптера, держателя и хука.

Только стандартная библиотека: хук запускается вне окружения Taskmark.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import locale
import os
from pathlib import Path
import signal
import subprocess
import time


def last_error(path: Path) -> str:
    """Последняя строка вывода ошибок."""
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:  # Команды Windows пишут в кодировке системы.
        text = data.decode(locale.getpreferredencoding(False), "replace")
    lines = text.strip().splitlines()
    return lines[-1][:1000] if lines else ""


def write_json(path: Path, data: dict) -> None:
    """Читатель видит либо прежнюю запись, либо новую целиком."""
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    for attempt in range(50):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:  # Windows: файл сейчас открыт на чтение.
            if attempt == 49:
                raise
            time.sleep(.02)


def read_json(path: Path) -> dict:
    for attempt in range(5):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except PermissionError:  # Windows: запись сейчас заменяют.
            time.sleep(.02)
        except (OSError, ValueError):
            break
    return {}


def _windows_started(pid: int) -> str | None:
    import ctypes as c
    from ctypes import wintypes as w

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = w.HANDLE
    handle = w.HANDLE(kernel.OpenProcess(0x1000, False, pid))  # QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        code, times = w.DWORD(), [w.FILETIME() for _ in range(4)]
        if not kernel.GetExitCodeProcess(handle, c.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return None
        if not kernel.GetProcessTimes(handle, *map(c.byref, times)):
            return None
        return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)


def started(pid: int) -> str | None:
    """Отметка запуска живого процесса. Вместе с PID она исключает его повтор."""
    if os.name == "nt":
        return _windows_started(pid)
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
        return None if fields[0] == "Z" else fields[19]
    except OSError:
        pass
    result = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True)
    state, _, moment = result.stdout.strip().partition(" ")
    return None if not state or state.startswith("Z") else moment.strip()


def identity(pid: int) -> dict:
    return {"pid": pid, "started": started(pid)}


def alive(record: dict | None) -> bool:
    if not record or not record.get("pid") or not record.get("started"):
        return False
    return started(record["pid"]) == record["started"]


def kill_tree(record: dict | None) -> None:
    if not alive(record):
        return
    pid = record["pid"]
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], stdin=subprocess.DEVNULL,
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        return
    try:
        # Держатель и CLI начинают собственные группы процессов.
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


@contextmanager
def locked(path: Path, seconds: float = 10):
    """Межпроцессная блокировка. Система снимает её при гибели владельца."""
    with path.open("a+b") as stream:
        end = time.monotonic() + seconds
        while True:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > end:
                    raise TimeoutError(f"Занято: {path}") from None
                time.sleep(.05)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)
