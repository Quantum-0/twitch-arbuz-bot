# ruff: noqa: S101, ARG001, ARG002

"""Вебхук EventSub по HTTP (routers/api/twitch_eventsub.py): challenge и диспетчеризация событий
канала; подпись и свежесть доставки обязательны, фоновые обработчики не утекают в цикл."""

import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import settings
from routers.api import twitch_eventsub
from routers.api.twitch_eventsub import eventsub_handler
from tests.unit.test_user_api import provide_overrides

BROADCASTER_ID = "123456"
PATH = f"/api/twitch/eventsub/{BROADCASTER_ID}"
CALLBACK = "https://bot.quantum0.ru/api/twitch/eventsub/123456"
SUBSCRIPTION_ID = "7f0f1c2a-54f7-45b5-9948-8d2b3e4c5a6b"
OWN_CHANNEL = {"broadcaster_user_id": int(BROADCASTER_ID)}
BROADCASTER = {
    "broadcaster_user_id": int(BROADCASTER_ID),
    "broadcaster_user_login": "test_user",
    "broadcaster_user_name": "Test",
}


def _body(sub_type: str, condition: dict, event: dict | None = None) -> dict:
    body = {
        "subscription": {
            "id": SUBSCRIPTION_ID,
            "status": "enabled",
            "type": sub_type,
            "version": "1",
            "condition": condition,
            "transport": {"method": "webhook", "callback": CALLBACK},
            "created_at": "2026-12-03T12:00:00Z",
            "cost": 0,
        }
    }
    if event is not None:
        body["event"] = event
    return body


def _channel_event(**fields) -> dict:
    return {**BROADCASTER, "user_id": 42, "user_login": "viewer", "user_name": "Viewer", **fields}


# События, обработчики которых роут запускает в фоне (диспетчер EventSubDispatcher).
CHANNEL_EVENTS = {
    "channel.follow": {
        "condition": {**OWN_CHANNEL, "moderator_user_id": int(BROADCASTER_ID)},
        "event": _channel_event(followed_at="2026-12-03T12:00:01Z"),
        "handler": "handle_follow",
    },
    "channel.subscribe": {
        "condition": OWN_CHANNEL,
        "event": _channel_event(tier="1000", is_gift=False),
        "handler": "handle_subscribe",
    },
    "channel.subscription.message": {
        "condition": OWN_CHANNEL,
        "event": _channel_event(tier="1000", cumulative_months=7, duration_months=7),
        "handler": "handle_subscription_message",
    },
    "channel.raid": {
        "condition": {"from_broadcaster_user_id": "", "to_broadcaster_user_id": int(BROADCASTER_ID)},
        "event": {
            "from_broadcaster_user_id": 999,
            "from_broadcaster_user_login": "raider",
            "from_broadcaster_user_name": "Raider",
            "to_broadcaster_user_id": int(BROADCASTER_ID),
            "to_broadcaster_user_login": "test_user",
            "to_broadcaster_user_name": "Test",
            "viewers": 10,
        },
        "handler": "handle_raid",
    },
}

# События стрима: роут ждёт их обработки (уведомления должны уйти до ответа Twitch).
STREAM_EVENTS = {
    "stream.online": {
        "event": {"id": "stream-1", "type": "live", "started_at": "2026-12-03T12:00:00Z", **BROADCASTER},
        "handler": "handle_stream_online",
    },
    "stream.offline": {"event": dict(BROADCASTER), "handler": "handle_stream_offline"},
}

CHAT_MESSAGE = {
    **BROADCASTER,
    "chatter_user_id": 42,
    "chatter_user_login": "viewer",
    "chatter_user_name": "Viewer",
    "message_id": "0d1d2c3e-4f5a-4b6c-8d7e-9f0a1b2c3d4e",
    "message": {"text": "!кусь", "fragments": []},
    "color": "#FF0000",
    "badges": [],
    "message_type": "message",
}
CHAT_SUBSCRIPTION_TYPE = "channel.chat.message"


