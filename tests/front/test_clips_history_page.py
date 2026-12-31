"""Браузерный тест страницы истории клипов (/clips-history).

Реальная страница (рендер из мок-каталога) + реальный static/js/clips_history.js;
запросы /api перехватываются моками (helpers.mock_api) с записью — проверяем,
что фронт ходит ровно в GET /api/user/telegram/clips и что пагинация уходит
с курсором before_id. Ошибки консоли и внешние вызовы роняет фикстура front_page
(хосты превью clips-media-assets[2].twitch.tv заглушены в conftest.STUBBED_HOSTS)."""

from playwright.async_api import Page, Route

from config import settings
from tests.front.api_mocks import CLIPS_HISTORY
from tests.front.helpers import APICall, expect_console_error, mock_api

CLIPS_API = "/api/user/telegram/clips"


async def _open(
    page: Page,
    server_url: str,
    path: str = "/clips-history",
    overrides: dict | None = None,
) -> list[APICall]:
    calls = await mock_api(page, server_url, overrides)
    await page.goto(server_url.rstrip("/") + path)
    await page.wait_for_load_state("load")
    # «Загрузка…» гасится и в успехе, и в ошибке — ждём именно конца загрузки,
    # а строки/заглушку проверяет сам тест.
    await page.wait_for_function("document.getElementById('clipsLoading').hidden", timeout=10_000)
    return calls


async def test_rows_render(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)
    await page.wait_for_selector("#clipsTableBody tr", timeout=10_000)

    assert [c.path for c in calls] == [CLIPS_API]
    assert await page.locator("#clipsTableBody tr").count() == len(CLIPS_HISTORY["items"])
    assert await page.locator("#clipsLoading").is_hidden()
    assert await page.locator("#clipsEmpty").is_hidden()
    # next_cursor из мока непустой — кнопка «Показать ещё» видна.
    assert await page.locator("#clipsMore").is_visible()

    rows = page.locator("#clipsTableBody tr")

    # Успешный клип: название — ссылка на Twitch, превью подставлено, дата
    # «Загружено в Telegram» — ссылка на пост, бейдж «Загружено».
    first = rows.nth(0)
    title_link = first.locator("td:nth-child(2) a")
    assert (await title_link.get_attribute("href")) == CLIPS_HISTORY["items"][0]["url"]
    assert (await title_link.get_attribute("target")) == "_blank"
    assert "Эпичный клатч" in (await title_link.text_content() or "")
    img = first.locator("img.clips-preview")
    assert (await img.get_attribute("src")) == CLIPS_HISTORY["items"][0]["thumbnail_url"]
    assert (await img.get_attribute("referrerpolicy")) == "no-referrer"
    uploaded_link = first.locator("td:nth-child(5) a")
    assert (await uploaded_link.get_attribute("href")) == CLIPS_HISTORY["items"][0]["message_link"]
    # Дата рендерится в локальной таймзоне браузера — проверяем год (18:31 UTC
    # даёт 14-е или 15-е в зависимости от сдвига, но не месяц и не год).
    uploaded_text = await uploaded_link.text_content() or ""
    assert "26" in uploaded_text
    assert ":" in uploaded_text
    assert "SomeCreator" in (await first.locator("td:nth-child(3)").text_content() or "")
    badge = first.locator(".clips-type-badge")
    assert "success" in (await badge.get_attribute("class") or "")
    assert (await badge.text_content()) == "Загружено"

    # Highlight: тихая подпись «Яркий момент» под названием; стату sent — бейдж
    # «Отправляется…», превью и ссылки на пост нет (заглушка-плашка).
    highlight = rows.nth(1)
    assert "Яркий момент" in (await highlight.locator("td:nth-child(2)").text_content() or "")
    assert (await highlight.locator(".clips-type-badge").text_content()) == "Отправляется…"
    assert await highlight.locator("img.clips-preview").count() == 0
    assert await highlight.locator(".clips-preview-placeholder").count() == 1
    assert "—" in (await highlight.locator("td:nth-child(5)").text_content() or "")

    # Провал: бейдж «Не доставлено», текст ошибки под бейджем (целиком) и в title.
    failed = rows.nth(2)
    failed_badge = failed.locator(".clips-type-badge")
    assert "failed" in (await failed_badge.get_attribute("class") or "")
    assert (await failed_badge.text_content()) == "Не доставлено"
    error = CLIPS_HISTORY["items"][2]["error"]
    details = failed.locator(".clips-status-details")
    assert (await details.get_attribute("title")) == error
    assert error in (await details.text_content() or "")

    # Очередь: бейдж «В очереди», «Попытка 3» и «Повтор: …» под бейджем.
    pending = rows.nth(3)
    assert (await pending.locator(".clips-type-badge").text_content()) == "В очереди"
    details = pending.locator(".clips-status-details")
    assert await details.count() == 2
    assert "Попытка 3" in (await details.nth(0).text_content() or "")
    assert "Повтор:" in (await details.nth(1).text_content() or "")


