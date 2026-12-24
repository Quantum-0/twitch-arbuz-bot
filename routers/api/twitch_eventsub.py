import logging.config
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from uuid import UUID

from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, Path
from starlette.responses import PlainTextResponse, Response

from config import settings
from container import Container
from routers.helpers import parse_eventsub_payload
from schemas.api import BaseErrorSchema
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
from services.eventsub.dispatcher import EventSubDispatcher
from services.mqtt import MQTTClient
from services.stream_notifications import StreamNotificationsService
from twitch.chat.bot import ChatBot
from utils.observability import spawn_logged_task

router = APIRouter(prefix="/twitch")

logger = logging.getLogger(__name__)

# Дедуп доставок наград по id выкупа: Twitch доставляет события «хотя бы один раз»
# (повторяет при таймауте ответа), а при подписке «на все награды»
# (services/reward_eventsub.py) выкупы TTS/стикеров/мемкоинов приходят сразу от
# двух подписок — без дедупа каждая награда обработалась бы дважды.
REDEMPTION_DEDUP_TTL_S = 60 * 60

# Запасной дедуп в памяти процесса на время, пока Redis недоступен (Cache.set_str_nx при
# ошибке бросает — дубль выкупа означал бы повторную обработку). Сервис однопроцессный: обе
# доставки выкупа приходят в один процесс, поэтому его хватает. id выкупа → момент (monotonic),
# до которого он «в работе».
_local_claims: dict[str, float] = {}
_LOCAL_CLAIMS_PRUNE_AT = 1024


def _claim_locally(redemption_id: str) -> bool:
    """True — выкуп впервые, False — уже в работе. Истёкшие записи чистятся по мере накопления."""
    now = time.monotonic()
    if len(_local_claims) >= _LOCAL_CLAIMS_PRUNE_AT:
        for key, expires_at in list(_local_claims.items()):
            if expires_at <= now:
                del _local_claims[key]
    if _local_claims.get(redemption_id, 0.0) > now:
        return False
    _local_claims[redemption_id] = now + REDEMPTION_DEDUP_TTL_S
    return True


def _claim_local(redemption_id: UUID) -> Callable[[], Awaitable[None]] | None:
    """Слот в памяти процесса (Redis недоступен)."""
    if not _claim_locally(str(redemption_id)):
        return None

    async def release() -> None:
        _local_claims.pop(str(redemption_id), None)

    return release


async def _claim_delivery(cache: Cache, redemption_id: UUID) -> Callable[[], Awaitable[None]] | None:
    """Занять слот доставки выкупа.

    None — доставка уже была (дубль). Иначе — функция, откатывающая слот, если доставка
    не принята: повтор от Twitch не должен потеряться как «дубликат».
    """
    dedup_key = f"reward_redemption:{redemption_id}"
    try:
        claimed = await cache.set_str_nx(dedup_key, "1", ttl=REDEMPTION_DEDUP_TTL_S)
    except Exception:
        logger.warning("Redis недоступен: дедуп доставок наград ведётся в памяти процесса", exc_info=True)
        return _claim_local(redemption_id)

    if not claimed:
        return None

    async def release() -> None:
        await cache.delete(dedup_key)

    return release


async def _handle_revocation(payload: EventSubRevocationSchema, service: EventSubDispatcher) -> None:
    logger.debug("Handling eventsub revocation")
    await service.handle_revocation(payload)


# Обработчики событий канала (follow / sub / resub / raid / выкуп награды) запускаются
# в фоне: ответ 204 не ждёт обработки, упавшая задача логируется (spawn_logged_task).
# Отказ подписки (revocation) ожидается — см. _handle_revocation.


async def _handle_follow(payload: FollowWebhookSchema, service: EventSubDispatcher) -> None:
    logger.debug("Handling follow")
    spawn_logged_task(service.handle_follow(payload), name=f"eventsub:follow:{payload.event.broadcaster_user_id}")


async def _handle_subscribe(payload: SubscribeWebhookSchema, service: EventSubDispatcher) -> None:
    logger.debug("Handling subscribe")
    spawn_logged_task(service.handle_subscribe(payload), name=f"eventsub:subscribe:{payload.event.broadcaster_user_id}")


async def _handle_subscription_message(payload: SubscriptionMessageWebhookSchema, service: EventSubDispatcher) -> None:
    logger.debug("Handling subscription message")
    spawn_logged_task(
        service.handle_subscription_message(payload),
        name=f"eventsub:resub:{payload.event.broadcaster_user_id}",
    )


_SERVICE_HANDLERS: dict[type, Callable[[Any, EventSubDispatcher], Awaitable[None]]] = {
    EventSubRevocationSchema: _handle_revocation,
    FollowWebhookSchema: _handle_follow,
    SubscribeWebhookSchema: _handle_subscribe,
    SubscriptionMessageWebhookSchema: _handle_subscription_message,
}


