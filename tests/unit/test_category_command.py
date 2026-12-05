# ruff: noqa: S101

"""Юнит-тесты twitch/chat/commands/category.py: ``!сменитьигру`` / ``!категория``."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from database.models import TwitchUserSettings
from schemas.twitch import ChatMessageWebhookEventSchema
from services.stream_category import ApplyResult
from twitch.chat.commands.category import CategoryCommand

ONLY_MODS = "@{name}, менять категорию могут только стример и модераторы канала"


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
def service(monkeypatch):
    fake = SimpleNamespace(
        answer_what_is_playing=AsyncMock(return_value="сейчас на стриме: «Hollow Knight»"),
        search_and_apply=AsyncMock(return_value=ApplyResult(True, "Категория изменена: «ELDEN RING»")),
        apply_steam_game=AsyncMock(return_value=ApplyResult(True, "Категория изменена: «Hollow Knight»")),
        # !категория без аргументов: живая игра Riot → Steam
        apply_current_game=AsyncMock(return_value=ApplyResult(True, "Категория изменена: «Hollow Knight»")),
    )
    container = SimpleNamespace(chat_bot=lambda: object(), stream_category=lambda: fake)
    monkeypatch.setattr("container_runtime.get_container", lambda: container)
    return fake


def _command(state_manager, send_message_mock) -> CategoryCommand:
    return CategoryCommand(sm=state_manager, send_message=send_message_mock)


class TestCategoryCommand:
    def test_names(self):
        assert CategoryCommand.command_name == "category"
        assert CategoryCommand.command_aliases == ["сменитьигру", "категория", "игра", "game", "category", "cat"]

    @pytest.mark.usefixtures("service")  # конструктор команды ходит в контейнер за chat_bot
    @pytest.mark.parametrize("enabled", [True, False])
    def test_follows_category_flag(self, state_manager, send_message_mock, enabled):
        command = _command(state_manager, send_message_mock)

        assert command.is_enabled(TwitchUserSettings(enable_category=enabled)) is enabled

    @pytest.mark.parametrize("text", ["!категория", "!сменитьигру", "!Категория  "])
    async def test_viewer_without_args_learns_the_game(self, state_manager, send_message_mock, service, text):
        streamer = SimpleNamespace(login_name="streamer")

        await _command(state_manager, send_message_mock).handle(streamer, _msg(text))

        service.answer_what_is_playing.assert_awaited_once_with(streamer)
        service.search_and_apply.assert_not_awaited()
        service.apply_steam_game.assert_not_awaited()
        send_message_mock.assert_sent("@Viewer, сейчас на стриме: «Hollow Knight»")

    async def test_viewer_gets_nothing_to_say_stays_silent(self, state_manager, send_message_mock, service):
        service.answer_what_is_playing.return_value = None

        await _command(state_manager, send_message_mock).handle(
            SimpleNamespace(login_name="streamer"), _msg("!категория")
        )

        send_message_mock.assert_not_sent()

    @pytest.mark.parametrize(
        ("login", "badges", "text"),
        [
            ("viewer", (), "!сменитьигру Elden Ring"),
            ("viewer", (), "!категория Elden Ring"),
            ("vip", ("vip",), "!категория Elden Ring"),
        ],
    )
    async def test_only_streamer_and_mods_change_category(
        self, state_manager, send_message_mock, service, login, badges, text
    ):
        await _command(state_manager, send_message_mock).handle(
            SimpleNamespace(login_name="streamer"), _msg(text, login=login, badges=badges)
        )

        service.search_and_apply.assert_not_awaited()
        send_message_mock.assert_sent(ONLY_MODS.format(name=login.capitalize()))

    @pytest.mark.parametrize("badges", [("moderator",), ("lead_moderator",), ("broadcaster",)])
    @pytest.mark.parametrize(
        ("text", "query"), [("!категория Elden Ring", "Elden Ring"), ("!сменитьигру  Dota 2 ", "Dota 2")]
    )
    async def test_mod_changes_category_by_name(self, state_manager, send_message_mock, service, badges, text, query):
        streamer = SimpleNamespace(login_name="streamer")

        await _command(state_manager, send_message_mock).handle(streamer, _msg(text, login="mod", badges=badges))

        service.search_and_apply.assert_awaited_once_with(streamer, query)
        service.apply_steam_game.assert_not_awaited()
        send_message_mock.assert_sent("Категория изменена: «ELDEN RING»")  # успех — без обращения

    async def test_mod_without_args_takes_current_game(self, state_manager, send_message_mock, service):
        """Без аргументов категория берётся из текущей игры: Riot, затем Steam."""
        streamer = SimpleNamespace(login_name="streamer")

        await _command(state_manager, send_message_mock).handle(
            streamer, _msg("!категория", login="mod", badges=("moderator",))
        )

        service.apply_current_game.assert_awaited_once_with(streamer)
        service.apply_steam_game.assert_not_awaited()
        service.search_and_apply.assert_not_awaited()
        send_message_mock.assert_sent("Категория изменена: «Hollow Knight»")

    async def test_failure_is_addressed_to_the_mod(self, state_manager, send_message_mock, service):
        service.search_and_apply.return_value = ApplyResult(False, "не нашёл категорию «xqzvw» в Twitch")

        await _command(state_manager, send_message_mock).handle(
            SimpleNamespace(login_name="streamer"), _msg("!категория xqzvw", login="mod", badges=("moderator",))
        )

        send_message_mock.assert_sent("@Mod, не нашёл категорию «xqzvw» в Twitch")

    async def test_unexpected_error_is_reported(self, state_manager, send_message_mock, service):
        service.search_and_apply.side_effect = RuntimeError("boom")

        await _command(state_manager, send_message_mock).handle(
            SimpleNamespace(login_name="streamer"), _msg("!категория Elden Ring", login="mod", badges=("moderator",))
        )

        send_message_mock.assert_sent("@Mod, не получилось обратиться к Twitch, попробуйте чуть позже")
