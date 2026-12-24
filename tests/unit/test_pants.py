# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Юнит-тесты розыгрыша трусов: PantsCommand (старт/кулдауны/finish_raffle) + PantsRaffleHandler."""

import asyncio
import json
import uuid
from time import time
from types import SimpleNamespace
from typing import Any

import pytest

from database.models import PantsDeny, TwitchUserSettings
from schemas.enums import ChatterRole
from schemas.twitch import ChatMessageWebhookEventSchema
from services.redis_state_manager import RedisStateManager
from tests.unit.fixtures.fake_redis import FakeRedis, SessionCtx
from twitch.chat.commands.pants import (
    RAFFLE_FINISH_DELAY_SEC,
    RAFFLE_MAX_DURATION_SEC,
    RAFFLE_STATE_TTL_SEC,
    PantsCommand,
    RaffleContext,
    _participants_phrase,
    get_live_raffle_target,
)
from twitch.chat.handlers.handlers import HandlerResult
from twitch.chat.handlers.pants_raffle import PantsRaffleHandler
from twitch.state_manager import (
    COMMON_CHANNEL,
    COMMON_COMMAND,
    COMMON_USER,
    COOLDOWN_TTL_MARGIN_SEC,
    PARAM_TYPE,
    InMemoryStateManager,
    SMParam,
)
from twitch.user_list_manager import ActiveChatter
from utils.pants import PantsStyle

CHANNEL = "streamer"


def part(name: str, twitch_id: int) -> list:
    """Участник розыгрыша в формате стейта: [twitch_id, login, display_name]."""
    return [twitch_id, name.lower(), name]


class TestParticipantsPhrase:
    """Склонение числа участников в анонсе финала розыгрыша."""

    @pytest.mark.parametrize(
        ("count", "expected"),
        [
            (1, "принял участие аж целый 1 человек!"),
            (2, "приняло участие аж целых 2 человека!"),
            (4, "приняло участие аж целых 4 человека!"),
            (5, "приняло участие аж целых 5 человек!"),
            (11, "приняло участие аж целых 11 человек!"),
            (12, "приняло участие аж целых 12 человек!"),
            (14, "приняло участие аж целых 14 человек!"),
            (21, "принял участие аж целый 21 человек!"),
            (22, "приняло участие аж целых 22 человека!"),
            (25, "приняло участие аж целых 25 человек!"),
            (111, "приняло участие аж целых 111 человек!"),
        ],
    )
    def test_forms(self, count, expected):
        assert _participants_phrase(count) == expected


class FakePantsService:
    """Фейк PantsService: записывает вызовы, ответы настраиваются атрибутами."""

    def __init__(self) -> None:
        self.current_calls: list[tuple[int, str, str]] = []
        self.win_calls: list[dict[str, Any]] = []
        self.change_calls: list[int] = []
        self.current_style: PantsStyle | None = None
        self.change_result: tuple[PantsStyle | None, PantsStyle] | Exception | None = None

    async def get_or_create_current(self, twitch_id: int, login: str, display_name: str) -> PantsStyle | None:
        self.current_calls.append((twitch_id, login, display_name))
        return self.current_style

    async def change_style(self, twitch_id: int, login: str, display_name: str):
        self.change_calls.append(twitch_id)
        if isinstance(self.change_result, Exception):
            raise self.change_result
        return self.change_result

    async def record_win(self, channel_id, target, winner, style, participants_count) -> None:
        self.win_calls.append(
            {
                "channel_id": channel_id,
                "target": target,
                "winner": winner,
                "style": style,
                "participants_count": participants_count,
            }
        )


class FakeChatters:
    """Активные чаттеры: (display_name, twitch_id) + опциональные бот/модер."""

    def __init__(
        self,
        active: list[tuple[str, int]],
        bot: str | None = None,
        mod: str | None = None,
    ) -> None:
        self._active = list(active)
        self._bot = bot
        self._mod = mod

    async def get_active_users(self, channel: str, timeout: float | None = None) -> list[tuple[str, float]]:  # noqa: ARG002
        return [(name, time()) for name, _ in self._active]

    async def get_last_active_users_with_ids(self, user: Any) -> list[tuple[str, int]]:  # noqa: ARG002
        return list(self._active)

    async def get_random_active_user(self, channel: Any, max_period_sec: float = 1800) -> str:  # noqa: ARG002
        return self._active[0][0]

    async def get_random_active_bot(self, channel: Any, include_self: bool = True) -> str | None:  # noqa: ARG002
        return self._bot

    async def get_random_active_mod(self, channel: Any) -> str | None:  # noqa: ARG002
        return self._mod

    async def get_active_chatter(self, channel: Any, name: str) -> ActiveChatter | None:  # noqa: ARG002
        return next(
            (
                ActiveChatter(name=display, twitch_id=tid, login=display.lower(), ts=time(), role=ChatterRole.CHATTER)
                for display, tid in self._active
                if display.lower() == name.lower()
            ),
            None,
        )


@pytest.fixture
def sm() -> InMemoryStateManager:
    return InMemoryStateManager()


@pytest.fixture
def send_message_mock():
    class SendMessageMock:
        def __init__(self):
            self.calls: list[tuple[Any, str]] = []

        async def __call__(self, chat: Any, message: str) -> None:
            self.calls.append((chat, message))

        def messages(self) -> list[str]:
            return [m for _, m in self.calls]

        def last(self) -> str:
            return self.calls[-1][1]

    return SendMessageMock()


@pytest.fixture(autouse=True)
def no_background_tasks(monkeypatch):
    """Перехватываем отложенный finish_raffle, чтобы 60-секундная задача не утекала в общий loop."""
    captured: list[float] = []

    async def fake_delay(timer: float, coro: Any) -> None:
        captured.append(timer)
        coro.close()

    monkeypatch.setattr("twitch.chat.commands.pants.call_with_delay", fake_delay)
    monkeypatch.setattr("twitch.chat.commands.pants.run_in_clean_otel_context", lambda coro: coro)
    return captured


