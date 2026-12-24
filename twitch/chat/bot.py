import asyncio
import json
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic, time
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from opentelemetry import trace
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload
from twitchAPI.chat import Chat

from config import settings
from database.models import TwitchUserSettings, User
from exceptions import ToManyChatUnsubscribesStartupException, UserNotFoundInDatabase
from schemas.api import StatsType
from schemas.enums import BanFeature, ChatterRole
from schemas.twitch import ChatMessageWebhookEventSchema
from services.achievements import AchievementsService
from services.bans import BanService
from services.moderation import ModerationService
from services.mqtt import MQTTClient
from services.pants import PantsService
from services.riot_integration import RiotIntegrationService
from services.sse_manager import SSEManager
from services.statistics import StatisticsService
from services.stream_category import StreamCategoryService
from twitch.chat.command_manager import CommandsManager
from twitch.chat.commands import *  # noqa: F403
from twitch.chat.commands.pants import PantsCommand
from twitch.chat.commands.pants_change import PantsChangeCommand
from twitch.chat.commands.riot import RIOT_COMMANDS
from twitch.chat.handlers import GameQuestionHandler, GiveMemesHandler, PantsRaffleHandler, ThanksHandler
from twitch.chat.handlers.handlers import (
    HelloHandler,
    IAmBotHandler,
    MessagesHandlerManager,
    PyramidHandler,
    UnlurkHandler,
)
from twitch.chat.handlers.riot_questions import RiotLastGameQuestionHandler, RiotMainsQuestionHandler, RiotPartyHandler
from twitch.chat.handlers.tts import TTSHandler
from twitch.client.twitch import Twitch
from twitch.state_manager import StateManager
from twitch.user_list_manager import UserListManager
from twitch.utils import delay_to_seconds
from utils.chat_roles import classify_chatter
from utils.enums import SSEChannel
from utils.observability import error_throttled

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


# Moment (monotonic) когда началась обработка текущего сообщения в этом ContextVar-контексте.
# None — нет активного сообщения (или уже сброшено после первого send_message).
# Используется только для inc_timing("message_processing_time").
#
# ВАЖНО: ContextVar копируется в detached-таски (asyncio.create_task), поэтому
# одного только _message_processing_start недостаточно — delayed-вызовы send_message
# (IAmBotHandler 0.5/2.5с, finish_raffle 60с) увидели бы старый start и записали
# завышенное время. Дополнительно храним id задачи, выставившей start, и в
# send_message проверяем совпадение с текущей задачей.
_message_processing_start: ContextVar[float | None] = ContextVar("_message_processing_start", default=None)
_message_processing_task: ContextVar[int | None] = ContextVar("_message_processing_task", default=None)


@dataclass(frozen=True)
class ChatServices:
    """Сервисы, которые нужны командам и хендлерам чата, а не самому ``ChatBot``.

    Собираются контейнером (``Container.chat_services``) и выдаются при регистрации
    в ``ChatBot.startup`` — вместо ``get_container()`` внутри команд, из-за которого
    команды нельзя было собрать с явными зависимостями. Ни один из этих сервисов
    не зависит от чата, цикла нет. ``Twitch``, ``bans``, ``sse_manager`` и
    ``statistics`` командам достаются из самого ``ChatBot``.
    """

    pants: PantsService
    achievements: AchievementsService
    riot_integration: RiotIntegrationService
    stream_category: StreamCategoryService
    moderation: ModerationService


