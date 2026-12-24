"""Команда ``!сменитьигру`` / ``!категория``: какая игра сейчас на стриме и смена категории.

Зрителям — ответ «что за игра»: тот же, что даёт ``GameQuestionHandler`` на вопрос в чате,
с тем же КД. Стримеру и модераторам — смена категории канала: по названию или, без аргументов,
по живой игре привязанного Riot-аккаунта (LoL / TFT), затем по игре в Steam.
"""

import logging

from database.models import TwitchUserSettings, User
from schemas.twitch import ChatMessageWebhookEventSchema
from services.stream_category import ApplyResult, StreamCategoryService
from twitch.chat.base.base_command import Command
from twitch.chat.command_manager import text_without_reply_prefix
from twitch.user_list_manager import UserListManager
from utils.chat_roles import is_streamer_or_moderator

logger = logging.getLogger(__name__)


class CategoryCommand(Command):
    command_name = "category"
    command_aliases = ["сменитьигру", "категория", "игра", "game", "category", "cat"]
    command_description = "Какая игра сейчас на стриме; !сменитьигру <игра> — сменить категорию (стример/модераторы)"

    def __init__(
        self,
        sm,
        send_message,
        db_session_factory=None,
        *,
        chatters: UserListManager | None = None,
        stream_category: StreamCategoryService,
    ):
        super().__init__(sm, send_message, db_session_factory, chatters=chatters)
        self._stream_category = stream_category

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_category

    async def handle(self, streamer: User, message: ChatMessageWebhookEventSchema):
        await super().handle(streamer, message)
        service = self._stream_category
        issuer = message.chatter_user_name
        _, _, query = text_without_reply_prefix(message).partition(" ")
        query = query.strip()

        if not is_streamer_or_moderator(message):
            if query:
                await self.send_response(
                    chat=streamer, message=f"@{issuer}, менять категорию могут только стример и модераторы канала"
                )
                return
            answer = await service.answer_what_is_playing(streamer)
            if answer is not None:
                await self.send_response(chat=streamer, message=f"@{issuer}, {answer}")
            return

        try:
            result = (
                await service.search_and_apply(streamer, query) if query else await service.apply_current_game(streamer)
            )
        except Exception:
            # Модератор должен узнать, что команда не сработала, а не ждать ответа молча.
            logger.exception("Category change failed on channel %s", streamer.login_name)
            result = ApplyResult(False, "не получилось обратиться к Twitch, попробуйте чуть позже")
        await self.send_response(chat=streamer, message=result.text if result.ok else f"@{issuer}, {result.text}")
