"""Карточка «Звёздочка» в /panel/overlays: плитки фигур и свёрнутая галерея своих картинок
(static/js/panel.js, docs/overlays.md). Плитки галереи — те же radio ``data-param="image"``, что и
фигуры: выбор попадает в ссылку общим сборщиком. Загрузка и удаление — /api/user/overlay/star-images."""

import json

from playwright.async_api import Page, Route

from tests.front import api_mocks
from tests.front.helpers import APICall, expect_console_error
from tests.front.test_panel_page import STAR_CARD, _open

BOOSTER_PAGE = "/panel/overlays-star-images"
LAPSED_PAGE = "/panel/overlays-star-images-lapsed"
FULL_PAGE = "/panel/overlays-star-images-full"
UPLOAD_API = "/api/user/overlay/star-images"
FIRST, SECOND = api_mocks.STAR_IMAGE_IDS[:2]
UPLOADED = api_mocks.STAR_IMAGE_UPLOADED_ID
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 64


async def open_star_card(page: Page, server_url: str, path: str = BOOSTER_PAGE, overrides: dict | None = None):
    """Открывает страницу панели и раскрывает настройки карточки «Звёздочка»."""
    calls = await _open(page, server_url, path, overrides)
    card = page.locator(STAR_CARD)
    await card.locator(".overlay-toggle-settings").click()
    return calls, card


async def link_text(card) -> str:
    return (await card.locator(".overlay-link").text_content()) or ""


async def expand_gallery(card):
    gallery = card.locator(".star-gallery")
    await gallery.locator(".star-gallery-toggle").click()
    return gallery


async def wait_toast(page: Page, selector: str) -> str:
    await page.wait_for_selector(selector)
    return (await page.locator(f"{selector} .notification-body").text_content()) or ""


def uploads(calls: list[APICall]) -> list[APICall]:
    return [call for call in calls if call.method == "POST" and call.path == UPLOAD_API]


def deletions(calls: list[APICall]) -> list[APICall]:
    return [call for call in calls if call.method == "DELETE" and call.path.startswith(UPLOAD_API)]


# ── Плитки фигур ─────────────────────────────────────────────────────────────


async def test_figure_tiles_set_image_param_and_hidden_gallery_for_non_boosters(
    front_page: Page, front_server_url: str
) -> None:
    page = front_page
    await open_star_card(page, front_server_url, "/panel/overlays")
    card = page.locator(STAR_CARD)

    # Дефолт — звёздочка; параметр один на фигуры и свои картинки.
    assert "image=star" in await link_text(card)
    assert await card.locator(".star-gallery").count() == 0
    assert "подписчиков на Boosty" in (await card.locator(".star-gallery-booster-hint").text_content() or "")

    await card.locator('label[for="star-figure-heart"]').click()
    text = await link_text(card)
    assert "image=heart" in text
    assert "image=star" not in text

    # Плитки — одна radio-группа: шарик снимает сердечко.
    await card.locator('label[for="star-figure-ball"]').click()
    assert "image=ball" in await link_text(card)
    assert "image=heart" not in await link_text(card)

    # Выбор переживает перезагрузку (localStorage).
    await page.reload()
    await page.wait_for_function("!!customElements.get('q0ui-switch')", timeout=15_000)
    card = page.locator(STAR_CARD)
    assert "image=ball" in await link_text(card)


async def test_boosty_subscription_link_is_brand_orange_in_both_themes(front_page: Page, front_server_url: str) -> None:
    """Ссылка на подписку в подписи не-бустера — фирменным оранжевым Boosty (``a.boosty-link``,
    docs/boosty.md): в светлой теме оттенок темнее ради контраста, в тёмной — светлее."""
    page = front_page
    await open_star_card(page, front_server_url, "/panel/overlays")
    link = page.locator(".star-gallery-booster-hint a")
    assert await link.get_attribute("class") == "boosty-link"

    for theme, color in (("light", "rgb(199, 67, 20)"), ("dark", "rgb(255, 122, 71)")):
        await page.evaluate("theme => document.documentElement.setAttribute('data-theme', theme)", theme)
        assert await link.evaluate("el => getComputedStyle(el).color") == color, theme


# ── Галерея: свёрнута и развёрнута ──────────────────────────────────────────