@pytest.fixture
def fast_sleep(monkeypatch):
    async def _fast(delay: float) -> None:  # noqa: ARG001
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast)


@pytest.fixture
def make_command(sm, send_message_mock, db_session):
    def _make(
        active: list[tuple[str, int]] | None = None,
        bot: str | None = None,
        mod: str | None = None,
    ) -> tuple[PantsCommand, FakeChatters, FakePantsService]:
        chatters = FakeChatters(
            active if active is not None else [("User1", 101), ("User2", 102), ("User3", 103)], bot, mod
        )
        pants = FakePantsService()
        cmd = PantsCommand(
            sm,
            send_message_mock,
            lambda: SessionCtx(db_session),
            chatters=chatters,
            pants=pants,
            achievements=None,  # ачивка «Вернул своё» здесь не проверяется
        )
        return cmd, chatters, pants

    return _make


@pytest.fixture
def streamer() -> SimpleNamespace:
    return SimpleNamespace(login_name="Streamer", twitch_id="1001")


def make_event(
    text: str,
    chatter_name: str = "Chatter",
    chatter_login: str = "chatter",
    chatter_id: int = 77,
    reply_parent_name: str | None = None,
):
    event = {
        "broadcaster_user_id": 1,
        "broadcaster_user_login": CHANNEL,
        "broadcaster_user_name": "Streamer",
        "chatter_user_id": chatter_id,
        "chatter_user_login": chatter_login,
        "chatter_user_name": chatter_name,
        "message_id": str(uuid.uuid4()),
        "message": {"text": text, "fragments": []},
        "color": "#FFFFFF",
        "badges": [],
        "message_type": "text",
    }
    if reply_parent_name is not None:
        event["reply"] = {
            "parent_message_id": "pm-1",
            "parent_message_body": "parent",
            "parent_user_id": "3",
            "parent_user_name": reply_parent_name,
            "parent_user_login": "parent",
            "thread_message_id": "tm-1",
            "thread_user_id": "3",
            "thread_user_name": reply_parent_name,
            "thread_user_login": "parent",
        }
    return ChatMessageWebhookEventSchema.model_validate(event)


async def get_target_cd(sm, target: str) -> float | None:
    return await sm.get_state(channel=CHANNEL, command="pants", user=target, param=SMParam.TARGET_COOLDOWN)


async def set_raffle(sm, target: str, participants: list[list], ctx: RaffleContext | None = None) -> None:
    """Поставить стейт идущего розыгрыша (как это делает start_raffle).

    ``ctx=None`` — живой розыгрыш, начатый только что: без контекста с временем
    старта стейт считается потерянным (get_live_raffle_target).
    """
    await sm.set_state(participants, channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS)
    await sm.set_state(
        (ctx or RaffleContext(None, None, target, None)).to_state(),
        channel=CHANNEL,
        command="pants",
        param=SMParam.RAFFLE_INFO,
    )
    await sm.set_state(target, channel=CHANNEL, command="pants", param=SMParam.USER)


def lost_ctx(target: str = "User2", *, age: float | None = None) -> RaffleContext:
    """Контекст розыгрыша, который начат дольше RAFFLE_MAX_DURATION_SEC назад."""
    started = time() - (RAFFLE_MAX_DURATION_SEC + 1 if age is None else age)
    return RaffleContext(102, target.lower(), target, None, started_at=started)


