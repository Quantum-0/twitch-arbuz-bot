# ruff: noqa: S101, ARG001, ARG002

"""Публичная статистика трусов (routers/api/pants.py): рейтинги, последние передачи, суммы по каналу
и сервису, каталог каналов и «мои» передачи — параметры → PantsService, форма ответа, 404/401."""

from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from database.models import User
from routers.api.pants import (
    channel_recent,
    channel_top,
    channel_totals,
    channels,
    global_top,
    global_totals,
    me,
    me_channels,
)
from tests.unit.test_pants_service import add_site_user
from tests.unit.test_user_api import provide_overrides
from utils.pants import PantsStyle

API = "/api/pants"
CHANNEL_ID = 123456  # twitch_id фикстуры test_user
OTHER_CHANNEL_ID = 555
TRANSFER = SimpleNamespace(
    target_login="streamer",
    target_display_name="Streamer",
    winner_login="viewer",
    winner_display_name="Viewer",
    style=PantsStyle(color=1, adj=1, noun=1),
    participants_count=2,
    created_at=datetime(2026, 12, 20, 12, 0),
)
TRANSFER_JSON = {
    "target_login": "streamer",
    "target_display_name": "Streamer",
    "winner_login": "viewer",
    "winner_display_name": "Viewer",
    "style": PantsStyle(color=1, adj=1, noun=1).title(),
    "participants_count": 2,
    "created_at": "2026-12-20T12:00:00",
}
TOP_ENTRY = {"login": "viewer", "display_name": "Viewer", "count": 7}
ROUTES = (channel_recent, channel_top, channel_totals, channels, global_top, global_totals, me, me_channels)


class Pants:
    """Фейк PantsService с ответами по умолчанию; тесты меняют нужные."""

    def __init__(self) -> None:
        self.top = AsyncMock(return_value=[SimpleNamespace(login="viewer", display_name="Viewer", count=7)])
        self.recent = AsyncMock(return_value=[TRANSFER])
        self.total = AsyncMock(side_effect=_total)
        self.channels_stats = AsyncMock(
            return_value=[
                SimpleNamespace(channel_id=CHANNEL_ID, total=9, last_30d=3),
                SimpleNamespace(channel_id=OTHER_CHANNEL_ID, total=5, last_30d=1),
            ]
        )
        self.me_recent = AsyncMock(return_value=[TRANSFER])
        self.me_self_wins = AsyncMock(return_value=1)
        self.me_top_channels = AsyncMock(side_effect=lambda **kwargs: ME_TOP[kwargs["side"]])


ME_TOP = {"won": [(CHANNEL_ID, 5), (OTHER_CHANNEL_ID, 2)], "lost": [(OTHER_CHANNEL_ID, 2)]}


def _total(*, channel_id=None, since=None) -> int:
    """Суммы по журналу: канал за всё время / за месяц, сервис за всё время / за месяц."""
    if channel_id is not None:
        return 30 if since else 70
    return 30 if since else 100


@contextmanager
def installed(service: Pants) -> Generator[Pants, None, None]:
    """Подменить PantsService во всех роутах статистики (у каждого свой Provide[Container.pants])."""
    with ExitStack() as stack:
        for route in ROUTES:
            stack.enter_context(provide_overrides(route, {"pants": service}))
        yield service


@pytest.fixture
def other_channel(db_session) -> User:
    """Второй канал: в журнале есть, пользователя сайта нет — как удалённый аккаунт."""
    return add_site_user(db_session, OTHER_CHANNEL_ID, "deleted_channel")


async def test_channel_top_forwards_filters_and_resolves_login_case_insensitively(client, test_user):
    with installed(Pants()) as pants:
        resp = await client.get(f"{API}/channels/TEST_USER/top", params={"period": "90d", "kind": "lost", "limit": 5})

    assert resp.status_code == 200
    assert resp.json() == {"items": [TOP_ENTRY]}
    call = pants.top.await_args
    assert call.args == ()
    assert call.kwargs["kind"] == "lost"
    assert call.kwargs["channel_id"] == CHANNEL_ID
    assert call.kwargs["limit"] == 5
    assert (
        datetime.now(UTC).replace(tzinfo=None) - timedelta(days=91)
        < call.kwargs["since"]
        < datetime.now(UTC).replace(tzinfo=None) - timedelta(days=89)
    )


async def test_channel_top_defaults_to_all_time_when_period_is_all(client, test_user):
    with installed(Pants()) as pants:
        resp = await client.get(f"{API}/channels/test_user/top", params={"period": "all"})

    assert resp.status_code == 200
    assert pants.top.await_args.kwargs["since"] is None
    assert pants.top.await_args.kwargs["limit"] == 10


@pytest.mark.parametrize("login", ["nobody_here", "with-dash"])
async def test_channel_endpoints_return_404_for_unknown_or_malformed_login(client, login):
    with installed(Pants()) as pants:
        statuses = [
            (await client.get(f"{API}/channels/{login}/top")).status_code,
            (await client.get(f"{API}/channels/{login}/recent")).status_code,
            (await client.get(f"{API}/channels/{login}/totals")).status_code,
        ]

    assert statuses == [404, 404, 404]
    pants.top.assert_not_awaited()
    pants.recent.assert_not_awaited()
    pants.total.assert_not_awaited()


