# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Роут-тесты /api/user/telegram/*: настройки, connect-deep-link, unlink, disconnect."""

import inspect
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from redis.exceptions import RedisError
from sqlalchemy import select

import routers.api.user.telegram as tg_routes
from config import settings
from database.models import BoostySupporter, TelegramSettings
from main import app
from services.cache import Cache
from services.telegram_test_events import (
    STATUS_FAILED,
    STATUS_SENT,
    STATUS_SUCCESS,
    TEST_RATE_LIMIT,
    TEST_UNAVAILABLE_MESSAGE,
    TestEventError,
    TestEventKind,
    read_state,
    write_state,
)
from tests.unit.fixtures.client_fixtures import become_subscriber, boosty_over_test_db
from tests.unit.fixtures.fake_redis import FakeRedis
from tests.unit.test_star_images_panel import panel_deps

CLIPS_SUBSCRIPTION_MESSAGE = "Автозагрузка клипов доступна по подписке на Boosty"


def _make_override(fake):
    def override():
        return fake

    return override


@contextmanager
def provide_overrides(route, fakes: dict):
    keys = []
    for name, fake in fakes.items():
        dep = inspect.signature(route).parameters[name].annotation.__metadata__[0].dependency
        app.dependency_overrides[dep] = _make_override(fake)
        keys.append(dep)
    try:
        yield
    finally:
        for dep in keys:
            app.dependency_overrides.pop(dep, None)


class FakeHttpResponse:
    def __init__(self, status_code: int = 200, body: dict[str, Any] | None = None):
        self.status_code = status_code
        self._body = body or {}

    @property
    def is_success(self) -> bool:
        return self.status_code < 400

    @property
    def text(self) -> str:
        return str(self._body)

    def json(self) -> dict[str, Any]:
        return self._body


