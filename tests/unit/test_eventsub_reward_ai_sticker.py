# ruff: noqa: S101

"""Награда «ИИ-стикер» (services/eventsub/rewards/ai_sticker.py): генерация, показ на оверлее
и отправка стикера в Telegram."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from services.eventsub.rewards import AiStickerReward, RedemptionActions, RewardDeps
from services.telegram_gateway import TelegramGateway
from tests.unit.fixtures.eventsub import BROADCASTER_ID, FakeStatistics, build_rewards, build_user, redemption_payload
from utils.enums import SSEChannel


def sticker_user(**overrides) -> SimpleNamespace:
    return build_user(
        settings=SimpleNamespace(enable_shoutout_on_raid=False, ai_sticker_reward_id="rew-a"), **overrides
    )


def telegram(*, stickers_enabled: bool = True, stickers_mode: str = "photo") -> SimpleNamespace:
    return SimpleNamespace(
        telegram_user_id=None,
        stickers_enabled=stickers_enabled,
        stickers_chat_id="-100500" if stickers_enabled else None,
        stickers_mode=stickers_mode,
    )


async def test_empty_input_cancelled():
    rig = build_rewards()

    await rig.dispatcher.dispatch(sticker_user(), redemption_payload("rew-a", user_input="   "))

    rig.twitch.cancel_redemption.assert_awaited_once()
    rig.stickers.build_sticker.assert_not_awaited()


async def test_no_overlay_cancelled():
    rig = build_rewards()

    await rig.dispatcher.dispatch(sticker_user(), redemption_payload("rew-a"))

    rig.twitch.cancel_redemption.assert_awaited_once()
    assert "Оверлей" in rig.chat.send_message.await_args.args[1]


async def test_success_broadcasts():
    statistics = FakeStatistics()
    rig = build_rewards(statistics=statistics)
    rig.sse.has_clients.return_value = True
    rig.stickers.build_sticker.return_value = "0f0e0d0c-1b2a"

    await rig.dispatcher.dispatch(sticker_user(), redemption_payload("rew-a", user_input="котик"))

    rig.stickers.build_sticker.assert_awaited_once()
    assert rig.stickers.build_sticker.await_args.kwargs["prompt"] == "котик"
    args = rig.sse.broadcast.await_args.args
    assert args[:2] == (int(BROADCASTER_ID), SSEChannel.AI_STICKER)
    assert json.loads(args[2]) == {"sticker_file_id": "0f0e0d0c-1b2a"}
    assert ("reward_ai_stickers", "received") in statistics.calls
    assert ("reward_ai_stickers", "success") in statistics.calls
    rig.twitch.cancel_redemption.assert_not_awaited()


async def test_sent_to_telegram():
    rig = build_rewards()
    rig.sse.has_clients.return_value = True

    await rig.dispatcher.dispatch(sticker_user(telegram=telegram()), redemption_payload("rew-a", user_input="котик"))

    ((topic, payload, qos),) = rig.mqtt.published
    assert topic == "telegram/send_photo"
    assert qos == 0
    assert payload == {
        "request_id": "sticker:1:st-1",
        "chat_id": "-100500",
        "photo_url": payload["photo_url"],
        "caption": "🎨 Viewer: котик",
    }
    assert payload["photo_url"].startswith("http")


async def test_document_mode():
    rig = build_rewards()
    rig.sse.has_clients.return_value = True

    await rig.dispatcher.dispatch(
        sticker_user(telegram=telegram(stickers_mode="document")), redemption_payload("rew-a")
    )

    topic, payload, _ = rig.mqtt.published[0]
    assert topic == "telegram/send_document"
    assert payload["document_url"].startswith("http")
    assert "photo_url" not in payload


async def test_telegram_disabled_is_quiet():
    rig = build_rewards()
    rig.sse.has_clients.return_value = True

    await rig.dispatcher.dispatch(sticker_user(telegram=telegram(stickers_enabled=False)), redemption_payload("rew-a"))

    assert rig.mqtt.published == []


async def test_caption_is_cut_to_telegram_limit():
    rig = build_rewards()
    rig.sse.has_clients.return_value = True

    await rig.dispatcher.dispatch(sticker_user(telegram=telegram()), redemption_payload("rew-a", user_input="к" * 2000))

    assert len(rig.mqtt.published[0][1]["caption"]) == 1024


async def test_without_mqtt_sticker_is_still_shown_on_overlay():
    """MQTT недоступен: стикер показывается на оверлее, в Telegram не уходит, ошибку не рождает."""
    chat = SimpleNamespace(send_message=AsyncMock())
    sse = SimpleNamespace(has_clients=AsyncMock(return_value=True), broadcast=AsyncMock())
    handler = AiStickerReward(
        RewardDeps(chat=chat, sse=sse, actions=RedemptionActions(SimpleNamespace())),
        stickers=SimpleNamespace(build_sticker=AsyncMock(return_value="st-1")),
        telegram=TelegramGateway(None),
    )

    await handler.handle(sticker_user(telegram=telegram()), redemption_payload("rew-a"))

    sse.broadcast.assert_awaited_once()
    chat.send_message.assert_not_awaited()
