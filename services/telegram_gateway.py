"""MQTT-шлюз в Telegram-микросервис (twibot-tg): единственное место контракта ``telegram/*``.

Топики и ключи payload — договорённость с twibot-tg (docs/telegram.md): менять
синхронно в обоих репозиториях. Потребители — уведомления EventSub
(``services/eventsub/``), стрим-уведомления (``services/stream_notifications.py``)
и клипы (``services/clips_poller.py``).

MQTT недоступен (клиент не передан) — метод логирует warning и возвращает ``False``:
уведомление теряется, вызывающий продолжает работу.
"""

import logging
from typing import Any
from uuid import uuid4

from pydantic import BaseModel

from schemas.telegram import (
    DeleteMessageRequest,
    EditMessageRequest,
    InlineButton,
    SendDocumentRequest,
    SendMessageRequest,
    SendPhotoRequest,
    SendVideoRequest,
)
from services.mqtt import MQTTClient

logger = logging.getLogger(__name__)


class TelegramGateway:
    # Топик по типу запроса schemas/telegram.py.
    _TOPICS: dict[type[BaseModel], str] = {
        DeleteMessageRequest: "telegram/delete_message",
        EditMessageRequest: "telegram/edit_message",
        SendDocumentRequest: "telegram/send_document",
        SendMessageRequest: "telegram/send_message",
        SendPhotoRequest: "telegram/send_photo",
        SendVideoRequest: "telegram/send_video",
    }

    def __init__(self, mqtt: MQTTClient | None) -> None:
        self._mqtt = mqtt

    async def publish(self, request: BaseModel, *, qos: int = 0) -> bool:
        """Опубликовать готовый запрос (``schemas/telegram.py``), топик — по типу модели.

        ``qos=1`` — для доставок с журналом (клипы): без подтверждения брокера команда
        считается неотправленной и уйдёт ещё раз. ``False`` — MQTT недоступен.
        """
        topic = self._TOPICS.get(type(request))
        if topic is None:
            raise TypeError(f"Unsupported Telegram request: {type(request).__name__}")
        return await self._publish(topic, request, qos=qos)

    async def send_message(
        self,
        chat_id: str,
        message_text: str,
        *,
        request_id: str | None = None,
        disable_web_page_preview: bool = False,
        inline_buttons: list[InlineButton] | None = None,
    ) -> bool:
        """Отправить текст. ``inline_buttons`` — кнопки-ссылки под сообщением: ключ появляется
        в payload только когда кнопки заданы (контракт остальных команд не меняется)."""
        payload: dict[str, Any] = {
            "request_id": request_id or str(uuid4()),
            "chat_id": chat_id,
            "message_text": message_text,
        }
        if disable_web_page_preview:
            payload["disable_web_page_preview"] = True
        if inline_buttons:
            payload["inline_buttons"] = [button.model_dump(mode="json") for button in inline_buttons]
        return await self._publish("telegram/send_message", payload)

    async def send_photo(
        self, chat_id: str, photo_url: str, *, caption: str | None = None, request_id: str | None = None
    ) -> bool:
        payload = {
            "request_id": request_id or str(uuid4()),
            "chat_id": chat_id,
            "photo_url": photo_url,
            "caption": caption,
        }
        return await self._publish("telegram/send_photo", payload)

    async def send_document(
        self, chat_id: str, document_url: str, *, caption: str | None = None, request_id: str | None = None
    ) -> bool:
        payload = {
            "request_id": request_id or str(uuid4()),
            "chat_id": chat_id,
            "document_url": document_url,
            "caption": caption,
        }
        return await self._publish("telegram/send_document", payload)

    async def delete_message(self, chat_id: str, message_id: str, *, request_id: str | None = None) -> bool:
        """Удалить сообщение. ``request_id`` нужен, когда результат удаления ждут
        (тестовые события панели); без него — как раньше, одноразовый UUID."""
        payload = {"request_id": request_id or str(uuid4()), "chat_id": chat_id, "message_id": message_id}
        return await self._publish("telegram/delete_message", payload)

    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        message_text: str,
        *,
        request_id: str | None = None,
        fallback_message_text: str | None = None,
        disable_web_page_preview: bool = False,
        inline_buttons: list[InlineButton] | None = None,
    ) -> bool:
        """Отредактировать текст сообщения. ``inline_buttons`` — кнопки после редактирования:
        ключ появляется в payload, когда список задан, в том числе пустой (``[]`` — убрать
        кнопки); ``None`` — TG-сервис клавиатуру не трогает."""
        payload: dict[str, Any] = {
            "request_id": request_id or str(uuid4()),
            "chat_id": chat_id,
            "message_id": message_id,
            "message_text": message_text,
        }
        if fallback_message_text is not None:
            payload["fallback_message_text"] = fallback_message_text
        if disable_web_page_preview:
            payload["disable_web_page_preview"] = True
        if inline_buttons is not None:
            payload["inline_buttons"] = [button.model_dump(mode="json") for button in inline_buttons]
        return await self._publish("telegram/edit_message", payload)

    async def _publish(self, topic: str, payload: BaseModel | dict[str, Any], *, qos: int = 0) -> bool:
        if self._mqtt is None:
            logger.warning("MQTT недоступен: команда в Telegram не отправлена (topic=%s)", topic)
            return False
        return await self._mqtt.publish(topic, payload, qos=qos)
