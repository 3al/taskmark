"""Сбор расхода ходов исполнителей в базу диспетчера.

Расчётов здесь нет: сохраняется то, что сообщила среда. Сессию читаем, когда её
ход закончен, поэтому новые ходы и прошлые поручения собираются одинаково.
Повторное чтение обновляет те же строки. Сбой на поручение не влияет.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3

from backend.agents import Rejected
from backend.agents.journal import TurnUsage, moment

PAUSE = 10  # Сколько секунд ждать новых законченных ходов.
BREATH = .3  # Перерыв между сессиями: разбор прошлого не должен занимать процессор целиком.
_JSON = ("tokens", "models", "session_tokens", "context", "limits")
_COLUMNS = ("parent_turn", "agent", "started_at", "ended_at", "outcome", "model", "effort", "version", *_JSON,
            "nested", "source")


def _values(turn: TurnUsage) -> tuple:
    blocks = [getattr(turn, key) for key in _JSON]
    return (turn.parent, turn.agent, turn.started, turn.ended, turn.outcome, turn.model, turn.effort, turn.version,
            *(json.dumps(value) if value else None for value in blocks), turn.nested, turn.source)


def _owners(runs: list[dict], turns: list[TurnUsage]) -> dict[str, dict | None]:
    """Поручение каждого хода: последнее, выданное до его начала.

    Одну сессию продолжают несколько поручений. У старых нет даты выдачи,
    поэтому они начинаются после последнего хода предыдущего.
    """
    started = {turn.id: turn.started or 0 for turn in turns}
    begins, former = [], None
    for run in runs:
        begin = moment(run["launched"])
        if begin is not None:
            begin -= 1  # Codex называет начало хода с точностью до секунды.
        else:
            begin = started.get(former["turn_id"], 0) + .001 if former else 0
        begins.append(begin)
        former = run
    return {turn.id: next((run for run, begin in zip(reversed(runs), reversed(begins)) if begin <= started[turn.id]), None)
            for turn in turns}


class Collector:
    def __init__(self, store, agents: dict):
        self.store, self.agents = store, agents
        self._failed: dict[tuple[str, str], str] = {}  # Непрочитанные сессии и их состояние при сбое.

    def step(self) -> bool:
        """Прочитать одну сессию. False: новых сведений нет."""
        try:
            return any(session["harness"] in self.agents and self._collect(session)
                       for session in self.store.usage_sessions())
        except (OSError, sqlite3.Error):
            return False  # База занята или файлы как раз меняются. Следующий проход повторит.

    def _collect(self, session: dict) -> bool:
        key, over = (session["harness"], session["session_id"]), bool(session["over"])
        mark = ""
        try:
            mark = self.agents[key[0]].usage_mark(key[1])
            if self._failed.get(key) == mark or (mark == session["mark"] and not over):
                return False
            turns = self.agents[key[0]].usage(key[1])
            self._save(key, mark, over, turns or [], "missing" if turns is None else None)
        except sqlite3.Error:
            raise
        except Rejected:
            self._save(key, mark, over, [], "missing")
        except Exception as exc:  # Формат файлов среда не обещает, а поручение от него зависеть не должно.
            if self._failed.get(key) == mark:
                return False
            # Файл мог быть занят. Повторим, когда он изменится или после перезапуска.
            self._failed[key] = mark
            self._save(key, mark, False, [], type(exc).__name__)
        return True

    def _save(self, key: tuple[str, str], mark: str, over: bool, turns: list[TurnUsage], problem: str | None) -> None:
        with self.store.connection() as db:
            runs = [dict(row) for row in db.execute("""
                SELECT id, kind, turn_id, (SELECT MIN(occurred_at) FROM dispatch_events
                                           WHERE run_id = run.id AND kind = 'launch') AS launched
                FROM dispatch_runs run WHERE harness = ? AND session_id = ? ORDER BY id
            """, key)]
            owners, saved = _owners(runs, turns), 0
            for turn in turns:
                run = owners.get(turn.parent) or owners[turn.id]
                if not run or run["kind"] == "local":
                    continue  # Чат ведёт задачу сам, в нём и посторонняя переписка.
                saved += 1
                db.execute(f"""
                    INSERT INTO dispatch_turn_usage (harness, session_id, turn_id, run_id, consultation, {', '.join(_COLUMNS)})
                    VALUES (?, ?, ?, ?, EXISTS (SELECT 1 FROM dispatch_messages
                                                WHERE consultation = 1 AND session_id = ? AND delivery_turn = ?),
                            {', '.join('?' * len(_COLUMNS))})
                    ON CONFLICT DO UPDATE SET consultation = MAX(consultation, excluded.consultation),
                        {', '.join(f'{name} = COALESCE(excluded.{name}, {name})' for name in _COLUMNS)}
                """, (key[0], turn.session, turn.id, run["id"], turn.session, turn.id, *_values(turn)))
            db.execute("""
                INSERT INTO dispatch_usage_sessions (harness, session_id, mark, settled, turns, skipped, problem, collected_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET mark = excluded.mark, settled = excluded.settled,
                    turns = MAX(turns, excluded.turns), skipped = MAX(skipped, excluded.skipped),
                    problem = excluded.problem, collected_at = excluded.collected_at
            """, (*key, mark, over, saved, len(turns) - saved, problem, datetime.now(timezone.utc).isoformat()))
