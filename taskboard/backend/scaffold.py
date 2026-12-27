"""Развёртывание структуры tasks/ и агентского окружения (scaffold из UI)."""

from __future__ import annotations

import difflib
import re
import shutil
from datetime import date
import json
import os
from pathlib import Path, PurePosixPath

from backend import baseline, template_history
from backend.config import TASK_TYPES
from backend.epics import EPICS_FILE
from backend.statuses import load_pipeline

TEMPLATES_DIR = Path(__file__).parent.parent / "templates"
TASKS_TEMPLATES = TEMPLATES_DIR / "tasks"
AGENTIC_TEMPLATES = TEMPLATES_DIR / "agentic"
SKILLS_TEMPLATES = AGENTIC_TEMPLATES / ".claude" / "skills"
COMMANDS_TEMPLATES = AGENTIC_TEMPLATES / ".opencode" / "commands"
# Обработчики хуков среды: имя файла одно, раскладка разная — у Claude Code это
# скрипт, на который ссылаются настройки проекта, у opencode — плагин, который
# среда подхватывает из папки сама
HOOK_TEMPLATES = {
    "claude": AGENTIC_TEMPLATES / ".claude" / "hooks",
    "opencode": AGENTIC_TEMPLATES / ".opencode" / "plugin",
    # Codex понимает тот же контракт, что и Claude Code, — тот же обработчик,
    # своя лишь регистрация (`.codex/hooks.json` вместо настроек проекта)
    "codex": AGENTIC_TEMPLATES / ".codex" / "hooks",
}
VAULT_TEMPLATES = TEMPLATES_DIR / "vault"


def _has_release_tail(cfg: dict | None) -> bool:
    """Выпускает ли проект версии — по роли подготовки текстов релиза.

    Именно она означает «мы выпускаем версии»: по ней же считаются зона выпуска
    и конец работы над задачей. Одного утверждённого состава мало — в готовом
    маршруте «Полный» эта роль стоит на выкатке (стенд и прод), а выкатка не
    выпуск версии: changelog там никто не пишет.
    """
    return bool(load_pipeline(cfg or {}).action("release_draft"))


# Опциональные блоки шаблонов: возможность проекта → что исчезает из поставки,
# когда она выключена. Реестр, а не пара констант: заказчик у механизма не один
# (волт, дальше — внешние источники ревью), и вторая зашитая пара развела бы
# вырезание по копиям. Выключенная возможность агенту не видна вовсе: блок
# `<!-- marker -->…<!-- /marker -->` уходит вместе с маркерами, а её скиллы не
# разворачиваются — иначе это инструмент к тому, чего в проекте нет, на который
# к тому же никто не ссылается (блоки соседних скиллов вырезаны).
#   key    — ключ возможности в конфиге проекта
#   marker — имя маркера в шаблонах скиллов и правил
#   skills — скиллы, поставляемые только вместе с возможностью
#   derive — проверка конфига проекта вместо чтения ключа из опций развёртывания
OPTIONAL_BLOCKS = (
    {"key": "vault", "marker": "vault", "skills": ("write-vault",)},
    # Внешние источники ревью: свой скилл им не нужен — это шаги внутри
    # review-task, которых у выключившего возможность просто нет
    {"key": "review_sources", "marker": "review_sources", "skills": ()},
    # Сценарии до кода: свой скилл и шаги, которые его зовут, в скиллах задачи
    {"key": "scenarios", "marker": "scenarios", "skills": ("scenarios",)},
    {"key": "autonomy_enabled", "marker": "autonomy", "skills": (),
     "derive": lambda cfg: cfg.get("autonomy_enabled") is True},
    # Выпуск версий: галочки у него нет и быть не должно — маршрут проекта уже
    # отвечает на этот вопрос, а вторая настройка рядом с ним разошлась бы.
    # Поэтому признак вычисляемый, а реестр остаётся один на оба вида
    {"key": "release", "marker": "release", "skills": ("release",),
     "derive": _has_release_tail},
)

# Папка волта фиксирована: скиллы и правила ссылаются на `vault/` десятками
# упоминаний в тексте — подстановка имени в каждое усложнила бы шаблоны ради
# случая, которого никто не просил
VAULT_DIR = "vault"

# Что в vault/SYS/ — поставка (сверяется с шаблоном), а что данные пользователя.
# README и таксономию заполняет он сам: сверять их с эталоном значило бы
# показывать баннер устаревания на каждую собственную запись
VAULT_TEMPLATE_FILES = ("SYS/structure.md",
                        "SYS/templates/business-note.md",
                        "SYS/templates/code-note.md")
VAULT_DATA_FILES = ("SYS/README.md", "SYS/taxonomy.md")

# Служебные папки волта (верхний уровень поставляемых путей): только они
# наблюдаются на изменения — заметки пользователя в доменных папках правятся
# постоянно, и дёргать ими доску незачем
VAULT_SYSTEM_DIRS = tuple(dict.fromkeys(
    PurePosixPath(rel).parts[0] for rel in VAULT_TEMPLATE_FILES + VAULT_DATA_FILES))

# Заголовок секции правил: по нему опознаётся секция, развёрнутая до маркеров
RULES_MARKER = "TASK MANAGEMENT"

# Границы секции правил внутри агентского файла. Файл принадлежит пользователю,
# поэтому своё опознаётся явным признаком, а не догадкой по заголовкам. Имени
# инструмента в маркере нет: название меняется, а маркеры остаются в проектах
RULES_OPEN = ("<!-- task_management:rules — секцию ведёт доска задач, "
              "текст вне маркеров не трогается -->")
RULES_CLOSE = "<!-- /task_management:rules -->"
_RULES_OPEN_RE = re.compile(r"^[ \t]*<!--\s*task_management:rules\b.*?-->[ \t]*(?:\n|$)",
                            re.MULTILINE)
_RULES_CLOSE_RE = re.compile(r"^[ \t]*<!--\s*/task_management:rules\s*-->[ \t]*(?:\n|$)",
                             re.MULTILINE)
# Посторонняя секция о том же: заголовок любого уровня, **названный** Task
# Management — после номера вида «6.» / «6)» с этих слов начинается текст.
# Упоминание в середине заголовка («… (дополнительно к task management)») —
# подраздел чужой секции, а не секция о задачах
_FOREIGN_RULES_RE = re.compile(r"(?:\d+[.)]?\s*)?task[\s_-]*management\b",
                               re.IGNORECASE)
# То же для волта: своя секция Knowledge Vault спорит с блоком волта в нашей
# секции правил — когда записывать знания и что читать первым. Ищется только
# при включённом волте: без него блока в правилах нет и спорить не с чем
_FOREIGN_VAULT_RE = re.compile(r"(?:\d+[.)]?\s*)?(?:knowledge[\s_-]*)?vault\b",
                               re.IGNORECASE)

# Рубрики внутри раздела создания задач: по ним create_task.py раскладывает
# новое. Выводятся из каталога типов — рубрика и тип это одно и то же понятие,
# и вторым списком оно уже разъезжалось (TASK-119)
BACKLOG_SUBSECTIONS = tuple(meta["section"] for meta in TASK_TYPES.values())

# Эталон структуры файла задачи: его же копирует человек вручную, на него
# ссылаются скиллы, и из него create_task.py собирает новую задачу
TASK_TEMPLATE_FILE = "_TEMPLATE.md"

# Скрипты-инструменты в tasks/: (часть scaffold, ключ конфига, имя шаблона).
# Ключ конфига есть у переименуемых — их имя в проекте задаётся настройкой;
# `None` означает постоянное имя поставки, и новых переименуемых имён мы не
# заводим: переименование доезжало до данных, но не до текстов скиллов (TASK-053)
TOOL_SCRIPTS = (
    ("create_script", "create_script", "create_task.py"),
    ("status_script", "status_script", "set_status.py"),
    ("notify_script", None, "notify.py"),
)


def tool_script_name(part: str, cfg: dict | None = None) -> str:
    """Имя скрипта-инструмента в проекте: настройка или постоянное имя."""
    cfg_key, template_name = next((k, t) for p, k, t in TOOL_SCRIPTS if p == part)
    return (cfg or {}).get(cfg_key, template_name) if cfg_key else template_name

# .gitignore для разворачиваемых агентских папок: не загрязнять git-дерево проекта
AGENTIC_GITIGNORE = (
    "# Агентское окружение, развёрнутое taskboard — в git не попадает\n*\n"
)

# Волт — локальная внешняя память проекта, а не его исходники
VAULT_GITIGNORE = (
    "# Knowledge Vault — локальная память проекта, в git не попадает\n*\n"
)

# Среды агентов, для которых разворачивается окружение. Выбор хранится в
# конфиге проекта (ключ "harnesses"): по раскладке на диске его не угадать —
# папки может не быть просто потому, что проект ещё не открывали в этой среде,
# а планы на неё знает только пользователь.
HARNESSES = ("claude", "opencode", "codex")

# Файл правил каждой среды — тот, который она реально читает. Связь
# много-к-одному: `AGENTS.md` читают и opencode, и Codex, поэтому состав файлов
# нужно разворачивать по множеству, а не по списку сред (см. rules_files)
HARNESS_RULES_FILE = {"claude": "CLAUDE.md", "opencode": "AGENTS.md",
                      "codex": "AGENTS.md"}

# Опция scaffold, которой можно отказаться от конкретного файла правил
_RULES_OPTION = {"CLAUDE.md": "rules_claude", "AGENTS.md": "rules_agents"}


def _block_markers(marker: str) -> tuple[str, str]:
    """Открывающий и закрывающий маркер опционального блока в шаблоне."""
    return f"<!-- {marker} -->", f"<!-- /{marker} -->"


def feature_skills(key: str) -> tuple[str, ...]:
    """Скиллы, поставляемые только вместе с возможностью (пусто — таких нет)."""
    for spec in OPTIONAL_BLOCKS:
        if spec["key"] == key:
            return spec["skills"]
    return ()


def _skipped_skills(features: set[str]) -> set[str]:
    """Скиллы всех выключенных возможностей — их в проект не разворачиваем."""
    return {name for spec in OPTIONAL_BLOCKS if spec["key"] not in features
            for name in spec["skills"]}


def _enabled_features(values: dict | None, cfg: dict | None = None) -> set[str]:
    """Возможности, включённые в переданном наборе.

    Набор — конфиг проекта или опции развёртывания: ключи в них одни и те же,
    а спрашивают у них одно и то же — какие блоки шаблонов остаются.

    Возможности с `derive` читают конфиг проекта: чекбоксы развёртывания
    не задают маршрут или автономный режим. Если `cfg` не передан, сам набор
    считается конфигом.
    """
    values = values if isinstance(values, dict) else {}
    source = cfg if cfg is not None else values
    out: set[str] = set()
    for spec in OPTIONAL_BLOCKS:
        derive = spec.get("derive")
        if derive(source) if derive else values.get(spec["key"]):
            out.add(spec["key"])
    return out


def strip_optional_blocks(text: str, features) -> str:
    """Вырезать блоки выключенных возможностей вместе с маркерами.

    features — включённые возможности; их блоки остаются как есть, вместе с
    маркерами: по ним же режим проекта опознаётся по файлам.
    Если внутри вырезанного блока был заголовок «## Шаг N» — перенумеровать
    последующие шаги и ссылки на них («шаг 6-7» → «шаг 5-6»). Перенумерация
    одна на проход, сколько бы блоков ни сняли.
    """
    enabled = set(features)
    cut = {spec["marker"] for spec in OPTIONAL_BLOCKS if spec["key"] not in enabled}
    if not cut:
        return text
    ends = dict(_block_markers(m) for m in cut)

    out: list[str] = []
    # Конец своего блока: внутри может лежать блок другой выключенной возможности
    skip = None
    removed_steps: list[int] = []
    for line in text.splitlines():
        marker = line.strip()
        if not skip and marker in ends:
            skip = ends[marker]
            continue
        if skip and marker == skip:
            skip = None
            continue
        if skip:
            # Вырезанный полушаг («Шаг 4.5») места в целой нумерации не занимал
            m = re.match(r"^##\s+Шаг\s+(\d+)(?![.,]\d)", line.strip())
            if m:
                removed_steps.append(int(m.group(1)))
            continue
        out.append(line)

    result = _renumber_steps("\n".join(out), removed_steps)

    # Схлопнуть серии пустых строк, оставшиеся после вырезки
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.rstrip("\n") + "\n"


def _renumber_steps(text: str, removed: list[int]) -> str:
    """Сдвинуть номера шагов и ссылки на них на число вырезанных шагов перед ними.

    Считается за один проход по всем вырезанным блокам: сдвиг «на -1» на
    каждый блок по очереди применялся к уже сдвинутым номерам, и при двух
    вырезанных шагах нумерация оставалась с дырой.

    Полушаг («Шаг 4.5») стоит после своего целого шага, поэтому сдвигается и
    тогда, когда вырезан сам этот шаг: без «Шага 4» он идёт за «Шагом 3» и
    становится «3.5», а не остаётся «4.5» перед новым «Шагом 4».
    """
    if not removed:
        return text

    def shift(num: str) -> str:
        whole, dot, frac = num.partition(".")
        n = int(whole)
        gone = sum(1 for r in removed if r < n or (frac and r == n))
        return f"{n - gone}{dot}{frac}"

    def replace(m: re.Match) -> str:
        head = m.group(1) + shift(m.group(2))
        if m.group(3):
            head += "-" + shift(m.group(3))
        return head

    num = r"\d+(?:\.\d+)?"
    return re.sub(rf"(шаг\w*\s+)({num})(?:-({num}))?", replace, text, flags=re.IGNORECASE)


