import logging
from abc import ABC, abstractmethod
from functools import partial
from time import time

from opentelemetry import trace

from database.models import User
from schemas.enums import ChatbotDefaultTargetBehaviour
from schemas.twitch import ChatMessageWebhookEventSchema
from twitch.chat.base.base_command import Command
from twitch.chat.base.cooldown import CooldownKey, take_cooldown
from twitch.chat.command_manager import text_without_reply_prefix
from twitch.state_manager import SMParam, cooldown_ttl
from twitch.utils import extract_targets
from utils.chat_roles import KNOWN_BOTS, THIS_BOT_NAME

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

# LAST_APPLY (время последнего применения команды к цели) читается только внутри
# такого окна после записи — дольше держать ключ незачем (см. HugCommand)
LAST_APPLY_WINDOW_SEC = 20


class SimpleTargetCommand(Command, ABC):
    @property
    @abstractmethod
    def need_target(self) -> bool:
        raise NotImplementedError

    @property
    @abstractmethod
    def cooldown_timer(self) -> int | None:
        return None

    @property
    def cooldown_count(self) -> int:
        return 1

    @tracer.start_as_current_span("ChatBot: SimpleTarget Command: Handle")
    async def handle(self, streamer: User, message: ChatMessageWebhookEventSchema):  # noqa: C901
        await super().handle(streamer, message)
        targets = [f"@{message.reply.parent_user_name}"] if message.reply and message.reply.parent_user_name else []
        user: str = message.chatter_user_name
        user_id: int = int(message.chatter_user_id)

        if self.need_target:
            targets.extend(
                await extract_targets(
                    text_without_reply_prefix(message),
                    message.broadcaster_user_name,
                    message.chatter_user_name,
                    partial(self.chatters.get_random_active_user, streamer),
                    partial(self.chatters.get_active_users, streamer.login_name),
                    partial(self.chatters.get_random_active_bot, streamer),
                    partial(self.chatters.get_random_active_mod, streamer),
                )
            )
            if len(targets) == 0:
                if streamer.settings.chatbot_default_target_behaviour == ChatbotDefaultTargetBehaviour.TIP:
                    response = await self._no_target_reply(user)
                    await self.send_response(chat=streamer, message=response)
                    return
                if streamer.settings.chatbot_default_target_behaviour == ChatbotDefaultTargetBehaviour.STREAMER:
                    targets = [f"@{message.broadcaster_user_name}"]
                elif streamer.settings.chatbot_default_target_behaviour == ChatbotDefaultTargetBehaviour.RANDOM:
                    targets = ["@" + await self.chatters.get_random_active_user(streamer)]

        if self.cooldown_timer:
            # Окно КД открывает первый вызов — атомарно (SET NX EX), остальные лишь считают
            # вызовы в нём: ``cooldown_count`` — сколько вызовов окно пропускает.
            key = CooldownKey(streamer.login_name, user_id, self.command_name)
            opened, window_started = await take_cooldown(self._state_manager, key, self.cooldown_timer)
            calls_used = 1 if opened else await self._calls_in_window(streamer, user_id) + 1
            if calls_used > self.cooldown_count:
                delay = self.cooldown_timer - int(time() - window_started)
                response = await self._cooldown_reply(user, delay)
                await self.send_response(chat=streamer, message=response)
                return
            if self.cooldown_count > 1:
                # Счётчик — чтение и запись двумя шагами. Окно персональное (ключ по user_id), но
                # два одновременных сообщения одного зрителя перемешиваются на await'ах Redis:
                # инкримент может потеряться (окно пропустит на один вызов больше) или не успевший
                # обновиться счётчик прошлого окна даст лишний отказ. Редко и дёшево.
                await self._state_manager.set_state(
                    channel=streamer.login_name,
                    user=user_id,
                    command=self.command_name,
                    param=SMParam.CALL_COUNT,
                    value=calls_used,
                    ttl=cooldown_ttl(self.cooldown_timer),
                )

        if len(targets) == 1 and user.lower() == targets[0][1:].lower():
            response = await self._self_call_reply(user)
            if response:
                await self.send_response(chat=streamer, message=response)
                return
        if len(targets) == 1 and targets[0].lower() == "@" + THIS_BOT_NAME.lower():
            response = await self._this_bot_call_reply(user)
            if response:
                await self.send_response(chat=streamer, message=response)
                return
        if len(targets) == 1 and targets[0].lower().lstrip("@") in KNOWN_BOTS:
            response = await self._bot_call_reply(user, target=targets[0])
            if response:
                await self.send_response(chat=streamer, message=response)
                return

        response = await self._handle(streamer, user, text_without_reply_prefix(message), targets)
        await self.send_response(chat=streamer, message=response)

        for target in targets:
            if target.startswith("@"):
                target = target[1:].lower()
            else:
                continue
            # TODO: сюда б айди писать а не строку, но не оч понятно где б его взять
            await self._state_manager.set_state(
                channel=streamer.login_name,
                user=target,
                command=self.command_name,
                param=SMParam.LAST_APPLY,
                value=time(),
                ttl=cooldown_ttl(LAST_APPLY_WINDOW_SEC),
            )

    async def _calls_in_window(self, streamer: User, user_id: int) -> int:
        """Сколько вызовов уже пропустило открытое окно КД. Окно открыто — значит минимум один."""
        count = await self._state_manager.get_state(
            channel=streamer.login_name, user=user_id, command=self.command_name, param=SMParam.CALL_COUNT
        )
        return int(count) if count else 1

    @abstractmethod
    async def _no_target_reply(self, user: str) -> str | None:
        raise NotImplementedError

    @abstractmethod
    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        raise NotImplementedError

    @abstractmethod
    async def _self_call_reply(self, user: str) -> str | None:
        raise NotImplementedError

    @abstractmethod
    async def _bot_call_reply(self, user: str, target: str) -> str | None:
        raise NotImplementedError

    async def _this_bot_call_reply(self, user: str) -> str | None:
        return await self._bot_call_reply(user, "@" + THIS_BOT_NAME)

    @abstractmethod
    async def _handle(
        self,
        streamer: User,
        user: str,
        message: str,
        targets: list[str],
    ) -> str:
        raise NotImplementedError
