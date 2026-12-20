import asyncio
from collections import Counter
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
from routers.security_helpers import verify_overlay_secret
from services import reward_eventsub
from services.cache import Cache
from services.sse_manager import SSEManager
from twitch.client.twitch import Twitch
from utils.enums import SSEChannel
from utils.observability import spawn_logged_task
from utils.water_overlay import is_water_enabled

router = APIRouter(prefix="/sse", tags=["SSE"])

# Интервал heartbeat-комментария `: ping\n\n` и таймаут чтения из очереди.
# Keep-alive держит соединение живым через прокси/роутеры и быстро детектит
# отвалившихся клиентов, а не ждёт следующего сообщения.
SSE_HEARTBEAT_S = 15

# Каналы, доступные только с overlay_secret владельца (проверка — _secret_channel_user).
# Остальные публичны, в том числе ai-sticker — намеренно: ссылки оверлея стикеров в OBS
# заведены без секрета, и сервер не может добавить секрет в уже сохранённую ссылку
# (docs/overlays.md, «SSE-инфраструктура»).
SECRET_CHANNELS = frozenset({SSEChannel.SLOVOTRON, SSEChannel.REWARD})

# Лимит одновременных SSE-соединений с одного адреса — от исчерпания очередей и
# дескрипторов потоком подключений. ОБС с десятком оверлеев в предел не упирается.
# Лимит мягкий: проверка идёт до connect(), инкремент — после, поэтому одновременные
# подключения с одного адреса могут кратковременно превысить предел.
SSE_MAX_CONNECTIONS_PER_IP = 100
_active_by_ip: Counter[str] = Counter()


def _forwarded_client_ip(request: Request) -> str | None:
    """Адрес клиента за прокси — последний ``X-Forwarded-For`` (его дописывает прокси,
    подделать нельзя). Без заголовка адреса нет: peer — сам прокси, и лимит по нему
    собрал бы всех клиентов в одну корзину, поэтому лимит не применяется.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if not forwarded:
        return None
    return forwarded.split(",")[-1].strip() or None


def _ip_slot(request: Request) -> str | None:
    """Адрес клиента, если он известен и не исчерпал лимит; сверх лимита — 429."""
    ip = _forwarded_client_ip(request)
    if ip is not None and _active_by_ip[ip] >= SSE_MAX_CONNECTIONS_PER_IP:
        raise HTTPException(429, "Too many SSE connections")
    return ip


def _release_ip_slot(ip: str | None) -> None:
    """Освободить слот адреса. Повторный вызов для того же адреса счётчик в минус
    не уводит: отрицательный счётчик давал бы адресу лишний слот до перезапуска."""
    if ip is None:
        return
    remaining = _active_by_ip.pop(ip, 0) - 1
    if remaining > 0:
        _active_by_ip[ip] = remaining


async def _secret_channel_user(db: AsyncSession, user_id: int, secret: UUID | None, channel: SSEChannel) -> User | None:
    """Проверка overlay_secret для закрытых каналов.

    Возвращает пользователя канала (``None`` — канал без секрета). Закрыты ``slovotron``
    (в событии уходит загаданное слово) и ``reward`` — выкупы наград, только каналам
    приватного оверлея «Вода».
    """
    if channel not in SECRET_CHANNELS:
        return None
    # Без секрета отказываем сразу, не ходя в базу.
    if secret is None:
        raise HTTPException(401, "No secret provided")
    user: User | None = (await db.execute(sa.select(User).where(User.twitch_id == str(user_id)))).scalar_one_or_none()
    if not user or (channel == SSEChannel.REWARD and not is_water_enabled(user.login_name)):
        raise HTTPException(404, "User not found")
    await verify_overlay_secret(db, user, secret)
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

    # Лимит с одного адреса проверяем до connect(): лишнее соединение не занимает
    # очередь в SSEManager. Слот адреса живёт столько же, сколько соединение.
    client_ip = _ip_slot(request)
    conn = await ssem.connect(user_id, channel, filter_pattern=filter_pattern)
    if client_ip is not None:
        _active_by_ip[client_ip] += 1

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
            #
            # Разрыв клиента — это отмена задачи ответа (uvicorn отдаёт ASGI spec_version 2.1,
            # disconnect ловит anyio task group), а anyio повторяет отмену на каждой итерации
            # цикла. Простой await здесь обрывался бы на первом suspend внутри disconnect —
            # это запись грейс-ключа в Redis, когда уходит последний клиент канала, — и всё
            # после него не выполнялось: слот адреса протекал (после SSE_MAX_CONNECTIONS_PER_IP
            # разрывов оверлеи получали 429 до перезапуска), грейс-ключ не записывался.
            # Поэтому disconnect — отдельная задача: отмену ответа она не наследует.
            cleanup = spawn_logged_task(
                ssem.disconnect(user_id, channel, conn),
                name=f"sse_disconnect:{user_id}:{channel.value}",
            )
            try:
                # Спокойное закрытие — дожидаемся очистки. При отмене shield поднимает
                # CancelledError сразу, а задача заканчивает сама; исходная отмена всплывёт
                # после finally.
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                pass
            finally:
                _release_ip_slot(client_ip)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
