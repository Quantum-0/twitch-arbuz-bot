# ruff: noqa: S101, ARG001, ARG002

"""Юнит-тесты StreamNotificationsService: шаблоны, перезапуск стрима, отложенное окончание."""

import asyncio
import html
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY

import pytest
from apscheduler.jobstores.base import JobLookupError

from schemas.twitch import StreamOfflineEventSchema, StreamOnlineEventSchema
from services.cache import Cache
from services.stream_notifications import (
    _DEFERRED_OFFLINE_JOB_PREFIX,
    _DEFERRED_OFFLINE_MAX_ATTEMPTS,
    _STREAM_RESTART_TEXT,
    DEFAULT_STREAM_OFFLINE_TEMPLATE,
    StreamNotificationsService,
    format_stream_length,
    parse_stream_meta,
    process_deferred_stream_offline,
    render_stream_offline_message,
    render_stream_online_message,
    render_stream_restart_message,
    stream_offline_values,
)
from services.telegram_gateway import TelegramGateway
from services.telegram_test_events import (
    TEST_KEEP_MESSAGE,
    TEST_ONLINE_REQUIRED_MESSAGE,
    TEST_UNAVAILABLE_MESSAGE,
    TestEventError,
    TestEventKind,
)
from tests.unit.fixtures.fake_redis import FakeRedis
from utils.observability import spawn_logged_task

USER_ID = 7


class FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class FakeSession:
    """AsyncSession-эмуляция: execute всегда возвращает один и тот же объект."""

    def __init__(self, value):
        self.value = value
        self.statements = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, stmt):
        self.statements.append(stmt)
        return FakeResult(self.value)

    async def commit(self):
        pass


class FakeScheduler:
    def __init__(self):
        self.jobs: dict[str, dict] = {}
        self.removed: list[str] = []

    def add_job(self, func, *, trigger, run_date, id, replace_existing=False, misfire_grace_time=None, kwargs=None):  # noqa: A002
        self.jobs[id] = {"func": func, "trigger": trigger, "run_date": run_date, "kwargs": kwargs or {}}

    def remove_job(self, id):  # noqa: A002
        if id not in self.jobs:
            raise JobLookupError(id)
        self.removed.append(id)
        del self.jobs[id]


class FakeMQTT:
    def __init__(self):
        self.published: list[tuple[str, dict]] = []

    async def publish(self, topic, payload, *, qos: int = 0):  # noqa: ARG002 — сигнатура как у MQTTClient
        self.published.append((topic, payload))


class FakeTwitch:
    def __init__(self, streams=None, error=False):
        self.streams = streams or {}
        self.error = error
        self.calls = 0

    async def get_streams(self, users):
        self.calls += 1
        if self.error:
            raise RuntimeError("helix unavailable")
        return self.streams


class _HashableNS(SimpleNamespace):
    """SimpleNamespace с хэшем по идентичности — можно класть ключом в dict (как User)."""

    def __hash__(self):
        return id(self)

    def __eq__(self, other):
        return self is other


