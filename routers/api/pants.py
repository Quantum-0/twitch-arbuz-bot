"""Публичное API рейтингов трусов (страницы /pants и /pants/<канал>).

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
from services.pants import PantsService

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


def _since(period: PeriodType) -> datetime | None:
    if period == "month":
        return datetime.utcnow() - timedelta(days=30)
    if period == "90d":
        return datetime.utcnow() - timedelta(days=90)
    return None


async def _resolve_channel(db: AsyncSession, login: str) -> User:
    channel = (await db.execute(sa.select(User).where(User.login_name == login.lower()))).scalar_one_or_none()
    if channel is None:
        raise HTTPException(404, "Канал не найден")
    return channel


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
