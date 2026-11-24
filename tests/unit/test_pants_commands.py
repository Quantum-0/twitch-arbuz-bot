# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Юнит-тесты команд !сменитьтрусы, !моитрусы, !трусыканала, !рейтингтрусов."""

import asyncio
from time import time
from types import SimpleNamespace
from typing import Any

import pytest

from services.pants import MySummary, TopEntry
from tests.unit.fixtures.fake_redis import SessionCtx
from tests.unit.test_pants import FakeChatBot, make_event
from twitch.chat.commands.pants_change import PantsChangeCommand
from twitch.chat.commands.pants_stats import MyPantsCommand, PantsChannelTopCommand, PantsRatingCommand
from twitch.state_manager import InMemoryStateManager, SMParam
from utils.pants import PantsStyle

CHANNEL = "streamer"

OLD_STYLE = PantsStyle(color=1, adj=1, noun=1)  # красные кружевные трусы
NEW_STYLE = PantsStyle(color=12, adj=5, noun=3)  # золотые в горошек шортики


class ChangeFakePants:
    def __init__(self):
        self.change_calls: list[int] = []
        self.change_result: tuple[PantsStyle | None, PantsStyle] | Exception | None = None

    async def change_style(self, twitch_id: int, login: str, display_name: str):  # noqa: ARG002
        self.change_calls.append(twitch_id)
        if isinstance(self.change_result, Exception):
            raise self.change_result
        return self.change_result


class StatsFakePants:
    def __init__(self):
        self.summary: MySummary | None = None
        self.top: tuple[list[TopEntry], list[TopEntry]] | None = ([], [])

    async def my_summary(self, channel_id: int, chatter_twitch_id: int) -> MySummary | None:  # noqa: ARG002
        return self.summary

    async def channel_month_top(self, channel_id: int, limit: int = 3):  # noqa: ARG002
        return self.top


@pytest.fixture
def sm() -> InMemoryStateManager:
    return InMemoryStateManager()


@pytest.fixture
def send_message_mock():
    class SendMessageMock:
        def __init__(self):
            self.calls: list[str] = []

        async def __call__(self, chat: Any, message: str) -> None:
            self.calls.append(message)

        def last(self) -> str:
            return self.calls[-1]

    return SendMessageMock()


@pytest.fixture(autouse=True)
def no_background_tasks(monkeypatch):
    captured: list[float] = []

    async def fake_delay(timer: float, coro: Any) -> None:
        captured.append(timer)
        coro.close()

    monkeypatch.setattr("twitch.chat.commands.pants.call_with_delay", fake_delay)
    monkeypatch.setattr("twitch.chat.commands.pants.run_in_clean_otel_context", lambda coro: coro)
    return captured


@pytest.fixture
def streamer() -> SimpleNamespace:
    return SimpleNamespace(login_name="Streamer", twitch_id="1001")


@pytest.fixture
def make_change_command(sm, send_message_mock, db_session, monkeypatch):
    def _make(active: list[tuple[str, int]] | None = None) -> tuple[PantsChangeCommand, ChangeFakePants]:
        bot = FakeChatBot(active if active is not None else [("Chatter", 77)])
        pants = ChangeFakePants()
        holder = SimpleNamespace(chat_bot=lambda: bot, pants=lambda: pants)
        monkeypatch.setattr("container_runtime.get_container", lambda: holder)
        cmd = PantsChangeCommand(sm, send_message_mock, lambda: SessionCtx(db_session))
        return cmd, pants

    return _make


