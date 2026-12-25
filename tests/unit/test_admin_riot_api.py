"""Юнит-тесты /api/admin/riot/key: доступ, проверка ключа Riot, подмена RiotService."""

from base64 import b64encode
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import settings
from routers.api.admin_api import delete_riot_key, get_riot_key, set_riot_key
from services.riot import RiotKeyCheck, RiotKeyStatus
from tests.unit.test_user_api import provide_overrides

NEW_KEY = "RGAPI-new000000-0000-0000-0000-000000000000"


def basic_headers() -> dict[str, str]:
    credentials = f"{settings.app.admin_api_login}:{settings.app.admin_api_password.get_secret_value()}"
    return {"Authorization": f"Basic {b64encode(credentials.encode()).decode()}"}


def make_riot(**overrides) -> SimpleNamespace:
    methods: dict = {
        "key_status": AsyncMock(return_value=RiotKeyStatus("env", "RGAPI-1234…6666")),
        "verify_api_key": AsyncMock(return_value=RiotKeyCheck(True, 404, app_rate_limit="100:120,20:1")),
        "set_runtime_key": AsyncMock(return_value=datetime(2026, 11, 30, 12, 0, tzinfo=UTC)),
        "clear_runtime_key": AsyncMock(),
    }
    methods.update(overrides)
    return SimpleNamespace(**methods)


@contextmanager
def provide_riot(fake: SimpleNamespace) -> Iterator[None]:
    with ExitStack() as stack:
        for route in (get_riot_key, set_riot_key, delete_riot_key):
            stack.enter_context(provide_overrides(route, {"riot": fake}))
        yield


@pytest.mark.asyncio
async def test_riot_key_requires_basic_and_session(client, test_user_cookie):
    fake = make_riot()
    with provide_riot(fake):
        # Basic без сессии проверяем до запроса с cookie: httpx-клиент запоминает cookie
        assert (await client.get("/api/admin/riot/key")).status_code == 401
        assert (await client.get("/api/admin/riot/key", headers=basic_headers())).status_code == 401
        assert (await client.get("/api/admin/riot/key", cookies=test_user_cookie)).status_code == 401
        # Сессия без Basic — тоже отказ
        post = await client.post("/api/admin/riot/key", json={"api_key": NEW_KEY})
        assert post.status_code == 401
        assert (await client.delete("/api/admin/riot/key")).status_code == 401
    # Без доступа сервис не вызывается вовсе
    fake.key_status.assert_not_awaited()
    fake.verify_api_key.assert_not_awaited()
    fake.set_runtime_key.assert_not_awaited()
    fake.clear_runtime_key.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_riot_key_returns_masked_status(client, test_user_cookie):
    with provide_riot(make_riot()):
        resp = await client.get("/api/admin/riot/key", headers=basic_headers(), cookies=test_user_cookie)
    assert resp.status_code == 200
    assert resp.json() == {
        "source": "env",
        "masked": "RGAPI-1234…6666",
        "updated_at": None,
        "rejected": [],
        "warning": None,
    }


@pytest.mark.asyncio
async def test_set_riot_key_verifies_then_saves(client, test_user_cookie):
    fake = make_riot()
    with provide_riot(fake):
        resp = await client.post(
            "/api/admin/riot/key",
            json={"api_key": f"  {NEW_KEY}  "},
            headers=basic_headers(),
            cookies=test_user_cookie,
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "source": "override",
        "masked": "RGAPI-new0…0000",
        "updated_at": "30.11.2026 12:00 UTC",
        "rejected": [],
        "warning": None,
        "app_rate_limit": "100:120,20:1",
    }
    assert NEW_KEY not in resp.text
    fake.verify_api_key.assert_awaited_once_with(NEW_KEY)
    fake.set_runtime_key.assert_awaited_once_with(NEW_KEY)


@pytest.mark.asyncio
async def test_set_riot_key_rejects_wrong_format(client, test_user_cookie):
    fake = make_riot()
    with provide_riot(fake):
        resp = await client.post(
            "/api/admin/riot/key",
            json={"api_key": "definitely-not-a-riot-key"},
            headers=basic_headers(),
            cookies=test_user_cookie,
        )
    assert resp.status_code == 400
    assert "RGAPI" in resp.json()["detail"]
    fake.verify_api_key.assert_not_awaited()
    fake.set_runtime_key.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_riot_key_rejected_by_riot_is_not_saved(client, test_user_cookie):
    fake = make_riot(verify_api_key=AsyncMock(return_value=RiotKeyCheck(False, 401, "Unknown apikey")))
    with provide_riot(fake):
        resp = await client.post(
            "/api/admin/riot/key",
            json={"api_key": NEW_KEY},
            headers=basic_headers(),
            cookies=test_user_cookie,
        )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Riot отклонил ключ (401: Unknown apikey)."
    fake.set_runtime_key.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_riot_key_shows_rejected_key(client, test_user_cookie):
    """Истёкший ключ виден на карточке сразу, а не после часа отрицательного кэша."""
    fake = make_riot(
        key_status=AsyncMock(
            return_value=RiotKeyStatus(
                "env",
                "RGAPI-1234…6666",
                rejected=("Riot отклоняет ключ (403, LoL): Forbidden",),
                warning="Riot отвечал 403 на euw1 /lol/league/v4/entries/by-puuid 3 мин назад",
            )
        )
    )
    with provide_riot(fake):
        resp = await client.get("/api/admin/riot/key", headers=basic_headers(), cookies=test_user_cookie)
    assert resp.status_code == 200
    assert resp.json()["rejected"] == ["Riot отклоняет ключ (403, LoL): Forbidden"]
    assert resp.json()["warning"].startswith("Riot отвечал 403")


@pytest.mark.asyncio
async def test_set_riot_key_redis_failure(client, test_user_cookie):
    fake = make_riot(set_runtime_key=AsyncMock(side_effect=RuntimeError("redis down")))
    with provide_riot(fake):
        resp = await client.post(
            "/api/admin/riot/key",
            json={"api_key": NEW_KEY},
            headers=basic_headers(),
            cookies=test_user_cookie,
        )
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_delete_riot_key_returns_to_env(client, test_user_cookie):
    fake = make_riot()
    with provide_riot(fake):
        resp = await client.delete("/api/admin/riot/key", headers=basic_headers(), cookies=test_user_cookie)
    assert resp.status_code == 200
    assert resp.json()["source"] == "env"
    fake.clear_runtime_key.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_riot_key_redis_failure(client, test_user_cookie):
    """Ключ не удалён из Redis — 503, карточка не показывает «env», пока ручной ключ действительно не убран."""
    fake = make_riot(clear_runtime_key=AsyncMock(side_effect=RuntimeError("redis down")))
    with provide_riot(fake):
        resp = await client.delete("/api/admin/riot/key", headers=basic_headers(), cookies=test_user_cookie)
    assert resp.status_code == 503


@pytest.mark.asyncio
@pytest.mark.usefixtures("user_auth_mock")
async def test_admin_page_has_riot_card(client, test_user):
    test_user.login_name = "quantum075"
    resp = await client.get("/admin", headers=basic_headers())
    assert resp.status_code == 200
    assert 'id="riotKeyInput"' in resp.text
    assert 'id="riotKeySaveBtn"' in resp.text