class FakeTgHttpClient:
    def __init__(self) -> None:
        self.response: Any = FakeHttpResponse(body={"short_id": "abcd1234"})
        self.posts: list[dict[str, Any]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def post(self, url: str, **kwargs: Any) -> Any:
        self.posts.append({"url": url, **kwargs})
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.fixture
def tg_http(monkeypatch) -> FakeTgHttpClient:
    fake = FakeTgHttpClient()
    monkeypatch.setattr(tg_routes.httpx, "AsyncClient", lambda *a, **kw: fake)  # noqa: ARG005
    return fake


@pytest.fixture
async def client(session_override):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.fixture
def twitch_fake():
    return SimpleNamespace(
        subscribe_stream_online=AsyncMock(),
        subscribe_stream_offline=AsyncMock(),
        unsubscribe_stream_online=AsyncMock(),
        unsubscribe_stream_offline=AsyncMock(),
    )


@pytest.fixture
def mqtt_fake():
    return SimpleNamespace(publish=AsyncMock())


@pytest.fixture(autouse=True)
def boosty(db_session):
    """Автозагрузка клипов — платная функция: четыре ручки модуля читают флаг «Подписан» через
    ``BoostyService``. Здесь он настоящий, поверх тестовой базы (без подмены — реальный контейнер)."""
    with boosty_over_test_db(
        db_session,
        tg_routes.update_telegram_settings,
        tg_routes.generate_connect_link,
        tg_routes.get_test_event_states,
        tg_routes.send_test_event,
    ) as service:
        yield service


async def make_tg_settings(db_session, test_user, **kwargs) -> TelegramSettings:
    tg = TelegramSettings(user_id=test_user.id, **kwargs)
    db_session.add(tg)
    await db_session.commit()
    await db_session.refresh(test_user, attribute_names=["telegram"])
    return tg


async def get_tg(db_session, test_user) -> TelegramSettings | None:
    return (
        await db_session.execute(select(TelegramSettings).where(TelegramSettings.user_id == test_user.id))
    ).scalar_one_or_none()


def sent_scope(tg_http: FakeTgHttpClient, index: int = 0) -> str:
    """Scope, с которым ручка обратилась к TG-сервису (по порядку запросов)."""
    return tg_http.posts[index]["json"]["scope"]


class TestGetSettings:
    async def test_no_row_returns_defaults(self, client, user_auth_mock):
        resp = await client.get("/api/user/telegram/settings")
        assert resp.status_code == 200
        body = resp.json()
        assert body["is_connected"] is False
        assert body["stream_notification_enabled"] is False
        assert body["stream_offline_behavior"] == "keep"
        assert body["stream_restart_behavior"] == "silent"
        assert body["clips_mode"] == "all"
        assert body["clips_delivery"] == "link"
        assert body["clips_orientation"] == "landscape"
        assert body["stickers_mode"] == "photo"
        assert body["clips_enabled"] is False
        assert body["stickers_enabled"] is False
        assert body["stream_buttons"] is None  # строки настроек нет — кнопки по умолчанию
        assert body["stream_offline_buttons"] is None

    async def test_with_row_real_values(self, client, user_auth_mock, db_session, test_user):
        await make_tg_settings(
            db_session,
            test_user,
            stream_chat_id="-100123",
            stream_chat_title="Stream Chat",
            stream_notification_enabled=True,
            stickers_mode="document",
            stream_buttons="Смотреть | {link}\nПоддержать | https://boosty.to/q",
            stream_offline_behavior="edit",
            stream_offline_buttons="Клипы | {link}",
        )
        resp = await client.get("/api/user/telegram/settings")
        body = resp.json()
        assert body["is_connected"] is True
        assert body["stream_chat_id"] == "-100123"
        assert body["stream_chat_title"] == "Stream Chat"
        assert body["stream_notification_enabled"] is True
        assert body["stickers_mode"] == "document"
        assert body["stream_buttons"] == "Смотреть | {link}\nПоддержать | https://boosty.to/q"
        assert body["stream_offline_behavior"] == "edit"
        assert body["stream_offline_buttons"] == "Клипы | {link}"


class TestUpdateSettings:
    """Автозагрузка клипов (docs/clips.md): включение — только с флагом «Подписан» реестра бустеров."""

    async def test_clips_enable_without_subscription_403(self, client, user_auth_mock, db_session, test_user):
        resp = await client.post("/api/user/telegram/settings", json={"clips_enabled": True})
        assert resp.status_code == 403
        assert resp.json() == {"title": "Недоступно", "message": CLIPS_SUBSCRIPTION_MESSAGE}
        # Отказ до любых записей: строки настроек не появилось.
        assert await get_tg(db_session, test_user) is None

    async def test_clips_enable_403_saves_nothing_else(self, client, user_auth_mock, db_session, test_user):
        """В одном запросе с включением клипов пришло другое поле — не сохраняется ничего."""
        resp = await client.post(
            "/api/user/telegram/settings", json={"clips_enabled": True, "stickers_mode": "document"}
        )
        assert resp.status_code == 403
        assert await get_tg(db_session, test_user) is None

    async def test_clips_enable_403_for_lapsed_subscriber(self, client, user_auth_mock, db_session, test_user):
        """Строка реестра есть, но «Подписан» снят — как у закончившего подписываться."""
        db_session.add(BoostySupporter(user_id=test_user.id, is_subscribed=False))
        await db_session.commit()
        resp = await client.post("/api/user/telegram/settings", json={"clips_enabled": True})
        assert resp.status_code == 403
        assert await get_tg(db_session, test_user) is None

    async def test_clips_enable_for_subscriber(self, client, user_auth_mock, db_session, test_user):
        await become_subscriber(db_session, test_user)
        resp = await client.post("/api/user/telegram/settings", json={"clips_enabled": True})
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg is not None
        assert tg.clips_enabled is True

    async def test_clips_disable_and_options_stay_open_without_subscription(
        self, client, user_auth_mock, db_session, test_user
    ):
        """Настройки клипов, кроме включения, не платные: выключить и поменять формат можно и без подписки."""
        await make_tg_settings(db_session, test_user, clips_enabled=True)
        resp = await client.post(
            "/api/user/telegram/settings", json={"clips_enabled": False, "clips_orientation": "portrait"}
        )
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.clips_enabled is False
        assert tg.clips_orientation == "portrait"

    async def test_other_settings_save_with_clips_stored_enabled(self, client, user_auth_mock, db_session, test_user):
        """Бывший тестировщик с сохранённым clips_enabled=True меняет прочие настройки: в запросе
        нет поля клипов (панель закрытого раздела его не шлёт) — сохраняется, без 403."""
        await make_tg_settings(db_session, test_user, clips_enabled=True)
        resp = await client.post("/api/user/telegram/settings", json={"stream_link_preview_enabled": False})
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.clips_enabled is True  # настройка не тронута
        assert tg.stream_link_preview_enabled is False

    async def test_clips_orientation_saved(self, client, user_auth_mock, db_session, test_user, twitch_fake):
        """Дефолт — альбомный формат; портретный сохраняется отдельной настройкой."""
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"clips_orientation": "portrait"})
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.clips_orientation == "portrait"
        assert tg.clips_delivery == "link"  # способ отправки не меняется

        body = (await client.get("/api/user/telegram/settings")).json()
        assert body["clips_orientation"] == "portrait"

    async def test_clips_orientation_invalid_422(self, client, user_auth_mock, db_session, test_user, twitch_fake):
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"clips_orientation": "square"})
        assert resp.status_code == 422

    async def test_stream_buttons_saved_verbatim(self, client, user_auth_mock, db_session, test_user, twitch_fake):
        """Список кнопок хранится как ввёл стример и в том же виде возвращается в панель."""
        route = tg_routes.update_telegram_settings
        raw = "Смотреть | {link}\n\nПоддержать | https://boosty.to/q"
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_buttons": raw})
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.stream_buttons == raw
        body = (await client.get("/api/user/telegram/settings")).json()
        assert body["stream_buttons"] == raw

    async def test_stream_buttons_blank_saved_as_empty(
        self, client, user_auth_mock, db_session, test_user, twitch_fake
    ):
        """Пустое поле (и одни пробелы тоже) — пост без кнопок, а не список по умолчанию."""
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_buttons": "  \n\t "})
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.stream_buttons == ""
        body = (await client.get("/api/user/telegram/settings")).json()
        assert body["stream_buttons"] == ""

    @pytest.mark.parametrize(
        "raw",
        [
            "Смотреть",
            "Текст | ftp://a.b",
            "Чат | {nope}",
            "\nСмотреть",
            "Сайт | https://",  # без хоста: Telegram не принял бы кнопку
            "Кнопка | https://a.b/\x00",  # NUL не хранит PostgreSQL — раньше было 500
        ],
    )
    async def test_stream_buttons_invalid_400_saves_nothing(
        self, client, user_auth_mock, db_session, test_user, twitch_fake, raw
    ):
        """Неверная строка — 400 с номером строки, и ничего из запроса не сохраняется."""
        await make_tg_settings(db_session, test_user, stream_message_template="Старый шаблон")
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post(
                "/api/user/telegram/settings",
                json={"stream_buttons": raw, "stream_message_template": "Новый шаблон"},
            )
        assert resp.status_code == 400
        assert resp.json()["title"] == "Ошибка"
        # Шаблоны приходят в том же запросе — в тексте сказано, что не сохранилось ничего.
        assert resp.json()["message"].startswith("Ничего не сохранено. Ошибка в списке кнопок: Строка")
        tg = await get_tg(db_session, test_user)
        assert tg.stream_buttons is None
        assert tg.stream_message_template == "Старый шаблон"

    async def test_stream_buttons_lone_surrogate_is_400(
        self, client, user_auth_mock, db_session, test_user, twitch_fake
    ):
        """JSON-escape «\\ud800» приходит одиноким суррогатом: он не кодируется в UTF-16 и не хранится
        в PostgreSQL — раньше здесь было 500, теперь та же понятная ошибка 400."""
        await make_tg_settings(db_session, test_user, stream_message_template="Старый шаблон")
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post(
                "/api/user/telegram/settings",
                content='{"stream_buttons": "Кнопка | https://a.b/\\ud800", "stream_message_template": "Новый шаблон"}',
                headers={"Content-Type": "application/json"},
            )
        assert resp.status_code == 400
        assert resp.json()["message"].startswith("Ничего не сохранено. Ошибка в списке кнопок: Строка 1:")
        tg = await get_tg(db_session, test_user)
        assert tg is not None
        assert tg.stream_buttons is None
        assert tg.stream_message_template == "Старый шаблон"

    async def test_offline_behavior_edit_is_saved(self, client, user_auth_mock, db_session, test_user, twitch_fake):
        """Четвёртое поведение окончания — «отредактировать пост о начале»."""
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_offline_behavior": "edit"})
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg is not None
        assert tg.stream_offline_behavior == "edit"
        body = (await client.get("/api/user/telegram/settings")).json()
        assert body["stream_offline_behavior"] == "edit"

    async def test_offline_behavior_unknown_is_422(self, client, user_auth_mock, db_session, test_user, twitch_fake):
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_offline_behavior": "explode"})
        assert resp.status_code == 422
        assert await get_tg(db_session, test_user) is None

    async def test_stream_offline_buttons_saved_and_returned(
        self, client, user_auth_mock, db_session, test_user, twitch_fake
    ):
        """Список кнопок об окончании — отдельная настройка: кнопки поста о начале не трогает."""
        raw = "Клипы | {link}\n\nПоддержать | https://boosty.to/q"
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_offline_buttons": raw})
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg is not None
        assert tg.stream_offline_buttons == raw
        assert tg.stream_buttons is None
        body = (await client.get("/api/user/telegram/settings")).json()
        assert body["stream_offline_buttons"] == raw

    async def test_stream_offline_buttons_invalid_400_names_the_list(
        self, client, user_auth_mock, db_session, test_user, twitch_fake
    ):
        await make_tg_settings(db_session, test_user, stream_message_template="Старый шаблон")
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post(
                "/api/user/telegram/settings",
                json={"stream_offline_buttons": "Канал", "stream_message_template": "Новый шаблон"},
            )
        assert resp.status_code == 400
        assert resp.json()["message"] == (
            "Ничего не сохранено. Ошибка в списке кнопок об окончании: Строка 1: ожидается «Текст | ссылка»."
        )
        tg = await get_tg(db_session, test_user)
        assert tg is not None
        assert tg.stream_offline_buttons is None
        assert tg.stream_message_template == "Старый шаблон"

    async def test_both_button_lists_are_checked_before_any_write(
        self, client, user_auth_mock, db_session, test_user, twitch_fake
    ):
        """Ошибка во втором списке не даёт сохранить первый — и наоборот."""
        route = tg_routes.update_telegram_settings
        for payload in (
            {"stream_buttons": "Смотреть | {link}", "stream_offline_buttons": "Смотреть"},
            {"stream_buttons": "Смотреть", "stream_offline_buttons": "Канал | {link}"},
        ):
            with provide_overrides(route, {"twitch": twitch_fake}):
                resp = await client.post("/api/user/telegram/settings", json=payload)
            assert resp.status_code == 400
            assert await get_tg(db_session, test_user) is None

    async def test_update_without_toggle_change_skips_subscriptions(
        self, client, user_auth_mock, db_session, test_user, twitch_fake
    ):
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_message_template": "Стрим!"})
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.stream_message_template == "Стрим!"
        twitch_fake.subscribe_stream_online.assert_not_awaited()
        twitch_fake.unsubscribe_stream_online.assert_not_awaited()

    async def test_enable_without_chat_defers_subscription(
        self, client, user_auth_mock, db_session, test_user, twitch_fake
    ):
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_notification_enabled": True})
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.stream_notification_enabled is True  # тогл сохранён
        twitch_fake.subscribe_stream_online.assert_not_awaited()

    async def test_enable_with_chat_subscribes(self, client, user_auth_mock, db_session, test_user, twitch_fake):
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123")
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_notification_enabled": True})
        assert resp.status_code == 200
        twitch_fake.subscribe_stream_online.assert_awaited_once()
        twitch_fake.subscribe_stream_offline.assert_awaited_once()
        tg = await get_tg(db_session, test_user)
        assert tg.stream_notification_enabled is True

    async def test_enable_subscription_failure_rolls_back(
        self, client, user_auth_mock, db_session, test_user, twitch_fake
    ):
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123")
        twitch_fake.subscribe_stream_online.side_effect = RuntimeError("eventsub down")
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_notification_enabled": True})
        assert resp.status_code == 502
        tg = await get_tg(db_session, test_user)
        assert tg.stream_notification_enabled is False  # откат тогла

    async def test_disable_unsubscribes(self, client, user_auth_mock, db_session, test_user, twitch_fake):
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123", stream_notification_enabled=True)
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_notification_enabled": False})
        assert resp.status_code == 200
        twitch_fake.unsubscribe_stream_online.assert_awaited_once()
        twitch_fake.unsubscribe_stream_offline.assert_awaited_once()
        tg = await get_tg(db_session, test_user)
        assert tg.stream_notification_enabled is False

    async def test_disable_unsubscribe_failure_still_200(
        self, client, user_auth_mock, db_session, test_user, twitch_fake
    ):
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123", stream_notification_enabled=True)
        twitch_fake.unsubscribe_stream_online.side_effect = RuntimeError("boom")
        route = tg_routes.update_telegram_settings
        with provide_overrides(route, {"twitch": twitch_fake}):
            resp = await client.post("/api/user/telegram/settings", json={"stream_notification_enabled": False})
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.stream_notification_enabled is False


