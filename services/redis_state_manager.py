import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

import redis.asyncio as aioredis
from opentelemetry import trace
from redis.asyncio import Redis

from schemas.api import StatsType
from services.live_metrics import live_metrics
from twitch.state_manager import (
    COMMAND_TYPE,
    COMMON_CHANNEL,
    COMMON_COMMAND,
    COMMON_USER,
    PARAM_TYPE,
    USER_TYPE,
    VALUE_TYPE,
    SMParam,
    StateManager,
)
from utils.observability import error_throttled

logger = logging.getLogger(__name__)

# Шаг SCAN: полный обход keyspace за минимум roundtrip'ов
_SCAN_COUNT = 1000
# Порция удаления в админском сбросе стейта (reset_state): без одного гигантского
# DEL и без всего стейта в памяти разом
_RESET_BATCH_SIZE = 500


def _sm_key_parts(key: str) -> tuple[str, str, str, str] | None:
    """(channel, command, user, param) из имени sm:-ключа; None — имя другого формата."""
    parts = key.split(":")
    if len(parts) != 5 or parts[0] != "sm":
        return None
    return parts[1], parts[2], parts[3], parts[4]


def _queue_index_cleanup(pipe: aioredis.client.Pipeline, sm_key: str) -> None:
    """Добавить в pipeline удаление sm:-ключа из всех четырёх индексных множеств."""
    parts = _sm_key_parts(sm_key)
    if parts is None:
        return
    channel, command, user, param = parts
    pipe.srem(f"idx:channel:{channel}", sm_key)
    pipe.srem(f"idx:command:{command}", sm_key)
    pipe.srem(f"idx:user:{user}", sm_key)
    pipe.srem(f"idx:param:{param}", sm_key)


async def _cleanup_expired_sm_key(client: aioredis.Redis, expired_key: str) -> None:
    """Удалить истёкший sm:*-ключ из индексных множеств Redis."""
    if _sm_key_parts(expired_key) is None:
        return

    async with client.pipeline(transaction=True) as pipe:
        logger.info("Got removed key: %s", expired_key)
        _queue_index_cleanup(pipe, expired_key)
        await pipe.execute()


tracer = trace.get_tracer(__name__)


