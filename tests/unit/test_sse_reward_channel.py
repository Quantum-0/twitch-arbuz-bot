# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""SSE-каналы (routers/sse.py): какие закрыты overlay_secret, а какие публичны (docs/overlays.md);
канал reward держит подписку «на все награды» (services/reward_eventsub.py); лимит на адрес."""

import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import routers.sse as sse_module
from routers.sse import sse
from services.sse_manager import SSEManager
from utils.enums import SSEChannel

OWNER_ID = 123456
SECRET = UUID("11111111-1111-4111-8111-111111111111")


class FakeDb:
    def __init__(self, user) -> None:
        self.user = user

    async def execute(self, stmt):  # noqa: ARG002
        return SimpleNamespace(scalar_one_or_none=lambda: self.user)


class NoDb:
    """База, к которой роут обращаться не должен."""

    async def execute(self, stmt):  # noqa: ARG002
        raise AssertionError("public channel must not query the database")


class FakeSseManager:
    def __init__(self) -> None:
        self.conns: list[tuple[int, SSEChannel, SimpleNamespace]] = []
        self.disconnect = AsyncMock()

    async def connect(self, user_id: int, channel: SSEChannel, filter_pattern: str | None = None):
        conn = SimpleNamespace(queue=asyncio.Queue())
        self.conns.append((user_id, channel, conn))
        return conn


def make_user(login: str = "quantum075", secret: UUID | None = SECRET) -> SimpleNamespace:
    return SimpleNamespace(twitch_id=str(OWNER_ID), login_name=login, overlay_secret=secret)


def make_world(user, *, monkeypatch, tick: AsyncMock | None = None, real_attach: bool = False, ip: str | None = None):
    """Зависимости роута. По умолчанию reward_eventsub.attach/on_heartbeat_tick — моки;
    real_attach оставляет настоящий attach (для сценария «Twitch недоступен»).
    ip — адрес клиента в X-Forwarded-For (без него лимит на адрес не считается)."""
    attach = AsyncMock()
    if not real_attach:
        monkeypatch.setattr(sse_module.reward_eventsub, "attach", attach)
    monkeypatch.setattr(sse_module.reward_eventsub, "on_heartbeat_tick", tick or AsyncMock())
    monkeypatch.setattr(sse_module, "SSE_HEARTBEAT_S", 0.01)
    ssem = FakeSseManager()
    request = SimpleNamespace(
        is_disconnected=AsyncMock(return_value=False),
        headers={"x-forwarded-for": ip} if ip else {},
    )
    deps = {
        "ssem": ssem,
        "db": FakeDb(user),
        "cache": SimpleNamespace(),
        "twitch": SimpleNamespace(),
        "request": request,
    }
    return ssem, request, deps


async def open_reward_channel(deps, *, user_id: int = OWNER_ID, secret: UUID | None = SECRET, channel=None):
    return await sse(user_id=user_id, channel=channel or SSEChannel.REWARD, secret=secret, filter_pattern=None, **deps)


async def open_and_close(deps, *, secret: UUID | None = SECRET, channel: SSEChannel) -> None:
    """Открыть канал, запустить генератор и закрыть: только так отрабатывает finally с disconnect."""
    response = await open_reward_channel(deps, secret=secret, channel=channel)
    await anext(response.body_iterator)
    await response.body_iterator.aclose()


def attach_mock() -> AsyncMock:
    """reward_eventsub.attach после make_world — AsyncMock (mypy видит тип настоящей функции)."""
    return cast("AsyncMock", sse_module.reward_eventsub.attach)


@pytest.fixture(autouse=True)
def clean_ip_counters():
    """Счётчик лимита глобальный: тест не должен оставлять в нём слоты соседним, даже упав."""
    sse_module._active_by_ip.clear()
    yield
    sse_module._active_by_ip.clear()


WRONG_SECRET = UUID("99999999-9999-4999-8999-999999999999")


# ── Доступ ──────────────────────────────────────────────────────────────────


async def test_reward_channel_requires_secret(monkeypatch) -> None:
    _, _, deps = make_world(make_user(), monkeypatch=monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await open_reward_channel(deps, secret=None)

    assert exc.value.status_code == 401


async def test_reward_channel_closed_for_channels_outside_allowlist(monkeypatch) -> None:
    _, _, deps = make_world(make_user(login="some_streamer"), monkeypatch=monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await open_reward_channel(deps)

    assert exc.value.status_code == 404
    attach_mock().assert_not_awaited()


async def test_reward_channel_rejects_wrong_secret(monkeypatch) -> None:
    _, _, deps = make_world(make_user(), monkeypatch=monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await open_reward_channel(deps, secret=UUID("99999999-9999-4999-8999-999999999999"))

    assert exc.value.status_code == 403


async def test_reward_channel_unknown_user_is_404(monkeypatch) -> None:
    _, _, deps = make_world(None, monkeypatch=monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await open_reward_channel(deps)

    assert exc.value.status_code == 404


async def test_public_channel_needs_no_secret_and_manages_no_subscription(monkeypatch) -> None:
    """Канал без секрета (twitch-events) работает как раньше: проверок и подписки нет."""
    _, _, deps = make_world(None, monkeypatch=monkeypatch)

    response = await open_reward_channel(deps, secret=None, channel=SSEChannel.TWITCH_EVENTS)
    await response.body_iterator.aclose()

    attach_mock().assert_not_awaited()


async def test_slovotron_channel_keeps_secret_check_without_reward_subscription(monkeypatch) -> None:
    _, _, deps = make_world(make_user(), monkeypatch=monkeypatch)

    response = await open_reward_channel(deps, channel=SSEChannel.SLOVOTRON)
    await response.body_iterator.aclose()

    attach_mock().assert_not_awaited()
    with pytest.raises(HTTPException) as exc:
        await open_reward_channel(deps, secret=None, channel=SSEChannel.SLOVOTRON)
    assert exc.value.status_code == 401


async def test_http_without_secret_is_401(client) -> None:
    """Роут /sse/{user_id}/reward зарегистрирован в приложении; без секрета — 401 до стрима."""
    resp = await client.get(f"/sse/{OWNER_ID}/reward")

    assert resp.status_code == 401


# ── Какие каналы закрыты (docs/overlays.md, «SSE-инфраструктура») ────────────


@pytest.mark.parametrize("channel", [SSEChannel.MESSAGE, SSEChannel.TTS, SSEChannel.HEAT, SSEChannel.TWITCH_EVENTS])
async def test_public_channels_need_no_secret(monkeypatch, channel) -> None:
    """Публичные каналы (их данные и так видны всем в чате и в Twitch) открываются без
    секрета и с любым секретом — установленные у стримеров ссылки на оверлеи не ломаются."""
    ssem, _, deps = make_world(None, monkeypatch=monkeypatch)

    await open_and_close(deps, secret=None, channel=channel)
    await open_and_close(deps, secret=WRONG_SECRET, channel=channel)

    assert [c[1] for c in ssem.conns] == [channel, channel]


async def test_ai_sticker_channel_stays_public_for_hidden_gallery(monkeypatch) -> None:
    """Канал стикеров публичен и при скрытой из профиля галерее: ссылки оверлея в OBS
    заведены без секрета, проверка остановила бы показ стикеров у подключённых стримеров
    (docs/overlays.md). Настройки канала не читаются — база не нужна."""
    ssem, _, deps = make_world(None, monkeypatch=monkeypatch)
    deps["db"] = NoDb()

    await open_and_close(deps, secret=None, channel=SSEChannel.AI_STICKER)

    assert [conn[1] for conn in ssem.conns] == [SSEChannel.AI_STICKER]


# ── Лимит соединений с одного адреса ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, None),
        ({"x-forwarded-for": "203.0.113.7"}, "203.0.113.7"),
        # Последний адрес дописывает прокси — его и берём (первый мог прислать клиент).
        ({"x-forwarded-for": "198.51.100.1, 203.0.113.7"}, "203.0.113.7"),
        ({"x-forwarded-for": "  "}, None),
    ],
)
def test_forwarded_client_ip(headers, expected) -> None:
    assert sse_module._forwarded_client_ip(cast("Request", SimpleNamespace(headers=headers))) == expected


def test_release_ip_slot_never_goes_negative() -> None:
    """Слот освобождается один раз на соединение; лишний вызов не должен уводить счётчик
    в минус — отрицательный счётчик давал бы адресу лишний слот до перезапуска."""
    sse_module._active_by_ip["203.0.113.10"] = 2

    sse_module._release_ip_slot("203.0.113.10")
    sse_module._release_ip_slot("203.0.113.10")
    sse_module._release_ip_slot("203.0.113.10")
    sse_module._release_ip_slot("198.51.100.1")

    assert "203.0.113.10" not in sse_module._active_by_ip
    assert "198.51.100.1" not in sse_module._active_by_ip


async def test_sse_limit_per_client_ip(monkeypatch) -> None:
    """С одного адреса — не больше SSE_MAX_CONNECTIONS_PER_IP одновременно: лишнее
    соединение получает 429 до connect(), слот освобождается после разрыва."""
    _, _, deps = make_world(None, monkeypatch=monkeypatch, ip="203.0.113.7")
    limit = sse_module.SSE_MAX_CONNECTIONS_PER_IP

    opened = [await open_reward_channel(deps, secret=None, channel=SSEChannel.TWITCH_EVENTS) for _ in range(limit)]
    assert sse_module._active_by_ip["203.0.113.7"] == limit

    with pytest.raises(HTTPException) as exc:
        await open_reward_channel(deps, secret=None, channel=SSEChannel.TWITCH_EVENTS)
    assert exc.value.status_code == 429

    # Каждый разрыв освобождает свой слот.
    for response in opened:
        await anext(response.body_iterator)
        await response.body_iterator.aclose()
    assert "203.0.113.7" not in sse_module._active_by_ip


async def test_sse_ip_slot_released_on_disconnect(monkeypatch) -> None:
    _, _, deps = make_world(None, monkeypatch=monkeypatch, ip="203.0.113.8")

    await open_and_close(deps, secret=None, channel=SSEChannel.TWITCH_EVENTS)

    assert "203.0.113.8" not in sse_module._active_by_ip


class SlowRedis:
    """Redis, у которого каждый вызов — настоящий round-trip по циклу событий, как сеть."""

    def __init__(self) -> None:
        self.grace_keys: list[str] = []

    async def delete(self, key, *args, **kwargs) -> None:  # noqa: ARG002
        await asyncio.sleep(0.01)

    async def setex(self, key, ttl, value, *args, **kwargs) -> None:  # noqa: ARG002
        await asyncio.sleep(0.01)
        self.grace_keys.append(key)

    async def exists(self, key, *args, **kwargs) -> bool:  # noqa: ARG002
        return False


async def _client_goes_away(response, *, ip: str) -> None:
    """Разрыв клиента как в проде: не aclose(), а настоящий StreamingResponse под ASGI 2.1
    (spec_version uvicorn) — disconnect ловит anyio task group и отменяет задачу ответа."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "method": "GET",
        "path": "/",
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": [],
        "client": (ip, 12345),
        "server": ("test", 80),
    }

    async def receive():
        await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}

    async def send(message) -> None:  # noqa: ARG001
        pass

    await response(scope, receive, send)


