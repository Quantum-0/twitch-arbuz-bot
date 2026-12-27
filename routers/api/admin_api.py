import logging
import re
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Annotated, Any

import sqlalchemy as sa
from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, HTTPException, Query, Security
from redis import asyncio as aioredis
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from container import Container
from database.models import BalanceOperation, User
from dependencies import get_db
from routers.security_helpers import admin_auth, staff_auth, user_auth
from schemas.api import (
    AdminBalanceResponseSchema,
    AdminBoosterCreateSchema,
    AdminBoosterSchema,
    AdminBoosterUpdateSchema,
    AdminBoosterUserSchema,
    AdminCacheGroupSchema,
    AdminCacheResetRequestSchema,
    AdminCacheResetResponseSchema,
    AdminCacheResetResultSchema,
    AdminCacheStatsResponseSchema,
    AdminDepositRequestSchema,
    AdminDepositResponseSchema,
    AdminRiotKeyRequestSchema,
    BoolResponseSchema,
    FlowVizResponseSchema,
    HealthcheckResponseSchema,
)
from schemas.enums import BalanceOperationAction, BalanceOperationType
from services import cache_reset
from services.boosty import BoosterAlreadyExistsError, BoosterUserNotFoundError, BoosterView, BoostyService
from services.healthcheck import run_healthchecks
from services.live_metrics import live_metrics
from services.mqtt import MQTTClient
from services.redis_state_manager import RedisStateManager
from services.riot import RiotKeyStatus, RiotService
from services.sse_manager import SSEManager
from services.statistics import StatisticsService
from twitch.chat.bot import ChatBot
from twitch.client.twitch import Twitch
from utils.misc import mask_secret

router = APIRouter(prefix="/admin", tags=["Admin API"])
logger = logging.getLogger(__name__)

MAX_BALANCE = Decimal("1000.00")
MAX_DEPOSIT_PER_CALL = Decimal("500.00")
# development/personal/production ключи начинаются с RGAPI-; остальное не проверяем,
# чтобы смена формата у Riot не заблокировала карточку /admin.
RIOT_KEY_RE = re.compile(r"^RGAPI-[A-Za-z0-9-]{16,80}$")


@router.get("/balance")
async def get_balance(
    db: Annotated[AsyncSession, Depends(get_db)],
    _: Annotated[None, Security(admin_auth)],
    twitch_login: Annotated[str, Query(..., description="Twitch login стримера")],
) -> AdminBalanceResponseSchema:
    user = await db.scalar(sa.select(User).where(User.login_name == twitch_login))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return AdminBalanceResponseSchema(
        twitch_login=user.login_name,
        total_deposited=user.total_deposited,
        total_spent=user.total_spent,
        balance=user.balance,
    )


@router.post("/balance/deposit")
async def deposit_balance(
    db: Annotated[AsyncSession, Depends(get_db)],
    _: Annotated[None, Security(admin_auth)],
    data: AdminDepositRequestSchema,
) -> AdminDepositResponseSchema:
    user = await db.scalar(sa.select(User).where(User.login_name == data.twitch_login).with_for_update())
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    deposited = min(data.amount, MAX_DEPOSIT_PER_CALL, MAX_BALANCE - user.balance)
    if deposited <= 0:
        return AdminDepositResponseSchema(twitch_login=user.login_name, deposited=Decimal("0.00"), balance=user.balance)

    # Читаем атрибуты ДО update: session.execute(update) экспайрит instance в
    # identity map, и повторное обращение к user.* стало бы синхронным
    # lazy-load'ом (MissingGreenlet в async).
    new_balance = user.balance + deposited
    user_twitch_id = user.twitch_id
    await db.execute(sa.update(User).values(total_deposited=User.total_deposited + deposited).where(User.id == user.id))
    db.add(
        BalanceOperation(
            twitch_id=user_twitch_id,
            type=BalanceOperationType.DEPOSIT,
            action=BalanceOperationAction.ADMIN_DEPOSIT,
            amount=deposited,
            balance_after=new_balance,
            details={"admin": settings.app.admin_api_login},
        )
    )
    await db.commit()
    await db.refresh(user)
    return AdminDepositResponseSchema(twitch_login=user.login_name, deposited=deposited, balance=user.balance)


@router.post("/add_to_beta_test")
async def update_settings(
    db: Annotated[AsyncSession, Depends(get_db)],
    _: Annotated[None, Security(admin_auth)],
    __: Annotated[None, Security(user_auth)],
    twitch_login: Annotated[str, Query(...)],
):
    q = sa.update(User).values(in_beta_test=True).where(User.login_name == twitch_login)
    res = await db.execute(q)
    await db.commit()
    return {"success": res.rowcount}  # type: ignore[attr-defined]


