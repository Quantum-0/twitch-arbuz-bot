import logging
from abc import abstractmethod
from time import time
from typing import Any

from opentelemetry import trace

from database.models import User
from schemas.twitch import ChatMessageWebhookEventSchema
from twitch.chat.base.base_command import Command
from twitch.state_manager import SMParam, cooldown_ttl

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class SimpleCDCommand(Command):
    """Команда с КД на канал и на пользователя.

    КД — плата за полученный ответ: ключи ставятся **до** обработчика (иначе два
    быстрых вызова прошли бы проверку оба и обработчик выполнился бы дважды), но
    если команда не ответила — ``_handle`` вернул пустой ответ или упал — ключи
    снимаются. Молча замуровать пользователя на срок КД за сбой или «нечего
    сказать» нельзя: например, совет «попробуй ещё раз чуть позже» иначе неисполним.
    Текст на такой случай — ``unanswered_reply`` (по умолчанию команда молчит).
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

        last_command_call_user = await self._state_manager.get_state(
            channel=streamer.login_name,
            user=user_id,
            command=self.command_name,
            param=SMParam.COOLDOWN,
        )
        last_command_call_channel = await self._state_manager.get_state(
            channel=streamer.login_name,
            command=self.command_name,
            param=SMParam.COOLDOWN,
        )

        if (
            last_command_call_user
            and self.cooldown_timer_per_user
            and time() - last_command_call_user < self.cooldown_timer_per_user
        ):
            logger.debug("Skip command %s because of per-user cooldown", self.command_name)
            delay = self.cooldown_timer_per_user - int(time() - last_command_call_user)
            response = await self._cooldown_reply(user, delay)
            await self.send_response(chat=streamer, message=response)
            return

        if (
            last_command_call_channel
            and self.cooldown_timer_per_chat
            and time() - last_command_call_channel < self.cooldown_timer_per_chat
        ):
            logger.debug("Skip command %s because of per-channel cooldown", self.command_name)
            delay = self.cooldown_timer_per_chat - int(time() - last_command_call_channel)
            response = await self._cooldown_reply(user, delay)
            await self.send_response(chat=streamer, message=response)
            return

        # Ключи КД, поставленные этим вызовом: команда обязана отработать их ответом.
        # TTL — по длительности КД: значение ключа имеет смысл, пока КД действует
        armed: list[dict[str, Any]] = []
        if self.cooldown_timer_per_chat:
            await self._state_manager.set_state(
                value=time(),
                channel=streamer.login_name,
                command=self.command_name,
                param=SMParam.COOLDOWN,
                ttl=cooldown_ttl(self.cooldown_timer_per_chat),
            )
            armed.append({"channel": streamer.login_name, "command": self.command_name, "param": SMParam.COOLDOWN})
        if self.cooldown_timer_per_user:
            await self._state_manager.set_state(
                value=time(),
                channel=streamer.login_name,
                user=user_id,
                command=self.command_name,
                param=SMParam.COOLDOWN,
                ttl=cooldown_ttl(self.cooldown_timer_per_user),
            )
            armed.append(
                {
                    "channel": streamer.login_name,
                    "user": user_id,
                    "command": self.command_name,
                    "param": SMParam.COOLDOWN,
                }
            )

        logger.debug("Handling with command handler")
        try:
            response = await self._handle(streamer, user, message.message.text)
        except Exception:
            await self._release_cooldowns(armed)
            raise
        if not response:
            await self._release_cooldowns(armed)
            response = self._unanswered_reply(user)
        await self.send_response(chat=streamer, message=response)
        return

    async def _release_cooldowns(self, keys: list[dict[str, Any]]) -> None:
        """Снять КД, поставленные текущим вызовом (команда не ответила).

        Проверка КД уже прошла, значит чужого действующего ключа здесь быть не
        может: удаляем не оглядываясь.
        """
        for key in keys:
            await self._state_manager.del_state(**key)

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
