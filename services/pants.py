"""Сервис трусов: виды пар, журнал передач и рейтинги.

Хранение — три таблицы (``database.models``): ``chatters`` (ленивый справочник
id→имя), ``pants_current`` (какую пару носит чаттер сейчас), ``pants_transfers``
(иммутабельный журнал; снапшот вида на момент передачи). Коды видов — стабильные
int из реестра ``utils/pants.py``.

Методы чат-пути (``get_or_create_current``, ``my_current``, ``record_win``,
``change_style``, ``my_summary``, ``channel_month_top``) глушат исключения с
``logger.warning``: сбой статистики не должен ронять розыгрыш. Методы для API
исключения пробрасывают.
"""

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Chatter, PantsCurrent, PantsTransfer, User
from utils.pants import (
    PANTS_STYLE_RESET_AFTER_DAYS,
    PantsStyle,
    random_style,
)

logger = logging.getLogger(__name__)

_NAIVE_UTC_NOW = sa.text("(now() at time zone 'utc')")

# Сколько последних воров перечисляет ``!моитрусы``
MY_PANTS_THIEVES = 3
# Строк в таблицах страницы коллекции (топ каналов и топ жертв)
COLLECTION_TOP_ROWS = 7
# Случайных каналов на странице 404 коллекции
NOT_FOUND_CHANNELS = 3

# Twitch-логин: латиница (нижний регистр), цифры и «_»; до 64 — размер колонки chatters.login.
# Строка пути идёт в SQL-параметр как есть: всё, что не логин (например NUL-байт из «%00»),
# в запрос не попадает — asyncpg на нём падает, и страница отдавала бы 500 вместо 404.
TWITCH_LOGIN_RE = re.compile(r"[a-z0-9_]{1,64}")


def is_twitch_login(login: str) -> bool:
    return TWITCH_LOGIN_RE.fullmatch(login.lower()) is not None


@dataclass(frozen=True)
class MySummary:
    """Ответ ``!коллекциятрусов``: коллекция на канале + последняя выигранная пара."""

    total: int
    last_style: PantsStyle | None
    last_target_display_name: str | None
    # Последняя транзакция — выигрыш собственных трусов («оставил у себя»).
    last_is_self: bool
    # Уникальные виды и уникальные зрители, у которых стащено на канале; self-win входит в оба
    unique_kinds: int = 0
    unique_targets: int = 0


@dataclass(frozen=True)
class CollectionStats:
    """Сводка по жертвам коллекции (по всем каналам): self-win — тоже зритель и,
    на своём канале, тоже «стример, у которого забрали трусы»."""

    unique_targets: int
    # Передачи, где жертва — владелец канала (трусы стримера у него же на стриме)
    streamers_pants: int


@dataclass(frozen=True)
class CurrentPants:
    """Ответ ``!моитрусы``: текущая пара + последние, кто её таскал."""

    style: PantsStyle
    # display_name воров (по всем каналам), новые первыми; не более ``MY_PANTS_THIEVES``
    thieves: list[str]


@dataclass(frozen=True)
class CollectionKind:
    """Уникальный вид в коллекции чаттера и сколько раз он выигран."""

    style: PantsStyle
    count: int


@dataclass(frozen=True)
class ChannelRank:
    """Канал личного топа: число трусов + дата последней передачи (тай-брейк сортировки)."""

    channel_id: int
    count: int
    last_at: datetime


@dataclass(frozen=True)
class TargetRank:
    """Строка «у кого чаще всего таскал»: жертва, число краж и дата последней (тай-брейк)."""

    twitch_id: int
    login: str
    display_name: str
    count: int
    last_at: datetime


@dataclass(frozen=True)
class ChannelUser:
    """Канал из журнала как пользователь сайта: логин и аватарка для веб-страниц."""

    login: str
    avatar_url: str | None


@dataclass(frozen=True)
class CollectionOwner:
    """Владелец коллекции: twitch-id и имя (display_name чаттера либо логин пользователя сайта)."""

    twitch_id: int
    login: str
    display_name: str


@dataclass(frozen=True)
class CollectorEntry:
    """Строка «Лучшие коллекционеры»: чаттер и число уникальных видов."""

    twitch_id: int
    login: str
    display_name: str
    unique_kinds: int


