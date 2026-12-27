"""Хелперы браузерных фронт-тестов."""

import json
from typing import NamedTuple
from urllib.parse import urlparse

from playwright.async_api import Page, Route

from tests.front import api_mocks


class APICall(NamedTuple):
    method: str
    path: str
    body: str | None
    query: str = ""  # строка после «?» без самого знака


def _json_body(text: str | None) -> object | None:
    """Разобранное тело запроса — мокам, отражающим правку в ответе (реестр бустеров)."""
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


async def mock_api(page: Page, server_url: str, overrides: dict | None = None) -> list[APICall]:
    """Перехватывает все /api-запросы локального сервера и отвечает моками.

    Возвращает пополняемый список вызовов — на нём тесты проверяют, в какие
    ручки и с какими телами реально ходит фронтенд.
    overrides: {(method, path): (status, body_dict)} — точечные ответы теста.

    Регистрируется ПОСЛЕ guard'а внешних вызовов из conftest (последний
    зарегистрированный route срабатывает первым), поэтому /api полностью
    обслуживается моками и до мини-сервера не доходит.
    """
    calls: list[APICall] = []

    async def handler(route: Route) -> None:
        req = route.request
        parsed = urlparse(req.url)
        calls.append(APICall(req.method, parsed.path, req.post_data, parsed.query))
        status, body = (overrides or {}).get((req.method, parsed.path)) or api_mocks.default_for(
            req.method, parsed.path, _json_body(req.post_data)
        )
        await route.fulfill(status=status, content_type="application/json", body=json.dumps(body, ensure_ascii=False))

    await page.route(f"{server_url.rstrip('/')}/api/**", handler)
    return calls


def expect_console_error(page: Page, marker: str) -> None:
    """Разрешить ожидаемую ошибку консоли: браузер пишет «Failed to load resource»
    на любой ответ 4xx/5xx, а фикстура front_page роняет тест на ошибках консоли.
    Остальные ошибки (в т.ч. pageerror) всё равно роняют тест."""
    allowed: list[str] = getattr(page, "_front_allowed_console_errors", None)
    if allowed is None:
        allowed = []
        page._front_allowed_console_errors = allowed  # type: ignore[attr-defined]
    allowed.append(marker)
