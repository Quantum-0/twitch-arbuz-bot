"""Юнит-тесты действий над выкупом (services/eventsub/rewards/base.py: RedemptionActions):
отмена/подтверждение в Twitch и авто-фикс «автоматически выполнять» + TG-уведомление."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from redis.exceptions import RedisError
from twitchAPI.type import TwitchResourceNotFound

from services.cache import Cache
from services.eventsub.rewards import RedemptionActions
from services.telegram_gateway import TelegramGateway
from tests.unit.fixtures.eventsub import FakeMQTT
from tests.unit.fixtures.fake_redis import BrokenRedis

REWARD_ID = "aaaabbbb-cccc-dddd-eeee-ffff00001111"


def make_cache(dedup_slot_taken: bool = False) -> SimpleNamespace:
    return SimpleNamespace(set_str_nx=AsyncMock(return_value=not dedup_slot_taken))


def build_actions(telegram_user_id: str | None, *, fixed: bool = True, cache=None):
    actions = RedemptionActions(
        SimpleNamespace(fix_reward_autofulfill=AsyncMock(return_value=fixed)),
        cache=cache,
        telegram=TelegramGateway(FakeMQTT()),
    )
    user = SimpleNamespace(id=1, twitch_id="654179372", telegram=SimpleNamespace(telegram_user_id=telegram_user_id))
    return actions, user


def published(actions: RedemptionActions) -> list:
    return actions._telegram._mqtt.published


def make_redemption_payload() -> SimpleNamespace:
    return SimpleNamespace(
        subscription=SimpleNamespace(condition=SimpleNamespace(reward_id=REWARD_ID)),
        event=SimpleNamespace(redemption_id="redemption-1"),
    )


# ── notify_autofulfill ──────────────────────────────────────────────────────


async def test_autofulfill_fixes_and_notifies() -> None:
    cache = make_cache()
    actions, user = build_actions("42", fixed=True, cache=cache)

    await actions.notify_autofulfill(user, REWARD_ID)

    actions._twitch.fix_reward_autofulfill.assert_awaited_once_with(user, REWARD_ID)
    topic, payload, _ = published(actions)[0]
    assert topic == "telegram/send_message"
    assert payload["request_id"] == "reward_autofulfill:654179372"
    assert payload["chat_id"] == "42"
    assert "автоматически выполнять" in payload["message_text"]
    cache.set_str_nx.assert_awaited_once_with(
        f"reward_autofulfill_notified:654179372:{REWARD_ID}", "1", ttl=86400, fail_open=True
    )


async def test_autofulfill_notifies_when_redis_is_down() -> None:
    """Дедуп с fail_open: при недоступном Redis уведомление уходит — дубль допустим, потеря нет."""
    actions, user = build_actions("42", fixed=True, cache=Cache(BrokenRedis(RedisError("down"))))

    await actions.notify_autofulfill(user, REWARD_ID)

    actions._twitch.fix_reward_autofulfill.assert_awaited_once()
    assert len(published(actions)) == 1


async def test_autofulfill_flag_already_off_is_quiet() -> None:
    """404 от гонки дублей вебхука (флаг уже выключен) — чинить нечего, тишина."""
    cache = make_cache()
    actions, user = build_actions("42", fixed=False, cache=cache)

    await actions.notify_autofulfill(user, REWARD_ID)

    assert published(actions) == []
    cache.set_str_nx.assert_not_awaited()


async def test_autofulfill_dedup_active() -> None:
    cache = make_cache(dedup_slot_taken=True)
    actions, user = build_actions("42", fixed=True, cache=cache)

    await actions.notify_autofulfill(user, REWARD_ID)

    actions._twitch.fix_reward_autofulfill.assert_awaited_once()
    assert published(actions) == []


async def test_autofulfill_without_binding_fixes_but_no_message() -> None:
    """Без личной привязки TG галочка всё равно выключается, сообщение не шлётся."""
    cache = make_cache()
    actions, user = build_actions(None, fixed=True, cache=cache)

    await actions.notify_autofulfill(user, REWARD_ID)

    actions._twitch.fix_reward_autofulfill.assert_awaited_once()
    assert published(actions) == []
    cache.set_str_nx.assert_not_awaited()


async def test_autofulfill_swallows_twitch_errors() -> None:
    actions, user = build_actions("42", cache=make_cache())
    actions._twitch.fix_reward_autofulfill = AsyncMock(side_effect=RuntimeError("twitch down"))

    await actions.notify_autofulfill(user, REWARD_ID)  # не должен бросить

    assert published(actions) == []


# ── cancel / fulfill ────────────────────────────────────────────────────────


def make_actions(**twitch_mocks) -> tuple[RedemptionActions, SimpleNamespace]:
    actions = RedemptionActions(SimpleNamespace(**twitch_mocks))
    return actions, SimpleNamespace(id=1, twitch_id="654179372", telegram=None)


async def test_cancel_calls_twitch_with_reward_and_redemption() -> None:
    actions, user = make_actions(cancel_redemption=AsyncMock())

    await actions.cancel(user, make_redemption_payload())

    actions._twitch.cancel_redemption.assert_awaited_once_with(user, REWARD_ID, "redemption-1")


async def test_fulfill_calls_twitch_with_reward_and_redemption() -> None:
    actions, user = make_actions(fulfill_redemption=AsyncMock())

    await actions.fulfill(user, make_redemption_payload())

    actions._twitch.fulfill_redemption.assert_awaited_once_with(user, REWARD_ID, "redemption-1")


def make_404_actions(side_effect: Exception) -> tuple[RedemptionActions, SimpleNamespace]:
    actions, user = make_actions(
        cancel_redemption=AsyncMock(side_effect=side_effect), fulfill_redemption=AsyncMock(side_effect=side_effect)
    )
    actions.notify_autofulfill = AsyncMock()
    return actions, user


async def test_cancel_redemption_404_triggers_autofulfill_notify() -> None:
    actions, user = make_404_actions(TwitchResourceNotFound("already resolved"))

    await actions.cancel(user, make_redemption_payload())
    await asyncio.sleep(0)  # fire-and-forget задача

    actions.notify_autofulfill.assert_awaited_once_with(user, REWARD_ID)


async def test_fulfill_redemption_404_triggers_autofulfill_notify() -> None:
    actions, user = make_404_actions(TwitchResourceNotFound("already resolved"))

    await actions.fulfill(user, make_redemption_payload())
    await asyncio.sleep(0)

    actions.notify_autofulfill.assert_awaited_once_with(user, REWARD_ID)


@pytest.mark.parametrize("method", ["cancel", "fulfill"])
async def test_other_twitch_errors_are_not_swallowed(method: str) -> None:
    """404 — ожидаемая гонка; прочие ошибки Twitch доходят до лога фоновой задачи."""
    twitch = SimpleNamespace(**{f"{method}_redemption": AsyncMock(side_effect=RuntimeError("twitch down"))})
    actions = RedemptionActions(twitch)

    with pytest.raises(RuntimeError, match="twitch down"):
        await getattr(actions, method)(SimpleNamespace(twitch_id="1"), make_redemption_payload())
