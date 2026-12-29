"""Расход ходов Claude Code и уровень рассуждений последнего ответа.

Итог хода (`result`) лежит в потоке, который хранит Taskmark. Уровня в потоке нет,
а у прерванного хода нет и итога: они есть в журнале переписки самой среды.
Журнал старше 30 дней среда по умолчанию удаляет.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import time

from backend.agents.agent_process import read_json
from backend.agents.claude import RUNNING, Claude, _events
from backend.agents.journal import (LastRecord, TurnUsage, block, by_model, edges, model_name, moment, name, number,
                                    numbers, records)

MISSING_PAUSE = 30  # Через сколько секунд искать ненайденный журнал снова.


@dataclass(frozen=True)
class Answer:
    at: float
    effort: str | None


def _answer(item: dict) -> Answer | None:
    """Ответ самого чата. У вложенного агента и сообщения об ошибке уровень не свой."""
    model = model_name(block(item.get("message")).get("model"))
    if item.get("type") != "assistant" or item.get("isSidechain") or not model:
        return None
    at = moment(item.get("timestamp"))
    return Answer(at, name(item.get("effort"))) if at else None


class Journals:
    """Журналы переписки. Профиль выбирает команда запуска, поэтому папку называет сама среда."""

    def __init__(self):
        self._found: dict[str, Path] = {}
        self._missing: dict[str, float] = {}
        self._answers = LastRecord(b'"assistant"', _answer)

    @staticmethod
    def _roots(folder: Path) -> list[Path]:
        roots = []
        for path in sorted(folder.glob("messages/*/[0-9]*/out.jsonl"), reverse=True,
                           key=lambda item: item.stat().st_mtime)[:3]:
            init = next((item for item in records(path, b'"memory_paths"') if item.get("subtype") == "init"), {})
            for value in block(init.get("memory_paths")).values():
                if isinstance(value, str):
                    roots += [parent for parent in Path(value).parents if parent.name == "projects"][:1]
        profile = os.environ.get("CLAUDE_CONFIG_DIR")
        roots += [Path(profile) / "projects"] if profile else []
        return list(dict.fromkeys([*roots, Path.home() / ".claude/projects"]))

    def find(self, session: str, folder: Path) -> Path | None:
        found = self._found.get(session)
        if found and found.exists():
            return found
        if time.monotonic() < self._missing.get(session, 0):
            return None
        for root in self._roots(folder):
            if found := next(root.glob(f"*/{session}.jsonl"), None):
                self._found[session] = found
                return found
        self._missing[session] = time.monotonic() + MISSING_PAUSE
        return None

    def last(self, session: str, folder: Path) -> Answer | None:
        try:
            path = self.find(session, folder)
        except OSError:
            return None
        return self._answers.read(path) if path else None


def _context(result: dict, model: str | None) -> dict:
    """Последний ответ хода и окно его модели."""
    answers = block(result.get("usage")).get("iterations")
    last = numbers(answers[-1]) if isinstance(answers, list) and answers else {}
    # Имя модели в счётчике бывает с пометкой размера окна: claude-opus-5-6[1m].
    window = next((number(block(value).get("contextWindow")) for key, value in block(result.get("modelUsage")).items()
                   if model and key.split("[")[0] == model.split("[")[0]), None)
    return {**({"iterations": last} if last else {}), **({"contextWindow": window} if window is not None else {})}


def _answers(path: Path | None) -> dict[str, dict]:
    """Ответы журнала по ID. Ответ записан несколькими строками, полная — последняя."""
    found = {}
    for item in records(path, b'"assistant"') if path else ():
        key = block(item.get("message")).get("id")
        if item.get("type") == "assistant" and isinstance(key, str):
            found[key] = item
    return found


def turns(agent: Claude, journals: Journals, session: str) -> list[TurnUsage] | None:
    folder = agent.root / session
    if not (folder / "messages").is_dir():
        return None
    answers, found = _answers(journals.find(session, folder)), []
    for record in (folder / "messages").iterdir():
        attempts = sorted(record.glob("[0-9]*"))
        state = agent._message(folder, record.name)[0] if attempts else None
        # Незапустившийся ход модель не вызывал. Идущий прочтём, когда он закончится.
        if state and state.stage not in RUNNING | {"not_started"}:
            found.append(_turn(session, record.name, attempts, state, answers))
    for path in (folder / "chat/turns").glob("*.json"):
        item = read_json(path)
        if item.get("state"):  # Ход в открытом окне расход не называет.
            found.append(TurnUsage(session, path.stem, started=moment(item.get("started")), outcome=name(item["state"]),
                                   model=model_name(item.get("model")), effort=name(item.get("effort"))))
    return found


def _turn(session: str, mid: str, attempts: list[Path], state, answers: dict[str, dict]) -> TurnUsage:
    turn = TurnUsage(session, mid, model=model_name(state.model), outcome=(
        "limit" if state.reason == "limit" else {"done": "completed", "failed": "failed"}.get(state.stage, "interrupted")))
    rest: list[str] = []  # Ответы, которые ещё не вошли в итог среды.
    sources = []
    for folder in attempts:
        try:
            turn.started = turn.started or (folder / "launch.json").stat().st_mtime
        except OSError:
            pass
        for item in _events(folder / "out.jsonl"):
            kind = item.get("type")
            turn.ended = moment(item.get("written_at") or item.get("timestamp")) or turn.ended
            if kind == "system" and item.get("subtype") == "init":
                turn.version = name(item.get("claude_code_version")) or turn.version
            elif kind == "assistant" and not item.get("error") and not item.get("parent_tool_use_id"):
                key = block(item.get("message")).get("id")
                if isinstance(key, str):
                    rest = [*(other for other in rest if other != key), key]
                    turn.effort = name(answers.get(key, {}).get("effort")) or turn.effort
            elif kind == "rate_limit_event" and (limits := numbers(item.get("rate_limit_info"))):
                turn.limits = edges([*turn.limits, limits])
            elif kind == "result":
                rest = []
                if usage := numbers(item.get("usage")):
                    turn.tokens.append(usage)
                    sources.append("result.usage")
                if models := by_model(item.get("model_usage_since_last_result")):
                    turn.models.append(models)
                turn.session_tokens = by_model(item.get("modelUsage")) or turn.session_tokens
                turn.context = _context(item, turn.model) or turn.context
                spawned = number(block(item.get("subagent_stats")).get("spawned"))
                turn.nested = spawned if spawned is not None else turn.nested
    # Среда не подвела итог: берём расход каждого ответа. В потоке он неполный.
    left = [usage for key in rest if (usage := numbers(block(answers.get(key, {}).get("message")).get("usage")))]
    if left:
        turn.tokens += left
        sources.append("message.usage")
        turn.context = {"usage": left[-1]}
    turn.source = " + ".join(dict.fromkeys(sources)) or None
    return turn
