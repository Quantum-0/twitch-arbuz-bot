"""Ответы на вопросы о Riot-аккаунте стримера: «с кем играешь?», «кого мейнишь?», «как прошла последняя катка?».

Срабатывают только когда вопрос адресован стримеру: в тексте нет тегов (@ник),
это не ответ на чужое сообщение и пишет не сам стример/бот. Канал должен быть в бете,
Riot-аккаунт — привязан, соответствующий тумблер — включён. КД на канал — отдельный
для каждого из трёх вопросов и не общий с одноимённой командой (docs/riot.md).
"""

import logging
import re
from time import time

from database.models import RiotAccount, TwitchUserSettings, User
from schemas.enums import ChatterRole
from schemas.twitch import ChatMessageWebhookEventSchema
from services.riot import RiotError, RiotUnsupportedGameError
from services.riot_integration import VALORANT_UNSUPPORTED_REPLY, RiotIntegrationService
from twitch.chat.handlers.handlers import CommonMessagesHandler, HandlerResult
from twitch.state_manager import SMParam, StateManager
from twitch.user_list_manager import UserListManager
from utils.chat_roles import classify_chatter

logger = logging.getLogger(__name__)

CHANNEL_COOLDOWN_SECONDS = 5 * 60

# Любой тег в тексте — вопрос адресован не стримеру.
_RE_MENTION = re.compile(r"@\w+", re.UNICODE)

# Начало сообщения: необязательное обращение до запятой («квант, ») и слова-связки («ну», «вы»).
_PREFIX = r"^(?:[^,\n!?]{1,24},\s*)?(?:(?:ну|и|а|так|вы|блин|короче)\s+)*"
# Фраза должна заканчивать сообщение: дальше только знаки и эмодзи, но не слова —
# «кто в пати с дэдом?», «кто мейн Акали?», «как прошла последняя серия?» — вопросы не стримеру.
_END = r"(?=[^\w]*$)"
# Слова, которые могут стоять после фразы и относиться к тому же вопросу.
_PARTY_TAIL = r"(?:\s+(?:сейчас|сегодня|прямо\s+сейчас|у\s+тебя|с\s+тобой|в\s+(?:этой|этой\s+же)\s+(?:катке|игре)))*"
_MAINS_TAIL = r"(?:\s+(?:сейчас|сегодня|обычно|у\s+тебя|сейчас\s+у\s+тебя|обычно\s+у\s+тебя))*"
# «как последняя катка прошла?» — глагол может стоять после существительного.
_LAST_TAIL = (
    r"(?:\s+(?:катк[ауи]|игр[ауы]|матч\w*|ранг\w*|флекс\w*|aram|арам\w*|tft|тифтити|тфт\w*))?"
    r"(?:\s+(?:прош\w+|получи\w+|законч\w+))?"
)

# «с кем играешь?», «с кем катаешь?», «кто в пати?», «кто в пати с тобой?», «кто у тебя в тиме?»
_RE_PARTY = re.compile(
    _PREFIX + r"(?:с\s+кем\s+(?:ты\s+|вы\s+)?(?:сейчас\s+|сегодня\s+)?(?:игра(?:ешь|ете|ли)|ката(?:ешь|ете|ли))"
    r"|кто\s+(?:сейчас\s+|сегодня\s+)?(?:у\s+тебя\s+)?(?:с\s+тобой\s+)?"
    r"(?:в\s+пати|в\s+тиме|твой\s+тиммейт\w*|твои?\s+тиммейты?\w*|с\s+тобой\s+в\s+пати))" + _PARTY_TAIL + _END,
    re.IGNORECASE,
)

# «кого мейнишь?», «кто твой мейн?», «кем (сейчас) играешь?», «кто любимый чемпион?»
_RE_MAINS = re.compile(
    _PREFIX + r"(?:кого\s+(?:ты\s+)?(?:обычно\s+|чаще\s+всего\s+|вообще\s+)?мейни(?:шь|те|л|ли)"
    r"|кто\s+(?:у\s+тебя\s+)?(?:тво[ий]\s+|твоя\s+)?(?:главн(?:ый|ая|ые)\s+|основн(?:ой|ая|ые)\s+|любим(?:ый|ая|ые)\s+)?мейны?"
    # «(а) кем играешь?» — но не «с кем играешь?»: это вопрос про пати.
    r"|(?<!\bс\s)кем\s+(?:(?:ты\s+)|(?:сейчас|обычно|чаще\s+всего|в\s+основном)\s+){0,3}(?:игра(?:ешь|ете|л|ли))"
    r"|(?:кто|какой|какая)\s+(?:у\s+тебя\s+)?(?:тво[ий]\s+|твоя\s+)?(?:сам(?:ый|ая)\s+)?любим(?:ый|ая)\s+"
    r"(?:чемпион|чамп|герой|персонаж))" + _MAINS_TAIL + _END,
    re.IGNORECASE,
)

