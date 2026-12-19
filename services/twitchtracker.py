"""Ранг канала на twitchtracker.com для страницы профиля.

Сторонний сервис не должен влиять на отдачу страницы: профиль никогда не ждёт его
ответа. Ранг читается из кэша, а при промахе подтягивается фоновой задачей —
значение появится при следующем просмотре. Раньше запрос шёл прямо из обработчика
без таймаута, и медленный twitchtracker держал страницу минутами.
"""

import asyncio
import logging
from functools import partial

import httpx

from services.cache import Cache
from utils.observability import spawn_logged_task

logger = logging.getLogger(__name__)

_SUMMARY_URL = "https://twitchtracker.com/api/channels/summary/{login}"


class TwitchTrackerRankService:
    # Успех живёт час, неудача — пять минут: пока twitchtracker лежит, не долбим
    # его на каждом просмотре, но и не держим «ранга нет» целый час после сбоя.
    SUCCESS_TTL_S = 60 * 60
    FAILURE_TTL_S = 5 * 60
    TIMEOUT_S = 3.0
    _UNAVAILABLE = "unavailable"

    def __init__(self, cache: Cache, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._cache = cache
        # Транспорт — точка подмены в тестах (httpx.MockTransport); в проде None.
        self._transport = transport
        self._inflight: set[str] = set()

    async def get_rank(self, login: str) -> int | None:
        """Ранг из кэша либо None; при промахе запускает фоновое обновление (по одному на канал)."""
        login = login.lower()
        key = f"profile:tt_rank:{login}"
        cached = await self._cache.get_str(key)
        if cached == self._UNAVAILABLE:
            # Пять минут после сбоя ранг считается неизвестным — ожидаемое состояние, не переспрашиваем.
            return None
        if cached is not None:
            rank = self._parse(cached)
            if rank is not None:
                return rank
            # Испорченное значение — считаем промахом и перезапрашиваем.
        if login not in self._inflight:
            self._inflight.add(login)
            task = spawn_logged_task(self._refresh(login, key), name=f"twitchtracker_rank:{login}")
            # Слот «в полёте» освобождает done-callback, а не finally внутри задачи:
            # задачу могли отменить до первого запуска, и тогда её тело не выполнится вовсе.
            task.add_done_callback(partial(self._release, login))
        return None

    def _release(self, login: str, _task: asyncio.Future) -> None:
        self._inflight.discard(login)

    def _parse(self, cached: str) -> int | None:
        try:
            return int(cached)
        except ValueError:
            logger.warning("TwitchTracker rank cache corrupted, value=%r", cached)
            return None

    async def _refresh(self, login: str, key: str) -> None:
        try:
            rank = await self._fetch_rank(login)
        except Exception:
            # Сторонний сервис недоступен или поменял ответ — профиль отдаётся без ранга.
            logger.debug("TwitchTracker summary fetch failed", exc_info=True)
            await self._cache.set_str(key, self._UNAVAILABLE, ttl=self.FAILURE_TTL_S)
        else:
            await self._cache.set_str(key, str(rank), ttl=self.SUCCESS_TTL_S)

    async def _fetch_rank(self, login: str) -> int:
        async with httpx.AsyncClient(timeout=self.TIMEOUT_S, transport=self._transport) as client:
            response = await client.get(_SUMMARY_URL.format(login=login))
            response.raise_for_status()
            rank = response.json().get("rank")
        # bool — подкласс int: JSON true не должен превратиться в «ранг True».
        if isinstance(rank, bool) or not isinstance(rank, int):
            raise ValueError(f"unexpected rank: {rank!r}")
        return rank
