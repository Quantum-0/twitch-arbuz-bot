"""Награда «ИИ-стикер»: генерация по тексту зрителя, показ на оверлее и отправка в Telegram."""

import json
import logging
from uuid import UUID

from opentelemetry import trace

from config import settings
from database.models import TelegramSettings, User
from schemas.api import StatsType
from schemas.enums import BanFeature, FileStorageDir
from schemas.twitch import PointRewardRedemptionWebhookSchema
from services.eventsub.rewards.base import RewardDeps, RewardHandler
from services.stickers import StickersService
from services.telegram_gateway import TelegramGateway
from utils.enums import SSEChannel

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class AiStickerReward(RewardHandler):
    ban_feature = BanFeature.AI_STICKERS
    ban_stats = StatsType.REWARD_AI_STICKERS
    moderation_stats = StatsType.REWARD_AI_STICKERS

    def __init__(self, deps: RewardDeps, stickers: StickersService, telegram: TelegramGateway) -> None:
        super().__init__(deps)
        self._stickers = stickers
        self._telegram = telegram

    def matches(self, user: User, reward_id: str | UUID) -> bool:
        return user.settings.ai_sticker_reward_id == reward_id

    @tracer.start_as_current_span("Twitch Eventsub: Reward AI Sticker")
    async def handle(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        self._inc("received", StatsType.REWARD_AI_STICKERS)

        if payload.event.user_input.strip() == "":
            await self._chat.send_message(user, "Нужно ввести текст награды О: Баллы возвращены!")
            await self._actions.cancel(user, payload)
            return

        if not await self._sse.has_clients(int(user.twitch_id), SSEChannel.AI_STICKER):
            logger.warning("AI-sticker reward: no user connected to SSE (user_id=%s)", user.twitch_id)
            await self._chat.send_message(user, "Оверлей для ИИ стикеров не подключён в OBS. Баллы возвращены!")
            await self._actions.cancel(user, payload)
            return

        sticker_id = await self._stickers.build_sticker(
            prompt=payload.event.user_input, channel=user, chatter=payload.event.user_login
        )

        await self._sse.broadcast(
            int(user.twitch_id),
            SSEChannel.AI_STICKER,
            json.dumps({"sticker_file_id": str(sticker_id)}),
        )
        self._inc("success", StatsType.REWARD_AI_STICKERS)

        await self._send_to_telegram(user, sticker_id, payload.event.user_input, payload.event.user_name)

    async def _send_to_telegram(self, user: User, sticker_id: UUID, prompt: str, chatter_name: str) -> None:
        """Отправить ИИ-стикер в Telegram-чат, если интеграция включена.

        Вызывается после успешной генерации стикера и broadcast в SSE.
        Если у юзера ``stickers_enabled=True`` и ``stickers_chat_id`` задан —
        отправляет фото (``send_photo``) или документ (``send_document``) через MQTT.
        TG-микросервис скачивает стикер по публичному URL.
        """
        tg: TelegramSettings | None = user.telegram
        if tg is None or not tg.stickers_enabled or not tg.stickers_chat_id:
            return

        sticker_url = f"{settings.app.base_url}/files/{FileStorageDir.AI_GENERATED_STICKER}/{sticker_id}"
        caption = f"🎨 {chatter_name}: {prompt}"[:1024]
        request_id = f"sticker:{user.id}:{sticker_id}"

        send = self._telegram.send_document if tg.stickers_mode == "document" else self._telegram.send_photo
        if await send(tg.stickers_chat_id, sticker_url, caption=caption, request_id=request_id):
            logger.info("Стикер отправлен в Telegram для user_id=%s sticker_id=%s", user.id, sticker_id)
