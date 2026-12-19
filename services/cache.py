import hashlib
import logging
import pickle
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import redis.asyncio as aioredis
from opentelemetry import trace

from utils.observability import error_throttled

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

T = TypeVar("T")


class Cache:
    def __init__(
        self,
        redis: aioredis.Redis,
        binary_redis: aioredis.Redis,
        default_ttl: int = 4 * 60 * 60,
    ):
        self._r = redis
        self._rb = binary_redis
        self._default_ttl = default_ttl

    @staticmethod
    def _generate_key(func: Callable[..., Any], args: tuple, kwargs: dict) -> str:
        """Генерация уникального ключа на основе имени функции и её аргументов."""
        func_name = func.__name__
        # Сериализуем аргументы в байты для создания хеша
        data_to_hash = pickle.dumps((args, kwargs))
        args_hash = hashlib.md5(data_to_hash).hexdigest()  # noqa: S324
        return f"cache:as_cached:{func_name}:{args_hash}"

    async def as_cached(self, func: Callable[..., Awaitable[T]], *args, cache_ttl: int = 120, **kwargs) -> T:
        """
        Получает значение из кеша или выполняет функцию и сохраняет результат.
        """
        # Генерируем ключ
        cache_key = self._generate_key(func, args, kwargs)

        # Проверяем наличие в Redis
        cached_data = await self._rb.get(cache_key)

        if cached_data:
            # Если данные есть, десериализуем и возвращаем
            logger.debug(f"Data for {func.__name__} loaded from cache")
            return pickle.loads(cached_data)  # type: ignore[arg-type]  # noqa: S301

        # Если данных нет, выполняем исходную функцию
        result = await func(*args, **kwargs)

        # Сохраняем результат в Redis с переданным TTL (дефолт 120с)
        await self._rb.setex(cache_key, cache_ttl, pickle.dumps(result))
        return result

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

    async def set_str_nx(self, name: str, value: str, ttl: int = 3600, no_error: bool = True) -> bool:
        """Атомарно записать строку, только если ключа ещё нет (SET NX EX).

        True — ключ записан (слот дедупа занят нами), False — ключ уже существует
        (кто-то уже занял). При недоступном Redis возвращает True — дедуп
        пропускается (лучше редкий дубль, чем потерянное уведомление).
        """
        try:
            return bool(await self._r.set(f"cache:{name}", value, ex=ttl, nx=True))
        except Exception:
            error_throttled(logger, "redis:cache_write_nx", "Error writing str (nx) to redis")
            if not no_error:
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

    async def check_rate_limit(self, key: str, limit: int, window_s: int, *, no_error: bool = True) -> bool:
        """True — лимит не превышен. При недоступности Redis по умолчанию пропускаем
        запрос (fail-open); ``no_error=False`` — исключение наружу, для лимитов,
        пропускать которые нельзя (сообщения бота по кнопке без сессии)."""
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
            if not no_error:
                raise
            return True


# RESULT of optimization with cache
# Type	Name                # Requests	# Fails	Median (ms)	95%ile (ms)	99%ile (ms)	Average (ms)	Min (ms)	Max (ms)	Average size (bytes)	Current RPS	Current Failures/s
# GET	/profile/quantum075	239	        0	    460	        830	        1100	    502.39	        368	        1828	    27648.66	            0.4	        0
# GET	/streamers	        247	        0	    1200	    1600	    1800	    1235.98	        952	        1861	    179760	                0.7	        0
# GET	/profile/quantum075	1516	    0	    420	        870	        1100	    473.73	        157	        6728	    27647.37	            15.1	    0
# GET	/streamers	        1529	    0	    190	        500	        790	        228.87	        51	        1376	    179661	                14.9	    0
