"""Юнит-тесты обогащения клипов данными Twitch (services/clips_enrich.py)."""

from typing import Any

import httpx
import pytest

from services.clips_enrich import ClipsMetaResolver


class FakeResponse:
    def __init__(self, data: list[dict[str, Any]], status_code: int = 200) -> None:
        self._data = data
        self.status_code = status_code
        self.text = "err"

    @property
    def is_success(self) -> bool:
        return self.status_code < 400

    def json(self) -> dict[str, Any]:
        return {"data": self._data}


class FakeHelix:
    """httpx-заглушка: отвечает по URL; ``fail`` — URL, которые отвечают ошибкой."""

    def __init__(self, answers: dict[str, list[dict[str, Any]]], fail: set[str] | None = None) -> None:
        self.answers = answers
        self.fail = fail or set()
        self.requests: list[tuple[str, list[tuple[str, str]]]] = []

    async def __aenter__(self) -> "FakeHelix":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def get(self, url: str, params: Any = None, **_kwargs: Any) -> FakeResponse:
        self.requests.append((url.rsplit("/", 1)[-1], list(params or [])))
        if url in self.fail:
            raise httpx.ConnectError("down")
        return FakeResponse(self.answers.get(url, []))


def clip(clip_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": clip_id,
        "creator_id": "111",
        "creator_name": "Viewer",
        "broadcaster_name": "Streamer",
        "game_id": "488191",
        "video_id": "555",
        "duration": 30,
        "vod_offset": None,
        "language": "ru",
        **extra,
    }


@pytest.fixture
def helix(monkeypatch: pytest.MonkeyPatch) -> FakeHelix:
    answers = {
        "https://api.twitch.tv/helix/users": [{"id": "111", "login": "viewer", "display_name": "Viewer"}],
        "https://api.twitch.tv/helix/games": [{"id": "488191", "name": "PlayerUnknown's Battlegrounds"}],
        "https://api.twitch.tv/helix/videos": [{"id": "555", "title": "Ранковый стрим"}],
    }
    fake = FakeHelix(answers)
    monkeypatch.setattr("services.clips_enrich.httpx.AsyncClient", lambda **_kwargs: fake)
    return fake


async def test_resolves_login_category_and_stream_title(helix: FakeHelix) -> None:
    resolver = ClipsMetaResolver()

    metas = await resolver.resolve_clips("token", [clip("c1"), clip("c2", vod_offset=480)])

    assert metas["c1"] == {
        "creator_login": "viewer",
        "broadcaster_name": "Streamer",
        "game_name": "PlayerUnknown's Battlegrounds",
        "duration": 30,
        "video_id": "555",
        "vod_offset": None,
        "stream_title": "Ранковый стрим",
        "language": "ru",
    }
    assert metas["c2"]["vod_offset"] == 480
    # Три батчевых запроса, по одному на каждый вид данных.
    assert [name for name, _ in helix.requests] == ["users", "games", "videos"]
    assert all(params for _, params in helix.requests)


async def test_unknown_ids_are_cached_as_empty(helix: FakeHelix) -> None:
    resolver = ClipsMetaResolver()
    # Twitch не знает таких id — строка уйдёт без логина/категории/названия стрима.
    odd = clip("c9", creator_id="404", game_id="0", video_id="")

    metas = await resolver.resolve_clips("token", [odd])

    assert metas["c9"]["creator_login"] is None
    assert metas["c9"]["game_name"] is None
    assert metas["c9"]["video_id"] is None
    assert len(helix.requests) == 2  # video_id пустой — VOD не запрашиваем


async def test_cached_values_skip_requests(helix: FakeHelix) -> None:
    resolver = ClipsMetaResolver()
    await resolver.resolve_clips("token", [clip("c1")])
    helix.requests.clear()

    await resolver.resolve_clips("token", [clip("c2")])

    assert helix.requests == []


async def test_failure_is_not_cached_and_does_not_block(helix: FakeHelix) -> None:
    helix.fail.add("https://api.twitch.tv/helix/games")
    resolver = ClipsMetaResolver()

    metas = await resolver.resolve_clips("token", [clip("c1")])

    assert metas["c1"]["game_name"] is None
    assert metas["c1"]["creator_login"] == "viewer"
    helix.fail.clear()
    helix.requests.clear()

    assert (await resolver.resolve_clips("token", [clip("c1")]))["c1"]["game_name"] == "PlayerUnknown's Battlegrounds"
    assert [name for name, _ in helix.requests] == ["games"]


async def test_batches_by_hundred(helix: FakeHelix) -> None:
    resolver = ClipsMetaResolver()
    clips = [clip(f"c{i}", creator_id=str(i), game_id="") for i in range(150)]

    await resolver.resolve_clips("token", clips)

    users_requests = [params for name, params in helix.requests if name == "users"]
    assert [len(params) for params in users_requests] == [100, 50]