async def _handle_reward_redemption(
    payload: PointRewardRedemptionWebhookSchema,
    mqtt: MQTTClient,
    service: EventSubDispatcher,
    cache: Cache,
) -> None:
    logger.debug("Handling reward redemption")
    release = await _claim_delivery(cache, payload.event.redemption_id)
    if release is None:
        logger.debug("Duplicate reward redemption delivery skipped: %s", payload.event.redemption_id)
        return
    try:
        await mqtt.publish(f"twitch/{payload.subscription.condition.broadcaster_user_id}/reward-redemption", payload)
        if settings.app.direct_handle_rewards:
            # Обработчик награды не идемпотентен (генерация стикера стоит денег), поэтому
            # слот дедупа не освобождается по его падению: повтор от Twitch пропускается.
            spawn_logged_task(
                service.handle_reward_redemption(payload), name=f"eventsub:reward:{payload.event.redemption_id}"
            )
    except Exception:
        # Доставка не принята и Twitch её ретраит: слот откатываем, чтобы повтор не потерялся
        # как «дубликат». (MQTTClient.publish глотает ошибки — сюда попадают только
        # непредвиденные исключения публикации.)
        await release()
        raise


async def _handle_raid(payload: RaidWebhookSchema, mqtt: MQTTClient, service: EventSubDispatcher) -> None:
    logger.debug("Handling raid")
    spawn_logged_task(service.handle_raid(payload), name=f"eventsub:raid:{payload.event.to_broadcaster_user_id}")
    await mqtt.publish(f"twitch/{payload.subscription.condition.to_broadcaster_user_id}/raid", payload)


async def _handle_chat_message(payload: ChatMessageSchema, chat_bot: ChatBot, mqtt: MQTTClient) -> None:
    logger.debug("Handling message webhook")
    if settings.app.direct_handle_messages:
        spawn_logged_task(
            chat_bot.on_message(payload.event),
            name=f"chat_on_message:{payload.subscription.condition.broadcaster_user_id}",
        )
    await mqtt.publish(f"twitch/{payload.subscription.condition.broadcaster_user_id}/message", payload.event)


@router.post(
    "/eventsub/{streamer_id}",
    status_code=204,
    responses={
        200: {
            "description": "Challenge response with text/plain",
            "content": {"text/plain": {"example": "p7q9384u5y9834u5"}},
        },
        204: {"description": "Successful handling message"},
        400: {
            "description": "Invalid JSON body or Unknown EventSub message type",
            "model": BaseErrorSchema,
        },
        403: {
            "description": "Invalid signature",
            "model": BaseErrorSchema,
        },
    },
)
@inject
async def eventsub_handler(
    payload: Annotated[
        PointRewardRedemptionWebhookSchema
        | RaidWebhookSchema
        | TwitchChallengeSchema
        | EventSubRevocationSchema
        | ChatMessageSchema
        | StreamOnlineSchema
        | StreamOfflineSchema
        | FollowWebhookSchema
        | SubscribeWebhookSchema
        | SubscriptionMessageWebhookSchema,
        Depends(parse_eventsub_payload),
    ],
    chat_bot: Annotated[ChatBot, Depends(Provide[Container.chat_bot])],
    mqtt: Annotated[MQTTClient, Depends(Provide[Container.mqtt])],
    service: Annotated[EventSubDispatcher, Depends(Provide[Container.eventsub_dispatcher])],
    stream_notifications: Annotated[StreamNotificationsService, Depends(Provide[Container.stream_notifications])],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
    streamer_id: Annotated[int, Path(...)],  # noqa: ARG001
):
    logger.debug("Got eventsub. Type: %s", type(payload))

    if isinstance(payload, TwitchChallengeSchema):
        return PlainTextResponse(content=payload.challenge, media_type="text/plain")
    if isinstance(payload, PointRewardRedemptionWebhookSchema):
        await _handle_reward_redemption(payload, mqtt, service, cache)
    elif isinstance(payload, RaidWebhookSchema):
        await _handle_raid(payload, mqtt, service)
    elif isinstance(payload, ChatMessageSchema):
        await _handle_chat_message(payload, chat_bot, mqtt)
    elif isinstance(payload, StreamOnlineSchema):
        logger.debug("Handling stream.online")
        await stream_notifications.handle_stream_online(payload)
    elif isinstance(payload, StreamOfflineSchema):
        logger.debug("Handling stream.offline")
        await stream_notifications.handle_stream_offline(payload)
    elif (handler := _SERVICE_HANDLERS.get(type(payload))) is not None:
        await handler(payload, service)
    return Response(status_code=204)