def _signed(
    body: dict | bytes,
    sub_type: str,
    *,
    msg_id: str = "msg-1",
    ts: datetime | None = None,
    message_type="notification",
):
    """Тело (объект или сырые байты) и заголовки доставки Twitch с настоящей HMAC-подписью."""
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    msg_ts = (ts or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    signature = (
        "sha256="
        + hmac.new(
            settings.twitch.webhook_secret.get_secret_value().encode(),
            f"{msg_id}{msg_ts}".encode() + raw,
            hashlib.sha256,
        ).hexdigest()
    )
    return raw, {
        "Content-Type": "application/json",
        "Twitch-Eventsub-Message-Id": msg_id,
        "Twitch-Eventsub-Message-Timestamp": msg_ts,
        "Twitch-Eventsub-Message-Type": message_type,
        "Twitch-Eventsub-Message-Signature": signature,
        "Twitch-Eventsub-Subscription-Type": sub_type,
    }


class World:
    """Зависимости роута: диспетчер, чат-бот, уведомления и MQTT — фейки."""

    def __init__(self) -> None:
        self.chat_bot = SimpleNamespace(on_message=AsyncMock())
        self.mqtt = SimpleNamespace(publish=AsyncMock())
        self.service = SimpleNamespace(
            **{spec["handler"]: AsyncMock() for spec in CHANNEL_EVENTS.values()},
            handle_revocation=AsyncMock(),
        )
        self.stream_notifications = SimpleNamespace(**{spec["handler"]: AsyncMock() for spec in STREAM_EVENTS.values()})
        self.cache = SimpleNamespace()

    def installed(self):
        return provide_overrides(
            eventsub_handler,
            {
                "chat_bot": self.chat_bot,
                "mqtt": self.mqtt,
                "service": self.service,
                "stream_notifications": self.stream_notifications,
                "cache": self.cache,
            },
        )


async def _deliver(client, body: dict | bytes, sub_type: str, **signing):
    raw, headers = _signed(body, sub_type, **signing)
    with World().installed():
        return await client.post(PATH, content=raw, headers=headers)


async def _deliver_and_settle(client, world: World, body: dict, sub_type: str):
    """Доставить событие и дать фоновой задаче выполниться."""
    raw, headers = _signed(body, sub_type)
    with world.installed():
        resp = await client.post(PATH, content=raw, headers=headers)
    for _ in range(5):
        await asyncio.sleep(0)
    return resp


def _pending_tasks() -> set[str]:
    return {task.get_name() for task in asyncio.all_tasks() - {asyncio.current_task()}}


# ── Валидация доставки ──────────────────────────────────────────────────────


async def test_challenge_is_answered_with_plain_text(client):
    """Подписка подтверждается эхом challenge — обработчики не запускаются."""
    world = World()
    body = _body("channel.follow", CHANNEL_EVENTS["channel.follow"]["condition"])
    body["challenge"] = "p7q9384u5y9834u5"
    raw, headers = _signed(body, "channel.follow", message_type="webhook_callback_verification")

    with world.installed():
        resp = await client.post(PATH, content=raw, headers=headers)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert resp.text == "p7q9384u5y9834u5"
    world.service.handle_follow.assert_not_awaited()
    world.mqtt.publish.assert_not_awaited()


async def test_stale_delivery_is_403(client):
    """Подпись верна, но метка доставки старше допуска: повтор перехваченного вебхука не проходит."""
    spec = CHANNEL_EVENTS["channel.follow"]

    resp = await _deliver(
        client,
        _body("channel.follow", spec["condition"], spec["event"]),
        "channel.follow",
        ts=datetime.now(UTC) - timedelta(minutes=11),
    )

    assert resp.status_code == 403


async def test_bad_signature_is_403(client):
    spec = CHANNEL_EVENTS["channel.follow"]
    raw, headers = _signed(_body("channel.follow", spec["condition"], spec["event"]), "channel.follow")
    headers["Twitch-Eventsub-Message-Signature"] = "sha256=" + "0" * 64

    with World().installed():
        resp = await client.post(PATH, content=raw, headers=headers)

    assert resp.status_code == 403


async def test_missing_signature_header_is_rejected(client):
    spec = CHANNEL_EVENTS["channel.follow"]
    raw, headers = _signed(_body("channel.follow", spec["condition"], spec["event"]), "channel.follow")
    del headers["Twitch-Eventsub-Message-Signature"]

    with World().installed():
        resp = await client.post(PATH, content=raw, headers=headers)

    assert resp.status_code == 422


async def test_unknown_subscription_type_is_400(client):
    resp = await _deliver(client, _body("channel.hype_train.begin", OWN_CHANNEL, {}), "channel.hype_train.begin")

    assert resp.status_code == 400


async def test_body_that_is_not_json_is_400(client):
    """Подпись верна, а тело не разбирается как JSON: 400 без трейсбека с телом вебхука внутри."""
    resp = await _deliver(client, b'{"subscription": ', "channel.follow")

    assert resp.status_code == 400


# ── События канала ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("sub_type", sorted(CHANNEL_EVENTS))
async def test_channel_event_reaches_its_handler_without_leaking_tasks(client, sub_type):
    spec = CHANNEL_EVENTS[sub_type]
    world = World()

    resp = await _deliver_and_settle(client, world, _body(sub_type, spec["condition"], spec["event"]), sub_type)

    assert resp.status_code == 204
    handler = getattr(world.service, spec["handler"])
    handler.assert_awaited_once()
    payload = handler.await_args.args[0]
    assert payload.subscription.type == sub_type
    assert _pending_tasks() == set()
    for other in CHANNEL_EVENTS.values():
        if other["handler"] != spec["handler"]:
            getattr(world.service, other["handler"]).assert_not_awaited()


@pytest.mark.parametrize("sub_type", sorted(STREAM_EVENTS))
async def test_stream_event_is_awaited_before_response(client, sub_type):
    spec = STREAM_EVENTS[sub_type]
    world = World()

    resp = await _deliver_and_settle(client, world, _body(sub_type, OWN_CHANNEL, spec["event"]), sub_type)

    assert resp.status_code == 204
    handler = getattr(world.stream_notifications, spec["handler"])
    handler.assert_awaited_once()
    assert handler.await_args.args[0].event.broadcaster_user_id == int(BROADCASTER_ID)
    assert _pending_tasks() == set()


@pytest.mark.parametrize(("direct", "expected_calls"), [(True, 1), (False, 0)])
async def test_chat_message_reaches_chat_bot_only_in_direct_mode(client, monkeypatch, direct, expected_calls):
    """В прямом режиме сообщение обрабатывает сам сервис; иначе его получает подписчик MQTT."""
    monkeypatch.setattr(twitch_eventsub.settings.app, "direct_handle_messages", direct)
    world = World()

    resp = await _deliver_and_settle(
        client,
        world,
        _body(CHAT_SUBSCRIPTION_TYPE, {**OWN_CHANNEL, "user_id": 957818216}, CHAT_MESSAGE),
        CHAT_SUBSCRIPTION_TYPE,
    )

    assert resp.status_code == 204
    assert world.chat_bot.on_message.await_count == expected_calls
    world.mqtt.publish.assert_awaited_once()
    topic, event = world.mqtt.publish.await_args.args
    assert topic == f"twitch/{BROADCASTER_ID}/message"
    assert event.message.text == "!кусь"
    assert _pending_tasks() == set()


async def test_raid_copy_is_published_to_mqtt(client):
    spec = CHANNEL_EVENTS["channel.raid"]
    world = World()

    await _deliver_and_settle(client, world, _body("channel.raid", spec["condition"], spec["event"]), "channel.raid")

    topic, payload = world.mqtt.publish.await_args.args
    assert topic == f"twitch/{BROADCASTER_ID}/raid"
    assert payload.event.viewers == 10
