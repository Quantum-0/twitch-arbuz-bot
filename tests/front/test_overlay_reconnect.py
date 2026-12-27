"""Оверлеи ИИ-стикеров, TTS и Halloween в headless Chromium: SSE-соединение переживает
HTTP-ошибку (502 от прокси, пока сервис перезапускается), после которой браузер
закрывает EventSource насовсем (TWI-46).

EventSource подменён фиктивным классом (helpers.FAKE_EVENT_SOURCE). Страницы —
настоящие, из мок-каталога; модуль реконнекта — настоящий, с прод-паузами (первая
2 с). Сети нет: события и ошибки соединения вызываем вручную."""

import io
import json
import wave

import pytest_asyncio
from playwright.async_api import Page, Route

from tests.front import helpers
from tests.front.conftest import PNG_1PX

STICKER_ID = "11111111-1111-4111-8111-111111111111"
SENT_STICKER_ID = "22222222-2222-4222-8222-222222222222"

# Скрипты /overlay/halloween в порядке подключения: модуль реконнекта — раньше оверлея.
HALLOWEEN_SCRIPTS = ["js/sse-reconnect.js", "js/chat-listener.js", "js/halloween-overlay.js"]
# Индекс соединения канала twitch-events (первое на странице — чат из chat-listener.js).
BACKEND_FIRST = "window.__esAll.findIndex(es => es.url.endsWith('/twitch-events'))"
BACKEND_LAST = "window.__esAll.findLastIndex(es => es.url.endsWith('/twitch-events'))"


