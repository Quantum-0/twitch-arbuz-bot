"""overlay_secret: сравнение за постоянное время и общая проверка секрета."""

# ruff: noqa: S101

import re
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import User
from routers.security_helpers import verify_overlay_secret
from utils.overlay_secret import compute_legacy_overlay_secret, overlay_secret_matches

SECRET = UUID("11111111-1111-4111-8111-111111111111")
WRONG = UUID("99999999-9999-4999-8999-999999999999")


def _user(secret: UUID | None) -> User:
    return cast("User", SimpleNamespace(overlay_secret=secret, login_name="streamer"))


def _session(**attrs: object) -> AsyncSession:
    return cast("AsyncSession", SimpleNamespace(**attrs))


def test_overlay_secret_matches() -> None:
    assert overlay_secret_matches(SECRET, SECRET)
    assert overlay_secret_matches(str(SECRET), SECRET)
    assert not overlay_secret_matches(WRONG, SECRET)
    assert not overlay_secret_matches("", SECRET)
    assert not overlay_secret_matches(None, SECRET)
    assert not overlay_secret_matches(str(SECRET), None)
    # compare_digest на str с не-ASCII бросает TypeError — сверяем байты.
    assert not overlay_secret_matches("не-uuid-секрет", SECRET)


async def test_verify_overlay_secret_accepts_own_secret() -> None:
    commit = AsyncMock()

    await verify_overlay_secret(_session(commit=commit), _user(SECRET), str(SECRET))

    commit.assert_not_awaited()  # секрет уже был — в БД ничего не пишем


@pytest.mark.parametrize(("provided", "status_code"), [(None, 401), ("", 401), (WRONG, 403), (str(WRONG), 403)])
async def test_verify_overlay_secret_rejects(provided, status_code: int) -> None:
    with pytest.raises(HTTPException) as exc:
        await verify_overlay_secret(_session(), _user(SECRET), provided)

    assert exc.value.status_code == status_code


async def test_verify_overlay_secret_creates_legacy_secret_for_old_user() -> None:
    """Пользователь без overlay_secret: лениво получает legacy-значение (uuid3) — им и сверяем."""
    commit = AsyncMock()

    legacy = compute_legacy_overlay_secret("streamer")
    await verify_overlay_secret(_session(commit=commit), _user(None), str(legacy))
    commit.assert_awaited_once()

    commit.reset_mock()
    with pytest.raises(HTTPException) as exc:
        await verify_overlay_secret(_session(commit=commit), _user(None), str(SECRET))

    assert exc.value.status_code == 403


# Кто ещё может прочитать чужой секрет напрямую (не через verify_overlay_secret):
# панель показывает секрет владельцу, /overlay/slovotron отдаёт его внешней игре.
SECRET_READERS = {
    "routers/security_helpers.py",  # сама проверка
    "routers/web/pages.py",
    "routers/web/overlays.py",
    "utils/overlay_secret.py",
}
_RAW_SECRET_IMPORT = re.compile(
    r"^\s*from utils\.overlay_secret import .*\bensure_overlay_secret\b"
    r"|^\s*utils\.overlay_secret\.ensure_overlay_secret\(",
    re.M,
)
_SOURCE_DIRS = ("routers", "services", "utils", "twitch", "schemas", "database")


def test_raw_secret_is_read_only_by_allowlisted_modules() -> None:
    """Новая копия «загрузить секрет и сравнить» в роуте ломает тест: сверять нужно
    через ``verify_overlay_secret`` (постоянное время, единые коды ответа)."""
    readers = {
        path.as_posix()
        for directory in _SOURCE_DIRS
        for path in Path(directory).rglob("*.py")
        if _RAW_SECRET_IMPORT.search(path.read_text(encoding="utf-8"))
    }

    assert readers <= SECRET_READERS