async def test_show_more_sends_before_id(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)
    calls.clear()

    await page.locator("#clipsMore").click()
    await page.wait_for_function(
        "document.querySelectorAll('#clipsTableBody tr').length === 8",  # мок отдаёт ту же страницу
        timeout=10_000,
    )

    clip_calls = [c for c in calls if c.path == CLIPS_API]
    assert len(clip_calls) == 1
    assert "before_id=38" in clip_calls[0].query
    assert "limit=30" in clip_calls[0].query


async def test_empty_history_shows_placeholder(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await _open(
        page,
        front_server_url,
        overrides={("GET", CLIPS_API): (200, {"items": [], "next_cursor": None})},
    )
    await page.wait_for_function(
        "!document.getElementById('clipsEmpty').hidden && document.getElementById('clipsEmpty').textContent.includes('Клипов пока нет')",
        timeout=10_000,
    )

    assert await page.locator("#clipsEmpty").is_visible()
    assert "Клипов пока нет" in (await page.locator("#clipsEmpty").text_content() or "")
    assert await page.locator("#clipsTableBody tr").count() == 0
    assert await page.locator("#clipsMore").is_hidden()


async def test_api_failure_shows_error_state(front_page: Page, front_server_url: str) -> None:
    page = front_page
    expect_console_error(page, "500")
    await mock_api(page, front_server_url, {("GET", CLIPS_API): (500, {"title": "Ошибка", "message": "мок"})})
    await page.goto(front_server_url.rstrip("/") + "/clips-history")
    await page.wait_for_load_state("load")
    await page.wait_for_function("document.getElementById('clipsEmpty').textContent.includes('Не удалось')")

    assert await page.locator("#clipsEmpty").is_visible()
    assert "Не удалось загрузить историю." in (await page.locator("#clipsEmpty").text_content() or "")


async def test_next_page_failure_keeps_rows_and_offers_retry(front_page: Page, front_server_url: str) -> None:
    """Ошибка следующей страницы не подменяет уже загруженное: строки остаются на месте,
    ошибка — отдельным блоком, «Показать ещё» повторяет запрос с тем же курсором."""
    page = front_page
    expect_console_error(page, "500")
    await mock_api(page, front_server_url)
    failed_once = {"done": False}

    async def fail_first_next_page(route: Route) -> None:
        # Зарегистрирован после mock_api — разбирает запросы истории первым.
        if "before_id=" in route.request.url and not failed_once["done"]:
            failed_once["done"] = True
            await route.fulfill(status=500, content_type="application/json", body="{}")
            return
        await route.fallback()

    await page.route(f"{front_server_url.rstrip('/')}{CLIPS_API}*", fail_first_next_page)
    await page.goto(front_server_url.rstrip("/") + "/clips-history")
    await page.wait_for_load_state("load")
    await page.wait_for_selector("#clipsTableBody tr", timeout=10_000)

    await page.locator("#clipsMore").click()
    await page.wait_for_function("!document.getElementById('clipsError').hidden", timeout=10_000)

    assert await page.locator("#clipsTableBody tr").count() == len(CLIPS_HISTORY["items"])
    assert await page.locator("#clipsTable").is_visible()
    assert await page.locator("#clipsEmpty").is_hidden()
    assert await page.locator("#clipsMore").is_visible()
    assert "Не удалось загрузить следующую страницу" in (await page.locator("#clipsError").text_content() or "")

    # Повтор тем же курсором: страница (мок отдаёт ту же) догружается, ошибка гаснет.
    # Клик событием: с блоком ошибки кнопка уходит под прилипающий футер страницы,
    # и координатный клик браузера попадает в футер (вёрстка сайта, не история).
    await page.locator("#clipsMore").dispatch_event("click")
    await page.wait_for_function(
        "document.querySelectorAll('#clipsTableBody tr').length === 8 && document.getElementById('clipsError').hidden",
        timeout=10_000,
    )


async def test_subscribe_note_only_without_subscription(front_page: Page, front_server_url: str) -> None:
    """История открыта всем авторизованным; без флага «Подписан» над таблицей — то же предложение
    подписки, что в панели (иначе непонятно, почему записи не появляются). Подписчику пометки нет."""
    page = front_page
    calls = await _open(
        page,
        front_server_url,
        "/clips-history-locked",
        {("GET", CLIPS_API): (200, {"items": [], "next_cursor": None})},
    )

    badge = page.locator("a.boosty-lock-badge")
    assert await badge.is_visible()
    assert (await badge.text_content() or "").strip() == "функционал доступен при подписке на бусти"
    assert await badge.get_attribute("href") == settings.boosty.subscribe_url
    assert await badge.get_attribute("target") == "_blank"
    # Над таблицей: бейдж кончается раньше, чем начинается легенда статусов.
    assert await badge.evaluate(
        "el => el.getBoundingClientRect().bottom <= document.querySelector('.clips-legend').getBoundingClientRect().top"
    )
    # Пометка истории не мешает: пустая — с пустым состоянием, API вызван один раз.
    assert [c.path for c in calls] == [CLIPS_API]
    assert await page.locator("#clipsEmpty").is_visible()

    await _open(page, front_server_url, "/clips-history")
    assert await page.locator("a.boosty-lock-badge").count() == 0
    assert await page.locator("#clipsTableBody tr").count() == len(CLIPS_HISTORY["items"])
