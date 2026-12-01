"""Показ и отзыв предупреждения по состоянию ожидания в Codex App Server.

Сервер рассылает thread/status/changed всем клиентам. waitingOnApproval
появляется на запросе к клиенту, а автоматическая проверка идёт отдельно.
thread/read возвращает текущее состояние, если диалог уже открыт. Наблюдателю
достаточно чтения: он не присоединяется к сессии и не участвует в разрешениях.
https://learn.chatgpt.com/docs/app-server#track-thread-status-changes
Скрипт автономен: для поставки достаточно стандартной библиотеки Python 3.10.
"""
from __future__ import annotations

import base64
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time


MAX_MESSAGE = 8 * 1024 * 1024
MAX_WAIT = 30 * 60
APPROVAL_MESSAGE = ("Codex ждёт разрешения: подтвердите или отклоните запрос "
                    "в диалоге")


class Channel:
    """Минимальный WebSocket-клиент для локального JSON-RPC Codex."""

    def __init__(self, stream: socket.socket):
        self.stream = stream

    def _read(self, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            try:
                chunk = self.stream.recv(size - len(data))
            except socket.timeout:
                raise EOFError("Codex не закончил кадр") from None
            if not chunk:
                raise EOFError("Codex закрыл соединение")
            data.extend(chunk)
        return bytes(data)

    def _send_frame(self, data: bytes, opcode: int = 1) -> None:
        mask = os.urandom(4)
        size = len(data)
        length = (bytes([128 | size]) if size < 126 else
                  b"\xfe" + struct.pack("!H", size) if size < 65536 else
                  b"\xff" + struct.pack("!Q", size))
        self.stream.sendall(bytes([128 | opcode]) + length + mask +
                            bytes(c ^ mask[i % 4] for i, c in enumerate(data)))

    def send(self, message: dict) -> None:
        self._send_frame(json.dumps(message, ensure_ascii=False).encode("utf-8"))

    def receive(self) -> dict:
        # Таймаут ожидания события допустим только между сообщениями.
        # Оборванный кадр нельзя продолжать разбирать как новый заголовок.
        if not select.select([self.stream], [], [], 1)[0]:
            raise socket.timeout()
        data = bytearray()
        while True:
            first, second = self._read(2)
            opcode, size = first & 15, second & 127
            if size == 126:
                size = struct.unpack("!H", self._read(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._read(8))[0]
            if size + len(data) > MAX_MESSAGE or second & 128:
                raise ValueError("Некорректный кадр Codex")
            body = self._read(size)
            if opcode == 8:
                raise EOFError("Codex закрыл WebSocket")
            if opcode == 9:
                self._send_frame(body, 10)
                continue
            if opcode == 10:
                continue
            if opcode not in (0, 1):
                raise ValueError("Ожидался текстовый кадр Codex")
            data.extend(body)
            if first & 128:
                message = json.loads(data.decode("utf-8"))
                if not isinstance(message, dict):
                    raise ValueError("Ожидался объект JSON-RPC")
                return message


def connect(path: Path) -> Channel:
    """Открыть штатный Unix socket; Windows поддерживает его через Winsock."""
    stream = socket.socket(getattr(socket, "AF_UNIX", 1), socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            # CPython на Windows не экспортирует AF_UNIX и не кодирует его
            # адреса, хотя Winsock Windows 10 этот транспорт поддерживает.
            import ctypes

            class Address(ctypes.Structure):
                _fields_ = [("family", ctypes.c_ushort),
                            ("path", ctypes.c_char * 108)]

            encoded = os.fsencode(path)
            if len(encoded) >= 108:
                raise OSError("Слишком длинный путь сокета Codex")
            address = Address(1, encoded)
            winsock = ctypes.WinDLL("ws2_32")
            winsock.connect.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
            if winsock.connect(stream.fileno(), ctypes.byref(address), ctypes.sizeof(address)):
                raise OSError(winsock.WSAGetLastError(), "Сокет Codex недоступен")
        else:
            stream.settimeout(1)
            stream.connect(str(path))
        stream.settimeout(1)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        stream.sendall(("GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                        "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                        f"Sec-WebSocket-Key: {key}\r\n\r\n").encode("ascii"))
        header = bytearray()
        while not header.endswith(b"\r\n\r\n"):
            chunk = stream.recv(1)
            if not chunk or len(header) > 16384:
                raise ValueError("Некорректное приветствие Codex")
            header.extend(chunk)
        lines = header.decode("ascii").split("\r\n")
        fields = {name.lower(): value.strip() for name, value in
                  (line.split(":", 1) for line in lines[1:] if ":" in line)}
        expected = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
        if lines[0].split()[1] != "101" or fields.get("sec-websocket-accept") != expected:
            raise ValueError("Codex не подтвердил WebSocket")
        return Channel(stream)
    except BaseException:
        stream.close()
        raise


def observe(channel: Channel, root: Path, session: str, turn: str) -> None:
    """Держать одну карточку, пока в ходе открыт хотя бы один диалог."""
    tasks = root / "tasks"
    spec = spec_from_file_location("taskboard_notify", tasks / "notify.py")
    notify = module_from_spec(spec)
    spec.loader.exec_module(notify)
    # У вопроса своя метка env. Старый наблюдатель также не должен отзывать
    # предупреждение нового хода, пока тот уже ждёт разрешения.
    scope = f"env-approval:{turn}"
    channel.send({"id": 1, "method": "initialize", "params": {
        "clientInfo": {"name": "taskmark_notices", "version": "1"}}})
    deadline = time.monotonic() + MAX_WAIT
    loaded = False
    waiting = False
    status = None
    try:
        while waiting or time.monotonic() < deadline:
            try:
                event = channel.receive()
            except socket.timeout:
                continue
            if event.get("id") == 1 and "result" in event:
                channel.send({"method": "initialized"})
                channel.send({"id": 2, "method": "thread/read", "params": {"threadId": session}})
                continue
            if event.get("id") in (1, 2) and "error" in event:
                return
            if event.get("id") == 2 and "result" in event:
                thread = event["result"]["thread"]
                if thread.get("id") != session:
                    return
                loaded = True
                status = status or thread.get("status")
            elif event.get("method") == "thread/status/changed":
                params = event["params"]
                if params.get("threadId") != session:
                    continue
                status = params.get("status")
            else:
                continue
            if not loaded:
                continue
            if not status or status.get("type") != "active":
                return
            pending = "waitingOnApproval" in status.get("activeFlags", [])
            if pending and not waiting:
                notify.notify(tasks, APPROVAL_MESSAGE, agent="Codex", level="warning", scope=scope)
            elif waiting and not pending:
                notify.dismiss(tasks, (scope,))
            waiting = pending
    finally:
        if waiting:
            notify.dismiss(tasks, (scope,))


def start_watch(root: Path, session: str, turn: str) -> None:
    """Запустить одного наблюдателя на ход и сразу вернуть управление Codex."""
    state = Path(tempfile.gettempdir()) / "taskboard-codex"
    state.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(f"{session}\0{turn}".encode("utf-8")).hexdigest()
    marker = state / f"{name}.watch"
    try:
        marker.touch(exist_ok=False)
    except FileExistsError:
        return
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
             if os.name == "nt" else 0)
    executable = Path(sys.executable)
    if os.name == "nt" and executable.with_name("pythonw.exe").is_file():
        executable = executable.with_name("pythonw.exe")
    try:
        subprocess.Popen(
            [str(executable), str(Path(__file__).resolve()), str(root), session,
             turn, str(marker)], cwd=root,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, start_new_session=os.name != "nt", close_fds=True)
    except (OSError, subprocess.SubprocessError):
        marker.unlink(missing_ok=True)
        raise


def main() -> int:
    if len(sys.argv) != 5:
        return 0
    root, session, turn, marker = sys.argv[1:]
    os.environ["CODEX_SESSION_ID"] = session
    channel = None
    try:
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        channel = connect(codex_home / "app-server-control/app-server-control.sock")
        observe(channel, Path(root), session, turn)
    except (OSError, ValueError, EOFError, ImportError):
        pass  # Уведомления не влияют на работу Codex.
    finally:
        if channel is not None:
            channel.stream.close()
        Path(marker).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