def _silent_wav() -> bytes:
    """100 мс тишины: валидный аудиоответ, который Chromium декодирует без ошибок консоли."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b"\x00\x00" * 800)
    return buf.getvalue()


# ── ИИ-стикеры (/overlay/ai-sticker) ───────────────────────────────────────────────


@pytest_asyncio.fixture(loop_scope="session")
async def ai_sticker(front_page: Page, front_server_url: str) -> tuple[Page, list[helpers.APICall]]:
    """Догоняющий опрос всегда находит неотображённый стикер; картинка стикера — заглушка."""
    await front_page.add_init_script(helpers.FAKE_EVENT_SOURCE)
    calls = await helpers.mock_api(
        front_page,
        front_server_url,
        overrides={("GET", "/api/user/not-shown-sticker-id"): (200, {"id": STICKER_ID})},
    )

    async def serve_sticker(route: Route) -> None:
        await route.fulfill(status=200, content_type="image/png", body=PNG_1PX)

    await front_page.route("**/files/ai-gen-stickers/**", serve_sticker)
    await front_page.goto(front_server_url + "overlay/ai-sticker")
    await front_page.wait_for_function("window.__esAll.length === 1")
    return front_page, calls


async def test_ai_sticker_overlay_connects_without_key_in_link(
    ai_sticker: tuple[Page, list[helpers.APICall]], front_server_url: str
) -> None:
    """Ссылка оверлея в OBS заведена без ключа доступа — реконнект его не требует."""
    page, _calls = ai_sticker

    assert await helpers.sse_urls(page) == [f"{front_server_url}sse/42/ai-sticker"]


async def test_ai_sticker_overlay_reconnects_after_browser_gives_up(
    ai_sticker: tuple[Page, list[helpers.APICall]], front_server_url: str
) -> None:
    """На HTTP-ошибку браузер закрывает EventSource насовсем — оверлей пересоздаёт
    соединение и догоняет пропущенный стикер. Обычный обрыв сети (CONNECTING) браузер
    лечит сам: второго соединения поверх его попыток не плодим."""
    page, calls = ai_sticker
    url = f"{front_server_url}sse/42/ai-sticker"

    # Обычный обрыв: браузер переподключается сам — ждём дольше первой паузы пересоздания.
    await helpers.fire_sse_error(page, 0, helpers.SSE_CONNECTING)
    await page.wait_for_timeout(2_600)
    assert await helpers.sse_urls(page) == [url]

    await helpers.fire_sse_error(page, 0, helpers.SSE_CLOSED)
    await page.wait_for_function("window.__esAll.length === 2", timeout=10_000)

    assert await helpers.sse_closed(page) == [True, False]  # старое закрыто, а не брошено
    assert await helpers.sse_urls(page) == [url] * 2

    # После переподключения — догоняющий опрос: стикер, сгенерированный в окно разрыва, показан.
    await page.evaluate("window.__esAll[1].onopen()")
    await page.wait_for_function("document.querySelector('img.sprite') !== null")

    assert ("GET", "/api/user/not-shown-sticker-id") in [(call.method, call.path) for call in calls]
    assert STICKER_ID in await page.evaluate("document.querySelector('img.sprite').src")


async def test_ai_sticker_overlay_shows_sticker_sent_after_reconnect(
    ai_sticker: tuple[Page, list[helpers.APICall]], front_server_url: str
) -> None:
    page, _calls = ai_sticker

    await helpers.fire_sse_error(page, 0, helpers.SSE_CLOSED)
    await page.wait_for_function("window.__esAll.length === 2", timeout=10_000)
    await page.evaluate(
        "data => window.__esAll[1].onmessage({ data })", json.dumps({"sticker_file_id": SENT_STICKER_ID})
    )
    await page.wait_for_function("document.querySelector('img.sprite') !== null")

    assert SENT_STICKER_ID in await page.evaluate("document.querySelector('img.sprite').src")
    assert (await helpers.sse_urls(page))[1] == f"{front_server_url}sse/42/ai-sticker"


# ── TTS (/overlay/tts) ────────────────────────────────────────────────────────────


@pytest_asyncio.fixture(loop_scope="session")
async def tts(front_page: Page, front_server_url: str) -> tuple[Page, list[str]]:
    """Страница «в OBS»: виджет стартует сразу, как на включённой сцене. Синтез отвечает
    отрезком тишины — по запросу к нему видно, что озвучка пошла."""
    await front_page.add_init_script(helpers.FAKE_EVENT_SOURCE)
    # obsstudio с колбэком включения сцены: вызываем сразу и сохраняем, чтобы «включить» ещё раз.
    await front_page.add_init_script(
        "window.__sceneActive = []; window.obsstudio = { onActiveChange: (cb) => { window.__sceneActive.push(cb); cb(true); } };"
    )
    speech_bodies: list[str] = []

    async def serve_speech(route: Route) -> None:
        speech_bodies.append(route.request.post_data or "")
        await route.fulfill(status=200, content_type="audio/wav", body=_silent_wav())

    await front_page.route("**/overlay/tts/speech", serve_speech)
    await front_page.goto(front_server_url + "overlay/tts")
    await front_page.wait_for_function("window.__esAll.length === 1")
    return front_page, speech_bodies


async def test_tts_overlay_connects_when_scene_is_active(tts: tuple[Page, list[str]], front_server_url: str) -> None:
    page, speech_bodies = tts

    assert await helpers.sse_urls(page) == [f"{front_server_url}sse/42/tts"]
    assert await page.evaluate("document.getElementById('unlock').classList.contains('hidden')")
    assert speech_bodies == []


async def test_tts_overlay_reconnects_and_speaks_after_reconnect(
    tts: tuple[Page, list[str]], front_server_url: str
) -> None:
    """На HTTP-ошибку браузер закрывает EventSource насовсем — оверлей пересоздаёт
    соединение, и озвучка идёт уже по нему."""
    page, _speech_bodies = tts

    await helpers.fire_sse_error(page, 0, helpers.SSE_CLOSED)
    await page.wait_for_function("window.__esAll.length === 2", timeout=10_000)

    assert await helpers.sse_urls(page) == [f"{front_server_url}sse/42/tts"] * 2

    async with page.expect_request(lambda request: request.url.endswith("/overlay/tts/speech")) as requested:
        await page.evaluate(
            "window.__esAll[1].onmessage({ data: JSON.stringify({ text: 'привет', model: 'neco-arc' }) })"
        )

    request = await requested.value
    assert request.post_data is not None
    assert json.loads(request.post_data)["input"] == "привет"


async def test_tts_overlay_scene_reactivation_leaves_one_connection(
    tts: tuple[Page, list[str]], front_server_url: str
) -> None:
    """Повторное включение сцены стартует виджет заново: старое соединение закрыто вместе
    с его отложенным переподключением — иначе соединений становилось бы больше."""
    page, _speech_bodies = tts

    # Ошибка запланировала переподключение через 2 с; сцену включили в тот же тик — до таймера.
    await page.evaluate(
        "() => { const es = window.__esAll[0]; es.readyState = EventSource.CLOSED; es.onerror(); "
        "window.__sceneActive.forEach(cb => cb(true)); }"
    )
    await page.wait_for_function("window.__esAll.length === 2")
    await page.wait_for_timeout(2_600)

    assert await helpers.sse_closed(page) == [True, False]
    assert await helpers.sse_urls(page) == [f"{front_server_url}sse/42/tts"] * 2


# ── Halloween (/overlay/halloween) ────────────────────────────────────────────────


@pytest_asyncio.fixture(loop_scope="session")
async def halloween(front_page: Page, front_server_url: str) -> Page:
    """Чат (chat-listener.js) подключается сразу, оверлей — после загрузки картинок."""
    await front_page.add_init_script(helpers.FAKE_EVENT_SOURCE)
    await front_page.goto(front_server_url + "overlay/halloween")
    await front_page.wait_for_function(f"{BACKEND_FIRST} !== -1", timeout=15_000)
    return front_page


async def test_halloween_overlay_scripts_are_versioned(halloween: Page) -> None:
    """Скрипты — с ?v= из static_url: иначе OBS мог бы держать в кэше старый
    halloween-overlay.js без реконнекта."""
    srcs = await halloween.evaluate("[...document.scripts].map(s => s.src).filter(Boolean)")

    assert [src.split("?")[0].rsplit("/static/", 1)[1] for src in srcs] == HALLOWEEN_SCRIPTS
    assert all("?v=" in src for src in srcs)


async def test_halloween_overlay_reconnects_and_reacts_after_reconnect(halloween: Page) -> None:
    """На HTTP-ошибку браузер закрывает EventSource насовсем — оверлей пересоздаёт
    соединение канала twitch-events, и реакции на события работают."""
    # Оверлей строит ссылку относительно страницы, без базового адреса из шаблона.
    url = "/sse/42/twitch-events"
    first = await halloween.evaluate(BACKEND_FIRST)

    assert first == 1, "первое соединение страницы — чат"
    assert (await helpers.sse_urls(halloween))[first] == url

    await helpers.fire_sse_error(halloween, first, helpers.SSE_CLOSED)
    await halloween.wait_for_function(f"{BACKEND_LAST} !== {first}", timeout=10_000)

    assert await halloween.evaluate(f"window.__esAll[{first}].closed === true")
    last = await halloween.evaluate(BACKEND_LAST)
    assert await halloween.evaluate(f"window.__esAll[{last}].url") == url

    # Событие, как его шлёт сервер (services/eventsub/stream_events.py): новый фолловер.
    await halloween.evaluate(
        "i => window.__esAll[i].onmessage({ data: JSON.stringify({ type: 'follow', user: 'viewer' }) })", last
    )
    await halloween.wait_for_function("document.getElementById('ghost-name').textContent === 'viewer'")
