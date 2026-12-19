"""Дефолтный обработчик: выкуп награды, не принадлежащей фичам бота, — в SSE-канал reward."""

import json
from uuid import UUID

from opentelemetry import trace

from database.models import User
from schemas.twitch import PointRewardRedemptionWebhookSchema
from services.eventsub.rewards.base import RewardHandler
from utils.enums import SSEChannel

tracer = trace.get_tracer(__name__)


class OverlayReward(RewardHandler):
    """Всегда подходит под награду — поэтому должен идти в реестре последним."""

    def matches(self, user: User, reward_id: str | UUID) -> bool:  # noqa: ARG002
        return True

    @tracer.start_as_current_span("Twitch Eventsub: Reward to overlay")
    async def handle(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        """Выкуп награды, не принадлежащей фичам бота: уходит в SSE-канал reward.

        Такие выкупы приходят только от подписки «на все награды»
        (services/reward_eventsub.py), которую держит открытый оверлей («Вода»,
        docs/overlays.md). Сервер не знает, какая награда у какого оверлея:
        событие уходит всем подключённым, каждый фильтрует по своему reward_id.
        Статус выкупа бот не трогает; дубли доставок отсекает
        routers/api/twitch_eventsub.py (дедуп по redemption_id).
        """
        await self._sse.broadcast(
            int(user.twitch_id),
            SSEChannel.REWARD,
            json.dumps(
                {
                    "reward_id": str(payload.subscription.condition.reward_id),
                    "user_login": payload.event.user_login,
                    "user_name": payload.event.user_name,
                }
            ),
        )
