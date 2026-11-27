# ruff: noqa: S101, S105, S106, S107

"""Трусы: wiring DI + HTTP новых ручек — API коллекции и коллекционеров, страницы
/pants/collection, /pants/collection/<чаттер> и заглушка 404 для незнакомого логина.

Публичные эндпоинты API зависят от ``Provide[Container.pants]``: без wiring
(``wire()`` вызывается только в lifespan, который в ASGI-тестах не стартует)
провайдер не разрешается — подменяем его фейком через dependency_overrides.
"""

import inspect
import re
from datetime import datetime

import pytest

from container import Container
from database.models import Chatter
from services.pants import ChannelRank, ChannelUser, CollectionKind, CollectorEntry, TargetRank
from utils.pants import PantsStyle


def test_pants_api_module_wired():
    assert "routers.api.pants" in Container.wiring_config.modules


def test_pages_module_wired():
    # Страницы /pants (routers/web/pages.py) тоже используют Provide-инъекции
    assert "routers.web.pages" in Container.wiring_config.modules


def test_collection_routes_declared_before_channel_route():
    """/pants/collection обязан матчиться раньше /pants/{channel_login}, иначе
    «collection» попадёт в параметр канала и страница отдаст 404 «Канал не найден»."""
    from main import app
    from routers.web.pages import pants_channel_page, pants_collection_my_page, pants_collection_page

    endpoints = [route.endpoint for route in app.routes if getattr(route, "path", "").startswith("/pants")]
    assert endpoints.index(pants_collection_my_page) < endpoints.index(pants_channel_page)
    assert endpoints.index(pants_collection_page) < endpoints.index(pants_channel_page)


