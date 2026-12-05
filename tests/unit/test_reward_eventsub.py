# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Жизненный цикл подписки EventSub «на все награды» (services/reward_eventsub.py).

Инварианты (docs/overlays.md):
  * пока у канала есть живое SSE-соединение канала reward — подписка существует;
  * после закрытия последнего оверлея подписка снимается с лагом ≈ ALIVE_TTL_S + минута
    и в любом случае не позже 6 часов;
  * потеря данных Redis / перезапуск сервиса не рвёт подписку у открытого оверлея
    и не оставляет подписку навсегда у закрытого;
  * окно, открытое во время уборки или сверки, не остаётся без подписки: «обеспечить»
    и «снять» выполняются под замком канала.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from twitchAPI.type import TwitchResourceNotFound

from services import reward_eventsub
from utils.enums import SSEChannel

CHANNEL = "123456"
OTHER_CHANNEL = "987654"
ALIVE_KEY = f"eventsub:reward:alive:{CHANNEL}"
SUB_KEY = f"eventsub:reward:sub:{CHANNEL}"


@pytest.fixture(autouse=True)
def clean_failure_pause():
    """Пауза после сбоя Twitch — состояние модуля: сбой в одном тесте не глушит следующий."""
    reward_eventsub._ensure_blocked_until.clear()
    yield
    reward_eventsub._ensure_blocked_until.clear()


class FakeCache:
    """Строки и множества без TTL: «истечение» ключа эмулируем удалением.

    ``interleave`` — каждое чтение отдаёт управление циклу событий, как настоящий
    запрос в Redis: обнажает гонки read-modify-write, невидимые на мгновенном фейке.
    """

    def __init__(self, interleave: bool = False) -> None:
        self.strings: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}
        self.deleted: list[str] = []
        self.interleave = interleave

    async def _pause(self) -> None:
        if self.interleave:
            await asyncio.sleep(0)

    async def get_str(self, name: str, no_error: bool = True) -> str | None:
        await self._pause()
        return self.strings.get(name)

    async def set_str(self, name: str, value: str, ttl: int = 3600, no_error: bool = True) -> None:
        await self._pause()
        self.strings[name] = value

    async def delete(self, name: str, no_error: bool = True) -> None:
        self.deleted.append(name)
        self.strings.pop(name, None)
        self.sets.pop(name, None)

    async def get_set(self, name: str, no_error: bool = True) -> set[str]:
        await self._pause()
        return set(self.sets.get(name, set()))

    async def set_set(self, name: str, values: set[str], ttl: int = 3600, no_error: bool = True) -> None:
        await self._pause()
        self.sets[name] = set(values)