class TestLostRaffle:
    """Финишёр — фоновая задача процесса: при рестарте она гибнет, а стейт в Redis
    остаётся. Розыгрыш старше RAFFLE_MAX_DURATION_SEC (или без времени старта —
    его писала прошлая версия кода) считается потерянным и чистится при первом
    же обращении, а не блокирует канал до истечения ключей."""

    @staticmethod
    async def raffle_state(sm) -> tuple:
        state = []
        for param in (SMParam.USER, SMParam.PARTICIPANTS, SMParam.RAFFLE_INFO):
            state.append(await sm.get_state(channel=CHANNEL, command="pants", param=param))
        return tuple(state)

    async def test_live_raffle_still_blocks_new_one(self, make_command, sm, send_message_mock, streamer):
        cmd, _, _ = make_command()
        await set_raffle(sm, "Lucky", [part("A", 201)])
        info_before = await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.RAFFLE_INFO)

        response = await cmd._handle(streamer, "Chatter", "!трусы")

        assert response == "Невозможно начать новый розыгрыш трусов, пока не разыграли трусы @Lucky"
        assert await self.raffle_state(sm) == ("Lucky", [part("A", 201)], info_before)
        assert send_message_mock.calls == []

    async def test_lost_raffle_is_cleared_and_new_one_starts(
        self, make_command, sm, send_message_mock, streamer, no_background_tasks
    ):
        """Рестарт посреди розыгрыша: следующий !трусы не упирается в мёртвый флаг."""
        cmd, _, _ = make_command()
        await set_raffle(sm, "User2", [part("A", 201)], lost_ctx())

        response = await cmd._handle(streamer, "Chatter", "!трусы @User1")

        assert "розыгрыш трусов @User1" in response
        user, participants, info = await self.raffle_state(sm)
        assert user == "User1"
        assert participants == []  # участники потерянного розыгрыша не подтекли
        assert info["target"] == [101, "user1", "User1"]
        await asyncio.sleep(0)  # даём созданной задаче fake_delay выполниться
        assert no_background_tasks == [RAFFLE_FINISH_DELAY_SEC]

    @pytest.mark.parametrize(("age_delta", "live"), [(-1, True), (1, False)])
    async def test_age_boundary(self, sm, age_delta, live):
        """Граница: розыгрыш ровно в пределах потолка длительности — ещё живой."""
        await set_raffle(sm, "User2", [], lost_ctx(age=RAFFLE_MAX_DURATION_SEC + age_delta))

        target = await get_live_raffle_target(sm, CHANNEL)

        assert target == ("User2" if live else None)
        state = await self.raffle_state(sm)
        if live:
            assert state[0] == "User2"
        else:
            assert state == (None, None, None)

    async def test_legacy_state_without_start_time_is_lost(self, make_command, sm, streamer):
        """Розыгрыш, начатый версией без started_at: процесс с его финишёром уже перезапущен."""
        cmd, _, _ = make_command()
        legacy = RaffleContext.from_state({"target": [102, "user2", "User2"], "style": None, "mode": "raffle"})
        await set_raffle(sm, "User2", [], legacy)

        response = await cmd._handle(streamer, "Chatter", "!трусы @User3")

        assert "розыгрыш трусов @User3" in response

    async def test_flag_without_context_is_lost(self, sm):
        await sm.set_state("User2", channel=CHANNEL, command="pants", param=SMParam.USER)

        assert await get_live_raffle_target(sm, CHANNEL) is None
        assert await self.raffle_state(sm) == (None, None, None)

    async def test_no_raffle_writes_nothing(self, sm):
        assert await get_live_raffle_target(sm, CHANNEL) is None
        assert await self.raffle_state(sm) == (None, None, None)

    @staticmethod
    def make_handler(sm, send_message_mock, db_session) -> PantsRaffleHandler:
        return PantsRaffleHandler(sm, send_message_mock, lambda: SessionCtx(db_session))

    async def test_plus_to_lost_raffle_ignored(self, sm, send_message_mock, db_session, streamer):
        """«+» больше не принимается и не отвечает «уже целых 5 человек» в никуда."""
        handler = self.make_handler(sm, send_message_mock, db_session)
        await set_raffle(sm, "User2", [part(n, 200 + i) for i, n in enumerate("ABCD")], lost_ctx())

        result = await handler.handle(streamer, make_event("+", chatter_name="E", chatter_login="e"))

        assert result is HandlerResult.SKIPED
        assert send_message_mock.calls == []
        assert await self.raffle_state(sm) == (None, None, None)

    async def test_minus_to_lost_raffle_ignored(self, sm, send_message_mock, db_session, streamer):
        handler = self.make_handler(sm, send_message_mock, db_session)
        await set_raffle(sm, "User2", [], lost_ctx())

        result = await handler.handle(streamer, make_event("-", chatter_name="User2", chatter_login="user2"))

        assert result is HandlerResult.SKIPED
        assert send_message_mock.calls == []
        assert await self.raffle_state(sm) == (None, None, None)


