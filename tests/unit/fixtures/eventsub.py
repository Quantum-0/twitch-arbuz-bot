# ruff: noqa: ARG002, ARG005

"""Строители и фейки для тестов ``services/eventsub``: обработчики собираются напрямую, без контейнера.

Обработчики наград собираются настоящие (реестр ``REWARD_HANDLERS``), подменяются только их зависимости —
``RewardsRig`` держит фейки, ``rig.dispatcher`` — диспетчер с ними.
"""

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from services.eventsub.raids import RaidService
from services.eventsub.rewards import (
    AiStickerReward,
    MemealertsReward,
    OverlayReward,
    RedemptionActions,
    RewardDeps,
    RewardDispatcher,
    RewardHandler,
    TTSReward,
)
from services.telegram_gateway import TelegramGateway
from twitch.client.twitch import ShoutoutResult, ShoutoutStatus

BROADCASTER_ID = "123456"

CD_KEY = "shoutout:cd:123456"
TARGET_KEY = "shoutout:target:123456"


def shoutout_result(status: ShoutoutStatus, **kwargs) -> ShoutoutResult:
    return ShoutoutResult(status=status, **kwargs)


class FakeMQTT:
    """MQTT-клиент: запоминает публикации (топик, payload, qos), всегда успешно."""

    def __init__(self) -> None:
        self.published: list[tuple[str, object, int]] = []

    async def publish(self, topic: str, payload: object, *, qos: int = 0) -> bool:
        self.published.append((topic, payload, qos))
        return True


class FakeCache:
    """Минимальный Cache для cooldown-ключей: get_str/set_str по полным именам ключей."""

    def __init__(self, values: dict[str, str] | None = None):
        self.values = dict(values or {})
        self.set_calls: list[tuple[str, str, int]] = []

    async def get_str(self, name: str, no_error: bool = True) -> str | None:
        return self.values.get(name)

    async def set_str(self, name: str, value: str, ttl: int = 3600, no_error: bool = True) -> None:
        self.values[name] = value
        self.set_calls.append((name, value, ttl))


class SequencedCdCache(FakeCache):
    """Гонка пробуждения: между чтением cd в _wait_own_cooldown и перепроверкой под
    локом другой ожидающий успел отправить — cd-ключ становится свежим."""

    def __init__(self, cd_values: list[str | None]):
        super().__init__()
        self._cd_values = list(cd_values)

    async def get_str(self, name: str, no_error: bool = True) -> str | None:
        if name == CD_KEY and self._cd_values:
            value = self._cd_values.pop(0)
            if value is None:
                self.values.pop(name, None)
                return None
            self.values[name] = value
            return value
        return await super().get_str(name, no_error)


async def settle(coro_mock, ticks: int = 100):
    """Ждём, пока фоновая задача (очередь shoutout, уведомление) доведёт мок до вызова.

    Тик — 10мс реального времени: часть задач сначала спит собственный кулдаун.
    """
    for _ in range(ticks):
        if coro_mock.await_count > 0:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Мок не был вызван: {coro_mock}")


async def drain(ticks: int = 30):
    """Даём фоновой задаче докрутиться до конца после settle()."""
    for _ in range(ticks):
        await asyncio.sleep(0)


def build_user(**overrides) -> SimpleNamespace:
    user = SimpleNamespace(
        id=1,
        twitch_id=BROADCASTER_ID,
        login_name="streamer",
        settings=SimpleNamespace(enable_shoutout_on_raid=False, ai_sticker_reward_id=None),
        memealerts=SimpleNamespace(memealerts_reward=None, access_token=None),
        tts=SimpleNamespace(enabled=True, tts_reward_id=None, max_length=200, model="tts-1", read_username=False),
        telegram=SimpleNamespace(
            telegram_user_id=None, stickers_enabled=False, stickers_chat_id=None, stickers_mode="photo"
        ),
    )
    for key, value in overrides.items():
        setattr(user, key, value)
    return user


def follow_payload(user_name: str = "follower"):
    return SimpleNamespace(
        event=SimpleNamespace(broadcaster_user_id=BROADCASTER_ID, user_name=user_name),
    )


