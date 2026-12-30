"""Подставной Claude Code: повторяет поток CLI 2.1.354, записанный в опытах."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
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


ALL_TOOLS = ["Bash", "Edit", "Glob", "Grep", "Read", "Write"]


class Input:
    """Сообщения, которые пришли после первого и ждут окончания команды."""

    def __init__(self):
        self.waiting, self.closed = [], False
        Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in sys.stdin.buffer:
            item = json.loads(line)
            if item["type"] == "user":
                emit(type="command_lifecycle", command_uuid=item["uuid"], state="queued")
                self.waiting.append(item)
                continue
            uid = item["request"]["message_uuid"]
            found = [one for one in self.waiting if one["uuid"] == uid]
            for one in found:
                self.waiting.remove(one)
                emit(type="command_lifecycle", command_uuid=uid, state="cancelled")
            emit(type="control_response", response={"subtype": "success", "request_id": item["request_id"],
                                                    "response": {"cancelled": bool(found), "message_uuid": uid}})
        self.closed = True

    def take(self, history):
        """Конец команды: сообщения попадают в текущий ход."""
        texts = []
        while self.waiting:
            item = self.waiting.pop(0)
            text = item["message"]["content"]
            emit(type="user", message=item["message"], uuid=item["uuid"], isReplay=True)
            emit(type="command_lifecycle", command_uuid=item["uuid"], state="started")
            history[-1].setdefault("added", []).append(text)
            texts.append(text)
        return texts


MODEL = "claude-test"
EFFORT = ""
JOURNAL = None  # Переписка в профиле среды. Уровень и полный расход ответа есть только в ней.
SPENT = []  # Расход ответов, по которым ещё не было итога.


def respond(*content, **extra):
    message = {"role": "assistant", "id": f"msg-{time.time_ns()}", "model": MODEL, "content": list(content),
               "usage": {"input_tokens": 2, "cache_read_input_tokens": 100, "output_tokens": 40}}
    SPENT.append(message["usage"])
    late = (JOURNAL.parents[2] / "late").exists()  # Журнал среда дописывает не сразу.
    with (JOURNAL.with_suffix(".late") if late else JOURNAL).open("a", encoding="utf-8") as journal:
        journal.write(json.dumps({"type": "assistant", "isSidechain": False, "timestamp": now(), "message": message,
                                  **({"effort": EFFORT} if EFFORT else {})}, ensure_ascii=False) + "\n")
    emit(type="assistant", parent_tool_use_id=None, uuid=f"{time.time_ns()}", timestamp=now(),
         message={**message, "usage": {**message["usage"], "output_tokens": 1}}, **extra)


def conclude(home, transcript, history, **fields):
    """Итог: расход с прошлого итога и счётчик всей сессии."""
    names = {"input_tokens": "inputTokens", "cache_read_input_tokens": "cacheReadInputTokens",
             "output_tokens": "outputTokens"}
    usage = {name: sum(item[name] for item in SPENT) for name in names}
    models = {MODEL: {new: usage[name] for name, new in names.items()}}
    if (home / "helper").exists():
        models["claude-haiku-5-5"] = {"inputTokens": 7, "outputTokens": 9}
    history[-1].setdefault("spent", []).append(models)
    total = {}
    for spent in (one for item in history for one in item.get("spent", ())):
        for model, numbers in spent.items():
            known = total.setdefault(model, {"contextWindow": 200000})
            for name, value in numbers.items():
                known[name] = known.get(name, 0) + value
    save(transcript, history)  # До итога: после него тест уже читает файл.
    changed = json.loads((home / "changed").read_text("utf-8")) if (home / "changed").exists() else {}
    emit(**{"type": "result", "subtype": "success", "written_at": now(), "modelUsage": total,
            "usage": {**usage, "iterations": SPENT[-1:]}, "model_usage_since_last_result": models,
            "subagent_stats": {"spawned": int("claude-haiku-5-5" in models)}, **fields, **changed})
    SPENT.clear()


def say(text, **extra):
    respond({"type": "text", "text": text}, **extra)


def tool(uid, command, name="Bash"):
    respond({"type": "tool_use", "id": uid, "name": name, "input": {"command": command}})


def tool_result(uid):
    emit(type="user", parent_tool_use_id=None, timestamp=now(), message={
        "role": "user", "content": [{"type": "tool_result", "tool_use_id": uid, "content": "готово"}]})


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    global MODEL, EFFORT, JOURNAL
    args = sys.argv[1:]
    home = Path(os.environ["FAKE_CLAUDE_HOME"])
    asked = args[args.index("--model") + 1] if "--model" in args else ""
    requested = {"sonnet": "claude-sonnet-5-6", "opus": "claude-opus-5-6"}.get(asked, asked or "claude-test")
    MODEL = (home / "overloaded").read_text("utf-8") if (home / "overloaded").exists() else requested
    if "--effort" in args and (home / "no_effort_option").exists():
        sys.exit("error: unknown option '--effort'")
    if "--effort" in args and args[args.index("--effort") + 1] not in {"low", "medium", "high"}:
        print("Warning: Unknown --effort value 'turbo' — ignoring it and using the default effort. "
              "Valid values: low, medium, high.", file=sys.stderr, flush=True)
        time.sleep(.5)  # Настоящая среда запускается ещё дольше.
    tools = ALL_TOOLS
    if "--tools" in args:
        if (home / "no_tools_option").exists():
            sys.exit("error: unknown option '--tools'")
        tools = args[args.index("--tools") + 1].split(",") + (["Bash"] if (home / "extra_tools").exists() else [])
    if "--no-session-persistence" in args:  # Проба режима чтения: команда /cost модель не вызывает.
        if (home / "offline").exists():
            sys.exit((home / "offline").read_text("utf-8"))
        text = json.loads(sys.stdin.buffer.readline())["message"]["content"]
        with (home / "probes").open("a", encoding="utf-8") as log:
            log.write(text + "\n")
        emit(type="system", subtype="init", tools=tools)
        emit(type="result", subtype="success", is_error=False, result="Лимит", total_cost_usd=0)
        return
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
    JOURNAL = home / "projects/copy" / f"{session}.jsonl"
    JOURNAL.parent.mkdir(parents=True, exist_ok=True)
    EFFORT = (args[args.index("--effort") + 1] if "--effort" in args
              else (home / "effort").read_text("utf-8") if (home / "effort").exists() else "")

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
    emit(type="system", subtype="init", session_id=session, model=requested, cwd=os.getcwd(), tools=tools,
         claude_code_version="2.1.354", memory_paths={"auto": str(JOURNAL.with_name("memory"))})
    history.append({"uuid": uid, "text": text, "cwd": os.getcwd(), "args": args, "env": dict(os.environ)})
    save(transcript, history)
    replay()
    sys.stdout.write("посторонняя строка\n")
    for used in (.1, .25):
        window = {"utilization": used, "resetsAt": 4102444800, "status": "allowed"}
        emit(type="rate_limit_event", rate_limit_info=json.loads((home / "limits").read_text("utf-8"))
             if (home / "limits").exists() else {"status": "allowed", "unifiedWindows": {"five_hour": window}})
    if asked and ("no-such" in asked or (home / "withdrawn").exists() and (home / "withdrawn").read_text() == asked):
        answer = f"There's an issue with the selected model ({asked})."
        emit(type="assistant", error="model_not_found", parent_tool_use_id=None, message={
            "role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": answer}]})
        emit(type="result", subtype="success", is_error=True, session_id=session, result=answer,
             terminal_reason="api_error", api_error_status=404, permission_denials=[])
        lifecycle("cancelled")
        return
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
    later = Input()
    if "РАБОТАЙ" in text or (home / "hold").exists():
        number = 0
        tool("work-0", "sleep 5")
        while not (home / "release").exists():
            if later.waiting and (home / "step").exists():  # Команда закончилась, началась следующая.
                (home / "step").unlink()
                tool_result(f"work-{number}")
                for item in later.take(history):
                    say(f"отклик на {item.splitlines()[-1]}")
                save(transcript, history)
                number += 1
                tool(f"work-{number}", "sleep 5")
            if (home / "handover").exists():  # Исполнитель сдаёт задачу.
                tool_result(f"work-{number}")
                tool("handover", "py tasks/set_status.py TASK-042 testing --via handoff-task")
                while not (home / "handed").exists() and not (home / "release").exists():
                    time.sleep(.02)
                (home / "handover").unlink(missing_ok=True)
                tool_result("handover")
                later.take(history)
                save(transcript, history)
                number += 1
                tool(f"work-{number}", "sleep 5")
            time.sleep(.02)
        tool_result(f"work-{number}")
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
        # Выход во время чтения ввода роняет Python, и Windows долго собирает отчёт о сбое.
        end = time.monotonic() + 10
        while not later.closed:
            if time.monotonic() > end:
                os._exit(0)  # Ввод не закрыли. Без уборки Python не падает, и процесс не остаётся в памяти.
            time.sleep(.01)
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
        if (home / "helper").exists():  # Вложенный агент работает на своей модели.
            emit(type="assistant", parent_tool_use_id="agent-1", message={
                "role": "assistant", "model": "claude-haiku-5-5", "content": [{"type": "text", "text": "нашёл"}]})
        say(answer)
    conclude(home, transcript, history, is_error=error, session_id=session, result=answer, permission_denials=denied)
    lifecycle("completed")
    # Как и настоящая среда: сообщение, не успевшее в ход, начинает следующий в том же процессе.
    while not later.closed or later.waiting:
        if later.waiting:
            later.take(history)
            save(transcript, history)
            say("ответ на опоздавшее")
            conclude(home, transcript, history, is_error=False, session_id=session, result="ответ на опоздавшее")
        time.sleep(.01)
    if (home / "slow_exit").exists():
        time.sleep(1)


main()