class TestRaffleStateTtl:
    """Стейт розыгрыша живёт минуты, а не дефолтные сутки (container.py): финишёр
    может погибнуть вместе с процессом, и ключи не должны переживать его надолго."""

    @staticmethod
    def key(param: SMParam, channel: str = "Streamer") -> str:
        return f"sm:{channel}:pants:-1:{param}"

    @pytest.fixture
    def make_redis_command(self, send_message_mock, db_session) -> tuple[PantsCommand, FakeRedis]:
        fake = FakeRedis()
        return (
            PantsCommand(
                RedisStateManager(fake),
                send_message_mock,
                lambda: SessionCtx(db_session),
                chatters=FakeChatters([("User1", 101), ("User2", 102), ("User3", 103)]),
                pants=FakePantsService(),
                achievements=None,
            ),
            fake,
        )

    @staticmethod
    def target() -> ActiveChatter:
        return ActiveChatter(name="User2", twitch_id=102, login="user2", ts=time(), role=ChatterRole.CHATTER)

    async def test_start_sets_short_ttl_on_all_state_keys(self, make_redis_command, streamer, no_background_tasks):
        cmd, fake = make_redis_command

        await cmd.start_raffle(streamer, self.target(), None, mode="raffle")
        await asyncio.sleep(0)  # даём созданной задаче fake_delay выполниться

        for param in (SMParam.USER, SMParam.PARTICIPANTS, SMParam.RAFFLE_INFO):
            assert fake.ttls[self.key(param)] == RAFFLE_STATE_TTL_SEC, param
        assert no_background_tasks == [RAFFLE_FINISH_DELAY_SEC]
        assert RAFFLE_STATE_TTL_SEC > RAFFLE_MAX_DURATION_SEC

    async def test_lock_flag_is_written_last(self, send_message_mock, streamer):
        """Флаг-замок ставится после контекста: прочитавший его всегда застанет контекст
        на месте и не примет только что начатый розыгрыш за потерянный."""

        class OrderRecorder(InMemoryStateManager):
            def __init__(self) -> None:
                super().__init__()
                self.order: list[SMParam] = []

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
                self.order.append(param)
                await super().set_state(value, channel=channel, user=user, command=command, param=param, ttl=ttl)

        recorder = OrderRecorder()
        cmd = PantsCommand(recorder, send_message_mock, None, pants=None, achievements=None)
        await cmd.start_raffle(streamer, self.target(), None, mode="raffle")
        await asyncio.sleep(0)

        assert recorder.order == [SMParam.PARTICIPANTS, SMParam.RAFFLE_INFO, SMParam.USER]

    async def test_plus_keeps_short_ttl(self, make_redis_command, send_message_mock, db_session, streamer):
        cmd, fake = make_redis_command
        await cmd.start_raffle(streamer, self.target(), None, mode="raffle")
        handler = PantsRaffleHandler(cmd._state_manager, send_message_mock, lambda: SessionCtx(db_session))

        result = await handler.handle(
            streamer, make_event("+", chatter_name="Alice", chatter_login="alice", chatter_id=201)
        )

        assert result is HandlerResult.HANDLED
        assert json.loads(fake.values[self.key(SMParam.PARTICIPANTS)][1:]) == [part("Alice", 201)]
        assert fake.ttls[self.key(SMParam.PARTICIPANTS)] == RAFFLE_STATE_TTL_SEC

    async def test_target_cooldown_ttl_matches_cooldown(self, make_redis_command, streamer):
        cmd, fake = make_redis_command

        await cmd._handle(streamer, "Chatter", "!трусы @User2")

        assert (
            fake.ttls["sm:Streamer:pants:102:target_cooldown"]
            == cmd.cooldown_timer_per_target + COOLDOWN_TTL_MARGIN_SEC
        )

    async def test_explicit_target_success(self, make_command, sm, send_message_mock, streamer, no_background_tasks):
        cmd, _, pants = make_command()

        response = await cmd._handle(streamer, "Chatter", "!трусы @User2")

        assert "розыгрыш трусов @User2" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) == "User2"
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS) == []
        info = await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.RAFFLE_INFO)
        assert info["target"] == [102, "user2", "User2"]
        # Справочник чаттеров: target записан при старте
        assert pants.current_calls == [(102, "user2", "User2")]
        # Кулдаун цели — по twitch-id (102), не по display name
        assert await get_target_cd(sm, 102) is not None
        assert await get_target_cd(sm, "User2") is None
        await asyncio.sleep(0)  # даём созданной задаче fake_delay выполниться
        assert no_background_tasks == [60]

    async def test_start_with_style_genitive(self, make_command, sm, streamer):
        """Вид пары подставляется в сообщение в родительном падеже."""
        cmd, _, pants = make_command()
        pants.current_style = PantsStyle(color=1, adj=1, noun=1)  # красные кружевные трусы

        response = await cmd._handle(streamer, "Chatter", "!трусы @User2")

        assert "розыгрыш красных кружевных трусов @User2" in response

    async def test_explicit_target_case_insensitive(self, make_command, sm, streamer, no_background_tasks):
        cmd, _, _ = make_command()
        response = await cmd._handle(streamer, "Chatter", "!трусы @user2")
        # Регистр цели сохраняется как в сообщении, проверка active — регистронезависимая
        assert "розыгрыш трусов @user2" in response

    async def test_streamer_alias_target(self, make_command, sm, streamer):
        """«!трусы стримера» — цель резолвится в логин стримера (должен быть активен)."""
        cmd, _, _ = make_command(active=[("Streamer", 100), ("User1", 101)])

        response = await cmd._handle(streamer, "Chatter", "!трусы стримера")

        assert "розыгрыш трусов @Streamer" in response
        assert await get_target_cd(sm, 100) is not None

    async def test_streamer_alias_inactive_rejected(self, make_command, sm, streamer):
        """Стример давно не писал в чат — его трусы разыграть нельзя."""
        cmd, _, _ = make_command(active=[("User1", 101)])

        response = await cmd._handle(streamer, "Chatter", "!трусы стримера")

        assert "Не вижу такого пользователя" in response

    async def test_bot_alias_resolves_active_bot(self, make_command, sm, streamer):
        cmd, _, _ = make_command(active=[("NightBot", 500), ("User1", 101)], bot="NightBot")

        response = await cmd._handle(streamer, "Chatter", "!трусы бота")

        assert "розыгрыш трусов @NightBot" in response

    async def test_bot_alias_capitalized(self, make_command, sm, streamer):
        """Алиасы-слова матчятся без регистра: «!трусы Бота»."""
        cmd, _, _ = make_command(active=[("NightBot", 500), ("User1", 101)], bot="NightBot")

        response = await cmd._handle(streamer, "Chatter", "!трусы Бота")

        assert "розыгрыш трусов @NightBot" in response

    async def test_bot_alias_no_bots(self, make_command, sm, streamer):
        cmd, _, _ = make_command(active=[("User1", 101)], bot=None)

        response = await cmd._handle(streamer, "Chatter", "!трусы бота")

        assert "Не нашлось активных ботов" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None

    async def test_mod_alias_no_mods(self, make_command, sm, streamer):
        cmd, _, _ = make_command(active=[("User1", 101)], mod=None)

        response = await cmd._handle(streamer, "Chatter", "!трусы модера")

        assert "Не нашлось модераторов" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None

    async def test_multiple_targets_rejected(self, make_command, sm, streamer):
        cmd, _, _ = make_command()
        response = await cmd._handle(streamer, "Chatter", "!трусы @User2 @User3")
        assert "только одну цель" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None

    async def test_unknown_target_rejected(self, make_command, sm, streamer):
        cmd, _, _ = make_command()
        response = await cmd._handle(streamer, "Chatter", "!трусы @Ghost")
        assert "Не вижу такого пользователя" in response

    async def test_at_without_name_rejected(self, make_command, sm, streamer):
        """«!трусы @» без ника: юзер явно хотел цель — отказ, а не рандом."""
        cmd, _, _ = make_command()
        response = await cmd._handle(streamer, "Chatter", "!трусы @")
        assert "Не вижу такого пользователя" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None

    async def test_denied_target_rejected(self, make_command, sm, db_session, streamer):
        cmd, _, _ = make_command()
        db_session.add(PantsDeny(name="user2"))
        await db_session.flush()

        response = await cmd._handle(streamer, "Chatter", "!трусы @User2")
        assert "запретил разыгрывать свои трусы" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None

    async def test_target_on_cooldown_rejected(self, make_command, sm, streamer):
        cmd, _, _ = make_command()
        await sm.set_state(time() - 10, channel=CHANNEL, command="pants", user=102, param=SMParam.TARGET_COOLDOWN)

        response = await cmd._handle(streamer, "Chatter", "!трусы @User2")
        assert "уже были недавно разыграны" in response

    async def test_cooldown_survives_display_rename(self, make_command, sm, streamer):
        """КД цели переживает смену display name: ключ стейта — twitch-id.
        По старым именным ключам смена ника обходила 20-минутный КД."""
        cmd, bot, _ = make_command(active=[("Vasya", 102)])

        assert "розыгрыш трусов @Vasya" in await cmd._handle(streamer, "Chatter", "!трусы @Vasya")

        # Чистим стейт раффла (finish_raffle перехвачен фикстурой), КД цели остаётся
        await sm.set_state(None, channel=CHANNEL, command="pants", param=SMParam.USER)
        await sm.set_state(None, channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS)
        await sm.set_state(None, channel=CHANNEL, command="pants", param=SMParam.RAFFLE_INFO)

        # Тот же юзер (id=102) в чате под новым display name
        bot._active = [("Вася", 102)]
        response = await cmd._handle(streamer, "Chatter", "!трусы @Вася")
        assert "уже были недавно разыграны" in response


