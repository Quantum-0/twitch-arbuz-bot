# ruff: noqa: S101

"""Присваивать атрибуты чужих классов и модулей (monkey-patch) в коде приложения нельзя (TWI-21).

Такой патч ломается при обновлении зависимости — и молча: глобальная замена
``httpx.AsyncClient.send`` зависела от порядка OTel-инструментации, а обёртка
приватного ``_api_request`` twitchAPI терялась при пересоздании клиента. Счётчики
метрик и прочая инструментация сторонних клиентов ставятся на документированные
точки расширения библиотек — ``services/live_instrumentation.py``.

Что тест считает нарушением (в коде приложения, не в ``tests/``):

- присваивание, расширенное присваивание и ``del`` по атрибуту имени, импортированного
  из стороннего модуля (``httpx.AsyncClient.send = ...``, ``TwitchClient.foo = ...``),
  в том числе внутри кортежа-цели (``a.b, *c.d = ...``), и ``setattr`` по нему;
- присваивание приватного атрибута чужого объекта (``twitch._api_request = ...``) —
  всё, что не ``self``/``cls``: присваивать приват чужого экземпляра статически
  неотличимо от патча его класса. Публичные атрибуты своих объектов (``user.login_name``)
  и подкласс с переопределением метода (``class CountingTwitch(Twitch)``) — нормально.

Это эвристика-сторож, а не граница безопасности. Слепые зоны: присваивание в обход
атрибута (``obj.__dict__["x"] = ...``, ``object.__setattr__``, ``wrapt``),
``type(obj).x = ...`` и сторонний пакет, чей корень назван как пакет репозитория, —
считается своим.
"""

import ast
import os
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SKIP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    "alembic",
    "allure-report",
    "allure-results",
    "docs",
    "htmlcov",
    "node_modules",
    "temp",
    "tests",
}
_OWN_ROOTS = {"self", "cls"}


def _project_sources() -> Iterator[tuple[str, str]]:
    """(путь от корня, текст) Python-файлов приложения вне тестов и миграций."""
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith(".py"):
                path = Path(dirpath, name)
                yield path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8")


def _is_project(name: str) -> bool:
    """Импорт из проекта — пакет или модуль в корне репозитория; остальное — стороннее."""
    return (ROOT / name).exists()