def subscribe_payload():
    return SimpleNamespace(
        event=SimpleNamespace(broadcaster_user_id=BROADCASTER_ID, user_name="subber", tier="1000", is_gift=False),
    )


def resub_payload():
    return SimpleNamespace(
        event=SimpleNamespace(broadcaster_user_id=BROADCASTER_ID, user_name="subber", cumulative_months=7),
    )


def make_tts(enabled=True, reward="rew-t", read_username=False, model="tts-1"):
    return SimpleNamespace(
        enabled=enabled, tts_reward_id=reward, max_length=200, model=model, read_username=read_username
    )


def raid_payload(from_id: str = "999", viewers: int = 10):
    return SimpleNamespace(
        event=SimpleNamespace(
            to_broadcaster_user_id=BROADCASTER_ID,
            from_broadcaster_user_id=from_id,
            from_broadcaster_user_name="raider",
            viewers=viewers,
        ),
        subscription=SimpleNamespace(
            subscription_id="sub-raid", condition=SimpleNamespace(to_broadcaster_user_id=BROADCASTER_ID)
        ),
    )


def redemption_payload(reward_id: str, user_input: str = "text", user_login: str = "viewer", user_id: str = "42"):
    return SimpleNamespace(
        event=SimpleNamespace(
            broadcaster_user_id=BROADCASTER_ID,
            user_input=user_input,
            user_login=user_login,
            user_name=user_login.capitalize(),
            user_id=user_id,
            redemption_id="red-1",
        ),
        subscription=SimpleNamespace(condition=SimpleNamespace(reward_id=reward_id)),
    )


def build_raids(
    *, cache: FakeCache | None = None, user: SimpleNamespace | None = None
) -> tuple[RaidService, SimpleNamespace, SimpleNamespace]:
    """RaidService с фейками; возврат — (сервис, twitch, sse). ``user`` — стример канала рейда."""
    twitch = SimpleNamespace(
        shoutout=AsyncMock(return_value=shoutout_result(ShoutoutStatus.SUCCESS, http_status=204)),
        unsubscribe_raid=AsyncMock(),
    )
    sse = SimpleNamespace(has_clients=AsyncMock(return_value=False), broadcast=AsyncMock())
    service = RaidService(twitch=twitch, sse=sse, db_session_factory=None, cache=cache)
    if user is not None:
        service._load_user = AsyncMock(return_value=user)
    return service, twitch, sse


class FakeHandler(RewardHandler):
    """Обработчик, который подходит под любую награду и делает только то, что задано в тесте."""

    def __init__(self, deps: RewardDeps, handle: AsyncMock, **attrs: Any) -> None:
        super().__init__(deps)
        self._handle = handle
        for name, value in attrs.items():
            setattr(self, name, value)

    def matches(self, user, reward_id) -> bool:  # noqa: ANN001, ARG002
        return True

    async def handle(self, user: Any, payload: Any) -> None:
        await self._handle(user, payload)


