# ruff: noqa: S101, ARG001, ARG002

"""Страницы модерации референсов, статистики и простые страницы (routers/web/pages.py), заглушка ``/banned``:
кому открыты, что показывают и куда уходят те, кому закрыто."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from database.models import BoostySupporter, CharacterInfo
from routers.web.pages import banned_page
from schemas.enums import BanFeature, BanScope
from services.bans import BanService
from tests.unit.fixtures.fake_redis import session_factory
from tests.unit.test_user_api import provide_overrides
from utils.reference_moderation import REFERENCE_MODERATOR_LOGINS

MODERATION = "/moderation/references"
STAFF_LOGIN = sorted(REFERENCE_MODERATOR_LOGINS - {"quantum075"})[0]


async def _reference(db_session, name: str, **fields) -> CharacterInfo:
    reference = CharacterInfo(name=name, description="котик", **fields)
    db_session.add(reference)
    await db_session.commit()
    return reference


class TestReferenceModerationPage:
    async def test_requires_session(self, client):
        resp = await client.get(MODERATION)

        assert resp.status_code == 401

    async def test_forbidden_for_regular_user(self, client, user_auth_mock, test_user):
        resp = await client.get(MODERATION)

        assert resp.status_code == 403

    async def test_staff_sees_every_reference_with_its_verdict(self, client, user_auth_mock, test_user, db_session):
        """В очередь модерации попадают и проверенные, и ещё не рассмотренные референсы."""
        test_user.login_name = STAFF_LOGIN
        await db_session.commit()
        # UPDATE строки пользователя экспайрит computed-баланс, а base.html читает его синхронно
        # (AGENTS.md, «Грабли ORM-фабрик в тестах») — прогреваем до рендера.
        await db_session.refresh(test_user, ["balance"])
        await _reference(db_session, "test_user", approved=True)
        await _reference(db_session, "streamer", approved=False)
        await _reference(db_session, "newcomer")

        resp = await client.get(MODERATION)

        assert resp.status_code == 200
        for marker in ("Одобрено", "Отклонено", "Ожидает", "newcomer", "streamer"):
            assert marker in resp.text


class TestStatsPage:
    async def test_anonymous_is_redirected_to_landing(self, client):
        resp = await client.get("/stats", follow_redirects=False)

        assert resp.status_code == 307
        assert resp.headers["location"] == "/"

    async def test_renders_for_authorized_user(self, client, user_auth_mock):
        resp = await client.get("/stats")

        assert resp.status_code == 200
        assert "Мониторинг сервиса" in resp.text


class TestBannedPage:
    """Страница без user_auth — иначе забаненного по сайту редиректило бы на неё же."""

    async def test_anonymous_goes_home(self, client):
        resp = await client.get("/banned", follow_redirects=False)

        assert resp.status_code == 303
        assert resp.headers["location"] == "/"

    async def test_user_without_site_ban_goes_to_panel(self, client, test_user_cookie, test_user, db_session):
        """Не забанен (или уже разбанен, но ссылка осталась) — обратно в панель, без страницы заглушки."""
        bans = BanService(db_session_factory=session_factory(db_session))

        with provide_overrides(banned_page, {"bans_service": bans}):
            resp = await client.get("/banned", cookies=test_user_cookie, follow_redirects=False)

        assert resp.status_code == 303
        assert resp.headers["location"] == "/panel"

    async def test_site_banned_user_sees_the_ban(self, client, test_user_cookie, test_user, db_session):
        bans = BanService(db_session_factory=session_factory(db_session))
        await bans.issue(
            target_twitch_id=test_user.twitch_id,
            target_login=test_user.login_name,
            target_name="Test",
            features=[BanFeature.SITE, BanFeature.CHAT_BOT],
            scope=BanScope.GLOBAL,
            created_by_twitch_id="1",
            created_by_login="mod",
            created_by_role="moderator",
            reason="спам в командах",
        )

        with provide_overrides(banned_page, {"bans_service": bans}):
            resp = await client.get("/banned", cookies=test_user_cookie, follow_redirects=False)

        assert resp.status_code == 200
        for marker in ("спам в командах", "Test (test_user)", "mod", "chat_bot"):
            assert marker in resp.text

    async def _banned_eligible_user_sees_offer(self, client, test_user_cookie, test_user, db_session, *, boosty_flags):
        """Забаненный «в теме» (аккаунт старше 3 часов, пользовался оверлеями) открывает /banned:
        показано ли ему Boosty-предложение (``id="boostyModal"`` в разметке)."""
        test_user.created_at = datetime.now() - timedelta(hours=4)
        test_user.overlays_last_usage = datetime.now() - timedelta(minutes=5)
        db_session.add(BoostySupporter(user_id=test_user.id, **boosty_flags))
        await db_session.flush()
        bans = BanService(db_session_factory=session_factory(db_session))
        await bans.issue(
            target_twitch_id=test_user.twitch_id,
            target_login=test_user.login_name,
            target_name="Test",
            features=[BanFeature.SITE],
            scope=BanScope.GLOBAL,
            created_by_twitch_id="1",
            created_by_login="mod",
            created_by_role="moderator",
            reason="спам в командах",
        )

        with provide_overrides(banned_page, {"bans_service": bans}):
            resp = await client.get("/banned", cookies=test_user_cookie, follow_redirects=False)

        assert resp.status_code == 200
        return resp

    async def test_site_banned_subscriber_is_not_offered_boosty(self, client, test_user_cookie, test_user, db_session):
        """Страница грузит пользователя через load_user (строка реестра приходит eager) —
        подписчику Boosty предложение не показываем (docs/consent.md)."""
        resp = await self._banned_eligible_user_sees_offer(
            client, test_user_cookie, test_user, db_session, boosty_flags={"is_subscribed": True}
        )

        assert 'id="boostyModal"' not in resp.text

    async def test_site_banned_non_subscriber_is_offered_boosty(self, client, test_user_cookie, test_user, db_session):
        """Контрольная: тот же пользователь без «Подписан» предложение видит — значит,
        предыдущий тест прячет модал именно из-за флага."""
        resp = await self._banned_eligible_user_sees_offer(
            client, test_user_cookie, test_user, db_session, boosty_flags={"water_bundle": True}
        )

        assert 'id="boostyModal"' in resp.text

    async def test_ban_lookup_failure_redirects_to_panel(self, client, test_user_cookie, test_user):
        broken = SimpleNamespace(get_site_ban=AsyncMock(side_effect=RuntimeError("db down")))

        with provide_overrides(banned_page, {"bans_service": broken}):
            resp = await client.get("/banned", cookies=test_user_cookie, follow_redirects=False)

        assert resp.status_code == 303
        assert resp.headers["location"] == "/panel"

    async def test_unknown_session_user_goes_home(self, client, db_session):
        bans = BanService(db_session_factory=session_factory(db_session))

        with provide_overrides(banned_page, {"bans_service": bans}):
            resp = await client.get("/banned", cookies={"session": "not-a-signed-session"}, follow_redirects=False)

        assert resp.status_code == 303
        assert resp.headers["location"] == "/"


class TestSimplePages:
    """Страницы без сервисных зависимостей: что отдаётся и кому."""

    @pytest.mark.parametrize(
        ("path", "marker"),
        [
            ("/ui-demo", "q0ui"),
            ("/agreement", "Пользовательское соглашение"),
            ("/privacy", "Политика обработки персональных данных"),
            ("/pants", "Рейтинг трусов"),
        ],
    )
    async def test_public_page_is_served_without_session(self, client, path, marker):
        resp = await client.get(path)

        assert resp.status_code == 200
        assert marker in resp.text

    @pytest.mark.parametrize("path", ["/panel/ai-stickers", "/panel/tts"])
    async def test_panel_section_without_session_goes_home(self, client, path):
        resp = await client.get(path, follow_redirects=False)

        assert resp.status_code == 307
        assert resp.headers["location"] == "/"

    async def test_unknown_channel_page_is_404(self, client):
        resp = await client.get("/pants/nobody_here")

        assert resp.status_code == 404

    async def test_bans_page_needs_a_session(self, client):
        resp = await client.get("/bans", follow_redirects=False)

        assert resp.status_code == 401

    async def test_bans_page_is_served_to_authorized_user(self, client, user_auth_mock):
        resp = await client.get("/bans")

        assert resp.status_code == 200
        assert "Баны" in resp.text

    async def test_flowviz_page_is_staff_only(self, client, user_auth_mock, test_user, db_session):
        resp = await client.get("/flowviz")
        assert resp.status_code == 403

        test_user.login_name = STAFF_LOGIN
        await db_session.commit()
        # base.html читает computed-баланс пользователя синхронно — прогреваем после UPDATE
        await db_session.refresh(test_user, ["balance"])
        resp = await client.get("/flowviz")

        assert resp.status_code == 200
        assert "/static/js/flowviz.js" in resp.text
