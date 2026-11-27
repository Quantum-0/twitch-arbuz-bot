# ruff: noqa: S101, S106

"""Юнит-тесты services/stream_category.py: оценка названий, ранжирование, «что за игра», смена категории.

Названия и ID категорий в фикстурах — настоящие выдачи Twitch ``search/categories``:
выдача идёт по ID, а не по релевантности, и содержит пользовательские дубликаты.
"""

from types import SimpleNamespace

import httpx
import pytest
from twitchAPI.object.api import SearchCategoryResult

from services.steam import SteamNowPlaying
from services.stream_category import (
    CategoryHits,
    CategoryRef,
    CategorySearch,
    StreamCategoryService,
    category_query_variants,
    genres_belong_to_utility,
    is_generic_category,
    is_utility_name,
    normalize_name,
    rank_candidates,
    score_name,
)
from services.twitch_token_service import TwitchTokenExpiredError, TwitchTokenRefreshError
from twitch.client.twitch import SetChannelGameResult, SetChannelGameStatus
from twitch.state_manager import InMemoryStateManager, SMParam

STEAM_ID = "76561198000000000"
ELDEN_RING = [
    ("512953", "ELDEN RING"),
    ("286173953", "Elden Ring Demake"),
    ("982348888", "ELDEN RING NIGHTREIGN"),
]
# Все слова запроса «hades» на месте, но пять лишних — до порога совпадения не дотягивает.
HINT_ONLY = [("24873", "Hades Nebula Chronicles Lost Other Stories")]


def _stream(game_name: str, game_id: str = "1") -> SimpleNamespace:
    return SimpleNamespace(game_id=game_id, game_name=game_name)


def _streamer(steam_id: str | None = STEAM_ID) -> SimpleNamespace:
    return SimpleNamespace(login_name="streamer", twitch_id="1", links=SimpleNamespace(steam_id=steam_id))


def _hits(variant: str, found: list[tuple[str, str]], tier: int = 0) -> CategoryHits:
    refs = tuple(CategoryRef(category_id, name) for category_id, name in found)
    return CategoryHits(tier, (variant,), refs)


class FakeTwitch:
    def __init__(
        self,
        *,
        stream=None,
        search=None,
        viewers=None,
        game_result=None,
        game_error=None,
        viewers_error=None,
    ) -> None:
        self.stream = stream
        self.search: dict[str, list[tuple[str, str]]] = search or {}
        self.viewers: dict[str, int] = viewers or {}
        self.game_result = game_result or SetChannelGameResult(SetChannelGameStatus.SUCCESS)
        self.game_error = game_error
        self.viewers_error = viewers_error
        self.calls: list[tuple] = []
        self.stream_calls = 0

    async def get_streams(self, users):
        self.stream_calls += 1
        return {users[0]: self.stream}

    async def search_categories(self, query: str, first: int = 20) -> list[SearchCategoryResult]:
        self.calls.append(("search", query))
        return [SearchCategoryResult(id=i, name=n, box_art_url="") for i, n in self.search.get(query, [])][:first]

    async def get_top_stream_viewers(self, game_id: str) -> int:
        if self.viewers_error is not None:
            raise self.viewers_error
        self.calls.append(("viewers", game_id))
        return self.viewers.get(game_id, 0)

    async def set_channel_game(self, user, game_id: str) -> SetChannelGameResult:
        self.calls.append(("set", user.login_name, game_id))
        if self.game_error is not None:
            raise self.game_error
        return self.game_result


class FakeSteam:
    def __init__(self, *, playing=None, genres=None, genres_error=None) -> None:
        self.playing: dict[str, SteamNowPlaying] = playing or {}
        self.genres: dict[str, list[str] | None] = genres or {}
        self.genres_error = genres_error
        self.genres_requests: list[str] = []

    async def get_playing_info(self, steam_id: str) -> SteamNowPlaying | None:
        return self.playing.get(steam_id)

    async def get_app_genres(self, app_id: str) -> list[str] | None:
        self.genres_requests.append(app_id)
        if self.genres_error is not None:
            raise self.genres_error
        return self.genres.get(app_id)