def make_tg(**overrides) -> SimpleNamespace:
    fields = {
        "stream_notification_enabled": True,
        "stream_chat_id": "100",
        "stream_message_template": None,
        "stream_buttons": None,
        "stream_offline_behavior": "keep",
        "stream_offline_message_template": None,
        "stream_offline_buttons": None,
        "stream_restart_message_template": None,
        "stream_restart_behavior": None,
        "stream_link_preview_enabled": True,
        "last_stream_message_id": "55",
        "last_stream_offline_message_id": None,
        "last_stream_meta": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def make_user(tg=None, **overrides) -> SimpleNamespace:
    fields = {"id": USER_ID, "login_name": "quantum075", "twitch_id": "200", "telegram": tg}
    fields.update(overrides)
    return _HashableNS(**fields)


def online_payload(user_id=200, started_at=None) -> SimpleNamespace:
    return SimpleNamespace(
        event=StreamOnlineEventSchema(
            id="stream-1",
            broadcaster_user_id=user_id,
            broadcaster_user_login="quantum075",
            broadcaster_user_name="Quantum075",
            type="live",
            started_at=started_at or datetime.now(UTC),
        )
    )


def offline_payload(user_id=200) -> SimpleNamespace:
    return SimpleNamespace(
        event=StreamOfflineEventSchema(
            broadcaster_user_id=user_id,
            broadcaster_user_login="quantum075",
            broadcaster_user_name="Quantum075",
        )
    )


def make_service(user, *, twitch=None, mqtt=None, cache=None):
    session = FakeSession(user)
    service = StreamNotificationsService(
        twitch=twitch or FakeTwitch(),
        db_session_factory=lambda: session,
        telegram=TelegramGateway(mqtt or FakeMQTT()),
        cache=cache,
    )
    return service, session


# Данные стрима, сохранённые при отправке поста о начале (last_stream_meta), и момент
# события stream.offline: стрим шёл с 15:00 до 17:15 по UTC.
META = {
    "streamer": "Quantum075",
    "login": "quantum075",
    "title": "Вечерний стрим",
    "category": "Just Chatting",
    "started_at": "2026-12-26T15:00:00+00:00",
}
OFFLINE_AT = datetime(2026, 12, 26, 17, 15, tzinfo=UTC)
END_TEXT = "Стрим Вечерний стрим завершён.\nДлительность: 2ч 15м."
CHANNEL_BUTTON = {"text": "Канал", "url": "https://twitch.tv/quantum075"}


def offline_values(tg, offline_at=OFFLINE_AT) -> dict:
    return stream_offline_values(make_user(tg), tg, offline_at)


def saved_meta(session) -> dict | None:
    """last_stream_meta из UPDATE, прошедших через фейковую сессию (None — не сохранялся)."""
    for stmt in session.statements:
        params = stmt.compile().params
        if "last_stream_meta" in params:
            return params["last_stream_meta"]
    return None


@pytest.fixture
def fake_container(monkeypatch):
    """container_runtime.get_container → фейковый контейнер с FakeScheduler."""
    scheduler = FakeScheduler()
    holder = SimpleNamespace(scheduler=lambda: scheduler, stream_notifications=lambda: None)
    monkeypatch.setattr("container_runtime.get_container", lambda: holder)
    holder.scheduler_obj = scheduler
    return holder


@asynccontextmanager
async def fire_and_forget_scope():
    """Дождаться fire-and-forget задач, созданных внутри блока @_task_wrapper-хендлером.

    Session-loop общий для всех тестов (conftest), и в нём могут жить фоновые
    задачи от предыдущих файлов — ждём только задачи, появившиеся после входа
    в блок, иначе зависнем на «чужой» бесконечной задаче.

    Упавшая задача роняет тест: хендлеры fire-and-forget, и без этого падение
    видно только в логе (``spawn_logged_task``), а тест проходит.
    """
    me = asyncio.current_task()
    before = {t for t in asyncio.all_tasks() if t is not me}
    yield
    created: list[asyncio.Task] = []
    for _ in range(50):
        pending = [t for t in asyncio.all_tasks() if t is not me and t not in before and not t.done()]
        created.extend(task for task in pending if task not in created)
        if not pending:
            break
        await asyncio.gather(*pending, return_exceptions=True)
    failures = [error for task in created if task.done() and not task.cancelled() and (error := task.exception())]
    if failures:
        raise failures[0]


async def test_fire_and_forget_scope_fails_the_test_when_the_task_crashes(caplog):
    """Самопроверка хелпера: упавшая фоновая задача роняет тест, а не глотается."""
    caplog.set_level(logging.ERROR, logger="utils.observability")

    async def crash() -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        async with fire_and_forget_scope():
            spawn_logged_task(crash())


# ----------------------------------------------------------------------
# Шаблоны сообщений (чистые функции)
# ----------------------------------------------------------------------


def test_render_online_default_includes_title_category_link():
    tg = make_tg()
    text = render_stream_online_message(tg, "Quantum075", "Тестовый стрим", "Just Chatting", "https://twitch.tv/q")
    assert text.startswith("🔴 Quantum075 начинает стрим!")
    assert "Тестовый стрим" in text
    assert "Just Chatting" in text
    assert text.endswith("https://twitch.tv/q")


def test_render_online_custom_template():
    tg = make_tg(stream_message_template="{streamer} играет {title} в {category}: {link}")
    text = render_stream_online_message(tg, "Q", "T", "C", "L")
    assert text == "Q играет T в C: L"


def test_render_online_invalid_placeholder_falls_back_to_default():
    tg = make_tg(stream_message_template="{unknown_key}")
    text = render_stream_online_message(tg, "Q", "T", "C", "L")
    assert text.startswith("🔴 Q начинает стрим!")
    assert "L" in text


def test_render_online_template_accepts_login():
    """``{login}`` можно писать и в шаблоне поста — раньше такой шаблон молча падал на дефолт."""
    tg = make_tg(stream_message_template="{streamer} на twitch.tv/{login}")
    assert render_stream_online_message(tg, "Quantum075", "T", "C", "L", login="quantum075") == (
        "Quantum075 на twitch.tv/quantum075"
    )


def test_panel_shows_the_same_default_offline_text():
    """Панель показывает тот же текст, что уйдёт в Telegram при пустом шаблоне: и JS-константа,
    и placeholder в шаблоне страницы."""
    panel_dir = Path(__file__).resolve().parents[2]
    match = re.search(
        r"^const TG_DEFAULT_OFFLINE_TEMPLATE = (.+);$",
        (panel_dir / "static" / "js" / "panel-telegram.js").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert match is not None
    assert json.loads(match.group(1)) == DEFAULT_STREAM_OFFLINE_TEMPLATE

    placeholder = re.search(
        r'id="tg-offline-template"[^>]*placeholder="([^"]*)"',
        (panel_dir / "templates" / "panel" / "telegram.html").read_text(encoding="utf-8"),
        re.DOTALL,
    )
    assert placeholder is not None
    assert html.unescape(placeholder.group(1)) == DEFAULT_STREAM_OFFLINE_TEMPLATE


def test_render_offline_default_text():
    text = render_stream_offline_message(make_tg(last_stream_meta=META), offline_values(make_tg(last_stream_meta=META)))
    assert text == "Стрим Вечерний стрим завершён.\nДлительность: 2ч 15м."


def test_render_offline_custom_and_invalid_template():
    values = offline_values(make_tg(last_stream_meta=META))
    custom = make_tg(
        stream_offline_message_template="{streamer} ({login}) закончил «{title}» [{category}]: {link} — {length}"
    )
    assert render_stream_offline_message(custom, values) == (
        "Quantum075 (quantum075) закончил «Вечерний стрим» [Just Chatting]: https://twitch.tv/quantum075 — 2ч 15м"
    )
    broken = make_tg(stream_offline_message_template="{nope}")
    assert render_stream_offline_message(broken, values) == DEFAULT_STREAM_OFFLINE_TEMPLATE.format(**values)


@pytest.mark.parametrize("template", ["{title.upper()}", "{title[a]}", "{nope}", "{", "{title:{length}}"])
def test_bad_offline_template_falls_back_instead_of_crashing(template):
    """Шаблон стримера может быть каким угодно: обращение к атрибуту или по строковому
    индексу, неизвестное поле, одиночная скобка. Всё это — дефолтный текст, а не упавшая
    джоба окончаний (тогда пост о начале остался бы навсегда)."""
    values = offline_values(make_tg(last_stream_meta=META))
    tg = make_tg(stream_offline_message_template=template, last_stream_meta=META)

    assert render_stream_offline_message(tg, values) == DEFAULT_STREAM_OFFLINE_TEMPLATE.format(**values)


@pytest.mark.parametrize("template", ["{title.upper()}", "{title[a]}"])
def test_bad_start_and_restart_templates_fall_back_instead_of_crashing(template):
    """То же для шаблонов поста о начале и перезапуска — там теряется сам пост."""
    online = render_stream_online_message(make_tg(stream_message_template=template), "Q", "T", "C", "L")

    assert online.startswith("🔴 Q начинает стрим!")
    assert (
        render_stream_restart_message(make_tg(stream_restart_message_template=template), "Q", "L")
        == _STREAM_RESTART_TEXT
    )


async def test_deferred_job_survives_a_bad_template(fake_container):
    """Джоба окончаний не падает на шаблоне с обращением к атрибуту: уходит дефолтный текст
    с данными стрима, и джоба доходит до очистки."""
    user = make_user(
        make_tg(
            stream_offline_behavior="message",
            stream_offline_message_template="{title.upper()}",
            last_stream_meta=META,
        )
    )
    service, session = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID, offline_at=OFFLINE_AT.isoformat())

    topic, payload = service._telegram._mqtt.published[0]
    assert topic == "telegram/send_message"
    assert payload["message_text"] == END_TEXT
    assert len(session.statements) == 2  # select + очистка


async def test_deferred_clears_stream_data_only_after_the_action(fake_container):
    """Порядок «действие → очистка»: данные стрима и message_id поста нужны самому действию.
    Очистка условная — по времени старта стрима, который прочитала джоба."""
    user = make_user(make_tg(stream_offline_behavior="edit", last_stream_meta=META))
    service, session = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)
    statements_when_published: list[int] = []
    original_publish = service._telegram._mqtt.publish

    async def publishing(topic, payload, *, qos=0):
        statements_when_published.append(len(session.statements))
        return await original_publish(topic, payload, qos=qos)

    service._telegram._mqtt.publish = publishing

    await process_deferred_stream_offline(USER_ID, offline_at=OFFLINE_AT.isoformat())

    assert statements_when_published == [1]  # в момент команды выполнен только select
    assert len(session.statements) == 2  # затем — очистка
    assert META["started_at"] in session.statements[1].compile().params.values()
    """Поста о начале не было (стрим шёл до включения уведомлений): вместо названия — ник
    стримера, длительность неизвестна."""
    assert offline_values(make_tg()) == {
        "streamer": "quantum075",
        "login": "quantum075",
        "link": "https://twitch.tv/quantum075",
        "title": "quantum075",
        "category": "",
        "length": "—",
    }


