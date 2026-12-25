# ruff: noqa: S101, ARG001, ARG002

"""Memealerts: OAuth-колбэк (routers/web/memealerts_routes.py) и управление наградой мемкоинов
(routers/api/user/memealerts.py) — подмена state, ошибки обмена code, ошибки Twitch."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from sqlalchemy import select
from twitchAPI.type import TwitchAPIException, TwitchResourceNotFound

from config import settings
from database.models import MemealertsSettings, TwitchUserSettings
from exceptions import MATokenRefreshError
from routers.api.user.memealerts import create_reward, delete_ma_tokens, disable_reward, get_reward_cost, update_reward
from routers.web.memealerts_routes import callback
from schemas.memealerts import MAChannel, MACurrencyNameDeclensions, MACurrencyNameDeclensionsMultiple, MAUserInfo
from services.twitch_token_service import TwitchTokenExpiredError
from tests.unit.fixtures.fake_redis import session_factory
from tests.unit.test_user_api import fake_twitch, provide_overrides

AUTH = "/memealerts/auth"
CALLBACK = "/memealerts/callback"
API = "/api/user/memealerts"
REWARD = f"{API}/reward"
TOKEN_EXPIRED = "Токен Twitch недействителен. Выйдите из аккаунта и войдите снова."
TOKENS = {"access_token": "ma-access", "refresh_token": "ma-refresh"}
EXPIRED = TwitchTokenExpiredError("expired")  # для side_effect нужен экземпляр, не класс
HELIX_DOWN = TwitchAPIException("helix down")


def _state(user_id: int, *, expires_in: timedelta | None = timedelta(minutes=5), secret=None) -> str:
    now = datetime.now(UTC)
    payload = {"user_id": user_id, "iat": now}
    if expires_in is not None:
        payload["exp"] = now + expires_in
    key = settings.memealerts.state_secret.get_secret_value() if secret is None else secret
    return jwt.encode(payload, key, algorithm="HS256")


def _ma_user(*, unique_link: str | None = "vasya", declensions: MACurrencyNameDeclensions | None = None) -> MAUserInfo:
    return MAUserInfo(
        id="a" * 24,
        code="vasya",
        name="Vasya",
        avatar="",
        email="vasya@example.com",
        channel=MAChannel(unique_link=unique_link, currency_name_declensions=declensions),
    )


def _reward_twitch():
    """Twitch-фейк с методами награды мемкоинов (в fake_twitch их нет)."""
    return fake_twitch(disable_reward=AsyncMock(), get_reward=AsyncMock())


async def _setting(db_session, model, column, user_id: int):
    return await db_session.scalar(select(column).where(model.user_id == user_id))


# ── GET /memealerts/auth ────────────────────────────────────────────────────


class TestAuth:
    async def test_requires_session(self, client):
        resp = await client.get(AUTH)

        assert resp.status_code == 401

    async def test_redirects_to_memealerts_with_signed_state(self, client, user_auth_mock, test_user):
        resp = await client.get(AUTH)

        assert resp.status_code == 307
        location = resp.headers["location"]
        assert location.startswith("https://memealerts.com/oauth/authorize?client_id=")
        state = location.rsplit("&state=", 1)[1]
        payload = jwt.decode(state, settings.memealerts.state_secret.get_secret_value(), algorithms=["HS256"])
        assert payload["user_id"] == test_user.id
        assert 0 < payload["exp"] - datetime.now(UTC).timestamp() <= 5 * 60


# ── GET /memealerts/callback ────────────────────────────────────────────────


class CallbackWorld:
    """Зависимости колбэка: обмен code и данные канала Memealerts — фейки, фабрика сессий — тестовая."""

    def __init__(self, db_session, *, tokens=TOKENS, ma_user: MAUserInfo | None = None) -> None:
        self.memealerts = SimpleNamespace(auth_user=AsyncMock(return_value=tokens))
        self.memealerts_v2 = SimpleNamespace(get_user_info=AsyncMock(return_value=ma_user))
        self.twitch = fake_twitch()
        self.factory = session_factory(db_session)


async def _run_callback(client, world: CallbackWorld, state: str, code: str = "abc"):
    deps = {
        "memealerts": world.memealerts,
        "memealerts_v2": world.memealerts_v2,
        "twitch": world.twitch,
        "db_session_factory": world.factory,
    }
    with provide_overrides(callback, deps):
        return await client.get(CALLBACK, params={"code": code, "state": state})


class TestCallback:
    async def test_requires_session(self, client, db_session, test_user):
        world = CallbackWorld(db_session)

        resp = await _run_callback(client, world, _state(test_user.id))

        assert resp.status_code == 401

    @pytest.mark.parametrize("params", [{"code": "abc"}, {"state": "abc"}])
    async def test_code_and_state_are_required(self, client, test_user_cookie, params):
        resp = await client.get(CALLBACK, params=params, cookies=test_user_cookie)

        assert resp.status_code == 422

    async def test_expired_state_is_403(self, client, user_auth_mock, db_session, test_user):
        world = CallbackWorld(db_session)

        resp = await _run_callback(client, world, _state(test_user.id, expires_in=timedelta(seconds=-60)))

        assert resp.status_code == 403
        assert resp.json()["detail"] == "Signature has expired"
        world.memealerts.auth_user.assert_not_awaited()

    async def test_forged_state_is_403(self, client, user_auth_mock, db_session, test_user):
        """state, подписанный не нашим ключом, не принимается — ссылку колбэка не подделать."""
        world = CallbackWorld(db_session)

        resp = await _run_callback(client, world, _state(test_user.id, secret="another-secret"))

        assert resp.status_code == 403
        assert resp.json()["detail"] == "Invalid `state` value"
        world.memealerts.auth_user.assert_not_awaited()

    async def test_state_of_another_user_is_403(self, client, user_auth_mock, db_session, test_user):
        """Ссылку колбэка, пришедшую другому пользователю сайта, обменять нельзя."""
        world = CallbackWorld(db_session)

        resp = await _run_callback(client, world, _state(test_user.id + 1))

        assert resp.status_code == 403
        assert resp.json()["detail"] == "Invalid `state` value"
        world.memealerts.auth_user.assert_not_awaited()

    @pytest.mark.parametrize(
        ("error", "expected_start"),
        [
            ("invalid_grant", "Код авторизации истёк или уже использован"),
            ("invalid_client", "Ошибка приложения Memealerts"),
            ("server_error", "Ошибка авторизации Memealerts: server_error"),
        ],
    )
    async def test_code_exchange_errors_are_explained(
        self, client, user_auth_mock, db_session, test_user, error, expected_start
    ):
        world = CallbackWorld(db_session)
        world.memealerts.auth_user.side_effect = MATokenRefreshError(error)

        resp = await _run_callback(client, world, _state(test_user.id))

        assert resp.status_code == 400
        assert resp.json()["detail"].startswith(expected_start)

    async def test_missing_tokens_is_400(self, client, user_auth_mock, db_session, test_user):
        world = CallbackWorld(db_session, tokens=None)

        resp = await _run_callback(client, world, _state(test_user.id))

        assert resp.status_code == 400
        assert "Memealerts не вернул токен" in resp.json()["detail"]
        world.memealerts_v2.get_user_info.assert_not_awaited()

    async def test_links_channel_and_returns_to_panel(self, client, user_auth_mock, db_session, test_user):
        """Ссылка на канал и склонения валюты подтягиваются в настройки; свои значения пользователя не затираются."""
        declensions = MACurrencyNameDeclensions(
            genitive="печенек", accusative="печеньки", multiple=MACurrencyNameDeclensionsMultiple(genitive="печенюшек")
        )
        world = CallbackWorld(db_session, ma_user=_ma_user(declensions=declensions))
        test_user.memealerts.memecoin_name_genitive_override = "мои"
        await db_session.commit()

        resp = await _run_callback(client, world, _state(test_user.id))

        assert resp.status_code == 307
        assert resp.headers["location"] == "/panel/memealerts"
        world.memealerts.auth_user.assert_awaited_once_with(authorization_code="abc", user=test_user)
        world.memealerts_v2.get_user_info.assert_awaited_once_with(TOKENS)
        assert (
            await _setting(db_session, TwitchUserSettings, TwitchUserSettings.memealerts_link, test_user.id) == "vasya"
        )
        ma = MemealertsSettings
        assert await _setting(db_session, ma, ma.ma_memecoin_name_genitive, test_user.id) == "печенек"
        assert await _setting(db_session, ma, ma.ma_memecoin_name_accusative, test_user.id) == "печеньки"
        assert await _setting(db_session, ma, ma.ma_memecoin_name_genitive_multiple, test_user.id) == "печенюшек"
        assert await _setting(db_session, ma, ma.memecoin_name_genitive_override, test_user.id) == "мои"
        world.twitch.update_reward.assert_not_awaited()

    async def test_reenables_reward_after_linking(self, client, user_auth_mock, db_session, test_user):
        """Награда была выключена при отвязке — после повторного подключения включается."""
        reward_id = uuid4()
        test_user.memealerts.memealerts_reward = reward_id
        await db_session.commit()
        world = CallbackWorld(db_session)

        resp = await _run_callback(client, world, _state(test_user.id))

        assert resp.status_code == 307
        world.twitch.update_reward.assert_awaited_once_with(
            test_user,
            reward_id,
            is_enabled=True,
            is_user_input_required=True,
            should_redemptions_skip_request_queue=False,
        )

    async def test_reward_update_failure_does_not_break_linking(self, client, user_auth_mock, db_session, test_user):
        test_user.memealerts.memealerts_reward = uuid4()
        await db_session.commit()
        world = CallbackWorld(db_session)
        world.twitch.update_reward.side_effect = HELIX_DOWN

        resp = await _run_callback(client, world, _state(test_user.id))

        assert resp.status_code == 307

    async def test_user_info_failure_does_not_break_linking(self, client, user_auth_mock, db_session, test_user):
        world = CallbackWorld(db_session)
        world.memealerts_v2.get_user_info.side_effect = RuntimeError("memealerts down")

        resp = await _run_callback(client, world, _state(test_user.id))

        assert resp.status_code == 307
        assert await _setting(db_session, TwitchUserSettings, TwitchUserSettings.memealerts_link, test_user.id) is None


# ── /api/user/memealerts ───────────────────────────────────────────────────


class TestDeleteTokens:
    async def test_requires_session(self, client, test_user):
        resp = await client.request("DELETE", API)

        assert resp.status_code == 401

    async def test_deletes_tokens_and_disables_reward(self, client, user_auth_mock, test_user):
        reward_id = uuid4()
        test_user.memealerts.memealerts_reward = reward_id
        memealerts = SimpleNamespace(delete_token=AsyncMock())
        twitch = _reward_twitch()

        with provide_overrides(delete_ma_tokens, {"memealerts": memealerts, "twitch": twitch}):
            resp = await client.request("DELETE", API)

        assert resp.status_code == 200
        assert resp.json() == {"title": "Memealerts", "message": "Привязка к аккаунту Memealerts удалена."}
        memealerts.delete_token.assert_awaited_once_with(test_user)
        twitch.disable_reward.assert_awaited_once_with(test_user, reward_id)

    async def test_without_reward_twitch_is_not_touched(self, client, user_auth_mock, test_user):
        twitch = _reward_twitch()

        with provide_overrides(
            delete_ma_tokens, {"memealerts": SimpleNamespace(delete_token=AsyncMock()), "twitch": twitch}
        ):
            resp = await client.request("DELETE", API)

        assert resp.status_code == 200
        twitch.disable_reward.assert_not_awaited()

    async def test_reward_disable_failure_is_tolerated(self, client, user_auth_mock, test_user):
        test_user.memealerts.memealerts_reward = uuid4()
        twitch = _reward_twitch()
        twitch.disable_reward.side_effect = HELIX_DOWN

        with provide_overrides(
            delete_ma_tokens, {"memealerts": SimpleNamespace(delete_token=AsyncMock()), "twitch": twitch}
        ):
            resp = await client.request("DELETE", API)

        assert resp.status_code == 200


class TestDisableReward:
    async def test_requires_session(self, client, test_user):
        resp = await client.request("DELETE", REWARD)

        assert resp.status_code == 401

    async def test_no_reward_is_404(self, client, user_auth_mock, test_user):
        twitch = _reward_twitch()

        with provide_overrides(disable_reward, {"twitch": twitch}):
            resp = await client.request("DELETE", REWARD)

        assert resp.status_code == 404
        assert resp.json()["message"] == "Награда не найдена."
        twitch.disable_reward.assert_not_awaited()

    async def test_reward_is_disabled_on_twitch(self, client, user_auth_mock, test_user):
        reward_id = uuid4()
        test_user.memealerts.memealerts_reward = reward_id
        twitch = _reward_twitch()

        with provide_overrides(disable_reward, {"twitch": twitch}):
            resp = await client.request("DELETE", REWARD)

        assert resp.status_code == 200
        assert resp.json()["message"] == "Награда для начисления мемкоинов отключена."
        twitch.disable_reward.assert_awaited_once_with(test_user, reward_id)

    async def test_expired_twitch_token_is_400(self, client, user_auth_mock, test_user):
        test_user.memealerts.memealerts_reward = uuid4()
        twitch = _reward_twitch()
        twitch.disable_reward.side_effect = EXPIRED

        with provide_overrides(disable_reward, {"twitch": twitch}):
            resp = await client.request("DELETE", REWARD)

        assert resp.status_code == 400
        assert resp.json() == {"title": "Ошибка", "message": TOKEN_EXPIRED}


class TestCreateReward:
    async def test_requires_session(self, client, test_user):
        resp = await client.put(REWARD)

        assert resp.status_code == 401

    @pytest.mark.parametrize(
        ("accusative", "expected_title"),
        [(None, "Получить мемкоины"), ("мемчики", "Получить мемчики"), ("ПЕЧЕНЬКИ", "Получить печеньки")],
    )
    async def test_reward_is_created_and_subscribed(
        self, client, user_auth_mock, test_user, db_session, accusative, expected_title
    ):
        """Название награды — из склонения валюты канала (своё значение важнее автоматического), цена 1000."""
        test_user.memealerts.memecoin_name_accusative_multiple_override = accusative
        await db_session.commit()
        reward_id = str(uuid4())  # колонка memealerts_reward — UUID
        twitch = fake_twitch()
        twitch.create_reward.return_value = SimpleNamespace(id=reward_id, cost=1000)

        with provide_overrides(create_reward, {"twitch": twitch, "db_session_factory": session_factory(db_session)}):
            resp = await client.put(REWARD)

        assert resp.status_code == 201, resp.text
        assert resp.json() == {"title": "Успешно", "message": "Награда создана."}
        args, kwargs = twitch.create_reward.await_args
        assert args[:3] == (test_user, expected_title, 1000)
        assert len(args) == 4  # четвёртый — текст подсказки к награде
        assert kwargs == {"is_user_input_required": True}
        twitch.subscribe_reward.assert_awaited_once_with(test_user, reward_id)
        saved = await _setting(db_session, MemealertsSettings, MemealertsSettings.memealerts_reward, test_user.id)
        assert str(saved) == reward_id

    @pytest.mark.parametrize(
        ("error", "expected_message"),
        [
            (TwitchAPIException("CREATE_CUSTOM_REWARD_DUPLICATE_REWARD"), "Награда уже существует."),
            (TwitchAPIException("CREATE_CUSTOM_REWARD_TOO_MANY_REWARDS"), "Слишком много наград на канале."),
            (HELIX_DOWN, "helix down"),
            (EXPIRED, TOKEN_EXPIRED),
        ],
    )
    async def test_twitch_errors_are_400(self, client, user_auth_mock, test_user, db_session, error, expected_message):
        twitch = fake_twitch()
        twitch.create_reward.side_effect = error

        with provide_overrides(create_reward, {"twitch": twitch, "db_session_factory": session_factory(db_session)}):
            resp = await client.put(REWARD)

        assert resp.status_code == 400
        assert resp.json()["message"] == expected_message
        twitch.subscribe_reward.assert_not_awaited()


class TestRewardCost:
    async def test_requires_session(self, client, test_user):
        resp = await client.get(REWARD)

        assert resp.status_code == 401

    async def test_no_reward_is_400(self, client, user_auth_mock, test_user):
        with provide_overrides(get_reward_cost, {"twitch": _reward_twitch()}):
            resp = await client.get(REWARD)

        assert resp.status_code == 400
        assert resp.json()["message"] == "Награда не существует."

    @pytest.mark.parametrize("cost", [1234, None])
    async def test_cost_is_reported(self, client, user_auth_mock, test_user, cost):
        """Награда исчезла на Twitch (None) — панель получает пустую цену, а не ошибку."""
        reward_id = uuid4()
        test_user.memealerts.memealerts_reward = reward_id
        twitch = _reward_twitch()
        twitch.get_reward.return_value = SimpleNamespace(cost=cost) if cost is not None else None

        with provide_overrides(get_reward_cost, {"twitch": twitch}):
            resp = await client.get(REWARD)

        assert resp.status_code == 200
        assert resp.json() == {"cost": cost}
        twitch.get_reward.assert_awaited_once_with(test_user, reward_id)

    @pytest.mark.parametrize(("error", "expected_message"), [(EXPIRED, TOKEN_EXPIRED), (HELIX_DOWN, "helix down")])
    async def test_twitch_errors_are_400(self, client, user_auth_mock, test_user, error, expected_message):
        test_user.memealerts.memealerts_reward = uuid4()
        twitch = _reward_twitch()
        twitch.get_reward.side_effect = error

        with provide_overrides(get_reward_cost, {"twitch": twitch}):
            resp = await client.get(REWARD)

        assert resp.status_code == 400
        assert resp.json()["message"] == expected_message


class TestUpdateReward:
    async def test_requires_session(self, client, test_user):
        resp = await client.patch(REWARD, json={"cost": 500})

        assert resp.status_code == 401

    async def test_no_reward_is_400(self, client, user_auth_mock, test_user):
        twitch = fake_twitch()

        with provide_overrides(update_reward, {"twitch": twitch}):
            resp = await client.patch(REWARD, json={"cost": 500})

        assert resp.status_code == 400
        twitch.update_reward.assert_not_awaited()

    @pytest.mark.parametrize(
        ("payload", "expected_cost", "expected_message"),
        [({"cost": 500}, 500, "Стоимость награды обновлена."), (None, None, "Награда обновлена.")],
    )
    async def test_reward_is_updated(self, client, user_auth_mock, test_user, payload, expected_cost, expected_message):
        reward_id = uuid4()
        test_user.memealerts.memealerts_reward = reward_id
        twitch = fake_twitch()

        with provide_overrides(update_reward, {"twitch": twitch}):
            resp = await client.patch(REWARD, json=payload)

        assert resp.status_code == 200
        assert resp.json() == {"title": "Успешно", "message": expected_message}
        twitch.update_reward.assert_awaited_once_with(
            test_user,
            reward_id,
            is_enabled=True,
            is_user_input_required=True,
            should_redemptions_skip_request_queue=False,
            cost=expected_cost,
        )

    @pytest.mark.parametrize(
        ("error", "expected_message"),
        [
            (TwitchResourceNotFound("404"), "Награда не найдена на Twitch — создайте её заново."),
            (EXPIRED, TOKEN_EXPIRED),
            (HELIX_DOWN, "helix down"),
        ],
    )
    async def test_twitch_errors_are_400(self, client, user_auth_mock, test_user, error, expected_message):
        test_user.memealerts.memealerts_reward = uuid4()
        twitch = fake_twitch()
        twitch.update_reward.side_effect = error

        with provide_overrides(update_reward, {"twitch": twitch}):
            resp = await client.patch(REWARD, json={"cost": 500})

        assert resp.status_code == 400
        assert resp.json()["message"] == expected_message
