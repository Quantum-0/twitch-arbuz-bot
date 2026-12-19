# ruff: noqa: S101, ARG001, ARG002
"""Отметка активности пользователя (`services/user_activity.py`): троттлинг UPDATE `users`."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import INTERVAL
from sqlalchemy.exc import DBAPIError

from database.models import User
from services.user_activity import INTERACTION_UPDATE_INTERVAL_SECONDS, UserActivityService


class _UpdateCounter:
    """Прокси сессии: считает UPDATE ``users``, затронувшие строку (rowcount)."""

    def __init__(self, session: Any) -> None:
        self._session = session
        self.rows_updated: list[int] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    async def execute(self, statement: Any, params: Any = None) -> Any:
        result = await self._session.execute(statement, params)
        if getattr(statement, "is_update", False) and statement.table.name == User.__tablename__:
            self.rows_updated.append(result.rowcount)
        return result


def _factory(db_session: Any) -> tuple[Any, _UpdateCounter]:
    counter = _UpdateCounter(db_session)

    @asynccontextmanager
    async def _ctx() -> Any:
        yield counter

    return (lambda: _ctx()), counter


async def _set_interacted_at(db_session: Any, user: User, value: datetime) -> None:
    await db_session.execute(update(User).where(User.id == user.id).values(interacted_at=value))
    await db_session.flush()


def _naive_utc(seconds_ago: float) -> datetime:
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=seconds_ago)


async def test_series_of_requests_gives_single_update(db_session, test_user):
    """Серия touch за период троттлинга — один UPDATE, затронувший строку."""
    await _set_interacted_at(db_session, test_user, _naive_utc(5 * 60))
    factory, counter = _factory(db_session)
    service = UserActivityService(factory)

    for _ in range(5):
        await service.touch(test_user.twitch_id)

    assert counter.rows_updated == [1, 0, 0, 0, 0]
    await db_session.refresh(test_user, ["interacted_at"])
    assert abs((datetime.now(UTC).replace(tzinfo=None) - test_user.interacted_at).total_seconds()) < 60


async def test_recently_active_user_is_not_touched(db_session, test_user):
    await _set_interacted_at(db_session, test_user, _naive_utc(INTERACTION_UPDATE_INTERVAL_SECONDS / 2))
    factory, counter = _factory(db_session)

    await UserActivityService(factory).touch(test_user.twitch_id)

    assert counter.rows_updated == [0]


async def test_update_resumes_after_throttle_window(db_session, test_user):
    await _set_interacted_at(db_session, test_user, _naive_utc(5 * 60))
    factory, counter = _factory(db_session)
    service = UserActivityService(factory)

    await service.touch(test_user.twitch_id)
    # Прошло окно троттлинга: отметка в БД снова «старая».
    await _set_interacted_at(db_session, test_user, _naive_utc(INTERACTION_UPDATE_INTERVAL_SECONDS + 5))
    await service.touch(test_user.twitch_id)

    assert counter.rows_updated == [1, 1]


async def test_unknown_user_is_silently_ignored(db_session):
    factory, counter = _factory(db_session)

    await UserActivityService(factory).touch("0")

    assert counter.rows_updated == [0]


async def test_db_error_is_swallowed_with_rollback():
    """Отметка best-effort: ошибка БД не ломает вызывающую сторону."""

    class _FailingDb:
        rolled_back = False

        async def execute(self, statement: Any, params: Any = None) -> Any:
            raise DBAPIError("UPDATE users", {}, Exception("connection refused"))

        async def rollback(self) -> None:
            self.rolled_back = True

    failing = _FailingDb()

    @asynccontextmanager
    async def _ctx() -> Any:
        yield failing

    await UserActivityService(lambda: _ctx()).touch("123")

    assert failing.rolled_back is True


async def test_throttle_window_follows_db_clock(db_session, test_user):
    """Порог и запись — в часах БД: окно троттлинга не зависит от TimeZone сессии.

    На проде зона сессии — MSK: порог, посчитанный приложением в UTC, отставал бы
    от записанного ``func.now()`` на три часа, и окно растянулось бы до ~3 ч.
    ``SET LOCAL`` действует до конца транзакции фикстуры и не утекает в другие тесты.
    """
    await db_session.execute(sa.text("SET LOCAL TIME ZONE 'Europe/Moscow'"))
    factory, counter = _factory(db_session)
    service = UserActivityService(factory)

    async def _touched_seconds_ago(seconds: int) -> None:
        await db_session.execute(
            update(User)
            .where(User.id == test_user.id)
            .values(interacted_at=sa.func.now() - sa.bindparam("ago", timedelta(seconds=seconds), type_=INTERVAL))
        )
        await db_session.flush()

    await _touched_seconds_ago(5 * 60)
    await service.touch(test_user.twitch_id)
    await _touched_seconds_ago(INTERACTION_UPDATE_INTERVAL_SECONDS + 5)
    await service.touch(test_user.twitch_id)
    await _touched_seconds_ago(INTERACTION_UPDATE_INTERVAL_SECONDS - 5)
    await service.touch(test_user.twitch_id)

    assert counter.rows_updated == [1, 1, 0]
