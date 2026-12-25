# ruff: noqa: S101, ARG001, ARG002

"""Статические страницы Twitch-расширения (routers/web/extension.py): iframe панели и конфигурации
отдаются без сессии; конфигурационная кэшируется на неделю."""

import pytest

PAGES = [
    ("/extension/panel.html", None),
    ("/extension/control.html", "public, max-age=604800"),
]


@pytest.mark.parametrize(("path", "cache_control"), PAGES)
async def test_extension_page_is_served_without_session(client, path, cache_control):
    resp = await client.get(path)

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "<html" in resp.text.lower()
    assert resp.headers.get("cache-control") == cache_control