@router.post("/send_message")
@inject
async def send_message(
    db: Annotated[AsyncSession, Depends(get_db)],
    chat_bot: Annotated[ChatBot, Depends(Provide[Container.chat_bot])],
    _: Annotated[None, Security(admin_auth)],
    channel: Annotated[str, Query(...)],
    message: Annotated[str, Query(...)],
):
    q = sa.select(User).where(User.login_name == channel)
    res: User | None = await db.scalar(q)
    if not res:
        raise HTTPException(status_code=404, detail="User not found")

    await chat_bot.send_message(res, message)


@router.get("/cache/stats")
@inject
async def cache_stats(
    redis: Annotated[Redis, Depends(Provide[Container.redis])],
    state_manager: Annotated[RedisStateManager, Depends(Provide[Container.state_manager])],
    chat_bot: Annotated[ChatBot, Depends(Provide[Container.chat_bot])],
    _: Annotated[None, Security(admin_auth)],
    __: Annotated[None, Security(user_auth)],
    channel: Annotated[str | None, Query(pattern=r"^[a-zA-Z0-9_]{1,64}$")] = None,
    user: Annotated[str | None, Query(pattern=r"^[a-zA-Z0-9_]{1,64}$")] = None,
) -> AdminCacheStatsResponseSchema:
    """Сколько записей лежит в каждой сбрасываемой группе (счётчики на /admin, docs/redis.md).

    ``channel``/``user`` — области стейта: для них считаются группы «по каналу» и
    «по пользователю». Ничего не меняет.
    """
    try:
        stats = await cache_reset.get_stats(
            redis,
            state_manager,
            chat_bot,
            channel=channel.lower() if channel else None,
            user=user.lower() if user else None,
        )
    except aioredis.RedisError as e:
        raise _cache_unavailable(e) from e
    return AdminCacheStatsResponseSchema(
        groups=[
            AdminCacheGroupSchema(
                id=group.id, title=group.title, count=stats.counts[group.id], needs_scope=group.needs_scope
            )
            for group in cache_reset.GROUPS
        ],
        other_keys=stats.other,
        total_keys=stats.total,
    )


@router.post("/cache/reset")
@inject
async def cache_reset_selected(
    redis: Annotated[Redis, Depends(Provide[Container.redis])],
    state_manager: Annotated[RedisStateManager, Depends(Provide[Container.state_manager])],
    chat_bot: Annotated[ChatBot, Depends(Provide[Container.chat_bot])],
    _: Annotated[None, Security(admin_auth)],
    __: Annotated[None, Security(user_auth)],
    data: AdminCacheResetRequestSchema,
) -> AdminCacheResetResponseSchema:
    """Сбросить выбранные группы кэша/стейта (кнопка на /admin, docs/redis.md).

    Деструктивная операция — двойная авторизация, как у ``add_to_beta_test``.
    Группе «стейт по каналу»/«по пользователю» нужна своя область: без неё 400,
    до любого удаления.
    """
    channel = data.channel.lower() if data.channel else None
    user = data.user.lower() if data.user else None
    missing = cache_reset.missing_scope(data.groups, channel=channel, user=user)
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Для группы «{missing}» укажите логин канала или twitch ID/логин пользователя.",
        )
    try:
        results = await cache_reset.reset(redis, state_manager, chat_bot, data.groups, channel=channel, user=user)
    except aioredis.RedisError as e:
        raise _cache_unavailable(e) from e
    items = [
        AdminCacheResetResultSchema(id=r.id, title=cache_reset.GROUPS_BY_ID[r.id].title, deleted=r.deleted)
        for r in results
    ]
    return AdminCacheResetResponseSchema(
        title="Кэш сброшен",
        message=" · ".join(f"{item.title}: {item.deleted}" for item in items),
        results=items,
        total=sum(item.deleted for item in items),
    )


def _cache_unavailable(error: Exception) -> HTTPException:
    logger.error("Admin cache reset: Redis unavailable: %s", error)
    return HTTPException(status_code=503, detail="Redis недоступен, попробуйте позже")


# --- Ключ Riot Games API на лету (карточка /admin, docs/riot-service.md) ---


