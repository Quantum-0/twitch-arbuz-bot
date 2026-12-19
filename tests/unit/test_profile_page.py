# ruff: noqa: S101, ARG001, ARG002, ARG005, PT011, SLF001

"""Страница профиля (routers/web/pages.py:profile_page): view-model для шаблона,
данные Helix и twitchtracker не держат отдачу страницы."""

import asyncio
import re
import time
from collections.abc import AsyncGenerator
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from routers.web.pages import profile_page
from services import twitchtracker as tt_module
from services.achievements import AchievementView
from services.cache import Cache
from services.twitchtracker import TwitchTrackerRankService
from tests.unit.test_twitchtracker import MemoryCache, summary_transport
from tests.unit.test_user_api import provide_overrides
from utils.misc import utc_now_naive
from utils.streamers import is_overlay_used_recently

TEST_CHANNEL = 123456  # twitch_id фикстуры test_user
ACHIEVEMENT = AchievementView(
    code="easter_dots",
    name="Ловец точек",
    icon="achievements/easter_dots.svg",
    level=1,
    roman=None,
    unlocked_at=datetime(2026, 11, 1),
)


@contextmanager
def profile_deps(*, live: bool = False, rank_cache: str | None = None, transport: Any = None):
    """Provide-зависимости страницы: кэш в памяти, Twitch и ачивки — фейки,
    twitchtracker — реальный сервис без сети."""
    rank_values = {"profile:tt_rank:test_user": rank_cache} if rank_cache else {}
    cache = MemoryCache(rank_values)
    twitch = SimpleNamespace(
        get_streams=AsyncMock(return_value={"test_user": object() if live else None}),
        get_followers_count=AsyncMock(return_value=999),
    )
    achievements = SimpleNamespace(evaluate_and_get=AsyncMock(return_value=[ACHIEVEMENT]))
    with provide_overrides(
        profile_page,
        {
            "cache": cache,
            "twitch": twitch,
            "achievements": achievements,
            "twitchtracker": TwitchTrackerRankService(cast(Cache, cache), transport),
        },
    ):
        yield SimpleNamespace(cache=cache, twitch=twitch, achievements=achievements)


@pytest_asyncio.fixture(loop_scope="session")
async def spawned(monkeypatch) -> AsyncGenerator[list[asyncio.Task], None]:
    """Фоновые задачи twitchtracker не утекают в общий loop: отменяем их в конце теста."""
    tasks: list[asyncio.Task] = []

    def spawn(coro, name=None):
        tasks.append(asyncio.create_task(coro, name=name))
        return tasks[-1]

    monkeypatch.setattr(tt_module, "spawn_logged_task", spawn)
    yield tasks
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_profile_renders_view_model(client, test_user):
    with profile_deps() as deps:
        resp = await client.get(f"/profile/{test_user.login_name}")
        resp_again = await client.get(f"/profile/{test_user.login_name}")

    assert resp.status_code == 200
    html = resp.text
    assert test_user.login_name in html
    assert f"ID: {test_user.id}" in html
    assert "Twitch ID: 123456" in html
    assert "Ловец точек" in html
    assert '"userInteractionCount": 999' in html  # живое число фолловеров из Helix
    # То же живое число — в блоке «Статистика» (раньше там было значение из БД на момент регистрации).
    assert len(re.findall(r"\b999\b", html)) == 2
    assert "Rank #" not in html  # ранг неизвестен — кнопка без «Rank #None»
    assert "TwitchTracker</button>" in html

    # Данные Helix кэшируются на 2 минуты: повторный просмотр Twitch не спрашивает.
    assert resp_again.status_code == 200
    deps.twitch.get_streams.assert_awaited_once()
    deps.twitch.get_followers_count.assert_awaited_once()
    assert deps.cache.values[f"profile:is_live:{TEST_CHANNEL}"] == "0"
    assert deps.cache.values[f"profile:followers:{TEST_CHANNEL}"] == "999"
    assert deps.cache.ttls[f"profile:is_live:{TEST_CHANNEL}"] == 120


async def test_profile_live_marker(client, test_user):
    with profile_deps(live=True):
        html = (await client.get(f"/profile/{test_user.login_name}")).text

    assert "● LIVE" in html


async def test_profile_unknown_login_is_404(client, test_user):
    with profile_deps():
        resp = await client.get("/profile/nobody_here")

    assert resp.status_code == 404


@pytest.mark.parametrize("in_beta_test", [True, False])
async def test_profile_beta_badge(client, test_user, in_beta_test):
    """Бейдж бета-тестера читал несуществующий ключ шаблона и не рисовался никогда."""
    test_user.in_beta_test = in_beta_test
    with profile_deps():
        html = (await client.get(f"/profile/{test_user.login_name}")).text

    assert ("Бета-тестер сервиса" in html) is in_beta_test


async def test_profile_does_not_wait_for_twitchtracker(client, test_user, spawned):
    """twitchtracker не отвечает — профиль отдаётся сразу и без ранга; фоновый запрос отменяем."""
    with profile_deps(transport=summary_transport(delay_s=60)):
        started = time.monotonic()
        resp = await client.get(f"/profile/{test_user.login_name}")
        elapsed = time.monotonic() - started

    assert resp.status_code == 200
    assert elapsed < 1
    assert "Rank #" not in resp.text
    assert len(spawned) == 1


async def test_profile_shows_cached_rank(client, test_user, spawned):
    with profile_deps(rank_cache="777"):
        html = (await client.get(f"/profile/{test_user.login_name}")).text

    assert "Rank #777" in html
    assert spawned == []


def test_overlay_usage_recency_is_computed_in_utc():
    """overlays_last_usage пишет база (наивное UTC) — «недавно» сверяется с UTC, а не с локальным временем."""
    now = utc_now_naive()

    assert is_overlay_used_recently(now - timedelta(days=13)) is True
    assert is_overlay_used_recently(now - timedelta(days=15)) is False
    assert is_overlay_used_recently(None) is False
