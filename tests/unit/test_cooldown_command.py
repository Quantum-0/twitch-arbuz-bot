# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""SimpleCDCommand: КД — плата за ответ.

Ключи КД ставятся до обработчика (два быстрых вызова не должны оба пройти), но если
команда не ответила — пустой ответ или исключение из ``_handle`` — снимаются.
Регресс на реальной команде: ``!анлурк`` вне лурка молчал и вешал 30 с КД, из-за чего
``!лурк`` следом не срабатывал.
"""

from types import SimpleNamespace
from typing import Any

import pytest

from database.models import TwitchUserSettings
from tests.unit.test_pants import make_event
from twitch.chat.base.cooldown_command import SimpleCDCommand
from twitch.chat.commands.lurk import LurkCommand
from twitch.state_manager import InMemoryStateManager, SMParam

CHANNEL = "streamer"


class FakeCDCommand(SimpleCDCommand):
    """Ответ и исключение ``_handle`` задаются в конструкторе; считает вызовы обработчика."""

    command_name = "fake_cd"
    command_aliases = ["fake_cd"]
    command_description = "Тестовая команда"
    cooldown_timer_per_chat = 60
    cooldown_timer_per_user = 300

    def __init__(self, sm, send_message, answer: str | None = "ответ", error: Exception | None = None) -> None:
        super().__init__(sm, send_message, None)
        self._answer = answer
        self._error = error
        self.calls = 0

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return True

    async def _handle(self, streamer, user: str, message: str) -> str | None:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._answer

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return f"@{user}, не так часто"


class PoliteCDCommand(FakeCDCommand):
    """На пустой ответ обработчика просит повторить позже."""

    unanswered_reply = "@{user}, попробуй ещё раз чуть позже!"


@pytest.fixture(autouse=True)
def fake_container(monkeypatch):
    # Command.__init__ берёт chat_bot из контейнера
    monkeypatch.setattr("container_runtime.get_container", lambda: SimpleNamespace(chat_bot=lambda: object()))


@pytest.fixture
def sm() -> InMemoryStateManager:
    return InMemoryStateManager()


@pytest.fixture
def send_message_mock():
    messages: list[str | None] = []

    async def send(chat: Any, message: str | None) -> None:
        messages.append(message)

    send.messages = messages  # type: ignore[attr-defined]
    return send


@pytest.fixture
def streamer() -> SimpleNamespace:
    return SimpleNamespace(login_name="Streamer", twitch_id="1001")


def event(name: str = "A", twitch_id: int = 1):
    return make_event("!fake_cd", chatter_id=twitch_id, chatter_login=name.lower(), chatter_name=name)


async def cooldowns(sm: InMemoryStateManager, command: str, twitch_id: int) -> tuple[object, object]:
    """(КД канала, КД пользователя) — None означает «ключа нет»."""
    per_chat = await sm.get_state(channel=CHANNEL, command=command, param=SMParam.COOLDOWN)
    per_user = await sm.get_state(channel=CHANNEL, command=command, user=twitch_id, param=SMParam.COOLDOWN)
    return per_chat, per_user


class TestCooldownIsPaidForAnswer:
    async def test_answer_arms_both_cooldowns(self, sm, send_message_mock, streamer):
        cmd = FakeCDCommand(sm, send_message_mock, answer="вот ответ")

        await cmd.handle(streamer, event())

        assert send_message_mock.messages == ["вот ответ"]
        per_chat, per_user = await cooldowns(sm, "fake_cd", 1)
        assert per_chat is not None
        assert per_user is not None

    async def test_answer_blocks_repeat_for_user(self, sm, send_message_mock, streamer):
        cmd = FakeCDCommand(sm, send_message_mock)

        await cmd.handle(streamer, event())
        await cmd.handle(streamer, event())

        assert cmd.calls == 1
        assert send_message_mock.messages == ["ответ", "@A, не так часто"]

    async def test_answer_blocks_other_users_by_chat_cooldown(self, sm, send_message_mock, streamer):
        cmd = FakeCDCommand(sm, send_message_mock)

        await cmd.handle(streamer, event("A", 1))
        await cmd.handle(streamer, event("B", 2))

        assert cmd.calls == 1
        assert send_message_mock.messages == ["ответ", "@B, не так часто"]

    @pytest.mark.parametrize("answer", [None, ""])
    async def test_empty_answer_releases_cooldowns(self, sm, send_message_mock, streamer, answer):
        cmd = FakeCDCommand(sm, send_message_mock, answer=answer)

        await cmd.handle(streamer, event())

        assert await cooldowns(sm, "fake_cd", 1) == (None, None)
        assert [m for m in send_message_mock.messages if m] == []

    @pytest.mark.parametrize("answer", [None, ""])
    async def test_after_empty_answer_repeat_reaches_handler_again(self, sm, send_message_mock, streamer, answer):
        """Смысл правила: не ответившая команда не мурует пользователя — повтор выполняется."""
        cmd = FakeCDCommand(sm, send_message_mock, answer=answer)

        await cmd.handle(streamer, event())
        await cmd.handle(streamer, event())

        assert cmd.calls == 2
        assert await cooldowns(sm, "fake_cd", 1) == (None, None)

    async def test_empty_answer_does_not_block_neighbours(self, sm, send_message_mock, streamer):
        cmd = FakeCDCommand(sm, send_message_mock, answer=None)

        await cmd.handle(streamer, event("A", 1))
        cmd._answer = "ответ B"
        await cmd.handle(streamer, event("B", 2))

        assert cmd.calls == 2
        assert send_message_mock.messages == [None, "ответ B"]
        # Ответил B — канальный КД теперь его и действует
        per_chat, _ = await cooldowns(sm, "fake_cd", 2)
        assert per_chat is not None

    async def test_unanswered_reply_is_sent_without_cooldown(self, sm, send_message_mock, streamer):
        cmd = PoliteCDCommand(sm, send_message_mock, answer=None)

        await cmd.handle(streamer, event())

        assert send_message_mock.messages == ["@A, попробуй ещё раз чуть позже!"]
        assert await cooldowns(sm, "fake_cd", 1) == (None, None)

    async def test_handler_error_releases_cooldowns_and_propagates(self, sm, send_message_mock, streamer):
        cmd = FakeCDCommand(sm, send_message_mock, error=RuntimeError("db down"))

        with pytest.raises(RuntimeError, match="db down"):
            await cmd.handle(streamer, event())

        assert await cooldowns(sm, "fake_cd", 1) == (None, None)
        assert send_message_mock.messages == []

    async def test_error_then_recovery_answers(self, sm, send_message_mock, streamer):
        cmd = FakeCDCommand(sm, send_message_mock, error=RuntimeError("db down"))
        with pytest.raises(RuntimeError):
            await cmd.handle(streamer, event())

        cmd._error = None
        await cmd.handle(streamer, event())

        assert cmd.calls == 2
        assert send_message_mock.messages == ["ответ"]
        assert (await cooldowns(sm, "fake_cd", 1))[1] is not None

    async def test_release_keeps_nothing_stale(self, sm, send_message_mock, streamer):
        """После снятия КД ключей нет вовсе (а не «просроченное значение»)."""
        cmd = FakeCDCommand(sm, send_message_mock, answer=None)
        await sm.set_state(1000.0, channel=CHANNEL, command="fake_cd", user=1, param=SMParam.COOLDOWN)

        await cmd.handle(streamer, event())

        assert cmd.calls == 1
        assert await cooldowns(sm, "fake_cd", 1) == (None, None)


class TestLurkRegression:
    """``!анлурк`` вне лурка раньше молча вешал 30 с КД, и ``!лурк`` следом терялся."""

    async def test_unlurk_without_lurk_does_not_arm_cooldown(self, sm, send_message_mock, streamer):
        cmd = LurkCommand(sm, send_message_mock, None)

        await cmd.handle(streamer, make_event("!анлурк", chatter_id=5, chatter_login="cat", chatter_name="Cat"))

        assert send_message_mock.messages == [None]
        assert await cooldowns(sm, "lurk", 5) == (None, None)

    async def test_lurk_right_after_unlurk_answers(self, sm, send_message_mock, streamer):
        cmd = LurkCommand(sm, send_message_mock, None)

        await cmd.handle(streamer, make_event("!анлурк", chatter_id=5, chatter_login="cat", chatter_name="Cat"))
        await cmd.handle(streamer, make_event("!лурк", chatter_id=5, chatter_login="cat", chatter_name="Cat"))

        assert send_message_mock.messages[-1] is not None
        assert "@Cat" in send_message_mock.messages[-1]

    async def test_lurk_answer_still_arms_cooldown(self, sm, send_message_mock, streamer):
        cmd = LurkCommand(sm, send_message_mock, None)

        await cmd.handle(streamer, make_event("!лурк", chatter_id=5, chatter_login="cat", chatter_name="Cat"))
        await cmd.handle(streamer, make_event("!анлурк", chatter_id=5, chatter_login="cat", chatter_name="Cat"))

        # Второй вызов в пределах 30 с КД — молча пропущен
        assert len(send_message_mock.messages) == 2
        assert send_message_mock.messages[1] is None
        assert (await cooldowns(sm, "lurk", 5))[1] is not None
