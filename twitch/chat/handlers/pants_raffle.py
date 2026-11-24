import logging
from collections.abc import Sequence

import sqlalchemy as sa

from database.models import PantsDeny, TwitchUserSettings, User
from schemas.twitch import ChatMessageWebhookEventSchema
from twitch.chat.command_manager import text_without_reply_prefix
from twitch.chat.commands import PantsCommand
from twitch.chat.handlers.handlers import CommonMessagesHandler, HandlerResult
from twitch.state_manager import SMParam

logger = logging.getLogger(__name__)


class PantsRaffleHandler(CommonMessagesHandler):
    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    async def is_candidate(self, message: ChatMessageWebhookEventSchema) -> bool:
        # Участие в раффле — «+»/«-» отдельным сообщением; активность раффла
        # проверяется в handle по стейту. CommandsManager срезает reply-префикс
        # «@имя » до хендлера — проверяем оба варианта текста.
        return message.message.text.strip() in ("+", "-") or text_without_reply_prefix(message).strip() in ("+", "-")

    async def check_denied(self, *names: str) -> Sequence[PantsDeny]:
        async with self.db_session() as session:
            result = await session.execute(sa.select(PantsDeny).where(PantsDeny.name.in_([n.lower() for n in names])))
            return result.scalars().all()

    async def handle(self, streamer: User, message: ChatMessageWebhookEventSchema) -> HandlerResult:
        if message.message.text.strip() not in ("+", "-"):
            return HandlerResult.SKIPED

        logger.info(f"Handled `{message.message.text.strip()}`")
        target = await self._state_manager.get_state(
            channel=streamer.login_name, command=PantsCommand.command_name, param=SMParam.USER
        )
        if target is None:
            logger.info("Raffle was not ran on the channel")
            return HandlerResult.SKIPED
        # Участники-тройки [twitch_id, login, display_name] — twitch_id нужен для
        # записи передачи в журнал при финале розыгрыша
        participants: list[list] | None = await self._state_manager.get_state(
            channel=streamer.login_name, command=PantsCommand.command_name, param=SMParam.PARTICIPANTS
        )
        if participants is None:
            logger.info("Raffle was not ran on the channel")
            return HandlerResult.SKIPED
        # Легаси-формат (set имён от деплоя посреди розыгрыша): таймер финала
        # того процесса мёртв, розыгрыш не завершится — не мусорим в стейте
        if any(not isinstance(entry, list) for entry in participants):
            logger.warning("Legacy pants participants state found, ignoring raffle")
            return HandlerResult.SKIPED

        if message.message.text.strip() == "-":
            return await self._handle_minus(streamer, message, target)

        if any(entry[1] == message.chatter_user_login for entry in participants):
            logger.info("Already in participants. Skip.")
            return HandlerResult.SKIPED

        if await self.check_denied(message.chatter_user_login):
            logger.info("Skip because in DenyPants list")
            return HandlerResult.HANDLED

        participants.append([message.chatter_user_id, message.chatter_user_login, message.chatter_user_name])
        await self._state_manager.set_state(
            value=participants,
            channel=streamer.login_name,
            command=PantsCommand.command_name,
            param=SMParam.PARTICIPANTS,
        )
        logger.info("Added to raffle!")

        if len(participants) == 5:
            await self.send_response(
                chat=streamer,
                message=f"Уже целых 5 человек хотят заполучить трусы @{target} ! Ничего себе! А ты пользуешься популярностью ;)",
            )
        return HandlerResult.HANDLED

    async def _handle_minus(self, streamer: User, message: ChatMessageWebhookEventSchema, target: str) -> HandlerResult:
        """«-» от жертвы отменяет розыгрыш; от остальных — игнор."""
        target_lower = target.lower()
        if message.chatter_user_login != target_lower and message.chatter_user_name.lower() != target_lower:
            return HandlerResult.SKIPED
        await self.send_response(
            chat=streamer,
            message=f"@{message.chatter_user_name} не хочет отдавать свои трусы, поэтому розыгрыш отменяется. Простите, ребят :<",
        )
        for param in (SMParam.USER, SMParam.PARTICIPANTS, SMParam.RAFFLE_INFO):
            await self._state_manager.del_state(
                channel=streamer.login_name, command=PantsCommand.command_name, param=param
            )
        return HandlerResult.HANDLED
