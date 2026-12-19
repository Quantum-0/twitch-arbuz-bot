"""Ответ на вопросы «что за игра» / «во что играешь» — по текущей категории канала.

Какая игра сейчас на стриме (и фолбэк в Steam для «Общения» и других общих категорий) —
в ``services.stream_category.py``; там же общий с командой ``!категория`` per-channel КД.
"""

import re

from database.models import TwitchUserSettings, User
from schemas.enums import ChatterRole
from schemas.twitch import ChatMessageWebhookEventSchema
from services.stream_category import StreamCategoryService
from twitch.chat.handlers.handlers import CommonMessagesHandler, HandlerResult
from twitch.user_list_manager import UserListManager
from utils.chat_roles import classify_chatter

# Вопрос об игре в чате — подстрока, не якорь: «а что за игра?», «ну и что это за игрулька такая».
_RE_QUESTION = re.compile(
    r"\b[чш][т]?[оеё]\s+за\s+игр[ау]\w*"  # что/чо/чё/шо/што за игра, игрушка, игрулька
    r"|\bво\s+что\s+игра[ею]\w*"  # во что играешь/играете/играют
    r"|\bкак\w*\s+(?:же\s+)?(?:это\s+|эту\s+|эта\s+|ту\s+|та\s+|такую\s+)?игр\w*\s+(?:называ\w*|зов[её]?тся)"
    r"|\bкак\w*\s+(?:же\s+)?(?:это\s+)?(?:называ\w*|зов[её]?тся)\s+(?:(?:эту|эта|ту|та|такую)\s+)?игр\w*",
    # …как (эта) игра называется / как называется (эта) игра
    re.IGNORECASE,
)


class GameQuestionHandler(CommonMessagesHandler):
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

    async def is_candidate(self, message: ChatMessageWebhookEventSchema) -> bool:
        # Триггер не якорный, поэтому reply-префикс «@имя » снимать не нужно.
        return _RE_QUESTION.search(message.message.text) is not None

    async def handle(self, streamer: User, message: ChatMessageWebhookEventSchema) -> HandlerResult:
        if _RE_QUESTION.search(message.message.text) is None:
            return HandlerResult.SKIPED
        # Сам стример часто повторяет вопрос зрителя, отвечая вслух, — бот не должен отвечать ему.
        if classify_chatter(message.badges, message.chatter_user_login) in (ChatterRole.STREAMER, ChatterRole.BOT):
            return HandlerResult.SKIPED

        answer = await self._stream_category.answer_what_is_playing(streamer)
        if answer is None:
            return HandlerResult.SKIPED
        await self.send_response(chat=streamer, message=f"@{message.chatter_user_name}, {answer}")
        return HandlerResult.HANDLED
