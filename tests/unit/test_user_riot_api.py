# ruff: noqa: S101, ARG001, ARG002

"""Роут-тесты Riot на настоящей БД: /api/user/riot (статус, привязка, отвязка), гейт настроек,
RSO-маршруты (/auth/riot, /auth/riot/callback), /riot.txt.

RiotService подменяется фейком (без сети), RiotIntegrationService — настоящий: проверяем,
что привязка реально пишет в riot_accounts, уникальность PUUID держится на уровне БД, а
отвязка удаляет строку и сбрасывает флаги команд.
"""

import base64
import hashlib
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlparse

import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from redis.exceptions import RedisError
from sqlalchemy.exc import IntegrityError

from config import settings
from database.models import RiotAccount, User
from routers.api.user.riot import riot_link, riot_status, riot_unlink
from routers.api.user_api import update_settings
from routers.web.riot_routes import riot_auth, riot_callback
from schemas.riot import RiotAccount as RiotAccountDto
from schemas.riot import RiotAccountRegion, RiotActiveShard
from services.riot import RiotForbiddenError, RiotGame
from services.riot_integration import RIOT_FLAGS, RiotIntegrationService
from services.riot_oauth import RiotLoginService
from tests.unit.test_user_api import SessionCtx, fake_twitch, provide_overrides

PUUID = "p" * 78
OTHER_PUUID = "o" * 78
RIOT_ID = "Eat Me OwO#MEOW"


class FakeRiot:
    """RiotService без сети: что найдено по Riot ID и какие платформы у аккаунта."""

    def __init__(self, *, configured=True, found=None, lol="euw1", tft=None, shard=None, shard_error=None):
        self.configured = configured
        self.found = found
        self.platforms = {RiotGame.LOL: lol, RiotGame.TFT: tft}
        self.shard = shard
        self.shard_error = shard_error
        self.region_error = None
        self.calls: list[tuple] = []
        self.forget_account = AsyncMock()

    async def is_configured(self, game=None):
        return self.configured

    async def find_account_by_riot_id(self, game_name, tag_line):
        self.calls.append(("find", game_name, tag_line))
        return self.found

    async def get_account_region(self, puuid, game, hosts=("europe",)):
        self.calls.append(("region", game, hosts))
        region = self.platforms.get(game)
        if region is None:
            raise_lookup(self.region_error)
            return None
        return RiotAccountRegion(puuid=puuid, game=game.value, region=region)

    async def get_active_shard(self, puuid, game="val", hosts=("europe",)):
        self.calls.append(("shard", game, hosts))
        raise_lookup(self.shard_error)
        return RiotActiveShard(puuid=puuid, game=game, active_shard=self.shard) if self.shard else None


def raise_lookup(exc):
    if exc is not None:
        raise exc


def make_integration(db_session, riot):
    return RiotIntegrationService(lambda: SessionCtx(db_session), riot, Mock())


def found_account(puuid=PUUID, name="Eat Me OwO", tag="MEOW", host="europe"):
    return (RiotAccountDto(puuid=puuid, game_name=name, tag_line=tag), host)


@contextmanager
def provide_riot(db_session, riot, cache=None):
    integration = make_integration(db_session, riot)
    cache = cache if cache is not None else SimpleNamespace(check_rate_limit=AsyncMock(return_value=True))
    with ExitStack() as stack:
        stack.enter_context(provide_overrides(riot_status, {"riot": riot}))
        stack.enter_context(provide_overrides(riot_link, {"riot": riot, "integration": integration, "cache": cache}))
        stack.enter_context(provide_overrides(riot_unlink, {"integration": integration}))
        yield integration


@contextmanager
def provide_rso(db_session, login):
    integration = make_integration(db_session, FakeRiot())
    with ExitStack() as stack:
        stack.enter_context(provide_overrides(riot_auth, {"login": login}))
        stack.enter_context(provide_overrides(riot_callback, {"login": login, "integration": integration}))
        yield integration


@contextmanager
def provide_settings():
    chat_bot = Mock(update_bot_channels=AsyncMock())
    with provide_overrides(update_settings, {"chat_bot": chat_bot, "twitch": fake_twitch()}):
        yield chat_bot


