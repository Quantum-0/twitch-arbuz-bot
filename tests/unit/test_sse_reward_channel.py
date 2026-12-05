# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""SSE-канал reward (routers/sse.py): доступ по overlay_secret только каналам приватного
оверлея «Вода», подписка «на все награды» привязана к соединению (services/reward_eventsub.py)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import HTTPException

import routers.sse as sse_module
from routers.sse import sse
from utils.enums import SSEChannel

OWNER_ID = 123456
SECRET = UUID("11111111-1111-4111-8111-111111111111")


class FakeDb:
    def __init__(self, user) -> None:
        self.user = user

    async def execute(self, stmt):  # noqa: ARG002
        return SimpleNamespace(scalar_one_or_none=lambda: self.user)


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


def make_world(user, *, monkeypatch, tick: AsyncMock | None = None, real_attach: bool = False):
    """Зависимости роута. По умолчанию reward_eventsub.attach/on_heartbeat_tick — моки;
    real_attach оставляет настоящий attach (для сценария «Twitch недоступен»)."""
    attach = AsyncMock()
    if not real_attach:
        monkeypatch.setattr(sse_module.reward_eventsub, "attach", attach)
    monkeypatch.setattr(sse_module.reward_eventsub, "on_heartbeat_tick", tick or AsyncMock())
    monkeypatch.setattr(sse_module, "SSE_HEARTBEAT_S", 0.01)
    ssem = FakeSseManager()
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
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
    sse_module.reward_eventsub.attach.assert_not_awaited()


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

    sse_module.reward_eventsub.attach.assert_not_awaited()


async def test_slovotron_channel_keeps_secret_check_without_reward_subscription(monkeypatch) -> None:
    _, _, deps = make_world(make_user(), monkeypatch=monkeypatch)

    response = await open_reward_channel(deps, channel=SSEChannel.SLOVOTRON)
    await response.body_iterator.aclose()

    sse_module.reward_eventsub.attach.assert_not_awaited()
    with pytest.raises(HTTPException) as exc:
        await open_reward_channel(deps, secret=None, channel=SSEChannel.SLOVOTRON)
    assert exc.value.status_code == 401


async def test_http_without_secret_is_401(client) -> None:
    """Роут /sse/{user_id}/reward зарегистрирован в приложении; без секрета — 401 до стрима."""
    resp = await client.get(f"/sse/{OWNER_ID}/reward")

    assert resp.status_code == 401


# ── Соединение: подписка, heartbeat-тики, сообщения ─────────────────────────


async def test_reward_channel_attaches_subscription_for_channel(monkeypatch) -> None:
    _, _, deps = make_world(make_user(), monkeypatch=monkeypatch)

    response = await open_reward_channel(deps)
    await response.body_iterator.aclose()

    sse_module.reward_eventsub.attach.assert_awaited_once_with(deps["cache"], deps["twitch"], str(OWNER_ID))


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