class TestRandomTarget:
    async def test_no_active_users(self, make_command, sm, streamer):
        cmd, _, _ = make_command(active=[])
        response = await cmd._handle(streamer, "Chatter", "!трусы")
        assert "нет пользователей, чьи трусы можно было бы разыграть" in response

    async def test_all_on_cooldown_reports_min_wait(self, make_command, sm, streamer):
        cmd, _, _ = make_command()
        now = time()
        await sm.set_state(now - 10, channel=CHANNEL, command="pants", user=101, param=SMParam.TARGET_COOLDOWN)
        await sm.set_state(now - 100, channel=CHANNEL, command="pants", user=102, param=SMParam.TARGET_COOLDOWN)
        await sm.set_state(now - 50, channel=CHANNEL, command="pants", user=103, param=SMParam.TARGET_COOLDOWN)

        response = await cmd._handle(streamer, "Chatter", "!трусы")

        # Минимальный ts у User2 (id=102) — её и назовём (в сообщении — имя, не id)
        assert "Трусы @User2 разыграть можно будет через" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None

    async def test_denied_user_excluded_from_random(self, make_command, sm, db_session, monkeypatch, streamer):
        cmd, _, _ = make_command()
        db_session.add(PantsDeny(name="user1"))
        await db_session.flush()
        monkeypatch.setattr("twitch.chat.commands.pants.random.choice", lambda seq: seq[0])

        response = await cmd._handle(streamer, "Chatter", "!трусы")

        # User1 в deny-листе, второй по порядку — User2
        assert "розыгрыш трусов @User2" in response

    async def test_random_success(self, make_command, sm, monkeypatch, streamer, no_background_tasks):
        cmd, _, _ = make_command()
        monkeypatch.setattr("twitch.chat.commands.pants.random.choice", lambda seq: seq[0])

        response = await cmd._handle(streamer, "Chatter", "!трусы")

        assert "розыгрыш трусов @User1" in response
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) == "User1"
        await asyncio.sleep(0)
        assert no_background_tasks == [60]

    async def test_raffle_with_tiny_active_list(self, make_command, sm, streamer, no_background_tasks):
        """Розыгрыш проходит и при крошечном списке активных (один юзер)."""
        cmd, _, _ = make_command(active=[("Solo", 777)])

        response = await cmd._handle(streamer, "Chatter", "!трусы")

        assert "розыгрыш трусов @Solo" in response
        assert await get_target_cd(sm, 777) is not None


class TestCooldowns:
    async def test_per_user_cooldown_silent(self, make_command, sm, send_message_mock, streamer):
        cmd, _, _ = make_command()
        await sm.set_state("Lucky", channel=CHANNEL, command="pants", param=SMParam.USER)

        await cmd.handle(streamer, make_event("!трусы", chatter_id=1, chatter_login="a", chatter_name="A"))
        await cmd.handle(streamer, make_event("!трусы", chatter_id=1, chatter_login="a", chatter_name="A"))

        # Второй вызов того же юзера в пределах 5с — молчаливый "" из _cooldown_reply
        assert send_message_mock.last() == ""
        assert len(send_message_mock.calls) == 2

    async def test_per_chat_cooldown_silent(self, make_command, sm, send_message_mock, streamer):
        cmd, _, _ = make_command()
        await sm.set_state("Lucky", channel=CHANNEL, command="pants", param=SMParam.USER)

        await cmd.handle(streamer, make_event("!трусы", chatter_id=1, chatter_login="a", chatter_name="A"))
        await cmd.handle(streamer, make_event("!трусы", chatter_id=2, chatter_login="b", chatter_name="B"))

        assert send_message_mock.last() == ""

    @pytest.mark.parametrize(("flag", "expected"), [(True, True), (False, False)])
    def test_is_enabled(self, make_command, flag, expected):
        cmd, _, _ = make_command()
        assert cmd.is_enabled(TwitchUserSettings(enable_pants=flag)) is expected


