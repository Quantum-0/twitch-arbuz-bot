"""Браузерные тесты страниц трусов.

Коллекция /pants/collection/<чаттер> (данные — мок /api/pants/collection/<login>),
заглушка 404 для незнакомого логина, «Лучшие коллекционеры» и ссылки на коллекции
на /pants и на странице канала, SVG-генератор PantsArt (витрина
tests/front/static/pants-art.html). Ошибки консоли и внешние вызовы роняет фикстура front_page."""

import pytest
from playwright.async_api import Page, Route

from tests.front import api_mocks
from tests.front.helpers import APICall, mock_api

COLLECTION_PATH = "/pants/collection/mock_chatter"
COLLECTION_API = "/api/pants/collection/mock_chatter"
NOT_FOUND_PATH = "/pants/collection/nobody"

# Крой × фасон × цвет реестра utils/pants.py (как в витрине pants-art.html)
ALL_KINDS = 14 * 15 * 4
SHOWCASE_EXTRA = 14 + 15 + 4  # строки «цвета», «фасоны», «крой» над полным списком


async def _open(page: Page, server_url: str, path: str, overrides: dict | None = None) -> list[APICall]:
    calls = await mock_api(page, server_url, overrides=overrides)
    await page.goto(server_url.rstrip("/") + path)
    await page.wait_for_load_state("load")
    return calls


def _squash(rows: list[str]) -> list[str]:
    return [" ".join(row.split()) for row in rows]


async def test_collection_page_renders(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, COLLECTION_PATH)
    await page.wait_for_selector("#pantsCollectionGrid .pants-tile")

    data = api_mocks.PANTS_COLLECTION
    assert [call.path for call in calls] == [COLLECTION_API]
    # Четыре показателя — карточки «число + подпись» одним рядом под шапкой
    stats = page.locator(".pants-stats .pants-stat")
    assert await stats.evaluate_all(
        "els => els.map((el) => [el.querySelector('.pants-big-number').id, el.innerText])"
    ) == [
        ["pantsCollectionTotal", f"{data['total']}\nпар трусов добыто за всё время"],
        ["pantsCollectionKinds", f"{data['unique_kinds']}\nуникальных видов трусов"],
        ["pantsCollectionViewers", f"{data['unique_targets']}\nуникальных зрителей, у которых стащены трусы"],
        ["pantsCollectionStreamers", f"{data['streamers_pants']}\nпар трусов стримеров забрано на их каналах"],
    ]

    # По плитке на каждый уникальный вид: SVG из int-кодов, подпись — «вид — N шт.»
    tiles = page.locator("#pantsCollectionGrid .pants-tile")
    assert await tiles.count() == len(data["kinds"])
    assert await page.locator("#pantsCollectionGrid svg").count() == len(data["kinds"])
    assert await tiles.evaluate_all("els => els.map((el) => el.getAttribute('title'))") == [
        f"{kind['title']} — {kind['count']} шт." for kind in data["kinds"]
    ]
    assert await page.locator("#pantsCollectionEmpty").is_hidden()

    # Без значка луны у счётчика — владельцу он не нужен
    assert _squash(await page.locator("#pantsCollectionStolen tbody tr").all_inner_texts()) == [
        "1. mock_streamer 12",
        "2. second_channel 8",
    ]
    # Правая таблица — у кого чаще всего стащено; имя ведёт в коллекцию жертвы
    assert _squash(await page.locator("#pantsCollectionTargets tbody tr").all_inner_texts()) == [
        "1. VictimOne 6",
        "2. VictimTwo 2",
    ]
    assert await page.locator("#pantsCollectionTargets a").evaluate_all(
        "els => els.map((el) => el.getAttribute('href'))"
    ) == ["/pants/collection/victim1", "/pants/collection/victim2"]
    assert await page.locator("#pantsCollectionStolen a").evaluate_all(
        "els => els.map((el) => el.getAttribute('href'))"
    ) == ["/pants/mock_streamer", "/pants/second_channel"]

    # Настоящая ссылка (не onclick с логином внутри JS-строки): средний клик и контекстное меню работают
    button = page.locator("a.twitch-login-button")
    assert "Перейти на твич" in (await button.inner_text()).strip()
    assert await button.get_attribute("href") == "https://twitch.tv/mock_chatter"
    assert await button.get_attribute("target") == "_blank"
    rel = await button.get_attribute("rel")
    assert rel is not None
    assert "noopener" in rel
    # Глобальные a:link/a:visited перебивали бы цвет класса — текст остаётся белым
    assert await button.evaluate("el => getComputedStyle(el).color") == "rgb(255, 255, 255)"
    assert await page.locator(".pants-back-link").get_attribute("href") == "/pants"


