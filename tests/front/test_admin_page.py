"""Браузерный тест /admin: карточка ключа Riot Games API (мок /api/admin/riot/key).

Проверяет, что фронт ходит в правильную ручку с телом из одного поля, показывает
маску ключа и очищает поле после сохранения. Ошибки консоли и внешние вызовы
роняет фикстура front_page."""

import json

from playwright.async_api import Page

from tests.front import api_mocks
from tests.front.helpers import APICall, expect_console_error, mock_api

RIOT_KEY_API = "/api/admin/riot/key"
NEW_KEY = "RGAPI-new000000-0000-0000-0000-000000000000"
SAVED = {
    "source": "override",
    "masked": "RGAPI-new0…0000",
    "updated_at": "30.11.2026 21:00 UTC",
    "app_rate_limit": "100:120,20:1",
}


async def _open(page: Page, server_url: str, overrides: dict | None = None) -> list[APICall]:
    calls = await mock_api(page, server_url, overrides=overrides)
    await page.goto(server_url.rstrip("/") + "/admin")
    await page.wait_for_function("document.getElementById('riotKeyStatus').textContent !== ''")
    return calls


async def test_riot_key_card_save_and_reset(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, overrides={("POST", RIOT_KEY_API): (200, SAVED)})

    # Статус с сервера — маска ключа из .env; поле ввода скрытое
    assert api_mocks.RIOT_KEY_STATUS["masked"] in await page.locator("#riotKeyStatus").inner_text()
    assert await page.locator("#riotKeyInput").get_attribute("type") == "password"

    await page.fill("#riotKeyInput", NEW_KEY)
    await page.click("#riotKeySaveBtn")
    await page.wait_for_function("document.getElementById('riotKeyResult').textContent.includes('сохранён')")

    # Тело запроса — только сам ключ, ровно один POST
    assert [call for call in calls if call.method == "POST"] == [
        APICall("POST", RIOT_KEY_API, json.dumps({"api_key": NEW_KEY}, separators=(",", ":")))
    ]
    assert await page.input_value("#riotKeyInput") == ""
    assert SAVED["masked"] in await page.locator("#riotKeyStatus").inner_text()
    result = await page.locator("#riotKeyResult").inner_text()
    assert "100:120,20:1" in result
    assert NEW_KEY not in result
    assert await page.locator("#riotKeySaveBtn").is_enabled()

    await page.click("#riotKeyResetBtn")
    await page.wait_for_function("document.getElementById('riotKeyResult').textContent.includes('удалён')")
    assert [call for call in calls if call.method == "DELETE"] == [APICall("DELETE", RIOT_KEY_API, None)]
    assert api_mocks.RIOT_KEY_STATUS["masked"] in await page.locator("#riotKeyStatus").inner_text()


async def test_riot_key_card_rejected_key(front_page: Page, front_server_url: str) -> None:
    page = front_page
    # Браузер сам пишет в консоль ошибку ресурса для ответа 400 — она ожидаема
    expect_console_error(page, "status of 400 (Bad Request)")
    await _open(page, front_server_url, overrides={("POST", RIOT_KEY_API): (400, {"detail": "Unknown apikey"})})

    await page.fill("#riotKeyInput", NEW_KEY)
    await page.click("#riotKeySaveBtn")
    await page.wait_for_function("document.getElementById('riotKeyResult').textContent.includes('Unknown apikey')")

    # Отказ Riot: ключ не «сохранён», поле не очищается, статус не меняется
    assert await page.input_value("#riotKeyInput") == NEW_KEY
    assert api_mocks.RIOT_KEY_STATUS["masked"] in await page.locator("#riotKeyStatus").inner_text()


async def test_riot_key_card_empty_input(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)

    await page.click("#riotKeySaveBtn")
    await page.wait_for_function("document.getElementById('riotKeyResult').textContent.includes('Вставьте ключ')")

    assert [call for call in calls if call.method == "POST"] == []


async def test_riot_key_card_shows_rejected_key(front_page: Page, front_server_url: str) -> None:
    """Истёкший development-ключ: Riot отвечает 403 — карточка сразу показывает отказ."""
    page = front_page
    rejected = {
        **api_mocks.RIOT_KEY_STATUS,
        "rejected": ["Riot отклоняет ключ (403, LoL): Forbidden"],
    }
    await _open(page, front_server_url, overrides={("GET", RIOT_KEY_API): (200, rejected)})

    status = await page.locator("#riotKeyStatus").inner_text()
    assert "отклоняет ключ" in status
    assert "403, LoL" in status
    assert await page.locator("#riotKeyStatus").evaluate("el => el.style.color") == "red"


async def test_riot_key_card_shows_last_403_as_warning(front_page: Page, front_server_url: str) -> None:
    page = front_page
    warned = {
        **api_mocks.RIOT_KEY_STATUS,
        "warning": "Riot отвечал 403 на euw1 /lol/league/v4/entries/by-puuid 3 мин назад",
    }
    await _open(page, front_server_url, overrides={("GET", RIOT_KEY_API): (200, warned)})

    assert "403" in await page.locator("#riotKeyStatus").inner_text()
    assert await page.locator("#riotKeyStatus").evaluate("el => el.style.color") == "orange"