def _copy_file(src: Path, dst: Path) -> bool:
    """Скопировать файл, если dst не существует. Вернуть True, если создан."""
    if dst.exists():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return True


def _renumber_rules(rules_text: str, target_text: str) -> str:
    """Перенумеровать заголовок секции правил под существующие секции файла.

    В файле с секциями вида «# N. ...» — следующий номер; без нумерации —
    заголовок без номера.
    """
    numbers = [
        int(m.group(1))
        for m in re.finditer(r"^#\s+(\d+)\.", target_text, flags=re.MULTILINE)
    ]
    if not numbers:
        return re.sub(r"^#\s*\d+\.\s*", "# ", rules_text, count=1, flags=re.MULTILINE)
    return re.sub(
        r"^#\s*\d+\.", f"# {max(numbers) + 1}.", rules_text, count=1, flags=re.MULTILINE
    )


_START_ROUTE_RULES = {
    "claude": "- **Claude Code.** Перед запуском проверь поле `start_route` в ответе "
              "`py tasks/set_status.py --list` и следуй его указанию. "
              "`route: dispatcher` означает запуск через диспетчер.",
    "opencode": "- **OpenCode.** Перед правками и переводом карточки выполни "
                "`py tasks/set_status.py dispatch start TASK-NNN --harness opencode`.",
    "codex": "- **Codex.** Перед запуском проверь поле `start_route` в ответе "
             "`py tasks/set_status.py --list` и следуй его указанию. "
             "`route: dispatcher` и прежнее `route: codex` означают запуск через диспетчер. "
             "Среда указана в `harness`.",
}


def render_rules(cfg: dict, name: str = "AGENTS.md") -> str:
    """Секция правил под жизненный цикл конкретного проекта.

    Жёстко вписанный «backlog → development → review → testing → completed»
    врал бы всем, кто настроил пайплайн под себя, поэтому статусы в правилах
    подставляются из конфига — как и в скиллах, которые спрашивают их у скрипта.
    """
    pipeline = load_pipeline(cfg)
    statuses = pipeline.statuses()
    route = [s for s in statuses if not s.get("offramp")]
    offramps = [s for s in statuses if s.get("offramp")]

    line = " → ".join(s["key"] for s in route)
    if offramps:
        line += "  (+ вне маршрута: " + ", ".join(s["key"] for s in offramps) + ")"

    active = cfg.get("harnesses")
    if name == "CLAUDE.md":
        rule_harnesses = ("claude",)
    else:
        rule_harnesses = tuple(h for h in ("opencode", "codex")
                               if not isinstance(active, dict) or active.get(h))
    features = _enabled_features(cfg)
    if not {"codex", "claude"} & set(rule_harnesses):
        features.discard("autonomy_enabled")
    template = (AGENTIC_TEMPLATES / "rules_section.md").read_text(encoding="utf-8")
    template = strip_optional_blocks(template, features)

    return template.format(
        start_route_rules="\n".join(_START_ROUTE_RULES[h] for h in rule_harnesses),
        pipeline_line=line,
        statuses_line=" | ".join(s["key"] for s in statuses),
        sections_line=", ".join(s["section"] for s in statuses),
        pick_section=pipeline.section_of(pipeline.action("pick") or "") or "Queue",
        create_section=pipeline.section_of(pipeline.action("create") or "") or "Backlog",
        start_status=pipeline.action("start") or "development",
    )


def sync_rules(project_root: Path, cfg: dict, names: list[str] | None = None) -> list[str]:
    """Переписать уже развёрнутую секцию правил под текущий пайплайн проекта.

    Вызывается после смены жизненного цикла: иначе в AGENTS.md/CLAUDE.md
    остаётся описание прежнего маршрута, и агент действует по нему.
    Трогаем только саму секцию — остальной текст файла принадлежит пользователю.
    names — обновить только перечисленные файлы (точечное обновление из UI).
    """
    updated: list[str] = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        if names is not None and name not in names:
            continue
        target = project_root / name
        if not target.is_file():
            continue
        content = target.read_text(encoding="utf-8-sig")
        span = _rules_span(content)
        if not span:
            continue
        section = _renumber_rules(render_rules(cfg, name), content[:span[0]])
        current = content[span[2]:span[3]]
        # Сравниваем текст секции, а не файл: иначе файл, развёрнутый до
        # маркеров, переписывался бы ради одних маркеров — молча, без повода
        if current.rstrip("\n") != section.rstrip("\n"):
            baseline.backup(project_root, "rules", name, current, cfg)
            target.write_text(_put_rules(content, section), encoding="utf-8")
            updated.append(name)
        _remember(project_root, "rules", name, _current_text("rules", target) or "", cfg)
    return updated


def _legacy_rules_bounds(content: str) -> tuple[int, int] | None:
    """Секция без маркеров: от заголовка `# … TASK MANAGEMENT` до следующего `# `."""
    heading = None
    for m in re.finditer(r"^#\s+.*$", content, flags=re.MULTILINE):
        if RULES_MARKER.lower() in m.group(0).lower():
            heading = m
            break
    if heading is None:
        return None
    rest = content[heading.end():]
    nxt = re.search(r"^#\s+", rest, flags=re.MULTILINE)
    return heading.start(), heading.end() + (nxt.start() if nxt else len(rest))


def _rules_span(content: str) -> tuple[int, int, int, int] | None:
    """Секция правил в агентском файле: (начало, конец, начало текста, конец текста).

    Внешние границы включают маркеры, внутренние — только текст секции: его
    сравнивают со слепком и шаблоном, поэтому маркеры в состояние не входят и
    файл, развёрнутый до них, не становится «устаревшим» от их появления.
    Размеченная секция — пара маркеров (открывающий берётся ближайший к
    закрывающему). Без пары — прежнее правило по заголовку; осиротевший
    открывающий маркер прямо над таким заголовком входит в секцию, чтобы
    запись не множила маркеры.
    """
    for close in _RULES_CLOSE_RE.finditer(content):
        opens = list(_RULES_OPEN_RE.finditer(content, 0, close.start()))
        if opens:
            opened = opens[-1]
            return opened.start(), close.end(), opened.end(), close.start()
    bounds = _legacy_rules_bounds(content)
    if bounds is None:
        return None
    start, end = bounds
    opened = next((m for m in _RULES_OPEN_RE.finditer(content, 0, start)
                   if not content[m.end():start].strip()), None)
    return (opened.start() if opened else start), end, start, end


def _rules_bounds(content: str) -> tuple[int, int] | None:
    """Внешние границы секции правил (вместе с маркерами)."""
    span = _rules_span(content)
    return (span[0], span[1]) if span else None


def _put_rules(content: str, section: str) -> str:
    """Файл с секцией правил в маркерах: на месте прежней или в конце."""
    block = f"{RULES_OPEN}\n{section.rstrip(chr(10))}\n{RULES_CLOSE}\n"
    span = _rules_span(content)
    if span is None:
        return (content.rstrip("\n") + "\n\n" + block) if content.strip() else block
    after = content[span[1]:]
    if after and not after.startswith("\n"):
        after = "\n" + after
    return content[:span[0]] + block + after


def _foreign_rules(content: str, patterns: tuple[re.Pattern, ...] = (_FOREIGN_RULES_RE,)
                   ) -> list[tuple[int, int, str, int]]:
    """Посторонние секции правил: [(начало, конец, заголовок, номер строки)].

    Заголовок любого уровня, названный по одному из patterns (Task Management,
    при волте — и Knowledge Vault), вне нашей секции — старые или свои
    правила, которые агент прочтёт рядом с актуальными.
    Секция тянется до заголовка того же или старшего уровня; строки внутри
    блоков кода заголовками не считаются. Упоминание в тексте — не секция.
    """
    span = _rules_span(content)
    headings: list[tuple[int, int, str, int]] = []  # (позиция, уровень, текст, строка)
    fence = None
    pos = 0
    for lineno, line in enumerate(content.splitlines(keepends=True), start=1):
        stripped = line.strip()
        marker = re.match(r"(`{3,}|~{3,})", stripped)
        if marker:
            if fence is None:
                fence = marker.group(1)[0]
            elif stripped.startswith(fence * 3):
                fence = None
        elif fence is None:
            # Markdown считает заголовком и строку с отступом до трёх пробелов;
            # четыре — уже блок кода
            m = re.match(r" {0,3}(#{1,6})\s+(.*)$", line.rstrip("\r\n"))
            if m:
                headings.append((pos, len(m.group(1)), m.group(2).strip(), lineno))
        pos += len(line)

    found: list[tuple[int, int, str, int]] = []
    for i, (start, level, text, lineno) in enumerate(headings):
        if span and span[0] <= start < span[1]:
            continue
        if found and start < found[-1][1]:
            continue  # подраздел уже найденной секции
        if not any(p.match(text) for p in patterns):
            continue
        end = next((h[0] for h in headings[i + 1:] if h[1] <= level), len(content))
        if span and start < span[0] < end:
            end = span[0]
        found.append((start, end, "#" * level + " " + text, lineno))
    return found


def _append_rules(project_root: Path, names: list[str], cfg: dict) -> tuple[list[str], list[str]]:
    """Дописать секцию правил в указанные агентские файлы (создаёт при отсутствии).

    Вернуть (дописано, уже_было).
    """
    appended: list[str] = []
    present: list[str] = []
    for name in names:
        target = project_root / name
        # utf-8-sig: BOM в начале файла не должен ломать детект секций и нумерацию
        content = target.read_text(encoding="utf-8-sig") if target.exists() else ""
        # Та же проверка, что у баннера: разойдясь, они дают кнопку, которая
        # молча ничего не делает (TASK-282)
        if _rules_span(content):
            present.append(name)  # существующую секцию обновляет sync_rules
            continue
        section = _renumber_rules(render_rules(cfg, name), content)
        target.write_text(_put_rules(content, section), encoding="utf-8")
        _remember(project_root, "rules", name, _current_text("rules", target) or "", cfg)
        appended.append(name)
    return appended, present