async def test_real_client_disconnect_releases_ip_slot_and_writes_grace_key(monkeypatch) -> None:
    """Разрыв клиента отменяет задачу ответа, и anyio повторяет отмену на каждой итерации цикла:
    await в finally генератора обрывается на первом suspend. Для последнего клиента канала это
    запись грейс-ключа в SSEManager.disconnect — значит, слот адреса не освобождался (после
    SSE_MAX_CONNECTIONS_PER_IP разрывов — 429 на все оверлеи), а грейс-ключ не записывался.
    Настоящий SSEManager: фейковый disconnect не приостанавливается и баг не видит."""
    monkeypatch.setattr(sse_module, "SSE_HEARTBEAT_S", 0.01)
    redis = SlowRedis()
    ssem = SSEManager(redis)
    ip = "203.0.113.9"
    response = await sse(
        user_id=OWNER_ID,
        channel=SSEChannel.TWITCH_EVENTS,
        secret=None,
        filter_pattern=None,
        ssem=ssem,
        db=NoDb(),
        cache=SimpleNamespace(),
        twitch=SimpleNamespace(),
        request=SimpleNamespace(is_disconnected=AsyncMock(return_value=False), headers={"x-forwarded-for": ip}),
    )
    assert sse_module._active_by_ip[ip] == 1

    await _client_goes_away(response, ip=ip)

    # Очистка, начатая при отмене, заканчивает сама — ждём её, не оставляя задачу loop'у.
    for _ in range(500):
        if redis.grace_keys:
            break
        await asyncio.sleep(0.01)
    assert redis.grace_keys == [f"sse:grace:{OWNER_ID}:{SSEChannel.TWITCH_EVENTS.value}"]
    await asyncio.sleep(0)
    assert ip not in sse_module._active_by_ip
    assert not ssem._connections


