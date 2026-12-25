# ruff: noqa: S101, ARG001, ARG002

"""EventSub-подписки оверлеев (routers/api/user/eventsub.py): создание и удаление по
``X-Overlay-Secret``; heartbeat-запись в Redis, по которой cleanup-job снимает подписки."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from routers.api.user.eventsub import (
    OVERLAY_EVENTSUB_TTL_S,
    REDIS_KEY_PREFIX,
    REDIS_USERS_SET,
    create_eventsub_subscriptions,
    delete_eventsub_subscriptions,
)
from services.cache import Cache
from tests.unit.fixtures.fake_redis import FakeRedis
from tests.unit.test_user_api import provide_overrides
from utils.overlay_secret import compute_legacy_overlay_secret

ENDPOINT = "/api/user/eventsub"
CHANNEL_ID = 123456
OWN_SECRET_HEADERS = {
    "X-Overlay-Secret": str(compute_legacy_overlay_secret("test_user"))
}  # test_user без overlay_secret
FOLLOW, SUBSCRIBE, RESUB, RAID = (
    "channel.follow",
    "channel.subscribe",
    "channel.subscription.message",
    "channel.raid",
)
ALL_TYPES = [FOLLOW, SUBSCRIBE, RESUB, RAID]
HEARTBEAT_KEY = f"cache:{REDIS_KEY_PREFIX}{CHANNEL_ID}"
USERS_KEY = f"cache:{REDIS_USERS_SET}"


def _subscription(sub_type: str, broadcaster_id: str, *, to_broadcaster: bool = False) -> SimpleNamespace:
    """Подписка из Twitch get_subscriptions; у raid условие — to_broadcaster_user_id."""
    condition = (
        {"to_broadcaster_user_id": broadcaster_id} if to_broadcaster else {"broadcaster_user_id": broadcaster_id}
    )
    return SimpleNamespace(type=sub_type, condition=condition)


def _twitch(existing: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        get_subscriptions=AsyncMock(return_value=existing or []),
        subscribe_follow=AsyncMock(),
        subscribe_subscribe=AsyncMock(),
        subscribe_subscription_message=AsyncMock(),
        subscribe_raid=AsyncMock(),
        unsubscribe_by_type=AsyncMock(),
    )


def _cache() -> tuple[Cache, FakeRedis]:
    redis = FakeRedis()
    return Cache(redis), redis


def _channel_of(mock: AsyncMock) -> str:
    return mock.await_args.args[0].twitch_id


class TestCreate:
    async def test_requires_secret_header(self, client, test_user):
        resp = await client.post(ENDPOINT, json={"channel_id": CHANNEL_ID, "types": [FOLLOW]})

        assert resp.status_code == 401

    async def test_wrong_secret_is_403(self, client, test_user):
        resp = await client.post(
            ENDPOINT, json={"channel_id": CHANNEL_ID, "types": [FOLLOW]}, headers={"X-Overlay-Secret": str(uuid4())}
        )

        assert resp.status_code == 403

    async def test_unknown_channel_is_404(self, client, test_user):
        resp = await client.post(ENDPOINT, json={"channel_id": 999, "types": [FOLLOW]}, headers=OWN_SECRET_HEADERS)

        assert resp.status_code == 404

    async def test_unsupported_type_is_400_before_touching_twitch(self, client, test_user):
        twitch = _twitch()
        cache, _ = _cache()

        with provide_overrides(create_eventsub_subscriptions, {"twitch": twitch, "cache": cache}):
            resp = await client.post(
                ENDPOINT, json={"channel_id": CHANNEL_ID, "types": ["channel.update"]}, headers=OWN_SECRET_HEADERS
            )

        assert resp.status_code == 400
        twitch.get_subscriptions.assert_not_awaited()

    @pytest.mark.parametrize("types", [[], ["channel.follow", "channel.update"]])
    async def test_empty_or_mixed_type_list_is_rejected(self, client, test_user, types):
        """Один неподдерживаемый тип в списке бракует запрос целиком: частичная подписка не остаётся."""
        twitch = _twitch()
        cache, redis = _cache()

        with provide_overrides(create_eventsub_subscriptions, {"twitch": twitch, "cache": cache}):
            resp = await client.post(
                ENDPOINT, json={"channel_id": CHANNEL_ID, "types": types}, headers=OWN_SECRET_HEADERS
            )

        assert resp.status_code == (422 if not types else 400)
        twitch.get_subscriptions.assert_not_awaited()
        assert HEARTBEAT_KEY not in redis.values

    async def test_creates_only_missing_subscriptions_and_remembers_heartbeat(self, client, test_user):
        """Оформленные подписки не дублируются (чужие каналы не в счёт; у raid другой ключ условия),
        heartbeat канала и список каналов с оверлеями уходят в Redis с TTL."""
        twitch = _twitch(
            existing=[
                _subscription(FOLLOW, str(CHANNEL_ID)),
                _subscription(SUBSCRIBE, "999"),
                _subscription(RAID, str(CHANNEL_ID), to_broadcaster=True),
            ]
        )
        cache, redis = _cache()

        with provide_overrides(create_eventsub_subscriptions, {"twitch": twitch, "cache": cache}):
            resp = await client.post(
                ENDPOINT, json={"channel_id": CHANNEL_ID, "types": ALL_TYPES}, headers=OWN_SECRET_HEADERS
            )

        assert resp.status_code == 200
        assert resp.json()["created"] == [SUBSCRIBE, RESUB]
        assert set(resp.json()["existing"]) == {FOLLOW, RAID}
        assert resp.json()["errors"] == []
        twitch.subscribe_follow.assert_not_awaited()
        twitch.subscribe_raid.assert_not_awaited()
        assert _channel_of(twitch.subscribe_subscribe) == str(CHANNEL_ID)
        assert _channel_of(twitch.subscribe_subscription_message) == str(CHANNEL_ID)

        assert json.loads(redis.values[HEARTBEAT_KEY]) == ALL_TYPES
        assert redis.ttls[HEARTBEAT_KEY] == OVERLAY_EVENTSUB_TTL_S
        assert redis.sets[USERS_KEY] == {str(CHANNEL_ID)}
        assert redis.ttls[USERS_KEY] == 24 * 60 * 60

    async def test_other_overlay_channels_are_kept_in_users_set(self, client, test_user):
        twitch = _twitch()
        cache, redis = _cache()
        await cache.set_set(REDIS_USERS_SET, {"555"}, ttl=60)

        with provide_overrides(create_eventsub_subscriptions, {"twitch": twitch, "cache": cache}):
            resp = await client.post(
                ENDPOINT, json={"channel_id": CHANNEL_ID, "types": [FOLLOW]}, headers=OWN_SECRET_HEADERS
            )

        assert resp.status_code == 200
        assert redis.sets[USERS_KEY] == {"555", str(CHANNEL_ID)}

    async def test_failed_subscription_is_reported_but_others_are_created(self, client, test_user):
        twitch = _twitch()
        twitch.subscribe_subscribe.side_effect = RuntimeError("helix down")
        cache, _ = _cache()

        with provide_overrides(create_eventsub_subscriptions, {"twitch": twitch, "cache": cache}):
            resp = await client.post(
                ENDPOINT, json={"channel_id": CHANNEL_ID, "types": ALL_TYPES}, headers=OWN_SECRET_HEADERS
            )

        assert resp.status_code == 200
        assert resp.json()["created"] == [FOLLOW, RESUB, RAID]
        assert resp.json()["errors"] == [{"type": SUBSCRIBE, "error": "helix down"}]


def _delete(client, types: list[str], *, channel_id: int = CHANNEL_ID, headers: dict = OWN_SECRET_HEADERS):
    # httpx не принимает тело в delete(): DELETE с JSON уходит через request().
    return client.request("DELETE", ENDPOINT, json={"channel_id": channel_id, "types": types}, headers=headers)


class TestDelete:
    async def test_requires_secret_header(self, client, test_user):
        resp = await _delete(client, [FOLLOW], headers={})  # {} — без заголовка с секретом

        assert resp.status_code == 401

    async def test_wrong_secret_is_403(self, client, test_user):
        resp = await _delete(client, [FOLLOW], headers={"X-Overlay-Secret": str(uuid4())})

        assert resp.status_code == 403

    async def test_unknown_channel_is_404(self, client, test_user):
        resp = await _delete(client, [FOLLOW], channel_id=999)

        assert resp.status_code == 404

    async def test_removes_requested_subscriptions_and_heartbeat(self, client, test_user):
        """Снимаются только перечисленные типы; heartbeat канала удаляется — cleanup-job канал забывает."""
        twitch = _twitch()
        cache, redis = _cache()
        await cache.set_str(f"{REDIS_KEY_PREFIX}{CHANNEL_ID}", json.dumps(ALL_TYPES), ttl=OVERLAY_EVENTSUB_TTL_S)

        with provide_overrides(delete_eventsub_subscriptions, {"twitch": twitch, "cache": cache}):
            resp = await _delete(client, [FOLLOW, RAID])

        assert resp.status_code == 200
        assert resp.json() == {"deleted": [FOLLOW, RAID], "errors": []}
        assert [c.args[1] for c in twitch.unsubscribe_by_type.await_args_list] == [FOLLOW, RAID]
        assert all(c.args[0].twitch_id == str(CHANNEL_ID) for c in twitch.unsubscribe_by_type.await_args_list)
        assert HEARTBEAT_KEY not in redis.values

    async def test_raid_stays_when_shoutout_on_raid_uses_it(self, client, test_user, db_session):
        """Подписка raid принадлежит авто-шаутауту: оверлей её не снимает, пока фича включена."""
        test_user.settings.enable_shoutout_on_raid = True
        await db_session.commit()
        twitch = _twitch()
        cache, _ = _cache()

        with provide_overrides(delete_eventsub_subscriptions, {"twitch": twitch, "cache": cache}):
            resp = await _delete(client, [FOLLOW, RAID])

        assert resp.status_code == 200
        assert resp.json() == {"deleted": [FOLLOW], "errors": []}
        twitch.unsubscribe_by_type.assert_awaited_once()
        assert twitch.unsubscribe_by_type.await_args.args[1] == FOLLOW

    async def test_unsupported_type_is_reported_as_error(self, client, test_user):
        twitch = _twitch()
        cache, _ = _cache()

        with provide_overrides(delete_eventsub_subscriptions, {"twitch": twitch, "cache": cache}):
            resp = await _delete(client, ["channel.update", FOLLOW])

        assert resp.status_code == 200
        assert resp.json() == {"deleted": [FOLLOW], "errors": [{"type": "channel.update", "error": "Unsupported type"}]}
        twitch.unsubscribe_by_type.assert_awaited_once()
        assert twitch.unsubscribe_by_type.await_args.args[1] == FOLLOW

    async def test_failed_unsubscribe_is_reported(self, client, test_user):
        twitch = _twitch()
        twitch.unsubscribe_by_type.side_effect = [None, RuntimeError("helix down")]
        cache, _ = _cache()

        with provide_overrides(delete_eventsub_subscriptions, {"twitch": twitch, "cache": cache}):
            resp = await _delete(client, [FOLLOW, RAID])

        assert resp.status_code == 200
        assert resp.json() == {"deleted": [FOLLOW], "errors": [{"type": RAID, "error": "helix down"}]}
