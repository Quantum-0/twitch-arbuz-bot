"""Интеграционные браузерные тесты страниц панели (/panel + /panel/<section>).

Реальные страницы (рендер из мок-каталога) + реальный static/js; запросы /api
перехватываются моками (helpers.mock_api) с записью — проверяем, что фронт
ходит ровно в те ручки и с теми телами, что ожидает бэк. Ошибки консоли и
внешние вызовы роняет фикстура front_page."""

import json
from collections import Counter

import pytest
from playwright.async_api import Page

from config import settings as app_settings
from tests.front import api_mocks
from tests.front.helpers import APICall, expect_console_error, mock_api

# Числа из разметки chatbot-страницы: 25 командных тумблеров + 7 Riot + мастер + общие чаты.
CHATBOT_SWITCHES = 34
# Категории команд: взаимодействия, ссылки, рандомайзеры, другие, Riot.
CHATBOT_CATEGORIES = 5
# star 2 + fireworks 3 + xp-error 3 + pair 6 + chibi 1 + slovotron 3 + ai-sticker 2.
# Положение и длина ниточки звёздочки — пикер точки (два параметра), не слайдеры.
OVERLAY_SLIDERS = 20
# chat_control ×2, sound, use_twitch_emoji, arbuz, show_names.
OVERLAY_SWITCHES = 6

STAR_CARD = '.overlay-card[data-base$="overlay/star"]'
WATER_CARD = '.overlay-card[data-base$="overlay/water"]'
WATER_REWARD = "11111111-1111-4111-8111-111111111111"
OCCUPIED_REWARD = "33333333-3333-4333-8333-333333333333"  # занята мемкоинами (мок-контекст страницы)


async def _click_picker(page: Page, picker, fx: float, fy: float) -> None:
    """Клик по прямоугольнику пикера в долях его ширины/высоты (координаты — после скролла)."""
    await picker.scroll_into_view_if_needed()
    box = await picker.locator(".area").bounding_box()
    await page.mouse.click(box["x"] + box["width"] * fx, box["y"] + box["height"] * fy)
    await page.mouse.move(0, 0)


async def _open(
    page: Page,
    server_url: str,
    path: str = "/panel",
    overrides: dict | None = None,
) -> list[APICall]:
    """Открывает страницу панели и ждёт апгрейда q0ui-компонентов.

    Хаб (/panel) компонентов не содержит — условие сразу истинно."""
    calls = await mock_api(page, server_url, overrides)
    await page.goto(server_url.rstrip("/") + path)
    await page.wait_for_function(
        "!!customElements.get('q0ui-switch') || !document.querySelector('q0ui-switch')",
        timeout=15_000,
    )
    await page.wait_for_timeout(400)  # первый опрос статус-карточек и инициализация секций
    return calls


# ── Хаб /panel ───────────────────────────────────────────────────────────────


async def test_hub_cards_and_links(front_page: Page, front_server_url: str) -> None:
    await _open(front_page, front_server_url)
    page = front_page

    cards = page.locator(".panel-hub-card")
    assert await cards.count() == 9

    hrefs = {await card.get_attribute("href") for card in await cards.all()}
    assert {
        "/panel/chatbot",
        "/panel/memealerts",
        "/panel/telegram",
        "/panel/ai-stickers",
        "/panel/tts",
        "/panel/overlays",
        "/panel/other",
        "https://resizer.quantum0.ru",
        "https://cut.quantum0.ru",
    } <= hrefs

    # Внешние инструменты открываются в новой вкладке.
    external = page.locator(".panel-hub-card--external")
    assert await external.count() == 2
    for card in await external.all():
        assert await card.get_attribute("target") == "_blank"
        assert await card.get_attribute("rel") == "noopener"

    # Бейджи состояния интеграций (из мок-контекста всё подключено).
    badges = {(await b.text_content() or "").strip() for b in await page.locator(".panel-hub-badge").all()}
    assert {"Включён", "Подключено"} <= badges

    # TTS помечен как разрабатываемый функционал.
    tts_card = page.locator('.panel-hub-card[href="/panel/tts"]')
    assert "В РАЗРАБОТКЕ" in (await tts_card.locator(".panel-hub-dev-badge").text_content() or "")


async def test_hub_makes_no_api_calls(front_page: Page, front_server_url: str) -> None:
    """Хаб — статичная навигация: ни одного запроса к API."""
    calls = await _open(front_page, front_server_url)
    assert [c for c in calls if c.path.startswith("/api/")] == []


# ── /panel/chatbot ──────────────────────────────────────────────────────────


async def test_chatbot_categories_structure(front_page: Page, front_server_url: str) -> None:
    await _open(front_page, front_server_url, "/panel/chatbot")
    page = front_page

    categories = page.locator(".command-category")
    assert await categories.count() == CHATBOT_CATEGORIES

    assert await page.locator("q0ui-switch").count() == CHATBOT_SWITCHES

    # У каждой категории — кнопка «Включить все» и справка (свёрнутая по умолчанию).
    assert await page.locator(".toggle-all-btn").count() == CHATBOT_CATEGORIES
    helps = page.locator("details.command-help")
    assert await helps.count() == CHATBOT_CATEGORIES
    for help_details in await helps.all():
        assert await help_details.get_attribute("open") is None

    # Справка раскрывается и содержит примеры целей target-команд.
    first_help = helps.nth(0)
    await first_help.locator("summary").click()
    assert await first_help.get_attribute("open") is not None
    body = await first_help.locator(".command-help-body").text_content()
    assert "!кусь @Ник" in (body or "")


async def test_chatbot_help_contains_section_links(front_page: Page, front_server_url: str) -> None:
    """Справка ссылок ведёт в разделы панели: «Другие настройки» и интеграция Memealerts."""
    await _open(front_page, front_server_url, "/panel/chatbot")
    content = await front_page.content()
    assert 'href="/panel/other"' in content
    assert 'href="/panel/memealerts"' in content


async def test_chatbot_rapid_toggles_save_in_order(front_page: Page, front_server_url: str) -> None:
    """Быстрые переключения одного тумблера сохраняются строго по порядку
    кликов (раньше параллельные запросы могли примениться наоборот)."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/chatbot")

    master = page.locator('q0ui-switch[name="enable_chat_bot"]')
    await master.click()  # выключаем
    await master.click()  # тут же включаем обратно

    await page.wait_for_timeout(400)
    updates = [c for c in calls if c.path == "/api/user/update_settings"]
    assert [c.body for c in updates] == ["enable_chat_bot=false", "enable_chat_bot=true"]


async def test_chatbot_master_toggle_saves_setting(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, "/panel/chatbot")

    master = page.locator('q0ui-switch[name="enable_chat_bot"]')
    assert await master.get_attribute("aria-checked") == "true"  # из мок-контекста включён
    await master.click()  # выключаем
    await master.click()  # и снова включаем

    updates = [c for c in calls if c.path == "/api/user/update_settings"]
    assert [(c.method, c.body) for c in updates] == [
        ("POST", "enable_chat_bot=false"),
        ("POST", "enable_chat_bot=true"),
    ]
    # После включения зависимые категории раскрыты.
    assert "active" in (await page.locator("#dependent-toggles").get_attribute("class") or "")


async def test_chatbot_bulk_enable_all(front_page: Page, front_server_url: str) -> None:
    """«Включить все» в категории чекает только выключенные команды и
    сохраняет каждую отдельным POST'ом."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/chatbot")

    # Выключаем три команды категории «Взаимодействие» обычными кликами.
    for name in ("enable_bite", "enable_hug", "enable_feed"):
        await page.locator(f'q0ui-switch[name="{name}"]').click()
    await page.wait_for_timeout(200)
    calls.clear()

    await page.locator("#cmd-category-interactions .toggle-all-btn").click()
    await page.wait_for_timeout(300)

    updates = [c for c in calls if c.path == "/api/user/update_settings"]
    assert sorted(c.body for c in updates) == [
        "enable_bite=true",
        "enable_feed=true",
        "enable_hug=true",
    ]
    # Все тумблеры категории теперь включены.
    for name in ("enable_bite", "enable_hug", "enable_feed"):
        assert await page.locator(f'q0ui-switch[name="{name}"]').get_attribute("aria-checked") == "true"


# ── /panel/memealerts ───────────────────────────────────────────────────────


async def test_memealerts_old_integration_removed(front_page: Page, front_server_url: str) -> None:
    """Старая ручная интеграция больше не отображается."""
    await _open(front_page, front_server_url, "/panel/memealerts")
    content = await front_page.content()
    assert "Ручная интеграция" not in content
    assert "больше не поддерживается" not in content


