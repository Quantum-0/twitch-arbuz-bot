# ruff: noqa: S101, SLF001

"""Диспетчер наград (services/eventsub/rewards/base.py: RewardDispatcher): маршрутизация по
reward_id, бан-гейт, единый контракт ошибок, ретрансляция выкупов в SSE-канал reward для
оверлея «Вода», реестр обработчиков и проводка контейнера."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from schemas.api import StatsType
from schemas.enums import BanFeature
from services.eventsub.dispatcher import EventSubDispatcher
from services.eventsub.raids import RaidService
from services.eventsub.revocation import RevocationService
from services.eventsub.rewards import (
    REWARD_HANDLERS,
    OverlayReward,
    RewardDispatcher,
    RewardHandler,
)
from services.eventsub.stream_events import StreamEventsService
from services.stickers import ModerationBlockedException, RewardRedemptionProcessingError
from tests.unit.fixtures.eventsub import (
    BROADCASTER_ID,
    FakeStatistics,
    build_rewards,
    build_user,
    make_tts,
    redemption_payload,
)
from tests.unit.test_eventsub_reward_dedup import REDEMPTION_1, WATER_REWARD, webhook_body
from utils.enums import SSEChannel

# ── handle_reward_redemption: загрузка стримера и маршрутизация ─────────────


async def test_entry_point_loads_broadcaster_and_dispatches(monkeypatch):
    """Вебхук приходит словарём (подписка «на все награды» / MQTT): валидируется, стример
    загружается по broadcaster_user_id, выкуп уходит обработчику."""
    load_user = AsyncMock(return_value=build_user())
    monkeypatch.setattr("services.eventsub.rewards.base.load_user", load_user)
    rig = build_rewards()

    await rig.dispatcher.handle_redemption(webhook_body(WATER_REWARD, REDEMPTION_1))

    load_user.assert_awaited_once()
    assert load_user.await_args.args[1] == int(BROADCASTER_ID)
    args = rig.sse.broadcast.await_args.args
    assert args[:2] == (int(BROADCASTER_ID), SSEChannel.REWARD)
    assert json.loads(args[2])["reward_id"] == WATER_REWARD


async def test_redemption_banned_chatter_cancelled():
    bans = SimpleNamespace(is_banned=AsyncMock(return_value=True))
    rig = build_rewards(bans=bans)
    user = build_user(memealerts=SimpleNamespace(memealerts_reward="rew-m"))

    await rig.dispatcher.dispatch(user, redemption_payload("rew-m"))

    # фича бана определяется по типу награды: мемкоины → BanFeature.MEMECOINS
    bans.is_banned.assert_awaited_once_with("42", BROADCASTER_ID, BanFeature.MEMECOINS)
    rig.twitch.cancel_redemption.assert_awaited_once()
    rig.memealerts_v2.give_bonus.assert_not_awaited()
    message = rig.chat.send_message.await_args.args
    assert message[0] is user
    assert "ограничен доступ" in message[1]


@pytest.mark.parametrize(
    ("user", "reward_id", "feature", "banned_stats"),
    [
        (
            build_user(memealerts=SimpleNamespace(memealerts_reward="rew-m")),
            "rew-m",
            BanFeature.MEMECOINS,
            "reward_memecoins",
        ),
        (
            build_user(settings=SimpleNamespace(enable_shoutout_on_raid=False, ai_sticker_reward_id="rew-a")),
            "rew-a",
            BanFeature.AI_STICKERS,
            "reward_ai_stickers",
        ),
        (build_user(tts=make_tts()), "rew-t", BanFeature.TTS, "tts_blocked"),
    ],
)
async def test_ban_gate_checks_feature_of_the_reward(user, reward_id, feature, banned_stats):
    """Единственная точка маршрутизации: фича бана и счётчик берутся у того же обработчика,
    который потом обрабатывает выкуп (раньше список был продублирован дважды)."""
    statistics = FakeStatistics()
    bans = SimpleNamespace(is_banned=AsyncMock(return_value=True))
    rig = build_rewards(bans=bans, statistics=statistics)

    await rig.dispatcher.dispatch(user, redemption_payload(reward_id))

    bans.is_banned.assert_awaited_once_with("42", BROADCASTER_ID, feature)
    assert statistics.calls == [(banned_stats, "banned")]


async def test_redemption_dispatches_to_memealerts():
    rig = build_rewards()
    user = build_user(
        memealerts=SimpleNamespace(
            memealerts_reward="rew-m", access_token="v2-token", memealerts_token=None, coins_for_reward=2
        )
    )

    await rig.dispatcher.dispatch(user, redemption_payload("rew-m"))

    rig.memealerts_v2.give_bonus.assert_awaited_once()
    rig.twitch.fulfill_redemption.assert_awaited_once()
    rig.twitch.cancel_redemption.assert_not_awaited()


async def test_unknown_reward_is_not_banned():
    """Награда вне фич бота: бан-гейт к ней неприменим (нечем проверять), выкуп идёт в оверлей."""
    bans = SimpleNamespace(is_banned=AsyncMock(return_value=True))
    rig = build_rewards(bans=bans)

    await rig.dispatcher.dispatch(build_user(), redemption_payload("unknown-reward"))

    bans.is_banned.assert_not_awaited()
    rig.twitch.cancel_redemption.assert_not_awaited()
    rig.sse.broadcast.assert_awaited_once()


async def test_ban_service_absent_means_not_banned():
    rig = build_rewards(bans=None)

    await rig.dispatcher.dispatch(build_user(tts=make_tts()), redemption_payload("rew-t"))

    # TTS-обработчик отработал (оверлей не подключён → отмена), а не бан-гейт
    assert "не подключён" in rig.chat.send_message.await_args.args[1]
    rig.twitch.cancel_redemption.assert_awaited_once()


# ── Контракт RewardRedemptionProcessingError ────────────────────────────────


async def test_moderation_blocked_increments_and_cancels():
    statistics = FakeStatistics()
    handle = AsyncMock(side_effect=ModerationBlockedException("заблокировано модерацией"))
    rig = build_rewards(
        handle=handle, statistics=statistics, handler_attrs={"moderation_stats": StatsType.REWARD_AI_STICKERS}
    )
    user = build_user()

    await rig.dispatcher.dispatch(user, redemption_payload("rew-a"))

    assert rig.chat.send_message.await_args.args == (user, "заблокировано модерацией")
    rig.twitch.cancel_redemption.assert_awaited_once()
    assert statistics.calls == [("reward_ai_stickers", "failed_on_moderation")]


async def test_real_sticker_handler_moderation_block_end_to_end():
    """Тот же контракт на настоящем обработчике: модерация провайдера отклонила генерацию."""
    statistics = FakeStatistics()
    rig = build_rewards(statistics=statistics)
    rig.sse.has_clients.return_value = True
    rig.stickers.build_sticker.side_effect = ModerationBlockedException("заблокировано модерацией")
    user = build_user(settings=SimpleNamespace(enable_shoutout_on_raid=False, ai_sticker_reward_id="rew-a"))

    await rig.dispatcher.dispatch(user, redemption_payload("rew-a"))

    assert rig.chat.send_message.await_args.args[1] == "заблокировано модерацией"
    rig.twitch.cancel_redemption.assert_awaited_once()
    rig.sse.broadcast.assert_not_awaited()
    assert ("reward_ai_stickers", "failed_on_moderation") in statistics.calls


async def test_processing_error_without_cancel():
    statistics = FakeStatistics()
    handle = AsyncMock(side_effect=RewardRedemptionProcessingError("мягкая ошибка", cancel_redemption=False))
    rig = build_rewards(
        handle=handle, statistics=statistics, handler_attrs={"moderation_stats": StatsType.REWARD_AI_STICKERS}
    )

    await rig.dispatcher.dispatch(build_user(), redemption_payload("rew-a"))

    rig.chat.send_message.assert_awaited_once()
    rig.twitch.cancel_redemption.assert_not_awaited()
    assert statistics.calls == []  # ошибка не модерационная — счётчик failed_on_moderation не трогаем


async def test_processing_error_sends_and_cancels():
    handle = AsyncMock(side_effect=RewardRedemptionProcessingError("TTS недоступен"))
    rig = build_rewards(handle=handle)

    await rig.dispatcher.dispatch(build_user(tts=make_tts()), redemption_payload("rew-t"))

    rig.chat.send_message.assert_awaited_once()
    rig.twitch.cancel_redemption.assert_awaited_once()


async def test_unexpected_error_is_not_swallowed():
    """Обычное исключение обработчика диспетчер не ловит: его видит фоновая задача роутера."""

    rig = build_rewards(handle=AsyncMock(side_effect=RuntimeError("db down")))

    with pytest.raises(RuntimeError, match="db down"):
        await rig.dispatcher.dispatch(build_user(), redemption_payload("rew-t"))
    rig.chat.send_message.assert_not_awaited()


# ── Оверлей «Вода»: выкуп награды вне фич бота уходит в SSE-канал reward ─────


async def test_overlay_reward_relayed_to_reward_channel():
    """Награда не привязана к фичам бота: событие уходит в SSE reward; статус выкупа бот не трогает."""
    rig = build_rewards()

    await rig.dispatcher.dispatch(build_user(), redemption_payload(WATER_REWARD))

    args = rig.sse.broadcast.await_args.args
    assert args[0] == int(BROADCASTER_ID)
    assert args[1] == SSEChannel.REWARD
    assert json.loads(args[2]) == {"reward_id": WATER_REWARD, "user_login": "viewer", "user_name": "Viewer"}
    rig.twitch.fulfill_redemption.assert_not_awaited()
    rig.twitch.cancel_redemption.assert_not_awaited()
    rig.chat.send_message.assert_not_awaited()


async def test_overlay_reward_of_banned_viewer_is_not_cancelled():
    """Бан-система действует только на награды фич бота: выкуп награды оверлея не отменяется."""
    rig = build_rewards(bans=SimpleNamespace(is_banned=AsyncMock(return_value=True)))

    await rig.dispatcher.dispatch(build_user(), redemption_payload(WATER_REWARD))

    rig.sse.broadcast.assert_awaited_once()
    rig.twitch.cancel_redemption.assert_not_awaited()
    rig.chat.send_message.assert_not_awaited()


async def test_feature_reward_is_not_relayed_to_reward_channel():
    """Выкуп TTS-награды, пришедший от подписки «на все награды», обрабатывает TTS, а не оверлей."""
    rig = build_rewards()
    rig.sse.has_clients.return_value = True
    user = build_user(tts=make_tts(reward=WATER_REWARD))

    await rig.dispatcher.dispatch(user, redemption_payload(WATER_REWARD))

    assert rig.sse.broadcast.await_count == 1
    assert rig.sse.broadcast.await_args.args[1] == SSEChannel.TTS


# ── Реестр и проводка контейнера ────────────────────────────────────────────


class TestRegistry:
    def test_overlay_handler_is_last_and_matches_anything(self):
        """Оверлей подходит под любую награду: после него обработчики никогда не выбирались бы."""
        assert REWARD_HANDLERS[-1] is OverlayReward
        assert all(issubclass(handler, RewardHandler) for handler in REWARD_HANDLERS)

    def test_container_wires_registry_in_order(self):
        """Граф реальных провайдеров (не фейк): диспетчер собирает обработчики в порядке реестра,
        все делят одни действия над выкупом, SSE и шлюз Telegram с остальным приложением.

        Контейнер берётся без auto-wiring: настоящий ``Container()`` при создании
        оборачивает функции всех модулей из ``wiring_config`` — глобальное состояние процесса
        (см. TestContainerWiring в test_chat_bot.py). Провайдеры внутри списка тоже
        проверяются: обычный кортеж провайдеров попал бы в диспетчер неразрешённым.
        """
        from dependency_injector import containers

        from container import Container

        class UnwiredContainer(Container):
            wiring_config = containers.WiringConfiguration(auto_wire=False)

        container = UnwiredContainer()
        dispatcher = container.eventsub_dispatcher()

        assert isinstance(dispatcher, EventSubDispatcher)
        assert isinstance(dispatcher._rewards, RewardDispatcher)
        assert isinstance(dispatcher._raids, RaidService)
        assert isinstance(dispatcher._stream_events, StreamEventsService)
        assert isinstance(dispatcher._revocation, RevocationService)
        handlers = dispatcher._rewards._handlers
        assert tuple(type(handler) for handler in handlers) == REWARD_HANDLERS
        assert len({id(handler._actions) for handler in handlers}) == 1
        assert dispatcher._revocation._telegram is handlers[1]._telegram is container.telegram_gateway()
        assert dispatcher._revocation._sse is dispatcher._stream_events._sse is container.sse_manager()
