# ruff: noqa: S101

"""Приватность разбора вебхука (``routers/helpers.py:parse_eventsub_payload``) — TWI-12.

В теле ``channel.chat.message`` лежит текст сообщения чата. payload, который не
прошёл валидацию или пришёл с неизвестным типом подписки, разбирается в лог без
этого текста: раньше туда писалось всё тело.
"""

import hashlib
import hmac
import json
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from config import settings
from main import app
from routers.api.twitch_eventsub import eventsub_handler
from tests.unit.test_eventsub_reward_dedup import BROADCASTER_ID, provide, twitch_timestamp

CHAT_TEXT = "секретный текст сообщения чата"
LOGGER_NAME = "routers.helpers"


@pytest.fixture(autouse=True)
def webhook_deps() -> Iterator[None]:
    """Provide-зависимости роута: разбор падает до их использования, хендлеров нет."""
    keys = provide(
        eventsub_handler,
        {
            "chat_bot": SimpleNamespace(),
            "mqtt": SimpleNamespace(publish=AsyncMock()),
            "service": SimpleNamespace(),
            "stream_notifications": SimpleNamespace(),
            "cache": SimpleNamespace(),
        },
    )
    yield
    for key in keys:
        app.dependency_overrides.pop(key, None)


def _chat_message_body(subscription_type: str, event: dict[str, Any]) -> dict[str, Any]:
    return {
        "subscription": {
            "id": "sub-privacy",
            "type": subscription_type,
            "version": "1",
            "condition": {"broadcaster_user_id": BROADCASTER_ID, "user_id": "2"},
        },
        "event": event,
    }


async def _signed_webhook(client, subscription_type: str, payload: Any):
    """POST вебхука с настоящей подписью; ``payload`` — тело целиком (любой JSON)."""
    raw = json.dumps(payload).encode()
    msg_id, msg_ts = "msg-privacy", twitch_timestamp()
    signature = (
        "sha256="
        + hmac.new(
            settings.twitch.webhook_secret.get_secret_value().encode(),
            f"{msg_id}{msg_ts}".encode() + raw,
            hashlib.sha256,
        ).hexdigest()
    )
    return await client.post(
        f"/api/twitch/eventsub/{BROADCASTER_ID}",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Twitch-Eventsub-Message-Id": msg_id,
            "Twitch-Eventsub-Message-Timestamp": msg_ts,
            "Twitch-Eventsub-Message-Type": "notification",
            "Twitch-Eventsub-Message-Signature": signature,
            "Twitch-Eventsub-Subscription-Type": subscription_type,
        },
    )


async def test_invalid_chat_message_is_logged_without_chat_text(client, caplog) -> None:
    """Сбой валидации: 422, в логе — схема и перечень ошибок без тела и без трейсбека."""
    # Неверный тип id канала: валидация падает, а текст сообщения — рядом, в том же теле.
    event = {"broadcaster_user_id": "not-a-number", "message": {"text": CHAT_TEXT}}

    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        resp = await _signed_webhook(client, "channel.chat.message", _chat_message_body("channel.chat.message", event))

    assert resp.status_code == 422
    assert CHAT_TEXT not in resp.text
    assert CHAT_TEXT not in caplog.text  # ни на error, ни на debug

    failures = [record for record in caplog.records if "validation failed" in record.getMessage()]
    assert len(failures) == 1
    assert "schema=ChatMessageSchema" in failures[0].getMessage()
    # Без exc_info: трейсбек унёс бы тело вебхука в GlitchTip локальными переменными фреймов
    assert failures[0].exc_info is None
    # Перечень ошибок — loc/type/msg без «input» (в нём провалившееся значение)
    detail = resp.json()["detail"]
    assert detail
    assert {frozenset(err) for err in detail} == {frozenset({"loc", "type", "msg"})}


async def test_unknown_subscription_type_is_logged_by_keys_only(client, caplog) -> None:
    """Неизвестный тип подписки: 400, в логе — состав ключей, не содержимое."""
    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        resp = await _signed_webhook(
            client, "channel.unknown.new", _chat_message_body("channel.unknown.new", {"message": {"text": CHAT_TEXT}})
        )

    assert resp.status_code == 400
    assert CHAT_TEXT not in caplog.text
    keys_logs = [record.getMessage() for record in caplog.records if "payload keys" in record.getMessage()]
    assert keys_logs == ["Unknown EventSub payload keys: ['event', 'subscription']"]


async def test_payload_that_is_not_an_object_is_rejected_without_chat_text(client, caplog) -> None:
    """Тело — не JSON-объект: 400, а не 500 (трейсбек 500 уносил бы тело в GlitchTip)."""
    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        resp = await _signed_webhook(client, "channel.chat.message", [CHAT_TEXT])

    assert resp.status_code == 400
    assert CHAT_TEXT not in resp.text
    assert CHAT_TEXT not in caplog.text
    warnings = [record.getMessage() for record in caplog.records if "not a JSON object" in record.getMessage()]
    assert warnings == ["EventSub payload is not a JSON object: list"]