def scaffold_project(tasks_dir: Path, cfg: dict, options: dict | None = None) -> dict:
    """Развернуть структуру tasks/ и (опционально) агентское окружение.

    options:
      skills       — скиллы Claude Code в <корень>/.claude/skills/
      commands     — команды-обёртки opencode в <корень>/.opencode/commands/
      rules_agents — секция правил TASK MANAGEMENT в AGENTS.md
      rules_claude — секция правил TASK MANAGEMENT в CLAUDE.md
      vault        — оставить волт-блоки в скиллах (иначе вырезаются)
      parts        — точечное восстановление перечисленных частей
                     (board | create_script | epics | gitignore | logs |
                     skills | commands); остальное не трогается

    Существующие артефакты не перезаписываются (попадают в skipped).
    Расходящиеся с шаблоном инструменты (правленные скиллы, скрипты) полное
    развёртывание тоже не трогает — они попадают в diverged: у пользователя
    там могут быть свои инструкции, и терять их по нажатию одной кнопки
    нельзя. Перезапись возможна только точечно (parts), то есть по кнопке
    «Обновить» рядом с diff, где видно, что именно изменится.
    """
    options = options or {}
    # Выбор сред задаёт состав поставки: он же ляжет в конфиг проекта, поэтому
    # дальше все функции раскладки читают его отсюда, а не гадают по диску
    chosen = options.get("harnesses")
    if isinstance(chosen, dict):
        cfg = {**cfg, "harnesses": {h: bool(chosen.get(h)) for h in HARNESSES}}
    active = harnesses(tasks_dir.parent, cfg)

    opt_skills = options.get("skills", any(active.values()))
    opt_commands = options.get("commands", active["opencode"])
    # Какие опциональные блоки остаются в текстах — решает пользователь здесь и
    # сейчас (чекбоксы развёртывания), а не состояние проекта на диске
    opt_features = _enabled_features(options, cfg)
    opt_vault = "vault" in opt_features
    parts = options.get("parts")

    created: list[str] = []
    skipped: list[str] = []
    replaced: list[str] = []
    diverged: list[str] = []
    # Перезаписываем только при точечном восстановлении: там пользователь
    # нажал «Обновить» у конкретного элемента, посмотрев его diff
    overwrite = bool(parts)

    # --- Структура tasks/ (полностью или только запрошенные части) ---
    tasks_dir.mkdir(parents=True, exist_ok=True)
    project_root = tasks_dir.parent
    want = set(parts) if parts else {"board", "create_script", "status_script",
                                     "notify_script", "template", "epics",
                                     "gitignore", "logs"}

    if "board" in want:
        board_name = cfg.get("board_file", "board.md")
        if _copy_file_raw(
            TASKS_TEMPLATES / "board.md",
            tasks_dir / board_name,
            lambda t: t.format(sections=render_sections(load_pipeline(cfg))),
        ):
            created.append(board_name)
        else:
            skipped.append(board_name)

    # Скрипты — инструменты, а не данные пользователя: устаревшую версию
    # обновляем до шаблонной, но только по явной команде (кнопка «Обновить»).
    # Полное развёртывание расходящийся файл не трогает — см. overwrite
    for part, _cfg_key, template_name in TOOL_SCRIPTS:
        if part not in want:
            continue
        script_name = tool_script_name(part, cfg)
        script_path = tasks_dir / script_name
        template_text = (TASKS_TEMPLATES / template_name).read_text(encoding="utf-8")
        current = _read(script_path)
        if current is None:
            script_path.write_text(template_text, encoding="utf-8")
            _remember(project_root, part, script_name, template_text, cfg)
            created.append(script_name)
        elif _same_content(current, template_text):
            skipped.append(script_name)
            if baseline.read(project_root, part, script_name, cfg) is None:
                _remember(project_root, part, script_name, template_text, cfg)
        elif overwrite:
            baseline.backup(project_root, part, script_name, current, cfg)
            script_path.write_text(template_text, encoding="utf-8")
            _remember(project_root, part, script_name, template_text, cfg)
            replaced.append(script_name)
        else:
            diverged.append(script_name)

    # Шаблон задачи — инструмент, а не данные: правится редко, но обновляется
    # до эталона по кнопке, как скрипты
    if "template" in want:
        template_path = tasks_dir / TASK_TEMPLATE_FILE
        template_text = (TASKS_TEMPLATES / TASK_TEMPLATE_FILE).read_text(encoding="utf-8")
        current = _read(template_path)
        if current is None:
            template_path.write_text(template_text, encoding="utf-8")
            _remember(project_root, "template", TASK_TEMPLATE_FILE, template_text, cfg)
            created.append(TASK_TEMPLATE_FILE)
        elif _same_content(current, template_text):
            skipped.append(TASK_TEMPLATE_FILE)
            if baseline.read(project_root, "template", TASK_TEMPLATE_FILE, cfg) is None:
                _remember(project_root, "template", TASK_TEMPLATE_FILE, template_text, cfg)
        elif overwrite:
            baseline.backup(project_root, "template", TASK_TEMPLATE_FILE, current, cfg)
            template_path.write_text(template_text, encoding="utf-8")
            _remember(project_root, "template", TASK_TEMPLATE_FILE, template_text, cfg)
            replaced.append(TASK_TEMPLATE_FILE)
        else:
            diverged.append(TASK_TEMPLATE_FILE)

    # (часть, файл-шаблон, имя в проекте): шаблон gitignore хранится без точки —
    # иначе он сам срабатывает как ignore-правило в репозитории инструмента
    for part, src_name, dst_name in (("epics", "epics.md", "epics.md"),
                                     ("gitignore", "gitignore_template", ".gitignore")):
        if part in want:
            if _copy_file(TASKS_TEMPLATES / src_name, tasks_dir / dst_name):
                created.append(dst_name)
            else:
                skipped.append(dst_name)

    if "logs" in want:
        logs_name = cfg.get("logs_dir", "logs")
        logs_path = tasks_dir / logs_name
        if logs_path.exists():
            skipped.append(f"{logs_name}/")
        else:
            logs_path.mkdir()
            created.append(f"{logs_name}/")

    # Точечное восстановление: только запрошенные части
    if parts:
        names = options.get("names")
        if "vault" in want:
            c, r, s, d = deploy_vault(project_root, overwrite=True, names=names, cfg=cfg)
            created += c
            replaced += r
            skipped += s
            diverged += d
            # Волт без своего скилла — половина работы: пользователь нажал одну
            # кнопку и ждёт рабочее хранилище, а не заготовку под него.
            # Недостающее создаём, правленное не трогаем (overwrite=False)
            if names is None:
                for agentic in ("skills", "commands"):
                    if agentic in want:
                        continue  # эту часть и так развернут ниже, целиком
                    # Команды нужны только opencode: у остальных их не бывает
                    if agentic == "commands" and not active["opencode"]:
                        continue
                    c, r, s, d = refresh_agentic(
                        project_root, agentic, cfg=cfg, overwrite=False,
                        features=project_features(project_root, cfg) | {"vault"},
                        names=list(feature_skills("vault")))
                    created += c
                    replaced += r
                    diverged += d
        if "hook_registration" in want:
            replaced += register_hook(project_root, cfg)
        for part in ("skills", "commands", "hooks", "rules"):
            if part not in want:
                continue
            c, r, s, d = refresh_agentic(project_root, part, names=names, cfg=cfg)
            created += c
            replaced += r
            skipped += s
            diverged += d
            # У хуков файл и регистрация образуют одну рабочую часть. Поэтому
            # кнопка баннера «развернуть хуки» восстанавливает и обработчики,
            # и ссылки на них в настройках выбранных сред.
            if part == "hooks":
                replaced += register_hook(project_root, cfg)
            # Кнопка на баннере разворачивает часть в папку, которой могло ещё
            # не быть: без .gitignore её содержимое утечёт в git проекта.
            # Проверяем независимо от того, создали ли что-то сейчас: часть
            # может быть давно на месте, а игнор её так и не покрывать
            targets = {
                "skills": lambda: [d for _p, d in _skills_dirs(project_root, cfg)],
                "commands": lambda: [_deployed_commands(project_root)],
                "hooks": lambda: [d for _h, d in _hook_dirs(project_root, cfg)],
            }.get(part)
            if targets:
                for target in targets():
                    outcome = _ensure_ignored(target.parent, target.name)
                    if outcome == "created":
                        created.append(f"{target.parent.name}/.gitignore")
                    elif outcome == "appended":
                        replaced.append(
                            f"{target.parent.name}/.gitignore (дописано: {target.name}/)")
        return {"created": created, "skipped": skipped, "replaced": replaced,
                "diverged": diverged, "rules": {"appended": [], "already_present": []}}

    # --- Агентское окружение (в корне проекта) ---

    if opt_skills:
        # Состав блоков здесь задаёт пользователь чекбоксами, а не текущее
        # состояние проекта
        c, r, s, d = refresh_agentic(project_root, "skills", features=opt_features,
                                     cfg=cfg, overwrite=overwrite)
        created += c
        replaced += r
        skipped += s
        diverged += d
        # .gitignore кладём в каждую агентскую папку, куда легли скиллы
        for _prefix, skills_dir in _skills_dirs(project_root, cfg):
            outcome = _ensure_ignored(skills_dir.parent, skills_dir.name)
            if outcome == "created":
                created.append(f"{skills_dir.parent.name}/.gitignore")
            elif outcome == "appended":
                replaced.append(
                    f"{skills_dir.parent.name}/.gitignore (дописано: {skills_dir.name}/)")
            else:
                skipped.append(f"{skills_dir.parent.name}/.gitignore")

    # Волт — часть поставки, а не только режим текстов: без структуры скиллы
    # ссылались бы на папку, которой никто не создаёт
    if opt_vault:
        c, r, s, d = deploy_vault(project_root, overwrite=overwrite, cfg=cfg)
        created += c
        replaced += r
        skipped += s
        diverged += d

    if opt_commands:
        c, r, s, d = refresh_agentic(project_root, "commands", features=opt_features,
                                     overwrite=overwrite)
        created += c
        replaced += r
        skipped += s
        diverged += d
        commands_dir = _deployed_commands(project_root)
        outcome = _ensure_ignored(commands_dir.parent, commands_dir.name)
        if outcome == "created":
            created.append(f"{commands_dir.parent.name}/.gitignore")
        elif outcome == "appended":
            replaced.append(
                f"{commands_dir.parent.name}/.gitignore (дописано: {commands_dir.name}/)")
        else:
            skipped.append(f"{commands_dir.parent.name}/.gitignore")

    # Обработчики хуков едут с любой выбранной средой: они ловят то, чего скрипт
    # не видит вовсе — коммит и push, пока задача числится в работе
    if opt_skills or opt_commands:
        c, r, s, d = refresh_agentic(project_root, "hooks", features=opt_features,
                                     cfg=cfg, overwrite=overwrite)
        created += c
        replaced += r
        skipped += s
        diverged += d
        # Ссылка на обработчик в файле настроек среды: файл пользователя,
        # поэтому правится только своя запись
        replaced += register_hook(project_root, cfg)
        for _harness, hooks_dir in _hook_dirs(project_root, cfg):
            outcome = _ensure_ignored(hooks_dir.parent, hooks_dir.name)
            if outcome == "created":
                created.append(f"{hooks_dir.parent.name}/.gitignore")
            elif outcome == "appended":
                replaced.append(
                    f"{hooks_dir.parent.name}/.gitignore (дописано: {hooks_dir.name}/)")

    # Состав файлов правил задаёт выбор сред; отдельные ключи (rules_agents /
    # rules_claude, легаси-«rules» на оба) оставлены как явное «этот не надо»
    legacy_rules = options.get("rules", True)
    rules_appended: list[str] = []
    rules_present: list[str] = []
    rules_names = [n for n in rules_files(project_root, cfg)
                   if options.get(_RULES_OPTION[n], legacy_rules)]
    if rules_names:
        rules_appended, rules_present = _append_rules(project_root, rules_names, cfg)
        # Уже развёрнутую секцию не переписываем: пользователь мог дополнить её
        # под свой процесс. Разошедшуюся показываем в diverged — обновляется
        # кнопкой рядом с diff, как скиллы
        diverged += [name for name, _path, expected in _rules_targets(project_root, cfg)
                     if name in rules_present
                     and not _same_content(_current_text("rules", project_root / name),
                                           expected)]

    return {
        "created": created,
        "skipped": skipped,
        "replaced": replaced,
        "diverged": diverged,
        "rules": {"appended": rules_appended, "already_present": rules_present},
    }


def _copy_file_raw(src: Path, dst: Path, transform) -> bool:
    """Записать src в dst через текстовую трансформацию, если dst не существует."""
    if dst.exists():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(transform(src.read_text(encoding="utf-8")), encoding="utf-8")
    return True


def _write_if_absent(dst: Path, text: str) -> bool:
    """Записать текст в dst, если файла нет. Вернуть True, если создан."""
    if dst.exists():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(text, encoding="utf-8")
    return True


# Записи .gitignore, покрывающие в папке вообще всё
_ANY_COVERING = ("*", "**", "*/", "**/")


def _ignore_covers(text: str, folder: str) -> bool:
    """Прячет ли этот .gitignore папку folder.

    Разбор нарочно грубый — по точным записям: полноценные правила git
    (вложенность, порядок, отрицания) нам не нужны, а ошибиться в сторону
    «уже покрыто» нельзя — тогда папка утечёт в git. Отрицание `!folder/`
    покрытием не считается: это ровно противоположное указание.
    """
    covering = set(_ANY_COVERING)
    for name in (folder, f"/{folder}"):
        covering |= {name, f"{name}/", f"{name}/*", f"{name}/**"}
    return any(line.strip() in covering for line in text.splitlines())


def _ensure_ignored(agent_dir: Path, folder: str) -> str:
    """Гарантировать, что <agent_dir>/.gitignore прячет папку folder.

    Вернуть "created" | "appended" | "present". Существующий файл может быть
    пользовательским (`.claude/.gitignore` со своими записями — обычное дело),
    поэтому не перезаписываем его шаблоном, а дописываем недостающую запись
    в конец — иначе развёрнутое окружение утекает в git проекта.
    """
    path = agent_dir / ".gitignore"
    if _write_if_absent(path, AGENTIC_GITIGNORE):
        return "created"
    text = path.read_text(encoding="utf-8")
    if _ignore_covers(text, folder):
        return "present"
    if text and not text.endswith("\n"):
        text += "\n"
    path.write_text(text + f"{folder}/\n", encoding="utf-8")
    return "appended"


# --- Выбор сред (харнессов) ---

def harness_choice(cfg: dict | None) -> dict | None:
    """Сохранённый выбор сред или None, если его ещё не делали.

    None — не «сред нет», а «не спрашивали»: UI показывает диалог выбора,
    а проверки полноты по средам до ответа молчат.
    """
    raw = (cfg or {}).get("harnesses")
    if not isinstance(raw, dict) or not any(h in raw for h in HARNESSES):
        return None
    return {h: bool(raw.get(h)) for h in HARNESSES}


def detect_harnesses(project_root: Path) -> dict:
    """Чем проект похоже пользуется — предзаполнение диалога выбора.

    Не найдено ничего — проект просто не открывали ни в одной среде;
    предлагаем обе, лишнее пользователь снимет сам.
    """
    # `AGENTS.md` читают обе среды, и по нему их не различить: предзаполняем обе,
    # лишнюю пользователь снимет. Своя папка — признак однозначный
    agents_md = (project_root / "AGENTS.md").is_file()
    found = {
        "claude": (project_root / ".claude").is_dir() or (project_root / "CLAUDE.md").is_file(),
        "opencode": (project_root / ".opencode").is_dir() or agents_md,
        "codex": (project_root / ".codex").is_dir() or agents_md,
    }
    return found if any(found.values()) else {h: True for h in HARNESSES}


