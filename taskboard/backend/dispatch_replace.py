"""Кто продолжит поручение и как работа переходит к новому исполнителю.

Решение принимает человек, здесь оно только предлагается и исполняется. Сданной
работе новая сессия не нужна, пока её не вернут, поэтому замена лишь запоминается.
Остановленную работу продолжает новое поручение в той же папке, а прежнее закрывается:
один и тот же каталог не должны править двое.
"""

import json
from pathlib import Path
from uuid import uuid4

from backend import config, dispatch, dispatch_choice
from backend.agents import Choice
from backend.dispatch import DispatchError, HARNESS_NAMES, RETURNING, SUSPENDED, Store
from backend.stall import stall_of
from backend.statuses import load_pipeline
from backend.task_parser import parse_task


# Явный выбор прежнего исполнителя. Остальные значения выбора — среды.
SAME = "same"


def _situation(db, run, stage: str, review: str | None) -> str:
    if run["state"] == RETURNING:
        return "returning"
    if run["state"] == "ready":
        return "delivered"
    if run["state"] not in {"idle", "failed", SUSPENDED}:
        return "working"
    # Отправленное сообщение могло уже начать ход, хотя опрос его ещё не увидел.
    if any(db.execute(f"SELECT 1 FROM {table} WHERE run_id = ? AND state = 'verifying'", (run["id"],)).fetchone()
           for table in ("dispatch_lead_actions", "dispatch_replies", "dispatch_messages")):
        return "working"
    work = Store._workspace(db, run["tasks_dir"], run["task_id"])
    if stage == review and work and work["phase"] == "delivered" and run["checks"] and not run["question_id"]:
        return "delivered"  # Лимит или обрыв сразу после сдачи: дорабатывать нечего.
    return "standing"


def plan(db, run, harness: str, choice: str = "") -> dict:
    """Кто продолжит работу под ведущим из среды harness. choice — выбор человека."""
    if run["kind"] == "local":
        return {"text": "Замечания доработает новый ведущий в своём чате."}
    tasks_dir = Path(run["tasks_dir"])
    meta = (parse_task(tasks_dir, run["task_id"]) or {"meta": {}})["meta"]
    review = dispatch._review_status(load_pipeline(config.load_project_config(tasks_dir)))
    situation = _situation(db, run, meta.get("status", ""), review)
    if situation == "working":
        if choice and choice != SAME:
            raise DispatchError(f"Исполнитель {run['task_id']} сейчас работает или его ход ещё сверяется. "
                                "Сначала остановите ход в сессии исполнителя, затем повторите замену.")
        new = None
    elif choice:
        new = None if choice == SAME else choice
    else:
        returned = Store._last_return(db, run["id"])
        broken = (run["state"] == "failed" and not run["session_id"]
                  or run["state"] == "ready" and returned and returned["state"] == "failed")
        new = harness if harness != run["harness"] or broken else None
    who = f"{'новый' if new else 'прежний'} исполнитель {HARNESS_NAMES[new or run['harness']]}"
    if situation == "delivered":
        text = f"Если вернёте на доработку, её сделает {who}."
    elif situation == "returning":
        text = f"Доработку сделает {who}."
    elif situation == "standing" and stall_of(meta)["paused"]:
        text = f"После снятия паузы работу продолжит {who}."
    else:
        text = f"Работу продолжит {who}."
    return {"new": bool(new), "harness": new or run["harness"], "situation": situation, "text": text}


def apply(db, run_id: int, decision: dict, request_id: str = "",
          choice: Choice = (None, None), *, transfer_id: int | None = None) -> None:
    """Исполнить согласованное решение. Ведущий поручения к этому моменту уже записан."""
    run = db.execute("SELECT * FROM dispatch_runs WHERE id = ?", (run_id,)).fetchone()
    if run["kind"] == "local":
        return
    key = request_id or (f"transfer:{transfer_id}" if transfer_id is not None else uuid4().hex)
    if decision["situation"] in {"delivered", "returning"}:
        harness = decision["harness"] if decision["new"] else None
        if harness and run["state"] not in {"ready", RETURNING}:
            Store._transfer_own_work(db, run_id)
        if harness and any(choice):
            text = dispatch_choice.label({"harness": harness, "choice_before": None, "state": "queued", **dict(zip(
                ("model", "effort"), dispatch_choice.merged(harness, run, *choice)))}, None)
            decision = {**decision, "text": f"{decision['text']} {text}."}
        if any(choice) or harness != run["next_executor"]:
            db.execute("UPDATE dispatch_runs SET next_choice = ? WHERE id = ?",
                       (json.dumps(choice) if any(choice) else None, run_id))
        if harness != run["next_executor"]:
            db.execute("UPDATE dispatch_runs SET next_executor = ? WHERE id = ?", (harness, run_id))
            db.execute("""
                UPDATE dispatch_returns SET executor = NULL WHERE action_id IN (
                    SELECT id FROM dispatch_lead_actions WHERE run_id = ? AND state = 'queued')
            """, (run_id,))
            Store._fact(db, run_id, "executor_replaced", decision["text"], key)
        elif request_id:
            Store._fact(db, run_id, "executor_replaced", decision["text"], key)
    elif decision["new"]:
        _hand_over(db, run, decision["harness"], key, choice)


