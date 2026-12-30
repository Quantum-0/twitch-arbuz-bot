# ruff: noqa: S101, ARG001, ARG002

import re
from base64 import b64encode

import pytest

from config import settings
from tests.unit.test_star_images_panel import panel_deps

_MONTH_YEAR = re.compile(r"^[А-ЯЁ][а-яё]+ \d{4}$")  # «Декабрь 2026»


@pytest.mark.asyncio
async def test_openapi(client):
    resp = await client.get("/docs")
    assert resp.status_code == 200
    resp = await client.get("/openapi.json")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_unauthorized_index_page(client):
    """Неавторизованный `/` — лендинг с согласиями (ФЗ-152), без редиректа."""
    resp = await client.get("/")
    assert resp.status_code == 200
    assert 'id="twitchLoginBtn"' in resp.text


@pytest.mark.asyncio
async def test_authorized_index_page(client, test_user_cookie):
    resp = await client.get("/", cookies=test_user_cookie)
    assert resp.status_code == 307
    assert resp.next_request.url.path == "/panel"


@pytest.mark.asyncio
async def test_admin_api_not_authorized(client):
    resp = await client.post("/api/admin/add_to_beta_test?twitch_login=test")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_admin_api_cookie(client, test_user_cookie):
    resp = await client.post("/api/admin/add_to_beta_test?twitch_login=test", cookies=test_user_cookie)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_admin_api_invalid_creds(client):
    encoded_credentials = b64encode(b"random_user:random_password").decode("utf-8")
    authorization_header = f"Basic {encoded_credentials}"
    headers = {"Authorization": authorization_header}
    resp = await client.post("/api/admin/add_to_beta_test?twitch_login=test", headers=headers)
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_admin_api_valid_creds(client):
    encoded_credentials = b64encode(
        f"{settings.app.admin_api_login}:{settings.app.admin_api_password.get_secret_value()}".encode()
    ).decode("utf-8")
    authorization_header = f"Basic {encoded_credentials}"
    headers = {"Authorization": authorization_header}
    resp = await client.post("/api/admin/add_to_beta_test?twitch_login=test", headers=headers)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_admin_api_valid_creds_and_cookie(client, test_user_cookie):
    encoded_credentials = b64encode(
        f"{settings.app.admin_api_login}:{settings.app.admin_api_password.get_secret_value()}".encode()
    ).decode("utf-8")
    authorization_header = f"Basic {encoded_credentials}"
    headers = {"Authorization": authorization_header}
    resp = await client.post(
        "/api/admin/add_to_beta_test?twitch_login=test",
        headers=headers,
        cookies=test_user_cookie,
    )
    assert resp.status_code == 200


@pytest.mark.asyncio(loop_scope="session")
async def test_get_streamers(client, test_user):
    """/streamers — заглушка: список грузится через /api/user/streamers (streamers.js)."""
    resp = await client.get("/streamers")
    assert resp.status_code == 200
    assert "/static/js/streamers.js" in resp.text


