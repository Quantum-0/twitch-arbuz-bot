# ruff: noqa: S101, ARG001, ARG002

"""Вебхук Словотрона (routers/api/slovotron_webhook.py): preflight CORS, проверка overlay_secret
канала, публикация события в MQTT."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from routers.api.slovotron_webhook import slovotron_webhook
from schemas.slovotron import SlovotronNewWebhookSchema, SlovotronTipWebhookSchema, SlovotronWinWebhookSchema
from tests.unit.test_user_api import provide_overrides
from utils.overlay_secret import compute_legacy_overlay_secret

WEBHOOK = "/api/webhook/slovotron"
CORS_HEADERS = {
    "access-control-allow-origin": "https://slovotron.fra3a.ru",
    "access-control-allow-methods": "POST, OPTIONS",
    "access-control-allow-headers": "Content-Type, Authorization",
}
LEGACY_SECRET = compute_legacy_overlay_secret("test_user")  # test_user без overlay_secret

PAYLOADS = {
    "game-new": (
        SlovotronNewWebhookSchema,
        {"challenge_id": "c66acc72-258f-4bd5-823d-23fadc70ab6a", "secret_word": "медь"},
    ),
    "game-win": (
        SlovotronWinWebhookSchema,
        {
            "winner": {"login": "viewer", "display_name": "Viewer"},
            "winning_word": "медь",
            "attempts_used": 2,
            "unique_words": 2,
            "repeated_words": 0,
            "round_duration_sec": 37,
        },
    ),
    "game-tip": (
        SlovotronTipWebhookSchema,
        {"tip_word": "водолаз", "tip_distance": 150, "challenge_id": "88d617f7-cb77-456f-8871-6f22c642fea9"},
    ),
}


def _body(**fields) -> dict:
    event = fields.get("event", "game-new")
    body = {
        "channel": "test_user",
        "secret": str(LEGACY_SECRET),
        "event": event,
        "data": PAYLOADS.get(event, (None, {}))[1],
    }
    body.update(fields)
    return body


def _mqtt() -> SimpleNamespace:
    return SimpleNamespace(publish=AsyncMock())


def _assert_cors(resp) -> None:
    assert {name: resp.headers[name] for name in CORS_HEADERS} == CORS_HEADERS


async def test_preflight_is_answered_without_auth(client):
    resp = await client.options(WEBHOOK)

    assert resp.status_code == 204
    _assert_cors(resp)


@pytest.mark.parametrize("event", sorted(PAYLOADS))
async def test_event_is_published_to_channel_topic(client, test_user, event):
    """Вебхук приходит из OBS-оверлея без сессии: канал узнаётся по ``channel`` + overlay_secret."""
    mqtt = _mqtt()

    with provide_overrides(slovotron_webhook, {"mqtt": mqtt}):
        resp = await client.post(WEBHOOK, json=_body(event=event))

    assert resp.status_code == 204
    _assert_cors(resp)
    mqtt.publish.assert_awaited_once()
    topic, payload = mqtt.publish.await_args.args
    assert topic == f"slovotron/{event}/test_user"
    assert isinstance(payload, PAYLOADS[event][0])
    assert payload.channel == "test_user"


@pytest.mark.parametrize(
    "fields",
    [
        {"event": "game-over"},
        {"secret": None},
        {"secret": "not-a-uuid"},
        {"channel": None},
        {"data": {}},
    ],
)
async def test_invalid_payload_is_422_and_not_published(client, test_user, fields):
    mqtt = _mqtt()

    with provide_overrides(slovotron_webhook, {"mqtt": mqtt}):
        resp = await client.post(WEBHOOK, json=_body(**fields))

    assert resp.status_code == 422
    mqtt.publish.assert_not_awaited()


async def test_unknown_channel_is_404(client, test_user):
    mqtt = _mqtt()

    with provide_overrides(slovotron_webhook, {"mqtt": mqtt}):
        resp = await client.post(WEBHOOK, json=_body(channel="nobody_here"))

    assert resp.status_code == 404
    mqtt.publish.assert_not_awaited()


async def test_wrong_secret_is_403(client, test_user):
    """Секрет чужого канала не подходит: событие в чужой топик не попадает."""
    mqtt = _mqtt()

    with provide_overrides(slovotron_webhook, {"mqtt": mqtt}):
        resp = await client.post(WEBHOOK, json=_body(secret=str(uuid4())))

    assert resp.status_code == 403
    mqtt.publish.assert_not_awaited()


async def test_reset_secret_revokes_old_webhook_secret(client, test_user, db_session):
    """После сброса секрета в панели Словотрон со старым ``webhook_secret`` больше не принимается."""
    new_secret = uuid4()
    test_user.overlay_secret = new_secret
    await db_session.commit()
    mqtt = _mqtt()

    with provide_overrides(slovotron_webhook, {"mqtt": mqtt}):
        stale = await client.post(WEBHOOK, json=_body())
        fresh = await client.post(WEBHOOK, json=_body(secret=str(new_secret)))

    assert stale.status_code == 403
    assert fresh.status_code == 204
    mqtt.publish.assert_awaited_once()
