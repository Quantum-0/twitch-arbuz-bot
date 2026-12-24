import logging
from abc import abstractmethod
from time import time

from opentelemetry import trace

from database.models import User
from schemas.twitch import ChatMessageWebhookEventSchema
from twitch.chat.base.base_command import Command
from twitch.chat.base.cooldown import ArmedCooldown, CooldownKey, release_cooldowns, take_cooldown
from twitch.chat.command_manager import text_without_reply_prefix
from twitch.state_manager import COMMON_USER

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class SimpleCDCommand(Command):
    """Команда с КД на канал и на пользователя.

    КД — плата за полученный ответ: ключи занимаются **до** обработчика и атомарно
    (``SET NX EX``, см. ``take_cooldown``), иначе два быстрых вызова прошли бы проверку
    оба и обработчик выполнился бы дважды. Если команда не ответила — ``_handle`` вернул
    пустой ответ или упал — занятые ключи снимаются. Молча замуровать пользователя на
    срок КД за сбой или «нечего сказать» нельзя: например, совет «попробуй ещё раз чуть
    позже» иначе неисполним. Текст на такой случай — ``unanswered_reply`` (по умолчанию
    команда молчит).
    """

    # Шаблон ответа, когда _handle не ответил (с подстановкой «{user}»); None — молчать
    unanswered_reply: str | None = None

    @property
    @abstractmethod
    def cooldown_timer_per_chat(self) -> int | None:
        return None

    @property
    @abstractmethod
    def cooldown_timer_per_user(self) -> int | None:
        return None

    @tracer.start_as_current_span("ChatBot: CoolDown Command: Handle")
    async def handle(self, streamer: User, message: ChatMessageWebhookEventSchema):
        await super().handle(streamer, message)
        user: str = message.chatter_user_name
        user_id: int = message.chatter_user_id

        # Сначала КД пользователя (его ответ приоритетнее), затем канала. Если второй
        # занять не вышло — снято будет и занятое этим вызовом: ответа команды не будет.
        armed: list[ArmedCooldown] = []
        for key_user, timer, kind in (
            (user_id, self.cooldown_timer_per_user, "per-user"),
            (COMMON_USER, self.cooldown_timer_per_chat, "per-channel"),
        ):
            if not timer:
                continue
            key = CooldownKey(streamer.login_name, key_user, self.command_name)
            acquired, started_at = await take_cooldown(self._state_manager, key, timer)
            if not acquired:
                logger.debug("Skip command %s because of %s cooldown", self.command_name, kind)
                await release_cooldowns(self._state_manager, armed)
                response = await self._cooldown_reply(user, timer - int(time() - started_at))
                await self.send_response(chat=streamer, message=response)
                return
            armed.append((key, started_at))

        logger.debug("Handling with command handler")
        try:
            response = await self._handle(streamer, user, text_without_reply_prefix(message))
        except Exception:
            await release_cooldowns(self._state_manager, armed)
            raise
        if not response:
            await release_cooldowns(self._state_manager, armed)
            response = self._unanswered_reply(user)
        await self.send_response(chat=streamer, message=response)
        return

    def _unanswered_reply(self, user: str) -> str | None:
        """Ответ на пустой результат ``_handle``; по умолчанию — ничего."""
        if self.unanswered_reply is None:
            return None
        return self.unanswered_reply.format(user=user)

    @abstractmethod
    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        raise NotImplementedError

    @abstractmethod
    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        raise NotImplementedError