@pytest.mark.asyncio
async def test_debug_anonymous_is_401(client):
    resp = await client.get("/debug")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_debug_forbidden_for_regular_user(client, user_auth_mock):
    resp = await client.get("/debug")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_debug_forbidden_for_beta_tester(client, user_auth_mock, test_user):
    """Бета-тестер — не штат: раньше этого было достаточно для доступа к отладочной странице."""
    test_user.in_beta_test = True

    resp = await client.get("/debug")

    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_debug_ok_for_staff(client, user_auth_mock, test_user):
    """/debug для штатного (модератора): Provide-зависимости подменяем через override,
    ключ берём из сигнатуры роута (каждый Provide[...] — уникальный объект)."""
    import inspect

    from main import app
    from routers.web.pages import debug_page
    from utils.reference_moderation import REFERENCE_MODERATOR_LOGINS

    # Не создатель: стейт показывается канала самого зрителя, а не захардкоженного.
    staff_login = sorted(REFERENCE_MODERATOR_LOGINS - {"quantum075"})[0]
    test_user.login_name = staff_login
    requested_channels: list[str | None] = []

    class _FakeStateManager:
        async def get_all_from_channel(self, *, channel=None):
            requested_channels.append(channel)
            return
            yield  # noqa — маркер асинхронного генератора без значений

    class _FakeChatBot:
        async def get_last_active_users(self, user):
            return []

    sig = inspect.signature(debug_page)
    fakes = {"chat_bot": _FakeChatBot(), "state_manager": _FakeStateManager()}
    override_keys = []
    for param_name, fake in fakes.items():
        dep = sig.parameters[param_name].annotation.__metadata__[0].dependency
        app.dependency_overrides[dep] = _override(fake)
        override_keys.append(dep)
    try:
        resp = await client.get("/debug")
    finally:
        for dep in override_keys:
            app.dependency_overrides.pop(dep, None)

    assert resp.status_code == 200
    assert "State Manager" in resp.text
    assert requested_channels == [staff_login, None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["/panel", "/panel/chatbot", "/panel/memealerts", "/panel/telegram", "/panel/overlays", "/panel/other"],
)
async def test_panel_pages(client, user_auth_mock, path):
    # /panel/overlays читает boosty/star_images из контейнера: без подмены — настоящая БД.
    with panel_deps():
        resp = await client.get(path)
    assert resp.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["/panel", "/panel/chatbot", "/panel/memealerts", "/panel/telegram", "/panel/overlays", "/panel/other"],
)
async def test_panel_pages_anonymous_redirect(client, path):
    resp = await client.get(path)
    assert resp.status_code == 307
    assert resp.next_request.url.path == "/"


@pytest.mark.asyncio
async def test_panel_hub_contains_section_links(client, user_auth_mock):
    resp = await client.get("/panel")
    assert resp.status_code == 200
    for href in (
        "/panel/chatbot",
        "/panel/memealerts",
        "/panel/telegram",
        "/panel/ai-stickers",
        "/panel/tts",
        "/panel/overlays",
        "/panel/other",
        "https://resizer.quantum0.ru",
        "https://cut.quantum0.ru",
    ):
        assert href in resp.text


@pytest.mark.asyncio
async def test_panel_unknown_section_404(client, user_auth_mock):
    resp = await client.get("/panel/unknown-section")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_panel_section_renders_template(client, user_auth_mock):
    resp = await client.get("/panel/chatbot")
    assert resp.status_code == 200
    assert "cmd-category-interactions" in resp.text
    assert "toggle-all-btn" in resp.text


@pytest.mark.asyncio
async def test_old_settings_pages_redirect(client, user_auth_mock):
    """/ai-stickers и /tts переехали в разделы панели — со старых путей редирект."""
    resp = await client.get("/ai-stickers")
    assert resp.status_code == 307
    assert resp.next_request.url.path == "/panel/ai-stickers"

    resp = await client.get("/tts")
    assert resp.status_code == 307
    assert resp.next_request.url.path == "/panel/tts"


@pytest.mark.asyncio
async def test_panel_ai_stickers_and_tts_pages(client, user_auth_mock):
    resp = await client.get("/panel/ai-stickers")
    assert resp.status_code == 200
    resp = await client.get("/panel/tts")
    assert resp.status_code == 200


# ── Riot: закрытая бета на уровне страниц (docs/riot.md, «Что видит канал вне беты») ──

RIOT_PAGE_MARKERS = (
    "riot-legal",
    "isn't endorsed by Riot Games",
    "не одобрен Riot Games",
    "riot-block",
    "riot-id-input",
    "Войти через Riot",
    "cmd-category-riot",
)
LEGAL = 'class="riot-legal"'
RIOT_ALIASES = ("!ранг", "!тег", "!матч", "!катки", "!чемпионы", "!последняя")
RIOT_FLAGS = (
    "enable_riot_rank",
    "enable_riot_tag",
    "enable_riot_match",
    "enable_riot_recent",
    "enable_riot_mains",
    "enable_riot_last",
)


