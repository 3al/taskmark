"""Слежение за папками tasks/ проектов реестра и рассылка SSE-событий."""

from __future__ import annotations

import queue
import sys
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from backend import console
from backend.fs_browse import readable
from backend.scaffold import RULES_FILES, agentic_paths

if sys.platform == "win32":
    from watchdog.observers import winapi

    # До watchdog 7 эмиттер повторно закрывает дескриптор при остановке,
    # даже если Windows уже выдала этот номер другому объекту. Для Python
    # 3.10 и окружений со старым watchdog используем опрос каталогов.
    if not hasattr(winapi, "DirectoryChangeReader"):
        from watchdog.observers.polling import PollingObserver as Observer


class TasksWatcher:
    """Watchdog-наблюдатель с дебаунсом и подписчиками (SSE)."""

    def __init__(self, debounce_sec: float = 0.3, monitor_sec: float = 2.0) -> None:
        self._observer: Observer | None = None
        self._subscribers: list[queue.Queue] = []
        self._lock = threading.Lock()
        self._debounce = debounce_sec
        self._last_event = 0.0
        self._trailing: threading.Timer | None = None
        self._trailing_lock = threading.Lock()
        self._watched: list[Path] = []
        # Флаг остановки: SSE-генераторы проверяют его, чтобы завершиться
        # при shutdown сервера (иначе uvicorn --reload виснет на open SSE)
        self.stopped = threading.Event()
        # Монитор живости: поток эмиттера watchdog может молча умереть
        # (исключение в его цикле никем не ловится) — тогда живые обновления
        # тихо прекращаются. Монитор замечает это и пересоздаёт наблюдателя.
        self._monitor_sec = monitor_sec
        self._monitor: threading.Thread | None = None
        self._watch_lock = threading.Lock()
        self._watching = False

    def shutdown(self) -> None:
        """Завершить все SSE-подписки и остановить наблюдение."""
        self.stopped.set()
        with self._trailing_lock:
            if self._trailing:
                self._trailing.cancel()
                self._trailing = None
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait("shutdown")
            except queue.Full:
                pass
        self.stop()

    def watch(self, path: Path | Iterable[Path]) -> None:
        """Перенавесить наблюдение на папку задач или на несколько сразу.

        Несколько — у вкладок доски, открытых на разных проектах: живые
        обновления нужны каждой, а не только той, чей проект выбран последним.

        **Не бросает.** Живые обновления — вспомогательная функция: доска
        работает и без них, по F5. Отказ наблюдения ронял сервер целиком —
        вызов стоит в обработчике старта, и `PermissionError` на нечитаемой
        папке уводил uvicorn из жизни ещё до первого запроса (TASK-233).
        """
        with self._watch_lock:
            self._watched = [path] if isinstance(path, Path) else list(path)
            self._watching = any(p.is_dir() for p in self._watched)
            try:
                self._start_observer()
            except Exception as exc:
                console.log(f"watcher: наблюдение не поднято ({path}): {exc}")
        self._ensure_monitor()

    def stop(self) -> None:
        with self._watch_lock:
            self._watching = False
            self._stop_observer()

    def _observed_paths(self) -> list[tuple[Path, bool, frozenset[str] | None]]:
        """Пути под наблюдением: (папка, рекурсивно ли, интересные имена файлов).

        Скиллы и команды живут вне tasks/, но их устаревание тоже показывается
        на доске — без наблюдения за ними алерт обновлялся бы только по F5.
        Корень проекта берём нерекурсивно и только по агентским файлам: там
        лежит весь код проекта, и правка любого исходника дёргала бы доску,
        а рекурсивный обход тащил бы ещё и node_modules со сборками.
        """
        paths: list[tuple[Path, bool, frozenset[str] | None]] = []
        for tasks_dir in self._watched:
            if not tasks_dir.is_dir():
                continue
            root = tasks_dir.parent
            paths.append((tasks_dir, True, None))
            paths += [(p, True, None) for p in agentic_paths(root)]
            if root.is_dir():
                paths.append((root, False, frozenset(RULES_FILES)))
        return paths

    def _start_observer(self) -> bool:
        """Пересоздать наблюдателя на self._observed_paths(). Под _watch_lock.

        Старый наблюдатель останавливается ДО подъёма нового. На macOS watch-и
        FSEvents глобальны в процессе: второй наблюдатель на ещё занятый путь
        падает с «it is already scheduled» прямо в потоке эмиттера, тот молча
        умирает, монитор живости пересоздаёт наблюдателя — и так по кругу, а
        живые обновления доски не приходят.

        Возвращает True, если наблюдатель поднят (False — наблюдать нечего).
        """
        previous, self._observer = self._observer, None
        if previous:
            previous.stop()
            previous.join(timeout=2)

        paths = self._observed_paths()
        if not paths:
            return False

        fresh = Observer()
        taken = 0
        for path, (recursive, only) in _merge_paths(paths).items():
            # Нечитаемый путь отсеиваем ДО подъёма наблюдателя. На Windows
            # обработчик папки открывается не в `schedule`, а в потоке эмиттера
            # при `start()` — отказ там валит подъём целиком, вместе с путями,
            # которые читаются прекрасно
            if not readable(Path(path)):
                console.log(f"watcher: путь без наблюдения ({path}): нет доступа")
                continue
            try:
                fresh.schedule(_Handler(self._on_change, set(only) if only else None, path),
                               path, recursive=recursive)
            except OSError as exc:
                console.log(f"watcher: путь без наблюдения ({path}): {exc}")
                continue
            taken += 1
        if not taken:
            return False
        fresh.daemon = True
        fresh.start()
        self._observer = fresh
        return True

    def _stop_observer(self) -> None:
        if self._observer:
            self._observer.stop()
            self._observer.join(timeout=2)
            self._observer = None

    def _ensure_monitor(self) -> None:
        if self._monitor and self._monitor.is_alive():
            return
        self._monitor = threading.Thread(target=self._monitor_loop, daemon=True)
        self._monitor.start()

    def _monitor_loop(self) -> None:
        while not self.stopped.wait(self._monitor_sec):
            with self._watch_lock:
                if not self._watching:
                    continue
                observer = self._observer
                # _observer == None при живом наблюдении — сорвавшийся старт
                # (или исчезнувшая папка): пробуем поднять заново
                dead = (
                    observer is None
                    or not observer.is_alive()
                    or any(not e.is_alive() for e in observer.emitters)
                )
                if dead:
                    try:
                        if self._start_observer():
                            console.log("watcher: наблюдатель перезапущен "
                                        f"({self._watched})")
                    except Exception:
                        pass  # повторим на следующем тике

    def subscribe(self) -> queue.Queue:
        """Подписаться на события изменений."""
        q: queue.Queue = queue.Queue(maxsize=10)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _on_change(self) -> None:
        # Дебаунс: watcher шлёт серию событий на одну запись файла
        now = time.monotonic()
        if now - self._last_event < self._debounce:
            self._schedule_trailing()
            return
        self._last_event = now
        self._notify()

    def _schedule_trailing(self) -> None:
        """Досылка события в конце серии.

        Пропускать хвост серии нельзя: фронт перечитывает доску по первому
        событию, и если запись файла завершилась уже после этого, последнее
        состояние никем не досылается — алерт на доске висит до ручного F5.
        """
        with self._trailing_lock:
            if self._trailing and self._trailing.is_alive():
                return  # хвост уже запланирован
            self._trailing = threading.Timer(self._debounce, self._emit_trailing)
            self._trailing.daemon = True
            self._trailing.start()

    def _emit_trailing(self) -> None:
        if self.stopped.is_set():
            return
        self._last_event = time.monotonic()
        self._notify()

    def _notify(self) -> None:
        self.send("changed")

    def listeners(self) -> int:
        """Сколько подписчиков SSE слушает канал прямо сейчас.

        Спрашивают у канала, а не считают по журналу: у уведомлений нет
        истории, и при нуле подписчиков сообщение не увидит уже никто —
        сказать об этом честнее, чем отчитаться об отправке в пустоту.
        """
        with self._lock:
            return len(self._subscribers)

    def send(self, message: str) -> None:
        """Разослать сообщение подписчикам SSE.

        Канал общий: по нему едут и правки файлов задач, и находки проверки
        обновлений (TASK-126). Тип события — сама строка, разбирает её фронт.
        """
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(message)
            except queue.Full:
                pass


