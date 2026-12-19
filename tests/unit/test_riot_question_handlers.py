# ruff: noqa: S101, ARG001, ARG002

"""Юнит-тесты twitch/chat/handlers/riot_questions.py: «с кем играешь?», «кого мейнишь?», «как последняя катка?».

Проверяем формулировки-триггеры (и отсутствие ложных срабатываний) и условия
срабатывания: вопрос адресован стримеру, аккаунт привязан, КД на канал.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from config import settings
from database.models import TwitchUserSettings
from schemas.twitch import ChatMessageWebhookEventSchema
from services.riot import RiotGame, RiotUnavailableError, RiotUnsupportedGameError
from twitch.chat.commands.riot import (
    RiotLastGameCommand,
    RiotMainsCommand,
)
from twitch.chat.handlers.handlers import HandlerResult
from twitch.chat.handlers.riot_questions import (
    _RE_LAST,
    _RE_MAINS,
    _RE_PARTY,
    CHANNEL_COOLDOWN_SECONDS,
    RiotLastGameQuestionHandler,
    RiotMainsQuestionHandler,
    RiotPartyHandler,
)

PARTY_QUESTIONS = [
    "с кем играешь?",
    "с кем ты играешь",
    "С кем сейчас играете?",
    "с кем катаешь",
    "с кем вы играете?",
    "с кем играли?",
    "кто в пати?",
    "кто в пати с тобой?",
    "кто у тебя в пати",
    "кто твой тиммейт?",
    "а с кем ты катаешь?",
    "кто в пати у тебя?",
    "кто сейчас в пати?",
    "кто сегодня в пати?",
    "с кем играешь сейчас?",
    "с кем играешь в этой катке?",
    "квант, с кем играешь?",
    "эй, кто в пати?",
    "ну с кем играешь?",
    "кто в пати? 😺",
]
MAINS_QUESTIONS = [
    "кого мейнишь?",
    "кого ты мейнишь",
    "Кого обычно мейните?",
    "кого мейнил?",
    "кто твой мейн?",
    "кто мейн?",
    "кто мейн у тебя?",
    "кто твой любимый мейн?",
    "кто твои мейны?",
    "кто главный мейн?",
    "кем чаще всего играешь?",
    "кем играешь",
    "кем ты обычно играешь?",
    "кем сейчас играешь?",
    "а кем играешь?",
    "кто твой любимый чемпион?",
    "какая любимая чамп?",
    "кто любимый персонаж? 😹",
]
LAST_QUESTIONS = [
    "как последняя катка прошла?",
    "как последние катки прошли?",
    "как прошла последняя катка?",
    "как прошла последняя?",
    "как последняя?",
    "как прошёл ласт?",
    "как прошёл ластовую?",
    "как прошёл последнюю?",
    "как закончилась последняя?",
    "как ластовая?",
    "как сыграли?",
    "как сыграли",
    "ну как сыграли?",
    "и как сыграли?",
    "и как последняя?",
    "выиграли ласт?",
    "выиграли ластовую?",
    "выиграл ласт",
    "выиграл ли последнюю?",
    "выиграли ли последнюю?",
    "ластовую выиграли?",
    "ласт выиграли?",
    "вы последнюю выиграли?",
    "ну как ласт?",
    "как ласт",
]
NOT_QUESTIONS = [
    # другие темы
    "что за игра",
    "как дела",
    "кто сегодня стримит?",
    "играю во что хочу",
    "как прошло последнее катание",
    # про других / не вопрос стримеру
    "кто мейн у Акали?",
    "кого мейнишь у дэда?",
    "кто мейн Акали?",
    "кто любимый герой в доте?",
    "кто мейнит Ахри?",
    "кем играть за мид?",
    "кем лучше играть?",
    "кем играешь против Акали?",
    "с кем играет дэд?",
    "с кем играешь завтра?",
    "с кем играешь катки?",
    "кто в пати у него?",
    "кто в пати с дэдом?",
    "кто в пати с ним?",
    "кто в пати на clash?",
    "кто в пати, у него сколько побед?",
    "кто в группе?",
    "кто в группе в телеге?",
    "кто в дуо?",
    "кто-то в пати со мной?",
    "кто в патикоте?",
    "выиграли ли финал?",
    "последняя серия была крутая",
    "как прошла последняя серия?",
    "как прошла последняя тренировка?",
    "как ласт тайм?",
    "как последние патчноуты?",
    "как сыграла последняя серия?",
    "как сыграли вчера?",
    # команды — не вопросы
    "!ранг",
    "!катки",
    # «как сыграли» внутри длинной фразы про другое
    "вчера смотрел, как сыграли финал, было эпично",
    "не знаю, как сыграли параде в найте",
    "кто мейн у Акали",
    "кто в пати у него",
    "кто твой тиммейт у дэда?",
    "как ласточка летает",
    "выиграли ли финал",
    "как последняя серия?",
]


def _msg(
    text: str,
    *,
    login: str = "viewer",
    badges: tuple[str, ...] = (),
    reply_to: str | None = None,
) -> ChatMessageWebhookEventSchema:
    event = {
        "broadcaster_user_id": 1,
        "broadcaster_user_login": "streamer",
        "broadcaster_user_name": "Streamer",
        "chatter_user_id": 2,
        "chatter_user_login": login,
        "chatter_user_name": login.capitalize(),
        "message_id": str(uuid4()),
        "message": {"text": text, "fragments": []},
        "color": "#FFFFFF",
        "badges": [{"set_id": set_id, "id": "", "info": ""} for set_id in badges],
        "message_type": "text",
    }
    if reply_to is not None:
        event["reply"] = {
            "parent_message_id": str(uuid4()),
            "parent_message_body": "hi",
            "parent_user_id": "3",
            "parent_user_name": reply_to,
            "parent_user_login": reply_to.lower(),
            "thread_message_id": str(uuid4()),
            "thread_user_id": "3",
            "thread_user_name": reply_to,
            "thread_user_login": reply_to.lower(),
        }
    return ChatMessageWebhookEventSchema.model_validate(event)


ACCOUNT = SimpleNamespace(puuid="puuid-streamer")


@pytest.fixture(autouse=True)
def beta(monkeypatch):
    monkeypatch.setattr(settings.riot, "beta_users", "streamer")


@pytest.fixture
def service():
    fake = SimpleNamespace(
        party_text=AsyncMock(return_value="Играем с @a и @b"),
        mains_text=AsyncMock(return_value="Мейны: Ахри (7)"),
        last_game_text=AsyncMock(return_value="Последняя: Ранговая соло/дуо — победа, чемпион Ахри, 8/3/12, 24:15"),
        live_game=AsyncMock(return_value=SimpleNamespace(game="lol")),
    )
    return fake


@pytest.fixture
def streamer():
    return SimpleNamespace(login_name="streamer", riot=ACCOUNT)


def _handler(handler_cls, state_manager, send_message_mock, service):
    return handler_cls(sm=state_manager, send_message=send_message_mock, riot_integration=service)


class TestPatterns:
    """Триггеры ловят свои формулировки и не срабатывают на чужие."""

    @pytest.mark.parametrize("text", PARTY_QUESTIONS)
    def test_party(self, text):
        assert _RE_PARTY.search(text) is not None

    @pytest.mark.parametrize("text", MAINS_QUESTIONS)
    def test_mains(self, text):
        assert _RE_MAINS.search(text) is not None

    @pytest.mark.parametrize("text", LAST_QUESTIONS)
    def test_last(self, text):
        assert _RE_LAST.search(text) is not None

    @pytest.mark.parametrize("pattern", [_RE_PARTY, _RE_MAINS, _RE_LAST])
    @pytest.mark.parametrize("text", NOT_QUESTIONS)
    def test_no_false_positives(self, pattern, text):
        assert pattern.search(text) is None

    def test_patterns_do_not_overlap(self):
        """Один и тот же вопрос не должен попадать двум хендлерам сразу."""
        for text in PARTY_QUESTIONS + MAINS_QUESTIONS + LAST_QUESTIONS:
            hits = sum(pattern.search(text) is not None for pattern in (_RE_PARTY, _RE_MAINS, _RE_LAST))
            assert hits == 1, text


class TestAddressing:
    """Отвечаем только на вопрос именно стримеру."""

    @pytest.mark.parametrize("text", ["@Streamer с кем играешь?", "с кем играешь? @friend", "кто в пати? спасибо @x"])
    async def test_mentions_are_ignored(self, state_manager, send_message_mock, service, streamer, text):
        handler = _handler(RiotPartyHandler, state_manager, send_message_mock, service)

        assert await handler.is_candidate(_msg(text)) is False
        assert await handler.handle(streamer, _msg(text)) is HandlerResult.SKIPED
        service.party_text.assert_not_awaited()

    async def test_reply_to_other_message_is_ignored(self, state_manager, send_message_mock, service, streamer):
        handler = _handler(RiotLastGameQuestionHandler, state_manager, send_message_mock, service)
        message = _msg("как сыграли?", reply_to="friend")

        assert await handler.is_candidate(message) is False
        assert await handler.handle(streamer, message) is HandlerResult.SKIPED
        service.last_game_text.assert_not_awaited()

    @pytest.mark.parametrize(
        ("login", "badges"),
        [("streamer", ("broadcaster",)), ("nightbot", ("moderator",)), ("somebot", ("bot",))],
    )
    async def test_streamer_and_bots_are_ignored(
        self, state_manager, send_message_mock, service, streamer, login, badges
    ):
        result = await _handler(RiotMainsQuestionHandler, state_manager, send_message_mock, service).handle(
            streamer, _msg("кого мейнишь?", login=login, badges=badges)
        )

        assert result is HandlerResult.SKIPED
        service.mains_text.assert_not_awaited()

    async def test_commands_are_ignored(self, state_manager, send_message_mock, service, streamer):
        result = await _handler(RiotPartyHandler, state_manager, send_message_mock, service).handle(
            streamer, _msg("!с кем играешь")
        )

        assert result is HandlerResult.SKIPED


class TestAnswers:
    async def test_party(self, state_manager, send_message_mock, service, streamer):
        result = await _handler(RiotPartyHandler, state_manager, send_message_mock, service).handle(
            streamer, _msg("с кем играешь?")
        )

        assert result is HandlerResult.HANDLED
        service.party_text.assert_awaited_once_with(ACCOUNT)
        send_message_mock.assert_sent("@Viewer, Играем с @a и @b")

    async def test_mains_only_in_game(self, state_manager, send_message_mock, service, streamer):
        handler = _handler(RiotMainsQuestionHandler, state_manager, send_message_mock, service)

        assert await handler.handle(streamer, _msg("кого мейнишь?")) is HandlerResult.HANDLED
        service.mains_text.assert_awaited_once_with(ACCOUNT)

    async def test_mains_silent_outside_game(self, state_manager, send_message_mock, service, streamer):
        service.live_game.return_value = None

        result = await _handler(RiotMainsQuestionHandler, state_manager, send_message_mock, service).handle(
            streamer, _msg("кого мейнишь?")
        )

        assert result is HandlerResult.SKIPED
        service.mains_text.assert_not_awaited()
        send_message_mock.assert_not_sent()

    async def test_last_game(self, state_manager, send_message_mock, service, streamer):
        result = await _handler(RiotLastGameQuestionHandler, state_manager, send_message_mock, service).handle(
            streamer, _msg("как сыграли?")
        )

        assert result is HandlerResult.HANDLED
        send_message_mock.assert_sent("@Viewer, Последняя: Ранговая соло/дуо — победа, чемпион Ахри, 8/3/12, 24:15")

    async def test_silent_outside_beta(self, state_manager, send_message_mock, service, streamer, monkeypatch):
        """Удаление из RIOT_BETA_USERS отзывает ответы, даже если тумблер остался включён."""
        monkeypatch.setattr(settings.riot, "beta_users", "somebody")

        for handler_cls, text in (
            (RiotPartyHandler, "с кем играешь?"),
            (RiotMainsQuestionHandler, "кого мейнишь?"),
            (RiotLastGameQuestionHandler, "как сыграли?"),
        ):
            result = await _handler(handler_cls, state_manager, send_message_mock, service).handle(streamer, _msg(text))
            assert result is HandlerResult.SKIPED

        service.party_text.assert_not_awaited()
        service.mains_text.assert_not_awaited()
        service.last_game_text.assert_not_awaited()
        send_message_mock.assert_not_sent()

    async def test_silent_without_linked_account(self, state_manager, send_message_mock, service):
        streamer = SimpleNamespace(login_name="streamer", riot=None)

        result = await _handler(RiotPartyHandler, state_manager, send_message_mock, service).handle(
            streamer, _msg("с кем играешь?")
        )

        assert result is HandlerResult.SKIPED
        service.party_text.assert_not_awaited()

    async def test_silent_when_riot_fails(self, state_manager, send_message_mock, service, streamer):
        service.party_text.side_effect = RiotUnavailableError("down")

        result = await _handler(RiotPartyHandler, state_manager, send_message_mock, service).handle(
            streamer, _msg("с кем играешь?")
        )

        assert result is HandlerResult.SKIPED
        send_message_mock.assert_not_sent()

    async def test_unsupported_game_answers_with_stub(self, state_manager, send_message_mock, service, streamer):
        """VALORANT без ключа — не сбой: вопрос получает заглушку, КД на канал остаётся."""
        service.party_text.side_effect = RiotUnsupportedGameError(RiotGame.VAL)
        handler = _handler(RiotPartyHandler, state_manager, send_message_mock, service)

        result = await handler.handle(streamer, _msg("с кем играешь?"))

        assert result is HandlerResult.HANDLED
        send_message_mock.assert_sent("@Viewer, К сожалению, на данный момент Valorant не поддерживается :с")
        assert await handler.is_on_cooldown(streamer)


class TestCooldown:
    async def test_channel_cooldown(self, state_manager, send_message_mock, service, streamer):
        handler = _handler(RiotPartyHandler, state_manager, send_message_mock, service)

        assert await handler.handle(streamer, _msg("с кем играешь?")) is HandlerResult.HANDLED
        assert await handler.handle(streamer, _msg("кто в пати?")) is HandlerResult.SKIPED

        service.party_text.assert_awaited_once()
        send_message_mock.assert_sent("@Viewer, Играем с @a и @b")

    def test_cooldown_value(self):
        assert CHANNEL_COOLDOWN_SECONDS == 300

    async def test_cooldowns_are_per_question(self, state_manager, send_message_mock, service, streamer):
        await _handler(RiotPartyHandler, state_manager, send_message_mock, service).handle(
            streamer, _msg("с кем играешь?")
        )
        result = await _handler(RiotLastGameQuestionHandler, state_manager, send_message_mock, service).handle(
            streamer, _msg("как сыграли?")
        )

        assert result is HandlerResult.HANDLED

    async def test_failure_does_not_arm_cooldown(self, state_manager, send_message_mock, service, streamer):
        service.party_text.return_value = None

        assert (
            await _handler(RiotPartyHandler, state_manager, send_message_mock, service).handle(
                streamer, _msg("с кем играешь?")
            )
            is HandlerResult.SKIPED
        )
        service.party_text.return_value = "Играет без пати"
        assert (
            await _handler(RiotPartyHandler, state_manager, send_message_mock, service).handle(
                streamer, _msg("с кем играешь?")
            )
            is HandlerResult.HANDLED
        )

    async def test_riot_error_does_not_arm_cooldown(self, state_manager, send_message_mock, service, streamer):
        service.party_text.side_effect = RiotUnavailableError("down")

        result = await _handler(RiotPartyHandler, state_manager, send_message_mock, service).handle(
            streamer, _msg("с кем играешь?")
        )

        assert result is HandlerResult.SKIPED
        assert not await _handler(RiotPartyHandler, state_manager, send_message_mock, service).is_on_cooldown(streamer)

    async def test_send_failure_releases_cooldown(self, state_manager, service, streamer):
        async def broken_sender(chat, message):
            raise RuntimeError("twitch down")

        with pytest.raises(RuntimeError):
            await _handler(RiotPartyHandler, state_manager, broken_sender, service).handle(
                streamer, _msg("с кем играешь?")
            )

        assert not await _handler(RiotPartyHandler, state_manager, broken_sender, service).is_on_cooldown(streamer)

    async def test_concurrent_questions_answer_once(self, state_manager, send_message_mock, service, streamer):
        """Каждое сообщение обрабатывается в своей задаче: три одновременных вопроса — один ответ."""
        release = asyncio.Event()

        async def slow(account):
            await release.wait()
            return "Играем с @a"

        service.party_text.side_effect = slow
        handler = _handler(RiotPartyHandler, state_manager, send_message_mock, service)
        tasks = [asyncio.ensure_future(handler.handle(streamer, _msg("с кем играешь?"))) for _ in range(3)]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        release.set()

        results = await asyncio.gather(*tasks)

        assert results.count(HandlerResult.HANDLED) == 1
        assert results.count(HandlerResult.SKIPED) == 2
        service.party_text.assert_awaited_once()

    async def test_cooldown_is_separate_from_command(self, state_manager, send_message_mock, service, streamer):
        """Вопрос и одноимённая команда не делят КД: !чемпионы не глушит «кого мейнишь?» и наоборот."""
        assert RiotMainsQuestionHandler.cooldown_key != RiotMainsCommand.command_name
        assert RiotLastGameQuestionHandler.cooldown_key != RiotLastGameCommand.command_name
        command = RiotMainsCommand(sm=state_manager, send_message=send_message_mock, riot_integration=service)
        handler = _handler(RiotMainsQuestionHandler, state_manager, send_message_mock, service)

        assert await handler.handle(streamer, _msg("кого мейнишь?")) is HandlerResult.HANDLED
        await command.handle(streamer, _msg("!чемпионы"))
        assert await handler.handle(streamer, _msg("кто твой мейн?")) is HandlerResult.SKIPED

        service.mains_text.assert_awaited_with(ACCOUNT)


class TestFlags:
    @pytest.mark.parametrize(
        ("handler_cls", "setting"),
        [
            (RiotPartyHandler, "enable_riot_party"),
            (RiotMainsQuestionHandler, "enable_riot_mains"),
            (RiotLastGameQuestionHandler, "enable_riot_last"),
        ],
    )
    def test_follows_own_flag(self, state_manager, send_message_mock, handler_cls, setting):
        handler = _handler(handler_cls, state_manager, send_message_mock, service)

        assert handler.is_enabled(TwitchUserSettings(**{setting: True})) is True
        assert handler.is_enabled(TwitchUserSettings(**{setting: False})) is False