@pytest.fixture
def beta(monkeypatch):
    monkeypatch.setattr(settings.riot, "beta_users", "test_user")


@pytest.fixture
def no_beta(monkeypatch):
    monkeypatch.setattr(settings.riot, "beta_users", "somebody_else")


@pytest.fixture
def rso(monkeypatch):
    monkeypatch.setattr(settings.riot, "rso_client_id", "test-client")
    monkeypatch.setattr(settings.riot, "rso_client_secret", SecretStr("test-secret"))
    return RiotLoginService()


async def add_user(db_session, login: str, twitch_id: str) -> User:
    user = User(
        twitch_id=twitch_id,
        login_name=login,
        profile_image_url="a",
        access_token="t",
        refresh_token="r",
        followers_count=0,
    )
    db_session.add(user)
    await db_session.flush()
    await db_session.refresh(user, attribute_names=["settings"])
    return user


async def riot_rows(db_session) -> dict[int, RiotAccount]:
    rows = (await db_session.execute(sa.select(RiotAccount))).scalars().all()
    return {row.user_id: row for row in rows}


async def link(client, riot_id=RIOT_ID):
    return await client.post("/api/user/riot/link", json={"riot_id": riot_id})


async def start_rso(client) -> tuple[str, str]:
    """Начать вход через Riot: вернуть (state, code_challenge) из URL редиректа."""
    resp = await client.get("/auth/riot")
    assert resp.status_code == 307, resp.text
    query = parse_qs(urlparse(resp.headers["location"]).query)
    return query["state"][0], query["code_challenge"][0]


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


# ── Статус ──────────────────────────────────────────────────────────────────


async def test_status_available_outside_beta(client, user_auth_mock, test_user, db_session, no_beta):
    """Статус своего аккаунта виден и вне беты — иначе не понять, что есть что отвязывать."""
    with provide_riot(db_session, FakeRiot(found=found_account())):
        assert (await link(client)).status_code == 403
        resp = await client.get("/api/user/riot")
    assert resp.status_code == 200
    assert resp.json()["linked"] is False


async def test_status_not_linked(client, user_auth_mock, db_session, beta):
    with provide_riot(db_session, FakeRiot()):
        resp = await client.get("/api/user/riot")
    assert resp.status_code == 200
    assert resp.json() == {
        "linked": False,
        "riot_id": None,
        "lol": None,
        "tft": None,
        "linked_via": None,
        "configured": True,
    }


async def test_status_reports_not_configured(client, user_auth_mock, db_session, beta):
    with provide_riot(db_session, FakeRiot(configured=False)):
        resp = await client.get("/api/user/riot")
    assert resp.json()["configured"] is False


# ── Привязка ─────────────────────────────────────────────────────────────────


async def test_link_creates_row(client, user_auth_mock, test_user, db_session, beta):
    riot = FakeRiot(found=found_account())
    with provide_riot(db_session, riot):
        resp = await link(client)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "title": "Готово",
        "message": "Riot-аккаунт Eat Me OwO#MEOW привязан.",
        "linked": True,
        "riot_id": RIOT_ID,
    }

    row = (await riot_rows(db_session))[test_user.id]
    assert row.puuid == PUUID
    assert row.game_name == "Eat Me OwO"
    assert row.tag_line == "MEOW"
    assert row.region == "europe"
    assert row.lol_platform == "euw1"
    assert row.tft_platform is None
    assert row.val_shard is None
    assert row.linked_via == "manual"
    # Регистр Riot ID сохранён как ввёл пользователь / как ответил Riot; поиск шёл по кластерам
    assert riot.calls[0] == ("find", "Eat Me OwO", "MEOW")
    assert [call[:2] for call in riot.calls if call[0] == "region"] == [
        ("region", RiotGame.LOL),
        ("region", RiotGame.TFT),
    ]
    assert all(
        call[2] == ("europe", "americas", "asia", "sea") for call in riot.calls if call[0] in ("region", "shard")
    )

    with provide_riot(db_session, riot):
        status = await client.get("/api/user/riot")
    assert status.json() == {
        "linked": True,
        "riot_id": RIOT_ID,
        "lol": "euw1",
        "tft": None,
        "linked_via": "manual",
        "configured": True,
    }