class FakeCache:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def get_str(self, name: str, **_kwargs) -> str | None:
        return self.values.get(name)

    async def set_str(self, name: str, value: str, **_kwargs) -> None:
        self.values[name] = value


def make_service(twitch=None, steam=None, cache=None, state_manager=None) -> StreamCategoryService:
    return StreamCategoryService(
        twitch or FakeTwitch(),
        steam or FakeSteam(),
        cache or FakeCache(),
        state_manager or InMemoryStateManager(),
    )


# ── Оценка названий ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("DARK SOULS™: REMASTERED", "dark souls remastered"),
        ("Baldur's Gate 3", "baldurs gate 3"),
        ("Counter-Strike 2", "counter strike 2"),
        ("S.T.A.L.K.E.R.", "stalker"),
        ("Games + Demos", "games demos"),
        ("  IT   Takes   Two ", "it takes two"),
    ],
)
def test_normalize_name(source, expected):
    assert normalize_name(source) == expected


class TestScoreName:
    def test_exact(self):
        assert score_name(["dark souls"], "Dark Souls") == 100

    def test_sequel_number_accepts_roman_notation(self):
        assert score_name(["dark souls 2"], "Dark Souls II") >= 80

    def test_subtitle_words_push_down(self):
        assert score_name(["dark souls 2"], "DARK SOULS II: Scholar of the First Sin") < score_name(
            ["dark souls 2"], "Dark Souls II"
        )

    def test_other_sequel_is_rejected(self):
        assert score_name(["dark souls 2"], "DARK SOULS III") < 0
        assert score_name(["gta 5"], "Grand Theft Auto VI") < 0

    def test_lost_sequel_number_does_not_pass(self):
        assert score_name(["portal 2"], "Portal") < 80
        assert score_name(["portal 2"], "Portal 2") == 100

    def test_extra_words_push_down(self):
        assert score_name(["elden ring"], "ELDEN RING NIGHTREIGN") < score_name(["elden ring"], "ELDEN RING")

    def test_missing_word_is_rejected(self):
        assert score_name(["dark souls"], "Dark Blood") < 0

    def test_short_word_does_not_match_by_accident(self):
        # «var» (вар) — не «vr»: иначе «God of Arrows VR» притягивается к «год оф вар».
        assert score_name(["god of var"], "God of Arrows VR") < 0

    def test_ordinary_word_is_not_an_acronym(self):
        assert score_name(["the"], "The Hammer's End: A Fae's Journey") < 45

    @pytest.mark.parametrize("query", ["gta 5", "gtav"])
    def test_acronym_with_roman_numeral(self, query):
        assert score_name([query], "Grand Theft Auto V") >= 80

    @pytest.mark.parametrize(
        ("query", "name"),
        [
            ("bg3", "Baldur's Gate 3"),
            ("rdr 2", "Red Dead Redemption II"),
        ],
    )
    def test_acronyms(self, query, name):
        assert score_name([query], name) >= 80

    @pytest.mark.parametrize(
        ("translit", "name"),
        [
            ("baldurs gat 3", "Baldur's Gate 3"),
            ("mincraft", "Minecraft"),
        ],
    )
    def test_transliterated_typos_tolerated(self, translit, name):
        assert score_name([translit], name) >= 80

    def test_alt_name_match_trusts_twitch(self):
        # Кириллицу Twitch нашёл сам («ведьмак 3» — альтернативное имя); сверяются только номера частей.
        assert score_name(["ведьмак 3"], "The Witcher 3: Wild Hunt") >= 80
        assert score_name(["ведьмак 3"], "The Witcher") < score_name(["ведьмак 3"], "The Witcher 3: Wild Hunt")
        assert score_name(["ведьмак 3"], "The Witcher 2: Assassins of Kings") < 0

    def test_best_of_variants(self):
        assert score_name(["майнкрафт", "mainkraft", "mincraft"], "Minecraft") >= 80


