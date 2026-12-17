# ruff: noqa: S101

"""Тесты истории загрузки клипов: страница /clips-history + API /api/user/telegram/clips."""

from datetime import UTC, datetime, timedelta

from database.models import ClipDelivery, User
from utils.telegram import TG_CLIPS_BETA_USERS

# Шаблон превью Twitch — размеры (%{width}x%{height}) подставляет API:
# clip → 260x147, highlight → 320x180 (routers/api/user/telegram.py::_THUMBNAIL_SIZES).
THUMB_TEMPLATE = "https://static-cdn.jtvnw.net/previews-ttv/live_test-440x248-preview-%{width}x%{height}.jpg"


async def _add_clip(
    db_session,
    user_id: int,
    twitch_id: str,
    kind: str = "clip",
    status: str = "success",
    **kwargs,
) -> ClipDelivery:
    clip = ClipDelivery(
        user_id=user_id,
        kind=kind,
        twitch_id=twitch_id,
        title=kwargs.pop("title", f"Клип {twitch_id}"),
        url=kwargs.pop("url", f"https://clips.twitch.tv/{twitch_id}"),
        twitch_created_at=kwargs.pop("twitch_created_at", datetime(2026, 12, 10, 12, 0, 0)),
        thumbnail_url=kwargs.pop("thumbnail_url", None),
        status=status,
        **kwargs,
    )
    db_session.add(clip)
    await db_session.commit()
    await db_session.refresh(clip)
    return clip


# ----------------------------------------------------------------------
# Страница /clips-history
# ----------------------------------------------------------------------


async def test_clips_history_page_requires_auth(client, session_override):  # noqa: ARG001
    resp = await client.get("/clips-history", follow_redirects=False)
    assert resp.status_code in (302, 307)


async def test_clips_history_page_renders_for_beta_user(client, user_auth_mock, test_user, db_session):  # noqa: ARG001
    test_user.login_name = "quantum075"
    await db_session.commit()
    # UPDATE строки users экспайрит computed-колонку balance — base.html читает
    # её синхронно (готча из AGENTS.md), перепрогреваем как в test_user.
    await db_session.refresh(test_user, attribute_names=["balance"])
    resp = await client.get("/clips-history")
    assert resp.status_code == 200
    assert "История загрузки клипов" in resp.text
    assert "/static/js/clips_history.js" in resp.text


async def test_clips_history_page_404_for_non_beta(client, user_auth_mock, test_user):  # noqa: ARG001
    assert test_user.login_name not in TG_CLIPS_BETA_USERS
    resp = await client.get("/clips-history", follow_redirects=False)
    assert resp.status_code == 404


# ----------------------------------------------------------------------
# API /api/user/telegram/clips
# ----------------------------------------------------------------------


async def test_clips_api_403_for_non_beta(client, user_auth_mock, test_user, db_session):  # noqa: ARG001
    test_user.login_name = "not_in_beta"
    await db_session.commit()
    resp = await client.get("/api/user/telegram/clips")
    assert resp.status_code == 403


async def test_clips_api_pagination_and_isolation(client, user_auth_mock, test_user, db_session):  # noqa: ARG001
    test_user.login_name = "quantum075"
    await db_session.commit()

    other = User(
        twitch_id="999999",
        login_name="other_streamer",
        profile_image_url="https://example.com/o.png",
        access_token="t",
        refresh_token="t",
    )
    db_session.add(other)
    await db_session.commit()

    first = await _add_clip(db_session, test_user.id, "clipOld")
    second = await _add_clip(db_session, test_user.id, "clipNew")
    await _add_clip(db_session, other.id, "clipForeign")  # чужая доставка

    resp = await client.get("/api/user/telegram/clips", params={"limit": 1})
    assert resp.status_code == 200
    page1 = resp.json()
    assert [item["id"] for item in page1["items"]] == [second.id]  # новее → старше
    assert page1["next_cursor"] == second.id
    assert page1["items"][0]["title"] == "Клип clipNew"
    assert page1["items"][0]["url"] == "https://clips.twitch.tv/clipNew"

    resp = await client.get("/api/user/telegram/clips", params={"limit": 10, "before_id": page1["next_cursor"]})
    page2 = resp.json()
    assert [item["id"] for item in page2["items"]] == [first.id]
    assert page2["next_cursor"] is None


async def test_clips_api_empty_list(client, user_auth_mock, test_user, db_session):  # noqa: ARG001
    test_user.login_name = "quantum075"
    await db_session.commit()
    resp = await client.get("/api/user/telegram/clips")
    assert resp.status_code == 200
    data = resp.json()
    assert data == {"items": [], "next_cursor": None}


async def test_clips_api_substitutes_thumbnail_sizes(client, user_auth_mock, test_user, db_session):  # noqa: ARG001
    test_user.login_name = "quantum075"
    await db_session.commit()
    await _add_clip(db_session, test_user.id, "clipThumb", thumbnail_url=THUMB_TEMPLATE)
    await _add_clip(
        db_session,
        test_user.id,
        "highlightThumb",
        kind="highlight",
        thumbnail_url=THUMB_TEMPLATE,
        error="TG-сервис недоступен",
        status="failed",
        attempts=2,
    )

    resp = await client.get("/api/user/telegram/clips")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 2

    by_id = {item["id"]: item for item in items}
    clip = next(item for item in items if item["kind"] == "clip")
    assert "%{width}" not in clip["thumbnail_url"]
    assert "%{height}" not in clip["thumbnail_url"]
    assert clip["thumbnail_url"] == THUMB_TEMPLATE.replace("%{width}", "260").replace("%{height}", "147")

    highlight = next(item for item in items if item["kind"] == "highlight")
    assert highlight["thumbnail_url"] == THUMB_TEMPLATE.replace("%{width}", "320").replace("%{height}", "180")
    assert highlight["status"] == "failed"
    assert highlight["attempts"] == 2
    assert highlight["error"] == "TG-сервис недоступен"

    # Поля строки: идентификаторы по умолчанию не заполнены
    assert by_id[clip["id"]]["creator_name"] is None
    assert by_id[clip["id"]]["message_link"] is None
    assert by_id[clip["id"]]["uploaded_at"] is None
    assert by_id[clip["id"]]["next_attempt_at"] is None


async def test_clips_api_returns_delivery_details(client, user_auth_mock, test_user, db_session):  # noqa: ARG001
    test_user.login_name = "quantum075"
    await db_session.commit()
    await _add_clip(
        db_session,
        test_user.id,
        "clipSent",
        creator_name="SomeCreator",
        status="success",
        message_link="https://t.me/example_channel/123",
        uploaded_at=datetime(2026, 12, 10, 12, 5, 0),
    )
    await _add_clip(
        db_session,
        test_user.id,
        "clipPending",
        status="pending",
        attempts=3,
        # Строки в БД — naive UTC; «в будущем» относительно текущего UTC.
        next_attempt_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
    )

    resp = await client.get("/api/user/telegram/clips")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 2

    sent = items[1]  # clipSent добавлен первым → старейший id → последний в списке
    assert sent["creator_name"] == "SomeCreator"
    assert sent["message_link"] == "https://t.me/example_channel/123"
    assert sent["uploaded_at"] == "2026-12-10T12:05:00"

    pending = next(item for item in items if item["status"] == "pending")
    assert pending["attempts"] == 3
    assert pending["next_attempt_at"] is not None
    assert pending["uploaded_at"] is None
