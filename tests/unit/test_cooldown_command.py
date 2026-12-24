# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""SimpleCDCommand: КД — плата за ответ.

Ключи КД ставятся до обработчика (два быстрых вызова не должны оба пройти), но если
команда не ответила — пустой ответ или исключение из ``_handle`` — снимаются.
Регресс на реальной команде: ``!анлурк`` вне лурка молчал и вешал 30 с КД, из-за чего
``!лурк`` следом не срабатывал.

Кулдаун занимает тот вызов, который будет отвечать, — атомарно (``SET NX EX``):
сообщения обрабатываются параллельными задачами без порядка.

Тестам с переводом часов: время с началом КД сравнивает ``twitch.chat.base.cooldown`` —
патчить нужно и его ``time`` (образец — ``test_riot_commands``).
"""

import asyncio
from time import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from database.models import TwitchUserSettings
from schemas.enums import ChatterRole, TTSTrigger
from schemas.twitch import ChatMessageWebhookEventSchema, MessageFragmentSchema
from tests.unit.test_pants import make_event
from twitch.chat.base.cooldown import CooldownKey, take_cooldown
from twitch.chat.base.cooldown_command import SimpleCDCommand
from twitch.chat.base.saving_result_command import SavingResultCommand
from twitch.chat.base.target_command import LAST_APPLY_WINDOW_SEC, SimpleTargetCommand
from twitch.chat.commands.lurk import LURK_MAX_AGE_SEC, LurkCommand
from twitch.chat.handlers.tts import _TTS_CD_COMMAND, TTSHandler
from twitch.state_manager import (
    COMMON_CHANNEL,
    COMMON_COMMAND,
    COMMON_USER,
    COOLDOWN_TTL_MARGIN_SEC,
    PARAM_TYPE,
    InMemoryStateManager,
    SMParam,
    cooldown_ttl,
)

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
        self.texts: list[str] = []

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return True

    async def _handle(self, streamer, user: str, message: str) -> str | None:
        self.calls += 1
        self.texts.append(message)
        if self._error is not None:
            raise self._error
        return self._answer

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return f"@{user}, не так часто"


class PoliteCDCommand(FakeCDCommand):
    """На пустой ответ обработчика просит повторить позже."""

    unanswered_reply = "@{user}, попробуй ещё раз чуть позже!"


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


MARGIN = COOLDOWN_TTL_MARGIN_SEC


class TtlRecorder(InMemoryStateManager):
    """InMemoryStateManager без TTL — запоминаем, с каким ttl команду просили записать."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[tuple[PARAM_TYPE, int | None]] = []

    async def set_state(  # type: ignore[override]
        self,
        value,
        *,
        channel: str = COMMON_CHANNEL,
        user=COMMON_USER,
        command: str = COMMON_COMMAND,
        param=PARAM_TYPE.DEFAULT,
        ttl: int | None = None,
    ):
        self.writes.append((param, ttl))
        await super().set_state(value, channel=channel, user=user, command=command, param=param, ttl=ttl)

    async def set_state_nx(  # type: ignore[override]
        self,
        value,
        *,
        channel: str = COMMON_CHANNEL,
        user=COMMON_USER,
        command: str = COMMON_COMMAND,
        param=PARAM_TYPE.DEFAULT,
        ttl: int,
    ) -> bool:
        self.writes.append((param, ttl))
        return await super().set_state_nx(value, channel=channel, user=user, command=command, param=param, ttl=ttl)


@pytest.fixture
def recorder() -> TtlRecorder:
    return TtlRecorder()


class OnlyUserCooldownCommand(FakeCDCommand):
    cooldown_timer_per_chat = None


class FakeTargetCommand(SimpleTargetCommand):
    command_name = "fake_target"
    command_aliases = ["fake_target"]
    command_description = "Тестовая команда"

    need_target = True
    cooldown_timer = 30
    cooldown_count = 2

    def __init__(self, sm, send_message, *args, **kwargs) -> None:
        super().__init__(sm, send_message, *args, **kwargs)
        self.texts: list[str] = []

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return True

    async def _no_target_reply(self, user: str) -> str | None:
        return None

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return None

    async def _self_call_reply(self, user: str) -> str | None:
        return None

    async def _bot_call_reply(self, user: str, target: str) -> str | None:
        return None

    async def _handle(self, streamer, user: str, message: str, targets: list[str]) -> str:
        self.texts.append(message)
        return f"@{user} → {targets[0]}"


