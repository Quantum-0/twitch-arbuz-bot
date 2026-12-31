"""Реестр бустеров Boosty (docs/boosty.md).

API у Boosty нет: кто платит, владелец вносит вручную на ``/admin/boosters``.
Строка ``boosty_supporters`` — бустер; строки нет — не бустер (``flags`` такого
пользователя возвращает оба флага выключенными). Первичный ключ строки — сам
пользователь сайта (``user_id``): одна строка — один пользователь.

Флаги независимы: ``is_subscribed`` («Подписан») — полное расширение LurkMate и
автозагрузка клипов; ``water_bundle`` («Бандл „Вода“») — оверлей «Вода».
Потребители читают их через ``BoostyService.flags(user_id)``; проверка «платная
функция по подписке» — ``BoostyService.is_subscribed(user_id)``, а для SQL-выборок
пользователей (пуллер клипов) — то же условие выражением ``subscriber_exists()``.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import BoostySupporter, User

logger = logging.getLogger(__name__)

# naive-UTC, как server_default модели: не зависит от TimeZone сессии БД.
_NAIVE_UTC_NOW = sa.text("(now() at time zone 'utc')")

# Поля правки — имена колонок (ключи тела POST /api/admin/boosters/{user_id}).
EDITABLE_FIELDS = frozenset({"boosty_name", "is_subscribed", "water_bundle", "note"})
_TEXT_FIELDS = frozenset({"boosty_name", "note"})

# Строка реестра + логин и аватар пользователя сайта.
_SELECT = sa.select(
    BoostySupporter.user_id,
    User.login_name.label("login"),
    User.twitch_id.label("twitch_id"),
    User.profile_image_url.label("avatar_url"),
    BoostySupporter.boosty_name,
    BoostySupporter.is_subscribed,
    BoostySupporter.water_bundle,
    BoostySupporter.note,
    BoostySupporter.created_at,
    BoostySupporter.updated_at,
).join(User, User.id == BoostySupporter.user_id)


@dataclass(frozen=True)
class BoosterUser:
    """Пользователь сайта в строке реестра."""

    login: str
    twitch_id: str
    avatar_url: str


@dataclass(frozen=True)
class BoosterView:
    """Строка реестра с данными пользователя сайта (ответ /api/admin/boosters)."""

    user_id: int
    user: BoosterUser
    boosty_name: str | None
    is_subscribed: bool
    water_bundle: bool
    note: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class SupporterFlags:
    """Что оплачено пользователем сайта; строки в реестре нет — оба флага выключены."""

    is_subscribed: bool = False
    water_bundle: bool = False


class BoosterUserNotFoundError(Exception):
    """Логин не принадлежит пользователю сайта — добавить в реестр нельзя."""

    def __init__(self, twitch_login: str) -> None:
        super().__init__(f"site user not found: {twitch_login}")
        self.twitch_login = twitch_login


class BoosterAlreadyExistsError(Exception):
    """Пользователь уже есть в реестре (первичный ключ ``user_id``)."""


def _clean(value: str | None) -> str | None:
    """Ник и комментарий: без краевых пробелов; пустая строка — как «не задано»."""
    if value is None:
        return None
    return value.strip() or None


def subscriber_exists() -> sa.Exists:
    """Условие SQL «пользователь — подписчик» для выборок из ``User``: строка реестра
    с флагом «Подписан». То же определение, что у ``BoostyService.is_subscribed``."""
    return sa.exists().where(BoostySupporter.user_id == User.id, BoostySupporter.is_subscribed.is_(True))


class BoostyService:
    """CRUD реестра бустеров и чтение флагов по ``User.id``."""

    def __init__(self, db_session_factory: Callable[[], AsyncSession]) -> None:
        self._db = db_session_factory

    async def list(self) -> list[BoosterView]:
        """Весь реестр, свежие изменения сверху (порядок таблицы ``/admin/boosters``)."""
        async with self._db() as session:
            rows = (
                await session.execute(
                    _SELECT.order_by(BoostySupporter.updated_at.desc(), BoostySupporter.user_id.desc())
                )
            ).all()
        return [self._to_view(row) for row in rows]

    async def create(
        self,
        twitch_login: str,
        *,
        boosty_name: str | None,
        is_subscribed: bool,
        water_bundle: bool,
        note: str | None,
    ) -> BoosterView:
        """Добавить пользователя сайта в реестр.

        Логин — как в Twitch: без краевых пробелов, «@» и регистра. Вставка
        атомарна (``ON CONFLICT DO NOTHING``): строка, появившаяся между поиском
        пользователя и вставкой, даёт «уже есть», а не ошибку первичного ключа.
        """
        login = twitch_login.strip().lstrip("@").lower()
        async with self._db() as session:
            user_id = await session.scalar(sa.select(User.id).where(User.login_name == login))
            if user_id is None:
                raise BoosterUserNotFoundError(login)
            inserted_id = (
                await session.execute(
                    pg_insert(BoostySupporter)
                    .values(
                        user_id=user_id,
                        boosty_name=_clean(boosty_name),
                        is_subscribed=is_subscribed,
                        water_bundle=water_bundle,
                        note=_clean(note),
                    )
                    .on_conflict_do_nothing(index_elements=[BoostySupporter.user_id])
                    .returning(BoostySupporter.user_id)
                )
            ).scalar_one_or_none()
            if inserted_id is None:
                raise BoosterAlreadyExistsError
            await session.commit()
            logger.info("Boosty: booster created user_id=%s", user_id)
            return await self._fetch(session, user_id)

    async def update(self, user_id: int, fields: dict[str, Any]) -> BoosterView | None:
        """Изменить только переданные поля (``EDITABLE_FIELDS``); ``None`` у ника и комментария очищает поле.

        ``updated_at`` ставится заново при любой правке. Возвращает строку реестра
        или ``None``, если строки нет.
        """
        unknown = fields.keys() - EDITABLE_FIELDS
        if unknown:
            raise ValueError(f"Boosty: not editable: {sorted(unknown)}")
        changes = {name: _clean(value) if name in _TEXT_FIELDS else value for name, value in fields.items()}
        async with self._db() as session:
            # RETURNING: пусто — строки у этого пользователя нет
            updated_id = (
                await session.execute(
                    sa.update(BoostySupporter)
                    .where(BoostySupporter.user_id == user_id)
                    .values(**changes, updated_at=_NAIVE_UTC_NOW)
                    .returning(BoostySupporter.user_id)
                )
            ).scalar_one_or_none()
            if updated_id is None:
                return None
            await session.commit()
            logger.info("Boosty: booster updated user_id=%s fields=%s", user_id, ",".join(sorted(changes)))
            return await self._fetch(session, user_id)

    async def delete(self, user_id: int) -> bool:
        """Удалить строку реестра. ``False`` — строки уже не было."""
        async with self._db() as session:
            deleted_id = (
                await session.execute(
                    sa.delete(BoostySupporter)
                    .where(BoostySupporter.user_id == user_id)
                    .returning(BoostySupporter.user_id)
                )
            ).scalar_one_or_none()
            if deleted_id is None:
                return False
            await session.commit()
        logger.info("Boosty: booster deleted user_id=%s", user_id)
        return True

    async def flags(self, user_id: int) -> SupporterFlags:
        """Что оплачено пользователем сайта (по ``User.id``); нет строки — оба флага выключены."""
        async with self._db() as session:
            row = (
                await session.execute(
                    sa.select(BoostySupporter.is_subscribed, BoostySupporter.water_bundle).where(
                        BoostySupporter.user_id == user_id
                    )
                )
            ).one_or_none()
        return SupporterFlags(*row) if row is not None else SupporterFlags()

    async def is_subscribed(self, user_id: int) -> bool:
        """Пользователь — действующий подписчик (флаг «Подписан»): открывает платные функции."""
        return (await self.flags(user_id)).is_subscribed

    @staticmethod
    async def _fetch(session: AsyncSession, user_id: int) -> BoosterView:
        row = (await session.execute(_SELECT.where(BoostySupporter.user_id == user_id))).one()
        return BoostyService._to_view(row)

    @staticmethod
    def _to_view(row: Any) -> BoosterView:
        return BoosterView(
            user_id=row.user_id,
            user=BoosterUser(login=row.login, twitch_id=row.twitch_id, avatar_url=row.avatar_url),
            boosty_name=row.boosty_name,
            is_subscribed=row.is_subscribed,
            water_bundle=row.water_bundle,
            note=row.note,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
