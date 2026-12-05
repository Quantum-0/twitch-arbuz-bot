"""Юнит-тесты services/riot.py: выбор ключа, кэш, ошибки, повторы, типизированные методы."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

import services.riot as riot_mod
from config import settings
from schemas.riot import RiotAccount, RiotChampionRotations, RiotLeagueEntry
from services.cache import Cache
from services.riot import (
    ACCOUNT_SEARCH_HOSTS,
    HTTP_TIMEOUT_S,
    RUNTIME_KEY_CACHE,
    RiotAuthError,
    RiotForbiddenError,
    RiotGame,
    RiotNotConfiguredError,
    RiotNotFoundError,
    RiotRateLimiter,
    RiotRateLimitError,
    RiotService,
    RiotUnavailableError,
    RiotUnsupportedGameError,
    region_for_platform,
)
from tests.unit.fixtures.fake_redis import FakeRedis

ENV_KEY = "RGAPI-env0000000000000000000000000001"
MANUAL_KEY = "RGAPI-manual000000000000000000000002"
PUUID = "Of29" + "x" * 74
ACCOUNT_BODY = {"puuid": PUUID, "gameName": "Sailor Saturn", "tagLine": "RU1"}
LIMIT_HEADERS = {"X-App-Rate-Limit": "100:120,20:1", "X-App-Rate-Limit-Count": "1:120,1:1"}
LEAGUE_BODY = {
    "queueType": "RANKED_SOLO_5x5",
    "tier": "GOLD",
    "rank": "IV",
    "leaguePoints": 0,
    "wins": 34,
    "losses": 49,
}


class FakeResponse:
    def __init__(self, status_code: int = 200, json_body: Any = None, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self._json = json_body
        self.headers = {k.lower(): v for k, v in {**(headers or {}), **LIMIT_HEADERS}.items()}
        self.content = b"" if json_body is None else json.dumps(json_body).encode()
        self.text = self.content.decode()

    def json(self) -> Any:
        if self._json is None:
            raise ValueError("no body")
        return self._json


class FakeHttpClient:
    """Скриптованный httpx.AsyncClient: очередь ответов (исключения поднимаются)."""

    queue: list[FakeResponse | Exception] = []
    requests: list[dict[str, Any]] = []

    async def get(self, url: str, params=None, headers=None, timeout=None) -> FakeResponse:
        self.requests.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def __aenter__(self) -> FakeHttpClient:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False


class FakeClock:
    """Часы лимитера: ``no_sleep`` продвигает их на время «сна»."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def fake_client_factory(*_args: Any, **_kwargs: Any) -> FakeHttpClient:
    return FakeHttpClient()


@pytest.fixture
def http_fake(monkeypatch) -> type[FakeHttpClient]:
    FakeHttpClient.queue = []
    FakeHttpClient.requests = []
    monkeypatch.setattr(riot_mod.httpx, "AsyncClient", fake_client_factory)
    return FakeHttpClient


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch) -> None:
    """Ни один тест файла не должен уходить в настоящий Riot: HTTP только через http_fake."""

    class Blocked:
        def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
            raise AssertionError("real network call in Riot tests — use http_fake")

    monkeypatch.setattr(riot_mod.httpx, "AsyncClient", Blocked)


@pytest.fixture
def no_sleep(clock, monkeypatch) -> None:
    async def fake_sleep(seconds: float) -> None:
        clock.now += seconds

    monkeypatch.setattr(riot_mod.asyncio, "sleep", fake_sleep)


@pytest.fixture
def service(monkeypatch, clock) -> RiotService:
    monkeypatch.setattr(settings.riot, "api_key", SecretStr(ENV_KEY))
    for name in ("api_key_lol", "api_key_tft", "api_key_val"):
        monkeypatch.setattr(settings.riot, name, SecretStr(""))
    redis = FakeRedis()
    return RiotService(
        cache=Cache(redis=redis, binary_redis=redis),  # type: ignore[arg-type]
        limiter=RiotRateLimiter(clock=clock),
        clock=clock,
    )


def ok(body: Any, headers: dict[str, str] | None = None) -> FakeResponse:
    return FakeResponse(200, body, headers)