class FakeSavingCommand(SavingResultCommand):
    command_name = "fake_saving"
    command_aliases = ["fake_saving"]
    command_description = "Тестовая команда"

    cooldown_timer = 10
    refresh_result_timer = 60

    def __init__(self, sm, send_message, *args, **kwargs) -> None:
        super().__init__(sm, send_message, *args, **kwargs)
        self.texts: list[str] = []

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return True

    async def result_generator(self, old_value: str | None, *, user_id: int, **kwargs: Any) -> str:
        return "42"

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return None

    async def _handle_new(self, streamer, user: str, text: str, new_value: str) -> str:
        self.texts.append(text)
        return new_value

    async def _handle_old(self, streamer, user: str, text: str, old_value: str, seconds_spend: str) -> str:
        self.texts.append(text)
        return old_value

    async def _target_selected(self, user: str, targets: list[str]) -> str | None:
        self.texts.append(f"target:{targets}")
        return None


# (фабрика команды, текст команды, ответ на обычное сообщение, ответ на реплай «@Alice <текст>»)
CASES = [
    (lambda sm, send: FakeCDCommand(sm, send), "!fake_cd", "ответ", "ответ"),
    # Реплай — команда применяется к автору сообщения: он первая цель, «@bob» из текста — вторая
    (lambda sm, send: FakeTargetCommand(sm, send), "!fake_target @bob", "@A → @bob", "@A → @Alice"),
    (lambda sm, send: FakeSavingCommand(sm, send), "!fake_saving", "42", "42"),
]
CASE_IDS = ["SimpleCDCommand", "SimpleTargetCommand", "SavingResultCommand"]


class TestReplyPrefix:
    """Реплай «@имя !команда …»: команда получает текст без «@имя » — и цели, и сам текст.
    Само сообщение по конвейеру никто не меняет (docs/chatbot.md), так что готовит текст
    каждая команда сама — через ``text_without_reply_prefix``."""

    @pytest.mark.parametrize(("make_command", "text", "_", "reply_answer"), CASES, ids=CASE_IDS)
    async def test_command_gets_text_without_reply_prefix(
        self, sm, send_message_mock, streamer, make_command, text, _, reply_answer
    ):
        """Префикс «@Alice » не попадает ни в текст для ``_handle``, ни в цели из текста."""
        command = make_command(sm, send_message_mock)
        msg = make_event(f"@Alice {text}", "A", "a", 1, reply_parent_name="Alice")

        await command.handle(streamer, msg)

        assert command.texts == [text]
        assert send_message_mock.messages == [reply_answer]
        assert msg.message.text == f"@Alice {text}"

    @pytest.mark.parametrize(("make_command", "text", "plain_answer", "_"), CASES, ids=CASE_IDS)
    async def test_plain_message_is_untouched(
        self, sm, send_message_mock, streamer, make_command, text, plain_answer, _
    ):
        command = make_command(sm, send_message_mock)

        await command.handle(streamer, make_event(text, "A", "a", 1))

        assert command.texts == [text]
        assert send_message_mock.messages == [plain_answer]