class TestRankCandidates:
    WITCHER = [
        ("7281", "Blair Witch Volume 3: The Elly Kedward Tale"),
        ("9611", "The Witcher"),
        ("25417", "The Witcher 2: Assassins of Kings"),
        ("115977", "The Witcher 3: Wild Hunt"),
        ("369235", "Witch Academy: Match 3"),
        ("495223", "Bubble Witch 3 Saga"),
        ("448390627", "The Witcher 3: Wild Hunt Remastered"),
    ]

    def test_best_by_score_not_by_twitch_order(self):
        ranked = rank_candidates([_hits("the witcher 3", self.WITCHER)])

        assert ranked[0].category.id == "115977"

    def test_other_sequel_dropped_and_noise_ranked_last(self):
        ids = [item.category.id for item in rank_candidates([_hits("the witcher 3", self.WITCHER)])]

        assert "25417" not in ids  # вторая часть: другой номер
        assert ids[0] == "115977"
        assert ids[-1] == "7281"  # Blair Witch: все слова на месте, но пять лишних

    def test_duplicates_are_ordered_by_id(self):
        ranked = rank_candidates([_hits("portal", [("1419045868", "Portal"), ("6187", "Portal")])])

        assert [item.category.id for item in ranked] == ["6187", "1419045868"]

    def test_found_by_several_queries_keeps_best_score(self):
        weak = _hits("mincraft", [("27471", "Minecraft")])
        strong = _hits("minecraft", [("27471", "Minecraft")])

        assert rank_candidates([weak])[0].score == pytest.approx(score_name(["mincraft"], "Minecraft"))
        assert rank_candidates([weak, strong])[0].score == 100

    def test_primary_query_outranks_transliteration(self):
        # «кс2» → транслит «x2» даёт точное «X2», но явный псевдоним «Counter-Strike» важнее.
        alias = _hits("counter strike", [("32399", "Counter-Strike")], tier=0)
        translit = _hits("x2", [("1409", "X2")], tier=1)

        assert rank_candidates([translit, alias])[0].category.id == "32399"

    def test_empty(self):
        assert rank_candidates([_hits("q", [])]) == []


class TestCategoryQueryVariants:
    def test_latin(self):
        assert category_query_variants("  Elden   Ring ") == [(0, "elden ring")]

    def test_alias_expands_both_scripts(self):
        assert category_query_variants("CS2") == [(0, "cs2"), (0, "counter strike")]

        tiers = {variant: tier for tier, variant in category_query_variants("контр страйк")}

        assert tiers["контр страйк"] == 0
        assert tiers["counter strike"] == 0
        assert tiers["kontr strayk"] == 1

    def test_transliterations_are_secondary(self):
        variants = category_query_variants("Дарк Соулс")

        assert variants[0] == (0, "дарк соулс")
        assert (1, "dark souls") in variants

    def test_empty(self):
        assert category_query_variants("  !!!  ") == []


@pytest.mark.parametrize(
    ("game_id", "name", "expected"),
    [
        ("509658", "Just Chatting", True),
        ("66082", "Games + Demos", True),
        ("27284", "Retro", True),
        ("509663", "Special Events", True),
        ("1", "just chatting", True),  # по имени, если ID не знакомый
        ("66082", "", True),  # категории нет
        ("27471", "Minecraft", False),
        ("515024", "Diablo IV", False),
    ],
)
def test_is_generic_category(game_id, name, expected):
    assert is_generic_category(game_id, name) is expected


@pytest.mark.parametrize(
    ("name", "shortcut", "expected"),
    [
        ("Wallpaper Engine", False, True),
        ("VTube Studio", False, True),
        ("Яндекс Музыка", False, True),
        ("Hollow Knight", False, False),
        ("Observer", False, False),
        ("Observer", True, False),  # начало имени не должно задевать игры
        ("OBS 29.1", True, True),  # сторонний ярлык с версией в имени
        ("OBS 29.1", False, False),
        ("Spotify Premium", True, True),
        ("Adobe Photoshop 2025", True, True),
    ],
)
def test_is_utility_name(name, shortcut, expected):
    assert is_utility_name(name, shortcut=shortcut) is expected


@pytest.mark.parametrize(
    ("genres", "expected"),
    [
        (["Indie", "Animation & Modeling", "Video Production"], True),  # VTube Studio
        (["Casual", "Indie", "Animation & Modeling", "Utilities"], True),  # Wallpaper Engine
        (["Animation & Modeling", "Utilities", "Video Production"], True),  # Warudo
        (["RPG"], False),
        (["Action", "Free To Play"], False),
        (["Indie", "Casual", "Early Access", "Simulation"], False),
        ([], False),
    ],
)
def test_genres_belong_to_utility(genres, expected):
    assert genres_belong_to_utility(genres) is expected


