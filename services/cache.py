import logging

import redis.asyncio as aioredis

from utils.observability import error_throttled

logger = logging.getLogger(__name__)


class Cache:
    """Строки и множества в Redis (префикс ``cache:``) и счётчики лимитов (``rate_limit:``).

    Поведение при недоступном Redis:

    - ``get_str`` / ``get_set`` — пустой результат (как промах); ``no_error=False`` — исключение;
    - ``set_str`` / ``set_set`` / ``delete`` / ``delete_by_pattern`` — ошибка глушится
      (кэш пересоздастся); ``no_error=False`` — исключение;
    - ``set_str_nx`` — исключение; ``fail_open=True`` — ``True`` (слот дедупа считается нашим);
    - ``check_rate_limit`` — всегда исключение: лимит, перестающий действовать при сбое,
      не защищает. Ответ на сбой — у вызывающего (``routers.helpers.enforce_rate_limit``).

    Ошибки логируются через ``error_throttled``: error раз в 30 с, повторы — debug.
    """

    def __init__(self, redis: aioredis.Redis):
        self._r = redis

    async def set_set(self, name: str, values: set[str], ttl: int = 3600, no_error: bool = True) -> None:
        try:
            return await self.__set_set(name, values, ttl)
        except Exception:
            error_throttled(logger, "redis:cache_write_set", "Error writing to redis")
            if not no_error:
                raise

    async def __set_set(self, name: str, values: set[str], ttl: int = 3600) -> None:
        key = f"cache:{name}"
        async with self._r.pipeline(transaction=True) as pipe:
            pipe.delete(key)
            if values:
                pipe.sadd(key, *values)
                pipe.expire(key, ttl)
            await pipe.execute()

    async def get_set(self, name: str, no_error: bool = True) -> set[str]:
        try:
            return await self.__get_set(name)
        except Exception:
            error_throttled(logger, "redis:cache_read_set", "Error reading from redis")
            if not no_error:
                raise
        return set()

    async def __get_set(self, name: str) -> set[str]:
        return await self._r.smembers(f"cache:{name}")  # type: ignore[return-value]

    async def get_str(self, name: str, no_error: bool = True) -> str | None:
        try:
            return await self._r.get(f"cache:{name}")  # type: ignore[return-value]
        except Exception:
            error_throttled(logger, "redis:cache_read_str", "Error reading str from redis")
            if not no_error:
                raise
            return None

    async def set_str(self, name: str, value: str, ttl: int = 3600, no_error: bool = True) -> None:
        try:
            await self._r.set(f"cache:{name}", value, ex=ttl)
        except Exception:
            error_throttled(logger, "redis:cache_write_str", "Error writing str to redis")
            if not no_error:
                raise

    async def set_str_nx(self, name: str, value: str, ttl: int = 3600, *, fail_open: bool = False) -> bool:
        """Атомарно записать строку, только если ключа ещё нет (SET NX EX).

        True — ключ записан (слот дедупа занят нами), False — ключ уже существует
        (кто-то уже занял). При недоступном Redis — исключение: как поступить с
        дедупом, решает вызывающий. ``fail_open=True`` — вместо исключения ``True``:
        слот считается нашим, запрос проходит без дедупа. Допустимо только там, где
        дубль безвреден — лишнее уведомление; но не там, где он означает повторную
        обработку: например, дубль выкупа награды означал бы повторное начисление.
        """
        try:
            return bool(await self._r.set(f"cache:{name}", value, ex=ttl, nx=True))
        except Exception:
            error_throttled(logger, "redis:cache_write_nx", "Error writing str (nx) to redis")
            if not fail_open:
                raise
            return True

    async def delete(self, name: str, no_error: bool = True) -> None:
        try:
            await self._r.delete(f"cache:{name}")
        except Exception:
            error_throttled(logger, "redis:cache_delete", "Error deleting from redis")
            if not no_error:
                raise

    async def delete_by_pattern(self, pattern: str, no_error: bool = True) -> int:
        """Удалить все ключи ``cache:{pattern}`` (glob-маска Redis). Вернуть число удалённых.

        SCAN + DELETE пакетами: KEYS заблокировал бы Redis на всё время выборки.
        """
        try:
            deleted = 0
            async for key in self._r.scan_iter(match=f"cache:{pattern}", count=1000):
                deleted += int(await self._r.delete(key))
            return deleted
        except Exception:
            error_throttled(logger, "redis:cache_delete_pattern", "Error deleting by pattern from redis")
            if not no_error:
                raise
        return 0

    async def check_rate_limit(self, key: str, limit: int, window_s: int) -> bool:
        """True — лимит не превышен, False — превышен.

        Недоступный Redis — исключение наружу, без fail-open: иначе лимит переставал
        действовать именно при сбоях. Ответ на сбой — у вызывающего.
        """
        key = "rate_limit:" + key
        try:
            count = await self._r.incr(key)
            # Ключ мог остаться без TTL (крэш между INCR и EXPIRE при первом
            # инкременте) — без лечения счётчик никогда не сбросится и будет
            # вечный 429. Восстанавливаем TTL при обнаружении.
            if count == 1 or await self._r.ttl(key) == -1:
                await self._r.expire(key, window_s)
            return count <= limit
        except Exception:
            error_throttled(logger, "redis:cache_rate_limit", "Error checking rate limit in redis")
            raise
