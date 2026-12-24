# ruff: noqa: S101

"""Правила AGENTS.md («Логирование»), зашитые тестом (TWI-12).

`dictConfig` при импорте модуля — глобальный побочный эффект (перетирал хендлеры
посреди процесса); задача от `create_task`, у которой никто не держит ссылку, теряет
исключение до GC.
"""

import ast
import os
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SKIP_DIRS = {".git", ".venv", "__pycache__", "alembic", "docs", "htmlcov", "node_modules", "tests"}


def _project_sources() -> Iterator[tuple[str, str]]:
    """(путь от корня, текст) Python-файлов проекта вне тестов и миграций."""
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith(".py"):
                path = Path(dirpath, name)
                yield path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8")


def _is_create_task(func: ast.expr) -> bool:
    """``asyncio.create_task``, ``loop.create_task``, ``create_task`` — при любом способе импорта."""
    if isinstance(func, ast.Attribute):
        return func.attr == "create_task"
    return isinstance(func, ast.Name) and func.id == "create_task"


def test_no_task_is_created_without_a_reference():
    """Вызов ``create_task(...)`` отдельным выражением — задача-сирота: её падение увидят только на GC.

    Результат, присвоенный переменной или атрибуту, ожидаемый через ``await`` или
    переданный дальше (``spawn_logged_task``), — не fire-and-forget. Комментарии и
    docstring AST не видит, так что упоминание в тексте тест не роняет.
    """
    orphans = [
        f"{path}:{node.lineno}"
        for path, source in _project_sources()
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and _is_create_task(node.value.func)
    ]

    assert orphans == [], "fire-and-forget — только через spawn_logged_task (AGENTS.md, «Логирование»)"


def test_logging_is_configured_only_by_main():
    offenders = [path for path, source in _project_sources() if "dictConfig(" in source and path != "main.py"]

    assert offenders == [], "dictConfig вызывает только main.py; utils/logging_conf.py — только словарь"