def test_offline_values_take_everything_from_meta():
    assert offline_values(make_tg(last_stream_meta=META)) == {
        "streamer": "Quantum075",
        "login": "quantum075",
        "link": "https://twitch.tv/quantum075",
        "title": "Вечерний стрим",
        "category": "Just Chatting",
        "length": "2ч 15м",
    }


def test_offline_values_length_unknown_without_start_or_offline_moment():
    assert offline_values(make_tg(last_stream_meta={**META, "started_at": "не дата"}))["length"] == "—"
    assert offline_values(make_tg(last_stream_meta=META), offline_at=None)["length"] == "—"


def test_offline_values_empty_title_becomes_streamer():
    assert offline_values(make_tg(last_stream_meta={**META, "title": ""}))["title"] == "Quantum075"


def test_offline_values_survive_broken_meta():
    """Битый JSON в last_stream_meta не роняет окончание стрима — как будто данных нет."""
    assert offline_values(make_tg(last_stream_meta="не словарь"))["title"] == "quantum075"
    assert parse_stream_meta(None) is None
    assert parse_stream_meta(["x"]) is None


def test_offline_values_use_login_from_meta():
    """Отображаемое имя и ник разные: {streamer} — имя из поста о начале, {link} — по нику."""
    values = offline_values(make_tg(last_stream_meta={**META, "login": "other_login"}))
    assert values["streamer"] == "Quantum075"
    assert values["link"] == "https://twitch.tv/other_login"


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(hours=2, minutes=15), "2ч 15м"),
        (timedelta(minutes=45, seconds=59), "45м"),
        (timedelta(hours=2), "2ч 0м"),
        (timedelta(hours=25, minutes=3), "25ч 3м"),
        (timedelta(seconds=59), "меньше минуты"),
        (timedelta(0), "меньше минуты"),
        (timedelta(seconds=-5), "меньше минуты"),  # старт позже окончания — расхождение часов
    ],
)
def test_format_stream_length(delta, expected):
    assert format_stream_length(delta) == expected


