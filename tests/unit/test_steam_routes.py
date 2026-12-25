# ruff: noqa: S101, ARG001, ARG002

"""Привязка Steam через OpenID (routers/web/steam_routes.py) и отвязка
(routers/api/user/steam.py): сохранение steam_id и профиля, отказ при неверном ответе Steam."""

from urllib.parse import parse_qs, urlsplit

import pytest

from config import settings
from routers.web.steam_routes import steam_auth, steam_callback
from services.steam import STEAM_OPENID_ENDPOINT, SteamService
from tests.unit.test_user_api import provide_overrides

AUTH = "/auth/steam"
CALLBACK = "/auth/steam/callback"
PANEL = "/panel/other"
UNLINK = "/api/user/steam/unlink"
STEAM_ID = "76561198073593788"
PROFILE_URL = "https://steamcommunity.com/id/vasya/"
CALLBACK_PARAMS = {
    "openid.ns": "http://specs.openid.net/auth/2.0",
    "openid.claimed_id": f"https://steamcommunity.com/openid/id/{STEAM_ID}",
    "openid.sig": "signature",
    "openid.return_to": str(settings.steam.return_to_url),
    "tracker": "ignored",  # всё, что не openid.*, в проверку не уходит
}


class FakeSteam(SteamService):
    """URL инициации — настоящий; сетевые проверки (check_authentication, GetPlayerSummaries) заменены."""

    def __init__(self, *, steam_id: str | None = None, profile_url: str | None = None) -> None:
        self.steam_id = steam_id
        self.profile_url = profile_url
        self.verified_with: dict | None = None
        self.fetched_for: str | None = None

    async def verify_openid_response(self, params: dict[str, str]) -> str | None:
        self.verified_with = params
        return self.steam_id

    async def fetch_profile_url(self, steam_id: str) -> str | None:
        self.fetched_for = steam_id
        return self.profile_url


class TestAuth:
    async def test_requires_session(self, client):
        resp = await client.get(AUTH)

        assert resp.status_code == 401

    async def test_redirects_to_steam_openid(self, client, user_auth_mock):
        with provide_overrides(steam_auth, {"steam": SteamService()}):
            resp = await client.get(AUTH)

        assert resp.status_code == 307
        url = urlsplit(resp.headers["location"])
        assert f"{url.scheme}://{url.netloc}{url.path}" == STEAM_OPENID_ENDPOINT
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        return_to = urlsplit(str(settings.steam.return_to_url))
        assert query["openid.mode"] == "checkid_setup"
        assert query["openid.return_to"] == str(settings.steam.return_to_url)
        # Realm — только scheme + host: требование OpenID, путь return_to в него не входит.
        assert query["openid.realm"] == f"{return_to.scheme}://{return_to.netloc}"


class TestCallback:
    async def test_requires_session(self, client):
        resp = await client.get(CALLBACK, params=CALLBACK_PARAMS)

        assert resp.status_code == 401

    async def test_without_openid_params_returns_to_panel(self, client, user_auth_mock, test_user):
        steam = FakeSteam(steam_id=STEAM_ID, profile_url=PROFILE_URL)

        with provide_overrides(steam_callback, {"steam": steam}):
            resp = await client.get(CALLBACK, params={"sessionid": "whatever"})

        assert resp.status_code == 307
        assert resp.headers["location"] == PANEL
        assert steam.verified_with is None
        assert test_user.links.steam_id is None

    @pytest.mark.parametrize("profile_url", [None, PROFILE_URL])
    async def test_links_steam_account(self, client, user_auth_mock, test_user, profile_url):
        """Профиль в Steam может быть скрыт — тогда сохраняется только steamID64."""
        steam = FakeSteam(steam_id=STEAM_ID, profile_url=profile_url)

        with provide_overrides(steam_callback, {"steam": steam}):
            resp = await client.get(CALLBACK, params=CALLBACK_PARAMS)

        assert resp.status_code == 307
        assert resp.headers["location"] == PANEL
        assert steam.verified_with == {
            key: value for key, value in CALLBACK_PARAMS.items() if key.startswith("openid.")
        }
        assert test_user.links.steam_id == STEAM_ID
        assert test_user.links.steam == profile_url

    async def test_unverified_response_returns_to_panel_without_linking(self, client, user_auth_mock, test_user):
        steam = FakeSteam(steam_id=None, profile_url=PROFILE_URL)

        with provide_overrides(steam_callback, {"steam": steam}):
            resp = await client.get(CALLBACK, params=CALLBACK_PARAMS)

        assert resp.status_code == 307
        assert resp.headers["location"] == PANEL
        assert steam.fetched_for is None
        assert test_user.links.steam_id is None


class TestUnlink:
    async def test_requires_session(self, client, test_user):
        resp = await client.post(UNLINK)

        assert resp.status_code == 401

    async def test_unlink_clears_steam_fields(self, client, user_auth_mock, test_user, db_session):
        test_user.links.steam_id = STEAM_ID
        test_user.links.steam = PROFILE_URL
        await db_session.commit()

        resp = await client.post(UNLINK)

        assert resp.status_code == 200
        assert resp.json() == {"title": "Готово", "message": "Steam-аккаунт отвязан."}
        await db_session.refresh(test_user, attribute_names=["links"])
        assert test_user.links.steam_id is None
        assert test_user.links.steam is None
