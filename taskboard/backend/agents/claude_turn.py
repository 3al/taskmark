"""Держатель одного хода Claude Code.

Отдельный процесс, чтобы работа переживала перезапуск Taskmark. Поток CLI
идёт сразу в файл: канал к завершённому родителю оборвал бы сам ход.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

if __package__:
    from backend.agents.agent_process import identity, read_json, write_json
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from agent_process import identity, read_json, write_json


def run(folder: Path) -> None:
    write_json(folder / "holder.json", identity(os.getpid()))
    launch = read_json(folder / "launch.json")
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
               else {"start_new_session": True})
    with (folder / "out.jsonl").open("wb") as out, (folder / "err.txt").open("wb") as err:
        try:
            child = subprocess.Popen(launch["command"], cwd=launch["cwd"], stdin=subprocess.PIPE,
                                     stdout=out, stderr=err, **options)
        except OSError as exc:
            err.write(str(exc).encode("utf-8"))
            write_json(folder / "exit.json", {"code": None})
            return
        write_json(folder / "child.json", identity(child.pid))
        try:
            child.stdin.write((json.dumps(launch["input"], ensure_ascii=False) + "\n").encode("utf-8"))
            child.stdin.close()
        except OSError:
            pass  # CLI завершился до чтения. Причина в err.txt.
        write_json(folder / "exit.json", {"code": child.wait()})


if __name__ == "__main__":
    run(Path(sys.argv[1]))
