# ruff: noqa: S101, PT011

"""События канала для оверлея (services/eventsub/stream_events.py) и загрузка пользователя
канала (services/eventsub/users.py)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.eventsub.stream_events import StreamEventsService
from services.eventsub.users import load_user
from tests.unit.fixtures.eventsub import BROADCASTER_ID, follow_payload, resub_payload, subscribe_payload
from tests.unit.fixtures.fake_redis import SessionCtx
from utils.enums import SSEChannel


def build_service() -> tuple[StreamEventsService, SimpleNamespace]:
    sse = SimpleNamespace(has_clients=AsyncMock(return_value=False), broadcast=AsyncMock())
    return StreamEventsService(sse), sse


def broadcasted(sse: SimpleNamespace) -> dict:
    args = sse.broadcast.await_args.args
    assert args[0] == BROADCASTER_ID
    assert args[1] == SSEChannel.TWITCH_EVENTS
    return json.loads(args[2])


# ── follow / sub / resub → SSE twitch_events ─────────────────────────────────


async def test_follow_broadcasts_to_overlay():
    service, sse = build_service()
    sse.has_clients.return_value = True

    await service.handle_follow(follow_payload("nick"))

    assert broadcasted(sse) == {"type": "follow", "user": "nick"}


async def test_follow_without_clients_is_quiet():
    service, sse = build_service()

    await service.handle_follow(follow_payload())

    sse.broadcast.assert_not_awaited()


async def test_subscribe_broadcasts_tier_and_gift():
    service, sse = build_service()
    sse.has_clients.return_value = True

    await service.handle_subscribe(subscribe_payload())

    assert broadcasted(sse) == {"type": "sub", "user": "subber", "tier": "1000", "gift": False}


async def test_resub_broadcasts_months():
    service, sse = build_service()
    sse.has_clients.return_value = True

    await service.handle_subscription_message(resub_payload())

    assert broadcasted(sse) == {"type": "resub", "user": "subber", "months": 7}


# ── load_user (настоящей БД из фикстур) ──────────────────────────────────────


async def test_get_user_by_twitch_id(db_session, test_user):
    user = await load_user(lambda: SessionCtx(db_session), int(test_user.twitch_id))

    assert user.id == test_user.id


async def test_get_user_by_login_case_insensitive(db_session, test_user):
    user = await load_user(lambda: SessionCtx(db_session), test_user.login_name.upper())

    assert user.id == test_user.id


async def test_get_user_not_found_raises(db_session):
    with pytest.raises(Exception, match="User not found"):
        await load_user(lambda: SessionCtx(db_session), "ghost_user")


async def test_get_user_validation_errors():
    with pytest.raises(ValueError):
        await load_user(None, "")
    with pytest.raises(ValueError):
        await load_user(None, None)
