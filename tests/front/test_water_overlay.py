"""Оверлей «Вода» в headless Chromium (страница /overlay/water из мок-каталога).

EventSource подменён фиктивным классом (window.__es): событие выкупа доставляем
вручную, сеть не нужна; ошибка соединения — тоже. WebGL — настоящий программный
рендер Chromium; если его нет, тесты пропускаются. Кадр проверяем скриншотом
страницы: в простое она полностью прозрачна (так её видит OBS), после выкупа на
ней появляется вода."""

from io import BytesIO

import pytest
import pytest_asyncio
from PIL import Image
from playwright.async_api import Page

from tests.front import api_mocks

REWARD_ID = api_mocks.REWARDS[0]["id"]
OTHER_REWARD = api_mocks.REWARDS[2]["id"]

# Счётчик requestAnimationFrame — видим, рисует ли оверлей кадры; EventSource — заглушка
# с readyState, как у настоящего (все созданные соединения — в window.__esAll).
FAKE_EVENT_SOURCE = """
(() => {
    window.__raf = 0;
    const raf = window.requestAnimationFrame.bind(window);
    window.requestAnimationFrame = (cb) => { window.__raf++; return raf(cb); };
    window.__esAll = [];
    window.EventSource = class {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSED = 2;
        constructor(url) {
            this.url = url;
            this.readyState = 0;
            window.__es = this;
            window.__esAll.push(this);
        }
        close() { this.readyState = 2; }
    };
})();
"""


async def _webgl_available(page: Page, server_url: str) -> bool:
    await page.goto(server_url + "blank")
    return await page.evaluate("!!document.createElement('canvas').getContext('webgl')")


async def _open_overlay(page: Page, server_url: str) -> None:
    await page.add_init_script(FAKE_EVENT_SOURCE)
    await page.goto(server_url + "overlay/water")
    await page.wait_for_function("window.__es !== undefined", timeout=15_000)


async def _redeem(page: Page, reward_id: str) -> None:
    """Событие SSE-канала reward в том виде, в каком его шлёт services/eventsub/rewards/overlay.py."""
    await page.evaluate(
        "reward => window.__es.onmessage({ data: JSON.stringify({ reward_id: reward, user_login: 'viewer', "
        "user_name: 'Viewer' }) })",
        reward_id,
    )


async def _frame(page: Page) -> Image.Image:
    png = await page.screenshot(omit_background=True)
    return Image.open(BytesIO(png)).convert("RGBA")


def _stats(image: Image.Image) -> tuple[int, int]:
    """(непрозрачных пикселей, из них «водяных» — синяя компонента заметно больше красной)."""
    pixels = [p for p in image.getdata() if p[3] > 64]
    watery = sum(1 for r, _g, b, _a in pixels if b > r + 40)
    return len(pixels), watery


@pytest_asyncio.fixture(loop_scope="session")
async def overlay(front_page: Page, front_server_url: str) -> Page:
    if not await _webgl_available(front_page, front_server_url):
        pytest.skip("headless Chromium без WebGL — рендер оверлея не проверить")
    await _open_overlay(front_page, front_server_url)
    return front_page


async def test_water_overlay_connects_to_reward_channel_with_secret(overlay: Page, front_server_url: str) -> None:
    url = await overlay.evaluate("window.__es.url")

    assert url == f"{front_server_url}sse/42/reward?secret=mock-secret"


async def test_water_overlay_is_transparent_and_idle_until_reward(overlay: Page) -> None:
    await overlay.wait_for_timeout(300)

    assert await overlay.evaluate("window.__raf") == 0, "в простое кадры рендериться не должны"
    assert _stats(await _frame(overlay)) == (0, 0)


async def test_water_overlay_ignores_other_rewards(overlay: Page) -> None:
    await _redeem(overlay, OTHER_REWARD)
    await overlay.wait_for_timeout(300)

    assert await overlay.evaluate("window.__raf") == 0
    assert _stats(await _frame(overlay))[0] == 0


async def test_water_overlay_pours_on_its_reward(overlay: Page) -> None:
    await _redeem(overlay, REWARD_ID)
    await overlay.wait_for_timeout(2_000)

    frames = await overlay.evaluate("window.__raf")
    opaque, watery = _stats(await _frame(overlay))
    assert frames > 10, f"анимация не запустилась (кадров: {frames})"
    assert opaque > 2_000, f"воды на экране нет (непрозрачных пикселей: {opaque})"
    assert watery > opaque * 0.3, "заливка должна быть цвета воды из ссылки (#1a94cc)"


async def test_water_overlay_reconnects_after_browser_gives_up(overlay: Page) -> None:
    """На HTTP-ошибку (502 от прокси, пока сервис перезапускается) браузер закрывает
    EventSource насовсем и сам больше не подключается — оверлей пересоздаёт соединение
    и по-прежнему реагирует на выкуп. Обычный обрыв сети (CONNECTING) браузер лечит сам:
    второго соединения поверх его попыток не плодим."""
    first = await overlay.evaluate("window.__esAll.length")
    # Обычный обрыв: браузер переподключается сам — ждём дольше первой паузы пересоздания.
    await overlay.evaluate(
        "(() => { const es = window.__es; es.readyState = EventSource.CONNECTING; es.onerror(); })()"
    )
    await overlay.wait_for_timeout(2_600)
    assert await overlay.evaluate("window.__esAll.length") == first

    await overlay.evaluate("(() => { const es = window.__es; es.readyState = EventSource.CLOSED; es.onerror(); })()")
    await overlay.wait_for_function(f"window.__esAll.length === {first + 1}", timeout=10_000)

    assert await overlay.evaluate("window.__esAll[0].readyState") == 2  # старое закрыто, а не брошено
    assert await overlay.evaluate("window.__es.url") == await overlay.evaluate("window.__esAll[0].url")

    await _redeem(overlay, REWARD_ID)
    await overlay.wait_for_timeout(2_000)

    assert await overlay.evaluate("window.__raf") > 10, "после переподключения выкуп должен запускать воду"
