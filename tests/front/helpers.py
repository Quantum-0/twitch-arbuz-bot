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


def _body_text(request) -> str | None:  # type: ignore[no-untyped-def]
    """Тело запроса как текст; у бинарного (multipart с файлом) ``post_data`` бросает
    UnicodeDecodeError — такое тело в запись не попадает (байты смотрите через post_data_buffer)."""
    try:
        return request.post_data
    except UnicodeDecodeError:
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
        body = _body_text(req)
        calls.append(APICall(req.method, parsed.path, body, parsed.query))
        status, response = (overrides or {}).get((req.method, parsed.path)) or api_mocks.default_for(
            req.method, parsed.path, _json_body(body)
        )
        await route.fulfill(
            status=status, content_type="application/json", body=json.dumps(response, ensure_ascii=False)
        )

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


# Фиктивный EventSource (init-скрипт Playwright): сеть не нужна, события соединения
# вызываем вручную. Все созданные соединения — в window.__esAll по порядку создания,
# последнее — в window.__es. readyState — как у настоящего; closed — close() вызывала
# страница, его и проверяем (readyState ставит и само событие error).
# window.__esFailNext — следующий конструктор бросит исключение, как браузер на
# некорректном адресе.
FAKE_EVENT_SOURCE = """
(() => {
    window.__esAll = [];
    window.EventSource = class {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSED = 2;
        constructor(url) {
            if (window.__esFailNext) {
                window.__esFailNext = false;
                throw new DOMException('Некорректный адрес', 'SyntaxError');
            }
            this.url = url;
            this.readyState = 0;
            this.closed = false;
            window.__es = this;
            window.__esAll.push(this);
        }
        close() {
            this.readyState = 2;
            this.closed = true;
        }
    };
})();
"""

# readyState соединения в событии error.
SSE_CONNECTING = 0  # обрыв сети — браузер переподключается сам
SSE_CLOSED = 2  # HTTP-ошибка — браузер закрыл соединение насовсем


async def fire_sse_error(page: Page, index: int, ready_state: int) -> None:
    """Событие error у соединения №index (по порядку создания) с заданным readyState —
    как его видит страница при обрыве сети (CONNECTING) и HTTP-ошибке (CLOSED)."""
    await page.evaluate(
        "([i, state]) => { const es = window.__esAll[i]; es.readyState = state; es.onerror(); }",
        [index, ready_state],
    )


async def sse_urls(page: Page) -> list[str]:
    """URL всех созданных фиктивных соединений, по порядку создания."""
    return await page.evaluate("window.__esAll.map(es => es.url)")


async def sse_closed(page: Page) -> list[bool]:
    """Какие из созданных соединений страница закрыла через close(), по порядку создания."""
    return await page.evaluate("window.__esAll.map(es => es.closed === true)")
