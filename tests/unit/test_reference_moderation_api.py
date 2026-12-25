# ruff: noqa: S101, ARG001, ARG002

"""Модерация референсов (routers/api/reference_moderation.py): только штат; утверждает и отклоняет
конкретный референс — именно от ``approved`` зависит, попадает ли он в публичную галерею."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from database.models import CharacterInfo
from utils.reference_moderation import REFERENCE_MODERATOR_LOGINS

MODERATION = "/api/moderation/references"
STAFF_LOGIN = sorted(REFERENCE_MODERATOR_LOGINS - {"quantum075"})[0]


async def _reference(db_session, name: str = "streamer") -> CharacterInfo:
    reference = CharacterInfo(name=name, description="котик", approved=None)
    db_session.add(reference)
    await db_session.commit()
    return reference


async def test_requires_session(client, db_session):
    reference = await _reference(db_session)

    resp = await client.patch(f"{MODERATION}/{reference.id}", json={"approved": True})

    assert resp.status_code == 401


async def test_regular_user_cannot_moderate(client, user_auth_mock, test_user, db_session):
    reference = await _reference(db_session)

    resp = await client.patch(f"{MODERATION}/{reference.id}", json={"approved": True})

    assert resp.status_code == 403
    await db_session.refresh(reference, attribute_names=["approved"])
    assert reference.approved is None


@pytest.mark.parametrize("approved", [True, False])
async def test_staff_sets_moderation_verdict(client, user_auth_mock, test_user, db_session, approved):
    test_user.login_name = STAFF_LOGIN
    await db_session.commit()
    reference = await _reference(db_session)

    resp = await client.patch(f"{MODERATION}/{reference.id}", json={"approved": approved})

    assert resp.status_code == 200
    assert resp.json() == {"result": True}
    saved = await db_session.scalar(select(CharacterInfo.approved).where(CharacterInfo.id == reference.id))
    assert saved is approved


async def test_unknown_reference_is_404(client, user_auth_mock, test_user, db_session):
    test_user.login_name = STAFF_LOGIN
    await db_session.commit()

    resp = await client.patch(f"{MODERATION}/{uuid4()}", json={"approved": True})

    assert resp.status_code == 404


@pytest.mark.parametrize("payload", [{}, {"approved": "maybe"}, {"approved": None}])
async def test_verdict_must_be_a_boolean(client, user_auth_mock, test_user, db_session, payload):
    test_user.login_name = STAFF_LOGIN
    await db_session.commit()
    reference = await _reference(db_session)

    resp = await client.patch(f"{MODERATION}/{reference.id}", json=payload)

    assert resp.status_code == 422
