"""Работа программ, запущенных внутри хода: время процессора дерева процессов."""

from __future__ import annotations

import os
import subprocess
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


def _posix(root: int) -> dict[int, tuple[float, float]]:
    listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,etime=,time="], capture_output=True,
                             text=True, timeout=5, check=True).stdout
    now, rows, children = time.time(), {}, {}
    for line in listing.splitlines():
        pid, parent, age, used = line.split()
        rows[int(pid)] = (now - _seconds(age), _seconds(used))
        children.setdefault(int(parent), []).append(int(pid))
    result, queue = {}, [root]
    while queue:
        for pid in children.get(queue.pop(), ()):
            result[pid] = rows[pid]
            queue.append(pid)
    return result


def descendants(root: int) -> dict[int, tuple[float, float]] | None:
    """Потомки процесса: время запуска и потраченное время процессора. None — узнать не удалось."""
    try:
        return _windows(root) if os.name == "nt" else _posix(root)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
