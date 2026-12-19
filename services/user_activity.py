"""Отметка активности пользователя (``users.interacted_at``).

Запускается зависимостями авторизации на каждый запрос — поэтому сама запись
подчинена троттлингу: читатели колонки (сортировка стримеров, ``dateModified``
профиля) работают с точностью до дня.
"""

import logging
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
    def __init__(self, db_session_factory: Callable[[], AsyncSession]) -> None:
        self._db_session_factory = db_session_factory

    @tracer.start_as_current_span("Updating user's interacted_at")
    async def touch(self, twitch_id: str) -> None:
        """Обновить ``interacted_at``, если с прошлой отметки прошло больше троттлинга.

        Условие — в самом UPDATE: параллельные запросы за период троттлинга дают
        одну запись. Обе стороны сравнения — в часах БД: колонка пишется
        ``func.now()``, то есть локальным временем зоны сессии БД (на проде MSK),
        и порог, посчитанный приложением в UTC, отставал бы от неё на три часа.
        Ошибки БД глушатся: отметка активности не должна влиять на ответ пользователю.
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
