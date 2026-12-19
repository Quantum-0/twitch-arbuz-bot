# ruff: noqa: S101, ARG001, ARG002

"""Защита cookie-сессии: флаги cookie из конфигурации и отказ межсайтовым изменяющим
запросам (``SessionCrossSiteGuardMiddleware``, ``main.py``)."""

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from starlette.middleware.sessions import SessionMiddleware

from config import settings
from main import SESSION_COOKIE_NAME, SessionCrossSiteGuardMiddleware, app

# POST под user_auth: без подписанной сессии он отвечает 401 — до авторизации запрос
# доходит только если middleware его пропустил.
POST_PATH = "/api/user/riot/unlink"
SESSION_COOKIE = f"{SESSION_COOKIE_NAME}=signed-value"
REJECTED = {"detail": "Cross-site request rejected"}

# Запросы клиентом с base_url http://test: Host = test.
POST_CASES = [
    # Чужой сайт — по любому из двух признаков.
    ({"Cookie": SESSION_COOKIE, "Sec-Fetch-Site": "cross-site"}, True),
    ({"Cookie": SESSION_COOKIE, "Origin": "https://evil.example"}, True),
    # Та же site (поддомен), но чужой origin: SameSite=Lax такое не останавливает.
    ({"Cookie": SESSION_COOKIE, "Sec-Fetch-Site": "same-site", "Origin": "https://sibling.test"}, True),
    ({"Cookie": SESSION_COOKIE, "Origin": "null"}, True),
    # X-Forwarded-Host подделан под чужой origin: прокси его не ставит, доверять нельзя.
    ({"Cookie": SESSION_COOKIE, "Origin": "https://site.example", "X-Forwarded-Host": "site.example"}, True),
    # Свои: тот же хост, что у Host запроса, или без признаков чужого сайта.
    ({"Cookie": SESSION_COOKIE, "Sec-Fetch-Site": "same-origin", "Origin": "http://test"}, False),
    ({"Cookie": SESSION_COOKIE, "Origin": "http://test"}, False),
    ({"Cookie": SESSION_COOKIE, "Origin": "http://test", "X-Forwarded-Host": "elsewhere.example"}, False),
    ({"Cookie": SESSION_COOKIE}, False),
    # Без cookie сессии запрос ею не аутентифицирован — оверлеи OBS, вебхуки, расширение Twitch.
    ({"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"}, False),
    ({"Cookie": f"theme=dark; x{SESSION_COOKIE_NAME}=1", "Sec-Fetch-Site": "cross-site"}, False),
]


def _middleware(cls):
    return next(m for m in app.user_middleware if m.cls is cls)


# ── Флагы cookie ────────────────────────────────────────────────────────────


def test_session_cookie_flags_come_from_config():
    kwargs = _middleware(SessionMiddleware).kwargs

    assert kwargs["https_only"] is settings.app.session_cookie_https_only
    assert kwargs["same_site"] == "lax"
    assert kwargs["session_cookie"] == SESSION_COOKIE_NAME


@pytest.mark.parametrize("https_only", [True, False])
async def test_session_cookie_carries_flags(https_only: bool):
    """Secure — только с https_only (на проде его включает SESSION_COOKIE_HTTPS_ONLY);
    HttpOnly и SameSite=Lax — всегда."""
    application = FastAPI()
    application.add_middleware(SessionMiddleware, secret_key="test-secret", https_only=https_only, same_site="lax")

    @application.post("/login")
    async def login(request: Request) -> dict[str, bool]:
        request.session["user_id"] = "1"
        return {"ok": True}

    async with AsyncClient(transport=ASGITransport(app=application), base_url="https://test") as ac:
        resp = await ac.post("/login")

    cookie = resp.headers["set-cookie"].lower()
    assert cookie.startswith(f"{SESSION_COOKIE_NAME}=")
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert ("secure" in cookie) is https_only


def test_cross_site_guard_wraps_session_middleware():
    """Guard снаружи SessionMiddleware: чужой запрос не доходит до чтения сессии."""
    order = [m.cls for m in app.user_middleware]

    assert order.index(SessionCrossSiteGuardMiddleware) < order.index(SessionMiddleware)


# ── Межсайтовые изменяющие запросы ──────────────────────────────────────────


@pytest.mark.parametrize(("headers", "rejected"), POST_CASES)
async def test_post_with_session_cookie(client, headers, rejected):
    resp = await client.post(POST_PATH, headers=headers)

    if rejected:
        assert resp.status_code == 403
        assert resp.json() == REJECTED
    else:
        assert resp.status_code != 403  # дошёл до авторизации


async def test_cross_site_get_is_not_touched(client):
    """SameSite=Lax пускает cookie на межсайтовую навигацию (переход по ссылке) — и guard тоже."""
    resp = await client.get("/panel", headers={"Cookie": SESSION_COOKIE, "Sec-Fetch-Site": "cross-site"})

    assert resp.status_code != 403