@dataclass(frozen=True)
class SitemapEntry:
    """Адрес страницы трусов для sitemap.xml: логин и момент последней передачи (``lastmod``)."""

    login: str
    last_at: datetime


@dataclass(frozen=True)
class TopEntry:
    """Строка топа: чаттер и число трусов."""

    twitch_id: int
    login: str
    display_name: str
    count: int


@dataclass(frozen=True)
class TransferView:
    """Строка ленты/личной истории для веб-страниц."""

    target_login: str
    target_display_name: str
    winner_login: str
    winner_display_name: str
    style: PantsStyle
    participants_count: int
    created_at: datetime


@dataclass(frozen=True)
class ChannelStats:
    """Агрегат по каналу для глобальной страницы."""

    channel_id: int
    total: int
    last_30d: int


class PantsService:
    """Виды пар, запись передач и агрегаты рейтингов."""

    def __init__(self, db_session_factory: Callable[[], AsyncSession]) -> None:
        self._db = db_session_factory

    # ------------------------------------------------------------------
    # Чат-путь (исключения глушатся)
    # ------------------------------------------------------------------

    async def get_or_create_current(self, twitch_id: int, login: str, display_name: str) -> PantsStyle | None:
        """Текущий вид пары чаттера; при первом обращении — генерация.

        Недельный авто-ресет: если вид не менялся дольше
        ``PANTS_STYLE_RESET_AFTER_DAYS`` — тихо перегенерируется (триггер —
        следующий розыгрыш этой пары). ``None`` — ошибка БД (вызывающий
        показывает сообщение без вида).
        """
        try:
            async with self._db() as session:
                style = await self._ensure_current(session, twitch_id, login, display_name)
                await session.commit()
                return style
        except Exception:
            logger.warning("Pants: get_or_create_current failed user=%s", twitch_id, exc_info=True)
            return None

    async def my_current(self, twitch_id: int, login: str, display_name: str) -> CurrentPants | None:
        """Данные ``!моитрусы``: текущая пара + последние, кто её таскал (по всем каналам).

        Воры — по снапшоту вида в журнале: считаются только кражи именно этой пары
        (если её ещё никто не забирал — ``thieves`` пуст). ``None`` — ошибка БД.
        """
        try:
            async with self._db() as session:
                style = await self._ensure_current(session, twitch_id, login, display_name)
                last_robbery = (
                    sa.select(PantsTransfer.winner_chatter_id, Chatter.display_name, PantsTransfer.created_at)
                    .join(Chatter, Chatter.twitch_id == PantsTransfer.winner_chatter_id)
                    .where(
                        PantsTransfer.target_chatter_id == twitch_id,
                        PantsTransfer.winner_chatter_id != twitch_id,
                        PantsTransfer.color == style.color,
                        PantsTransfer.adj == style.adj,
                        PantsTransfer.noun == style.noun,
                    )
                    # DISTINCT ON требует начинать сортировку с winner_chatter_id —
                    # порядок «новые первыми» досортируется в Python
                    .distinct(PantsTransfer.winner_chatter_id)
                    .order_by(PantsTransfer.winner_chatter_id, PantsTransfer.created_at.desc(), PantsTransfer.id.desc())
                )
                thieves = sorted(
                    (await session.execute(last_robbery)).all(),
                    key=lambda row: (row.created_at, row.winner_chatter_id),
                    reverse=True,
                )
                await session.commit()
                return CurrentPants(style=style, thieves=[row.display_name for row in thieves[:MY_PANTS_THIEVES]])
        except Exception:
            logger.warning("Pants: my_current failed user=%s", twitch_id, exc_info=True)
            return None

    async def change_style(self, twitch_id: int, login: str, display_name: str) -> tuple[PantsStyle | None, PantsStyle]:
        """Смена вида по ``!сменитьтрусы``: (старый, новый).

        Старый ``None`` — пары ещё не было (создаём первую). Новый вид
        гарантированно отличается от старого. Исключение пробрасывается:
        команда не должна объявлять смену, если она не записалась.
        """
        try:
            async with self._db() as session:
                await self._ensure_chatter(session, twitch_id, login, display_name)
                current = await self._current_style(session, twitch_id)
                old = current.style if current is not None else None
                fresh = random_style(old)
                if current is None:
                    await session.execute(
                        pg_insert(PantsCurrent).values(
                            chatter_id=twitch_id, color=fresh.color, adj=fresh.adj, noun=fresh.noun
                        )
                    )
                else:
                    await session.execute(
                        sa.update(PantsCurrent)
                        .where(PantsCurrent.chatter_id == twitch_id)
                        .values(color=fresh.color, adj=fresh.adj, noun=fresh.noun, updated_at=_NAIVE_UTC_NOW)
                    )
                await session.commit()
                return old, fresh
        except Exception:
            logger.warning("Pants: change_style failed user=%s", twitch_id, exc_info=True)
            raise

    async def record_win(
        self,
        channel_id: int,
        target: tuple[int, str, str],
        winner: tuple[int, str, str],
        style: PantsStyle,
        participants_count: int,
    ) -> None:
        """Записать передачу: winner забрал пару target (снапшот вида).

        Upsert делаем для обоих: target мог не записаться при старте розыгрыша
        (БД была недоступна) — без записи упал бы FK и передача потерялась.
        """
        try:
            async with self._db() as session:
                await self._ensure_chatter(session, *target)
                await self._ensure_chatter(session, *winner)
                await session.execute(
                    pg_insert(PantsTransfer).values(
                        channel_id=channel_id,
                        target_chatter_id=target[0],
                        winner_chatter_id=winner[0],
                        color=style.color,
                        adj=style.adj,
                        noun=style.noun,
                        participants_count=participants_count,
                    )
                )
                await session.commit()
        except Exception:
            logger.warning(
                "Pants: record_win failed channel=%s target=%s winner=%s",
                channel_id,
                target[0],
                winner[0],
                exc_info=True,
            )

    async def my_summary(self, channel_id: int, chatter_twitch_id: int) -> MySummary | None:
        """Данные ``!коллекциятрусов``: уникальные пары и зрители на канале + последняя пара."""
        try:
            async with self._db() as session:
                mine = sa.and_(
                    PantsTransfer.channel_id == channel_id, PantsTransfer.winner_chatter_id == chatter_twitch_id
                )
                stats = (
                    await session.execute(
                        sa.select(
                            sa.func.count().label("total"),
                            sa.func.count(
                                sa.distinct(sa.tuple_(PantsTransfer.color, PantsTransfer.adj, PantsTransfer.noun))
                            ).label("kinds"),
                            sa.func.count(sa.distinct(PantsTransfer.target_chatter_id)).label("targets"),
                        ).where(mine)
                    )
                ).one()
                last = (
                    await session.execute(
                        sa.select(PantsTransfer, Chatter.display_name)
                        .join(Chatter, Chatter.twitch_id == PantsTransfer.target_chatter_id)
                        .where(mine)
                        .order_by(PantsTransfer.created_at.desc(), PantsTransfer.id.desc())
                        .limit(1)
                    )
                ).first()
                if last is None:
                    return MySummary(
                        total=0,
                        last_style=None,
                        last_target_display_name=None,
                        last_is_self=False,
                        unique_kinds=0,
                        unique_targets=0,
                    )
                transfer, target_name = last
                return MySummary(
                    total=stats.total,
                    last_style=PantsStyle(color=transfer.color, adj=transfer.adj, noun=transfer.noun),
                    last_target_display_name=target_name,
                    last_is_self=transfer.target_chatter_id == chatter_twitch_id,
                    unique_kinds=stats.kinds,
                    unique_targets=stats.targets,
                )
        except Exception:
            logger.warning("Pants: my_summary failed user=%s", chatter_twitch_id, exc_info=True)
            return None

    async def channel_month_top(self, channel_id: int, limit: int = 3) -> tuple[list[TopEntry], list[TopEntry]] | None:
        """Данные ``!трусыканала``: (топ забравших, топ терявших) за 30 дней.

        ``None`` — ошибка БД: вызывающий отличает сбой от пустого топа.
        """
        try:
            async with self._db() as session:
                since = datetime.utcnow() - timedelta(days=30)
                stolen = await self._top(session, kind="stolen", channel_id=channel_id, since=since, limit=limit)
                lost = await self._top(session, kind="lost", channel_id=channel_id, since=since, limit=limit)
                return stolen, lost
        except Exception:
            logger.warning("Pants: channel_month_top failed channel=%s", channel_id, exc_info=True)
            return None

    # ------------------------------------------------------------------
    # API веб-страниц (исключения пробрасываются)
    # ------------------------------------------------------------------

    async def top(
        self,
        *,
        kind: str,
        channel_id: int | None = None,
        since: datetime | None = None,
        limit: int = 10,
    ) -> list[TopEntry]:
        """Топ чаттеров: ``stolen`` — забрали больше всех (winner, без self-win),
        ``lost`` — чьи трусы чаще всего забирали (target, без self-win)."""
        async with self._db() as session:
            return await self._top(session, kind=kind, channel_id=channel_id, since=since, limit=limit)

    async def recent(self, *, channel_id: int | None = None, limit: int = 20) -> list[TransferView]:
        """Последние передачи (новые первыми)."""
        async with self._db() as session:
            return await self._recent(session, channel_id=channel_id, limit=limit)

    async def total(self, *, channel_id: int | None = None, since: datetime | None = None) -> int:
        """Число передач (канал/окно опциональны; всё вместе — по всему боту)."""
        async with self._db() as session:
            q = sa.select(sa.func.count()).select_from(PantsTransfer)
            if channel_id is not None:
                q = q.where(PantsTransfer.channel_id == channel_id)
            if since is not None:
                q = q.where(PantsTransfer.created_at >= since)
            return (await session.execute(q)).scalar_one()

    async def me_recent(
        self, *, chatter_twitch_id: int, side: str, channel_id: int | None = None, limit: int = 10
    ) -> list[TransferView]:
        """Личная история: ``won`` — где забрал, ``lost`` — где украли мои."""
        async with self._db() as session:
            return await self._history(
                session, chatter_twitch_id=chatter_twitch_id, side=side, channel_id=channel_id, limit=limit
            )

    async def me_self_wins(self, *, chatter_twitch_id: int, channel_id: int | None = None) -> int:
        """Сколько раз чаттер выиграл собственные трусы (winner == target)."""
        async with self._db() as session:
            q = (
                sa.select(sa.func.count())
                .select_from(PantsTransfer)
                .where(
                    PantsTransfer.winner_chatter_id == chatter_twitch_id,
                    PantsTransfer.target_chatter_id == chatter_twitch_id,
                )
            )
            if channel_id is not None:
                q = q.where(PantsTransfer.channel_id == channel_id)
            return (await session.execute(q)).scalar_one()

    async def channels_stats(self, *, limit: int = 30) -> list[ChannelStats]:
        """Каналы по числу передач: сортировка по окну 30 дней, топ-N."""
        async with self._db() as session:
            total_rows = (
                await session.execute(
                    sa.select(PantsTransfer.channel_id, sa.func.count().label("cnt")).group_by(PantsTransfer.channel_id)
                )
            ).all()
            since = datetime.utcnow() - timedelta(days=30)
            recent_rows = (
                await session.execute(
                    sa.select(PantsTransfer.channel_id, sa.func.count().label("cnt"))
                    .where(PantsTransfer.created_at >= since)
                    .group_by(PantsTransfer.channel_id)
                )
            ).all()
            recent = {row.channel_id: row.cnt for row in recent_rows}
            stats = [
                ChannelStats(channel_id=row.channel_id, total=row.cnt, last_30d=recent.get(row.channel_id, 0))
                for row in total_rows
            ]
            stats.sort(key=lambda s: (s.last_30d, s.total), reverse=True)
            return stats[:limit]

    async def me_top_channels(self, *, chatter_twitch_id: int, side: str, limit: int = 10) -> list[tuple[int, int]]:
        """Каналы, где чаттер чаще всего забирал (``won``) / терял (``lost``)."""
        async with self._db() as session:
            column = PantsTransfer.winner_chatter_id if side == "won" else PantsTransfer.target_chatter_id
            q = (
                sa.select(PantsTransfer.channel_id, sa.func.count().label("cnt"))
                .where(column == chatter_twitch_id)
                .group_by(PantsTransfer.channel_id)
                .order_by(sa.desc("cnt"))
                .limit(limit)
            )
            if side == "lost":
                q = q.where(PantsTransfer.winner_chatter_id != chatter_twitch_id)
            rows = (await session.execute(q)).all()
            return [(row.channel_id, row.cnt) for row in rows]

    async def collection(self, chatter_twitch_id: int) -> tuple[int, list[CollectionKind]]:
        """Коллекция чаттера: (всего выиграно, уникальные виды с числом выигрышей).

        Самовыигрыш (winner == target) входит: «оставил у себя» — тоже пара
        в коллекции. Виды отсортированы по числу выигрышей (частые — первыми).
        """
        async with self._db() as session:
            rows = (
                await session.execute(
                    sa.select(PantsTransfer.color, PantsTransfer.adj, PantsTransfer.noun, sa.func.count().label("cnt"))
                    .where(PantsTransfer.winner_chatter_id == chatter_twitch_id)
                    .group_by(PantsTransfer.color, PantsTransfer.adj, PantsTransfer.noun)
                    .order_by(sa.desc("cnt"), PantsTransfer.color, PantsTransfer.adj, PantsTransfer.noun)
                )
            ).all()
            kinds = [
                CollectionKind(style=PantsStyle(color=row.color, adj=row.adj, noun=row.noun), count=row.cnt)
                for row in rows
            ]
            return sum(kind.count for kind in kinds), kinds

    async def collection_channels(
        self, chatter_twitch_id: int, *, limit: int = COLLECTION_TOP_ROWS
    ) -> list[ChannelRank]:
        """На каких каналах чаттер чаще всего стащивал: топ для страницы коллекции.

        Сортировка: число краж, при равенстве — свежее последняя передача.
        Самовыигрыш (winner == target) не кража.
        """
        last_at = sa.func.max(PantsTransfer.created_at).label("last_at")
        async with self._db() as session:
            rows = (
                await session.execute(
                    sa.select(PantsTransfer.channel_id, sa.func.count().label("cnt"), last_at)
                    .where(
                        PantsTransfer.winner_chatter_id == chatter_twitch_id,
                        PantsTransfer.winner_chatter_id != PantsTransfer.target_chatter_id,
                    )
                    .group_by(PantsTransfer.channel_id)
                    .order_by(sa.desc("cnt"), last_at.desc())
                    .limit(limit)
                )
            ).all()
            return [ChannelRank(channel_id=row.channel_id, count=row.cnt, last_at=row.last_at) for row in rows]

    async def collection_stats(self, chatter_twitch_id: int) -> CollectionStats:
        """Скольким уникальным зрителям стащил (по всем каналам) и сколько из этих
        передач — трусы стримера у него же на канале (``target == channel``)."""
        async with self._db() as session:
            row = (
                await session.execute(
                    sa.select(
                        sa.func.count(sa.distinct(PantsTransfer.target_chatter_id)).label("targets"),
                        sa.func.count()
                        .filter(PantsTransfer.target_chatter_id == PantsTransfer.channel_id)
                        .label("streamers"),
                    ).where(PantsTransfer.winner_chatter_id == chatter_twitch_id)
                )
            ).one()
            return CollectionStats(unique_targets=row.targets, streamers_pants=row.streamers)

    async def collection_targets(self, chatter_twitch_id: int, *, limit: int = COLLECTION_TOP_ROWS) -> list[TargetRank]:
        """У кого чаттер чаще всего таскал: топ жертв (ключи сортировки те же, что у каналов)."""
        last_at = sa.func.max(PantsTransfer.created_at).label("last_at")
        async with self._db() as session:
            rows = (
                await session.execute(
                    sa.select(
                        Chatter.twitch_id, Chatter.login, Chatter.display_name, sa.func.count().label("cnt"), last_at
                    )
                    .join(Chatter, Chatter.twitch_id == PantsTransfer.target_chatter_id)
                    .where(
                        PantsTransfer.winner_chatter_id == chatter_twitch_id,
                        PantsTransfer.winner_chatter_id != PantsTransfer.target_chatter_id,
                    )
                    .group_by(Chatter.twitch_id, Chatter.login, Chatter.display_name)
                    .order_by(sa.desc("cnt"), last_at.desc())
                    .limit(limit)
                )
            ).all()
            return [
                TargetRank(
                    twitch_id=row.twitch_id,
                    login=row.login,
                    display_name=row.display_name,
                    count=row.cnt,
                    last_at=row.last_at,
                )
                for row in rows
            ]

    async def random_channels(self, limit: int = NOT_FOUND_CHANNELS) -> list[ChannelUser]:
        """Случайные каналы, где разыгрывались трусы (страница 404 коллекции).

        Seq scan + GROUP BY по журналу — тот же класс агрегатов, что у страницы
        /pants, без кэша: 404 редкая. Запрашиваем с запасом: канал без пользователя
        сайта (аккаунт удалён) в кнопки не попадает.
        """
        async with self._db() as session:
            channel_ids = (
                (
                    await session.execute(
                        sa.select(PantsTransfer.channel_id)
                        .group_by(PantsTransfer.channel_id)
                        .order_by(sa.func.random())
                        .limit(limit * 3)
                    )
                )
                .scalars()
                .all()
            )
            users = await fetch_channel_users(session, channel_ids)
            return [users[str(channel_id)] for channel_id in channel_ids if str(channel_id) in users][:limit]

    async def top_collectors(self, limit: int = 10) -> list[CollectorEntry]:
        """«Лучшие коллекционеры»: чаттеры с наибольшим числом уникальных видов.

        Двухуровневый агрегат (DISTINCT по видам → COUNT), а не ``COUNT(DISTINCT
        ROW(...))``: для него планировщик выбирает seq scan + HashAggregate, тогда
        как COUNT(DISTINCT ROW) уходит в индексный скан с сортировкой и в десятки
        раз большим числом буферов (замеры — в docs/pants.md). При равенстве
        счётчиков порядок случайный (``random()``): равные не выстраиваются по id.
        """
        kinds = (
            sa.select(PantsTransfer.winner_chatter_id, PantsTransfer.color, PantsTransfer.adj, PantsTransfer.noun)
            .distinct()
            .subquery()
        )
        async with self._db() as session:
            rows = (
                await session.execute(
                    sa.select(Chatter.twitch_id, Chatter.login, Chatter.display_name, sa.func.count().label("cnt"))
                    .join(kinds, kinds.c.winner_chatter_id == Chatter.twitch_id)
                    .group_by(Chatter.twitch_id, Chatter.login, Chatter.display_name)
                    .order_by(sa.desc("cnt"), sa.func.random())
                    .limit(limit)
                )
            ).all()
            return [
                CollectorEntry(
                    twitch_id=row.twitch_id, login=row.login, display_name=row.display_name, unique_kinds=row.cnt
                )
                for row in rows
            ]

    # ------------------------------------------------------------------
    # Внутренние хелперы
    # ------------------------------------------------------------------

    @staticmethod
    async def _ensure_chatter(session: AsyncSession, twitch_id: int, login: str, display_name: str) -> None:
        """Upsert справочника чаттеров (id — ключ, login/name обновляются)."""
        await session.execute(
            pg_insert(Chatter)
            .values(twitch_id=twitch_id, login=login, display_name=display_name)
            .on_conflict_do_update(
                index_elements=[Chatter.twitch_id],
                set_={"login": login, "display_name": display_name},
            )
        )

    @staticmethod
    async def _ensure_current(session: AsyncSession, twitch_id: int, login: str, display_name: str) -> PantsStyle:
        """Текущая пара чаттера в рамках открытой сессии: первая генерация или
        недельный авто-ресет — та же логика, что ``get_or_create_current``, но
        без собственного commit (нужно ``my_current``: пара и её воры — одна транзакция)."""
        await PantsService._ensure_chatter(session, twitch_id, login, display_name)
        current = await PantsService._current_style(session, twitch_id)
        if current is None:
            style = random_style()
            await session.execute(
                pg_insert(PantsCurrent)
                .values(chatter_id=twitch_id, color=style.color, adj=style.adj, noun=style.noun)
                .on_conflict_do_nothing(index_elements=[PantsCurrent.chatter_id])
            )
        elif datetime.utcnow() - current.updated_at > timedelta(days=PANTS_STYLE_RESET_AFTER_DAYS):
            style = random_style(current.style)
            await session.execute(
                sa.update(PantsCurrent)
                .where(PantsCurrent.chatter_id == twitch_id)
                .values(color=style.color, adj=style.adj, noun=style.noun, updated_at=_NAIVE_UTC_NOW)
            )
        else:
            style = current.style
        return style

    @staticmethod
    async def _current_style(session: AsyncSession, twitch_id: int) -> "_StyledCurrent | None":
        row = (
            await session.execute(sa.select(PantsCurrent).where(PantsCurrent.chatter_id == twitch_id))
        ).scalar_one_or_none()
        if row is None:
            return None
        return _StyledCurrent(PantsStyle(color=row.color, adj=row.adj, noun=row.noun), row.updated_at)

    @staticmethod
    async def _top(
        session: AsyncSession,
        *,
        kind: str,
        channel_id: int | None,
        since: datetime | None,
        limit: int,
    ) -> list[TopEntry]:
        join_column = PantsTransfer.winner_chatter_id if kind == "stolen" else PantsTransfer.target_chatter_id
        q = (
            sa.select(
                Chatter.twitch_id,
                Chatter.login,
                Chatter.display_name,
                sa.func.count().label("cnt"),
            )
            .join(PantsTransfer, join_column == Chatter.twitch_id)
            # Self-win («оставил у себя») не считается ни кражей, ни потерей
            .where(PantsTransfer.winner_chatter_id != PantsTransfer.target_chatter_id)
            .group_by(Chatter.twitch_id, Chatter.login, Chatter.display_name)
            .order_by(sa.desc("cnt"), Chatter.display_name)
            .limit(limit)
        )
        if channel_id is not None:
            q = q.where(PantsTransfer.channel_id == channel_id)
        if since is not None:
            q = q.where(PantsTransfer.created_at >= since)
        rows = (await session.execute(q)).all()
        return [TopEntry(twitch_id=r.twitch_id, login=r.login, display_name=r.display_name, count=r.cnt) for r in rows]

    @staticmethod
    async def _recent(session: AsyncSession, *, channel_id: int | None, limit: int) -> list[TransferView]:
        q = _history_query().order_by(PantsTransfer.created_at.desc(), PantsTransfer.id.desc()).limit(limit)
        if channel_id is not None:
            q = q.where(PantsTransfer.channel_id == channel_id)
        rows = (await session.execute(q)).all()
        return [_transfer_view(row) for row in rows]

    @staticmethod
    async def _history(
        session: AsyncSession,
        *,
        chatter_twitch_id: int,
        side: str,
        channel_id: int | None,
        limit: int,
    ) -> list[TransferView]:
        column = PantsTransfer.winner_chatter_id if side == "won" else PantsTransfer.target_chatter_id
        q = (
            _history_query()
            .where(column == chatter_twitch_id)
            .order_by(PantsTransfer.created_at.desc(), PantsTransfer.id.desc())
            .limit(limit)
        )
        if channel_id is not None:
            q = q.where(PantsTransfer.channel_id == channel_id)
        rows = (await session.execute(q)).all()
        return [_transfer_view(row) for row in rows]


