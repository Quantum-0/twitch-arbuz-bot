"""Награда «TTS»: озвучка текста зрителя на TTS-оверлее стримера."""

import json
import logging
from uuid import UUID

from opentelemetry import trace

from database.models import TTSSettings, User
from schemas.api import StatsType
from schemas.enums import BanFeature
from schemas.twitch import PointRewardRedemptionWebhookSchema
from services.eventsub.rewards.base import RewardDeps, RewardHandler
from services.moderation import ModerationService
from twitch.client.twitch import Twitch
from utils.enums import SSEChannel
from utils.tts import clean_tts_text, clean_tts_username, truncate_tts

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class TTSReward(RewardHandler):
    # Блок бана TTS пишем в TTS_BLOCKED (семейство «заблокировано»),
    # а не в счётчик озвученных сообщений.
    ban_feature = BanFeature.TTS
    ban_stats = StatsType.TTS_BLOCKED

    def __init__(self, deps: RewardDeps, moderation: ModerationService, twitch: Twitch) -> None:
        super().__init__(deps)
        self._moderation = moderation
        self._twitch = twitch

    def matches(self, user: User, reward_id: str | UUID) -> bool:
        return user.tts is not None and user.tts.tts_reward_id == reward_id

    @tracer.start_as_current_span("Twitch Eventsub: Reward TTS")
    async def handle(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        """Reward redemption webhook: badges роли здесь нет, поэтому per-role матрица
        для награды не применяется — награда доступна всем, если создана.

        Штраф: при блокировке модерацией баллы НЕ возвращаем (fulfill), в чат
        кидаем предупреждение. Успех → озвучка через SSE TTS-оверлея.
        """
        self._inc("received", StatsType.TTS_MESSAGES)

        raw_text = payload.event.user_input.strip()
        if not raw_text:
            await self._chat.send_message(user, "TTS: пустой текст награды. Баллы списаны как штраф 🌚")
            await self._actions.fulfill(user, payload)
            return

        tts: TTSSettings | None = user.tts
        if tts is None or not tts.enabled:
            await self._chat.send_message(user, "TTS выключен у стримера. Баллы возвращены.")
            await self._actions.cancel(user, payload)
            return

        if not await self._sse.has_clients(int(user.twitch_id), SSEChannel.TTS):
            logger.warning("TTS reward: no overlay connected (user_id=%s)", user.twitch_id)
            await self._chat.send_message(user, "TTS-оверлей не подключён в OBS. Баллы возвращены!")
            await self._actions.cancel(user, payload)
            return

        # Модерация: при бане баллы списываем (fulfill), не возвращаем.
        result = self._moderation.validate(raw_text)
        if result.is_banned:
            self._inc("reward", StatsType.TTS_BLOCKED)
            await self._chat.send_message(
                user,
                "⚠️ TTS: сообщение заблокировано модерацией.",
            )
            try:
                await self._twitch.send_warning(
                    user,
                    str(payload.event.user_id),
                )
            except Exception:
                logger.error("TTS: failed to send warning to chatter", exc_info=True)
            await self._actions.fulfill(user, payload)
            return

        text = clean_tts_text(raw_text)
        text = truncate_tts(text, tts.max_length)
        if tts.read_username:
            text = f"{clean_tts_username(payload.event.user_name)} говорит {text}"

        await self._sse.broadcast(
            int(user.twitch_id),
            SSEChannel.TTS,
            json.dumps({"text": text, "model": tts.model}),
        )
        await self._actions.fulfill(user, payload)
        self._inc("success", StatsType.TTS_MESSAGES)