class TestConnectLink:
    """Подключение clips-чата — платная функция; остальные scope и отключение чата — всем."""

    async def test_clips_scope_without_subscription_403(self, client, user_auth_mock, tg_http):
        resp = await client.post("/api/user/telegram/connect", json={"scope": "clips", "chat_type": "channel"})
        assert resp.status_code == 403
        assert resp.json() == {"title": "Недоступно", "message": CLIPS_SUBSCRIPTION_MESSAGE}
        assert tg_http.posts == []  # до TG-сервиса дело не дошло

    async def test_clips_scope_for_subscriber(self, client, user_auth_mock, db_session, test_user, tg_http):
        await become_subscriber(db_session, test_user)
        tg_http.response = FakeHttpResponse(body={"short_id": "abcd1234"})
        resp = await client.post("/api/user/telegram/connect", json={"scope": "clips", "chat_type": "channel"})
        assert resp.status_code == 200
        assert sent_scope(tg_http) == "clips"

    async def test_other_scopes_open_without_subscription(self, client, user_auth_mock, tg_http):
        """Уведомления о стриме и стикеры — не платные: логин без флага «Подписан» подключает их чаты."""
        for scope in ("stream", "stickers"):
            resp = await client.post("/api/user/telegram/connect", json={"scope": scope, "chat_type": "private"})
            assert resp.status_code == 200, scope
        assert [sent_scope(tg_http, index) for index in range(2)] == ["stream", "stickers"]

    async def test_service_unreachable_503(self, client, user_auth_mock, tg_http):
        tg_http.response = httpx.ConnectError("refused")
        resp = await client.post("/api/user/telegram/connect", json={"scope": "stream", "chat_type": "channel"})
        assert resp.status_code == 503

    async def test_service_error_502(self, client, user_auth_mock, tg_http):
        tg_http.response = FakeHttpResponse(status_code=500)
        resp = await client.post("/api/user/telegram/connect", json={"scope": "stream", "chat_type": "channel"})
        assert resp.status_code == 502

    async def test_no_short_id_502(self, client, user_auth_mock, tg_http):
        tg_http.response = FakeHttpResponse(body={})
        resp = await client.post("/api/user/telegram/connect", json={"scope": "stream", "chat_type": "group"})
        assert resp.status_code == 502

    async def test_success_returns_url(self, client, user_auth_mock, tg_http, test_user):
        tg_http.response = FakeHttpResponse(body={"short_id": "deadbeef"})
        resp = await client.post("/api/user/telegram/connect", json={"scope": "stickers", "chat_type": "private"})
        assert resp.status_code == 200
        assert resp.json()["url"] == "https://t.me/quantum0s_twitch_bot?start=deadbeef"
        sent = tg_http.posts[0]
        assert sent["url"].endswith("/api/connect")
        assert sent["json"] == {"user_id": test_user.id, "scope": "stickers", "chat_type": "private"}
        assert "X-Api-Key" in sent["headers"]