def _hand_over(db, run, harness: str, key: str, choice: Choice) -> None:
    """Закрыть прежнее поручение и поставить в ожидание новое. Начнёт его диспетчер."""
    answer = run["question_id"] and db.execute("""
        SELECT * FROM dispatch_replies WHERE run_id = ? AND question_version = ? AND state <> 'superseded'
    """, (run["id"], run["question_version"])).fetchone()
    entry = db.execute("SELECT * FROM dispatch_integrations WHERE run_id = ?", (run["id"],)).fetchone()
    if entry:
        Store._leave_integration(db, entry)
    Store._expire_queued_replies(db, run["id"])
    db.execute("UPDATE dispatch_messages SET state = 'failed' WHERE run_id = ? AND state = 'queued'", (run["id"],))
    db.execute("UPDATE dispatch_lead_actions SET state = 'replaced' WHERE run_id = ? AND state = 'queued'",
               (run["id"],))
    # Место в проходе переходит новому поручению, иначе задача учлась бы в нём дважды.
    db.execute("""
        UPDATE dispatch_runs SET state = 'closed', detail = ?, question = NULL, question_id = NULL,
            question_version = NULL, recovery_event = NULL, next_probe = NULL, limit_scope = NULL, queue_id = NULL
        WHERE id = ?
    """, (f"Работу продолжает новый исполнитель {HARNESS_NAMES[harness]}.", run["id"]))
    new = Store._enqueue(db, Path(run["tasks_dir"]), run["task_id"], run["source_session_id"], run["request"],
                         run["context"], run["constraints"], run, queue_id=run["queue_id"],
                         lead_harness=run["lead_harness"], harness=harness, previous_run=run["id"],
                         choice=dispatch_choice.merged(harness, run, *choice))
    db.execute(f"UPDATE dispatch_runs SET state = '{SUSPENDED}' WHERE id = ?", (new["id"],))
    db.execute("UPDATE dispatch_queues SET current_run = ?, stop_turn = NULL WHERE id = ? AND current_run = ?",
               (new["id"], run["queue_id"], run["id"]))
    Store._replaced_event(db, run, new, key)
    remarks = not run["session_id"] and db.execute(
        "SELECT text FROM dispatch_events WHERE run_id = ? AND kind = 'returned' ORDER BY id LIMIT 1",
        (run["id"],)).fetchone()
    if remarks:  # Замечаний ещё никто не видел, карточка может оставаться на проверке.
        Store._fact(db, new["id"], "returned", remarks["text"], key)
    if run["question_id"]:
        version = Store._event(db, new["id"], "question", run["question"], run["question_id"])
        db.execute("UPDATE dispatch_runs SET question = ?, question_id = ?, question_version = ? WHERE id = ?",
                   (run["question"], run["question_id"], version, new["id"]))
        if answer:
            db.execute("""
                INSERT INTO dispatch_replies (id, run_id, question_id, question_version, source, request_id, text)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (uuid4().hex, new["id"], run["question_id"], version, answer["source"], answer["request_id"],
                  answer["text"]))


def replace_command(tasks_dir: Path, task_id: str, source: str, choice: str, request_id: str,
                    model: Choice = (None, None)) -> dict:
    """Сменить исполнителя по просьбе человека, не меняя ведущего."""
    request_id = request_id.strip()
    if not request_id:
        raise DispatchError("Укажите идентификатор запроса.", 400)
    with dispatch._delivery_lock:
        run = dispatch.store.find(tasks_dir, task_id)
        dispatch.check_return_lead(run, task_id, source)
        stage = (parse_task(tasks_dir, task_id) or {"meta": {}})["meta"].get("status", "")
        pipeline = load_pipeline(config.load_project_config(tasks_dir))
        work = dispatch.store.workspace(tasks_dir, task_id)
        if (not dispatch.assignment_open(pipeline, stage, run["state"]) or run["state"] in {"closed", "paused"}
                or work and work["phase"] in {"confirmed", "cleaning", "integrated"}):
            raise DispatchError("Поручение уже закрыто или принято.")
        if not Path(run["cwd"]).is_dir():
            raise DispatchError("Исходная рабочая папка исполнителя недоступна.")
        with dispatch.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""
                SELECT 1 FROM dispatch_events event JOIN dispatch_runs run ON run.id = event.run_id
                WHERE run.tasks_dir = ? AND run.task_id = ? AND event.kind = 'executor_replaced' AND event.request_id = ?
            """, (str(tasks_dir), task_id, request_id)).fetchone():
                current = Store._latest(db, tasks_dir, task_id)
                if current["id"] != run["id"] or current["source_session_id"] != source:
                    raise DispatchError("Поручение изменилось. Сверьте его состояние.")
                decision = plan(db, current, run["lead_harness"], choice or run["lead_harness"])
                check_trust(decision, tasks_dir)
                if any(model) and not decision.get("new"):
                    raise DispatchError("Исполнитель остаётся прежним. Модель и уровень назовите при возврате "
                                        "или при продолжении остановленной работы.")
                apply(db, run["id"], decision, request_id, model)
    dispatch.wake()
    return dispatch.status(tasks_dir, task_id)


def check_trust(decision: dict, tasks_dir: Path) -> None:
    if decision.get("new") and not dispatch.ADAPTERS[decision["harness"]].trusted(tasks_dir.parent):
        raise DispatchError(f"Проект должен быть доверен в {HARNESS_NAMES[decision['harness']]}. "
                            "Исполнитель и ведущий не изменились.")
