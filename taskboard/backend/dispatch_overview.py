"""Обзор проектов, история поручений и статистика за период."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
from pathlib import Path

from backend import dispatch_display
from backend import config, dispatch, dispatch_choice, dispatch_limits, dispatch_transfer, env_fitness, registry
from backend.board_parser import parse_board
from backend.chat_open import run_commands
from backend.stall import annotate_stall, stall_of
from backend.statuses import load_pipeline
from backend.task_parser import parse_task


_STATISTICS = ("ready", "accepted", "completed")


def _load_history(db, runs, *, dialogue=False):
    run_by_id = {run["id"]: run for run in runs}
    for run in runs:
        run["events"] = []
        run["replies"] = []
        if dialogue:
            run["messages"] = []
    if run_by_id:
        placeholders = ",".join("?" for _ in run_by_id)
        for entry in db.execute(f"""
            SELECT id, run_id, kind, text, occurred_at, question_id, request_id, origin, details FROM dispatch_events
            WHERE run_id IN ({placeholders}) ORDER BY id
        """, tuple(run_by_id)):
            run_by_id[entry["run_id"]]["events"].append(dict(entry))
        for reply in db.execute(f"""
            SELECT id, run_id, text, state, question_id, question_version, source, request_id FROM dispatch_replies
            WHERE run_id IN ({placeholders}) ORDER BY question_version
        """, tuple(run_by_id)):
            run_by_id[reply["run_id"]]["replies"].append(dict(reply))
        if dialogue:
            for message in db.execute(f"""
                SELECT id, run_id, request_id, text, state, detail, source, event_id FROM dispatch_messages
                WHERE run_id IN ({placeholders}) ORDER BY event_id
            """, tuple(run_by_id)):
                run_by_id[message["run_id"]]["messages"].append(dict(message))


ACCEPTED_PHASES = dispatch.ACCEPTED_PHASES
_CURRENT_RUNS = """
    SELECT run.* FROM dispatch_runs run
    WHERE run.id IN (
        SELECT MAX(id) FROM dispatch_runs
        WHERE kind <> 'discard' AND resolution IS NOT 'queue_invalidated'
        GROUP BY tasks_dir, task_id
    )
    AND run.state NOT IN ('paused', 'closed')
    AND NOT EXISTS (SELECT 1 FROM dispatch_events event WHERE event.run_id = run.id
                    AND event.kind IN ('accepted', 'completed'))
    ORDER BY run.id DESC
