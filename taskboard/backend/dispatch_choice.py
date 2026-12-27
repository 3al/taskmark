"""Модель и уровень рассуждений исполнителя: проверка выбора и подписи для экрана.

Допустимых значений здесь нет: их знает только сама среда.
"""

from __future__ import annotations

import re

from backend.agents import HARNESS_NAMES

# Значения попадают в командную строку, а обёртки запуска разбирают её по-разному.
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")
_EFFORT = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
UNKNOWN_MODEL = "модель уточняется"


def checked(model: str, effort: str) -> tuple[str | None, str | None]:
    model, effort = model.strip(), effort.strip()
    if model and not _MODEL.fullmatch(model):
        raise ValueError("Укажите модель так, как её называет среда, без пробелов и кавычек.")
    if effort and not _EFFORT.fullmatch(effort):
        raise ValueError("Укажите уровень рассуждений так, как его называет среда, без пробелов и кавычек.")
    return model or None, effort or None


def merged(harness: str, former, model: str | None, effort: str | None) -> tuple[str | None, str | None]:
    """Выбор для исполнителя среды harness. Неназванное берётся из прежнего выбора той же среды."""
    same = former is not None and former["harness"] == harness
    return model or (former["model"] if same else None), effort or (former["effort"] if same else None)


def model_name(model: str) -> str:
    """Короткое имя. Незнакомый вид имени остаётся таким, как его дала среда."""
    if found := re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-([a-z]+)", model):
        return f"{found[2].capitalize()} {found[1]}"
    if found := re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?(?:\[\w+\])?", model):
        return f"{found[1].capitalize()} {found[2]}" + (f".{found[3]}" if found[3] else "")
    return model.capitalize() if re.fullmatch(r"[a-z]+", model) else model


def effort_name(effort: str) -> str:
    return effort[:1].upper() + effort[1:]


def _joined(harness: str, model: str | None, effort: str | None) -> str:
    return " · ".join(filter(None, (HARNESS_NAMES.get(harness, harness), model_name(model) if model else UNKNOWN_MODEL,
                                    effort and effort_name(effort))))


def known_label(harness: str, model: str | None, effort: str | None) -> str:
    """Участник, чей выбор Taskmark не задавал."""
    return _joined(harness, model, effort) if model else HARNESS_NAMES.get(harness, harness)


def _plain(model: str) -> str:
    return re.sub(r"\[\w+\]$|-\d{8}$", "", re.sub(r"\[\w+\]$", "", model))


def same_model(asked: str, actual: str) -> bool:
    return _plain(asked) == _plain(actual)


def differs(run, seen) -> bool:
    """Среда работает не на той модели, которую выбрали.

    Claude Code принимает и короткие имена, поэтому с фактической моделью
    сверяется то, во что он сам развернул выбор. Codex имён не меняет.
    """
    asked = seen.get("requested_model") or (run["model"] if run["harness"] == "codex" else None)
    return bool(run["model"] and asked and seen.get("model") and not same_model(asked, seen["model"]))


def label(run, seen: dict | None) -> str:
    """Кто выполняет поручение. seen — последнее наблюдение за его сессией."""
    seen = seen or {}
    harness, model, effort = run["harness"], run["model"], run["effort"]
    actual, level = seen.get("model"), seen.get("reasoning_effort")
    if not actual or run["choice_before"]:
        if model or effort:
            return _joined(harness, model or actual, effort or level) + " (выбрано)"
        # Старые и закрытые поручения модель уже не назовут.
        finished = run["state"] in {"ready", "closed", "paused"}
        return HARNESS_NAMES.get(harness, harness) if finished else _joined(harness, None, None)
    other = [model_name(model)] if differs(run, seen) else []
    if level and effort and level != effort:
        other.append(effort_name(effort))
    return _joined(harness, actual, level or effort) + (f" (выбрано: {' · '.join(other)})" if other else "")
