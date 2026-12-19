# ruff: noqa: S101, ARG001, ARG002
"""Авторизация (`routers/security_helpers.py`): загрузка пользователя, бан-гейт fail-closed,
фоновые эффекты и проводка подзависимостей в настоящем приложении."""

import asyncio
from collections.abc import Generator
from typing import Annotated, Any

import pytest
from fastapi import HTTPException, Security
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event

import container_runtime
from database.models import User
from exceptions import UserBannedError
from main import app
from routers.security_helpers import ADMIN_LOGIN, get_bans_service, user_auth, user_auth_optional
from services.users import USER_RELATIONS, load_user

# Под /api/user: так обработчики ошибок (403 JSON, 500 JSON) идут по API-ветке.
PROBE_PATH = "/api/user/__auth_probe__"


class _Request:
    def __init__(self, session: dict[str, Any] | None) -> None:
        self.session = session


class _NoBans:
    async def is_site_banned(self, twitch_id: str) -> bool:
        return False


class _BannedAll:
    async def is_site_banned(self, twitch_id: str) -> bool:
        return True


class _BrokenBans:
    async def is_site_banned(self, twitch_id: str) -> bool:
        raise RuntimeError("database is unavailable")


class _Effects:
    """Записывает фоновые эффекты авторизации вместо реальных touch / follow-check."""

    def __init__(self) -> None:
        self.touched: list[str] = []
        self.follow_checked: list[int] = []

    async def touch(self, twitch_id: str) -> None:
        self.touched.append(twitch_id)

    async def check_follow(self, user_id: int) -> None:
        self.follow_checked.append(user_id)


async def _drain() -> None:
    """Фоновые задачи авторизации (spawn_logged_task) выполняются за итерацию loop."""
    await asyncio.sleep(0)


def _probe(user: Annotated[User, Security(user_auth)]) -> dict[str, Any]:
    return {"id": user.id, "login": user.login_name}


@pytest.fixture
def probe_route() -> Generator[None, None, None]:
    """Временный роут с настоящим user_auth.

    Через ``app.add_api_route`` (а не конструктор ``APIRoute``): только так роут
    получает провайдер подмен зависимостей приложения. Переносим в начало списка,
    чтобы его не перехватил статический путь.
    """
    app.add_api_route(PROBE_PATH, _probe, methods=["GET"], include_in_schema=False)
    route = app.router.routes.pop()
    app.router.routes.insert(0, route)
    yield
    app.router.routes.remove(route)


# ── Загрузчик пользователя ─────────────────────────────────────────────────


async def test_load_user_eager_loads_all_relations(db_session, test_user):
    """Все связи USER_RELATIONS грузятся одним запросом: lazy-load в async недоступен."""
    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", _capture)
    try:
        user = await load_user(db_session, test_user.twitch_id)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert user is test_user
    assert len(statements) == 1
    assert statements[0].count("LEFT OUTER JOIN") == len(USER_RELATIONS)


async def test_load_user_missing(db_session):
    assert await load_user(db_session, "unknown-twitch-id") is None


# ── user_auth: напрямую ────────────────────────────────────────────────────


async def test_no_session(db_session, test_user):
    effects = _Effects()
    with pytest.raises(HTTPException) as exc:
        await user_auth(_Request(None), db_session, _NoBans(), effects.touch, effects.check_follow)
    assert exc.value.status_code == 401
    assert effects.touched == []


async def test_user_not_found(db_session, test_user):
    effects = _Effects()
    with pytest.raises(HTTPException) as exc:
        await user_auth(
            _Request({"user_id": "unknown-twitch-id"}), db_session, _NoBans(), effects.touch, effects.check_follow
        )
    assert exc.value.status_code == 403
    await _drain()
    assert effects.touched == []
    assert effects.follow_checked == []


async def test_authorized_user_and_background_effects(db_session, test_user):
    effects = _Effects()
    user = await user_auth(
        _Request({"user_id": test_user.twitch_id}), db_session, _NoBans(), effects.touch, effects.check_follow
    )
    assert user is test_user
    await _drain()
    assert effects.touched == [test_user.twitch_id]
    assert effects.follow_checked == [test_user.id]