def test_parse_stream_meta_normalizes_start_time():
    aware = parse_stream_meta(META)
    naive = parse_stream_meta({**META, "started_at": "2026-12-26T15:00:00"})  # без зоны — это UTC
    msk = parse_stream_meta({**META, "started_at": "2026-12-26T18:00:00+03:00"})
    assert aware.started_at == naive.started_at == msk.started_at == datetime(2026, 12, 26, 15, tzinfo=UTC)
    assert parse_stream_meta({**META, "started_at": "сегодня"}).started_at is None
    assert parse_stream_meta(META).title == "Вечерний стрим"


def test_render_restart_default_and_custom():
    assert render_stream_restart_message(make_tg(), "Q", "L") == _STREAM_RESTART_TEXT
    custom = make_tg(stream_restart_message_template="{streamer} вернулся: {link}")
    assert render_stream_restart_message(custom, "Q", "L") == "Q вернулся: L"
    broken = make_tg(stream_restart_message_template="{nope}")
    assert render_stream_restart_message(broken, "Q", "L") == _STREAM_RESTART_TEXT


def test_render_online_empty_template_treated_as_default():
    tg = make_tg(stream_message_template="   ")
    text = render_stream_online_message(tg, "Q", "T", "C", "L")
    assert text.startswith("🔴 Q начинает стрим!")


# ----------------------------------------------------------------------
# handle_stream_online
# ----------------------------------------------------------------------


async def test_online_notification_disabled_no_publish(fake_container):
    user = make_user(make_tg(stream_notification_enabled=False))
    service, _ = make_service(user)
    mqtt = service._telegram._mqtt

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload())

    assert mqtt.published == []


async def test_online_new_stream_publishes_message(fake_container):
    user = make_user(make_tg())
    stream = SimpleNamespace(title="Тестовый стрим", game_name="Just Chatting")
    service, _ = make_service(user, twitch=FakeTwitch(streams={user: stream}))
    mqtt = service._telegram._mqtt

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload())

    assert len(mqtt.published) == 1
    topic, payload = mqtt.published[0]
    assert topic == "telegram/send_message"
    assert payload["request_id"] == f"stream_online:{USER_ID}"
    assert payload["chat_id"] == "100"
    assert "Тестовый стрим" in payload["message_text"]
    assert "Just Chatting" in payload["message_text"]
    assert "disable_web_page_preview" not in payload  # preview включён
    # Настройку кнопок стример не трогал — кнопка по умолчанию «Смотреть».
    assert payload["inline_buttons"] == [{"text": "Смотреть", "url": "https://twitch.tv/quantum075"}]


async def test_online_custom_buttons_published(fake_container):
    user = make_user(make_tg(stream_buttons="Поддержать | https://boosty.to/q\n\nКатегория | {link}"))
    stream = SimpleNamespace(title="Тестовый стрим", game_name="Just Chatting")
    service, _ = make_service(user, twitch=FakeTwitch(streams={user: stream}))
    mqtt = service._telegram._mqtt

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload())

    assert mqtt.published[0][1]["inline_buttons"] == [
        {"text": "Поддержать", "url": "https://boosty.to/q"},
        {"text": "Категория", "url": "https://twitch.tv/quantum075"},
    ]


async def test_online_buttons_get_every_placeholder(fake_container):
    """Каждый плейсхолдер подставляется своим значением; отображаемое имя и ник нарочно
    разные — перепутать их было бы заметно."""
    user = make_user(make_tg(stream_buttons="{streamer} | https://twitch.tv/{login}\n{title} · {category} | {link}"))
    stream = SimpleNamespace(title="Тестовый_стрим", game_name="Just_Chatting")
    service, _ = make_service(user, twitch=FakeTwitch(streams={user: stream}))
    mqtt = service._telegram._mqtt

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload())

    assert mqtt.published[0][1]["inline_buttons"] == [
        {"text": "Quantum075", "url": "https://twitch.tv/quantum075"},
        {"text": "Тестовый_стрим · Just_Chatting", "url": "https://twitch.tv/quantum075"},
    ]


async def test_online_template_with_login_is_rendered(fake_container):
    user = make_user(make_tg(stream_message_template="Эфир: twitch.tv/{login}"))
    service, _ = make_service(user)
    mqtt = service._telegram._mqtt

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload())

    assert mqtt.published[0][1]["message_text"] == "Эфир: twitch.tv/quantum075"


async def test_online_empty_buttons_send_post_without_keyboard(fake_container):
    user = make_user(make_tg(stream_buttons=""))
    service, _ = make_service(user)
    mqtt = service._telegram._mqtt

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload())

    assert len(mqtt.published) == 1
    assert "inline_buttons" not in mqtt.published[0][1]


async def test_online_button_broken_by_substitution_is_dropped(fake_container):
    """Категория с пробелом ломает ссылку — пост уходит, просто без этой кнопки."""
    user = make_user(make_tg(stream_buttons="Категория | https://twitch.tv/directory/game/{category}"))
    stream = SimpleNamespace(title="Тестовый стрим", game_name="Just Chatting")
    service, _ = make_service(user, twitch=FakeTwitch(streams={user: stream}))
    mqtt = service._telegram._mqtt

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload())

    assert len(mqtt.published) == 1
    assert "inline_buttons" not in mqtt.published[0][1]


