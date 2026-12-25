# ruff: noqa: S101, ARG001, ARG002

"""Страницы публичных галерей (routers/web/galleries.py): только для авторизованных; галерея
референсов уважает настройку приватности владельца и модерацию."""

from uuid import uuid4

import pytest

from database.models import CharacterInfo

PAGES = [
    ("/stickers", "ai-stickers-grid"),
    ("/references", "references-grid"),
]


@pytest.mark.parametrize(("path", "_marker"), PAGES)
async def test_requires_session(client, path, _marker):
    resp = await client.get(path)

    assert resp.status_code == 401


@pytest.mark.parametrize(("path", "marker"), PAGES)
async def test_page_renders_for_authorized_user(client, user_auth_mock, path, marker):
    resp = await client.get(path)

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert marker in resp.text


async def test_references_page_is_empty_without_public_references(client, user_auth_mock, test_user, db_session):
    test_user.settings.ai_reference_show_in_profile = False
    await db_session.commit()
    db_session.add(CharacterInfo(name="test_user", description="котик", approved=True))
    await db_session.commit()

    resp = await client.get("/references")

    assert "Публичных референсов пока нет." in resp.text


@pytest.mark.parametrize(("approved", "shown"), [(True, True), (False, False), (None, False)])
async def test_references_page_lists_only_approved_public_references(
    client, user_auth_mock, test_user, db_session, approved, shown
):
    """Галерея показывает только одобренные референсы: отклонённые и ещё не проверенные в неё не попадают."""
    test_user.settings.ai_reference_show_in_profile = True
    await db_session.commit()
    file_id = uuid4()
    db_session.add(CharacterInfo(name="Test_User", description="котик", file_id=file_id, approved=approved))
    await db_session.commit()

    resp = await client.get("/references")

    assert resp.status_code == 200
    assert (f"/files/refs/{file_id}" in resp.text) is shown


async def test_references_page_keeps_hidden_profiles_out(client, user_auth_mock, test_user, db_session):
    test_user.settings.ai_reference_show_in_profile = False
    await db_session.commit()
    file_id = uuid4()
    db_session.add(CharacterInfo(name="test_user", description="котик", file_id=file_id, approved=True))
    await db_session.commit()

    resp = await client.get("/references")

    assert str(file_id) not in resp.text