class TestPantsChange:
    async def test_user_cooldown_playful_reply(self, make_change_command, sm, streamer, send_message_mock):
        """КД 6 часов — шутливый ответ «зачем? они ведь ещё чистые!», без смены."""
        cmd, pants = make_change_command()
        await sm.set_state(time(), channel=CHANNEL, command="pants_change", user=77, param=SMParam.COOLDOWN)
        pants.change_result = (None, NEW_STYLE)

        await cmd.handle(
            streamer, make_event("!сменитьтрусы", chatter_id=77, chatter_login="chatter", chatter_name="Chatter")
        )

        assert send_message_mock.last() == "@Chatter зачем? они ведь ещё чистые!"
        assert pants.change_calls == []  # сервис не трогали

    async def test_rejection_does_not_arm_cooldown(self, make_change_command, sm, streamer):
        """Отказ «идёт розыгрыш» не вешает 6-часовой КД: следом смена проходит."""
        cmd, pants = make_change_command()
        await sm.set_state("User2", channel=CHANNEL, command="pants", param=SMParam.USER)

        rejected = await cmd._handle(streamer, "Chatter", "!сменитьтрусы")
        assert "Невозможно поменять трусы" in rejected
        # 6-часовой per-user КД не поставлен
        assert await sm.get_state(channel=CHANNEL, command="pants_change", user=77, param=SMParam.COOLDOWN) is None

        # Розыгрыш закончился — смена проходит тем же юзером без «зачем? чистые»
        await sm.set_state(None, channel=CHANNEL, command="pants", param=SMParam.USER)
        pants.change_result = (OLD_STYLE, NEW_STYLE)
        response = await cmd._handle(streamer, "Chatter", "!сменитьтрусы")
        assert f"снимает свои {OLD_STYLE.title()}" in response

    async def test_successful_change_arms_cooldown(self, make_change_command, sm, streamer, send_message_mock):
        """Успешная смена ставит 6-часовой КД — повтор получает шутливый отказ."""
        cmd, pants = make_change_command()
        pants.change_result = (OLD_STYLE, NEW_STYLE)

        await cmd._handle(streamer, "Chatter", "!сменитьтрусы")

        assert await sm.get_state(channel=CHANNEL, command="pants_change", user=77, param=SMParam.COOLDOWN) is not None

        # Финализируем розыгрыш старой пары, чтобы гейт не мешал
        await sm.set_state(None, channel=CHANNEL, command="pants", param=SMParam.USER)
        await sm.set_state(None, channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS)
        await sm.set_state(None, channel=CHANNEL, command="pants", param=SMParam.RAFFLE_INFO)
        await cmd.handle(
            streamer, make_event("!сменитьтрусы", chatter_id=77, chatter_login="chatter", chatter_name="Chatter")
        )
        assert send_message_mock.last() == "@Chatter зачем? они ведь ещё чистые!"

    async def test_chat_cooldown_silent(self, make_change_command, sm, streamer, send_message_mock):
        """Канальный КД 3с — молчаливый: сосед по каналу не получает «зачем? чистые»."""
        cmd, pants = make_change_command()
        await sm.set_state(time(), channel=CHANNEL, command="pants_change", param=SMParam.COOLDOWN)
        pants.change_result = (None, NEW_STYLE)

        await cmd.handle(streamer, make_event("!сменитьтрусы", chatter_id=88, chatter_login="b", chatter_name="B"))

        assert send_message_mock.calls == []
        assert pants.change_calls == []

    async def test_blocked_while_raffle_active(self, make_change_command, sm, streamer):
        cmd, _ = make_change_command()
        await sm.set_state("User2", channel=CHANNEL, command="pants", param=SMParam.USER)

        response = await cmd._handle(streamer, "Chatter", "!сменитьтрусы")

        assert "Невозможно поменять трусы" in response

    async def test_chatter_not_active(self, make_change_command, sm, streamer):
        cmd, _ = make_change_command(active=[])

        response = await cmd._handle(streamer, "Ghost", "!сменитьтрусы")

        assert "Не вижу тебя в чате" in response

    async def test_first_pants_no_raffle(self, make_change_command, sm, streamer, no_background_tasks):
        """Пары ещё не было — надевает первые, розыгрыш не стартует."""
        cmd, pants = make_change_command()
        pants.change_result = (None, NEW_STYLE)

        response = await cmd._handle(streamer, "Chatter", "!сменитьтрусы")

        assert f"натягивает свои первые {NEW_STYLE.title()}" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None
        assert no_background_tasks == []

    async def test_change_starts_old_pants_raffle(self, make_change_command, sm, streamer, no_background_tasks):
        """Смена: старая пара уходит в розыгрыш (mode=change, снапшот старого вида)."""
        cmd, pants = make_change_command()
        pants.change_result = (OLD_STYLE, NEW_STYLE)

        response = await cmd._handle(streamer, "Chatter", "!сменитьтрусы")

        assert f"снимает свои {OLD_STYLE.title()}" in response
        assert f"натягивая на себя новые {NEW_STYLE.title()}" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) == "Chatter"
        info = await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.RAFFLE_INFO)
        assert info["mode"] == "change"
        assert info["style"] == [1, 1, 1]  # снапшот старого вида
        await asyncio.sleep(0)
        assert no_background_tasks == [60]

    async def test_service_failure_graceful(self, make_change_command, sm, streamer, send_message_mock):
        cmd, pants = make_change_command()
        pants.change_result = RuntimeError("db down")

        response = await cmd._handle(streamer, "Chatter", "!сменитьтрусы")

        assert "Что-то сломалось в стиралке" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None
        # Сбой БД не штрафует КД
        assert await sm.get_state(channel=CHANNEL, command="pants_change", user=77, param=SMParam.COOLDOWN) is None