async def test_online_preview_disabled_flag(fake_container):
    user = make_user(make_tg(stream_link_preview_enabled=False))
    service, _ = make_service(user)
    mqtt = service._telegram._mqtt

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload())

    assert mqtt.published[0][1]["disable_web_page_preview"] is True


async def test_online_new_stream_saves_stream_meta_for_the_end_post(fake_container):
    """Название и категория сохраняются при отправке поста о начале: в конце стрима Get Streams уже пуст."""
    started_at = datetime(2026, 12, 26, 15, 0, tzinfo=UTC)
    user = make_user(make_tg())
    stream = SimpleNamespace(title="Тестовый стрим", game_name="Just Chatting")
    service, session = make_service(user, twitch=FakeTwitch(streams={user: stream}))

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload(started_at=started_at))

    assert saved_meta(session) == {
        "streamer": "Quantum075",
        "login": "quantum075",
        "title": "Тестовый стрим",
        "category": "Just Chatting",
        "started_at": started_at.isoformat(),
    }


async def test_online_quick_restart_keeps_the_first_start(fake_container):
    """Пост о начале один — данные стрима не перезаписываются, длительность считается от первого старта."""
    user = make_user(make_tg(stream_restart_behavior="silent"))
    service, session = make_service(user)
    scheduler = fake_container.scheduler_obj
    scheduler.jobs[f"{_DEFERRED_OFFLINE_JOB_PREFIX}:{USER_ID}"] = {"kwargs": {"user_id": USER_ID}}

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload())

    assert saved_meta(session) is None


async def test_online_quick_restart_silent_cancels_job(fake_container):
    """Быстрый перезапуск с behavior=silent: джоба отменяется, тишина в TG."""
    user = make_user(make_tg(stream_restart_behavior="silent"))
    service, _ = make_service(user)
    mqtt = service._telegram._mqtt
    scheduler = fake_container.scheduler_obj
    scheduler.jobs[f"{_DEFERRED_OFFLINE_JOB_PREFIX}:{USER_ID}"] = {"kwargs": {"user_id": USER_ID}}

    async with fire_and_forget_scope():
        await service.handle_stream_online(online_payload())

    assert mqtt.published == []
    assert scheduler.removed == [f"{_DEFERRED_OFFLINE_JOB_PREFIX}:{USER_ID}"]


async def test_online_quick_restart_notify_respects_cooldown(fake_container):
    """behavior=notify: сообщение о рестарте не чаще одного за окно (Redis-CD)."""
    cache = Cache(redis=FakeRedis())
    user = make_user(make_tg(stream_restart_behavior="notify"))
    service, _ = make_service(user, cache=cache)
    mqtt = service._telegram._mqtt
    scheduler = fake_container.scheduler_obj
    job_id = f"{_DEFERRED_OFFLINE_JOB_PREFIX}:{USER_ID}"

    async def restart():
        scheduler.jobs[job_id] = {"kwargs": {"user_id": USER_ID}}
        async with fire_and_forget_scope():
            await service.handle_stream_online(online_payload())

    await restart()
    assert len(mqtt.published) == 1
    assert mqtt.published[0][1]["message_text"] == _STREAM_RESTART_TEXT
    assert "inline_buttons" not in mqtt.published[0][1]  # кнопки — только у поста о начале

    # Второй рестарт в том же окне — CD активен, не дублируем.
    await restart()
    assert len(mqtt.published) == 1


# ----------------------------------------------------------------------
# handle_stream_offline
# ----------------------------------------------------------------------


async def test_offline_disabled_no_job(fake_container):
    user = make_user(make_tg(stream_chat_id=None))
    service, _ = make_service(user)

    async with fire_and_forget_scope():
        await service.handle_stream_offline(offline_payload())

    assert fake_container.scheduler_obj.jobs == {}


async def test_offline_schedules_deferred_confirmation(fake_container):
    from config import settings

    user = make_user(make_tg())
    service, _ = make_service(user)
    scheduler = fake_container.scheduler_obj

    async with fire_and_forget_scope():
        await service.handle_stream_offline(offline_payload())

    job_id = f"{_DEFERRED_OFFLINE_JOB_PREFIX}:{USER_ID}"
    assert job_id in scheduler.jobs
    job = scheduler.jobs[job_id]
    assert job["kwargs"]["user_id"] == USER_ID
    # Момент окончания фиксируется в событии и уходит в джобу: длительность стрима
    # не вырастет на окно подтверждения.
    assert abs(datetime.fromisoformat(job["kwargs"]["offline_at"]) - datetime.now(UTC)) < timedelta(seconds=30)
    expected_delay = timedelta(minutes=settings.app.stream_restart_window_minutes)
    assert datetime.now(UTC) + expected_delay - timedelta(seconds=30) <= job["run_date"]

    # Повторный offline перезапускает таймер, а не плодит джобы.
    async with fire_and_forget_scope():
        await service.handle_stream_offline(offline_payload())
    assert list(scheduler.jobs) == [job_id]


# ----------------------------------------------------------------------
# process_deferred_stream_offline
# ----------------------------------------------------------------------


def _wire_service(fake_container, service):
    fake_container.stream_notifications = lambda: service


async def test_deferred_user_missing_noop(fake_container):
    session = FakeSession(None)
    service = StreamNotificationsService(
        twitch=FakeTwitch(),
        db_session_factory=lambda: session,
        telegram=TelegramGateway(FakeMQTT()),
    )
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID)

    assert service._telegram._mqtt.published == []
    assert session.statements  # только select


