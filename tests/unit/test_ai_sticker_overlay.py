"""Оверлей ИИ-стикеров (/overlay/ai-sticker): страница открывается без секрета —
ссылки в OBS у подключённых стримеров заведены без него (docs/overlays.md)."""

# ruff: noqa: S101, ARG001, ARG002

from unittest.mock import AsyncMock

import pytest

TEST_CHANNEL = 123456


@pytest.fixture(autouse=True)
def no_usage_touch(monkeypatch):
    monkeypatch.setattr("routers.web.overlays.touch_overlay_usage", AsyncMock())


async def test_ai_sticker_overlay_needs_no_secret(client):
    """Старая ссылка из OBS отдаёт страницу; канал и догоняющий опрос — без секрета."""
    params = {"channel_id": TEST_CHANNEL, "sticker_size": 128, "sticker_lifetime": 7}

    resp = await client.get("/overlay/ai-sticker", params=params)

    assert resp.status_code == 200
    html = resp.text
    assert "/sse/123456/ai-sticker" in html
    assert "api/user/not-shown-sticker-id?channel=123456" in html
    assert "const STICKER_SIZE = 128;" in html
    assert "const LIFE_TIME_MS = 7 * 1000;" in html
    assert "secret" not in html.lower()
