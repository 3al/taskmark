"""Держатель одного хода Claude Code.

Отдельный процесс, чтобы работа переживала перезапуск Taskmark. Поток CLI
идёт сразу в файл: канал к завершённому родителю оборвал бы сам ход.

Пока идёт рабочий ход, держатель передаёт в него сообщения из папки input:
`ID.json` ждёт передачи, `ID.sent` отдано среде, `ID.back` не отдано.
Ход только для чтения он останавливает, если среда оставила лишние инструменты.
Незнакомый уровень рассуждений Claude Code молча заменяет своим, такой ход тоже останавливается.
Время последнего итога лежит в `finished.json`: сам процесс закрывается позже, чем готова переписка.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4

if __package__:
    from backend.agents.agent_process import identity, kill_tree, read_json, write_json
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from agent_process import identity, kill_tree, read_json, write_json

POLL = .05
# Такой командой исполнитель сдаёт задачу. Сообщение, принятое после неё, возобновило бы работу.
HANDOVER = re.compile(r"set_status\.py[\"']?\s+(?!run-check\b)")
# Диспетчер мог прочитать карточку до сдачи. За это время он прочтёт её снова.
QUIET = 3


def moment(item: dict) -> float:
    """Время записи события средой, а если она его не назвала — текущее."""
    value = item.get("timestamp") or item.get("written_at")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return time.time()


class Turn:
    def __init__(self, folder: Path, launch: dict, child: subprocess.Popen):
        self.folder, self.child = folder, child
        self.effort = launch.get("effort")  # Уровень, который среда ещё не приняла.
        self.tools, self.probe = launch.get("tools"), launch.get("probe")
        self.deadline = time.monotonic() + launch["timeout"] if launch.get("timeout") else None
        self.inbox = folder / "input"
        self.stream = (folder / "out.jsonl").open("rb")
        self.rest = b""
        self.unread: list[dict] = []
        self.waiting: set[str] = set()  # Отдано среде, но ещё не принято исполнителем.
        self.handing: set[str] = set()
        self.quiet = 0.0
        self.open = self.verified = False

    def write(self, item: dict) -> None:
        try:
            self.child.stdin.write((json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8"))
            self.child.stdin.flush()
        except OSError:
            pass  # CLI завершился до чтения. Причина в err.txt.

    def close(self) -> None:
        self.open = False
        (self.folder / "closed").touch()
        try:
            self.child.stdin.close()
        except OSError:
            pass

    def step(self) -> None:
        if self.effort:
            self._check_effort()
        self.unread += self._events()
        while self.unread:  # Событие, на котором сорвалась запись файла, разберём ещё раз.
            self._event(self.unread[0])
            self.unread.pop(0)
        if self.deadline and time.monotonic() > self.deadline:
            self.stop()
        if self.open:
            self._send_waiting()

    def stop(self) -> None:
        kill_tree(identity(self.child.pid))

    def _check_effort(self) -> None:
        """О незнакомом уровне среда предупреждает при запуске, до обращения к модели."""
        lines = (self.folder / "err.txt").read_text("utf-8", errors="replace").splitlines()
        found = next((line.strip() for line in lines if "--effort" in line), None)
        if found:
            self.effort = None
            write_json(self.folder / "refused", {"detail": found, "choice": True})
            self.stop()

    def _events(self) -> list[dict]:
        *lines, self.rest = (self.rest + self.stream.read()).split(b"\n")
        result = []
        for line in lines:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                result.append(item)
        return result

    def _event(self, item: dict) -> None:
        kind = item.get("type")
        if kind == "assistant":
            self.effort = None
            (self.folder / "finished.json").unlink(missing_ok=True)  # Опоздавшее сообщение продолжило работу.
        elif kind == "result":
            write_json(self.folder / "finished.json", {"at": moment(item)})
        if self.tools is not None:
            self._check_tools(kind, item)
        elif kind == "result" and self.open:
            self.close()
        elif kind == "command_lifecycle" and item.get("state") != "queued":
            self.waiting.discard(item.get("command_uuid"))
        elif kind in {"assistant", "user"}:
            if item.get("isReplay"):
                self.waiting.discard(item.get("uuid"))
            content = (item.get("message") or {}).get("content")
            for part in content if isinstance(content, list) else ():
                if isinstance(part, dict):
                    self._tool(part)

    def _tool(self, part: dict) -> None:
        if part.get("type") == "tool_use":
            command = (part.get("input") or {}).get("command")
            if isinstance(command, str) and HANDOVER.search(command):
                self.handing.add(part.get("id"))
                (self.folder / "held").touch()
                for uid in self.waiting:
                    self.write({"type": "control_request", "request_id": str(uuid4()),
                                "request": {"subtype": "cancel_async_message", "message_uuid": uid}})
        elif part.get("type") == "tool_result" and part.get("tool_use_id") in self.handing:
            self.handing.discard(part["tool_use_id"])
            self.quiet = time.monotonic() + QUIET

    def _check_tools(self, kind: str, item: dict) -> None:
        if self.verified:
            return
        if kind == "system" and item.get("subtype") == "init":
            named = item.get("tools")
            extra = sorted(set(named) - set(self.tools)) if isinstance(named, list) else []
            if isinstance(named, list) and not extra:
                self.verified = True
                (self.folder / "verified").touch()
                if self.probe:
                    self.stop()
                return
            detail = f"Остались инструменты: {', '.join(extra)}." if extra else "Набор инструментов не назван."
        elif kind in {"assistant", "result"}:
            detail = "Набор инструментов не назван."
        else:
            return
        write_json(self.folder / "refused", {"detail": detail})
        self.stop()

    def _send_waiting(self) -> None:
        held = bool(self.handing) or time.monotonic() < self.quiet
        if not held:
            (self.folder / "held").unlink(missing_ok=True)
        for path in sorted(self.inbox.glob("*.json"), key=lambda item: item.stat().st_mtime_ns):
            if held:
                os.replace(path, path.with_suffix(".back"))
                continue
            # После отзыва среда могла бы пропустить повтор с прежним ID.
            uid, text = str(uuid4()), read_json(path).get("text")
            if not text:
                continue  # Файл сейчас занят, прочтём его в следующий раз.
            write_json(path.with_suffix(".sent"), {"uuid": uid})
            path.unlink()
            self.waiting.add(uid)
            self.write({"type": "user", "uuid": uid, "message": {"role": "user", "content": text}})


def run(folder: Path) -> None:
    write_json(folder / "holder.json", identity(os.getpid()))
    launch = read_json(folder / "launch.json")
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
               else {"start_new_session": True})
    with (folder / "out.jsonl").open("wb") as out, (folder / "err.txt").open("wb") as err:
        try:
            child = subprocess.Popen(launch["command"], cwd=launch["cwd"], stdin=subprocess.PIPE,
                                     stdout=out, stderr=err, **options)
        except OSError as exc:
            err.write(str(exc).encode("utf-8"))
            write_json(folder / "exit.json", {"code": None})
            return
        write_json(folder / "child.json", identity(child.pid))
        turn = Turn(folder, launch, child)
        turn.write(launch["input"])
        if turn.tools is None:
            turn.inbox.mkdir(exist_ok=True)
            turn.open = True
        else:
            turn.close()
        while child.poll() is None:
            try:
                turn.step()
            except OSError:
                pass  # Windows: файл сейчас открыт другим процессом. Ход важнее, повторим.
            time.sleep(POLL)
        turn.close()
        turn.step()  # Быстрый процесс завершается раньше, чем прочитан его поток.
        write_json(folder / "exit.json", {"code": child.returncode})


if __name__ == "__main__":
    run(Path(sys.argv[1]))
