# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Юнит-тесты ChatBot: отправка сообщений, метрики времени обработки, SSE-broadcast,
подписки каналов (update_bot_channels) и диспетчер CommandsManager."""

import ast
import asyncio
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from time import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa

from config import settings
from database.models import RiotAccount, User
from exceptions import ToManyChatUnsubscribesStartupException, UserNotFoundInDatabase
from schemas.api import StatsType
from schemas.enums import ChatterRole
from schemas.twitch import ChatMessageWebhookEventSchema
from tests.unit.fixtures.fake_redis import SessionCtx
from twitch.chat.base.base_command import Command
from twitch.chat.bot import ChatBot, ChatServices
from twitch.chat.command_manager import CommandsManager
from twitch.chat.commands.category import CategoryCommand
from twitch.chat.commands.lurk import LURK_MAX_AGE_SEC, UNLURK_AFTER_SEC, LurkCommand
from twitch.chat.commands.riot import RiotRankCommand
from twitch.chat.handlers.handlers import CommonMessagesHandler, HandlerResult, UnlurkHandler
from twitch.state_manager import InMemoryStateManager
from twitch.user_list_manager import ActiveChatter, UserListManager
from utils.chat_roles import THIS_BOT_NAME


def make_event(
    text: str = "hi",
    broadcaster_id: int = 123456,
    broadcaster_login: str = "test_user",
    chatter_id: int = 777,
    chatter_login: str = "chatter",
    reply_parent_name: str | None = None,
    source_broadcaster_id: int | None = None,
    with_emote: bool = False,
) -> ChatMessageWebhookEventSchema:
    event: dict[str, Any] = {
        "broadcaster_user_id": broadcaster_id,
        "broadcaster_user_login": broadcaster_login,
        "broadcaster_user_name": broadcaster_login,
        "chatter_user_id": chatter_id,
        "chatter_user_login": chatter_login,
        "chatter_user_name": chatter_login.capitalize(),
        "message_id": str(uuid4()),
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
            "parent_user_login": "parent_login",
            "thread_message_id": "tm-1",
            "thread_user_id": "3",
            "thread_user_name": reply_parent_name,
            "thread_user_login": "parent_login",
        }
    if source_broadcaster_id is not None:
        event["source_broadcaster_user_id"] = source_broadcaster_id
        event["source_broadcaster_user_name"] = "Source"
        event["source_broadcaster_user_login"] = "source"
        event["source_message_id"] = str(uuid4())
        event["source_badges"] = []
        event["is_source_only"] = False
    if with_emote:
        event["message"]["fragments"] = [
            {"type": "text", "text": "hi ", "cheermote": None, "emote": None, "mention": None},
            {
                "type": "emote",
                "text": "Kappa",
                "cheermote": None,
                "emote": {"id": "25", "emote_set_id": "0", "owner_id": "1", "format": ["static"]},
                "mention": None,
            },
        ]
    return ChatMessageWebhookEventSchema.model_validate(event)


class FakeStatistics:
    def __init__(self) -> None:
        self.counters: list[tuple[str, str]] = []
        self.channels: list[tuple[str, int]] = []
        self.timings: list[tuple[str, int]] = []

    def inc(self, type_, subtype: str = "", channel_id: int | None = None, amount: int = 1):  # noqa: ARG002
        self.counters.append((str(type_), subtype))

    def inc_timing(self, type_, subtype: str = "", value_ms: int = 0, **kwargs):  # noqa: ARG002
        self.timings.append((str(type_), value_ms))

    def mark_channel(self, subtype: str, channel_id: int) -> None:
        self.channels.append((subtype, channel_id))


class FakeSSEManager:
    def __init__(self, has_clients: bool = True) -> None:
        self._has = has_clients
        self.broadcasts: list[tuple[int, str, Any]] = []

    async def has_clients(self, user_id: int, channel: str) -> bool:  # noqa: ARG002
        return self._has

    async def broadcast(self, user_id: int, channel: str, payload: Any) -> None:
        self.broadcasts.append((user_id, channel, payload))


class FakeUserListManager:
    def __init__(self) -> None:
        self.handled: list[str] = []

    async def handle(self, channel: str, message: Any) -> None:
        self.handled.append(channel)

    def get_active_entries(self, channel: str, timeout: float | None = None) -> list[Any]:  # noqa: ARG002
        return [
            ActiveChatter(name="Alice", twitch_id=11, login="alice", ts=time() - 30, role=ChatterRole.CHATTER),
            ActiveChatter(name="Bob", twitch_id=22, login="bob", ts=time() - 90, role=ChatterRole.CHATTER),
        ]

    def get_active_users(self, channel: str, timeout: float | None = None) -> list[tuple[str, float]]:  # noqa: ARG002
        return [("Alice", time() - 30), ("Bob", time() - 90)]

    def get_last_active(self, channel: str, user: str, timeout: float | None = None) -> float | None:  # noqa: ARG002
        return 123.5


class ManagerStub(SimpleNamespace):
    """Стаб менеджера команд/хендлеров для on_message: handle + префильтр-кандидат."""

    async def is_candidate(self, message: Any) -> bool:  # noqa: ARG002
        return True

    async def is_any_candidate(self, message: Any) -> bool:  # noqa: ARG002
        return True


class _ScalarResult:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def all(self) -> list[Any]:
        return self._values


class _ExecuteResult:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def scalars(self) -> _ScalarResult:
        return _ScalarResult(self._values)


class _TrackingSession:
    """Фейковая AsyncSession: доступ после выхода из контекст-менеджера — ошибка.

    Ловит реюз закрытой сессии (баг update_bot_channels, PR #12): при ошибке
    execute/commit соединение оставалось checked-out до GC.
    """

    def __init__(self, result_values: list[Any]) -> None:
        self._result_values = result_values
        self.closed = False
        self.committed = False

    async def __aenter__(self) -> "_TrackingSession":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        self.closed = True
        return False

    async def execute(self, _query: Any) -> _ExecuteResult:
        assert not self.closed, "DB session reused after leaving its context manager"
        return _ExecuteResult(self._result_values)

    async def commit(self) -> None:
        assert not self.closed, "DB session committed after leaving its context manager"
        self.committed = True


class _TrackingSessionFactory:
    """Каждый вызов фабрики — независимая сессия; результаты выдаются по очереди."""

    def __init__(self, results: list[list[Any]]) -> None:
        self._results = results
        self.sessions: list[_TrackingSession] = []

    def __call__(self) -> _TrackingSession:
        session = _TrackingSession(self._results[len(self.sessions)])
        self.sessions.append(session)
        return session


def chat_services(**overrides: Any) -> ChatServices:
    """Сервисы команд для теста. Без аргументов — «пустые»: команды через startup не регистрируются."""
    empty: dict[str, Any] = {
        "pants": None,
        "achievements": None,
        "riot_integration": None,
        "stream_category": None,
        "moderation": None,
    }
    return ChatServices(**{**empty, **overrides})


def make_bot(db_session, statistics=None, sse=None, bans=None, services=None, state_manager=None) -> ChatBot:
    return ChatBot(
        db_session_factory=lambda: SessionCtx(db_session),
        state_manager=state_manager if state_manager is not None else InMemoryStateManager(),
        mqtt=SimpleNamespace(),
        statistics=statistics,
        sse_manager=sse,
        bans=bans,
        services=services if services is not None else chat_services(),
    )


@pytest.fixture
def bot(db_session) -> ChatBot:
    return make_bot(db_session)


class TestSendMessage:
    async def test_empty_message_noop(self, bot):
        bot._twitch = SimpleNamespace(send_chat_message=AsyncMock())
        await bot.send_message(SimpleNamespace(twitch_id="1", login_name="x"), "")
        bot._twitch.send_chat_message.assert_not_awaited()

    async def test_direct_send_via_api_with_stats(self, db_session):
        statistics = FakeStatistics()
        bot = make_bot(db_session, statistics=statistics)
        bot._twitch = SimpleNamespace(send_chat_message=AsyncMock())
        chat_user = SimpleNamespace(twitch_id="123456", login_name="test_user")

        await bot.send_message(chat_user, "hello")

        bot._twitch.send_chat_message.assert_awaited_once_with(
            stream_channel_id="123456",
            stream_channel_login="test_user",
            message="hello",
            reply_parent_message_id=None,
        )
        assert (str(StatsType.MESSAGE_OUTGOING), "") in statistics.counters
        assert ("outgoing", 123456) in statistics.channels

    async def test_send_message_never_records_processing_time(self, db_session):
        """Замер времени — обёртка полного пути, а не логика отправки: сколько бы сообщений ни ушло
        и из какой бы задачи, ``send_message`` пишет только счётчик исходящих."""
        statistics = FakeStatistics()
        bot = make_bot(db_session, statistics=statistics)
        bot._twitch = SimpleNamespace(send_chat_message=AsyncMock())

        await bot.send_message(SimpleNamespace(twitch_id="1", login_name="x"), "first")
        await asyncio.create_task(bot.send_message(SimpleNamespace(twitch_id="1", login_name="x"), "delayed"))

        assert statistics.counters == [(str(StatsType.MESSAGE_OUTGOING), "")] * 2
        assert statistics.timings == []

    async def test_send_message_from_broker(self, bot):
        bot._twitch = SimpleNamespace(send_chat_message=AsyncMock())
        await bot.send_message_from_broker(
            {
                "stream_channel_id": "42",
                "stream_channel_login": "chan",
                "message": "hi",
                "reply_parent_message_id": "pm-1",
                "for_source_only": True,
            }
        )
        bot._twitch.send_chat_message.assert_awaited_once_with(
            stream_channel_id="42",
            stream_channel_login="chan",
            message="hi",
            reply_parent_message_id="pm-1",
            for_source_only=True,
        )


class TestGetUser:
    async def test_found_and_login_sync(self, bot, test_user):
        async with bot._get_user_with_settings_by_twitch_id("123456") as user:
            assert user.login_name == "test_user"
            # login в сообщении отличается — синхронизируется
            assert user.settings is not None

    async def test_login_updated_on_mismatch(self, bot, test_user):
        async with bot._get_user_with_settings_by_twitch_id("123456") as user:
            user.login_name = "new_login"
        async with bot._get_user_with_settings_by_twitch_id("123456") as user:
            assert user.login_name == "new_login"  # commit в __exit__ сохранил

    async def test_not_found_raises(self, bot):
        with pytest.raises(UserNotFoundInDatabase):
            async with bot._get_user_with_settings_by_twitch_id("999"):
                pass


class TestSseBroadcast:
    async def test_broadcast_with_clients(self, db_session):
        sse = FakeSSEManager(has_clients=True)
        bot = make_bot(db_session, sse=sse)
        msg = make_event(text="hi Kappa", with_emote=True, chatter_login="chatter")

        await bot._broadcast_message_to_sse(msg)

        assert len(sse.broadcasts) == 1
        user_id, channel, payload = sse.broadcasts[0]
        assert user_id == 123456
        assert channel == "msg"
        data = json.loads(payload)
        assert data["text"] == "hi Kappa"
        assert data["username"] == "chatter"
        assert data["role"] == "chatter"
        assert data["emotes"] == [{"id": "25", "text": "Kappa"}]

    async def test_no_clients_no_broadcast(self, db_session):
        sse = FakeSSEManager(has_clients=False)
        bot = make_bot(db_session, sse=sse)
        await bot._broadcast_message_to_sse(make_event())
        assert sse.broadcasts == []

    async def test_no_sse_manager_noop(self, bot):
        await bot._broadcast_message_to_sse(make_event())  # не падает

    async def test_bad_broadcaster_id_swallowed(self, db_session):
        sse = FakeSSEManager(has_clients=True)
        bot = make_bot(db_session, sse=sse)
        msg = make_event()
        object.__setattr__(msg, "broadcaster_user_id", "not-a-number")
        await bot._broadcast_message_to_sse(msg)  # TypeError/ValueError проглочены
        assert sse.broadcasts == []


class TestStartup:
    async def test_startup_registers_all(self, db_session):
        """Стартап регистрирует все хендлеры (12) и команды (41) с явными зависимостями — без контейнера."""
        fake_chat = object()
        fake_twitch = SimpleNamespace(build_chat_client=AsyncMock(return_value=fake_chat))
        bans = object()
        services = chat_services(
            pants=object(),
            achievements=object(),
            riot_integration=object(),
            stream_category=object(),
            moderation=object(),
        )
        bot = make_bot(db_session, statistics=FakeStatistics(), sse=FakeSSEManager(), bans=bans, services=services)

        await bot.startup(fake_twitch)

        assert bot._chat is fake_chat
        assert bot._twitch is fake_twitch
        assert len(bot._handler_manager.handlers) == 12
        assert len(bot._command_manager.commands) == 41
        names = {c.command_name for c in bot._command_manager.commands}
        assert {"pants", "dice", "ban", "unban", "links", "steam", "whoami", "category"} <= names
        assert {"pants_change", "my_pants", "pants_collection", "pants_channel_top", "pants_rating"} <= names
        # Вопрос «что за игра?» должен дойти до GameQuestionHandler раньше, чем HelloHandler
        # съест сообщение с приветствием в адрес бота.
        handler_names = [type(handler).__name__ for handler in bot._handler_manager.handlers]
        assert handler_names.index("GameQuestionHandler") < handler_names.index("HelloHandler")

    async def test_startup_wires_shared_chatters_and_services(self, db_session):
        """Все команды и хендлеры видят один список активных — тот же, что ведёт ChatBot;
        сервисы приходят тем экземплярам, что переданы в ChatBot."""
        twitch = SimpleNamespace(build_chat_client=AsyncMock(return_value=object()))
        bans, sse = object(), FakeSSEManager()
        services = chat_services(
            pants=object(),
            achievements=object(),
            riot_integration=object(),
            stream_category=object(),
            moderation=object(),
        )
        bot = make_bot(db_session, sse=sse, bans=bans, services=services)

        await bot.startup(twitch)

        chatters = bot._user_list_manager
        assert all(command.chatters is chatters for command in bot._command_manager.commands)
        assert all(handler.chatters is chatters for handler in bot._handler_manager.handlers)
        commands = {type(command).__name__: command for command in bot._command_manager.commands}
        assert commands["BanCommand"]._twitch is twitch
        assert commands["BanCommand"]._bans is bans
        assert commands["UnbanCommand"]._bans is bans
        assert commands["PantsCommand"]._pants is services.pants
        assert commands["PantsCommand"]._achievements is services.achievements
        assert commands["PantsChangeCommand"]._pants is services.pants
        assert commands["MyPantsCommand"]._pants is services.pants
        assert commands["PantsRatingCommand"].__dict__.get("_pants") is None  # рейтинг не читает сервис
        assert commands["CategoryCommand"]._stream_category is services.stream_category
        assert all(
            command._riot is services.riot_integration for name, command in commands.items() if name.startswith("Riot")
        )
        handlers = {type(handler).__name__: handler for handler in bot._handler_manager.handlers}
        assert handlers["TTSHandler"]._sse_manager is sse
        assert handlers["TTSHandler"]._bans is bans
        assert handlers["TTSHandler"]._moderation is services.moderation
        assert handlers["GameQuestionHandler"]._stream_category is services.stream_category
        assert all(
            handler._riot is services.riot_integration for name, handler in handlers.items() if name.startswith("Riot")
        )


class TestOnMessageIntegration:
    async def test_dict_input_validated(self, bot, test_user, monkeypatch):
        """on_message принимает и dict, и модель — валидация EventSub-пейлоада."""
        calls = []

        async def _handle(user_settings, streamer, message, previous_active=None):
            calls.append("m")

        bot._command_manager = ManagerStub(handle=_handle)
        bot._handler_manager = ManagerStub(handle=_handle)
        monkeypatch.setattr(bot, "_broadcast_message_to_sse", AsyncMock())

        raw = make_event(text="hello").model_dump(mode="json")
        await bot.on_message(raw)

        assert calls == ["m", "m"]

    async def test_statistics_marked_incoming(self, db_session, test_user, monkeypatch):
        statistics = FakeStatistics()
        bot = make_bot(db_session, statistics=statistics)

        async def _handle(user_settings, streamer, message, previous_active=None):
            calls.append("m")

        calls: list[str] = []
        bot._command_manager = ManagerStub(handle=_handle)
        bot._handler_manager = ManagerStub(handle=_handle)
        monkeypatch.setattr(bot, "_broadcast_message_to_sse", AsyncMock())

        await bot.on_message(make_event())

        assert (str(StatsType.MESSAGE_INCOMING), "") in statistics.counters
        assert ("incoming", 123456) in statistics.channels

    async def test_login_synced_from_message(self, db_session, test_user, monkeypatch):
        bot = make_bot(db_session)
        calls: list[str] = []

        async def _handle(user_settings, streamer, message, previous_active=None):
            calls.append(streamer.login_name)

        bot._command_manager = ManagerStub(handle=_handle)
        bot._handler_manager = ManagerStub(handle=_handle)
        monkeypatch.setattr(bot, "_broadcast_message_to_sse", AsyncMock())

        # Логин в сообщении отличается от БД — синхронизируется до хендлеров
        await bot.on_message(make_event(broadcaster_login="new_login"))

        assert calls == ["new_login", "new_login"]

    async def test_unknown_user_raises(self, bot, monkeypatch):
        """Сообщение-кандидат (менеджеры-стабы) → полный путь: неизвестный стример — ошибка."""
        bot._command_manager = ManagerStub(handle=AsyncMock())
        bot._handler_manager = ManagerStub(handle=AsyncMock())
        monkeypatch.setattr(bot, "_broadcast_message_to_sse", AsyncMock())
        with pytest.raises(UserNotFoundInDatabase):
            await bot.on_message(make_event(broadcaster_id=404, broadcaster_login="ghost"))


async def _delayed_reply(bot: ChatBot, streamer: Any) -> None:
    await asyncio.sleep(0.01)
    await bot.send_message(streamer, "delayed reply")


class TestProcessingTime:
    """``message_processing_time`` — время полного пути сообщения (обёртка
    ``_measure_processing_time`` вокруг ``_process_candidate``): один замер на
    сообщение-кандидат. Бан-гейт и префильтр не замеряются; число ответов и задача, из
    которой они отправлены, на замер не влияют."""

    @staticmethod
    def _bot(db_session, statistics, *, candidate: bool = True) -> ChatBot:
        bot = make_bot(db_session, statistics=statistics, sse=FakeSSEManager(has_clients=False))
        bot._twitch = SimpleNamespace(send_chat_message=AsyncMock())
        bot._command_manager = ManagerStub(is_candidate=AsyncMock(return_value=candidate), handle=AsyncMock())
        bot._handler_manager = ManagerStub(is_any_candidate=AsyncMock(return_value=candidate), handle=AsyncMock())
        return bot

    async def test_candidate_is_measured_once_whatever_the_replies(self, db_session, test_user):
        statistics = FakeStatistics()
        bot = self._bot(db_session, statistics)
        delayed: list[asyncio.Task] = []

        async def _handle(user_settings, streamer, message, previous_active=None):
            await bot.send_message(streamer, "inline reply")
            # Ответ из detached-задачи — как драматические паузы IAmBotHandler и finish_raffle.
            delayed.append(asyncio.create_task(_delayed_reply(bot, streamer)))

        bot._handler_manager.handle = _handle

        await bot.on_message(make_event(text="!dice"))
        await asyncio.gather(*delayed)

        assert len(statistics.timings) == 1
        assert statistics.timings[0][0] == str(StatsType.MESSAGE_PROCESSING_TIME)
        assert statistics.timings[0][1] >= 0
        assert statistics.counters.count((str(StatsType.MESSAGE_OUTGOING), "")) == 2

    async def test_message_without_reply_is_measured(self, db_session, test_user):
        statistics = FakeStatistics()
        bot = self._bot(db_session, statistics)

        await bot.on_message(make_event(text="!dice"))

        assert len(statistics.timings) == 1
        assert statistics.counters == [(str(StatsType.MESSAGE_INCOMING), "")]

    async def test_prefiltered_message_is_not_measured(self, db_session):
        """Без этого среднее схлопывалось бы в нуль: почти весь чат отсекается префильтром за доли мс."""
        statistics = FakeStatistics()
        bot = self._bot(db_session, statistics, candidate=False)

        await bot.on_message(make_event(text="just chatting"))

        assert statistics.timings == []
        assert (str(StatsType.MESSAGE_INCOMING), "prefiltered") in statistics.counters

    async def test_banned_chatter_is_not_measured(self, db_session, test_user):
        from schemas.enums import BanFeature
        from services.bans import EffectiveBans

        statistics = FakeStatistics()
        bot = self._bot(db_session, statistics)
        bot._bans = SimpleNamespace(
            get_effective=AsyncMock(return_value=EffectiveBans(global_features=frozenset({BanFeature.CHAT_BOT.value})))
        )

        await bot.on_message(make_event(text="!dice"))

        assert statistics.timings == []
        assert (str(StatsType.BAN_BLOCKED), "chat_bot") in statistics.counters

    async def test_failed_processing_is_still_measured(self, db_session, test_user):
        """Обработка упала — замер записан (в ``finally``), исключение прошло дальше."""
        bot = self._bot(db_session, FakeStatistics())
        bot._command_manager.handle = AsyncMock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError, match="boom"):
            await bot.on_message(make_event(text="!dice"))

        assert len(bot._statistics.timings) == 1

    async def test_no_statistics_service(self, db_session, test_user):
        bot = self._bot(db_session, None)

        await bot.on_message(make_event(text="!dice"))  # замер писать некуда — не падает

        assert bot._command_manager.handle.await_count == 1


class TestPrefilter:
    """Префильтр: сообщение без совпадений с командами/хендлерами не ходит в БД."""

    @staticmethod
    def _bot(factory, statistics=None, sse=None) -> ChatBot:
        return ChatBot(
            db_session_factory=factory,
            state_manager=InMemoryStateManager(),
            mqtt=SimpleNamespace(),
            statistics=statistics,
            sse_manager=sse,
            services=chat_services(),
        )

    async def test_non_candidate_skips_db(self):
        calls: list[int] = []

        def factory():
            calls.append(1)
            raise AssertionError("session factory must not be called for non-candidate message")

        statistics = FakeStatistics()
        sse = FakeSSEManager(has_clients=True)
        bot = self._bot(factory, statistics=statistics, sse=sse)
        bot._user_list_manager = FakeUserListManager()

        await bot.on_message(make_event(text="просто болтовня в чате"))

        assert calls == []
        # Но метрики/список активных/SSE работают и без стримера из БД.
        # MESSAGE_INCOMING — ровно один раз на сообщение (subtype=prefiltered).
        incoming = [c for c in statistics.counters if c[0] == str(StatsType.MESSAGE_INCOMING)]
        assert incoming == [(str(StatsType.MESSAGE_INCOMING), "prefiltered")]
        assert ("incoming", 123456) in statistics.channels
        assert bot._user_list_manager.handled == ["test_user"]
        assert len(sse.broadcasts) == 1

    async def test_candidate_goes_full_path(self, db_session, test_user, monkeypatch):
        statistics = FakeStatistics()
        bot = make_bot(db_session, statistics=statistics)
        handles: list[str] = []

        async def _handle(user_settings, streamer, message, previous_active=None):  # noqa: ARG001
            handles.append(streamer.login_name)

        bot._command_manager = ManagerStub(handle=_handle)
        bot._handler_manager = ManagerStub(handle=_handle)
        monkeypatch.setattr(bot, "_broadcast_message_to_sse", AsyncMock())

        await bot.on_message(make_event(text="!cmdlist"))

        assert handles == ["test_user", "test_user"]
        # Полный путь: MESSAGE_INCOMING инкрементится ровно один раз (subtype="").
        assert statistics.counters.count((str(StatsType.MESSAGE_INCOMING), "")) == 1
        assert (str(StatsType.MESSAGE_INCOMING), "prefiltered") not in statistics.counters
        assert ("incoming", 123456) in statistics.channels

    async def test_command_alias_is_candidate(self, db_session, test_user, monkeypatch):
        """Реальный CommandsManager: алиас зарегистрированной команды → полный путь."""
        statistics = FakeStatistics()
        bot = make_bot(db_session, statistics=statistics)
        bot._command_manager.register(EchoCommand)
        monkeypatch.setattr(bot, "_broadcast_message_to_sse", AsyncMock())

        await bot.on_message(make_event(text="!эхо привет"))

        assert ("incoming", 123456) in statistics.channels  # дошли до загрузки стримера


class TestDropForBans:
    async def test_no_bans_service(self, bot):
        bot._bans = None
        assert await bot._drop_for_bans(make_event(), "chan") is False

    async def test_bot_role_bypasses(self, db_session, test_user):
        """Сообщения известных ботов не гоняются через бан-сервис."""
        checked = []

        class FakeBans:
            async def get_effective(self, twitch_id):
                checked.append(twitch_id)
                raise AssertionError("не должен вызываться для ботов")

        bot = make_bot(db_session, bans=FakeBans())
        msg = make_event(chatter_login="twibot_bot", chatter_id=111)
        # Бейдж бота
        object.__setattr__(
            msg,
            "badges",
            [type("B", (), {"set_id": "bot", "id": "1", "info": ""})()],
        )
        assert await bot._drop_for_bans(msg, "chan") is False
        assert checked == []

    async def test_banned_chatter_stats_and_sse(self, db_session, test_user):
        statistics = FakeStatistics()
        sse = FakeSSEManager()
        bot = make_bot(db_session, statistics=statistics, sse=sse)

        class FakeBans2:
            async def get_effective(self, twitch_id):  # noqa: ARG002
                from schemas.enums import BanFeature
                from services.bans import EffectiveBans

                return EffectiveBans(global_features=frozenset({BanFeature.CHAT_BOT.value}))

        bot._bans = FakeBans2()
        bot._user_list_manager = FakeUserListManager()
        msg = make_event()
        dropped = await bot._drop_for_bans(msg, "test_user")

        assert dropped is True
        # Забаненный чаттер тоже считается входящим — ровно один раз (subtype="").
        assert statistics.counters.count((str(StatsType.MESSAGE_INCOMING), "")) == 1
        assert (str(StatsType.BAN_BLOCKED), "chat_bot") in statistics.counters
        assert len(sse.broadcasts) == 1
        assert bot._user_list_manager.handled == ["test_user"]


class TestSendMessageModes:
    async def test_broker_mode_no_api_call(self, db_session, monkeypatch):
        """В режиме брокера отправка не ходит в Twitch API, но метрики пишутся."""
        from config import settings

        monkeypatch.setattr(settings.app, "direct_sending_messages", False)
        statistics = FakeStatistics()
        bot = make_bot(db_session, statistics=statistics)
        bot._twitch = SimpleNamespace(send_chat_message=AsyncMock())

        await bot.send_message(SimpleNamespace(twitch_id="123", login_name="x"), "msg")

        bot._twitch.send_chat_message.assert_not_awaited()
        assert (str(StatsType.MESSAGE_OUTGOING), "") in statistics.counters


class TestGetCommands:
    async def test_delegates_to_manager(self, bot, monkeypatch):
        expected = [("dice", "!dice", "кубик")]

        async def fake_get(user):
            assert user.login_name == "chan"
            return expected

        bot._command_manager = SimpleNamespace(get_commands_of_user=fake_get)
        result = await bot.get_commands(SimpleNamespace(login_name="chan"))
        assert result == expected


class TestUserListDelegation:
    """Публичные обёртки ChatBot над UserListManager — для веб-страниц и /admin."""

    async def test_get_last_active_users_formats_delay(self, bot):
        bot._user_list_manager = FakeUserListManager()
        result = await bot.get_last_active_users(SimpleNamespace(login_name="chan"))
        assert len(result) == 2
        name, delay = result[0]
        assert name == "Alice"
        assert "назад" in delay

    async def test_get_last_active_users_accepts_str(self, bot):
        bot._user_list_manager = FakeUserListManager()
        result = await bot.get_last_active_users("chan")
        assert result[0][0] == "Alice"

    async def test_count_and_reset_active_users(self, bot):
        """Сброс кэша на /admin чистит UserListManager через бот-обёртки, не лезя в приватное."""
        bot._user_list_manager = UserListManager()
        await bot._user_list_manager.handle("chan", make_event(chatter_id=1, chatter_login="a"))

        assert bot.count_active_users() == 1
        assert bot.reset_active_users() == 1
        assert bot.count_active_users() == 0


def _with_badges(message: ChatMessageWebhookEventSchema, *set_ids: str) -> ChatMessageWebhookEventSchema:
    """Бейджи чаттера (moderator/bot/…): модель pydantic — через object.__setattr__."""
    badges = [type("B", (), {"set_id": set_id, "id": "1", "info": ""})() for set_id in set_ids]
    object.__setattr__(message, "badges", badges)
    return message


class _Clock:
    """Управляемый ``time()`` для модулей конвейера чата."""

    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


WELCOME_BACK = "@Vasya, с возвращением из лурка!"


class TestUnlurkPipeline:
    """Авто-«с возвращением из лурка» в прод-порядке конвейера: реальный ``UserListManager``
    обновляется до хендлеров, хендлеру прежняя активность передаёт ``on_message``.

    Регрессия: хендлер читал активность автора уже после записи текущего сообщения —
    всегда «сейчас», и приветствие не уходило никогда.
    """

    @pytest_asyncio.fixture(loop_scope="session")
    async def chat(self, db_session, test_user, monkeypatch):
        test_user.settings.enable_lurk = True
        await db_session.commit()
        # Список активных, !лурк, кулдаун команды и хендлер — на одних часах
        clock = _Clock(time())
        for module in (
            "twitch.user_list_manager",
            "twitch.chat.commands.lurk",
            "twitch.chat.base.cooldown",
            "twitch.chat.base.cooldown_command",
            "twitch.chat.handlers.handlers",
        ):
            monkeypatch.setattr(f"{module}.time", clock)

        state_manager = InMemoryStateManager()
        bot = make_bot(db_session, state_manager=state_manager)
        bot._twitch = SimpleNamespace(send_chat_message=AsyncMock())
        bot._command_manager.register(LurkCommand)
        bot._handler_manager.register(UnlurkHandler)
        monkeypatch.setattr(bot, "_broadcast_message_to_sse", AsyncMock())
        return SimpleNamespace(bot=bot, clock=clock, state_manager=state_manager)

    @staticmethod
    async def _say(chat, text: str, *, later: float = 0) -> None:
        """Зритель Vasya пишет в канале test_user — через ``later`` секунд после предыдущего."""
        chat.clock.now += later
        await chat.bot.on_message(make_event(text=text, chatter_id=42, chatter_login="vasya"))

    @staticmethod
    def _replies(chat) -> list[str]:
        return [call.kwargs["message"] for call in chat.bot._twitch.send_chat_message.await_args_list]

    @staticmethod
    async def _lurk_state(chat):
        return await chat.state_manager.get_state(channel="test_user", user="vasya", command="lurk")

    async def test_welcome_back_after_five_minutes_of_silence(self, chat):
        """!лурк → молчал 5+ минут → написал: приветствие, лурк снят."""
        await self._say(chat, "!лурк")
        assert len(self._replies(chat)) == 1  # только объявление лурка

        await self._say(chat, "снова здесь", later=UNLURK_AFTER_SEC + 1)

        assert self._replies(chat)[-1] == WELCOME_BACK
        assert await self._lurk_state(chat) is None

    async def test_too_early_stays_in_lurk(self, chat):
        """Раньше 5 минут молчания приветствия нет — зритель ещё прощается, лурк остаётся."""
        await self._say(chat, "!лурк")

        await self._say(chat, "забыл сказать", later=UNLURK_AFTER_SEC - 10)

        assert len(self._replies(chat)) == 1
        assert await self._lurk_state(chat) is not None

        await self._say(chat, "снова здесь", later=UNLURK_AFTER_SEC + 1)
        assert self._replies(chat)[-1] == WELCOME_BACK

    async def test_farewell_messages_keep_the_lurk(self, chat):
        """«а, кстати…» → «теперь точно убежал» → «всем удачки» → пауза 20 минут → «с возвращением»."""
        await self._say(chat, "!лурк")
        for later, text in (
            (10, "а, кстати, стример, я тебе ещё хотел сказать"),
            (15, "всё, теперь точно убежал"),
            (20, "всем удачки"),
            (15, "вернусь через пол часика, ждите"),
        ):
            await self._say(chat, text, later=later)

        assert len(self._replies(chat)) == 1
        assert await self._lurk_state(chat) is not None

        await self._say(chat, "я вернулся", later=20 * 60)

        assert self._replies(chat)[-1] == WELCOME_BACK
        assert await self._lurk_state(chat) is None

    async def test_chatter_who_stayed_is_never_welcomed(self, chat):
        """Кто после !лурк продолжает общаться дольше окна прощаний — в лурк не уходил."""
        await self._say(chat, "!лурк")
        for _ in range(6):
            await self._say(chat, "болтаю", later=2 * 60)

        assert len(self._replies(chat)) == 1
        assert await self._lurk_state(chat) is None  # молча снят первым сообщением после окна прощаний

        await self._say(chat, "опять здесь", later=20 * 60)

        assert len(self._replies(chat)) == 1

    async def test_after_a_couple_of_hours_still_welcomed(self, chat):
        await self._say(chat, "!лурк")

        await self._say(chat, "я вернулся", later=2 * 60 * 60)

        assert self._replies(chat)[-1] == WELCOME_BACK

    async def test_too_late_is_not_welcomed(self, chat):
        """Через несколько часов (или на следующий день) лурк протух — приветствия нет."""
        await self._say(chat, "!лурк")

        await self._say(chat, "я вернулся", later=LURK_MAX_AGE_SEC + 1)

        assert len(self._replies(chat)) == 1
        assert await self._lurk_state(chat) is None


class TestUserListManager:
    """Реальный UserListManager: хранит имя и twitch-id активного чаттера и выбирает цели команд."""

    async def test_handle_stores_id_and_entries(self):
        ulm = UserListManager()
        await ulm.handle("Chan", make_event(chatter_id=42, chatter_login="vasya"))  # display: Vasya

        entries = ulm.get_active_entries("chan")  # канал регистронезависим
        assert [entry[:2] for entry in entries] == [("Vasya", 42)]
        # Прежний API не изменился
        assert ulm.get_active_users("chan")[0][0] == "Vasya"
        assert ulm.get_last_active("chan", "vasya") is not None  # известный зритель — timestamp

    async def test_handle_returns_previous_activity(self, monkeypatch):
        """handle возвращает прежнюю активность автора — до записи текущего сообщения."""
        ulm = UserListManager()
        monkeypatch.setattr("twitch.user_list_manager.time", lambda: 1000.0)
        assert await ulm.handle("chan", make_event(chatter_id=42, chatter_login="vasya")) is None  # первое сообщение

        monkeypatch.setattr("twitch.user_list_manager.time", lambda: 1060.0)
        assert await ulm.handle("Chan", make_event(chatter_id=42, chatter_login="vasya")) == 1000.0
        assert ulm.get_last_active("chan", "vasya") == 1060.0  # запись уже затёрта — прежнее время только через return

    async def test_last_active_of_unknown_chatter_is_none(self):
        """Неизвестный активному списку зритель — None, а не False (ложно «недавно писал»)."""
        ulm = UserListManager()
        assert ulm.get_last_active("chan", "nobody") is None

    async def test_entries_fresh_first_and_timeout(self):
        ulm = UserListManager()
        await ulm.handle("chan", make_event(chatter_id=1, chatter_login="old"))
        await ulm.handle("chan", make_event(chatter_id=2, chatter_login="new"))

        names = [entry.name for entry in ulm.get_active_entries("chan")]
        assert names == ["New", "Old"]  # свежие первыми
        assert [entry.name for entry in ulm.get_active_entries("chan", timeout=-1)] == []

    async def test_reset_forgets_every_channel(self):
        """Админский сброс (/admin, docs/redis.md): список пуст, пока чат снова не написали."""
        ulm = UserListManager()
        assert ulm.count() == 0
        assert ulm.reset() == 0

        await ulm.handle("chan", make_event(chatter_id=1, chatter_login="a"))
        await ulm.handle("other", make_event(chatter_id=2, chatter_login="b"))

        assert ulm.count() == 2
        assert ulm.reset() == 2
        assert ulm.count() == 0
        assert ulm.get_active_entries("chan") == []
        assert ulm.is_user_active("chan", "A") is False

        await ulm.handle("chan", make_event(chatter_id=1, chatter_login="a"))
        assert ulm.count() == 1

    async def test_target_lookups_accept_login_or_user(self):
        """Канал — логин (строка) или User: команды передают streamer из БД, хендлеры — логин."""
        ulm = UserListManager()
        await ulm.handle("Chan", make_event(chatter_id=42, chatter_login="vasya"))  # display: Vasya
        channel = User(id=1, twitch_id="123", login_name="chan")

        assert await ulm.get_last_active_users_with_ids("chan") == [("Vasya", 42)]
        assert await ulm.get_last_active_users_with_ids(channel) == [("Vasya", 42)]
        assert (await ulm.get_active_chatter("chan", "vasya")).twitch_id == 42
        assert (await ulm.get_active_chatter(channel, "VASYA")).login == "vasya"
        assert await ulm.get_active_chatter("chan", "petya") is None
        assert await ulm.get_random_active_user(channel) == "Vasya"

    async def test_random_targets_by_role(self, monkeypatch):
        """«Бота» — из активных ботов плюс наш; «модера» — только из активных модераторов."""
        ulm = UserListManager()
        await ulm.handle("chan", make_event(chatter_id=1, chatter_login="alice"))
        await ulm.handle("chan", _with_badges(make_event(chatter_id=2, chatter_login="mod"), "moderator"))
        await ulm.handle("chan", _with_badges(make_event(chatter_id=3, chatter_login="somebot"), "bot"))
        monkeypatch.setattr("twitch.user_list_manager.random.choice", lambda seq: seq[-1])

        # Записи выдаются свежие первыми, choice берёт последнюю
        assert await ulm.get_random_active_user("chan") == "Alice"
        assert await ulm.get_random_active_bot("chan", include_self=False) == "Somebot"
        assert await ulm.get_random_active_bot("chan") == THIS_BOT_NAME
        assert await ulm.get_random_active_mod("chan") == "Mod"

    async def test_random_bot_and_mod_absent(self):
        ulm = UserListManager()
        await ulm.handle("chan", make_event(chatter_id=1, chatter_login="alice"))

        # Нашего бота нет в списке активных (его исходящие не приходят вебхуком), но
        # «!кусь бота» всё равно имеет цель; чужих ботов и модераторов в чате нет.
        assert await ulm.get_random_active_bot("chan") == THIS_BOT_NAME
        assert await ulm.get_random_active_bot("chan", include_self=False) is None
        assert await ulm.get_random_active_mod("chan") is None


class TestUpdateBotChannels:
    @staticmethod
    def make_twitch(
        subs: list[dict[str, Any]],
        subscribe_results: list[tuple[Any, bool, dict[str, Any]]] | None = None,
    ) -> SimpleNamespace:
        async def get_subscriptions() -> list[SimpleNamespace]:
            return [SimpleNamespace(**s) for s in subs]

        async def subscribe_chat_messages(*users: Any) -> AsyncIterator[tuple[Any, bool, dict[str, Any]]]:
            results = subscribe_results if subscribe_results is not None else [(u, True, {}) for u in users]
            for item in results:
                yield item

        return SimpleNamespace(
            get_subscriptions=get_subscriptions,
            subscribe_chat_messages=subscribe_chat_messages,
            unsubscribe_event_sub=AsyncMock(),
        )

    async def test_subscribe_new_and_unsubscribe_stale(self, bot, db_session, test_user):
        test_user.settings.enable_chat_bot = True
        await db_session.commit()

        stale_sub = {"id": "sub-1", "type": "channel.chat.message", "condition": {"broadcaster_user_id": "999"}}
        other_sub = {"id": "sub-2", "type": "stream.online", "condition": {"broadcaster_user_id": "123456"}}
        bot._twitch = self.make_twitch(subs=[stale_sub, other_sub])

        await bot.update_bot_channels()

        # Отписались только от ненужного channel.chat.message
        bot._twitch.unsubscribe_event_sub.assert_awaited_once_with("sub-1")

    async def test_authorization_failure_disables_bot(self, bot, db_session, test_user):
        test_user.settings.enable_chat_bot = True
        await db_session.commit()

        bot._twitch = self.make_twitch(
            subs=[],
            subscribe_results=[(test_user, False, {"message": "subscription missing proper authorization"})],
        )

        await bot.update_bot_channels()

        await db_session.refresh(test_user.settings)
        assert test_user.settings.enable_chat_bot is False

    async def test_cleanup_update_uses_fresh_session(self):
        """UPDATE отключения ботов идёт в новой сессии, а не в переиспользованной закрытой."""
        user = User(id=42, twitch_id="123", login_name="streamer")
        factory = _TrackingSessionFactory([[user], [42]])
        bot = ChatBot(
            db_session_factory=factory,
            state_manager=InMemoryStateManager(),
            mqtt=SimpleNamespace(),
            services=chat_services(),
        )
        bot._twitch = self.make_twitch(
            subs=[],
            subscribe_results=[(user, False, {"message": "subscription missing proper authorization"})],
        )

        await bot.update_bot_channels()

        assert len(factory.sessions) == 2  # чтение каналов и UPDATE — в разных сессиях
        assert all(s.closed for s in factory.sessions)
        assert factory.sessions[1].committed

    async def test_too_many_unsubscribes_guard(self, bot, test_user, monkeypatch):  # noqa: ARG001
        from config import settings

        monkeypatch.setattr(settings.app, "exception_to_many_unsubscribes", 1)
        # 3 текущих подписки, 0 желаемых → 3 > 1 → исключение
        subs = [
            {"id": f"s{i}", "type": "channel.chat.message", "condition": {"broadcaster_user_id": str(100 + i)}}
            for i in range(3)
        ]
        bot._twitch = self.make_twitch(subs=subs)

        with pytest.raises(ToManyChatUnsubscribesStartupException):
            await bot.update_bot_channels()


class EchoCommand(Command):
    command_name = "echo"
    command_aliases = ["echo", "эхо"]
    command_description = "повторяет"

    def __init__(self, sm, send, db, **kwargs) -> None:
        super().__init__(sm, send, db, **kwargs)
        self.handled: list[str] = []

    def is_enabled(self, streamer_settings: Any) -> bool:
        return getattr(streamer_settings, "echo_enabled", True)

    async def handle(self, streamer: Any, message: ChatMessageWebhookEventSchema):
        self.handled.append(message.message.text)


@pytest.fixture
def manager() -> CommandsManager:
    sm = InMemoryStateManager()

    async def send(chat, message):  # noqa: ARG001
        pass

    mgr = CommandsManager(sm, send, None)
    mgr.register(EchoCommand)
    return mgr


class TestCommandsManager:
    async def test_register_instantiates(self, manager):
        assert len(manager.commands) == 1
        assert isinstance(manager.commands[0], EchoCommand)

    def test_register_passes_shared_chatters(self):
        """Менеджер передаёт командам свой список активных; без него команда видит пустой чат."""
        chatters = UserListManager()
        shared = CommandsManager(InMemoryStateManager(), AsyncMock(), None, chatters=chatters)
        shared.register(EchoCommand)
        assert shared.commands[0].chatters is chatters

        alone = CommandsManager(InMemoryStateManager(), AsyncMock(), None)
        alone.register(EchoCommand)
        assert isinstance(alone.commands[0].chatters, UserListManager)
        assert alone.commands[0].chatters.count() == 0

    def test_register_rejects_unknown_service(self):
        """Опечатка в имени сервиса падает на регистрации, а не в чате."""
        mgr = CommandsManager(InMemoryStateManager(), AsyncMock(), None)
        with pytest.raises(TypeError):
            mgr.register(EchoCommand, pants=object())

    @pytest.mark.parametrize(
        ("text", "should_handle"),
        [
            ("!echo hi", True),
            ("!echo", True),
            ("!эхо привет", True),
            ("!ECHO hi", True),  # lower()
            ("echo hi", False),  # без !
            ("!echoing", False),  # префикс чужой команды
            ("!other", False),
            ("просто текст", False),
        ],
    )
    async def test_dispatch(self, manager, text, should_handle):
        settings_stub = SimpleNamespace(echo_enabled=True, allow_shared_chat=True)
        await manager.handle(settings_stub, SimpleNamespace(), make_event(text=text))
        assert (len(manager.commands[0].handled) == 1) is should_handle

    async def test_disabled_command_skipped(self, manager):
        settings_stub = SimpleNamespace(echo_enabled=False, allow_shared_chat=True)
        await manager.handle(settings_stub, SimpleNamespace(), make_event(text="!echo hi"))
        assert manager.commands[0].handled == []

    async def test_shared_chat_skipped(self, manager):
        settings_stub = SimpleNamespace(echo_enabled=True, allow_shared_chat=False)
        msg = make_event(text="!echo hi", source_broadcaster_id=555)
        await manager.handle(settings_stub, SimpleNamespace(), msg)
        assert manager.commands[0].handled == []

    async def test_reply_prefix_ignored_on_dispatch_and_message_kept(self, manager):
        """Команда находится по тексту без reply-префикса «@имя », но само сообщение не меняется:
        хендлеры и SSE-оверлей чата после команд видят исходный текст."""
        settings_stub = SimpleNamespace(echo_enabled=True, allow_shared_chat=True)
        msg = make_event(text="@Alice !echo hi", reply_parent_name="Alice")
        await manager.handle(settings_stub, SimpleNamespace(), msg)
        assert len(manager.commands[0].handled) == 1
        assert msg.message.text == "@Alice !echo hi"

    async def test_statistics_inc_per_command(self):
        statistics = FakeStatistics()

        async def send(chat, message):  # noqa: ARG001
            pass

        mgr = CommandsManager(InMemoryStateManager(), send, None, statistics=statistics)
        mgr.register(EchoCommand)

        await mgr.handle(SimpleNamespace(allow_shared_chat=True), SimpleNamespace(), make_event(text="!echo x"))
        assert (str(StatsType.COMMAND_HANDLED), "echo") in statistics.counters

    async def test_get_commands_of_user(self, manager):
        settings_stub = SimpleNamespace(echo_enabled=True, allow_shared_chat=True)
        user = SimpleNamespace(settings=settings_stub)
        result = await manager.get_commands_of_user(user)
        assert result == [("echo", "!echo, !эхо", "повторяет")]

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("!echo hi", True),
            ("!echo", True),
            ("!эхо привет", True),
            ("!ECHO hi", True),  # lower()
            ("echo hi", False),  # без !
            ("!echoing", False),  # первый токен — не алиас
            ("!other", False),
            ("просто текст", False),
        ],
    )
    async def test_is_candidate(self, manager, text, expected):
        assert await manager.is_candidate(make_event(text=text)) is expected

    async def test_is_candidate_ignores_enablement(self, manager):
        """Префильтр не знает настроек стримера: алиас команды — кандидат даже выключенной."""
        assert await manager.is_candidate(make_event(text="!echo hi")) is True

    async def test_is_candidate_strips_reply_prefix_without_mutation(self, manager):
        """Reply-префикс «@имя » учитывается, но сообщение не мутируется."""
        msg = make_event(text="@Alice !echo hi", reply_parent_name="Alice")
        assert await manager.is_candidate(msg) is True
        assert msg.message.text == "@Alice !echo hi"


class _PipelineSession:
    """Фейковая сессия конвейера: знает, открыта ли её транзакция — то есть удержано ли соединение из пула."""

    def __init__(self, user: Any) -> None:
        self._user = user
        self._saved_login = user.login_name
        self.in_transaction = False
        self.commits = 0
        self.queries = 0
        self.new: list[Any] = []
        self.deleted: list[Any] = []
        self.fail_save = False

    @property
    def dirty(self) -> bool:
        return self._user.login_name != self._saved_login

    async def __aenter__(self) -> "_PipelineSession":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def execute(self, _query: Any) -> "_OneRowResult":
        self.queries += 1
        self.in_transaction = True  # соединение взято из пула и держится до commit/rollback
        return _OneRowResult(self._user)

    async def commit(self) -> None:
        self.commits += 1
        if self.fail_save and self.dirty:
            raise RuntimeError("db down")
        self._saved_login = self._user.login_name
        self.in_transaction = False


class _OneRowResult:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalar_one_or_none(self) -> Any:
        return self._row


def _pipeline_user(login_name: str = "test_user") -> SimpleNamespace:
    return SimpleNamespace(login_name=login_name, twitch_id="123456", settings=SimpleNamespace(allow_shared_chat=True))


class _SessionProbeCommand(Command):
    """``!эхо``: записывает состояние сессии конвейера на момент выполнения команды."""

    command_name = "echo"
    command_aliases = ["echo", "эхо"]
    command_description = "повторяет"

    def __init__(self, sm, send, db, *, chatters=None, session: _PipelineSession) -> None:
        super().__init__(sm, send, db, chatters=chatters)
        self.session = session
        self.seen: list[tuple[bool, int]] = []

    def is_enabled(self, streamer_settings: Any) -> bool:
        return True

    async def handle(self, streamer: Any, message: ChatMessageWebhookEventSchema) -> None:
        self.seen.append((self.session.in_transaction, self.session.queries))


class _TextProbeHandler(CommonMessagesHandler):
    """Хендлер после команд: запоминает, какой текст сообщения он видит."""

    def __init__(self, sm, send_message, db_session_factory=None, *, chatters=None, seen: list[str]) -> None:
        super().__init__(sm, send_message, db_session_factory, chatters=chatters)
        self.seen = seen

    def is_enabled(self, streamer_settings: Any) -> bool:
        return True

    async def handle(self, streamer: Any, message: ChatMessageWebhookEventSchema) -> HandlerResult:
        self.seen.append(message.message.text)
        return HandlerResult.SKIPED


def _pipeline_bot(session: _PipelineSession, sse: FakeSSEManager | None = None) -> ChatBot:
    return ChatBot(
        db_session_factory=lambda: session,
        state_manager=InMemoryStateManager(),
        mqtt=SimpleNamespace(),
        statistics=None,
        sse_manager=sse,
        bans=None,
        services=chat_services(),
    )


class TestDbSessionReleasedBeforeCommands:
    """Соединение из пула (5 + 10) не удерживается, пока команда ждёт внешние API (Riot — до ~10 с):
    транзакция загрузки стримера закрывается до команд, изменения сохраняются после — отдельной
    короткой транзакцией."""

    @staticmethod
    def _bot(session: _PipelineSession) -> tuple[ChatBot, _SessionProbeCommand]:
        bot = _pipeline_bot(session)
        bot._command_manager.register(_SessionProbeCommand, session=session)  # noqa: SLF001
        return bot, bot._command_manager.commands[0]  # noqa: SLF001

    async def test_command_runs_while_connection_is_released(self):
        session = _PipelineSession(_pipeline_user())
        bot, cmd = self._bot(session)

        await bot.on_message(make_event("!эхо hi"))

        assert cmd.seen == [(False, 1)]  # транзакция закрыта, новых запросов во время команды нет
        assert session.commits == 1  # только закрытие транзакции загрузки — сохранять нечего

    async def test_renamed_login_is_saved_by_second_short_transaction(self):
        session = _PipelineSession(_pipeline_user(login_name="old_login"))
        bot, cmd = self._bot(session)

        await bot.on_message(make_event("!эхо hi", broadcaster_login="new_login"))

        assert cmd.seen == [(False, 1)]  # и во время команды соединение не удерживалось
        assert session.commits == 2
        assert session.dirty is False

    async def test_failed_save_does_not_break_message(self, caplog):
        """Команды уже отработали: сбой записи не должен ронять обработку сообщения."""
        session = _PipelineSession(_pipeline_user(login_name="old_login"))
        session.fail_save = True
        bot, cmd = self._bot(session)
        sse = FakeSSEManager(has_clients=True)
        bot._sse_manager = sse  # noqa: SLF001

        with caplog.at_level(logging.ERROR, logger="twitch.chat.bot"):
            await bot.on_message(make_event("!эхо hi", broadcaster_login="new_login"))

        assert len(cmd.seen) == 1
        assert sse.broadcasts  # broadcast ушёл — обработка не оборвалась
        assert "Не удалось сохранить изменения стримера" in caplog.text

    async def test_renamed_login_reaches_database(self, db_session, test_user):
        bot = make_bot(db_session)
        bot._command_manager.register(EchoCommand)  # noqa: SLF001
        new_login = f"renamed_{uuid4().hex[:8]}"

        await bot.on_message(make_event("!эхо hi", broadcaster_login=new_login))

        saved = await db_session.scalar(sa.select(User.login_name).where(User.id == test_user.id))
        assert saved == new_login


class TestMessageIsNotMutated:
    """Текст сообщения по ходу конвейера не меняется. Раньше CommandsManager срезал reply-префикс
    «@имя » прямо в сообщении: хендлеры и SSE-оверлей чата на полном пути видели уже изменённый
    текст, на быстром — исходный."""

    async def test_reply_command_leaves_text_for_handlers_and_overlay(self):
        session = _PipelineSession(_pipeline_user())
        sse = FakeSSEManager(has_clients=True)
        bot = _pipeline_bot(session, sse)
        bot._command_manager.register(EchoCommand)  # noqa: SLF001
        seen: list[str] = []
        bot._handler_manager.register(_TextProbeHandler, seen=seen)  # noqa: SLF001
        msg = make_event(text="@Alice !эхо hi", reply_parent_name="Alice")

        await bot.on_message(msg)

        assert len(bot._command_manager.commands[0].handled) == 1  # noqa: SLF001 — команда нашлась без префикса
        assert seen == ["@Alice !эхо hi"]  # хендлер — исходный текст
        assert json.loads(sse.broadcasts[0][2])["text"] == "@Alice !эхо hi"  # и оверлей тоже
        assert msg.message.text == "@Alice !эхо hi"


async def _bot_with_rank_command(db_session, test_user, monkeypatch) -> tuple[ChatBot, AsyncMock]:
    """ChatBot с зарегистрированной ``!ранг``: канал в бете, аккаунт привязан, тумблер включён."""
    fake = SimpleNamespace(rank_text=AsyncMock(return_value="Ранг: Золото IV, 86 LP"))
    monkeypatch.setattr(settings.riot, "beta_users", test_user.login_name)

    async with db_session.begin_nested():
        db_session.add(RiotAccount(user_id=test_user.id, puuid="p" * 78))
        test_user.settings.enable_riot_rank = True
    # Фикстура user уже прогрела user.riot=None (до вставки строки) — в проде объект
    # пользователя загружается заново на каждое сообщение, здесь прогреваем так же.
    await db_session.refresh(test_user, ["riot"])

    sent = AsyncMock()
    bot = make_bot(db_session)
    # Команды получают отправку из менеджера при регистрации — подменяем до неё.
    bot._command_manager._send_message = sent  # noqa: SLF001
    bot._command_manager.register(RiotRankCommand, riot_integration=fake)  # noqa: SLF001
    monkeypatch.setattr(bot, "_broadcast_message_to_sse", AsyncMock())
    return bot, sent


def _rank_message(test_user) -> ChatMessageWebhookEventSchema:
    return make_event(text="!ранг", broadcaster_id=123456, broadcaster_login=test_user.login_name)


class TestRiotCommandsAnyTime:
    """Команды Riot (LoL) на время теста работают и при выключенном стриме (docs/riot.md).

    Чат-бот подписан на сообщения канала (EventSub ``channel.chat.message``), пока у
    стримера включён чат-бот — независимо от того, идёт ли трансляция. Статус стрима
    конвейер сообщений не запрашивает вовсе.
    """

    async def test_rank_answered_through_full_pipeline(self, db_session, test_user, monkeypatch):
        bot, sent = await _bot_with_rank_command(db_session, test_user, monkeypatch)

        # Канал вне эфира: о трансляции боту ничего не известно, приходит только сообщение
        await bot.on_message(_rank_message(test_user))

        sent.assert_awaited_once()
        assert sent.await_args.kwargs["message"] == "Ранг: Золото IV, 86 LP"
        assert sent.await_args.kwargs["chat"].login_name == test_user.login_name

    async def test_riot_message_outside_beta_never_reaches_riot(self, db_session, test_user, monkeypatch):
        """Вне беты «!ранг» выглядит как Riot-команда, но до Riot и до чата ничего не доходит."""
        bot, sent = await _bot_with_rank_command(db_session, test_user, monkeypatch)

        def forbidden_rank_text(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("Riot must not be asked outside beta")

        bot._command_manager.commands[0]._riot = SimpleNamespace(rank_text=forbidden_rank_text)  # noqa: SLF001
        monkeypatch.setattr(settings.riot, "beta_users", "somebody_else")

        await bot.on_message(_rank_message(test_user))

        sent.assert_not_awaited()

    def test_chat_pipeline_never_asks_whether_stream_is_live(self):
        """Статическая страховка: в конвейере чата нет обращений к статусу стрима.

        Иначе команды (в том числе Riot) замолчали бы вне эфира.
        """
        forbidden = ("get_streams", "helix/streams", "is_live", "is_online", "StreamOnline", "GetStreams")
        offenders = [
            f"{path}: {needle}"
            for path in sorted(Path("twitch/chat").rglob("*.py"))
            for needle in forbidden
            if needle in path.read_text(encoding="utf-8")
        ]
        assert offenders == []


class TestContainerWiring:
    def test_container_builds_chat_bot_with_command_services(self):
        """Граф реальных провайдеров (не фейк): chat_services → chat_bot → slovotron собирается,
        команды получают те же синглтоны, что и остальное приложение.

        Контейнер берётся без auto-wiring: настоящий ``Container()`` при создании
        оборачивает функции всех модулей из ``wiring_config`` — это глобальное состояние
        процесса, и из-за него падают тесты роутеров, идущие после такого теста.
        """
        from dependency_injector import containers

        import routers.web.pages as pages_module
        from container import Container

        class UnwiredContainer(Container):
            wiring_config = containers.WiringConfiguration(auto_wire=False)

        original_route_handler = pages_module.pants_collection_page
        container = UnwiredContainer()
        services = container.chat_services()
        bot = container.chat_bot()

        assert pages_module.pants_collection_page is original_route_handler  # wiring не ставился
        assert isinstance(services, ChatServices)
        assert bot._services is services
        assert services.pants is container.pants()
        assert services.achievements is container.achievements()
        assert services.riot_integration is container.riot_integration()
        assert services.stream_category is container.stream_category()
        assert services.moderation is container.moderation_service()
        assert container.chat_bot() is bot
        assert container.slovotron()._chat_bot is bot

    def test_container_builds_star_images_and_lists_its_router(self):
        """Реальный граф провайдеров: сервис своих картинок получает те же синглтоны, что и всё
        приложение (S3, реестр бустеров, фабрика сессий), а его роутер — в списке проводки: без
        строки в ``wiring_config`` ``@inject`` не применится, и FastAPI получит маркер ``Provide``
        вместо зависимости — увидели бы только на проде.
        """
        from dependency_injector import containers

        from container import Container
        from main import app
        from services.overlay_images import StarImageService

        class UnwiredContainer(Container):
            wiring_config = containers.WiringConfiguration(auto_wire=False)

        container = UnwiredContainer()
        service = container.star_images()

        assert isinstance(service, StarImageService)
        assert container.star_images() is service
        assert service._s3 is container.s3()
        assert service._boosty is container.boosty()
        assert service._db is container.db_session_factory()
        assert "routers.api.user.overlay_images" in Container.wiring_config.modules
        assert any(getattr(route, "path", None) == "/api/user/overlay/star-images" for route in app.routes)


def _reads_container(path: Path) -> bool:
    """Код модуля импортирует container_runtime или вызывает get_container (по AST, не по тексту)."""
    return any(
        (isinstance(node, ast.ImportFrom) and node.module == "container_runtime")
        or (isinstance(node, ast.Import) and any(alias.name == "container_runtime" for alias in node.names))
        or (isinstance(node, ast.Name) and node.id == "get_container")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
    )


def _raw_text_reads(path: Path) -> list[int]:
    """Номера строк, где читается сырой текст сообщения — ``message.message.text`` (по AST, не по тексту)."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute)
        and node.attr == "text"
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "message"
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "message"
    )


