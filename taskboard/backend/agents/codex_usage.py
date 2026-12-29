"""Расход ходов Codex: файлы сессий `~/.codex/sessions/**/rollout-*.jsonl`.

Расход хода среда считает сама (`turn_token_usage`) и повторяет после каждого
ответа, поэтому верен последний. Вложенный агент, например автопроверка
разрешений, пишет свою сессию и называет в ней ход исполнителя.
"""

from __future__ import annotations

from pathlib import Path

from backend.agents.journal import TurnUsage, block, edges, model_name, moment, name, number, numbers, records
from backend.dispatch_codex import codex_home

_MARKERS = (b'"turn_context"', b'"token_usage_record"', b'"token_count"', b'"task_started"', b'"task_complete"',
            b'"turn_aborted"')


def last_choice(item: dict) -> tuple[str | None, str, str | None] | None:
    """Ход, его модель и уровень из записи о начале хода."""
    found = block(item.get("payload")) if item.get("type") == "turn_context" else {}
    model = model_name(found.get("model"))
    return (name(found.get("turn_id")), model, name(found.get("effort"))) if model else None


class Rollouts:
    """Файлы сессии исполнителя и его вложенных агентов."""

    def __init__(self):
        self._heads: dict[Path, dict] = {}  # Первая запись файла не меняется.
        self._paths: dict[str, Path] = {}

    def _head(self, path: Path) -> dict:
        if path not in self._heads:
            try:
                first = next(records(path, b'"session_meta"'), {})
                if not first and not path.stat().st_size:
                    return {}  # Файл только создан.
            except OSError:
                return {}
            found = block(first.get("payload"))
            source = block(found.get("source")).get("subagent")
            kind = (source.get("other") or next(iter(source), None)) if isinstance(source, dict) else source
            self._heads[path] = {"id": name(found.get("id")), "agent": name(kind), "version": name(found.get("cli_version")),
                                 "parents": {found.get(key) for key in ("parent_thread_id", "session_id")
                                             if isinstance(found.get(key), str)}}
        return self._heads[path]

    @staticmethod
    def _files() -> list[Path]:
        return [path for folder in ("sessions", "archived_sessions")
                for path in (codex_home() / folder).rglob("rollout-*.jsonl")]

    def main(self, session: str) -> Path | None:
        path = self._paths.get(session)
        if path is None or not path.exists():
            path = next((path for path in self._files() if path.stem.endswith(session)), None)
            if path:
                self._paths[session] = path
        return path

    def turns(self, session: str) -> list[TurnUsage] | None:
        main = self.main(session)
        if main is None:
            return None
        found = _turns(main, session, self._head(main))
        own = {turn.id for turn in found}
        for path in self._files():
            # Имя начинается со времени создания: вложенные сессии новее своей.
            if path == main or path.name < main.name:
                continue
            head = self._head(path)
            if head.get("id") and session in head["parents"]:
                # Ответвлённая сессия начинается с копии чужих ходов.
                found += [turn for turn in _turns(path, head["id"], head) if turn.id not in own]
        return found


def _turns(path: Path, session: str, head: dict) -> list[TurnUsage]:
    found: dict[str, TurnUsage] = {}
    current = None  # Показания лимита свой ход не называют.
    for item in records(path, *_MARKERS):
        payload, at = block(item.get("payload")), moment(item.get("timestamp"))
        kind = payload.get("type") if item.get("type") == "event_msg" else item.get("type")
        if kind == "token_count":
            limits = numbers(payload.get("rate_limits"))
            if current and limits:
                current.limits = edges([*current.limits, limits])
            continue
        turn_id = name(payload.get("turn_id"))
        if not turn_id or kind not in {"turn_context", "token_usage_record", "task_started", "task_complete", "turn_aborted"}:
            continue
        turn = current = found.setdefault(turn_id, TurnUsage(session, turn_id, version=head.get("version"),
                                                             agent=head.get("agent")))
        root = name(payload.get("root_turn_id"))
        if root and root != turn_id:
            turn.parent = root
        if kind == "task_started":
            turn.started = turn.started or moment(payload.get("started_at")) or at
            if (window := number(payload.get("model_context_window"))) is not None:
                turn.context["model_context_window"] = window
        elif kind == "turn_context":
            turn.started = turn.started or at
            turn.model = model_name(payload.get("model")) or turn.model
            turn.effort = name(payload.get("effort")) or turn.effort
        elif kind == "token_usage_record":
            turn.model = turn.model or model_name(payload.get("model"))
            if usage := numbers(payload.get("turn_token_usage")):
                turn.tokens, turn.source = [usage], "token_usage_record.turn_token_usage"
            turn.session_tokens = numbers(payload.get("thread_token_usage")) or turn.session_tokens
            if usage := numbers(payload.get("usage")):
                turn.context["usage"] = usage
        else:
            turn.ended = moment(payload.get("completed_at")) or at
            error = payload.get("error")
            turn.outcome = ("interrupted" if kind == "turn_aborted" else "completed" if not error
                            else "limit" if block(error).get("codex_error_info") == "usage_limit_exceeded" else "failed")
    return list(found.values())
