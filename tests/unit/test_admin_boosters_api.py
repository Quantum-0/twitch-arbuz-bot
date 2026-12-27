# ruff: noqa: S101, ARG001, ARG002

"""Реестр бустеров Boosty (docs/boosty.md): /api/admin/boosters поверх настоящего BoostyService и БД —
доступ по HTTP Basic, CRUD, 404/409 при добавлении, независимость флагов, каскадное удаление
с пользователем; страница /admin/boosters — тот же тройной гейт, что у /admin;
пользователи без строки реестра (все, кто был до его появления) живут как раньше."""

from base64 import b64encode
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from config import settings
from database.models import BoostySupporter, User
from routers.api.admin_api import create_booster, delete_booster, list_boosters, update_booster
from routers.security_helpers import ADMIN_LOGIN
from services.boosty import BoosterAlreadyExistsError, BoostyService, SupporterFlags
from tests.unit.fixtures.fake_redis import session_factory
from tests.unit.test_pants_service import add_site_user
from tests.unit.test_user_api import provide_overrides

BOOSTERS = "/api/admin/boosters"
PAGE = "/admin/boosters"
OTHER_LOGIN = "other_streamer"
OLD = datetime(2020, 1, 1)


def _basic(login: str | None = None, password: str | None = None) -> dict[str, str]:
    login = settings.app.admin_api_login if login is None else login
    password = settings.app.admin_api_password.get_secret_value() if password is None else password
    return {"Authorization": "Basic " + b64encode(f"{login}:{password}".encode()).decode()}


@pytest.fixture(autouse=True)
def service(db_session, test_user) -> Generator[BoostyService, None, None]:
    """Настоящий BoostyService на тестовой базе, подключённый во все ручки реестра:
    запрос проходит весь путь до таблицы ``boosty_supporters``.

    Бустером становится пользователь сайта — фикстура ``test_user`` есть в каждом тесте.
    """
    real = BoostyService(db_session_factory=session_factory(db_session))
    with installed(real):
        yield real


@contextmanager
def installed(fake: object) -> Generator[None, None, None]:
    """Подменить Provide-зависимость ``boosty`` во всех четырёх ручках реестра."""
    with ExitStack() as stack:
        for route in (list_boosters, create_booster, update_booster, delete_booster):
            stack.enter_context(provide_overrides(route, {"boosty": fake}))
        yield


async def _other_user(db_session) -> int:
    """Второй пользователь сайта; возвращает его id."""
    await add_site_user(db_session, 777, OTHER_LOGIN)
    await db_session.commit()
    return (await db_session.execute(sa.select(User.id).where(User.login_name == OTHER_LOGIN))).scalar_one()


async def _seed_legacy_users(db_session, count: int) -> list[int]:
    """Пользователи «из прошлого» — сырым SQL, как строки, существовавшие до появления реестра."""
    await db_session.execute(
        sa.text(
            "INSERT INTO twitch_bot_users (twitch_id, login_name, profile_image_url) "
            "SELECT 'legacy_' || i, 'legacy_user_' || i, 'https://example.com/legacy.png' "
            "FROM generate_series(1, :count) AS i"
        ),
        {"count": count},
    )
    await db_session.commit()
    query = sa.select(User.id).where(User.login_name.like("legacy_user_%")).order_by(User.id)
    return list((await db_session.execute(query)).scalars())


async def _create(client, login: str = "test_user", **fields):
    return await client.post(BOOSTERS, json={"twitch_login": login, **fields}, headers=_basic())


async def _list(client) -> list[dict]:
    return (await client.get(BOOSTERS, headers=_basic())).json()


async def _booster_user_ids(db_session) -> list[int]:
    query = sa.select(BoostySupporter.user_id).order_by(BoostySupporter.user_id)
    return list((await db_session.execute(query)).scalars())


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# ── Доступ ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", BOOSTERS), ("POST", BOOSTERS), ("POST", f"{BOOSTERS}/1"), ("DELETE", f"{BOOSTERS}/1")],
)
async def test_basic_credentials_are_required(client, test_user, test_user_cookie, method, path):
    """Сессии сайта недостаточно: реестр — только по HTTP Basic, пароль проверяется строго."""
    assert (await client.request(method, path)).status_code == 401
    assert (await client.request(method, path, cookies=test_user_cookie)).status_code == 401
    wrong = await client.request(method, path, headers=_basic(password="wrong-password"))
    assert wrong.status_code == 403
    assert wrong.headers["www-authenticate"] == "Basic"