class TestFinishRaffle:
    async def test_no_state_no_messages(self, make_command, send_message_mock, streamer):
        cmd, _, _ = make_command()
        await cmd.finish_raffle(streamer, "User2")
        assert send_message_mock.calls == []

    async def test_finish_after_target_evicted_from_active_list(self, make_command, sm, send_message_mock, streamer):
        """Сверхактивный чат вытеснил цель из UserListManager за время розыгрыша —
        finish_raffle живёт на стейте и список не читает."""
        cmd, bot, _ = make_command(active=[("User2", 102)])
        await cmd._handle(streamer, "Chatter", "!трусы @User2")
        bot._active = []  # цель вытеснена

        await cmd.finish_raffle(streamer, "User2")

        assert "остаются при тебе" in send_message_mock.last()
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None

    async def test_target_mismatch_cancels(self, make_command, sm, send_message_mock, streamer):
        cmd, _, _ = make_command()
        await set_raffle(sm, "User2", [part("A", 201), part("B", 202)])

        await cmd.finish_raffle(streamer, "SomeoneElse")

        assert send_message_mock.calls == []
        # Состояния не тронуты — их подчистит finish_raffle настоящего таргета
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) == "User2"

    async def test_no_participants(self, make_command, sm, send_message_mock, streamer):
        cmd, _, _ = make_command()
        await set_raffle(sm, "User2", [])

        await cmd.finish_raffle(streamer, "User2")

        assert "никто не принял участие" in send_message_mock.last()
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS) is None

    async def test_no_participants_change_mode_laundry(self, make_command, sm, send_message_mock, streamer):
        """0 участников на розыгрыше сменённой пары — «улетают в стирку навсегда»."""
        cmd, _, _ = make_command()
        await set_raffle(
            sm,
            "User2",
            [],
            RaffleContext(target_id=102, target_login="user2", target_name="User2", style=None, mode="change"),
        )

        await cmd.finish_raffle(streamer, "User2")

        assert "стирку навсегда" in send_message_mock.last()

    async def test_winner_is_target(self, make_command, sm, send_message_mock, streamer, fast_sleep):
        cmd, _, _ = make_command()
        await set_raffle(sm, "User2", [part("User2", 102)])

        await cmd.finish_raffle(streamer, "User2")

        messages = send_message_mock.messages()
        assert any("целый 1 человек" in m for m in messages)
        assert any("обладателем собственных трусов" in m for m in messages)
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None

    async def test_winner_gets_pants(self, make_command, sm, send_message_mock, streamer, fast_sleep, monkeypatch):
        cmd, _, _ = make_command()
        await set_raffle(sm, "User2", [part("Alice", 201), part("Bob", 202)])
        monkeypatch.setattr("twitch.chat.commands.pants.random.choice", lambda seq: seq[0])

        await cmd.finish_raffle(streamer, "User2")

        messages = send_message_mock.messages()
        assert any("целых 2 человека" in m for m in messages)
        winner = next(m.split("!")[0].lstrip("@").strip() for m in messages if "счастливым обладателем трусов" in m)
        assert winner in {"Alice", "Bob"}
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS) is None

    async def test_winner_message_with_style(
        self, make_command, sm, send_message_mock, streamer, fast_sleep, monkeypatch
    ):
        """Вид пары — родительным падежом: «обладателем красных кружевных трусов @X»."""
        cmd, _, _ = make_command()
        await set_raffle(
            sm,
            "User2",
            [part("Alice", 201)],
            RaffleContext(
                target_id=102,
                target_login="user2",
                target_name="User2",
                style=PantsStyle(color=1, adj=1, noun=1),
            ),
        )
        monkeypatch.setattr("twitch.chat.commands.pants.random.choice", lambda seq: seq[0])

        await cmd.finish_raffle(streamer, "User2")

        assert any("обладателем красных кружевных трусов @User2" in m for m in send_message_mock.messages())

    async def test_transfer_recorded(self, make_command, sm, send_message_mock, streamer, fast_sleep, monkeypatch):
        """Победа пишется в журнал: канал, цель, победитель, снапшот вида."""
        cmd, _, pants = make_command()
        await set_raffle(
            sm,
            "User2",
            [part("Alice", 201)],
            RaffleContext(
                target_id=102,
                target_login="user2",
                target_name="User2",
                style=PantsStyle(color=2, adj=3, noun=4),
            ),
        )
        monkeypatch.setattr("twitch.chat.commands.pants.random.choice", lambda seq: seq[0])

        await cmd.finish_raffle(streamer, "User2")

        assert len(pants.win_calls) == 1
        call = pants.win_calls[0]
        assert call["channel_id"] == 1001
        assert call["target"] == (102, "user2", "User2")
        assert call["winner"] == (201, "alice", "Alice")
        assert call["style"] == PantsStyle(color=2, adj=3, noun=4)
        assert call["participants_count"] == 1

    async def test_five_participants_plural(
        self, make_command, sm, send_message_mock, streamer, fast_sleep, monkeypatch
    ):
        cmd, _, _ = make_command()
        await set_raffle(sm, "User2", [part(n, 200 + i) for i, n in enumerate(["A", "B", "C", "D", "E"])])
        monkeypatch.setattr("twitch.chat.commands.pants.random.choice", lambda seq: seq[0])

        await cmd.finish_raffle(streamer, "User2")

        assert any("целых 5 человек" in m for m in send_message_mock.messages())

    @pytest.mark.parametrize(("pick", "winner", "rival"), [(0, "A", "B"), (-1, "H", "G")])
    async def test_fight_between_drumroll_and_winner(
        self, make_command, sm, send_message_mock, streamer, fast_sleep, monkeypatch, pick, winner, rival
    ):
        """8 участников + сработавший шанс: «драка за трусы» между барабанной дробью и результатом."""
        cmd, _, pants = make_command()
        monkeypatch.setattr("twitch.chat.commands.pants.PANTS_FIGHT_CHANCE", 1.0)
        monkeypatch.setattr("twitch.chat.commands.pants.random.choice", lambda seq: seq[pick])
        await set_raffle(
            sm,
            "User2",
            [part(n, 200 + i) for i, n in enumerate(["A", "B", "C", "D", "E", "F", "G", "H"])],
            RaffleContext(target_id=102, target_login="user2", target_name="User2", style=PantsStyle(1, 1, 1)),
        )

        await cmd.finish_raffle(streamer, "User2")

        messages = send_message_mock.messages()
        assert len(messages) == 3
        assert "*барабанная дробь*" in messages[0]
        assert messages[1] == (
            f"@{winner} и @{rival} буквально дерутся за трусы @User2,"
            f" но по итогу @{winner} прям зубами вырывает их из коварных лапищ @{rival} и убегает, коварно хихикая"
        )
        assert "обладателем красных кружевных трусов @User2 !" in messages[2]
        # Сценка не влияет на итог: победитель и запись в журнале те же, что и без неё
        assert pants.win_calls[0]["winner"][2] == winner
        assert pants.win_calls[0]["participants_count"] == 8

    async def test_no_fight_with_seven_participants(
        self, make_command, sm, send_message_mock, streamer, fast_sleep, monkeypatch
    ):
        """Порог — строго больше 7: при семи участниках драки нет даже со стопроцентным шансом."""
        cmd, _, _ = make_command()
        monkeypatch.setattr("twitch.chat.commands.pants.PANTS_FIGHT_CHANCE", 1.0)
        await set_raffle(sm, "User2", [part(n, 200 + i) for i, n in enumerate("ABCDEFG")])

        await cmd.finish_raffle(streamer, "User2")

        assert len(send_message_mock.messages()) == 2
        assert not any("дерутся за трусы" in m for m in send_message_mock.messages())

    async def test_no_fight_when_chance_missed(
        self, make_command, sm, send_message_mock, streamer, fast_sleep, monkeypatch
    ):
        """Шанс не сработал — обычный финал из двух сообщений."""
        cmd, _, _ = make_command()
        monkeypatch.setattr("twitch.chat.commands.pants.PANTS_FIGHT_CHANCE", 0.0)
        await set_raffle(sm, "User2", [part(n, 200 + i) for i, n in enumerate("ABCDEFGH")])

        await cmd.finish_raffle(streamer, "User2")

        assert len(send_message_mock.messages()) == 2
        assert not any("дерутся за трусы" in m for m in send_message_mock.messages())

    async def test_minus_during_fight_pause_skips_winner(
        self, make_command, sm, send_message_mock, streamer, monkeypatch
    ):
        """Жертва нажала «-» во время паузы после «драки»: победитель не объявляется,
        передача не пишется."""
        cmd, _, pants = make_command()
        monkeypatch.setattr("twitch.chat.commands.pants.PANTS_FIGHT_CHANCE", 1.0)
        sleeps = 0

        async def cancel_on_fight_pause(delay: float) -> None:  # noqa: ARG001
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:  # первая пауза — драматическая, вторая — после драки
                await sm.set_state(None, channel=CHANNEL, command="pants", param=SMParam.USER)

        monkeypatch.setattr(asyncio, "sleep", cancel_on_fight_pause)
        await set_raffle(sm, "User2", [part(n, 200 + i) for i, n in enumerate("ABCDEFGH")])

        await cmd.finish_raffle(streamer, "User2")

        messages = send_message_mock.messages()
        assert any("дерутся за трусы" in m for m in messages)
        assert not any("обладателем" in m for m in messages)
        assert pants.win_calls == []

    async def test_minus_during_final_pause_skips_winner(
        self, make_command, sm, send_message_mock, streamer, monkeypatch, db_session
    ):
        """Жертва нажала «-» во время 3-сек драматической паузы: победитель не
        объявляется, передача не пишется (хендлер уже ответил «отменяется»)."""
        cmd, _, pants = make_command()

        async def cancel_during_pause(delay: float) -> None:  # noqa: ARG001
            await sm.set_state(None, channel=CHANNEL, command="pants", param=SMParam.USER)

        monkeypatch.setattr(asyncio, "sleep", cancel_during_pause)
        await set_raffle(
            sm,
            "User2",
            [part("Alice", 201)],
            RaffleContext(target_id=102, target_login="user2", target_name="User2", style=PantsStyle(1, 1, 1)),
        )

        await cmd.finish_raffle(streamer, "User2")

        messages = send_message_mock.messages()
        assert any("Розыгрыш трусов окончен" in m for m in messages)  # анонс до паузы успел
        assert not any("обладателем" in m for m in messages)  # победителя не объявили
        assert pants.win_calls == []  # и передачу не записали

    async def test_raffle_replaced_during_final_pause_skips_winner(
        self, make_command, sm, send_message_mock, streamer, monkeypatch, db_session
    ):
        """Отмена «-» + мгновенный новый розыгрыш ТОЙ ЖЕ цели: старый финал не
        должен красть результат нового (сверяем участников, а не только имя)."""
        cmd, _, pants = make_command()

        async def replace_during_pause(delay: float) -> None:  # noqa: ARG001
            await set_raffle(sm, "User2", [], None)  # новый пустой розыгрыш

        monkeypatch.setattr(asyncio, "sleep", replace_during_pause)
        await set_raffle(
            sm,
            "User2",
            [part("Alice", 201)],
            RaffleContext(target_id=102, target_login="user2", target_name="User2", style=PantsStyle(1, 1, 1)),
        )

        await cmd.finish_raffle(streamer, "User2")

        assert not any("обладателем" in m for m in send_message_mock.messages())
        assert pants.win_calls == []
        # Стейт нового розыгрыша не тронут старым финалом
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) == "User2"

    async def test_legacy_participants_state_dropped(self, make_command, sm, send_message_mock, streamer):
        """Легаси-стейт участников (set имён от деплоя): розыгрыш тихо сбрасывается."""
        cmd, _, _ = make_command()
        await sm.set_state("User2", channel=CHANNEL, command="pants", param=SMParam.USER)
        await sm.set_state({"Alice", "Bob"}, channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS)

        await cmd.finish_raffle(streamer, "User2")

        assert send_message_mock.calls == []
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None

    async def test_achievement_only_in_raffle_mode(self, make_command, sm, send_message_mock, streamer, monkeypatch):
        """Ачивка «Вернул своё» не выдаётся за выигрыш своей сменённой пары."""
        cmd, _, _ = make_command(active=[("User2", 102), ("Streamer", 100)])
        unlocks: list[tuple[str, str]] = []
        cmd._achievements = SimpleNamespace(unlock=lambda twitch_id, code: unlocks.append((twitch_id, code)))
        monkeypatch.setattr("twitch.chat.commands.pants.random.choice", lambda seq: seq[0])

        # change-режим: стример выиграл свою старую пару при 5+ участниках
        # (random.choice -> seq[0], поэтому победитель первый в списке)
        await set_raffle(
            sm,
            "Streamer",
            [part(n, 200 + i) for i, n in enumerate(["Streamer", "A", "B", "C", "D"])],
            RaffleContext(target_id=100, target_login="streamer", target_name="Streamer", style=None, mode="change"),
        )
        await cmd.finish_raffle(streamer, "Streamer")
        assert unlocks == []

        # обычный розыгрыш — ачивка выдаётся
        await set_raffle(
            sm,
            "Streamer",
            [part(n, 200 + i) for i, n in enumerate(["Streamer", "A", "B", "C", "D"])],
            RaffleContext(target_id=100, target_login="streamer", target_name="Streamer", style=None, mode="raffle"),
        )
        await cmd.finish_raffle(streamer, "Streamer")
        assert unlocks == [("1001", "pants_kept")]


