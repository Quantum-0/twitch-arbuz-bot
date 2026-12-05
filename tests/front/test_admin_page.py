"""Админ-панель /admin: секция «Сброс кэша и стейта Redis» (docs/redis.md).

Список групп рендерится из реестра services/cache_reset.py; счётчики приходят из
GET /api/admin/cache/stats; сброс уходит POST /api/admin/cache/reset с точным телом
(выбранные группы + область) и только после confirm()."""

import json

from playwright.async_api import Dialog, Page

from services import cache_reset
from tests.front.helpers import APICall, expect_console_error, mock_api

STATS = "/api/admin/cache/stats"
RESET = "/api/admin/cache/reset"
NOTIFICATION = "document.querySelectorAll('.notification').length > 0"


def nb(text: str | None) -> str:
    """Числа форматируются через toLocaleString('ru-RU'): разделитель — неразрывный пробел."""
    return (text or "").replace("\u00a0", " ")


async def _open(page: Page, server_url: str, overrides: dict | None = None) -> list[APICall]:
    """Открывает /admin и ждёт первого ответа счётчиков (пока не отрисуются числа)."""
    calls = await mock_api(page, server_url, overrides)
    await page.goto(server_url.rstrip("/") + "/admin")
    await page.wait_for_function("document.getElementById('cacheCount-state_all')?.textContent?.includes('234')")
    return calls


def group_input(page: Page, group_id: str):
    return page.locator(f'#cacheResetGroups input[value="{group_id}"]')


def posts(calls: list[APICall]) -> list[dict]:
    return [json.loads(call.body) for call in calls if call.method == "POST" and call.path == RESET]


def confirm_recorder(page: Page, answer: bool) -> list[str]:
    """Собирает тексты confirm() и отвечает на них accept/dismiss."""
    messages: list[str] = []

    async def on_dialog(dialog: Dialog) -> None:
        messages.append(dialog.message)
        await (dialog.accept() if answer else dialog.dismiss())

    page.on("dialog", on_dialog)
    return messages


async def last_notification(page: Page) -> str:
    await page.wait_for_function(NOTIFICATION)
    return nb(await page.locator(".notification").last.text_content())


async def test_renders_groups_from_registry_with_counts(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)

    assert [call.path for call in calls if call.path == STATS] == [STATS]
    # По строке на каждую группу реестра, названия — из него же
    assert await page.locator("#cacheResetGroups input[type=checkbox]").count() == len(cache_reset.GROUPS)
    titles = [nb(t) for t in await page.locator(".admin-cache-title").all_text_contents()]
    for group in cache_reset.GROUPS:
        assert any(title.startswith(group.title) for title in titles), group.title
    assert nb(await page.locator("#cacheCount-state_all").text_content()) == "1 234"
    assert nb(await page.locator("#cacheCount-rate_limits").text_content()) == "0"
    # Группам с областью без канала/пользователя счётчик неизвестен
    assert await page.locator("#cacheCount-state_channel").text_content() == "—"
    assert await page.locator("#cacheCount-state_user").text_content() == "—"
    assert "Всего ключей в Redis: 1 497" in nb(await page.locator("#cacheResetStats").text_content())
    assert await page.locator("#cacheResetBtn").evaluate("btn => btn.disabled") is False


async def test_reset_posts_selected_groups_after_confirm(front_page: Page, front_server_url: str) -> None:
    page = front_page
    dialogs = confirm_recorder(page, answer=True)
    calls = await _open(page, front_server_url)

    await group_input(page, "state_all").check()
    await group_input(page, "user_list").check()
    await page.locator("#cacheResetBtn").click()
    notification = await last_notification(page)

    assert posts(calls) == [{"groups": ["state_all", "user_list"], "channel": None, "user": None}]
    assert "Стейт команд — всё" in dialogs[0]
    assert "Активные зрители (UserListManager)" in dialogs[0]
    assert "Кэш сброшен" in notification
    assert "Стейт команд — всё: 1234" in notification
    # Выбор снят, счётчики перезагружены
    assert await page.locator("#cacheResetGroups input:checked").count() == 0
    assert len([call for call in calls if call.path == STATS]) == 2


async def test_scoped_reset_normalises_login_and_sends_scope(front_page: Page, front_server_url: str) -> None:
    """«@Mock_Channel» → «mock_channel»: нормализованный логин уходит и в сброс, и в confirm."""
    page = front_page
    dialogs = confirm_recorder(page, answer=True)
    calls = await _open(page, front_server_url)

    await page.locator("#cacheResetChannel").fill("@Mock_Channel")
    await group_input(page, "state_channel").check()
    await page.locator("#cacheResetBtn").click()
    await last_notification(page)

    assert posts(calls) == [{"groups": ["state_channel"], "channel": "mock_channel", "user": None}]
    assert "Стейт команд — по каналу — канал mock_channel" in dialogs[0]
    # Ввод области перезагружает счётчики (с debounce) уже с параметром
    await page.wait_for_timeout(500)
    assert any(call.path == STATS and call.query == "channel=mock_channel" for call in calls)


async def test_scoped_group_without_scope_is_not_sent(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)

    await group_input(page, "state_channel").check()
    await page.locator("#cacheResetBtn").click()
    notification = await last_notification(page)

    assert posts(calls) == []
    assert "Не задан канал" in notification


async def test_nothing_selected_is_not_sent(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)

    await page.locator("#cacheResetBtn").click()
    notification = await last_notification(page)

    assert posts(calls) == []
    assert "Нечего сбрасывать" in notification


async def test_reset_cancelled_in_confirm_sends_nothing(front_page: Page, front_server_url: str) -> None:
    page = front_page
    confirm_recorder(page, answer=False)
    calls = await _open(page, front_server_url)

    await group_input(page, "state_all").check()
    await page.locator("#cacheResetBtn").click()
    await page.wait_for_timeout(400)

    assert posts(calls) == []
    assert await group_input(page, "state_all").is_checked()  # выбор не сброшен — можно передумать обратно
    assert await page.locator("#cacheResetBtn").evaluate("btn => btn.disabled") is False


async def test_server_error_is_shown_as_notification(front_page: Page, front_server_url: str) -> None:
    """422 отдаёт detail массивом — показываем человекочитаемый текст, а не «[object Object]»."""
    page = front_page
    confirm_recorder(page, answer=True)
    expect_console_error(page, "422")  # браузер пишет «Failed to load resource» на любой 4xx
    calls = await _open(
        page,
        front_server_url,
        overrides={("POST", RESET): (422, {"detail": [{"loc": ["body", "channel"], "msg": "bad"}]})},
    )

    await group_input(page, "state_all").check()
    await page.locator("#cacheResetBtn").click()
    notification = await last_notification(page)

    assert len(posts(calls)) == 1
    assert "Не удалось сбросить кэш" in notification
    assert "Некорректные данные" in notification
    assert await page.locator("#cacheResetBtn").evaluate("btn => btn.disabled") is False