async def resolve_collection_owner(db: AsyncSession, login: str) -> CollectionOwner | None:
    """Владелец коллекции по логину: чаттер из ``chatters``; нет строки — пользователь
    сайта с тем же логином (ещё не участвовал в трусах, коллекция пустая — иначе
    «Моя коллекция» говорила бы зарегистрированному «такого пользователя нет»).

    ``None`` — логин не похож на twitch-логин либо не известен ни там, ни там.
    """
    normalized = login.lower()
    if not is_twitch_login(normalized):
        return None
    chatter = (await db.execute(sa.select(Chatter).where(Chatter.login == normalized))).scalar_one_or_none()
    if chatter is not None:
        return CollectionOwner(twitch_id=int(chatter.twitch_id), login=chatter.login, display_name=chatter.display_name)
    site_user = (
        await db.execute(sa.select(User.twitch_id, User.login_name).where(User.login_name == normalized))
    ).first()
    if site_user is None:
        return None
    return CollectionOwner(
        twitch_id=int(site_user.twitch_id), login=site_user.login_name, display_name=site_user.login_name
    )


async def fetch_channel_users(db: AsyncSession, channel_ids: Iterable[int]) -> dict[str, ChannelUser]:
    """Пользователи сайта по twitch-id каналов из журнала: ``{twitch_id: ChannelUser}``.

    ``channel_id`` в журнале — int, ``users.twitch_id`` — строка: конверсия здесь.
    Канала без пользователя сайта в словаре нет — вызывающий пропускает строку.
    Берём только колонки страницы (логин/аватар), без загрузки самой записи пользователя.
    """
    ids = [str(channel_id) for channel_id in channel_ids]
    if not ids:
        return {}
    rows = await db.execute(
        sa.select(User.twitch_id, User.login_name, User.profile_image_url).where(User.twitch_id.in_(ids))
    )
    return {row.twitch_id: ChannelUser(login=row.login_name, avatar_url=row.profile_image_url) for row in rows}


