# ruff: noqa: S101

"""Тесты истории покупок мемкоинов: API и страница панели.

Запись исходов при выкупе награды (дедуп-маркер, ветки ошибок) — test_eventsub_reward_memealerts.py.
"""

from typing import Any
from uuid import uuid4

from database.models import MemealertsDeposit, User
from schemas.enums import MemealertsDepositError, MemealertsDepositStatus

# ----------------------------------------------------------------------
# API /api/user/memealerts/deposits
# ----------------------------------------------------------------------


async def _add_deposit(db_session: Any, twitch_id: str, **overrides: Any) -> int:
    values: dict[str, Any] = {
        "redemption_id": uuid4(),
        "chatter_twitch_id": "42",
        "chatter_login": "viewer",
        "memealerts_username": "viewer_ma",
        "points_spent": 1000,
        "memecoins": 2,
        "status": MemealertsDepositStatus.SUCCEEDED,
    }
    values.update(overrides)
    deposit = MemealertsDeposit(twitch_id=twitch_id, **values)
    db_session.add(deposit)
    await db_session.commit()
    await db_session.refresh(deposit)
    return deposit.id


async def test_deposits_requires_auth(client):  # noqa: ARG001
    resp = await client.get("/api/user/memealerts/deposits")
    assert resp.status_code in (401, 403)


async def test_deposits_pagination_and_isolation(client, user_auth_mock, test_user, db_session):  # noqa: ARG001
    other = User(
        twitch_id="999999",
        login_name="other_streamer",
        profile_image_url="https://example.com/o.png",
        access_token="t",
        refresh_token="t",
    )
    db_session.add(other)
    await db_session.commit()

    ok_id = await _add_deposit(db_session, test_user.twitch_id)
    fail_id = await _add_deposit(
        db_session,
        test_user.twitch_id,
        redemption_id=uuid4(),
        status=MemealertsDepositStatus.FAILED,
        error=MemealertsDepositError.NOT_SUPPORTER,
        points_spent=None,
    )
    await _add_deposit(db_session, other.twitch_id)  # чужая покупка

    resp = await client.get("/api/user/memealerts/deposits", params={"limit": 1})
    assert resp.status_code == 200
    page1 = resp.json()
    assert [item["id"] for item in page1["items"]] == [fail_id]  # новее → старше
    assert page1["next_cursor"] == fail_id
    failed = page1["items"][0]
    assert failed["status"] == "failed"
    assert failed["error"] == "not_supporter"
    assert failed["points_spent"] is None

    resp = await client.get("/api/user/memealerts/deposits", params={"limit": 10, "before_id": page1["next_cursor"]})
    page2 = resp.json()
    assert [item["id"] for item in page2["items"]] == [ok_id]
    assert page2["next_cursor"] is None
    item = page2["items"][0]
    assert item["status"] == "succeeded"
    assert item["chatter_login"] == "viewer"
    assert item["memealerts_username"] == "viewer_ma"
    assert item["points_spent"] == 1000
    assert item["memecoins"] == 2


# ----------------------------------------------------------------------
# Страница /panel/memealerts
# ----------------------------------------------------------------------


async def test_panel_memealerts_history_visible_for_v2(client, user_auth_mock, test_user, db_session):  # noqa: ARG001
    test_user.memealerts.access_token = "token"
    await db_session.commit()

    resp = await client.get("/panel/memealerts")

    assert resp.status_code == 200
    assert "История пополнений" in resp.text
    assert "Стоимость 1 мемкоина" in resp.text


async def test_panel_memealerts_history_hidden_without_v2(client, user_auth_mock, test_user):  # noqa: ARG001
    resp = await client.get("/panel/memealerts")

    assert resp.status_code == 200
    assert "История пополнений" not in resp.text
