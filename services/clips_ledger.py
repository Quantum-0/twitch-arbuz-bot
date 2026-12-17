"""Журнал доставок клипов и ярких моментов в Telegram (таблица ``clip_deliveries``).

Спека — docs/clips.md. Сервис — тонкая обёртка над БД: поллер записывает строки
до отправки и помечает публикацию, обработчик ``telegram/result`` применяет
результат TG-сервиса. Инварианты:

- ``sent`` ставится только из ``pending`` и только если строка не ждёт паузы:
  результат может прийти раньше, чем поллер успеет записать публикацию, и не
  должен затираться;
- ``apply_result`` идемпотентен: MQTT с QoS 1 доставляет «хотя бы один раз»,
  повторный результат ничего не ломает;
- ``success`` всегда сильнее: поздний успех записывается даже в строку, уже
  закрытую как ``failed`` (брокер мог доставить команду после восстановления).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

from database.models import ClipDelivery
from schemas.enums import ClipDeliveryStatus

logger = logging.getLogger(__name__)

# Префикс request_id MQTT-команды: результат приходит на telegram/result/clip:<id строки>.
REQUEST_ID_PREFIX = "clip:"

_OPEN_STATUSES = (ClipDeliveryStatus.PENDING, ClipDeliveryStatus.SENT)

# Нет результата TG-сервиса так долго — команда публикуется еще раз с тем же
# request_id (dedup на стороне TG-сервиса не даст запостить второй раз).
# Покрывает и потерю результата, пока twitch-bot перезапускался.
SENT_TIMEOUT = timedelta(minutes=30)
# Пауза после ошибки доставки (индекс — число уже сделанных попыток), дальше — 12 ч.
RETRY_BACKOFF = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(hours=1),
    timedelta(hours=3),
    timedelta(hours=6),
)
RETRY_BACKOFF_MAX = timedelta(hours=12)
# Сколько вообще пытаемся доставить — от записи строки (не от создания клипа,
# чтобы бэкфилл старых моментов не сгорал на первой же проверке).
DELIVERY_DEADLINE = timedelta(days=7)
# За один опрос одному пользователю уходит не больше столько постов: защищает
# от пула накопившейся очереди / бэкфилла и от флуд-лимита Telegram.
MAX_DELIVERIES_PER_POLL = 20

EXPIRED_ERROR = "Истёк срок доставки (7 суток)"


def utcnow() -> datetime:
    """Naive UTC — как храним время в БД."""
    return datetime.now(UTC).replace(tzinfo=None)


def retry_delay(attempts: int) -> timedelta:
    """Пауза перед следующей попыткой; ``attempts`` — сколько попыток уже сделано."""
    if attempts <= 0:
        attempts = 1
    if attempts <= len(RETRY_BACKOFF):
        return RETRY_BACKOFF[attempts - 1]
    return RETRY_BACKOFF_MAX


def request_id_for(delivery_id: int) -> str:
    return f"{REQUEST_ID_PREFIX}{delivery_id}"


def delivery_id_from_request_id(request_id: str) -> int | None:
    """``clip:<id>`` → id строки; None для чужих request_id."""
    if not request_id.startswith(REQUEST_ID_PREFIX):
        return None
    tail = request_id[len(REQUEST_ID_PREFIX) :]
    return int(tail) if tail.isdigit() else None


class ClipsLedgerService:
    """Операции журнала доставок. Сессию открывает на каждый вызов."""

    def __init__(self, db_session_factory: Any) -> None:
        self._db_session_factory = db_session_factory

    async def record(self, user_id: int, kind: str, items: Sequence[dict[str, Any]]) -> int:
        """Записать новые строки; конфликты по (user_id, kind, twitch_id) игнорируются.

        ``items`` — словари с ключами ``twitch_id``, ``title``, ``creator_name``,
        ``url``, ``thumbnail_url``, ``twitch_created_at`` (datetime), ``meta`` (dict).
        Возвращает число созданных строк.
        """
        if not items:
            return 0
        values = [
            {
                "user_id": user_id,
                "kind": kind,
                "twitch_id": str(item["twitch_id"]),
                "title": item.get("title") or "",
                "creator_name": item.get("creator_name"),
                "url": item["url"],
                "thumbnail_url": item.get("thumbnail_url"),
                "twitch_created_at": item["twitch_created_at"],
                "meta": item.get("meta") or None,
            }
            for item in items
        ]
        stmt = (
            pg_insert(ClipDelivery)
            .values(values)
            .on_conflict_do_nothing(index_elements=["user_id", "kind", "twitch_id"])
            .returning(ClipDelivery.id)
        )
        async with self._db_session_factory() as db:
            created = len((await db.execute(stmt)).scalars().all())
            await db.commit()
        return created

    async def due(self, user_id: int, now: datetime) -> list[ClipDelivery]:
        """Строки к публикации в этом опросе, по порядку создания клипа:
        ``pending`` без паузы и ``sent`` без результата дольше ``SENT_TIMEOUT``."""
        stmt = (
            sa.select(ClipDelivery)
            .where(
                ClipDelivery.user_id == user_id,
                sa.or_(
                    sa.and_(
                        ClipDelivery.status == ClipDeliveryStatus.PENDING,
                        sa.or_(ClipDelivery.next_attempt_at.is_(None), ClipDelivery.next_attempt_at <= now),
                    ),
                    sa.and_(
                        ClipDelivery.status == ClipDeliveryStatus.SENT,
                        ClipDelivery.last_attempt_at <= now - SENT_TIMEOUT,
                    ),
                ),
            )
            .order_by(ClipDelivery.twitch_created_at, ClipDelivery.id)
            .limit(MAX_DELIVERIES_PER_POLL)
        )
        async with self._db_session_factory() as db:
            return list((await db.execute(stmt)).scalars().all())

    async def mark_published(self, delivery_id: int, now: datetime) -> None:
        """Брокер принял команду (PUBACK): ``pending`` → ``sent``, счётчик попыток.

        Не трогает строки, уже закрытые результатом (успех мог прийти раньше), и
        не выводит из паузы строку, которой результат уже назначил повтор.
        """
        may_advance = sa.or_(ClipDelivery.next_attempt_at.is_(None), ClipDelivery.next_attempt_at <= now)
        advanced = sa.and_(ClipDelivery.status == ClipDeliveryStatus.PENDING, may_advance)
        stmt = sa.update(ClipDelivery).where(
            ClipDelivery.id == delivery_id,
            ClipDelivery.status.in_(_OPEN_STATUSES),
        )
        stmt = stmt.values(
            status=sa.case((advanced, ClipDeliveryStatus.SENT), else_=ClipDelivery.status),
            next_attempt_at=sa.case((advanced, None), else_=ClipDelivery.next_attempt_at),
            attempts=ClipDelivery.attempts + 1,
            last_attempt_at=now,
        )
        async with self._db_session_factory() as db:
            await db.execute(stmt.execution_options(synchronize_session=False))
            await db.commit()

    async def apply_result(
        self,
        request_id: str,
        *,
        success: bool,
        message_id: str | None,
        message_link: str | None,
        error: str | None,
        now: datetime | None = None,
    ) -> bool:
        """Применить результат TG-сервиса. False — чужой request_id или строка не найдена."""
        delivery_id = delivery_id_from_request_id(request_id)
        if delivery_id is None:
            return False
        now = now or utcnow()
        async with self._db_session_factory() as db:
            row = (
                await db.execute(sa.select(ClipDelivery).where(ClipDelivery.id == delivery_id).with_for_update())
            ).scalar_one_or_none()
            if row is None:
                logger.warning("telegram/result: строка журнала доставок не найдена: request_id=%s", request_id)
                return False
            if row.status != ClipDeliveryStatus.SUCCESS:
                if success:
                    row.status = ClipDeliveryStatus.SUCCESS
                    row.message_id = message_id
                    row.message_link = message_link
                    row.uploaded_at = now
                    row.error = None
                    row.next_attempt_at = None
                else:
                    row.error = error or "TG-сервис не сообщил причину"
                    if now - row.created_at >= DELIVERY_DEADLINE:
                        row.status = ClipDeliveryStatus.FAILED
                    else:
                        row.status = ClipDeliveryStatus.PENDING
                        row.next_attempt_at = now + retry_delay(row.attempts)
                await db.commit()
        return True

    async def expire_overdue(self, now: datetime) -> int:
        """Закрыть как ``failed`` строки, которые не доставлены за ``DELIVERY_DEADLINE``.

        Без фильтра по пользователю: срок должен закрываться и у тех, кого поллер
        не опрашивает (выключил клипы, остался без токена) — иначе строка навсегда
        висит в истории как «В очереди».
        """
        stmt = sa.update(ClipDelivery).where(
            ClipDelivery.status.in_(_OPEN_STATUSES),
            ClipDelivery.created_at <= now - DELIVERY_DEADLINE,
        )
        stmt = stmt.values(status=ClipDeliveryStatus.FAILED, error=EXPIRED_ERROR, next_attempt_at=None)
        async with self._db_session_factory() as db:
            result = await db.execute(stmt.execution_options(synchronize_session=False))
            await db.commit()
        return result.rowcount or 0