class FakePants:
    """Фейк PantsService: только новые методы, ответы настраиваются атрибутами."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.channel_id = 555
        self.random_channels_result: list[ChannelUser] | None = None

    async def collection(self, chatter_twitch_id: int):
        self.calls.append(("collection", (chatter_twitch_id,)))
        return 7, [
            CollectionKind(style=PantsStyle(color=4, adj=1, noun=1), count=5),
            CollectionKind(style=PantsStyle(color=1, adj=1, noun=1), count=2),
        ]

    async def collection_channels(self, chatter_twitch_id: int, *, limit: int = 7):
        self.calls.append(("collection_channels", (chatter_twitch_id, limit)))
        return [ChannelRank(channel_id=self.channel_id, count=3, last_at=datetime(2026, 11, 26, 19, 0))]

    async def collection_targets(self, chatter_twitch_id: int, *, limit: int = 7):
        self.calls.append(("collection_targets", (chatter_twitch_id, limit)))
        return [
            TargetRank(
                twitch_id=5, login="victim", display_name="Victim", count=4, last_at=datetime(2026, 11, 26, 20, 0)
            )
        ]

    async def random_channels(self, limit: int = 3):
        self.calls.append(("random_channels", (limit,)))
        if self.random_channels_result is None:
            return [
                ChannelUser(login="streamer", avatar_url="https://example.com/a.png"),
                ChannelUser(login="plain", avatar_url=None),
            ]
        return self.random_channels_result

    async def top_collectors(self, limit: int = 10):
        self.calls.append(("top_collectors", (limit,)))
        return [CollectorEntry(twitch_id=9, login="thief", display_name="Thief", unique_kinds=37)]


@pytest.fixture
def fake_pants():
    from main import app
    from routers.api import pants as pants_api
    from routers.web import pages as web_pages

    fake = FakePants()

    def override() -> FakePants:
        return fake

    keys = []
    for endpoint in (pants_api.global_collectors, pants_api.collection, web_pages.pants_collection_page):
        dep = inspect.signature(endpoint).parameters["pants"].annotation.__metadata__[0].dependency
        app.dependency_overrides[dep] = override
        keys.append(dep)
    yield fake
    for dep in keys:
        app.dependency_overrides.pop(dep, None)


async def test_global_collectors(client, fake_pants):
    resp = await client.get("/api/pants/global/collectors?limit=5")

    assert resp.status_code == 200
    assert resp.json() == {"items": [{"login": "thief", "display_name": "Thief", "unique_kinds": 37}]}
    assert fake_pants.calls == [("top_collectors", (5,))]


async def test_collection_unknown_chatter_404(client, fake_pants):
    resp = await client.get("/api/pants/collection/nobody")

    assert resp.status_code == 404
    assert fake_pants.calls == []


async def test_collection_of_chatter(client, db_session, fake_pants):
    """Логин регистронезависимый; вид отдаётся int-кодами + готовым заголовком;
    канал без пользователя сайта (нет логина) в топ не попадает."""
    db_session.add(Chatter(twitch_id=777, login="collector", display_name="Collector"))
    await db_session.flush()

    resp = await client.get("/api/pants/collection/Collector")

    assert resp.status_code == 200
    body = resp.json()
    assert body["login"] == "collector"
    assert body["display_name"] == "Collector"
    assert body["total"] == 7
    assert body["unique_kinds"] == 2
    assert body["kinds"][0] == {"color": 4, "adj": 1, "noun": 1, "title": "розовые кружевные трусы", "count": 5}
    assert body["channels_stolen"] == []
    assert body["targets"] == [
        {"login": "victim", "display_name": "Victim", "count": 4, "last_at": "2026-11-26T20:00:00"}
    ]
    assert fake_pants.calls == [
        ("collection", (777,)),
        ("collection_channels", (777, 7)),
        ("collection_targets", (777, 7)),
    ]


async def test_collection_resolves_channel_user(client, db_session, test_user, fake_pants):
    """Канал топа — пользователь сайта: логин и аватарка берутся из users."""
    fake_pants.channel_id = int(test_user.twitch_id)
    db_session.add(Chatter(twitch_id=777, login="collector", display_name="Collector"))
    await db_session.flush()

    body = (await client.get("/api/pants/collection/collector")).json()

    assert body["channels_stolen"] == [
        {
            "login": test_user.login_name,
            "avatar_url": test_user.profile_image_url,
            "count": 3,
            "last_at": "2026-11-26T19:00:00",
        }
    ]


async def test_collection_page_anonymous_redirects_to_landing(client):
    """Анониму смотреть не на что — на главную (там вход через Twitch)."""
    resp = await client.get("/pants/collection")

    assert resp.status_code == 307
    assert resp.next_request.url.path == "/"


async def test_collection_page_redirects_logged_in_to_own_collection(client, user_auth_mock, db_session):
    db_session.add(
        Chatter(twitch_id=int(user_auth_mock.twitch_id), login=user_auth_mock.login_name, display_name="Fan")
    )
    await db_session.flush()

    resp = await client.get("/pants/collection")

    assert resp.status_code == 307
    assert resp.next_request.url.path == "/pants/collection/test_user"


@pytest.mark.usefixtures("fake_pants")
async def test_collection_page_renders(client, user_auth_mock, db_session):
    db_session.add(
        Chatter(twitch_id=int(user_auth_mock.twitch_id), login=user_auth_mock.login_name, display_name="Fan")
    )
    await db_session.flush()

    resp = await client.get("/pants/collection/test_user")

    assert resp.status_code == 200
    assert "Коллекция трусов — Fan" in resp.text
    assert "← Глобальный рейтинг трусов" in resp.text
    assert 'href="/pants"' in resp.text
    assert "https://twitch.tv/test_user" in resp.text


async def test_collection_page_unknown_chatter_shows_404_page(client, fake_pants):
    """Незнакомый логин — статус 404, но красивая заглушка: картинка, большая кнопка
    на глобальный рейтинг, случайные каналы (без аватарки — просто имя)."""
    resp = await client.get("/pants/collection/nobody")

    assert resp.status_code == 404
    assert '<meta name="robots" content="noindex"/>' in resp.text
    assert "images/pants_collection_404.webp" in resp.text
    assert "Простите, но такого пользователя нет :с" in resp.text
    assert 'class="pants-notfound__big" href="/pants"' in resp.text
    assert "Вся статистика по трусам" in resp.text
    assert 'href="/pants/streamer"' in resp.text
    assert 'src="https://example.com/a.png"' in resp.text
    assert re.search(r'<a class="pants-notfound__channel" href="/pants/plain">\s*<span>', resp.text), resp.text
    # Имени из URL нигде не отражаем — только заглушку
    assert "nobody" not in resp.text
    assert fake_pants.calls == [("random_channels", (3,))]


@pytest.mark.usefixtures("fake_pants")
async def test_collection_page_404_case_insensitive_lookup(client, db_session):
    """Логин ищется без учёта регистра: известный чаттер не попадает на заглушку."""
    db_session.add(Chatter(twitch_id=778, login="known", display_name="Known"))
    await db_session.flush()

    resp = await client.get("/pants/collection/Known")

    assert resp.status_code == 200
    assert "Коллекция трусов — Known" in resp.text
    assert "Простите, но такого пользователя нет" not in resp.text


async def test_collection_page_404_without_channels(client, fake_pants):
    """Журнал пуст — кнопок каналов нет, большая кнопка остаётся."""
    fake_pants.random_channels_result = []

    resp = await client.get("/pants/collection/nobody")

    assert resp.status_code == 404
    assert 'class="pants-notfound__channels"' not in resp.text
    assert "или статистику по какому-нибудь каналу" not in resp.text
    assert 'class="pants-notfound__big" href="/pants"' in resp.text
