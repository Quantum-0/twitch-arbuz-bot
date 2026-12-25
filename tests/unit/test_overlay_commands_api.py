# ruff: noqa: S101, ARG001, ARG002

"""Временные команды оверлея и сброс overlay_secret (routers/api/user/overlay.py)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from routers.api.user.overlay import (
    TEMP_COMMANDS_TTL_S,
    register_custom_command,
)
from routers.web.pages import command_list_page
from services.cache import Cache
from tests.unit.fixtures.fake_redis import FakeRedis
from tests.unit.test_pants_service import add_site_user
from tests.unit.test_user_api import provide_overrides
from utils.overlay_secret import compute_legacy_overlay_secret

COMMANDS = "/api/user/overlay/custom-commands"
RESET_SECRET = "/api/user/overlay/reset-secret"
CHANNEL_ID = 123456
OWN_SECRET_HEADERS = {
    "X-Overlay-Secret": str(compute_legacy_overlay_secret("test_user"))
}  # test_user без overlay_secret


def _command(name: str = "!привет", channel_id: int = CHANNEL_ID) -> dict:
    return {"channel_id": channel_id, "name": name, "aliases": "привет, hi", "description": "Приветствие"}


class TestCustomCommands:
    async def test_requires_secret_header(self, client, test_user):
        resp = await client.post(COMMANDS, json=_command())

        assert resp.status_code == 401

    async def test_unknown_channel_is_404(self, client, test_user):
        resp = await client.post(COMMANDS, json=_command(channel_id=999), headers=OWN_SECRET_HEADERS)

        assert resp.status_code == 404

    async def test_wrong_secret_is_403(self, client, test_user):
        resp = await client.post(COMMANDS, json=_command(), headers={"X-Overlay-Secret": str(uuid4())})

        assert resp.status_code == 403

    async def test_command_is_stored_for_overlay(self, client, test_user):
        """Оверлей читает команду из Redis: русские тексты не превращаются в esc-последовательности."""
        redis = FakeRedis()

        with provide_overrides(register_custom_command, {"cache": Cache(redis)}):
            resp = await client.post(COMMANDS, json=_command(), headers=OWN_SECRET_HEADERS)

        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        key = f"cache:overlay_cmds:{CHANNEL_ID}:!привет"
        assert json.loads(redis.values[key]) == {
            "name": "!привет",
            "aliases": "привет, hi",
            "description": "Приветствие",
        }
        assert redis.ttls[key] == TEMP_COMMANDS_TTL_S

    async def test_rate_limit_is_per_channel_and_command(self, client, test_user):
        """Оверлей перерегистрирует команды каждые 5 минут: повтор той же команды мягко гасится,
        другие команды канала это не задевает (contract chat-listener.js)."""
        with provide_overrides(register_custom_command, {"cache": Cache(FakeRedis())}):
            first = await client.post(COMMANDS, json=_command("!а"), headers=OWN_SECRET_HEADERS)
            repeat = await client.post(COMMANDS, json=_command("!а"), headers=OWN_SECRET_HEADERS)
            other = await client.post(COMMANDS, json=_command("!б"), headers=OWN_SECRET_HEADERS)

        assert [resp.status_code for resp in (first, repeat, other)] == [200, 200, 200]
        assert [resp.json()["status"] for resp in (first, repeat, other)] == ["ok", "rate_limited", "ok"]

    @pytest.mark.parametrize(
        "patch",
        [
            {"name": "x" * 65},
            {"aliases": "a" * 257},
            {"description": "d" * 257},
            {"name": 1},
            {"channel_id": "not-an-int"},
        ],
    )
    async def test_command_fields_are_bounded(self, client, test_user, patch):
        with provide_overrides(register_custom_command, {"cache": Cache(FakeRedis())}):
            resp = await client.post(COMMANDS, json={**_command(), **patch}, headers=OWN_SECRET_HEADERS)

        assert resp.status_code == 422


class TestResetSecret:
    async def test_requires_session(self, client, test_user):
        resp = await client.post(RESET_SECRET)

        assert resp.status_code == 401

    async def test_new_secret_is_random_and_persisted(self, client, user_auth_mock, test_user, db_session):
        old_secret = uuid4()
        test_user.overlay_secret = old_secret
        await db_session.commit()

        resp = await client.post(RESET_SECRET)

        assert resp.status_code == 200
        new_secret = resp.json()["overlay_secret"]
        await db_session.refresh(test_user, ["overlay_secret"])
        assert str(test_user.overlay_secret) == new_secret
        assert new_secret != str(old_secret)

    async def test_old_secret_stops_working(self, client, user_auth_mock, test_user, db_session):
        """Смысл сброса: ссылки оверлеев со старым секретом (OBS, книжки закладок) перестают регистрировать команды."""
        old_secret = uuid4()
        test_user.overlay_secret = old_secret
        await db_session.commit()

        new_secret = (await client.post(RESET_SECRET)).json()["overlay_secret"]

        with provide_overrides(register_custom_command, {"cache": Cache(FakeRedis())}):
            stale = await client.post(COMMANDS, json=_command(), headers={"X-Overlay-Secret": str(old_secret)})
            fresh = await client.post(COMMANDS, json=_command("!новая"), headers={"X-Overlay-Secret": new_secret})

        assert stale.status_code == 403
        assert fresh.status_code == 200


class TestCommandList:
    async def test_registered_command_is_listed_for_its_channel_only(self, client, test_user, db_session):
        """Временные команды оверлея попадают в /cmdlist своего канала; чужой канал их не видит."""
        cache = Cache(FakeRedis())
        # Обработчик дополняет список команд временными — фейк отдаёт новый список на каждый вызов.
        chat_bot = SimpleNamespace(get_commands=AsyncMock(side_effect=lambda *_: []))
        await add_site_user(db_session, 777, "other_channel")

        with (
            provide_overrides(register_custom_command, {"cache": cache}),
            provide_overrides(command_list_page, {"cache": cache, "chat_bot": chat_bot}),
        ):
            await client.post(COMMANDS, json=_command(), headers=OWN_SECRET_HEADERS)
            own = await client.get("/cmdlist", params={"streamer": "test_user"})
            other = await client.get("/cmdlist", params={"streamer": "other_channel"})

        assert own.status_code == 200
        for marker in ("!привет", "Приветствие"):
            assert marker in own.text
        assert other.status_code == 200
        assert "!привет" not in other.text
