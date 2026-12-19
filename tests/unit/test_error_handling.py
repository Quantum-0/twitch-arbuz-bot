"""Глобальный обработчик необработанных исключений (main.py:unhandled_exception_handler).

Клиент — httpx ASGITransport с ``raise_app_exceptions=False``: Starlette
перевыбрасывает исключение уже после обработчика, и транспорт по умолчанию
отдаёт его тесту вместо ответа.
"""

# ruff: noqa: S101, ARG001, ARG002

from collections.abc import AsyncGenerator, Generator
from typing import Any

import pytest
import pytest_asyncio
import sentry_sdk
from httpx import ASGITransport, AsyncClient
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from starlette.routing import BaseRoute

from main import app

# Текст исключения — внутренняя деталь: её не должно быть в ответе клиента.
_DETAIL = "SECRET-INTERNAL-DETAIL"
PAGE_PATH = "/__boom_page__"
API_PATH = "/api/user/__boom_api__"


async def _boom() -> None:
    raise RuntimeError(_DETAIL)


class _RecordingTransport(sentry_sdk.transport.Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[Any] = []

    def capture_envelope(self, envelope: Any, *args: Any, **kwargs: Any) -> None:
        self.events.append(envelope)

    def capture_event(self, event: Any, *args: Any, **kwargs: Any) -> None:
        self.events.append(event)

    def flush(self, timeout: Any = None, callback: Any = None) -> None:
        return None

    def kill(self) -> None:
        return None


@pytest.fixture
def failing_routes() -> Generator[list[BaseRoute], None]:
    """Временные падающие роуты в настоящем приложении (список роутов читается на каждом запросе)."""
    added: list[BaseRoute] = []
    for path in (PAGE_PATH, API_PATH):
        app.add_api_route(path, _boom, methods=["GET"], include_in_schema=False)
        added.append(app.router.routes[-1])
    yield added
    for route in added:
        app.router.routes.remove(route)


@pytest.fixture
def recording_sentry() -> Generator[_RecordingTransport, None, None]:
    """Sentry с записывающим транспортом на время теста; после — прежний глобальный клиент.

    Инициализация ставит Starlette/FastAPI-интеграции (они и занимаются отчётом
    об ошибках), прочие дефолтные не нужны.
    """
    transport = _RecordingTransport()
    global_scope = sentry_sdk.get_global_scope()
    previous_client = global_scope.client
    sentry_sdk.init(
        dsn="https://public@example.invalid/1",
        transport=transport,
        integrations=[StarletteIntegration(), FastApiIntegration()],
        auto_enabling_integrations=False,
    )
    yield transport
    global_scope.set_client(previous_client)


@pytest_asyncio.fixture(loop_scope="session")
async def error_client() -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.mark.asyncio
async def test_unhandled_error_on_page_is_real_500(error_client, failing_routes, recording_sentry):
    resp = await error_client.get(PAGE_PATH)

    # Раньше страница уходила с кодом 200.
    assert resp.status_code == 500
    assert "Sowwy q-q" in resp.text  # static/500.html
    assert _DETAIL not in resp.text


@pytest.mark.asyncio
async def test_unhandled_error_on_user_api_is_json_without_exception_text(
    error_client, failing_routes, recording_sentry
):
    resp = await error_client.get(API_PATH)

    assert resp.status_code == 500
    assert set(resp.json()) == {"title", "message"}
    assert _DETAIL not in resp.text


@pytest.mark.asyncio
async def test_unhandled_error_is_reported_to_sentry_once_per_request(error_client, failing_routes, recording_sentry):
    """Отчёт в GlitchTip делает Sentry-интеграция (ловит перевыброс исключения из
    ServerErrorMiddleware), поэтому в обработчике нет явного capture_exception.
    Ровно одно событие на запрос — и для страницы, и для JSON-ветки."""
    assert (await error_client.get(PAGE_PATH)).status_code == 500
    assert (await error_client.get(API_PATH)).status_code == 500

    assert len(recording_sentry.events) == 2