class RedisStateManager(StateManager):
    def __init__(self, redis: Redis, default_ttl: int = 4 * 60 * 60):
        self._r = redis
        self._default_ttl = default_ttl

    @tracer.start_as_current_span("SM: Get State")
    async def get_state(
        self,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
    ) -> VALUE_TYPE:
        result = await self.get_from_redis(channel=channel, user=user, command=command, param=param)
        if len(result.keys()) == 0:
            return None
        if len(result.keys()) > 1:
            raise KeyError
        return list(result.values())[0]

    async def get_from_redis(
        self,
        *,
        channel: str | None = None,
        user: USER_TYPE | None = None,
        command: str | None = None,
        param: PARAM_TYPE | None = None,
    ) -> dict[str, VALUE_TYPE]:
        try:
            if channel and command and user:
                exact_key = f"sm:{channel}:{command}:{user}:{param}"
                value = await self._r.get(exact_key)
                return {self._ensure_str(exact_key): await self._decode_value(value)} if value else {}

            sets_to_intersect = []
            if channel:
                sets_to_intersect.append(f"idx:channel:{channel}")
            if command:
                sets_to_intersect.append(f"idx:command:{command}")
            if user:
                sets_to_intersect.append(f"idx:user:{user}")
            if param:
                sets_to_intersect.append(f"idx:param:{param}")

            if not sets_to_intersect:
                target_keys = [key async for key in self._r.scan_iter(match="sm:*:*:*:*")]
            else:
                target_keys = await self._r.sinter(sets_to_intersect)  # type: ignore[assignment]

            if not target_keys:
                return {}

            values = await self._r.mget(target_keys)
            return {
                self._ensure_str(key): await self._decode_value(val)
                for key, val in zip(target_keys, values, strict=False)
                if val is not None
            }
        except aioredis.RedisError:
            error_throttled(logger, "redis:sm_get_state", "Redis недоступен (get_state)")
            return {}

    @staticmethod
    def _ensure_str(value: str | bytes) -> str:
        if isinstance(value, bytes):
            str_value = value.decode("utf-8")
        elif isinstance(value, str):
            str_value = value
        else:
            raise TypeError("Invalid type")
        return str_value

    @staticmethod
    async def _encode_value(value: VALUE_TYPE) -> str | None:
        if isinstance(value, bool):
            return f"b{int(value)}"
        if isinstance(value, float):
            return f"f{value}"
        if isinstance(value, int):
            return f"i{value}"
        if isinstance(value, str):
            return f"s{value}"
        if isinstance(value, set):
            return f"j{json.dumps(list(value), separators=(',', ':'))}"
        if isinstance(value, bool):
            return f"b{int(value)}"
        if isinstance(value, (list, dict)):
            return f"j{json.dumps(value, separators=(',', ':'))}"
        if value is None:
            return ""
        raise TypeError("Invalid type")

    @classmethod
    async def _decode_value(cls, value: str | bytes) -> VALUE_TYPE:
        str_value = cls._ensure_str(value)
        if str_value == "":
            return None
        if str_value[0] == "s":
            return str_value[1:]
        if str_value[0] == "f":
            return float(str_value[1:])
        if str_value[0] == "i":
            return int(str_value[1:])
        if str_value[0] == "j":
            return json.loads(str_value[1:])
        if str_value[0] == "b":
            return bool(int(str_value[1]))
        raise TypeError

    @tracer.start_as_current_span("SM: Set State")
    async def set_state(
        self,
        value: VALUE_TYPE,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
        ttl: int | None = None,
    ) -> None:
        main_key = f"sm:{channel}:{command}:{user}:{param}"
        redis_value: str | None = await self._encode_value(value)
        try:
            if value is None:
                await self.del_state(channel=channel, user=user, command=command, param=param)
            else:
                assert redis_value is not None  # noqa: S101 -- encode не-None значения всегда возвращает str
                await self._r.set(main_key, redis_value, ex=ttl if ttl is not None else self._default_ttl)
                await self._r.sadd(f"idx:channel:{channel}", main_key)
                await self._r.sadd(f"idx:command:{command}", main_key)
                await self._r.sadd(f"idx:user:{user}", main_key)
                await self._r.sadd(f"idx:param:{param}", main_key)
        except aioredis.RedisError:
            error_throttled(logger, "redis:sm_set_state", "Redis недоступен (set_state)")
            return

    @tracer.start_as_current_span("SM: Set State NX")
    async def set_state_nx(
        self,
        value: VALUE_TYPE,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
        ttl: int,
    ) -> bool:
        main_key = f"sm:{channel}:{command}:{user}:{param}"
        redis_value: str | None = await self._encode_value(value)
        try:
            assert redis_value is not None  # noqa: S101 -- encode не-None значения всегда возвращает str
            # Одна команда SET NX EX: проверка «ключа ещё нет» и запись неотделимы
            if not await self._r.set(main_key, redis_value, ex=ttl, nx=True):
                return False
            for index in (
                f"idx:channel:{channel}",
                f"idx:command:{command}",
                f"idx:user:{user}",
                f"idx:param:{param}",
            ):
                await self._r.sadd(index, main_key)
            return True
        except aioredis.RedisError:
            # Как и в set_state сбой не должен оставлять команду без ответа: ключ считаем своим
            error_throttled(logger, "redis:sm_set_state_nx", "Redis недоступен (set_state_nx)")
            return True

    @tracer.start_as_current_span("SM: Del State")
    async def del_state(
        self,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
    ) -> int:
        try:
            if channel and command and user:
                exact_key = f"sm:{channel}:{command}:{user}:{param}"
                return await self._r.delete(exact_key)

            sets_to_intersect = []
            if channel:
                sets_to_intersect.append(f"idx:channel:{channel}")
            if command:
                sets_to_intersect.append(f"idx:command:{command}")
            if user:
                sets_to_intersect.append(f"idx:user:{user}")
            if param:
                sets_to_intersect.append(f"idx:param:{param}")

            if not sets_to_intersect:
                target_keys = [key async for key in self._r.scan_iter(match="sm:*:*:*:*")]
            else:
                target_keys = await self._r.sinter(sets_to_intersect)  # type: ignore[assignment]

            if not target_keys:
                return 0

            return await self._r.delete(*target_keys)

        except aioredis.RedisError:
            error_throttled(logger, "redis:sm_del_state", "Redis недоступен (del_state)")
            return 0

    async def iter_state_keys(self, *, channel: str | None = None, user: USER_TYPE | None = None) -> AsyncIterator[str]:
        """sm:-ключи области: канала, пользователя (по всем каналам, включая COMMON) или все."""
        match = f"sm:{channel}:*" if channel else "sm:*:*:*:*"
        user_part = None if user is None else str(user)
        async for key in self._r.scan_iter(match=match, count=_SCAN_COUNT):
            if user_part is None:
                yield key
            else:
                parts = _sm_key_parts(key)
                if parts is not None and parts[2] == user_part:
                    yield key

    async def reset_state(self, *, channel: str | None = None, user: USER_TYPE | None = None) -> int:
        """Админский сброс стейта (docs/redis.md): удалить sm:-ключи канала / пользователя /
        все и сразу вычистить их из индексных множеств — не дожидаясь, пока
        keyspace-listener разберёт события удаления.

        В отличие от get/set/del ошибки Redis не глушит: админ должен видеть неудачу.
        """
        removed = 0
        batch: list[str] = []
        async for key in self.iter_state_keys(channel=channel, user=user):
            batch.append(key)
            if len(batch) >= _RESET_BATCH_SIZE:
                await self._forget_keys(batch)
                removed += len(batch)
                batch = []
        await self._forget_keys(batch)
        removed += len(batch)
        if channel is None and user is None:
            # Все sm:-ключи удалены — в idx:* могли остаться только ссылки на
            # уже несуществующие ключи
            index_keys = [key async for key in self._r.scan_iter(match="idx:*", count=_SCAN_COUNT)]
            for start in range(0, len(index_keys), _RESET_BATCH_SIZE):
                await self._r.delete(*index_keys[start : start + _RESET_BATCH_SIZE])
        return removed

    async def _forget_keys(self, keys: list[str]) -> None:
        if not keys:
            return
        async with self._r.pipeline(transaction=False) as pipe:
            pipe.delete(*keys)
            for key in keys:
                _queue_index_cleanup(pipe, key)
            await pipe.execute()

    @tracer.start_as_current_span("SM: Get All State")
    async def get_all_from_channel(
        self, *, channel: str = COMMON_CHANNEL
    ) -> AsyncIterator[tuple[USER_TYPE, COMMAND_TYPE, PARAM_TYPE, VALUE_TYPE]]:
        data = await self.get_from_redis(channel=channel)
        for redis_key, value in data.items():
            if not redis_key.startswith("sm:"):
                continue
            parts = redis_key.split(":")
            if len(parts) != 5:
                continue
            user: USER_TYPE
            sm, channel, command, user, param = parts
            if sm != "sm":
                continue
            if user.isdigit():  # type: ignore
                user = int(user)
            yield user, command, SMParam(param), value

    @asynccontextmanager
    async def lifespan(self):
        listener_task = asyncio.create_task(self.redis_event_listener(self._r))
        logger.info("Фоновый очиститель Redis запущен.")
        yield
        logger.info("Остановка: завершаем фоновый очиститель Redis...")
        listener_task.cancel()  # Сигнализируем воркеру завершить работу
        try:
            await listener_task  # Ожидаем завершения таски
        except asyncio.CancelledError:
            pass

    # --- ФОНОВЫЙ ВОРКЕР ДЛЯ СЛУШАНИЯ СОБЫТИЙ ОЧИСТКИ ---
    @staticmethod
    async def redis_event_listener(client: aioredis.Redis):
        async with client.client() as pubsub_client:
            while True:
                pubsub = None
                try:
                    pubsub = pubsub_client.pubsub()
                    await pubsub.subscribe("__keyevent@0__:expired", "__keyevent@0__:del")
                    logger.info("Успешно подписались на каналы событий ключей")

                    while True:
                        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=30.0)

                        if message is None:
                            continue
                        expired_key = message["data"]
                        if expired_key.startswith("sm:"):
                            await _cleanup_expired_sm_key(client, expired_key)
                except aioredis.RedisError as e:
                    logger.warning("Ошибка соединения: %s. Ожидание 5 секунд...", e)
                    await asyncio.sleep(5)
                    if pubsub:
                        with suppress(aioredis.RedisError):
                            await pubsub.aclose()
                except asyncio.CancelledError:
                    if pubsub:
                        with suppress(aioredis.RedisError):
                            await pubsub.unsubscribe("__keyevent@0__:expired", "__keyevent@0__:del")
                        with suppress(aioredis.RedisError):
                            await pubsub.aclose()
                    break


