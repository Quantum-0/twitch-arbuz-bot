# ruff: noqa: S101, ARG005

"""Награда «TTS» (services/eventsub/rewards/tts.py): озвучка текста зрителя на TTS-оверлее."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.unit.fixtures.eventsub import (
    BROADCASTER_ID,
    FakeStatistics,
    build_rewards,
    build_user,
    make_tts,
    redemption_payload,
)
from utils.enums import SSEChannel


def banned_moderation() -> SimpleNamespace:
    return SimpleNamespace(validate=lambda text: SimpleNamespace(is_banned=True, found_word="запрещёнка"))


async def test_empty_text_is_penalty_fulfill():
    rig = build_rewards()

    await rig.dispatcher.dispatch(build_user(tts=make_tts()), redemption_payload("rew-t", user_input="  "))

    rig.twitch.fulfill_redemption.assert_awaited_once()
    assert "штраф" in rig.chat.send_message.await_args.args[1]


async def test_disabled_cancelled():
    rig = build_rewards()

    await rig.dispatcher.dispatch(build_user(tts=make_tts(enabled=False)), redemption_payload("rew-t"))

    rig.twitch.cancel_redemption.assert_awaited_once()
    rig.sse.broadcast.assert_not_awaited()


async def test_no_overlay_cancelled():
    rig = build_rewards()

    await rig.dispatcher.dispatch(build_user(tts=make_tts()), redemption_payload("rew-t"))

    rig.twitch.cancel_redemption.assert_awaited_once()


async def test_moderation_blocked_warns_and_keeps_points():
    statistics = FakeStatistics()
    rig = build_rewards(moderation=banned_moderation(), statistics=statistics)
    rig.sse.has_clients.return_value = True

    await rig.dispatcher.dispatch(build_user(tts=make_tts()), redemption_payload("rew-t", user_input="запрещёнка"))

    rig.sse.broadcast.assert_not_awaited()
    rig.twitch.send_warning.assert_awaited_once()
    rig.twitch.fulfill_redemption.assert_awaited_once()  # баллы не возвращаем
    rig.twitch.cancel_redemption.assert_not_awaited()
    # Блок модерации пишем в TTS_BLOCKED, а не в счётчик озвученных сообщений
    assert ("tts_blocked", "reward") in statistics.calls
    assert ("tts_messages", "success") not in statistics.calls


async def test_success_broadcasts_text():
    rig = build_rewards()
    rig.sse.has_clients.return_value = True

    await rig.dispatcher.dispatch(
        build_user(tts=make_tts(model="voice-x")), redemption_payload("rew-t", user_input="привет мир")
    )

    args = rig.sse.broadcast.await_args.args
    assert args[:2] == (int(BROADCASTER_ID), SSEChannel.TTS)
    assert json.loads(args[2]) == {"text": "привет мир", "model": "voice-x"}
    rig.twitch.fulfill_redemption.assert_awaited_once()


async def test_read_username_prepends_speaker():
    rig = build_rewards()
    rig.sse.has_clients.return_value = True

    await rig.dispatcher.dispatch(
        build_user(tts=make_tts(read_username=True)), redemption_payload("rew-t", user_input="привет")
    )

    assert json.loads(rig.sse.broadcast.await_args.args[2])["text"].startswith("Viewer говорит")


async def test_send_warning_failure_does_not_break():
    rig = build_rewards(moderation=banned_moderation())
    rig.sse.has_clients.return_value = True
    rig.twitch.send_warning = AsyncMock(side_effect=RuntimeError("api down"))

    await rig.dispatcher.dispatch(build_user(tts=make_tts()), redemption_payload("rew-t", user_input="запрещёнка"))

    rig.twitch.fulfill_redemption.assert_awaited_once()
