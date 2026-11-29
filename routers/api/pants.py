"""Публичное API рейтингов трусов (страницы /pants, /pants/<канал>, /pants/collection/<чаттер>).

Все эндпоинты кроме ``/me*`` доступны без авторизации; имена чаттеров
отдаются из справочника ``chatters`` без обращений к Twitch API.
"""

import logging
from datetime import datetime, timedelta
from typing import Annotated, Literal

import sqlalchemy as sa
from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, HTTPException, Query, Security
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from container import Container
from database.models import User
from dependencies import get_db
from routers.security_helpers import user_auth
from services.pants import (
    COLLECTION_TOP_ROWS,
    ChannelRank,
    PantsService,
    TargetRank,
    fetch_channel_users,
    is_twitch_login,
    resolve_collection_owner,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/pants", tags=["Pants ratings"])

PeriodType = Literal["month", "90d", "all"]
KindType = Literal["stolen", "lost"]


class PantsTopEntrySchema(BaseModel):
    login: str
    display_name: str
    count: int


class PantsTopResponseSchema(BaseModel):
    items: list[PantsTopEntrySchema]


class PantsTransferSchema(BaseModel):
    target_login: str
    target_display_name: str
    winner_login: str
    winner_display_name: str
    style: str
    participants_count: int
    created_at: datetime


class PantsRecentResponseSchema(BaseModel):
    items: list[PantsTransferSchema]


class PantsChannelTotalsSchema(BaseModel):
    channel_total: int
    channel_month: int
    global_total: int


class PantsGlobalTotalsSchema(BaseModel):
    total: int
    month: int


class PantsChannelRowSchema(BaseModel):
    login: str
    avatar_url: str | None = None
    total: int
    month: int


class PantsChannelsResponseSchema(BaseModel):
    items: list[PantsChannelRowSchema]


class PantsMeChannelRowSchema(BaseModel):
    login: str
    avatar_url: str | None = None
    count: int


class PantsMeResponseSchema(BaseModel):
    won: list[PantsTransferSchema]
    lost: list[PantsTransferSchema]
    self_wins: int


class PantsMeChannelsResponseSchema(BaseModel):
    won: list[PantsMeChannelRowSchema]
    lost: list[PantsMeChannelRowSchema]


class PantsCollectorEntrySchema(BaseModel):
    login: str
    display_name: str
    unique_kinds: int


class PantsCollectorsResponseSchema(BaseModel):
    items: list[PantsCollectorEntrySchema]


class PantsCollectionKindSchema(BaseModel):
    color: int
    adj: int
    noun: int
    title: str
    count: int


class PantsCollectionChannelSchema(BaseModel):
    login: str
    avatar_url: str | None = None
    count: int
    last_at: datetime


class PantsTargetSchema(BaseModel):
    login: str
    display_name: str
    count: int
    last_at: datetime


class PantsCollectionResponseSchema(BaseModel):
    login: str
    display_name: str
    # Всего выиграно (включая свои собственные) и число уникальных видов
    total: int
    unique_kinds: int
    # Скольким уникальным зрителям стащено (по всем каналам, self-win в счёт) и сколько
    # из передач — трусы стримера у него же на канале
    unique_targets: int
    streamers_pants: int
    # На каких каналах / у кого чаще всего стащено (self-win не в счёт)
    channels_stolen: list[PantsCollectionChannelSchema]
    targets: list[PantsTargetSchema]
    kinds: list[PantsCollectionKindSchema]


def _since(period: PeriodType) -> datetime | None:
    if period == "month":
        return datetime.utcnow() - timedelta(days=30)
    if period == "90d":
        return datetime.utcnow() - timedelta(days=90)
    return None


async def _resolve_channel(db: AsyncSession, login: str) -> User:
    if not is_twitch_login(login):
        raise HTTPException(404, "Канал не найден")
    channel = (await db.execute(sa.select(User).where(User.login_name == login.lower()))).scalar_one_or_none()
    if channel is None:
        raise HTTPException(404, "Канал не найден")
    return channel


async def _ranked_channels(db: AsyncSession, rows: list[ChannelRank]) -> list[PantsCollectionChannelSchema]:
    """Каналы личного топа + аватарки/логины из ``users`` (сохраняем порядок строк топа)."""
    by_id = await fetch_channel_users(db, [row.channel_id for row in rows])
    return [
        PantsCollectionChannelSchema(
            login=channel.login, avatar_url=channel.avatar_url, count=row.count, last_at=row.last_at
        )
        for row in rows
        if (channel := by_id.get(str(row.channel_id))) is not None
    ]


def _target_schema(t: TargetRank) -> PantsTargetSchema:
    return PantsTargetSchema(login=t.login, display_name=t.display_name, count=t.count, last_at=t.last_at)


@router.get("/channels/{login}/top")
@inject
async def channel_top(
    login: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
    period: Annotated[PeriodType, Query()] = "month",
    kind: Annotated[KindType, Query()] = "stolen",
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> PantsTopResponseSchema:
    channel = await _resolve_channel(db, login)
    entries = await pants.top(kind=kind, channel_id=int(channel.twitch_id), since=_since(period), limit=limit)
    return PantsTopResponseSchema(
        items=[PantsTopEntrySchema(login=e.login, display_name=e.display_name, count=e.count) for e in entries]
    )


@router.get("/channels/{login}/recent")
@inject
async def channel_recent(
    login: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> PantsRecentResponseSchema:
    channel = await _resolve_channel(db, login)
    transfers = await pants.recent(channel_id=int(channel.twitch_id), limit=limit)
    return PantsRecentResponseSchema(items=[_transfer_schema(t) for t in transfers])


@router.get("/channels/{login}/totals")
@inject
async def channel_totals(
    login: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
) -> PantsChannelTotalsSchema:
    channel = await _resolve_channel(db, login)
    channel_id = int(channel.twitch_id)
    return PantsChannelTotalsSchema(
        channel_total=await pants.total(channel_id=channel_id),
        channel_month=await pants.total(channel_id=channel_id, since=_since("month")),
        global_total=await pants.total(),
    )


@router.get("/global/top")
@inject
async def global_top(
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
    period: Annotated[PeriodType, Query()] = "month",
    kind: Annotated[KindType, Query()] = "stolen",
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PantsTopResponseSchema:
    entries = await pants.top(kind=kind, since=_since(period), limit=limit)
    return PantsTopResponseSchema(
        items=[PantsTopEntrySchema(login=e.login, display_name=e.display_name, count=e.count) for e in entries]
    )


@router.get("/global/totals")
@inject
async def global_totals(
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
) -> PantsGlobalTotalsSchema:
    return PantsGlobalTotalsSchema(
        total=await pants.total(),
        month=await pants.total(since=_since("month")),
    )


@router.get("/global/collectors")
@inject
async def global_collectors(
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> PantsCollectorsResponseSchema:
    """«Лучшие коллекционеры»: чаттеры с наибольшим числом уникальных видов."""
    entries = await pants.top_collectors(limit=limit)
    return PantsCollectorsResponseSchema(
        items=[
            PantsCollectorEntrySchema(login=e.login, display_name=e.display_name, unique_kinds=e.unique_kinds)
            for e in entries
        ]
    )


@router.get("/collection/{login}")
@inject
async def collection(
    login: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
) -> PantsCollectionResponseSchema:
    """Коллекция: страница /pants/collection/<login> (публичная). Пользователь сайта без
    переда́ч в журнале получает пустую коллекцию, а не 404."""
    owner = await resolve_collection_owner(db, login)
    if owner is None:
        raise HTTPException(404, "Чаттер не найден")
    chatter_id = owner.twitch_id
    total, kinds = await pants.collection(chatter_id)
    stats = await pants.collection_stats(chatter_id)
    # С запасом: среди первых каналов могут быть без пользователя сайта (удалённый
    # аккаунт) — после фильтра строк всё равно должно быть COLLECTION_TOP_ROWS
    ranked = await pants.collection_channels(chatter_id, limit=COLLECTION_TOP_ROWS * 3)
    channels = (await _ranked_channels(db, ranked))[:COLLECTION_TOP_ROWS]
    targets = [_target_schema(t) for t in await pants.collection_targets(chatter_id)]
    return PantsCollectionResponseSchema(
        login=owner.login,
        display_name=owner.display_name,
        total=total,
        unique_kinds=len(kinds),
        unique_targets=stats.unique_targets,
        streamers_pants=stats.streamers_pants,
        channels_stolen=channels,
        targets=targets,
        kinds=[
            PantsCollectionKindSchema(
                color=k.style.color, adj=k.style.adj, noun=k.style.noun, title=k.style.title(), count=k.count
            )
            for k in kinds
        ],
    )


@router.get("/channels")
@inject
async def channels(
    db: Annotated[AsyncSession, Depends(get_db)],
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
    limit: Annotated[int, Query(ge=1, le=50)] = 30,
) -> PantsChannelsResponseSchema:
    stats = await pants.channels_stats(limit=limit)
    if not stats:
        return PantsChannelsResponseSchema(items=[])
    # channel_id в журнале — int; users.twitch_id — строка: конверсия в приложении
    ids = [str(s.channel_id) for s in stats]
    users = (await db.execute(sa.select(User).where(User.twitch_id.in_(ids)))).scalars().all()
    by_id = {user.twitch_id: user for user in users}
    items = [
        PantsChannelRowSchema(
            login=user.login_name,
            avatar_url=user.profile_image_url,
            total=s.total,
            month=s.last_30d,
        )
        for s in stats
        if (user := by_id.get(str(s.channel_id))) is not None
    ]
    return PantsChannelsResponseSchema(items=items)


@router.get("/me")
@inject
async def me(
    user: Annotated[User, Security(user_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
    channel: Annotated[str | None, Query()] = None,
) -> PantsMeResponseSchema:
    channel_id = int((await _resolve_channel(db, channel)).twitch_id) if channel else None
    chatter_id = int(user.twitch_id)
    won = await pants.me_recent(chatter_twitch_id=chatter_id, side="won", channel_id=channel_id, limit=10)
    lost = await pants.me_recent(chatter_twitch_id=chatter_id, side="lost", channel_id=channel_id, limit=10)
    self_wins = await pants.me_self_wins(chatter_twitch_id=chatter_id, channel_id=channel_id)
    return PantsMeResponseSchema(
        won=[_transfer_schema(t) for t in won],
        lost=[_transfer_schema(t) for t in lost],
        self_wins=self_wins,
    )


@router.get("/me/channels")
@inject
async def me_channels(
    user: Annotated[User, Security(user_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
) -> PantsMeChannelsResponseSchema:
    chatter_id = int(user.twitch_id)
    won_rows = await pants.me_top_channels(chatter_twitch_id=chatter_id, side="won")
    lost_rows = await pants.me_top_channels(chatter_twitch_id=chatter_id, side="lost")
    ids = {str(channel_id) for channel_id, _ in [*won_rows, *lost_rows]}
    users = (await db.execute(sa.select(User).where(User.twitch_id.in_(ids)))).scalars().all()
    by_id = {u.twitch_id: u for u in users}

    def _rows(rows: list[tuple[int, int]]) -> list[PantsMeChannelRowSchema]:
        return [
            PantsMeChannelRowSchema(
                login=by_id[str(channel_id)].login_name,
                avatar_url=by_id[str(channel_id)].profile_image_url,
                count=count,
            )
            for channel_id, count in rows
            if str(channel_id) in by_id
        ]

    return PantsMeChannelsResponseSchema(won=_rows(won_rows), lost=_rows(lost_rows))


def _transfer_schema(t) -> PantsTransferSchema:
    return PantsTransferSchema(
        target_login=t.target_login,
        target_display_name=t.target_display_name,
        winner_login=t.winner_login,
        winner_display_name=t.winner_display_name,
        style=t.style.title(),
        participants_count=t.participants_count,
        created_at=t.created_at,
    )
