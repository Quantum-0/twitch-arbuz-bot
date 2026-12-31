"""API-роутер для Telegram-интеграции: настройки, deep-link, история клипов, тестовые события.

Автозагрузка клипов — платная функция по флагу «Подписан» реестра бустеров (docs/boosty.md,
docs/clips.md): включение, подключение clips-чата и тестовый клип без подписки — 403.
История загрузки и отключение чата открыты всем авторизованным.
"""

import logging
from typing import Annotated

import httpx
import sqlalchemy as sa
from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, Query, Security
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse

from config import settings
from container import Container
from database.models import ClipDelivery, TelegramSettings, User
from dependencies import get_db
from routers.helpers import enforce_rate_limit
from routers.security_helpers import user_auth
from schemas.enums import ClipDeliveryKind
from schemas.telegram import (
    ClipDeliveryHistoryResponseSchema,
    ClipDeliverySchema,
    TelegramConnectSchema,
    TelegramSettingsSchema,
    TelegramSettingsUpdateSchema,
    TestEventStateSchema,
    TestEventStatesSchema,
)
from services.boosty import BoostyService
from services.cache import Cache
from services.clips_messages import thumbnail_url
from services.clips_poller import ClipsPollerService
from services.mqtt import MQTTClient
from services.stream_buttons import StreamButtonsError, parse_stream_buttons
from services.stream_notifications import StreamNotificationsService
from services.telegram_integration import reset_scope_fields
from services.telegram_test_events import (
    TEST_RATE_LIMIT,
    TEST_RATE_WINDOW_SECONDS,
    TestEventError,
    TestEventKind,
    dispatch_test_event,
    read_state,
)
from twitch.client.twitch import Twitch
from utils.telegram import ensure_telegram_settings, get_telegram_settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/telegram", tags=["Telegram"])

# Размеры превью для истории (шаблон Twitch требует подстановки): 16:9 под ячейку 120×68.
_THUMBNAIL_SIZES = {ClipDeliveryKind.CLIP: (260, 147), ClipDeliveryKind.HIGHLIGHT: (320, 180)}


def _clips_subscription_required() -> JSONResponse:
    """Отказ платной функции без действующей подписки Boosty (флаг «Подписан»)."""
    return JSONResponse(
        {"title": "Недоступно", "message": "Автозагрузка клипов доступна по подписке на Boosty"},
        403,
    )


# Поля-списки кнопок и то, как они названы в тексте ошибки 400: списки приходят в одном
# запросе с шаблонами, поэтому при ошибке не сохраняется ничего.
_BUTTON_LISTS = (
    ("stream_buttons", "в списке кнопок"),
    ("stream_offline_buttons", "в списке кнопок об окончании"),
)


def _prepare_button_lists(data: TelegramSettingsUpdateSchema) -> str | None:
    """Проверить списки кнопок из запроса; текст ошибки для 400 или None.

    Поле из одних пробелов заменяется на ``""`` — то же, что пустое поле: пост без кнопок.
    """
    for field, label in _BUTTON_LISTS:
        raw = getattr(data, field)
        if raw is None:
            continue
        if not raw.strip():
            setattr(data, field, "")
            continue
        try:
            parse_stream_buttons(raw)
        except StreamButtonsError as exc:
            return f"Ничего не сохранено. Ошибка {label}: {exc}."
    return None


