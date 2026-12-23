"""Процессы и файлы состояния адаптеров.

Реализация лежит в поставке хуков: чат исполнителя пишет те же файлы, что и
сервер, но в проекте пользователя кода Taskmark нет.
"""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

_path = Path(__file__).resolve().parents[2] / "templates/agentic/.claude/hooks/agent_process.py"
_spec = spec_from_file_location("taskmark_agent_process", _path)
_module = module_from_spec(_spec)
_spec.loader.exec_module(_module)

alive, identity, kill_tree = _module.alive, _module.identity, _module.kill_tree
last_error, locked = _module.last_error, _module.locked
read_json, write_json = _module.read_json, _module.write_json
