"""Входная точка роутера EventSub: распределяет вебхуки по обработчикам пакета."""

from typing import Any

from schemas.twitch import (
    EventSubRevocationSchema,
    FollowWebhookSchema,
    PointRewardRedemptionWebhookSchema,
    RaidWebhookSchema,
    SubscribeWebhookSchema,
    SubscriptionMessageWebhookSchema,
)
from services.eventsub.raids import RaidService
from services.eventsub.revocation import RevocationService
from services.eventsub.rewards import RewardDispatcher
from services.eventsub.stream_events import StreamEventsService


class EventSubDispatcher:
    """Методы — обычные корутины: фоновый запуск и ответ Twitch — забота роутера."""

    def __init__(
        self,
        raids: RaidService,
        stream_events: StreamEventsService,
        revocation: RevocationService,
        rewards: RewardDispatcher,
    ) -> None:
        self._raids = raids
        self._stream_events = stream_events
        self._revocation = revocation
        self._rewards = rewards

    async def handle_raid(self, payload: RaidWebhookSchema | dict[str, Any]) -> None:
        await self._raids.handle_raid(payload)

    async def handle_follow(self, payload: FollowWebhookSchema | dict[str, Any]) -> None:
        await self._stream_events.handle_follow(payload)

    async def handle_subscribe(self, payload: SubscribeWebhookSchema | dict[str, Any]) -> None:
        await self._stream_events.handle_subscribe(payload)

    async def handle_subscription_message(self, payload: SubscriptionMessageWebhookSchema | dict[str, Any]) -> None:
        await self._stream_events.handle_subscription_message(payload)

    async def handle_revocation(self, payload: EventSubRevocationSchema) -> None:
        await self._revocation.handle_revocation(payload)

    async def handle_reward_redemption(self, payload: PointRewardRedemptionWebhookSchema | dict[str, Any]) -> None:
        await self._rewards.handle_redemption(payload)
