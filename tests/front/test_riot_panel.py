"""Фронт-тесты Riot-блока: категория команд в /panel/chatbot и привязка в /panel/other.

Браузерные сценарии — на мок-каталоге (аккаунт привязан, бета включена); состояние
«не привязан» и «вне беты» — на прямом рендере шаблона, потому что мини-сервер
отдаёт один фиксированный контекст на страницу."""

import asyncio
import json
from typing import Any

import pytest
from fastapi.templating import Jinja2Templates
from playwright.async_api import Page, Route

from config import settings
from tests.front import pages
from tests.front.helpers import APICall, expect_console_error, mock_api
from utils.template_globals import register_template_globals

RIOT_CATEGORY = "#cmd-category-riot"
RIOT_SWITCHES = [
    "enable_riot_rank",
    "enable_riot_tag",
    "enable_riot_match",
    "enable_riot_recent",
    "enable_riot_mains",
    "enable_riot_last",
    "enable_riot_party",
]


async def _open(page: Page, server_url: str, path: str, overrides: dict | None = None) -> list[APICall]:
    calls = await mock_api(page, server_url, overrides)
    await page.goto(server_url.rstrip("/") + path)
    await page.wait_for_function(
        "!!customElements.get('q0ui-switch') || !document.querySelector('q0ui-switch')",
        timeout=15_000,
    )
    await page.wait_for_timeout(400)
    return calls


async def _dismiss_cookies(page: Page) -> None:
    """Баннер cookies закрывает низ страницы — выбираем «Только необходимые»."""
    banner = page.locator("#cookieBanner.show")
    if await banner.count():
        await page.click("#cookieReject")
        await banner.wait_for(state="hidden")


# ── /panel/chatbot: категория «LoL / Valorant / TFT» ─────────────────────────


