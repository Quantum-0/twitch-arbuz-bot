import asyncio
from collections.abc import AsyncGenerator
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import StreamingResponse

from container import Container
from database.models import User
from dependencies import get_db
from services import reward_eventsub
from services.cache import Cache
from services.sse_manager import SSEManager
from twitch.client.twitch import Twitch
from utils.enums import SSEChannel
from utils.overlay_secret import ensure_overlay_secret
from utils.water_overlay import is_water_enabled

router = APIRouter(prefix="/sse", tags=["SSE"])

# Интервал heartbeat-комментария `: ping\n\n` и таймаут чтения из очереди.
# Keep-alive держит соединение живым через прокси/роутеры и быстро детектит
# отвалившихся клиентов, а не ждёт следующего сообщения.
SSE_HEARTBEAT_S = 15

# Каналы, доступные только с overlay_secret владельца (проверка — _secret_channel_user).
SECRET_CHANNELS = frozenset({SSEChannel.SLOVOTRON, SSEChannel.REWARD})


async def _secret_channel_user(db: AsyncSession, user_id: int, secret: UUID | None, channel: SSEChannel) -> User | None:
    """Каналы с проверкой overlay_secret: slovotron и reward.

    Возвращает пользователя канала (``None`` — канал без секрета). Канал reward
    отдаёт выкупы наград и держит подписку EventSub «на все награды»
    (docs/overlays.md) — он доступен только каналам из списка приватного оверлея."""
    if channel not in SECRET_CHANNELS:
        return None
    if secret is None:
        raise HTTPException(401, "No secret provided")
    user: User = (
        await db.execute(  # type: ignore
            sa.select(User).where(User.twitch_id == str(user_id))
        )
    ).scalar_one_or_none()
    if not user or (channel == SSEChannel.REWARD and not is_water_enabled(user.login_name)):
        raise HTTPException(404, "User not found")
    if secret != await ensure_overlay_secret(db, user):
        raise HTTPException(403, "Invalid secret")
    return user


@router.get("/{user_id}/{channel}", response_class=StreamingResponse)
@inject
async def sse(
    user_id: int,
    channel: SSEChannel,
    request: Request,
    ssem: Annotated[SSEManager, Depends(Provide[Container.sse_manager])],
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    secret: Annotated[UUID | None, Query()] = None,
    filter_pattern: Annotated[str | None, Query(max_length=500, alias="filter")] = None,
):
    secret_user = await _secret_channel_user(db, user_id, secret, channel)
    conn = await ssem.connect(user_id, channel, filter_pattern=filter_pattern)

    # Канал reward: подключение оверлея держит подписку «на все награды»
    # (services/reward_eventsub.py) — она создаётся здесь и продлевается в цикле.
    reward_twitch_id: str | None = None
    if channel == SSEChannel.REWARD and secret_user is not None:
        reward_twitch_id = secret_user.twitch_id
        await reward_eventsub.attach(cache, twitch, reward_twitch_id)

    def sse_format(data: str) -> str:
        return "".join(f"data: {line}\n" for line in data.splitlines()) + "\n"

    async def event_generator() -> AsyncGenerator[str, None]:
        # Просим браузер реконнектиться через 1с (дефолт ~3с) — меньше шансов
        # попасть в окно между дисконнектом и новым connect().
        ticks = 0
        try:
            yield "retry: 1000\n\n"
            while True:
                if await request.is_disconnected():
                    break

                try:
                    data = await asyncio.wait_for(conn.queue.get(), timeout=SSE_HEARTBEAT_S)
                    yield sse_format(data)
                except TimeoutError:
                    # SSE-комментарий-keepalive: не создаёт события у клиента,
                    # но держит TCP-соединение живым и сбрасывает idle-таймауты прокси.
                    # Подписку канала reward продлеваем до отправки: каждый ping — один тик.
                    ticks += 1
                    if reward_twitch_id is not None:
                        await reward_eventsub.on_heartbeat_tick(cache, twitch, reward_twitch_id, ticks)
                    yield ": ping\n\n"
        finally:
            # Действует и для обрыва сразу после первого yield: «зависшее» в памяти
            # соединение навсегда считало бы канал живым.
            await ssem.disconnect(user_id, channel, conn)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "Access-Control-Allow-Origin": "http://0.0.0.0:8000",
            "Access-Control-Allow-Credentials": "true",
        },
    )