class ChatBot:
    _chat: Chat = None  # type: ignore
    _joined_channels: list[str] = []
    _main_event_loop: asyncio.AbstractEventLoop

    def __init__(
        self,
        db_session_factory: Callable[[], AsyncSession],
        state_manager: StateManager,
        mqtt: MQTTClient,
        statistics: StatisticsService | None = None,
        sse_manager: SSEManager | None = None,
        bans: BanService | None = None,
        *,
        services: ChatServices,
    ) -> None:
        self._user_list_manager = UserListManager()
        self._twitch: Twitch = None  # type: ignore
        self._db_session_factory = db_session_factory
        self._statistics = statistics
        self._sse_manager = sse_manager
        self._bans = bans
        self._services = services
        self._handler_manager: MessagesHandlerManager = MessagesHandlerManager(
            state_manager, self.send_message, self._db_session_factory, chatters=self._user_list_manager
        )
        self._command_manager = CommandsManager(
            state_manager,
            self.send_message,
            self._db_session_factory,
            statistics=statistics,
            chatters=self._user_list_manager,
        )
        self._msg_q: deque[UUID] = deque(maxlen=32)
        self._mqtt = mqtt

    async def startup(self, twitch: Twitch):
        chat = await twitch.build_chat_client()
        self._twitch = twitch
        services = self._services

        async def on_message(msg: ChatMessageWebhookEventSchema):
            # asyncio.run_coroutine_threadsafe(self.on_message(msg), event_loop)
            await self.on_message(msg)  # можно будет вернуть когда уйдём от IRC

        self._handler_manager.register(PyramidHandler)
        self._handler_manager.register(PantsRaffleHandler)
        self._handler_manager.register(UnlurkHandler)
        # До HelloHandler: иначе «привет, а что за игра?» в адрес бота съедается приветствием.
        self._handler_manager.register(GameQuestionHandler, stream_category=services.stream_category)
        # Вопросы про Riot-аккаунт — после «что за игра», чтобы «во что играешь» не перехватывалось.
        for question_handler in (RiotPartyHandler, RiotMainsQuestionHandler, RiotLastGameQuestionHandler):
            self._handler_manager.register(question_handler, riot_integration=services.riot_integration)
        self._handler_manager.register(HelloHandler)
        self._handler_manager.register(IAmBotHandler)
        self._handler_manager.register(ThanksHandler)
        self._handler_manager.register(GiveMemesHandler)
        self._handler_manager.register(
            TTSHandler,
            sse_manager=self._sse_manager,
            bans=self._bans,
            moderation=services.moderation,
            statistics=self._statistics,
        )
        self._command_manager.register(CmdlistCommand)  # noqa: F405
        self._command_manager.register(DiceCommand)  # noqa: F405
        self._command_manager.register(BiteCommand)  # noqa: F405
        self._command_manager.register(BonkCommand)  # noqa: F405
        self._command_manager.register(BushCommand)  # noqa: F405
        self._command_manager.register(LickCommand)  # noqa: F405
        self._command_manager.register(FeedCommand)  # noqa: F405
        self._command_manager.register(BananaCommand)  # noqa: F405
        self._command_manager.register(TailCommand)  # noqa: F405
        self._command_manager.register(TreatCommand)  # noqa: F405
        self._command_manager.register(HornyGoodCommand)  # noqa: F405
        self._command_manager.register(BoopCommand)  # noqa: F405
        self._command_manager.register(PatCommand)  # noqa: F405
        self._command_manager.register(ScratchCommand)  # noqa: F405
        self._command_manager.register(PastaCommand)  # noqa: F405
        self._command_manager.register(HugCommand)  # noqa: F405
        self._command_manager.register(LurkCommand)  # noqa: F405
        self._command_manager.register(PantsCommand, pants=services.pants, achievements=services.achievements)
        self._command_manager.register(PantsDenyCommand)  # noqa: F405
        self._command_manager.register(PantsChangeCommand, pants=services.pants, achievements=services.achievements)
        self._command_manager.register(MyPantsCommand, pants=services.pants)  # noqa: F405
        self._command_manager.register(PantsCollectionCommand, pants=services.pants)  # noqa: F405
        self._command_manager.register(PantsChannelTopCommand, pants=services.pants)  # noqa: F405
        self._command_manager.register(PantsRatingCommand)  # noqa: F405
        self._command_manager.register(WhoAmICommand)  # noqa: F405
        self._command_manager.register(LinkDisCommand)  # noqa: F405
        self._command_manager.register(LinkTgCommand)  # noqa: F405
        self._command_manager.register(LinkTiktokCommand)  # noqa: F405
        self._command_manager.register(LinkYoutubeCommand)  # noqa: F405
        self._command_manager.register(LinksCommand)  # noqa: F405
        self._command_manager.register(MemealertsLinkCommand)  # noqa: F405
        self._command_manager.register(SteamCommand)  # noqa: F405
        self._command_manager.register(BanCommand, twitch=twitch, bans=self._bans)  # noqa: F405
        self._command_manager.register(UnbanCommand, twitch=twitch, bans=self._bans)  # noqa: F405
        self._command_manager.register(CategoryCommand, stream_category=services.stream_category)  # noqa: F405
        for riot_command in RIOT_COMMANDS:
            self._command_manager.register(riot_command, riot_integration=services.riot_integration)

        # chat.register_event(ChatEvent.MESSAGE, on_message)
        logger.debug("On_message handler registered")
        # chat.start()
        self._chat = chat
        logger.info("Chat bot started!")

    @tracer.start_as_current_span("ChatBot: Sending message to Twitch")
    async def send_message(self, chat: User, message: str) -> None:
        """
        Send message to twitch chat.

        :param chat: Модель пользователя в БД или логин твича.
        :param message: Текст сообщения.
        """
        if not message:
            return
        if settings.app.direct_sending_messages:
            await self.send_message_via_api(chat, message)
        else:
            await self.send_message_via_broker(chat, message)
        if self._statistics is not None:
            self._statistics.inc(StatsType.MESSAGE_OUTGOING)
            # Уникальный канал для метрики ACTIVE_CHANNELS (subtype=outgoing).
            if chat.twitch_id is not None:
                try:
                    self._statistics.mark_channel("outgoing", int(chat.twitch_id))
                except (TypeError, ValueError):
                    pass

        # Замер времени обработки сообщения: от on_message до первого send_message
        # в той же задаче. Сбрасываем ContextVar, чтобы detached-таски (create_task
        # для драматических пауз IAmBotHandler, finish_raffle) не записали
        # завышенное время. Дополнительно проверяем id задачи — ContextVar
        # копируется в дочерние таски, но id текущей задачи у них другой.
        start = _message_processing_start.get()
        task_id = _message_processing_task.get()
        if start is not None and task_id is not None and task_id == id(asyncio.current_task()):
            elapsed_ms = int((monotonic() - start) * 1000)
            if self._statistics is not None:
                self._statistics.inc_timing(StatsType.MESSAGE_PROCESSING_TIME, value_ms=elapsed_ms)
        _message_processing_start.set(None)
        _message_processing_task.set(None)

    async def send_message_via_broker(self, chat: User, message: str) -> None:
        "/twitch/outgoing/chat/+"
        # await self._mqtt.publish()
        pass

    async def send_message_from_broker(self, data: dict[str, Any]) -> None:
        await self._twitch.send_chat_message(
            stream_channel_id=data["stream_channel_id"],
            stream_channel_login=data["stream_channel_login"],
            message=data["message"],
            reply_parent_message_id=data.get("reply_parent_message_id"),
            for_source_only=data.get("for_source_only"),
        )

    # async def send_message_via_irc(self, chat: User | str, message: str) -> None:
    #     """
    #     Send message to twitch chat via IRC.
    #
    #     :param chat: Модель пользователя в БД или логин твича.
    #     :param message: Текст сообщения.
    #     """
    #     if isinstance(chat, User):
    #         chat = chat.login_name
    #     elif not isinstance(chat, str):
    #         raise ValueError
    #     if message is None or len(message) == 0:
    #         logger.info(f"No message to send to channel `{chat}`")
    #         return
    #     logger.info(f"Sending message `{message}` to channel `{chat}`")
    #     await self._chat.send_message(chat.lower(), message)

    async def send_message_via_api(self, chat: User, message: str) -> None:
        """
        Send message to twitch chat via API.

        :param chat: Модель пользователя в БД.
        :param message: Текст сообщения.
        """

        await self._twitch.send_chat_message(
            stream_channel_id=chat.twitch_id,
            stream_channel_login=chat.login_name,
            message=message,
            reply_parent_message_id=None,
        )

    @asynccontextmanager
    @tracer.start_as_current_span("ChatBot: Get User")
    async def _get_user_with_settings_by_twitch_id(self, channel_id: str | int) -> AsyncIterator[User]:
        async with self._db_session_factory() as session:
            result = await session.execute(
                sa.select(User)
                # .with_for_update()
                .options(
                    joinedload(User.settings),
                    joinedload(User.links),
                    joinedload(User.memealerts),
                    joinedload(User.tts),
                    joinedload(User.riot),
                )
                .filter_by(twitch_id=str(channel_id))
            )
            user = result.scalar_one_or_none()
            if not user:
                logger.error("User id=%s not found", channel_id)
                raise UserNotFoundInDatabase
            # if not user.in_beta_test:
            #     logger.error(f"User {channel_name} not in beta test")
            #     raise NotInBetaTest
            # Транзакция загрузки закрывается до команд: соединение возвращается в пул, пока
            # команда ждёт внешние API (Riot, Twitch). Объекты остаются загруженными целиком —
            # у фабрики сессий expire_on_commit=False.
            await session.commit()
            yield user
            # Изменения объекта стримера (сейчас — только актуальный логин из сообщения) —
            # отдельной короткой транзакцией. Команды уже отработали: сбой записи не должен
            # ронять обработку сообщения, логин синхронизируется и при следующем входе на сайт.
            if session.dirty or session.new or session.deleted:
                try:
                    await session.commit()
                except Exception:
                    error_throttled(
                        logger, "chat:streamer_save", "Не удалось сохранить изменения стримера после команд"
                    )

    @tracer.start_as_current_span("ChatBot: Processing Message")
    async def on_message(self, raw_message: ChatMessageWebhookEventSchema | dict[str, Any]):
        if isinstance(raw_message, dict):
            message = ChatMessageWebhookEventSchema.model_validate(raw_message)
        else:
            message = raw_message

        # Старт обработки сообщения для метрики message_processing_time.
        # Используется в send_message (см. выше). Сбрасывается в None в момент
        # первого отправленного ответа. Дополнительно сохраняем id текущей задачи,
        # чтобы detached-таски (create_task) не записали завышенное время —
        # ContextVar копируется, но id задачи у дочерней таски другой.
        _message_processing_start.set(monotonic())
        _message_processing_task.set(id(asyncio.current_task()))

        channel = message.broadcaster_user_login

        logger.debug("Got message from channel=%s chatter=%s", channel, message.chatter_user_login)
        current_span = trace.get_current_span()
        if current_span.is_recording():
            current_span.set_attribute("msg.text", message.message.text)
            current_span.set_attribute("msg.channel", message.broadcaster_user_login)
            current_span.set_attribute("msg.chatter", message.chatter_user_login)

        # ── Баны (до загрузки стримера из БД: twitch-ID есть в самом сообщении) ──
        if await self._drop_for_bans(message, channel):
            _message_processing_start.set(None)
            _message_processing_task.set(None)
            return

        # ── Префильтр: сообщение не совпадает ни с одной командой/хендлером ──
        # Обходимся БЕЗ похода в БД (см. _try_fast_path).
        if await self._try_fast_path(message, channel):
            _message_processing_start.set(None)
            _message_processing_task.set(None)
            return

        # Полный путь. MESSAGE_INCOMING инкрементится ровно один раз на сообщение:
        # здесь — полный путь, в _try_fast_path (subtype="prefiltered") — быстрый,
        # в _drop_for_bans — забаненные.
        if self._statistics is not None:
            self._statistics.inc(StatsType.MESSAGE_INCOMING)

        async with self._get_user_with_settings_by_twitch_id(message.broadcaster_user_id) as user:
            if user.login_name != message.broadcaster_user_login:
                user.login_name = message.broadcaster_user_login
            user_settings: TwitchUserSettings = user.settings
            # Уникальный канал для метрики ACTIVE_CHANNELS (subtype=incoming).
            if self._statistics is not None and user.twitch_id is not None:
                try:
                    self._statistics.mark_channel("incoming", int(user.twitch_id))
                except (TypeError, ValueError):
                    pass
            # Список активных ведётся до команд и хендлеров. Прежняя активность автора
            # (до этого сообщения) известна только в момент записи — handle и возвращает её.
            previous_active = await self._user_list_manager.handle(channel, message)
            await self._command_manager.handle(user_settings, user, message)
            await self._handler_manager.handle(user_settings, user, message, previous_active=previous_active)

        await self._broadcast_message_to_sse(message)

        # Если ни один handler не ответил — всё равно сбрасываем ContextVar,
        # чтобы потенциально активная контекстная переменная не «протекла» в
        # следующий вызов этой же задачи (если она переиспользуется event loop'ом).
        _message_processing_start.set(None)
        _message_processing_task.set(None)

    async def _try_fast_path(self, message: ChatMessageWebhookEventSchema, channel: str) -> bool:
        """Префильтр до загрузки стримера из БД (после бан-гейта).

        Сообщение проверяется на совпадение с алиасами команд и
        ``is_candidate``-предикатами хендлеров — без учёта настроек стримера
        (промах по выключенной команде допустим). Если не совпало ни с чем —
        обслуживаем без единого запроса в БД: метрика incoming, список активных
        юзеров и SSE-broadcast не требуют стримера.

        :return: True — сообщение обслужено быстрым путём, полный путь не нужен.
        """
        if await self._command_manager.is_candidate(message):
            return False
        if await self._handler_manager.is_any_candidate(message):
            return False

        if self._statistics is not None:
            self._statistics.inc(StatsType.MESSAGE_INCOMING, subtype="prefiltered")
            try:
                self._statistics.mark_channel("incoming", int(message.broadcaster_user_id))
            except (TypeError, ValueError):
                pass
        await self._user_list_manager.handle(channel, message)
        await self._broadcast_message_to_sse(message)
        return True

    async def _drop_for_bans(self, message: ChatMessageWebhookEventSchema, channel: str) -> bool:
        """Бан-гейт сообщения (до загрузки стримера из БД — twitch-ID есть в самом сообщении).

        Фичи бана действуют на пользователя КАК НА ЗРИТЕЛЯ: молчит только сам
        забаненный. Канал стримера не отключается никаким баном — бот на нём
        продолжает работать с последними настройками (site-бан закрывает лишь
        доступ к сайту, см. ``security_helpers._ensure_not_banned``).

        :return: True — сообщение обслужено (banned-chatter: списки/SSE), но
            команды/хендлеры выполнять нельзя; вызывающий код выходит после
            сброса ContextVar.
        """
        if self._bans is None:
            return False
        if classify_chatter(message.badges, message.chatter_user_login) == ChatterRole.BOT:
            return False

        chatter_bans = await self._bans.get_effective(str(message.chatter_user_id))
        if not chatter_bans.is_banned(BanFeature.CHAT_BOT, str(message.broadcaster_user_id)):
            return False

        # Забанен на чат-бота (global — во всех чатах, channel — на этом канале):
        # команды/хендлеры не выполняем, но пользователь остаётся в списке
        # активных (цель команд) и в SSE-овервее чата. Без обращений к БД.
        if self._statistics is not None:
            self._statistics.inc(StatsType.MESSAGE_INCOMING)
            self._statistics.inc(StatsType.BAN_BLOCKED, subtype=BanFeature.CHAT_BOT.value)
        logger.debug("Skip commands for banned chatter `%s` on `%s`", message.chatter_user_login, channel)
        await self._user_list_manager.handle(channel, message)
        await self._broadcast_message_to_sse(message)
        return True

    async def _broadcast_message_to_sse(self, message: ChatMessageWebhookEventSchema) -> None:
        """Broadcast в SSE msg-канал для оверлеев с chat control (fire-and-forget)."""
        if self._sse_manager is None:
            return
        try:
            broadcaster_id = int(message.broadcaster_user_id)
            if await self._sse_manager.has_clients(broadcaster_id, SSEChannel.MESSAGE):
                role = classify_chatter(message.badges, message.chatter_user_login)
                emotes = [
                    {"id": f.emote.id, "text": f.text}
                    for f in message.message.fragments
                    if f.type == "emote" and f.emote
                ]
                payload = json.dumps(
                    {
                        "text": message.message.text,
                        "username": message.chatter_user_login,
                        "display_name": message.chatter_user_name,
                        "color": message.color,
                        "role": role.value,
                        "emotes": emotes,
                    },
                    ensure_ascii=False,
                )
                await self._sse_manager.broadcast(broadcaster_id, SSEChannel.MESSAGE, payload)
        except (TypeError, ValueError):
            pass

    async def update_bot_channels(self):
        logger.info("Updating bot channels")
        async with self._db_session_factory() as session:
            users_result = await session.execute(
                sa.select(User).join(TwitchUserSettings).filter(TwitchUserSettings.enable_chat_bot.is_(True))
            )
            users = users_result.scalars().all()
        desired_channels: set[User] = set(users)
        remove_channels: set[int] = set()

        # Получаем текущие подписки
        subs = await self._twitch.get_subscriptions()
        # logger.debug(f"Subscriptions: {subs.total}")
        # for s in subs:
        #     logger.debug(f"{s.id} | {s.type} | {s.status} | {s.condition}")
        # logger.debug("")
        current_channels = {
            sub.condition.get("broadcaster_user_id") for sub in subs if sub.type == "channel.chat.message"
        }

        if (
            settings.app.exception_to_many_unsubscribes
            and len(current_channels) - len(desired_channels) > settings.app.exception_to_many_unsubscribes
        ):
            raise ToManyChatUnsubscribesStartupException

        # Присоединяемся к новым каналам
        async for channel, success, response in self._twitch.subscribe_chat_messages(
            *(channel for channel in desired_channels if channel.twitch_id not in current_channels)
        ):
            if success:
                logger.info("Subscribed to EventSub chat messages for %s", channel.login_name)
            else:
                logger.error("Error to join user's channel as chat bot. User: `%s`", channel.login_name)
                if response.get("message") == "subscription missing proper authorization":
                    remove_channels.add(channel.id)

        # Отписываемся от ненужных каналов
        for sub in subs:
            if sub.type == "channel.chat.message" and sub.condition.get("broadcaster_user_id") not in {
                channel.twitch_id for channel in desired_channels
            }:
                await self._twitch.unsubscribe_event_sub(sub.id)
                logger.info("Unsubscribed from %s", sub.condition)

        # Удаляем из БД ненужные подписки
        if remove_channels:
            async with self._db_session_factory() as session:
                delete_banned = await session.execute(
                    sa.update(TwitchUserSettings)
                    .values(enable_chat_bot=False)
                    .where(TwitchUserSettings.user_id.in_(remove_channels))
                    .returning(TwitchUserSettings.user_id)
                )
                banned = delete_banned.scalars().all()
                await session.commit()
                logger.warning("User's, whose chat bot were disabled: %s", banned)

    async def get_commands(self, user: User) -> list[tuple[str, str, str]]:
        return await self._command_manager.get_commands_of_user(user)

    def count_active_users(self) -> int:
        """Число записей активных чаттеров по всем каналам (UserListManager, память процесса)."""
        return self._user_list_manager.count()

    def reset_active_users(self) -> int:
        """Забыть активных чаттеров на всех каналах (админский сброс, docs/redis.md)."""
        return self._user_list_manager.reset()

    async def get_last_active_users(self, user: User | str) -> list[tuple[str, str]]:
        result = []
        dt = time()
        for name, last_active in self._user_list_manager.get_active_users(
            user.login_name if isinstance(user, User) else user
        ):
            result.append((name, delay_to_seconds(dt - last_active) + " назад"))
        return result
