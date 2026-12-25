# ruff: noqa: S101, ARG001, ARG002

"""Каталог стримеров (routers/api/user/streamers.py): публичный список — фильтры, сортировка,
онлайн-статус из Twitch с кэшем, публичный payload без внутренних полей."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from database.models import User
from routers.api.user.streamers import list_streamers
from services.cache import Cache
from tests.unit.fixtures.fake_redis import FakeRedis
from tests.unit.test_user_api import provide_overrides
from utils import streamers_sort

ENDPOINT = "/api/user/streamers"
PUBLIC_FIELDS = {"username", "avatar_url", "followers", "is_live", "role", "likes_count"}


class World:
    """Каталог без выходов в Twitch по умолчанию: никто не онлайн, кэш в памяти."""

    def __init__(self) -> None:
        self.redis = FakeRedis()
        self.twitch = SimpleNamespace(get_streams=AsyncMock(return_value={}))

    @property
    def cache(self) -> Cache:
        return Cache(self.redis)


@pytest.fixture(autouse=True)
def streamers_world():
    world = World()
    with provide_overrides(list_streamers, {"twitch": world.twitch, "cache": world.cache}):
        yield world


async def _streamer(
    db_session,
    login: str,
    twitch_id: str,
    *,
    followers: int = 10,
    chat_bot: bool = False,
    pants: bool = False,
) -> None:
    user = User(
        twitch_id=twitch_id,
        login_name=login,
        profile_image_url=f"https://example.com/{login}-300x300.png",
        followers_count=followers,
        access_token="test-access-token",
        refresh_token="test-refresh-token",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user, ["settings"])
    user.settings.enable_chat_bot = chat_bot
    user.settings.enable_pants = pants
    await db_session.commit()


async def _usernames(client, params: dict | None = None) -> set[str]:
    resp = await client.get(ENDPOINT, params=params)
    assert resp.status_code == 200, resp.text
    return {row["username"] for row in resp.json()}


async def test_open_to_anonymous_and_leaks_only_public_fields(client, test_user):
    """Каталог читает общий /streamers без входа: наружу — только публичные поля, без метрик скоринга."""
    resp = await client.get(ENDPOINT)

    assert resp.status_code == 200
    assert [row["username"] for row in resp.json()] == ["test_user"]
    row = resp.json()[0]
    assert set(row) == PUBLIC_FIELDS
    assert row["followers"] == 142
    assert row["likes_count"] == 0
    assert row["is_live"] is False
    assert row["role"] is None


@pytest.mark.parametrize(
    ("login", "fields", "expected_role"),
    [
        ("test_user", {}, None),
        ("test_user", {"in_beta_test": True}, "beta"),
        ("test_user", {"donated": 1}, "donater"),
        ("test_user", {"in_beta_test": True, "donated": 1}, "donater"),  # донат важнее беты
        ("quantum075", {"in_beta_test": True}, "dev"),
    ],
)
async def test_roles(client, test_user, db_session, login, fields, expected_role):
    test_user.login_name = login
    for name, value in fields.items():
        setattr(test_user, name, value)
    await db_session.commit()

    resp = await client.get(ENDPOINT)

    assert [row["role"] for row in resp.json()] == [expected_role]


async def test_online_status_comes_from_twitch_and_is_cached(client, test_user, streamers_world):
    streamers_world.twitch.get_streams.return_value = {"test_user": {"id": 1}}

    resp = await client.get(ENDPOINT)

    assert resp.json()[0]["is_live"] is True
    streamers_world.twitch.get_streams.assert_awaited_once_with(["test_user"])
    assert streamers_world.redis.sets["cache:online_streams"] == {"test_user"}
    assert streamers_world.redis.ttls["cache:online_streams"] == 300


async def test_cached_online_list_spares_twitch(client, test_user, streamers_world):
    await streamers_world.cache.set_set("online_streams", {"test_user"}, ttl=300)

    resp = await client.get(ENDPOINT)

    assert resp.json()[0]["is_live"] is True
    streamers_world.twitch.get_streams.assert_not_awaited()


async def test_streamers_with_few_followers_are_not_listed(client, test_user, db_session):
    await _streamer(db_session, "newcomer", "222", followers=2)

    assert await _usernames(client) == {"test_user"}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", {"with_bot"}),
        ("1", {"with_bot"}),
        ("yes", {"with_bot"}),
        ("on", {"with_bot"}),
        ("false", {"test_user"}),
        ("0", {"test_user"}),
        ("no", {"test_user"}),
        ("off", {"test_user"}),
        # Не распознано — фильтр не применяется.
        ("maybe", {"test_user", "with_bot"}),
        ("", {"test_user", "with_bot"}),
    ],
)
async def test_tristate_filters(client, test_user, db_session, value, expected):
    await _streamer(db_session, "with_bot", "222", chat_bot=True)

    assert await _usernames(client, {"f_bot": value}) == expected


async def test_filters_combine(client, test_user, db_session):
    await _streamer(db_session, "with_bot", "222", chat_bot=True, pants=True)
    test_user.settings.enable_pants = True
    await db_session.commit()

    assert await _usernames(client, {"f_pants": "true", "f_bot": "false"}) == {"test_user"}


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"sort": "followers"}, ["aaa_streamer", "test_user", "zzz_streamer"]),
        ({"sort": "followers", "order": "asc"}, ["zzz_streamer", "test_user", "aaa_streamer"]),
        ({"sort": "name", "order": "asc"}, ["aaa_streamer", "test_user", "zzz_streamer"]),
        ({"sort": "name", "order": "desc"}, ["zzz_streamer", "test_user", "aaa_streamer"]),
    ],
)
async def test_sort_and_order(client, test_user, db_session, params, expected):
    await _streamer(db_session, "aaa_streamer", "222", followers=500)  # test_user — 142
    await _streamer(db_session, "zzz_streamer", "333", followers=5)

    resp = await client.get(ENDPOINT, params=params)

    assert [row["username"] for row in resp.json()] == expected


async def test_unknown_sort_and_order_fall_back_to_defaults(client, test_user, db_session, monkeypatch):
    """Опечатка в параметре не роняет каталог: порядок тот же, что с параметрами по умолчанию.
    Джиттер рекомендаций (random в compute_streamer_score) зафиксирован — иначе порядок
    меняется от запроса к запросу."""
    monkeypatch.setattr(streamers_sort.random, "random", lambda: 0.5)
    await _streamer(db_session, "aaa_streamer", "222", followers=500)
    await _streamer(db_session, "zzz_streamer", "333", followers=5)

    default = (await client.get(ENDPOINT, params={"sort": "recommended"})).json()
    typo = (await client.get(ENDPOINT, params={"sort": "bogus", "order": "sideways"})).json()

    expected = ["aaa_streamer", "test_user", "zzz_streamer"]  # по числу подписчиков
    assert [row["username"] for row in default] == expected
    assert [row["username"] for row in typo] == expected