class TestPantsStatsCommands:
    @staticmethod
    def make_stats_command(sm, send_message_mock, db_session, monkeypatch, active, pants):
        bot = FakeChatBot(active)
        holder = SimpleNamespace(chat_bot=lambda: bot, pants=lambda: pants)
        monkeypatch.setattr("container_runtime.get_container", lambda: holder)

        def make(cls):
            return cls(sm, send_message_mock, lambda: SessionCtx(db_session))

        return make

    async def test_my_pants_empty(self, sm, send_message_mock, db_session, monkeypatch, streamer):
        pants = StatsFakePants()
        pants.summary = MySummary(total=0, last_style=None, last_target_display_name=None, last_is_self=False)
        make = self.make_stats_command(sm, send_message_mock, db_session, monkeypatch, [("Chatter", 77)], pants)
        cmd = make(MyPantsCommand)

        response = await cmd._handle(streamer, "Chatter", "!моитрусы")

        assert response == "@Chatter, у тебя пока нет трусов на этом канале :с"

    async def test_my_pants_db_failure(self, sm, send_message_mock, db_session, monkeypatch, streamer):
        """Сбой БД — не «у тебя нет трусов»: сервис вернул None."""
        pants = StatsFakePants()
        make = self.make_stats_command(sm, send_message_mock, db_session, monkeypatch, [("Chatter", 77)], pants)
        cmd = make(MyPantsCommand)

        response = await cmd._handle(streamer, "Chatter", "!моитрусы")

        assert response == (
            "@Chatter, что-то сломалось в стиралке, и твои трусы не посчитались :с Попробуй ещё раз чуть позже!"
        )

    async def test_my_pants_stolen(self, sm, send_message_mock, db_session, monkeypatch, streamer):
        pants = StatsFakePants()
        pants.summary = MySummary(total=5, last_style=OLD_STYLE, last_target_display_name="User2", last_is_self=False)
        make = self.make_stats_command(sm, send_message_mock, db_session, monkeypatch, [("Chatter", 77)], pants)
        cmd = make(MyPantsCommand)

        response = await cmd._handle(streamer, "Chatter", "!моитрусы")

        assert response == (
            "@Chatter, ты собрал на этом канале 5 трусов, последние красные кружевные трусы ты украл у @User2"
        )

    @pytest.mark.parametrize(
        ("total", "count_phrase"),
        [(1, "1 трусы"), (21, "21 трусы"), (2, "2 трусов"), (11, "11 трусов")],
    )
    async def test_my_pants_count_form(
        self, sm, send_message_mock, db_session, monkeypatch, streamer, total, count_phrase
    ):
        """«1 трусы», но «2 трусов»: форма слова после числа."""
        pants = StatsFakePants()
        pants.summary = MySummary(
            total=total, last_style=OLD_STYLE, last_target_display_name="User2", last_is_self=False
        )
        make = self.make_stats_command(sm, send_message_mock, db_session, monkeypatch, [("Chatter", 77)], pants)
        cmd = make(MyPantsCommand)

        response = await cmd._handle(streamer, "Chatter", "!моитрусы")

        assert response == (
            f"@Chatter, ты собрал на этом канале {count_phrase}, последние красные кружевные трусы ты украл у @User2"
        )

    async def test_my_pants_self_kept(self, sm, send_message_mock, db_session, monkeypatch, streamer):
        pants = StatsFakePants()
        pants.summary = MySummary(total=21, last_style=NEW_STYLE, last_target_display_name="Chatter", last_is_self=True)
        make = self.make_stats_command(sm, send_message_mock, db_session, monkeypatch, [("Chatter", 77)], pants)
        cmd = make(MyPantsCommand)

        response = await cmd._handle(streamer, "Chatter", "!моитрусы")

        assert response == (
            "@Chatter, ты собрал на этом канале 21 трусы, последние золотые в горошек шортики ты оставил у себя"
        )

    async def test_channel_top(self, sm, send_message_mock, db_session, monkeypatch, streamer):
        pants = StatsFakePants()
        pants.top = (
            [
                TopEntry(twitch_id=1, login="a", display_name="Alice", count=7),
                TopEntry(twitch_id=2, login="b", display_name="Bob", count=4),
                TopEntry(twitch_id=3, login="c", display_name="Carol", count=2),
            ],
            [
                TopEntry(twitch_id=4, login="d", display_name="Dave", count=9),
                TopEntry(twitch_id=5, login="e", display_name="Eve", count=3),
            ],
        )
        make = self.make_stats_command(sm, send_message_mock, db_session, monkeypatch, [("Chatter", 77)], pants)
        cmd = make(PantsChannelTopCommand)

        response = await cmd._handle(streamer, "Chatter", "!трусыканала")

        assert response == (
            "За последний месяц на этом канале больше всего трусов забрали: @Alice — 7, @Bob — 4 и @Carol — 2."
            " Чаще всего теряли свои трусы: @Dave — 9 и @Eve — 3"
        )
        # Логин канала не должен читаться первым элементом списка
        assert "Streamer" not in response

    async def test_channel_top_single_name(self, sm, send_message_mock, db_session, monkeypatch, streamer):
        """Одно имя в топе: глагол стоит до списка и не требует согласования по роду."""
        pants = StatsFakePants()
        pants.top = ([TopEntry(twitch_id=1, login="a", display_name="Alice", count=1)], [])
        make = self.make_stats_command(sm, send_message_mock, db_session, monkeypatch, [("Chatter", 77)], pants)
        cmd = make(PantsChannelTopCommand)

        response = await cmd._handle(streamer, "Chatter", "!трусыканала")

        assert response == "За последний месяц на этом канале больше всего трусов забрали: @Alice — 1"

    async def test_channel_top_empty(self, sm, send_message_mock, db_session, monkeypatch, streamer):
        pants = StatsFakePants()
        make = self.make_stats_command(sm, send_message_mock, db_session, monkeypatch, [("Chatter", 77)], pants)
        cmd = make(PantsChannelTopCommand)

        response = await cmd._handle(streamer, "Chatter", "!трусыканала")

        assert response == "За последний месяц на этом канале трусы ни разу не разыгрывались"

    async def test_channel_top_db_failure(self, sm, send_message_mock, db_session, monkeypatch, streamer):
        """Сбой БД — не «трусы не разыгрывались»: сервис вернул None."""
        pants = StatsFakePants()
        pants.top = None
        make = self.make_stats_command(sm, send_message_mock, db_session, monkeypatch, [("Chatter", 77)], pants)
        cmd = make(PantsChannelTopCommand)

        response = await cmd._handle(streamer, "Chatter", "!трусыканала")

        assert response == "Что-то сломалось в стиралке, и рейтинг трусов не посчитался :с Попробуй ещё раз чуть позже!"

    async def test_rating_link(self, sm, send_message_mock, db_session, monkeypatch, streamer):
        pants = StatsFakePants()
        make = self.make_stats_command(sm, send_message_mock, db_session, monkeypatch, [("Chatter", 77)], pants)
        cmd = make(PantsRatingCommand)

        response = await cmd._handle(streamer, "Chatter", "!рейтингтрусов")

        assert response == "Рейтинг трусов канала: https://bot.quantum0.ru/pants/Streamer"