async def test_link_stores_all_platforms(client, user_auth_mock, test_user, db_session, beta):
    riot = FakeRiot(found=found_account(host="americas"), lol="na1", tft="na1", shard="na")
    with provide_riot(db_session, riot):
        assert (await link(client)).status_code == 200
    row = (await riot_rows(db_session))[test_user.id]
    assert (row.region, row.lol_platform, row.tft_platform, row.val_shard) == ("americas", "na1", "na1", "na")


async def test_link_locked_outside_beta(client, user_auth_mock, test_user, db_session, no_beta):
    riot = FakeRiot(found=found_account())
    with provide_riot(db_session, riot):
        resp = await link(client)
    assert resp.status_code == 403
    assert riot.calls == []
    assert await riot_rows(db_session) == {}


async def test_link_not_configured(client, user_auth_mock, db_session, beta):
    with provide_riot(db_session, FakeRiot(configured=False)):
        resp = await link(client)
    assert resp.status_code == 503


async def test_link_manual_disabled(client, user_auth_mock, db_session, beta, monkeypatch):
    monkeypatch.setattr(settings.riot, "manual_link_enabled", False)
    riot = FakeRiot(found=found_account())
    with provide_riot(db_session, riot):
        resp = await link(client)
    assert resp.status_code == 403
    assert riot.calls == []


async def test_link_rejects_riot_id_without_tag(client, user_auth_mock, db_session, beta):
    riot = FakeRiot(found=found_account())
    with provide_riot(db_session, riot):
        resp = await link(client, "Eat Me OwO")
    assert resp.status_code == 400
    assert "Имя#ТЕГ" in resp.json()["message"]
    assert riot.calls == []


@pytest.mark.parametrize("riot_id", ["ab#MEOW", "a" * 17 + "#MEOW", "Eat Me OwO#ME", "Eat Me OwO#MEOW1A", ""])
async def test_link_schema_rejects_wrong_shape(client, user_auth_mock, db_session, beta, riot_id):
    with provide_riot(db_session, FakeRiot(found=found_account())):
        resp = await client.post("/api/user/riot/link", json={"riot_id": riot_id})
    assert resp.status_code in (400, 422)
    assert await riot_rows(db_session) == {}


async def test_link_account_not_found(client, user_auth_mock, test_user, db_session, beta):
    with provide_riot(db_session, FakeRiot(found=None)):
        resp = await link(client)
    assert resp.status_code == 400
    assert "не найден" in resp.json()["message"]
    assert await riot_rows(db_session) == {}


async def test_link_puuid_owned_by_other_user(client, user_auth_mock, test_user, db_session, beta):
    other = await add_user(db_session, "other", "999")
    db_session.add(RiotAccount(user_id=other.id, puuid=PUUID, game_name="Eat Me OwO", tag_line="MEOW"))
    await db_session.flush()

    with provide_riot(db_session, FakeRiot(found=found_account())):
        resp = await link(client)
    assert resp.status_code == 400
    assert "уже привязан" in resp.json()["message"]
    rows = await riot_rows(db_session)
    assert set(rows) == {other.id}


async def test_relink_to_another_account_replaces_row(client, user_auth_mock, test_user, db_session, beta):
    with provide_riot(db_session, FakeRiot(found=found_account())):
        assert (await link(client)).status_code == 200
    with provide_riot(db_session, FakeRiot(found=found_account(OTHER_PUUID, "Other", "TAG1", host="asia"))):
        resp = await link(client, "Other#TAG1")
    assert resp.status_code == 200, resp.text

    rows = await riot_rows(db_session)
    assert set(rows) == {test_user.id}
    assert rows[test_user.id].puuid == OTHER_PUUID
    assert rows[test_user.id].region == "asia"


async def test_relink_own_account_is_allowed(client, user_auth_mock, test_user, db_session, beta):
    with provide_riot(db_session, FakeRiot(found=found_account())):
        assert (await link(client)).status_code == 200
        assert (await link(client)).status_code == 200
    assert set(await riot_rows(db_session)) == {test_user.id}