class TestCooldownTtl:
    """Ключ кулдауна живёт ровно срок кулдауна, без запаса: пока ключ есть, кулдаун действует
    (``take_cooldown``), а не дефолтные сутки стейт-менеджера — мёртвые ключи копились в Redis.
    Прочие ключи (счётчик, LAST_APPLY) живут дольше кулдауна с запасом ``cooldown_ttl``
    (docs/chatbot.md, «Стейт»)."""

    def test_helper(self):
        assert cooldown_ttl(3) == 3 + MARGIN
        assert cooldown_ttl(6 * 60 * 60) == 6 * 60 * 60 + MARGIN
        assert cooldown_ttl(None) is None
        assert cooldown_ttl(0) is None

    async def test_per_chat_and_per_user_cooldowns(self, recorder, send_message_mock, streamer):
        await FakeCDCommand(recorder, send_message_mock).handle(streamer, event())

        assert send_message_mock.messages == ["ответ"]
        assert recorder.writes == [(SMParam.COOLDOWN, 300), (SMParam.COOLDOWN, 60)]

    async def test_disabled_cooldown_writes_no_key(self, recorder, send_message_mock, streamer):
        await OnlyUserCooldownCommand(recorder, send_message_mock).handle(streamer, event())

        assert recorder.writes == [(SMParam.COOLDOWN, 300)]

    async def test_lurk_state_lives_as_long_as_the_lurk(self, recorder, send_message_mock, streamer):
        """Стейт лурка — не кулдаун, но живёт ровно срок лурка (4 ч), а не дефолтные сутки:
        вернувшемуся позже «с возвращением» не пишут (docs/chatbot.md, `UnlurkHandler`)."""
        await LurkCommand(recorder, send_message_mock, None).handle(
            streamer, make_event("!лурк", chatter_id=5, chatter_login="cat", chatter_name="Cat")
        )

        assert (SMParam.DEFAULT, LURK_MAX_AGE_SEC) in recorder.writes
        assert (SMParam.COOLDOWN, 30) in recorder.writes

    async def test_target_command_cooldown_count_and_last_apply(self, recorder, send_message_mock, streamer):
        """Кулдаун, счётчик вызовов в его окне и LAST_APPLY (его читает !обнять в окне 20 с)."""
        cmd = FakeTargetCommand(recorder, send_message_mock)

        await cmd.handle(streamer, make_event("!fake_target @bob", chatter_id=1, chatter_login="a", chatter_name="A"))

        assert send_message_mock.messages == ["@A → @bob"]
        assert recorder.writes == [
            (SMParam.COOLDOWN, 30),
            (SMParam.CALL_COUNT, 30 + MARGIN),
            (SMParam.LAST_APPLY, LAST_APPLY_WINDOW_SEC + MARGIN),
        ]

        await cmd.handle(streamer, make_event("!fake_target @bob", chatter_id=1, chatter_login="a", chatter_name="A"))

        assert send_message_mock.messages[-1] == "@A → @bob"  # второй вызов в окне — разрешён (cooldown_count = 2)
        assert recorder.writes[-2:] == [
            (SMParam.CALL_COUNT, 30 + MARGIN),
            (SMParam.LAST_APPLY, LAST_APPLY_WINDOW_SEC + MARGIN),
        ]

    async def test_saving_result_command_only_cooldown_gets_ttl(self, recorder, send_message_mock, streamer):
        """Запоминаемый результат живёт по дефолту: он и база дельты, и «было/стало» вне окна обновления."""
        await FakeSavingCommand(recorder, send_message_mock).handle(
            streamer, make_event("!fake_saving", chatter_id=1, chatter_login="a", chatter_name="A")
        )

        assert send_message_mock.messages == ["42"]
        assert recorder.writes == [
            (SMParam.COOLDOWN, 10),
            (SMParam.PREVIOUS_VALUE, None),
            (SMParam.PREVIOUS_VALUE_TIME, None),
        ]


class SlowStateManager(InMemoryStateManager):
    """Чтение и запись «доходят до хранилища» не сразу — уступают event loop, как awaited Redis.

    На такой заглушке виден неатомарный check-then-set: между «ключа нет» и записью
    конкурент успевает сделать свою проверку. ``set_state_nx`` тоже уступает (сеть),
    но проверку и запись делает целиком — как ``SET NX EX`` в Redis.
    """

    async def get_state(
        self,
        *,
        channel=COMMON_CHANNEL,
        user=COMMON_USER,
        command=COMMON_COMMAND,
        param=PARAM_TYPE.DEFAULT,
    ):
        await asyncio.sleep(0)
        return await super().get_state(channel=channel, user=user, command=command, param=param)

    async def set_state(
        self,
        value,
        *,
        channel=COMMON_CHANNEL,
        user=COMMON_USER,
        command=COMMON_COMMAND,
        param=PARAM_TYPE.DEFAULT,
        ttl: int | None = None,
    ):
        await asyncio.sleep(0)
        await super().set_state(value, channel=channel, user=user, command=command, param=param, ttl=ttl)

    async def set_state_nx(
        self,
        value,
        *,
        channel=COMMON_CHANNEL,
        user=COMMON_USER,
        command=COMMON_COMMAND,
        param=PARAM_TYPE.DEFAULT,
        ttl: int,
    ) -> bool:
        await asyncio.sleep(0)  # сеть; сама проверка-запись атомарна по построению
        return await super().set_state_nx(value, channel=channel, user=user, command=command, param=param, ttl=ttl)


class SingleShotTargetCommand(FakeTargetCommand):
    """Окно КД пропускает один вызов — второй одновременный должен получить отказ."""

    cooldown_count = 1