def _riot_key_payload(status: RiotKeyStatus, **extra: Any) -> dict[str, Any]:
    """Статус ключа для фронтенда: сам ключ не отдаётся, только маска.

    ``rejected`` — чем Riot отклоняет ключ прямо сейчас (пусто — принимается);
    ``warning`` — последний ответ 403 за час, если был.
    """
    return {
        "source": status.source,
        "masked": status.masked,
        "updated_at": status.updated_at.strftime("%d.%m.%Y %H:%M UTC") if status.updated_at else None,
        "rejected": list(status.rejected),
        "warning": status.warning,
        **extra,
    }


@router.get("/riot/key")
@inject
async def get_riot_key(
    riot: Annotated[RiotService, Depends(Provide[Container.riot])],
    _: Annotated[None, Security(admin_auth)],
    __: Annotated[None, Security(user_auth)],
) -> dict[str, Any]:
    return _riot_key_payload(await riot.key_status())


@router.post("/riot/key")
@inject
async def set_riot_key(
    riot: Annotated[RiotService, Depends(Provide[Container.riot])],
    _: Annotated[None, Security(admin_auth)],
    __: Annotated[None, Security(user_auth)],
    data: AdminRiotKeyRequestSchema,
) -> dict[str, Any]:
    """Проверить ключ живым запросом к Riot и сохранить — действует сразу, без перезапуска."""
    key = data.api_key.strip()
    if not RIOT_KEY_RE.fullmatch(key):
        raise HTTPException(status_code=400, detail="Это не похоже на ключ Riot: ожидается «RGAPI-…».")
    check = await riot.verify_api_key(key)
    if not check.ok:
        status = f"{check.status}: " if check.status else ""
        raise HTTPException(status_code=400, detail=f"Riot отклонил ключ ({status}{check.message or 'нет ответа'}).")
    try:
        updated_at = await riot.set_runtime_key(key)
    except Exception:
        # В локальных переменных этого фрейма лежит ключ: в GlitchTip он уходит вычищенным (before_send в main.py).
        logger.exception("Riot: не удалось сохранить ручной ключ")
        raise HTTPException(status_code=503, detail="Не удалось сохранить ключ: Redis недоступен.") from None
    return _riot_key_payload(
        RiotKeyStatus("override", mask_secret(key), updated_at),
        app_rate_limit=check.app_rate_limit,
    )


@router.delete("/riot/key")
@inject
async def delete_riot_key(
    riot: Annotated[RiotService, Depends(Provide[Container.riot])],
    _: Annotated[None, Security(admin_auth)],
    __: Annotated[None, Security(user_auth)],
) -> dict[str, Any]:
    """Убрать ручной ключ: сервис снова берёт ключ из окружения."""
    try:
        await riot.clear_runtime_key()
    except Exception:
        logger.exception("Riot: не удалось удалить ручной ключ")
        raise HTTPException(status_code=503, detail="Не удалось удалить ключ: Redis недоступен.") from None
    return _riot_key_payload(await riot.key_status())


# --- Реестр бустеров Boosty (страница /admin/boosters, docs/boosty.md) ---


def _to_booster(view: BoosterView) -> AdminBoosterSchema:
    return AdminBoosterSchema(
        user_id=view.user_id,
        user=AdminBoosterUserSchema(
            login=view.user.login, twitch_id=view.user.twitch_id, avatar_url=view.user.avatar_url
        ),
        boosty_name=view.boosty_name,
        is_subscribed=view.is_subscribed,
        water_bundle=view.water_bundle,
        note=view.note,
        created_at=view.created_at,
        updated_at=view.updated_at,
    )


@router.get("/boosters")
@inject
async def list_boosters(
    boosty: Annotated[BoostyService, Depends(Provide[Container.boosty])],
    _: Annotated[None, Security(admin_auth)],
) -> list[AdminBoosterSchema]:
    """Реестр бустеров Boosty — свежие изменения сверху (таблица /admin/boosters)."""
    return [_to_booster(view) for view in await boosty.list()]


@router.post("/boosters")
@inject
async def create_booster(
    boosty: Annotated[BoostyService, Depends(Provide[Container.boosty])],
    _: Annotated[None, Security(admin_auth)],
    data: AdminBoosterCreateSchema,
) -> AdminBoosterSchema:
    """Добавить пользователя сайта в реестр: нет такого логина — 404, строка уже есть — 409."""
    try:
        view = await boosty.create(
            data.twitch_login,
            boosty_name=data.boosty_name,
            is_subscribed=data.is_subscribed,
            water_bundle=data.water_bundle,
            note=data.note,
        )
    except BoosterUserNotFoundError:
        raise HTTPException(status_code=404, detail="Пользователь сайта с таким логином не найден") from None
    except BoosterAlreadyExistsError:
        raise HTTPException(status_code=409, detail="Пользователь уже есть в реестре") from None
    return _to_booster(view)


