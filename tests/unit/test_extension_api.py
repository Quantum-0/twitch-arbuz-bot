# ruff: noqa: S101, ARG001, ARG002

"""API Twitch-расширения (routers/api/extension.py): сцены «визуальной новеллы» и отправка
команд из чата расширения — проверка JWT расширения, состав сцен, лимит чата."""

import base64
import copy
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest

from config import settings
from routers.api.extension import COMMAND_REGEX, STORY_DATA, get_scene, send_extension_chat
from services.cache import Cache
from tests.unit.fixtures.fake_redis import FakeRedis
from tests.unit.test_user_api import provide_overrides

CHANNEL_ID = 123456  # twitch_id фикстуры test_user
SCENE_PATH = f"/api/extension/scene/{CHANNEL_ID}"
CHAT_PATH = f"/api/extension/chat/{CHANNEL_ID}"
CHAT_COMMAND = "!кусь кого-нибудь"


def _extension_secret() -> bytes:
    return base64.b64decode(settings.twitch.extension_secret.get_secret_value())


def _signed(payload: dict, key: bytes) -> str:
    return jwt.encode(payload, key, algorithm="HS256")


def _token(channel_id: int | str = CHANNEL_ID, **claims: object) -> str:
    return _signed({"channel_id": channel_id, "user_id": "42", **claims}, _extension_secret())


def _auth(channel_id: int | str = CHANNEL_ID, **claims: object) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(channel_id, **claims)}"}


async def _request(client, method: str, headers: dict) -> httpx.Response:
    if method == "GET":
        return await client.get(f"{SCENE_PATH}/start", headers=headers)
    return await client.post(CHAT_PATH, json={"text": CHAT_COMMAND}, headers=headers)


def _online_world(cached: set[str]) -> tuple[SimpleNamespace, SimpleNamespace]:
    """Twitch и кэш для сцены bot_users: ``cached`` — что уже лежит в ``online_streams``."""
    twitch = SimpleNamespace(get_streams=AsyncMock(return_value={"test_user": {"id": 1}}))
    cache = SimpleNamespace(get_set=AsyncMock(return_value=cached), set_set=AsyncMock())
    return twitch, cache


# ── Авторизация: JWT расширения ─────────────────────────────────────────────


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "abc"},
        {"Authorization": "Bearer not-a-jwt"},
        {"Authorization": f"Bearer {_signed({'channel_id': CHANNEL_ID, 'user_id': '42'}, b'another-secret')}"},
    ],
)
async def test_missing_or_invalid_token_is_401(client, method, headers):
    resp = await _request(client, method, headers)

    assert resp.status_code == 401


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_token_of_another_channel_is_403(client, method):
    """Токен подписан верно, но выдан для другого канала: сцена и чужой чат недоступны."""
    resp = await _request(client, method, _auth(999))

    assert resp.status_code == 403


# ── GET /scene/{channel_id}/{scene_key} ─────────────────────────────────────


async def test_unknown_scene_is_404(client):
    resp = await client.get(f"{SCENE_PATH}/no_such_scene", headers=_auth())

    assert resp.status_code == 404


async def test_static_scene_is_returned_untouched(client):
    before = copy.deepcopy(STORY_DATA["start"])

    resp = await client.get(f"{SCENE_PATH}/start", headers=_auth())

    assert resp.status_code == 200
    assert resp.json() == {"success": True, "scene": before}


async def test_about_commands_hides_try_button_when_no_command_enabled(client, test_user):
    resp = await client.get(f"{SCENE_PATH}/about_commands", headers=_auth())

    assert resp.status_code == 200
    targets = [choice.get("next_step") for choice in resp.json()["scene"]["choices"]]
    assert targets  # остальные кнопки на месте
    assert "try_command" not in targets


async def test_about_commands_keeps_try_button_when_some_command_enabled(client, test_user, db_session):
    test_user.settings.enable_lick = True
    await db_session.commit()

    resp = await client.get(f"{SCENE_PATH}/about_commands", headers=_auth())

    assert "try_command" in [choice.get("next_step") for choice in resp.json()["scene"]["choices"]]


async def test_try_command_unavailable_when_all_commands_disabled(client, test_user):
    resp = await client.get(f"{SCENE_PATH}/try_command", headers=_auth())

    assert resp.status_code == 200
    assert resp.json()["scene"] == STORY_DATA["try_command_unavailable"]


async def test_try_command_builds_choices_for_enabled_commands_only(client, test_user, db_session):
    test_user.settings.enable_bite = True
    test_user.settings.enable_banana = True
    await db_session.commit()

    resp = await client.get(f"{SCENE_PATH}/try_command", headers=_auth())

    assert resp.status_code == 200
    choices = resp.json()["scene"]["choices"]
    assert [choice["text"] for choice in choices] == ["!кусь", "!банан"]
    for choice in choices:
        assert choice["action"] == "send_chat"
        assert choice["next_step"] == "try_command_done"
        assert re.match(COMMAND_REGEX, choice["command"])
        assert choice["command"].startswith(choice["text"] + " ")
    # Кнопки собраны в копии сцены — шаблон в модуле остался пустым.
    assert STORY_DATA["try_command"]["choices"] == []


async def test_bot_users_scene_names_streamers_and_caches_online_list(client, test_user):
    """Кэша онлайн-стримов нет: список берётся у Twitch и записывается на 5 минут."""
    twitch, cache = _online_world(cached=set())

    with provide_overrides(get_scene, {"twitch": twitch, "cache": cache}):
        resp = await client.get(f"{SCENE_PATH}/bot_users", headers=_auth())

    assert resp.status_code == 200
    assert resp.json()["scene"]["text"] == "Мной пользуются уже 1 человек! Вот некоторые из них: test_user"
    twitch.get_streams.assert_awaited_once_with(["test_user"])
    cache.set_set.assert_awaited_once_with("online_streams", {"test_user"}, ttl=300)