class TestCommandsGetPreparedText:
    """Инвариант TWI-18: команды не читают ``message.message.text`` — в нём может быть reply-префикс
    «@имя » (менеджер команд больше не срезает его в самом сообщении). Текст без префикса команда
    получает параметром (``_handle``) или берёт через ``text_without_reply_prefix``."""

    def test_base_classes_and_commands_do_not_read_raw_text(self):
        offenders = [
            f"{path}:{lineno}"
            for folder in ("twitch/chat/base", "twitch/chat/commands")
            for path in sorted(Path(folder).rglob("*.py"))
            for lineno in _raw_text_reads(path)
        ]

        assert offenders == []


class TestChatDependenciesAreExplicit:
    """Инвариант TWI-13: конвейер чата не тянет зависимости из глобального контейнера."""

    def test_chat_code_does_not_use_service_locator(self):
        offenders = [
            f"{path}: container_runtime" for path in sorted(Path("twitch/chat").rglob("*.py")) if _reads_container(path)
        ]
        assert offenders == []

    async def test_command_runs_with_explicit_fakes_only(self, monkeypatch):
        """Команда с сервисами собирается и отвечает с одними явными фейками; обращение
        к глобальному контейнеру роняет тест."""

        def no_container():
            raise AssertionError("commands must not use the global container")

        monkeypatch.setattr("container_runtime.get_container", no_container)
        sent: list[str] = []

        async def send(**kwargs: Any) -> None:
            sent.append(kwargs["message"])

        answer = "Сейчас играет: Hades"
        service = SimpleNamespace(answer_what_is_playing=AsyncMock(return_value=answer))
        command = CategoryCommand(InMemoryStateManager(), send, chatters=UserListManager(), stream_category=service)
        assert command.is_enabled(SimpleNamespace(enable_category=True))

        await command.handle(SimpleNamespace(login_name="chan"), make_event(text="!категория"))

        assert sent == ["@Chatter, " + answer]
        service.answer_what_is_playing.assert_awaited_once()
