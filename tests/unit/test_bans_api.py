# ruff: noqa: S101, ARG001, ARG002

"""API банов (routers/api/bans.py) поверх настоящего BanService и БД: кто что видит и кто что может
выдать/снять — стример управляет только банами своего канала, штат сервиса — ещё и global-банами;
предохранители выдачи (боты, самобан, штат без доступа к сайту, лимит)."""

import inspect
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from database.models import Ban
from routers.api.bans import create_ban, list_bans, revoke_ban
from schemas.enums import VIEWER_BAN_FEATURES, BanFeature, BanScope
from services.bans import BanService
from services.cache import Cache
from tests.unit.fixtures.fake_redis import FakeRedis, session_factory
from tests.unit.test_user_api import provide_overrides

ENDPOINT = "/api/bans"
OWN_CHANNEL = "123456"  # twitch_id фикстуры test_user
MODERATOR = "fufigg"
ADMIN = "quantum075"
VIEWER_FEATURES = sorted(feature.value for feature in VIEWER_BAN_FEATURES)


def _twitch_user(twitch_id: int | str = 777, login: str = "vasya", name: str = "Vasya") -> SimpleNamespace:
    return SimpleNamespace(id=twitch_id, login=login, display_name=name)


class Bans:
    """Настоящий BanService на тестовой базе: запрос проходит весь путь до таблицы ``bans``."""

    def __init__(self, db_session) -> None:
        self.cache = Cache(FakeRedis())
        self.service = BanService(db_session_factory=session_factory(db_session), cache=self.cache)
        self.twitch = SimpleNamespace(get_bot_user_by_login=AsyncMock(return_value=_twitch_user()))

    async def issue(self, *, target: str = "troll", scope: BanScope = BanScope.CHANNEL, **fields) -> Ban:
        values = {
            "target_twitch_id": f"id-{target}",
            "target_login": target,
            "target_name": target.title(),
            "features": [BanFeature.CHAT_BOT],
            "scope": scope,
            "channel_twitch_id": OWN_CHANNEL if scope == BanScope.CHANNEL else None,
            "channel_login": "test_user" if scope == BanScope.CHANNEL else None,
            "created_by_twitch_id": "1",
            "created_by_login": "someone",
            "created_by_role": "streamer",
        }
        return await self.service.issue(**{**values, **fields})

    @contextmanager
    def installed(self, route) -> Generator[None, None, None]:
        """Подменить Provide-зависимости роута теми, что у него есть (у list/revoke нет twitch)."""
        fakes = {"bans_service": self.service, "twitch": self.twitch, "cache": self.cache}
        names = inspect.signature(route).parameters
        with provide_overrides(route, {name: fake for name, fake in fakes.items() if name in names}):
            yield


async def _seeded(db_session) -> tuple[Bans, dict[str, Ban]]:
    world = Bans(db_session)
    bans = {
        "own": await world.issue(),
        "foreign": await world.issue(target="stranger", channel_twitch_id="555", channel_login="other"),
        "global": await world.issue(
            target="griefer", scope=BanScope.GLOBAL, created_by_login=MODERATOR, created_by_role="moderator"
        ),
    }
    return world, bans


async def _ban_ids(db_session) -> set[int]:
    return set((await db_session.execute(select(Ban.id))).scalars().all())


async def _make_staff(db_session, test_user, login: str) -> None:
    test_user.login_name = login
    await db_session.commit()


# ── Авторизация ─────────────────────────────────────────────────────────────


async def test_requires_session(client, db_session):
    assert (await client.get(ENDPOINT)).status_code == 401
    assert (await client.post(ENDPOINT, json={"login": "vasya"})).status_code == 401
    assert (await client.request("DELETE", f"{ENDPOINT}/1")).status_code == 401


# ── GET /api/bans ───────────────────────────────────────────────────────────


async def test_streamer_sees_and_manages_only_own_channel_bans(client, user_auth_mock, db_session):
    """Стримеру недоступны ни чужие канальные баны, ни глобальные: панель банов показывает только его канал."""
    world, bans = await _seeded(db_session)

    with world.installed(list_bans):
        resp = await client.get(ENDPOINT)

    assert resp.status_code == 200
    body = resp.json()
    assert body["staff"] is False
    assert body["my_channel_twitch_id"] == OWN_CHANNEL
    assert body["my_channel_login"] == "test_user"
    assert [(ban["id"], ban["can_manage"]) for ban in body["bans"]] == [(bans["own"].id, True)]