class TestKeyResolution:
    async def test_env_key_travels_only_in_header(self, service, http_fake):
        http_fake.queue.append(ok(ACCOUNT_BODY))
        account = await service.get_account(PUUID)
        request = http_fake.requests[0]
        assert account is not None
        assert account.puuid == PUUID
        assert account.riot_id == "Sailor Saturn#RU1"
        assert request["headers"] == {"X-Riot-Token": ENV_KEY}
        assert "RGAPI" not in request["url"]
        assert "api_key" not in request["url"]
        assert request["timeout"] == HTTP_TIMEOUT_S

    async def test_not_configured_raises_without_request(self, service, http_fake, monkeypatch):
        monkeypatch.setattr(settings.riot, "api_key", SecretStr(""))
        assert not await service.is_configured()
        with pytest.raises(RiotNotConfiguredError):
            await service.get_account(PUUID)
        assert http_fake.requests == []

    async def test_runtime_key_overrides_env(self, service, http_fake):
        await service.set_runtime_key(MANUAL_KEY)
        http_fake.queue.append(ok(ACCOUNT_BODY))
        await service.get_account(PUUID)
        assert http_fake.requests[0]["headers"] == {"X-Riot-Token": MANUAL_KEY}

    async def test_runtime_key_is_stored_encrypted(self, service):
        await service.set_runtime_key(MANUAL_KEY)
        raw = await service._cache.get_str(RUNTIME_KEY_CACHE)
        assert raw is not None
        assert MANUAL_KEY not in raw
        assert json.loads(raw)["updated_at"]

    async def test_clear_runtime_key_returns_to_env(self, service, http_fake):
        await service.set_runtime_key(MANUAL_KEY)
        await service.clear_runtime_key()
        http_fake.queue.append(ok(ACCOUNT_BODY))
        await service.get_account(PUUID)
        assert http_fake.requests[0]["headers"] == {"X-Riot-Token": ENV_KEY}

    async def test_undecryptable_runtime_key_falls_back_to_env(self, service, http_fake):
        await service._cache.set_str(RUNTIME_KEY_CACHE, json.dumps({"v": "not-a-fernet-token", "updated_at": "x"}))
        http_fake.queue.append(ok(ACCOUNT_BODY))
        await service.get_account(PUUID)
        assert http_fake.requests[0]["headers"] == {"X-Riot-Token": ENV_KEY}

    async def test_garbage_runtime_key_falls_back_to_env(self, service, http_fake):
        await service._cache.set_str(RUNTIME_KEY_CACHE, "}{")
        http_fake.queue.append(ok(ACCOUNT_BODY))
        await service.get_account(PUUID)
        assert http_fake.requests[0]["headers"] == {"X-Riot-Token": ENV_KEY}

    async def test_key_status_masks_key(self, service, monkeypatch):
        status = await service.key_status()
        assert status.source == "env"
        assert status.masked == "RGAPI-env0…0001"
        await service.set_runtime_key(MANUAL_KEY)
        status = await service.key_status()
        assert status.source == "override"
        assert status.masked == "RGAPI-manu…0002"
        assert status.updated_at is not None
        await service.clear_runtime_key()
        monkeypatch.setattr(settings.riot, "api_key", SecretStr(""))
        status = await service.key_status()
        assert status.source == "none"
        assert status.masked is None

    async def test_per_game_key_wins_over_common(self, service, http_fake, monkeypatch):
        monkeypatch.setattr(settings.riot, "api_key_tft", SecretStr("RGAPI-tft00000000000000000000000000003"))
        http_fake.queue.extend([ok(ACCOUNT_BODY), ok({"puuid": PUUID})])
        await service.get_account(PUUID)
        await service.get_tft_summoner(PUUID, "ru")
        assert http_fake.requests[0]["headers"]["X-Riot-Token"] == ENV_KEY
        assert http_fake.requests[1]["headers"]["X-Riot-Token"].startswith("RGAPI-tft0")

    async def test_any_game_key_is_used_for_account_requests(self, service, http_fake, monkeypatch):
        monkeypatch.setattr(settings.riot, "api_key", SecretStr(""))
        monkeypatch.setattr(settings.riot, "api_key_tft", SecretStr("RGAPI-tft00000000000000000000000000004"))
        assert await service.is_configured()
        http_fake.queue.append(ok(ACCOUNT_BODY))
        await service.get_account(PUUID)
        assert http_fake.requests[0]["headers"]["X-Riot-Token"].startswith("RGAPI-tft0")


