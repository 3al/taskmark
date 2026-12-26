"""Подставной Claude Code: повторяет поток CLI 2.1.354, записанный в опытах."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def emit(**event):
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def save(path, history):
    """Заменить файл целиком: тест читает его, не дожидаясь конца записи."""
    ready = path.with_suffix(".new")
    ready.write_text(json.dumps(history, ensure_ascii=False), "utf-8")
    for _ in range(100):
        try:
            return ready.replace(path)
        except PermissionError:  # Windows не заменяет файл, который сейчас читают
            time.sleep(.02)
    sys.exit("Не удалось сохранить историю")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    home = Path(os.environ["FAKE_CLAUDE_HOME"])
    resume = "--resume" in args
    session = args[args.index("--resume" if resume else "--session-id") + 1]
    message = json.loads(sys.stdin.buffer.readline())
    uid, text = message["uuid"], message["message"]["content"]
    transcript = home / f"{session}.json"
    if "НЕ_ЗАПУСТИЛСЯ" in text and not (home / "fixed").exists():
        sys.exit("Команда запуска недоступна")
    if (home / "offline").exists():  # Обёртка запуска не дождалась сети.
        sys.exit((home / "offline").read_text("utf-8"))
    if resume != transcript.exists():
        sys.exit("No conversation found" if resume else "Session ID is already in use")
    history = json.loads(transcript.read_text("utf-8")) if resume else []

    def replay():
        emit(type="user", message=message["message"], session_id=session, uuid=uid, isReplay=True)

    def lifecycle(state):
        emit(type="command_lifecycle", command_uuid=uid, state=state, session_id=session)

    if any(item["uuid"] == uid for item in history):
        replay()
        lifecycle("completed")  # Прерванная работа при этом не продолжается.
        return
    lifecycle("queued")
    lifecycle("started")
    emit(type="system", subtype="init", session_id=session, model="claude-test", cwd=os.getcwd())
    history.append({"uuid": uid, "text": text, "cwd": os.getcwd(), "args": args, "env": dict(os.environ)})
    save(transcript, history)
    replay()
    sys.stdout.write("посторонняя строка\n")
    if "КОМАНДА" in text:
        emit(type="assistant", parent_tool_use_id=None, timestamp=now(), message={
            "role": "assistant", "model": "claude-test", "content": [
                {"type": "tool_use", "id": "tool-1", "name": "Bash",
                 "input": {"command": "deploy --token СЕКРЕТ", "description": "полный прогон тестов"}}]})
        # Программа работает, пока тест не попросит её затихнуть.
        code = ("import sys, time; from pathlib import Path\n"
                "home, busy = Path(sys.argv[1]), sys.argv[2] == '1'\n"
                "while not (home / 'release').exists():\n"
                "    end = time.time() + .05\n"
                "    while busy and time.time() < end: pass\n"
                "    busy = busy and not (home / 'quiet').exists()\n"
                "    time.sleep(.01 if busy else .5)\n")
        program = subprocess.Popen([sys.executable, "-c", code, str(home), str(int("ЗАНЯТА" in text))])
        while program.poll() is None:
            emit(type="tool_progress", tool_name="Bash", parent_tool_use_id="tool-1", heartbeat=True,
                 description="полный прогон тестов", written_at=now())
            time.sleep(.2)
        emit(type="user", parent_tool_use_id=None, timestamp=now(), message={
            "role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool-1", "content": "готово"}]})
    if "РАБОТАЙ" in text:
        while not (home / "release").exists():
            time.sleep(.05)
    if "ОБРЫВ" in text:
        os._exit(1)
    denied, error, answer = [], False, f"ответ {len(history)}"
    if (home / "no_api").exists():  # Сам Claude Code работает, но связи с сервером нет.
        answer = (home / "no_api").read_text("utf-8")
        emit(type="assistant", error="unknown", message={
            "role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": answer}]})
        emit(type="result", subtype="success", is_error=True, session_id=session, result=answer,
             terminal_reason="api_error", api_error_status=None, permission_denials=[])
        lifecycle("completed")
        return
    if "ОТКАЗ" in text:
        emit(type="system", subtype="permission_denied", tool_name="Bash",
             message="Permission to use Bash has been denied.")
        denied = [{"tool_name": "Bash", "tool_input": {}}]
    if "ЛИМИТ" in text or (home / "limit").exists():
        emit(type="rate_limit_event", rate_limit_info={
            "status": "rejected", "rateLimitType": "five_hour", **json.loads(
                (home / "limit").read_text("utf-8") if (home / "limit").exists() else '{"resetsAt": 4102444800}')})
        error, answer = True, "You've hit your limit"
    else:
        emit(type="assistant", message={"role": "assistant", "model": "claude-test",
                                        "content": [{"type": "text", "text": answer}]})
    emit(type="result", subtype="success", is_error=error, session_id=session, result=answer,
         permission_denials=denied)
    lifecycle("completed")


main()