async def test_staff_sees_all_bans_and_manages_global_and_own(client, user_auth_mock, test_user, db_session):
    """Штат видит всю картину, но канальные баны чужих каналов для него только для чтения."""
    await _make_staff(db_session, test_user, MODERATOR)
    world, bans = await _seeded(db_session)

    with world.installed(list_bans):
        body = (await client.get(ENDPOINT)).json()

    assert body["staff"] is True
    assert {ban["id"]: ban["can_manage"] for ban in body["bans"]} == {
        bans["own"].id: True,
        bans["foreign"].id: False,
        bans["global"].id: True,
    }


async def test_expired_bans_stay_in_the_list(client, user_auth_mock, db_session):
    """Истёкший бан больше не действует, но строка видна — её можно удалить."""
    world = Bans(db_session)
    expired = await world.issue(expires_at=datetime(2000, 1, 1))

    with world.installed(list_bans):
        body = (await client.get(ENDPOINT)).json()

    assert [ban["id"] for ban in body["bans"]] == [expired.id]


# ── POST /api/bans ──────────────────────────────────────────────────────────


class TestCreate:
    async def test_channel_ban_defaults_and_audit(self, client, user_auth_mock, db_session):
        """Канальный бан без фич ограничивает все зрительские фичи и записывает, кто его выдал."""
        world = Bans(db_session)

        with world.installed(create_ban):
            resp = await client.post(ENDPOINT, json={"login": "Vasya"})

        assert resp.status_code == 200, resp.text
        ban = resp.json()["ban"]
        assert ban["scope"] == "channel"
        assert ban["features"] == VIEWER_FEATURES
        assert (ban["channel_twitch_id"], ban["channel_login"]) == (OWN_CHANNEL, "test_user")
        assert (ban["created_by_login"], ban["created_by_role"]) == ("test_user", "streamer")
        assert (ban["target_twitch_id"], ban["target_login"], ban["target_name"]) == ("777", "vasya", "Vasya")
        assert ban["can_manage"] is True
        world.twitch.get_bot_user_by_login.assert_awaited_once_with("Vasya")
        assert await _ban_ids(db_session) == {ban["id"]}

    async def test_channel_ban_never_restricts_site(self, client, user_auth_mock, db_session):
        world = Bans(db_session)

        with world.installed(create_ban):
            resp = await client.post(ENDPOINT, json={"login": "Vasya", "features": ["site", "tts"]})

        assert resp.status_code == 200
        assert resp.json()["ban"]["features"] == ["tts"]

    async def test_global_ban_is_staff_only(self, client, user_auth_mock, db_session):
        world = Bans(db_session)

        with world.installed(create_ban):
            resp = await client.post(ENDPOINT, json={"login": "Vasya", "scope": "global", "features": ["site"]})

        assert resp.status_code == 403
        world.twitch.get_bot_user_by_login.assert_not_awaited()
        assert await _ban_ids(db_session) == set()

    @pytest.mark.parametrize(("login", "expected_role"), [(MODERATOR, "moderator"), (ADMIN, "admin")])
    async def test_staff_issues_global_bans(self, client, user_auth_mock, test_user, db_session, login, expected_role):
        await _make_staff(db_session, test_user, login)
        world = Bans(db_session)

        with world.installed(create_ban):
            resp = await client.post(
                ENDPOINT,
                json={"login": "Vasya", "scope": "global", "features": ["site", "chat_bot"], "reason": "спам"},
            )

        assert resp.status_code == 200, resp.text
        ban = resp.json()["ban"]
        assert ban["scope"] == "global"
        assert ban["features"] == ["chat_bot", "site"]
        assert ban["channel_twitch_id"] is None
        assert ban["created_by_role"] == expected_role
        assert ban["reason"] == "спам"

    async def test_global_ban_needs_explicit_features(self, client, user_auth_mock, test_user, db_session):
        """У глобального бана нет «дефолтных» фич: блокировать всё скопом можно только осознанно."""
        await _make_staff(db_session, test_user, MODERATOR)
        world = Bans(db_session)

        with world.installed(create_ban):
            resp = await client.post(ENDPOINT, json={"login": "Vasya", "scope": "global"})

        assert resp.status_code == 422
        assert await _ban_ids(db_session) == set()

    async def test_site_cannot_be_taken_from_service_staff(self, client, user_auth_mock, test_user, db_session):
        """Забаненный по сайту модератор потерял бы и управление банами: сайт ему не закрывают."""
        await _make_staff(db_session, test_user, ADMIN)
        world = Bans(db_session)
        world.twitch.get_bot_user_by_login.return_value = _twitch_user(42, MODERATOR, "Fufigg")

        with world.installed(create_ban):
            blocked = await client.post(ENDPOINT, json={"login": MODERATOR, "scope": "global", "features": ["site"]})
            allowed = await client.post(
                ENDPOINT, json={"login": MODERATOR, "scope": "global", "features": ["chat_bot"]}
            )

        assert blocked.status_code == 403
        assert allowed.status_code == 200

    @pytest.mark.parametrize("login", ["nightbot", "@NightBot", "  StreamElements  "])
    async def test_bots_cannot_be_banned(self, client, user_auth_mock, db_session, login):
        """Бот в канале — инструмент стримера; бан по логину из KNOWN_BOTS не доходит до Twitch."""
        world = Bans(db_session)

        with world.installed(create_ban):
            resp = await client.post(ENDPOINT, json={"login": login})

        assert resp.status_code == 400
        world.twitch.get_bot_user_by_login.assert_not_awaited()

    async def test_unknown_twitch_login_is_404(self, client, user_auth_mock, db_session):
        world = Bans(db_session)
        world.twitch.get_bot_user_by_login.return_value = None

        with world.installed(create_ban):
            resp = await client.post(ENDPOINT, json={"login": "nobody"})

        assert resp.status_code == 404
        assert await _ban_ids(db_session) == set()

    async def test_self_ban_is_400(self, client, user_auth_mock, db_session):
        world = Bans(db_session)
        world.twitch.get_bot_user_by_login.return_value = _twitch_user(OWN_CHANNEL, "test_user", "Test")

        with world.installed(create_ban):
            resp = await client.post(ENDPOINT, json={"login": "test_user"})

        assert resp.status_code == 400
        assert await _ban_ids(db_session) == set()

    async def test_expiry_is_stored_in_utc(self, client, user_auth_mock, db_session):
        """Панель шлёт ISO с таймзоной; в БД лежит naive-UTC (to_naive_utc)."""
        world = Bans(db_session)

        with world.installed(create_ban):
            resp = await client.post(ENDPOINT, json={"login": "Vasya", "expires_at": "2100-01-01T03:00:00+03:00"})

        assert resp.status_code == 200
        assert resp.json()["ban"]["expires_at"] == "2100-01-01T00:00:00"

    async def test_rate_limit(self, client, user_auth_mock, db_session):
        """Каждый POST резолвит логин через Helix от общего bot-токена — не больше 10 банов в минуту."""
        world = Bans(db_session)

        with world.installed(create_ban):
            statuses = [(await client.post(ENDPOINT, json={"login": "Vasya"})).status_code for _ in range(10)]
            limited = await client.post(ENDPOINT, json={"login": "Vasya"})

        assert statuses == [200] * 10
        assert limited.status_code == 429
        assert world.twitch.get_bot_user_by_login.await_count == 10