async def test_memealerts_reward_button_flow(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, "/panel/memealerts")

    # Мок memealerts-reward: result=false, state=missing → «Создать награду».
    btn = page.locator("#memealerts-reward-btn")
    await page.wait_for_function(
        "document.getElementById('memealerts-reward-btn').dataset.action === 'create'",
        timeout=10_000,
    )
    assert await btn.text_content() == "Создать награду"

    await btn.click()
    await page.wait_for_timeout(200)
    rewards = [c for c in calls if c.path == "/api/user/memealerts/reward" and c.method in ("PUT", "PATCH")]
    assert [c.method for c in rewards] == ["PUT"]


async def test_memealerts_coin_stepper_debounce(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, "/panel/memealerts")

    await page.evaluate(
        """() => {
            const el = document.getElementById('coin-count');
            el.shadowRoot.querySelector('.btn-plus').click();
            el.shadowRoot.querySelector('.btn-plus').click();
        }""",
    )
    assert await page.evaluate("document.getElementById('coin-count').value") == 12

    await page.wait_for_timeout(3_500)  # debounce 3с
    coins = [c for c in calls if c.path == "/api/user/memealerts/coins"]
    assert len(coins) == 1, "после debounce должен уйти ровно один запрос"
    assert '"count":12' in (coins[0].body or "")

    # Живой ввод без коммита (Enter/блюр не нажаты): debounce обязан взять
    # значение из события, а не застарелый coins.value (регрессия).
    await page.evaluate(
        """() => {
            const el = document.getElementById('coin-count');
            const field = el.shadowRoot.querySelector('.field');
            field.value = '55';
            field.dispatchEvent(new Event('input', { bubbles: true }));
        }""",
    )
    await page.wait_for_timeout(3_500)
    coins = [c for c in calls if c.path == "/api/user/memealerts/coins"]
    assert len(coins) == 2
    assert '"count":55' in (coins[1].body or "")


async def test_memealerts_disconnect_button(front_page: Page, front_server_url: str) -> None:
    """Отключение интеграции: DELETE + блок заменяется кнопкой подключения."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/memealerts")

    await page.locator("#disconnect-memealerts-btn").click()
    await page.wait_for_timeout(200)
    assert ("DELETE", "/api/user/memealerts") in [(c.method, c.path) for c in calls]
    assert await page.locator("#memealerts-v2-connected").is_hidden()
    assert await page.locator("#memealerts-v2-disconnected").is_visible()


async def test_memealerts_reward_cost_control(front_page: Page, front_server_url: str) -> None:
    """Стоимость награды подтягивается из API при загрузке и сохраняется PATCH'ем."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/memealerts")

    # Стоимость приходит из мока (5000) — поле разблокируется и заполняется.
    await page.wait_for_function(
        """() => {
            const el = document.getElementById('reward-cost');
            return el && !el.hasAttribute('disabled') && Number(el.value) === 5000;
        }""",
        timeout=10_000,
    )

    await page.locator("#reward-cost-save-btn").click()
    await page.wait_for_timeout(200)

    patches = [c for c in calls if c.path == "/api/user/memealerts/reward" and c.method == "PATCH"]
    assert len(patches) == 1
    assert '"cost":5000' in (patches[0].body or "")


async def test_memealerts_status_cards_poll_right_endpoints(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, "/panel/memealerts")
    polled = {c.path for c in calls if c.path.startswith("/api/user/check/")}
    assert polled == {
        "/api/user/check/memealerts-token",
        "/api/user/check/memealerts-reward",
    }
    # Ровно один начальный опрос на карточку (апгрейд не должен плодить
    # интервалы — регрессия на двойной поллинг).
    counts = Counter((c.method, c.path) for c in calls if c.path.startswith("/api/user/check/"))
    for endpoint in polled:
        assert counts[("GET", endpoint)] == 1, f"{endpoint}: {counts[('GET', endpoint)]} начальных опросов"


# ── /panel/telegram ─────────────────────────────────────────────────────────


async def test_telegram_section_initializes(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await _open(page, front_server_url, "/panel/telegram")

    await page.wait_for_function(
        """() => {
            const main = document.getElementById('telegram-main');
            const toggle = document.getElementById('tg-stream-notif-toggle');
            return main && !main.hidden && toggle && toggle.checked === true;
        }""",
        timeout=10_000,
    )
    # Название чата из мока отображается.
    assert "Мок-канал" in (await page.locator("#tg-stream-chat").text_content() or "")


async def test_telegram_toggle_hits_only_telegram_api(front_page: Page, front_server_url: str) -> None:
    """Регрессия: TG-тумблеры раньше двойным огнём били и в update_settings
    (лишний тост + полный ре-синк чат-бота на каждый клик)."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/telegram")

    await page.locator("#tg-stream-notif-toggle").click()
    await page.wait_for_timeout(300)

    tg_posts = [c for c in calls if c.path == "/api/user/telegram/settings" and c.method == "POST"]
    assert len(tg_posts) == 1, "клик по TG-тумблеру должен давать ровно один POST"
    assert [c for c in calls if c.path == "/api/user/update_settings"] == [], (
        "TG-тумблер не должен дёргать /api/user/update_settings"
    )


async def test_telegram_chat_buttons(front_page: Page, front_server_url: str) -> None:
    """Кнопки подключения/отключения TG-чатов (data-tg-connect/-disconnect)."""
    page = front_page
    page.on("dialog", lambda dialog: dialog.accept())  # confirm() при отключении
    overrides = {
        ("POST", "/api/user/telegram/connect"): (200, {"title": "Мок", "message": "Ссылка создана"}),
    }
    calls = await _open(page, front_server_url, "/panel/telegram", overrides)

    # Мок: stream-чат подключён → кнопка «Отключить» видна, «Добавить в канал» скрыта.
    assert await page.locator("#tg-stream-disconnect-btn").is_visible()
    assert await page.locator("#tg-stream-connect-btns").is_hidden()

    # Отключение чата (confirm авто-принят) → POST disconnect/<scope> + перезагрузка настроек.
    await page.locator("#tg-stream-disconnect-btn").click()
    await page.wait_for_timeout(300)
    assert ("POST", "/api/user/telegram/disconnect/stream") in [(c.method, c.path) for c in calls]

    # Подключение: делаем чат «неподключённым» и жмём «Добавить в канал».
    await page.evaluate(
        """() => {
            document.getElementById('tg-stream-connect-btns').hidden = false;
        }""",
    )
    await page.locator("#tg-stream-connect-btns button").nth(0).click()
    await page.wait_for_timeout(200)
    tg_connects = [c for c in calls if c.path == "/api/user/telegram/connect"]
    assert len(tg_connects) == 1
    assert '"scope":"stream"' in (tg_connects[0].body or "")
    assert '"chat_type":"channel"' in (tg_connects[0].body or "")


async def test_telegram_account_link_buttons(front_page: Page, front_server_url: str) -> None:
    """Личная привязка TG-аккаунта переехала в раздел Telegram:
    мок-юзер привязан → видна «Отвязать», клик уходит в unlink-account."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/telegram")

    assert await page.locator("#tg-unlink-btn").is_visible()
    assert await page.locator("#tg-link-btn").is_hidden()
    assert "mock_tg" in (await page.locator("#tg-username-line").text_content() or "")

    await page.locator("#tg-unlink-btn").click()
    await page.wait_for_timeout(150)
    assert ("POST", "/api/user/telegram/unlink-account") in [(c.method, c.path) for c in calls]
    assert await page.locator("#tg-unlink-btn").is_hidden()
    assert await page.locator("#tg-link-btn").is_visible()


async def test_telegram_save_templates(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, "/panel/telegram")

    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)
    assert ("POST", "/api/user/telegram/settings") in [(c.method, c.path) for c in calls]


async def _wait_stream_buttons(page: Page) -> None:
    """Дождаться заполнения поля кнопок из настроек (loadSettings)."""
    await page.wait_for_function(
        """() => {
            const field = document.getElementById('tg-stream-buttons');
            const status = document.getElementById('tg-stream-buttons-status');
            return field && field.value !== '' && status && status.textContent !== '';
        }""",
        timeout=10_000,
    )


