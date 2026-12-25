# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002

"""Привязка личного Telegram (routers/web/telegram_routes.py): начало OIDC-флоу и колбэк —
state + PKCE в сессии, отказ на подмену state и повтор, привязка аккаунта после обмена code."""

import json
from base64 import b64decode, b64encode
from urllib.parse import parse_qs, urlsplit

import itsdangerous
import pytest
from pydantic import SecretStr
from starlette.middleware.sessions import SessionMiddleware

from config import settings
from main import app
from routers.web.telegram_routes import telegram_auth, telegram_callback
from services.telegram_oidc import (
    TELEGRAM_AUTH_ENDPOINT,
    TELEGRAM_CALLBACK_PATH,
    TELEGRAM_LOGIN_SCOPES,
    TelegramLoginService,
)
from tests.unit.test_user_api import provide_overrides

AUTH = "/auth/telegram"
CALLBACK = TELEGRAM_CALLBACK_PATH
PANEL = "/panel/telegram"
STATE_KEY = "tg_oidc_state"
VERIFIER_KEY = "tg_oidc_verifier"
CLIENT_ID = 123456789
CLIENT_SECRET = "test-secret"
CLAIMS = {"id": 987654321, "name": "John Doe", "username": "johndoe"}


class FakeLogin(TelegramLoginService):
    """Настоящие построение URL и PKCE; обмен code заменён — сети нет."""

    def __init__(self, claims: dict | None) -> None:
        self.claims = claims
        self.exchanges: list[tuple[str, str]] = []

    async def exchange_code(self, code: str, code_verifier: str) -> dict | None:
        self.exchanges.append((code, code_verifier))
        return self.claims


@pytest.fixture
def configured(monkeypatch) -> None:
    monkeypatch.setattr(settings.telegram, "login_client_id", CLIENT_ID)
    monkeypatch.setattr(settings.telegram, "login_client_secret", SecretStr(CLIENT_SECRET))


@pytest.fixture
def unconfigured(monkeypatch) -> None:
    monkeypatch.setattr(settings.telegram, "login_client_id", None)
    monkeypatch.setattr(settings.telegram, "login_client_secret", SecretStr(""))


def _signer() -> itsdangerous.TimestampSigner:
    session_mw = next(m for m in app.user_middleware if m.cls is SessionMiddleware)
    return itsdangerous.TimestampSigner(str(session_mw.kwargs["secret_key"]))


def _cookie(**session: object) -> dict[str, str]:
    return {"session": _signer().sign(b64encode(json.dumps(session).encode("utf-8"))).decode("utf-8")}


def _session_of(resp) -> dict:
    """Содержимое сессионной cookie, которую ответ просит установить."""
    raw = resp.headers["set-cookie"].split(";")[0].removeprefix("session=")
    return json.loads(b64decode(_signer().unsign(raw)))


# ── GET /auth/telegram ──────────────────────────────────────────────────────


async def test_auth_requires_session(client):
    resp = await client.get(AUTH)

    assert resp.status_code == 401


async def test_auth_is_disabled_until_configured(client, test_user_cookie, unconfigured):
    """Без client_id/secret флоу выключен: пользователь сразу возвращается в панель, в Telegram не уходит."""
    with provide_overrides(telegram_auth, {"login": FakeLogin(CLAIMS)}):
        resp = await client.get(AUTH, cookies=test_user_cookie)

    assert resp.status_code == 307
    assert resp.headers["location"] == PANEL
    assert STATE_KEY not in _session_of(resp)