"""


def _open_assignment(run: dict, accepted: bool, tasks_dir: Path, pipeline) -> dict | None:
    """Карточка поручения, которое ещё не закрыто, иначе None."""
    if run["state"] == "ready" and accepted:
        return None
    task = parse_task(tasks_dir, run["task_id"])
    if task and dispatch.assignment_open(pipeline, task["meta"].get("status", ""), run["state"]):
        return task
    return None


def available() -> bool:
    """Нужна ли панель: включён режим хотя бы в одном проекте или есть незакрытое поручение."""
    projects = [Path(p["tasks_dir"]) for p in registry.list_projects().get("projects", [])]
    if any(dispatch.enabled(tasks_dir) for tasks_dir in projects):
        return True
    if not dispatch.store.path.is_file():
        return False
    try:
        with dispatch.store.connection() as db:
            runs = [dict(row) for row in db.execute(_CURRENT_RUNS)]
            accepted = {tuple(row) for row in db.execute(
                f"SELECT tasks_dir, task_id FROM dispatch_workspaces WHERE phase IN {ACCEPTED_PHASES}")}
    except (OSError, sqlite3.Error):
        return False  # Список проектов нужен доске и без базы поручений.
    pipelines = {}
    for run in runs:
        tasks_dir = Path(run["tasks_dir"])
        if tasks_dir not in projects:
            continue
        if tasks_dir not in pipelines:
            pipelines[tasks_dir] = load_pipeline(config.load_project_config(tasks_dir))
        if _open_assignment(run, (run["tasks_dir"], run["task_id"]) in accepted, tasks_dir, pipelines[tasks_dir]):
            return True
    return False


def _read_overview() -> tuple[list, list, dict, dict, dict]:
    if not dispatch.store.path.is_file():
        return [], [], {}, {}, {}
    with dispatch.store.connection() as db:
        db.execute("BEGIN")
        # Закрытые поручения доступны через историю. Здесь нужны работа,
        # остановки, проверка и отдельный список папок после приёмки.
        runs = [dict(row) for row in db.execute(_CURRENT_RUNS)]
        for run in runs:
            run["recovery"] = dispatch.Store._recovery_view(db, run)
            returned = dispatch.Store._last_return(db, run["id"])
            run["return_state"] = returned and returned["state"]
            run["return_detail"] = returned and returned["detail"]
            run["earlier"] = dispatch.Store._earlier(db, run)
        _load_history(db, runs, dialogue=True)
        _load_history(db, [former for run in runs for former in run["earlier"]])
        workspaces = [dict(row) for row in db.execute(f"""
            SELECT work.tasks_dir, work.task_id, work.cwd, work.detail, work.phase, work.retired, (
                SELECT MAX(event.occurred_at) FROM dispatch_events event
                JOIN dispatch_runs owner ON owner.id = event.run_id
                WHERE owner.tasks_dir = work.tasks_dir AND owner.task_id = work.task_id AND owner.cwd = work.cwd
                  AND event.kind = 'accepted'
            ) AS accepted_at
            FROM (SELECT tasks_dir, task_id, cwd, detail, phase, 0 AS retired FROM dispatch_workspaces
                  UNION ALL SELECT tasks_dir, task_id, cwd, detail, phase, 1 FROM dispatch_retired_workspaces) work
            WHERE work.phase IN {ACCEPTED_PHASES}
            ORDER BY accepted_at, work.tasks_dir, work.task_id
        """)]
        # Законченный проход остаётся на экране, пока не приняты все взятые в нём задачи.
        # Возвращённая после приёмки задача держит на экране проход, о завершении которого ещё не сообщали.
        returned = [row["id"] for row in db.execute("""
            SELECT id FROM dispatch_queues queue WHERE state = 'finished' AND mode <> 'once' AND NOT EXISTS (
                SELECT 1 FROM dispatch_events WHERE queue_id = queue.id AND kind = 'queue_finished')
        """) if dispatch.Store._returned_to_work(db, row["id"])]
        queues, finished = {}, defaultdict(list)
        for row in db.execute(f"""
            SELECT id, tasks_dir, task_ids, max_tasks, lead_harness, executor_harness, source_session_id, mode, state, detail, candidate,
                   proposal_id, approved, current_run, request
            FROM dispatch_queues queue WHERE state <> 'finished' OR id IN ({','.join('?' * len(returned))}) OR (mode <> 'once' AND EXISTS (
                SELECT 1 FROM dispatch_runs run WHERE run.queue_id = queue.id AND run.state NOT IN ('paused', 'closed')
                AND NOT EXISTS (SELECT 1 FROM dispatch_events event WHERE event.run_id = run.id
                                AND event.kind IN ('accepted', 'completed'))))
            ORDER BY id DESC
        """, returned):
            if row["state"] == "finished":
                finished[row["tasks_dir"]].append(dict(row))
            else:
                queues[row["tasks_dir"]] = dict(row)
        visible_queues = [*queues.values(), *(item for items in finished.values() for item in items)]
        for queue in visible_queues:
            queue["pause"] = dispatch.Store._queue_pause(db, queue)
            occupant = dispatch.Store._occupant(db, Path(queue["tasks_dir"]))
            queue["occupant"] = occupant and {"run_id": occupant["id"], "task_id": occupant["task_id"]}
            queue["history"] = dispatch.Store._queue_history(db, queue["id"])
            # После возврата принятой задачи её состояние в проходе задаёт новое поручение.
            queue["taken"] = [dispatch.Store._reopened(db, run) or run for run in queue["history"]]
            queue["accepted"] = {run["id"] for run in queue["taken"] if db.execute(
                "SELECT 1 FROM dispatch_events WHERE run_id = ? AND kind = 'accepted'", (run["id"],)).fetchone()}
        dispatch_transfer.timeline(db, runs, visible_queues)
        observations = {row["session_id"]: dict(row) for row in db.execute("""
            SELECT session_id, state, model, requested_model, reasoning_effort, chat_name, observed_at FROM dispatch_participants
        """)}
    return runs, workspaces, queues, finished, observations


def _composition(tasks_dir, pipeline, current, tasks, assignments):
    """Состав прохода для обзора и передачи. Запуск и приёмка учитываются отдельно."""
    allowed = json.loads(current["task_ids"])
    history = current["history"]
    runs = {run["task_id"]: run for run in current["taken"]}
    todo = {task["id"]: task for task in tasks}
    finished = current["state"] == "finished"
    # Вся To Do меняется. Показываем её текущий срез и выданные поручения.
    # Законченный проход новых задач не возьмёт, в нём остаются только взятые.
    scope = set(runs) if finished else set(allowed) if allowed else set(todo) | set(runs)
    order = dict.fromkeys([*todo, *runs, *allowed])
    members = []
    counts = dict(accepted=0, open=0, waiting=0)
    for task_id in order:
        if task_id not in scope:
            continue
        run = runs.get(task_id)
        entry = todo.get(task_id, {})
        task = None if entry and not run else parse_task(tasks_dir, task_id)
        meta = (task or {}).get("meta", {})
        status = meta.get("status", "")
        stall = entry or stall_of(meta)
        if run and run["id"] in current["accepted"]:
            state, detail = "accepted", "Принята"
        elif run and run["state"] not in {"closed", "paused"} and task and dispatch.assignment_open(pipeline, status, run["state"]):
            state = "open"
            detail = {"ready": "На проверке", "failed": "Ошибка запуска", "queued": "Запуск в очереди",
                      "starting": "Запускается", "idle": "Остановлена", "suspended": "Приостановлена",
                      "returning": "Ожидает доработки"}.get(run["state"], "В работе")
            assignment = assignments.get(run["id"], {})
            delivery = assignment.get("reply_delivery")
            if assignment.get("display_state") == "interrupted" and delivery == "delivered":
                detail = "Ход прервался · Ответ передан"
            elif delivery:
                detail = {"pending": "Ответ ожидает доставки", "delivered": "Ответ передан",
                          "failed": "Ответ не доставлен"}[delivery]
            elif run["question_id"]:
                detail = "Ждёт ответа"
        elif not entry and (not task or status != pipeline.action("pick")):
            state, detail = "other", pipeline.label_of(status) if status else "Карточка недоступна"
        else:
            state, detail = "waiting", "Ожидает запуска"
            if current["candidate"] == task_id:
                detail = "Запуск подтверждён" if current["approved"] else "Ждёт подтверждения"
        if state == "waiting" and finished:
            continue
        if state == "waiting" and stall.get("paused"):
            detail = "Пауза · " + stall["paused"]
        if state == "waiting" and stall.get("blocked_by"):
            detail = "Ждёт " + ", ".join(stall["blocked_by"])
        counts[state] = counts.get(state, 0) + 1
        members.append(dict(id=task_id, title=meta.get("title") or entry.get("title"),
                            state=state, detail=detail, run_id=run["id"] if run else None))
    return dict(id=current["id"], all_tasks=not allowed, max_tasks=current["max_tasks"],
                started=sum(dispatch.run_started(run) for run in history), counts=counts, members=members)


def _pass(tasks_dir: Path, pipeline, current: dict | None, tasks: list, assignments: dict) -> dict:
    """Проход для панели: состав, состояние и то, чего он ждёт. Без прохода поля пустые."""
    if not current:
        return dict.fromkeys(("composition", "mode", "candidate", "request", "occupant", "lead", "detail", "pause"),
                             None) | {"state": "idle"}
    state = current["state"]
    if state == "active" and current["proposal_id"]:
        state = "approved" if current["approved"] else "confirming"
    composition = _composition(tasks_dir, pipeline, current, tasks, assignments)
    pause = current["pause"]
    if pause:
        # После остановленной задачи начнутся новые, если проходу есть что выдать.
        free = {task["id"] for task in tasks if not task.get("stalled")}
        pause = {**pause, "more": (current["max_tasks"] is None or len(current["history"]) < current["max_tasks"])
                 and any(task["state"] == "waiting" and task["id"] in free for task in composition["members"])}
    executor = dispatch.queue_executor(current)
    return {"executor_label": dispatch.HARNESS_NAMES[executor] if executor != current["lead_harness"] else "",
            "composition": composition, "pause": pause, "state": state, "mode": current["mode"],
            "candidate": current["candidate"] if state in {"confirming", "approved"} else None,
            "request": current["request"], "occupant": current["occupant"], "lead": current["source_session_id"],
            "detail": current["detail"], "lead_transfers": current.get("lead_transfers", [])}


def _queue(tasks_dir: Path, cfg: dict, pipeline, current: dict | None, finished: list, assignments: dict) -> tuple[dict, list]:
    """Очередь To Do с открытым проходом и законченные проходы, где ещё есть поручения."""
    try:
        board = parse_board(tasks_dir / cfg["board_file"], pipeline)
    except (OSError, UnicodeError):
        board = {"columns": []}
    column = next((col for col in board["columns"] if col["status"] == pipeline.action("pick")), None)
    tasks = []
    if column:
        annotate_stall(tasks_dir, {"columns": [column]}, pipeline)
        for group in column["groups"]:
            for task in group["tasks"]:
                tasks.append({key: task[key] for key in ("id", "title", "stalled", "paused", "blocked_by")
                              if key in task})
    current, *finished = [_pass(tasks_dir, pipeline, item, tasks, assignments) for item in [current, *finished]]
    # Взятая задача видна поручением, даже если её карточка ещё лежит в To Do.
    assigned = {run["task_id"] for run in assignments.values()}
    tasks = [task for task in tasks if task["id"] not in assigned]
    stalled = sum(bool(task.get("stalled")) for task in tasks)
    return {**current, "tasks": tasks, "total": len(tasks), "available": len(tasks) - stalled,
            "stalled": stalled}, finished


def _participant(role: str, harness: str, session: str | None, observations: dict, cutoff: str) -> dict:
    observation = observations.get(session, {})
    fresh = observation.get("observed_at", "") >= cutoff
    model, effort = observation.get("model"), observation.get("reasoning_effort")
    return {"role": role, "harness": harness, "session_id": session, "model": model, "reasoning_effort": effort,
            "label": dispatch_choice.known_label(harness, model, effort),
            "chat_name": observation.get("chat_name"),
            "state": observation["state"] if fresh else "unknown"}


_EXECUTOR_DETAILS = {
    "question": "Открыт вопрос по поручению",
    "input": "Ждёт ввода в чате",
    "interrupted": "Ход прервался, поручение ждёт продолжения",
    "stopped": "Ход остановлен по команде пользователя",
    "limit": "Лимит исчерпан",
    "limit_wait": "Ждёт восстановления лимита",
    "network": "Ждёт, когда появится сеть",
    "place": "Ждёт, когда освободится проект",
    "ready": "Передал результат на проверку",
}


def _executor_detail(run: dict, state: str, executor: dict, activity) -> str | None:
    if state in _EXECUTOR_DETAILS:
        return _EXECUTOR_DETAILS[state]
    if executor["state"] == "unknown" and executor["session_id"] and state in {"running", "reconcile", "idle"}:
        return "Состояние исполнителя не подтверждено"
    if executor["state"] == "working" and state == "running":
        note = dispatch_display.current_event(run, "executor_note", (activity or {}).get("started"))
        if note:
            executor["detail_at"] = note["occurred_at"]
            return note["text"]
    return None


def _waiting_since(run, state):
    if state == "return_failed":
        # Отказ и служебное событие пишутся вместе. Поздние ошибки не сбрасывают ожидание.
        return next((event["occurred_at"] for event in reversed(run["events"])
                     if event["kind"] == "blocked" and event["origin"] == "service"
                     and not event["request_id"] and event["text"] == run["return_detail"]), None)
    kinds = {"question": {"question", "recovery_question"}, "ready": {"ready"},
             "reply_failed": {"blocked"}}.get(state)
    for event in reversed(run["events"]):
        kind = event["kind"]
        if kinds is not None:
            if kind not in kinds:
                continue
        elif kind not in {"blocked", "failed", "turn_silent"} and not kind.startswith("recovery_"):
            continue
        return event["occurred_at"]
    return None


def _interrupted(run: dict) -> bool:
    return dispatch.turn_interrupted(run, (run["recovery"] or {}).get("reason"))


_ANSWERS = {"lead_reply": "Получен ответ через ведущего.", "reply": "Получен ответ с доски.",
            "telegram_reply": "Получен ответ через Telegram."}
# Служебная строка диспетчера, за которой в той же записи идёт текст ведущего.
_WITH_REMARKS = {"return_queued", "return_added"}
_ROLES = {"executor": "Исполнитель", "lead": "Ведущий", "service": "Диспетчер",
          "unknown": "Источник неизвестен"}


def _event_view(event, run):
    item = {k: v for k, v in event.items() if k not in {"request_id", "question_id", "origin", "details", "answer"}}
    if event.get("details"):
        item["details"] = event["details"]
    kind, origin = event["kind"], event.get("origin")
    if kind == "blocked" and not origin and not event.get("request_id"):
        origin = "service"  # Исполнитель сообщает о блокировке только с ID.
    role = "service"
    if kind == "blocked":
        role = {"executor": "executor", "service": "service", "refresh": "service"}.get(origin, "unknown")
    elif kind in {"executor_note", "question", "summary", "result", "checked", "delivery"}:
        role = "executor"
    elif kind in {"lead_note", "returned", "recovery_question", "remarks"}:
        role = "lead"
    item.update(role=role, source="Скрипт" if kind == "script_note" else _ROLES[role],
                important=kind in {"blocked", "failed", "turn_silent", "recovery_limit", "recovery_unavailable"}
                or kind in dispatch.STOPPED_EVENTS)
    text = event["text"]
    if origin in {"refresh", "service"} and text.startswith("Не удалось проверить окружение:"):
        reason = "Не удалось получить сводку." if origin == "refresh" else "Операция остановлена."
        item.update(text=reason + " Не удалось проверить окружение проекта.",
                    action=("Проверьте баннеры обновлений и сверьте обе рабочие папки. Затем повторите запрос."
                            if "баннер" in text else
                            "Причина и следующий шаг названы в подробностях. Затем повторите запрос."),
                    details=text)
    elif kind == "executor_replaced":
        # Первые записи о замене называли и адрес прежней сессии.
        item["text"] = re.sub(r" \([\w-]+\)(?= →)", "", text)
    elif kind == "recovery_limit":
        # Старые события (включая №414) хранят ответ Codex между двумя русскими подписями.
        old = re.fullmatch(r"Лимит исчерпан\. (.+) (Ожидаемое восстановление — .+|Срок неизвестен\..*)",
                           text, re.DOTALL)
        if old and not item.get("details"):
            item.update(text="Лимит исчерпан. " + old[2], details=old[1])
    elif kind.startswith(dispatch.RECOVERY_PREFIX):
        reason, action = dispatch.recovery_text(kind.removeprefix(dispatch.RECOVERY_PREFIX), run)
        if action and text.startswith(reason):
            item.update(text=reason, action=action)
            if text[len(reason):].strip() not in ("", action):
                item["details"] = text
    elif item["important"] and role == "service" and "\n" in text:
        item.update(text=text.splitlines()[0], details=text)
    if item["important"]:
        for key in ("text", "details"):
            if item.get(key):
                item[key] = dispatch_display.error_text(item[key])
    return item


def _plain(text: str) -> str:
    return " ".join(text.split())


def _note_after(events: list[dict], start: int) -> dict | None:
    """Первая запись исполнителя после ответа, пока не начался следующий шаг."""
    for event in events:
        if event["id"] <= start:
            continue
        if event["kind"] in {"question", "recovery_question", "ready", "returned"}:
            return None
        if event["kind"] == "executor_note":
            return event
    return None


def _decisions(run: dict) -> tuple[dict, set]:
    """Решения по версиям вопросов и записи, которые отдельно показывать не нужно."""
    recorded = {event["request_id"]: event["id"] for event in run["events"] if event["kind"] in _ANSWERS}
    linked = {event["request_id"]: event for event in run["events"] if event["kind"] == "decision"}
    decisions, absorbed = {}, set()
    for reply in run["replies"]:
        version, answer = reply["question_version"], _plain(reply["text"])
        event = linked.get(str(version))
        if event:
            decision = event["text"].removeprefix(dispatch.LEAD_DECISION)
        else:
            # До привязки решений исполнитель дословно повторял ответ первой же записью.
            event = _note_after(run["events"], recorded.get(reply["id"], version))
            if not event or not (event["text"].startswith(dispatch.USER_DECISION) or _plain(event["text"]) == answer):
                continue
            decision = event["text"].removeprefix(dispatch.USER_DECISION)
        absorbed.add(event["id"])
        if _plain(decision) != answer:  # Копия ответа не объясняет, что решено.
            decisions[version] = decision
    return decisions, absorbed


def _history_entries(run):
    versions = {reply["id"]: reply["question_version"] for reply in run["replies"]}
    # Ответ, перешедший к новому исполнителю, сохраняет источник и запрос.
    origins = {reply["id"]: (reply["source"], reply["request_id"]) for reply in run["replies"]}
    by_lead = {reply["question_version"] for reply in run["replies"]
               if reply["source"] == "lead" and reply["text"].startswith(dispatch.LEAD_REPLY)}
    # Старые ответы без события привязаны к версии вопроса, но не имеют времени.
    recorded = {e["request_id"] for e in run["events"] if e["kind"] in _ANSWERS}
    missing = {r["question_version"]: r for r in run["replies"] if r["id"] not in recorded}
    decisions, absorbed = _decisions(run)

    def answer(event, version):
        event["text"] = "Ответил ведущий по вашему разрешению." if version in by_lead else _ANSWERS[event["kind"]]
        if version in decisions:
            event["decision"] = decisions[version]
        return event

    for event in run["events"]:
        kind = event["kind"]
        if kind in dispatch.DIALOGUE_EVENTS or event["id"] in absorbed:
            continue
        if kind in _ANSWERS:
            event = answer(dict(event, answer=origins.get(event["request_id"])), versions.get(event["request_id"]))
        elif kind == "decision":  # Ответа через Taskmark не было: решение приняли в чате исполнителя.
            signed = event["text"].startswith(dispatch.LEAD_DECISION)
            event = dict(event, kind="executor_note",
                         text=event["text"] if signed else dispatch.USER_DECISION + event["text"])
        yield event
        reply = missing.get(event["id"])
        if reply:
            yield answer({"id": f"reply-{reply['id']}", "run_id": run["id"], "occurred_at": None,
                          "answer": origins[reply["id"]],
                          "kind": "reply" if reply["source"] == "board" else f"{reply['source']}_reply"},
                         reply["question_version"])


def _by_author(event: dict):
    """Отделить слова ведущего и исполнителя от служебной строки диспетчера."""
    kind, text = event["kind"], event["text"]
    if kind in _WITH_REMARKS:
        title, _, text = text.partition("\n")
        kind = "remarks"
    elif kind == "ready":
        if dispatch.is_report(text):
            yield dict(event, kind="delivery", report=True)
            return
        title, kind = "Передано на проверку.", "delivery"
    else:
        yield event
        return
    yield dict(event, text=title)
    if text.strip():
        yield dict(event, id=f"{event['id']}-text", kind=kind, text=text.strip())


def _continuous(runs: list[dict]):
    """События нескольких исполнителей одной работы без записей, которые перешли от одного к другому."""
    questions, answers, remarks = {}, {}, (None, None)
    for run in runs:
        for event in _history_entries(run):
            kind = event["kind"]
            if kind == "question" and event.get("question_id"):
                if questions.setdefault((event["question_id"], event["text"]), run) is not run:
                    continue
            elif event.get("answer"):
                first = answers.setdefault(event["answer"], (run, event))
                if first[0] is not run:
                    # Решение записал уже новый исполнитель, а сам ответ показан у прежнего.
                    if event.get("decision"):
                        first[1]["decision"] = event["decision"]
                    continue
            elif kind == "returned":
                if remarks[1] == event["text"] and remarks[0] is not run:
                    continue  # Прежний запуск не открыл сессию, замечания переданы повторно.
                remarks = run, event["text"]
            elif kind in {"work_started", "ready"}:
                remarks = None, None
            yield run, event


def _when(event):
    return datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))


def _legacy_replacement(owner, event, transfer):
    """Старые передачи не ссылались на событие замены. Сверяем запись той же операции."""
    plan = transfer["executor"]
    when = _when(transfer)
    if not event["occurred_at"] or not -0.001 <= (when - _when(event)).total_seconds() <= 1:
        return False
    if plan.get("situation") in {"delivered", "returning"}:
        return owner["id"] == transfer["run_id"] and event["text"] == plan.get("text")
    return plan.get("new") and owner["previous_run"] == transfer["run_id"] and owner["harness"] == plan.get("harness")


def _timeline_entries(runs, transfers):
    entries = list(_continuous(runs))
    if not transfers:
        yield from entries
        return
    by_id = {owner["id"]: owner for owner in runs}
    replacements = [(owner, event) for owner, event in entries if event["kind"] == "executor_replaced"]
    absorbed = set()
    projected = []
    for transfer in transfers:
        item = {key: value for key, value in transfer.items() if key != "executor"}
        projected.append((by_id[item["run_id"]], item))
        if transfer["request_id"]:
            matches = [event for owner, event in replacements if event["request_id"] == transfer["request_id"]
                       and transfer["run_id"] in (owner["id"], owner["previous_run"])]
        else:
            matches = [event for owner, event in replacements if _legacy_replacement(owner, event, transfer)]
        if len(matches) != 1 or matches[0]["id"] in absorbed:
            continue
        event = matches[0]
        absorbed.add(event["id"])
        plan = transfer["executor"]
        if plan["situation"] in {"delivered", "returning"}:
            selected = "выбран новый" if plan["new"] else "оставлен прежний"
            item["executor_change"] = f"Для доработки {selected} исполнитель {dispatch.HARNESS_NAMES[plan['harness']]}."
        else:
            item["executor_change"] = _event_view(event, by_id[event["run_id"]])["text"]
    pending = iter(projected)
    transfer = next(pending, None)
    for owner, event in entries:
        while transfer and event["occurred_at"] and _when(transfer[1]) <= _when(event):
            yield transfer
            transfer = next(pending, None)
        if event["id"] not in absorbed:
            yield owner, event
    if transfer:
        yield transfer
        yield from pending


def _timeline(run: dict, state: str, working: bool) -> tuple[list, list]:
    # Прежние исполнители той же работы: их этапы и события начинают общую цепочку.
    runs = [*run.get("earlier", ()), run]
    stages = [
        {"id": "launch", "label": "Запуск", "occurred_at": None, "status": "future"},
    ]
    events = []
    attempts = 0
    begun = next((event["kind"] for owner in runs for event in owner["events"]
                  if event["kind"] not in {"launch", "executor_replaced", dispatch.ENVIRONMENT_UPDATED}), None)
    # Поручение начато замечаниями: работу до сдачи делали в прежнем поручении или без него.
    revision = begun in {"return_queued", "returned"}

    def review_label(number):
        return "Повторная проверка" if revision or number > 1 else "Проверка"

    def stage(key, label, date=None):
        stages.append({"id": key, "label": label, "occurred_at": date, "status": "future"})

    def work_stage():
        if stages[-1]["id"] == "launch" and not revision:
            stage("work", "Работа")

    reports = set()
    dated = set()
    result = checks = None
    started = max((event["id"] for owner in runs for event in owner["events"] if event["kind"] == "returned"),
                  default=0)
    # Решение по ответу может найтись позже самого ответа, поэтому цепочку сначала собираем целиком.
    for owner, event in _timeline_entries(runs, run.get("lead_transfers", ())):
        kind = event["kind"]
        if kind in {"return_queued", "return_added"} and event["id"] < started:
            continue  # Начатая доработка показывает те же замечания целиком.
        when = event["occurred_at"]
        if kind == "launch":
            stages[0]["occurred_at"] = stages[0]["occurred_at"] or when
            if stages[-1]["id"].startswith("accepted"):  # Принятую задачу вернули, дату поставит начало доработки.
                stages[-1]["qualifier"] = "Вернули на доработку"
                stage(f"revision-{event['id']}", "Доработка")
        elif kind == "work_started":
            work_stage()
            if stages[-1]["id"] not in dated:  # Новый исполнитель продолжает начатый этап.
                stages[-1]["occurred_at"] = when
                dated.add(stages[-1]["id"])
        elif kind == "ready":
            work_stage()
            # В новом отчёте уже есть итог и проверки текущей сдачи.
            if dispatch.is_report(event["text"]):
                events = [item for item in events if not (
                    item["stage"] == stages[-1]["id"] and
                    (item["kind"], item["text"]) in {("result", result), ("checked", checks)}
                )]
                result = checks = None
            # В старой сдаче итог уже был отдельным событием.
            if result and event["text"].startswith(result + "\n\n"):
                event = dict(event, text=event["text"][len(result) + 2:])
            if checks and (event["text"] == checks or event["text"].startswith(checks + "\n")):
                delivery = event["text"][len(checks):].strip()
                event = dict(event, text=delivery)
            result = checks = None
            attempts += 1
            stage(f"review-{attempts}", review_label(attempts), when)
        elif kind == "returned":
            work_stage()
            if stages[-1]["id"].startswith("review-"):
                stages[-1]["qualifier"] = "Вернули на доработку"
            if not stages[-1]["id"].startswith("revision-") or stages[-1]["id"] in dated:
                stage(f"revision-{event['id']}", "Доработка", when)
        elif kind == "accepted":
            stage(f"accepted-{event['id']}", "Принято", when)
        elif kind not in {"queue_issue_paused", "queue_issue_resumed", "lead_transferred",
                          dispatch.UNDELIVERED_MESSAGE} and (kind != "failed" or owner["turn_id"]):
            work_stage()
        if kind == "result":
            result = event["text"]
        if kind == "checked":
            checks = event["text"]
        if kind in {"executor_note", "lead_note", "summary", "result", "checked"}:
            key = (stages[-1]["id"], " ".join(event["text"].split()))
            if key in reports:
                continue
            reports.add(key)
        events.extend(dict(_event_view(part, owner), stage=stages[-1]["id"]) for part in _by_author(event))

    if any(owner["turn_id"] for owner in runs) or state in {"running", "question", "input", "interrupted", "stopped"}:
        work_stage()
    current = stages[-1]
    for step in stages[:-1]:
        step["status"] = "done"
    if _interrupted(run):
        current["status"] = "interrupted"
    elif working and state in {"running", "question"}:
        current["status"] = "working"
    else:
        current["status"] = "pending"
    if not current["id"].startswith("review-"):
        stage(f"review-{attempts + 1}", review_label(attempts + 1))
    if current["id"] == "launch":
        stages.insert(1, {"id": "work", "label": "Доработка" if revision else "Работа",
                          "occurred_at": None, "status": "future"})
    stage("accepted", "Принято")
    return stages, events


def _workspace(work: dict, project: str) -> dict:
    detail = work["detail"]
    if detail and detail.startswith(("Сессия Codex этой задачи ещё открыта.",
                                     "Очистка ждёт освобождения рабочей папки.")):
        detail = dispatch.WORKSPACE_BUSY
    return {"project": project, "task_id": work["task_id"], "cwd": work["cwd"], "detail": detail,
            "accepted_at": work["accepted_at"], "phase": work["phase"]}


def overview() -> dict:
    runs, workspaces, queues, finished, observations = _read_overview()
    service = dispatch.process.service()
    now = datetime.now(timezone.utc)
    if not service["running"]:
        cutoff = now.isoformat(timespec="microseconds")
    else:
        recent = (now - timedelta(seconds=20)).isoformat(timespec="microseconds")
        cutoff = max(recent, service["started_at"] or recent)
    projects = []
    working = set()
    limits = {}
    by_project = defaultdict(list)
    for run in runs:
        by_project[run["tasks_dir"]].append(run)
    accepted = {(work["tasks_dir"], work["task_id"]) for work in workspaces if not work["retired"]}
    registered = {p["tasks_dir"]: p["name"] for p in registry.list_projects().get("projects", [])}
    for path, name in registered.items():
        tasks_dir = Path(path)
        autonomy = dispatch.enabled(tasks_dir)
        if not autonomy and not by_project[path]:
            continue
        cfg = config.load_project_config(tasks_dir)
        pipeline = load_pipeline(cfg)
        assignments = []
        titles = {}
        places = dispatch.store.integrations(tasks_dir)
        queue = queues.get(path)
        if queue:
            lead = _participant("lead", queue["lead_harness"], queue["source_session_id"], observations, cutoff)
            if lead["state"] == "working":
                working.add(lead["session_id"])
        for run in by_project[path]:
            task = _open_assignment(run, (path, run["task_id"]) in accepted, tasks_dir, pipeline)
            if not task:
                continue
            titles[run["task_id"]] = task["meta"].get("title") or run["task_id"]
            lead = _participant("lead", run["lead_harness"], run["source_session_id"], observations, cutoff)
            executor = _participant("executor", run["harness"], run["session_id"], observations, cutoff)
            if run["kind"] != "local":
                executor["label"] = dispatch_choice.label(run, observations.get(run["session_id"]))
            participants = [lead, executor]
            reply = dispatch.reply_delivery_view(run)
            state = dispatch.display_state(run, reply.get("reply_delivery"))
            if reply and (executor["state"] == "waiting" or state in {"reply_failed", "interrupted", "stopped"}):
                executor["state"] = "idle"
            for person in participants:
                if person["state"] == "working" and (person["role"] != "executor" or state != "ready"):
                    working.add(person["session_id"])
            lead["detail"] = None
            view = dispatch.snapshot(run)
            if state == "limit_wait":
                harness = run["harness"]
                if harness not in limits:
                    limits[harness] = dispatch.store.limit_hold(harness)
                hold = limits[harness]
                if hold and hold["known"] and not hold["probing"]:
                    view["waits"]["until"] = hold["until"]
            if state == "limit":
                view["limit_until"] = dispatch_limits.known_until(run)
            executor["detail"] = _executor_detail(run, state, executor, view["activity"])
            stages, events = _timeline(run, state, executor["state"] == "working")
            workspace = dispatch.store.workspace(tasks_dir, run["task_id"]) if run["state"] == "ready" else None
            phase = workspace["phase"] if workspace else None
            view.update(dispatch._dialogue_controls(run, task, pipeline, phase, dispatch.store.read_only(run["harness"])))
            # Принятый к доставке ответ закрывает ввод даже до завершения вопроса.
            view.update(reply)
            dispatch_display.show_failure(view, run)
            if reply.get("reply_delivery") == "delivered":
                view["reply_interrupted"] = _interrupted(run)
            assignments.append({
                **view, **run_commands(run), "task_id": run["task_id"],
                "title": task["meta"].get("title") or run["task_id"],
                "display_state": state, "integration": places.get(run["task_id"]), "participants": participants, "recovery": run["recovery"],
                "stages": stages, "events": events,
                "dialogue": dispatch.dialogue_view(run, run["events"], run["replies"], run["messages"]),
                "waiting_since": _waiting_since(run, state),
            })
        if not autonomy and not assignments:
            continue
        # В выдаче для передачи могут быть поручения, скрытые фильтрами панели.
        # При выключенном режиме управление не передают.
        items = dispatch_transfer.available_items(tasks_dir) if autonomy else []
        leaders = {}
        for item in items:
            source = item["source"]
            leaders[source] = observations.get(source, {}).get("chat_name")
            for member in item["runs"]:
                task_id = member["task"]
                if task_id not in titles:
                    card = parse_task(tasks_dir, task_id)
                    titles[task_id] = (card or {}).get("meta", {}).get("title") or task_id
        transfers = dict(items=items, titles=titles, leaders=leaders)
        shown = {run["run_id"]: run for run in assignments}
        listed, passes = _queue(tasks_dir, cfg, pipeline, queue,
                                [item for item in finished.get(path, ()) if any(run["id"] in shown for run in item["taken"])],
                                shown)
        projects.append({"name": name, "autonomy": autonomy, "tasks_dir": path, "transfer": transfers,
                         **(env_fitness.update_waiting(tasks_dir) if autonomy else {"update_waiting": None}),
                         "runs": assignments, "queue": listed, "finished": passes})
    folders = [_workspace(work, registered[work["tasks_dir"]]) for work in workspaces
               if work["tasks_dir"] in registered and Path(work["cwd"]).is_dir()]
    return {"projects": projects, "workspaces": folders, "working_agents": len(working), "service": service}


def history(project: str, task_id: str) -> dict:
    record = next((p for p in registry.list_projects().get("projects", []) if p["name"] == project), None)
    if record is None:
        raise dispatch.DispatchError("Проект не найден.", 404)
    if not dispatch.store.path.is_file():
        return {"events": []}
    with dispatch.store.connection() as db:
        db.execute("BEGIN")
        runs = [dict(row, recovery=None) for row in db.execute("""
            SELECT id, harness, turn_id, state, detail FROM dispatch_runs
            WHERE tasks_dir = ? AND task_id = ? ORDER BY id
        """, (record["tasks_dir"], task_id))]
        _load_history(db, runs)
        return {"events": [dict(event, project=project, task_id=task_id)
                           for run in runs for event in _timeline(run, run["state"], False)[1]]}


def statistics(start: str, end: str) -> dict:
    def timestamp(value):
        if value.endswith("Z"):
            value = value.removesuffix("Z") + "+00:00"
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")

    try:
        beginning, ending = timestamp(start), timestamp(end)
        if beginning >= ending:
            raise ValueError
    except (OverflowError, ValueError):
        raise dispatch.DispatchError("Укажите начало и конец периода с часовым поясом.", 400) from None
    counts = dict.fromkeys(_STATISTICS, 0)
    if dispatch.store.path.is_file():
        with dispatch.store.connection() as db:
            counts.update(db.execute(f"""
                SELECT kind, COUNT(*) FROM (
                    SELECT DISTINCT event.kind, run.tasks_dir, run.task_id
                    FROM dispatch_events event JOIN dispatch_runs run ON run.id = event.run_id
                    WHERE event.kind IN {_STATISTICS} AND event.occurred_at >= ? AND event.occurred_at < ?
                      -- Приёмку, которую отменил возврат, заменит следующая.
                      AND (event.kind = 'ready' OR NOT EXISTS (
                          SELECT 1 FROM dispatch_reopened back JOIN dispatch_runs later ON later.id = back.run_id
                          WHERE back.withdrawn = 0 AND later.tasks_dir = run.tasks_dir
                            AND later.task_id = run.task_id AND later.id > run.id))
                ) GROUP BY kind
            """, (beginning, ending)))
    return counts
