"""Модуль реконнекта SSE (static/js/sse-reconnect.js) в headless Chromium.

EventSource подменён фиктивным классом (helpers.FAKE_EVENT_SOURCE): обрыв сети и
HTTP-ошибку вызываем вручную, сеть не нужна. Паузы переподключения укорочены
(connectEventSource.delays), поэтому лесенку проверяем за доли секунды; длинный
последний шаг отличает сброс счётчика после открытия соединения."""

import pytest_asyncio
from playwright.async_api import Page

from tests.front import helpers

# Паузы переподключения в тесте, секунды: три коротких шага лесенки и длинный
# потолок — по нему видно, что после открытия соединения счётчик сбросился.
DELAYS = [0.02, 0.05, 0.1, 1.0]
# Запас сверху: под нагрузкой таймер срабатывает позже, но никогда раньше.
SLOWDOWN_S = 0.8

CONNECT = """
(delays) => {
    window.__log = [];
    connectEventSource.delays = delays;
    window.__handle = connectEventSource('/sse/42/test', {
        onopen: () => window.__log.push('open'),
        onmessage: (event) => window.__log.push(event.data),
    });
}
"""

# Событие error (CLOSED) у соединения №i и секунды до появления следующего
# (-1 — не появилось за 5 с).
CLOSE_AND_WAIT_NEXT = """
(i) => new Promise((resolve) => {
    const es = window.__esAll[i];
    const t0 = performance.now();
    es.readyState = EventSource.CLOSED;
    es.onerror();
    const check = () => {
        if (window.__esAll.length > i + 1) return resolve((performance.now() - t0) / 1000);
        if (performance.now() - t0 > 5000) return resolve(-1);
        setTimeout(check, 2);
    };
    check();
})
"""


@pytest_asyncio.fixture(loop_scope="session")
async def sse_module(front_page: Page, front_server_url: str) -> Page:
    """Пустая страница с фиктивным EventSource и загруженным модулем."""
    await front_page.add_init_script(helpers.FAKE_EVENT_SOURCE)
    await front_page.goto(front_server_url + "blank")
    await front_page.add_script_tag(url=front_server_url + "static/js/sse-reconnect.js")
    return front_page


async def test_default_delays_grow_to_15_seconds(sse_module: Page) -> None:
    """Прод-лесенка короткая сознательно: пока оверлей не подключён, сервер не проводит
    награды и возвращает баллы. Глобал виден другим скриптам страницы (прод-сборка
    обфусцирует модуль отдельно от них)."""
    assert await sse_module.evaluate("typeof window.connectEventSource") == "function"
    assert await sse_module.evaluate("connectEventSource.delays") == [2, 4, 8, 15]


async def test_delivers_messages_of_the_connection(sse_module: Page) -> None:
    await sse_module.evaluate(CONNECT, DELAYS)

    assert await helpers.sse_urls(sse_module) == ["/sse/42/test"]

    await sse_module.evaluate("window.__es.onmessage({ data: 'привет' })")

    assert await sse_module.evaluate("window.__log") == ["привет"]


async def test_leaves_network_drop_to_the_browser(sse_module: Page) -> None:
    """Обычный обрыв сети (CONNECTING) браузер лечит сам — второго соединения поверх
    его попыток не плодим."""
    await sse_module.evaluate(CONNECT, DELAYS)

    await helpers.fire_sse_error(sse_module, 0, helpers.SSE_CONNECTING)
    await sse_module.wait_for_timeout(300)  # дольше любого шага лесенки, кроме потолка

    assert await helpers.sse_urls(sse_module) == ["/sse/42/test"]


async def test_recreates_connection_with_growing_pause_after_http_error(sse_module: Page) -> None:
    """На HTTP-ошибку (502 от прокси, пока сервис перезапускается) браузер закрывает
    EventSource насовсем — модуль пересоздаёт соединение, закрыв старое; каждая
    следующая ошибка ждёт дольше, но не дольше потолка."""
    await sse_module.evaluate(CONNECT, DELAYS)

    # Четыре ошибки: лесенка целиком; пятая — снова потолок.
    for i, delay in enumerate([*DELAYS, DELAYS[-1]]):
        elapsed_s = await sse_module.evaluate(CLOSE_AND_WAIT_NEXT, i)
        assert delay - 0.005 <= elapsed_s < delay + SLOWDOWN_S, f"ошибка {i + 1}: пауза {elapsed_s} с вместо {delay} с"

    assert await helpers.sse_urls(sse_module) == ["/sse/42/test"] * 6
    assert await helpers.sse_closed(sse_module) == [True] * 5 + [False]  # мёртвые закрыты, действующее — нет