# ── «Что за игра» ───────────────────────────────────────────────────────────────


class TestAnswerWhatIsPlaying:
    async def test_answers_with_live_category(self, state_manager):
        twitch = FakeTwitch(stream=_stream("Hollow Knight", "490147"))
        service = make_service(twitch, state_manager=state_manager)

        answer = await service.answer_what_is_playing(_streamer(steam_id=None))

        assert answer == "сейчас на стриме: «Hollow Knight»"
        assert await service.is_on_answer_cooldown(_streamer()) is True

    async def test_cooldown_is_per_channel(self, state_manager):
        twitch = FakeTwitch(stream=_stream("Hollow Knight"))
        service = make_service(twitch, state_manager=state_manager)
        await service.answer_what_is_playing(_streamer())
        other = SimpleNamespace(login_name="other", links=SimpleNamespace(steam_id=None))

        assert await service.answer_what_is_playing(_streamer()) is None
        assert await service.answer_what_is_playing(other) == "сейчас на стриме: «Hollow Knight»"

    async def test_cooldown_expires(self, state_manager):
        twitch = FakeTwitch(stream=_stream("Hollow Knight"))
        service = make_service(twitch, state_manager=state_manager)
        await service.answer_what_is_playing(_streamer())
        await state_manager.set_state(0.0, channel="streamer", command="category", param=SMParam.COOLDOWN)

        assert await service.answer_what_is_playing(_streamer()) is not None

    async def test_cooldown_skips_twitch_request(self, state_manager):
        twitch = FakeTwitch(stream=_stream("Hollow Knight"))
        service = make_service(twitch, state_manager=state_manager)
        await service.answer_what_is_playing(_streamer())
        calls_before = twitch.stream_calls

        await service.answer_what_is_playing(_streamer())

        assert twitch.stream_calls == calls_before

    async def test_offline_stays_silent(self, state_manager):
        service = make_service(FakeTwitch(stream=None), state_manager=state_manager)

        assert await service.answer_what_is_playing(_streamer()) is None
        assert await service.is_on_answer_cooldown(_streamer()) is False

    async def test_generic_category_with_steam_game(self):
        twitch = FakeTwitch(stream=_stream("Just Chatting", "509658"))
        steam = FakeSteam(playing={STEAM_ID: SteamNowPlaying("Hollow Knight", "1172480")})

        answer = await make_service(twitch, steam=steam).answer_what_is_playing(_streamer())

        assert answer == "категория на Twitch — «Just Chatting», но в Steam сейчас запущено «Hollow Knight»"

    @pytest.mark.parametrize("game_id", ["509658", "66082", "27284", "509663"])
    async def test_every_generic_category_falls_back_to_steam(self, game_id):
        twitch = FakeTwitch(stream=_stream("Whatever", game_id))
        steam = FakeSteam(playing={STEAM_ID: SteamNowPlaying("Hollow Knight", "1172480")})

        answer = await make_service(twitch, steam=steam).answer_what_is_playing(_streamer())

        assert answer is not None
        assert answer.endswith("«Hollow Knight»")

    @pytest.mark.parametrize("steam_id", [None, STEAM_ID])
    async def test_generic_category_without_steam_game_stays_silent(self, steam_id, state_manager):
        service = make_service(FakeTwitch(stream=_stream("Just Chatting", "509658")), state_manager=state_manager)

        assert await service.answer_what_is_playing(_streamer(steam_id)) is None
        assert await service.is_on_answer_cooldown(_streamer()) is False

    async def test_silence_does_not_spend_cooldown(self, state_manager):
        twitch = FakeTwitch(stream=_stream("Just Chatting", "509658"))
        steam = FakeSteam()
        service = make_service(twitch, steam=steam, state_manager=state_manager)

        assert await service.answer_what_is_playing(_streamer()) is None
        steam.playing[STEAM_ID] = SteamNowPlaying("Hollow Knight", "1172480")

        assert await service.answer_what_is_playing(_streamer()) is not None

    async def test_steam_utility_is_not_a_game(self):
        twitch = FakeTwitch(stream=_stream("Just Chatting", "509658"))
        steam = FakeSteam(playing={STEAM_ID: SteamNowPlaying("Wallpaper Engine", "431960")})

        assert await make_service(twitch, steam=steam).answer_what_is_playing(_streamer()) is None