# ── Отвязка ──────────────────────────────────────────────────────────────────


async def test_unlink_deletes_row_resets_flags_and_forgets_cache(client, user_auth_mock, test_user, db_session, beta):
    riot = FakeRiot(found=found_account())
    with provide_riot(db_session, riot):
        assert (await link(client)).status_code == 200
        for flag in RIOT_FLAGS:
            setattr(test_user.settings, flag, True)
        await db_session.flush()

        resp = await client.post("/api/user/riot/unlink")
    assert resp.status_code == 200, resp.text
    assert await riot_rows(db_session) == {}
    await db_session.refresh(test_user.settings)
    assert not any(getattr(test_user.settings, flag) for flag in RIOT_FLAGS)
    riot.forget_account.assert_awaited_once_with(PUUID, "Eat Me OwO", "MEOW")


async def test_unlink_is_idempotent(client, user_auth_mock, test_user, db_session, beta):
    with provide_riot(db_session, FakeRiot(found=found_account())):
        assert (await link(client)).status_code == 200
        assert (await client.post("/api/user/riot/unlink")).status_code == 200
        assert (await client.post("/api/user/riot/unlink")).status_code == 200
        status = await client.get("/api/user/riot")
    assert status.json()["linked"] is False


async def test_unlink_without_account_is_noop(client, user_auth_mock, db_session, beta):
    riot = FakeRiot()
    with provide_riot(db_session, riot):
        resp = await client.post("/api/user/riot/unlink")
    assert resp.status_code == 200
    riot.forget_account.assert_not_awaited()


async def test_unlink_allowed_outside_beta(client, user_auth_mock, test_user, db_session, beta, monkeypatch):
    """Удалить свои данные можно всегда — даже после исключения канала из списка беты."""
    with provide_riot(db_session, FakeRiot(found=found_account())):
        assert (await link(client)).status_code == 200
    monkeypatch.setattr(settings.riot, "beta_users", "somebody_else")
    with provide_riot(db_session, FakeRiot(found=found_account())):
        resp = await client.post("/api/user/riot/unlink")
        status = await client.get("/api/user/riot")
    assert resp.status_code == 200
    assert status.json()["linked"] is False
    assert await riot_rows(db_session) == {}

    # новую привязку вне беты сделать нельзя
    with provide_riot(db_session, FakeRiot(found=found_account())):
        assert (await link(client)).status_code == 403


async def test_link_is_throttled_per_user(client, user_auth_mock, db_session, beta):
    cache = SimpleNamespace(check_rate_limit=AsyncMock(return_value=False))
    riot = FakeRiot(found=found_account())
    with provide_riot(db_session, riot, cache):
        resp = await link(client)
    assert resp.status_code == 429
    cache.check_rate_limit.assert_awaited_once()
    assert riot.calls == []


async def test_link_is_503_when_redis_down(client, user_auth_mock, db_session, beta):
    """Redis недоступен — 503, а не пропуск поверх лимита: каждый неизвестный Riot ID — до
    четырёх запросов к Riot, лимит у ключа общий."""
    cache = SimpleNamespace(check_rate_limit=AsyncMock(side_effect=RedisError("down")))
    riot = FakeRiot(found=found_account())
    with provide_riot(db_session, riot, cache):
        resp = await link(client)
    assert resp.status_code == 503
    assert riot.calls == []


async def test_link_tolerates_forbidden_val_lookup(client, user_auth_mock, test_user, db_session, beta):
    """Ключ без доступа к VALORANT не должен мешать привязать LoL."""
    riot = FakeRiot(found=found_account(), shard_error=RiotForbiddenError("Forbidden"))
    with provide_riot(db_session, riot):
        resp = await link(client)
    assert resp.status_code == 200, resp.text
    row = (await riot_rows(db_session))[test_user.id]
    assert row.lol_platform == "euw1"
    assert row.val_shard is None