def harnesses(project_root: Path, cfg: dict | None = None) -> dict:
    """Действующий набор сред: сохранённый выбор, иначе определённый по проекту."""
    return harness_choice(cfg) or detect_harnesses(project_root)


# --- Актуальность развёрнутого агентского окружения ---

def _skills_dirs(project_root: Path,
                 cfg: dict | None = None) -> list[tuple[str, Path]]:
    """Куда кладём скиллы: (префикс имени, папка). Копий может быть две.

    Правило «одна копия» держится ровно до тех пор, пока среды читают общий
    каталог: opencode читает `.claude/skills`, поэтому паре claude+opencode
    хватает одной папки, а отдельная `.opencode/skills` нужна проекту без
    Claude Code. Codex не читает ни ту, ни другую — только `.codex/skills`
    (и `.agents/skills`), поэтому вместе с Claude Code он требует второй копии.

    Префикс отличает элементы второй копии в отчёте и в ключах слепков — тем же
    приёмом, что у обработчиков хуков. У основной копии он пуст: имена скиллов
    в уже развёрнутых проектах менять нельзя, иначе их слепки разом теряют
    происхождение.

    Смена выбора прежнюю копию не удаляет (там могут быть правки), но в
    проверке участвуют только действующие расположения.
    """
    active = harnesses(project_root, cfg)
    dirs: list[tuple[str, Path]] = []
    if active["claude"]:
        dirs.append(("", project_root / ".claude" / "skills"))
    elif active["opencode"]:
        dirs.append(("", project_root / ".opencode" / "skills"))
    if active["codex"]:
        dirs.append(("codex/" if dirs else "", project_root / ".codex" / "skills"))
    # Сред не выбрано вовсе — расположение прежнее: место должно быть известно
    # и до выбора, иначе проверки не на что опереть
    return dirs or [("", project_root / ".claude" / "skills")]


# Все папки, откуда какая-нибудь среда читает скиллы. Действующие выбирает
# `_skills_dirs`, остальные после смены сред остаются на диске с прежней копией
SKILL_LOCATIONS = (".claude/skills", ".opencode/skills", ".codex/skills")


def _skill_moves(project_root: Path, targets: list[tuple[str, Path, str]],
                 absent: list[str], cfg: dict | None = None) -> list[dict]:
    """Недостающие скиллы, которые лежат в неактивной папке: переезд, а не нехватка.

    Сменили среды — действующим стало другое расположение, и скиллов там
    правда нет. Но файлы на месте, в прежней папке: сменилось не наличие, а
    адрес, и говорить об этом «не хватает» значит пугать человека пропажей.
    Возвращает [{source, target, names, whole}] на пару папок; `whole` — в новой
    папке нет ещё ни одного скилла поставки.
    """
    active = {d.resolve() for _p, d in _skills_dirs(project_root, cfg)}
    inactive = [rel for rel in SKILL_LOCATIONS
                if (project_root / rel).resolve() not in active]
    wanted = set(absent)
    moves: dict[tuple[str, str], list[str]] = {}
    for name, path, _text in targets:
        if name not in wanted:
            continue
        skill, folder = path.parent.name, path.parent.parent
        source = next((rel for rel in inactive
                       if (project_root / rel / skill / "SKILL.md").is_file()), None)
        if source:
            target = folder.relative_to(project_root).as_posix()
            moves.setdefault((source, target), []).append(name)
    out = []
    for (source, target), names in moves.items():
        in_target = [n for n, path, _t in targets
                     if path.parent.parent.relative_to(project_root).as_posix() == target]
        out.append({"source": source, "target": target, "names": names,
                    "whole": set(in_target) <= set(names)})
    return out


def _deployed_skills(project_root: Path, cfg: dict | None = None) -> Path:
    """Основная копия скиллов — там, где её ищут вопросы «развёрнуто ли вообще»."""
    return _skills_dirs(project_root, cfg)[0][1]


def _deployed_commands(project_root: Path) -> Path:
    return project_root / ".opencode" / "commands"


def _read(path: Path) -> str | None:
    """Прочитать файл (BOM не должен считаться расхождением). None — нет файла."""
    try:
        return path.read_text(encoding="utf-8-sig")
    except Exception:
        return None


def _same_content(current: str | None, expected: str) -> bool:
    """Совпадает ли развёрнутый файл с эталоном — построчно, как в diff.

    Ровно то сравнение, что показывает пользователю agentic_diff: иначе
    расхождение, невидимое в diff (редактор съел хвостовой перевод строки),
    даёт баннер устаревания, который нечем объяснить и нельзя убрать правкой.
    Живёт оно в `baseline`: там же сравниваются слепок с эталоном, и двух
    разных «одинаково» у нас быть не должно.
    """
    return baseline.same_text(current, expected)


def _remember(project_root: Path, part: str, name: str, text: str,
              cfg: dict | None = None) -> None:
    """Записать слепок развёрнутого элемента — то, из чего проект развернули.

    Вызывается сразу после записи файла: без слепка следующее расхождение
    снова станет безымянным («отличается от шаблона»), а слить правки будет
    не с чем.
    """
    baseline.write(project_root, part, name, text, cfg)


def _skill_targets(project_root: Path, features: set[str] | None = None,
                   cfg: dict | None = None) -> list[tuple[str, Path, str]]:
    """(имя, путь развёрнутого файла, эталонный текст) для каждого скилла шаблона.

    Перечисляем только скиллы шаблонов: чужие файлы рядом (собственные скиллы
    пользователя) в целевой список не попадают и не трогаются.
    Эталон выбирается по набору возможностей: явному (выбор пользователя при
    развёртывании) или, если не задан, определённому по самому проекту.
    """
    if features is None:
        features = project_features(project_root, cfg)
    skipped = _skipped_skills(features)
    out: list[tuple[str, Path, str]] = []
    for skill_dir in sorted(SKILLS_TEMPLATES.iterdir()):
        if not skill_dir.is_dir():
            continue
        # Скилл выключенной возможности не поставляется: иначе проект получает
        # инструмент к тому, чего у него нет
        if skill_dir.name in skipped:
            continue
        raw = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        text = strip_optional_blocks(raw, features)
        for prefix, skills_dir in _skills_dirs(project_root, cfg):
            out.append((f"{prefix}{skill_dir.name}",
                        skills_dir / skill_dir.name / "SKILL.md", text))
    return out


# Настройки проекта Claude Code — **файл пользователя**: там его разрешения,
# переменные окружения и, возможно, собственные хуки. Модель поставки «файл равен
# эталону» к нему неприменима: сверять чужое значит показывать баннер устаревания
# на каждую его запись. Приём тот же, что у секции правил внутри CLAUDE.md —
# правим только свою запись, остальное остаётся владельцу дословно.
CLAUDE_SETTINGS = ".claude/settings.json"
CODEX_HOOKS = ".codex/hooks.json"
# Файл, куда каждая среда ждёт запись о хуке. Codex держит хуки отдельным
# файлом, но формат блока `hooks` у него тот же, что в настройках Claude Code,
# — и он точно так же может содержать хуки пользователя, поэтому правим только
# свою запись. opencode здесь не участвует: плагин он берёт из папки сам
HOOK_REGISTRATION_FILE = {"claude": CLAUDE_SETTINGS, "codex": CODEX_HOOKS}
# У Claude поставляется подсказка о незавершённой работе. Обе среды получают
# ещё уведомление о моменте, когда ход переходит к человеку: он возникает
# глубже обычного хода агента и из правил/скиллов его поймать невозможно.
#
# **Поводов два, и у Claude Code им нужны две двери.** Событие `Notification`
# с видом `permission_prompt` для различения не годится: диалог доступа и
# вопрос с вариантами приходят в нём одинаково — тот же `message`, никакого
# имени инструмента. Поэтому разрешение ловится синхронным `PermissionRequest`
# (там есть `tool_name`), а `Notification` остаётся ожиданию ввода, и
# `permission_prompt` из его фильтра **исключён**: иначе на одно разрешение
# человек получит две карточки. У Codex события `Notification` нет вовсе:
# разрешение ловит `PermissionRequest`, а вопрос — `PreToolUse` инструмента
# `request_user_input`, потому что сам вопрос разрешения не просит.
#
# **Уведомление не держит диалог доступа:** запись асинхронная, а короткий
# таймаут страхует среду, которая `async` не понимает, — иначе она ждала бы
# обработчик дефолтные десять минут.
#
# **Отпавший повод убирают с доски.** Реплика человека, конец хода агента и
# ответ на заданный вопрос — моменты, когда звать больше некого; обработчик в
# них просит доску снять уведомления своей сессии. У вопроса момент точный
# (среда закрывает вызов инструмента вопроса). Решения по разрешению ни одна
# из двух сред не сообщает: карточку снимает завершение действия (поэтому
# завершение слушается у **любого** инструмента). Отказ у Codex прерывает ход
# (`Interrupt`), а Claude Code о нём не сообщает ничем — карточку снимает
# следующая реплика человека.
#
# **Простой зовёт с задержкой и раз на ожидание.** Ожидание открывают реплика
# человека (`UserPromptSubmit`) и конец хода агента (`Stop`): по ним обработчик
# сбрасывает отметку, а отложенная проверка простоя сверяется с ней. Обе записи
# асинхронные — реплику и конец хода уведомление не задерживает.
NOTICE_MOMENTS = ("idle_prompt", "agent_needs_input",
                  "elicitation_dialog", "elicitation_url_dialog")
HOOK_REGISTRATIONS = {
    "claude": (
        {"event": "PostToolUse", "matcher": "Bash", "script": "work-hint.py"},
        {"event": "Notification", "matcher": "|".join(NOTICE_MOMENTS),
         "script": "attention-notify.py", "timeout": 5},
        {"event": "PermissionRequest", "matcher": "*",
         "script": "attention-notify.py", "async": True, "timeout": 5},
        {"event": "UserPromptSubmit", "matcher": "*",
         "script": "attention-notify.py", "async": True, "timeout": 5},
        {"event": "Stop", "matcher": "*",
         "script": "attention-notify.py", "async": True, "timeout": 5},
        {"event": "PostToolUse", "matcher": "*",
         "script": "attention-notify.py", "async": True, "timeout": 5},
        {"event": "PostToolUseFailure", "matcher": "*",
         "script": "attention-notify.py", "async": True, "timeout": 5},
        # Состояние открытого чата исполнителя. Записи синхронные: ввод в
        # устаревшем окне нужно отменить до начала хода.
        # На старте и в конце хода рядом запускается ожидание событий, оно
        # будит свободный чат. Срок равен сроку ожидания в самом обработчике.
        *({"event": event, "matcher": "*", "script": "dispatch-chat.py", "timeout": 15,
           **({"wait": 86400} if event in {"SessionStart", "Stop"} else {})}
          for event in ("SessionStart", "UserPromptSubmit", "Stop", "StopFailure", "SessionEnd")),
    ),
    "codex": (
        {"event": "PostToolUse", "matcher": "Bash", "script": "work-hint.py"},
        # Подписка на решение должна успеть до показа диалога: фоновый хук
        # может пропустить быстрый ответ человека. Ожидание подписки ≤ 1,2 с.
        {"event": "PermissionRequest", "matcher": "*",
         "script": "permission-notify.py", "timeout": 5},
        {"event": "PreToolUse", "matcher": "request_user_input",
         "script": "permission-notify.py", "async": True, "timeout": 5},
        {"event": "PostToolUse", "matcher": "*",
         "script": "permission-notify.py", "async": True, "timeout": 5},
        {"event": "UserPromptSubmit", "matcher": "*",
         "script": "permission-notify.py", "async": True, "timeout": 5},
        {"event": "UserPromptSubmit", "matcher": "*",
         "script": "dispatch-inbox.py", "timeout": 5},
        {"event": "Stop", "matcher": "*",
         "script": "permission-notify.py", "async": True, "timeout": 5},
        # Таймаут `Interrupt` у Codex не больше трёх секунд: больший он
        # урезает с предупреждением при каждом старте сессии
        {"event": "Interrupt", "matcher": "*",
         "script": "permission-notify.py", "async": True, "timeout": 3},
    ),
}


def _settings_path(project_root: Path, harness: str = "claude") -> Path:
    return Path(project_root) / HOOK_REGISTRATION_FILE[harness]


def _hook_command(harness: str = "claude", script: str = "work-hint.py") -> str:
    """Чем звать обработчик. Лаунчер `py` есть только на Windows.

    Путь до обработчика у сред задаётся по-разному. Claude Code подставляет
    в команду `CLAUDE_PROJECT_DIR`; у Codex такой переменной нет вовсе, зато
    процесс хука он запускает из корня проекта — оттуда работает относительный
    путь, и абсолютный, который в шаблон поставки всё равно не зашить, не нужен.
    """
    python = "py" if os.name == "nt" else "python3"
    if harness == "codex":
        return f"{python} .codex/hooks/{script}"
    return f'{python} "${{CLAUDE_PROJECT_DIR}}/.claude/hooks/{script}"'