BIG_NUMBERS = {
    **api_mocks.PANTS_COLLECTION,
    "total": 12345,
    "unique_kinds": 840,
    "unique_targets": 1234,
    "streamers_pants": 987,
}


@pytest.mark.parametrize(("width", "rows"), [(1280, 1), (800, 2), (375, 2)])
async def test_collection_stats_are_one_row_at_top(
    front_page: Page, front_server_url: str, width: int, rows: int
) -> None:
    """Все четыре показателя — один ряд под шапкой, выше таблиц и сетки (по
    отдельности — число вверху, три подписи под таблицами — выглядело некрасиво).
    На узких экранах ряд сворачивается в 2×2; числа не вылезают за карточки."""
    page = front_page
    await page.set_viewport_size({"width": width, "height": 900})
    await _open(page, front_server_url, COLLECTION_PATH, {("GET", COLLECTION_API): (200, BIG_NUMBERS)})
    await page.wait_for_selector("#pantsCollectionGrid .pants-tile")

    geometry = await page.evaluate(
        """() => {
            const rect = (el) => {
                const b = el.getBoundingClientRect();
                return {top: Math.round(b.top), bottom: Math.round(b.bottom), left: Math.round(b.left), right: Math.round(b.right)};
            };
            const cards = [...document.querySelectorAll(".pants-stats .pants-stat")];
            return {
                cards: cards.map((card) => ({card: rect(card), number: rect(card.querySelector(".pants-big-number"))})),
                stats: rect(document.querySelector(".pants-stats")),
                page: rect(document.querySelector(".pants-page")),
                tops: rect(document.querySelector(".pants-tops-grid")),
                grid: rect(document.querySelector("#pantsCollectionGrid")),
            };
        }"""
    )

    tops = [item["card"]["top"] for item in geometry["cards"]]
    lefts = [item["card"]["left"] for item in geometry["cards"]]
    assert len(set(tops)) == rows
    if rows == 1:
        assert lefts == sorted(set(lefts))
    else:
        assert tops[0] == tops[1] < tops[2] == tops[3]
        assert lefts[0] == lefts[2] < lefts[1] == lefts[3]
    for item in geometry["cards"]:
        assert item["card"]["left"] <= item["number"]["left"], item
        assert item["number"]["right"] <= item["card"]["right"], item

    assert geometry["stats"]["left"] >= geometry["page"]["left"]
    assert geometry["stats"]["right"] <= geometry["page"]["right"]
    assert geometry["stats"]["bottom"] <= geometry["tops"]["top"] < geometry["grid"]["top"]


@pytest.mark.parametrize("path", [COLLECTION_PATH, NOT_FOUND_PATH])
@pytest.mark.parametrize("width", [1280, 800, 375])
async def test_back_link_is_first_and_below_header(
    front_page: Page, front_server_url: str, width: int, path: str
) -> None:
    """Ссылка «← Глобальный рейтинг трусов» — первый элемент страницы коллекции
    (и её заглушки 404) и не заезжает под фиксированный хедер: у хедера аватар,
    он выше, чем отступ .container."""
    page = front_page
    await page.set_viewport_size({"width": width, "height": 900})
    await _open(page, front_server_url, path)
    await page.wait_for_selector(".pants-back-link")

    geometry = await page.evaluate(
        """() => {
            const header = document.querySelector("header").getBoundingClientRect();
            const link = document.querySelector(".pants-back-link").getBoundingClientRect();
            const pantsPage = document.querySelector(".pants-page");
            return {
                headerBottom: header.bottom,
                linkTop: link.top,
                isFirstChild: document.querySelector(".container").firstElementChild === pantsPage
                    && pantsPage.firstElementChild.classList.contains("pants-back-link"),
            };
        }"""
    )

    assert geometry["isFirstChild"]
    assert geometry["linkTop"] >= geometry["headerBottom"] + 8