async def test_auth_redirects_to_telegram_with_state_and_pkce(client, test_user_cookie, configured):
    login = FakeLogin(CLAIMS)

    with provide_overrides(telegram_auth, {"login": login}):
        resp = await client.get(AUTH, cookies=test_user_cookie)

    assert resp.status_code == 307
    url = urlsplit(resp.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == TELEGRAM_AUTH_ENDPOINT
    query = {key: values[0] for key, values in parse_qs(url.query).items()}
    assert query["client_id"] == str(CLIENT_ID)
    assert query["redirect_uri"] == f"{settings.app.base_url.rstrip('/')}{CALLBACK}"
    assert query["response_type"] == "code"
    assert query["scope"] == TELEGRAM_LOGIN_SCOPES
    assert query["code_challenge_method"] == "S256"

    session = _session_of(resp)
    assert query["state"] == session[STATE_KEY]
    assert query["code_challenge"] == TelegramLoginService.pkce_challenge(session[VERIFIER_KEY])
    assert len(session[VERIFIER_KEY]) >= 43


async def test_auth_generates_fresh_state_and_verifier_each_time(client, test_user_cookie, configured):
    with provide_overrides(telegram_auth, {"login": FakeLogin(CLAIMS)}):
        first = _session_of(await client.get(AUTH, cookies=test_user_cookie))
        second = _session_of(await client.get(AUTH, cookies=test_user_cookie))

    assert first[STATE_KEY] != second[STATE_KEY]
    assert first[VERIFIER_KEY] != second[VERIFIER_KEY]


# ── GET /auth/telegram/callback ─────────────────────────────────────────────


async def _callback(client, login: FakeLogin, session: dict, params: dict | None = None):
    with provide_overrides(telegram_callback, {"login": login}):
        return await client.get(CALLBACK, cookies=_cookie(**session), params=params)


async def test_callback_requires_session(client):
    resp = await client.get(CALLBACK, params={"code": "abc", "state": "xyz"})

    assert resp.status_code == 401


@pytest.mark.parametrize(
    "params",
    [
        {},  # Telegram вернул без параметров
        {"state": "abc"},  # без code
        {"code": "abc"},  # без state
    ],
)
async def test_callback_without_code_or_state_returns_to_panel(client, test_user_cookie, params):
    login = FakeLogin(CLAIMS)

    resp = await _callback(client, login, {"user_id": "123456"}, params)

    assert resp.status_code == 307
    assert resp.headers["location"] == PANEL
    assert login.exchanges == []


async def test_callback_rejects_forged_state(client, test_user_cookie, configured):
    """state из ссылки не совпадает с тем, что лежит в сессии — code не обменивается (anti-CSRF)."""
    login = FakeLogin(CLAIMS)
    session = {"user_id": "123456", STATE_KEY: "expected-state", VERIFIER_KEY: "v" * 43}

    resp = await _callback(client, login, session, {"code": "abc", "state": "forged-state"})

    assert resp.status_code == 307
    assert resp.headers["location"] == PANEL
    assert login.exchanges == []


async def test_callback_returns_to_panel_when_exchange_fails(client, test_user_cookie, configured):
    login = FakeLogin(None)
    session = {"user_id": "123456", STATE_KEY: "state-1", VERIFIER_KEY: "v" * 43}

    resp = await _callback(client, login, session, {"code": "abc", "state": "state-1"})

    assert resp.status_code == 307
    assert resp.headers["location"] == f"{PANEL}?tg_link=failed"
    assert login.exchanges == [("abc", "v" * 43)]


async def test_callback_links_account_and_consumes_state(client, test_user, test_user_cookie, configured, db_session):
    login = FakeLogin(CLAIMS)
    session = {"user_id": test_user.twitch_id, STATE_KEY: "state-1", VERIFIER_KEY: "v" * 43}

    resp = await _callback(client, login, session, {"code": "abc", "state": "state-1"})

    assert resp.status_code == 307
    assert resp.headers["location"] == PANEL
    assert login.exchanges == [("abc", "v" * 43)]
    await db_session.refresh(test_user, attribute_names=["telegram"])
    assert test_user.telegram.telegram_user_id == "987654321"
    assert test_user.telegram.telegram_username == "johndoe"

    # state и verifier из сессии изъяты: повтор того же колбэка по сохранённой ссылке ничего не делает.
    replayed = _session_of(resp)
    assert STATE_KEY not in replayed
    assert VERIFIER_KEY not in replayed
    replay = await _callback(client, login, replayed, {"code": "abc", "state": "state-1"})
    assert replay.headers["location"] == PANEL
    assert len(login.exchanges) == 1
