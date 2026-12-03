# ruff: noqa: S101

"""Юнит-тесты twitch/chat/commands/riot.py: команды данных привязанного Riot-аккаунта."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import twitch.chat.base.cooldown_command as cooldown_pkg
import twitch.chat.commands.riot as riot_commands_pkg
from config import settings
from database.models import TwitchUserSettings
from schemas.twitch import ChatMessageWebhookEventSchema
from services.riot import (
    RiotAuthError,
    RiotGame,
    RiotNotConfiguredError,
    RiotRateLimitError,
    RiotUnavailableError,
    RiotUnsupportedGameError,
)
from services.riot_integration import VALORANT_UNSUPPORTED_REPLY
from twitch.chat.base.base_command import Command
from twitch.chat.command_manager import CommandsManager
from twitch.chat.commands.riot import (
    RIOT_COMMAND_NAMES,
    RiotCommand,
    RiotLastGameCommand,
    RiotMainsCommand,
    RiotMatchCommand,
    RiotRankCommand,
    RiotRecentCommand,
    RiotTagCommand,
)
from twitch.state_manager import SMParam

ACCOUNT = SimpleNamespace(puuid="puuid-streamer")
UNAVAILABLE = "Riot сейчас не отвечает — попробуйте чуть позже"
REJECTED = "Riot отклоняет ключ бота — стример, обновите ключ на /admin"
UNCONFIGURED = "Riot не настроен на стороне бота — стример, задайте ключ на /admin"
UNSUPPORTED = "К сожалению, на данный момент Valorant не поддерживается :с"


@pytest.fixture(autouse=True)
def beta(monkeypatch):
    monkeypatch.setattr(settings.riot, "beta_users", "streamer")


def _spec(command, name, aliases, setting, method, chat_cd, user_cd):
    return SimpleNamespace(
        command=command,
        name=name,
        aliases=aliases,
        setting=setting,
        method=method,
        chat_cd=chat_cd,
        user_cd=user_cd,
    )


# Класс команды, имя, алиасы, тумблер, метод интеграции, КД на канал, КД на пользователя.
SPECS = [
    _spec(RiotRankCommand, "riot_rank", ["ранг", "elo"], "enable_riot_rank", "rank_text", 30, 60),
    _spec(RiotTagCommand, "riot_tag", ["тег", "тэг", "tag"], "enable_riot_tag", "opgg_text", 10, 30),
    _spec(RiotMatchCommand, "riot_match", ["матч"], "enable_riot_match", "match_text", 30, 60),
    _spec(RiotRecentCommand, "riot_recent", ["катки"], "enable_riot_recent", "recent_text", 120, 180),
    _spec(RiotMainsCommand, "riot_mains", ["чемпионы", "мейны", "мэйны"], "enable_riot_mains", "mains_text", 300, 600),
    _spec(RiotLastGameCommand, "riot_last", ["последняя", "ластовая"], "enable_riot_last", "last_game_text", 60, 120),
]
SPEC_IDS = [spec.name for spec in SPECS]


def _msg(text: str, *, login: str = "viewer") -> ChatMessageWebhookEventSchema:
    return ChatMessageWebhookEventSchema.model_validate(
        {
            "broadcaster_user_id": 1,
            "broadcaster_user_login": "streamer",
            "broadcaster_user_name": "Streamer",
            "chatter_user_id": 2,
            "chatter_user_login": login,
            "chatter_user_name": login.capitalize(),
            "message_id": str(uuid4()),
            "message": {"text": text, "fragments": []},
            "color": "#FFFFFF",
            "badges": [],
            "message_type": "text",
        }
    )


@pytest.fixture
def service(monkeypatch):
    fake = SimpleNamespace(
        rank_text=AsyncMock(return_value="Ранг: Золото IV, 86 LP (34W/49L)"),
        opgg_text=AsyncMock(return_value="Eat Me OwO#MEOW — https://op.gg/ru/lol/summoners/ru/Eat%20Me%20OwO-MEOW"),
        match_text=AsyncMock(return_value="Сейчас не в игре"),
        recent_text=AsyncMock(return_value="За последние 6 часов каток не было"),
        mains_text=AsyncMock(return_value="Мейны: Ахри (7)"),
        last_game_text=AsyncMock(return_value="Каток пока не было"),
    )
    container = SimpleNamespace(chat_bot=lambda: object(), riot_integration=lambda: fake)
    monkeypatch.setattr("container_runtime.get_container", lambda: container)
    return fake


@pytest.fixture
def streamer():
    return SimpleNamespace(login_name="streamer", riot=ACCOUNT)


def _command(command_cls, state_manager, send_message_mock):
    return command_cls(sm=state_manager, send_message=send_message_mock)


@pytest.mark.usefixtures("service")  # конструктор команды ходит в контейнер за chat_bot
class TestDefinitions:
    @pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
    def test_names_flags_and_cooldowns(self, state_manager, send_message_mock, spec):
        command = _command(spec.command, state_manager, send_message_mock)

        assert command.command_name == spec.name
        assert command.command_aliases == spec.aliases
        assert command.setting == spec.setting
        assert command.cooldown_timer_per_chat == spec.chat_cd
        assert command.cooldown_timer_per_user == spec.user_cd
        assert command.is_enabled(TwitchUserSettings(**{spec.setting: True})) is True
        assert command.is_enabled(TwitchUserSettings(**{spec.setting: False})) is False

    def test_riot_command_names_cover_every_riot_command(self):
        """RIOT_COMMAND_NAMES — из него /cmdlist понимает, что канал показывает Riot-команды."""
        assert RIOT_COMMAND_NAMES == {spec.name for spec in SPECS}

    def test_stub_text(self):
        """Текст заглушки — точная формулировка; тот же текст шлют обработчики вопросов."""
        assert VALORANT_UNSUPPORTED_REPLY == UNSUPPORTED
        assert RiotCommand.unsupported_reply == UNSUPPORTED

    def test_aliases_are_unique(self):
        """Менеджер команд складывает все алиасы в одно множество — коллизий быть не должно."""
        seen: set[str] = set()
        for spec in SPECS:
            for alias in spec.aliases:
                assert alias not in seen, alias
                seen.add(alias)


@pytest.mark.usefixtures("service")  # конструктор команды ходит в контейнер за chat_bot
class TestAnswers:
    @pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
    async def test_answers_from_integration(self, state_manager, send_message_mock, service, streamer, spec):
        command = _command(spec.command, state_manager, send_message_mock)

        await command.handle(streamer, _msg("!x"))

        method = getattr(service, spec.method)
        method.assert_awaited_once_with(ACCOUNT)
        send_message_mock.assert_sent(method.return_value)

    async def test_not_linked(self, state_manager, send_message_mock, service):
        streamer = SimpleNamespace(login_name="streamer", riot=None)
        command = _command(RiotRankCommand, state_manager, send_message_mock)

        await command.handle(streamer, _msg("!ранг"))

        send_message_mock.assert_sent("Riot-аккаунт не привязан :с")
        service.rank_text.assert_not_awaited()

    @pytest.mark.parametrize(
        ("exc", "reply"),
        [
            (RiotRateLimitError("429"), UNAVAILABLE),
            (RiotUnavailableError("503"), UNAVAILABLE),
            (RiotAuthError("401"), REJECTED),
            (RiotNotConfiguredError("no key"), UNCONFIGURED),
        ],
    )
    async def test_riot_failure_keeps_command_cooldown_free(
        self, state_manager, send_message_mock, service, streamer, monkeypatch, exc, reply
    ):
        """Сбой Riot: КД команды не сгорает — после короткой паузы ответ придёт."""
        service.rank_text.side_effect = exc
        command = _command(RiotRankCommand, state_manager, send_message_mock)

        await command.handle(streamer, _msg("!ранг"))
        send_message_mock.assert_sent(reply)

        # КД сбоя (15 с) и КД команды истекли — команда снова ходит в Riot и отвечает
        real_time = riot_commands_pkg.time
        for module in (riot_commands_pkg, cooldown_pkg):
            monkeypatch.setattr(module, "time", lambda: real_time() + 120)
        service.rank_text.side_effect = None
        await command.handle(streamer, _msg("!ранг"))
        send_message_mock.assert_sent("Ранг: Золото IV, 86 LP (34W/49L)")
        assert service.rank_text.await_count == 2

    @pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
    async def test_unsupported_game_answers_with_stub(self, state_manager, send_message_mock, service, streamer, spec):
        """VALORANT без ключа — не сбой: любая команда отвечает заглушкой."""
        getattr(service, spec.method).side_effect = RiotUnsupportedGameError(RiotGame.VAL)

        await _command(spec.command, state_manager, send_message_mock).handle(streamer, _msg("!x"))

        send_message_mock.assert_sent(UNSUPPORTED)

    async def test_unsupported_game_is_not_a_riot_failure(self, state_manager, send_message_mock, service, streamer):
        """Заглушка — штатный ответ: КД сбоя Riot не ставится."""
        service.rank_text.side_effect = RiotUnsupportedGameError(RiotGame.VAL)
        command = _command(RiotRankCommand, state_manager, send_message_mock)

        await command.handle(streamer, _msg("!ранг"))

        send_message_mock.assert_sent(UNSUPPORTED)
        failure = await state_manager.get_state(
            channel="streamer", command="riot_rank_riot_failure", param=SMParam.COOLDOWN
        )
        assert failure is None

    async def test_failure_cooldown_stops_spam(self, state_manager, send_message_mock, service, streamer):
        """Пока Riot лежит, каждый вызов не ходит в Riot и не строчит в чат."""
        service.rank_text.side_effect = RiotUnavailableError("503")
        command = _command(RiotRankCommand, state_manager, send_message_mock)

        for _ in range(6):
            await command.handle(streamer, _msg("!ранг"))

        assert service.rank_text.await_count == 1
        send_message_mock.assert_sent(UNAVAILABLE)

    async def test_silent_outside_beta(self, state_manager, send_message_mock, service, streamer, monkeypatch):
        """Удаление из RIOT_BETA_USERS отзывает команды, даже если тумблер остался включён."""
        monkeypatch.setattr(settings.riot, "beta_users", "somebody")

        for spec in SPECS:
            await _command(spec.command, state_manager, send_message_mock).handle(streamer, _msg("!x"))

        for spec in SPECS:
            getattr(service, spec.method).assert_not_awaited()
        send_message_mock.assert_not_sent()

    async def test_cooldown_is_silent(self, state_manager, send_message_mock, service, streamer):
        command = _command(RiotTagCommand, state_manager, send_message_mock)

        await command.handle(streamer, _msg("!тег"))
        await command.handle(streamer, _msg("!тег"))

        # Второй вызов снят КД — ответ пустой, в интеграцию не ходили
        assert [message for _chat, message in send_message_mock._calls if message] == [  # noqa: SLF001
            service.opgg_text.return_value
        ]
        service.opgg_text.assert_awaited_once()


@pytest.mark.usefixtures("service")  # конструктор команды ходит в контейнер за chat_bot
class TestAvailability:
    """Закрытая бета на уровне менеджера команд: вне RIOT_BETA_USERS команд словно нет —

    они не попадают ни в /cmdlist, ни в диспетчер, даже если тумблеры остались включены."""

    @pytest.fixture
    def manager(self, state_manager, send_message_mock) -> CommandsManager:
        manager = CommandsManager(state_manager, send_message_mock, None)
        for spec in SPECS:
            manager.register(spec.command)
        return manager

    @pytest.fixture
    def channel(self, streamer) -> SimpleNamespace:
        """Канал со всеми включёнными тумблерами Riot — как после удаления логина из беты."""
        streamer.settings = TwitchUserSettings(**{spec.setting: True for spec in SPECS}, allow_shared_chat=True)
        return streamer

    async def test_in_beta_commands_are_listed_and_dispatched(self, manager, channel, service, send_message_mock):
        listed = await manager.get_commands_of_user(channel)

        assert [name for name, _, _ in listed] == [spec.name for spec in SPECS]
        await manager.handle(channel.settings, channel, _msg("!ранг"))
        service.rank_text.assert_awaited_once()
        send_message_mock.assert_sent(service.rank_text.return_value)

    async def test_outside_beta_commands_are_not_listed(self, manager, channel, monkeypatch):
        monkeypatch.setattr(settings.riot, "beta_users", "somebody")

        assert await manager.get_commands_of_user(channel) == []

    async def test_outside_beta_commands_are_not_dispatched(
        self, manager, channel, monkeypatch, service, send_message_mock
    ):
        monkeypatch.setattr(settings.riot, "beta_users", "somebody")

        for spec in SPECS:
            await manager.handle(channel.settings, channel, _msg(f"!{spec.aliases[0]}"))

        for spec in SPECS:
            getattr(service, spec.method).assert_not_awaited()
        send_message_mock.assert_not_sent()

    async def test_revoking_beta_hides_commands_at_once(self, manager, channel, monkeypatch):
        assert len(await manager.get_commands_of_user(channel)) == len(SPECS)

        monkeypatch.setattr(settings.riot, "beta_users", "somebody")

        assert await manager.get_commands_of_user(channel) == []

    @pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
    def test_other_commands_are_not_affected(self, spec):
        """Хук доступности касается только Riot: у остальных команд он всегда True."""
        assert Command.is_available_for(None, "anyone") is True  # type: ignore[arg-type]
        assert spec.command.is_available_for(None, SimpleNamespace(login_name="nobody")) is False  # type: ignore[arg-type]