@router.post("/boosters/{user_id}")
@inject
async def update_booster(
    user_id: int,
    boosty: Annotated[BoostyService, Depends(Provide[Container.boosty])],
    _: Annotated[None, Security(admin_auth)],
    data: AdminBoosterUpdateSchema,
) -> AdminBoosterSchema:
    """Правка переданных полей: тумблер шлёт один флаг, ``null`` у ника и комментария очищает поле."""
    view = await boosty.update(user_id, data.model_dump(exclude_unset=True))
    if view is None:
        raise HTTPException(status_code=404, detail="Booster not found")
    return _to_booster(view)


@router.delete("/boosters/{user_id}")
@inject
async def delete_booster(
    user_id: int,
    boosty: Annotated[BoostyService, Depends(Provide[Container.boosty])],
    _: Annotated[None, Security(admin_auth)],
) -> BoolResponseSchema:
    """Удалить строку реестра — пользователь перестаёт быть бустером."""
    if not await boosty.delete(user_id):
        raise HTTPException(status_code=404, detail="Booster not found")
    return BoolResponseSchema(result=True)


@router.get("/healthcheck")
@inject
async def healthcheck(
    db_session_factory: Annotated[Callable[[], AsyncSession], Depends(Provide[Container.db_session_factory])],
    redis: Annotated[Redis, Depends(Provide[Container.redis])],
    mqtt: Annotated[MQTTClient, Depends(Provide[Container.mqtt])],
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    _: Annotated[User, Security(staff_auth)],
) -> HealthcheckResponseSchema:
    """Статус связанных сервисов (DB / Redis / MQTT / TTS / Telegram / Twitch).

    Для status card на странице /server. Доступ — модераторам/админам (staff_auth,
    сессионная авторизация, как у самой страницы; остальные ручки /api/admin
    используют HTTP Basic и остаются для внешних скриптов).
    """
    return await run_healthchecks(
        db_session_factory=db_session_factory,
        redis=redis,
        mqtt=mqtt,
        twitch=twitch,
    )


@router.get("/flowviz")
@inject
async def flowviz_rates(
    statistics: Annotated[StatisticsService, Depends(Provide[Container.statistics])],
    sse_manager: Annotated[SSEManager, Depends(Provide[Container.sse_manager])],
    _: Annotated[User, Security(staff_auth)],
) -> FlowVizResponseSchema:
    """Снимок live-скоростей для карты потоков /flowviz (поллинг раз в 1 с).

    Доступ — модераторам (staff_auth, как у самой страницы /flowviz).
    Скорости считаются in-memory LiveRegistry (дифф сэмплов ~2 с), SSE-снапшот
    и активные каналы — мгновенные значения.
    """
    flat = live_metrics().rates()
    rates: dict[str, dict[str, float]] = {}
    for (type_, subtype), rate in flat.items():
        rates.setdefault(type_, {})[subtype] = round(rate, 2)
    sse = await sse_manager.snapshot()
    active_channels = await statistics.count_active_channels()
    return FlowVizResponseSchema(ts=time.time(), rates=rates, sse=sse, active_channels=active_channels)


@router.get("/eventsub/subscriptions")
@inject
async def get_eventsub_subscriptions(
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    _: Annotated[None, Security(admin_auth)],
) -> dict:
    """Получить все EventSub-подписки сервиса с их cost.

    Возвращает список всех подписок (id, type, status, condition, cost, created_at)
    и сводку: total_count, total_cost, cost_by_type.
    """
    subscriptions = await twitch.get_subscriptions()

    items = [
        {
            "id": sub.id,
            "type": sub.type,
            "version": sub.version,
            "status": sub.status,
            "condition": sub.condition,
            "cost": sub.cost,
            "created_at": sub.created_at.isoformat() if sub.created_at else None,
        }
        for sub in subscriptions
    ]

    cost_by_type: dict[str, int] = {}
    for sub in subscriptions:
        cost_by_type[sub.type] = cost_by_type.get(sub.type, 0) + sub.cost

    return {
        "total_count": len(subscriptions),
        "total_cost": sum(sub.cost for sub in subscriptions),
        "cost_by_type": cost_by_type,
        "subscriptions": items,
    }