class TestKeysPerGame:
    """Ключ у Riot выдаётся на игру: RIOT_API_KEY_LOL / _TFT / _VAL, общего ключа может не быть."""

    LOL_KEY = "RGAPI-lol00000000000000000000000000005"

    @pytest.fixture
    def lol_key_only(self, monkeypatch, service) -> str:  # noqa: ARG002 — service нужна ради порядка
        """Общий ключ убран, есть только ключ LoL. ``service`` указан зависимостью: помеченные
        ``usefixtures`` фикстеры pytest ставит раньше параметров теста, и без этого ``service``
        вернул бы общий ключ."""
        monkeypatch.setattr(settings.riot, "api_key", SecretStr(""))
        monkeypatch.setattr(settings.riot, "api_key_lol", SecretStr(self.LOL_KEY))
        for name in ("api_key_tft", "api_key_val"):
            monkeypatch.setattr(settings.riot, name, SecretStr(""))
        return self.LOL_KEY

    @pytest.mark.usefixtures("lol_key_only")
    async def test_valorant_without_key_is_unsupported(self, service, http_fake):
        """Пустой RIOT_API_KEY_VAL — не «не настроено», а «игра не поддерживается»: ни одного запроса."""
        assert not await service.is_configured(RiotGame.VAL)
        for request in (
            service.get_valorant_matchlist(PUUID, "eu"),
            service.get_valorant_content("eu"),
            service.get_platform_status(RiotGame.VAL, "eu"),
        ):
            with pytest.raises(RiotUnsupportedGameError) as caught:
                await request
            assert caught.value.game is RiotGame.VAL
        assert http_fake.requests == []

    @pytest.mark.usefixtures("lol_key_only")
    async def test_other_game_without_key_stays_not_configured(self, service, http_fake):
        with pytest.raises(RiotNotConfiguredError):
            await service.get_tft_league_entries(PUUID, "ru")
        assert http_fake.requests == []

    async def test_own_game_is_requested_with_own_key(self, service, http_fake, lol_key_only):
        http_fake.queue.append(ok([]))
        assert await service.get_lol_league_entries(PUUID, "ru") == []
        assert http_fake.requests[0]["headers"] == {"X-Riot-Token": lol_key_only}

    async def test_common_key_still_covers_valorant(self, service, http_fake):
        """Общий RIOT_API_KEY (или ручной ключ) действует на все игры — заглушка ни при чём."""
        http_fake.queue.append(ok({"puuid": PUUID, "history": []}))
        assert await service.get_valorant_matchlist(PUUID, "eu") is not None
        assert http_fake.requests[0]["headers"] == {"X-Riot-Token": ENV_KEY}

    async def test_placements_use_any_key_and_count_403_per_game(self, service, http_fake, lol_key_only):
        """Платформы ищутся любым ключом — на игру своего может ещё не быть. Но 403 на TFT и 403
        на VALORANT не должны вместе «доказывать», что общий для них ключ отклонён."""
        forbidden = {"status": {"message": "Forbidden", "status_code": 403}}
        http_fake.queue.extend([FakeResponse(403, forbidden), FakeResponse(403, forbidden)])

        with pytest.raises(RiotForbiddenError):
            await service.get_account_region(PUUID, RiotGame.TFT)
        with pytest.raises(RiotForbiddenError):
            await service.get_active_shard(PUUID)
        assert [request["headers"] for request in http_fake.requests] == [{"X-Riot-Token": lol_key_only}] * 2
        assert http_fake.requests[0]["url"].endswith(f"/riot/account/v1/region/by-game/tft/by-puuid/{PUUID}")
        assert http_fake.requests[1]["url"].endswith(f"/riot/account/v1/active-shards/by-game/val/by-puuid/{PUUID}")

        assert (await service.key_status()).rejected == ()
        http_fake.queue.append(ok(ACCOUNT_BODY))
        assert await service.get_account(PUUID) is not None
        assert http_fake.requests[2]["headers"] == {"X-Riot-Token": lol_key_only}


class TestCache:
    async def test_second_call_is_served_from_cache(self, service, http_fake):
        http_fake.queue.append(ok(ACCOUNT_BODY))
        await service.get_account(PUUID)
        assert (await service.get_account(PUUID)) is not None
        assert len(http_fake.requests) == 1

    async def test_cache_is_namespaced_by_key(self, service, http_fake):
        http_fake.queue.extend([ok(ACCOUNT_BODY), ok(ACCOUNT_BODY)])
        await service.get_account(PUUID)
        await service.set_runtime_key(MANUAL_KEY)
        await service.get_account(PUUID)
        assert len(http_fake.requests) == 2

    async def test_not_found_is_cached_for_live_game(self, service, http_fake):
        http_fake.queue.append(FakeResponse(404, {"httpStatus": 404, "errorCode": "NOT_FOUND"}))
        assert await service.get_lol_live_game(PUUID, "ru") is None
        assert await service.get_lol_live_game(PUUID, "ru") is None
        assert len(http_fake.requests) == 1

    async def test_forbidden_is_cached(self, service, http_fake):
        http_fake.queue.append(FakeResponse(403, {"status": {"message": "Forbidden", "status_code": 403}}))
        with pytest.raises(RiotForbiddenError):
            await service.get_valorant_matchlist(PUUID, "eu")
        with pytest.raises(RiotForbiddenError):
            await service.get_valorant_matchlist(PUUID, "eu")
        assert len(http_fake.requests) == 1

    async def test_bad_request_is_cached(self, service, http_fake):
        http_fake.queue.append(FakeResponse(400, {"status": {"message": "bad", "status_code": 400}}))
        with pytest.raises(riot_mod.RiotBadRequestError, match="bad"):
            await service.get_lol_league_entries(PUUID, "ru")
        with pytest.raises(riot_mod.RiotBadRequestError):
            await service.get_lol_league_entries(PUUID, "ru")
        assert len(http_fake.requests) == 1

    async def test_auth_error_pauses_requests_until_reset(self, service, http_fake):
        http_fake.queue.append(FakeResponse(401, {"status": {"message": "Unknown apikey", "status_code": 401}}))
        with pytest.raises(RiotAuthError, match="Unknown apikey"):
            await service.get_account(PUUID)
        with pytest.raises(RiotAuthError):
            await service.get_account(PUUID)
        assert len(http_fake.requests) == 1
        service.reset_state()
        http_fake.queue.append(ok(ACCOUNT_BODY))
        assert await service.get_account(PUUID) is not None
        assert len(http_fake.requests) == 2

    async def test_new_key_clears_auth_pause(self, service, http_fake):
        http_fake.queue.append(FakeResponse(401))
        with pytest.raises(RiotAuthError):
            await service.get_account(PUUID)
        await service.set_runtime_key(MANUAL_KEY)
        http_fake.queue.append(ok(ACCOUNT_BODY))
        assert await service.get_account(PUUID) is not None


