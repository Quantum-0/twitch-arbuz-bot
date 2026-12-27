"""Pydantic-схемы для Telegram-интеграции (API + MQTT payloads).

Переиспользуются как body для HTTP API ручек TG-микросервиса (debug),
так и для парсинга MQTT payloads в основном сервисе и TG-сервисе.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from schemas.enums import ClipDeliveryKind, ClipDeliveryStatus

# ── Настройки интеграции (основной сервис → фронтенд) ─────────────────────

# `edit` — пост о начале заменяется на текст об окончании (TWI-42); значение строки без
# CHECK-ограничения, колонки под него не нужно.
StreamOfflineBehavior = Literal["delete", "message", "keep", "edit"]


class TelegramSettingsSchema(BaseModel):
    """Текущие настройки Telegram-интеграции для панели управления."""

    stream_chat_id: str | None = None
    stream_chat_title: str | None = None
    clips_chat_id: str | None = None
    clips_chat_title: str | None = None
    stickers_chat_id: str | None = None
    stickers_chat_title: str | None = None
    is_connected: bool = False

    stream_notification_enabled: bool = False
    stream_offline_behavior: StreamOfflineBehavior = "keep"
    stream_message_template: str | None = None
    # Список кнопок под постом о начале стрима («Текст | ссылка» по кнопке в строке):
    # None — кнопки по умолчанию, "" — без кнопок (services/stream_buttons.py).
    stream_buttons: str | None = None
    stream_link_preview_enabled: bool = True
    stream_offline_message_template: str | None = None
    # Кнопки под сообщением об окончании — тот же формат; по умолчанию «Канал».
    stream_offline_buttons: str | None = None
    stream_restart_behavior: Literal["notify", "silent", "edit"] = "silent"
    stream_restart_message_template: str | None = None

    clips_enabled: bool = False
    clips_mode: Literal["all", "featured"] = "all"
    clips_delivery: Literal["video", "link"] = "link"
    clips_orientation: Literal["landscape", "portrait"] = "landscape"

    stickers_enabled: bool = False
    stickers_mode: Literal["photo", "document"] = "photo"

    twitch_to_tg_enabled: bool = False
    tg_to_twitch_enabled: bool = False


class TelegramSettingsUpdateSchema(BaseModel):
    """Частичное обновление настроек Telegram-интеграции."""

    stream_notification_enabled: bool | None = None
    stream_offline_behavior: StreamOfflineBehavior | None = None
    stream_message_template: str | None = None
    stream_buttons: str | None = None
    stream_link_preview_enabled: bool | None = None
    stream_offline_message_template: str | None = None
    stream_offline_buttons: str | None = None
    stream_restart_behavior: Literal["notify", "silent", "edit"] | None = None
    stream_restart_message_template: str | None = None
    clips_enabled: bool | None = None
    clips_mode: Literal["all", "featured"] | None = None
    clips_delivery: Literal["video", "link"] | None = None
    clips_orientation: Literal["landscape", "portrait"] | None = None
    stickers_enabled: bool | None = None
    stickers_mode: Literal["photo", "document"] | None = None
    twitch_to_tg_enabled: bool | None = None
    tg_to_twitch_enabled: bool | None = None


class TelegramConnectSchema(BaseModel):
    """Запрос на генерацию deep-link для подключения чата."""

    scope: Literal["stream", "clips", "stickers"]
    chat_type: Literal["channel", "group", "private"]


class TestEventStateSchema(BaseModel):
    """Состояние доставки тестового события (кнопки «Проверить в Telegram», docs/telegram.md).

    ``none`` — событие ещё не отправляли или состояние истеклось; ``sent`` — команда
    ушла, результата TG-сервиса ещё нет; ``success`` / ``failed`` — итог доставки,
    ``error`` — причина неудачи. ``message_link`` — ссылка на пост, если чат публичный.
    ``chat_id`` — чат, куда ушло событие (тест «окончание» действует на пост только в нём).
    """

    status: Literal["none", "sent", "success", "failed"]
    message_id: str | None = None
    message_link: str | None = None
    error: str | None = None
    at: datetime | None = None
    chat_id: str | None = None


class TestEventStatesSchema(BaseModel):
    """Состояния всех тестовых событий пользователя — по одному на кнопку панели."""

    stream_online: TestEventStateSchema
    stream_offline: TestEventStateSchema
    clip: TestEventStateSchema


# ── Контракты MQTT-сообщений (основной → TG-сервис) ────────────────────────
# Переиспользуются для API ручек (debug) и MQTT payload парсинга.


class InlineButton(BaseModel):
    """Кнопка-ссылка под сообщением (Telegram InlineKeyboardButton с url)."""

    text: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=1, max_length=255)


class SendMessageRequest(BaseModel):
    """Отправить текстовое сообщение в Telegram-чат.

    ``parse_mode`` — «HTML» для постов клипов (издатель сам экранирует значения);
    ``inline_buttons`` — кнопки-ссылки под сообщением; ``idempotent`` — команду
    можно безопасно доставить повторно: TG-сервис дедуплицирует по ``request_id``
    (журнал доставок клипов перепубликует неподтверждённые команды).
    """

    request_id: str = Field(..., description="UUID или clip:<id> для корреляции response")
    chat_id: str
    message_text: str
    disable_web_page_preview: bool = False
    parse_mode: Literal["HTML", "MarkdownV2", "Markdown"] | None = None
    inline_buttons: list[InlineButton] | None = Field(default=None, max_length=8)
    idempotent: bool = False


class SendPhotoRequest(BaseModel):
    """Отправить фото в Telegram-чат (TG-сервис скачивает по URL)."""

    request_id: str
    chat_id: str
    photo_url: str
    caption: str | None = None


class SendVideoRequest(BaseModel):
    """Отправить видео в Telegram-чат (TG-сервис скачивает по URL).

    ``source_url`` — ссылка на клип: fallback, если видео доставить не удалось
    (лимит размера, ошибка скачивания или Telegram), и кнопка для старого издателя.
    """

    request_id: str
    chat_id: str
    video_url: str
    caption: str | None = None
    source_url: str | None = None
    parse_mode: Literal["HTML", "MarkdownV2", "Markdown"] | None = None
    inline_buttons: list[InlineButton] | None = Field(default=None, max_length=8)
    idempotent: bool = False


class SendDocumentRequest(BaseModel):
    """Отправить документ в Telegram-чат (TG-сервис скачивает по URL)."""

    request_id: str
    chat_id: str
    document_url: str
    caption: str | None = None


class DeleteMessageRequest(BaseModel):
    """Удалить сообщение в Telegram-чате по message_id."""

    request_id: str
    chat_id: str
    message_id: str


class EditMessageRequest(BaseModel):
    """Отредактировать текст сообщения в Telegram-чате по message_id.

    Окончание стрима (``stream_offline_behavior = edit``): пост о начале заменяется
    на текст об окончании. ``inline_buttons`` — кнопки после редактирования: ``None`` —
    не трогать клавиатуру, ``[]`` — убрать кнопки, список — поставить свои (Bot API не
    гарантирует сохранение кнопок при редактировании без ``reply_markup``, поэтому
    вызывающий всегда передаёт список явно). Если отредактировать не удалось (пост
    удалили вручную) и задан ``fallback_message_text`` — TG-сервис отправляет его как
    новое сообщение с теми же кнопками и возвращает его message_id в результате.
    """

    request_id: str
    chat_id: str
    message_id: str
    message_text: str
    fallback_message_text: str | None = None
    disable_web_page_preview: bool = False
    inline_buttons: list[InlineButton] | None = Field(default=None, max_length=8)


# ── Ответ TG-сервиса (через MQTT twibot/telegram/result/{request_id}) ──────


class SendResult(BaseModel):
    """Результат отправки сообщения/файла в Telegram.

    ``message_link`` — ссылка на запощенное сообщение (``t.me/…``), если чат
    публичный или это канал/супергруппа; для приватных чатов — None.
    """

    request_id: str
    success: bool
    message_id: str | None = None
    error: str | None = None
    message_link: str | None = None


# ── История загрузки клипов (таблица clip_deliveries, страница /clips-history) ─


class ClipDeliverySchema(BaseModel):
    """Одна строка истории: что, кем и когда создано и доставлено ли в Telegram.

    ``thumbnail_url`` — готовая ссылка на превью Twitch (размеры уже подставлены);
    даты — naive UTC, как в остальном API.
    """

    id: int
    kind: ClipDeliveryKind
    title: str
    url: str
    creator_name: str | None = None
    thumbnail_url: str | None = None
    twitch_created_at: datetime
    status: ClipDeliveryStatus
    attempts: int
    error: str | None = None
    message_link: str | None = None
    uploaded_at: datetime | None = None
    next_attempt_at: datetime | None = None
    created_at: datetime


class ClipDeliveryHistoryResponseSchema(BaseModel):
    """Страница истории с курсорной пагинацией (курсор — id строки)."""

    items: list[ClipDeliverySchema]
    next_cursor: int | None = None