async def test_telegram_stream_buttons_default_list_and_save(front_page: Page, front_server_url: str) -> None:
    """Кнопки под постом о начале стрима: настройку не трогали — в поле список по умолчанию, и
    нетронутое поле не уходит в запрос; изменённое сохраняет «Сохранить шаблон»."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/telegram")
    field = page.locator("#tg-stream-buttons")
    await _wait_stream_buttons(page)
    pills = page.locator("#tg-stream-buttons-preview .tg-button-pill")

    assert await field.input_value() == "Смотреть | {link}"
    assert await pills.all_text_contents() == ["Смотреть"]
    assert "Кнопок: 1 из 8" in (await page.locator("#tg-stream-buttons-status").text_content() or "")

    def tg_posts() -> list[APICall]:
        return [c for c in calls if c.path == "/api/user/telegram/settings" and c.method == "POST"]

    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)
    assert len(tg_posts()) == 1
    assert "stream_buttons" not in (tg_posts()[0].body or "")  # поле не меняли

    await field.fill("Смотреть | {link}\n\nПоддержать | https://boosty.to/q")
    assert await pills.all_text_contents() == ["Смотреть", "Поддержать"]
    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)
    assert len(tg_posts()) == 2
    assert json.loads(tg_posts()[1].body or "{}")["stream_buttons"] == (
        "Смотреть | {link}\n\nПоддержать | https://boosty.to/q"
    )

    # После сохранения список снова «нетронутый»: автосохранение тумблера его не шлёт…
    await page.locator("#tg-stream-notif-toggle").click()
    await page.wait_for_timeout(300)
    assert len(tg_posts()) == 3
    assert "stream_buttons" not in (tg_posts()[2].body or "")
    # …и повторное «Сохранить шаблон» без изменений — тоже.
    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)
    assert len(tg_posts()) == 4
    assert "stream_buttons" not in (tg_posts()[3].body or "")


async def test_telegram_stream_buttons_preview_substitutes_and_flags_broken(
    front_page: Page, front_server_url: str
) -> None:
    """Предпросмотр показывает кнопки с подставленными значениями; кнопка, ссылка которой
    сломается на реальном значении ({category} с пробелом), помечена и посчитана пропущенной."""
    page = front_page
    await _open(page, front_server_url, "/panel/telegram")
    field = page.locator("#tg-stream-buttons")
    await _wait_stream_buttons(page)
    status = page.locator("#tg-stream-buttons-status")
    pills = page.locator("#tg-stream-buttons-preview .tg-button-pill")
    broken = page.locator("#tg-stream-buttons-preview .tg-button-pill-broken")

    # BOM в начале строки и NEL в конце срезаются — тем же набором, что и в API.
    await field.fill("\ufeffСмотреть | https://a.b\x85")
    assert "Кнопок: 1 из 8" in (await status.text_content() or "")
    assert await pills.all_text_contents() == ["Смотреть"]

    await field.fill(
        "Смотреть | {link}\n"
        "Стрим «{title}» | {link}\n"
        "Категория | https://twitch.tv/directory/game/{category}\n"
        "Чат | https://t.me/{login}"
    )
    assert await pills.all_text_contents() == ["Смотреть", "Стрим «Название стрима»", "Категория", "Чат"]
    assert await broken.all_text_contents() == ["Категория"]
    assert "Кнопок: 4 из 8, 1 будет пропущена после подстановки" in (await status.text_content() or "")
    # Ник и ссылка — реальные, из конфига страницы; у помеченной кнопки — объяснение в подсказке.
    assert await pills.nth(0).get_attribute("title") == "https://twitch.tv/mock_user"
    assert await pills.nth(3).get_attribute("title") == "https://t.me/mock_user"
    broken_title = await broken.nth(0).get_attribute("title")
    assert broken_title is not None
    assert broken_title.startswith("Будет пропущена: в ссылке после подстановки пробелы.")


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("\n\nСмотреть", "Строка 3: ожидается «Текст | ссылка»"),
        ("Текст | https://a.b | ещё", "Строка 1: ожидается «Текст | ссылка»"),
        ("| https://a.b", "Строка 1: не заполнен текст кнопки"),
        ("Текст |", "Строка 1: не заполнена ссылка"),
        ("Текст | ftp://a.b", "Строка 1: ссылка должна начинаться с http:// или https:// или tg://"),
        ("Сайт | https://", "Строка 1: в ссылке не заполнен адрес после https://"),
        ("Телега | tg://", "Строка 1: в ссылке не заполнен адрес после tg://"),
        ("Сайт | https://a.b/путь с пробелом", "Строка 1: в ссылке не должно быть пробелов"),
        (
            "Смотреть {nope} | https://a.b",
            "Строка 1: неизвестный плейсхолдер {nope} — доступны {streamer}, {login}, {title}, {category}, {link}",
        ),
        ("а" * 65 + " | https://a.b", "Строка 1: текст кнопки длиннее 64 символов"),
        ("Текст | https://a.b/" + "x" * 244, "Строка 1: ссылка длиннее 255 символов"),
        ("Кноп\x0bка | https://a.b", "Строка 1: в тексте кнопки есть управляющий символ"),
        ("Сайт | https://a.b/\ufeffx", "Строка 1: в ссылке есть невидимый или управляющий символ"),
    ],
)
async def test_telegram_stream_buttons_errors_match_the_api(
    front_page: Page, front_server_url: str, value: str, message: str
) -> None:
    """Панель повторяет правила API: те же случаи, что и в tests/unit/test_stream_buttons.py,
    дают тот же текст с тем же номером строки."""
    page = front_page
    await _open(page, front_server_url, "/panel/telegram")
    await _wait_stream_buttons(page)

    await page.locator("#tg-stream-buttons").fill(value)

    status = page.locator("#tg-stream-buttons-status")
    assert message in (await status.text_content() or "")
    assert "error" in ((await status.get_attribute("class")) or "")


async def test_telegram_stream_buttons_invalid_line_shown_while_typing(front_page: Page, front_server_url: str) -> None:
    """Неверная строка видна под полем сразу — с тем номером строки, что в поле; черновик
    с ошибкой не мешает автосохранению тумблеров."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/telegram")
    await _wait_stream_buttons(page)
    status = page.locator("#tg-stream-buttons-status")

    await page.locator("#tg-stream-buttons").fill("\nСмотреть | {link}\nПоддержать")

    assert "Строка 3: ожидается «Текст | ссылка»" in (await status.text_content() or "")
    assert "error" in ((await status.get_attribute("class")) or "")
    assert await page.locator("#tg-stream-buttons-preview").is_hidden()

    await page.locator("#tg-stream-notif-toggle").click()
    await page.wait_for_timeout(300)
    tg_posts = [c for c in calls if c.path == "/api/user/telegram/settings" and c.method == "POST"]
    assert len(tg_posts) == 1
    assert "stream_buttons" not in (tg_posts[0].body or "")


async def test_telegram_stream_buttons_server_error_is_shown(front_page: Page, front_server_url: str) -> None:
    """API отказал (400): текст ошибки — в тосте, список не считается сохранённым и уйдёт снова."""
    page = front_page
    message = "Ничего не сохранено. Ошибка в списке кнопок: Строка 2: ожидается «Текст | ссылка»."
    expect_console_error(page, "400")
    overrides = {("POST", "/api/user/telegram/settings"): (400, {"title": "Ошибка", "message": message})}
    calls = await _open(page, front_server_url, "/panel/telegram", overrides)
    await _wait_stream_buttons(page)

    await page.locator("#tg-stream-buttons").fill("Смотреть | {link}\nПоддержать")
    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_selector(".notification.error")
    assert message in (await page.locator(".notification.error .notification-body").text_content() or "")

    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)
    tg_posts = [c for c in calls if c.path == "/api/user/telegram/settings" and c.method == "POST"]
    assert len(tg_posts) == 2
    assert json.loads(tg_posts[1].body or "{}")["stream_buttons"] == "Смотреть | {link}\nПоддержать"


async def test_telegram_stream_buttons_empty_setting_means_no_buttons(front_page: Page, front_server_url: str) -> None:
    """Сохранённый пустой список — пустое поле и «Пост выйдет без кнопок», а не список по умолчанию."""
    page = front_page
    settings = {**api_mocks.TELEGRAM_SETTINGS, "stream_buttons": ""}
    calls = await _open(
        page, front_server_url, "/panel/telegram", {("GET", "/api/user/telegram/settings"): (200, settings)}
    )
    await page.wait_for_function(
        "document.getElementById('tg-stream-buttons-status').textContent.includes('без кнопок')", timeout=10_000
    )

    assert await page.locator("#tg-stream-buttons").input_value() == ""
    assert await page.locator("#tg-stream-buttons-preview").is_hidden()
    assert ("GET", "/api/user/telegram/settings") in [(c.method, c.path) for c in calls]


