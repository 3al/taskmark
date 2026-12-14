"""Владельцы оставшегося пустого каталога Git на Windows."""

import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path


def peer_pid(stream) -> int:
    # SIO_AF_UNIX_GETPEERPID — именно сервер, ответивший на запрос.
    pid, size = w.DWORD(), w.DWORD()
    winsock = c.WinDLL("ws2_32")
    if winsock.WSAIoctl(c.c_size_t(stream.fileno()), 0x58000100, None, 0,
                        c.byref(pid), 4, c.byref(size), None, None) or not pid.value:
        raise OSError("Не удалось определить процесс Codex")
    return pid.value


def _owners(kernel, cwd: Path) -> set[int]:
    kernel.CreateFileW.restype = w.HANDLE
    # FILE_READ_ATTRIBUTES, общий доступ, открываем сам каталог без перехода по ссылке.
    handle = w.HANDLE(kernel.CreateFileW(str(cwd), 128, 7, None, 3, 0x02200000, None))
    if handle.value == w.HANDLE(-1).value:
        raise c.WinError()
    try:
        # FileProcessIdsUsingFileInformation: ULONG и выровненный массив ULONG_PTR.
        data = (c.c_size_t * 128)()
        status = (c.c_size_t * 2)()
        if c.windll.ntdll.NtQueryInformationFile(handle, status, data, c.sizeof(data), 47):
            raise OSError("Не удалось получить полный список процессов")
        return set(data[1:1 + data[0]]) - {os.getpid()}
    finally:
        kernel.CloseHandle(handle)


def _image(kernel, handle) -> Path:
    name = c.create_unicode_buffer(32768)
    size = w.DWORD(len(name))
    if not kernel.QueryFullProcessImageNameW(handle, 0, name, c.byref(size)):
        raise c.WinError()
    return Path(name.value)


def _parent(handle) -> int:
    # ProcessBasicInformation, последнее поле — InheritedFromUniqueProcessId.
    info = (c.c_size_t * 6)()
    if c.windll.ntdll.NtQueryInformationProcess(handle, 0, info, c.sizeof(info), None):
        raise OSError("Не удалось определить родительский процесс")
    return info[5]


def release_helper(cwd: Path, idle_server) -> tuple[bool, str | None]:
    """Возвращает факт освобождения и имя единственного известного владельца."""
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = w.HANDLE
    owners = _owners(kernel, cwd)
    if len(owners) != 1:
        return False, None
    pid, = owners
    query = w.HANDLE(kernel.OpenProcess(0x1000, False, pid))
    if not query:
        raise c.WinError()
    try:
        image = _image(kernel, query)
        runtime = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI/Codex/runtimes/cua_node"
        if (image.name.lower() != "node_repl.exe" or image.parent.name.lower() != "bin"
                or image.parent.parent.parent != runtime):
            return False, image.name
        # Держим исходный дескриптор до конца, чтобы PID не был переиспользован.
        handle = w.HANDLE(kernel.OpenProcess(0x101001, False, pid))
        if not handle:
            return False, image.name
        try:
            parent = _parent(handle)
            if (parent and parent == idle_server() and _owners(kernel, cwd) == owners
                    and not any(cwd.iterdir()) and cwd.resolve() == cwd):
                if kernel.TerminateProcess(handle, 0):
                    return kernel.WaitForSingleObject(handle, 1000) == 0, image.name
            return False, image.name
        finally:
            kernel.CloseHandle(handle)
    finally:
        kernel.CloseHandle(query)