async def test_chatbot_riot_category_enabled_when_linked(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await _open(page, front_server_url, "/panel/chatbot")

    category = page.locator(RIOT_CATEGORY)
    assert "LoL / Valorant / TFT" in (await category.locator("h4").text_content() or "")
    # Привязан: все семь тумблеров на месте и разблокированы, подсказки про привязку нет
    for name in RIOT_SWITCHES:
        switch = category.locator(f'q0ui-switch[name="{name}"]')
        assert await switch.get_attribute("disabled") is None
    assert await category.locator(".command-category-locked").count() == 0
    assert await category.locator(".toggle-all-btn").count() == 1

    # Справка упоминает команды и ведёт на привязку
    help_body = await category.locator(".command-help-body").text_content()
    for expected in ("!ранг", "!тег", "!матч", "!катки", "!чемпионы", "!последняя", "с кем играешь?"):
        assert expected in (help_body or "")
    assert 'href="/panel/other"' in await category.locator(".command-help-body").inner_html()


async def test_chatbot_riot_toggle_saves_setting(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, "/panel/chatbot")

    switch = page.locator(f'{RIOT_CATEGORY} q0ui-switch[name="enable_riot_rank"]')
    await switch.click()
    await page.wait_for_timeout(300)

    updates = [c for c in calls if c.path == "/api/user/update_settings"]
    assert [c.body for c in updates] == ["enable_riot_rank=false"]


async def test_chatbot_riot_toggle_all_saves_each_command(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, "/panel/chatbot")

    await page.locator(f"{RIOT_CATEGORY} .toggle-all-btn").click()
    await page.wait_for_timeout(500)

    bodies = [c.body for c in calls if c.path == "/api/user/update_settings"]
    # В моке все тумблеры уже включены — «Включить все» ничего не шлёт
    assert bodies == []


def test_chatbot_riot_category_locked_until_linked() -> None:
    context = pages.PAGES_BY_PATH["/panel/chatbot"].context("http://mock.local/")
    context["riot_linked"] = False
    html = pages.TEMPLATES_ENV.get_template("panel/chatbot.html").render(**context)

    assert 'id="cmd-category-riot"' in html
    locked = html.split('id="cmd-category-riot"', 1)[1].split("</section>", 1)[0]
    assert "command-category-locked" in locked
    assert "/panel/other" in locked
    # «Включить все» скрыта, тумблеры disabled
    assert "toggle-all-btn" not in locked
    assert locked.count('name="enable_riot_') == len(RIOT_SWITCHES)
    assert locked.count(" disabled></q0ui-switch>") == len(RIOT_SWITCHES)


def test_chatbot_riot_category_hidden_outside_beta() -> None:
    context = pages.PAGES_BY_PATH["/panel/chatbot"].context("http://mock.local/")
    context["riot_beta"] = False
    html = pages.TEMPLATES_ENV.get_template("panel/chatbot.html").render(**context)

    assert 'id="cmd-category-riot"' not in html
    assert "enable_riot_rank" not in html
    assert html.count('class="command-category"') == 4
    assert LEGAL not in html


# ── /panel/other: привязка и отвязка ─────────────────────────────────────────


async def test_other_riot_block_linked_state(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await _open(page, front_server_url, "/panel/other")

    await _dismiss_cookies(page)
    assert "Eat Me OwO#MEOW" in (await page.locator("#riot-status-line").text_content() or "")
    assert "LoL (RU)" in (await page.locator("#riot-status-line").text_content() or "")
    assert await page.locator("#riot-unlink-btn").is_visible()
    assert await page.locator("#riot-link-form").is_hidden()
    # RSO не настроен — кнопки входа через Riot нет
    assert await page.locator("#riot-rso-link").count() == 0


async def test_other_riot_unlink_then_link(front_page: Page, front_server_url: str) -> None:
    page = front_page
    linked = {"title": "Готово", "message": "Riot-аккаунт привязан.", "linked": True, "riot_id": "New Name#TAG"}
    calls = await _open(
        page, front_server_url, "/panel/other", overrides={("POST", "/api/user/riot/link"): (200, linked)}
    )

    await _dismiss_cookies(page)
    await page.click("#riot-unlink-btn")
    await page.wait_for_function("document.getElementById('riot-unlink-btn').hasAttribute('hidden')")

    assert [c for c in calls if c.path == "/api/user/riot/unlink"] == [APICall("POST", "/api/user/riot/unlink", None)]
    assert await page.locator("#riot-link-form").is_visible()
    assert "не привязан" in (await page.locator("#riot-status-line").text_content() or "")

    await page.fill("#riot-id-input", "  New Name#TAG  ")
    await page.click("#riot-link-form button[type=submit]")
    await page.wait_for_function("!document.getElementById('riot-unlink-btn').hasAttribute('hidden')")

    link_calls = [c for c in calls if c.path == "/api/user/riot/link"]
    assert [c.body for c in link_calls] == ['{"riot_id":"New Name#TAG"}']
    assert "New Name#TAG" in (await page.locator("#riot-status-line").text_content() or "")
    assert await page.locator("#riot-link-form").is_hidden()


async def test_other_riot_link_error_keeps_form(front_page: Page, front_server_url: str) -> None:
    page = front_page
    # Ответ 400 браузер пишет в консоль как ошибку ресурса — она ожидаема
    expect_console_error(page, "status of 400 (Bad Request)")
    await _open(
        page,
        front_server_url,
        "/panel/other",
        overrides={("POST", "/api/user/riot/link"): (400, {"title": "Ошибка", "message": "Аккаунт не найден."})},
    )
    await _dismiss_cookies(page)
    await page.click("#riot-unlink-btn")
    await page.wait_for_function("document.getElementById('riot-unlink-btn').hasAttribute('hidden')")

    await page.fill("#riot-id-input", "Nobody#0000")
    await page.click("#riot-link-form button[type=submit]")
    await page.wait_for_function("document.body.innerText.includes('Аккаунт не найден.')")

    assert await page.locator("#riot-link-form").is_visible()
    assert await page.input_value("#riot-id-input") == "Nobody#0000"


def test_other_riot_block_hidden_outside_beta() -> None:
    """Вне беты и без привязки блока нет вовсе."""
    context: dict[str, Any] = pages.PAGES_BY_PATH["/panel/other"].context("http://mock.local/")
    context["riot_beta"] = False
    context["riot_linked"] = False
    html = pages.TEMPLATES_ENV.get_template("panel/other.html").render(**context)
    assert "riot-block" not in html
    assert LEGAL not in html


async def test_other_riot_link_double_submit_sends_one_request(front_page: Page, front_server_url: str) -> None:
    """Поиск аккаунта занимает секунды: второй Enter не шлёт параллельный запрос."""
    page = front_page
    await _open(page, front_server_url, "/panel/other")
    await _dismiss_cookies(page)
    await page.click("#riot-unlink-btn")
    await page.wait_for_function("document.getElementById('riot-unlink-btn').hasAttribute('hidden')")

    link_calls: list[APICall] = []
    release = asyncio.Event()

    async def slow_link(route: Route) -> None:
        link_calls.append(APICall(route.request.method, "/api/user/riot/link", route.request.post_data))
        await release.wait()
        await route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"title": "Готово", "message": "ок", "linked": True, "riot_id": "New Name#TAG"}),
        )

    await page.route(front_server_url.rstrip("/") + "/api/user/riot/link", slow_link)
    await page.fill("#riot-id-input", "New Name#TAG")
    button = page.locator("#riot-link-form button[type=submit]")
    await button.click()
    assert await button.is_disabled()
    await page.evaluate("document.getElementById('riot-link-form').requestSubmit()")
    await page.evaluate("document.getElementById('riot-link-form').requestSubmit()")
    await page.wait_for_timeout(200)
    assert len(link_calls) == 1

    release.set()
    await page.wait_for_function("!document.getElementById('riot-unlink-btn').hasAttribute('hidden')")
    assert await button.is_enabled()