class TestCooldownIsAtomic:
    """Сообщения канала обрабатываются параллельными задачами без порядка
    (``routers/api/twitch_eventsub.py``): два одновременных вызова дают один ответ.
    КД занимает тот вызов, который отвечает, а не тот, кто первым успел прочитать «ключа нет»."""

    @pytest.fixture
    def slow_sm(self) -> SlowStateManager:
        return SlowStateManager()

    async def test_same_user_same_command(self, slow_sm, send_message_mock, streamer):
        cmd = FakeCDCommand(slow_sm, send_message_mock)

        await asyncio.gather(cmd.handle(streamer, event("A", 1)), cmd.handle(streamer, event("A", 1)))

        assert cmd.calls == 1
        assert send_message_mock.messages == ["ответ", "@A, не так часто"]

    async def test_two_users_share_channel_cooldown(self, slow_sm, send_message_mock, streamer):
        cmd = FakeCDCommand(slow_sm, send_message_mock)

        await asyncio.gather(cmd.handle(streamer, event("A", 1)), cmd.handle(streamer, event("B", 2)))

        assert cmd.calls == 1
        assert sorted(send_message_mock.messages) == sorted(["ответ", "@B, не так часто"])

    async def test_saving_result_command(self, slow_sm, send_message_mock, streamer):
        cmd = FakeSavingCommand(slow_sm, send_message_mock)
        msg = make_event("!fake_saving", chatter_id=1, chatter_login="a", chatter_name="A")

        await asyncio.gather(cmd.handle(streamer, msg), cmd.handle(streamer, msg))

        # Один ответ; второй вызов получил молчаливый отказ КД (None). Кто именно ответит —
        # не важно, отказ мог уйти и раньше ответа.
        assert send_message_mock.messages.count("42") == 1
        assert send_message_mock.messages.count(None) == 1

    async def test_target_command(self, slow_sm, send_message_mock, streamer):
        cmd = SingleShotTargetCommand(slow_sm, send_message_mock)
        msg = make_event("!fake_target @bob", chatter_id=1, chatter_login="a", chatter_name="A")

        await asyncio.gather(cmd.handle(streamer, msg), cmd.handle(streamer, msg))

        assert send_message_mock.messages.count("@A → @bob") == 1
        assert send_message_mock.messages.count(None) == 1  # второму вызову — молчаливый отказ КД

    async def test_busy_channel_cooldown_releases_taken_user_key(self, sm, send_message_mock, streamer):
        """Канальный КД занят, а пользовательский только что занят этим вызовом: ответа не будет —
        значит и зрителя муровать нельзя, занятый ключ снимается."""
        cmd = FakeCDCommand(sm, send_message_mock)
        await sm.set_state(time(), channel=CHANNEL, command="fake_cd", param=SMParam.COOLDOWN)

        await cmd.handle(streamer, event("A", 1))

        assert cmd.calls == 0
        assert send_message_mock.messages == ["@A, не так часто"]
        assert (await cooldowns(sm, "fake_cd", 1))[1] is None

    async def test_key_outlived_cooldown_is_taken_over(self, sm, send_message_mock, streamer):
        """Ключ ещё жив, хотя КД закончился: запас TTL у ключей прошлой версии, хранилище без TTL."""
        cmd = FakeCDCommand(sm, send_message_mock)
        await sm.set_state(time() - 1000, channel=CHANNEL, command="fake_cd", user=1, param=SMParam.COOLDOWN)

        await cmd.handle(streamer, event("A", 1))

        assert cmd.calls == 1
        assert (await cooldowns(sm, "fake_cd", 1))[1] > time() - 60

    async def test_release_keeps_key_taken_over_by_another_call(self, sm, send_message_mock, streamer, monkeypatch):
        """Команда выполнялась дольше КД: её ключ истёк, и тот же зритель вызвал команду снова.
        Пустой ответ первого вызова не должен снять уже чужой ключ."""
        clock = SimpleNamespace(now=1000.0)
        monkeypatch.setattr("twitch.chat.base.cooldown.time", lambda: clock.now)
        key = CooldownKey(CHANNEL, 1, "fake_cd")
        later_calls: list[tuple[bool, float]] = []

        class LongEmptyCommand(FakeCDCommand):
            cooldown_timer_per_chat = None

            async def _handle(self, streamer, user: str, message: str) -> str | None:
                # Пока команда выполнялась, КД истёк (ключ исчез) — и зритель вызвал команду снова
                await sm.del_state(channel=key.channel, user=key.user, command=key.command, param=SMParam.COOLDOWN)
                clock.now += 3600
                later_calls.append(await take_cooldown(sm, key, self.cooldown_timer_per_user))
                return None

        await LongEmptyCommand(sm, send_message_mock).handle(streamer, event("A", 1))

        assert later_calls == [(True, 4600.0)]
        # На месте ключ второго вызова; первый снял бы его «вслепую»
        assert (await cooldowns(sm, "fake_cd", 1))[1] == 4600.0