class TestUnlinkAccount:
    async def test_no_settings_row_208(self, client, user_auth_mock):
        resp = await client.post("/api/user/telegram/unlink-account")
        assert resp.status_code == 208

    async def test_no_bound_account_208(self, client, user_auth_mock, db_session, test_user):
        await make_tg_settings(db_session, test_user)
        resp = await client.post("/api/user/telegram/unlink-account")
        assert resp.status_code == 208

    async def test_unlink_clears_fields(self, client, user_auth_mock, db_session, test_user):
        await make_tg_settings(db_session, test_user, telegram_user_id="4242", telegram_username="tg_user")
        resp = await client.post("/api/user/telegram/unlink-account")
        assert resp.status_code == 200
        await db_session.refresh(test_user, attribute_names=["telegram"])
        assert test_user.telegram.telegram_user_id is None
        assert test_user.telegram.telegram_username is None
        # Привязки чатов не трогаются
        assert test_user.telegram.stream_chat_id is None


class TestDisconnectScope:
    async def test_invalid_scope_400(self, client, user_auth_mock, twitch_fake, mqtt_fake):
        route = tg_routes.disconnect_telegram_scope
        with provide_overrides(route, {"twitch": twitch_fake, "mqtt": mqtt_fake}):
            resp = await client.post("/api/user/telegram/disconnect/bogus")
        assert resp.status_code == 400

    async def test_no_settings_row_returns_success(self, client, user_auth_mock, twitch_fake, mqtt_fake):
        route = tg_routes.disconnect_telegram_scope
        with provide_overrides(route, {"twitch": twitch_fake, "mqtt": mqtt_fake}):
            resp = await client.post("/api/user/telegram/disconnect/stream")
        assert resp.status_code == 200
        mqtt_fake.publish.assert_not_awaited()

    async def test_chat_not_connected_noop(self, client, user_auth_mock, db_session, test_user, twitch_fake, mqtt_fake):
        await make_tg_settings(db_session, test_user, stream_chat_id=None)
        route = tg_routes.disconnect_telegram_scope
        with provide_overrides(route, {"twitch": twitch_fake, "mqtt": mqtt_fake}):
            resp = await client.post("/api/user/telegram/disconnect/stream")
        assert resp.status_code == 200
        assert resp.json()["title"] == "Нечего отключать"
        mqtt_fake.publish.assert_not_awaited()

    async def test_disconnect_stream_full_cleanup(
        self, client, user_auth_mock, db_session, test_user, twitch_fake, mqtt_fake
    ):
        await make_tg_settings(
            db_session,
            test_user,
            stream_chat_id="-100123",
            stream_chat_type="channel",
            stream_chat_title="Stream Chat",
            stream_connected_at=datetime(2026, 1, 1),
            stream_notification_enabled=True,
            last_stream_message_id="55",
            twitch_to_tg_enabled=True,
            tg_to_twitch_enabled=True,
        )
        route = tg_routes.disconnect_telegram_scope
        with provide_overrides(route, {"twitch": twitch_fake, "mqtt": mqtt_fake}):
            resp = await client.post("/api/user/telegram/disconnect/stream")
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.stream_chat_id is None
        assert tg.stream_chat_type is None
        assert tg.stream_chat_title is None
        assert tg.stream_connected_at is None
        assert tg.stream_notification_enabled is False
        assert tg.last_stream_message_id is None
        assert tg.twitch_to_tg_enabled is False
        assert tg.tg_to_twitch_enabled is False
        mqtt_fake.publish.assert_awaited_once_with("telegram/leave_chat", {"chat_id": "-100123"})
        twitch_fake.unsubscribe_stream_online.assert_awaited_once()
        twitch_fake.unsubscribe_stream_offline.assert_awaited_once()

    async def test_mqtt_failure_still_success(
        self, client, user_auth_mock, db_session, test_user, twitch_fake, mqtt_fake
    ):
        await make_tg_settings(db_session, test_user, clips_chat_id="-100555")
        mqtt_fake.publish.side_effect = RuntimeError("mqtt down")
        route = tg_routes.disconnect_telegram_scope
        with provide_overrides(route, {"twitch": twitch_fake, "mqtt": mqtt_fake}):
            resp = await client.post("/api/user/telegram/disconnect/clips")
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.clips_chat_id is None

    async def test_disconnect_clips_open_without_subscription(
        self, client, user_auth_mock, db_session, test_user, twitch_fake, mqtt_fake
    ):
        """Автозагрузка клипов платная, но отвязать чат может и тот, у кого подписка закончилась."""
        await make_tg_settings(db_session, test_user, clips_chat_id="-100555", clips_enabled=True)
        route = tg_routes.disconnect_telegram_scope
        with provide_overrides(route, {"twitch": twitch_fake, "mqtt": mqtt_fake}):
            resp = await client.post("/api/user/telegram/disconnect/clips")
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.clips_chat_id is None
        assert tg.clips_enabled is False  # как при обычном отключении чата
        mqtt_fake.publish.assert_awaited_once_with("telegram/leave_chat", {"chat_id": "-100555"})

    async def test_unsubscribe_failure_still_success(
        self, client, user_auth_mock, db_session, test_user, twitch_fake, mqtt_fake
    ):
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123")
        twitch_fake.unsubscribe_stream_online.side_effect = RuntimeError("boom")
        route = tg_routes.disconnect_telegram_scope
        with provide_overrides(route, {"twitch": twitch_fake, "mqtt": mqtt_fake}):
            resp = await client.post("/api/user/telegram/disconnect/stream")
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.stream_chat_id is None

    async def test_disconnect_stickers(self, client, user_auth_mock, db_session, test_user, twitch_fake, mqtt_fake):
        await make_tg_settings(
            db_session,
            test_user,
            stickers_chat_id="-100777",
            stickers_chat_type="group",
            stickers_chat_title="Stickers",
            stickers_enabled=True,
        )
        route = tg_routes.disconnect_telegram_scope
        with provide_overrides(route, {"twitch": twitch_fake, "mqtt": mqtt_fake}):
            resp = await client.post("/api/user/telegram/disconnect/stickers")
        assert resp.status_code == 200
        tg = await get_tg(db_session, test_user)
        assert tg.stickers_chat_id is None
        assert tg.stickers_enabled is False
        mqtt_fake.publish.assert_awaited_once_with("telegram/leave_chat", {"chat_id": "-100777"})
        twitch_fake.unsubscribe_stream_online.assert_not_awaited()