# ── Добавление ──────────────────────────────────────────────────────────────


class TestCreate:
    async def test_returns_the_row_with_site_user(self, client, db_session, service, test_user):
        resp = await _create(client, boosty_name="  BoostyNick  ", note="   ", is_subscribed=True)

        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "user_id": test_user.id,  # строка адресуется пользователем — он же первичный ключ
            "user": {"login": "test_user", "twitch_id": "123456", "avatar_url": "https://example.com/avatar.png"},
            "boosty_name": "BoostyNick",  # без краевых пробелов
            "is_subscribed": True,
            "water_bundle": False,  # не передан — выключен
            "note": None,  # пустой комментарий — как «не задано»
            "created_at": body["created_at"],
            "updated_at": body["created_at"],
        }
        # Обе отметки — naive-UTC («сейчас» БД)
        assert _now() - datetime.fromisoformat(body["created_at"]) < timedelta(minutes=1)
        assert await _booster_user_ids(db_session) == [test_user.id]
        assert await service.flags(test_user.id) == SupporterFlags(is_subscribed=True)

    async def test_unknown_login_is_404(self, client, db_session, service):
        resp = await _create(client, login="ghost")

        assert resp.status_code == 404
        assert resp.json()["detail"] == "Пользователь сайта с таким логином не найден"
        assert await _booster_user_ids(db_session) == []

    async def test_duplicate_is_409(self, client, db_session, service):
        """Логин ищется как в Twitch (регистр, «@», пробелы): тот же пользователь — та же строка реестра."""
        assert (await _create(client)).status_code == 200

        again = await _create(client, login=" @TEST_USER ")

        assert again.status_code == 409
        assert again.json()["detail"] == "Пользователь уже есть в реестре"
        assert len(await _booster_user_ids(db_session)) == 1

    async def test_login_keeps_twitch_spelling(self, client, service):
        resp = await _create(client, login="@Test_User")

        assert resp.status_code == 200
        assert resp.json()["user"]["login"] == "test_user"

    @pytest.mark.parametrize(
        "payload",
        [
            {"twitch_login": "   "},
            {"twitch_login": "@"},
            {"twitch_login": None},
            {"twitch_login": "test_user", "boosty_name": "x" * 65},
            {"twitch_login": "test_user", "note": "x" * 1001},
        ],
    )
    async def test_invalid_payload_is_422(self, client, db_session, service, payload):
        resp = await client.post(BOOSTERS, json=payload, headers=_basic())

        assert resp.status_code == 422
        assert await _booster_user_ids(db_session) == []


# ── Список ──────────────────────────────────────────────────────────────────


class TestList:
    async def test_fresh_changes_first(self, client, db_session, service, test_user):
        """Порядок — по ``updated_at`` (свежие сверху), при равенстве — по ``user_id``; правка поднимает строку."""
        other_id = await _other_user(db_session)
        first_id = (await _create(client)).json()["user_id"]
        second_id = (await _create(client, login=OTHER_LOGIN)).json()["user_id"]
        assert [first_id, second_id] == [test_user.id, other_id]
        # В одной транзакции теста now() не идёт — отметки задаём явно
        await db_session.execute(
            sa.update(BoostySupporter).where(BoostySupporter.user_id == first_id).values(created_at=OLD, updated_at=OLD)
        )
        await db_session.execute(
            sa.update(BoostySupporter)
            .where(BoostySupporter.user_id == second_id)
            .values(updated_at=OLD + timedelta(days=1))
        )
        await db_session.commit()
        assert [row["user_id"] for row in await _list(client)] == [second_id, first_id]

        # Равные отметки — старший user_id первым (второй пользователь создан позже — его id больше)
        await db_session.execute(sa.update(BoostySupporter).values(updated_at=OLD))
        await db_session.commit()
        assert [row["user_id"] for row in await _list(client)] == [second_id, first_id]

        touched = await client.post(f"{BOOSTERS}/{first_id}", json={"is_subscribed": True}, headers=_basic())
        assert touched.status_code == 200
        body = touched.json()
        assert body["created_at"] == OLD.isoformat()  # время создания не трогается
        assert _now() - datetime.fromisoformat(body["updated_at"]) < timedelta(minutes=1)
        assert [row["user_id"] for row in await _list(client)] == [first_id, second_id]

    async def test_update_bumps_updated_at_even_without_the_field_in_sql(self, db_session, service):
        """Страховка модели: любой UPDATE через SQLAlchemy обновляет отметку, даже без явного значения."""
        await service.create("test_user", boosty_name=None, is_subscribed=False, water_bundle=False, note=None)
        await db_session.execute(sa.update(BoostySupporter).values(updated_at=OLD))
        await db_session.commit()

        await db_session.execute(sa.update(BoostySupporter).values(note="вручную"))
        await db_session.commit()
        stored = (await db_session.execute(sa.select(BoostySupporter.updated_at))).scalar_one()

        assert _now() - stored.replace(tzinfo=None) < timedelta(minutes=1)


