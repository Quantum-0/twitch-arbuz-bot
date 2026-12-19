# ruff: noqa: S101, SLF001

"""Тесты рейда в канал (services/eventsub/raids.py): событие для оверлея и авто-shoutout
рейдера с очередью на кулдаунах Twitch."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from twitchAPI.type import TwitchAPIException

from services.eventsub.raids import RaidService
from tests.unit.fixtures.eventsub import (
    BROADCASTER_ID,
    CD_KEY,
    TARGET_KEY,
    FakeCache,
    SequencedCdCache,
    build_raids,
    build_user,
    drain,
    raid_payload,
    settle,
    shoutout_result,
)
from twitch.client.twitch import ShoutoutStatus
from utils.enums import SSEChannel

# ── handle_raid ──────────────────────────────────────────────────────────────


async def test_raid_with_shoutout_enabled_shoutouts():
    service, twitch, _ = build_raids(user=build_user(settings=SimpleNamespace(enable_shoutout_on_raid=True)))

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout)

    twitch.shoutout.assert_awaited_once()
    assert twitch.shoutout.await_args.kwargs["shoutout_to"] == "999"
    twitch.unsubscribe_raid.assert_not_awaited()


async def test_raid_with_shoutout_disabled_unsubscribes():
    service, twitch, _ = build_raids(user=build_user(settings=SimpleNamespace(enable_shoutout_on_raid=False)))

    await service.handle_raid(raid_payload())
    await settle(twitch.unsubscribe_raid)

    twitch.unsubscribe_raid.assert_awaited_once_with(subscription_id="sub-raid")
    twitch.shoutout.assert_not_awaited()


async def test_raid_broadcasts_event_to_overlay():
    service, _, sse = build_raids(user=build_user())
    sse.has_clients.return_value = True

    await service.handle_raid(raid_payload(viewers=42))

    args = sse.broadcast.await_args.args
    assert args[0] == BROADCASTER_ID
    assert args[1] == SSEChannel.TWITCH_EVENTS
    assert json.loads(args[2]) == {"type": "raid", "user": "raider", "count": 42}


# ── Авто-shoutout: кулдауны, очередь, статусы Twitch ─────────────────────────


def shoutout_user() -> SimpleNamespace:
    return build_user(settings=SimpleNamespace(enable_shoutout_on_raid=True))


async def test_raid_shoutout_not_moderator_disables_feature():
    service, twitch, _ = build_raids(user=shoutout_user())
    twitch.shoutout = AsyncMock(return_value=shoutout_result(ShoutoutStatus.NOT_MODERATOR, http_status=400))
    service._disable_shoutout_on_raid = AsyncMock()

    await service.handle_raid(raid_payload())
    await settle(service._disable_shoutout_on_raid)

    service._disable_shoutout_on_raid.assert_awaited_once_with(BROADCASTER_ID)
    twitch.unsubscribe_raid.assert_awaited_once_with(subscription_id="sub-raid")


async def test_raid_shoutout_not_streaming_live_warns_without_side_effects():
    service, twitch, _ = build_raids(user=shoutout_user())
    twitch.shoutout = AsyncMock(return_value=shoutout_result(ShoutoutStatus.NOT_LIVE, http_status=400))
    service._disable_shoutout_on_raid = AsyncMock()

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout)
    await drain()

    service._disable_shoutout_on_raid.assert_not_awaited()
    twitch.unsubscribe_raid.assert_not_awaited()


async def test_raid_shoutout_error_reraises():
    service, twitch, _ = build_raids()
    service._disable_shoutout_on_raid = AsyncMock()

    with pytest.raises(TwitchAPIException, match="500"):
        await service._finish_shoutout(
            shoutout_result(ShoutoutStatus.ERROR, http_status=500, message="boom"),
            user=build_user(),
            payload=raid_payload(),
        )

    service._disable_shoutout_on_raid.assert_not_awaited()
    twitch.unsubscribe_raid.assert_not_awaited()


async def test_raid_shoutout_success_writes_cooldown_keys():
    cache = FakeCache()
    service, twitch, _ = build_raids(cache=cache, user=shoutout_user())

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout)
    await drain()

    twitch.shoutout.assert_awaited_once()
    names = [call[0] for call in cache.set_calls]
    assert CD_KEY in names
    assert TARGET_KEY in names
    assert (TARGET_KEY, "999", 3600) in cache.set_calls
    assert any(name == CD_KEY and ttl == 120 for name, _, ttl in cache.set_calls)


async def test_raid_shoutout_same_target_skipped():
    cache = FakeCache({TARGET_KEY: "999"})
    service, twitch, _ = build_raids(cache=cache, user=shoutout_user())

    await service.handle_raid(raid_payload(from_id="999"))
    await asyncio.sleep(0.05)

    twitch.shoutout.assert_not_awaited()


async def test_raid_shoutout_same_target_status_remembered():
    cache = FakeCache()
    service, twitch, _ = build_raids(cache=cache, user=shoutout_user())
    twitch.shoutout = AsyncMock(return_value=shoutout_result(ShoutoutStatus.SAME_TARGET, http_status=429))

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout)
    await drain()

    assert (TARGET_KEY, "999", 3600) in cache.set_calls
    twitch.unsubscribe_raid.assert_not_awaited()


async def test_raid_shoutout_waits_own_cooldown_then_sends():
    cache = FakeCache({CD_KEY: str(time.time() + 0.05)})
    service, twitch, _ = build_raids(cache=cache, user=shoutout_user())

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout, ticks=100)
    await drain()

    twitch.shoutout.assert_awaited_once()
    assert service._shoutout_pending.get(BROADCASTER_ID, 0) == 0


async def test_raid_shoutout_queue_cap_drops():
    cache = FakeCache({CD_KEY: str(time.time() + 60)})
    service, twitch, _ = build_raids(cache=cache, user=shoutout_user())
    service._shoutout_pending[BROADCASTER_ID] = RaidService._SHOUTOUT_QUEUE_CAP

    await service.handle_raid(raid_payload())
    await asyncio.sleep(0.05)

    twitch.shoutout.assert_not_awaited()
    assert service._shoutout_pending[BROADCASTER_ID] == RaidService._SHOUTOUT_QUEUE_CAP


async def test_raid_shoutout_wait_too_long_drops():
    cache = FakeCache({CD_KEY: str(time.time() + 400)})
    service, twitch, _ = build_raids(cache=cache, user=shoutout_user())

    await service.handle_raid(raid_payload())
    await asyncio.sleep(0.05)

    twitch.shoutout.assert_not_awaited()


async def test_raid_shoutout_garbage_cooldown_value_sends():
    cache = FakeCache({CD_KEY: "garbage"})
    service, twitch, _ = build_raids(cache=cache, user=shoutout_user())

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout)

    twitch.shoutout.assert_awaited_once()


async def test_raid_shoutout_rate_limited_manual_retries_once():
    service, twitch, _ = build_raids(user=shoutout_user())
    twitch.shoutout = AsyncMock(
        side_effect=[
            shoutout_result(ShoutoutStatus.RATE_LIMITED, retry_at=time.time() + 0.05, http_status=429),
            shoutout_result(ShoutoutStatus.SUCCESS, http_status=204),
        ]
    )

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout, ticks=100)
    await asyncio.sleep(1.3)  # ретрай-окно: wait_s + запас 1.0с
    await drain(100)

    assert twitch.shoutout.await_count == 2
    twitch.unsubscribe_raid.assert_not_awaited()


async def test_raid_shoutout_rate_limited_same_target_hour_drops():
    service, twitch, _ = build_raids(user=shoutout_user())
    twitch.shoutout = AsyncMock(
        side_effect=[shoutout_result(ShoutoutStatus.RATE_LIMITED, retry_at=time.time() + 3600, http_status=429)]
    )

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout)
    await drain()

    assert twitch.shoutout.await_count == 1


async def test_raid_shoutout_rate_limited_no_reset_header_drops():
    service, twitch, _ = build_raids(user=shoutout_user())
    twitch.shoutout = AsyncMock(side_effect=[shoutout_result(ShoutoutStatus.RATE_LIMITED, http_status=429)])

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout)
    await drain()

    assert twitch.shoutout.await_count == 1


async def test_raid_shoutout_collision_waits_again_without_api_call():
    # Гонка: _wait_own_cooldown прочитал устаревший cd, но под локом cd уже свежий
    # (отправил другой ожидающий) — уходим в повторное ожидание без API-вызова.
    cache = SequencedCdCache([None, str(time.time() + 0.05)])
    service, twitch, _ = build_raids(cache=cache, user=shoutout_user())

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout, ticks=100)
    await drain()

    twitch.shoutout.assert_awaited_once()


async def test_raid_shoutout_rate_limited_retries_twice_then_succeeds():
    service, twitch, _ = build_raids(user=shoutout_user())
    twitch.shoutout = AsyncMock(
        side_effect=[
            shoutout_result(ShoutoutStatus.RATE_LIMITED, retry_at=time.time() + 0.05, http_status=429),
            shoutout_result(ShoutoutStatus.RATE_LIMITED, retry_at=time.time() + 0.05, http_status=429),
            shoutout_result(ShoutoutStatus.SUCCESS, http_status=204),
        ]
    )

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout, ticks=100)
    await asyncio.sleep(2.3)  # два ретрай-окна по ~1.05с
    await drain(100)

    assert twitch.shoutout.await_count == 3
    twitch.unsubscribe_raid.assert_not_awaited()


async def test_raid_shoutout_rate_limited_budget_exhausted_drops():
    service, twitch, _ = build_raids(user=shoutout_user())
    twitch.shoutout = AsyncMock(
        side_effect=[
            shoutout_result(ShoutoutStatus.RATE_LIMITED, retry_at=time.time() + 0.05, http_status=429),
            shoutout_result(ShoutoutStatus.RATE_LIMITED, retry_at=time.time() + 0.05, http_status=429),
            shoutout_result(ShoutoutStatus.RATE_LIMITED, retry_at=time.time() + 0.05, http_status=429),
            shoutout_result(ShoutoutStatus.SUCCESS, http_status=204),
        ]
    )

    await service.handle_raid(raid_payload())
    await settle(twitch.shoutout, ticks=100)
    await asyncio.sleep(2.3)
    await drain(100)

    # первая попытка + 2 ретрая; четвёртый вызов не выполняется — бюджет исчерпан
    assert twitch.shoutout.await_count == 3


# ── Отключение авто-shoutout (бот не модератор) ──────────────────────────────


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return SimpleNamespace(all=lambda: self._rows)


class _FakeSession:
    def __init__(self, result):
        self._result = result
        self.executed = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt):
        self.executed.append(stmt)
        return self._result

    async def commit(self):
        self.committed = True


async def test_disable_shoutout_on_raid_updates_db():
    session = _FakeSession(_FakeResult([7]))
    service, _, _ = build_raids()
    service._db_session_factory = lambda: session

    await service._disable_shoutout_on_raid(BROADCASTER_ID)

    assert session.committed
    assert "twitch_user_settings" in str(session.executed[0])
    assert "enable_shoutout_on_raid" in str(session.executed[0])
