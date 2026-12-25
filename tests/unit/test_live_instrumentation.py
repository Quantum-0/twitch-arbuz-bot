# ruff: noqa: S101, SLF001

"""Инструментация сторонних клиентов для live-метрик (services/live_instrumentation.py).

Счётчики стоят на документированных точках расширения библиотек — ``event_hooks``
httpx, engine-event SQLAlchemy, подкласс twitchAPI — и не зависят от порядка
OTel-инструментации и от того, пересоздавался ли клиент. Присваиваний чужим
атрибутам в коде приложения страхует tests/unit/test_no_monkey_patching.py.
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest
import sqlalchemy as sa
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from twitchAPI import twitch as twitch_api_module
from twitchAPI.twitch import Twitch

from services import live_instrumentation as li
from services.live_metrics import live_metrics
from tests.unit.fixtures.fake_redis import FakeRedis
from twitch.client import twitch as tw

_HELIX = "twitch_api_calls"


def _ok(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
    return httpx.Response(200)


@pytest.fixture(autouse=True)
def clean_registry():
    live_metrics().reset()
    yield
    live_metrics().reset()


class TestTwitchHttpClient:
    async def test_counts_only_twitch_hosts_by_subtype(self):
        async with li.twitch_http_client(transport=httpx.MockTransport(_ok)) as client:
            await client.get("https://api.twitch.tv/helix/users")
            await client.post("https://id.twitch.tv/oauth2/token")
            await client.get("https://example.com/not-twitch")  # чужой хост — не считается

        assert live_metrics().take_pending() == {(_HELIX, "helix"): 1, (_HELIX, "oauth"): 1}

    async def test_redirect_hop_is_a_separate_request(self):
        def redirecting(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "/new"}) if request.url.path == "/old" else _ok(request)

        client = li.twitch_http_client(transport=httpx.MockTransport(redirecting), follow_redirects=True)
        async with client:
            await client.get("https://api.twitch.tv/old")

        assert live_metrics().take_pending() == {(_HELIX, "helix"): 2}

    async def test_event_hooks_argument_is_not_accepted(self):
        """Свой ``event_hooks`` перезаписал бы словарь хуков и терял счётчик — конфликт виден сразу."""
        with pytest.raises(TypeError):
            li.twitch_http_client(event_hooks={"request": []})

    async def test_counts_under_otel_httpx_instrumentation(self):
        """Счётчику всё равно, инструментирован ли httpx: hook вызывается внутри ``send()`` и не
        опирается на то, как OTel обернул библиотеку. Настоящий ``AsyncHTTPTransport`` (OTel
        оборачивает именно его), сеть подменена на уровне пула соединений."""
        instrumentor = HTTPXClientInstrumentor()
        was_instrumented = instrumentor.is_instrumented_by_opentelemetry
        if not was_instrumented:
            instrumentor.instrument()
        try:
            transport = httpx.AsyncHTTPTransport()
            transport._pool = _FakePool()
            async with li.twitch_http_client(transport=transport) as client:
                await client.get("https://api.twitch.tv/helix/users")
            assert live_metrics().take_pending() == {(_HELIX, "helix"): 1}
        finally:
            if not was_instrumented:
                instrumentor.uninstrument()


class _FakePool:
    """Замена пула соединений транспорта: ответ без сети."""

    async def __aenter__(self) -> "_FakePool":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def handle_async_request(self, request: httpcore.Request) -> httpcore.Response:  # noqa: ARG002
        return httpcore.Response(200, content=b"")

    async def aclose(self) -> None:
        return None


class TestDbQueryCounter:
    def test_counts_query_verbs(self):
        engine = sa.create_engine("sqlite://")
        li.install_db_query_counter(engine)

        with engine.connect() as conn:
            conn.execute(sa.text("SELECT 1"))
            conn.execute(sa.text("CREATE TABLE t (x INTEGER)"))
            conn.execute(sa.text("INSERT INTO t VALUES (1)"))
            conn.execute(sa.text("  select * from t"))

        assert live_metrics().take_pending() == {
            ("db_queries", "SELECT"): 2,
            ("db_queries", "CREATE"): 1,
            ("db_queries", "INSERT"): 1,
        }

    def test_install_is_idempotent(self):
        engine = sa.create_engine("sqlite://")
        li.install_db_query_counter(engine)
        li.install_db_query_counter(engine)

        with engine.connect() as conn:
            conn.execute(sa.text("SELECT 1"))

        assert live_metrics().take_pending() == {("db_queries", "SELECT"): 1}


class _FakeResponse:
    def __init__(self, status: int, payload: dict[str, Any]) -> None:
        self.status = status
        self.headers: dict[str, str] = {}
        self._payload = payload

    async def json(self) -> dict[str, Any]:
        return self._payload


class _FakeSession:
    """Подмена aiohttp-сессии внутри twitchAPI (библиотека создаёт её сама): ответы без сети."""

    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = responses
        self.requests: list[tuple[str, str]] = []

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:  # noqa: ARG002
        self.requests.append((method, url))
        return self._responses.pop(0)


_USER = {
    "id": "1",
    "login": "x",
    "display_name": "x",
    "type": "",
    "broadcaster_type": "",
    "description": "",
    "profile_image_url": "",
    "offline_image_url": "",
    "created_at": "2020-01-01T00:00:00Z",
}


class TestCountingTwitch:
    """Контракт с twitchAPI на настоящем пути библиотеки: публичный метод → переопределённый
    ``_api_request``. Изменившаяся при апгрейде библиотека роняет эти тесты, а не молча
    обнуляет метрику на проде."""

    @staticmethod
    async def _client(monkeypatch: pytest.MonkeyPatch, responses: list[_FakeResponse]) -> tuple[Twitch, _FakeSession]:
        session = _FakeSession(responses)
        monkeypatch.setattr(twitch_api_module, "ClientSession", lambda **_kwargs: session)
        client = await li.CountingTwitch("client-id", "client-secret", authenticate_app=False)
        await client.set_user_authentication("user-token", [], "refresh-token", validate=False)
        return client, session

    async def test_public_method_is_counted(self, monkeypatch):
        client, session = await self._client(monkeypatch, [_FakeResponse(200, {"data": [_USER]})])

        users = [user async for user in client.get_users(logins=["x"])]

        assert [user.login for user in users] == ["x"]
        assert [url for _, url in session.requests] == ["https://api.twitch.tv/helix/users?login=x"]
        assert live_metrics().take_pending() == {(_HELIX, "helix"): 1}

    async def test_503_retry_is_a_second_request(self, monkeypatch):
        client, session = await self._client(
            monkeypatch, [_FakeResponse(503, {}), _FakeResponse(200, {"data": [_USER]})]
        )

        users = [user async for user in client.get_users(logins=["x"])]

        assert [user.login for user in users] == ["x"]
        assert len(session.requests) == 2
        assert live_metrics().take_pending() == {(_HELIX, "helix"): 2}

    async def test_lib_client_without_the_subclass_is_not_counted(self, monkeypatch):
        """Считает именно подкласс, а не что-то ещё по пути: клиент библиотеки напрямую — мимо."""
        session = _FakeSession([_FakeResponse(200, {"data": [_USER]})])
        monkeypatch.setattr(twitch_api_module, "ClientSession", lambda **_kwargs: session)
        client = await Twitch("client-id", "client-secret", authenticate_app=False)
        await client.set_user_authentication("user-token", [], "refresh-token", validate=False)

        _ = [user async for user in client.get_users(logins=["x"])]

        assert live_metrics().take_pending() == {}


class TestApplicationClients:
    """Клиенты twitchAPI в приложении создаются только через ``tw._new_twitch_client`` — со
    счётчиком, включая пересоздание бот-клиента (Unauthorized в ``_fetch_subscriptions``)
    и user-токеные."""

    @staticmethod
    def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(Twitch, "authenticate_app", AsyncMock())
        monkeypatch.setattr(Twitch, "set_user_authentication", AsyncMock())

    async def test_bot_client_and_its_rebuild_are_counting(self, monkeypatch):
        self._offline(monkeypatch)
        client = tw.Twitch(FakeRedis())

        await client.startup()
        rebuilt = await client._build_bot_client()

        assert isinstance(client._twitch, li.CountingTwitch)
        assert isinstance(rebuilt, li.CountingTwitch)
        assert rebuilt is not client._twitch

    async def test_user_token_client_is_counting(self, monkeypatch):
        self._offline(monkeypatch)
        token_service = SimpleNamespace(get_valid_access_token=AsyncMock(return_value="access-token"))
        monkeypatch.setattr(tw, "get_container", lambda: SimpleNamespace(twitch_token_service=lambda: token_service))

        twitch_user = await tw._user_twitch_client(SimpleNamespace(access_token="enc", refresh_token="enc"))

        assert isinstance(twitch_user, li.CountingTwitch)
        token_service.get_valid_access_token.assert_awaited_once()