class TestRetries:
    @pytest.mark.usefixtures("no_sleep")
    async def test_429_with_short_retry_after_is_retried(self, service, http_fake):
        http_fake.queue.extend([FakeResponse(429, {}, {"Retry-After": "1"}), ok(ACCOUNT_BODY)])
        assert await service.get_account(PUUID) is not None
        assert len(http_fake.requests) == 2

    @pytest.mark.usefixtures("no_sleep")
    async def test_429_with_long_retry_after_raises(self, service, http_fake):
        http_fake.queue.append(FakeResponse(429, {}, {"Retry-After": "30"}))
        with pytest.raises(RiotRateLimitError):
            await service.get_account(PUUID)
        assert len(http_fake.requests) == 1

    @pytest.mark.usefixtures("no_sleep")
    async def test_429_twice_raises(self, service, http_fake):
        http_fake.queue.extend(
            [FakeResponse(429, {}, {"Retry-After": "1"}), FakeResponse(429, {}, {"Retry-After": "1"})]
        )
        with pytest.raises(RiotRateLimitError):
            await service.get_account(PUUID)
        assert len(http_fake.requests) == 2

    @pytest.mark.usefixtures("no_sleep")
    async def test_500_is_retried_once(self, service, http_fake):
        http_fake.queue.extend([FakeResponse(503), ok(ACCOUNT_BODY)])
        assert await service.get_account(PUUID) is not None
        assert len(http_fake.requests) == 2

    @pytest.mark.usefixtures("no_sleep")
    async def test_500_twice_raises_unavailable(self, service, http_fake):
        http_fake.queue.extend([FakeResponse(500), FakeResponse(502)])
        with pytest.raises(RiotUnavailableError):
            await service.get_account(PUUID)
        assert len(http_fake.requests) == 2

    @pytest.mark.usefixtures("no_sleep")
    async def test_network_error_is_retried_then_raises(self, service, http_fake):
        http_fake.queue.extend([httpx.ConnectError("boom"), httpx.ConnectError("boom")])
        with pytest.raises(RiotUnavailableError):
            await service.get_account(PUUID)
        assert len(http_fake.requests) == 2

    async def test_string_body_raises_unavailable(self, service, http_fake):
        # Строка — валидный JSON, но не AccountDto: ошибка формата, а не транспорта
        http_fake.queue.append(ok("just-a-string"))
        with pytest.raises(RiotUnavailableError, match="формат"):
            await service.get_account(PUUID)

    async def test_404_body_without_json_is_reported(self, service, http_fake):
        http_fake.queue.append(FakeResponse(404, None))
        with pytest.raises(RiotNotFoundError):
            await service.get_lol_league_entries(PUUID, "ru")


class TestAccount:
    async def test_by_riot_id_searches_clusters_in_order(self, service, http_fake):
        http_fake.queue.extend([FakeResponse(404), ok(ACCOUNT_BODY)])
        account = await service.get_account_by_riot_id("Sailor Saturn", "RU1")
        assert account is not None
        assert account.game_name == "Sailor Saturn"
        hosts = [r["url"].split(".")[0].removeprefix("https://") for r in http_fake.requests]
        assert hosts == list(ACCOUNT_SEARCH_HOSTS[:2])
        assert http_fake.requests[0]["url"].endswith("/riot/account/v1/accounts/by-riot-id/Sailor%20Saturn/RU1")

    async def test_by_riot_id_not_found_returns_none(self, service, http_fake):
        http_fake.queue.extend([FakeResponse(404) for _ in ACCOUNT_SEARCH_HOSTS])
        assert await service.get_account_by_riot_id("Nobody", "0000") is None
        assert len(http_fake.requests) == len(ACCOUNT_SEARCH_HOSTS)

    async def test_by_riot_id_other_errors_propagate(self, service, http_fake):
        http_fake.queue.append(FakeResponse(403))
        with pytest.raises(RiotForbiddenError):
            await service.get_account_by_riot_id("Sailor Saturn", "RU1")
        assert len(http_fake.requests) == 1

    async def test_account_region_not_found_returns_none(self, service, http_fake):
        http_fake.queue.append(FakeResponse(404))
        assert await service.get_account_region(PUUID, riot_mod.RiotGame.LOL) is None
        assert http_fake.requests[0]["url"].endswith(f"/riot/account/v1/region/by-game/lol/by-puuid/{PUUID}")

    async def test_account_region_found(self, service, http_fake):
        http_fake.queue.append(ok({"puuid": PUUID, "game": "lol", "region": "ru"}))
        region = await service.get_account_region(PUUID, riot_mod.RiotGame.LOL)
        assert region is not None
        assert region.region == "ru"

    async def test_active_shard(self, service, http_fake):
        http_fake.queue.append(ok({"puuid": PUUID, "game": "val", "activeShard": "eu"}))
        shard = await service.get_active_shard(PUUID)
        assert shard is not None
        assert shard.active_shard == "eu"


