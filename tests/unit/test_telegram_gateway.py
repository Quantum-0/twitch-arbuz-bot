# ruff: noqa: S101

"""Юнит-тесты MQTT-шлюза в Telegram (services/telegram_gateway.py).

Ключи payload — контракт с twibot-tg: тесты закрепляют их ровно в том виде, в каком
события уходили в брокер до выделения шлюза (без лишних ключей и без смены порядка —
``MQTTClient.publish`` сериализует словарь как есть).
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from schemas.telegram import (
    DeleteMessageRequest,
    EditMessageRequest,
    InlineButton,
    SendDocumentRequest,
    SendMessageRequest,
    SendPhotoRequest,
    SendVideoRequest,
)
from services.telegram_gateway import TelegramGateway


class FakeMQTT:
    def __init__(self) -> None:
        self.published: list[tuple[str, object, int]] = []

    async def publish(self, topic: str, payload: object, *, qos: int = 0) -> bool:
        self.published.append((topic, payload, qos))
        return True


@pytest.fixture
def mqtt() -> FakeMQTT:
    return FakeMQTT()


async def test_send_message_keeps_legacy_payload_keys(mqtt):
    gateway = TelegramGateway(mqtt)

    assert await gateway.send_message("42", "привет", request_id="revocation:42") is True

    ((topic, payload, qos),) = mqtt.published
    assert topic == "telegram/send_message"
    assert payload == {"request_id": "revocation:42", "chat_id": "42", "message_text": "привет"}
    assert qos == 0


async def test_send_message_without_request_id_generates_one(mqtt):
    gateway = TelegramGateway(mqtt)

    await gateway.send_message("42", "привет")
    await gateway.send_message("42", "ещё")

    first, second = (payload for _, payload, _ in mqtt.published)
    assert set(first) == set(second) == {"request_id", "chat_id", "message_text"}
    assert len(first["request_id"]) == 36  # uuid4
    assert first["request_id"] != second["request_id"]


async def test_send_message_link_preview_flag_only_when_disabled(mqtt):
    gateway = TelegramGateway(mqtt)

    await gateway.send_message("42", "пост", request_id="a", disable_web_page_preview=True)
    await gateway.send_message("42", "пост", request_id="b", disable_web_page_preview=False)

    assert mqtt.published[0][1] == {
        "request_id": "a",
        "chat_id": "42",
        "message_text": "пост",
        "disable_web_page_preview": True,
    }
    assert mqtt.published[1][1] == {"request_id": "b", "chat_id": "42", "message_text": "пост"}


async def test_send_message_inline_buttons_only_when_given(mqtt):
    """Ключ ``inline_buttons`` появляется в payload только с непустым списком — контракт
    остальных команд не меняется."""
    gateway = TelegramGateway(mqtt)
    buttons = [InlineButton(text="Смотреть", url="https://twitch.tv/x")]

    await gateway.send_message("42", "пост", request_id="a", inline_buttons=[])
    await gateway.send_message("42", "пост", request_id="b", inline_buttons=None)
    await gateway.send_message("42", "пост", request_id="c", inline_buttons=buttons)

    assert "inline_buttons" not in mqtt.published[0][1]
    assert "inline_buttons" not in mqtt.published[1][1]
    assert mqtt.published[2][1] == {
        "request_id": "c",
        "chat_id": "42",
        "message_text": "пост",
        "inline_buttons": [{"text": "Смотреть", "url": "https://twitch.tv/x"}],
    }
    # MQTTClient сериализует dict через json.dumps: кнопки — словарями, не моделями.
    json.dumps(mqtt.published[2][1], ensure_ascii=False)


async def test_send_photo_and_document_share_sticker_payload_shape(mqtt):
    gateway = TelegramGateway(mqtt)

    await gateway.send_photo("-100", "https://bot.quantum0.ru/files/x", caption="🎨 ник: пёс", request_id="sticker:1:a")
    await gateway.send_document("-100", "https://bot.quantum0.ru/files/y", caption=None, request_id="sticker:1:b")

    assert mqtt.published[0] == (
        "telegram/send_photo",
        {
            "request_id": "sticker:1:a",
            "chat_id": "-100",
            "photo_url": "https://bot.quantum0.ru/files/x",
            "caption": "🎨 ник: пёс",
        },
        0,
    )
    assert mqtt.published[1] == (
        "telegram/send_document",
        {
            "request_id": "sticker:1:b",
            "chat_id": "-100",
            "document_url": "https://bot.quantum0.ru/files/y",
            "caption": None,
        },
        0,
    )


async def test_delete_message(mqtt):
    gateway = TelegramGateway(mqtt)

    await gateway.delete_message("42", "777")

    topic, payload, _ = mqtt.published[0]
    assert topic == "telegram/delete_message"
    assert set(payload) == {"request_id", "chat_id", "message_id"}
    assert payload["chat_id"] == "42"
    assert payload["message_id"] == "777"


async def test_delete_message_keeps_request_id_when_given(mqtt):
    """Тестовые события панели ждут результат удаления — request_id задают они, а не UUID."""
    gateway = TelegramGateway(mqtt)

    await gateway.delete_message("42", "777", request_id="tg_test:stream_offline:42")

    assert mqtt.published[0][:2] == (
        "telegram/delete_message",
        {"request_id": "tg_test:stream_offline:42", "chat_id": "42", "message_id": "777"},
    )


async def test_edit_message_payload_and_button_semantics(mqtt):
    """У редактирования кнопки значат: None — не трогать (ключа нет), [] — убрать (ключ с пустым
    списком), список — поставить. У send_message пустой список ключа не даёт — тут наоборот."""
    gateway = TelegramGateway(mqtt)
    buttons = [InlineButton(text="Канал", url="https://twitch.tv/x")]

    await gateway.edit_message("42", "777", "Стрим завершён.", request_id="stream_offline:42")
    await gateway.edit_message("42", "777", "текст", request_id="a", inline_buttons=[])
    await gateway.edit_message(
        "42",
        "777",
        "текст",
        request_id="b",
        fallback_message_text="фолбэк",
        disable_web_page_preview=True,
        inline_buttons=buttons,
    )

    assert mqtt.published[0][1] == {
        "request_id": "stream_offline:42",
        "chat_id": "42",
        "message_id": "777",
        "message_text": "Стрим завершён.",
    }
    assert mqtt.published[1][1] == {
        "request_id": "a",
        "chat_id": "42",
        "message_id": "777",
        "message_text": "текст",
        "inline_buttons": [],
    }
    assert mqtt.published[2][1] == {
        "request_id": "b",
        "chat_id": "42",
        "message_id": "777",
        "message_text": "текст",
        "fallback_message_text": "фолбэк",
        "disable_web_page_preview": True,
        "inline_buttons": [{"text": "Канал", "url": "https://twitch.tv/x"}],
    }
    assert {topic for topic, _, _ in mqtt.published} == {"telegram/edit_message"}
    # Порядок ключей — как в EditMessageRequest (контракт twibot-tg сверяется с schemas/telegram.py).
    assert list(mqtt.published[2][1]) == list(EditMessageRequest.model_fields)
    # MQTTClient сериализует dict через json.dumps — payload кладётся в брокер как есть.
    json.dumps(mqtt.published[2][1], ensure_ascii=False)


@pytest.mark.parametrize(
    ("model", "topic"),
    [
        (SendMessageRequest(request_id="clip:1", chat_id="1", message_text="t"), "telegram/send_message"),
        (SendVideoRequest(request_id="clip:2", chat_id="1", video_url="u"), "telegram/send_video"),
        (SendPhotoRequest(request_id="p", chat_id="1", photo_url="u"), "telegram/send_photo"),
        (SendDocumentRequest(request_id="d", chat_id="1", document_url="u"), "telegram/send_document"),
        (DeleteMessageRequest(request_id="x", chat_id="1", message_id="5"), "telegram/delete_message"),
        (EditMessageRequest(request_id="e", chat_id="1", message_id="5", message_text="t"), "telegram/edit_message"),
    ],
)
async def test_publish_routes_model_by_its_type(mqtt, model, topic):
    gateway = TelegramGateway(mqtt)

    assert await gateway.publish(model, qos=1) is True

    assert mqtt.published == [(topic, model, 1)]  # модель уходит как есть — сериализует MQTTClient


async def test_publish_rejects_unknown_request_type(mqtt):
    gateway = TelegramGateway(mqtt)

    with pytest.raises(TypeError):
        await gateway.publish(SimpleNamespace(request_id="x"))

    assert mqtt.published == []


async def test_without_mqtt_everything_is_a_polite_noop():
    gateway = TelegramGateway(None)

    assert await gateway.send_message("42", "привет") is False
    assert await gateway.send_photo("42", "u", caption="c") is False
    assert await gateway.send_document("42", "u") is False
    assert await gateway.delete_message("42", "7") is False
    assert await gateway.edit_message("42", "7", "текст") is False
    assert await gateway.publish(SendMessageRequest(request_id="r", chat_id="1", message_text="t")) is False


async def test_publish_result_and_qos_come_from_mqtt(mqtt):
    """Клипы ждут подтверждения брокера (QoS 1) и смотрят на результат публикации."""
    request = SendVideoRequest(request_id="clip:2", chat_id="1", video_url="u")
    mqtt.publish = AsyncMock(return_value=False)
    gateway = TelegramGateway(mqtt)

    assert await gateway.publish(request, qos=1) is False

    mqtt.publish.assert_awaited_once_with("telegram/send_video", request, qos=1)