class TestSteamUtility:
    async def test_unknown_app_with_software_genres_only(self):
        steam = FakeSteam(genres={"777": ["Animation & Modeling", "Utilities"]})
        game = SteamNowPlaying("SomeTool", "777")

        assert await make_service(steam=steam)._is_steam_utility(game) is True

    async def test_unknown_app_with_gameplay_genre(self):
        steam = FakeSteam(genres={"777": ["Casual", "Indie", "Simulation"]})
        game = SteamNowPlaying("Indie Game", "777")

        assert await make_service(steam=steam)._is_steam_utility(game) is False

    async def test_verdict_is_cached(self):
        steam = FakeSteam(genres={"777": ["Utilities"]})
        game = SteamNowPlaying("SomeTool", "777")
        service = make_service(steam=steam)

        assert await service._is_steam_utility(game) is True
        steam.genres["777"] = ["Action"]  # повторный запрос в магазин не должен случиться
        assert await service._is_steam_utility(game) is True
        assert steam.genres_requests == ["777"]

    async def test_store_failure_is_not_cached(self):
        steam = FakeSteam(genres_error=httpx.ConnectError("store down"))
        cache = FakeCache()
        game = SteamNowPlaying("Some Game", "777")

        assert await make_service(steam=steam, cache=cache)._is_steam_utility(game) is False
        assert cache.values == {}

    async def test_unknown_to_store_counts_as_game(self):
        steam = FakeSteam(genres={"777": None})
        game = SteamNowPlaying("Delisted", "777")

        assert await make_service(steam=steam)._is_steam_utility(game) is False

    @pytest.mark.parametrize(("name", "app_id"), [("Warudo", "2079120"), ("VTube Studio", None), ("OBS 29.1", None)])
    async def test_known_utilities_skip_the_store(self, name, app_id):
        steam = FakeSteam(genres_error=AssertionError("store must not be called"))
        game = SteamNowPlaying(name, app_id)

        assert await make_service(steam=steam)._is_steam_utility(game) is True


# ── Поиск и смена категории ─────────────────────────────────────────────────────


