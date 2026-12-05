# ruff: noqa: S101

"""Юнит-тесты services/riot_oauth.py: URL авторизации RSO, обмен кода, конфигурация."""

from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pydantic import SecretStr

import services.riot_oauth as oauth_mod
from config import settings
from schemas.riot import RiotAccount
from services.riot_oauth import RiotLoginService
from utils.pkce import generate_pkce_verifier, pkce_challenge

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret"
ACCOUNT = {"puuid": "p" * 78, "gameName": "Eat Me OwO", "tagLine": "MEOW"}


class FakeResponse:
    def __init__(self, status_code: int = 200, json_body: Any = None):
        self.status_code = status_code
        self._json = json_body
        self.text = ""

    def json(self) -> Any:
        if self._json is None:
            raise ValueError("no body")
        return self._json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=None)  # type: ignore[arg-type]


class FakeClient:
    """Очередь ответов на POST token и GET accounts/me; запросы записываются."""

    queue: list[FakeResponse | Exception] = []
    requests: list[dict[str, Any]] = []

    async def post(self, url: str, data=None, auth=None, _headers=None):
        self.requests.append({"method": "POST", "url": url, "data": data, "auth": auth})
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def get(self, url: str, headers=None):
        self.requests.append({"method": "GET", "url": url, "headers": headers})
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False


def fake_client_factory(*_args: Any, **_kwargs: Any) -> FakeClient:
    return FakeClient()


@pytest.fixture
def client(monkeypatch) -> type[FakeClient]:
    FakeClient.queue = []
    FakeClient.requests = []
    monkeypatch.setattr(oauth_mod.httpx, "AsyncClient", fake_client_factory)
    return FakeClient


@pytest.fixture
def configured(monkeypatch) -> None:
    monkeypatch.setattr(settings.riot, "rso_client_id", CLIENT_ID)
    monkeypatch.setattr(settings.riot, "rso_client_secret", SecretStr(CLIENT_SECRET))


def test_pkce_challenge_is_s256():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert len(generate_pkce_verifier()) >= 43


def test_not_configured_by_default(monkeypatch):
    monkeypatch.setattr(settings.riot, "rso_client_id", None)
    assert RiotLoginService().is_configured is False


@pytest.mark.usefixtures("configured")
def test_configured():
    assert RiotLoginService().is_configured is True


@pytest.mark.usefixtures("configured")
def test_auth_url():
    url = RiotLoginService().build_auth_url("state123", "challenge")

    assert urlparse(url).netloc == "auth.riotgames.com"
    query = parse_qs(urlparse(url).query)
    assert query["client_id"] == [CLIENT_ID]
    assert query["response_type"] == ["code"]
    assert query["scope"] == ["openid offline_access"]
    assert query["state"] == ["state123"]
    assert query["code_challenge"] == ["challenge"]
    assert query["code_challenge_method"] == ["S256"]
    # client_secret в URL авторизации быть не должно
    assert CLIENT_SECRET not in url


@pytest.mark.usefixtures("configured")
async def test_exchange_code_returns_account(client):
    client.queue = [FakeResponse(200, {"access_token": "at", "token_type": "Bearer"}), FakeResponse(200, ACCOUNT)]

    account = await RiotLoginService().exchange_code("code123", "verifier")

    assert isinstance(account, RiotAccount)
    assert account.riot_id == "Eat Me OwO#MEOW"
    token_request = client.requests[0]
    assert token_request["url"] == "https://auth.riotgames.com/token"
    assert token_request["data"]["grant_type"] == "authorization_code"
    assert token_request["data"]["code"] == "code123"
    assert token_request["data"]["code_verifier"] == "verifier"
    # Client Secret Basic — пары (client_id, client_secret) хватает httpx для заголовка
    assert token_request["auth"] == (CLIENT_ID, CLIENT_SECRET)
    account_request = client.requests[1]
    assert account_request["headers"] == {"Authorization": "Bearer at"}


@pytest.mark.usefixtures("configured")
async def test_exchange_code_rejected_token(client):
    client.queue = [FakeResponse(400, {"error": "invalid_grant"})]

    assert await RiotLoginService().exchange_code("code", "verifier") is None
    assert len(client.requests) == 1


@pytest.mark.usefixtures("configured")
async def test_exchange_code_network_error(client):
    client.queue = [httpx.ConnectError("down")]

    assert await RiotLoginService().exchange_code("code", "verifier") is None


@pytest.mark.usefixtures("configured")
async def test_exchange_code_bad_account_payload(client):
    client.queue = [FakeResponse(200, {"access_token": "at"}), FakeResponse(200, {"unexpected": True})]

    assert await RiotLoginService().exchange_code("code", "verifier") is None
