"""Отметка активности пользователя (``users.interacted_at``).

Запускается зависимостями авторизации на каждый запрос, поэтому дорогого на этом
пути быть не должно. Два троттлинга, оба «не чаще раза в период на пользователя»:

- в памяти процесса — решает, открывать ли сессию БД вообще; для почти всех
  запросов ответ «нет». Приложение однопроцессное, словарь общий для всех запросов;
- в самом UPDATE — истина в последней инстанции: после рестарта и при параллельных
  запросах запись одна, обе стороны сравнения в часах БД.

Читатели колонки (сортировка стримеров, ``dateModified`` профиля) работают
с точностью до дня.
"""

import logging
import time
from collections.abc import Callable
from datetime import timedelta

import sqlalchemy as sa
from opentelemetry import trace
from sqlalchemy.dialects.postgresql import INTERVAL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import User

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

# Обновлять interacted_at не чаще раза в этот промежуток на пользователя.
INTERACTION_UPDATE_INTERVAL_SECONDS = 15
# Отметка best-effort: не ждём блокировку строки.
INTERACTION_UPDATE_LOCK_TIMEOUT_MS = 50

_THROTTLE_INTERVAL = sa.bindparam(
    "throttle_interval", timedelta(seconds=INTERACTION_UPDATE_INTERVAL_SECONDS), type_=INTERVAL
)


class UserActivityService:
    def __init__(
        self,
        db_session_factory: Callable[[], AsyncSession],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._db_session_factory = db_session_factory
        # Точка подмены в тестах: окно троттлинга «перематывают» часами, а не sleep.
        self._clock = clock
        # twitch_id → момент (по clock) последней заявки на отметку. Растёт не быстрее
        # числа авторизованных пользователей между перезапусками — чистка не нужна.
        self._last_touch: dict[str, float] = {}

    async def touch(self, twitch_id: str) -> None:
        """Отметить пользователя активным — не чаще раза в период троттлинга.

        Пока период не истёк, сессия БД не открывается вовсе. Ошибки БД глушатся
        и период не освобождают: при недоступной БД повтор — раз в период на
        пользователя, а не на каждый запрос.
        """
        if not self._claim(twitch_id):
            return
        await self._write(twitch_id)

    def _claim(self, twitch_id: str) -> bool:
        """Заявка на отметку: True — период троттлинга истёк, можно идти в БД.

        Между проверкой и записью нет await: параллельные вызовы в одном цикле
        событий видят уже занятый период и обходятся без сессии.
        """
        now = self._clock()
        last = self._last_touch.get(twitch_id)
        if last is not None and now - last < INTERACTION_UPDATE_INTERVAL_SECONDS:
            return False
        self._last_touch[twitch_id] = now
        return True

    @tracer.start_as_current_span("Updating user's interacted_at")
    async def _write(self, twitch_id: str) -> None:
        """UPDATE с условием троттлинга.

        Обе стороны сравнения — в часах БД: колонка пишется ``func.now()``, то есть
        локальным временем зоны сессии БД (на проде MSK), и порог, посчитанный
        приложением в UTC, отставал бы от неё на три часа.
        """
        async with self._db_session_factory() as db:
            try:
                await db.execute(
                    sa.text("SELECT set_config('lock_timeout', :timeout, true)"),
                    {"timeout": f"{INTERACTION_UPDATE_LOCK_TIMEOUT_MS}ms"},
                )
                await db.execute(
                    sa.update(User)
                    .where(User.twitch_id == twitch_id, User.interacted_at < sa.func.now() - _THROTTLE_INTERVAL)
                    .values(interacted_at=sa.func.now())
                )
                await db.commit()
            except DBAPIError:
                await db.rollback()
                logger.debug("interacted_at update failed (twitch_id=%s)", twitch_id, exc_info=True)