class TestTypedMethods:
    async def test_league_entries(self, service, http_fake):
        entry = {
            "queueType": "RANKED_SOLO_5x5",
            "tier": "GOLD",
            "rank": "IV",
            "leaguePoints": 0,
            "wins": 34,
            "losses": 49,
        }
        http_fake.queue.append(ok([entry]))
        entries = await service.get_lol_league_entries(PUUID, "ru")
        assert entries == [RiotLeagueEntry.model_validate(entry)]
        assert entries[0].league_points == 0
        assert entries[0].mini_series is None

    async def test_bad_shape_is_error_and_not_cached(self, service, http_fake):
        """200 с «кривым» телом — ошибка формата, а не «ранга нет»; в кэш не попадает."""
        http_fake.queue.extend([ok({"unexpected": 1}), ok([LEAGUE_BODY])])
        with pytest.raises(RiotUnavailableError, match="формат"):
            await service.get_lol_league_entries(PUUID, "ru")
        assert len(await service.get_lol_league_entries(PUUID, "ru")) == 1
        assert len(http_fake.requests) == 2

    async def test_live_game(self, service, http_fake):
        body = {
            "gameId": 1,
            "gameStartTime": 1_700_000_000_000,
            "gameLength": 300,
            "platformId": "RU",
            "gameMode": "KIWI",
            "mapId": 12,
            "gameQueueConfigId": 2400,
            "participants": [
                {"puuid": PUUID, "teamId": 100, "championId": 51, "riotId": "x#RU"},
                {"puuid": None, "teamId": 200, "championId": 1, "bot": True},
            ],
        }
        http_fake.queue.append(ok(body))
        game = await service.get_lol_live_game(PUUID, "ru")
        assert game is not None
        assert game.game_queue_config_id == 2400
        assert game.game_mode == "KIWI"
        assert game.participants[0].puuid == PUUID
        assert game.participants[1].bot is True
        # руны и заклинания не моделируются
        assert not hasattr(game.participants[0], "perks")
        assert (
            http_fake.requests[0]["url"]
            == f"https://ru.api.riotgames.com/lol/spectator/v5/active-games/by-summoner/{PUUID}"
        )

    async def test_tft_live_game_uses_lol_spectator_prefix(self, service, http_fake):
        http_fake.queue.append(FakeResponse(404))
        assert await service.get_tft_live_game(PUUID, "ru") is None
        assert "/lol/spectator/tft/v5/active-games/by-puuid/" in http_fake.requests[0]["url"]

    async def test_match_ids_params_and_regional_host(self, service, http_fake):
        http_fake.queue.append(ok(["RU_1", "RU_2", 3]))
        ids = await service.get_lol_match_ids(PUUID, "ru", count=10, start_time=100, queue=420)
        assert ids == ["RU_1", "RU_2"]
        request = http_fake.requests[0]
        assert request["url"].startswith("https://europe.api.riotgames.com/lol/match/v5/matches/by-puuid/")
        assert request["params"] == {"count": 10, "startTime": 100, "queue": 420}

    async def test_match_ids_count_is_clamped(self, service, http_fake):
        http_fake.queue.append(ok([]))
        await service.get_lol_match_ids(PUUID, "ru", count=500)
        assert http_fake.requests[0]["params"]["count"] == 100

    async def test_match(self, service, http_fake):
        http_fake.queue.append(ok({"metadata": {"matchId": "RU_1"}, "info": {"queueId": 420, "gameDuration": 1800}}))
        match = await service.get_lol_match("RU_1", "ru")
        assert match is not None
        assert match.info.queue_id == 420
        assert match.metadata.match_id == "RU_1"
        assert http_fake.requests[0]["url"].endswith("/lol/match/v5/matches/RU_1")

    async def test_tft_match_reads_both_queue_spellings(self, service, http_fake):
        http_fake.queue.append(ok({"metadata": {}, "info": {"queueId": 1100, "game_datetime": 1}}))
        http_fake.queue.append(ok({"metadata": {}, "info": {"queue_id": 1090}}))
        first = await service.get_tft_match("RU_1", "ru")
        second = await service.get_tft_match("RU_2", "ru")
        assert first is not None
        assert first.info.queue_id == 1100
        assert second is not None
        assert second.info.queue_id == 1090

    async def test_top_masteries(self, service, http_fake):
        http_fake.queue.append(ok([{"championId": 51, "championLevel": 7, "championPoints": 100_000}]))
        masteries = await service.get_top_masteries(PUUID, "ru", count=3)
        assert masteries[0].champion_id == 51
        assert masteries[0].champion_level == 7
        assert http_fake.requests[0]["params"] == {"count": 3}

    async def test_unexpected_shape_raises_unavailable(self, service, http_fake):
        http_fake.queue.append(ok({"puuid": PUUID, "gameName": ["not", "a", "string"]}))
        with pytest.raises(RiotUnavailableError, match="формат"):
            await service.get_account(PUUID)

    async def test_platform_status_paths(self, service, http_fake):
        for game, path in (
            (riot_mod.RiotGame.LOL, "/lol/status/v4/platform-data"),
            (riot_mod.RiotGame.TFT, "/tft/status/v1/platform-data"),
            (riot_mod.RiotGame.VAL, "/val/status/v1/platform-data"),
        ):
            http_fake.queue.append(ok({"id": "ru", "name": "RU", "maintenances": [], "incidents": []}))
            status = await service.get_platform_status(game, "ru")
            assert status.name == "RU"
            assert http_fake.requests[-1]["url"].endswith(path)

    async def test_valorant_content_locale(self, service, http_fake):
        http_fake.queue.append(ok({"version": "1", "characters": [{"name": "Jett", "id": "jett"}]}))
        content = await service.get_valorant_content("eu", "ru-RU")
        assert content.characters[0].name == "Jett"
        assert http_fake.requests[0]["params"] == {"locale": "ru-RU"}