class TestTestEvent:
    """Кнопки «Проверить в Telegram»: POST отправляет событие, GET отдаёт его состояние панели."""

    @pytest.fixture
    def services(self):
        return SimpleNamespace(
            stream_notifications=SimpleNamespace(send_test_event=AsyncMock()),
            clips_poller=SimpleNamespace(send_test_clip=AsyncMock()),
        )

    @pytest.fixture
    def cache(self):
        return Cache(redis=FakeRedis())

    @staticmethod
    def overrides(route, services, cache):
        return provide_overrides(
            route,
            {
                "cache": cache,
                "stream_notifications": services.stream_notifications,
                "clips_poller": services.clips_poller,
            },
        )

    async def test_unknown_kind_is_422(self, client, user_auth_mock):
        resp = await client.post("/api/user/telegram/test_event/bogus")

        assert resp.status_code == 422

    async def test_without_chat_400(self, client, user_auth_mock, services, cache):
        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/stream_online")

        assert resp.status_code == 400
        assert resp.json()["title"] == "Чат не подключён"
        services.stream_notifications.send_test_event.assert_not_awaited()

    async def test_stream_online_ok_without_master_toggle(
        self, client, user_auth_mock, db_session, test_user, services, cache
    ):
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123", stream_notification_enabled=False)

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/stream_online")

        assert resp.status_code == 200
        assert resp.json() == {"title": "Отправлено", "message": "Пост о начале стрима отправлен в чат."}
        services.stream_notifications.send_test_event.assert_awaited_once()
        call = services.stream_notifications.send_test_event.await_args
        assert call.args[0] is test_user
        assert call.args[1] is test_user.telegram
        assert call.args[2] is TestEventKind.STREAM_ONLINE
        assert call.kwargs["online_message_id"] is None
        # Состояние «отправлено» — его же панель прочтёт GET-ом.
        with provide_overrides(tg_routes.get_test_event_states, {"cache": cache}):
            body = (await client.get("/api/user/telegram/test_event")).json()
        assert body["stream_online"]["status"] == STATUS_SENT
        # Настоящие колонки не тронуты.
        tg = await get_tg(db_session, test_user)
        assert tg.last_stream_message_id is None
        assert tg.last_stream_meta is None

    async def test_offline_keep_400(self, client, user_auth_mock, db_session, test_user, services, cache):
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123", stream_offline_behavior="keep")

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/stream_offline")

        assert resp.status_code == 400
        assert "Ничего не делать" in resp.json()["message"]
        services.stream_notifications.send_test_event.assert_not_awaited()

    async def test_offline_edit_without_start_post_400(
        self, client, user_auth_mock, db_session, test_user, services, cache
    ):
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123", stream_offline_behavior="edit")

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/stream_offline")

        assert resp.status_code == 400
        assert "Сначала отправьте тестовое начало" in resp.json()["message"]
        services.stream_notifications.send_test_event.assert_not_awaited()

    async def test_offline_edit_with_start_post_ok(
        self, client, user_auth_mock, db_session, test_user, services, cache
    ):
        await write_state(
            cache, test_user.id, TestEventKind.STREAM_ONLINE, status=STATUS_SUCCESS, message_id="m-1", chat_id="-100123"
        )
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123", stream_offline_behavior="edit")

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/stream_offline")

        assert resp.status_code == 200
        assert "заменён текстом об окончании" in resp.json()["message"]
        assert services.stream_notifications.send_test_event.await_args.kwargs["online_message_id"] == "m-1"

    async def test_offline_delete_message(self, client, user_auth_mock, db_session, test_user, services, cache):
        await write_state(
            cache, test_user.id, TestEventKind.STREAM_ONLINE, status=STATUS_SUCCESS, message_id="m-1", chat_id="-100123"
        )
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123", stream_offline_behavior="delete")

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/stream_offline")

        assert resp.status_code == 200
        assert "удалён" in resp.json()["message"]

    async def test_offline_after_chat_rebind_400(self, client, user_auth_mock, db_session, test_user, services, cache):
        """Чат переподключили после тестового поста о начале: message_id старого чата в новом — чужое."""
        await write_state(
            cache, test_user.id, TestEventKind.STREAM_ONLINE, status=STATUS_SUCCESS, message_id="m-1", chat_id="-100OLD"
        )
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123", stream_offline_behavior="delete")

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/stream_offline")

        assert resp.status_code == 400
        assert "Сначала отправьте тестовое начало" in resp.json()["message"]
        services.stream_notifications.send_test_event.assert_not_awaited()

    async def test_second_click_while_in_flight_429(
        self, client, user_auth_mock, db_session, test_user, services, cache
    ):
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123")

        with self.overrides(tg_routes.send_test_event, services, cache):
            first = await client.post("/api/user/telegram/test_event/stream_online")
            second = await client.post("/api/user/telegram/test_event/stream_online")

        assert first.status_code == 200
        assert second.status_code == 429
        assert "ещё доставляется" in second.json()["message"]
        services.stream_notifications.send_test_event.assert_awaited_once()

    async def test_rate_limit_429(self, client, user_auth_mock, db_session, test_user, services, cache):
        """Лимит — 5 в минуту на вид события; чтобы не мешало «в полёте», фейк сервиса сразу закрывает доставку."""
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123")

        async def delivered(user, tg, kind, *, online_message_id=None):
            await write_state(cache, user.id, kind, status=STATUS_SUCCESS, message_id="1")

        services.stream_notifications.send_test_event.side_effect = delivered
        with self.overrides(tg_routes.send_test_event, services, cache):
            responses = [
                await client.post("/api/user/telegram/test_event/stream_online") for _ in range(TEST_RATE_LIMIT)
            ]
            sixth = await client.post("/api/user/telegram/test_event/stream_online")

        assert {resp.status_code for resp in responses} == {200}
        assert sixth.status_code == 429
        assert "не чаще 5 раз в минуту" in sixth.json()["message"]
        assert services.stream_notifications.send_test_event.await_count == TEST_RATE_LIMIT

    @pytest.mark.parametrize(
        ("raised", "expected_status"),
        [
            (TestEventError("На канале нет ни одного клипа — отправить нечего."), 400),
            (TestEventError("TG-сервис недоступен", status_code=502), 502),
        ],
    )
    async def test_service_error_maps_to_its_status(
        self, client, user_auth_mock, db_session, test_user, services, cache, raised, expected_status
    ):
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123")
        services.stream_notifications.send_test_event.side_effect = raised

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/stream_online")

        assert resp.status_code == expected_status
        assert resp.json() == {"title": "Ошибка", "message": raised.message}
        # Причина осталась в состоянии — панель покажет её в строке статуса.
        state = await read_state(cache, test_user.id, TestEventKind.STREAM_ONLINE)
        assert state is not None
        assert (state.status, state.error) == (STATUS_FAILED, raised.message)

    async def test_unexpected_pipeline_error_is_502_not_500(
        self, client, user_auth_mock, db_session, test_user, services, cache
    ):
        """Сбой мимо тестовых веток (сеть Twitch, MQTT): панель получает понятный 502, а состояние —
        ``failed``, а не «в полёте» (иначе повторный клик минуту получает 429)."""
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123")
        services.stream_notifications.send_test_event.side_effect = RuntimeError("httpx.ConnectTimeout")

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/stream_online")

        assert resp.status_code == 502
        assert resp.json() == {"title": "Ошибка", "message": TEST_UNAVAILABLE_MESSAGE}
        state = await read_state(cache, test_user.id, TestEventKind.STREAM_ONLINE)
        assert state is not None
        assert (state.status, state.error, state.chat_id) == (STATUS_FAILED, TEST_UNAVAILABLE_MESSAGE, "-100123")

    async def test_redis_down_503(self, client, user_auth_mock, db_session, test_user, services):
        """Лимит fail-closed: без Redis кнопка не работает, а не шлёт без ограничения."""
        await make_tg_settings(db_session, test_user, stream_chat_id="-100123")
        broken_cache = SimpleNamespace(check_rate_limit=AsyncMock(side_effect=RedisError("down")))

        with self.overrides(tg_routes.send_test_event, services, broken_cache):
            resp = await client.post("/api/user/telegram/test_event/stream_online")

        assert resp.status_code == 503
        services.stream_notifications.send_test_event.assert_not_awaited()

    async def test_clip_requires_subscription_403(self, client, user_auth_mock, db_session, test_user, services, cache):
        """Тестовый клип — та же платная функция, что автозагрузка: без «Подписан» — тот же отказ."""
        await make_tg_settings(db_session, test_user, clips_chat_id="-100123")

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/clip")

        assert resp.status_code == 403
        assert resp.json() == {"title": "Недоступно", "message": CLIPS_SUBSCRIPTION_MESSAGE}
        services.clips_poller.send_test_clip.assert_not_awaited()

    async def test_clip_without_chat_400_for_subscriber(
        self, client, user_auth_mock, db_session, test_user, services, cache
    ):
        await become_subscriber(db_session, test_user)

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/clip")

        assert resp.status_code == 400
        assert "для клипов" in resp.json()["message"]

    @pytest.mark.parametrize(
        ("delivery", "expected_fragment"),
        [("link", "Пост с клипом отправлен в чат."), ("video", "до минуты")],
    )
    async def test_clip_ok_for_subscriber(
        self, client, user_auth_mock, db_session, test_user, services, cache, delivery, expected_fragment
    ):
        await become_subscriber(db_session, test_user)
        await make_tg_settings(
            db_session, test_user, clips_chat_id="-100123", clips_delivery=delivery, clips_enabled=False
        )

        with self.overrides(tg_routes.send_test_event, services, cache):
            resp = await client.post("/api/user/telegram/test_event/clip")

        assert resp.status_code == 200
        assert expected_fragment in resp.json()["message"]
        services.clips_poller.send_test_clip.assert_awaited_once()
        assert services.clips_poller.send_test_clip.await_args.args[0] is test_user
        services.stream_notifications.send_test_event.assert_not_awaited()

    async def test_states_all_none_by_default(self, client, user_auth_mock, services, cache):
        with provide_overrides(tg_routes.get_test_event_states, {"cache": cache}):
            resp = await client.get("/api/user/telegram/test_event")

        assert resp.status_code == 200
        assert resp.json() == {
            kind.value: {
                "status": "none",
                "message_id": None,
                "message_link": None,
                "error": None,
                "at": None,
                "chat_id": None,
            }
            for kind in TestEventKind
        }

    async def test_states_restore_stored_result(self, client, user_auth_mock, db_session, test_user, services, cache):
        await become_subscriber(db_session, test_user)
        await write_state(
            cache,
            test_user.id,
            TestEventKind.CLIP,
            status=STATUS_SUCCESS,
            message_id="9",
            message_link="https://t.me/c/1/9",
            chat_id="-100123",
        )
        await write_state(
            cache, test_user.id, TestEventKind.STREAM_OFFLINE, status=STATUS_FAILED, error="chat not found"
        )

        with provide_overrides(tg_routes.get_test_event_states, {"cache": cache}):
            body = (await client.get("/api/user/telegram/test_event")).json()

        assert body["clip"] == {
            "status": "success",
            "message_id": "9",
            "message_link": "https://t.me/c/1/9",
            "error": None,
            "at": body["clip"]["at"],
            "chat_id": "-100123",
        }
        assert body["clip"]["at"] is not None
        assert body["stream_offline"]["status"] == "failed"
        assert body["stream_offline"]["error"] == "chat not found"
        assert body["stream_online"]["status"] == "none"

    async def test_states_hide_clip_for_non_subscriber(
        self, client, user_auth_mock, db_session, test_user, services, cache
    ):
        """Состояние теста клипа осталось в Redis с вечера, подписка кончилась — панели его не показываем."""
        await write_state(cache, test_user.id, TestEventKind.CLIP, status=STATUS_SUCCESS, message_id="9")

        with provide_overrides(tg_routes.get_test_event_states, {"cache": cache}):
            body = (await client.get("/api/user/telegram/test_event")).json()

        assert body["clip"]["status"] == "none"
        assert body["stream_online"]["status"] == "none"