async def test_gallery_is_collapsed_until_expanded(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await open_star_card(page, front_server_url)
    card = page.locator(STAR_CARD)
    gallery = card.locator(".star-gallery")

    body = gallery.locator(".star-gallery-body")
    assert not await body.is_visible()
    assert await gallery.locator(".star-gallery-toggle").get_attribute("aria-expanded") == "false"
    # В свёрнутом виде — только текущая картинка; своя не выбрана.
    assert "не выбрана" in (await gallery.locator(".star-gallery-current").text_content() or "")

    await gallery.locator(".star-gallery-toggle").click()
    assert await body.is_visible()
    assert await gallery.locator(".star-gallery-toggle").get_attribute("aria-expanded") == "true"
    assert await gallery.locator(".star-gallery-item").count() == 3
    assert await gallery.locator(".star-gallery-delete").count() == 3
    assert await gallery.locator(".star-gallery-upload").is_visible()
    assert (await gallery.locator(".star-gallery-count").text_content()) == "3 / 10"
    # Превью — настоящие WebP с мини-сервера (как /files/star-images в проде); ленивая загрузка
    # стартует после разворачивания — ждём декода.
    natural_width = await gallery.locator(".star-gallery-item img").first.evaluate(
        "img => img.complete && img.naturalWidth ? img.naturalWidth : new Promise((resolve) => { img.onload = () => resolve(img.naturalWidth); })"
    )
    assert natural_width == 128


async def test_selected_image_goes_to_link_and_collapsed_preview(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await open_star_card(page, front_server_url)
    card = page.locator(STAR_CARD)
    gallery = await expand_gallery(card)

    await gallery.locator(f'input[value="{FIRST}"]').check()
    text = await link_text(card)
    assert f"image={FIRST}" in text
    assert "image=star" not in text

    # Свёрнутая галерея показывает выбранную картинку.
    await gallery.locator(".star-gallery-toggle").click()
    assert await gallery.locator(".star-gallery-current img").get_attribute("src") == f"/files/star-images/{FIRST}"

    # После перезагрузки выбор восстановлен из localStorage.
    await page.reload()
    await page.wait_for_function("!!customElements.get('q0ui-switch')", timeout=15_000)
    card = page.locator(STAR_CARD)
    assert f"image={FIRST}" in await link_text(card)
    assert await card.locator(f'.star-gallery input[value="{FIRST}"]').is_checked()


async def test_switching_back_to_figure_clears_collapsed_preview(front_page: Page, front_server_url: str) -> None:
    """Возврат к встроенной фигуре убирает превью своей картинки из свёрнутой строки: плитки фигур
    лежат вне галереи, поэтому change слушается на карточке, а не на галерее."""
    page = front_page
    await open_star_card(page, front_server_url)
    card = page.locator(STAR_CARD)
    gallery = await expand_gallery(card)

    await gallery.locator(f'input[value="{FIRST}"]').check()
    assert await gallery.locator(".star-gallery-current img").count() == 1

    await card.locator('label[for="star-figure-ball"]').click()

    assert "image=ball" in await link_text(card)
    assert await gallery.locator(".star-gallery-current img").count() == 0
    assert "не выбрана" in (await gallery.locator(".star-gallery-current").text_content() or "")


async def test_upload_tile_is_hidden_at_limit(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await open_star_card(page, front_server_url, FULL_PAGE)
    card = page.locator(STAR_CARD)
    gallery = await expand_gallery(card)

    assert await gallery.locator(".star-gallery-item").count() == 10
    assert not await gallery.locator(".star-gallery-upload").is_visible()
    assert (await gallery.locator(".star-gallery-count").text_content()) == "10 / 10"


# ── Загрузка ─────────────────────────────────────────────────────────────────


async def test_upload_sends_multipart_and_selects_new_image(front_page: Page, front_server_url: str) -> None:
    page = front_page
    bodies: list[bytes | None] = []
    content_types: list[str | None] = []

    async def capture(route: Route) -> None:
        # helpers.mock_api не разбирает бинарные тела — multipart перехватываем сами.
        bodies.append(route.request.post_data_buffer)
        content_types.append(route.request.headers.get("content-type"))
        await route.fulfill(status=201, content_type="application/json", body=json.dumps({"id": UPLOADED}))

    _, card = await open_star_card(page, front_server_url)
    # Точный маршрут регистрируется ПОСЛЕ mock_api из _open: срабатывает раньше общего /api/**.
    await page.route(f"{front_server_url.rstrip('/')}{UPLOAD_API}", capture)
    gallery = await expand_gallery(card)

    await gallery.locator(".star-gallery-file").set_input_files(
        {"name": "star.png", "mimeType": "image/png", "buffer": PNG_BYTES}
    )

    new_item = gallery.locator(f'.star-gallery-item[data-image-id="{UPLOADED}"]')
    await new_item.wait_for(state="visible")
    assert f"image={UPLOADED}" in await link_text(card)  # новая картинка выбирается сама
    assert await new_item.locator("input").is_checked()
    assert (await gallery.locator(".star-gallery-count").text_content()) == "4 / 10"
    assert "загружена" in await wait_toast(page, ".notification")
    assert len(bodies) == 1
    assert (content_types[0] or "").startswith("multipart/form-data")
    assert b'name="file"' in (bodies[0] or b"")
    assert PNG_BYTES in (bodies[0] or b"")


async def test_upload_error_keeps_gallery_and_shows_reason(front_page: Page, front_server_url: str) -> None:
    page = front_page
    reason = "Хранится не больше 10 картинок — сначала удалите лишнюю."
    expect_console_error(page, "409")
    calls, card = await open_star_card(
        page, front_server_url, overrides={("POST", UPLOAD_API): (409, {"detail": reason})}
    )
    gallery = await expand_gallery(card)

    await gallery.locator(".star-gallery-file").set_input_files(
        {"name": "star.png", "mimeType": "image/png", "buffer": PNG_BYTES}
    )

    assert reason in await wait_toast(page, ".notification.error")
    assert len(uploads(calls)) == 1
    assert await gallery.locator(".star-gallery-item").count() == 3
    assert "image=star" in await link_text(card)


async def test_oversized_file_is_refused_without_request(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls, card = await open_star_card(page, front_server_url)
    gallery = await expand_gallery(card)

    await gallery.locator(".star-gallery-file").set_input_files(
        {"name": "big.png", "mimeType": "image/png", "buffer": b"x" * (5 * 1024 * 1024 + 1)}
    )

    assert "слишком большой" in await wait_toast(page, ".notification.error")
    assert uploads(calls) == []


# ── Удаление ─────────────────────────────────────────────────────────────────


async def test_delete_removes_tile_and_falls_back_to_star(front_page: Page, front_server_url: str) -> None:
    page = front_page
    page.on("dialog", lambda dialog: dialog.accept())  # confirm() при удалении
    calls, card = await open_star_card(page, front_server_url)
    gallery = await expand_gallery(card)
    await gallery.locator(f'input[value="{FIRST}"]').check()

    await gallery.locator(f'.star-gallery-item[data-image-id="{FIRST}"] .star-gallery-delete').click()
    await gallery.locator(f'.star-gallery-item[data-image-id="{FIRST}"]').wait_for(state="detached")

    assert [call.path for call in deletions(calls)] == [f"{UPLOAD_API}/{FIRST}"]
    assert await gallery.locator(".star-gallery-item").count() == 2
    assert (await gallery.locator(".star-gallery-count").text_content()) == "2 / 10"
    # Удалённая была выбрана — карточка возвращается к звёздочке.
    assert "image=star" in await link_text(card)
    assert f"image={FIRST}" not in await link_text(card)
    assert "не выбрана" in (await gallery.locator(".star-gallery-current").text_content() or "")


async def test_delete_cancelled_keeps_image(front_page: Page, front_server_url: str) -> None:
    page = front_page
    page.on("dialog", lambda dialog: dialog.dismiss())
    calls, card = await open_star_card(page, front_server_url)
    gallery = await expand_gallery(card)

    await gallery.locator(".star-gallery-item").first.locator(".star-gallery-delete").click()

    assert deletions(calls) == []
    assert await gallery.locator(".star-gallery-item").count() == 3


async def test_lapsed_booster_can_only_delete(front_page: Page, front_server_url: str) -> None:
    """После окончания подписки свои картинки не выбрать и не загрузить, но удалить — можно."""
    page = front_page
    page.on("dialog", lambda dialog: dialog.accept())
    requested: list[str] = []
    page.on("request", lambda request: requested.append(request.url))
    calls, card = await open_star_card(page, front_server_url, LAPSED_PAGE)
    gallery = await expand_gallery(card)

    assert "Подписка Boosty закончилась" in (await gallery.locator(".star-gallery-hint").text_content() or "")
    assert await gallery.locator('input[data-param="image"]').count() == 0
    assert await gallery.locator(".star-gallery-upload").count() == 0
    assert "image=star" in await link_text(card)
    # Без «Подписан» файл не отдаётся (404) — превью не запрашиваем, вместо картинки заглушка.
    assert await gallery.locator(".star-gallery-item").count() == 2
    assert await gallery.locator("img").count() == 0
    assert await gallery.locator(".star-gallery-unavailable").count() == 2
    assert not [url for url in requested if "/files/star-images/" in url]

    await gallery.locator(".star-gallery-item").first.locator(".star-gallery-delete").click()
    await page.wait_for_function("document.querySelectorAll('.star-gallery-item').length === 1")

    assert len(deletions(calls)) == 1
