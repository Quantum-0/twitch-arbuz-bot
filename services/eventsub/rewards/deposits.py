"""История покупок мемкоинов (``memealerts_deposits``): дедуп-маркер выкупа и его исход."""

import logging
from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import MemealertsDeposit, User
from schemas.enums import MemealertsDepositError, MemealertsDepositStatus
from schemas.twitch import PointRewardRedemptionWebhookSchema

logger = logging.getLogger(__name__)


async def try_insert_deposit(
    db_session_factory: Callable[[], AsyncSession],
    user: User,
    payload: PointRewardRedemptionWebhookSchema,
    points_spent: int | None,
) -> tuple[bool, int | None]:
    """Атомарный дедуп-маркер покупки мемкоинов (status=pending).

    ``INSERT ... ON CONFLICT (redemption_id) DO NOTHING RETURNING id``:
    строка создаётся ровно один раз на redemption даже при параллельной
    повторной доставке вебхука EventSub. Возврат:

    - ``(True, None)`` — redemption уже записан, это дубль (начисление пропускаем);
    - ``(False, id)`` — маркер вставлен, ``id`` для финального UPDATE;
    - ``(False, None)`` — БД недоступна: историю не пишем, начисление не ломаем
      (дедуп на этот выкуп не действует — осознанный трейд-офф в пользу начисления).
    """
    try:
        stmt = (
            pg_insert(MemealertsDeposit)
            .values(
                twitch_id=user.twitch_id,
                redemption_id=payload.event.redemption_id,
                chatter_twitch_id=str(payload.event.user_id),
                chatter_login=payload.event.user_login,
                # Twitch ограничивает ввод награды 200 символами — режим на всякий случай.
                memealerts_username=payload.event.user_input[:200],
                points_spent=points_spent,
                memecoins=user.memealerts.coins_for_reward,
                status=MemealertsDepositStatus.PENDING.value,
            )
            .on_conflict_do_nothing(index_elements=["redemption_id"])
            .returning(MemealertsDeposit.id)
        )
        async with db_session_factory() as db:
            deposit_id = (await db.execute(stmt)).scalar_one_or_none()
            await db.commit()
    except Exception:
        logger.error(
            "memealerts_deposits: не удалось записать маркер покупки redemption=%s",
            payload.event.redemption_id,
            exc_info=True,
        )
        return False, None
    if deposit_id is None:
        return True, None
    return False, deposit_id


async def finish_deposit(
    db_session_factory: Callable[[], AsyncSession],
    deposit_id: int | None,
    status: MemealertsDepositStatus,
    error: MemealertsDepositError | None,
) -> None:
    """Зафиксировать исход покупки в истории. Ошибки записи глушатся (лог)."""
    if deposit_id is None:
        return
    try:
        async with db_session_factory() as db:
            await db.execute(
                sa.update(MemealertsDeposit)
                .where(MemealertsDeposit.id == deposit_id)
                .values(
                    status=status.value,
                    error=error.value if error is not None else None,
                )
            )
            await db.commit()
    except Exception:
        logger.error("memealerts_deposits: не удалось зафиксировать исход id=%s", deposit_id, exc_info=True)
