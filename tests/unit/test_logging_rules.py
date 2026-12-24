# ruff: noqa: S101

"""Правила AGENTS.md («Логирование»), зашитые тестом (TWI-12).

`dictConfig` при импорте модуля — глобальный побочный эффект (перетирал хендлеры
посреди процесса); голый `asyncio.create_task` без ссылки на задачу терял исключение
до GC.
"""

import os
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SKIP_DIRS = {".git", ".venv", "__pycache__", "alembic", "docs", "htmlcov", "node_modules", "tests"}

# Голый asyncio.create_task допустим только там, где задача не fire-and-forget: ссылку
# хранят и дожидаются её (или снимают при остановке). Сам спавнер — тоже здесь.
_TASK_OWNERS = {
    "utils/observability.py",
    "services/heat_upstream.py",
    "services/memes_v2.py",
    "services/mqtt.py",
    "services/redis_state_manager.py",
    "services/statistics.py",
    "services/stickers_processor.py",
}


def _project_sources() -> Iterator[tuple[str, list[str]]]:
    """(путь от корня, строки кода) Python-файлов проекта вне тестов и миграций."""
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith(".py"):
                path = Path(dirpath, name)
                lines = path.read_text(encoding="utf-8").splitlines()
                yield path.relative_to(ROOT).as_posix(), [line for line in lines if not line.lstrip().startswith("#")]


def test_fire_and_forget_tasks_go_through_spawn_logged_task():
    offenders = [
        path
        for path, lines in _project_sources()
        if any("asyncio.create_task(" in line for line in lines) and path not in _TASK_OWNERS
    ]

    assert offenders == [], "fire-and-forget — только через spawn_logged_task (AGENTS.md, «Логирование»)"


def test_logging_is_configured_only_by_main():
    offenders = [
        path for path, lines in _project_sources() if any("dictConfig(" in line for line in lines) and path != "main.py"
    ]

    assert offenders == [], "dictConfig вызывает только main.py; utils/logging_conf.py — только словарь"