async def test_sse_response_has_no_cors_headers(monkeypatch) -> None:
    """SSE читают только наши же страницы (тот же origin): CORS-заголовков с чужим
    адресом и credentials в ответе быть не должно."""
    _, _, deps = make_world(make_user(), monkeypatch=monkeypatch)

    response = await open_reward_channel(deps, channel=SSEChannel.SLOVOTRON)
    await response.body_iterator.aclose()

    assert not any(header.lower().startswith("access-control-") for header in response.headers)


# ── Соединение: подписка, heartbeat-тики, сообщения ─────────────────────────


async def test_reward_channel_attaches_subscription_for_channel(monkeypatch) -> None:
    _, _, deps = make_world(make_user(), monkeypatch=monkeypatch)

    response = await open_reward_channel(deps)
    await response.body_iterator.aclose()

    attach_mock().assert_awaited_once_with(deps["cache"], deps["twitch"], str(OWNER_ID))


async def test_reward_channel_survives_subscription_failure(monkeypatch) -> None:
    """Twitch недоступен в момент подключения: соединение всё равно открывается,
    подписку доведёт периодическая проверка."""
    cache = SimpleNamespace(
        get_str=AsyncMock(return_value=None),
        set_str=AsyncMock(),
        get_set=AsyncMock(return_value=set()),
        set_set=AsyncMock(),
    )
    _, _, deps = make_world(make_user(), monkeypatch=monkeypatch, real_attach=True)
    deps["cache"] = cache
    deps["twitch"] = SimpleNamespace(
        find_channel_reward_subscriptions=AsyncMock(side_effect=RuntimeError("twitch down"))
    )

    response = await open_reward_channel(deps)

    assert await anext(response.body_iterator) == "retry: 1000\n\n"
    # Канал всё равно отмечен живым; подписку доведёт периодическая проверка тиков.
    assert cache.set_str.await_args.args[0] == f"eventsub:reward:alive:{OWNER_ID}"
    await response.body_iterator.aclose()


