# ruff: noqa: S101, ARG001, ARG002, SLF001

"""Юнит-тесты тестовых событий панели (services/telegram_test_events.py).

Идентификаторы, состояние в Redis и оркестрация отправки — без Twitch и MQTT:
сервисы заменены фейками. Тексты и payload настоящих команд проверяют
test_stream_notifications.py и test_clips_poller.py.
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.cache import Cache
from services.clips_ledger import delivery_id_from_request_id
from services.telegram_test_events import (
    IN_FLIGHT_SECONDS,
    STATE_TTL_SECONDS,
    STATUS_FAILED,
    STATUS_SENT,
    STATUS_SUCCESS,
    TEST_KEEP_MESSAGE,
    TEST_ONLINE_REQUIRED_MESSAGE,
    TEST_UNAVAILABLE_MESSAGE,
    TestEventError,
    TestEventKind,
    dispatch_test_event,
    is_in_flight,
    parse_test_request_id,
    read_state,
    request_id_for,
    state_key,
    write_state,
)
from tests.unit.fixtures.fake_redis import FakeRedis

USER_ID = 7
# Префиксы, по которым handle_telegram_result узнаёт настоящие события и пишет message_id в БД.
REAL_REQUEST_PREFIXES = ("stream_online", "stream_offline", "clip:")
STREAM_CHAT = "-100"
CLIPS_CHAT = "-200"


@pytest.fixture
def cache() -> Cache:
    return Cache(redis=FakeRedis())


def make_fakes(**services):
    fakes = SimpleNamespace(send_test_event=AsyncMock(), send_test_clip=AsyncMock())
    for name, value in services.items():
        setattr(fakes, name, value)
    return fakes


def make_tg(**fields) -> SimpleNamespace:
    """Настройки стримера: оба чата подключены, окончание — отдельным сообщением; ``fields`` переопределяют."""
    defaults = {"stream_offline_behavior": "message", "stream_chat_id": STREAM_CHAT, "clips_chat_id": CLIPS_CHAT}
    return SimpleNamespace(**{**defaults, **fields})


async def dispatch(kind, *, tg=None, cache=None, fakes=None, user_id=USER_ID):
    """Вызвать dispatch_test_event с фейками и вернуть (user, tg), которые в него ушли."""
    user = SimpleNamespace(id=user_id)
    settings = make_tg(**vars(tg)) if tg is not None else make_tg()
    services = fakes if fakes is not None else make_fakes()
    await dispatch_test_event(kind, user, settings, stream_notifications=services, clips_poller=services, cache=cache)
    return user, settings


async def stored_status(cache: Cache, kind: TestEventKind, user_id: int = USER_ID) -> str:
    """Статус записанного состояния (само состояние обязано быть)."""
    state = await read_state(cache, user_id, kind)
    assert state is not None
    return str(state.status)


# ── Идентификаторы ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", list(TestEventKind))
def test_request_id_roundtrip(kind: TestEventKind) -> None:
    request_id = request_id_for(kind, USER_ID)

    assert request_id == f"tg_test:{kind.value}:{USER_ID}"
    assert parse_test_request_id(request_id) == (kind, USER_ID)


@pytest.mark.parametrize("kind", list(TestEventKind))
def test_test_request_ids_never_look_like_real_events(kind: TestEventKind) -> None:
    """Предохранитель: handle_telegram_result узнаёт настоящие события по префиксу и пишет
    message_id в telegram_settings. Тестовый id, начинающийся так же, подменил бы
    last_stream_message_id — и настоящее окончание стрима удалило бы тестовый пост."""
    request_id = request_id_for(kind, USER_ID)

    assert not request_id.startswith(REAL_REQUEST_PREFIXES)
    assert delivery_id_from_request_id(request_id) is None
    # В топике результата request_id — один уровень: слэшей быть не должно.
    assert "/" not in request_id


@pytest.mark.parametrize(
    "request_id",
    ["stream_online:7", "clip:7", "tg_test:bogus:7", "tg_test:clip:x", "tg_test:clip", "tg_test:"],
)
def test_parse_rejects_foreign_or_broken_ids(request_id: str) -> None:
    assert parse_test_request_id(request_id) is None


# ── Состояние в Redis ──────────────────────────────────────────────────────


async def test_state_roundtrip_and_ttl(cache: Cache) -> None:
    assert await read_state(cache, USER_ID, TestEventKind.CLIP) is None

    await write_state(
        cache,
        USER_ID,
        TestEventKind.CLIP,
        status=STATUS_SUCCESS,
        message_id="5",
        message_link="https://t.me/c/1/5",
        chat_id="-100",
    )

    state = await read_state(cache, USER_ID, TestEventKind.CLIP)
    assert state is not None
    assert (state.status, state.message_id, state.message_link, state.error, state.chat_id) == (
        STATUS_SUCCESS,
        "5",
        "https://t.me/c/1/5",
        None,
        "-100",
    )
    assert state.at is not None
    assert await cache._r.ttl(f"cache:{state_key(USER_ID, TestEventKind.CLIP)}") == STATE_TTL_SECONDS
    # Состояние одного вида не мешает прочитать другое.
    assert await read_state(cache, USER_ID, TestEventKind.STREAM_ONLINE) is None


async def test_state_is_per_user(cache: Cache) -> None:
    await write_state(cache, USER_ID, TestEventKind.CLIP, status=STATUS_SENT)

    assert await read_state(cache, USER_ID + 1, TestEventKind.CLIP) is None


@pytest.mark.parametrize("raw", ["not json", "[1, 2]", '{"status": "sent", "unexpected": 1}', '{"status": 5}'])
async def test_broken_state_reads_as_absent(cache: Cache, raw: str) -> None:
    await cache.set_str(state_key(USER_ID, TestEventKind.CLIP), raw)

    assert await read_state(cache, USER_ID, TestEventKind.CLIP) is None


async def test_without_cache_state_is_skipped() -> None:
    await write_state(None, USER_ID, TestEventKind.CLIP, status=STATUS_SENT)

    assert await read_state(None, USER_ID, TestEventKind.CLIP) is None


async def test_is_in_flight_only_for_fresh_unanswered_send(cache: Cache) -> None:
    key = state_key(USER_ID, TestEventKind.CLIP)
    now = datetime.now(UTC)

    assert not is_in_flight(None)

    for age, expected in ((10, True), (IN_FLIGHT_SECONDS + 1, False)):
        await cache.set_str(key, json.dumps({"status": STATUS_SENT, "at": (now - timedelta(seconds=age)).isoformat()}))
        assert is_in_flight(await read_state(cache, USER_ID, TestEventKind.CLIP)) is expected, age

    await write_state(cache, USER_ID, TestEventKind.CLIP, status=STATUS_SUCCESS, message_id="1")
    assert not is_in_flight(await read_state(cache, USER_ID, TestEventKind.CLIP))


# ── Оркестрация отправки ───────────────────────────────────────────────────


async def test_dispatch_stream_online_marks_sent_and_calls_pipeline(cache: Cache) -> None:
    fakes = make_fakes()

    user, tg = await dispatch(TestEventKind.STREAM_ONLINE, cache=cache, fakes=fakes)

    fakes.send_test_event.assert_awaited_once_with(user, tg, TestEventKind.STREAM_ONLINE, online_message_id=None)
    fakes.send_test_clip.assert_not_awaited()
    state = await read_state(cache, USER_ID, TestEventKind.STREAM_ONLINE)
    assert state is not None
    # Чат запоминается: тест «окончание» имеет право действовать на пост только в нём.
    assert (state.status, state.chat_id) == (STATUS_SENT, STREAM_CHAT)


async def test_dispatch_stream_offline_message_needs_no_start_post(cache: Cache) -> None:
    fakes = make_fakes()

    user, tg = await dispatch(TestEventKind.STREAM_OFFLINE, cache=cache, fakes=fakes)

    fakes.send_test_event.assert_awaited_once_with(user, tg, TestEventKind.STREAM_OFFLINE, online_message_id=None)
    assert await stored_status(cache, TestEventKind.STREAM_OFFLINE) == STATUS_SENT


@pytest.mark.parametrize("behavior", ["edit", "delete"])
async def test_dispatch_stream_offline_takes_test_start_post_from_state(cache: Cache, behavior: str) -> None:
    await write_state(
        cache,
        USER_ID,
        TestEventKind.STREAM_ONLINE,
        status=STATUS_SUCCESS,
        message_id="m-1",
        message_link="x",
        chat_id=STREAM_CHAT,
    )
    fakes = make_fakes()

    await dispatch(TestEventKind.STREAM_OFFLINE, cache=cache, fakes=fakes, tg=make_tg(stream_offline_behavior=behavior))

    # message_id именно тестового поста о начале — не last_stream_message_id.
    assert fakes.send_test_event.await_args.kwargs["online_message_id"] == "m-1"


@pytest.mark.parametrize("behavior", ["edit", "delete"])
@pytest.mark.parametrize("online_status", [None, STATUS_SENT, STATUS_FAILED])
async def test_dispatch_stream_offline_without_delivered_start_post_is_refused(
    cache: Cache, behavior: str, online_status: str | None
) -> None:
    if online_status is not None:
        await write_state(cache, USER_ID, TestEventKind.STREAM_ONLINE, status=online_status, chat_id=STREAM_CHAT)
    fakes = make_fakes()

    with pytest.raises(TestEventError) as caught:
        await dispatch(
            TestEventKind.STREAM_OFFLINE, cache=cache, fakes=fakes, tg=make_tg(stream_offline_behavior=behavior)
        )

    assert caught.value.status_code == 400
    assert caught.value.message == TEST_ONLINE_REQUIRED_MESSAGE
    fakes.send_test_event.assert_not_awaited()
    assert await read_state(cache, USER_ID, TestEventKind.STREAM_OFFLINE) is None


@pytest.mark.parametrize("behavior", ["edit", "delete"])
@pytest.mark.parametrize("start_chat", ["-100OLD", None])
async def test_dispatch_stream_offline_refuses_start_post_of_another_chat(
    cache: Cache, behavior: str, start_chat: str | None
) -> None:
    """Стример переподключил чат после тестового поста о начале: message_id старого чата в новом —
    чужое сообщение. ``None`` — состояние записано без чата (до появления ``chat_id``)."""
    await write_state(
        cache, USER_ID, TestEventKind.STREAM_ONLINE, status=STATUS_SUCCESS, message_id="m-1", chat_id=start_chat
    )
    fakes = make_fakes()

    with pytest.raises(TestEventError) as caught:
        await dispatch(
            TestEventKind.STREAM_OFFLINE, cache=cache, fakes=fakes, tg=make_tg(stream_offline_behavior=behavior)
        )

    assert caught.value.status_code == 400
    assert caught.value.message == TEST_ONLINE_REQUIRED_MESSAGE
    fakes.send_test_event.assert_not_awaited()
    assert await read_state(cache, USER_ID, TestEventKind.STREAM_OFFLINE) is None


async def test_dispatch_stream_offline_keep_is_refused(cache: Cache) -> None:
    fakes = make_fakes()

    with pytest.raises(TestEventError) as caught:
        await dispatch(TestEventKind.STREAM_OFFLINE, tg=SimpleNamespace(stream_offline_behavior="keep"), fakes=fakes)

    assert caught.value.status_code == 400
    assert caught.value.message == TEST_KEEP_MESSAGE
    fakes.send_test_event.assert_not_awaited()
    assert await read_state(cache, USER_ID, TestEventKind.STREAM_OFFLINE) is None


async def test_dispatch_refuses_while_previous_event_is_in_flight(cache: Cache) -> None:
    await write_state(cache, USER_ID, TestEventKind.CLIP, status=STATUS_SENT)
    fakes = make_fakes()

    with pytest.raises(TestEventError) as caught:
        await dispatch(TestEventKind.CLIP, cache=cache, fakes=fakes)

    assert caught.value.status_code == 429
    fakes.send_test_clip.assert_not_awaited()


async def test_dispatch_clip_calls_clip_pipeline(cache: Cache) -> None:
    fakes = make_fakes()
    tg = SimpleNamespace(clips_chat_id="-100")

    user, settings = await dispatch(TestEventKind.CLIP, tg=tg, cache=cache, fakes=fakes)

    fakes.send_test_clip.assert_awaited_once_with(user, settings)
    state = await read_state(cache, USER_ID, TestEventKind.CLIP)
    assert state is not None
    assert (state.status, state.chat_id) == (STATUS_SENT, "-100")


@pytest.mark.parametrize(
    ("raised", "stored_status"),
    [
        (TestEventError("На канале нет ни одного клипа — отправить нечего."), STATUS_FAILED),
        (TestEventError("TG-сервис недоступен", status_code=502), STATUS_FAILED),
    ],
)
async def test_dispatch_keeps_pipeline_error_in_state(cache: Cache, raised: TestEventError, stored_status: str) -> None:
    fakes = make_fakes(send_test_clip=AsyncMock(side_effect=raised))

    with pytest.raises(TestEventError) as caught:
        await dispatch(TestEventKind.CLIP, cache=cache, fakes=fakes)

    assert caught.value is raised
    state = await read_state(cache, USER_ID, TestEventKind.CLIP)
    assert state is not None
    assert (state.status, state.error) == (stored_status, raised.message)
    assert is_in_flight(state) is False


@pytest.mark.parametrize("kind", list(TestEventKind))
async def test_dispatch_unexpected_pipeline_error_fails_state_as_unavailable(cache: Cache, kind: TestEventKind) -> None:
    """Сбой мимо тестовых веток (сеть Twitch, MQTT) не оставляет состояние «в полёте»: иначе
    повторный клик минуту получает 429, а панель ждёт результат, которого не будет."""
    broken = make_fakes(
        send_test_event=AsyncMock(side_effect=RuntimeError("httpx.ConnectTimeout")),
        send_test_clip=AsyncMock(side_effect=RuntimeError("httpx.ConnectTimeout")),
    )

    with pytest.raises(TestEventError) as caught:
        await dispatch(kind, cache=cache, fakes=broken)

    assert caught.value.status_code == 502
    assert caught.value.message == TEST_UNAVAILABLE_MESSAGE
    state = await read_state(cache, USER_ID, kind)
    assert state is not None
    assert (state.status, state.error) == (STATUS_FAILED, TEST_UNAVAILABLE_MESSAGE)
    assert is_in_flight(state) is False
    # Повторный клик не упирается в «ещё доставляется» — событие уходит в пайплайн.
    retry = make_fakes()
    await dispatch(kind, cache=cache, fakes=retry)
    assert retry.send_test_event.await_count + retry.send_test_clip.await_count == 1
