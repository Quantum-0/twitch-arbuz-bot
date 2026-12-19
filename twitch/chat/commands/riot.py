"""Команды Riot Games — данные привязанного Riot-аккаунта (docs/riot.md).

Базовый ``RiotCommand`` держит предусловия: канал в закрытой бете, аккаунт привязан,
Riot ответил. Сбой Riot не сжигает КД команды — ``SimpleCDCommand`` снимает его, когда
обработчик не ответил текстом, и вместо этого шлёт ``unanswered_reply``; чтобы каждый
вызов при сбое не ходил в Riot и не строчил в чат, на канал ставится короткий КД сбоя.
"""

import logging
from time import time

from database.models import RiotAccount, TwitchUserSettings, User
from schemas.twitch import ChatMessageWebhookEventSchema
from services.riot import RiotAuthError, RiotError, RiotNotConfiguredError, RiotUnsupportedGameError
from services.riot_integration import VALORANT_UNSUPPORTED_REPLY, RiotIntegrationService
from twitch.chat.base.cooldown_command import SimpleCDCommand
from twitch.state_manager import SMParam, StateManager
from twitch.user_list_manager import UserListManager

logger = logging.getLogger(__name__)

# После сбоя Riot отвечаем в канал не чаще раза в столько секунд: иначе каждый вызов
# платит живым запросом к Riot и строчит «Riot не отвечает».
FAILURE_COOLDOWN_S = 15


class RiotCommand(SimpleCDCommand):
    """Команда, читающая данные привязанного Riot-аккаунта."""

    unanswered_reply = "Riot сейчас не отвечает — попробуйте чуть позже"
    # Riot отклоняет ключ (истёк development-ключ): стримеру видно, что чинить.
    rejected_reply = "Riot отклоняет ключ бота — стример, обновите ключ на /admin"
    # Ключа нет вовсе.
    unconfigured_reply = "Riot не настроен на стороне бота — стример, задайте ключ на /admin"
    # Игра не поддерживается (VALORANT без ключа) — штатный ответ, а не сбой.
    unsupported_reply = VALORANT_UNSUPPORTED_REPLY

    # Имя тумблера в TwitchUserSettings, включающего команду.
    setting: str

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

    def is_available_for(self, streamer: User) -> bool:
        # Закрытая бета: вне RIOT_BETA_USERS команда не выполняется и не попадает
        # в /cmdlist, даже если тумблер остался включённым.
        return RiotIntegrationService.in_beta(streamer.login_name)

    async def handle(self, streamer: User, message: ChatMessageWebhookEventSchema):
        # Менеджер уже отфильтровал каналы вне беты (is_available_for); проверка
        # остаётся и здесь — команду вызывают и напрямую.
        if not self.is_available_for(streamer):
            return
        last_failure = await self._state_manager.get_state(
            channel=streamer.login_name, command=self._failure_key, param=SMParam.COOLDOWN
        )
        if last_failure is not None and time() - last_failure < FAILURE_COOLDOWN_S:
            logger.debug("Skip command %s: Riot failed on channel recently", self.command_name)
            return
        await super().handle(streamer, message)

    @property
    def _failure_key(self) -> str:
        return f"{self.command_name}_riot_failure"

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        account: RiotAccount | None = streamer.riot
        if account is None:
            return "Riot-аккаунт не привязан :с"
        try:
            return await self._answer(account)
        except RiotUnsupportedGameError:
            # Это не сбой Riot: КД сбоя не ставим — следующая команда ответит сразу.
            return self.unsupported_reply
        except RiotError as exc:
            await self._state_manager.set_state(
                time(), channel=streamer.login_name, command=self._failure_key, param=SMParam.COOLDOWN
            )
            # 401/нет ключа — проблема настройки, её видно на /admin; остальное — штатные сбои.
            level = logging.WARNING if isinstance(exc, RiotAuthError | RiotNotConfiguredError) else logging.INFO
            logger.log(level, "Riot command %s on channel %s: %r", self.command_name, streamer.login_name, exc)
            if isinstance(exc, RiotNotConfiguredError):
                return self.unconfigured_reply
            if isinstance(exc, RiotAuthError):
                return self.rejected_reply
            return None

    async def _answer(self, account: RiotAccount) -> str | None:
        raise NotImplementedError

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return ""


class RiotRankCommand(RiotCommand):
    command_name = "riot_rank"
    command_aliases = ["ранг", "elo"]
    command_description = "Официальный ранг в League of Legends и TFT (как в клиенте)"
    cooldown_timer_per_chat = 30
    cooldown_timer_per_user = 60
    setting = "enable_riot_rank"

    async def _answer(self, account: RiotAccount) -> str | None:
        return await self._riot.rank_text(account)


class RiotTagCommand(RiotCommand):
    command_name = "riot_tag"
    command_aliases = ["тег", "тэг", "tag"]
    command_description = "Riot ID стримера и ссылка на профиль op.gg"
    cooldown_timer_per_chat = 10
    cooldown_timer_per_user = 30
    setting = "enable_riot_tag"

    async def _answer(self, account: RiotAccount) -> str | None:
        return await self._riot.opgg_text(account)


class RiotMatchCommand(RiotCommand):
    command_name = "riot_match"
    command_aliases = ["матч"]
    command_description = "Что идёт прямо сейчас: режим, время и чемпион"
    cooldown_timer_per_chat = 30
    cooldown_timer_per_user = 60
    setting = "enable_riot_match"

    async def _answer(self, account: RiotAccount) -> str | None:
        return await self._riot.match_text(account)


class RiotRecentCommand(RiotCommand):
    command_name = "riot_recent"
    command_aliases = ["катки"]
    command_description = "Сколько и в какие режимы сыграно за последние 6 часов"
    cooldown_timer_per_chat = 120
    cooldown_timer_per_user = 180
    setting = "enable_riot_recent"

    async def _answer(self, account: RiotAccount) -> str | None:
        return await self._riot.recent_text(account)


class RiotMainsCommand(RiotCommand):
    command_name = "riot_mains"
    command_aliases = ["чемпионы", "мейны", "мэйны"]
    command_description = "Топ чемпионов по мастерству"
    cooldown_timer_per_chat = 300
    cooldown_timer_per_user = 600
    setting = "enable_riot_mains"

    async def _answer(self, account: RiotAccount) -> str | None:
        return await self._riot.mains_text(account)


class RiotLastGameCommand(RiotCommand):
    command_name = "riot_last"
    command_aliases = ["последняя", "ластовая"]
    command_description = "Итог последней катки"
    cooldown_timer_per_chat = 60
    cooldown_timer_per_user = 120
    setting = "enable_riot_last"

    async def _answer(self, account: RiotAccount) -> str | None:
        return await self._riot.last_game_text(account)


# Все команды Riot одним списком: регистрация в ChatBot и страница /cmdlist (по ней
# понимает, что канал показывает Riot-команды) берут его отсюда.
RIOT_COMMANDS: tuple[type[RiotCommand], ...] = (
    RiotRankCommand,
    RiotTagCommand,
    RiotMatchCommand,
    RiotRecentCommand,
    RiotMainsCommand,
    RiotLastGameCommand,
)
# В базовом Command command_name объявлен property, у команд — обычный атрибут класса.
RIOT_COMMAND_NAMES = frozenset(command.command_name for command in RIOT_COMMANDS)  # type: ignore[misc]