@pytest.mark.parametrize("params", [{"period": "week"}, {"kind": "gifted"}, {"limit": 0}, {"limit": 51}])
async def test_channel_top_validates_parameters(client, test_user, params):
    with installed(Pants()):
        resp = await client.get(f"{API}/channels/test_user/top", params=params)

    assert resp.status_code == 422


async def test_channel_recent_lists_latest_transfers(client, test_user):
    with installed(Pants()) as pants:
        resp = await client.get(f"{API}/channels/test_user/recent", params={"limit": 3})

    assert resp.status_code == 200
    assert resp.json() == {"items": [TRANSFER_JSON]}
    pants.recent.assert_awaited_once_with(channel_id=CHANNEL_ID, limit=3)


@pytest.mark.parametrize("limit", [0, 101])
async def test_channel_recent_limit_is_bounded(client, test_user, limit):
    with installed(Pants()):
        resp = await client.get(f"{API}/channels/test_user/recent", params={"limit": limit})

    assert resp.status_code == 422


async def test_channel_totals_reports_channel_and_service_sums(client, test_user):
    with installed(Pants()) as pants:
        resp = await client.get(f"{API}/channels/test_user/totals")

    assert resp.status_code == 200
    assert resp.json() == {"channel_total": 70, "channel_month": 30, "global_total": 100}
    all_time, month, service = pants.total.await_args_list
    assert all_time.kwargs == {"channel_id": CHANNEL_ID}
    # «За месяц» — скользящее окно в 30 дней от сейчас (naive UTC), а не календарный месяц
    now = datetime.now(UTC).replace(tzinfo=None)
    assert month.kwargs["channel_id"] == CHANNEL_ID
    assert now - timedelta(days=31) < month.kwargs["since"] < now - timedelta(days=29)
    assert service.kwargs == {}


async def test_global_top_and_totals_need_no_channel(client):
    with installed(Pants()) as pants:
        top = await client.get(f"{API}/global/top", params={"period": "all"})
        totals = await client.get(f"{API}/global/totals")

    assert top.status_code == 200
    assert top.json() == {"items": [TOP_ENTRY]}
    assert pants.top.await_args.kwargs["since"] is None
    assert "channel_id" not in pants.top.await_args.kwargs
    assert totals.status_code == 200
    assert totals.json() == {"total": 100, "month": 30}


async def test_channels_catalog_skips_channels_without_site_account(client, test_user, other_channel):
    with installed(Pants()) as pants:
        resp = await client.get(f"{API}/channels", params={"limit": 2})

    assert resp.status_code == 200
    assert resp.json() == {
        "items": [{"login": "test_user", "avatar_url": test_user.profile_image_url, "total": 9, "month": 3}]
    }
    pants.channels_stats.assert_awaited_once_with(limit=2)


async def test_channels_catalog_is_empty_without_transfers(client, test_user):
    with installed(Pants()) as pants:
        pants.channels_stats.return_value = []
        resp = await client.get(f"{API}/channels")

    assert resp.status_code == 200
    assert resp.json() == {"items": []}


class TestMe:
    async def test_requires_session(self, client, test_user):
        with installed(Pants()):
            statuses = [
                (await client.get(f"{API}/me")).status_code,
                (await client.get(f"{API}/me/channels")).status_code,
            ]

        assert statuses == [401, 401]

    async def test_transfers_are_split_by_outcome(self, client, user_auth_mock, test_user):
        with installed(Pants()) as pants:
            resp = await client.get(f"{API}/me")

        assert resp.status_code == 200
        assert resp.json() == {"won": [TRANSFER_JSON], "lost": [TRANSFER_JSON], "self_wins": 1}
        assert pants.me_recent.await_args_list[0].kwargs == {
            "chatter_twitch_id": CHANNEL_ID,
            "side": "won",
            "channel_id": None,
            "limit": 10,
        }
        assert pants.me_recent.await_args_list[1].kwargs["side"] == "lost"
        pants.me_self_wins.assert_awaited_once_with(chatter_twitch_id=CHANNEL_ID, channel_id=None)

    async def test_channel_filter_narrows_transfers(self, client, user_auth_mock, test_user):
        with installed(Pants()) as pants:
            resp = await client.get(f"{API}/me", params={"channel": "TEST_USER"})

        assert resp.status_code == 200
        assert all(call.kwargs["channel_id"] == CHANNEL_ID for call in pants.me_recent.await_args_list)
        assert pants.me_self_wins.await_args.kwargs["channel_id"] == CHANNEL_ID

    async def test_unknown_channel_filter_is_404(self, client, user_auth_mock, test_user):
        with installed(Pants()) as pants:
            resp = await client.get(f"{API}/me", params={"channel": "nobody_here"})

        assert resp.status_code == 404
        pants.me_recent.assert_not_awaited()

    async def test_top_channels_resolve_logins_and_avatars(self, client, user_auth_mock, test_user, other_channel):
        """Каналы без пользователя сайта (удалённый аккаунт) в «моих каналах» не показываются."""
        with installed(Pants()):
            resp = await client.get(f"{API}/me/channels")

        assert resp.status_code == 200
        assert resp.json() == {
            "won": [{"login": "test_user", "avatar_url": test_user.profile_image_url, "count": 5}],
            "lost": [],
        }
