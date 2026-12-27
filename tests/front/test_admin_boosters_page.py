"""Страница /admin/boosters — реестр бустеров Boosty (docs/boosty.md): таблица из GET /api/admin/boosters,
тумблеры с автосохранением (POST /api/admin/boosters/{user_id} — ровно один флаг, ошибка возвращает тумблер
в прежнее положение), добавление, правка, удаление с подтверждением, поиск и фильтр «Подписан».
Ответы — tests/front/api_mocks.py (правка отражается в ответе мока). Ошибки консоли и внешние
вызовы роняет фикстура front_page."""

import json

from playwright.async_api import Dialog, Page

from tests.front import api_mocks
from tests.front.helpers import APICall, expect_console_error, mock_api

API = "/api/admin/boosters"
NOTIFICATIONS = "document.querySelectorAll('.notification').length"
LOADED = "document.getElementById('boostersState').textContent !== 'Загрузка…'"
# «Обновлено» форматируется в таймзоне браузера — ожидание считает сам браузер
FORMAT_DATE = (
    '(iso) => new Date(iso + "Z").toLocaleString("ru-RU", '
    '{day: "2-digit", month: "2-digit", year: "2-digit", hour: "2-digit", minute: "2-digit"})'
)
# Колонки строки: 0 пользователь, 1 ник, 2 «Подписан», 3 «Бандл „Вода“», 4 комментарий, 5 обновлено
NICK, UPDATED = 1, 5


def nb(text: str | None) -> str:
    """toLocaleString('ru-RU') разделяет дату и время неразрывным пробелом."""
    return (text or "").replace("\u00a0", " ")


def row(page: Page, user_id: int):
    """Строку адресует data-user-id — первичный ключ реестра (id пользователя сайта)."""
    return page.locator(f'#boostersTableBody tr[data-user-id="{user_id}"]')


def flag(page: Page, user_id: int, name: str):
    return row(page, user_id).locator(f'q0ui-switch[name="{name}"]')


async def visible_ids(page: Page) -> list[str]:
    return await page.locator("#boostersTableBody tr").evaluate_all("rows => rows.map((row) => row.dataset.userId)")


def calls_of(calls: list[APICall], method: str, path: str | None = None) -> list[APICall]:
    return [call for call in calls if call.method == method and path in (None, call.path)]