def _hook_entry(harness: str, spec: dict) -> dict:
    handler = {"type": "command", "command": _hook_command(harness, spec["script"])}
    for key in ("async", "timeout"):
        if key in spec:
            handler[key] = spec[key]
    handlers = [handler]
    if "wait" in spec:
        handlers.append({"type": "command", "command": handler["command"] + " wait",
                         "asyncRewake": True, "timeout": spec["wait"]})
    return {"matcher": spec["matcher"], "hooks": handlers}


def _read_settings(project_root: Path, harness: str = "claude") -> dict | None:
    """Настройки проекта или None, если файла нет либо он не читается.

    Битый JSON — не повод переписывать чужой файл начисто: молчим и не трогаем.
    """
    path = _settings_path(project_root, harness)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def hooks_unreadable(path: Path) -> bool:
    """Файл настроек, в который запись не добавить: JSON сломан или блок хуков другого вида."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return True
    hooks = data.get("hooks") or {} if isinstance(data, dict) else None
    return not isinstance(hooks, dict) or not all(isinstance(item, list) for item in hooks.values() if item)


def _own_handler(handler, script: str) -> bool:
    """Зовёт ли команда наш обработчик. Файл с похожим именем — чужой."""
    command = handler.get("command") if isinstance(handler, dict) else None
    return isinstance(command, str) and bool(
        re.search(rf"""(?:^|[\\/\s"']){re.escape(script)}(?=$|[\s"'])""", command))


def _is_ours(entry, script: str) -> bool:
    handlers = entry.get("hooks") if isinstance(entry, dict) else None
    return isinstance(handlers, list) and any(_own_handler(item, script) for item in handlers)


def _is_dead(entry, expected: dict) -> bool:
    """Запись без единой команды: среда её пропускает, держать незачем.

    Так выглядит наша же запись, из которой вынули команду руками. Опознать её
    своей уже нельзя — имени обработчика в ней нет, — но и добавлять свою рядом
    незачем: получится дубль, где один из двух мёртв. Занимаем мёртвую.
    """
    return (isinstance(entry, dict) and entry.get("matcher") == expected["matcher"]
            and not (entry.get("hooks") or []))


def hook_registered(project_root: Path, harness: str = "claude", specs=None) -> bool:
    """Сослался ли файл настроек среды на все её обработчики поставки.

    Сверяется вся запись, кроме команды: с прежним матчером она слушает не те
    события, с прежним таймаутом среда её урезает, и считать такую запись
    подключённой значит не доставить новую. Команду не сверяем — она зависит
    от платформы, и общий репозиторий спорил бы сам с собой.

    specs — сверить только эти записи, а не всю поставку.
    """
    data = _read_settings(project_root, harness)
    if data is None:
        return False
    hooks = data.get("hooks") or {}
    return all(any(_is_ours(entry, spec["script"])
                   and _without_command(entry)
                   == _without_command(_hook_entry(harness, spec))
                   for entry in (hooks.get(spec["event"]) or []))
               for spec in (HOOK_REGISTRATIONS[harness] if specs is None else specs))


def _without_command(entry: dict) -> dict:
    """Запись хука без команды — то, что не зависит от платформы."""
    handlers = entry.get("hooks")
    if not isinstance(handlers, list):
        return {**entry}
    return {**entry, "hooks": [{k: v for k, v in handler.items() if k != "command"}
                               if isinstance(handler, dict) else handler
                               for handler in handlers]}


def hooks_unregistered(project_root: Path, cfg: dict | None = None) -> list[str]:
    """Файлы сред, где записи о нашем обработчике ещё нет."""
    active = harnesses(project_root, cfg)
    return [name for harness, name in HOOK_REGISTRATION_FILE.items()
            if active[harness] and not hook_registered(project_root, harness)]


def register_hook(project_root: Path, cfg: dict | None = None) -> list[str]:
    """Добавить свою запись в файлы настроек сред. Возвращает изменённые файлы.

    Нужна Claude Code и Codex: opencode подхватывает плагин из папки сам.
    Файл в обоих случаях **чужой** — там могут быть хуки пользователя, — поэтому
    правится только своя запись, а остальное остаётся владельцу дословно.
    """
    project_root = Path(project_root)
    active = harnesses(project_root, cfg)
    return [name for harness, name in HOOK_REGISTRATION_FILE.items()
            if active[harness] and _register_one(project_root, harness)]


def _register_one(project_root: Path, harness: str) -> bool:
    """Записи о хуках в файле одной среды. True — файл изменился."""
    path = _settings_path(project_root, harness)
    data = _read_settings(project_root, harness)
    if data is None and path.is_file():
        return False  # чужой файл сломан — молча не трогаем
    content = with_hooks(data or {}, harness)
    if content is None:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def with_hooks(data: dict, harness: str, specs=None) -> str | None:
    """Содержимое файла настроек с нашими записями. None — менять нечего или блок хуков не разобрать.

    specs — дописать только эти записи, а не всю поставку.
    """
    hooks = data.get("hooks") or {}
    if not isinstance(hooks, dict) or not all(isinstance(item, list) for item in hooks.values() if item):
        return None
    hooks = dict(hooks)
    changed = False
    for spec in HOOK_REGISTRATIONS[harness] if specs is None else specs:
        event = spec["event"]
        entries = list(hooks.get(event) or [])
        entry = _hook_entry(harness, spec)

        # Своё — наша запись и мёртвые оболочки от неё: команду из записи
        # вынимают руками, и опознать её потом можно только по пустому списку.
        mine = [i for i, item in enumerate(entries)
                if _is_ours(item, spec["script"]) or _is_dead(item, entry)]
        if mine:
            keep = mine[0]
            if entries[keep] != entry or len(mine) != 1:
                merged = []
                for i, item in enumerate(entries):
                    if i == keep:
                        merged.append(entry)
                    if i not in mine:
                        merged.append(item)
                        continue
                    # Владелец мог дописать свою команду прямо в нашу запись.
                    foreign = [handler for handler in item.get("hooks") or []
                               if not _own_handler(handler, spec["script"])]
                    if foreign:
                        merged.append({**item, "hooks": foreign})
                entries = merged
                changed = True
        else:
            entries.append(entry)
            changed = True
        hooks[event] = entries

    return json.dumps({**data, "hooks": hooks}, ensure_ascii=False, indent=2) + "\n" if changed else None


def unregister_hook(project_root: Path, harness: str = "claude") -> bool:
    """Убрать свои записи, ничего чужого не задев. True — файл изменился."""
    data = _read_settings(project_root, harness)
    if data is None:
        return False
    hooks = dict(data.get("hooks") or {})
    changed = False
    for spec in HOOK_REGISTRATIONS[harness]:
        event = spec["event"]
        entries = list(hooks.get(event) or [])
        kept = [item for item in entries if not _is_ours(item, spec["script"])]
        if len(kept) == len(entries):
            continue
        changed = True
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if not changed:
        return False
    data["hooks"] = hooks
    _settings_path(project_root, harness).write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def _hook_dirs(project_root: Path, cfg: dict | None = None) -> list[tuple[str, Path]]:
    """(среда, папка обработчиков) для каждой выбранной среды.

    Раскладки у сред разные — у Claude Code и Codex скрипт, который зовут по
    записи в их файле настроек, у opencode плагин, подхватываемый из папки
    самой средой, — поэтому общей копией, как у скиллов, тут не обойтись.
    """
    active = harnesses(project_root, cfg)
    out = []
    if active["claude"]:
        out.append(("claude", project_root / ".claude" / "hooks"))
    if active["opencode"]:
        out.append(("opencode", project_root / ".opencode" / "plugin"))
    if active["codex"]:
        out.append(("codex", project_root / ".codex" / "hooks"))
    return out


def _hook_targets(project_root: Path, features: set[str] | None = None,
                  cfg: dict | None = None) -> list[tuple[str, Path, str]]:
    """(имя, путь развёрнутого файла, эталонный текст) для обработчиков хуков.

    Имя — с папкой среды: у одного обработчика может быть тёзка в соседней
    раскладке, а имена в отчёте валидатора должны различаться.
    """
    out: list[tuple[str, Path, str]] = []
    for harness, target_dir in _hook_dirs(project_root, cfg):
        for template in sorted(HOOK_TEMPLATES[harness].glob("*.*")):
            out.append((f"{harness}/{template.name}", target_dir / template.name,
                        template.read_text(encoding="utf-8")))
    return out


def _command_targets(project_root: Path, features: set[str] | None = None,
                     cfg: dict | None = None) -> list[tuple[str, Path, str]]:
    """(имя, путь развёрнутого файла, эталонный текст) для команд opencode.

    Обёртка едет только вместе со своим скиллом — то есть с возможностью,
    которой он принадлежит.
    """
    if features is None:
        features = project_features(project_root, cfg)
    skipped = _skipped_skills(features)
    return [
        (f.stem, _deployed_commands(project_root) / f.name, f.read_text(encoding="utf-8"))
        for f in sorted(COMMANDS_TEMPLATES.glob("*.md"))
        if f.stem not in skipped
    ]


# Состояние элемента, которого при текущем конфиге в проекте быть не должно:
# возможность выключена, а её скилл остался развёрнутым. Отдельное от состояний
# `baseline`: там сравнивают развёрнутое с эталоном, а здесь эталона нет вовсе
EXTRA = "extra"


def _extra_targets(project_root: Path,
                   cfg: dict | None = None) -> list[tuple[str, str, Path]]:
    """(часть, имя, путь) для развёрнутого, что при текущем конфиге не поставляется.

    Скилл выключенной возможности остаётся на диске: развёртывание его не
    трогает, а видеть его агент продолжает — и продолжает им пользоваться.
    Молча удалить нельзя (файл могли править), поэтому он показывается наравне
    с расхождениями, отдельным состоянием, и убирается кнопкой.
    Данные пользователя (`vault/` и всё в нём) лишними не бывают: это не наша
    поставка, и решение о них не наше.
    """
    skipped = _skipped_skills(project_features(project_root, cfg))
    active = harnesses(project_root, cfg)
    out: list[tuple[str, str, Path]] = []
    for name in sorted(skipped):
        for prefix, skills_dir in _skills_dirs(project_root, cfg):
            skill = skills_dir / name / "SKILL.md"
            if skill.is_file():
                out.append(("skills", f"{prefix}{name}", skill))
        command = _deployed_commands(project_root) / f"{name}.md"
        if active["opencode"] and command.is_file():
            out.append(("commands", name, command))
    # V2 читает и общую `.claude/skills`, и `.opencode/skills`, причём последняя
    # имеет более высокий приоритет. После перехода OpenCode-only → Claude+OpenCode
    # прежняя копия поэтому не «неактивна»: она молча переопределяет свежую общую.
    # Наши прежние копии показываем как лишние; чужие уникальные скиллы не трогаем.
    if active["claude"] and active["opencode"]:
        legacy = project_root / ".opencode" / "skills"
        for skill in sorted(legacy.glob("*/SKILL.md")):
            name = skill.parent.name
            if (SKILLS_TEMPLATES / name / "SKILL.md").is_file():
                out.append(("skills", f"opencode/{name}", skill))
    # Старая секция правил рядом с актуальной: агент читает обе и не знает,
    # какая главная. Чья она и что в ней — неизвестно, поэтому тоже только кнопкой
    for name, path, _start, _end, _heading in _foreign_rules_targets(project_root, cfg):
        out.append(("rules", name, path))
    return out


def removable_files(project_root: Path, cfg: dict | None = None) -> list[Path]:
    """Развёрнутые файлы, которые баннер предлагает убрать целиком."""
    return [path for part, _name, path in _extra_targets(project_root, cfg) if part != "rules"]


def _foreign_rules_targets(project_root: Path, cfg: dict | None = None
                           ) -> list[tuple[str, Path, int, int, str]]:
    """(имя, путь, начало, конец, заголовок) посторонних секций в файлах правил.

    Секция опознаётся только рядом с нашей: пока нашей нет, баннер и так
    предлагает её развернуть, и спорить с ним предупреждением незачем. Имя
    несёт номер строки заголовка — правка файла меняет имя, и кнопка,
    нажатая по устаревшему списку, откажет вместо удаления не того.
    """
    patterns = (_FOREIGN_RULES_RE,)
    if "vault" in project_features(project_root, cfg):
        patterns += (_FOREIGN_VAULT_RE,)
    out: list[tuple[str, Path, int, int, str]] = []
    for file_name in rules_deployed(project_root, cfg):
        path = project_root / file_name
        content = _read(path) or ""
        for start, end, heading, lineno in _foreign_rules(content, patterns):
            out.append((f"{file_name}#L{lineno}", path, start, end, heading))
    return out


def _extra_text(project_root: Path, part: str, name: str, path: Path,
                cfg: dict | None = None) -> str | None:
    """Содержимое лишнего элемента: файл целиком, у правил — сама секция."""
    if part != "rules":
        return _read(path)
    found = next((t for t in _foreign_rules_targets(project_root, cfg) if t[0] == name), None)
    return (_read(path) or "")[found[2]:found[3]] if found else None


def _extra_target(project_root: Path, part: str, name: str,
                  cfg: dict | None = None) -> Path | None:
    """Путь лишнего элемента или None, если такой в проекте не лишний."""
    return next((path for p, n, path in _extra_targets(project_root, cfg)
                 if p == part and n == name), None)


def remove_element(project_root: Path, part: str, name: str,
                   cfg: dict | None = None) -> dict:
    """Удалить лишний элемент поставки, сохранив прежнее содержимое в бэкап.

    Удаляется **только лишнее**: имя сверяется со списком лишних, а не с файлом
    на диске — иначе кнопка сносила бы рабочий скилл. Опустевшая папка скилла
    убирается вместе с ним: пустой каталог агент показывает как сломанный скилл.
    """
    path = _extra_target(project_root, part, name, cfg)
    if path is None:
        return {"ok": False, "error": f"Элемент не лишний: {part}/{name}"}

    if part == "rules":
        return _remove_foreign_rules(project_root, name, path, cfg)

    backup = baseline.backup(project_root, part, name, _read(path) or "", cfg)
    try:
        path.unlink()
        if part == "skills" and not any(path.parent.iterdir()):
            path.parent.rmdir()
    except OSError as exc:
        return {"ok": False, "error": f"Не удалось удалить {part}/{name}: {exc}"}
    return {"ok": True, "part": part, "name": name, "action": "remove",
            "conflicts": 0, "backup": backup}


def _remove_foreign_rules(project_root: Path, name: str, path: Path,
                          cfg: dict | None = None) -> dict:
    """Вырезать постороннюю секцию правил: файл остаётся, уходит только она."""
    found = next((t for t in _foreign_rules_targets(project_root, cfg) if t[0] == name), None)
    content = _read(path)
    if found is None or content is None:
        return {"ok": False, "error": f"Элемент не лишний: rules/{name}"}
    _name, _path, start, end, _heading = found
    backup = baseline.backup(project_root, "rules", name, content[start:end], cfg)
    before, after = content[:start].rstrip("\n"), content[end:].lstrip("\n")
    fresh = (before + "\n\n" + after) if before and after else (before or after)
    try:
        path.write_text(fresh.rstrip("\n") + "\n" if fresh else "", encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "error": f"Не удалось изменить {path.name}: {exc}"}
    return {"ok": True, "part": "rules", "name": name, "action": "remove",
            "conflicts": 0, "backup": backup}


# --- Knowledge Vault ---

def _vault_dir(project_root: Path) -> Path:
    return project_root / VAULT_DIR


def _vault_targets(project_root: Path) -> list[tuple[str, Path, str]]:
    """(имя, путь, эталон) для поставляемой части волта.

    Только правила ведения и шаблоны заметок: README и таксономию наполняет
    пользователь, а его заметки — вообще не наша поставка.
    """
    vault = _vault_dir(project_root)
    return [(rel, vault / rel, (VAULT_TEMPLATES / rel).read_text(encoding="utf-8"))
            for rel in VAULT_TEMPLATE_FILES]


def deploy_vault(project_root: Path, overwrite: bool = False,
                 names: list[str] | None = None, cfg: dict | None = None
                 ) -> tuple[list[str], list[str], list[str], list[str]]:
    """Развернуть структуру `vault/`: правила, шаблоны заметок, каркас таксономии.

    Файлы пользователя (README, таксономия, сами заметки) не трогаем: они
    создаются один раз, дальше это его содержимое. names — обновить только
    перечисленные элементы (кнопка рядом с diff).
    Возвращает (created, replaced, skipped, diverged).
    """
    vault = _vault_dir(project_root)
    created: list[str] = []
    replaced: list[str] = []
    skipped: list[str] = []
    diverged: list[str] = []
    wanted = set(names) if names is not None else None

    for rel, path, expected in _vault_targets(project_root):
        if wanted is not None and rel not in wanted:
            continue
        name = f"{VAULT_DIR}/{rel}"
        current = _read(path)
        if _same_content(current, expected):
            skipped.append(name)
            if baseline.read(project_root, "vault", rel, cfg) is None:
                _remember(project_root, "vault", rel, expected, cfg)
            continue
        if current is not None and not overwrite:
            diverged.append(name)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if current is not None:
            baseline.backup(project_root, "vault", rel, current, cfg)
        path.write_text(expected, encoding="utf-8")
        _remember(project_root, "vault", rel, expected, cfg)
        (created if current is None else replaced).append(name)

    # Точечное обновление — только названные файлы: остального пользователь
    # в этот момент не просил
    if wanted is not None:
        return created, replaced, skipped, diverged

    # Имя проекта и дата подставляются один раз при создании: дальше это текст
    # пользователя, и переписывать его нам нечем
    for rel in VAULT_DATA_FILES:
        path = vault / rel
        name = f"{VAULT_DIR}/{rel}"
        text = (VAULT_TEMPLATES / rel).read_text(encoding="utf-8").format(
            project=project_root.name, date=date.today().isoformat())
        if _write_if_absent(path, text):
            created.append(name)
        else:
            skipped.append(name)

    # Волт — локальная память разработчика, а не часть чужого репозитория
    if _write_if_absent(vault / ".gitignore", VAULT_GITIGNORE):
        created.append(f"{VAULT_DIR}/.gitignore")
    else:
        skipped.append(f"{VAULT_DIR}/.gitignore")
    return created, replaced, skipped, diverged


def render_sections(pipeline) -> str:
    """Разделы доски по пайплайну проекта: `## <раздел>` в порядке жизненного цикла.

    Раздел создания задач получает подразделы-рубрики — по ним create_task.py
    раскладывает новые задачи; остальные разделы стартуют пустыми.
    """
    create = pipeline.action("create")
    blocks: list[str] = []
    for status in pipeline.statuses():
        blocks.append(f"## {status['section']}\n")
        if status["key"] == create:
            for title in BACKLOG_SUBSECTIONS:
                blocks.append(f"### {title}\n\n_(нет)_\n")
        else:
            blocks.append("_(нет)_\n")
    return "\n".join(blocks)


def agentic_paths(project_root: Path) -> list[Path]:
    """Развёрнутые папки агентского окружения (для наблюдения за изменениями).

    Точечно скиллы, команды и плагины, а не корень и не `.claude` целиком: рядом
    лежат часто меняющиеся настройки самих агентов — это был бы шум.
    Обе возможные папки скиллов: наблюдаем за тем, что реально лежит на диске,
    независимо от текущего выбора сред.
    Волт — только служебная часть (`vault/SYS`): она сверяется с поставкой и
    рождает баннеры, а заметки в доменных папках — данные пользователя.
    """
    candidates = (project_root / ".claude" / "skills",
                  project_root / ".opencode" / "skills",
                  project_root / ".codex" / "skills",
                  _deployed_commands(project_root),
                  project_root / ".opencode" / "plugin",
                  *(project_root / VAULT_DIR / name for name in VAULT_SYSTEM_DIRS))
    return [p for p in candidates if p.is_dir()]


def project_features(project_root: Path, cfg: dict | None = None) -> set[str]:
    """Возможности проекта, от которых зависит состав текстов поставки.

    Приоритет у выбора пользователя из конфига проекта: галка должна что-то
    менять, а перезаписывать файлы молча мы больше не имеем права — со
    сменой эталона расхождение просто становится видно в баннере.
    Ключа нет (проект развёрнут до его появления) — определяем по самим
    файлам: у выключенной возможности блоки вырезаны вместе с маркерами.

    Вычисляемая возможность по файлам не опознаётся: её ответ знает маршрут
    проекта, он же и единственный. Опознание по маркерам говорило бы о том,
    что развёрнуто **сейчас**, — то есть отвечало бы на вопрос «устарело ли
    окружение» самим устаревшим окружением.
    """
    values = cfg if isinstance(cfg, dict) else {}
    out: set[str] = set()
    for spec in OPTIONAL_BLOCKS:
        derive = spec.get("derive")
        if derive:
            enabled = derive(values)
        else:
            enabled = (bool(values[spec["key"]]) if spec["key"] in values
                       else _marker_deployed(project_root, spec["marker"], cfg))
        if enabled:
            out.add(spec["key"])
    return out


def _marker_deployed(project_root: Path, marker: str, cfg: dict | None) -> bool:
    """Остались ли маркеры возможности в развёрнутых скиллах проекта."""
    start = _block_markers(marker)[0]
    return any(start in (_read(skill) or "")
               for _prefix, skills_dir in _skills_dirs(project_root, cfg)
               for skill in skills_dir.glob("*/SKILL.md"))


def uses_vault(project_root: Path, cfg: dict | None = None) -> bool:
    """Нужны ли в скиллах блоки волта знаний — частный случай project_features.

    Волт отличается от прочих опциональных блоков тем, что он ещё и часть
    поставки (папка `vault/`), поэтому спрашивают о нём отдельно и по имени.
    """
    return "vault" in project_features(project_root, cfg)


RULES_FILES = ("AGENTS.md", "CLAUDE.md")


def rules_files(project_root: Path, cfg: dict | None = None) -> list[str]:
    """Файлы правил, нужные проекту: по одному на выбранную среду.

    Раньше состав угадывался по тому, какие файлы уже лежат в корне, — из-за
    чего проект без единого агентского файла получал оба. Теперь его задаёт
    выбор сред: каждая среда читает свой файл.
    """
    active = harnesses(project_root, cfg)
    # dict.fromkeys, а не set: `AGENTS.md` нужен и opencode, и Codex — без
    # схлопывания дублей файл разворачивался бы дважды и дважды же попадал
    # в отчёт валидатора
    return list(dict.fromkeys(HARNESS_RULES_FILE[h] for h in HARNESSES if active[h]))


def rules_deployed(project_root: Path, cfg: dict | None = None) -> list[str]:
    """Агентские файлы, в которых секция правил уже развёрнута."""
    out: list[str] = []
    for name in rules_files(project_root, cfg):
        target = project_root / name
        if target.is_file() and _rules_bounds(target.read_text(encoding="utf-8-sig")):
            out.append(name)
    return out


def rules_missing(project_root: Path, cfg: dict | None = None) -> list[str]:
    """Агентские файлы, которым не хватает секции правил.

    Файл без секции — полурабочее состояние: агент, который читает именно его,
    не знает процесса. Файла нет совсем — заведём при развёртывании.
    """
    deployed = rules_deployed(project_root, cfg)
    return [n for n in rules_files(project_root, cfg) if n not in deployed]


def _rules_targets(project_root: Path, cfg: dict) -> list[tuple[str, Path, str]]:
    """(имя файла, путь, эталонный текст секции) для развёрнутых правил.

    Эталон считается под пайплайн проекта и с номером заголовка, который
    секция занимает в этом файле, — иначе перенумерация выглядела бы
    расхождением.
    """
    out: list[tuple[str, Path, str]] = []
    for name in rules_deployed(project_root, cfg):
        target = project_root / name
        content = target.read_text(encoding="utf-8-sig")
        bounds = _rules_bounds(content)
        if bounds:
            out.append((name, target, _renumber_rules(render_rules(cfg, name), content[:bounds[0]])))
    return out


def _current_text(part: str, path: Path) -> str | None:
    """Текущее содержимое развёрнутой части (для правил — только их секция)."""
    if part != "rules":
        return _read(path)
    content = _read(path)
    if content is None:
        return None
    span = _rules_span(content)
    return content[span[2]:span[3]] if span else None


# Части поставки из одного файла в tasks/: сравниваются и разрешаются так же,
# как многофайловые, поэтому в окно расхождений попадают наравне с ними.
# Имя элемента переименуемо настройкой, имя шаблона — нет
SINGLE_FILE_PARTS = ("create_script", "status_script", "notify_script", "template")


def _single_targets(project_root: Path, part: str,
                    cfg: dict | None = None) -> list[tuple[str, Path, str]]:
    """(имя, путь, эталон) для одиночного файла поставки в tasks/."""
    cfg = cfg or {}
    if part == "template":
        name = template_name = TASK_TEMPLATE_FILE
    else:
        template_name = next(t for p, _k, t in TOOL_SCRIPTS if p == part)
        name = tool_script_name(part, cfg)
    tasks_dir = project_root / cfg.get("tasks_dir", "tasks")
    return [(name, tasks_dir / name,
             (TASKS_TEMPLATES / template_name).read_text(encoding="utf-8"))]


def part_targets(project_root: Path, part: str,
                 cfg: dict | None = None) -> list[tuple[str, Path, str]]:
    """(имя, путь, эталон) для элементов части — единая точка для всех частей.

    cfg обязателен везде, где эталон зависит от настроек проекта: без него
    режим волта определяется по файлам на диске, а список расхождений считан
    по конфигу — окно и баннер начинают спорить друг с другом.
    """
    if part == "skills":
        return _skill_targets(project_root, cfg=cfg)
    if part == "commands":
        return _command_targets(project_root, cfg=cfg)
    if part == "hooks":
        return _hook_targets(project_root, cfg=cfg)
    if part == "vault":
        return _vault_targets(project_root)
    if part == "rules":
        return _rules_targets(project_root, cfg or {})
    if part in SINGLE_FILE_PARTS:
        return _single_targets(project_root, part, cfg)
    return []


def _deployed_parts(project_root: Path,
                    cfg: dict | None = None) -> list[tuple[str, list[tuple[str, Path, str]]]]:
    """Развёрнутые части окружения с их эталонами.

    Часть, которую в проекте ещё не разворачивали, здесь не проверяется — про
    её отсутствие целиком сообщает environment_issues; это окно показывает
    расхождения внутри уже развёрнутого.
    """
    active = harnesses(project_root, cfg)
    parts: list[tuple[str, list[tuple[str, Path, str]]]] = []
    if any(any(d.glob("*/SKILL.md")) for _p, d in _skills_dirs(project_root, cfg)):
        parts.append(("skills", _skill_targets(project_root, cfg=cfg)))
    if active["opencode"] and any(_deployed_commands(project_root).glob("*.md")):
        parts.append(("commands", _command_targets(project_root, cfg=cfg)))
    hooks = _hook_targets(project_root, cfg=cfg)
    if any(path.is_file() for _name, path, _text in hooks):
        parts.append(("hooks", hooks))
    if uses_vault(project_root, cfg) and _vault_dir(project_root).is_dir():
        parts.append(("vault", _vault_targets(project_root)))
    rules = _rules_targets(project_root, cfg or {})
    if rules:
        parts.append(("rules", rules))
    for part in SINGLE_FILE_PARTS:
        targets = _single_targets(project_root, part, cfg)
        if targets[0][1].is_file():
            parts.append((part, targets))
    return parts


def _template_source(part: str, name: str, features: set[str]):
    """(файл шаблона, приведение его текста к развёрнутому виду) или None.

    Нужно, чтобы искать предка в истории шаблонов: сравнивать историческую
    версию надо с тем, что в этот проект действительно положили бы, — у
    скиллов это текст с вырезанными блоками выключенных возможностей.

    Правила исключены намеренно: их секция не копируется, а собирается кодом
    под пайплайн проекта, и старый текст шаблона без старого кода к
    развёрнутому виду не привести.
    """
    if part == "skills":
        return SKILLS_TEMPLATES / name / "SKILL.md", lambda t: strip_optional_blocks(t, features)
    if part == "commands":
        return COMMANDS_TEMPLATES / f"{name}.md", None
    if part == "hooks":
        harness, _slash, file_name = name.partition("/")
        return HOOK_TEMPLATES[harness] / file_name, None
    if part == "vault":
        return VAULT_TEMPLATES / name, None
    if part in SINGLE_FILE_PARTS:
        template_name = (TASK_TEMPLATE_FILE if part == "template"
                         else next(t for p, _k, t in TOOL_SCRIPTS if p == part))
        return TASKS_TEMPLATES / template_name, None
    return None


def resolved_base(project_root: Path, part: str, name: str, current: str | None,
                  cfg: dict | None = None) -> dict:
    """Основа сравнения и слияния: {text, origin, exact, version, ratio}.

    origin: "store" — слепок, записанный при развёртывании: это факт, из чего
            элемент развернули;
            "history" — ближайшая по содержанию версия шаблона из истории
            инструмента. Это подбор: проект мог быть развёрнут до появления
            слепка, а мог и вовсе не разворачиваться из шаблона — тексты
            бывают старше самого инструмента;
            None — основы нет, слить не с чем.
    """
    stored = baseline.read(project_root, part, name, cfg)
    if stored is not None:
        return {"text": stored, "origin": "store", "exact": True,
                "version": None, "ratio": None, "usable": True}
    source = (None if current is None
              else _template_source(part, name, project_features(project_root, cfg)))
    guess = (template_history.guess_base(source[0], current, source[1])
             if source and source[0].is_file() else None)
    if guess is None:
        return {"text": None, "origin": None, "exact": False,
                "version": None, "ratio": None, "usable": False}
    # Негодная основа всё равно возвращается с процентом: отказ от слияния
    # нужно объяснить, а не изобразить отсутствием кнопки
    return {"text": guess["text"] if guess["usable"] else None, "origin": "history",
            "exact": guess["exact"], "version": guess["version"],
            "ratio": guess["ratio"], "usable": guess["usable"]}


def element_state(project_root: Path, part: str, name: str, path: Path, expected: str,
                  cfg: dict | None = None) -> str:
    """Состояние элемента поставки с учётом предка (baseline.state).

    Восстановленный из истории предок участвует в состоянии **только при
    точном совпадении**: тогда это не догадка, а доказательство, что файл
    после развёртывания не правили. Приблизительная догадка годится как
    основа слияния, но переименовывать ею состояние нельзя — молчаливо
    спрятанный баннер хуже честного «происхождение неизвестно».
    """
    current = _current_text(part, path)
    base = resolved_base(project_root, part, name, current, cfg)
    return baseline.state(current, expected, base["text"] if base["exact"] else None)


def agentic_stale_details(project_root: Path, cfg: dict | None = None) -> list[dict]:
    """Расхождения, о которых стоит сказать: [{part, name, state, path, mergeable}].

    Кастомизированный элемент сюда не попадает: если шаблон с момента
    развёртывания не двигался, файл актуален — правки в нём внёс сам
    пользователь, и напоминать ему об этом нечем. Прежний критерий («файл
    равен шаблону») означал вечный баннер на каждую свою правку.
    """
    items: list[dict] = []
    for part, targets in _deployed_parts(project_root, cfg):
        for name, path, expected in targets:
            state = element_state(project_root, part, name, path, expected, cfg)
            if state in (baseline.SAME, baseline.CUSTOMIZED):
                continue
            base = resolved_base(project_root, part, name,
                                 _current_text(part, path), cfg)
            items.append({
                "part": part,
                "name": name,
                "state": state,
                # Сливать можно только имея общую основу: без неё
                # трёхстороннего merge не существует. Подобранная по истории
                # шаблонов версия для этого годится — состояние она не меняет,
                # но выбор «слить» возвращает
                "mergeable": base["text"] is not None and state in (
                    baseline.CONFLICT, baseline.UNKNOWN),
                "base_origin": base["origin"],
                "base_version": base["version"],
                "base_exact": base["exact"],
                "base_ratio": base["ratio"],
                "base_usable": base["usable"],
                "path": str(path.relative_to(project_root)).replace("\\", "/"),
            })
    # Лишнее — не расхождение с эталоном, а его отсутствие: элемент есть,
    # а поставки под него нет. В том же списке, потому что разбирают их в
    # одном окне и одним движением
    headings = {name: heading
                for name, _path, _start, _end, heading in _foreign_rules_targets(project_root, cfg)}
    for part, name, path in _extra_targets(project_root, cfg):
        item = {
            "part": part, "name": name, "state": EXTRA, "mergeable": False,
            "base_origin": None, "base_version": None, "base_exact": False,
            "base_ratio": None, "base_usable": False,
            "path": str(path.relative_to(project_root)).replace("\\", "/"),
        }
        # Имя посторонней секции — служебный ключ; человеку нужен её заголовок
        if part == "rules":
            item["label"] = f"{path.name} · {headings.get(name, name)}"
        items.append(item)
    return items


def _unified(before: str, after: str, from_label: str, to_label: str) -> str:
    return "\n".join(difflib.unified_diff(
        before.splitlines(), after.splitlines(),
        fromfile=from_label, tofile=to_label, lineterm=""))


def agentic_diff(project_root: Path, part: str, name: str, cfg: dict | None = None) -> dict:
    """Что развёрнутое и эталон говорят друг о друге — тремя диффами.

    - `diff` — «развёрнутое → эталон»: «+» читается как «появится после
      обновления». Это то, что видно всегда, в том числе без слепка.
    - `template_diff` — «слепок → эталон»: что нового в шаблоне.
    - `local_diff` — «слепок → развёрнутое»: что своего в проекте.

    Последние два — суть расхождения по отдельности: сводный diff смешивает
    их в одну кучу, и по нему нельзя решить, что именно потеряешь. Без слепка
    они пусты: разделить нечем.
    """
    target = next((t for t in part_targets(project_root, part, cfg) if t[0] == name), None)
    # У лишнего элемента эталона нет — поставка его не знает. Сравниваем
    # с пустотой: diff показывает ровно то, что исчезнет при удалении
    extra = _extra_target(project_root, part, name, cfg) if target is None else None
    if target is None:
        if extra is None:
            return {"ok": False, "error": f"Неизвестный элемент: {part}/{name}"}
        target = (name, extra, "")

    _name, path, expected = target
    current = (_extra_text(project_root, part, name, path, cfg) if extra is not None
               else _current_text(part, path))
    resolved = resolved_base(project_root, part, name, current, cfg)
    base = resolved["text"]
    base_label = "было развёрнуто" if resolved["origin"] == "store" else "основа сравнения"
    state = (EXTRA if extra is not None
             else element_state(project_root, part, name, path, expected, cfg))

    diff = _unified(current or "", expected, f"{name} — в проекте", f"{name} — шаблон")
    body = [ln for ln in diff.splitlines() if not ln.startswith(("---", "+++"))]

    return {
        "ok": True, "part": part, "name": name, "state": state,
        "diff": diff,
        "added": sum(1 for ln in body if ln.startswith("+")),
        "removed": sum(1 for ln in body if ln.startswith("-")),
        # Подпись основы зависит от того, факт это или подбор: называть
        # угаданную версию «было развёрнуто» значит утверждать то, чего мы
        # не знаем — файл мог никогда из шаблона не разворачиваться
        "template_diff": ("" if base is None else
                          _unified(base, expected, f"{name} — {base_label}",
                                   f"{name} — шаблон")),
        "local_diff": ("" if base is None else
                       _unified(base, current or "", f"{name} — {base_label}",
                                f"{name} — в проекте")),
        "base_origin": resolved["origin"],
        "base_version": resolved["version"],
        "base_exact": resolved["exact"],
        "base_ratio": resolved["ratio"],
        "base_usable": resolved["usable"],
        "mergeable": base is not None and state in (baseline.CONFLICT, baseline.UNKNOWN),
    }


def _write_element(part: str, path: Path, text: str) -> None:
    """Записать элемент: правила — секцией внутри чужого файла, остальное целиком."""
    if part != "rules":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return
    content = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
    path.write_text(_put_rules(content, text), encoding="utf-8")


def resolve_element(project_root: Path, part: str, name: str, action: str,
                    cfg: dict | None = None) -> dict:
    """Разрешить расхождение элемента одним из трёх исходов.

    - `merge` — слить свои правки с новым шаблоном (`git merge-file`).
      Конфликтующие куски остаются в файле маркерами: выбрать за человека
      нельзя, но и прятать выбор от него незачем.
    - `template` — взять шаблон, прежнее содержимое уходит в бэкап.
    - `keep` — оставить свою версию: файл не трогаем, слепок приравниваем
      шаблону. Элемент перестаёт светиться в баннере до следующей правки
      шаблона — это согласие с текущим, а не вечное молчание.

    Любой исход заканчивается одинаково: слепок = шаблон. Именно он, а не сам
    файл, отвечает на вопрос «отстали ли мы от поставки».
    """
    target = next((t for t in part_targets(project_root, part, cfg) if t[0] == name), None)
    if target is None:
        return {"ok": False, "error": f"Неизвестный элемент: {part}/{name}"}

    _name, path, expected = target
    current = _current_text(part, path)
    conflicts = 0

    if action == "keep":
        if current is None:
            return {"ok": False, "error": f"Файла нет — оставлять нечего: {part}/{name}"}
        _remember(project_root, part, name, expected, cfg)
        return {"ok": True, "part": part, "name": name, "action": action,
                "conflicts": 0, "backup": None,
                "state": element_state(project_root, part, name, path, expected, cfg)}

    if action == "merge":
        resolved = resolved_base(project_root, part, name, current, cfg)
        base = resolved["text"]
        if base is None or current is None:
            # Причину называем числом: «сливать не с чем» без объяснения
            # выглядит произволом — у соседнего элемента кнопка ведь есть
            near = (f" Ближайшая версия шаблона совпадает на "
                    f"{round((resolved['ratio'] or 0) * 100)}%."
                    if resolved["ratio"] is not None else "")
            return {"ok": False,
                    "error": "Нет основы для слияния: сливать не с чем — возьмите "
                             f"шаблон или оставьте свою версию.{near}"}
        merged = baseline.merge(base, current, expected)
        if merged is None:
            return {"ok": False, "error": "Слияние не выполнено: не найден git"}
        text, conflicts = merged
    elif action == "template":
        text = expected
    else:
        return {"ok": False, "error": f"Неизвестное действие: {action}"}

    backup_path = (baseline.backup(project_root, part, name, current, cfg)
                   if current is not None else None)
    _write_element(part, path, text)
    _remember(project_root, part, name, expected, cfg)
    return {"ok": True, "part": part, "name": name, "action": action,
            "conflicts": conflicts, "backup": backup_path,
            "state": element_state(project_root, part, name, path, expected, cfg)}


def refresh_agentic(project_root: Path, part: str, features: set[str] | None = None,
                    names: list[str] | None = None, cfg: dict | None = None,
                    overwrite: bool = True) -> tuple[list[str], list[str], list[str], list[str]]:
    """Развернуть/обновить скиллы, команды или секцию правил до эталона.

    features=None — сохранить набор возможностей, уже сложившийся в проекте
    (точечное обновление из UI). names — обновить только перечисленные элементы.
    overwrite=False — недостающее создать, а расходящееся не трогать: в
    правленном скилле могут быть инструкции пользователя, и одна кнопка не
    должна их стирать. Такие файлы возвращаются в diverged.
    Возвращает (created, replaced, skipped, diverged) — относительные пути.
    """
    if part == "rules":
        # Правила живут секцией внутри пользовательского файла: недостающую
        # дописываем, устаревшую пересобираем только по явной команде.
        # Состав файлов задаёт выбор сред (CLAUDE.md / AGENTS.md)
        wanted = list(names) if names else sorted(
            set(rules_deployed(project_root, cfg)) | set(rules_missing(project_root, cfg)))
        appended, _present = _append_rules(project_root, wanted, cfg or {})
        if not overwrite:
            stale = [name for name, _path, expected in _rules_targets(project_root, cfg or {})
                     if name in wanted and name not in appended
                     and not _same_content(_current_text("rules", project_root / name), expected)]
            return appended, [], [], stale
        updated = sync_rules(project_root, cfg or {}, wanted)
        return appended, [n for n in updated if n not in appended], [], []

    if part == "vault":
        created, replaced, skipped, diverged = deploy_vault(
            project_root, overwrite=overwrite, names=names, cfg=cfg)
        return created, replaced, skipped, diverged

    targets = (_skill_targets(project_root, features, cfg) if part == "skills"
               else _hook_targets(project_root, features, cfg) if part == "hooks"
               else _command_targets(project_root, features, cfg))
    if names is not None:
        wanted = set(names)
        targets = [t for t in targets if t[0] in wanted]

    created: list[str] = []
    replaced: list[str] = []
    skipped: list[str] = []
    diverged: list[str] = []
    for name, path, expected in targets:
        # Путь скиллов зависит от выбранных сред, поэтому берём его из цели,
        # а не из константы
        rel = str(path.relative_to(project_root)).replace("\\", "/")
        current = _read(path)
        if _same_content(current, expected):
            skipped.append(rel)  # различия только в переводах строк — не трогаем
            # Файл и так шаблонный: заводим слепок, если его не было. Так
            # проект, развёрнутый до появления слепков, лечится сам, а не
            # остаётся с элементами неизвестного происхождения навсегда
            if baseline.read(project_root, part, name, cfg) is None:
                _remember(project_root, part, name, expected, cfg)
            continue
        if current is not None and not overwrite:
            diverged.append(rel)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if current is not None:
            baseline.backup(project_root, part, name, current, cfg)
        path.write_text(expected, encoding="utf-8")
        _remember(project_root, part, name, expected, cfg)
        (created if current is None else replaced).append(rel)
    return created, replaced, skipped, diverged


# --- Полнота поставки: единый реестр частей окружения ---

# Из чего состоит поставка. Одна таблица отвечает и за развёртывание, и за
# проверку: часть не может «поставляться, но молча не проверяться». Раньше
# проверялось только уже развёрнутое, и отсутствие целой части принималось за
# выбор пользователя — отсюда молчание про несуществующие скиллы и обёртки.
#   part     — ключ точечного развёртывания (scaffold parts) и кнопки в UI
#   harness  — от какой среды зависит: None — часть проекта, общая для всех;
#              "any" — нужна, если выбрана хоть одна среда
#   missing / outdated — коды деградаций валидатора (None — устаревания нет)
ENV_PARTS = (
    {"part": "create_script", "harness": None,
     "missing": "no_create_script", "outdated": "outdated_script"},
    {"part": "status_script", "harness": None,
     "missing": "no_status_script", "outdated": "outdated_status_script"},
    # Уведомление человека: единственный способ агента сказать «ход за вами»,
    # когда человек отошёл от терминала, но держит доску открытой
    {"part": "notify_script", "harness": None,
     "missing": "no_notify_script", "outdated": "outdated_notify_script"},
    {"part": "template", "harness": None,
     "missing": "no_template", "outdated": "outdated_template"},
    {"part": "epics", "harness": None, "missing": "no_epics", "outdated": None},
    {"part": "logs", "harness": None, "missing": "no_logs", "outdated": None},
    {"part": "skills", "harness": "any",
     "missing": "no_skills", "outdated": "outdated_skills",
     "extra": "extra_skills"},
    {"part": "commands", "harness": "opencode",
     "missing": "no_commands", "outdated": "outdated_commands",
     "extra": "extra_commands"},
    {"part": "rules", "harness": "any",
     "missing": "no_rules", "outdated": "outdated_rules",
     "extra": "extra_rules"},
    # Обработчики хуков: они ловят то, чего скрипт не видит вовсе — коммит и
    # push при задаче в работе. Часть общая для сред, но раскладка у каждой своя
    {"part": "hooks", "harness": "any",
     "missing": "no_hooks", "outdated": "outdated_hooks"},
    # Ссылка на обработчик в файле настроек среды. Нужна Claude Code и Codex:
    # opencode подхватывает плагин из папки сам. Устаревания нет — запись либо
    # наша и актуальная, либо её нет: сверять чужой файл с эталоном нельзя
    {"part": "hook_registration", "harness": ("claude", "codex"),
     "missing": "no_hook_registration", "outdated": None},
    # Волт проверяется только у тех, кто его выбрал: отказ от внешней памяти —
    # решение пользователя, а не пробел поставки
    {"part": "vault", "harness": None, "vault_only": True,
     "missing": "no_vault", "outdated": "outdated_vault"},
)


# Состояния, о которых баннер молчит: файл либо шаблонный, либо правленный
# пользователем при неизменившемся шаблоне — в обоих случаях он актуален
_QUIET_STATES = (baseline.SAME, baseline.CUSTOMIZED)


def _script_state(tasks_dir: Path, cfg: dict, part: str) -> tuple[list[str], list[str]]:
    """(нет, устарел) для одиночного файла поставки в tasks/."""
    project_root = tasks_dir.parent
    targets = _single_targets(project_root, part, cfg)
    name, path, expected = targets[0]
    if not path.is_file():
        return [name], []
    state = element_state(project_root, part, name, path, expected, cfg)
    return [], ([] if state in _QUIET_STATES else [name])


# Маркер контракта в скрипте: `SCRIPT_CAPABILITIES = {"stall", ...}`. Читаем
# файл, а не импортируем: копия пользователя могла быть отредактирована до
# неработоспособности, и падать на этом валидатор не должен
_CAPABILITIES_RE = re.compile(r"SCRIPT_CAPABILITIES\s*=\s*\{([^}]*)\}")
_CAPABILITY_RE = re.compile(r"[\"']([\w-]+)[\"']")


def script_capabilities(tasks_dir: Path, cfg: dict) -> set[str]:
    """Что умеет развёрнутая копия set_status.py — по маркеру контракта.

    Пустое множество — копии нет или она старше маркера: возможностей, о
    которых спрашивают, у неё нет ни одной. Спрашивать нужно там, где конфиг
    объявляет то, что исполняет скрипт: он обновляется кнопкой, отдельно от
    самого инструмента, и настройка легко оказывается впереди копии.
    """
    text = _read(tasks_dir / cfg.get("status_script", "set_status.py"))
    if text is None:
        return set()
    m = _CAPABILITIES_RE.search(text)
    return set(_CAPABILITY_RE.findall(m.group(1))) if m else set()


def _targets_state(project_root: Path, part: str, targets: list[tuple[str, Path, str]],
                   cfg: dict | None = None) -> tuple[list[str], list[str], list[str]]:
    """(нет части целиком, недостающие элементы, разошедшиеся) для многофайловой части.

    Ни одного файла на диске — часть не разворачивали; хотя бы один есть —
    остальные разбираем поэлементно. Отсутствующий файл и отставший от шаблона
    — разные вещи: называть несуществующий скилл «устаревшим» значит врать
    в баннере (пользователь ищет, что же там устарело, а файла просто нет).
    Кастомизированный элемент не устарел: шаблон с развёртывания не двигался.
    """
    states = [(name, element_state(project_root, part, name, path, expected, cfg))
              for name, path, expected in targets]
    if targets and all(state == baseline.MISSING for _n, state in states):
        return [name for name, _state in states], [], []
    absent = [name for name, state in states if state == baseline.MISSING]
    modified = [name for name, state in states
                if state not in _QUIET_STATES and state != baseline.MISSING]
    return [], absent, modified


def other_mode(cfg: dict) -> dict:
    """Те же настройки с противоположным значением автономного режима."""
    return {**cfg, "autonomy_enabled": cfg.get("autonomy_enabled") is not True}


def differ_by_mode(project_root: Path, path: Path, current: str | None, other: str | None, cfg: dict) -> bool:
    """Отличаются ли два текста файла поставки path только частью про автономный режим.

    Обе стороны сверяются с шаблоном, собранным для одного из двух режимов:
    любая другая правка с ними не совпадёт.
    """
    variants = (cfg, other_mode(cfg))
    texts = [current, other]
    if None in texts:
        return False
    if path.parent == project_root:
        around, sections = [], []
        for text in texts:
            span = _rules_span(text)
            if span is None:
                return False
            around.append((text[:span[0]], text[span[1]:]))
            sections.append(text[span[2]:span[3]].strip("\n"))
        expected = {_renumber_rules(render_rules(variant, path.name), around[0][0]).strip("\n")
                    for variant in variants}
        return around[0] == around[1] and all(
            any(_same_content(section, text) for text in expected) for section in sections)
    expected = {text for variant in variants for part in ("skills", "commands", "hooks")
                for _name, target, text in part_targets(project_root, part, variant) if target == path}
    return all(any(_same_content(text, item) for item in expected) for text in texts)


def environment_issues(tasks_dir: Path, cfg: dict) -> list[dict]:
    """Пробелы поставки: [{part, code, state, names}] — запись на вид проблемы.

    state: "missing" — части нет вовсе; "outdated" — часть развёрнута, но
    отдельные элементы разошлись с шаблоном или отсутствуют.
    Пустой список — окружение полно и актуально.
    Части невыбранной среды не проверяются: отказ от opencode — это решение
    пользователя, а не пробел поставки.
    """
    project_root = tasks_dir.parent
    active = harnesses(project_root, cfg)
    decided = harness_choice(cfg) is not None

    vault_on = uses_vault(project_root, cfg)

    issues: list[dict] = []
    for spec in ENV_PARTS:
        part, harness = spec["part"], spec["harness"]
        if spec.get("vault_only") and not vault_on:
            continue
        # Пока среды не выбраны, их части не проверяем: спросим в диалоге, а не
        # будем угадывать по диску и ругаться на то, чего пользователь не хотел
        if harness is not None and not decided:
            continue
        if harness == "any" and not any(active.values()):
            continue
        # Кортеж — часть нужна нескольким средам, но не всем: хватает одной
        if isinstance(harness, tuple) and not any(active[h] for h in harness):
            continue
        if harness in HARNESSES and not active[harness]:
            continue

        # partial — часть развёрнута, но отдельных элементов не хватает
        # (появился новый скилл, включили волт): чинится тем же «Развернуть»
        partial: list[str] = []
        if part in SINGLE_FILE_PARTS:
            missing, outdated = _script_state(tasks_dir, cfg, part)
        elif part == "epics":
            missing = [] if (tasks_dir / EPICS_FILE).is_file() else [EPICS_FILE]
            outdated = []  # реестр эпиков — данные пользователя, эталона нет
        elif part == "logs":
            name = cfg.get("logs_dir", "logs")
            missing = [] if (tasks_dir / name).is_dir() else [f"{name}/"]
            outdated = []
        elif part == "hook_registration":
            missing = hooks_unregistered(project_root, cfg)
            outdated = []
        elif part in ("skills", "commands", "hooks", "vault"):
            targets = part_targets(project_root, part, cfg)
            missing, partial, outdated = _targets_state(project_root, part, targets, cfg)
            if part == "skills":
                # Переезд говорит своей строкой; оставшееся — уже не «часть не
                # развёрнута», а нехватка отдельных скиллов
                for move in _skill_moves(project_root, targets, missing + partial, cfg):
                    issues.append({"part": part, "code": spec["missing"],
                                   "state": "moved", **move})
                    moved = set(move["names"])
                    partial = [n for n in missing + partial if n not in moved]
                    missing = []
        else:  # rules
            missing = rules_missing(project_root, cfg)
            _m, _absent, outdated = _targets_state(
                project_root, part, _rules_targets(project_root, cfg), cfg)

        extra = [n for p, n, _path in _extra_targets(project_root, cfg) if p == part]
        if part == "rules":
            # Баннер называет файлы, а не служебные ключи секций
            extra = list(dict.fromkeys(n.split("#", 1)[0] for n in extra))

        for state, names in (("missing", missing), ("partial", partial),
                             ("outdated", outdated), ("extra", extra)):
            # Недостающие элементы разворачиваются той же кнопкой, что и
            # отсутствующая часть, поэтому код у них общий — различается текст
            code = spec["missing"] if state == "partial" else spec.get(state)
            if names and code:
                issues.append({"part": part, "code": code, "state": state, "names": names})
    return issues