class TestSearchCategory:
    async def test_exact_match_of_official_category(self):
        twitch = FakeTwitch(search={"elden ring": ELDEN_RING})

        search = await make_service(twitch).search_category("ELDEN RING")

        assert search.match is not None
        assert (search.match.id, search.match.name, search.match.exact) == ("512953", "ELDEN RING", True)
        assert search.match.alternatives == ()  # при точном совпадении подсказки не нужны
        assert twitch.calls == [("search", "elden ring")]  # зрителей не спрашиваем

    async def test_fuzzy_match_lists_alternatives(self):
        witcher = [
            ("7281", "Blair Witch Volume 3: The Elly Kedward Tale"),
            ("9611", "The Witcher"),
            ("115977", "The Witcher 3: Wild Hunt"),
            ("448390627", "The Witcher 3: Wild Hunt Remastered"),
        ]
        twitch = FakeTwitch(search={"the witcher 3": witcher}, viewers={"115977": 11})

        search = await make_service(twitch).search_category("the witcher 3")

        assert search.match is not None
        assert (search.match.id, search.match.exact) == ("115977", False)
        assert search.match.alternatives == ("The Witcher 3: Wild Hunt Remastered",)  # «The Witcher» без номера — нет

    async def test_user_created_duplicate_yields_to_dominant_game(self):
        # «Apex» (ID больше 520 000) — пользовательская категория; настоящая игра обгоняет её в разы.
        twitch = FakeTwitch(
            search={"apex": [("492261", "Racing Apex"), ("511224", "Apex Legends"), ("1848487811", "Apex")]},
            viewers={"1848487811": 1, "511224": 498},
        )

        search = await make_service(twitch).search_category("apex")

        assert search.match is not None
        assert search.match.id == "511224"

    async def test_recent_exact_match_kept_without_dominant_rival(self):
        twitch = FakeTwitch(
            search={"apex": [("511224", "Apex Legends"), ("1848487811", "Apex")]},
            viewers={"1848487811": 200, "511224": 498},
        )

        search = await make_service(twitch).search_category("apex")

        assert search.match is not None
        assert search.match.id == "1848487811"

    async def test_fuzzy_best_with_viewers_is_kept(self):
        # PUBG MOBILE смотрибельнее, но запросу «pubg» точнее соответствует BATTLEGROUNDS.
        twitch = FakeTwitch(
            search={"pubg": [("493057", "PUBG: BATTLEGROUNDS"), ("505884", "PUBG MOBILE")]},
            viewers={"493057": 1795, "505884": 7535},
        )

        search = await make_service(twitch).search_category("pubg")

        assert search.match is not None
        assert search.match.id == "493057"

    async def test_fuzzy_best_without_viewers_yields_to_live_rival(self):
        twitch = FakeTwitch(
            search={"silksong": [("511391", "Hollow Knight: Silksong"), ("808366430", "Hollow Knight Silksong")]},
            viewers={"511391": 0, "808366430": 6},
        )

        search = await make_service(twitch).search_category("silksong")

        assert search.match is not None
        assert search.match.id == "808366430"

    async def test_viewer_lookup_failure_keeps_score_order(self):
        twitch = FakeTwitch(
            search={"silksong": [("511391", "Hollow Knight: Silksong"), ("808366430", "Hollow Knight Silksong")]},
            viewers_error=httpx.ConnectError("twitch down"),
        )

        search = await make_service(twitch).search_category("silksong")

        assert search.match is not None
        assert search.match.id == "511391"

    async def test_cyrillic_alt_name(self):
        # Twitch сам находит категорию по русскому альтернативному имени; часть сверяем по номеру.
        twitch = FakeTwitch(search={"ведьмак 3": [("9611", "The Witcher"), ("115977", "The Witcher 3: Wild Hunt")]})

        search = await make_service(twitch).search_category("ведьмак 3")

        assert search.match is not None
        assert search.match.id == "115977"

    async def test_transliteration_is_searched_too(self):
        twitch = FakeTwitch(search={"dark souls": [("29433", "Dark Souls"), ("490292", "DARK SOULS III")]})

        search = await make_service(twitch).search_category("дарк соулс")

        assert search.match is not None
        assert search.match.id == "29433"
        assert ("search", "dark souls") in twitch.calls

    async def test_fallback_to_longest_word(self):
        # Ни один вариант «балдурс гейт 3» целиком ничего не дал — ищем по слову «baldurs».
        twitch = FakeTwitch(
            search={"baldurs": [("55", "Baldur's Gate"), ("9769", "Baldur's Gate II"), ("512923", "Baldur's Gate 3")]},
        )

        search = await make_service(twitch).search_category("балдурс гейт 3")

        assert search.match is not None
        assert search.match.id == "512923"

    async def test_no_match_gives_hints(self):
        twitch = FakeTwitch(search={"hades": HINT_ONLY})

        search = await make_service(twitch).search_category("hades")

        assert search.match is None
        assert search.hints == ("Hades Nebula Chronicles Lost Other Stories",)

    async def test_nothing_found(self):
        search = await make_service(FakeTwitch()).search_category("xqzvw")

        assert search == CategorySearch(None, ())

    async def test_short_query_needs_exact_match(self):
        twitch = FakeTwitch(search={"it": [("1455299120", "It Reaches"), ("777", "It")]})

        search = await make_service(twitch).search_category("it")

        assert search.match is not None
        assert search.match.id == "777"

    async def test_short_query_without_exact_match(self):
        twitch = FakeTwitch(search={"it": [("1455299120", "It Reaches")]})

        search = await make_service(twitch).search_category("it")

        assert search.match is None

    async def test_empty_query(self):
        search = await make_service(FakeTwitch()).search_category("  ")

        assert search.match is None