async def _wait_offline_buttons(page: Page) -> None:
    """Дождаться заполнения поля кнопок об окончании из настроек (loadSettings)."""
    await page.wait_for_function(
        "document.getElementById('tg-offline-buttons-status').textContent.includes('Кнопок')", timeout=10_000
    )


def _tg_posts(calls: list[APICall]) -> list[APICall]:
    return [c for c in calls if c.path == "/api/user/telegram/settings" and c.method == "POST"]


async def test_telegram_offline_end_options(front_page: Page, front_server_url: str) -> None:
    """Окончание стрима: четвёртая радиоопция «Отредактировать пост о начале», текст об
    окончании по умолчанию — с названием и длительностью, кнопки под ним — «Канал»."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/telegram")
    await _wait_offline_buttons(page)

    behavior = page.locator("input[name='tg-offline-behavior']")
    assert await behavior.evaluate_all("(inputs) => inputs.map((input) => input.value)") == [
        "keep",
        "delete",
        "message",
        "edit",
    ]
    assert await behavior.evaluate_all(
        "(inputs) => inputs.filter((input) => input.checked).map((input) => input.value)"
    ) == ["keep"]
    labels = [
        text.strip() for text in await page.locator("label:has(input[name='tg-offline-behavior'])").all_text_contents()
    ]
    assert labels[-1] == "Отредактировать пост о начале"

    assert await page.locator("#tg-offline-template").input_value() == (
        "Стрим {title} завершён.\nДлительность: {length}."
    )
    assert await page.locator("#tg-offline-buttons").input_value() == "Канал | {link}"
    assert await page.locator("#tg-offline-buttons-preview .tg-button-pill").all_text_contents() == ["Канал"]
    assert "Кнопок: 1 из 8" in (await page.locator("#tg-offline-buttons-status").text_content() or "")

    # Радио автосохраняется; списки кнопок в автосохранение не попадают.
    await page.locator("input[name='tg-offline-behavior'][value='edit']").check()
    await page.wait_for_timeout(300)
    (post,) = _tg_posts(calls)
    body = json.loads(post.body or "{}")
    assert body["stream_offline_behavior"] == "edit"
    assert "stream_buttons" not in body
    assert "stream_offline_buttons" not in body


async def test_telegram_offline_buttons_saved_only_when_changed(front_page: Page, front_server_url: str) -> None:
    """Кнопки об окончании: нетронутое поле не уходит в запрос, изменённое сохраняет
    «Сохранить шаблоны и кнопки», пустое уходит пустой строкой — сообщение без кнопок."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/telegram")
    await _wait_offline_buttons(page)
    field = page.locator("#tg-offline-buttons")
    pills = page.locator("#tg-offline-buttons-preview .tg-button-pill")
    status = page.locator("#tg-offline-buttons-status")

    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)
    assert len(_tg_posts(calls)) == 1
    assert "stream_offline_buttons" not in (_tg_posts(calls)[0].body or "")

    await field.fill("Клипы | {link}\nЧат | https://t.me/{login}")
    assert await pills.all_text_contents() == ["Клипы", "Чат"]
    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)
    assert json.loads(_tg_posts(calls)[1].body or "{}")["stream_offline_buttons"] == (
        "Клипы | {link}\nЧат | https://t.me/{login}"
    )

    # После сохранения список снова «нетронутый» — повторное сохранение его не шлёт.
    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)
    assert "stream_offline_buttons" not in (_tg_posts(calls)[2].body or "")

    await field.fill("")
    assert "Сообщение выйдет без кнопок" in (await status.text_content() or "")
    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)
    assert json.loads(_tg_posts(calls)[3].body or "{}")["stream_offline_buttons"] == ""


