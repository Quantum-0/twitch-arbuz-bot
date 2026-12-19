"""Ранг twitchtracker для профиля (services/twitchtracker.py): страница не ждёт сторонний сервис."""

# ruff: noqa: S101, ARG001, ARG002

import asyncio
import logging
from typing import Any

import httpx
import pytest

import services.twitchtracker as tt_module
from services.twitchtracker import TwitchTrackerRankService

LOGIN = "Streamer"
KEY = "profile:tt_rank:streamer"


class MemoryCache:
    """Строковый кэш с TTL — как Cache.get_str / set_str, только в памяти."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = dict(values or {})
        self.ttls: dict[str, int] = {}

    async def get_str(self, name: str, no_error: bool = True) -> str | None:
        return self.values.get(name)

    async def set_str(self, name: str, value: str, ttl: int = 3600, no_error: bool = True) -> None:
        self.values[name] = value
        self.ttls[name] = ttl


def summary_transport(
    *, status_code: int = 200, payload: Any = None, delay_s: float = 0.0, requests: list[httpx.Request] | None = None
) -> httpx.MockTransport:
    """Транспорт, отвечающий на запрос сводки канала (delay_s — «зависший» сервис)."""

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "twitchtracker.com"
        assert request.url.path == "/api/channels/summary/streamer"
        if requests is not None:
            requests.append(request)
        if delay_s:
            await asyncio.sleep(delay_s)
        return httpx.Response(status_code, json=payload if payload is not None else {"rank": 4242})

    return httpx.MockTransport(handler)


@pytest.fixture
def spawned(monkeypatch) -> list[asyncio.Task]:
    """Фоновые задачи сервиса — под контролем теста: ждём и отменяем их явно."""
    tasks: list[asyncio.Task] = []

    def spawn(coro, name=None):
        tasks.append(asyncio.create_task(coro, name=name))
        return tasks[-1]

    monkeypatch.setattr(tt_module, "spawn_logged_task", spawn)
    return tasks


async def test_cache_miss_returns_none_then_rank_appears(spawned):
    cache = MemoryCache()
    service = TwitchTrackerRankService(cache, summary_transport())

    assert await service.get_rank(LOGIN) is None  # рендер не ждёт ответа
    assert len(spawned) == 1
    await asyncio.gather(*spawned)

    assert cache.values[KEY] == "4242"
    assert cache.ttls[KEY] == service.SUCCESS_TTL_S
    assert await service.get_rank(LOGIN) == 4242
    assert len(spawned) == 1  # значение из кэша — нового запроса нет
    assert service._inflight == set()


async def test_uppercase_login_shares_cache_key(spawned):
    cache = MemoryCache({KEY: "7"})
    service = TwitchTrackerRankService(cache, summary_transport())

    assert await service.get_rank("StReAmEr") == 7
    assert spawned == []


async def test_unavailable_marker_is_silent(caplog):
    """Маркер «сервис недоступен» — ожидаемое состояние: без предупреждений в лог и без перезапроса."""
    service = TwitchTrackerRankService(MemoryCache({KEY: TwitchTrackerRankService._UNAVAILABLE}), summary_transport())

    with caplog.at_level(logging.WARNING, logger="services.twitchtracker"):
        assert await service.get_rank(LOGIN) is None

    assert caplog.records == []
    assert service._inflight == set()


async def test_corrupted_value_is_logged_once(caplog, spawned):
    cache = MemoryCache({KEY: "abc"})
    service = TwitchTrackerRankService(cache, summary_transport())

    with caplog.at_level(logging.WARNING, logger="services.twitchtracker"):
        assert await service.get_rank(LOGIN) is None
    await asyncio.gather(*spawned)

    assert [record.getMessage() for record in caplog.records] == ["TwitchTracker rank cache corrupted, value='abc'"]


@pytest.mark.parametrize(
    "transport",
    [
        summary_transport(status_code=500),
        summary_transport(payload={"rank": "not-a-number"}),
        summary_transport(payload={}),
        # bool — подкласс int, но «ранг true» рангом не является.
        summary_transport(payload={"rank": True}),
    ],
)
async def test_failure_is_cached_for_five_minutes(spawned, transport):
    """Сервис упал или поменял ответ: пять минут считаем «ранга нет» и не переспрашиваем."""
    cache = MemoryCache()
    service = TwitchTrackerRankService(cache, transport)

    assert await service.get_rank(LOGIN) is None
    await asyncio.gather(*spawned)

    assert cache.values[KEY] == service._UNAVAILABLE
    assert cache.ttls[KEY] == service.FAILURE_TTL_S
    assert await service.get_rank(LOGIN) is None
    assert len(spawned) == 1


async def test_concurrent_misses_share_one_request(spawned):
    requests: list[httpx.Request] = []
    service = TwitchTrackerRankService(MemoryCache(), summary_transport(delay_s=0.05, requests=requests))

    assert [await service.get_rank(LOGIN), await service.get_rank(LOGIN)] == [None, None]
    await asyncio.gather(*spawned)

    assert len(requests) == 1


async def test_corrupted_cache_value_is_refetched(spawned):
    cache = MemoryCache({KEY: "abc"})
    service = TwitchTrackerRankService(cache, summary_transport())

    assert await service.get_rank(LOGIN) is None
    await asyncio.gather(*spawned)

    assert cache.values[KEY] == "4242"


async def test_cancelled_refresh_releases_inflight_slot(spawned):
    """Зависший запрос отменили — канал не остаётся «в полёте» навсегда."""
    service = TwitchTrackerRankService(MemoryCache(), summary_transport(delay_s=60))

    assert await service.get_rank(LOGIN) is None
    spawned[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await spawned[0]
    assert service._inflight == set()

    assert await service.get_rank(LOGIN) is None
    assert len(spawned) == 2
    spawned[1].cancel()
    with pytest.raises(asyncio.CancelledError):
        await spawned[1]
