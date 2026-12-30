"""Работа программ, запущенных внутри хода: время процессора дерева процессов."""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import subprocess
import sys
import time


def _windows(root: int) -> dict[int, tuple[float, float]]:
    import ctypes as c
    from ctypes import wintypes as w

    class Entry(c.Structure):
        _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD), ("heap", c.c_size_t),
                    ("module", w.DWORD), ("threads", w.DWORD), ("parent", w.DWORD), ("priority", w.LONG),
                    ("flags", w.DWORD), ("name", w.WCHAR * 260)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = kernel.OpenProcess.restype = w.HANDLE
    listing = w.HANDLE(kernel.CreateToolhelp32Snapshot(2, 0))  # TH32CS_SNAPPROCESS
    if listing.value == w.HANDLE(-1).value:
        raise OSError("Не удалось получить список процессов")
    children: dict[int, list[int]] = {}
    try:
        entry = Entry(size=c.sizeof(Entry))
        found = kernel.Process32FirstW(listing, c.byref(entry))
        while found:
            children.setdefault(entry.parent, []).append(entry.pid)
            found = kernel.Process32NextW(listing, c.byref(entry))
    finally:
        kernel.CloseHandle(listing)

    def times(pid: int) -> tuple[float, float] | None:
        handle = w.HANDLE(kernel.OpenProcess(0x1000, False, pid))  # QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            values = [w.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *map(c.byref, values)):
                return None
            born, _, system, user = ((item.dwHighDateTime << 32 | item.dwLowDateTime) / 1e7 for item in values)
            return born - 11644473600, system + user  # FILETIME отсчитывают от 1601 года.
        finally:
            kernel.CloseHandle(handle)

    own = times(root)
    result, queue = {}, [(root, own[0])] if own else []
    while queue:
        parent, born = queue.pop()
        for pid in children.get(parent, ()):
            item = times(pid) if pid not in result and pid != root else None
            # Номер завершённого родителя мог достаться постороннему процессу.
            if item and item[0] >= born:
                result[pid] = item
                queue.append((pid, item[0]))
    return result


def _seconds(text: str) -> float:
    """[[дни-]часы:]минуты:секунды[.доли] из ps."""
    days, _, rest = text.rpartition("-")
    total = 0.0
    for part in rest.split(":"):
        total = total * 60 + float(part.replace(",", "."))
    return total + int(days or 0) * 86400


def _tree(root: int, rows: dict[int, tuple[int, float, float]]) -> dict[int, tuple[float, float]]:
    """Потомки корня из списка всех процессов: родитель, запуск, время процессора.

    Два замера сравнивают по номеру и времени запуска, поэтому оно должно быть
    одинаковым в каждом замере, а не вычисленным от текущего момента.
    """
    children: dict[int, list[int]] = {}
    for pid, (parent, _, _) in rows.items():
        children.setdefault(parent, []).append(pid)
    result, queue = {}, [root]
    while queue:
        for pid in children.get(queue.pop(), ()):
            result[pid] = rows[pid][1:]
            queue.append(pid)
    return result


@lru_cache(maxsize=None)
def _boot(proc: Path) -> float:
    for line in (proc / "stat").read_text().splitlines():
        if line.startswith("btime "):
            return float(line.split()[1])
    raise ValueError("Нет времени загрузки системы")


def _linux(root: int, proc: Path = Path("/proc"), tick: int = 0) -> dict[int, tuple[float, float]]:
    """Счётчики ядра: `ps` в Linux округляет время процессора до секунды."""
    boot, tick, rows = _boot(proc), tick or os.sysconf("SC_CLK_TCK"), {}
    for folder in proc.glob("[0-9]*"):
        try:
            fields = (folder / "stat").read_text(errors="replace").rpartition(")")[2].split()
        except OSError:
            continue  # Процесс уже завершился.
        rows[int(folder.name)] = (int(fields[1]), boot + int(fields[19]) / tick,
                                  (int(fields[11]) + int(fields[12])) / tick)
    return _tree(root, rows)


def _ps(root: int) -> dict[int, tuple[float, float]]:
    listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,lstart=,time="], capture_output=True,
                             text=True, timeout=5, check=True, env={**os.environ, "LC_ALL": "C"}).stdout
    rows = {}
    for line in listing.splitlines():
        pid, parent, *moment, used = line.split()
        born = time.mktime(time.strptime(" ".join(moment), "%a %b %d %H:%M:%S %Y"))
        rows[int(pid)] = (int(parent), born, _seconds(used))
    return _tree(root, rows)


def descendants(root: int) -> dict[int, tuple[float, float]] | None:
    """Потомки процесса: время запуска и потраченное время процессора. None — узнать не удалось."""
    try:
        if os.name == "nt":
            return _windows(root)
        return _linux(root) if sys.platform.startswith("linux") else _ps(root)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