async def test_telegram_both_button_lists_save_together(front_page: Page, front_server_url: str) -> None:
    """Оба списка кнопок — в одном сохранении, каждое в своей настройке."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/telegram")
    await _wait_offline_buttons(page)

    await page.locator("#tg-stream-buttons").fill("Смотреть | {link}\nПоддержать | https://boosty.to/q")
    await page.locator("#tg-offline-buttons").fill("Канал | {link}\nЧат | https://t.me/{login}")
    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)

    (post,) = _tg_posts(calls)
    body = json.loads(post.body or "{}")
    assert body["stream_buttons"] == "Смотреть | {link}\nПоддержать | https://boosty.to/q"
    assert body["stream_offline_buttons"] == "Канал | {link}\nЧат | https://t.me/{login}"


async def test_telegram_offline_settings_restored_from_api(front_page: Page, front_server_url: str) -> None:
    """Сохранённые поведение «edit», свой шаблон об окончании и свои кнопки возвращаются в поля."""
    page = front_page
    settings = {
        **api_mocks.TELEGRAM_SETTINGS,
        "stream_offline_behavior": "edit",
        "stream_offline_message_template": "{streamer}: стрим шёл {length}",
        "stream_offline_buttons": "Клипы | {link}",
    }
    await _open(page, front_server_url, "/panel/telegram", {("GET", "/api/user/telegram/settings"): (200, settings)})
    await _wait_offline_buttons(page)

    assert await page.locator("input[name='tg-offline-behavior'][value='edit']").is_checked()
    assert await page.locator("#tg-offline-template").input_value() == "{streamer}: стрим шёл {length}"
    assert await page.locator("#tg-offline-buttons").input_value() == "Клипы | {link}"
    assert await page.locator("#tg-offline-buttons-preview .tg-button-pill").all_text_contents() == ["Клипы"]


async def test_telegram_offline_buttons_server_error_names_the_list(front_page: Page, front_server_url: str) -> None:
    """API отказал (400): текст ошибки — в тосте, с названием списка об окончании; список
    не считается сохранённым и уйдёт снова."""
    page = front_page
    message = "Ничего не сохранено. Ошибка в списке кнопок об окончании: Строка 1: ожидается «Текст | ссылка»."
    expect_console_error(page, "400")
    overrides = {("POST", "/api/user/telegram/settings"): (400, {"title": "Ошибка", "message": message})}
    calls = await _open(page, front_server_url, "/panel/telegram", overrides)
    await _wait_offline_buttons(page)

    await page.locator("#tg-offline-buttons").fill("Канал")
    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_selector(".notification.error")
    assert message in (await page.locator(".notification.error .notification-body").text_content() or "")

    await page.locator("#tg-save-templates-btn").click()
    await page.wait_for_timeout(150)
    assert json.loads(_tg_posts(calls)[1].body or "{}")["stream_offline_buttons"] == "Канал"


async def test_telegram_clips_orientation_saved(front_page: Page, front_server_url: str) -> None:
    """Формат видео клипа: из настроек отмечен «Горизонтальный»; «Вертикальный» автосохраняется по клику,
    как остальные радио раздела (без кнопки сохранения)."""
    page = front_page
    calls = await _open(page, front_server_url, "/panel/telegram")

    def radio(value: str) -> str:
        return f'input[name="tg-clips-orientation"][value="{value}"]'

    await page.wait_for_function(
        """() => document.querySelector('input[name="tg-clips-orientation"][value="landscape"]').checked""",
        timeout=10_000,
    )
    await page.locator(radio("portrait")).click()
    await page.wait_for_timeout(300)

    tg_posts = [c for c in calls if c.path == "/api/user/telegram/settings" and c.method == "POST"]
    assert len(tg_posts) == 1, "клик по радио формата должен давать ровно один POST"
    assert '"clips_orientation":"portrait"' in (tg_posts[0].body or "")
    assert [c for c in calls if c.path == "/api/user/update_settings"] == []
    # Вход в историю загрузки — из раздела клипов.
    assert await page.locator("#tg-clips-history-link").get_attribute("href") == "/clips-history"


async def test_telegram_clips_choice_row_layout(front_page: Page, front_server_url: str) -> None:
    """«Способ отправки клипов» и «Формат» — в один ряд, каждый на половине ширины, панели одной
    высоты; на узком экране — столбцом."""
    page = front_page
    await _open(page, front_server_url, "/panel/telegram")

    async def measure() -> dict[str, dict[str, float]]:
        return await page.evaluate(
            """() => {
                const box = (el) => {
                    const r = el.getBoundingClientRect();
                    return {x: r.x, y: r.y, width: r.width, height: r.height, right: r.right, bottom: r.bottom};
                };
                const column = (name) => document.querySelector(`input[name="${name}"]`).closest('.toggle-label');
                const panel = (name) => document.querySelector(`input[name="${name}"]`).closest('.overlay-radio-panel');
                return {
                    row: box(document.querySelector('.tg-choice-row')),
                    delivery: box(column('tg-clips-delivery')),
                    format: box(column('tg-clips-orientation')),
                    deliveryPanel: box(panel('tg-clips-delivery')),
                    formatPanel: box(panel('tg-clips-orientation')),
                };
            }"""
        )

    # Подписи: заголовок группы и варианты в порядке следования.
    labels = await page.evaluate(
        """() => {
            const column = document.querySelector('input[name="tg-clips-orientation"]').closest('.toggle-label');
            return [
                column.querySelector(':scope > span').textContent.trim(),
                ...[...column.querySelectorAll('.overlay-radio-option')].map((label) => label.textContent.trim()),
            ];
        }"""
    )
    assert labels == ["Формат", "Вертикальный", "Горизонтальный"]

    wide = await measure()
    assert abs(wide["delivery"]["y"] - wide["format"]["y"]) < 1, "группы должны стоять в одном ряду"
    assert wide["format"]["x"] >= wide["delivery"]["right"], "группы не должны накладываться"
    assert abs(wide["delivery"]["x"] - wide["row"]["x"]) < 1
    assert abs(wide["format"]["right"] - wide["row"]["right"]) < 1
    assert abs(wide["delivery"]["width"] - wide["format"]["width"]) < 1, "каждая группа — половина ширины"
    assert abs(wide["deliveryPanel"]["height"] - wide["formatPanel"]["height"]) < 1, "панели одной высоты"

    await page.set_viewport_size({"width": 480, "height": 900})
    narrow = await measure()
    assert abs(narrow["delivery"]["x"] - narrow["format"]["x"]) < 1, "на узком экране — столбцом"
    assert narrow["format"]["y"] >= narrow["delivery"]["bottom"]


# ── /panel/telegram: раздел клипов — платная функция по подписке Boosty ─────

LOCK_TEXT = "функционал доступен при подписке на бусти"
LOCK_NOTE = "потому что требует дополнительные расходы на сервер. будьте котиками, поддержите разработку ^-^"
# Бывший тестировщик без подписки: автозагрузка включена, чат привязан — настройки сохранены.
LAPSED_SETTINGS: dict = {**api_mocks.TELEGRAM_SETTINGS, "clips_enabled": True, "clips_chat_id": 300}
TG_SETTINGS = "/api/user/telegram/settings"


def _no_clips_keys(body: dict) -> bool:
    return not [key for key in body if key.startswith("clips_")]


async def test_telegram_clips_section_working_for_subscriber(front_page: Page, front_server_url: str) -> None:
    """Подписчик (флаг «Подписан»): раздел клипов рабочий, предложения подписки нет."""
    page = front_page
    await _open(page, front_server_url, "/panel/telegram")

    assert await page.locator(".tg-section-lock").count() == 0
    assert await page.locator("#tg-clips-block").get_attribute("data-locked") is None
    assert await page.locator("#tg-clips-toggle").get_attribute("disabled") is None
    # Чат не подключён — кнопки подключения на месте.
    assert await page.locator("#tg-clips-connect-btns").is_visible()


async def test_telegram_clips_section_locked_without_subscription(front_page: Page, front_server_url: str) -> None:
    """Без флага «Подписан» раздел серый: оба текста предложения и ссылка на Boosty, управление
    выключено, подключение чата и тест клипа недоступны; отключение чата и история остаются."""
    page = front_page
    await _open(page, front_server_url, "/panel/telegram-locked", {("GET", TG_SETTINGS): (200, LAPSED_SETTINGS)})

    lock = page.locator(".tg-section-lock")
    badge = lock.locator("a.boosty-lock-badge")
    assert (await badge.text_content() or "").strip() == LOCK_TEXT
    assert await badge.get_attribute("href") == app_settings.boosty.subscribe_url
    assert await badge.get_attribute("target") == "_blank"
    assert (await page.locator(".tg-section-lock-note").text_content() or "").strip() == LOCK_NOTE
    # Пометка — над серым блоком и вне его затемнения.
    assert await lock.evaluate("el => getComputedStyle(el).opacity") == "1"
    assert await page.locator("#tg-clips-block").get_attribute("data-locked") is not None
    assert await page.locator("#tg-clips-block").evaluate("el => getComputedStyle(el).opacity") == "0.5"

    # Управление выключено: тумблер и все четыре радио; сохранённое состояние показано как есть.
    toggle = page.locator("#tg-clips-toggle")
    assert await toggle.get_attribute("disabled") is not None
    assert await toggle.get_attribute("checked") is not None
    # Тумблер затемнён один раз — блоком (компонент гасит выключенный тумблер сам, внутри блока — не дважды).
    assert await toggle.evaluate("el => getComputedStyle(el).opacity") == "1"
    for radio in await page.locator("#tg-clips-block input[type='radio']").all():
        assert await radio.is_disabled()
    assert await page.locator("#tg-clips-connect-btns").is_hidden()
    assert await page.locator("#tg-clips-test-row").is_hidden()
    assert await page.locator("#tg-clips-disconnect-btn").is_visible()
    history = page.locator("#tg-clips-history-link")
    assert await history.is_visible()
    assert await history.get_attribute("href") == "/clips-history"

    # Соседние разделы — рабочие.
    assert await page.locator("#tg-stream-notif-toggle").get_attribute("disabled") is None
    assert await page.locator("#tg-stickers-toggle").get_attribute("disabled") is None


async def test_telegram_locked_clips_are_not_saved(front_page: Page, front_server_url: str) -> None:
    """Регрессия: тумблер закрытого раздела читается включённым (бывший тестировщик) — раньше каждый
    запрос настроек уходил с clips_* и получал 403, то есть не сохранялось вообще ничего."""
    page = front_page
    calls = await _open(
        page, front_server_url, "/panel/telegram-locked", {("GET", TG_SETTINGS): (200, LAPSED_SETTINGS)}
    )

    # Тумблер выключен на уровне компонента: событие по нему ничего не отправляет.
    await page.locator("#tg-clips-toggle").evaluate("el => el.click()")
    await page.wait_for_timeout(300)
    assert _tg_posts(calls) == []

    # Даже событие радио закрытого раздела (мимо disabled) сохраняет прочие настройки без clips_*.
    await page.locator('input[name="tg-clips-orientation"][value="portrait"]').evaluate(
        "el => el.dispatchEvent(new Event('change', {bubbles: true}))"
    )
    await page.wait_for_timeout(300)
    posts = _tg_posts(calls)
    assert len(posts) == 1
    body = json.loads(posts[0].body or "{}")
    assert _no_clips_keys(body), body
    assert "stream_notification_enabled" in body  # прочие настройки уходят как раньше

    # Обычное сохранение соседнего раздела — тоже без полей clips_*.
    await page.locator("#tg-link-preview-toggle").click()
    await page.wait_for_timeout(300)
    posts = _tg_posts(calls)
    assert len(posts) == 2
    body = json.loads(posts[1].body or "{}")
    assert body["stream_link_preview_enabled"] is False
    assert _no_clips_keys(body), body


async def test_telegram_status_card_polls_once(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, "/panel/telegram")
    polled = {c.path for c in calls if c.path.startswith("/api/user/check/")}
    assert polled == {"/api/user/check/telegram"}
    assert len([c for c in calls if c.path == "/api/user/check/telegram"]) == 1


# ── /panel/telegram: тестовые события («Проверить в Telegram») ──────────────

TEST_DELIVERED = {
    "status": "success",
    "message_id": "5",
    "message_link": "https://t.me/c/100/5",
    "error": None,
    "at": "2026-12-27T22:00:00.500000+00:00",
}
TEST_STATES = "/api/user/telegram/test_event"
TEST_ONLINE_POST = "/api/user/telegram/test_event/stream_online"


def _test_states(**kinds: dict) -> dict:
    return {**api_mocks.TEST_EVENT_STATES, **kinds}


async def _wait_status(page: Page, status_id: str, fragment: str) -> None:
    await page.wait_for_function(
        "([id, text]) => document.getElementById(id).textContent.includes(text)",
        arg=[status_id, fragment],
        timeout=10_000,
    )


async def test_telegram_test_online_saves_form_first_then_waits_for_delivery(
    front_page: Page, front_server_url: str
) -> None:
    """Клик по тесту: сначала форма сохраняется (шаблоны и кнопки — молча, без тоста «Сохранено»),
    затем уходит событие, и строка статуса опросом ждёт результат доставки."""
    page = front_page
    states = _test_states()  # до клика события ещё не было; результат «придёт» после отправки
    overrides = {
        ("POST", TEST_ONLINE_POST): (200, {"title": "Отправлено", "message": "Пост о начале стрима отправлен в чат."}),
        ("GET", TEST_STATES): (200, states),
    }
    calls = await _open(page, front_server_url, "/panel/telegram", overrides)
    await _wait_stream_buttons(page)
    assert await page.locator("#tg-stream-test-row").is_visible()
    assert (await page.locator("#tg-test-status-stream").text_content() or "") == ""

    await page.locator("#tg-stream-buttons").fill("Смотреть | {link}\nПоддержать | https://boosty.to/q")
    await page.locator("[data-tg-test='stream_online']").click()
    await page.wait_for_function("document.getElementById('tg-test-status-stream').textContent.includes('Отправляем')")
    # Кнопка снова активна, когда обработчик закончил: событие отправлено, первый опрос ушёл, ответа ещё нет.
    await page.wait_for_function("document.querySelector('[data-tg-test=\"stream_online\"]').disabled === false")
    assert "Отправляем" in (await page.locator("#tg-test-status-stream").text_content() or "")
    states["stream_online"] = TEST_DELIVERED
    await _wait_status(page, "tg-test-status-stream", "Доставлено")

    order = [(c.method, c.path) for c in calls]
    saves = [i for i, call in enumerate(order) if call == ("POST", "/api/user/telegram/settings")]
    sent = order.index(("POST", TEST_ONLINE_POST))
    assert saves, "форма сохраняется перед тестовым событием"
    assert saves[-1] < sent, "сначала сохранение формы, затем тестовое событие"
    save = next(c for c in calls if c.method == "POST" and c.path == "/api/user/telegram/settings")
    assert json.loads(save.body or "{}")["stream_buttons"] == "Смотреть | {link}\nПоддержать | https://boosty.to/q"

    status = page.locator("#tg-test-status-stream")
    assert "ok" in ((await status.get_attribute("class")) or "")
    assert await status.locator("a").get_attribute("href") == TEST_DELIVERED["message_link"]
    toasts = await page.locator(".notification .notification-body").all_text_contents()
    assert len(toasts) == 1, f"сохранение перед тестом — тихое; тост один, про отправку: {toasts}"
    assert "Пост о начале стрима отправлен" in toasts[0]


async def test_telegram_test_offline_button_follows_behavior(front_page: Page, front_server_url: str) -> None:
    """При «Ничего не делать» теста окончания нет; при edit/delete — кнопка и подсказка, на что она действует."""
    page = front_page
    await _open(page, front_server_url, "/panel/telegram")
    button = page.locator("#tg-test-offline-btn")
    hint = page.locator("#tg-test-offline-hint")

    assert await button.is_hidden()
    assert "Ничего не делать" in (await hint.text_content() or "")

    await page.locator("input[name='tg-offline-behavior'][value='edit']").check()
    await page.wait_for_timeout(200)
    assert await button.is_visible()
    assert "заменит текст тестового поста" in (await hint.text_content() or "")

    await page.locator("input[name='tg-offline-behavior'][value='delete']").check()
    await page.wait_for_timeout(200)
    assert await button.is_visible()
    assert "удалит тестовый пост" in (await hint.text_content() or "")

    await page.locator("input[name='tg-offline-behavior'][value='keep']").check()
    await page.wait_for_timeout(200)
    assert await button.is_hidden()


async def test_telegram_test_offline_delete_result_has_no_post_link(front_page: Page, front_server_url: str) -> None:
    """Итог теста «окончание» при поведении «Удалить» — пост исчез, ссылки на пост нет."""
    page = front_page
    settings = {**api_mocks.TELEGRAM_SETTINGS, "stream_offline_behavior": "delete"}
    states = _test_states(stream_offline={**TEST_DELIVERED, "message_id": None, "message_link": None})
    await _open(
        page,
        front_server_url,
        "/panel/telegram",
        {("GET", "/api/user/telegram/settings"): (200, settings), ("GET", TEST_STATES): (200, states)},
    )

    await _wait_status(page, "tg-test-status-stream", "тестовый пост о начале удалён")
    assert await page.locator("#tg-test-status-stream a").count() == 0


async def test_telegram_test_clip_sends_without_saving_form(front_page: Page, front_server_url: str) -> None:
    """Клип: настройки клипов автосохраняются, форму перед тестом не сохраняем; итог — в строке клипов."""
    page = front_page
    states = _test_states(clip=TEST_DELIVERED)
    overrides = {
        ("GET", "/api/user/telegram/settings"): (200, {**api_mocks.TELEGRAM_SETTINGS, "clips_chat_id": 300}),
        ("POST", "/api/user/telegram/test_event/clip"): (
            200,
            {"title": "Отправлено", "message": "Пост с клипом отправлен в чат."},
        ),
        ("GET", TEST_STATES): (200, states),
    }
    calls = await _open(page, front_server_url, "/panel/telegram", overrides)

    assert await page.locator("#tg-clips-test-row").is_visible()
    await page.locator("[data-tg-test='clip']").click()
    await _wait_status(page, "tg-test-status-clip", "клип уже в чате")

    assert ("POST", "/api/user/telegram/test_event/clip") in [(c.method, c.path) for c in calls]
    assert _tg_posts(calls) == []
    assert await page.locator("#tg-test-status-clip a").get_attribute("href") == TEST_DELIVERED["message_link"]


async def test_telegram_test_failure_shows_reason(front_page: Page, front_server_url: str) -> None:
    """API отказал: причина — в тосте и в строке статуса; событие не считается доставленным."""
    page = front_page
    reason = "На канале нет ни одного клипа — отправить нечего. Создайте клип и повторите."
    expect_console_error(page, "400")
    states = _test_states(
        stream_online={"status": "failed", "error": reason, "message_id": None, "message_link": None, "at": None}
    )
    overrides = {
        ("POST", TEST_ONLINE_POST): (400, {"title": "Ошибка", "message": reason}),
        ("GET", TEST_STATES): (200, states),
    }
    await _open(page, front_server_url, "/panel/telegram", overrides)

    await page.locator("[data-tg-test='stream_online']").click()
    await page.wait_for_selector(".notification.error")
    assert reason in (await page.locator(".notification.error .notification-body").text_content() or "")
    await _wait_status(page, "tg-test-status-stream", "Не доставлено")
    status = page.locator("#tg-test-status-stream")
    assert reason in (await status.text_content() or "")
    assert "error" in ((await status.get_attribute("class")) or "")


async def test_telegram_test_server_error_after_publish_still_waits_for_result(
    front_page: Page, front_server_url: str
) -> None:
    """Сервер упал уже после публикации (500): событие ушло и состояние «в полёте» — панель
    продолжает опрос и показывает итог, а не оставляет «Отправляем…» до перезагрузки."""
    page = front_page
    expect_console_error(page, "500")
    states = _test_states()  # при загрузке события ещё не было: опрос сам не запустится
    overrides = {
        ("POST", TEST_ONLINE_POST): (500, {"title": "Простите, но всё сломалося", "message": "Необработанная ошибка."}),
        ("GET", TEST_STATES): (200, states),
    }
    calls = await _open(page, front_server_url, "/panel/telegram", overrides)
    # Восстановление статуса при загрузке уже прочитало «нет события» — только теперь событие «уходит».
    await page.wait_for_function("document.getElementById('tg-test-status-stream').textContent === ''")
    await page.wait_for_timeout(300)
    assert ("GET", TEST_STATES) in [(c.method, c.path) for c in calls]
    states["stream_online"] = {"status": "sent", "message_id": None, "message_link": None, "error": None, "at": None}

    await page.locator("[data-tg-test='stream_online']").click()
    await page.wait_for_selector(".notification.error")
    assert "всё сломалося" in (await page.locator(".notification.error .notification-header").text_content() or "")
    await _wait_status(page, "tg-test-status-stream", "Отправляем")

    reason = "Bad Request: message to edit not found"
    states["stream_online"] = {
        "status": "failed",
        "error": reason,
        "message_id": None,
        "message_link": None,
        "at": None,
    }
    await _wait_status(page, "tg-test-status-stream", "Не доставлено")
    assert reason in (await page.locator("#tg-test-status-stream").text_content() or "")


async def test_telegram_test_rows_hidden_without_chat(front_page: Page, front_server_url: str) -> None:
    """Без подключённого чата тесты нечего отправлять — ряда с кнопками нет."""
    page = front_page
    settings = {**api_mocks.TELEGRAM_SETTINGS, "stream_chat_id": None, "clips_chat_id": None}
    await _open(page, front_server_url, "/panel/telegram", {("GET", "/api/user/telegram/settings"): (200, settings)})

    assert await page.locator("#tg-stream-test-row").is_hidden()
    assert await page.locator("#tg-clips-test-row").is_hidden()


async def test_telegram_test_restores_latest_result_on_load(front_page: Page, front_server_url: str) -> None:
    """После перезагрузки в строке — последний из отправлявшихся итогов раздела (по времени записи)."""
    page = front_page
    states = _test_states(
        stream_online=TEST_DELIVERED,
        stream_offline={**TEST_DELIVERED, "message_link": "https://t.me/c/100/6", "at": "2026-12-27T22:05:00+00:00"},
    )
    await _open(page, front_server_url, "/panel/telegram", {("GET", TEST_STATES): (200, states)})

    await _wait_status(page, "tg-test-status-stream", "текст об окончании уже в чате")
    assert await page.locator("#tg-test-status-stream a").get_attribute("href") == "https://t.me/c/100/6"


# ── /panel/overlays ─────────────────────────────────────────────────────────


async def test_overlay_controls_and_secret_in_link(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await _open(page, front_server_url, "/panel/overlays")

    assert await page.locator("q0ui-slider").count() == OVERLAY_SLIDERS
    assert await page.locator("q0ui-switch").count() == OVERLAY_SWITCHES
    # Звёздочка — единственный пикер точки у обычного пользователя (вода — приватный оверлей).
    assert await page.locator("q0ui-point-picker").count() == 1

    star_card = page.locator(STAR_CARD)
    link = star_card.locator(".overlay-link")
    link_text = await link.text_content()
    assert "pos=0.5" in (link_text or "")
    assert "length=0.39" in (link_text or "")
    assert "secret=mock-secret" in (link_text or "")  # chat_control включён из разметки

    # Настройки карточки свёрнуты — раскрываем, чтобы пикер стал видимым.
    await star_card.locator(".overlay-toggle-settings").click()
    picker = star_card.locator('q0ui-point-picker[data-param-x="pos"]')

    # Клик: горизонталь — положение, вертикаль — длина ниточки; соседи не задеты.
    await _click_picker(page, picker, 0.25, 0.5)
    text = await link.text_content()
    assert "pos=0.25" in (text or "")
    assert "length=0.5" in (text or "")
    assert "size=16" in (text or "")

    # Клавиатура: стрелка вправо — шаг по горизонтали.
    await picker.press("ArrowRight")
    assert "pos=0.26" in (await link.text_content() or "")

    # Слайдер «Размер» работает как раньше (End = максимум).
    await star_card.locator('q0ui-slider[data-param="size"]').press("End")
    assert "size=256" in (await link.text_content() or "")

    # Выключили управление из чата — секрет из ссылки исчезает.
    await star_card.locator('q0ui-switch[data-param="chat_control"]').click()
    text = await link.text_content()
    assert "chat_control=false" in (text or "")
    assert "secret" not in (text or "")


async def test_overlay_settings_persist_across_reload(front_page: Page, front_server_url: str) -> None:
    """Настройки оверлеев запоминаются локально: после перезагрузки страницы
    значения не сбрасываются к дефолтам разметки."""
    page = front_page
    await _open(page, front_server_url, "/panel/overlays")

    star_card = page.locator(STAR_CARD)
    link = star_card.locator(".overlay-link")
    await star_card.locator(".overlay-toggle-settings").click()
    await _click_picker(page, star_card.locator('q0ui-point-picker[data-param-x="pos"]'), 0.8, 0.2)
    assert "pos=0.8" in (await link.text_content() or "")
    assert "length=0.2" in (await link.text_content() or "")

    # Перезагрузка: пикер восстановлен из локального хранилища, не из разметки.
    await page.reload()
    await page.wait_for_function("!!customElements.get('q0ui-switch')", timeout=15_000)
    await page.wait_for_timeout(400)

    star_card = page.locator(STAR_CARD)
    link_text = await star_card.locator(".overlay-link").text_content()
    assert "pos=0.8" in (link_text or "")
    assert "length=0.2" in (link_text or "")
    assert "pos=0.5" not in (link_text or "")
    picker = star_card.locator("q0ui-point-picker")
    assert await picker.get_attribute("x") == "0.8"
    assert await picker.get_attribute("y") == "0.2"


async def test_overlays_status_cards_and_heat(front_page: Page, front_server_url: str) -> None:
    page = front_page
    # Heat «не установлен» — иначе initHeat прячет .plugin-required с кнопкой.
    overrides = {
        ("GET", "/api/user/check/heat-installed"): (200, {"result": False, "problems": [], "warnings": []}),
    }
    calls = await _open(page, front_server_url, "/panel/overlays", overrides)

    polled = {c.path for c in calls if c.path.startswith("/api/user/check/")}
    assert polled == {"/api/user/check/heat-installed", "/api/user/check/sse"}
    counts = Counter((c.method, c.path) for c in calls if c.path.startswith("/api/user/check/"))
    for endpoint in polled:
        assert counts[("GET", endpoint)] == 1, f"{endpoint}: {counts[('GET', endpoint)]} начальных опросов"

    # Установка Heat (кнопки внутри .plugin-required).
    await page.locator(".plugin-required .install-btn").nth(0).click()
    await page.wait_for_timeout(150)
    assert ("GET", "/api/user/install-heat") in [(c.method, c.path) for c in calls]

    # «Да кто такой этот ваш Heat?!» — раскрытие клипа.
    await page.locator("#wtf-is-heat-link").click()
    assert await page.locator("#wtf-is-heat-clip").is_visible()


# ── Оверлей «Вода» (приватный: карточка только у quantum075) ─────────────────


async def _open_water(page: Page, server_url: str, path: str = "/panel/overlays-water", overrides=None):
    """Карточка «Воды» в конце страницы: cookie-баннер (внизу, появляется через 400мс)
    перехватывал бы клики по её ссылке — считаем согласие уже данным."""
    await page.add_init_script("try { localStorage.setItem('cookie_consent', 'declined'); } catch (e) {}")
    calls = await _open(page, server_url, path, overrides)
    card = page.locator(WATER_CARD)
    await card.locator(".overlay-toggle-settings").click()
    return calls, card, card.locator(".overlay-link")


async def test_water_card_hidden_for_regular_users(front_page: Page, front_server_url: str) -> None:
    await _open(front_page, front_server_url, "/panel/overlays")

    assert await front_page.locator(WATER_CARD).count() == 0
    assert "overlay/water" not in (await front_page.content())


async def test_water_options_rendered_server_side_and_occupied_disabled(
    front_page: Page, front_server_url: str
) -> None:
    """Награды приходят в разметке из редис-кэша (API не спрашивается); занятые фичами бота — disabled."""
    calls, card, link = await _open_water(front_page, front_server_url)

    assert [c for c in calls if c.path == "/api/user/rewards"] == []
    options = [
        (await o.get_attribute("value") or "", (await o.text_content() or "").strip())
        for o in await card.locator(".reward-select option").all()
    ]
    assert options == [
        ("", "— выберите награду —"),
        (WATER_REWARD, "Вылить воду — 5000"),
        ("22222222-2222-4222-8222-222222222222", "Наводнение — 10000 (выключена)"),
        ("33333333-3333-4333-8333-333333333333", "Озвучить текст — 300 (занята: мемкоины)"),
    ]
    assert await card.locator(".reward-select option").nth(3).evaluate("(o) => o.disabled") is True
    assert await card.locator(".reward-select option").nth(1).evaluate("(o) => o.disabled") is False


async def test_water_link_requires_reward_and_carries_all_parameters(front_page: Page, front_server_url: str) -> None:
    page = front_page
    _, card, link = await _open_water(page, front_server_url)
    select = card.locator(".reward-select")

    # Без награды ссылки нет — подсказка; клики по ней ничего не копируют.
    assert "выберите награду" in ((await link.text_content()) or "").lower()
    copied = []
    await page.expose_function("__copied", lambda text: copied.append(text))
    await page.evaluate(
        "() => { navigator.clipboard.writeText = (t) => { window.__copied(t); return Promise.resolve(); }; }"
    )
    await link.click()
    await page.wait_for_timeout(100)
    assert copied == []

    await select.select_option(WATER_REWARD)
    text = await link.text_content()
    assert "overlay/water?" in (text or "")
    assert "channel_id=42" in (text or "")
    assert f"reward_id={WATER_REWARD}" in (text or "")
    assert "color=%231a94cc" in (text or "")
    assert "x=0.5" in (text or "")
    assert "y=0" in (text or "")
    assert "secret=mock-secret" in (text or "")  # data-secret="always": секрет в ссылке всегда

    # Клик копирует ссылку в буфер.
    await link.click()
    await page.wait_for_timeout(100)
    assert len(copied) == 1
    assert f"reward_id={WATER_REWARD}" in copied[0]


async def test_water_point_picker_snaps_to_edge_and_persists(front_page: Page, front_server_url: str) -> None:
    page = front_page
    _, card, link = await _open_water(page, front_server_url)
    await card.locator(".reward-select").select_option(WATER_REWARD)

    await _click_picker(page, card.locator('q0ui-point-picker[data-param-x="x"]'), 0.05, 0.3)

    assert "x=0&y=0.3" in (await link.text_content() or "")
    stored = await page.evaluate("JSON.parse(localStorage.getItem('overlay_cfg:water'))")
    assert stored == {"reward_id": WATER_REWARD, "color": "#1a94cc", "x": 0, "y": 0.3}


async def test_water_refresh_bypasses_cache_and_keeps_selection(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls, card, link = await _open_water(page, front_server_url)
    select = card.locator(".reward-select")
    await select.select_option(WATER_REWARD)
    calls.clear()

    await card.locator(".reward-refresh-btn").click()
    await page.wait_for_function("document.querySelectorAll('.reward-select option').length === 5")

    assert [(c.method, c.path, c.query) for c in calls if c.path == "/api/user/rewards"] == [
        ("GET", "/api/user/rewards", "force_refresh=1")
    ]
    assert await select.input_value() == WATER_REWARD  # выбор пережил обновление списка
    labels = [(await o.text_content() or "").strip() for o in await select.locator("option").all()]
    assert "Цунами — 20000" in labels  # новая награда — только из ответа API
    assert f"reward_id={WATER_REWARD}" in (await link.text_content() or "")
    # Занятая награда осталась недоступной и после обновления.
    assert await select.locator("option").nth(3).evaluate("(o) => o.disabled") is True


async def test_water_cold_cache_fetches_rewards_once_without_force(front_page: Page, front_server_url: str) -> None:
    """Кэш наград был холодным: карточка пришла без вариантов — фронт дотягивает список сам."""
    page = front_page
    calls, card, link = await _open_water(page, front_server_url, "/panel/overlays-water-cold")

    await page.wait_for_function("document.querySelectorAll('.reward-select option').length === 5")
    await page.wait_for_timeout(200)
    assert [(c.method, c.query) for c in calls if c.path == "/api/user/rewards"] == [("GET", "")]
    assert await card.locator(".reward-select").input_value() == ""
    assert "выберите награду" in ((await link.text_content()) or "").lower()


async def test_water_cold_cache_restores_saved_reward(front_page: Page, front_server_url: str) -> None:
    """Выбранная награда помнится локально: после холодного рендера она подставляется,
    как только список дотянется."""
    page = front_page
    await _open_water(page, front_server_url)  # тёплый рендер: выбираем награду
    await page.locator(f"{WATER_CARD} .reward-select").select_option(WATER_REWARD)

    calls, card, link = await _open_water(page, front_server_url, "/panel/overlays-water-cold")
    await page.wait_for_function("document.querySelectorAll('.reward-select option').length === 5")

    assert await card.locator(".reward-select").input_value() == WATER_REWARD
    assert f"reward_id={WATER_REWARD}" in (await link.text_content() or "")
    assert len([c for c in calls if c.path == "/api/user/rewards"]) == 1


async def test_water_saved_reward_occupied_by_bot_feature_is_not_restored(
    front_page: Page, front_server_url: str
) -> None:
    """Награда, выбранная раньше, теперь занята фичой бота: сохранённый выбор не
    подставляется (для оверлея такая награда не сработает), ссылка не собирается."""
    page = front_page
    await page.add_init_script(
        f"localStorage.setItem('overlay_cfg:water', JSON.stringify({{reward_id: '{OCCUPIED_REWARD}'}}))"
    )
    _, card, link = await _open_water(page, front_server_url)

    assert await card.locator(".reward-select").input_value() == ""
    assert "выберите награду" in ((await link.text_content()) or "").lower()
    copied = []
    await page.expose_function("__copied", lambda text: copied.append(text))
    await page.evaluate(
        "() => { navigator.clipboard.writeText = (t) => { window.__copied(t); return Promise.resolve(); }; }"
    )
    await link.click()
    await page.wait_for_timeout(100)
    assert copied == []


async def test_water_saved_reward_deleted_on_twitch_is_not_restored(front_page: Page, front_server_url: str) -> None:
    """То же после обновления списка: сохранённой награды нет в свежем списке — выбор пуст."""
    page = front_page
    await page.add_init_script(
        f"localStorage.setItem('overlay_cfg:water', JSON.stringify({{reward_id: '{WATER_REWARD}'}}))"
    )
    remaining = api_mocks.REWARDS[1:]  # «Вылить воду» удалена на Twitch, пока страница была закрыта
    _, card, link = await _open_water(
        page, front_server_url, "/panel/overlays-water-cold", overrides={("GET", "/api/user/rewards"): (200, remaining)}
    )
    await page.wait_for_function("document.querySelectorAll('.reward-select option').length === 4")

    assert await card.locator(".reward-select").input_value() == ""
    assert "выберите награду" in ((await link.text_content()) or "").lower()


async def test_water_refresh_failure_shows_notification(front_page: Page, front_server_url: str) -> None:
    page = front_page
    message = "Токен Twitch недействителен. Выйдите из аккаунта и войдите снова."
    expect_console_error(page, "400")
    _, card, _ = await _open_water(
        page, front_server_url, overrides={("GET", "/api/user/rewards"): (400, {"title": "Ошибка", "message": message})}
    )

    await card.locator(".reward-refresh-btn").click()
    await page.wait_for_selector(".notification.error")

    assert message in (await page.locator(".notification.error .notification-body").text_content() or "")
    # Список не сломан, кнопка снова доступна.
    assert await card.locator(".reward-select option").count() == 4
    assert await card.locator(".reward-refresh-btn").is_enabled()


# ── /panel/other ────────────────────────────────────────────────────────────


async def test_other_reset_secret_and_steam(front_page: Page, front_server_url: str) -> None:
    page = front_page
    calls = await _open(page, front_server_url, "/panel/other")

    # Сброс ключа оверлеев.
    await page.locator("#reset-overlay-secret-btn").click()
    await page.wait_for_timeout(150)
    assert ("POST", "/api/user/overlay/reset-secret") in [(c.method, c.path) for c in calls]

    # Отвязка Steam: запрос + кнопка «Привязать» (ссылка) проявляется
    # (мок-юзер со steam_id из каталога).
    await page.locator("#steam-unlink-btn").click()
    await page.wait_for_timeout(150)
    assert ("POST", "/api/user/steam/unlink") in [(c.method, c.path) for c in calls]
    assert await page.locator("#steam-unlink-btn").is_hidden()
    assert await page.locator("#steam-link").is_visible()


# ── Меню пользователя / баланс ──────────────────────────────────────────────


def test_user_menu_balance_history_item() -> None:
    """«История баланса» в меню только при ненулевом балансе; ссылка
    AI-стикеров ведёт на новый путь раздела панели."""
    from tests.front.pages import TEMPLATES_ENV, MockRequest, make_user

    def render(balance: int) -> str:
        return TEMPLATES_ENV.get_template("base.html").render(
            request=MockRequest("http://mock/"), user=make_user(balance=balance)
        )

    assert "/balance-history" in render(50)
    assert "/panel/ai-stickers" in render(50)

    zero = render(0)
    assert "/balance-history" not in zero


async def test_balance_history_banner(front_page: Page, front_server_url: str) -> None:
    await front_page.goto(front_server_url.rstrip("/") + "/balance-history")
    banner = front_page.locator(".balance-current-banner")
    assert await banner.is_visible()
    assert "100" in (await banner.text_content() or "")


# ── Смоуки прочих страниц ───────────────────────────────────────────────────


async def test_main_page_smoke(front_page: Page, front_server_url: str) -> None:
    await front_page.goto(front_server_url)
    await front_page.wait_for_selector("#twitchLoginBtn")


async def test_ui_demo_smoke(front_page: Page, front_server_url: str) -> None:
    await front_page.goto(front_server_url + "ui-demo")
    await front_page.wait_for_function("!!customElements.get('q0ui-switch')", timeout=15_000)
    assert await front_page.locator("q0ui-switch").count() >= 3
