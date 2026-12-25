# ruff: noqa: S101, ARG001, ARG002

"""Ачивки из оверлеев (routers/api/user/achievements.py): пасхалка точек (по сессии) и репорт обрыва
«Звёздочки» (по overlay_secret, не чаще одного за 10 минут на канал)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from routers.api.user.achievements import easter_dots, star_break
from services.cache import Cache
from tests.unit.fixtures.fake_redis import FakeRedis
from tests.unit.test_user_api import provide_overrides
from utils.overlay_secret import compute_legacy_overlay_secret

DOTS = "/api/user/achievements/easter-dots"
STAR = "/api/user/achievements/star-break"
CHANNEL_ID = 123456
OWN_SECRET_HEADERS = {
    "X-Overlay-Secret": str(compute_legacy_overlay_secret("test_user"))
}  # test_user без overlay_secret


class TestEasterDots:
    async def test_requires_session(self, client, test_user):
        resp = await client.post(DOTS)

        assert resp.status_code == 401

    async def test_unlocks_achievement_for_the_user(self, client, user_auth_mock, test_user):
        achievements = SimpleNamespace(unlock=AsyncMock())

        with provide_overrides(easter_dots, {"achievements": achievements}):
            resp = await client.post(DOTS)

        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        achievements.unlock.assert_awaited_once_with(test_user.twitch_id, "easter_dots")


class TestStarBreak:
    async def test_requires_secret_header(self, client, test_user):
        resp = await client.post(STAR, json={"channel_id": CHANNEL_ID})

        assert resp.status_code == 401

    async def test_unknown_channel_is_404(self, client, test_user):
        resp = await client.post(STAR, json={"channel_id": 999}, headers=OWN_SECRET_HEADERS)

        assert resp.status_code == 404

    async def test_wrong_secret_is_403(self, client, test_user):
        resp = await client.post(STAR, json={"channel_id": CHANNEL_ID}, headers={"X-Overlay-Secret": str(uuid4())})

        assert resp.status_code == 403

    @pytest.mark.parametrize("payload", [{}, {"channel_id": 0}, {"channel_id": "abc"}])
    async def test_channel_id_is_required_positive_integer(self, client, test_user, payload):
        resp = await client.post(STAR, json=payload, headers=OWN_SECRET_HEADERS)

        assert resp.status_code == 422

    async def test_break_is_counted_once_per_window(self, client, test_user):
        """Оверлей шлёт репорт при каждом обрыве: повтор в окне 10 минут ачивку не начисляет заново."""
        achievements = SimpleNamespace(unlock=AsyncMock())

        with provide_overrides(star_break, {"cache": Cache(FakeRedis()), "achievements": achievements}):
            first = await client.post(STAR, json={"channel_id": CHANNEL_ID}, headers=OWN_SECRET_HEADERS)
            repeat = await client.post(STAR, json={"channel_id": CHANNEL_ID}, headers=OWN_SECRET_HEADERS)

        assert first.status_code == 200
        assert first.json() == {"status": "ok"}
        assert repeat.status_code == 200  # мягкий ответ: OBS не различает 429
        assert repeat.json() == {"status": "rate_limited"}
        achievements.unlock.assert_awaited_once_with(str(CHANNEL_ID), "star_torn")