async def fetch_sitemap_pages(db: AsyncSession, *, limit: int) -> tuple[list[SitemapEntry], list[SitemapEntry]]:
    """Адреса страниц трусов для sitemap.xml в рамках сессии: (коллекции, каналы).

    Коллекция — чаттер с хотя бы одной записью победителем (у остальных страница пустая);
    канал — канал журнала, у которого есть пользователь сайта (иначе нет ``/pants/<канал>``).
    Свежие первыми — по дате последней передачи, она же уходит в ``lastmod``.
    """
    last_at = sa.func.max(PantsTransfer.created_at).label("last_at")
    collection_rows = (
        await db.execute(
            sa.select(Chatter.login, last_at)
            .join(PantsTransfer, PantsTransfer.winner_chatter_id == Chatter.twitch_id)
            .group_by(Chatter.twitch_id, Chatter.login)
            .order_by(last_at.desc(), Chatter.login)
            .limit(limit)
        )
    ).all()
    # Каналы берём с запасом: без пользователя сайта канал в sitemap не попадает
    channel_rows = (
        await db.execute(
            sa.select(PantsTransfer.channel_id, last_at)
            .group_by(PantsTransfer.channel_id)
            .order_by(last_at.desc(), PantsTransfer.channel_id)
            .limit(limit * 3)
        )
    ).all()
    users = await fetch_channel_users(db, (row.channel_id for row in channel_rows))
    collections = [SitemapEntry(login=row.login, last_at=row.last_at) for row in collection_rows]
    channels = [
        SitemapEntry(login=users[str(row.channel_id)].login, last_at=row.last_at)
        for row in channel_rows
        if str(row.channel_id) in users
    ]
    return collections, channels[:limit]