# ── Правка ──────────────────────────────────────────────────────────────────


class TestUpdate:
    async def test_only_passed_fields_change(self, client, db_session, service):
        created = (await _create(client, boosty_name="Nick", note="до января")).json()
        path = f"{BOOSTERS}/{created['user_id']}"

        resp = await client.post(path, json={"is_subscribed": True}, headers=_basic())

        assert resp.status_code == 200
        body = resp.json()
        assert (body["is_subscribed"], body["water_bundle"]) == (True, False)  # тумблер шлёт один флаг
        assert (body["boosty_name"], body["note"]) == ("Nick", "до января")

        cleared = await client.post(path, json={"note": None, "boosty_name": "NewNick"}, headers=_basic())
        assert cleared.status_code == 200
        body = cleared.json()
        assert (body["boosty_name"], body["note"]) == ("NewNick", None)  # null очищает поле
        assert body["is_subscribed"] is True  # не передано — не тронуто
        assert body["created_at"] == created["created_at"]

    async def test_flags_are_independent(self, client, service, test_user):
        created = (await _create(client)).json()
        path = f"{BOOSTERS}/{created['user_id']}"

        await client.post(path, json={"is_subscribed": True}, headers=_basic())
        assert await service.flags(test_user.id) == SupporterFlags(is_subscribed=True, water_bundle=False)

        await client.post(path, json={"water_bundle": True}, headers=_basic())
        assert await service.flags(test_user.id) == SupporterFlags(is_subscribed=True, water_bundle=True)

        await client.post(path, json={"is_subscribed": False}, headers=_basic())
        assert await service.flags(test_user.id) == SupporterFlags(is_subscribed=False, water_bundle=True)

    async def test_null_flag_is_422(self, client, service, test_user):
        """null у флага — не «выключить», а ошибка валидации: в NOT NULL-колонку пусто не пишем."""
        created = (await _create(client, water_bundle=True)).json()

        resp = await client.post(f"{BOOSTERS}/{created['user_id']}", json={"water_bundle": None}, headers=_basic())

        assert resp.status_code == 422
        assert await service.flags(test_user.id) == SupporterFlags(is_subscribed=False, water_bundle=True)

    async def test_missing_row_is_404(self, client, db_session, service):
        """Пользователь сайта есть, строки в реестре нет — править и удалять нечего."""
        other_id = await _other_user(db_session)

        assert (await client.post(f"{BOOSTERS}/{other_id}", json={"note": "x"}, headers=_basic())).status_code == 404
        assert (await client.delete(f"{BOOSTERS}/{other_id}", headers=_basic())).status_code == 404
        assert (await client.delete(f"{BOOSTERS}/999999", headers=_basic())).status_code == 404
        assert await service.update(other_id, {"note": "x"}) is None
        assert await service.delete(other_id) is False

    async def test_unknown_field_is_a_programming_error(self, service):
        """Сервис правит только поля реестра: чужой ключ — ошибка разработчика, а не запись в БД."""
        with pytest.raises(ValueError, match="not editable"):
            await service.update(1, {"user_id": 2})


# ── Удаление и жизненный цикл строки ────────────────────────────────────────