def _foreign_names(tree: ast.Module) -> set[str]:
    """Имена файла, связанные со сторонним кодом: сам импорт и импортированные из него имена."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if not _is_project(root):
                    names.add(alias.asname or root)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root = node.module.split(".")[0]
            if not _is_project(root):
                names.update(alias.asname or alias.name for alias in node.names)
    return names


def _attr_chain(node: ast.Attribute) -> list[str] | None:
    """Цепочка имён ``a.b.c`` от корня или None, если корень — не простое имя."""
    parts = [node.attr]
    while isinstance(node.value, ast.Attribute):
        node = node.value
        parts.append(node.attr)
    if not isinstance(node.value, ast.Name):
        return None
    return [node.value.id, *reversed(parts)]


class _Guard:
    """Ищет присваивания чужим атрибутам в одном файле."""

    def __init__(self, path: str, foreign: set[str]) -> None:
        self._path = path
        self._foreign = foreign
        self.found: list[str] = []

    def attribute(self, node: ast.expr, what: str) -> None:
        """Присваиваемый или удаляемый атрибут ``a.b.c`` — чужое имя в корне или приват чужого объекта."""
        chain = _attr_chain(node) if isinstance(node, ast.Attribute) else None
        if chain is not None and self._forbidden(chain):
            self.found.append(f"{self._path}:{node.lineno} {what} {'.'.join(chain)}")

    def setattr(self, node: ast.Call) -> None:
        """``setattr(obj, "name", ...)``: атрибут ``a.b`` — как присваивание; простое имя-не-своё —
        нарушает, если оно чужое или имя атрибута — приватная константа."""
        if not (isinstance(node.func, ast.Name) and node.func.id == "setattr" and len(node.args) >= 2):
            return
        target, name = node.args[0], node.args[1]
        if isinstance(target, ast.Attribute):
            self.attribute(target, "setattr")
        elif (
            isinstance(target, ast.Name)
            and target.id not in _OWN_ROOTS
            and (target.id in self._foreign or (isinstance(name, ast.Constant) and str(name.value).startswith("_")))
        ):
            attr = name.value if isinstance(name, ast.Constant) else "<динамическое имя>"
            self.found.append(f"{self._path}:{node.lineno} setattr {target.id}.{attr}")

    def _forbidden(self, chain: list[str]) -> bool:
        root, *attrs = chain
        return root in self._foreign or (root not in _OWN_ROOTS and any(attr.startswith("_") for attr in attrs))


def _assigned_attributes(node: ast.expr) -> Iterator[ast.Attribute]:
    """Атрибуты цели присваивания: сам ``a.b`` или любой элемент ``a.b, *c.d = ...``."""
    if isinstance(node, ast.Attribute):
        yield node
    elif isinstance(node, ast.Tuple | ast.List):
        for element in node.elts:
            yield from _assigned_attributes(element)
    elif isinstance(node, ast.Starred):
        yield from _assigned_attributes(node.value)


def _violations(path: str, source: str, foreign: set[str]) -> list[str]:
    guard = _Guard(path, foreign)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign | ast.Delete):
            what = "delete" if isinstance(node, ast.Delete) else "assign"
            for target in node.targets:
                for attribute in _assigned_attributes(target):
                    guard.attribute(attribute, what)
        elif isinstance(node, ast.AnnAssign | ast.AugAssign):
            for attribute in _assigned_attributes(node.target):
                guard.attribute(attribute, "assign")
        elif isinstance(node, ast.Call):
            guard.setattr(node)
    return guard.found


def test_no_assignments_to_foreign_attributes():
    offenders = [
        violation
        for path, source in _project_sources()
        for violation in _violations(path, source, _foreign_names(ast.parse(source)))
    ]

    assert offenders == [], (
        "Присваивать атрибуты чужих классов и модулей нельзя: инструментация — через точки "
        "расширения библиотеки или подкласс (services/live_instrumentation.py)"
    )


def test_guard_sees_both_forms_of_the_old_patches():
    """Самотест стража: обе убранные формы патча распознаются, подкласс и свои атрибуты — нет."""

    patched = """\
import httpx
from twitchAPI.twitch import Twitch as TwitchClient

httpx.AsyncClient.send = counting_send
TwitchClient._api_request = counting_request
client._api_request = counting_request
del httpx.AsyncClient.send
setattr(TwitchClient, "_api_request", None)
setattr(client, "_api_request", None)
client._first, client._second = 1, 2
[client._third, *client._fourth] = [3, 4]
client.count += 1
"""
    found = _violations("patched.py", patched, _foreign_names(ast.parse(patched)))
    violations = sorted(line.split(" ", 1)[1] for line in found)

    assert violations == sorted(
        [
            "assign httpx.AsyncClient.send",
            "assign TwitchClient._api_request",
            "assign client._api_request",
            "delete httpx.AsyncClient.send",
            "setattr TwitchClient._api_request",
            "setattr client._api_request",
            "assign client._first",
            "assign client._second",
            "assign client._third",
            "assign client._fourth",
        ]
    )

    clean = """\
import httpx
from services.live_instrumentation import CountingTwitch
from twitch.client.twitch import Twitch


class Counter(CountingTwitch):
    _api_request = None

    async def run(self, client: Twitch, user) -> None:
        self._http_client = httpx.AsyncClient()
        self._http_client.timeout = 5
        user.login_name = "x"
        setattr(client, "login_name", "x")
"""
    assert _violations("clean.py", clean, _foreign_names(ast.parse(clean))) == []