def _override(value):
    """Override зависимости без параметров (callable с параметром FastAPI зовёт как factory)."""

    def override():
        return value

    return override


@pytest.mark.asyncio
async def test_pages_hide_riot_outside_beta(client, user_auth_mock, monkeypatch):
    """Логин вне RIOT_BETA_USERS: ни дисклеймера, ни блока привязки, ни категории команд."""
    monkeypatch.setattr(settings.riot, "beta_users", "somebody_else")
    for path in ("/panel", "/panel/other", "/panel/chatbot", "/kinda_roadmap", "/about"):
        resp = await client.get(path)
        assert resp.status_code == 200, path
        for marker in RIOT_PAGE_MARKERS:
            assert marker not in resp.text, f"{path}: {marker}"


@pytest.mark.asyncio
@pytest.mark.parametrize("beta_users", ["somebody_else", "*"])
async def test_regular_pages_never_carry_disclaimer(client, monkeypatch, beta_users):
    """Дисклеймер Riot живёт только в секциях Riot — обычные страницы чисты даже при открытой бете."""
    monkeypatch.setattr(settings.riot, "beta_users", beta_users)
    for path in ("/", "/faq", "/kinda_roadmap", "/about"):
        resp = await client.get(path)
        assert resp.status_code == 200, path
        assert LEGAL not in resp.text, path
        assert "не одобрен Riot Games" not in resp.text, path


@pytest.mark.asyncio
async def test_beta_user_sees_disclaimer_in_riot_sections(client, user_auth_mock, test_user, monkeypatch):
    """Бета-тестер: дисклеймер ровно по одному в секции Riot обеих страниц панели."""
    monkeypatch.setattr(settings.riot, "beta_users", test_user.login_name)

    other = await client.get("/panel/other")
    assert 'id="riot-block"' in other.text
    assert 'id="riot-id-input"' in other.text
    assert other.text.count(LEGAL) == 1

    chatbot = await client.get("/panel/chatbot")
    assert 'id="cmd-category-riot"' in chatbot.text
    assert chatbot.text.count(LEGAL) == 1

    for path in ("/kinda_roadmap", "/about"):
        assert LEGAL not in (await client.get(path)).text, path


@pytest.mark.asyncio
async def test_cmdlist_omits_riot_commands_outside_beta(client, user_auth_mock, test_user, db_session, monkeypatch):
    """Вне беты Riot-команд нет и в /cmdlist — даже с включёнными тумблерами."""
    import inspect
    from types import SimpleNamespace

    from main import app
    from routers.security_helpers import user_auth_optional
    from routers.web.pages import command_list_page
    from twitch.chat.command_manager import CommandsManager
    from twitch.chat.commands.riot import RIOT_COMMANDS
    from twitch.state_manager import InMemoryStateManager

    async with db_session.begin_nested():
        for flag in RIOT_FLAGS:
            setattr(test_user.settings, flag, True)

    async def send(chat, message):  # noqa: ARG001
        pass

    manager = CommandsManager(InMemoryStateManager(), send, None)
    for command in RIOT_COMMANDS:  # команды только перечисляются, не выполняются
        manager.register(command, riot_integration=object())

    sig = inspect.signature(command_list_page)
    overrides = {
        sig.parameters["chat_bot"].annotation.__metadata__[0].dependency: SimpleNamespace(
            get_commands=manager.get_commands_of_user
        ),
        sig.parameters["cache"].annotation.__metadata__[0].dependency: SimpleNamespace(_r=None),
    }
    for dependency, value in overrides.items():
        app.dependency_overrides[dependency] = _override(value)
    try:
        monkeypatch.setattr(settings.riot, "beta_users", "somebody_else")
        resp = await client.get("/cmdlist", params={"streamer": test_user.login_name})
        assert resp.status_code == 200, resp.text[:300]
        assert test_user.login_name in resp.text
        for alias in RIOT_ALIASES:
            assert alias not in resp.text, alias
        assert LEGAL not in resp.text

        monkeypatch.setattr(settings.riot, "beta_users", test_user.login_name)
        resp = await client.get("/cmdlist", params={"streamer": test_user.login_name})
        for alias in RIOT_ALIASES:
            assert alias in resp.text, alias
        # Дисклеймер — про содержание страницы (Riot-команды канала), под таблицей команд
        assert resp.text.count(LEGAL) == 1
        assert resp.text.index("</table>") < resp.text.index(LEGAL)

        # Он не зависит от того, кто смотрит: аноним на той же странице видит его тоже
        app.dependency_overrides.pop(user_auth_optional, None)
        resp = await client.get("/cmdlist", params={"streamer": test_user.login_name})
        assert resp.text.count(LEGAL) == 1
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)


