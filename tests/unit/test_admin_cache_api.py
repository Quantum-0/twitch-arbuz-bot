# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""/api/admin/cache/stats и /api/admin/cache/reset: доступ (HTTP Basic + сессия),
валидация области до удаления и форма ответов (docs/redis.md)."""

from base64 import b64encode

import pytest
from redis.exceptions import RedisError

from config import settings
from main import app
from routers.api import admin_api
from routers.api.admin_api import admin_auth
from schemas.api import AdminCacheGroupId as G
from services import cache_reset
from services.redis_state_manager import RedisStateManager
from tests.unit.fixtures.fake_redis import FakeRedis
from tests.unit.test_cache_reset import BotStub
from tests.unit.test_user_api import provide_overrides

STATS = "/api/admin/cache/stats"
RESET = "/api/admin/cache/reset"
UNTOUCHABLE = ("statistics:bucket:x", "cache:eventsub:reward:users")  # данные и реестр подписок
RESETTABLE = ("cache:twitch:rewards:123", "cache:bans:u:123")


def basic_headers(login: str | None = None, password: str | None = None) -> dict[str, str]:
    login = settings.app.admin_api_login if login is None else login
    password = settings.app.admin_api_password.get_secret_value() if password is None else password
    creds = b64encode(f"{login}:{password}".encode()).decode()
    return {"Authorization": f"Basic {creds}"}


@pytest.fixture
def admin_auth_mock():
    app.dependency_overrides[admin_auth] = lambda: None
    yield
    app.dependency_overrides.pop(admin_auth, None)


def make_stack(active: int = 2, redis_cls: type[FakeRedis] = FakeRedis) -> tuple[FakeRedis, RedisStateManager, BotStub]:
    fake = redis_cls()
    for key in (*UNTOUCHABLE, *RESETTABLE):
        fake.values[key] = "v"
    return fake, RedisStateManager(fake), BotStub(active=active)


def overrides(route, stack) -> provide_overrides:
    fake, sm, bot = stack
    return provide_overrides(route, {"redis": fake, "state_manager": sm, "chat_bot": bot})


class TestAuth:
    """Деструктивная операция: нужно и HTTP Basic админки, и сессионная авторизация."""

    async def test_stats_without_credentials(self, client):
        assert (await client.get(STATS)).status_code == 401

    async def test_stats_basic_only(self, client):
        assert (await client.get(STATS, headers=basic_headers())).status_code == 401

    async def test_stats_bad_basic(self, client, test_user_cookie):
        headers = basic_headers(password="wrong")
        assert (await client.get(STATS, headers=headers, cookies=test_user_cookie)).status_code == 403

    async def test_reset_without_credentials(self, client):
        assert (await client.post(RESET, json={"groups": [G.STATE_ALL]})).status_code == 401

    async def test_reset_basic_only(self, client):
        assert (await client.post(RESET, json={"groups": [G.STATE_ALL]}, headers=basic_headers())).status_code == 401


class TestStats:
    async def test_counts_per_group(self, client, test_user_cookie, admin_auth_mock):
        stack = make_stack()

        with overrides(admin_api.cache_stats, stack):
            resp = await client.get(STATS, cookies=test_user_cookie)

        assert resp.status_code == 200
        data = resp.json()
        assert [group["id"] for group in data["groups"]] == [group.id for group in cache_reset.GROUPS]
        by_id = {group["id"]: group for group in data["groups"]}
        assert by_id[G.TWITCH_API]["count"] == 1
        assert by_id[G.WEB_CACHE]["count"] == 1
        assert by_id[G.STATE_ALL]["count"] == 0
        assert by_id[G.STATE_CHANNEL] == {
            "id": G.STATE_CHANNEL,
            "title": "Стейт команд — по каналу",
            "count": None,
            "needs_scope": True,
        }
        assert by_id[G.STATE_USER]["needs_scope"] is True
        assert by_id[G.USER_LIST]["count"] == 2
        assert data["other_keys"] == len(UNTOUCHABLE)
        assert data["total_keys"] == len(UNTOUCHABLE) + len(RESETTABLE)

    async def test_scope_params_are_lowercased(self, client, test_user_cookie, admin_auth_mock):
        stack = make_stack()
        await stack[1].set_state("v", channel="chan", user=5, command="bite")

        with overrides(admin_api.cache_stats, stack):
            resp = await client.get(STATS, params={"channel": "Chan", "user": "5"}, cookies=test_user_cookie)

        assert resp.status_code == 200
        by_id = {group["id"]: group for group in resp.json()["groups"]}
        assert by_id[G.STATE_CHANNEL]["count"] == 1
        assert by_id[G.STATE_USER]["count"] == 1
        # «Всё» = sm-ключ + четыре индексных множества, которые его индексируют
        assert by_id[G.STATE_ALL]["count"] == 5

    @pytest.mark.parametrize("params", [{"channel": "нет-такого-логина"}, {"user": "@nick"}, {"channel": "a" * 65}])
    async def test_invalid_scope_rejected(self, client, test_user_cookie, admin_auth_mock, params):
        stack = make_stack()

        with overrides(admin_api.cache_stats, stack):
            resp = await client.get(STATS, params=params, cookies=test_user_cookie)

        assert resp.status_code == 422

    async def test_redis_unavailable(self, client, test_user_cookie, admin_auth_mock):
        class DownRedis(FakeRedis):
            async def scan_iter(self, match=None, count=None):
                raise RedisError("connection lost")
                yield  # unreachable: превращает метод в асинхронный генератор

        with overrides(admin_api.cache_stats, make_stack(redis_cls=DownRedis)):
            resp = await client.get(STATS, cookies=test_user_cookie)

        assert resp.status_code == 503


class TestReset:
    async def test_missing_scope_rejected_before_any_deletion(self, client, test_user_cookie, admin_auth_mock):
        stack = make_stack()

        with overrides(admin_api.cache_reset_selected, stack):
            resp = await client.post(RESET, json={"groups": [G.STATE_CHANNEL, G.WEB_CACHE]}, cookies=test_user_cookie)

        assert resp.status_code == 400
        assert "логин канала" in resp.json()["detail"]
        assert set(RESETTABLE) <= set(stack[0].values)  # до удаления дело не дошло

    @pytest.mark.parametrize("body", [{"groups": ["nope"]}, {"groups": []}, {"groups": [G.STATE_ALL], "user": "@nick"}])
    async def test_invalid_body_rejected(self, client, test_user_cookie, admin_auth_mock, body):
        with overrides(admin_api.cache_reset_selected, make_stack()):
            resp = await client.post(RESET, json=body, cookies=test_user_cookie)

        assert resp.status_code == 422

    async def test_resets_selected_groups_in_request_order(self, client, test_user_cookie, admin_auth_mock):
        stack = make_stack()
        await stack[1].set_state("v", channel="chan", user=5, command="bite")

        with overrides(admin_api.cache_reset_selected, stack):
            resp = await client.post(
                RESET,
                json={"groups": [G.STATE_CHANNEL, G.USER_LIST], "channel": "Chan", "user": None},
                cookies=test_user_cookie,
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["title"] == "Кэш сброшен"
        assert [(item["id"], item["deleted"]) for item in data["results"]] == [
            (G.STATE_CHANNEL, 1),
            (G.USER_LIST, 2),
        ]
        assert data["message"] == "Стейт команд — по каналу: 1 · Активные зрители (UserListManager): 2"
        assert data["total"] == 3
        assert "sm:chan:bite:5:default" not in stack[0].values
        assert stack[2].active == 0
        assert set(RESETTABLE) <= set(stack[0].values)  # группы не выбирали — не тронуты

    async def test_data_and_registries_survive_state_all(self, client, test_user_cookie, admin_auth_mock):
        stack = make_stack()
        await stack[1].set_state("v", channel="chan", user=5, command="bite")

        with overrides(admin_api.cache_reset_selected, stack):
            resp = await client.post(RESET, json={"groups": [G.STATE_ALL]}, cookies=test_user_cookie)

        assert resp.status_code == 200
        assert resp.json()["total"] == 1
        assert set(UNTOUCHABLE) <= set(stack[0].values)

    async def test_redis_unavailable(self, client, test_user_cookie, admin_auth_mock, monkeypatch):
        stack = make_stack()
        await stack[1].set_state("v", channel="chan", user=5, command="bite")

        def down(*args, **kwargs):
            raise RedisError("connection lost")

        monkeypatch.setattr(stack[0], "pipeline", down)

        with overrides(admin_api.cache_reset_selected, stack):
            resp = await client.post(
                RESET, json={"groups": [G.STATE_CHANNEL], "channel": "chan"}, cookies=test_user_cookie
            )

        assert resp.status_code == 503
