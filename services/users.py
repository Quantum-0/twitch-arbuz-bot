"""Единый загрузчик пользователя со связанными настройками.

Везде, где по сессии или вебхуку нужен «пользователь со всем приложенным», связи
берутся из ``USER_RELATIONS``: lazy-load в async падает с ``MissingGreenlet``, поэтому
связи перечисляются явно — и в одном месте, а не копией списка в каждой точке.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, joinedload
from sqlalchemy.orm.interfaces import LoaderOption

from database.models import User

USER_RELATIONS: tuple[InstrumentedAttribute[Any], ...] = (
    User.settings,
    User.memealerts,
    User.links,
    User.tts,
    User.telegram,
    User.riot,
    # Строка реестра бустеров (docs/boosty.md): шаблон base.html по флагу «Подписан»
    # решает, показывать ли Boosty-предложение (User.boosty_offer_eligible).
    User.boosty,
)


def user_loader_options(
    relations: Sequence[InstrumentedAttribute[Any]] = USER_RELATIONS,
) -> tuple[LoaderOption, ...]:
    return tuple(joinedload(relation) for relation in relations)


async def load_user(
    db: AsyncSession,
    twitch_id: str,
    relations: Sequence[InstrumentedAttribute[Any]] = USER_RELATIONS,
) -> User | None:
    """Пользователь по twitch_id с загруженными связями ``relations`` (по умолчанию все)."""
    result = await db.execute(
        sa.select(User).where(User.twitch_id == twitch_id).options(*user_loader_options(relations))
    )
    return result.scalar_one_or_none()