def json_body(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def confirm_recorder(page: Page, answer: bool) -> list[str]:
    """Собирает тексты confirm() и отвечает на них accept/dismiss."""
    messages: list[str] = []

    async def on_dialog(dialog: Dialog) -> None:
        messages.append(dialog.message)
        await (dialog.accept() if answer else dialog.dismiss())

    page.on("dialog", on_dialog)
    return messages


async def wait_notification(page: Page, number: int = 1) -> str:
    """Ждёт n-е уведомление (они не заменяют друг друга) и возвращает его текст."""
    await page.wait_for_function(f"{NOTIFICATIONS} >= {number}")
    return nb(await page.locator(".notification").nth(number - 1).text_content())


async def _open(page: Page, server_url: str, overrides: dict | None = None) -> list[APICall]:
    """Открывает /admin/boosters и ждёт ответа списка: строки таблицы или сообщение о пустом реестре."""
    calls = await mock_api(page, server_url, overrides)
    await page.goto(server_url.rstrip("/") + "/admin/boosters")
    await page.wait_for_function(LOADED)
    await page.wait_for_function("!!customElements.get('q0ui-switch')")
    return calls


# ── Таблица ─────────────────────────────────────────────────────────────────


async def test_renders_rows_in_server_order(front_page: Page, front_server_url: str) -> None:
    """Порядок — как прислал сервер (свежие сверху); в строке пользователь, ник, флаги, комментарий, «обновлено»."""
    page = front_page
    calls = await _open(page, front_server_url)

    assert [call.path for call in calls_of(calls, "GET", API)] == [API]
    assert await visible_ids(page) == ["3", "2", "1"]
    first = row(page, 3)
    assert [await first.locator("a").get_attribute("href"), await first.locator("a").text_content()] == [
        "/profile/mock_streamer",
        "mock_streamer",
    ]
    assert await first.locator("img").get_attribute("src") == api_mocks.BOOSTERS[0]["user"]["avatar_url"]
    assert await first.locator("td").nth(NICK).text_content() == "MockOnBoosty"
    assert await first.locator("td").nth(4).text_content() == "оплачен до 26.01.2027"
    expected = nb(await page.evaluate(FORMAT_DATE, api_mocks.BOOSTERS[0]["updated_at"]))
    assert nb(await first.locator("td").nth(UPDATED).text_content()) == expected
    assert await flag(page, 3, "is_subscribed").get_attribute("aria-checked") == "true"
    assert await flag(page, 3, "water_bundle").get_attribute("aria-checked") == "false"
    assert await flag(page, 2, "water_bundle").get_attribute("aria-checked") == "true"
    # Нет ника и комментария — прочерк, а не «undefined»
    second = row(page, 2)
    assert await second.locator("td").nth(NICK).text_content() == "—"
    assert await second.locator("td").nth(4).text_content() == "—"
    assert await page.locator("#boostersCount").text_content() == "Записей: 3"


async def test_toggle_saves_its_flag_and_keeps_the_row_in_place(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)

    await flag(page, 3, "water_bundle").click()

    assert "Сохранено" in await wait_notification(page)
    saved = calls_of(calls, "POST")
    assert [(call.path, call.body) for call in saved] == [(f"{API}/3", json_body({"water_bundle": True}))]
    assert await flag(page, 3, "water_bundle").get_attribute("aria-checked") == "true"
    assert await flag(page, 3, "is_subscribed").get_attribute("aria-checked") == "true"  # второй флаг не тронут
    # «Обновлено» — из ответа сервера; строка не пересортировалась под рукой
    expected = nb(await page.evaluate(FORMAT_DATE, api_mocks.BOOSTER_UPDATED_AT))
    assert nb(await row(page, 3).locator("td").nth(UPDATED).text_content()) == expected
    assert await visible_ids(page) == ["3", "2", "1"]


async def test_failed_toggle_returns_the_switch(front_page: Page, front_server_url: str) -> None:
    page = front_page
    expect_console_error(page, "500")
    calls = await _open(
        page, front_server_url, overrides={("POST", f"{API}/2"): (500, {"detail": "Booster not found"})}
    )

    await flag(page, 2, "is_subscribed").click()

    notification = await wait_notification(page)
    assert "Не удалось сохранить" in notification
    assert "Booster not found" in notification
    switch = flag(page, 2, "is_subscribed")
    assert await switch.get_attribute("aria-checked") == "false"  # вернулся в прежнее положение
    assert await switch.get_attribute("disabled") is None
    assert len(calls_of(calls, "POST")) == 1


async def test_unsaved_toggle_is_disabled_until_the_response(front_page: Page, front_server_url: str) -> None:
    """Пока запрос летит, тот же тумблер заблокирован — два быстрых клика не уйдут вразнобой."""
    page = front_page
    calls = await _open(page, front_server_url)

    await flag(page, 1, "is_subscribed").evaluate(
        "(control) => { control.click(); window.__locked = control.disabled; }"
    )

    assert await page.evaluate("window.__locked") is True
    assert "Сохранено" in await wait_notification(page)
    assert [json.loads(call.body) for call in calls_of(calls, "POST")] == [{"is_subscribed": True}]
    assert await flag(page, 1, "is_subscribed").get_attribute("aria-checked") == "true"


# ── Поиск и фильтр ──────────────────────────────────────────────────────────


async def test_search_filters_by_login_and_boosty_nick(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await _open(page, front_server_url)

    await page.fill("#boostersSearch", "onboosty")  # ник на Boosty, без учёта регистра
    assert await visible_ids(page) == ["3"]
    assert await page.locator("#boostersCount").text_content() == "Показано: 1 из 3"

    await page.fill("#boostersSearch", "THIRD_")  # логин Twitch
    assert await visible_ids(page) == ["1"]

    await page.fill("#boostersSearch", "никого")
    assert await visible_ids(page) == []
    assert await page.locator("#boostersTable").is_hidden()
    assert await page.locator("#boostersState").text_content() == "Ничего не найдено."

    await page.fill("#boostersSearch", "")
    assert await visible_ids(page) == ["3", "2", "1"]
    assert await page.locator("#boostersCount").text_content() == "Записей: 3"


async def test_subscribed_filter_hides_unsubscribed_rows(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)

    await page.check("#boostersOnlySubscribed")
    assert await visible_ids(page) == ["3"]
    assert await page.locator("#boostersCount").text_content() == "Показано: 1 из 3"

    # Снявший подписку под фильтром исчезает из выдачи
    await flag(page, 3, "is_subscribed").click()
    assert "выключен" in await wait_notification(page)
    assert [json.loads(call.body) for call in calls_of(calls, "POST")] == [{"is_subscribed": False}]
    assert await visible_ids(page) == []
    assert await page.locator("#boostersState").text_content() == "Ничего не найдено."

    await page.uncheck("#boostersOnlySubscribed")
    assert await visible_ids(page) == ["3", "2", "1"]


async def test_load_failure_is_shown(front_page: Page, front_server_url: str) -> None:
    page = front_page
    expect_console_error(page, "500")
    await _open(page, front_server_url, overrides={("GET", API): (500, {"detail": "DB is unavailable"})})

    assert "Не удалось загрузить реестр" in await page.locator("#boostersState").text_content()
    assert "DB is unavailable" in await page.locator("#boostersState").text_content()
    assert await page.locator("#boostersTable").is_hidden()


async def test_empty_registry_invites_to_add(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await _open(page, front_server_url, overrides={("GET", API): (200, [])})

    state = page.locator("#boostersState")
    assert await state.is_visible()
    assert "В реестре пока никого нет" in await state.text_content()
    assert await page.locator("#boostersCount").text_content() == ""


# ── Форма ───────────────────────────────────────────────────────────────────


async def test_add_posts_the_form_and_reloads_the_registry(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)

    await page.fill("#boosterLogin", "@NewViewer")
    await page.fill("#boosterName", " Nick ")
    await page.locator("#boosterSubscribed").click()
    await page.fill("#boosterNote", "первый месяц")
    await page.click("#boosterSubmit")

    assert "Бустер добавлен" in await wait_notification(page)
    created = calls_of(calls, "POST")
    assert [(call.path, call.body) for call in created] == [
        (
            API,
            json_body(
                {
                    "twitch_login": "NewViewer",  # без «@»
                    "boosty_name": "Nick",  # без краевых пробелов
                    "is_subscribed": True,
                    "water_bundle": False,
                    "note": "первый месяц",
                }
            ),
        )
    ]
    # Список перечитан, форма снова в режиме добавления
    assert len(calls_of(calls, "GET", API)) == 2
    assert await page.input_value("#boosterLogin") == ""
    assert await page.locator("#boosterSubmit").text_content() == "Добавить"
    assert await page.locator("#boosterSubscribed").get_attribute("aria-checked") == "false"


async def test_add_without_login_is_not_sent(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)

    await page.click("#boosterSubmit")

    assert "Укажите логин" in await wait_notification(page)
    assert calls_of(calls, "POST") == []


async def test_add_conflict_shows_the_server_detail(front_page: Page, front_server_url: str) -> None:
    page = front_page
    expect_console_error(page, "409")
    calls = await _open(
        page, front_server_url, overrides={("POST", API): (409, {"detail": "Пользователь уже есть в реестре"})}
    )

    await page.fill("#boosterLogin", "mock_streamer")
    await page.click("#boosterSubmit")

    notification = await wait_notification(page)
    assert "Не удалось сохранить" in notification
    assert "Пользователь уже есть в реестре" in notification
    assert await page.input_value("#boosterLogin") == "mock_streamer"  # форма не сброшена — можно поправить
    assert len(calls_of(calls, "GET", API)) == 1


async def test_login_suggestion_warns_about_an_existing_booster(front_page: Page, front_server_url: str) -> None:
    """Пользователь подбирается виджетом UserSuggest (context=generic); тот, кто уже в реестре, помечается сразу."""
    page = front_page
    calls = await _open(page, front_server_url)

    await page.fill("#boosterLogin", "mock")
    suggestion = page.locator(".booster-suggest .user-suggest-item").first
    await suggestion.wait_for()
    await suggestion.click()
    await page.wait_for_function("!document.getElementById('boosterLoginHint').hidden")

    assert await page.input_value("#boosterLogin") == "mock_streamer"
    assert "уже есть в реестре" in await page.locator("#boosterLoginHint").text_content()
    assert any(call.path == "/api/user/search" and "context=generic" in call.query for call in calls)


async def test_flag_text_toggles_the_form_switch(front_page: Page, front_server_url: str) -> None:
    """q0ui-switch — не labelable-элемент: клик по подписи рядом переключает тумблер формы."""
    page = front_page
    await _open(page, front_server_url)

    await page.locator(".booster-flag").nth(1).locator("span").click()

    assert await page.locator("#boosterWater").get_attribute("aria-checked") == "true"
    assert await page.locator("#boosterSubscribed").get_attribute("aria-checked") == "false"


async def test_edit_saves_the_whole_form(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url)

    await row(page, 1).get_by_role("button", name="Изменить").click()
    assert await page.locator("#boosterFormTitle").text_content() == "Изменить: third_channel"
    assert await page.locator("#boosterLoginField").is_hidden()  # пользователя у строки не меняют
    assert await page.input_value("#boosterName") == "Third"
    assert await page.input_value("#boosterNote") == "писал в личку"
    assert await page.locator("#boosterCancel").is_visible()

    await page.click("#boosterCancel")
    assert await page.locator("#boosterFormTitle").text_content() == "Добавить бустера"
    assert await page.locator("#boosterLoginField").is_visible()
    assert await page.locator("#boosterCancel").is_hidden()
    assert await page.input_value("#boosterName") == ""

    await row(page, 1).get_by_role("button", name="Изменить").click()
    await page.fill("#boosterName", "Renamed")
    await page.locator("#boosterWater").click()
    await page.fill("#boosterNote", "новый")
    await page.click("#boosterSubmit")

    assert "Сохранено" in await wait_notification(page)
    edited = calls_of(calls, "POST")
    assert [(call.path, call.body) for call in edited] == [
        (
            f"{API}/1",
            json_body({"boosty_name": "Renamed", "is_subscribed": False, "water_bundle": True, "note": "новый"}),
        )
    ]
    # Список перечитан с сервера (в моке он исходный), форма снова в режиме добавления
    assert len(calls_of(calls, "GET", API)) == 2
    assert await page.locator("#boosterFormTitle").text_content() == "Добавить бустера"
    assert await page.locator("#boosterLoginField").is_visible()


async def test_delete_cancelled_sends_nothing(front_page: Page, front_server_url: str) -> None:
    page = front_page
    dialogs = confirm_recorder(page, answer=False)
    calls = await _open(page, front_server_url)

    await row(page, 2).get_by_role("button", name="Удалить").click()

    assert dialogs == ["Удалить second_channel из реестра бустеров?\n\nПлатные функции для него выключатся."]
    assert calls_of(calls, "DELETE") == []
    assert await row(page, 2).count() == 1


async def test_delete_removes_the_row_after_confirm(front_page: Page, front_server_url: str) -> None:
    page = front_page
    dialogs = confirm_recorder(page, answer=True)
    calls = await _open(page, front_server_url)

    await row(page, 2).get_by_role("button", name="Удалить").click()

    assert "second_channel" in dialogs[0]
    assert "Бустер удалён" in await wait_notification(page)
    assert [(call.method, call.path) for call in calls if call.method == "DELETE"] == [("DELETE", f"{API}/2")]
    assert await row(page, 2).count() == 0
    assert await visible_ids(page) == ["3", "1"]
    assert await page.locator("#boostersCount").text_content() == "Записей: 2"