async def test_deferred_stream_live_again_no_actions(fake_container):
    user = make_user(make_tg())
    service, session = make_service(user, twitch=FakeTwitch(streams={user: SimpleNamespace(title="t")}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID)

    assert service._telegram._mqtt.published == []
    assert len(session.statements) == 1  # только select, online-id не чистим


async def test_deferred_helix_unknown_retries_then_gives_up(fake_container):
    user = make_user(make_tg())
    service, _ = make_service(user, twitch=FakeTwitch(error=True))
    _wire_service(fake_container, service)
    scheduler = fake_container.scheduler_obj
    job_id = f"{_DEFERRED_OFFLINE_JOB_PREFIX}:{USER_ID}"

    await process_deferred_stream_offline(USER_ID, attempt=1, offline_at=OFFLINE_AT.isoformat())

    # Перепланировали попытку 2 — с тем же моментом окончания.
    assert job_id in scheduler.jobs
    assert scheduler.jobs[job_id]["kwargs"] == {
        "user_id": USER_ID,
        "attempt": 2,
        "offline_at": OFFLINE_AT.isoformat(),
    }

    # Последняя попытка — сдаёмся, не перепланируем.
    scheduler.jobs.clear()
    await process_deferred_stream_offline(USER_ID, attempt=_DEFERRED_OFFLINE_MAX_ATTEMPTS)
    assert scheduler.jobs == {}
    assert service._telegram._mqtt.published == []


async def test_deferred_confirmed_offline_delete_behavior(fake_container):
    user = make_user(make_tg(stream_offline_behavior="delete", last_stream_message_id="55"))
    service, session = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID)

    expected_delete = ("telegram/delete_message", {"request_id": ANY, "chat_id": "100", "message_id": "55"})
    assert service._telegram._mqtt.published == [expected_delete]
    # online-id очищен: после select выполняется update.
    assert len(session.statements) == 2


async def test_deferred_confirmed_offline_message_behavior(fake_container):
    user = make_user(make_tg(stream_offline_behavior="message"))
    service, _ = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID, offline_at=OFFLINE_AT.isoformat())

    topic, payload = service._telegram._mqtt.published[0]
    assert topic == "telegram/send_message"
    assert payload["request_id"] == f"stream_offline:{USER_ID}"
    # Поста о начале не было: вместо названия — ник, длительность неизвестна.
    assert payload["message_text"] == "Стрим quantum075 завершён.\nДлительность: —."
    assert payload["inline_buttons"] == [CHANNEL_BUTTON]  # список по умолчанию «Канал»


async def test_deferred_message_custom_template_and_buttons(fake_container):
    user = make_user(
        make_tg(
            stream_offline_behavior="message",
            stream_offline_message_template="{streamer}: «{title}» шёл {length}",
            stream_offline_buttons="Клипы | {link}\nПоддержать | https://boosty.to/q",
            last_stream_meta=META,
        )
    )
    service, _ = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID, offline_at=OFFLINE_AT.isoformat())

    payload = service._telegram._mqtt.published[0][1]
    assert payload["message_text"] == "Quantum075: «Вечерний стрим» шёл 2ч 15м"
    assert payload["inline_buttons"] == [
        {"text": "Клипы", "url": "https://twitch.tv/quantum075"},
        {"text": "Поддержать", "url": "https://boosty.to/q"},
    ]


async def test_deferred_message_empty_buttons_send_no_keyboard(fake_container):
    user = make_user(make_tg(stream_offline_behavior="message", stream_offline_buttons=""))
    service, _ = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID)

    assert "inline_buttons" not in service._telegram._mqtt.published[0][1]


async def test_deferred_job_from_before_this_feature_reports_unknown_length(fake_container):
    """Джоба, поставленная до того, как момент окончания начали сохранять, приходит без offline_at."""
    user = make_user(make_tg(stream_offline_behavior="message", last_stream_meta=META))
    service, _ = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID)

    assert service._telegram._mqtt.published[0][1]["message_text"] == END_TEXT.replace("2ч 15м", "—")


# ── окончание стрима: edit ─────────────────────────────────────────────────


async def test_deferred_edit_replaces_the_start_post(fake_container):
    """edit: пост о начале заменяется на текст об окончании с кнопкой «Канал»; нового сообщения нет."""
    user = make_user(make_tg(stream_offline_behavior="edit", last_stream_meta=META))
    service, session = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID, offline_at=OFFLINE_AT.isoformat())

    assert service._telegram._mqtt.published == [
        (
            "telegram/edit_message",
            {
                "request_id": f"stream_offline:{USER_ID}",
                "chat_id": "100",
                "message_id": "55",
                "message_text": END_TEXT,
                # Пост удалили вручную — TG-сервис отправит тот же текст отдельным сообщением.
                "fallback_message_text": END_TEXT,
                "inline_buttons": [CHANNEL_BUTTON],
            },
        )
    ]
    # online-id и данные стрима очищены, offline-id — нет (его заполняет колбэк доставки).
    assert len(session.statements) == 2
    cleared = session.statements[1].compile().params
    assert cleared["last_stream_message_id"] is None
    assert cleared["last_stream_meta"] is None
    assert "last_stream_offline_message_id" not in cleared