def _bump_redis_cmd(name: Any) -> None:
    """Инкремент live-метрики redis_ops по имени команды (нормализация к lower-str)."""
    live_metrics().bump(StatsType.REDIS_OPS, str(name).lower())


class CountingPipeline(aioredis.client.Pipeline):
    """Pipeline, считающий каждую буферизуемую команду в live-реестр.

    Pipeline-команды идут мимо ``Redis.execute_command`` (буферизуются в стек
    клиента), поэтому субкласс нужен отдельно — иначе метрика теряла бы все
    батчевые записи (statistics, cache, server_metrics).
    """

    def execute_command(self, *args: Any, **options: Any) -> Any:
        if args:
            _bump_redis_cmd(args[0])
        return super().execute_command(*args, **options)


class CountingRedis(Redis):
    """Redis-клиент, считающий все прямые команды в live-реестр (/flowviz)."""

    async def execute_command(self, *args: Any, **options: Any) -> Any:
        if args:
            _bump_redis_cmd(args[0])
        return await super().execute_command(*args, **options)

    def pipeline(self, transaction: bool = True, shard_hint: str | None = None) -> CountingPipeline:
        return CountingPipeline(
            self.connection_pool,
            self.response_callbacks,
            transaction,
            shard_hint,
        )


def init_redis(redis_url: str) -> Redis:
    """Синхронная фабрика Redis-клиента (from_url ленивый, соединение не ставит).

    Синхронность принципиальна: async Resource в DI-контейнере делает async-вызываемыми
    все зависимые Singleton'ы. Fail-fast ping и keyspace-events настраиваются в lifespan
    (dependencies.py).

    Возвращает ``CountingRedis`` — единственный клиент приложения создаётся только здесь,
    поэтому субкласс прозрачен для всех сервисов и считает 100 % команд Redis
    (метрика ``redis_ops`` для карты потоков /flowviz, см. services/live_metrics.py).
    """
    return CountingRedis.from_url(redis_url, decode_responses=True)


