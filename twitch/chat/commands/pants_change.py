import logging
from time import time

from opentelemetry import trace

from database.models import TwitchUserSettings, User
from schemas.twitch import ChatMessageWebhookEventSchema
from services.achievements import AchievementsService
from services.pants import PantsService
from twitch.chat.base.base_command import Command
from twitch.chat.command_manager import text_without_reply_prefix
from twitch.chat.commands.pants import PantsRaffleMixin, get_live_raffle_target
from twitch.state_manager import SMParam, StateManager, cooldown_ttl
from twitch.user_list_manager import UserListManager

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

# Как часто можно менять трусы без ожидания недельного авто-ресета
PANTS_CHANGE_COOLDOWN_SEC = 6 * 60 * 60
# Мягкий антифлуд на канал
PANTS_CHANGE_CHAT_COOLDOWN_SEC = 3


class PantsChangeCommand(PantsRaffleMixin, Command):
    """``!сменитьтрусы`` — перегенерировать вид своей пары.

    Старая пара тут же уходит в обычный 60-секундный розыгрыш среди чата
    (сменивший участвует наравне). Без принудительной смены вид и так
    перегенерируется через неделю (авто-ресет при следующем розыгрыше).

    Не наследует SimpleCDCommand: 6-часовой КД вешается **только при успешной
    смене** (отказы «идёт розыгрыш»/«не вижу тебя»/сбой БД не должны штрафовать
    юзера на 6 часов); канальный КД 3с — молчаливый антифлуд.
    """

    command_name = "pants_change"
    command_aliases = ["сменитьтрусы", "сменатрусов", "changepants"]
    command_description = "Сменить свои трусы и разыграть старые"

    def __init__(
        self,
        sm: StateManager,
        send_message,
        db_session_factory=None,
        *,
        chatters: UserListManager | None = None,
        pants: PantsService,
        achievements: AchievementsService,
    ):
        super().__init__(sm, send_message, db_session_factory, chatters=chatters)
        self._pants = pants
        self._achievements = achievements

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    @tracer.start_as_current_span("ChatBot: Pants Change Command: Handle")
    async def handle(self, streamer: User, message: ChatMessageWebhookEventSchema):
        await super().handle(streamer, message)
        user: str = message.chatter_user_name
        user_id: int = message.chatter_user_id

        last_channel_call = await self._state_manager.get_state(
            channel=streamer.login_name, command=self.command_name, param=SMParam.COOLDOWN
        )
        if last_channel_call and time() - last_channel_call < PANTS_CHANGE_CHAT_COOLDOWN_SEC:
            return
        await self._state_manager.set_state(
            value=time(),
            channel=streamer.login_name,
            command=self.command_name,
            param=SMParam.COOLDOWN,
            ttl=cooldown_ttl(PANTS_CHANGE_CHAT_COOLDOWN_SEC),
        )

        last_user_call = await self._state_manager.get_state(
            channel=streamer.login_name, command=self.command_name, user=user_id, param=SMParam.COOLDOWN
        )
        if last_user_call and time() - last_user_call < PANTS_CHANGE_COOLDOWN_SEC:
            await self.send_response(chat=streamer, message=f"@{user} зачем? они ведь ещё чистые!")
            return

        response = await self._handle(streamer, user, text_without_reply_prefix(message))
        await self.send_response(chat=streamer, message=response)

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        logger.debug("Handle pants change")

        # Пока идёт розыгрыш — новый не стартуем (потерянный после рестарта/сбоя
        # финишёра чистится внутри проверки и пропускает смену)
        pants_user = await get_live_raffle_target(self._state_manager, streamer.login_name)
        if pants_user:
            return f"Невозможно поменять трусы, пока не разыграли трусы @{pants_user}"

        target = await self.chatters.get_active_chatter(streamer.login_name, user)
        if target is None:
            return "Не вижу тебя в чате :<"

        try:
            old_style, new_style = await self._pants.change_style(target.twitch_id, target.login, target.name)
        except Exception:
            logger.warning("Pants: change_style failed", exc_info=True)
            return "Что-то сломалось в стиралке, и трусы не поменялись :с Попробуй ещё раз чуть позже!"

        # Смена состоялась — только теперь штрафуем 6-часовым КД. ttl обязателен:
        # ключ должен пережить КД (дефолтный TTL стейта и без этого длиннее, но
        # явный срок не даёт привязаться к дефолту, если его уменьшат)
        await self._state_manager.set_state(
            value=time(),
            channel=streamer.login_name,
            command=self.command_name,
            user=target.twitch_id,
            param=SMParam.COOLDOWN,
            ttl=cooldown_ttl(PANTS_CHANGE_COOLDOWN_SEC),
        )

        if old_style is None:
            return (
                f"@{user} натягивает свои первые {new_style.title()}!"
                f" Поздравляем с новыми трусами, они тебе очень идут!"
            )

        # Сначала стейт розыгрыша (чтобы «+» не потерялись), потом анонс ответом
        await self.start_raffle(streamer, target, old_style, mode="change")
        return (
            f"@{user} снимает свои {old_style.title()} и добровольно отдаёт их в розыгрыш,"
            f" тем временем натягивая на себя новые {new_style.title()}."
            f" Поздравляем с новыми трусами, они тебе очень идут!"
            f" Ставьте '+' в чат, чтобы забрать старые!"
        )
