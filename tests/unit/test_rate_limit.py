# ruff: noqa: S101, ARG001, ARG002

"""Лимиты с отказом при сбое Redis: ``routers.helpers.enforce_rate_limit`` и роуты без своего
файла тестов (бан, временные команды оверлея, чат расширения).

Недоступный Redis раньше пропускал запрос поверх лимита (fail-open); теперь — 503, и
защищаемое действие (бан, запрос к Twitch, запись в Redis) не выполняется.
"""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import jwt
import pytest
from fastapi import HTTPException
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeout

from config import settings
from routers.api.bans import create_ban
from routers.api.extension import send_extension_chat
from routers.api.user.overlay import register_custom_command
from routers.helpers import enforce_rate_limit
from services.cache import Cache
from tests.unit.fixtures.fake_redis import BrokenRedis, FakeRedis
from tests.unit.test_user_api import provide_overrides
from utils.overlay_secret import compute_legacy_overlay_secret

# test_user без overlay_secret: его секрет — legacy-значение (utils/overlay_secret.py).
OVERLAY_SECRET_HEADERS = {"X-Overlay-Secret": str(compute_legacy_overlay_secret("test_user"))}


def cache_down() -> SimpleNamespace:
    """Кэш с недоступным Redis: проверка лимита бросает, как Cache.check_rate_limit."""
    return SimpleNamespace(check_rate_limit=AsyncMock(side_effect=RedisError("down")))


# ── enforce_rate_limit ──────────────────────────────────────────────────────


async def test_helper_passes_limit_and_reports_exceeded():
    cache = SimpleNamespace(check_rate_limit=AsyncMock(return_value=False))

    assert await enforce_rate_limit(cache, "k", limit=3, window_s=60) is False
    cache.check_rate_limit.assert_awaited_once_with("k", 3, 60)


@pytest.mark.parametrize("error", [RedisError("down"), RedisTimeout("slow")])
async def test_helper_turns_redis_error_into_503(error):
    """Сбой Redis (обрыв, таймаут) — 503, а не «лимит не превышен»."""
    cache = SimpleNamespace(check_rate_limit=AsyncMock(side_effect=error))

    with pytest.raises(HTTPException) as exc_info:
        await enforce_rate_limit(cache, "k", limit=3, window_s=60)

    assert exc_info.value.status_code == 503


async def test_helper_does_not_mask_programming_error():
    """Баг в кэше — не сбой Redis: остаётся 500 с трейсом, а не «сервис недоступен»."""
    cache = SimpleNamespace(check_rate_limit=AsyncMock(side_effect=TypeError("bug")))

    with pytest.raises(TypeError):
        await enforce_rate_limit(cache, "k", limit=3, window_s=60)


async def test_helper_end_to_end_with_real_cache():
    """Цепочка целиком: Cache поверх недоступного Redis → помощник → 503."""
    with pytest.raises(HTTPException) as exc_info:
        await enforce_rate_limit(Cache(BrokenRedis(RedisError("down"))), "k", limit=3, window_s=60)

    assert exc_info.value.status_code == 503


# ── POST /api/bans ──────────────────────────────────────────────────────────


async def test_create_ban_is_503_when_redis_down(client, user_auth_mock):
    bans_service, twitch = Mock(), Mock(get_bot_user_by_login=AsyncMock())

    with provide_overrides(create_ban, {"bans_service": bans_service, "twitch": twitch, "cache": cache_down()}):
        resp = await client.post("/api/bans", json={"login": "someone", "features": ["chat_bot"]})

    assert resp.status_code == 503
    # Лимит стоит первым: до Twitch (общий bot-токен) и до бана дело не дошло.
    twitch.get_bot_user_by_login.assert_not_awaited()
    assert bans_service.mock_calls == []


# ── POST /api/user/overlay/custom-commands ─────────────────────────────────


def _custom_command(client):
    return client.post(
        "/api/user/overlay/custom-commands",
        json={"channel_id": 123456, "name": "hi", "aliases": "привет", "description": "приветствие"},
        headers=OVERLAY_SECRET_HEADERS,
    )


async def test_register_custom_command_is_503_when_redis_down(client, test_user):
    cache = cache_down()
    cache.set_str = AsyncMock()

    with provide_overrides(register_custom_command, {"cache": cache}):
        resp = await _custom_command(client)

    assert resp.status_code == 503
    cache.set_str.assert_not_awaited()


async def test_register_custom_command_keeps_soft_rate_limited_response(client, test_user):
    """Оверлей в OBS обновляет команды каждые 5 минут и не различает 429: ответ «слишком
    часто» остаётся мягким — 200 + status=rate_limited (contract chat-listener.js)."""
    with provide_overrides(register_custom_command, {"cache": Cache(FakeRedis())}):
        first = await _custom_command(client)
        second = await _custom_command(client)

    assert first.status_code == 200
    assert first.json() == {"status": "ok"}
    assert second.status_code == 200
    assert second.json() == {"status": "rate_limited"}


# ── POST /api/extension/chat/{channel_id} ──────────────────────────────────


def _extension_token(channel_id: int) -> str:
    secret = base64.b64decode(settings.twitch.extension_secret.get_secret_value())
    return jwt.encode({"channel_id": channel_id, "user_id": "42"}, secret, algorithm="HS256")


async def test_extension_chat_is_503_when_redis_down(client):
    twitch = Mock(send_extension_chat_message=AsyncMock())

    with provide_overrides(send_extension_chat, {"twitch": twitch, "cache": cache_down()}):
        resp = await client.post(
            "/api/extension/chat/123456",
            json={"text": "!кусь кого-нибудь"},
            headers={"Authorization": f"Bearer {_extension_token(123456)}"},
        )

    assert resp.status_code == 503
    twitch.send_extension_chat_message.assert_not_awaited()