@router.get("/settings")
async def get_telegram_settings_endpoint(
    user: Annotated[User, Security(user_auth)],
) -> TelegramSettingsSchema:
    """Получить текущие настройки Telegram-интеграции.

    Если запись в БД ещё не создана — возвращаются дефолты (всё выключено, чаты не подключены).
    """
    tg = get_telegram_settings(user)
    is_connected = bool(tg.stream_chat_id or tg.clips_chat_id or tg.stickers_chat_id)
    return TelegramSettingsSchema(
        stream_chat_id=tg.stream_chat_id,
        stream_chat_title=tg.stream_chat_title,
        clips_chat_id=tg.clips_chat_id,
        clips_chat_title=tg.clips_chat_title,
        stickers_chat_id=tg.stickers_chat_id,
        stickers_chat_title=tg.stickers_chat_title,
        is_connected=is_connected,
        stream_notification_enabled=tg.stream_notification_enabled,
        stream_offline_behavior=tg.stream_offline_behavior,
        stream_message_template=tg.stream_message_template,
        stream_buttons=tg.stream_buttons,
        stream_link_preview_enabled=tg.stream_link_preview_enabled,
        stream_offline_message_template=tg.stream_offline_message_template,
        stream_offline_buttons=tg.stream_offline_buttons,
        stream_restart_behavior=tg.stream_restart_behavior,
        stream_restart_message_template=tg.stream_restart_message_template,
        clips_enabled=tg.clips_enabled,
        clips_mode=tg.clips_mode,
        clips_delivery=tg.clips_delivery,
        clips_orientation=tg.clips_orientation or "landscape",
        stickers_enabled=tg.stickers_enabled,
        stickers_mode=tg.stickers_mode,
        twitch_to_tg_enabled=tg.twitch_to_tg_enabled,
        tg_to_twitch_enabled=tg.tg_to_twitch_enabled,
    )


@router.post("/settings")
@inject
async def update_telegram_settings(
    db: Annotated[AsyncSession, Depends(get_db)],
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    boosty: Annotated[BoostyService, Depends(Provide[Container.boosty])],
    data: TelegramSettingsUpdateSchema,
    user: Annotated[User, Security(user_auth)],
) -> JSONResponse:
    """Обновить настройки Telegram-интеграции (частично).

    Автоматически создаёт строку TelegramSettings, если её ещё нет (lazy creation).
    Включение ``clips_enabled`` — платная функция: без флага «Подписан» — 403, и ничего
    из запроса не сохраняется.
    При включении ``stream_notification_enabled``:
    - Если stream-чат уже подключён — сразу создаёт EventSub-подписки. При ошибке
      создания откатывает тогл и возвращает ошибку (чтобы юзер видел реальное состояние).
    - Если stream-чат ещё не подключён — тогл сохраняется включённым; подписки будут
      созданы автоматически при подключении чата (см. ``handle_chat_connected``)
      или при следующем логине (см. ``login_callback_task``).
    При выключении — отписывается от EventSub.
    Списки кнопок (``stream_buttons``, ``stream_offline_buttons``) проверяются до любых
    записей: неверная строка — 400 с номером строки, и ничего из запроса не сохраняется.
    """
    if (error := _prepare_button_lists(data)) is not None:
        return JSONResponse({"title": "Ошибка", "message": error}, 400)
    # Автозагрузка клипов — по подписке Boosty (docs/clips.md); проверка до любых записей.
    if data.clips_enabled is True and not await boosty.is_subscribed(user.id):
        return _clips_subscription_required()

    tg = await ensure_telegram_settings(db, user)
    old_stream_enabled = tg.stream_notification_enabled
    for field in data.model_fields_set:
        value = getattr(data, field)
        if value is not None:
            setattr(tg, field, value)
    await db.commit()

    new_stream_enabled = tg.stream_notification_enabled
    if new_stream_enabled == old_stream_enabled:
        return JSONResponse({"title": "Сохранено", "message": "Настройки Telegram обновлены."}, 200)

    if new_stream_enabled:
        # Включили уведомления. Если чат уже подключён — подписываемся сразу.
        # Если чата нет — тогл остаётся, подписка произойдёт при подключении чата.
        if tg.stream_chat_id:
            try:
                await twitch.subscribe_stream_online(user)
                await twitch.subscribe_stream_offline(user)
                logger.info("stream.online/offline подписки созданы для user_id=%s", user.id)
            except Exception:
                logger.error("Ошибка создания stream.online/offline подписок", exc_info=True)
                # Откатываем тогл: юзер должен видеть, что уведомления не активировались.
                tg.stream_notification_enabled = False
                await db.commit()
                return JSONResponse(
                    {
                        "title": "Ошибка",
                        "message": "Не удалось включить уведомления о стриме. "
                        "Проверьте, что чат подключён, и попробуйте позже.",
                    },
                    502,
                )
    else:
        # Выключили уведомления — отписываемся.
        try:
            await twitch.unsubscribe_stream_online(user)
            await twitch.unsubscribe_stream_offline(user)
            logger.info("stream.online/offline подписки удалены для user_id=%s", user.id)
        except Exception:
            logger.error("Ошибка удаления stream.online/offline подписок", exc_info=True)

    return JSONResponse({"title": "Сохранено", "message": "Настройки Telegram обновлены."}, 200)