async def test_link_looks_up_platforms_where_account_was_found(client, user_auth_mock, db_session, beta):
    riot = FakeRiot(found=found_account(host="americas"), lol="na1")
    with provide_riot(db_session, riot):
        assert (await link(client)).status_code == 200
    assert [call for call in riot.calls if call[0] == "region"][0] == (
        "region",
        RiotGame.LOL,
        ("americas", "europe", "asia", "sea"),
    )


async def test_unlink_frees_puuid_for_another_user(client, user_auth_mock, test_user, db_session, beta):
    other = await add_user(db_session, "other", "999")
    with provide_riot(db_session, FakeRiot(found=found_account())):
        assert (await link(client)).status_code == 200

    # Пока аккаунт привязан — тот же PUUID не вставить (unique)
    async def insert_taken_puuid() -> None:
        async with db_session.begin_nested():
            db_session.add(RiotAccount(user_id=other.id, puuid=PUUID))
            await db_session.flush()

    with pytest.raises(IntegrityError):
        await insert_taken_puuid()
    with provide_riot(db_session, FakeRiot(found=found_account())):
        assert (await client.post("/api/user/riot/unlink")).status_code == 200
    async with db_session.begin_nested():
        db_session.add(RiotAccount(user_id=other.id, puuid=PUUID))
        await db_session.flush()
    assert set(await riot_rows(db_session)) == {other.id}


# ── Гейт настроек ────────────────────────────────────────────────────────────


async def test_settings_riot_flag_locked_outside_beta(client, user_auth_mock, test_user, no_beta):
    with provide_settings():
        resp = await client.post("/api/user/update_settings", data={"enable_riot_rank": "true", "enable_dice": "true"})
    assert resp.status_code == 403
    assert test_user.settings.enable_riot_rank is False
    assert test_user.settings.enable_dice is not True


async def test_settings_riot_flag_requires_linked_account(client, user_auth_mock, test_user, beta):
    with provide_settings():
        resp = await client.post("/api/user/update_settings", data={"enable_riot_match": "true"})
    assert resp.status_code == 400
    assert test_user.settings.enable_riot_match is False


@pytest.mark.parametrize("flag", RIOT_FLAGS)
async def test_settings_riot_flags_saved_when_linked(client, user_auth_mock, test_user, db_session, beta, flag):
    with provide_riot(db_session, FakeRiot(found=found_account())):
        assert (await link(client)).status_code == 200
    with provide_settings():
        resp = await client.post("/api/user/update_settings", data={flag: "true"})
    assert resp.status_code == 200, resp.text
    await db_session.refresh(test_user.settings)
    assert getattr(test_user.settings, flag) is True


async def test_settings_riot_flag_false_allowed_without_link(client, user_auth_mock, test_user, beta):
    """Выключить флаг можно и без аккаунта — гейт срабатывает только на включение."""
    with provide_settings():
        resp = await client.post("/api/user/update_settings", data={"enable_riot_rank": "false"})
    assert resp.status_code == 200


async def test_settings_other_flags_untouched(client, user_auth_mock, test_user, no_beta):
    """Пользователь вне беты спокойно пользуется остальными настройками."""
    with provide_settings():
        resp = await client.post("/api/user/update_settings", data={"enable_dice": "true", "enable_riot_rank": "false"})
    assert resp.status_code == 200
    assert test_user.settings.enable_dice is True


# ── Riot Sign On ─────────────────────────────────────────────────────────────


async def test_rso_start_without_client_redirects_back(client, user_auth_mock, db_session, beta, rso, monkeypatch):
    monkeypatch.setattr(settings.riot, "rso_client_id", None)
    monkeypatch.setattr(settings.riot, "rso_client_secret", SecretStr(""))
    with provide_rso(db_session, rso):
        resp = await client.get("/auth/riot")
    assert resp.status_code == 307
    assert resp.headers["location"] == "/panel/other"


async def test_rso_start_locked_outside_beta(client, user_auth_mock, db_session, no_beta, rso):  # noqa: ARG001
    with provide_rso(db_session, rso):
        resp = await client.get("/auth/riot")
    assert resp.headers["location"] == "/panel/other"


