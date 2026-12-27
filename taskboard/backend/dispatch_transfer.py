"""Сверка состава и смена ведущего в одной транзакции диспетчера."""

import hashlib
import json
from pathlib import Path
import sqlite3

from backend import config, dispatch, dispatch_replace
from backend.agents import Rejected, Unavailable
from backend.statuses import load_pipeline
from backend.task_parser import parse_task


class InvalidTarget(dispatch.DispatchError):
    """Для продолжения нужен другой адрес ведущего чата."""


def _items(db, path):
    tasks_dir = Path(path)
    pipeline = load_pipeline(config.load_project_config(tasks_dir))
    groups = {}
    for queue in db.execute("""
        SELECT id, source_session_id, current_run FROM dispatch_queues
        WHERE tasks_dir = ? AND state <> 'finished' ORDER BY id
    """, (path,)):
        key = f"q{queue['id']}"
        groups[key] = dict(key=key, queue=queue["id"], source=queue["source_session_id"],
                           current=queue["current_run"], runs=[])
    for run in db.execute("""
        SELECT id, task_id, source_session_id, queue_id, state, kind FROM dispatch_runs r
        WHERE tasks_dir = ? AND source_session_id IS NOT NULL AND state NOT IN ('closed', 'paused')
          -- Чат, который вёл задачу сам, передаёт только сданную работу.
          AND ((kind = 'development' AND source_session_id IS NOT session_id)
               OR (kind = 'local' AND EXISTS (SELECT 1 FROM dispatch_workspaces w
                   WHERE w.tasks_dir = r.tasks_dir AND w.task_id = r.task_id AND w.phase = 'delivered')))
          AND id IN (SELECT MAX(id) FROM dispatch_runs WHERE tasks_dir = ?
                     AND kind <> 'discard' AND resolution IS NOT 'queue_invalidated' GROUP BY task_id)
          AND NOT EXISTS (SELECT 1 FROM dispatch_events WHERE run_id = r.id AND kind IN ('accepted', 'completed'))
          AND NOT EXISTS (SELECT 1 FROM dispatch_workspaces w WHERE w.tasks_dir = r.tasks_dir
                          AND w.task_id = r.task_id AND w.phase IN ('confirmed', 'cleaning'))
        ORDER BY id
    """, (path, path)):
        card = parse_task(tasks_dir, run["task_id"])
        state = "ready" if run["kind"] == "local" else run["state"]
        if not card or not dispatch.assignment_open(pipeline, card["meta"].get("status", ""), state):
            continue
        key = f"q{run['queue_id']}"
        if key not in groups:
            key = f"r{run['id']}"
            groups[key] = dict(key=key, task=run["task_id"], source=run["source_session_id"], runs=[])
        groups[key]["runs"].append({"id": run["id"], "task": run["task_id"]})
    return list(groups.values())


def _withdraw(db, path, items):
    """Прежний чат мог получить событие, но ещё не показать его."""
    for item in items:
        runs = [run["id"] for run in item["runs"]]
        events = [dict(row) for row in db.execute(f"""
            SELECT event.id, event.run_id, ? AS tasks_dir FROM dispatch_events event
            JOIN dispatch_lead_delivery delivery ON delivery.event_id = event.id
            WHERE delivery.state = 'verifying' AND (event.run_id IN ({', '.join('?' * len(runs))})
                                                    OR (event.run_id IS NULL AND event.queue_id = ?))
        """, (path, *runs, item.get("queue")))]
        if not events:
            continue
        table, key = ("dispatch_queues", item["queue"]) if "queue" in item else ("dispatch_runs", runs[0])
        lead = db.execute(f"SELECT lead_harness FROM {table} WHERE id = ?", (key,)).fetchone()[0]
        if lead not in dispatch.ADAPTERS:
            continue
        try:
            dispatch.ADAPTERS[lead]().withdraw(item["source"], events)
        except (Rejected, Unavailable, OSError):
            pass  # Прежний чат увидит лишнее уведомление, но управлять уже не сможет.


def _executors(db, items, harness, choice=""):
    """Назвать для каждого поручения, кто продолжит работу после передачи."""
    named = []
    for item in items:
        default = harness
        if item.get("queue"):
            selected = db.execute("SELECT executor_harness FROM dispatch_queues WHERE id = ?",
                                  (item["queue"],)).fetchone()[0]
            default = selected or harness
        runs = [{**run, "executor": dispatch_replace.plan(
            db, db.execute("SELECT * FROM dispatch_runs WHERE id = ?", (run["id"],)).fetchone(), default, choice)}
            for run in item["runs"]]
        named.append({**item, "runs": runs})
    return named