async def test_collection_page_empty(front_page: Page, front_server_url: str) -> None:
    page = front_page
    empty = {
        **api_mocks.PANTS_COLLECTION,
        "total": 0,
        "unique_kinds": 0,
        "unique_targets": 0,
        "streamers_pants": 0,
        "channels_stolen": [],
        "targets": [],
        "kinds": [],
    }
    await _open(page, front_server_url, COLLECTION_PATH, {("GET", COLLECTION_API): (200, empty)})
    await page.wait_for_selector("#pantsCollectionEmpty:not([hidden])")

    assert (await page.locator("#pantsCollectionTotal").inner_text()).strip() == "0"
    assert (await page.locator("#pantsCollectionKinds").inner_text()).strip() == "0"
    assert (await page.locator("#pantsCollectionViewers").inner_text()).strip() == "0"
    assert (await page.locator("#pantsCollectionStreamers").inner_text()).strip() == "0"
    assert await page.locator("#pantsCollectionGrid .pants-tile").count() == 0
    assert await page.locator("#pantsCollectionStolen .pants-empty").inner_text() == "Пока пусто"
    assert await page.locator("#pantsCollectionTargets .pants-empty").inner_text() == "Пока пусто"


async def test_collection_page_api_failure(front_page: Page, front_server_url: str) -> None:
    """Бэкенд отдал не JSON (упал прокси и т.п.): заглушки вместо вечного «…».
    Статус 5xx браузер пишет в console.error — фикстура роняет тест, поэтому
    подменяем ответ невалидным JSON с кодом 200."""
    page = front_page
    await _open(page, front_server_url, COLLECTION_PATH)

    async def broken_json(route: Route) -> None:
        await route.fulfill(status=200, content_type="application/json", body="<html>backend is down</html>")

    await page.route(f"{front_server_url.rstrip('/')}{COLLECTION_API}", broken_json)
    await page.reload()
    await page.wait_for_selector("#pantsCollectionEmpty:not([hidden])")

    assert (await page.locator("#pantsCollectionTotal").inner_text()).strip() == "?"
    for number_id in ("pantsCollectionKinds", "pantsCollectionViewers", "pantsCollectionStreamers"):
        assert (await page.locator(f"#{number_id}").inner_text()).strip() == "?"
    assert "Не удалось загрузить" in (await page.locator("#pantsCollectionStolen").inner_text())
    assert "Не удалось загрузить" in (await page.locator("#pantsCollectionTargets").inner_text())


async def test_global_page_collectors_and_collection_links(front_page: Page, front_server_url: str) -> None:
    """«Лучшие коллекционеры» и имена в топах /pants ведут на /pants/collection/<login>."""
    page = front_page
    calls = await _open(page, front_server_url, "/pants")
    await page.wait_for_selector("#pantsCollectorsTable:not([hidden])")
    await page.wait_for_selector("#pantsTopStolen tbody tr")

    assert "/api/pants/global/collectors" in {call.path for call in calls}
    assert _squash(await page.locator("#pantsCollectorsBody tr").all_inner_texts()) == [
        "1. ThiefOne 37",
        "2. ThiefTwo 21",
    ]
    assert await page.locator("#pantsCollectorsBody a").evaluate_all(
        "els => els.map((el) => el.getAttribute('href'))"
    ) == ["/pants/collection/thief1", "/pants/collection/thief2"]

    top_links = await page.locator("#pantsTopStolen a, #pantsTopLost a").evaluate_all(
        "els => els.map((el) => el.getAttribute('href'))"
    )
    assert set(top_links) == {"/pants/collection/thief1", "/pants/collection/thief2"}
    assert await page.locator('#pantsMeSection a[href="/pants/collection"]').count() == 1


@pytest.mark.parametrize("path", [COLLECTION_PATH, "/pants"])
async def test_big_numbers_are_readable_in_both_themes(front_page: Page, front_server_url: str, path: str) -> None:
    """Решение владельца: в светлой теме большие числа — тёмный янтарный без свечения
    (бледное золото давало контраст ≈1.4:1), в тёмной — светящееся золото как раньше."""
    page = front_page
    await _open(page, front_server_url, path)
    number = page.locator("#pantsCollectionTotal" if path == COLLECTION_PATH else "#pantsBigNumber")
    await number.wait_for(state="visible")

    light = await number.evaluate("el => [getComputedStyle(el).color, getComputedStyle(el).textShadow]")
    assert light == ["rgb(168, 106, 0)", "none"]

    await page.evaluate("document.documentElement.setAttribute('data-theme', 'dark')")
    dark = await number.evaluate("el => [getComputedStyle(el).color, getComputedStyle(el).textShadow]")
    assert dark[0] == "rgb(247, 200, 115)"
    assert dark[1] != "none"