async def test_deferred_edit_without_start_post_does_nothing(fake_container):
    """Поста о начале нет (не отправлялся или уже отредактирован) — как у delete: ничего."""
    user = make_user(make_tg(stream_offline_behavior="edit", last_stream_message_id=None, last_stream_meta=META))
    service, _ = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID, offline_at=OFFLINE_AT.isoformat())

    assert service._telegram._mqtt.published == []


async def test_deferred_edit_empty_buttons_remove_the_start_post_buttons(fake_container):
    """Пустой список уходит в команде явно: TG-сервис уберёт кнопки поста о начале."""
    user = make_user(make_tg(stream_offline_behavior="edit", stream_offline_buttons=""))
    service, _ = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID, offline_at=OFFLINE_AT.isoformat())

    assert service._telegram._mqtt.published[0][1]["inline_buttons"] == []


async def test_deferred_edit_custom_buttons_and_preview_flag(fake_container):
    user = make_user(
        make_tg(
            stream_offline_behavior="edit",
            stream_offline_buttons="Чат | https://t.me/{login}",
            stream_link_preview_enabled=False,
        )
    )
    service, _ = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID, offline_at=OFFLINE_AT.isoformat())

    payload = service._telegram._mqtt.published[0][1]
    assert payload["inline_buttons"] == [{"text": "Чат", "url": "https://t.me/quantum075"}]
    assert payload["disable_web_page_preview"] is True


async def test_deferred_edit_and_message_share_text_and_buttons(fake_container):
    """Один шаблон на два действия: текст и кнопки не зависят от того, редактируем или шлём новым."""
    payloads = {}
    for behavior in ("edit", "message"):
        user = make_user(
            make_tg(
                stream_offline_behavior=behavior,
                stream_offline_message_template="{streamer}: «{title}» — {length}",
                stream_offline_buttons="Клипы | {link}",
                last_stream_meta=META,
            )
        )
        service, _ = make_service(user, twitch=FakeTwitch(streams={}))
        _wire_service(fake_container, service)

        await process_deferred_stream_offline(USER_ID, offline_at=OFFLINE_AT.isoformat())

        payloads[behavior] = service._telegram._mqtt.published[0][1]

    assert payloads["edit"]["message_text"] == payloads["message"]["message_text"]
    assert payloads["edit"]["inline_buttons"] == payloads["message"]["inline_buttons"]


async def test_deferred_edit_broken_button_list_falls_back_to_offline_default(fake_container, caplog):
    """Испорченный список кнопок — кнопки по умолчанию для окончания («Канал»), а не для начала."""
    caplog.set_level(logging.WARNING, logger="services.stream_buttons")
    user = make_user(make_tg(stream_offline_behavior="edit", stream_offline_buttons="Канал"))
    service, _ = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID, offline_at=OFFLINE_AT.isoformat())

    assert service._telegram._mqtt.published[0][1]["inline_buttons"] == [CHANNEL_BUTTON]
    assert any("кнопки по умолчанию" in record.getMessage() for record in caplog.records)


async def test_deferred_confirmed_offline_keep_behavior_silent(fake_container):
    user = make_user(make_tg(stream_offline_behavior="keep"))
    service, session = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID)

    assert service._telegram._mqtt.published == []
    assert len(session.statements) == 2  # select + очистка online-id


async def test_deferred_delete_without_message_id_no_delete_call(fake_container):
    user = make_user(make_tg(stream_offline_behavior="delete", last_stream_message_id=None))
    service, _ = make_service(user, twitch=FakeTwitch(streams={}))
    _wire_service(fake_container, service)

    await process_deferred_stream_offline(USER_ID)

    assert service._telegram._mqtt.published == []


# ── Тестовые события из панели (services/telegram_test_events.py) ─────────
# Текст и кнопки собирают те же функции, что настоящие уведомления; отличия — в данных
# и в том, чего тест не делает (БД, планировщик). Оркестрация — test_telegram_test_events.py.

TEST_END_TEXT = "Стрим Название стрима завершён.\nДлительность: 2ч 15м."


class OkMQTT(FakeMQTT):
    """FakeMQTT, у которого брокер принимает команды (publish → True)."""

    async def publish(self, topic, payload, *, qos: int = 0):
        await super().publish(topic, payload, qos=qos)
        return True


def make_test_setup(tg, *, twitch=None, mqtt=None):
    """Сервис + пользователь с настройками ``tg``; стрим по умолчанию офлайн."""
    user = make_user(tg)
    service, session = make_service(user, twitch=twitch or FakeTwitch(streams={}), mqtt=mqtt or OkMQTT())
    return service, session, user


async def test_test_event_online_uses_saved_template_and_buttons_without_db_writes():
    """Пост — по сохранённым настройкам; мастер-тумблер не обязателен; БД и планировщик не трогаются."""
    mqtt = OkMQTT()
    tg = make_tg(
        stream_chat_id="100",
        stream_notification_enabled=False,
        stream_message_template="▶️ {streamer}: {title} / {category} / {login}",
        stream_buttons="Смотреть | {link}\nДонат | https://boosty.to/q",
        stream_link_preview_enabled=False,
    )
    live = FakeTwitch(streams={})
    service, session, user = make_test_setup(tg, twitch=live, mqtt=mqtt)
    live.streams = {user: SimpleNamespace(title="Живой стрим", game_name="Just Chatting")}

    await service.send_test_event(user, tg, TestEventKind.STREAM_ONLINE)

    assert mqtt.published == [
        (
            "telegram/send_message",
            {
                "request_id": "tg_test:stream_online:7",
                "chat_id": "100",
                "message_text": "▶️ quantum075: Живой стрим / Just Chatting / quantum075",
                "disable_web_page_preview": True,
                "inline_buttons": [
                    {"text": "Смотреть", "url": "https://twitch.tv/quantum075"},
                    {"text": "Донат", "url": "https://boosty.to/q"},
                ],
            },
        )
    ]
    assert session.statements == []  # ни last_stream_meta, ни message_id