class TestVerifyKey:
    async def test_accepted_key(self, service, http_fake):
        http_fake.queue.append(FakeResponse(404))
        check = await service.verify_api_key(MANUAL_KEY)
        assert check.ok
        assert check.status == 404
        assert check.app_rate_limit == "100:120,20:1"
        assert http_fake.requests[0]["headers"] == {"X-Riot-Token": MANUAL_KEY}

    async def test_rejected_key_carries_riot_message(self, service, http_fake):
        http_fake.queue.append(FakeResponse(401, {"status": {"message": "Unknown apikey", "status_code": 401}}))
        check = await service.verify_api_key(MANUAL_KEY)
        assert not check.ok
        assert check.status == 401
        assert check.message == "Unknown apikey"

    async def test_forbidden_key_is_rejected(self, service, http_fake):
        http_fake.queue.append(FakeResponse(403))
        assert not (await service.verify_api_key(MANUAL_KEY)).ok

    async def test_rate_limited_probe_is_not_accepted(self, service, http_fake):
        http_fake.queue.append(FakeResponse(429))
        assert not (await service.verify_api_key(MANUAL_KEY)).ok

    @pytest.mark.usefixtures("no_sleep")
    async def test_network_error_is_reported(self, service, http_fake):
        http_fake.queue.append(httpx.ConnectError("down"))
        check = await service.verify_api_key(MANUAL_KEY)
        assert not check.ok
        assert check.status is None
        assert "недоступен" in (check.message or "")


class TestRouting:
    @pytest.mark.parametrize(
        ("platform", "region"),
        [("ru", "europe"), ("euw1", "europe"), ("na1", "americas"), ("kr", "asia"), ("oc1", "sea"), ("XX", "europe")],
    )
    def test_region_for_platform(self, platform, region):
        assert region_for_platform(platform) == region


class TestSchemas:
    def test_account_accepts_both_spellings(self):
        assert RiotAccount.model_validate({"puuid": PUUID, "gameName": "A"}).game_name == "A"
        assert RiotAccount.model_validate({"puuid": PUUID, "game_name": "A"}).game_name == "A"

    def test_unknown_fields_are_ignored(self):
        account = RiotAccount.model_validate({"puuid": PUUID, "somethingNew": 1})
        assert account.riot_id == ""