#
# # --- МЕНЕДЖЕР ЖИЗНЕННОГО ЦИКЛА (LIFESPAN) ---
# @asynccontextmanager
# async def lifespan(app: FastAPI):
#     global redis_client
#     # 1. Действия при СТАРТЕ приложения
#     # Создаем пул соединений. Ограничиваем размер пула под наши 100 RPS.
#     redis_client = aioredis.from_url(
#         "redis://localhost:6379",
#         decode_responses=True,
#         max_connections=20  # Для 100 RPS этого пула хватит с запасом
#     )
#
#     # Запускаем фоновую задачу прослушивания событий
#     listener_task = asyncio.create_task(redis_event_listener(redis_client))
#     print("Успешно: Подключение к Redis установлено, фоновый очиститель запущен.")
#
#     yield  # В этой точке приложение работает и принимает HTTP-запросы
#
#     # 2. Действия при ОСТАНОВКЕ приложения
#     print("Остановка приложения: завершаем фоновые задачи...")
#     listener_task.cancel()  # Сигнализируем воркеру завершить работу
#     try:
#         await listener_task  # Ожидаем завершения таски
#     except asyncio.CancelledError:
#         pass
#
#     await redis_client.close()  # Закрываем пул соединений с Redis
#     print("Успешно: Соединения с Redis закрыты.")
#
#
# # Инициализируем FastAPI с привязкой нашего lifespan
# app = FastAPI(lifespan=lifespan)

# async def main():
#     redis_client = aioredis.from_url("redis://localhost:6379", decode_responses=True)
#     # Важно: Включаем режим 'Ev' (gEneric + eXpired), чтобы ловить и DEL, и TTL
#     await redis_client.config_set("notify-keyspace-events", "Egx")
#
#     listener_task = asyncio.create_task(redis_event_listener(redis_client))
#     await asyncio.sleep(0.1)
#     DataRegistry = RedisStateManager(redis=redis_client)
#
#     # 1. Заполняем данные
#     await DataRegistry.set_state("Данные 1", channel="quantum0", user=100, command="bite")
#     await DataRegistry.set_state("Данные 2", channel="quantum075", user=100, command="bite")
#     await DataRegistry.set_state("Данные 3", channel="quantum075", user=120, command="bite")
#     await DataRegistry.set_state("Данные 4", channel="quantum075", user=120, command="lick")
#
#     print("База заполнена. Текущее состояние для user=120:")
#     print(await DataRegistry.get_from_redis(user=120))
#     print("-" * 40)
#
#     # 2. ТЕСТ 1: Точечное удаление
#     print("Удаляем точечно: канал 'quantum075', команда 'bite', юзер '120'...")
#     deleted = await DataRegistry.del_state(channel="quantum075", command="bite", user=120)
#     print(f"Удалено записей: {deleted}")
#
#     # Даем микросекунду воркеру почистить индексы и проверяем
#     await asyncio.sleep(0.05)
#     print(f"Оставшиеся данные для user=120: {await DataRegistry.get_from_redis(user=120)}")
#     print("-" * 40)
#
#     # 3. ТЕСТ 2: Удаление по Wildcard
#     print("Удаляем по маске: канал 'tg', команда любая (None), юзер 'user_1'...")
#     # Должно удалиться 2 записи: (tg:start:user_1) и (tg:help:user_1)
#     deleted_wildcard = await DataRegistry.del_state(channel="quantum075", command=None, user=None)
#     print(f"Удалено записей по маске: {deleted_wildcard}")
#
#     deleted_wildcard = await DataRegistry.del_state(channel="quantum0", command=None, user=None)
#     print(f"Удалено записей по маске: {deleted_wildcard}")
#
#     await asyncio.sleep(0.05)
#
#     print(f"Данные в системе после всех удалений: {await DataRegistry.get_from_redis()}")
#
#     await asyncio.sleep(3)
#     listener_task.cancel()
#     await listener_task
#
#
# if __name__ == "__main__":
#     asyncio.run(main())
