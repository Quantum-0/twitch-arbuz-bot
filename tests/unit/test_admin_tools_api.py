# ruff: noqa: S101, ARG001, ARG002, S105, S106

"""Admin-API (routers/api/admin_api.py): баланс стримера, отправка сообщения от бота и подписки
EventSub — доступ по HTTP Basic; live-снимок /flowviz — штатным по сессии."""

from base64 import b64encode
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

import services.healthcheck as hc
from config import settings
from database.models import BalanceOperation
from routers.api.admin_api import (
    flowviz_rates,
    get_eventsub_subscriptions,
    healthcheck,
    send_message,
)
from tests.unit.fixtures.fake_redis import FakeRedis, SessionCtx
from tests.unit.test_healthcheck import FakeAsyncClient
from tests.unit.test_user_api import provide_overrides
from utils.reference_moderation import REFERENCE_MODERATOR_LOGINS

BALANCE = "/api/admin/balance"
DEPOSIT = f"{BALANCE}/deposit"
SEND_MESSAGE = "/api/admin/send_message"
FLOWVIZ = "/api/admin/flowviz"
SUBSCRIPTIONS = "/api/admin/eventsub/subscriptions"
HEALTHCHECK = "/api/admin/healthcheck"
BASIC_ONLY = (BALANCE, DEPOSIT, SEND_MESSAGE, SUBSCRIPTIONS)
STAFF_LOGIN = sorted(REFERENCE_MODERATOR_LOGINS - {"quantum075"})[0]


def _basic(login: str | None = None, password: str | None = None) -> dict[str, str]:
    login = settings.app.admin_api_login if login is None else login
    password = settings.app.admin_api_password.get_secret_value() if password is None else password
    return {"Authorization": "Basic " + b64encode(f"{login}:{password}".encode()).decode()}


async def _call(client, path: str, **kwargs):
    """Запрос к ручке Basic-auth админки с корректными параметрами."""
    if path == DEPOSIT:
        return await client.post(path, json={"twitch_login": "test_user", "amount": "10.00"}, **kwargs)
    if path == SEND_MESSAGE:
        return await client.post(path, params={"channel": "test_user", "message": "привет"}, **kwargs)
    params = {"twitch_login": "test_user"} if path == BALANCE else None
    return await client.get(path, params=params, **kwargs)


# ── Доступ ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", BASIC_ONLY)
async def test_basic_credentials_are_required(client, test_user, test_user_cookie, path):
    """Ручки для внешних скриптов: сессионной авторизации недостаточно, пароль проверяется строго."""
    assert (await _call(client, path)).status_code == 401
    assert (await _call(client, path, cookies=test_user_cookie)).status_code == 401
    wrong = await _call(client, path, headers=_basic(password="wrong-password"))
    assert wrong.status_code == 403
    assert wrong.headers["www-authenticate"] == "Basic"


# ── Баланс ──────────────────────────────────────────────────────────────────


class TestBalance:
    async def test_unknown_streamer_is_404(self, client, test_user):
        resp = await client.get(BALANCE, params={"twitch_login": "ghost"}, headers=_basic())

        assert resp.status_code == 404

    async def test_login_is_required(self, client):
        resp = await client.get(BALANCE, headers=_basic())

        assert resp.status_code == 422

    async def test_totals_are_reported(self, client, test_user, db_session):
        test_user.total_deposited = Decimal("100.00")
        test_user.total_spent = Decimal("30.00")
        await db_session.commit()
        await db_session.refresh(test_user, ["balance"])  # computed-колонка не пересчитывается сама

        resp = await client.get(BALANCE, params={"twitch_login": "test_user"}, headers=_basic())

        assert resp.status_code == 200
        assert resp.json() == {
            "twitch_login": "test_user",
            "total_deposited": "100.00",
            "total_spent": "30.00",
            "balance": "70.00",
        }


class TestDeposit:
    async def test_unknown_streamer_is_404(self, client, test_user):
        resp = await client.post(DEPOSIT, json={"twitch_login": "ghost", "amount": "10"}, headers=_basic())

        assert resp.status_code == 404

    @pytest.mark.parametrize("amount", ["0", "-5", "500.01", "десять"])
    async def test_amount_is_bounded(self, client, test_user, db_session, amount):
        resp = await client.post(DEPOSIT, json={"twitch_login": "test_user", "amount": amount}, headers=_basic())

        assert resp.status_code == 422
        assert (await db_session.execute(select(BalanceOperation.id))).scalars().all() == []

    async def test_deposit_is_clamped_to_balance_cap(self, client, test_user, db_session):
        """Баланс не растёт выше 1000: начисляется столько, сколько влезает, на самом потолке — ничего."""
        test_user.total_deposited = Decimal("990.00")
        await db_session.commit()
        await db_session.refresh(test_user, ["balance"])

        top_up = await client.post(DEPOSIT, json={"twitch_login": "test_user", "amount": "500.00"}, headers=_basic())
        at_cap = await client.post(DEPOSIT, json={"twitch_login": "test_user", "amount": "10.00"}, headers=_basic())

        assert top_up.status_code == 200
        assert top_up.json() == {"twitch_login": "test_user", "deposited": "10.00", "balance": "1000.00"}
        assert at_cap.status_code == 200
        assert at_cap.json()["deposited"] == "0.00"
        amounts = (await db_session.execute(select(BalanceOperation.amount))).scalars().all()
        assert amounts == [Decimal("10.00")]