class TestRejectedKey:
    """Истёкший development-ключ Riot отвечает 403 — его надо отличать от закрытого метода."""

    async def test_403_on_two_methods_pauses_only_that_game(self, service, http_fake):
        forbidden = {"status": {"message": "Forbidden", "status_code": 403}}
        http_fake.queue.extend([FakeResponse(403, forbidden), FakeResponse(403, forbidden)])
        with pytest.raises(RiotForbiddenError):
            await service.get_lol_live_game(PUUID, "ru")
        with pytest.raises(RiotAuthError, match="403"):
            await service.get_lol_league_entries(PUUID, "ru")
        assert len(http_fake.requests) == 2
        # LoL встал на паузу — без запросов к Riot; TFT и account не тронуты
        with pytest.raises(RiotAuthError):
            await service.get_lol_match("RU1_1", "ru")
        assert len(http_fake.requests) == 2
        http_fake.queue.append(ok({"puuid": PUUID}))
        assert await service.get_account(PUUID) is not None
        http_fake.queue.append(ok([]))
        assert await service.get_tft_league_entries(PUUID, "ru") == []

    async def test_403_on_same_method_twice_keeps_forbidden(self, service, http_fake):
        """Один и тот же метод — ключу закрыт именно он, а не весь ключ."""
        http_fake.queue.append(FakeResponse(403))
        with pytest.raises(RiotForbiddenError):
            await service.get_valorant_matchlist(PUUID, "eu")
        with pytest.raises(RiotForbiddenError):  # из отрицательного кэша
            await service.get_valorant_matchlist(PUUID, "eu")
        assert (await service.key_status()).rejected == ()
        assert (await service.key_status()).warning is not None

    async def test_success_in_same_game_resets_forbidden_streak(self, service, http_fake):
        http_fake.queue.extend([FakeResponse(403), ok({"freeChampionIds": []}), FakeResponse(403)])
        with pytest.raises(RiotForbiddenError):
            await service.get_valorant_matchlist(PUUID, "eu")
        assert await service.get_valorant_content("eu") is not None
        with pytest.raises(RiotForbiddenError):  # не два разных метода подряд
            await service.get_valorant_match(PUUID, "eu")
        assert (await service.key_status()).rejected == ()

    async def test_success_in_other_game_keeps_forbidden_streak(self, service, http_fake):
        """Пауза считается на игру: успех LoL не отменяет того, что VALORANT ключу закрыт."""
        http_fake.queue.extend([FakeResponse(403), ok(ACCOUNT_BODY), FakeResponse(403)])
        with pytest.raises(RiotForbiddenError):
            await service.get_valorant_matchlist(PUUID, "eu")
        assert await service.get_account(PUUID) is not None
        with pytest.raises(RiotAuthError, match="403"):
            await service.get_valorant_match(PUUID, "eu")
        assert any("VALORANT" in reason for reason in (await service.key_status()).rejected)
        # LoL и аккаунты продолжают работать
        http_fake.queue.append(ok(ACCOUNT_BODY))
        assert await service.get_account(PUUID) is not None

    async def test_key_status_reports_rejection(self, service, http_fake):
        http_fake.queue.append(FakeResponse(401, {"status": {"message": "Unknown apikey", "status_code": 401}}))
        with pytest.raises(RiotAuthError):
            await service.get_account(PUUID)
        status = await service.key_status()
        assert status.source == "env"
        assert len(status.rejected) == 1
        assert "401" in status.rejected[0]
        await service.set_runtime_key(MANUAL_KEY)
        assert (await service.key_status()).rejected == ()

    async def test_rejected_key_is_not_negatively_cached(self, service, http_fake, monkeypatch):
        monkeypatch.setattr(riot_mod, "AUTH_PAUSE_S", 0)
        http_fake.queue.extend([FakeResponse(401), ok(ACCOUNT_BODY)])
        with pytest.raises(RiotAuthError):
            await service.get_account(PUUID)
        assert await service.get_account(PUUID) is not None


class TestLimiterWait:
    async def test_single_long_wait_raises(self, service, http_fake):
        service._limiter.block("europe", 60.0)
        with pytest.raises(RiotRateLimitError):
            await service.get_account(PUUID)
        assert http_fake.requests == []

    @pytest.mark.usefixtures("no_sleep")
    async def test_total_wait_is_bounded(self, service, clock):
        """Слоты ждём суммарно не дольше MAX_LIMITER_WAIT_S — иначе чат не получит ответ вовсе."""

        class AlwaysBusy:
            def __init__(self) -> None:
                self.waits = [6.0, 5.0, 1.0]

            def acquire(self, host: str) -> float:  # noqa: ARG002
                return self.waits.pop(0) if len(self.waits) > 1 else self.waits[0]

            def sync(self, *args: Any) -> None:  # noqa: ARG002
                return None

        service._limiter = AlwaysBusy()  # type: ignore[assignment]
        with pytest.raises(RiotRateLimitError):
            await service._request(None, "europe", "/x", validate=None)
        # 0 + 6 ≤ 10 — ждём; 6 + 5 > 10 — стоп
        assert clock.now == 1006.0

    async def test_concurrent_waiters_do_not_hang(self, monkeypatch):
        """Три команды одновременно при лимите 1 запрос в 0.1 с: двое уходят, третий — сразу с ошибкой."""
        monkeypatch.setattr(riot_mod, "MAX_LIMITER_WAIT_S", 0.15)
        # Заголовки лимитов в фейковых ответах подменили бы окна лимитера на 20/с
        monkeypatch.setattr(sys.modules[__name__], "LIMIT_HEADERS", {})
        redis = FakeRedis()
        realtime = RiotService(cache=Cache(redis=redis, binary_redis=redis), limiter=RiotRateLimiter(specs=((1, 0.1),)))
        monkeypatch.setattr(riot_mod.httpx, "AsyncClient", fake_client_factory)
        FakeHttpClient.queue = [ok(ACCOUNT_BODY)] * 3
        FakeHttpClient.requests = []
        results = await asyncio.gather(
            *(realtime._request(None, "europe", "/x", validate=None) for _ in range(3)), return_exceptions=True
        )
        assert sum(isinstance(item, dict) for item in results) == 2
        assert sum(isinstance(item, RiotRateLimitError) for item in results) == 1
        assert len(FakeHttpClient.requests) == 2


class TestRuntimeKeyResilience:
    async def test_redis_outage_keeps_last_runtime_key(self, service, monkeypatch):
        await service.set_runtime_key(MANUAL_KEY)
        redis = service._cache._r
        monkeypatch.setattr(redis, "get", AsyncMock(side_effect=ConnectionError("redis down")))
        assert await service._api_key(None) == MANUAL_KEY
        assert (await service.key_status()).source == "override"

    async def test_env_key_is_trimmed(self, service, http_fake, monkeypatch):
        monkeypatch.setattr(settings.riot, "api_key", SecretStr(f"  {ENV_KEY}\n"))
        http_fake.queue.append(ok(ACCOUNT_BODY))
        await service.get_account(PUUID)
        assert http_fake.requests[0]["headers"] == {"X-Riot-Token": ENV_KEY}


