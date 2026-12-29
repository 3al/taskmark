"""Лаунчер временного сервера для HTTP-проверок жизненного цикла."""

import importlib.util
import json
import os
import sys
import urllib.request
from pathlib import Path

import uvicorn

from backend import lifecycle, registry, updater
from backend.app import app


def main() -> None:
    root = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location("launcher", os.environ["TASKMARK_LIFECYCLE_TEST_LAUNCHER"])
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    launcher.ROOT = root
    lifecycle.LAUNCHER = Path(__file__).resolve()
    # Зависимости уже предоставил раннер. Фронтенд в этих HTTP-проверках не нужен.
    launcher.ensure_deps = lambda _: None
    launcher.ensure_frontend = lambda _: None
    # Отключаем хуки старта приложения, в том числе автозапуск ОС и диспетчер.
    run = uvicorn.run
    uvicorn.run = lambda *args, **kwargs: run(*args, lifespan="off", **kwargs)
    # На Windows соединение со свободным портом может ждать весь тайм-аут.
    # Сокращаем ожидание, сохраняя настоящие запросы лаунчера к /api/health.
    open_local = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    urllib.request.urlopen = lambda request, *, timeout: open_local(request, timeout=min(timeout, 0.3))

    @app.get("/api/_test/instance")
    def instance() -> dict:
        return {"pid": os.getpid(), "project": registry.get_active()["tasks_dir"]}

    # Раздача фронтенда — последний маршрут и перехватывает любой путь.
    app.routes.insert(0, app.routes.pop())

    port = os.environ["TASKMARK_LIFECYCLE_TEST_PORT"]
    if len(sys.argv) == 1:  # Первое поколение запускает тест, остальные — lifecycle.
        sys.argv.extend(["--port", port, "--no-browser", "--tasks-dir", str(root / "tasks")])

    # Подставляем только результат предварительной проверки и внешнюю операцию
    # обновления. Запрос на обновление записывает и забирает обычный код.
    updater.plan = lambda *_: {"ok": True, "version": "99.0.0", "tag": "v99.0.0", "head": "old-head"}

    def update(install_root: Path, request: dict) -> dict:
        receipt = {"request": request, "old_server": launcher.server_alive(int(port))}
        (install_root / "applied.json").write_text(json.dumps(receipt), encoding="utf-8")
        return {"ok": True}

    launcher.apply_update = update
    launcher.main()


if __name__ == "__main__":
    main()