class TestSendMessage:
    async def test_unknown_channel_is_404(self, client, test_user):
        chat_bot = SimpleNamespace(send_message=AsyncMock())

        with provide_overrides(send_message, {"chat_bot": chat_bot}):
            resp = await client.post(SEND_MESSAGE, params={"channel": "ghost", "message": "привет"}, headers=_basic())

        assert resp.status_code == 404
        chat_bot.send_message.assert_not_awaited()

    @pytest.mark.parametrize("params", [{}, {"channel": "test_user"}, {"message": "привет"}])
    async def test_channel_and_message_are_required(self, client, test_user, params):
        with provide_overrides(send_message, {"chat_bot": SimpleNamespace(send_message=AsyncMock())}):
            resp = await client.post(SEND_MESSAGE, params=params, headers=_basic())

        assert resp.status_code == 422

    async def test_message_is_sent_to_channel_chat(self, client, test_user):
        chat_bot = SimpleNamespace(send_message=AsyncMock())

        with provide_overrides(send_message, {"chat_bot": chat_bot}):
            resp = await client.post(
                SEND_MESSAGE, params={"channel": "test_user", "message": "привет"}, headers=_basic()
            )

        assert resp.status_code == 200
        chat_bot.send_message.assert_awaited_once_with(test_user, "привет")


# ── Штатные ручки (сессия) ─────────────────────────────────────────────────


class TestFlowviz:
    async def test_requires_session(self, client):
        resp = await client.get(FLOWVIZ)

        assert resp.status_code == 401

    async def test_forbidden_for_regular_user(self, client, user_auth_mock):
        resp = await client.get(FLOWVIZ)

        assert resp.status_code == 403

    async def test_snapshot_for_staff(self, client, user_auth_mock, test_user, db_session):
        test_user.login_name = STAFF_LOGIN
        await db_session.commit()
        statistics = SimpleNamespace(count_active_channels=AsyncMock(return_value=3))
        sse_manager = SimpleNamespace(snapshot=AsyncMock(return_value={"123456:msg": 2}))

        with provide_overrides(flowviz_rates, {"statistics": statistics, "sse_manager": sse_manager}):
            resp = await client.get(FLOWVIZ)

        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {"ts", "rates", "sse", "active_channels"}
        assert isinstance(body["ts"], float)
        assert isinstance(body["rates"], dict)  # type → subtype → единиц/с (LiveRegistry)
        assert body["sse"] == {"123456:msg": 2}
        assert body["active_channels"] == 3


class TestHealthcheck:
    async def test_requires_staff_session(self, client, test_user, test_user_cookie):
        """Ручка статус-карточки /server: штатная сессия штатного, иначе 401/403."""
        assert (await client.get(HEALTHCHECK)).status_code == 401
        assert (await client.get(HEALTHCHECK, cookies=test_user_cookie)).status_code == 403

    async def test_statuses_are_reported_for_staff(self, client, user_auth_mock, test_user, db_session, monkeypatch):
        """Статусы шести сервисов собираются в один ответ; внешние HTTP-проверки идут без сети."""
        test_user.login_name = STAFF_LOGIN
        await db_session.commit()
        monkeypatch.setattr(hc.httpx, "AsyncClient", FakeAsyncClient)
        infra = {
            "db_session_factory": lambda: SessionCtx(db_session),
            "redis": FakeRedis(),
            "mqtt": SimpleNamespace(is_alive=True),
            "twitch": SimpleNamespace(get_bot_auth_token=lambda: "bot-token"),
        }

        with provide_overrides(healthcheck, infra):
            resp = await client.get(HEALTHCHECK)

        assert resp.status_code == 200
        services = resp.json()["services"]
        assert set(services) == {"db", "redis", "mqtt", "tts", "telegram", "twitch"}
        for name in ("db", "redis", "mqtt"):
            assert services[name]["status"] == "ok", name


class TestEventSubscriptions:
    async def test_summary_is_built_from_twitch(self, client):
        subscriptions = [
            SimpleNamespace(
                id="s1",
                type="channel.follow",
                version="1",
                status="enabled",
                condition={"broadcaster_user_id": "1"},
                cost=0,
                created_at=datetime(2026, 12, 3, 12, tzinfo=UTC),
            ),
            SimpleNamespace(
                id="s2",
                type="channel.raid",
                version="1",
                status="enabled",
                condition={"to_broadcaster_user_id": "1"},
                cost=1,
                created_at=None,
            ),
        ]
        twitch = SimpleNamespace(get_subscriptions=AsyncMock(return_value=subscriptions))

        with provide_overrides(get_eventsub_subscriptions, {"twitch": twitch}):
            resp = await client.get(SUBSCRIPTIONS, headers=_basic())

        assert resp.status_code == 200
        assert resp.json() == {
            "total_count": 2,
            "total_cost": 1,
            "cost_by_type": {"channel.follow": 0, "channel.raid": 1},
            "subscriptions": [
                {
                    "id": "s1",
                    "type": "channel.follow",
                    "version": "1",
                    "status": "enabled",
                    "condition": {"broadcaster_user_id": "1"},
                    "cost": 0,
                    "created_at": "2026-12-03T12:00:00+00:00",
                },
                {
                    "id": "s2",
                    "type": "channel.raid",
                    "version": "1",
                    "status": "enabled",
                    "condition": {"to_broadcaster_user_id": "1"},
                    "cost": 1,
                    "created_at": None,
                },
            ],
        }
