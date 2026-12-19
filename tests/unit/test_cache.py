# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Юнит-тесты Redis-кеша (services/cache.py): set/get-примитивы, NX-дедуп и rate-limit
с самолечением TTL. Поведение при недоступном Redis — по docstring класса Cache."""

import pytest
from redis.exceptions import RedisError

from services.cache import Cache
from tests.unit.fixtures.fake_redis import BrokenRedis, FakeRedis


def broken_cache() -> Cache:
    """Кэш поверх недоступного Redis."""
    return Cache(BrokenRedis(RedisError("down")))


@pytest.fixture
def redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def cache(redis) -> Cache:
    return Cache(redis)


class TestSets:
    async def test_set_and_get_set(self, cache, redis):
        await cache.set_set("followers", {"a", "b"})
        assert redis.sets["cache:followers"] == {"a", "b"}
        assert redis.ttls["cache:followers"] == 3600
        assert await cache.get_set("followers") == {"a", "b"}

    async def test_set_set_overwrites(self, cache, redis):
        await cache.set_set("x", {"a"})
        await cache.set_set("x", {"b"})
        assert redis.sets["cache:x"] == {"b"}

    async def test_set_empty_clears(self, cache, redis):
        await cache.set_set("x", {"a"})
        await cache.set_set("x", set())
        assert "cache:x" not in redis.sets
        assert await cache.get_set("x") == set()

    async def test_set_set_error_swallowed(self):
        await broken_cache().set_set("x", {"a"})  # no_error=True

    async def test_set_set_error_raises(self):
        with pytest.raises(RedisError):
            await broken_cache().set_set("x", {"a"}, no_error=False)

    async def test_get_set_error_returns_empty(self):
        assert await broken_cache().get_set("x") == set()
        with pytest.raises(RedisError):
            await broken_cache().get_set("x", no_error=False)


class TestStrings:
    async def test_set_get_str(self, cache, redis):
        await cache.set_str("k", "v")
        assert redis.values["cache:k"] == "v"
        assert redis.ttls["cache:k"] == 3600
        assert await cache.get_str("k") == "v"

    async def test_get_str_missing(self, cache):
        assert await cache.get_str("nope") is None

    async def test_str_errors(self):
        broken = broken_cache()
        assert await broken.get_str("k") is None
        await broken.set_str("k", "v")
        await broken.delete("k")
        with pytest.raises(RedisError):
            await broken.get_str("k", no_error=False)

    async def test_delete(self, cache, redis):
        await cache.set_str("k", "v")
        await cache.delete("k")
        assert await cache.get_str("k") is None


class TestSetNx:
    async def test_first_write_wins(self, cache, redis):
        assert await cache.set_str_nx("dedup", "a") is True
        assert await cache.set_str_nx("dedup", "b") is False  # ключ уже занят
        assert redis.values["cache:dedup"] == "a"

    async def test_redis_error_raises(self):
        """Строгий режим по умолчанию: недоступный Redis не отключает дедуп молча."""
        with pytest.raises(RedisError):
            await broken_cache().set_str_nx("dedup", "a")

    async def test_fail_open_returns_true_on_redis_error(self):
        """fail_open — только для уведомлений: слот считается нашим, дубль допустим."""
        assert await broken_cache().set_str_nx("dedup", "a", fail_open=True) is True


class TestRateLimit:
    async def test_under_limit_allowed(self, cache, redis):
        for _ in range(3):
            assert await cache.check_rate_limit("rl", limit=3, window_s=60) is True
        assert redis.values["rate_limit:rl"] == "3"
        assert redis.ttls["rate_limit:rl"] == 60

    async def test_over_limit_denied(self, cache):
        for _ in range(3):
            assert await cache.check_rate_limit("rl", limit=3, window_s=60) is True
        assert await cache.check_rate_limit("rl", limit=3, window_s=60) is False

    async def test_ttl_self_healing(self, cache, redis):
        # Ключ остался без TTL (крэш между INCR и EXPIRE) — TTL восстанавливается
        redis.values["rate_limit:rl"] = "5"
        redis.ttls.pop("rate_limit:rl", None)  # имитируем отсутствие TTL → -1
        await cache.check_rate_limit("rl", limit=10, window_s=30)
        assert redis.ttls["rate_limit:rl"] == 30

    async def test_redis_error_raises(self):
        """Недоступный Redis — исключение, а не «лимит не превышен»: иначе лимит
        переставал действовать именно при сбоях."""
        with pytest.raises(RedisError):
            await broken_cache().check_rate_limit("rl", limit=1, window_s=60)