@pytest.mark.asyncio
async def test_cmdlist_unknown_streamer_is_404(client, user_auth_mock):
    """Незнакомый логин — настоящий 404: раньше HTTPException возвращался из ручки и уезжал с кодом 200."""
    import inspect
    from types import SimpleNamespace

    from main import app
    from routers.web.pages import command_list_page

    sig = inspect.signature(command_list_page)
    overrides = {
        sig.parameters["chat_bot"].annotation.__metadata__[0].dependency: SimpleNamespace(get_commands=None),
        sig.parameters["cache"].annotation.__metadata__[0].dependency: SimpleNamespace(),
    }
    for dependency, value in overrides.items():
        app.dependency_overrides[dependency] = _override(value)
    try:
        resp = await client.get("/cmdlist", params={"streamer": "ghost"})
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_todo(client, user_auth_mock):
    resp = await client.get("/kinda_roadmap")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_roadmap_one_entry_per_month(client, user_auth_mock):
    """Один месяц — одна запись (AGENTS.md, «Roadmap»): новый пункт дописывается в существующую запись.

    Проверяются только даты вида «<Месяц Год>»: ручные записи владельца за 2025 год с диапазоном
    дней («27-31 июля 2025») могут повторяться.
    """
    resp = await client.get("/kinda_roadmap")
    assert resp.status_code == 200
    dates = re.findall(r'roadmap-circle">(.*?)</div>', resp.text)
    assert dates, "даты не нашлись — поменялась вёрстка `templates/roadmap.html`"
    months = [date for date in dates if _MONTH_YEAR.match(date)]
    duplicated = sorted({month for month in months if months.count(month) > 1})
    assert not duplicated, f"несколько записей за один месяц: {duplicated}"


@pytest.mark.asyncio
async def test_memealerts_tutorial_removed(client, user_auth_mock):
    """Старый туториал ручной интеграции удалён."""
    resp = await client.get("/memealerts-tutorial")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_about(client, user_auth_mock):
    resp = await client.get("/about")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_admin_frontend_no_auth(client, user_auth_mock):
    resp = await client.get("/admin")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_admin_frontend_invalid_user(client, user_auth_mock):
    encoded_credentials = b64encode(
        f"{settings.app.admin_api_login}:{settings.app.admin_api_password.get_secret_value()}".encode()
    ).decode("utf-8")
    authorization_header = f"Basic {encoded_credentials}"
    headers = {"Authorization": authorization_header}
    resp = await client.get("/admin", headers=headers)
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_admin_frontend_valid_user(client, user_auth_mock, test_user):
    test_user.login_name = "quantum075"
    encoded_credentials = b64encode(
        f"{settings.app.admin_api_login}:{settings.app.admin_api_password.get_secret_value()}".encode()
    ).decode("utf-8")
    authorization_header = f"Basic {encoded_credentials}"
    headers = {"Authorization": authorization_header}
    resp = await client.get("/admin", headers=headers)
    assert resp.status_code == 200