class Clock:
    """Виртуальные часы вместо ``time.monotonic()`` модуля."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TtlCache(FakeCache):
    """Как FakeCache, но ключи живут свой TTL по часам ``clock``."""

    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock
        self.expires: dict[str, float] = {}

    def _expire(self, name: str) -> None:
        if name in self.expires and self.expires[name] <= self.clock.now:
            self.strings.pop(name, None)
            self.sets.pop(name, None)
            self.expires.pop(name, None)

    async def get_str(self, name: str, no_error: bool = True) -> str | None:
        self._expire(name)
        return self.strings.get(name)

    async def set_str(self, name: str, value: str, ttl: int = 3600, no_error: bool = True) -> None:
        self.strings[name] = value
        self.expires[name] = self.clock.now + ttl

    async def delete(self, name: str, no_error: bool = True) -> None:
        self.deleted.append(name)
        self.strings.pop(name, None)
        self.sets.pop(name, None)
        self.expires.pop(name, None)

    async def get_set(self, name: str, no_error: bool = True) -> set[str]:
        self._expire(name)
        return set(self.sets.get(name, set()))

    async def set_set(self, name: str, values: set[str], ttl: int = 3600, no_error: bool = True) -> None:
        self.sets[name] = set(values)
        self.expires[name] = self.clock.now + ttl

    def flush(self) -> None:
        """Redis перезапущен без persistence: все ключи потеряны."""
        self.strings.clear()
        self.sets.clear()
        self.expires.clear()

    def ttl_left(self, name: str) -> float:
        return self.expires[name] - self.clock.now


class TwitchModel:
    """Подписки «на Twitch» с настоящим состоянием; ``slow_delete`` — DELETE «висит» в сети."""

    def __init__(self, subs: set[str] | None = None) -> None:
        self.subs = set(subs or ())
        self.created: list[str] = []
        self.find_calls: list[str | None] = []
        self.slow_delete = False
        self.delete_started = asyncio.Event()
        self.delete_may_finish = asyncio.Event()

    async def subscribe_channel_rewards(self, twitch_id: str) -> str:
        await asyncio.sleep(0)  # сетевой вызов
        sub_id = f"sub-new-{len(self.created) + 1}"
        self.created.append(sub_id)
        self.subs.add(sub_id)
        return sub_id

    async def find_channel_reward_subscriptions(self, twitch_id: str | None = None) -> list[dict]:
        self.find_calls.append(twitch_id)
        await asyncio.sleep(0)  # сетевой вызов
        return [sub(sub_id, twitch_id or CHANNEL) for sub_id in sorted(self.subs)]

    async def unsubscribe_event_sub(self, sub_id: str) -> None:
        if self.slow_delete:
            self.delete_started.set()
            await self.delete_may_finish.wait()
        self.subs.discard(sub_id)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    # Подменяем имя ``time`` в модуле, а не time.monotonic целиком: по нему считает таймеры event loop.
    monkeypatch.setattr(reward_eventsub, "time", SimpleNamespace(monotonic=clock.monotonic))
    return clock


def sub(sub_id: str, channel: str = CHANNEL, status: str = "enabled") -> dict:
    return {"id": sub_id, "status": status, "condition": {"broadcaster_user_id": channel}}


def make_world(
    existing: list | None = None,
    sse_clients: bool = False,
    cache: FakeCache | None = None,
    twitch=None,
):
    if twitch is None:
        twitch = SimpleNamespace(
            subscribe_channel_rewards=AsyncMock(return_value="sub-new"),
            find_channel_reward_subscriptions=AsyncMock(return_value=list(existing or [])),
            unsubscribe_event_sub=AsyncMock(),
        )
    ssem = SimpleNamespace(has_clients=AsyncMock(return_value=sse_clients))
    return cache or FakeCache(), twitch, ssem


def unsubscribed_ids(twitch) -> list[str]:
    return [call.args[0] for call in twitch.unsubscribe_event_sub.await_args_list]


# ── ensure_subscription / attach ─────────────────────────────────────────────


async def test_attach_creates_subscription_and_marks_channel() -> None:
    cache, twitch, ssem = make_world()

    await reward_eventsub.attach(cache, twitch, CHANNEL)

    twitch.subscribe_channel_rewards.assert_awaited_once_with(CHANNEL)
    assert cache.strings[SUB_KEY] == "sub-new"
    assert cache.strings[ALIVE_KEY] == "1"
    assert CHANNEL in cache.sets[reward_eventsub._USERS_SET]


async def test_attach_adopts_existing_enabled_subscription() -> None:
    cache, twitch, ssem = make_world(existing=[sub("sub-old")])

    await reward_eventsub.attach(cache, twitch, CHANNEL)

    twitch.subscribe_channel_rewards.assert_not_awaited()
    twitch.unsubscribe_event_sub.assert_not_awaited()
    assert cache.strings[SUB_KEY] == "sub-old"


async def test_attach_removes_broken_and_duplicate_subscriptions() -> None:
    cache, twitch, ssem = make_world(
        existing=[
            sub("sub-enabled"),
            sub("sub-broken", status="notification_failures_exceeded"),
            sub("sub-pending", status="webhook_callback_verification_pending"),
            sub("sub-dup"),
        ]
    )

    await reward_eventsub.attach(cache, twitch, CHANNEL)

    assert sorted(unsubscribed_ids(twitch)) == ["sub-broken", "sub-dup", "sub-pending"]
    twitch.subscribe_channel_rewards.assert_not_awaited()
    assert cache.strings[SUB_KEY] == "sub-enabled"


async def test_attach_replaces_broken_subscription_with_new_one() -> None:
    cache, twitch, ssem = make_world(existing=[sub("sub-broken", status="notification_failures_exceeded")])

    await reward_eventsub.attach(cache, twitch, CHANNEL)

    assert unsubscribed_ids(twitch) == ["sub-broken"]
    twitch.subscribe_channel_rewards.assert_awaited_once_with(CHANNEL)
    assert cache.strings[SUB_KEY] == "sub-new"


async def test_fresh_marker_skips_twitch_entirely() -> None:
    """Отметка жива (обычный reconnect оверлея) — Twitch не переспрашивается."""
    cache, twitch, ssem = make_world()
    cache.strings[SUB_KEY] = "sub-old"

    await reward_eventsub.ensure_subscription(cache, twitch, CHANNEL)

    twitch.find_channel_reward_subscriptions.assert_not_awaited()
    twitch.subscribe_channel_rewards.assert_not_awaited()


async def test_attach_survives_twitch_failure_but_keeps_channel_alive() -> None:
    cache, twitch, ssem = make_world()
    twitch.find_channel_reward_subscriptions.side_effect = httpx.ConnectError("twitch down")

    await reward_eventsub.attach(cache, twitch, CHANNEL)  # не бросает

    assert cache.strings[ALIVE_KEY] == "1"
    assert SUB_KEY not in cache.strings


async def test_two_windows_opening_together_create_one_subscription() -> None:
    """Два окна открываются одновременно: замок канала не даёт второму увидеть «пусто»
    и создать подписку дублем (Twitch ответил бы 409)."""
    cache, _, _ = make_world()
    twitch = TwitchModel()

    await asyncio.gather(
        reward_eventsub.attach(cache, twitch, CHANNEL),
        reward_eventsub.attach(cache, twitch, CHANNEL),
    )

    assert twitch.created == ["sub-new-1"]
    assert twitch.find_calls == [CHANNEL]
    assert cache.strings[SUB_KEY] == "sub-new-1"


async def test_users_set_survives_concurrent_updates() -> None:
    """Список каналов перечитывается и перезаписывается: два канала одновременно не затирают
    друг друга (read-modify-write под общим замком)."""
    cache = FakeCache(interleave=True)

    await asyncio.gather(
        reward_eventsub._remember_user(cache, CHANNEL),
        reward_eventsub._remember_user(cache, OTHER_CHANNEL),
    )

    assert cache.sets[reward_eventsub._USERS_SET] == {CHANNEL, OTHER_CHANNEL}


async def test_create_conflict_409_adopts_subscription_created_by_parallel_connect() -> None:
    """Второй POST получает 409 — забираем уже созданную подписку."""
    cache = FakeCache()
    request = httpx.Request("POST", "https://api.twitch.tv/helix/eventsub/subscriptions")
    twitch = SimpleNamespace(
        subscribe_channel_rewards=AsyncMock(
            side_effect=httpx.HTTPStatusError("409", request=request, response=httpx.Response(409, request=request))
        ),
        find_channel_reward_subscriptions=AsyncMock(return_value=[sub("sub-first")]),
        unsubscribe_event_sub=AsyncMock(),
    )

    await reward_eventsub.ensure_subscription(cache, twitch, CHANNEL)

    assert cache.strings[SUB_KEY] == "sub-first"


async def test_create_conflict_409_without_found_subscription_reraises() -> None:
    cache = FakeCache()
    request = httpx.Request("POST", "https://api.twitch.tv/helix/eventsub/subscriptions")
    twitch = SimpleNamespace(
        subscribe_channel_rewards=AsyncMock(
            side_effect=httpx.HTTPStatusError("409", request=request, response=httpx.Response(409, request=request))
        ),
        find_channel_reward_subscriptions=AsyncMock(return_value=[]),
    )

    with pytest.raises(httpx.HTTPStatusError):
        await reward_eventsub.ensure_subscription(cache, twitch, CHANNEL)


async def test_other_create_errors_propagate() -> None:
    cache = FakeCache()
    request = httpx.Request("POST", "https://api.twitch.tv/helix/eventsub/subscriptions")
    twitch = SimpleNamespace(
        subscribe_channel_rewards=AsyncMock(
            side_effect=httpx.HTTPStatusError("500", request=request, response=httpx.Response(500, request=request))
        ),
        find_channel_reward_subscriptions=AsyncMock(return_value=[]),
    )

    with pytest.raises(httpx.HTTPStatusError):
        await reward_eventsub.ensure_subscription(cache, twitch, CHANNEL)


# ── heartbeat-тики ───────────────────────────────────────────────────────────


async def test_heartbeat_keeps_channel_alive_on_every_tick() -> None:
    cache, twitch, ssem = make_world()
    cache.strings[SUB_KEY] = "sub-old"

    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, 1)
    cache.strings.pop(ALIVE_KEY)  # TTL истёк между тиками
    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, 2)

    assert cache.strings[ALIVE_KEY] == "1"
    twitch.find_channel_reward_subscriptions.assert_not_awaited()


async def test_heartbeat_rechecks_live_marker_periodically() -> None:
    """При живой отметке Twitch переспрашивается раз в ENSURE_EVERY_TICKS — на случай,
    когда Twitch молча отозвал подписку (событие revocation потеряно)."""
    cache, twitch, ssem = make_world(existing=[sub("sub-live")])
    cache.strings[SUB_KEY] = "sub-live"
    every = reward_eventsub.ENSURE_EVERY_TICKS

    for tick in range(1, every):
        await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, tick)
    assert twitch.find_channel_reward_subscriptions.await_count == 0

    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, every)

    assert twitch.find_channel_reward_subscriptions.await_count == 1
    twitch.subscribe_channel_rewards.assert_not_awaited()
    assert cache.strings[SUB_KEY] == "sub-live"


async def test_heartbeat_recreates_revoked_subscription() -> None:
    """Отметки нет, на Twitch подписки нет: ближайший тик создаёт новую."""
    cache, twitch, ssem = make_world(existing=[])

    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, tick=1)

    twitch.subscribe_channel_rewards.assert_awaited_once_with(CHANNEL)
    assert cache.strings[SUB_KEY] == "sub-new"


async def test_periodic_recheck_recreates_silently_revoked_subscription() -> None:
    """Отметка жива, а подписки на Twitch уже нет (событие revocation потеряно):
    периодическая сверка замечает это и создаёт подписку заново."""
    cache, twitch, ssem = make_world(existing=[])
    cache.strings[SUB_KEY] = "sub-revoked"

    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, tick=reward_eventsub.ENSURE_EVERY_TICKS)

    twitch.find_channel_reward_subscriptions.assert_awaited_once_with(CHANNEL)
    twitch.subscribe_channel_rewards.assert_awaited_once_with(CHANNEL)
    assert cache.strings[SUB_KEY] == "sub-new"


async def test_periodic_recheck_adopts_subscription_recreated_by_twitch_id_change() -> None:
    """Отметка указывает на старый id, живая подписка — с другим id (пересоздана вручную):
    отметка обновляется, вторая подписка не создаётся."""
    cache, twitch, ssem = make_world(existing=[sub("sub-live")])
    cache.strings[SUB_KEY] = "sub-stale"

    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, tick=reward_eventsub.ENSURE_EVERY_TICKS)

    twitch.subscribe_channel_rewards.assert_not_awaited()
    assert cache.strings[SUB_KEY] == "sub-live"


async def test_heartbeat_heals_missing_marker_on_next_tick() -> None:
    """Отметка потеряна (Redis перезапущен), подписка на Twitch жива: подписку забираем,
    не дожидаясь периодической проверки и не создавая вторую."""
    cache, twitch, ssem = make_world(existing=[sub("sub-live")])

    for tick in range(1, reward_eventsub.ENSURE_EVERY_TICKS):
        await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, tick)

    twitch.find_channel_reward_subscriptions.assert_awaited_once_with(CHANNEL)
    twitch.subscribe_channel_rewards.assert_not_awaited()
    assert cache.strings[SUB_KEY] == "sub-live"
    assert CHANNEL in cache.sets[reward_eventsub._USERS_SET]


async def test_heartbeat_swallows_twitch_failure() -> None:
    cache, twitch, ssem = make_world()
    twitch.find_channel_reward_subscriptions.side_effect = RuntimeError("boom")

    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, tick=1)

    assert cache.strings[ALIVE_KEY] == "1"


async def test_redis_flush_while_overlay_is_open_is_healed_on_next_tick(clock) -> None:
    """Redis потерял все ключи, а оверлей открыт: SSE-цикл жив, соединение живо — ближайший
    тик восстанавливает подписку, не создавая вторую."""
    cache, twitch, ssem = make_world(cache=TtlCache(clock), twitch=TwitchModel({"sub-live"}))
    ssem.has_clients.return_value = True
    await reward_eventsub.attach(cache, twitch, CHANNEL)  # окно открылось: подписку забрали
    twitch.find_calls.clear()

    cache.flush()

    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, tick=1)

    assert twitch.find_calls == [CHANNEL]
    assert twitch.created == []
    assert cache.strings[SUB_KEY] == "sub-live"
    assert CHANNEL in cache.sets[reward_eventsub._USERS_SET]
    assert cache.ttl_left(ALIVE_KEY) == reward_eventsub.ALIVE_TTL_S


async def test_expired_marker_is_refreshed_from_twitch(clock) -> None:
    """Отметка живёт SUB_MARKER_TTL_S: истёкшую — сверяем с Twitch на ближайшем тике
    (даже не кратном ENSURE_EVERY_TICKS) и продлеваем, не создавая подписку заново."""
    cache = TtlCache(clock)
    twitch = TwitchModel()
    await reward_eventsub.attach(cache, twitch, CHANNEL)
    assert cache.ttl_left(SUB_KEY) == reward_eventsub.SUB_MARKER_TTL_S

    clock.advance(reward_eventsub.SUB_MARKER_TTL_S + 1)

    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, tick=3)

    assert twitch.find_calls == [CHANNEL, CHANNEL]
    assert twitch.created == ["sub-new-1"]
    assert cache.strings[SUB_KEY] == "sub-new-1"
    assert cache.ttl_left(SUB_KEY) == reward_eventsub.SUB_MARKER_TTL_S
    assert CHANNEL in cache.sets[reward_eventsub._USERS_SET]


async def test_failure_pauses_twitch_requests_without_breaking_liveness(clock) -> None:
    """Twitch недоступен: не переспрашивать его каждым тиком (раз в 15 с), но живость
    канала продлевать и после паузы подписку довести."""
    cache = TtlCache(clock)
    twitch = SimpleNamespace(
        subscribe_channel_rewards=AsyncMock(return_value="sub-new"),
        find_channel_reward_subscriptions=AsyncMock(side_effect=httpx.ConnectError("twitch down")),
        unsubscribe_event_sub=AsyncMock(),
    )
    _, twitch, _ = make_world(cache=cache, twitch=twitch)

    await reward_eventsub.attach(cache, twitch, CHANNEL)
    clock.advance(reward_eventsub.ENSURE_RETRY_DELAY_S - 1)
    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, tick=1)
    assert twitch.find_channel_reward_subscriptions.await_count == 1
    assert await cache.get_str(ALIVE_KEY) == "1"
    assert cache.ttl_left(ALIVE_KEY) == reward_eventsub.ALIVE_TTL_S

    clock.advance(2)
    twitch.find_channel_reward_subscriptions.side_effect = None
    await reward_eventsub.on_heartbeat_tick(cache, twitch, CHANNEL, tick=2)

    assert twitch.find_channel_reward_subscriptions.await_count == 2
    assert cache.strings[SUB_KEY] == "sub-new"


async def test_failure_pause_is_per_channel() -> None:
    """Сбой по одному каналу не глушит проверку по другому."""
    cache = FakeCache()
    calls: list[str] = []

    async def find(twitch_id=None):
        calls.append(twitch_id)
        if twitch_id == CHANNEL:
            raise httpx.ConnectError("twitch down")
        return [sub("sub-other", twitch_id)]

    twitch = SimpleNamespace(
        subscribe_channel_rewards=AsyncMock(),
        find_channel_reward_subscriptions=find,
        unsubscribe_event_sub=AsyncMock(),
    )

    await reward_eventsub.attach(cache, twitch, CHANNEL)  # сбой → пауза для CHANNEL
    await reward_eventsub.attach(cache, twitch, OTHER_CHANNEL)

    assert calls == [CHANNEL, OTHER_CHANNEL]
    assert cache.strings[f"eventsub:reward:sub:{OTHER_CHANNEL}"] == "sub-other"


# ── is_alive / cleanup_idle ──────────────────────────────────────────────────


async def test_is_alive_by_key_or_by_sse_connection() -> None:
    cache, twitch, ssem = make_world()
    ssem.has_clients.return_value = False

    assert not await reward_eventsub.is_alive(cache, ssem, CHANNEL)

    cache.strings[ALIVE_KEY] = "1"
    assert await reward_eventsub.is_alive(cache, ssem, CHANNEL)

    # Ключ потерян (рестарт Redis), соединение ещё живо — канал считается живым.
    cache.strings.pop(ALIVE_KEY)
    ssem.has_clients.return_value = True
    assert await reward_eventsub.is_alive(cache, ssem, CHANNEL)
    ssem.has_clients.assert_awaited_with(int(CHANNEL), SSEChannel.REWARD)


async def test_cleanup_keeps_subscription_while_overlay_is_alive() -> None:
    """Два окна, одно закрыли: канал жив, подписка не трогается."""
    cache, twitch, ssem = make_world()
    await reward_eventsub.attach(cache, twitch, CHANNEL)
    await reward_eventsub.attach(cache, twitch, CHANNEL)
    await reward_eventsub.keep_alive(cache, CHANNEL)

    removed = await reward_eventsub.cleanup_idle(cache, twitch, ssem)

    assert removed == 0
    twitch.unsubscribe_event_sub.assert_not_awaited()
    assert cache.strings[SUB_KEY] == "sub-new"


async def test_cleanup_keeps_subscription_while_sse_connection_outlives_redis_key() -> None:
    """Рестарт Redis: ключ живости потерян, соединение в памяти есть — подписку не снимаем."""
    cache, twitch, ssem = make_world(sse_clients=True)
    await reward_eventsub.attach(cache, twitch, CHANNEL)
    cache.strings.pop(ALIVE_KEY)

    removed = await reward_eventsub.cleanup_idle(cache, twitch, ssem)

    assert removed == 0
    twitch.unsubscribe_event_sub.assert_not_awaited()


async def test_subscription_is_removed_after_liveness_ttl_and_kept_before_it(clock) -> None:
    """Последний оверлей закрыт: пока живёт ключ живости (ALIVE_TTL_S) подписка терпит
    перерывы OBS и рестарт сервиса, после — снимается первым же проходом уборки.
    Список каналов живёт дольше ключа живости, иначе уборке было бы нечего снимать."""
    cache = TtlCache(clock)
    _, twitch, ssem = make_world(cache=cache)
    await reward_eventsub.attach(cache, twitch, CHANNEL)

    clock.advance(reward_eventsub.ALIVE_TTL_S - 1)
    assert await reward_eventsub.cleanup_idle(cache, twitch, ssem) == 0
    twitch.unsubscribe_event_sub.assert_not_awaited()

    clock.advance(2)
    assert await reward_eventsub.cleanup_idle(cache, twitch, ssem) == 1

    assert unsubscribed_ids(twitch) == ["sub-new"]
    assert SUB_KEY not in cache.strings
    assert CHANNEL not in cache.sets.get(reward_eventsub._USERS_SET, set())


async def test_cleanup_after_redis_restart_finds_subscription_on_twitch() -> None:
    """Отметка с id подписки потеряна — подписку ищем на самом Twitch и снимаем."""
    cache, twitch, ssem = make_world(existing=[sub("sub-1"), sub("sub-2")])
    cache.sets[reward_eventsub._USERS_SET] = {CHANNEL}

    removed = await reward_eventsub.cleanup_idle(cache, twitch, ssem)

    assert removed == 1
    twitch.find_channel_reward_subscriptions.assert_awaited_once_with(CHANNEL)
    assert sorted(unsubscribed_ids(twitch)) == ["sub-1", "sub-2"]
    assert CHANNEL not in cache.sets.get(reward_eventsub._USERS_SET, set())


async def test_cleanup_treats_already_removed_subscription_as_success() -> None:
    """404 на удаление — Twitch сам снял подписку (revocation): канал всё равно забыт."""
    cache, twitch, ssem = make_world()
    await reward_eventsub.attach(cache, twitch, CHANNEL)
    cache.strings.pop(ALIVE_KEY)
    twitch.unsubscribe_event_sub.side_effect = TwitchResourceNotFound("gone")

    removed = await reward_eventsub.cleanup_idle(cache, twitch, ssem)

    assert removed == 1
    assert SUB_KEY not in cache.strings
    assert CHANNEL not in cache.sets.get(reward_eventsub._USERS_SET, set())


async def test_cleanup_unsubscribe_failure_still_forgets_channel_and_continues() -> None:
    """Twitch недоступен в момент уборки: канал всё равно забывается (осиротевшую подписку
    снимет часовая сверка), соседний канал обрабатывается в том же проходе."""
    cache, twitch, ssem = make_world()
    for channel in (CHANNEL, OTHER_CHANNEL):
        cache.strings[f"eventsub:reward:sub:{channel}"] = f"sub-{channel}"
    cache.sets[reward_eventsub._USERS_SET] = {CHANNEL, OTHER_CHANNEL}
    twitch.unsubscribe_event_sub.side_effect = [RuntimeError("boom"), None]

    removed = await reward_eventsub.cleanup_idle(cache, twitch, ssem)

    assert removed == 2
    assert unsubscribed_ids(twitch) == [f"sub-{CHANNEL}", f"sub-{OTHER_CHANNEL}"]
    assert cache.sets[reward_eventsub._USERS_SET] == set()


async def test_window_reopened_during_cleanup_ends_with_subscription() -> None:
    """Уборка уже проверила «канал мёртв» и снимает подписку, а оверлей в это время
    открывается: открытие ждёт замка канала и создаёт подписку заново — а не остаётся
    живым без подписки до следующей периодической проверки."""
    cache, _, ssem = make_world()
    twitch = TwitchModel()
    await reward_eventsub.attach(cache, twitch, CHANNEL)
    cache.strings.pop(ALIVE_KEY)  # оверлей закрыт, живость истекла
    twitch.slow_delete = True

    cleanup = asyncio.create_task(reward_eventsub.cleanup_idle(cache, twitch, ssem))
    await twitch.delete_started.wait()
    reopened = asyncio.create_task(reward_eventsub.attach(cache, twitch, CHANNEL))
    await asyncio.sleep(0)
    assert not reopened.done(), "открытие окна не должно обгонять снятие подписки"

    twitch.delete_may_finish.set()
    await asyncio.gather(cleanup, reopened)

    assert twitch.subs == {"sub-new-2"}
    assert cache.strings[SUB_KEY] == "sub-new-2"
    assert cache.strings[ALIVE_KEY] == "1"
    assert CHANNEL in cache.sets[reward_eventsub._USERS_SET]


async def test_window_opened_during_reconcile_ends_with_subscription() -> None:
    """То же для часовой сверки: сняв осиротевшую подписку, она не должна оставить
    только что открывшееся окно без подписки."""
    cache, _, ssem = make_world()
    cache.sets[reward_eventsub._USERS_SET] = {CHANNEL}
    twitch = TwitchModel({"sub-orphan"})
    twitch.slow_delete = True

    reconcile = asyncio.create_task(reward_eventsub.reconcile(cache, twitch, ssem))
    await twitch.delete_started.wait()
    opened = asyncio.create_task(reward_eventsub.attach(cache, twitch, CHANNEL))
    await asyncio.sleep(0)
    assert not opened.done()

    twitch.delete_may_finish.set()
    await asyncio.gather(reconcile, opened)

    assert twitch.subs == {"sub-new-1"}
    assert cache.strings[SUB_KEY] == "sub-new-1"
    assert CHANNEL in cache.sets[reward_eventsub._USERS_SET]


# ── reconcile / reset_markers / on_revoked ───────────────────────────────────


async def test_reconcile_removes_orphans_according_to_twitch() -> None:
    """Осиротевшие подписки (Redis о них не знал) снимаются; живой канал не трогается."""
    cache, twitch, ssem = make_world(
        existing=[sub("sub-dead", CHANNEL), sub("sub-alive", OTHER_CHANNEL), sub("sub-else", "555")]
    )
    cache.strings[f"eventsub:reward:alive:{OTHER_CHANNEL}"] = "1"
    cache.sets[reward_eventsub._USERS_SET] = {CHANNEL}

    removed = await reward_eventsub.reconcile(cache, twitch, ssem)

    twitch.find_channel_reward_subscriptions.assert_awaited_once_with()
    assert removed == 2
    assert sorted(unsubscribed_ids(twitch)) == ["sub-dead", "sub-else"]
    assert cache.sets[reward_eventsub._USERS_SET] == set()
    assert f"eventsub:reward:alive:{OTHER_CHANNEL}" in cache.strings


async def test_reconcile_keeps_channel_with_sse_connection_but_lost_key() -> None:
    cache, twitch, ssem = make_world(existing=[sub("sub-live", CHANNEL)])
    ssem.has_clients.return_value = True

    removed = await reward_eventsub.reconcile(cache, twitch, ssem)

    assert removed == 0
    twitch.unsubscribe_event_sub.assert_not_awaited()


async def test_reset_markers_forgets_subscriptions_but_keeps_channels() -> None:
    """Старт сервиса: отметки «подписка есть» сбрасываются, живость и список каналов остаются."""
    cache, twitch, ssem = make_world()
    await reward_eventsub.attach(cache, twitch, CHANNEL)

    await reward_eventsub.reset_markers(cache)

    assert SUB_KEY not in cache.strings
    assert cache.strings[ALIVE_KEY] == "1"
    assert CHANNEL in cache.sets[reward_eventsub._USERS_SET]


async def test_revocation_recreates_subscription_while_overlay_is_alive() -> None:
    cache, twitch, ssem = make_world()
    await reward_eventsub.attach(cache, twitch, CHANNEL)
    cache.strings[SUB_KEY] = "sub-revoked"
    twitch.subscribe_channel_rewards.reset_mock()

    await reward_eventsub.on_revoked(cache, twitch, ssem, CHANNEL)

    assert cache.strings[SUB_KEY] == "sub-new"
    twitch.subscribe_channel_rewards.assert_awaited_once_with(CHANNEL)


async def test_revocation_without_live_overlay_creates_nothing() -> None:
    cache, twitch, ssem = make_world()
    cache.strings[SUB_KEY] = "sub-revoked"

    await reward_eventsub.on_revoked(cache, twitch, ssem, CHANNEL)

    twitch.subscribe_channel_rewards.assert_not_awaited()
    twitch.find_channel_reward_subscriptions.assert_not_awaited()
    assert SUB_KEY not in cache.strings


async def test_revocation_during_cleanup_does_not_resurrect_subscription() -> None:
    """Twitch отзывает подписку ровно в момент уборки: revocation ждёт замка и видит,
    что канал уже мёртв, — подписка для закрытого оверлея не пересоздаётся."""
    cache, _, ssem = make_world()
    twitch = TwitchModel()
    await reward_eventsub.attach(cache, twitch, CHANNEL)
    cache.strings.pop(ALIVE_KEY)
    twitch.slow_delete = True

    cleanup = asyncio.create_task(reward_eventsub.cleanup_idle(cache, twitch, ssem))
    await twitch.delete_started.wait()
    revoked = asyncio.create_task(reward_eventsub.on_revoked(cache, twitch, ssem, CHANNEL))
    await asyncio.sleep(0)
    assert not revoked.done()

    twitch.delete_may_finish.set()
    await asyncio.gather(cleanup, revoked)

    assert twitch.subs == set()
    assert twitch.created == ["sub-new-1"]


async def test_revocation_failure_is_swallowed() -> None:
    cache, twitch, ssem = make_world()
    cache.strings[ALIVE_KEY] = "1"
    twitch.find_channel_reward_subscriptions.side_effect = RuntimeError("boom")

    await reward_eventsub.on_revoked(cache, twitch, ssem, CHANNEL)  # не бросает


# ── Остановка сервиса ────────────────────────────────────────────────────────


async def test_shutdown_removes_subscriptions_of_known_channels() -> None:
    """Остановка сервиса: подписки всех каналов из списка снимаются, список очищается."""
    cache, twitch, ssem = make_world()
    await reward_eventsub.attach(cache, twitch, CHANNEL)
    cache.sets[reward_eventsub._USERS_SET].add(OTHER_CHANNEL)
    cache.strings[f"eventsub:reward:sub:{OTHER_CHANNEL}"] = "sub-other"

    removed = await reward_eventsub.shutdown_cleanup(cache, twitch)

    assert removed == 2
    assert sorted(unsubscribed_ids(twitch)) == ["sub-new", "sub-other"]
    assert cache.sets.get(reward_eventsub._USERS_SET, set()) == set()


async def test_shutdown_with_lost_marker_finds_subscription_on_twitch() -> None:
    cache, twitch, ssem = make_world(existing=[sub("sub-1"), sub("sub-2")])
    cache.sets[reward_eventsub._USERS_SET] = {CHANNEL}

    removed = await reward_eventsub.shutdown_cleanup(cache, twitch)

    assert removed == 1
    twitch.find_channel_reward_subscriptions.assert_awaited_once_with(CHANNEL)
    assert sorted(unsubscribed_ids(twitch)) == ["sub-1", "sub-2"]


async def test_shutdown_failure_in_one_channel_does_not_stop_others() -> None:
    """Twitch не отвечает по одному каналу: о нём помнят (снимут уборка и сверка),
    остальные каналы обрабатываются, остановка сервиса не срывается."""
    cache, twitch, ssem = make_world()
    cache.sets[reward_eventsub._USERS_SET] = {CHANNEL, OTHER_CHANNEL}
    cache.strings[f"eventsub:reward:sub:{OTHER_CHANNEL}"] = "sub-other"
    twitch.find_channel_reward_subscriptions.side_effect = httpx.ConnectError("twitch down")

    removed = await reward_eventsub.shutdown_cleanup(cache, twitch)

    assert removed == 1
    assert unsubscribed_ids(twitch) == ["sub-other"]
    assert cache.sets[reward_eventsub._USERS_SET] == {CHANNEL}


async def test_shutdown_ignores_live_overlay() -> None:
    """Остановка снимает подписку и у открытого оверлея: его SSE-соединение рвётся вместе
    с сервисом, а после старта оверлей переподключится и получит подписку заново."""
    cache, twitch, ssem = make_world(sse_clients=True)
    await reward_eventsub.attach(cache, twitch, CHANNEL)

    removed = await reward_eventsub.shutdown_cleanup(cache, twitch)

    assert removed == 1
    assert unsubscribed_ids(twitch) == ["sub-new"]


# ── Границы времени ──────────────────────────────────────────────────────────


def test_removal_lag_is_bounded_well_below_six_hours() -> None:
    """После закрытия оверлея подписка висит на Twitch не дольше ALIVE_TTL_S + один проход
    уборки (раз в минуту) — с большим запасом до согласованной границы в 6 часов."""
    cleanup_every_s = 60

    assert reward_eventsub.ALIVE_TTL_S <= 10 * 60
    assert reward_eventsub.ALIVE_TTL_S + cleanup_every_s < 6 * 60 * 60


def test_alive_ttl_covers_service_restart_reconnect_window() -> None:
    """Запас живости переживает рестарт сервиса: EventSource переподключается за секунды."""
    assert reward_eventsub.ALIVE_TTL_S >= 60


def test_channels_list_outlives_liveness_key() -> None:
    """Иначе уборка не найдёт канал, у которого истекла живость."""
    assert reward_eventsub.USERS_SET_TTL_S > reward_eventsub.ALIVE_TTL_S


def test_periodic_recheck_happens_within_marker_ttl() -> None:
    """Перепроверка по тикам чаще, чем живёт отметка: молча отозванная подписка
    обнаруживается не дольше чем за полчаса открытого оверлея."""
    recheck_s = reward_eventsub.ENSURE_EVERY_TICKS * 15  # SSE_HEARTBEAT_S

    assert recheck_s <= reward_eventsub.SUB_MARKER_TTL_S
    assert reward_eventsub.SUB_MARKER_TTL_S <= 60 * 60


def test_failure_pause_is_longer_than_heartbeat_but_shorter_than_liveness() -> None:
    """Пауза после сбоя экономит запросы к Twitch, но не мешает живому оверлею
    оставаться живым и получить подписку."""
    assert reward_eventsub.ENSURE_RETRY_DELAY_S > 15  # SSE_HEARTBEAT_S
    assert reward_eventsub.ENSURE_RETRY_DELAY_S < reward_eventsub.ALIVE_TTL_S


def test_shutdown_budget_keeps_stop_short() -> None:
    assert reward_eventsub.SHUTDOWN_BUDGET_S <= 10
