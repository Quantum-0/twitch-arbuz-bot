# ruff: noqa: S101, ARG001, ARG002
"""Отметка активности пользователя (`services/user_activity.py`): троттлинг в памяти процесса
(внутри периода сессия БД не открывается) и троттлинг UPDATE `users` (в часах БД)."""

import asyncio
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
    """Прокси сессии: сколько раз открыта сессия и сколько UPDATE ``users`` затронули строку."""

    def __init__(self, session: Any) -> None:
        self._session = session
        self.rows_updated: list[int] = []
        self.sessions_opened = 0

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
        counter.sessions_opened += 1
        yield counter

    return (lambda: _ctx()), counter


class _Clock:
    """Часы сервиса: окно троттлинга перематывают, а не ждут."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _set_interacted_at(db_session: Any, user: User, value: datetime) -> None:
    await db_session.execute(update(User).where(User.id == user.id).values(interacted_at=value))
    await db_session.flush()


def _naive_utc(seconds_ago: float) -> datetime:
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=seconds_ago)


async def test_requests_inside_window_do_not_open_db_session(db_session, test_user):
    """Серия touch за период троттлинга: сессия БД открывается один раз — остальные
    запросы отсекаются в памяти процесса, ещё до UPDATE."""
    await _set_interacted_at(db_session, test_user, _naive_utc(5 * 60))
    factory, counter = _factory(db_session)
    service = UserActivityService(factory)

    for _ in range(5):
        await service.touch(test_user.twitch_id)

    assert counter.sessions_opened == 1
    assert counter.rows_updated == [1]
    await db_session.refresh(test_user, ["interacted_at"])
    assert abs((datetime.now(UTC).replace(tzinfo=None) - test_user.interacted_at).total_seconds()) < 60


async def test_window_in_memory_holds_even_if_db_value_is_stale(db_session, test_user):
    """Внутри периода запрос не идёт в БД, даже если отметка в базе устарела:
    окно в памяти процесса отсекает его раньше SQL-условия."""
    factory, counter = _factory(db_session)
    clock = _Clock()
    service = UserActivityService(factory, clock=clock)
    await _set_interacted_at(db_session, test_user, _naive_utc(5 * 60))

    await service.touch(test_user.twitch_id)
    # База снова «давно»: в БД не ходим, пока не истёк период в памяти.
    await _set_interacted_at(db_session, test_user, _naive_utc(5 * 60))
    await service.touch(test_user.twitch_id)
    clock.advance(INTERACTION_UPDATE_INTERVAL_SECONDS)
    await service.touch(test_user.twitch_id)

    assert counter.sessions_opened == 2
    assert counter.rows_updated == [1, 1]


async def test_parallel_requests_open_one_session(db_session, test_user):
    """Параллельные запросы одного пользователя за период: одна заявка, одна сессия."""
    factory, counter = _factory(db_session)
    service = UserActivityService(factory)

    await asyncio.gather(*[service.touch(test_user.twitch_id) for _ in range(10)])

    assert counter.sessions_opened == 1
    assert counter.rows_updated == [1]


async def test_each_user_has_own_window(db_session, test_user):
    factory, counter = _factory(db_session)
    service = UserActivityService(factory)

    await service.touch(test_user.twitch_id)
    await service.touch("0")  # другой пользователь (несуществующий — строка не затронута)

    assert counter.sessions_opened == 2
    assert counter.rows_updated == [1, 0]


async def test_recently_active_user_is_not_touched(db_session, test_user):
    """Словарь процесса пуст (первый запрос после рестарта), а отметка в базе свежая:
    SQL-условие троттлинга строку не трогает."""
    await _set_interacted_at(db_session, test_user, _naive_utc(INTERACTION_UPDATE_INTERVAL_SECONDS / 2))
    factory, counter = _factory(db_session)

    await UserActivityService(factory).touch(test_user.twitch_id)

    assert counter.sessions_opened == 1
    assert counter.rows_updated == [0]


async def test_update_resumes_after_throttle_window(db_session, test_user):
    factory, counter = _factory(db_session)
    clock = _Clock()
    service = UserActivityService(factory, clock=clock)
    await _set_interacted_at(db_session, test_user, _naive_utc(5 * 60))

    await service.touch(test_user.twitch_id)
    # Прошло окно троттлинга — и в памяти процесса, и по отметке в БД.
    clock.advance(INTERACTION_UPDATE_INTERVAL_SECONDS)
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


async def test_failed_write_is_retried_not_earlier_than_next_window():
    """Неудачная запись период не освобождает: при недоступной БД повтор пойдёт
    раз в период на пользователя, а не на каждый запрос."""

    class _FailingDb:
        async def execute(self, statement: Any, params: Any = None) -> Any:
            raise DBAPIError("UPDATE users", {}, Exception("connection refused"))

        async def rollback(self) -> None:
            pass

    calls = 0

    @asynccontextmanager
    async def _ctx() -> Any:
        nonlocal calls
        calls += 1
        yield _FailingDb()

    clock = _Clock()
    service = UserActivityService(lambda: _ctx(), clock=clock)

    await service.touch("123")
    await service.touch("123")
    await service.touch("123")
    clock.advance(INTERACTION_UPDATE_INTERVAL_SECONDS)
    await service.touch("123")

    assert calls == 2


async def test_throttle_window_follows_db_clock(db_session, test_user):
    """Порог и запись — в часах БД: окно троттлинга не зависит от TimeZone сессии.

    На проде зона сессии — MSK: порог, посчитанный приложением в UTC, отставал бы
    от записанного ``func.now()`` на три часа, и окно растянулось бы до ~3 ч.
    ``SET LOCAL`` действует до конца транзакции фикстуры и не утекает в другие тесты.
    """
    await db_session.execute(sa.text("SET LOCAL TIME ZONE 'Europe/Moscow'"))
    factory, counter = _factory(db_session)
    clock = _Clock()
    service = UserActivityService(factory, clock=clock)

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
    clock.advance(INTERACTION_UPDATE_INTERVAL_SECONDS)
    await service.touch(test_user.twitch_id)
    await _touched_seconds_ago(INTERACTION_UPDATE_INTERVAL_SECONDS - 5)
    clock.advance(INTERACTION_UPDATE_INTERVAL_SECONDS)
    await service.touch(test_user.twitch_id)

    assert counter.rows_updated == [1, 1, 0]