class TestRaffleHandler:
    @staticmethod
    def make_handler(sm, send_message_mock, db_session) -> PantsRaffleHandler:
        return PantsRaffleHandler(sm, send_message_mock, lambda: SessionCtx(db_session))

    async def test_plus_without_raffle_skipped(self, sm, send_message_mock, db_session, streamer):
        handler = self.make_handler(sm, send_message_mock, db_session)
        assert await handler.handle(streamer, make_event("+")) is HandlerResult.SKIPED

    async def test_plus_adds_participant(self, sm, send_message_mock, db_session, streamer):
        handler = self.make_handler(sm, send_message_mock, db_session)
        await set_raffle(sm, "User2", [])

        result = await handler.handle(
            streamer, make_event("+", chatter_name="Alice", chatter_login="alice", chatter_id=201)
        )

        assert result is HandlerResult.HANDLED
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS) == [
            [201, "alice", "Alice"]
        ]

    async def test_plus_as_reply_adds_participant(self, sm, send_message_mock, db_session, streamer):
        """«+» реплаем на сообщение розыгрыша: Twitch вставляет в text «@имя ». Хендлер видит
        исходный текст (сообщение по конвейеру не меняется) и находит «+» без адресата."""
        handler = self.make_handler(sm, send_message_mock, db_session)
        await set_raffle(sm, "User2", [])

        msg = make_event("@Alice +", "Bob", "bob", 202, reply_parent_name="Alice")
        result = await handler.handle(streamer, msg)

        assert result is HandlerResult.HANDLED
        assert msg.message.text == "@Alice +"
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS) == [[202, "bob", "Bob"]]

    async def test_duplicate_plus_skipped(self, sm, send_message_mock, db_session, streamer):
        handler = self.make_handler(sm, send_message_mock, db_session)
        await set_raffle(sm, "User2", [part("Alice", 201)])

        result = await handler.handle(streamer, make_event("+", chatter_name="Alice", chatter_login="alice"))

        assert result is HandlerResult.SKIPED
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS) == [part("Alice", 201)]

    async def test_fifth_participant_special_message(self, sm, send_message_mock, db_session, streamer):
        handler = self.make_handler(sm, send_message_mock, db_session)
        await set_raffle(sm, "User2", [part(n, 200 + i) for i, n in enumerate(["A", "B", "C", "D"])])

        await handler.handle(streamer, make_event("+", chatter_name="E", chatter_login="e"))

        assert any("целых 5 человек" in m for m in send_message_mock.messages())

    async def test_minus_from_target_cancels_raffle(self, sm, send_message_mock, db_session, streamer):
        handler = self.make_handler(sm, send_message_mock, db_session)
        await set_raffle(sm, "User2", [part("A", 201)])

        result = await handler.handle(streamer, make_event("-", chatter_name="User2", chatter_login="user2"))

        assert result is HandlerResult.HANDLED
        assert "розыгрыш отменяется" in send_message_mock.last()
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) is None
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS) is None
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.RAFFLE_INFO) is None

    async def test_minus_from_other_skipped(self, sm, send_message_mock, db_session, streamer):
        handler = self.make_handler(sm, send_message_mock, db_session)
        await set_raffle(sm, "User2", [part("A", 201)])

        result = await handler.handle(streamer, make_event("-", chatter_name="Alice", chatter_login="alice"))

        assert result is HandlerResult.SKIPED
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.USER) == "User2"

    async def test_denied_chatter_plus_not_added(self, sm, send_message_mock, db_session, streamer):
        handler = self.make_handler(sm, send_message_mock, db_session)
        db_session.add(PantsDeny(name="alice"))
        await db_session.flush()
        await set_raffle(sm, "User2", [])

        result = await handler.handle(streamer, make_event("+", chatter_name="Alice", chatter_login="alice"))

        assert result is HandlerResult.HANDLED
        assert await sm.get_state(channel=CHANNEL, command="pants", param=SMParam.PARTICIPANTS) == []

    async def test_plus_without_participants_state_skipped(self, sm, send_message_mock, db_session, streamer):
        handler = self.make_handler(sm, send_message_mock, db_session)
        await sm.set_state("User2", channel=CHANNEL, command="pants", param=SMParam.USER)

        result = await handler.handle(streamer, make_event("+", chatter_name="Alice", chatter_login="alice"))

        assert result is HandlerResult.SKIPED


class TestPantsDenyDb:
    async def test_check_denied_lowercases(self, make_command, db_session):
        cmd, _, _ = make_command()
        db_session.add(PantsDeny(name="user2"))
        await db_session.flush()

        denied = await cmd.check_denied("USER2", "User3")
        assert [d.name for d in denied] == ["user2"]

    async def test_check_denied_empty(self, make_command):
        cmd, _, _ = make_command()
        assert await cmd.check_denied("Nobody") == []
