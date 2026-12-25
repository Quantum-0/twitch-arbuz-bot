# ruff: noqa: S101, ARG001, ARG002

"""Графики статистики (routers/api/user/stats.py): параметры запроса → StatisticsService, форма ответа."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from routers.api.user.stats import get_stats, get_stats_series, get_users_count
from tests.unit.test_user_api import provide_overrides

STATS = "/api/user/stats"
SERIES = f"{STATS}/series"
USERS_COUNT = f"{STATS}/users-count"
BUCKET = datetime(2026, 12, 25, 12, 0)
BUCKET_JSON = "2026-12-25T12:00:00"


def _statistics() -> SimpleNamespace:
    return SimpleNamespace(
        get_chart=AsyncMock(return_value=[(BUCKET, 7), (BUCKET, 0)]),
        get_chart_series=AsyncMock(return_value=[("кусь", [(BUCKET, 3)]), ("лизь", [(BUCKET, 1)])]),
        get_users_count_chart=AsyncMock(return_value=[(BUCKET, 142)]),
    )


@pytest.mark.parametrize("path", [STATS, SERIES, USERS_COUNT])
async def test_requires_session(client, path):
    resp = await client.get(path)

    assert resp.status_code == 401


async def test_chart_defaults(client, user_auth_mock):
    statistics = _statistics()

    with provide_overrides(get_stats, {"statistics": statistics}):
        resp = await client.get(STATS)

    assert resp.status_code == 200
    assert resp.json() == {
        "type": "message_incoming",
        "subtype": None,
        "period": "10m",
        "points": [
            {"datetime": BUCKET_JSON, "value": 7},
            {"datetime": BUCKET_JSON, "value": 0},  # пустые бакеты приходят нулями — график непрерывный
        ],
    }
    statistics.get_chart.assert_awaited_once_with(
        "message_incoming", subtype=None, channel_id=None, period="10m", dt_from=None, dt_to=None
    )


async def test_chart_parameters_are_forwarded(client, user_auth_mock):
    statistics = _statistics()

    with provide_overrides(get_stats, {"statistics": statistics}):
        resp = await client.get(
            STATS,
            params={
                "type": "command_handled",
                "subtype": "кусь",
                "period": "1h",
                "from": "2026-12-25T10:00:00",
                "to": "2026-12-25T12:00:00",
            },
        )

    assert resp.status_code == 200
    assert resp.json()["type"] == "command_handled"
    assert resp.json()["subtype"] == "кусь"
    assert resp.json()["period"] == "1h"
    statistics.get_chart.assert_awaited_once_with(
        "command_handled",
        subtype="кусь",
        channel_id=None,
        period="1h",
        dt_from=datetime(2026, 12, 25, 10, 0),
        dt_to=datetime(2026, 12, 25, 12, 0),
    )


async def test_series_top_and_range_are_forwarded(client, user_auth_mock):
    statistics = _statistics()

    with provide_overrides(get_stats_series, {"statistics": statistics}):
        resp = await client.get(SERIES, params={"top": 2, "period": "1d", "from": "2026-12-01T00:00:00"})

    assert resp.status_code == 200
    assert resp.json() == {
        "type": "command_handled",
        "period": "1d",
        "series": [
            {"subtype": "кусь", "points": [{"datetime": BUCKET_JSON, "value": 3}]},
            {"subtype": "лизь", "points": [{"datetime": BUCKET_JSON, "value": 1}]},
        ],
    }
    statistics.get_chart_series.assert_awaited_once_with(
        "command_handled",
        channel_id=None,
        period="1d",
        dt_from=datetime(2026, 12, 1),
        dt_to=None,
        top_n=2,
    )


async def test_users_count_defaults_to_days(client, user_auth_mock):
    statistics = _statistics()

    with provide_overrides(get_users_count, {"statistics": statistics}):
        resp = await client.get(USERS_COUNT)

    assert resp.status_code == 200
    assert resp.json() == {
        "type": "users_count",
        "subtype": None,
        "period": "1d",
        "points": [{"datetime": BUCKET_JSON, "value": 142}],
    }
    statistics.get_users_count_chart.assert_awaited_once_with(period="1d", dt_from=None, dt_to=None)


@pytest.mark.parametrize(
    ("path", "params"),
    [
        (STATS, {"type": "no_such_metric"}),
        (STATS, {"period": "2h"}),
        (STATS, {"from": "вчера"}),
        (STATS, {"to": "2026-13-45T00:00:00"}),
        (SERIES, {"top": 0}),
        (SERIES, {"top": 51}),
        (USERS_COUNT, {"period": "fortnight"}),
    ],
)
async def test_invalid_parameters_are_422(client, user_auth_mock, path, params):
    statistics = _statistics()
    route = {STATS: get_stats, SERIES: get_stats_series, USERS_COUNT: get_users_count}[path]

    with provide_overrides(route, {"statistics": statistics}):
        resp = await client.get(path, params=params)

    assert resp.status_code == 422
    assert not any(mock.await_count for mock in vars(statistics).values())