def _apply(db, path, items, target, harness):
    _withdraw(db, path, items)
    for item in items:
        if "queue" in item:
            db.execute("UPDATE dispatch_queues SET source_session_id = ?, lead_harness = ? WHERE id = ?",
                       (target, harness, item["queue"]))
            db.execute("""
                UPDATE dispatch_lead_delivery SET state = 'queued'
                WHERE event_id IN (SELECT id FROM dispatch_events WHERE queue_id = ? AND run_id IS NULL)
                  AND (state <> 'seen' OR event_id IN (SELECT proposal_id FROM dispatch_queues WHERE id = ?))
            """, (item["queue"], item["queue"]))
        for run in item["runs"]:
            db.execute("UPDATE dispatch_runs SET source_session_id = ?, lead_harness = ? WHERE id = ?",
                       (target, harness, run["id"]))
            if db.execute("SELECT kind FROM dispatch_runs WHERE id = ?", (run["id"],)).fetchone()[0] == "local":
                dispatch.Store._transfer_own_work(db, run["id"])
            db.execute("""
                UPDATE dispatch_lead_delivery SET state = 'queued'
                WHERE event_id IN (SELECT id FROM dispatch_events WHERE run_id = ?)
                  AND (state <> 'seen' OR event_id IN (SELECT question_version FROM dispatch_runs WHERE id = ?))
            """, (run["id"], run["id"]))
            dispatch_replace.apply(db, run["id"], run["executor"])
    db.execute("INSERT INTO dispatch_transfers(tasks_dir, target, target_harness, items) VALUES (?, ?, ?, ?)",
               (path, target, harness, json.dumps(items, ensure_ascii=False)))


def transfer(tasks_dir: Path, target="", keys=None, confirm="", *, outgoing=False,
             harness=dispatch.DEFAULT_HARNESS, executor=""):
    if not dispatch.enabled(tasks_dir):
        raise dispatch.DispatchError("Автономный режим выключен.", 403)
    if not target and not dispatch.store.path.is_file():
        return {"items": [], "history": []}
    path = str(tasks_dir)
    with dispatch.store.connection() as db:
        db.execute("BEGIN IMMEDIATE" if confirm else "BEGIN")
        rows = db.execute("""
            SELECT * FROM dispatch_transfers WHERE tasks_dir = ? ORDER BY id DESC
        """, (path,))
        history = []
        for row in rows:
            saved = json.loads(row["items"])
            history.append(dict(id=row["id"], time=row["created"], target=row["target"],
                                previous=sorted({i["source"] for i in saved}), items=saved))
        items = [i for i in _items(db, path) if (i["source"] == target) == outgoing
                 and (keys is None or i["key"] in keys)]
        if outgoing:
            return {"items": items}
        if (keys or confirm) and db.execute(
            "SELECT 1 FROM dispatch_runs WHERE session_id = ? AND kind = 'development'", (target,)
        ).fetchone():
            raise InvalidTarget("Укажите ID ведущего чата вместо ID исполнителя.")
        version = history[0]["id"] if history else 0
        if target:
            items = _executors(db, items, harness)
        token = hashlib.sha256(json.dumps([path, version, target, items], sort_keys=True).encode()).hexdigest()
        shown = items
        if executor and target:
            # Другой вариант человек называет в ответе на показанный состав, поэтому код состава прежний.
            shown = _executors(db, items, harness, executor)
        if confirm:
            if not target or not items or not keys or set(keys) != {i["key"] for i in items} or token != confirm:
                raise dispatch.DispatchError("Состав, ведущий или состояние работы изменились. "
                                             "Проверьте передачу заново.")
            for item in shown:
                for run in item["runs"]:
                    dispatch_replace.check_trust(run["executor"], tasks_dir)
            try:
                _apply(db, path, shown, target, harness)
            except sqlite3.IntegrityError as exc:
                raise dispatch.DispatchError("Этот чат уже запускал проход с таким идентификатором.") from exc
        return dict(items=shown, history=history, target=target, token=token, transferred=bool(confirm))
