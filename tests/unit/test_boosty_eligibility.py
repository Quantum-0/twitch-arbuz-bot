# ruff: noqa: ARG001
# user_auth_mock в страничных тестах — фиксстура-подмена авторизации, явно не используется.

from datetime import datetime, timedelta

from sqlalchemy import inspect as sa_inspect

from database.models import BoostySupporter, MemealertsSettings, TwitchUserSettings, User
from services.users import USER_RELATIONS, load_user
from tests.unit.test_star_images_panel import panel_deps


def build_user(*, age: timedelta, chat_enabled: bool = False, boosty: BoostySupporter | None = None) -> User:
    return User(
        created_at=datetime.now() - age,
        overlays_last_usage=None,
        settings=TwitchUserSettings(enable_chat_bot=chat_enabled),
        memealerts=MemealertsSettings(access_token=None),
        tts=None,
        boosty=boosty,
    )


def test_new_user_does_not_see_boosty_offer_even_with_enabled_feature() -> None:
    user = build_user(age=timedelta(hours=2), chat_enabled=True)

    assert user.boosty_offer_eligible is False


def test_inactive_existing_user_does_not_see_boosty_offer() -> None:
    user = build_user(age=timedelta(hours=4))

    assert user.boosty_offer_eligible is False


def test_existing_user_with_enabled_feature_sees_boosty_offer() -> None:
    user = build_user(age=timedelta(hours=4), chat_enabled=True)

    assert user.boosty_offer_eligible is True


def test_subscriber_does_not_see_boosty_offer() -> None:
    """Подписчикам Boosty (флаг «Подписан» реестра, docs/boosty.md) предложение не нужно."""
    user = build_user(age=timedelta(hours=4), chat_enabled=True, boosty=BoostySupporter(is_subscribed=True))

    assert user.boosty_offer_eligible is False


def test_registry_row_without_subscription_still_sees_offer() -> None:
    """«Бандл „Вода“» без «Подписан» — не подписчик: предложение остаётся."""
    user = build_user(age=timedelta(hours=4), chat_enabled=True, boosty=BoostySupporter(water_bundle=True))

    assert user.boosty_offer_eligible is True


# ── Страница: модал не рендерится подписчику ────────────────────────────────


async def make_eligible(db_session, test_user) -> None:
    """Пользователь «в теме»: аккаунт старше 3 часов и пользовался оверлеями."""
    test_user.created_at = datetime.now() - timedelta(hours=4)
    test_user.overlays_last_usage = datetime.now() - timedelta(minutes=5)
    await db_session.flush()


async def add_registry_row(db_session, test_user, **flags) -> None:
    db_session.add(BoostySupporter(user_id=test_user.id, **flags))
    await db_session.flush()
    # Строку вставили вручную — объект её не увидит, пока связь не перечитать.
    await db_session.refresh(test_user, attribute_names=["boosty"])


async def test_page_offers_boosty_to_eligible_user(client, user_auth_mock, db_session, test_user) -> None:
    await make_eligible(db_session, test_user)

    with panel_deps():
        resp = await client.get("/panel/other")

    assert resp.status_code == 200
    assert 'id="boostyModal"' in resp.text
    assert 'id="followAdminModal"' in resp.text


async def test_page_hides_boosty_offer_from_subscriber(client, user_auth_mock, db_session, test_user) -> None:
    await make_eligible(db_session, test_user)
    await add_registry_row(db_session, test_user, is_subscribed=True)

    with panel_deps():
        resp = await client.get("/panel/other")

    assert resp.status_code == 200
    assert 'id="boostyModal"' not in resp.text  # JS в base.html ссылается на id и без разметки
    assert 'id="followAdminModal"' not in resp.text  # попап «зафолловиться» — продолжение предложения


async def test_page_keeps_boosty_offer_for_water_bundle_only(client, user_auth_mock, db_session, test_user) -> None:
    await make_eligible(db_session, test_user)
    await add_registry_row(db_session, test_user, water_bundle=True)

    with panel_deps():
        resp = await client.get("/panel/other")

    assert 'id="boostyModal"' in resp.text


# ── Загрузчик пользователя ──────────────────────────────────────────────────


async def test_load_user_brings_registry_row(db_session, test_user) -> None:
    """Страницы получают пользователя через ``load_user``: без eager-загрузки строки реестра
    ``boosty_offer_eligible`` не увидит флаг «Подписан» (lazy-load в async недоступен) — и подписчику
    снова покажут предложение. Страница ``/banned`` — в test_pages_staff_and_banned.py."""
    await add_registry_row(db_session, test_user, is_subscribed=True)
    # Хелпер прогрел связь на объекте этой сессии (identity map вернул бы её и без JOIN) —
    # сбрасываем: проверяем именно eager-загрузку загрузчика.
    db_session.expire(test_user, ["boosty"])

    user = await load_user(db_session, test_user.twitch_id)
    assert user is not None

    # `User.boosty in USER_RELATIONS` нельзя: == у InstrumentedAttribute строит SQL-выражение.
    assert "boosty" in {relation.key for relation in USER_RELATIONS}
    assert "boosty" not in sa_inspect(user).unloaded
    assert user.boosty is not None
    assert user.boosty.is_subscribed is True