def _merge_paths(paths) -> dict[str, tuple[bool, frozenset[str] | None]]:
    """Один путь — одно наблюдение, даже если его просят несколько проектов.

    Корень одного проекта бывает папкой другого, и тот же путь приходит
    дважды с разными флагами. Второй `schedule` на занятый путь на macOS
    роняет эмиттер (см. `_start_observer`), поэтому просьбы сливаются: шире
    рекурсия и шире набор имён — `None` значит «все файлы».
    """
    merged: dict[str, tuple[bool, frozenset[str] | None]] = {}
    for path, recursive, only in paths:
        key = str(path)
        if key in merged:
            was_rec, was_only = merged[key]
            recursive = recursive or was_rec
            only = None if only is None or was_only is None else only | was_only
        merged[key] = (recursive, only)
    return merged


class _Handler(FileSystemEventHandler):
    """Обработчик событий одной наблюдаемой папки.

    only — реагировать лишь на файлы с этими именами. Нужно для корня проекта:
    там из интересного только агентские файлы с секцией правил, а рядом лежит
    весь код проекта, правки которого к доске отношения не имеют.
    """

    def __init__(self, callback, only: set[str] | None = None, root: str = "") -> None:
        self._callback = callback
        self._only = only
        self._root = root

    def _inner(self, path: str) -> tuple[str, ...]:
        """Части пути внутри наблюдаемой папки.

        macOS называет в событии настоящий путь: без ссылок и с тем написанием,
        которое хранит диск. С путём наблюдения он может не совпасть, но лежит в
        той же папке, поэтому лишнее начало отбрасывается по числу частей.
        """
        try:
            return Path(path).relative_to(self._root).parts
        except ValueError:
            return Path(path).parts[len(Path(self._root).resolve().parts) if self._root else 0:]

    def _hidden(self, path: str) -> bool:
        """Лежит ли файл в служебной папке наблюдаемого дерева.

        Внутри `tasks/.taskboard/` инструмент пишет слепки поставки и бэкапы —
        свои же записи не должны выглядеть правкой задач и дёргать доску.
        Считаем от корня наблюдения: сам проект вполне может лежать по пути
        со скрытой папкой, и объявлять его целиком служебным нельзя.
        """
        return any(part.startswith(".") for part in self._inner(path))

    def on_any_event(self, event) -> None:
        if event.is_directory:
            return
        # Служебное игнорируем: скрытые файлы и папки, кэши питона
        if self._hidden(event.src_path) or "__pycache__" in event.src_path:
            return
        if self._only is not None and Path(event.src_path).name not in self._only:
            return
        self._callback()