async def test_rso_start_builds_pkce_authorize_url(client, user_auth_mock, db_session, beta, rso):
    with provide_rso(db_session, rso):
        resp = await client.get("/auth/riot")
    assert resp.status_code == 307
    url = urlparse(resp.headers["location"])
    assert (url.scheme, url.netloc, url.path) == ("https", "auth.riotgames.com", "/authorize")
    query = parse_qs(url.query)
    assert query["client_id"] == ["test-client"]
    assert query["response_type"] == ["code"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["scope"] == ["openid offline_access"]
    assert query["redirect_uri"] == [str(settings.riot.rso_redirect_url)]
    assert len(query["state"][0]) >= 24
    assert len(query["code_challenge"][0]) == 43
    assert "test-secret" not in resp.headers["location"]


async def test_rso_callback_links_account(client, user_auth_mock, test_user, db_session, beta, rso):
    rso.exchange_code = AsyncMock(return_value=RiotAccountDto(puuid=PUUID, game_name="Eat Me OwO", tag_line="MEOW"))
    with provide_rso(db_session, rso):
        state, challenge = await start_rso(client)
        resp = await client.get("/auth/riot/callback", params={"code": "auth-code", "state": state})
    assert resp.status_code == 307
    assert resp.headers["location"] == "/panel/other"

    code, verifier = rso.exchange_code.await_args.args
    assert code == "auth-code"
    # Верифаер из сессии соответствует challenge из первого шага (PKCE S256)
    assert pkce_challenge(verifier) == challenge

    row = (await riot_rows(db_session))[test_user.id]
    assert (row.puuid, row.game_name, row.tag_line, row.linked_via) == (PUUID, "Eat Me OwO", "MEOW", "rso")


async def test_rso_callback_rejects_wrong_state(client, user_auth_mock, test_user, db_session, beta, rso):
    rso.exchange_code = AsyncMock(return_value=RiotAccountDto(puuid=PUUID))
    with provide_rso(db_session, rso):
        await start_rso(client)
        resp = await client.get("/auth/riot/callback", params={"code": "auth-code", "state": "forged"})
    assert resp.headers["location"] == "/panel/other?riot_link=failed"
    rso.exchange_code.assert_not_awaited()
    assert await riot_rows(db_session) == {}


async def test_rso_callback_without_started_flow_fails(client, user_auth_mock, test_user, db_session, beta, rso):
    rso.exchange_code = AsyncMock(return_value=RiotAccountDto(puuid=PUUID))
    with provide_rso(db_session, rso):
        resp = await client.get("/auth/riot/callback", params={"code": "auth-code", "state": "whatever"})
    assert resp.headers["location"] == "/panel/other?riot_link=failed"
    rso.exchange_code.assert_not_awaited()


async def test_rso_callback_state_is_single_use(client, user_auth_mock, test_user, db_session, beta, rso):
    rso.exchange_code = AsyncMock(return_value=RiotAccountDto(puuid=PUUID, game_name="Eat Me OwO", tag_line="MEOW"))
    with provide_rso(db_session, rso):
        state, _ = await start_rso(client)
        assert (await client.get("/auth/riot/callback", params={"code": "auth-code", "state": state})).headers[
            "location"
        ] == "/panel/other"
        replay = await client.get("/auth/riot/callback", params={"code": "auth-code", "state": state})
    assert replay.headers["location"] == "/panel/other?riot_link=failed"
    assert rso.exchange_code.await_count == 1


async def test_rso_callback_missing_code_fails(client, user_auth_mock, test_user, db_session, beta, rso):
    rso.exchange_code = AsyncMock(return_value=RiotAccountDto(puuid=PUUID))
    with provide_rso(db_session, rso):
        state, _ = await start_rso(client)
        denied = await client.get("/auth/riot/callback", params={"error": "access_denied", "state": state})
    assert denied.headers["location"] == "/panel/other?riot_link=failed"
    rso.exchange_code.assert_not_awaited()


async def test_rso_callback_failed_exchange_does_not_link(client, user_auth_mock, test_user, db_session, beta, rso):
    rso.exchange_code = AsyncMock(return_value=None)
    with provide_rso(db_session, rso):
        state, _ = await start_rso(client)
        resp = await client.get("/auth/riot/callback", params={"code": "auth-code", "state": state})
    assert resp.headers["location"] == "/panel/other?riot_link=failed"
    assert await riot_rows(db_session) == {}


async def test_rso_callback_locked_if_beta_revoked_mid_flow(
    client, user_auth_mock, test_user, db_session, rso, monkeypatch
):
    rso.exchange_code = AsyncMock(return_value=RiotAccountDto(puuid=PUUID))
    with provide_rso(db_session, rso):
        monkeypatch.setattr(settings.riot, "beta_users", "test_user")
        state, _ = await start_rso(client)
        monkeypatch.setattr(settings.riot, "beta_users", "somebody_else")
        resp = await client.get("/auth/riot/callback", params={"code": "auth-code", "state": state})
    assert resp.headers["location"] == "/panel/other?riot_link=failed"
    rso.exchange_code.assert_not_awaited()
    assert await riot_rows(db_session) == {}


async def test_rso_callback_account_taken_by_other_rso_user(client, user_auth_mock, test_user, db_session, beta, rso):
    other = await add_user(db_session, "other", "999")
    db_session.add(
        RiotAccount(user_id=other.id, puuid=PUUID, game_name="Eat Me OwO", tag_line="MEOW", linked_via="rso")
    )
    await db_session.flush()
    rso.exchange_code = AsyncMock(return_value=RiotAccountDto(puuid=PUUID, game_name="Eat Me OwO", tag_line="MEOW"))
    with provide_rso(db_session, rso):
        state, _ = await start_rso(client)
        resp = await client.get("/auth/riot/callback", params={"code": "auth-code", "state": state})
    assert resp.headers["location"] == "/panel/other?riot_link=failed"
    rows = await riot_rows(db_session)
    assert set(rows) == {other.id}


async def test_rso_owner_takes_over_manual_link_of_another_user(
    client, user_auth_mock, test_user, db_session, beta, rso
):
    """Ручной ввод (бета) мог занять чужой Riot ID: вход через Riot подтверждает владельца."""
    other = await add_user(db_session, "other", "999")
    db_session.add(RiotAccount(user_id=other.id, puuid=PUUID, game_name="Eat Me OwO", tag_line="MEOW"))
    for flag in RIOT_FLAGS:
        setattr(other.settings, flag, True)
    await db_session.flush()
    rso.exchange_code = AsyncMock(return_value=RiotAccountDto(puuid=PUUID, game_name="Eat Me OwO", tag_line="MEOW"))
    with provide_rso(db_session, rso):
        state, _ = await start_rso(client)
        resp = await client.get("/auth/riot/callback", params={"code": "auth-code", "state": state})
    assert resp.headers["location"] == "/panel/other"
    rows = await riot_rows(db_session)
    assert set(rows) == {test_user.id}
    assert rows[test_user.id].linked_via == "rso"
    await db_session.refresh(other.settings)
    assert not any(getattr(other.settings, flag) for flag in RIOT_FLAGS)


async def test_rso_requires_login(client, db_session, rso):
    with provide_rso(db_session, rso), pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings.riot, "beta_users", "*")
        started = await client.get("/auth/riot")
        callback = await client.get("/auth/riot/callback", params={"code": "c", "state": "s"})
    assert started.status_code == 401
    assert callback.status_code == 401


# ── riot.txt и sitemap ───────────────────────────────────────────────────────


async def test_riot_txt_hidden_without_setting(client, monkeypatch):
    monkeypatch.setattr(settings.riot, "site_verification", SecretStr(""))
    resp = await client.get("/riot.txt")
    assert resp.status_code == 404


async def test_riot_txt_serves_verification_string(client, monkeypatch):
    monkeypatch.setattr(settings.riot, "site_verification", SecretStr("riot-verify-abc123"))
    resp = await client.get("/riot.txt")
    assert resp.status_code == 200
    assert resp.text == "riot-verify-abc123"


async def test_auth_and_verification_routes_not_in_sitemap(client):
    sitemap = (await client.get("/sitemap.xml")).text
    assert "/riot.txt" not in sitemap
    assert "/auth/riot" not in sitemap
