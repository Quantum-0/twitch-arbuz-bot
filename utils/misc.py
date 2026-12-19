import asyncio
import logging
import re
from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any, TypeVar, cast

import sqlalchemy as sa
from opentelemetry.context import Context, attach, detach
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import User
from services.cache import Cache

T = TypeVar("T")

logger = logging.getLogger(__name__)

USERS_COUNT_CACHE_KEY = "landing:users_count"
USERS_COUNT_CACHE_TTL = 3600


def utc_now_naive() -> datetime:
    """Текущее время в UTC без таймзоны — в таком виде хранятся наивные DateTime-колонки
    (``func.now()`` / ``utcnow()``). Локальным ``datetime.now()`` с ними сравнивать нельзя:
    вне UTC-контейнера отличие равно сдвигу часового пояса."""
    return datetime.now(UTC).replace(tzinfo=None)


def plural_ru(count: int, forms: tuple[str, str, str]) -> str:
    """Русская форма слова по числу: plural_ru(2, («раз», «раза», «раз»)) → «раза»."""
    n = abs(count) % 100
    if 11 <= n <= 14:
        return forms[2]
    n %= 10
    if n == 1:
        return forms[0]
    if 2 <= n <= 4:
        return forms[1]
    return forms[2]


def mask_secret(value: str, head: int = 10, tail: int = 4) -> str:
    """Маска секрета для показа в интерфейсе: «RGAPI-1234…6666».

    Короткие значения не раскрываем вовсе.
    """
    if len(value) <= head + tail + 2:
        return "…" if value else ""
    return f"{value[:head]}…{value[-tail:]}"


async def get_users_count(db: AsyncSession, cache: Cache) -> int | None:
    """Число зарегистрированных пользователей для JSON-LD лендинга (Redis-кэш, 1 час)."""
    try:
        cached = await cache.get_str(USERS_COUNT_CACHE_KEY)
        if cached is not None:
            return int(cached)
        count = (await db.execute(sa.select(sa.func.count(User.id)))).scalar_one()
        await cache.set_str(USERS_COUNT_CACHE_KEY, str(count), ttl=USERS_COUNT_CACHE_TTL)
        return count
    except Exception:
        logger.warning("Landing users count unavailable", exc_info=True)
        return None


async def call_with_delay(timer: float, func: Awaitable[T]) -> T:
    await asyncio.sleep(timer)
    return await func


async def run_in_clean_otel_context(coro):
    """Сбрасывает текущий контекст OpenTelemetry и запускает корутину в новом трейсе"""
    token = attach(Context())  # Полный разрыв связи
    try:
        await coro
    finally:
        detach(token)


# Ключ Riot API: попадает в событие Sentry локальными переменными фреймов
# (include_local_variables), телом неудачного запроса к /api/admin/riot/key и breadcrumb'ами.
_RE_RIOT_KEY = re.compile(r"RGAPI-[A-Za-z0-9-]{8,}")


def scrub_secrets(value: T) -> T:
    """Заменить ключи Riot API во всех строках значения (рекурсивно) на ``RGAPI-[redacted]``."""
    if isinstance(value, str):
        return cast("T", _RE_RIOT_KEY.sub("RGAPI-[redacted]", value))
    if isinstance(value, dict):
        return cast("T", {scrub_secrets(key): scrub_secrets(item) for key, item in value.items()})
    if isinstance(value, list):
        return cast("T", [scrub_secrets(item) for item in value])
    if isinstance(value, tuple):
        return cast("T", tuple(scrub_secrets(item) for item in value))
    return value


def scrub_sentry_event(event: Any, hint: Any) -> Any:  # noqa: ARG001
    """``before_send`` для Sentry/GlitchTip: событие уходит без ключей Riot."""
    return scrub_secrets(event)
