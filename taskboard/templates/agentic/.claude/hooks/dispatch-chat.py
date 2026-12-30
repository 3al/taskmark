"""Хук Claude Code: состояние открытого чата и уведомления Taskmark в нём.

Без параметров записывает начало и конец хода и подтверждает показ уведомления.
С параметром `wait` ждёт уведомление в фоне и будит свободный чат кодом 2 (asyncRewake).
Чат ведущего, который закрыли посреди хода, после открытия так же получает сводку и продолжает сам.
Чужие сессии, которых Taskmark не ведёт, пропускаются.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_process import alive, identity, locked, read_json, write_json  # noqa: E402

MARKER = "[taskmark:{}]"
WAIT_SECONDS = 24 * 60 * 60
INBOX = "Входящие Taskmark для ведущего чата."
STALE_SECONDS = 24 * 60 * 60
CLOSING_SECONDS = 3  # Столько ждём закрытия процесса, который уже выдал итог.
JOURNAL_TAIL = 512 * 1024  # Журнал бывает в десятки мегабайт, целиком он не читается.
CONTINUE = (
    "Продолжи работу сейчас с места обрыва, реплики пользователя не жди. Сначала сверь состояние: часть шагов "
    "могла выполниться. Доделай начатое в пределах своих полномочий и сообщи результат. Действие, которое "
    "пользователь сам остановил или отклонил, не повторяй. Приёмку записывай, только если её разрешил пользователь."
)
ASK = (
    "С тех пор прошло больше суток, и решения могли измениться. Сам ничего не доделывай: сверь состояние, "
    "коротко сообщи его пользователю, назови, на чём остановилась работа, и спроси, продолжать ли. До ответа "
    "поручения, карточки и файлы не меняй."
)
REPLY = "Пользователь уже написал в чат. Его реплика важнее: учти сводку вместе с ответом на неё."
OFFLINE = (
    "Taskmark сейчас не отвечает, поэтому сводки поручений нет. Сверь их через dispatch status, когда доска "
    "заработает. До сверки поручениями не управляй: их мог принять другой чат."
)


def return_unshown(chat: Path) -> None:
    """Выдано ожиданию, но не попало в переписку: сообщение ждёт снова."""
    for path in (chat / "taken").glob("*.json"):
        if not (chat / "shown" / path.name).exists():
            os.replace(path, chat / "inbox" / path.name)


def working(attempt: Path) -> bool:
    return any(alive(read_json(attempt / name)) for name in ("holder.json", "child.json"))


def outdated(chat: Path, state: dict, patience: float = 0) -> str:
    """Переписку продолжил фоновый ход, и это окно его не видит."""
    since, end = state.get("opened", 0), time.monotonic() + patience
    changed = False
    for attempt in chat.parent.glob("messages/*/[0-9]*"):
        while working(attempt):
            if time.monotonic() > end or not (attempt / "finished.json").exists():
                return "Агент сейчас работает в этой переписке в фоне. Дождитесь окончания, затем откройте её заново: "
            time.sleep(.05)
        for name in ("launch.json", "exit.json"):
            # Процесс закрывается позже, чем готова переписка. Время итога точнее времени выхода.
            finished = read_json(attempt / "finished.json").get("at") if name == "exit.json" else None
            try:
                changed |= (finished or (attempt / name).stat().st_mtime) > since
            except OSError:
                pass
    return "Переписка продолжилась в фоне. Откройте её заново: " if changed else ""


def cut_turn(chat: Path, state: dict) -> dict:
    """Ход, который не закончился до открытия чата. Прерванный при открытом чате сюда не входит."""
    last = max(((read_json(path), path.stem) for path in (chat / "turns").glob("*.json")),
               key=lambda item: item[0].get("started", 0), default=({}, ""))
    record, turn = last
    if (not record.get("started") or record.get("state") == "completed" or turn == state.get("turn")
            or record["started"] >= state.get("opened", 0)):
        return {}
    claim = read_json(chat / "summary.json")
    return {"id": turn, "started": record["started"],
            "told": claim.get("turn") == turn and claim.get("process") == state.get("process")}


def ask_board(chat: Path, interrupted: bool) -> dict | None:
    """Ответ доски о входящих. None — доска не отвечает, пустой — отказала."""
    script = Path(__file__).absolute().parents[2] / "tasks" / "set_status.py"
    if not read_json(chat.parent / "session.json").get("lead") or not script.is_file():
        return {}
    env = {key: value for key, value in os.environ.items()
           if key not in {"CODEX_SESSION_ID", "CODEX_THREAD_ID", "TASKMARK_EXECUTOR"}}
    env.update(CLAUDECODE="1", CLAUDE_CODE_SESSION_ID=chat.parent.name, PYTHONIOENCODING="utf-8")
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    command = [sys.executable, str(script), "dispatch", "inbox", *(["--interrupted"] if interrupted else [])]
    try:
        response = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=10 if interrupted else 5,
                                  env=env, cwd=script.parents[1], **options)
        if response.returncode:
            return None if "Ответ Taskmark не получен" in response.stderr else {}
        found = json.loads(response.stdout)
        return found if isinstance(found, dict) else {}
    except subprocess.TimeoutExpired:
        return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def read_inbox(chat: Path, turn: dict, replying: bool = False) -> str:
    """События, накопленные, пока ведущий чат был закрыт, и сводка, если его прошлый ход оборвался."""
    found = ask_board(chat, bool(turn))
    if found is None:
        found = {} if replying else {"summary": OFFLINE, "open": True}
    parts = []
    stale = turn and time.time() - turn["started"] > STALE_SECONDS
    if turn and found.get("summary") and (found.get("open") or not stale):
        # Русская буква внутри формата роняет Python 3.10 на Windows с западной кодировкой.
        moment = " в ".join(time.strftime(part, time.localtime(turn["started"])) for part in ("%d.%m", "%H:%M"))
        parts.append(f"{INBOX} Это сводка сохранённого состояния, а не слова пользователя.\n\n"
                     f"Прошлый ход этого чата начался {moment} и не закончился. "
                     f"{REPLY if replying else ASK if stale else CONTINUE}\n\n{found['summary']}")
    if found.get("events"):
        parts.append(
            f"{INBOX} Это сохранённые события, а не слова пользователя. Сверь их с поручением и карточкой "
            "и сообщи пользователю. Для каждого обработанного события выполни "
            "`py tasks/set_status.py dispatch seen TASK-NNN --event-id ID` (python3 на macOS/Linux), "
            "подставив task_id и id события, включая значение queue. Для вопроса вынеси на решение только то, "
            "что требует человека. Приёмку записывай, когда пользователь явно сообщил результат проверки. "
            "События прохода сверяй через dispatch queue status по queue_id. События в JSON:\n"
            + json.dumps(found["events"], ensure_ascii=False))
    return "\n\n".join(parts)


def effort_level(payload: dict) -> str:
    """Уровень рассуждений хода. Из журнала чата берётся только это поле последнего ответа."""
    effort = payload.get("effort")
    level = effort.get("level") if isinstance(effort, dict) else None
    if isinstance(level, str) and level:
        return level
    try:
        with open(payload.get("transcript_path") or "", "rb") as journal:
            journal.seek(max(0, journal.seek(0, os.SEEK_END) - JOURNAL_TAIL))
            lines = journal.read().splitlines()
    except (OSError, TypeError, ValueError):
        return ""
    for line in reversed(lines):
        if b'"effort"' not in line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue  # Первая строка хвоста начинается с середины.
        if isinstance(item, dict) and item.get("type") == "assistant" and not item.get("isSidechain"):
            return item["effort"] if isinstance(item.get("effort"), str) else ""
    return ""


def finish_turn(chat: Path, state: dict, result: str, payload: dict | None = None) -> None:
    """Записать исход хода, который человек вёл в самом чате."""
    path = chat / "turns" / f"{state.pop('turn', '')}.json"
    record = read_json(path)
    if record:
        write_json(path, {**record, "state": result,
                          "answer": (payload or {}).get("last_assistant_message") or "",
                          "model": (payload or {}).get("model") or "",
                          "effort": effort_level(payload) if payload else ""})


def event(chat: Path, payload: dict) -> int:
    name = payload.get("hook_event_name")
    state = read_json(chat / "state.json")
    if name == "SessionStart":
        pid = os.environ.get("CLAUDE_PID", "")
        process = identity(int(pid)) if pid.isdigit() else None
        # Сжатие или повторный запуск хука посреди хода: чат тот же, ход продолжается.
        same = payload.get("source") == "compact" or bool(
            process and state.get("busy") and state.get("process") == process)
        state = {"open": True, "process": process, "busy": state.get("busy", False) if same else False,
                 "opened": state.get("opened", 0) if same else time.time(),
                 **({"turn": state["turn"]} if same and state.get("turn") else {})}
        return_unshown(chat)
    elif name == "UserPromptSubmit":
        problem = outdated(chat, state, CLOSING_SECONDS)
        if problem:
            print(f"{problem}/resume {chat.parent.name}", file=sys.stderr, flush=True)
            return 2  # Ввод отменяется, текст виден человеку.
        for path in (chat / "shown").glob("*.json"):
            shown = read_json(path)
            if not shown.get("stage"):  # Показано, но ход прервали: событие вернётся во входящие.
                write_json(path, {**shown, "stage": "interrupted"})
        finish_turn(chat, state, "interrupted")  # Прерванный с клавиатуры ход Stop не присылает.
        state.update(open=True, busy=True, turn=str(uuid4()))
        (chat / "turns").mkdir(exist_ok=True)
        write_json(chat / "turns" / f"{state['turn']}.json", {"started": time.time()})
        for path in (chat / "taken").glob("*.json"):
            if MARKER.format(path.stem) in str(payload.get("prompt") or ""):
                write_json(chat / "shown" / path.name, {"prompt_id": payload.get("prompt_id")})
    elif name in {"Stop", "StopFailure"}:
        # Чат, взятый на учёт посреди хода, свой SessionStart пропустил.
        pid = os.environ.get("CLAUDE_PID", "")
        if not state.get("process") and pid.isdigit():
            state["process"] = identity(int(pid))
        state.update(open=True, busy=False)
        finish_turn(chat, state, "completed" if name == "Stop" else "failed", payload)
        for path in (chat / "shown").glob("*.json"):
            shown = read_json(path)
            if not shown.get("stage") and shown.get("prompt_id") == payload.get("prompt_id"):
                write_json(path, {**shown, "stage": "done" if name == "Stop" else "failed",
                                  "answer": payload.get("last_assistant_message") or "",
                                  "model": payload.get("model") or ""})
        return_unshown(chat)
    elif name == "SessionEnd":
        finish_turn(chat, state, "interrupted")
        state.update(open=False, busy=False)
        (chat / "summary.json").unlink(missing_ok=True)
        return_unshown(chat)
    else:
        return 0
    write_json(chat / "state.json", state)
    return 0


def open_chat(chat: Path, state: dict, owner: str) -> bool:
    """Начать ход накопленными событиями и сводкой. Хук мог сработать дважды, сообщение выдаётся один раз."""
    turn = cut_turn(chat, state)
    if turn.get("told"):
        return False
    text = read_inbox(chat, turn)
    if not text:
        return False
    with locked(chat.parent / "lock"):
        state = read_json(chat / "state.json")
        if state.get("busy") or read_json(chat / "waiter.json").get("owner") != owner:
            return False
        if turn:
            write_json(chat / "summary.json", {"turn": turn["id"], "process": state.get("process")})
        print(text, file=sys.stderr, flush=True)
    return True


def wait(chat: Path, name: str) -> int:
    owner, end = uuid4().hex, time.monotonic() + WAIT_SECONDS
    write_json(chat / "waiter.json", {"owner": owner})
    # При старте чата обе команды хука идут одновременно.
    grace = time.monotonic() + 2
    check_inbox = name == "SessionStart"
    while time.monotonic() < end:
        state = read_json(chat / "state.json")
        if read_json(chat / "waiter.json").get("owner") != owner:
            return 0  # У чата одно ожидание, следующее уже запущено.
        gone = not state.get("open") or (state.get("process") and not alive(state["process"]))
        if gone and time.monotonic() > grace:
            return 0
        if not gone and not state.get("busy") and not outdated(chat, state):
            if check_inbox:  # Новые события ждут: иначе ход начался бы с них, без сводки.
                if time.monotonic() > grace:
                    check_inbox = False
                    if open_chat(chat, state, owner):
                        return 2
            else:
                for path in sorted((chat / "inbox").glob("*.json"), key=lambda item: item.stat().st_mtime_ns):
                    message = read_json(path)
                    os.replace(path, chat / "taken" / path.name)
                    print(f"{MARKER.format(path.stem)} {message.get('text', '')}", file=sys.stderr, flush=True)
                    return 2
        time.sleep(.3)
    return 0


def main() -> int:
    sys.stderr.reconfigure(encoding="utf-8")
    payload = json.loads(sys.stdin.buffer.read() or b"{}")
    session = str(payload.get("session_id") or "")
    # Фоновый ход запускает те же хуки, но открытым чатом не является.
    if os.environ.get("TASKMARK_AGENT_TURN") or not re.fullmatch(r"[0-9a-fA-F-]{36}", session):
        return 0
    root = Path(os.environ.get("TASKMARK_AGENTS_DIR") or Path.home() / ".taskboard/agents/claude")
    chat = root / session / "chat"
    if not chat.is_dir():
        return 0
    if sys.argv[1:2] == ["wait"]:
        return wait(chat, payload.get("hook_event_name") or "")
    # Общая с адаптером блокировка: ввод в окне и ответ с доски не разойдутся.
    with locked(chat.parent / "lock"):
        turn = cut_turn(chat, read_json(chat / "state.json"))
        code = event(chat, payload)
    prompt = str(payload.get("prompt") or "")
    if code == 0 and payload.get("hook_event_name") == "UserPromptSubmit" and not (
            INBOX in prompt or "[taskmark:" in prompt):
        text = read_inbox(chat, {} if turn.get("told") else turn, replying=True)
        if text:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit", "additionalContext": text}}))
    return code


if __name__ == "__main__":
    sys.exit(main())
