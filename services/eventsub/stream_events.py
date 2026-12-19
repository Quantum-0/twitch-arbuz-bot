"""События канала для оверлея: follow / sub / resub уходят в SSE-канал ``twitch_events``.

Рассылка — только когда оверлей стримера подключён (иначе событие игнорируется).
"""

import json
from collections.abc import Callable
from typing import Any

from opentelemetry import trace
from pydantic import BaseModel

from schemas.twitch import FollowWebhookSchema, SubscribeWebhookSchema, SubscriptionMessageWebhookSchema
from services.sse_manager import SSEManager
from utils.enums import SSEChannel

tracer = trace.get_tracer(__name__)


class StreamEventsService:
    def __init__(self, sse: SSEManager) -> None:
        self._sse = sse

    @tracer.start_as_current_span("Twitch Eventsub: Follow")
    async def handle_follow(self, payload: FollowWebhookSchema | dict[str, Any]) -> None:
        await self._broadcast(payload, FollowWebhookSchema, lambda p: {"type": "follow", "user": p.event.user_name})

    @tracer.start_as_current_span("Twitch Eventsub: Subscribe")
    async def handle_subscribe(self, payload: SubscribeWebhookSchema | dict[str, Any]) -> None:
        await self._broadcast(
            payload,
            SubscribeWebhookSchema,
            lambda p: {"type": "sub", "user": p.event.user_name, "tier": p.event.tier, "gift": p.event.is_gift},
        )

    @tracer.start_as_current_span("Twitch Eventsub: Subscription Message")
    async def handle_subscription_message(self, payload: SubscriptionMessageWebhookSchema | dict[str, Any]) -> None:
        await self._broadcast(
            payload,
            SubscriptionMessageWebhookSchema,
            lambda p: {"type": "resub", "user": p.event.user_name, "months": p.event.cumulative_months},
        )

    async def _broadcast(
        self, payload: Any, model: type[BaseModel], build_event: Callable[[Any], dict[str, Any]]
    ) -> None:
        if isinstance(payload, dict):
            payload = model.model_validate(payload, by_name=True)
        broadcaster_id = payload.event.broadcaster_user_id
        if await self._sse.has_clients(broadcaster_id, SSEChannel.TWITCH_EVENTS):
            await self._sse.broadcast(
                broadcaster_id, SSEChannel.TWITCH_EVENTS, json.dumps(build_event(payload), ensure_ascii=False)
            )