# «как прошла последняя катка?», «как прошла последняя?», «как сыграли?», «выиграли ласт(овую)?»
_RE_LAST = re.compile(
    _PREFIX
    + r"(?:как\s+(?:(?:прош\w+|получи\w+|вышл\w+|зашл\w+|законч\w+)\s+)?(?:последн(?:яя|юю|ей|ие|ые)|ластов\w*|ласт)"
    + _LAST_TAIL
    + r"|как\s+сыграли"
    + r"|выигра\w*\s+(?:ли\s+)?(?:вы\s+)?(?:ласт\w*|последн(?:юю|яя|ие|ые))"
    + r"|(?:ласт\w*|последн\w+)\s+(?:катк\w+\s+)?выигра\w*)"
    + _END,
    re.IGNORECASE,
)


class RiotQuestionHandler(CommonMessagesHandler):
    """Базовый хендлер вопроса: адресация стримеру, привязка, КД на канал."""

    # Ключ КД в StateManager и тумблер, включающий хендлер.
    cooldown_key: str
    setting: str
    pattern: re.Pattern[str]

    def __init__(
        self,
        sm: StateManager,
        send_message,
        db_session_factory=None,
        *,
        chatters: UserListManager | None = None,
        riot_integration: RiotIntegrationService,
    ):
        super().__init__(sm, send_message, db_session_factory, chatters=chatters)
        self._riot = riot_integration

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return getattr(streamer_settings, self.setting)

    async def is_candidate(self, message: ChatMessageWebhookEventSchema) -> bool:
        if message.reply is not None or _RE_MENTION.search(message.message.text):
            return False
        return self.pattern.search(message.message.text) is not None

    async def handle(self, streamer: User, message: ChatMessageWebhookEventSchema) -> HandlerResult:
        text = message.message.text.strip()
        if message.reply is not None or text.startswith("!") or _RE_MENTION.search(text):
            return HandlerResult.SKIPED
        if classify_chatter(message.badges, message.chatter_user_login) in (ChatterRole.STREAMER, ChatterRole.BOT):
            return HandlerResult.SKIPED
        if self.pattern.search(text) is None:
            return HandlerResult.SKIPED
        # Закрытая бета: удаление канала из RIOT_BETA_USERS отзывает ответы сразу.
        if not RiotIntegrationService.in_beta(streamer.login_name):
            return HandlerResult.SKIPED
        account: RiotAccount | None = streamer.riot
        if account is None or await self.is_on_cooldown(streamer):
            return HandlerResult.SKIPED
        # КД ставим до ответа: каждое сообщение обрабатывается в своей задаче, и без этого
        # несколько одновременных вопросов дали бы несколько одинаковых ответов.
        await self._mark(streamer)
        try:
            answer = await self.answer(account)
        except RiotUnsupportedGameError:
            # Игра не поддерживается (VALORANT без ключа) — отвечаем заглушкой, КД остаётся.
            answer = VALORANT_UNSUPPORTED_REPLY
        except RiotError as exc:
            await self._unmark(streamer)
            logger.info("Riot question %s on channel %s: %r", self.cooldown_key, streamer.login_name, exc)
            return HandlerResult.SKIPED
        if answer is None:
            await self._unmark(streamer)
            return HandlerResult.SKIPED
        try:
            await self.send_response(chat=streamer, message=f"@{message.chatter_user_name}, {answer}")
        except Exception:
            # Ответ не ушёл — не держим канал на КД впустую.
            await self._unmark(streamer)
            raise
        return HandlerResult.HANDLED

    async def answer(self, account: RiotAccount) -> str | None:
        raise NotImplementedError

    async def is_on_cooldown(self, streamer: User) -> bool:
        last = await self._state_manager.get_state(
            channel=streamer.login_name, command=self.cooldown_key, param=SMParam.COOLDOWN
        )
        return last is not None and time() - last < CHANNEL_COOLDOWN_SECONDS

    async def _mark(self, streamer: User) -> None:
        await self._state_manager.set_state(
            time(), channel=streamer.login_name, command=self.cooldown_key, param=SMParam.COOLDOWN
        )

    async def _unmark(self, streamer: User) -> None:
        await self._state_manager.del_state(
            channel=streamer.login_name, command=self.cooldown_key, param=SMParam.COOLDOWN
        )


class RiotPartyHandler(RiotQuestionHandler):
    """«С кем играешь?» / «Кто в пати?» — тиммейты, привязанные к боту."""

    cooldown_key = "riot_question_party"
    setting = "enable_riot_party"
    pattern = _RE_PARTY

    async def answer(self, account: RiotAccount) -> str | None:
        return await self._riot.party_text(account)


class RiotMainsQuestionHandler(RiotQuestionHandler):
    """«Кого мейнишь?» — только пока стример в игре."""

    cooldown_key = "riot_question_mains"
    setting = "enable_riot_mains"
    pattern = _RE_MAINS

    async def answer(self, account: RiotAccount) -> str | None:
        # Вопрос про текущую игру: вне игры не отвечаем (docs/riot.md).
        if await self._riot.live_game(account) is None:
            return None
        return await self._riot.mains_text(account)


class RiotLastGameQuestionHandler(RiotQuestionHandler):
    """«Как последняя катка прошла?» — итог последней катки."""

    cooldown_key = "riot_question_last"
    setting = "enable_riot_last"
    pattern = _RE_LAST

    async def answer(self, account: RiotAccount) -> str | None:
        return await self._riot.last_game_text(account)