def tts_handler(sm, *, per_user: int, per_channel: int = 0) -> tuple[TTSHandler, SimpleNamespace]:
    """TTSHandler с подключённым оверлеем; зритель может озвучивать только по команде «!!!»."""
    sse = SimpleNamespace(has_clients=AsyncMock(return_value=True), broadcast=AsyncMock())
    handler = TTSHandler(
        sm=sm,
        send_message=AsyncMock(),
        sse_manager=sse,
        bans=SimpleNamespace(is_banned=AsyncMock(return_value=False)),
        moderation=SimpleNamespace(validate=lambda text: SimpleNamespace(is_banned=False)),
    )
    streamer = SimpleNamespace(
        login_name="Streamer",
        twitch_id="1001",
        tts=SimpleNamespace(
            enabled=True,
            permissions={"roles": {ChatterRole.CHATTER.value: {TTSTrigger.COMMAND.value: True}}},
            cooldown_per_user=per_user,
            cooldown_per_channel=per_channel,
            read_username=False,
            model="x",
            max_length=200,
        ),
    )
    return handler, streamer


def tts_message() -> ChatMessageWebhookEventSchema:
    msg = make_event("!!!привет", chatter_id=1, chatter_login="a", chatter_name="A")
    msg.message.fragments = [
        MessageFragmentSchema(type="text", text="!!!привет", cheermote=None, emote=None, mention=None)
    ]
    return msg


def as_reply_to(message: ChatMessageWebhookEventSchema, parent_name: str) -> ChatMessageWebhookEventSchema:
    """То же сообщение реплаем на ``parent_name``: Twitch вставляет «@имя » в начало text."""
    return ChatMessageWebhookEventSchema.model_validate(
        message.model_dump()
        | {
            "reply": {
                "parent_message_id": "pm-1",
                "parent_message_body": "parent",
                "parent_user_id": "3",
                "parent_user_name": parent_name,
                "parent_user_login": "parent",
                "thread_message_id": "tm-1",
                "thread_user_id": "3",
                "thread_user_name": parent_name,
                "thread_user_login": "parent",
            }
        }
    )


class TestTTSCooldown:
    """Тот же ``take_cooldown``, что у команд (``TTSHandler._check_and_set_cooldown``)."""

    async def test_simultaneous_requests_are_voiced_once(self):
        handler, streamer = tts_handler(SlowStateManager(), per_user=60)

        await asyncio.gather(handler.handle(streamer, tts_message()), handler.handle(streamer, tts_message()))

        assert handler._sse_manager.broadcast.await_count == 1
        handler.send_response.assert_awaited_once()
        assert "подожди" in handler.send_response.await_args.kwargs["message"]

    @pytest.mark.parametrize("addressed_to", ["Alice", "quantum075bot"])
    async def test_reply_command_is_a_command(self, addressed_to):
        """«!!!» реплаем — на зрителя и на самого бота: триггер смотрит на текст без «@имя ».
        Раньше реплай на бота проходил как обычное сообщение (ALL): хендлер приветствия
        дописывал «@quantum075bot » в текст сообщения до TTS."""
        handler, streamer = tts_handler(InMemoryStateManager(), per_user=0)
        msg = as_reply_to(tts_message(), addressed_to)
        msg.message.text = f"@{addressed_to} !!!привет"

        result = await handler.handle(streamer, msg)

        assert result.name == "HANDLED_AND_CONTINUE"  # разрешена только команда «!!!»
        handler._sse_manager.broadcast.assert_awaited_once()

    async def test_busy_channel_cooldown_releases_taken_user_key(self):
        sm = InMemoryStateManager()
        handler, streamer = tts_handler(sm, per_user=60, per_channel=30)
        await sm.set_state(time(), channel="streamer", command=_TTS_CD_COMMAND, param=SMParam.COOLDOWN)

        result = await handler.handle(streamer, tts_message())

        assert result.name == "SKIPED"  # per-channel КД — молча
        handler._sse_manager.broadcast.assert_not_awaited()
        assert await sm.get_state(channel="streamer", command=_TTS_CD_COMMAND, user=1, param=SMParam.COOLDOWN) is None