class TestPlacementLookup:
    async def test_region_falls_back_to_next_cluster(self, service, http_fake):
        body = {"puuid": PUUID, "game": "lol", "region": "na1"}
        http_fake.queue.extend([FakeResponse(404), ok(body)])
        region = await service.get_account_region(PUUID, RiotGame.LOL, hosts=("europe", "americas"))
        assert region is not None
        assert region.region == "na1"
        assert len(http_fake.requests) == 2
        # «нет на europe» запомнен надолго, найденное — тоже
        await service.get_account_region(PUUID, RiotGame.LOL, hosts=("europe", "americas"))
        assert len(http_fake.requests) == 2

    async def test_shard_not_found_anywhere(self, service, http_fake):
        http_fake.queue.extend([FakeResponse(404), FakeResponse(404)])
        assert await service.get_active_shard(PUUID, hosts=("europe", "americas")) is None
        assert await service.get_active_shard(PUUID, hosts=("europe", "americas")) is None
        assert len(http_fake.requests) == 2


class TestForgetAccount:
    async def test_forget_account_removes_only_this_account(self, service):
        other = "z" * 78
        for name in (
            f"riot:{service._fingerprint(ENV_KEY)}:account:puuid:{PUUID}",
            f"riot:{service._fingerprint(ENV_KEY)}:lol:league:ru:{PUUID}",
            f"riot:{service._fingerprint(ENV_KEY)}:account:riot:sailor saturn:ru1:europe",
            f"riot:{service._fingerprint(ENV_KEY)}:account:puuid:{other}",
            f"riot:{service._fingerprint(ENV_KEY)}:lol:match:RU1_1",
        ):
            await service._cache.set_str(name, "{}", ttl=60)
        deleted = await service.forget_account(PUUID, "Sailor Saturn", "RU1")
        assert deleted == 3
        keys = set(service._cache._r.values)
        assert f"cache:riot:{service._fingerprint(ENV_KEY)}:account:puuid:{other}" in keys
        assert f"cache:riot:{service._fingerprint(ENV_KEY)}:lol:match:RU1_1" in keys
        assert not any(PUUID in key or "sailor saturn" in key for key in keys)


class TestStrictAnswers:
    async def test_match_ids_non_list_is_error(self, service, http_fake):
        http_fake.queue.extend([ok({"ids": []}), ok(["RU1_1"])])
        with pytest.raises(RiotUnavailableError):
            await service.get_lol_match_ids(PUUID, "ru")
        assert await service.get_lol_match_ids(PUUID, "ru") == ["RU1_1"]

    async def test_match_ids_short_cache_ttl(self, service, http_fake):
        http_fake.queue.append(ok(["RU1_1"]))
        await service.get_lol_match_ids(PUUID, "ru", count=1, cache_ttl=42)
        key = f"cache:riot:{service._fingerprint(ENV_KEY)}:lol:match-ids:ru:{PUUID}:1:None:None:None"
        assert service._cache._r.ttls[key] == 42


class TestVerifyKeyStrictness:
    @pytest.mark.parametrize("status", [302, 400, 405])
    async def test_unexpected_status_is_not_proof(self, service, http_fake, status):
        http_fake.queue.append(FakeResponse(status))
        assert not (await service.verify_api_key(MANUAL_KEY)).ok

    async def test_200_is_proof(self, service, http_fake):
        http_fake.queue.append(ok(ACCOUNT_BODY))
        assert (await service.verify_api_key(MANUAL_KEY)).ok


class TestRotationsSchema:
    def test_wire_fields(self):
        rotations = RiotChampionRotations.model_validate(
            {"freeChampionIds": [1, 2], "freeChampionIdsForNewPlayers": [18], "maxNewPlayerLevel": 10}
        )
        assert rotations.free_champion_ids == [1, 2]
        assert rotations.free_champion_ids_for_new_players == [18]


class TestRateLimitHaltsTraffic:
    @pytest.mark.usefixtures("no_sleep")
    async def test_429_with_long_retry_after_blocks_host(self, service, http_fake):
        """Riot просит остановиться на 30 с — второй запрос не должен уйти в сеть."""
        http_fake.queue.append(FakeResponse(429, {}, {"Retry-After": "30"}))
        with pytest.raises(RiotRateLimitError):
            await service.get_account(PUUID)
        with pytest.raises(RiotRateLimitError):
            await service.get_account(PUUID)
        assert len(http_fake.requests) == 1

    @pytest.mark.usefixtures("no_sleep")
    async def test_huge_retry_after_is_capped(self, service, http_fake):
        http_fake.queue.append(FakeResponse(429, {}, {"Retry-After": "1e9"}))
        with pytest.raises(RiotRateLimitError):
            await service.get_account(PUUID)
        assert service._limiter._blocked_until["europe"] - service._clock() <= riot_mod.MAX_429_BLOCK_S