async def test_admin_skips_follow_check(db_session, test_user):
    test_user.login_name = ADMIN_LOGIN
    await db_session.flush()
    effects = _Effects()
    await user_auth(
        _Request({"user_id": test_user.twitch_id}), db_session, _NoBans(), effects.touch, effects.check_follow
    )
    await _drain()
    assert effects.touched == [test_user.twitch_id]
    assert effects.follow_checked == []


async def test_banned_user_is_rejected(db_session, test_user):
    effects = _Effects()
    with pytest.raises(UserBannedError):
        await user_auth(
            _Request({"user_id": test_user.twitch_id}), db_session, _BannedAll(), effects.touch, effects.check_follow
        )
    await _drain()
    assert effects.touched == []
    assert effects.follow_checked == []


async def test_ban_check_failure_rejects_request(db_session, test_user):
    """fail-closed: сбой самой проверки бана — 503, а не «не забанен»."""
    effects = _Effects()
    with pytest.raises(HTTPException) as exc:
        await user_auth(
            _Request({"user_id": test_user.twitch_id}), db_session, _BrokenBans(), effects.touch, effects.check_follow
        )
    assert exc.value.status_code == 503
    await _drain()
    assert effects.touched == []
    assert effects.follow_checked == []


# ── user_auth_optional ─────────────────────────────────────────────────────


async def test_optional_without_session_or_user(db_session, test_user):
    effects = _Effects()
    assert await user_auth_optional(_Request(None), db_session, _NoBans(), effects.touch, effects.check_follow) is None
    assert (
        await user_auth_optional(
            _Request({"user_id": "unknown-twitch-id"}), db_session, _NoBans(), effects.touch, effects.check_follow
        )
        is None
    )
    await _drain()
    assert effects.touched == []
    assert effects.follow_checked == []


async def test_optional_authorized_user(db_session, test_user):
    effects = _Effects()
    user = await user_auth_optional(
        _Request({"user_id": test_user.twitch_id}), db_session, _NoBans(), effects.touch, effects.check_follow
    )
    assert user is test_user
    await _drain()
    assert effects.touched == [test_user.twitch_id]
    assert effects.follow_checked == [test_user.id]


async def test_optional_ban_check_failure_rejects_request(db_session, test_user):
    with pytest.raises(HTTPException) as exc:
        await user_auth_optional(
            _Request({"user_id": test_user.twitch_id}),
            db_session,
            _BrokenBans(),
            _Effects().touch,
            _Effects().check_follow,
        )
    assert exc.value.status_code == 503


async def test_ban_service_requires_container(monkeypatch):
    """Без контейнера бан-сервис не достаётся — исключение вместо «проверки нет»."""
    monkeypatch.setattr(container_runtime, "_container", None)
    with pytest.raises(RuntimeError):
        get_bans_service()


# ── Проводка в приложении: настоящие зависимости через dependency_overrides ──


async def test_route_resolves_real_auth(client, test_user_cookie, test_user, probe_route):
    resp = await client.get(PROBE_PATH, cookies=test_user_cookie)
    assert resp.status_code == 200
    assert resp.json() == {"id": test_user.id, "login": test_user.login_name}


async def test_route_without_session(client, probe_route):
    resp = await client.get(PROBE_PATH)
    assert resp.status_code == 401


async def test_route_ban_check_failure(client, test_user_cookie, test_user, probe_route):
    def broken() -> _BrokenBans:
        return _BrokenBans()

    app.dependency_overrides[get_bans_service] = broken
    resp = await client.get(PROBE_PATH, cookies=test_user_cookie)
    assert resp.status_code == 503


async def test_route_banned_user(client, test_user_cookie, test_user, probe_route):
    def banned() -> _BannedAll:
        return _BannedAll()

    app.dependency_overrides[get_bans_service] = banned
    resp = await client.get(PROBE_PATH, cookies=test_user_cookie)
    assert resp.status_code == 403


async def test_route_without_container_is_not_let_through(test_user_cookie, test_user, probe_route, monkeypatch):
    """Контейнер не инициализирован: бан-сервис не достаётся, запрос отклонён (500),
    а не пропущен как «не забанен»."""
    monkeypatch.setattr(container_runtime, "_container", None)
    app.dependency_overrides.pop(get_bans_service, None)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as raw_client:
        resp = await raw_client.get(PROBE_PATH, cookies=test_user_cookie)
    assert resp.status_code == 500