def _history_query() -> sa.Select:
    """select передачи + оба чаттера (target/winner) для ленты и личных историй."""
    target = _chatters_alias("target")
    winner = _chatters_alias("winner")
    return (
        sa.select(
            PantsTransfer,
            target.c.login.label("target_login"),
            target.c.display_name.label("target_name"),
            winner.c.login.label("winner_login"),
            winner.c.display_name.label("winner_name"),
        )
        .join(target, target.c.twitch_id == PantsTransfer.target_chatter_id)
        .join(winner, winner.c.twitch_id == PantsTransfer.winner_chatter_id)
    )


def _chatters_alias(name: str):
    """Легковесный алиас таблицы chatters для join'ов в запросах ленты."""
    return sa.table(
        "chatters",
        sa.column("twitch_id"),
        sa.column("login"),
        sa.column("display_name"),
    ).alias(name)


@dataclass(frozen=True)
class _StyledCurrent:
    """Текущая пара + метка её последней смены (для авто-ресета)."""

    style: PantsStyle
    updated_at: datetime


def _transfer_view(row) -> TransferView:
    transfer = row[0]
    mapping = row._mapping
    return TransferView(
        target_login=mapping["target_login"],
        target_display_name=mapping["target_name"],
        winner_login=mapping["winner_login"],
        winner_display_name=mapping["winner_name"],
        style=PantsStyle(color=transfer.color, adj=transfer.adj, noun=transfer.noun),
        participants_count=transfer.participants_count,
        created_at=transfer.created_at,
    )