@router.get("/clips", response_model=None)
async def list_clip_deliveries(
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Security(user_auth)],
    before_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 30,
) -> ClipDeliveryHistoryResponseSchema | JSONResponse:
    """История загрузки клипов и ярких моментов в Telegram (новее → старше).

    Курсорная пагинация по ``id``: ``next_cursor`` — id последней строки страницы,
    передаётся в ``before_id``. Открыта любому авторизованному — подписка не проверяется:
    история остаётся и после её окончания.
    """
    stmt = sa.select(ClipDelivery).where(ClipDelivery.user_id == user.id)
    if before_id is not None:
        stmt = stmt.where(ClipDelivery.id < before_id)
    stmt = stmt.order_by(ClipDelivery.id.desc()).limit(limit + 1)

    rows = (await db.execute(stmt)).scalars().all()
    has_more = len(rows) > limit
    rows = rows[:limit]

    return ClipDeliveryHistoryResponseSchema(
        items=[
            ClipDeliverySchema(
                id=row.id,
                kind=ClipDeliveryKind(row.kind),
                title=row.title,
                url=row.url,
                creator_name=row.creator_name,
                thumbnail_url=thumbnail_url(row.thumbnail_url, *_THUMBNAIL_SIZES[ClipDeliveryKind(row.kind)]),
                twitch_created_at=row.twitch_created_at,
                status=row.status,
                attempts=row.attempts,
                error=row.error,
                message_link=row.message_link,
                uploaded_at=row.uploaded_at,
                next_attempt_at=row.next_attempt_at,
                created_at=row.created_at,
            )
            for row in rows
        ],
        next_cursor=rows[-1].id if has_more and rows else None,
    )


# Каким чатом пользуется тестовое событие и как чат назван в ошибке «не подключён».
_TEST_EVENT_CHATS = {
    TestEventKind.STREAM_ONLINE: ("stream_chat_id", "уведомлений о стриме"),
    TestEventKind.STREAM_OFFLINE: ("stream_chat_id", "уведомлений о стриме"),
    TestEventKind.CLIP: ("clips_chat_id", "клипов"),
}


def _test_event_sent_message(kind: TestEventKind, tg: TelegramSettings) -> str:
    """Тост после публикации: что сейчас произойдёт в чате."""
    if kind == TestEventKind.CLIP:
        if (tg.clips_delivery or "link") == "video":
            return "Клип отправлен в чат: видео загружается дольше ссылки, до минуты."
        return "Пост с клипом отправлен в чат."
    if kind == TestEventKind.STREAM_ONLINE:
        return "Пост о начале стрима отправлен в чат."
    behavior = tg.stream_offline_behavior or "keep"
    if behavior == "edit":
        return "Тестовый пост о начале заменён текстом об окончании — как при настоящем окончании стрима."
    if behavior == "delete":
        return "Тестовый пост о начале удалён — как при настоящем окончании стрима."
    return "Сообщение об окончании отправлено в чат."