async def test_bot_users_scene_uses_cached_online_list(client, test_user):
    twitch, cache = _online_world(cached={"somebody_else"})

    with provide_overrides(get_scene, {"twitch": twitch, "cache": cache}):
        resp = await client.get(f"{SCENE_PATH}/bot_users", headers=_auth())

    assert resp.status_code == 200
    assert "1 человек" in resp.json()["scene"]["text"]
    twitch.get_streams.assert_not_awaited()
    cache.set_set.assert_not_awaited()


# ── POST /chat/{channel_id} ─────────────────────────────────────────────────


def _chat_world(status_code: int = 204) -> tuple[SimpleNamespace, Cache]:
    twitch = SimpleNamespace(
        send_extension_chat_message=AsyncMock(
            return_value=SimpleNamespace(status_code=status_code, text="twitch said no")
        )
    )
    return twitch, Cache(FakeRedis())


class TestExtensionChat:
    async def test_whitelisted_command_is_sent_to_twitch(self, client):
        twitch, cache = _chat_world()

        with provide_overrides(send_extension_chat, {"twitch": twitch, "cache": cache}):
            resp = await client.post(CHAT_PATH, json={"text": CHAT_COMMAND}, headers=_auth())

        assert resp.status_code == 200
        assert resp.json() == {"success": True}
        twitch.send_extension_chat_message.assert_awaited_once_with(
            broadcaster_id=str(CHANNEL_ID), text=CHAT_COMMAND, user_id="42"
        )

    @pytest.mark.parametrize("text", ["!ЛИЗЬ стримера", "!банан @Quantum075Bot", "!Банан Кого-Нибудь"])
    async def test_command_matching_is_case_insensitive(self, client, text):
        twitch, cache = _chat_world()

        with provide_overrides(send_extension_chat, {"twitch": twitch, "cache": cache}):
            resp = await client.post(CHAT_PATH, json={"text": text}, headers=_auth())

        assert resp.status_code == 200
        twitch.send_extension_chat_message.assert_awaited_once()
        assert twitch.send_extension_chat_message.await_args.kwargs["text"] == text

    @pytest.mark.parametrize(
        "text", ["!кусь", "!кусь @someone", "!обнять стримера", "привет", "!кусь  кого-нибудь", "!кусь кого-нибудь "]
    )
    async def test_anything_but_whitelisted_commands_is_400(self, client, text):
        """Расширение может отправить в чат ровно одну из интерактивных команд с фиксированной целью."""
        twitch, cache = _chat_world()

        with provide_overrides(send_extension_chat, {"twitch": twitch, "cache": cache}):
            resp = await client.post(CHAT_PATH, json={"text": text}, headers=_auth())

        assert resp.status_code == 400
        twitch.send_extension_chat_message.assert_not_awaited()

    @pytest.mark.parametrize("payload", [{}, {"text": ""}, {"text": "x" * 281}, {"text": 42}])
    async def test_invalid_body_is_422(self, client, payload):
        twitch, cache = _chat_world()

        with provide_overrides(send_extension_chat, {"twitch": twitch, "cache": cache}):
            resp = await client.post(CHAT_PATH, json=payload, headers=_auth())

        assert resp.status_code == 422
        twitch.send_extension_chat_message.assert_not_awaited()

    async def test_missing_user_id_in_token_is_sent_as_empty_string(self, client):
        twitch, cache = _chat_world()
        token = _signed({"channel_id": CHANNEL_ID}, _extension_secret())

        with provide_overrides(send_extension_chat, {"twitch": twitch, "cache": cache}):
            resp = await client.post(
                CHAT_PATH, json={"text": CHAT_COMMAND}, headers={"Authorization": f"Bearer {token}"}
            )

        assert resp.status_code == 200
        assert twitch.send_extension_chat_message.await_args.kwargs["user_id"] == ""

    async def test_rate_limit_is_12_per_minute_per_channel(self, client):
        twitch, cache = _chat_world()

        with provide_overrides(send_extension_chat, {"twitch": twitch, "cache": cache}):
            statuses = [
                (await client.post(CHAT_PATH, json={"text": CHAT_COMMAND}, headers=_auth())).status_code
                for _ in range(12)
            ]
            limited = await client.post(CHAT_PATH, json={"text": CHAT_COMMAND}, headers=_auth())

            assert statuses == [200] * 12
            assert limited.status_code == 429
            # 13-й запрос поверх лимита до Twitch не дошёл.
            assert twitch.send_extension_chat_message.await_count == 12

            other_channel = await client.post(
                "/api/extension/chat/999", json={"text": CHAT_COMMAND}, headers=_auth(999)
            )

        assert other_channel.status_code == 200  # лимит у каждого канала свой

    @pytest.mark.parametrize(("upstream_status", "expected_status"), [(400, 400), (401, 401), (500, 502), (503, 502)])
    async def test_twitch_errors_are_mapped_and_explained(self, client, upstream_status, expected_status):
        twitch, cache = _chat_world(status_code=upstream_status)

        with provide_overrides(send_extension_chat, {"twitch": twitch, "cache": cache}):
            resp = await client.post(CHAT_PATH, json={"text": CHAT_COMMAND}, headers=_auth())

        assert resp.status_code == expected_status
        assert "twitch said no" in resp.json()["detail"]
