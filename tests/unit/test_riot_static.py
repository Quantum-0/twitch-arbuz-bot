"""Юнит-тесты services/riot_static.py и utils/misc.py: справочники режимов, ранги, Data Dragon."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

import services.riot_static as riot_static_mod
from schemas.riot import RiotLeagueEntry
from services.cache import Cache
from services.riot_static import (
    KIND_ACCUSATIVE,
    LOL_QUEUE_INFO,
    TFT_QUEUE_FALLBACK,
    MatchKind,
    RiotStaticDataService,
    _prettify,
    lol_queue_info,
    opgg_lol_url,
    rank_ru,
    tft_queue_info,
    tft_queue_kind,
    winrate,
)
from tests.unit.fixtures.fake_redis import FakeRedis
from utils.misc import mask_secret, plural_ru


class FakeJsonResponse:
    def __init__(self, body: Any) -> None:
        self._body = body

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self._body


class FakeStaticClient:
    """httpx.AsyncClient для Data Dragon: ответ по подстроке URL."""

    responses: dict[str, Any] = {}
    requests: list[str] = []
    fail = False

    async def get(self, url: str, timeout: float | None = None) -> FakeJsonResponse:
        assert timeout is not None, "запрос без таймаута"
        self.requests.append(url)
        # Точка yield: параллельные вызовы успевают дойти до загрузки одновременно
        await asyncio.sleep(0)
        if self.fail:
            raise httpx.ConnectError("down")
        for part, body in self.responses.items():
            if part in url:
                return FakeJsonResponse(body)
        raise AssertionError(f"unexpected url {url}")

    async def __aenter__(self) -> FakeStaticClient:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False


CHAMPIONS = {
    "data": {
        "Aatrox": {"id": "Aatrox", "key": "266", "name": "Аатрокс"},
        "Jinx": {"id": "Jinx", "key": "222", "name": "Джинкс"},
    }
}
TFT_QUEUES = {
    "version": "16.23.1",
    "data": {
        "1090": {"id": "1090", "name": "ОБЫЧНАЯ", "queueType": "NORMAL_TFT"},
        "1100": {"id": "1100", "name": "РАНГОВАЯ", "queueType": "RANKED_TFT"},
        "1130": {"id": "1130", "name": "ВА-БАНК", "queueType": "RANKED_TFT_TURBO"},
    },
}


def fake_client_factory(*_args: Any, **_kwargs: Any) -> FakeStaticClient:
    return FakeStaticClient()


@pytest.fixture
def static_http(monkeypatch) -> type[FakeStaticClient]:
    FakeStaticClient.responses = {"versions.json": ["16.23.1", "16.22.1"]}
    FakeStaticClient.requests = []
    FakeStaticClient.fail = False
    monkeypatch.setattr(riot_static_mod.httpx, "AsyncClient", fake_client_factory)
    return FakeStaticClient


def make_service(redis: FakeRedis | None = None) -> RiotStaticDataService:
    redis = redis or FakeRedis()
    return RiotStaticDataService(cache=Cache(redis=redis, binary_redis=redis))  # type: ignore[arg-type]


class TestLolQueueInfo:
    @pytest.mark.parametrize(
        ("queue_id", "name", "kind"),
        [
            (420, "Ранговая соло/дуо", MatchKind.RANKED),
            (440, "Ранговая флекс", MatchKind.RANKED),
            (450, "ARAM", MatchKind.ARAM),
            (2400, "ARAM: Хаос", MatchKind.KIWI),
            (1700, "Арена", MatchKind.ARENA),
            (2300, "Brawl", MatchKind.BRAWL),
            (490, "Быстрая игра", MatchKind.NORMAL),
        ],
    )
    def test_known_queues(self, queue_id, name, kind):
        info = lol_queue_info(queue_id)
        assert (info.name, info.kind) == (name, kind)

    def test_unknown_queue_falls_back_to_mode(self):
        info = lol_queue_info(9999, "cherry")
        assert info.name == "Арена"
        assert info.kind == MatchKind.ARENA

    def test_unknown_queue_and_mode_shows_raw_code(self):
        assert lol_queue_info(9999, "NEWMODE").name == "Режим 9999"
        assert lol_queue_info(None, "NEWMODE").name == "Режим NEWMODE"
        assert lol_queue_info(None, None).name == "Режим ?"

    def test_queue_wins_over_mode(self):
        # 2400 приходит с gameMode KIWI — название берём из очереди
        assert lol_queue_info(2400, "CLASSIC").name == "ARAM: Хаос"

    def test_accusative_phrases(self):
        assert lol_queue_info(0).accusative == "в кастомку"
        assert lol_queue_info(1400).accusative == "в Ultimate Spellbook"

    def test_every_non_other_kind_has_group_phrase(self):
        for kind in MatchKind:
            if kind != MatchKind.OTHER:
                assert KIND_ACCUSATIVE[kind].startswith("в ")

    def test_fallback_names_are_distinct_from_queue_ids_in_riot_constants(self):
        # Ключевые очереди, на которые опирается бот
        for queue_id in (420, 440, 450, 490, 1700, 2300, 2400):
            assert queue_id in LOL_QUEUE_INFO


class TestTftQueueInfo:
    def test_data_dragon_name_is_prettified(self):
        info = tft_queue_info(1130, "RANKED_TFT_TURBO", "ВА-БАНК")
        assert info.name == "Ва-банк"
        assert info.kind == MatchKind.TFT_RANKED

    def test_fallback_when_data_dragon_is_unavailable(self):
        info = tft_queue_info(1100)
        assert info.name == "Ранговая"
        assert info.kind == MatchKind.TFT_RANKED
        assert tft_queue_info(1090).kind == MatchKind.TFT_NORMAL
        assert tft_queue_info(1110).kind == MatchKind.OTHER

    def test_every_fallback_queue_resolves(self):
        for queue_id in TFT_QUEUE_FALLBACK:
            assert tft_queue_info(queue_id).name != f"Режим {queue_id}"

    def test_unknown_queue(self):
        assert tft_queue_info(777).name == "Режим 777"
        assert tft_queue_info(None).name == "Режим ?"

    def test_queue_kind(self):
        assert tft_queue_kind("RANKED_TFT_DOUBLE_UP") == MatchKind.TFT_RANKED
        assert tft_queue_kind("NORMAL_TFT") == MatchKind.TFT_NORMAL
        assert tft_queue_kind(None) == MatchKind.OTHER


class TestPrettify:
    @pytest.mark.parametrize(
        ("source", "result"),
        [
            ("ВА-БАНК", "Ва-банк"),
            ("ОБЫЧНАЯ", "Обычная"),
            ("СОКРОВИЩЕ БРЮХАЧА CLASSIC", "Сокровище Брюхача Classic"),
            ("КОЛИЗЕЙ K.O. БРЮХАЧА", "Колизей K.O. Брюхача"),
            ("УЛЫБКА УДАЧИ", "Улыбка Удачи"),
            ("НОВЫЙ ПИР ЗВЕРЕЙ", "Новый Пир Зверей"),
            ("K.O. БРЮХАЧА", "K.O. Брюхача"),
        ],
    )
    def test_all_caps_words_are_capitalized(self, source, result):
        assert _prettify(source) == result

    @pytest.mark.parametrize(
        ("mode", "phrase"),
        [
            ("CLASSIC", "в Классику"),
            ("PRACTICETOOL", "в Практику"),
            ("KINGPORO", "в Легенду о Поро-короле"),
            ("ARSR", "во Все случайные"),
            ("ONEFORALL", "в «Один за всех»"),
            ("SWIFTPLAY", "в Свифтоплей"),
        ],
    )
    def test_fallback_mode_names_have_accusative(self, mode, phrase):
        assert lol_queue_info(9999, mode).accusative == phrase

    def test_unknown_queue_phrase_is_grammatical(self):
        assert lol_queue_info(9999, None).accusative == "в режим 9999"
        assert tft_queue_info(4242, "NORMAL_TFT").accusative == "в режим 4242"


class TestRankRu:
    def test_tier_with_division_and_points(self):
        entry = RiotLeagueEntry.model_validate({"tier": "GOLD", "rank": "IV", "leaguePoints": 86})
        assert rank_ru(entry) == "Золото IV, 86 LP"

    def test_zero_points_are_kept(self):
        entry = RiotLeagueEntry.model_validate({"tier": "GOLD", "rank": "IV", "leaguePoints": 0})
        assert rank_ru(entry) == "Золото IV, 0 LP"

    def test_apex_tier_has_no_division(self):
        entry = RiotLeagueEntry.model_validate({"tier": "MASTER", "rank": "I", "leaguePoints": 1234})
        assert rank_ru(entry) == "Мастер, 1234 LP"

    def test_promo_series(self):
        entry = RiotLeagueEntry.model_validate(
            {"tier": "SILVER", "rank": "I", "leaguePoints": 100, "miniSeries": {"wins": 2, "losses": 1, "target": 3}}
        )
        assert rank_ru(entry) == "Серебро I, 100 LP (промо 2/3)"

    def test_tft_turbo_uses_rated_tier(self):
        entry = RiotLeagueEntry.model_validate(
            {"queueType": "RANKED_TFT_TURBO", "ratedTier": "ORANGE", "ratedRating": 2345}
        )
        assert rank_ru(entry) == "Оранжевый, 2345"

    def test_unknown_tier_is_kept(self):
        entry = RiotLeagueEntry.model_validate({"tier": "MYTHIC", "rank": "II", "leaguePoints": 5})
        assert rank_ru(entry) == "MYTHIC II, 5 LP"

    def test_missing_tier_is_placements(self):
        """Запись лиги без лиги (tier NONE/пусто) — плейсменты, а не «Бронза NONE»."""
        assert rank_ru(RiotLeagueEntry()) == "плейсменты"
        assert rank_ru(RiotLeagueEntry(tier="NONE", rank="NONE", league_points=0)) == "плейсменты"
        assert rank_ru(RiotLeagueEntry(tier="GOLD", rank="NONE", league_points=12)) == "Золото, 12 LP"


class TestWinrate:
    def test_winrate(self):
        assert winrate(3, 1) == 75
        assert winrate(0, 0) is None
        assert winrate(None, None) is None
        assert winrate(1, 2) == 33


class TestOpgg:
    def test_url_matches_user_example(self):
        assert opgg_lol_url("ru", "Eat Me OwO", "MEOW") == "https://op.gg/ru/lol/summoners/ru/Eat%20Me%20OwO-MEOW"

    def test_platform_slugs(self):
        assert "/summoners/euw/" in opgg_lol_url("EUW1", "A", "B")
        assert "/summoners/na/" in opgg_lol_url("na1", "A", "B")
        assert "/summoners/ru/" in opgg_lol_url(None, "A", "B")


class TestMisc:
    @pytest.mark.parametrize(
        ("count", "expected"),
        [(1, "раз"), (2, "раза"), (4, "раза"), (5, "раз"), (11, "раз"), (14, "раз"), (21, "раз"), (22, "раза")],
    )
    def test_plural_ru(self, count, expected):
        assert plural_ru(count, ("раз", "раза", "раз")) == expected

    def test_mask_secret(self):
        assert mask_secret("RGAPI-1234abcd-1111-2222-3333-444455556666") == "RGAPI-1234…6666"
        assert mask_secret("short") == "…"
        assert mask_secret("") == ""


class TestStaticDataService:
    async def test_champion_names(self, static_http):
        static_http.responses["champion.json"] = CHAMPIONS
        service = make_service()
        assert await service.champion_name(266) == "Аатрокс"
        assert await service.champion_name(222) == "Джинкс"
        assert await service.champion_name(999) is None
        assert any("/cdn/16.23.1/data/ru_RU/champion.json" in url for url in static_http.requests)
        # Второй вызов — из памяти, без запросов
        before = len(static_http.requests)
        assert await service.champion_name(266) == "Аатрокс"
        assert len(static_http.requests) == before

    async def test_redis_layer_survives_new_instance(self, static_http):
        static_http.responses["champion.json"] = CHAMPIONS
        redis = FakeRedis()
        await make_service(redis).champion_names()
        before = len(static_http.requests)
        assert await make_service(redis).champion_names() == {266: "Аатрокс", 222: "Джинкс"}
        assert len(static_http.requests) == before

    async def test_data_dragon_down_gives_empty(self, static_http):
        static_http.fail = True
        assert await make_service().champion_names() == {}
        assert await make_service().tft_queues() == {}

    async def test_tft_queues(self, static_http):
        static_http.responses["tft-queues.json"] = TFT_QUEUES
        queues = await make_service().tft_queues()
        assert queues[1100] == ("РАНГОВАЯ", "RANKED_TFT")
        assert any("/data/ru_RU/tft-queues.json" in url for url in static_http.requests)

    async def test_failure_is_cached_briefly(self, static_http):
        """Data Dragon недоступен: одна попытка, дальше минуту — пусто без таймаутов."""
        static_http.fail = True
        service = make_service()
        await service.champion_names()
        await service.champion_names()
        await service.tft_queues()
        assert len(static_http.requests) == 1

    async def test_failure_expires(self, static_http, monkeypatch):
        monkeypatch.setattr(riot_static_mod, "STATIC_FAIL_TTL_S", 0)
        static_http.fail = True
        service = make_service()
        assert await service.champion_names() == {}
        static_http.fail = False
        static_http.responses["champion.json"] = CHAMPIONS
        assert await service.champion_names() == {266: "Аатрокс", 222: "Джинкс"}

    async def test_concurrent_calls_share_one_fetch(self, static_http):
        static_http.responses["champion.json"] = CHAMPIONS
        service = make_service()
        results = await asyncio.gather(*(service.champion_names() for _ in range(5)))
        assert all(result == {266: "Аатрокс", 222: "Джинкс"} for result in results)
        assert len([url for url in static_http.requests if "versions.json" in url]) == 1
        assert len([url for url in static_http.requests if "champion.json" in url]) == 1

    async def test_cancelled_waiter_does_not_break_others(self, static_http):
        """Один ждущий отменён (таймаут в чате) — общая загрузка и остальные ждущие живы."""
        static_http.responses["champion.json"] = CHAMPIONS
        service = make_service()
        first = asyncio.ensure_future(service.champion_names())
        await asyncio.sleep(0)  # first успел запустить загрузку и ждёт её
        first.cancel()
        assert await service.champion_names() == {266: "Аатрокс", 222: "Джинкс"}
        assert len([url for url in static_http.requests if "versions.json" in url]) == 1