# ── DELETE /api/bans/{ban_id} ───────────────────────────────────────────────


class TestRevoke:
    async def test_unknown_ban_is_404(self, client, user_auth_mock, db_session):
        with Bans(db_session).installed(revoke_ban):
            resp = await client.request("DELETE", f"{ENDPOINT}/999999")

        assert resp.status_code == 404

    async def test_streamer_revokes_own_channel_ban(self, client, user_auth_mock, db_session):
        world, bans = await _seeded(db_session)

        with world.installed(revoke_ban):
            resp = await client.request("DELETE", f"{ENDPOINT}/{bans['own'].id}")

        assert resp.status_code == 200
        assert resp.json()["id"] == bans["own"].id
        assert resp.json()["can_manage"] is True
        assert bans["own"].id not in await _ban_ids(db_session)

    @pytest.mark.parametrize("key", ["foreign", "global"])
    async def test_streamer_cannot_revoke_bans_outside_their_channel(self, client, user_auth_mock, db_session, key):
        world, bans = await _seeded(db_session)
        before = await _ban_ids(db_session)

        with world.installed(revoke_ban):
            resp = await client.request("DELETE", f"{ENDPOINT}/{bans[key].id}")

        assert resp.status_code == 403
        assert await _ban_ids(db_session) == before

    async def test_staff_revokes_global_and_own_but_not_foreign_channel_bans(
        self, client, user_auth_mock, test_user, db_session
    ):
        """Канальный бан чужого канала — дело владельца канала: штат его не снимает."""
        await _make_staff(db_session, test_user, MODERATOR)
        world, bans = await _seeded(db_session)

        with world.installed(revoke_ban):
            statuses = {
                key: (await client.request("DELETE", f"{ENDPOINT}/{bans[key].id}")).status_code
                for key in ("global", "own", "foreign")
            }

        assert statuses == {"global": 200, "own": 200, "foreign": 403}
        assert await _ban_ids(db_session) == {bans["foreign"].id}

    async def test_expired_ban_can_be_removed(self, client, user_auth_mock, db_session):
        world = Bans(db_session)
        expired = await world.issue(expires_at=datetime(2000, 1, 1))

        with world.installed(revoke_ban):
            resp = await client.request("DELETE", f"{ENDPOINT}/{expired.id}")

        assert resp.status_code == 200
        assert await _ban_ids(db_session) == set()