async def test_reward_channel_pings_and_ticks_subscription_on_each_heartbeat(monkeypatch) -> None:
    tick = AsyncMock()
    _, _, deps = make_world(make_user(), monkeypatch=monkeypatch, tick=tick)

    response = await open_reward_channel(deps)
    chunks = response.body_iterator
    assert await asyncio.wait_for(anext(chunks), timeout=1) == "retry: 1000\n\n"
    assert await asyncio.wait_for(anext(chunks), timeout=1) == ": ping\n\n"
    assert await asyncio.wait_for(anext(chunks), timeout=1) == ": ping\n\n"

    assert [(call.args[2], call.args[3]) for call in tick.await_args_list] == [(str(OWNER_ID), 1), (str(OWNER_ID), 2)]
    await chunks.aclose()


async def test_reward_channel_formats_multiline_events(monkeypatch) -> None:
    tick = AsyncMock()
    ssem, _, deps = make_world(make_user(), monkeypatch=monkeypatch, tick=tick)

    response = await open_reward_channel(deps)
    chunks = response.body_iterator
    await anext(chunks)
    ssem.conns[0][2].queue.put_nowait('{"reward_id": "x"}\nвторая строка')

    assert await asyncio.wait_for(anext(chunks), timeout=1) == 'data: {"reward_id": "x"}\ndata: вторая строка\n\n'
    await chunks.aclose()


async def test_reward_channel_disconnects_on_close(monkeypatch) -> None:
    ssem, _, deps = make_world(make_user(), monkeypatch=monkeypatch)

    response = await open_reward_channel(deps)
    chunks = response.body_iterator
    await anext(chunks)  # клиент оборвал соединение сразу после первого yield
    await chunks.aclose()

    user_id, channel, conn = ssem.conns[0]
    assert (user_id, channel) == (OWNER_ID, SSEChannel.REWARD)
    ssem.disconnect.assert_awaited_once_with(OWNER_ID, SSEChannel.REWARD, conn)