async def test_resets_pause_after_connection_opens(sse_module: Page) -> None:
    """После успешного открытия счётчик пауз сбрасывается: следующая ошибка снова ждёт минимум."""
    await sse_module.evaluate(CONNECT, DELAYS)
    for i in range(3):  # доходим до потолка (1 с)
        await sse_module.evaluate(CLOSE_AND_WAIT_NEXT, i)

    await sse_module.evaluate("window.__esAll[3].onopen()")
    elapsed_s = await sse_module.evaluate(CLOSE_AND_WAIT_NEXT, 3)

    assert await sse_module.evaluate("window.__log") == ["open"]
    assert DELAYS[0] - 0.005 <= elapsed_s < DELAYS[0] + SLOWDOWN_S


async def test_schedules_one_reconnect_per_dead_connection(sse_module: Page) -> None:
    """Повторная ошибка уже закрытого соединения не плодит второе отложенное подключение —
    иначе события доставлялись бы дважды."""
    await sse_module.evaluate(CONNECT, DELAYS)

    await helpers.fire_sse_error(sse_module, 0, helpers.SSE_CLOSED)
    await helpers.fire_sse_error(sse_module, 0, helpers.SSE_CLOSED)
    await sse_module.wait_for_function("window.__esAll.length === 2")
    await sse_module.wait_for_timeout(300)

    assert await helpers.sse_urls(sse_module) == ["/sse/42/test"] * 2


async def test_ignores_callbacks_of_replaced_connection(sse_module: Page) -> None:
    await sse_module.evaluate(CONNECT, DELAYS)
    await helpers.fire_sse_error(sse_module, 0, helpers.SSE_CLOSED)
    await sse_module.wait_for_function("window.__esAll.length === 2")

    await sse_module.evaluate(
        """() => {
            const [old, current] = window.__esAll;
            old.onmessage({ data: 'старое' });
            old.onopen();
            current.onmessage({ data: 'новое' });
        }"""
    )

    assert await sse_module.evaluate("window.__log") == ["новое"]


async def test_close_stops_reconnects_and_callbacks(sse_module: Page) -> None:
    """close() закрывает действующее соединение и глушит его колбэки: ошибка «после»
    ничего не переподключает."""
    await sse_module.evaluate(CONNECT, DELAYS)

    await sse_module.evaluate("window.__handle.close()")
    await sse_module.evaluate("window.__esAll[0].onmessage({ data: 'после close' })")
    await helpers.fire_sse_error(sse_module, 0, helpers.SSE_CLOSED)
    await sse_module.wait_for_timeout(300)

    assert await helpers.sse_closed(sse_module) == [True]
    assert await helpers.sse_urls(sse_module) == ["/sse/42/test"]
    assert await sse_module.evaluate("window.__log") == []


async def test_keeps_retrying_when_constructor_throws(sse_module: Page) -> None:
    """Некорректный адрес браузер отвергает синхронно: попытка логируется (без адреса —
    в ссылке может быть ключ), и лесенка продолжается со следующего шага."""
    await sse_module.evaluate(CONNECT, DELAYS)
    # Маркер — ASCII-часть сообщения: /blank и скрипты мини-сервер отдаёт без charset,
    # и кириллица в консоли теста читается в другой кодировке.
    helpers.expect_console_error(sse_module, "[sse-reconnect]")

    # Переподключение после первой ошибки упадёт в конструкторе.
    await sse_module.evaluate("window.__esFailNext = true")
    elapsed_s = await sse_module.evaluate(CLOSE_AND_WAIT_NEXT, 0)

    assert DELAYS[0] + DELAYS[1] - 0.01 <= elapsed_s < DELAYS[0] + DELAYS[1] + SLOWDOWN_S
    assert await helpers.sse_urls(sse_module) == ["/sse/42/test"] * 2


async def test_close_cancels_pending_reconnect(sse_module: Page) -> None:
    """Страница закрывает соединение, когда переподключение уже запланировано (TTS
    стартует виджет заново на каждом включении сцены) — отложенная попытка снимается."""
    await sse_module.evaluate(CONNECT, DELAYS)

    await sse_module.evaluate(
        "() => { const es = window.__esAll[0]; es.readyState = EventSource.CLOSED; es.onerror(); window.__handle.close(); }"
    )
    await sse_module.wait_for_timeout(300)

    assert await helpers.sse_urls(sse_module) == ["/sse/42/test"]