@router.get("/test_event", response_model=None)
@inject
async def get_test_event_states(
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
    boosty: Annotated[BoostyService, Depends(Provide[Container.boosty])],
    user: Annotated[User, Security(user_auth)],
) -> TestEventStatesSchema | JSONResponse:
    """Состояния тестовых событий — строка статуса под кнопками «Проверить в Telegram»."""
    clips_allowed = await boosty.is_subscribed(user.id)

    async def state(kind: TestEventKind) -> TestEventStateSchema:
        # Состояние клипа — только подписчикам (платная функция): остальным и кнопки нет.
        if kind is TestEventKind.CLIP and not clips_allowed:
            return TestEventStateSchema(status="none")
        stored = await read_state(cache, user.id, kind)
        return TestEventStateSchema(**stored.to_dict()) if stored is not None else TestEventStateSchema(status="none")

    return TestEventStatesSchema(
        stream_online=await state(TestEventKind.STREAM_ONLINE),
        stream_offline=await state(TestEventKind.STREAM_OFFLINE),
        clip=await state(TestEventKind.CLIP),
    )


@router.post("/test_event/{kind}")
@inject
async def send_test_event(
    kind: TestEventKind,
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
    stream_notifications: Annotated[StreamNotificationsService, Depends(Provide[Container.stream_notifications])],
    clips_poller: Annotated[ClipsPollerService, Depends(Provide[Container.clips_poller])],
    boosty: Annotated[BoostyService, Depends(Provide[Container.boosty])],
    user: Annotated[User, Security(user_auth)],
) -> JSONResponse:
    """Отправить тестовое событие в чат стримера (кнопки «Проверить в Telegram»).

    Событие проходит настоящий пайплайн уведомлений, но ничего не меняет в БД и не
    трогает планировщик: результат доставки панель читает из ``GET /test_event``.
    Достаточно привязанного чата — мастер-тумблер включать не нужно; тестовый клип —
    только подписчикам Boosty (платная функция, как автозагрузка).
    Лимит — ``TEST_RATE_LIMIT`` в минуту на вид события.
    """
    if kind is TestEventKind.CLIP and not await boosty.is_subscribed(user.id):
        return _clips_subscription_required()

    tg = get_telegram_settings(user)
    chat_field, chat_label = _TEST_EVENT_CHATS[kind]
    if not getattr(tg, chat_field):
        return JSONResponse(
            {"title": "Чат не подключён", "message": f"Сначала подключите чат для {chat_label}."},
            400,
        )

    if not await enforce_rate_limit(
        cache, f"tg_test:{user.id}:{kind.value}", limit=TEST_RATE_LIMIT, window_s=TEST_RATE_WINDOW_SECONDS
    ):
        return JSONResponse(
            {"title": "Слишком часто", "message": "Тестовые события можно отправлять не чаще 5 раз в минуту."},
            429,
        )

    try:
        await dispatch_test_event(
            kind, user, tg, stream_notifications=stream_notifications, clips_poller=clips_poller, cache=cache
        )
    except TestEventError as exc:
        return JSONResponse({"title": "Ошибка", "message": exc.message}, exc.status_code)

    return JSONResponse({"title": "Отправлено", "message": _test_event_sent_message(kind, tg)}, 200)