class TestDelete:
    async def test_row_is_gone_and_flags_reset(self, client, db_session, service, test_user):
        created = (await _create(client, is_subscribed=True, water_bundle=True)).json()

        resp = await client.delete(f"{BOOSTERS}/{created['user_id']}", headers=_basic())

        assert resp.status_code == 200
        assert resp.json() == {"result": True}
        assert await _booster_user_ids(db_session) == []
        assert await _list(client) == []
        assert await service.flags(test_user.id) == SupporterFlags()

    async def test_row_is_deleted_with_the_user(self, client, db_session, service):
        """ON DELETE CASCADE на уровне БД: пользователь сайта удалён — строки реестра нет."""
        await _other_user(db_session)
        await _create(client, login=OTHER_LOGIN)
        assert len(await _booster_user_ids(db_session)) == 1

        # Core-DELETE (не session.delete): ORM-каскад связей не участвует, работает внешний ключ
        await db_session.execute(sa.delete(User).where(User.login_name == OTHER_LOGIN))
        await db_session.commit()

        assert await _booster_user_ids(db_session) == []

    async def test_service_reports_duplicate_without_writing(self, db_session, service):
        await service.create("test_user", boosty_name=None, is_subscribed=False, water_bundle=False, note=None)

        with pytest.raises(BoosterAlreadyExistsError):
            await service.create("test_user", boosty_name="Again", is_subscribed=True, water_bundle=True, note=None)

        stored = (await db_session.execute(sa.select(BoostySupporter.boosty_name, BoostySupporter.is_subscribed))).one()
        assert stored == (None, False)


class TestRegistryLifecycle:
    async def test_new_user_gets_no_row(self, db_session, service, test_user):
        """Строка не создаётся сама — только вручную; у пользователя без строки оба флага выключены."""
        assert await _booster_user_ids(db_session) == []
        assert await service.flags(test_user.id) == SupporterFlags()

    async def test_user_boosty_relationship(self, client, db_session, test_user):
        await _create(client, water_bundle=True)

        await db_session.refresh(test_user, ["boosty"])

        assert test_user.boosty is not None
        assert test_user.boosty.water_bundle is True
        assert test_user.boosty.user is test_user


# ── Пользователи без строки реестра (все, кто был до его появления) ─────────


class TestUserWithoutRow:
    """На проде сотни пользователей появились раньше реестра: строки у них нет, и это норма."""

    async def test_legacy_users_stay_without_rows_and_flags(self, client, db_session, service):
        """Сырые строки пользователей «из прошлого» не получают ни строки, ни флагов; реестр пуст."""
        legacy = await _seed_legacy_users(db_session, count=25)

        assert len(legacy) == 25
        assert await _booster_user_ids(db_session) == []
        assert await _list(client) == []
        for user_id in legacy:
            assert await service.flags(user_id) == SupporterFlags()

    @pytest.mark.parametrize(("path", "status"), [("/", 307), ("/bans", 200), ("/balance-history", 200)])
    async def test_passes_real_auth_and_opens_pages(
        self, client, test_user_cookie, db_session, test_user, path, status
    ):
        """Пользователь без строки входит как раньше: настоящий user_auth (загрузка пользователя,
        бан-гейт) и рендер страниц с base.html не задевают реестр."""
        assert "boosty" in sa.inspect(test_user).unloaded  # связь не грузится сама

        resp = await client.get(path, cookies=test_user_cookie)

        assert resp.status_code == status, path
        assert await _booster_user_ids(db_session) == []

    async def test_relationship_is_none_without_row(self, db_session, test_user):
        await db_session.refresh(test_user, ["boosty"])

        assert test_user.boosty is None


# ── Страница /admin/boosters ────────────────────────────────────────────────


class TestPage:
    async def test_requires_session(self, client):
        resp = await client.get(PAGE)

        assert resp.status_code == 401

    async def test_session_without_basic_is_401(self, client, user_auth_mock):
        resp = await client.get(PAGE)

        assert resp.status_code == 401

    async def test_forbidden_for_non_owner(self, client, user_auth_mock):
        resp = await client.get(PAGE, headers=_basic())

        assert resp.status_code == 403

    async def test_opens_for_owner(self, client, user_auth_mock, test_user):
        test_user.login_name = ADMIN_LOGIN

        resp = await client.get(PAGE, headers=_basic())

        assert resp.status_code == 200
        assert 'id="boosterForm"' in resp.text
        assert 'href="/admin"' in resp.text