class TestApply:
    async def test_search_and_apply(self):
        twitch = FakeTwitch(search={"elden ring": ELDEN_RING})

        result = await make_service(twitch).search_and_apply(_streamer(), "  Elden Ring ")

        assert result.ok is True
        assert result.text == "Категория изменена: «ELDEN RING»"
        assert twitch.calls == [("search", "elden ring"), ("set", "streamer", "512953")]

    async def test_search_and_apply_not_found(self):
        twitch = FakeTwitch(search={"hades": HINT_ONLY})

        result = await make_service(twitch).search_and_apply(_streamer(), "hades")

        assert result.ok is False
        assert (
            result.text == "не нашёл категорию «hades» в Twitch (похожие: Hades Nebula Chronicles Lost Other Stories)"
        )
        assert not [call for call in twitch.calls if call[0] == "set"]

    async def test_fuzzy_match_shows_alternatives(self):
        twitch = FakeTwitch(search={"elden": ELDEN_RING}, viewers={"512953": 300})

        result = await make_service(twitch).search_and_apply(_streamer(), "elden")

        assert result.ok is True
        assert result.text == "Категория изменена: «ELDEN RING» (похожие: Elden Ring Demake, ELDEN RING NIGHTREIGN)"

    @pytest.mark.parametrize(
        ("status", "fragment"),
        [
            (SetChannelGameStatus.REAUTH_REQUIRED, "перезайти на сайт через Twitch"),
            (SetChannelGameStatus.RATE_LIMITED, "ограничил"),
            (SetChannelGameStatus.INVALID_GAME, "не даёт сменить категорию"),
            (SetChannelGameStatus.ERROR, "не даёт сменить категорию"),
        ],
    )
    async def test_twitch_refused(self, status, fragment):
        twitch = FakeTwitch(search={"elden ring": ELDEN_RING}, game_result=SetChannelGameResult(status))

        result = await make_service(twitch).search_and_apply(_streamer(), "elden ring")

        assert result.ok is False
        assert fragment in result.text

    async def test_expired_token(self):
        twitch = FakeTwitch(search={"elden ring": ELDEN_RING}, game_error=TwitchTokenExpiredError("invalid_grant"))

        result = await make_service(twitch).search_and_apply(_streamer(), "elden ring")

        assert result.ok is False
        assert "перезайти на сайт через Twitch" in result.text

    @pytest.mark.parametrize("error", [TwitchTokenRefreshError("server_error"), httpx.ConnectError("boom")])
    async def test_transient_failure(self, error):
        twitch = FakeTwitch(search={"elden ring": ELDEN_RING}, game_error=error)

        result = await make_service(twitch).search_and_apply(_streamer(), "elden ring")

        assert result.ok is False
        assert "не даёт сменить категорию" in result.text

    async def test_apply_steam_game(self):
        twitch = FakeTwitch(search={"hollow knight": [("490147", "Hollow Knight")]})
        steam = FakeSteam(playing={STEAM_ID: SteamNowPlaying("Hollow Knight", "1172480")})

        result = await make_service(twitch, steam=steam).apply_steam_game(_streamer())

        assert result.ok is True
        assert result.text == "Категория изменена: «Hollow Knight»"
        assert twitch.calls[-1] == ("set", "streamer", "490147")

    async def test_apply_steam_game_without_steam(self):
        result = await make_service().apply_steam_game(_streamer(steam_id=None))

        assert result.ok is False
        assert "Steam не привязан" in result.text

    async def test_apply_steam_game_nothing_running(self):
        result = await make_service().apply_steam_game(_streamer())

        assert result.ok is False
        assert "не вижу запущенной игры" in result.text

    async def test_apply_steam_game_utility_running(self):
        steam = FakeSteam(playing={STEAM_ID: SteamNowPlaying("Wallpaper Engine", "431960")})

        result = await make_service(steam=steam).apply_steam_game(_streamer())

        assert result.ok is False
        assert "не игра, а «Wallpaper Engine»" in result.text

    async def test_apply_steam_game_unknown_to_twitch(self):
        steam = FakeSteam(playing={STEAM_ID: SteamNowPlaying("Obscure Indie Game", "1")})

        result = await make_service(steam=steam).apply_steam_game(_streamer())

        assert result.ok is False
        assert "в Steam запущено «Obscure Indie Game», но в Twitch не нашёл" in result.text