@router.post("/connect")
@inject
async def generate_connect_link(
    data: TelegramConnectSchema,
    boosty: Annotated[BoostyService, Depends(Provide[Container.boosty])],
    user: Annotated[User, Security(user_auth)],  # noqa: B008
) -> JSONResponse:
    """Сгенерировать deep-link для подключения Telegram-чата.

    Вызывает TG-микросервис ``POST /api/connect`` для создания pending-подключения
    и получения ``short_id``. Возвращает URL ``https://t.me/<bot>?start=<short_id>``.
    ``short_id`` (8 hex chars) укладывается в лимит Telegram 64 байта для ``?start=``.
    Подключение clips-чата — платная функция (подписка Boosty): без неё — 403.
    """
    if data.scope == "clips" and not await boosty.is_subscribed(user.id):
        return _clips_subscription_required()
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{settings.telegram.service_url}/api/connect",
                headers={"X-Api-Key": settings.telegram.service_api_key.get_secret_value()},
                json={
                    "user_id": user.id,
                    "scope": data.scope,
                    "chat_type": data.chat_type,
                },
                timeout=10,
            )
    except httpx.ConnectError:
        logger.error("TG-сервис недоступен: %s", settings.telegram.service_url, exc_info=True)
        return JSONResponse({"title": "Ошибка", "message": "TG-сервис недоступен."}, 503)

    if not response.is_success:
        logger.error("TG-сервис вернул %s: %s", response.status_code, response.text)
        return JSONResponse({"title": "Ошибка", "message": "Не удалось создать подключение."}, 502)

    short_id = response.json().get("short_id")
    if not short_id:
        return JSONResponse({"title": "Ошибка", "message": "TG-сервис не вернул short_id."}, 502)

    url = f"https://t.me/{settings.telegram.bot_username}?start={short_id}"
    return JSONResponse({"url": url}, 200)


@router.post("/unlink-account", response_class=JSONResponse)
async def unlink_telegram_account(
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Security(user_auth)],  # noqa: B008
):
    """Отвязать личный Telegram-аккаунт (``telegram_user_id``).

    Персональные уведомления (об отзыве авторизации Twitch и т.п.) больше не
    отправляются. Привязки чатов (stream/clips/stickers) не трогаются.
    """
    tg = user.telegram
    if tg is None or not tg.telegram_user_id:
        return JSONResponse({"title": "Нечего отвязывать", "message": "Telegram не привязан."}, 208)
    tg.telegram_user_id = None
    tg.telegram_username = None
    await db.commit()
    return JSONResponse({"title": "Готово", "message": "Telegram-аккаунт отвязан."}, 200)


@router.post("/disconnect/{scope}")
@inject
async def disconnect_telegram_scope(
    scope: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    mqtt: Annotated[MQTTClient, Depends(Provide[Container.mqtt])],
    user: Annotated[User, Security(user_auth)],  # noqa: B008
) -> JSONResponse:
    """Отключить конкретный scope Telegram-интеграции.

    Очищает привязку чата для выбранного scope (stream/clips/stickers),
    отправляет боту команду покинуть чат (MQTT telegram/leave_chat),
    и для stream снимает EventSub-подписки.
    """
    valid_scopes = {"stream", "clips", "stickers"}
    if scope not in valid_scopes:
        return JSONResponse({"title": "Ошибка", "message": f"Неизвестный scope: {scope}"}, 400)

    tg = user.telegram
    scope_labels = {
        "stream": "Уведомления о стриме",
        "clips": "Клипы",
        "stickers": "AI-стикеры",
    }
    label = scope_labels[scope]

    if tg is not None:
        chat_id = {"stream": tg.stream_chat_id, "clips": tg.clips_chat_id, "stickers": tg.stickers_chat_id}.get(scope)

        if not chat_id:
            return JSONResponse(
                {"title": "Нечего отключать", "message": f"{label}: чат не подключён."},
                200,
            )

        reset_scope_fields(tg, scope)
        await db.commit()

        try:
            await mqtt.publish("telegram/leave_chat", {"chat_id": chat_id})
        except Exception:
            logger.error("Ошибка отправки leave_chat для scope=%s chat_id=%s", scope, chat_id, exc_info=True)

        if scope == "stream":
            try:
                await twitch.unsubscribe_stream_online(user)
                await twitch.unsubscribe_stream_offline(user)
            except Exception:
                logger.error("Ошибка отписки stream.online/offline при disconnect scope=stream", exc_info=True)

    return JSONResponse(
        {"title": "Готово", "message": f"{label} отключены. Бот покинет чат."},
        200,
    )
