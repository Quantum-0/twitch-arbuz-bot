import logging

from fastapi import Header, HTTPException, Request, Security
from pydantic import BaseModel, ValidationError
from redis.exceptions import RedisError

from routers.security_helpers import verify_eventsub_signature
from schemas.api import StatsType
from schemas.twitch import (
    ChatMessageSchema,
    EventSubRevocationSchema,
    FollowWebhookSchema,
    PointRewardRedemptionWebhookSchema,
    RaidWebhookSchema,
    StreamOfflineSchema,
    StreamOnlineSchema,
    SubscribeWebhookSchema,
    SubscriptionMessageWebhookSchema,
    TwitchChallengeSchema,
)
from services.cache import Cache
from services.live_metrics import live_metrics

logger = logging.getLogger(__name__)


async def enforce_rate_limit(cache: Cache, key: str, *, limit: int, window_s: int) -> bool:
    """Лимит с отказом при сбое Redis: True — не превышен, False — превышен.

    Ответ на превышение — у вызывающего: 429 либо мягкий ``{"status": "rate_limited"}``
    с 200 для оверлеев OBS. Сбой Redis (любая ``RedisError``: обрыв, таймаут) — 503:
    запрос не пропускаем, лимит нужен именно тогда, когда Redis барахлит. Ошибка не
    от Redis (баг в кэше) остаётся 500 — она не маскируется под недоступный сервис.
    """
    try:
        return await cache.check_rate_limit(key, limit, window_s)
    except RedisError:
        raise HTTPException(status_code=503, detail="Сервис временно недоступен, попробуйте позже") from None


# 👇 маппинг типов события -> схема
SCHEMA_BY_TYPE: dict[str, type[BaseModel]] = {
    "channel.raid": RaidWebhookSchema,
    "channel.channel_points_custom_reward_redemption.add": PointRewardRedemptionWebhookSchema,
    "webhook_callback_verification": TwitchChallengeSchema,
    "channel.chat.message": ChatMessageSchema,
    "stream.online": StreamOnlineSchema,
    "stream.offline": StreamOfflineSchema,
    "channel.follow": FollowWebhookSchema,
    "channel.subscribe": SubscribeWebhookSchema,
    "channel.subscription.message": SubscriptionMessageWebhookSchema,
}


async def parse_eventsub_payload(
    request: Request,
    eventsub_subscription_type: str = Header(..., alias="Twitch-Eventsub-Subscription-Type"),
    eventsub_message_type: str = Security(verify_eventsub_signature),
) -> (
    PointRewardRedemptionWebhookSchema
    | RaidWebhookSchema
    | TwitchChallengeSchema
    | EventSubRevocationSchema
    | ChatMessageSchema
    | StreamOnlineSchema
    | StreamOfflineSchema
    | FollowWebhookSchema
    | SubscribeWebhookSchema
    | SubscriptionMessageWebhookSchema
):
    """
    Reusable dependency that parses the incoming EventSub payload and returns the appropriate schema.
    """
    # Live-метрика eventsub_events (subtype — subscription type): считаем ВСЕ
    # доставки Twitch (включая невалидные/неизвестные типы) — честный «вход».
    live_metrics().bump(StatsType.EVENTSUB_EVENTS, eventsub_subscription_type)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from None
    if not isinstance(body, dict):
        # Схема собирается из полей объекта. Список или скаляр без этой проверки роняли
        # разбор в 500 — а трейсбек уносит тело вебхука в GlitchTip локальными переменными.
        logger.warning("EventSub payload is not a JSON object: %s", type(body).__name__)
        raise HTTPException(status_code=400, detail="EventSub payload must be a JSON object")

    # Сначала диспетчеризуем по message type: revocation и verification приходят
    # с типом подписки обычного события, но без поля event.
    if eventsub_message_type == "webhook_callback_verification":
        schema_cls: type[BaseModel] | None = TwitchChallengeSchema
    elif eventsub_message_type == "revocation":
        schema_cls = EventSubRevocationSchema
    else:
        schema_cls = SCHEMA_BY_TYPE.get(eventsub_subscription_type)

    if not schema_cls:
        logger.warning("Determine schema %s by eventsub_subscription_type: %s", schema_cls, eventsub_subscription_type)
        # Тело вебхука в лог не пишем — в нём тексты сообщений чата. Для разбора
        # неизвестного типа хватает состава ключей.
        logger.debug("Unknown EventSub payload keys: %s", sorted(body))
        raise HTTPException(
            status_code=400,
            detail=f"Unknown EventSub message type: {eventsub_subscription_type}",
        )

    try:
        return schema_cls(**body)  # type: ignore[return-value]
    except ValidationError as exc:
        # Без exc_info — исключение из правила «error внутри except → exc_info»
        # (AGENTS.md, «Логирование»): трейсбек унёс бы тело вебхука в GlitchTip
        # локальными переменными фреймов (наше ``body`` и данные внутри pydantic),
        # а в теле — тексты сообщений чата. Место ошибки известно и так; из самого
        # ``errors`` берём только loc/type/msg — во ``input`` лежит провалившееся значение.
        errors = [{"loc": err["loc"], "type": err["type"], "msg": err["msg"]} for err in exc.errors()]
        logger.error("EventSub payload validation failed: schema=%s errors=%s", schema_cls.__name__, errors)
        raise HTTPException(status_code=422, detail=errors) from exc