# ── Дисклеймер Riot: только внутри секций Riot ───────────────────────────────

DISCLAIMER_EN = "isn't endorsed by Riot Games"
DISCLAIMER_RU = "не одобрен Riot Games"
LEGAL = 'class="riot-legal"'


def _render(path: str, **overrides) -> str:
    context = pages.PAGES_BY_PATH[path].context("http://mock.local/")
    context.update(overrides)
    template = pages.PAGES_BY_PATH[path].template
    return pages.TEMPLATES_ENV.get_template(template).render(**context)


@pytest.mark.parametrize("path", ["/", "/faq", "/kinda_roadmap", "/about", "/panel", "/stats"])
def test_disclaimer_is_absent_from_regular_pages(path: str) -> None:
    """Дисклеймер живёт только там, где показываются Riot-функции: остальные страницы чисты."""
    html = pages.render_page(path, "http://mock.local/")

    assert LEGAL not in html
    assert DISCLAIMER_EN not in html
    assert DISCLAIMER_RU not in html


@pytest.mark.parametrize("beta_users", ["", "mock_user", "*"])
def test_base_template_never_renders_disclaimer(beta_users: str, monkeypatch) -> None:
    """Каркас не рисует дисклеймер ни при какой бете — он только в секциях Riot.

    Окружение как в проде (обычный Undefined): главная рендерится и без user в контексте.
    """
    monkeypatch.setattr(settings.riot, "beta_users", beta_users)
    env = Jinja2Templates(directory="templates")
    register_template_globals(env)
    template = env.get_template("main.html")

    for user in (None, pages.make_user()):
        html = template.render(request=pages.MockRequest("http://mock.local/"), users_count=1, user=user)
        assert LEGAL not in html
        assert DISCLAIMER_EN not in html


@pytest.mark.parametrize(
    ("path", "section_start", "section_end"),
    [
        ("/panel/other", 'id="riot-block"', '<div class="notification-container">'),
        ("/panel/chatbot", 'id="cmd-category-riot"', '<hr id="chatbot-extra-divider">'),
    ],
)
def test_disclaimer_sits_inside_riot_section(path: str, section_start: str, section_end: str) -> None:
    """Каталог — бета, аккаунт привязан: дисклеймер ровно один и внутри секции Riot."""
    html = pages.render_page(path, "http://mock.local/")

    assert html.count(LEGAL) == 1
    assert DISCLAIMER_EN in html
    assert DISCLAIMER_RU in html
    before, section = html.split(section_start, 1)
    in_section, after = section.split(section_end, 1)
    assert LEGAL in in_section
    assert LEGAL not in before
    assert LEGAL not in after


def test_disclaimer_stays_when_riot_category_is_locked() -> None:
    """Аккаунт не привязан: категория заблокирована, дисклеймер в ней остаётся."""
    html = _render("/panel/chatbot", riot_linked=False)

    assert "command-category-locked" in html
    assert html.count(LEGAL) == 1


def test_disclaimer_is_hidden_outside_beta() -> None:
    """Вне беты дисклеймера нет ни на одной странице — Riot-функции для канала закрыты."""
    for html in (
        _render("/panel/other", riot_beta=False, riot_linked=True),
        _render("/panel/other", riot_beta=False, riot_linked=False),
        _render("/panel/chatbot", riot_beta=False),
    ):
        assert LEGAL not in html
        assert DISCLAIMER_EN not in html


def test_cmdlist_shows_disclaimer_only_with_riot_commands() -> None:
    """Канал с Riot-командами: дисклеймер под таблицей команд; без них — ничего."""
    assert LEGAL not in _render("/cmdlist")

    shown = _render("/cmdlist", riot_listed=True)
    assert shown.count(LEGAL) == 1
    assert DISCLAIMER_EN in shown
    assert shown.index("</table>") < shown.index(LEGAL)