async def test_test_event_offline_stream_takes_last_stream_meta():
    service, _, user = make_test_setup(make_tg(stream_chat_id="100", last_stream_meta=META))

    await service.send_test_event(user, user.telegram, TestEventKind.STREAM_ONLINE)

    payload = service._telegram._mqtt.published[0][1]
    assert (
        payload["message_text"]
        == "🔴 quantum075 начинает стрим!\nВечерний стрим\nJust Chatting\n\nhttps://twitch.tv/quantum075"
    )


async def test_test_event_without_stream_data_uses_placeholders():
    service, _, user = make_test_setup(make_tg(stream_chat_id="100"))

    await service.send_test_event(user, user.telegram, TestEventKind.STREAM_ONLINE)

    payload = service._telegram._mqtt.published[0][1]
    assert (
        payload["message_text"]
        == "🔴 quantum075 начинает стрим!\nНазвание стрима\nНазвание категории\n\nhttps://twitch.tv/quantum075"
    )


async def test_test_event_offline_message_uses_offline_template_and_sample_length():
    tg = make_tg(
        stream_chat_id="100",
        stream_offline_behavior="message",
        stream_offline_message_template="{title} — {length} ({category}) [{login}]",
        stream_offline_buttons="",
        stream_link_preview_enabled=False,
    )
    service, session, user = make_test_setup(tg)

    await service.send_test_event(user, tg, TestEventKind.STREAM_OFFLINE)

    assert service._telegram._mqtt.published == [
        (
            "telegram/send_message",
            {
                "request_id": "tg_test:stream_offline:7",
                "chat_id": "100",
                "message_text": "Название стрима — 2ч 15м (Название категории) [quantum075]",
                "disable_web_page_preview": True,
            },
        )
    ]
    assert session.statements == []


async def test_test_event_offline_edit_replaces_test_start_post():
    """edit действует на тестовый пост о начале — не на ``last_stream_message_id`` настоящего."""
    tg = make_tg(stream_chat_id="100", stream_offline_behavior="edit", last_stream_message_id="55")
    service, _, user = make_test_setup(tg)

    await service.send_test_event(user, tg, TestEventKind.STREAM_OFFLINE, online_message_id="900")

    assert service._telegram._mqtt.published == [
        (
            "telegram/edit_message",
            {
                "request_id": "tg_test:stream_offline:7",
                "chat_id": "100",
                "message_id": "900",
                "message_text": TEST_END_TEXT,
                "fallback_message_text": TEST_END_TEXT,
                "inline_buttons": [CHANNEL_BUTTON],
            },
        )
    ]


async def test_test_event_offline_delete_removes_test_start_post():
    tg = make_tg(stream_chat_id="100", stream_offline_behavior="delete", last_stream_message_id="55")
    service, _, user = make_test_setup(tg)

    await service.send_test_event(user, tg, TestEventKind.STREAM_OFFLINE, online_message_id="900")

    assert service._telegram._mqtt.published == [
        ("telegram/delete_message", {"request_id": "tg_test:stream_offline:7", "chat_id": "100", "message_id": "900"})
    ]


@pytest.mark.parametrize("behavior", ["delete", "edit"])
async def test_test_event_offline_without_test_start_post_is_refused(behavior):
    service, _, user = make_test_setup(make_tg(stream_chat_id="100", stream_offline_behavior=behavior))

    with pytest.raises(TestEventError) as caught:
        await service.send_test_event(user, user.telegram, TestEventKind.STREAM_OFFLINE)

    assert caught.value.message == TEST_ONLINE_REQUIRED_MESSAGE
    assert service._telegram._mqtt.published == []


async def test_test_event_offline_keep_is_refused():
    service, _, user = make_test_setup(make_tg(stream_chat_id="100", stream_offline_behavior="keep"))

    with pytest.raises(TestEventError) as caught:
        await service.send_test_event(user, user.telegram, TestEventKind.STREAM_OFFLINE)

    assert caught.value.message == TEST_KEEP_MESSAGE
    assert service._telegram._mqtt.published == []


async def test_test_event_without_chat_is_refused():
    service, _, user = make_test_setup(make_tg(stream_chat_id=None))

    with pytest.raises(TestEventError):
        await service.send_test_event(user, user.telegram, TestEventKind.STREAM_ONLINE)

    assert service._telegram._mqtt.published == []


async def test_test_event_publish_failure_is_unavailable():
    service, _, user = make_test_setup(make_tg(stream_chat_id="100"), mqtt=FakeMQTT())  # publish → None

    with pytest.raises(TestEventError) as caught:
        await service.send_test_event(user, user.telegram, TestEventKind.STREAM_ONLINE)

    assert caught.value.status_code == 502
    assert caught.value.message == TEST_UNAVAILABLE_MESSAGE
