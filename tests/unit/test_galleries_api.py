# ruff: noqa: S101, ARG001, ARG002

"""Галереи ИИ-стикеров (routers/api/galleries.py, routers/api/profile_api.py): публичная лента
и вкладки профиля — приватность каналов, «свежесть» стикеров, курсорная пагинация."""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from database.models import GeneratedImage, User
from utils.misc import utc_now_naive

OWN_CHANNEL = 123456  # twitch_id фикстуры test_user
OTHER_CHANNEL = 777
GONE_CHANNEL = 555  # стикер канала, которого уже нет в базе
STALE = timedelta(days=30)  # старше срока хранения (settings.s3.sticker_expires_days)
GALLERY = "/api/galleries/stickers"
PROFILE = "/api/profile/test_user/ai-stickers"


async def _streamer(db_session, login: str, twitch_id: str, *, show_in_profile: bool = True) -> User:
    user = User(
        twitch_id=twitch_id,
        login_name=login,
        profile_image_url=f"https://example.com/{login}.png",
        access_token="test-access-token",
        refresh_token="test-refresh-token",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user, ["settings"])
    user.settings.ai_stickers_show_in_profile = show_in_profile
    await db_session.commit()
    return user


async def _sticker(db_session, channel: int, *, age: timedelta = timedelta(), **fields) -> GeneratedImage:
    image = GeneratedImage(
        prompt=fields.get("prompt", "котик"),
        by_chatter=fields.get("by_chatter", "viewer"),
        on_channel=channel,
        file_id=fields.get("file_id", uuid4()),
        created_at=utc_now_naive() - age,
    )
    db_session.add(image)
    await db_session.commit()
    return image


def _ids(body: dict) -> list[str]:
    return [item["file_id"] for item in body["items"]]


class TestPublicGallery:
    async def test_requires_session(self, client):
        resp = await client.get(GALLERY)

        assert resp.status_code == 401

    async def test_only_fresh_stickers_of_public_channels(self, client, user_auth_mock, db_session, test_user):
        """Лента общая для всех: в неё попадает только то, что владелец канала разрешил показывать."""
        test_user.settings.ai_stickers_show_in_profile = True
        await db_session.commit()
        await _streamer(db_session, "hidden_streamer", "222", show_in_profile=False)
        visible = await _sticker(db_session, OWN_CHANNEL)
        await _sticker(db_session, 222)  # владелец скрыл стикеры профиля
        await _sticker(db_session, GONE_CHANNEL)  # канал удалился — JOIN не находит пользователя
        await _sticker(db_session, OWN_CHANNEL, age=STALE)  # старше срока хранения

        resp = await client.get(GALLERY)

        assert resp.status_code == 200
        body = resp.json()
        assert _ids(body) == [str(visible.file_id)]
        assert body["items"][0]["channel_login"] == "test_user"
        assert body["next_cursor"] is None

    async def test_cursor_pagination(self, client, user_auth_mock, test_user, db_session):
        newest = await _sticker(db_session, OWN_CHANNEL)
        older = await _sticker(db_session, OWN_CHANNEL, age=timedelta(hours=1))
        oldest = await _sticker(db_session, OWN_CHANNEL, age=timedelta(hours=2))

        first = await client.get(GALLERY, params={"limit": 2})
        second = await client.get(GALLERY, params={"limit": 2, "before": first.json()["next_cursor"]})

        assert _ids(first.json()) == [str(newest.file_id), str(older.file_id)]
        assert first.json()["next_cursor"] == first.json()["items"][1]["created_at"]
        assert _ids(second.json()) == [str(oldest.file_id)]
        assert second.json()["next_cursor"] is None

    async def test_invalid_before_is_400(self, client, user_auth_mock):
        resp = await client.get(GALLERY, params={"before": "вчера"})

        assert resp.status_code == 400
        assert "before" in resp.json()["detail"]

    @pytest.mark.parametrize("limit", [0, 31, "много"])
    async def test_limit_is_bounded(self, client, user_auth_mock, limit):
        resp = await client.get(GALLERY, params={"limit": limit})

        assert resp.status_code == 422