# ── Дисклеймер Riot: браузер ─────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/", "/kinda_roadmap", "/cmdlist"])
async def test_no_disclaimer_on_regular_pages(front_page: Page, front_server_url: str, path: str) -> None:
    """Страница как её отдаёт сервер: вне секций Riot дисклеймера в DOM нет."""
    page = front_page
    await _open(page, front_server_url, path)

    assert await page.locator(".riot-legal").count() == 0
    assert DISCLAIMER_RU not in (await page.locator("body").inner_text())


@pytest.mark.parametrize(
    ("path", "container"), [("/panel/other", "#riot-block"), ("/panel/chatbot", "#cmd-category-riot")]
)
@pytest.mark.parametrize("width", [360, 1280])
async def test_disclaimer_visible_inside_riot_section(
    front_page: Page, front_server_url: str, path: str, container: str, width: int
) -> None:
    """Оба текста видны, лежат внутри секции и не вылезают за её границы по ширине."""
    page = front_page
    await page.set_viewport_size({"width": width, "height": 740})
    await _open(page, front_server_url, path)
    await _dismiss_cookies(page)

    legal = page.locator(f"{container} .riot-legal")
    assert await legal.count() == 1
    assert await legal.is_visible()
    text = await legal.inner_text()
    assert DISCLAIMER_EN in text
    assert DISCLAIMER_RU in text

    legal_box, section_box = await legal.bounding_box(), await page.locator(container).bounding_box()
    assert legal_box["x"] >= section_box["x"] - 1
    assert legal_box["x"] + legal_box["width"] <= section_box["x"] + section_box["width"] + 1


async def _footer_gap(page: Page, selector: str) -> float:
    """Расстояние от последней строки дисклеймера до верха фиксированного футера в конце прокрутки."""
    await page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    await page.wait_for_timeout(150)
    return await page.evaluate(
        """(selector) => {
            const text = document.querySelector(selector).getBoundingClientRect();
            const footer = document.querySelector('.site-footer').getBoundingClientRect();
            return Math.min(footer.top, window.innerHeight) - text.bottom;
        }""",
        selector,
    )


@pytest.mark.parametrize("width", [360, 390, 1280])
async def test_other_panel_disclaimer_is_not_hidden_by_footer(
    front_page: Page, front_server_url: str, width: int
) -> None:
    """Блок Riot завершает «Другие настройки»: под дисклеймером оставлен запас до футера."""
    page = front_page
    await page.set_viewport_size({"width": width, "height": 740})
    await _open(page, front_server_url, "/panel/other")
    await _dismiss_cookies(page)

    gap = await _footer_gap(page, "#riot-block .riot-legal p:last-child")
    assert gap >= 0, f"width {width}: legal text is {gap}px under the footer"


@pytest.mark.parametrize("width", [360, 1280])
async def test_cmdlist_disclaimer_is_not_hidden_by_footer(front_page: Page, front_server_url: str, width: int) -> None:
    """Длинный /cmdlist канала с Riot-командами: дисклеймер под таблицей не уходит под футер.

    Мини-сервер отдаёт один контекст на страницу, поэтому страницу с Riot-командами
    рендерим сами и подменяем ею документ.
    """
    page = front_page
    await page.set_viewport_size({"width": width, "height": 740})
    commands = [(f"cmd{i}", f"!команда{i}", "Достаточно длинное описание команды") for i in range(40)]
    commands.append(("riot_rank", "!ранг, !elo", "Официальный ранг в League of Legends и TFT"))
    html = _render("/cmdlist", commands=commands, riot_listed=True)

    async def serve_cmdlist(route: Route) -> None:
        await route.fulfill(status=200, content_type="text/html", body=html)

    await page.route(front_server_url.rstrip("/") + "/cmdlist*", serve_cmdlist)
    await page.goto(front_server_url.rstrip("/") + "/cmdlist?streamer=mock_user")
    await _dismiss_cookies(page)

    assert await page.locator(".riot-legal").count() == 1
    gap = await _footer_gap(page, ".riot-legal p:last-child")
    assert gap >= 0, f"width {width}: legal text is {gap}px under the footer"


def test_other_riot_block_linked_outside_beta_offers_unlink_only() -> None:
    """Канал убрали из беты, аккаунт остался: отвязать можно, привязать заново — нет."""
    context: dict[str, Any] = pages.PAGES_BY_PATH["/panel/other"].context("http://mock.local/")
    context["riot_beta"] = False
    context["riot_linked"] = True
    html = pages.TEMPLATES_ENV.get_template("panel/other.html").render(**context)

    assert 'id="riot-unlink-btn"' in html
    assert "закрытом тесте" in html
    assert 'id="riot-link-form"' not in html
    assert 'id="riot-rso-link"' not in html
    assert LEGAL not in html
