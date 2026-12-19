# ruff: noqa: S101

"""Роутер EventSub (routers/api/twitch_eventsub.py): обработчики событий канала запускаются
в фоне явно (без декоратора на методе сервиса), отказ подписки ожидается.

Дедуп доставок выкупов — test_eventsub_reward_dedup.py."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from routers.api import twitch_eventsub
from tests.unit.fixtures.eventsub import follow_payload, raid_payload, resub_payload, subscribe_payload

BROADCASTER_ID = "123456"


async def drain(ticks: int = 3) -> None:
    for _ in range(ticks):
        await asyncio.sleep(0)


def background_tasks() -> set[str]:
    return {task.get_name() for task in asyncio.all_tasks() - {asyncio.current_task()}}


async def test_channel_events_are_launched_in_background():
    """Вебхук обслуживается сразу: обработчики не задерживают ответ 204."""
    service = SimpleNamespace(
        handle_follow=AsyncMock(),
        handle_subscribe=AsyncMock(),
        handle_subscription_message=AsyncMock(),
        handle_raid=AsyncMock(),
    )
    mqtt = SimpleNamespace(publish=AsyncMock())
    payloads = (follow_payload(), subscribe_payload(), resub_payload(), raid_payload())

    await twitch_eventsub._handle_follow(payloads[0], service)
    await twitch_eventsub._handle_subscribe(payloads[1], service)
    await twitch_eventsub._handle_subscription_message(payloads[2], service)
    await twitch_eventsub._handle_raid(payloads[3], mqtt, service)

    # Задачи созданы, но ещё не выполнялись; копия рейда в MQTT уже опубликована
    assert background_tasks() == {
        "eventsub:follow:123456",
        "eventsub:subscribe:123456",
        "eventsub:resub:123456",
        "eventsub:raid:123456",
    }
    assert service.handle_follow.await_count == 0
    mqtt.publish.assert_awaited_once_with(f"twitch/{BROADCASTER_ID}/raid", payloads[3])

    await drain()

    service.handle_follow.assert_awaited_once_with(payloads[0])
    service.handle_subscribe.assert_awaited_once_with(payloads[1])
    service.handle_subscription_message.assert_awaited_once_with(payloads[2])
    service.handle_raid.assert_awaited_once_with(payloads[3])
    assert background_tasks() == set()  # задачи завершены, в общем event-loop ничего не утекло


async def test_background_handler_failure_is_logged_not_raised(caplog):
    """Ошибка обработчика достаётся логу фоновой задачи, а не ответу Twitch: иначе вебхук
    ретраился бы и выкуп обрабатывался бы повторно."""
    service = SimpleNamespace(handle_raid=AsyncMock(side_effect=RuntimeError("raid down")))
    mqtt = SimpleNamespace(publish=AsyncMock())

    with caplog.at_level(logging.ERROR, logger="utils.observability"):
        await twitch_eventsub._handle_raid(raid_payload(), mqtt, service)
        await drain()

    mqtt.publish.assert_awaited_once()
    crashed = [record for record in caplog.records if "eventsub:raid:123456" in record.getMessage()]
    assert crashed
    assert crashed[0].exc_info is not None


async def test_revocation_is_awaited():
    """Отзыв подписки отключает фичи до ответа: ошибка обработки видна роуту (→ 500, ретрай Twitch)."""
    payload = SimpleNamespace()
    service = SimpleNamespace(handle_revocation=AsyncMock())

    await twitch_eventsub._handle_revocation(payload, service)

    service.handle_revocation.assert_awaited_once_with(payload)
    service.handle_revocation.side_effect = RuntimeError("db down")
    with pytest.raises(RuntimeError, match="db down"):
        await twitch_eventsub._handle_revocation(payload, service)
