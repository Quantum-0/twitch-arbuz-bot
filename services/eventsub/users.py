"""Загрузка пользователя канала для обработчиков EventSub."""

from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from database.models import Base, User

# Связи, которые читают обработчики EventSub: настройки, мемкоины, ссылки, TTS, Telegram.
DEFAULT_SELECTIN: list[Any] = [User.settings, User.memealerts, User.links, User.tts, User.telegram]


async def load_user(
    db_session_factory: Callable[[], AsyncSession],
    id_or_login: str | int,
    selectin: list[Base] | None = None,
) -> User:
    """Пользователь по twitch-id или логину (без учёта регистра) с подгруженными связями.

    Сессия закрывается до возврата: дальнейшая работа — с detached-объектом.
    Поднимает ``Exception``, если пользователь не найден.
    """
    selectins: list[Any] = DEFAULT_SELECTIN if selectin is None else selectin

    if not isinstance(id_or_login, int | str) or id_or_login == "":
        raise ValueError

    if isinstance(id_or_login, str) and id_or_login.isdigit():
        id_or_login = int(id_or_login)

    query: sa.Select[Any] = sa.Select(User)
    for rel in selectins:
        query = query.options(selectinload(rel))
    if isinstance(id_or_login, str):
        query = query.where(User.login_name == id_or_login.lower())
    else:
        query = query.where(User.twitch_id == str(id_or_login))
    async with db_session_factory() as db:
        result = await db.execute(query)
        user = result.scalar_one_or_none()
        if user is None:
            raise Exception(f"User not found: `{id_or_login}`")  # тип исключения прежний: его ловят обработчики
    return user
