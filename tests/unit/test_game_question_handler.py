# ruff: noqa: S101

"""Юнит-тесты twitch/chat/handlers/game_question.py: ответ на вопросы «что за игра»."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from database.models import TwitchUserSettings
from schemas.twitch import ChatMessageWebhookEventSchema
from twitch.chat.handlers.game_question import GameQuestionHandler
from twitch.chat.handlers.handlers import HandlerResult

# Первые семь — фразы из постановки задачи.
QUESTIONS = [
    "что за игра",
    "во что играешь",
    "как игра называется",
    "как называется игра",
    "чо за игра",
    "это чё за игра",
    "шо за игрулька",
    "а что за игру?",
    "ЧТО ЗА ИГРА",
    "привет, а что за игра?",
    "во что играете?",
    "как называется эта игра",
    "а как эта игра называется?",
    "как же называется игра?",
    "а как эта игра называется?",
    "што за игрушку",
    "стример во что играет?",
]
NOT_QUESTIONS = [
    "игра",
    "что за стрим",
    "как называется твоя кошка",
    "играй во что хочешь",
    "во что бы поиграть",
    "что за гитара",
    "какой игрой это называется",
    "хорошая игра",
]


def _msg(text: str, *, login: str = "viewer", badges: tuple[str, ...] = ()) -> ChatMessageWebhookEventSchema:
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
    return ChatMessageWebhookEventSchema.model_validate(event)


@pytest.fixture
def service():
    return SimpleNamespace(answer_what_is_playing=AsyncMock(return_value="сейчас на стриме: «Hollow Knight»"))


def _handler(state_manager, send_message_mock, service) -> GameQuestionHandler:
    return GameQuestionHandler(sm=state_manager, send_message=send_message_mock, stream_category=service)


class TestGameQuestionHandler:
    @pytest.mark.parametrize("text", QUESTIONS)
    async def test_answers_question(self, state_manager, send_message_mock, service, text):
        streamer = SimpleNamespace(login_name="streamer")

        result = await _handler(state_manager, send_message_mock, service).handle(streamer, _msg(text))

        assert result == HandlerResult.HANDLED
        service.answer_what_is_playing.assert_awaited_once_with(streamer)
        send_message_mock.assert_sent("@Viewer, сейчас на стриме: «Hollow Knight»")

    @pytest.mark.parametrize("text", NOT_QUESTIONS)
    async def test_ignores_other_messages(self, state_manager, send_message_mock, service, text):
        result = await _handler(state_manager, send_message_mock, service).handle(
            SimpleNamespace(login_name="streamer"), _msg(text)
        )

        assert result == HandlerResult.SKIPED
        service.answer_what_is_playing.assert_not_awaited()
        send_message_mock.assert_not_sent()

    @pytest.mark.parametrize(
        ("text", "is_question"), [(t, True) for t in QUESTIONS] + [(t, False) for t in NOT_QUESTIONS]
    )
    async def test_prefilter_agrees_with_handle(self, state_manager, send_message_mock, service, text, is_question):
        handler = _handler(state_manager, send_message_mock, service)

        assert await handler.is_candidate(_msg(text)) is is_question

    async def test_reply_prefix_does_not_hide_question(self, state_manager, send_message_mock, service):
        # Реплай в чате начинается с «@имя » — триггер ищется подстрокой.
        assert (
            await _handler(state_manager, send_message_mock, service).is_candidate(_msg("@Streamer а что за игра?"))
            is True
        )

    @pytest.mark.parametrize("enabled", [True, False])
    def test_follows_category_flag(self, state_manager, send_message_mock, service, enabled):
        handler = _handler(state_manager, send_message_mock, service)

        assert handler.is_enabled(TwitchUserSettings(enable_category=enabled)) is enabled

    @pytest.mark.parametrize(
        ("login", "badges"),
        [("streamer", ("broadcaster",)), ("nightbot", ("moderator",)), ("somebot", ("bot",))],
    )
    async def test_ignores_streamer_and_bots(self, state_manager, send_message_mock, service, login, badges):
        result = await _handler(state_manager, send_message_mock, service).handle(
            SimpleNamespace(login_name="streamer"), _msg("что за игра?", login=login, badges=badges)
        )

        assert result == HandlerResult.SKIPED
        service.answer_what_is_playing.assert_not_awaited()
        send_message_mock.assert_not_sent()

    async def test_stays_silent_without_answer(self, state_manager, send_message_mock, service):
        service.answer_what_is_playing.return_value = None  # КД, офлайн или общая категория без игры в Steam

        result = await _handler(state_manager, send_message_mock, service).handle(
            SimpleNamespace(login_name="streamer"), _msg("что за игра?")
        )

        assert result == HandlerResult.SKIPED
        send_message_mock.assert_not_sent()