class TestProfileStickers:
    async def test_unknown_login_is_404(self, client):
        resp = await client.get("/api/profile/nobody_here/ai-stickers")

        assert resp.status_code == 404

    async def test_stickers_hidden_by_owner_are_403(self, client, test_user, db_session):
        test_user.settings.ai_stickers_show_in_profile = False
        await db_session.commit()
        await _sticker(db_session, OWN_CHANNEL)

        resp = await client.get(PROFILE)

        assert resp.status_code == 403
        assert "items" not in resp.json()

    @pytest.mark.parametrize("mode", ["mine", "with_me", "from_me"])
    async def test_tabs_are_public(self, client, test_user, mode):
        """Профиль открыт анонимам: вкладки стикеров читаются без сессии."""
        resp = await client.get(PROFILE, params={"mode": mode})

        assert resp.status_code == 200
        assert resp.json() == {"items": [], "next_cursor": None}

    @pytest.mark.parametrize(
        ("mode", "expected_key"),
        [("mine", "own"), ("with_me", "mention"), ("from_me", "redeemed")],
    )
    async def test_tab_shows_only_its_own_stickers(self, client, test_user, db_session, mode, expected_key):
        await _streamer(db_session, "other_streamer", str(OTHER_CHANNEL))
        stickers = {
            "own": await _sticker(db_session, OWN_CHANNEL, by_chatter="someone"),
            "mention": await _sticker(db_session, OTHER_CHANNEL, prompt="обнимаем @Test_User"),
            "redeemed": await _sticker(db_session, OTHER_CHANNEL, by_chatter="Test_User"),
        }
        await _sticker(db_session, OTHER_CHANNEL)  # чужой стикер без упоминания — не попадает ни в одну вкладку
        await _sticker(db_session, OWN_CHANNEL, age=STALE)  # старше срока хранения
        expected = stickers[expected_key]

        resp = await client.get(PROFILE, params={"mode": mode})

        assert resp.status_code == 200, mode
        body = resp.json()
        assert _ids(body) == [str(expected.file_id)], mode
        assert body["items"][0]["channel_login"] == ("test_user" if mode == "mine" else "other_streamer")
        assert body["next_cursor"] is None

    async def test_limit_and_cursor(self, client, test_user, db_session):
        newest = await _sticker(db_session, OWN_CHANNEL)
        older = await _sticker(db_session, OWN_CHANNEL, age=timedelta(hours=1))

        first = await client.get(PROFILE, params={"limit": 1})
        second = await client.get(PROFILE, params={"limit": 1, "before": first.json()["next_cursor"]})

        assert _ids(first.json()) == [str(newest.file_id)]
        assert first.json()["next_cursor"] == first.json()["items"][0]["created_at"]
        assert _ids(second.json()) == [str(older.file_id)]
        assert second.json()["next_cursor"] is None

    async def test_invalid_before_is_400(self, client, test_user):
        resp = await client.get(PROFILE, params={"before": "вчера"})

        assert resp.status_code == 400
        assert "before" in resp.json()["detail"]

    @pytest.mark.parametrize("params", [{"mode": "all"}, {"limit": 0}, {"limit": 31}])
    async def test_mode_and_limit_are_validated(self, client, test_user, params):
        resp = await client.get(PROFILE, params=params)

        assert resp.status_code == 422


async def test_sticker_ids_are_reported_as_strings(client, test_user, db_session):
    image = await _sticker(db_session, OWN_CHANNEL, file_id=UUID("11111111-2222-4333-8444-555555555555"))

    resp = await client.get(PROFILE)

    assert isinstance(image.file_id, UUID)
    assert _ids(resp.json()) == ["11111111-2222-4333-8444-555555555555"]