class TestPanelSection:
    """Раздел «Клипы и яркие моменты» в /panel/telegram (routers/web/pages.py::_tg_clips_context):
    рендерится всем, без подписки — серый с точными текстами предложения (docs/clips.md)."""

    @staticmethod
    async def get_page(client, *, subscribed: bool) -> str:
        with panel_deps(subscribed=subscribed):
            resp = await client.get("/panel/telegram")
        assert resp.status_code == 200
        return resp.text

    async def test_section_is_rendered_for_everyone(self, client, user_auth_mock):
        """Раньше блок был только у тестировщиков из списка; теперь раздел виден всем."""
        html = await self.get_page(client, subscribed=False)

        assert 'id="tg-clips-toggle"' in html
        assert 'id="tg-clips-history-link"' in html
        assert 'id="tg-stickers-toggle"' in html  # раздел ниже на месте

    async def test_locked_without_subscription(self, client, user_auth_mock):
        html = await self.get_page(client, subscribed=False)

        assert 'class="tg-section-block" id="tg-clips-block" data-locked>' in html
        assert "функционал доступен при подписке на бусти" in html
        assert "потому что требует дополнительные расходы на сервер. будьте котиками, поддержите разработку ^-^" in html
        # Весь бейдж — ссылка на страницу подписки из конфига.
        assert f'class="boosty-lock-badge" href="{settings.boosty.subscribe_url}"' in html
        assert 'target="_blank" rel="noopener">функционал доступен при подписке на бусти</a>' in html
        # Управление выключено: тумблер и все четыре радио способов отправки и формата.
        assert '<q0ui-switch id="tg-clips-toggle" disabled></q0ui-switch>' in html
        for field in (
            'name="tg-clips-delivery" value="video"',
            'name="tg-clips-delivery" value="link"',
            'name="tg-clips-orientation" value="portrait"',
            'name="tg-clips-orientation" value="landscape"',
        ):
            assert html.count(f"{field} disabled>") == 1, field
        # Кнопки подключения чата скрыты в разметке; отключение чата и история остаются.
        assert '<span id="tg-clips-connect-btns" hidden>' in html
        assert 'data-tg-disconnect="clips"' in html
        assert 'href="/clips-history" class="balance-history-link" id="tg-clips-history-link"' in html
        # Соседние разделы — рабочие.
        assert '<q0ui-switch id="tg-stream-notif-toggle"></q0ui-switch>' in html
        assert '<q0ui-switch id="tg-stickers-toggle"></q0ui-switch>' in html

    async def test_working_for_subscriber(self, client, user_auth_mock):
        html = await self.get_page(client, subscribed=True)

        assert 'class="tg-section-block" id="tg-clips-block">' in html
        assert "функционал доступен при подписке на бусти" not in html
        assert "boosty-lock-badge" not in html
        assert '<q0ui-switch id="tg-clips-toggle"></q0ui-switch>' in html
        assert 'name="tg-clips-delivery" value="video">' in html
        assert 'name="tg-clips-orientation" value="landscape">' in html
        assert 'data-tg-test="clip"' in html