class FakeStatistics:
    """StatisticsService: запоминает инкременты (тип, подтип)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def inc(self, type_: Any, subtype: str = "") -> None:
        self.calls.append((str(type_), subtype))


@dataclass
class RewardsRig:
    """Диспетчер наград с обработчиками реестра и фейками вместо внешних сервисов."""

    dispatcher: RewardDispatcher
    chat: SimpleNamespace  # send_message
    sse: SimpleNamespace  # has_clients / broadcast
    twitch: SimpleNamespace  # cancel_redemption / fulfill_redemption / disable_reward / send_warning
    stickers: SimpleNamespace  # build_sticker
    memealerts_v2: SimpleNamespace  # give_bonus
    memealerts_auth: SimpleNamespace  # get_token_of_user
    moderation: SimpleNamespace  # validate
    mqtt: FakeMQTT  # публикация команд в Telegram
    actions: RedemptionActions


class _FakeResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _FakeSession:
    """AsyncSession-заглушка: запоминает execute-вызовы, выдаёт результат маркера покупки."""

    def __init__(self, results: list[Any]) -> None:
        self._results = list(results)
        self.executed: list[Any] = []

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def execute(self, stmt: Any) -> Any:
        self.executed.append(stmt)
        return self._results.pop(0) if self._results else SimpleNamespace(scalar_one_or_none=lambda: None)

    async def commit(self) -> None:
        pass


def make_db_factory(marker_id: int | None = 7) -> tuple[Any, list[_FakeSession]]:
    """Фабрика сессий истории покупок (memealerts_deposits).

    Первый вызов — дедуп-маркер: вставлена строка с ``id = marker_id``; ``None`` — строка уже была
    (дубль доставки). Следующие вызовы — фиксация исхода, результат не читается. Возврат:
    (фабрика, созданные сессии — по одной на вызов).
    """
    sessions: list[_FakeSession] = []
    pending: list[Any] = [_FakeResult(marker_id)]

    def factory() -> _FakeSession:
        session = _FakeSession(pending[:1])
        pending.clear()
        sessions.append(session)
        return session

    return factory, sessions


def make_fresh_db_factory() -> Any:
    """Фабрика сессий для нескольких выкупов подряд: каждый получает свой дедуп-маркер.

    ``make_db_factory`` выдаёт маркер только первому выкупу — для тестов повтора
    («награду включили заново») это выглядело бы как дубль доставки.
    """
    return lambda: _FakeSession([_FakeResult(7)])


def build_rewards(
    *,
    handle: AsyncMock | None = None,
    handler_attrs: dict[str, Any] | None = None,
    statistics: Any = None,
    bans: Any = None,
    moderation: SimpleNamespace | None = None,
    db_session_factory: Any = None,
) -> RewardsRig:
    """Собрать диспетчер наград с фейками.

    ``handle`` — заменить обработчики реестра одним ``FakeHandler`` с этим ``handle``
    (тесты контракта ошибок); ``handler_attrs`` — его атрибуты (``ban_feature`` и т.п.).
    """
    if db_session_factory is None:
        db_session_factory = make_db_factory()[0]

    chat = SimpleNamespace(send_message=AsyncMock())
    sse = SimpleNamespace(has_clients=AsyncMock(return_value=False), broadcast=AsyncMock())
    twitch = SimpleNamespace(
        cancel_redemption=AsyncMock(),
        fulfill_redemption=AsyncMock(),
        disable_reward=AsyncMock(),
        send_warning=AsyncMock(),
    )
    mqtt = FakeMQTT()
    actions = RedemptionActions(twitch, telegram=TelegramGateway(mqtt))
    deps = RewardDeps(chat=chat, sse=sse, actions=actions, statistics=statistics)
    if moderation is None:
        moderation = SimpleNamespace(validate=lambda text: SimpleNamespace(is_banned=False, found_word=None))

    stickers = SimpleNamespace(build_sticker=AsyncMock(return_value="st-1"))
    memealerts_v2 = SimpleNamespace(give_bonus=AsyncMock(return_value=True))
    memealerts_auth = SimpleNamespace(get_token_of_user=AsyncMock(return_value="v2-token"))

    if handle is not None:
        handlers: tuple[RewardHandler, ...] = (FakeHandler(deps, handle, **(handler_attrs or {})),)
    else:
        handlers = (
            MemealertsReward(
                deps,
                memealerts_v2=memealerts_v2,
                memealerts_auth=memealerts_auth,
                db_session_factory=db_session_factory,
            ),
            AiStickerReward(deps, stickers=stickers, telegram=TelegramGateway(mqtt)),
            TTSReward(deps, moderation=moderation, twitch=twitch),
            OverlayReward(deps),
        )

    dispatcher = RewardDispatcher(deps, handlers, db_session_factory=db_session_factory, bans=bans)
    return RewardsRig(
        dispatcher=dispatcher,
        chat=chat,
        sse=sse,
        twitch=twitch,
        stickers=stickers,
        memealerts_v2=memealerts_v2,
        memealerts_auth=memealerts_auth,
        moderation=moderation,
        mqtt=mqtt,
        actions=actions,
    )