async def test_my_collection_button_survives_me_channels_failure(front_page: Page, front_server_url: str) -> None:
    """Кнопка «Моя коллекция» не зависит от /me/channels: при его сбое прячутся
    только таблицы, кнопка остаётся (про код 200 вместо 5xx — test_collection_page_api_failure)."""
    page = front_page
    await _open(page, front_server_url, "/pants")

    async def broken_json(route: Route) -> None:
        await route.fulfill(status=200, content_type="application/json", body="<html>backend is down</html>")

    await page.route(f"{front_server_url.rstrip('/')}/api/pants/me/channels", broken_json)
    await page.reload()
    await page.wait_for_selector("#pantsMeTables", state="hidden")

    assert await page.locator('#pantsMeSection a[href="/pants/collection"]').is_visible()


async def test_channel_page_chatter_links_lead_to_collections(front_page: Page, front_server_url: str) -> None:
    """На странице канала имена чаттеров (топы, последние розыгрыши, мои кражи/потери)
    ведут на /pants/collection/<login>; на twitch ведёт только кнопка канала."""
    page = front_page
    await _open(page, front_server_url, "/pants/mock_streamer")
    await page.wait_for_selector("#pantsTopStolen tbody tr")
    await page.wait_for_selector("#pantsRecentTable:not([hidden]) tbody tr")
    await page.wait_for_selector("#pantsMeWon tbody tr")

    scopes = "#pantsTopStolen a, #pantsTopLost a, #pantsRecentTable a, #pantsMeWon a, #pantsMeLost a"
    links = await page.locator(scopes).evaluate_all("els => els.map((el) => el.getAttribute('href'))")

    assert links
    assert all(link.startswith("/pants/collection/") for link in links)
    assert {"/pants/collection/vasya", "/pants/collection/thief1"} <= set(links)
    assert await page.locator('.pants-page a[href^="https://twitch.tv"]').count() == 0


async def test_collection_404_page(front_page: Page, front_server_url: str) -> None:
    """Незнакомый логин: картинка по центру, извинение, большая кнопка на глобальный
    рейтинг и три случайных канала; на сам twitch ссылки нет."""
    page = front_page
    await _open(page, front_server_url, NOT_FOUND_PATH)
    art = page.locator(".pants-notfound__art")
    await art.wait_for(state="visible")

    assert "Простите, но такого пользователя нет :с" in (await page.locator(".pants-notfound__title").inner_text())
    src = await art.get_attribute("src")
    assert src is not None
    assert "pants_collection_404.webp" in src
    assert await art.evaluate("img => img.complete && img.naturalWidth") == 720
    assert await page.locator('a.pants-notfound__big[href="/pants"]').inner_text() == "Вся статистика по трусам"

    channels = page.locator(".pants-notfound__channel")
    assert await channels.evaluate_all("els => els.map((el) => el.getAttribute('href'))") == [
        "/pants/mock_streamer",
        "/pants/second_channel",
        "/pants/third_channel",
    ]
    assert await page.locator('.pants-page a[href^="https://twitch.tv"]').count() == 0


async def test_pants_art_renders_every_kind(front_page: Page, front_server_url: str) -> None:
    """Самопроверка витрины: все цвет × фасон × крой собираются в непустой SVG без
    конфликтов внутренних id (результат — window.__harnessDone)."""
    page = front_page
    await page.goto(front_server_url + "__front/pants-art.html?all=1")
    await page.wait_for_function("window.__harnessDone !== undefined")

    done = await page.evaluate("window.__harnessDone")

    assert done["total"] == ALL_KINDS + SHOWCASE_EXTRA
    assert done["failed"] == 0, "Витрина PantsArt:\n" + "\n".join(done["failedNames"])


async def test_pants_art_unknown_codes_do_not_crash(front_page: Page, front_server_url: str) -> None:
    """Вид добавили в реестр, но JS ещё не обновлён — серые трусы без узора, не падение."""
    page = front_page
    await page.goto(front_server_url + "blank")
    await page.add_script_tag(url=front_server_url + "static/js/pants_art.js")

    html = await page.evaluate("PantsArt.svg(99, 99, 99, 'x')")

    assert html.startswith("<svg")
    assert "<path" in html
    assert "undefined" not in html
    assert "NaN" not in html
