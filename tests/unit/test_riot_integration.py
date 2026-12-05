# ruff: noqa: S101, ARG001, ARG002, ARG005

"""Юнит-тесты services/riot_integration.py (без БД): тексты команд, текущая игра, разбор Riot ID."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from config import settings
from schemas.riot import (
    RiotAccount as RiotAccountDto,
)
from schemas.riot import (
    RiotAccountRegion,
    RiotActiveShard,
    RiotCurrentGame,
    RiotCurrentGameParticipant,
    RiotLeagueEntry,
    RiotMatch,
    RiotMatchInfo,
    RiotMatchParticipant,
    RiotTftMatch,
    RiotTftMatchInfo,
    RiotTftMatchParticipant,
)
from services.riot import (
    RiotAuthError,
    RiotForbiddenError,
    RiotGame,
    RiotNotConfiguredError,
    RiotUnavailableError,
    RiotUnsupportedGameError,
)
from services.riot_integration import (
    LOL_TITLE,
    TFT_TITLE,
    LinkResult,
    RiotIntegrationService,
    lol_last_text,
    lol_rank_text,
    lol_recent_text,
    parse_riot_id,
    tft_last_text,
    tft_rank_text,
    tft_recent_text,
)
from services.riot_static import MatchKind

PUUID = "puuid-streamer"
BUDDY = "puuid-buddy"
STRANGER = "puuid-stranger"
ENEMY = "puuid-enemy"
CHAMPIONS = {51: "Ахри", 222: "Джинкс", 412: "Зерат", 64: "Науталус", 15: "Физ", 67: "Ренектон"}
TFT_QUEUES = {1100: ("РАНГОВАЯ", "RANKED_TFT"), 1160: ("ДВОЙНОЙ УДАР", "RANKED_TFT_DOUBLE_UP")}


def _participant(puuid, team_id=100, champion_id=51, bot=False):
    return RiotCurrentGameParticipant(puuid=puuid, team_id=team_id, champion_id=champion_id, bot=bot)


def _live_game(*, start: datetime, length: int = 1172, queue_id: int = 420, game_mode: str = "classIC"):
    return RiotCurrentGame.model_validate(
        {
            "gameId": 1,
            "gameStartTime": int(start.timestamp() * 1000),
            "gameLength": length,
            "platformId": "RU",
            "gameMode": game_mode,
            "mapId": 11,
            "gameQueueConfigId": queue_id,
            "participants": [
                {"puuid": PUUID, "teamId": 100, "championId": 51},
                {"puuid": BUDDY, "teamId": 100, "championId": 222},
                {"puuid": None, "teamId": 100, "championId": 64},
                {"puuid": "puuid-other", "teamId": 100, "championId": 412, "bot": True},
                {"puuid": ENEMY, "teamId": 200, "championId": 15},
                {"puuid": STRANGER, "teamId": 200, "championId": 67},
            ],
        }
    )


def _lol_match(*, win=True, queue_id=420, game_mode="CLASSIC", started=datetime(2026, 11, 30, 10, 0, tzinfo=UTC)):
    return RiotMatch(
        info=RiotMatchInfo(
            queue_id=queue_id,
            game_mode=game_mode,
            game_start_timestamp=int(started.timestamp() * 1000),
            game_duration=1455,
            participants=[
                RiotMatchParticipant(puuid=PUUID, win=win, championId=51, kills=8, deaths=3, assists=12),
                RiotMatchParticipant(puuid=BUDDY, win=win, championId=222, kills=0, deaths=0, assists=1),
            ],
        )
    )


def _tft_match(*, placement=2, queue_id=1100, started=datetime(2026, 11, 30, 11, 0, tzinfo=UTC)):
    return RiotTftMatch(
        info=RiotTftMatchInfo(
            queue_id=queue_id,
            game_datetime=int(started.timestamp() * 1000),
            game_length=2100.0,
            participants=[RiotTftMatchParticipant(puuid=PUUID, placement=placement)],
        )
    )


def queried_puuids(sessions) -> list:
    """PUUID, ушедшие в запрос ``linked_teammates`` (единственный список в параметрах)."""
    params = sessions.sessions[0].executed[0].compile().params
    return next(value for value in params.values() if isinstance(value, list))


class FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class FakeSession:
    """Сессия для ``linked_teammates`` (чтение) и ``refresh_riot_id`` (запись)."""

    def __init__(self, rows):
        self.rows = rows
        self.executed = []

    async def execute(self, query):
        self.executed.append(query)
        return FakeResult(self.rows)

    async def commit(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSessionFactory:
    def __init__(self, rows):
        self.rows = rows
        self.sessions = []

    def __call__(self):
        session = FakeSession(self.rows)
        self.sessions.append(session)
        return session


@pytest.fixture
def riot():
    return SimpleNamespace(
        get_lol_live_game=AsyncMock(return_value=None),
        get_tft_live_game=AsyncMock(return_value=None),
        get_lol_league_entries=AsyncMock(return_value=[]),
        get_tft_league_entries=AsyncMock(return_value=[]),
        get_lol_match_ids=AsyncMock(return_value=[]),
        get_lol_match=AsyncMock(return_value=None),
        get_tft_match_ids=AsyncMock(return_value=[]),
        get_tft_match=AsyncMock(return_value=None),
        get_top_masteries=AsyncMock(return_value=[]),
        get_account=AsyncMock(return_value=None),
        is_configured=AsyncMock(return_value=True),
    )


@pytest.fixture
def static():
    return SimpleNamespace(
        champion_names=AsyncMock(return_value=dict(CHAMPIONS)),
        tft_queues=AsyncMock(return_value=dict(TFT_QUEUES)),
    )


@pytest.fixture
def sessions():
    return FakeSessionFactory(["buddy"])


@pytest.fixture
def service(riot, static, sessions):
    return RiotIntegrationService(db_session_factory=sessions, riot=riot, static=static)


class FakeAccount(SimpleNamespace):
    """Как database.models.RiotAccount: ``riot_id`` собирается из имени и тега."""

    @property
    def riot_id(self) -> str:
        return f"{self.game_name}#{self.tag_line}" if self.game_name and self.tag_line else self.puuid


@pytest.fixture
def account():
    return FakeAccount(
        user_id=1,
        puuid=PUUID,
        game_name="Eat Me OwO",
        tag_line="MEOW",
        region="europe",
        lol_platform="ru",
        tft_platform=None,
        val_shard="eu",
        linked_via="manual",
    )


class TestParseRiotId:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Eat Me OwO#MEOW", ("Eat Me OwO", "MEOW")),
            ("Eat Me OwO # MEOW", ("Eat Me OwO", "MEOW")),
            ("  @Sailor Saturn#RU1  ", ("Sailor Saturn", "RU1")),
            ("NaVi Player#1234", ("NaVi Player", "1234")),
        ],
    )
    def test_valid(self, text, expected):
        assert parse_riot_id(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "Eat Me OwO",  # без тега — «Имя ТЕГ» через пробел не принимается: можно привязать чужой аккаунт
            "Eat Me OwO MEOW",
            "Eat Me OwO##MEOW",
            "ab#MEOW",  # имя короче 3 символов
            "This Name Is Way Too Long#MEOW",  # имя длиннее 16 символов
            "Name#TOOLONGTAG",  # тег длиннее 5 символов
            "Name#ТЕГ",  # тег не латиница
            "Name#M1",  # тег короче 3 символов
            "",
        ],
    )
    def test_invalid(self, text):
        assert parse_riot_id(text) is None


class TestRankText:
    def test_lol_solo_only(self):
        entry = RiotLeagueEntry(
            queue_type="RANKED_SOLO_5x5", tier="GOLD", rank="IV", league_points=86, wins=34, losses=49
        )
        assert lol_rank_text([entry]) == "Золото IV, 86 LP (34W/49L)"

    def test_lol_solo_and_flex(self):
        solo = RiotLeagueEntry(
            queue_type="RANKED_SOLO_5x5", tier="GOLD", rank="IV", league_points=86, wins=34, losses=49
        )
        flex = RiotLeagueEntry(queue_type="RANKED_FLEX_SR", tier="SILVER", rank="I", league_points=20, wins=5, losses=3)
        assert lol_rank_text([solo, flex]) == "соло — Золото IV, 86 LP (34W/49L), флекс — Серебро I, 20 LP (5W/3L)"

    def test_lol_flex_only(self):
        flex = RiotLeagueEntry(queue_type="RANKED_FLEX_SR", tier="SILVER", rank="I", league_points=20, wins=5, losses=3)
        assert lol_rank_text([flex]) == "флекс — Серебро I, 20 LP (5W/3L)"

    def test_lol_unranked(self):
        assert lol_rank_text([]) == ""

    def test_tft_solo(self):
        entry = RiotLeagueEntry(queue_type="RANKED_TFT", tier="GOLD", rank="IV", league_points=0, wins=10, losses=40)
        assert tft_rank_text([entry]) == "Золото IV, 0 LP"

    def test_tft_double_up_names_queue(self):
        entry = RiotLeagueEntry(queue_type="RANKED_TFT_DOUBLE_UP", tier="GOLD", rank="IV", league_points=12)
        assert tft_rank_text([entry]) == "Двойной удар — Золото IV, 12 LP"

    def test_tft_ignores_unranked_garbage(self):
        assert tft_rank_text([RiotLeagueEntry(queue_type=None)]) == ""

    async def test_service_combines_games(self, service, account, riot):
        riot.get_lol_league_entries.return_value = [
            RiotLeagueEntry(queue_type="RANKED_SOLO_5x5", tier="GOLD", rank="IV", league_points=86, wins=34, losses=49)
        ]
        account.tft_platform = "ru"
        riot.get_tft_league_entries.return_value = [
            RiotLeagueEntry(queue_type="RANKED_TFT", tier="SILVER", rank="II", league_points=50)
        ]

        assert await service.rank_text(account) == "Ранг: LoL — Золото IV, 86 LP (34W/49L); TFT — Серебро II, 50 LP"

    async def test_service_tft_only(self, service, account, riot):
        account.lol_platform = None
        account.tft_platform = "ru"
        riot.get_tft_league_entries.return_value = [
            RiotLeagueEntry(queue_type="RANKED_TFT", tier="SILVER", rank="II", league_points=50)
        ]

        assert await service.rank_text(account) == "Ранг TFT: Серебро II, 50 LP"

    async def test_service_unranked(self, service, account):
        assert await service.rank_text(account) == "Ранга нет — в этом сезоне без ранговых игр"

    async def test_service_lol_only(self, service, account, riot):
        riot.get_lol_league_entries.return_value = [
            RiotLeagueEntry(queue_type="RANKED_SOLO_5x5", tier="GOLD", rank="IV", league_points=86, wins=34, losses=49)
        ]

        assert await service.rank_text(account) == "Ранг: Золото IV, 86 LP (34W/49L)"


class TestRecentText:
    def test_lol_example_from_spec(self):
        """Пример из постановки: 4 ранговых (3 победы) и 7 ARAM: Хаос (5 побед)."""
        matches = [_lol_match(win=w, queue_id=q) for w, q in ((True, 420), (True, 420), (True, 420), (False, 420))] + [
            _lol_match(win=w, queue_id=2400, game_mode="KIWI") for w in (True, True, True, True, True, False, False)
        ]

        assert lol_recent_text(matches, PUUID) == (
            "играли 4 раза в ранги, победили в 3, ещё играли в ARAM: Хаос 7 раз, победили в 5 из них"
        )

    def test_lol_without_wins(self):
        matches = [_lol_match(win=False), _lol_match(win=False)]
        assert lol_recent_text(matches, PUUID) == "играли 2 раза в ранги, без побед"

    def test_lol_groups_other_modes_by_queue(self):
        matches = [_lol_match(win=True, queue_id=1400, game_mode="ULTBOOK"), _lol_match(win=False, queue_id=700)]
        assert (
            lol_recent_text(matches, PUUID)
            == "играли 1 раз в Ultimate Spellbook, победили в 1, ещё играли в Клэш 1 раз, без побед"
        )

    def test_lol_custom_games_are_not_shown(self):
        """Политика Riot: историю кастомных игр публично не показываем."""
        assert lol_recent_text([_lol_match(queue_id=0, game_mode="CLASSIC")], PUUID) == ""
        assert lol_recent_text([_lol_match(game_mode="PRACTICETOOL")], PUUID) == ""
        assert lol_last_text(_lol_match(queue_id=0), PUUID, CHAMPIONS) is None

    def test_lol_groups_are_capped_for_twitch_limit(self):
        """Много режимов — четыре группы и одна строка про остальные; в лимит Twitch укладываемся."""
        matches = []
        for index, (queue_id, mode) in enumerate(
            [(420, "CLASSIC"), (450, "ARAM"), (2400, "KIWI"), (1700, "ARENA"), (440, "CLASSIC"), (400, "CLASSIC")]
        ):
            matches.extend([_lol_match(win=index % 2 == 0, queue_id=queue_id, game_mode=mode)] * 3)
        text = lol_recent_text(matches, PUUID)
        # соло (420) и флекс (440) считаются вместе — «в ранги»
        assert text == (
            "играли 6 раз в ранги, победили в 6, ещё играли в ARAM 3 раза, без побед, "
            "ещё играли в ARAM: Хаос 3 раза, победили в 3 из них, ещё играли в Арену 3 раза, без побед, "
            "и ещё 3 раза в других режимах, без побед"
        )
        many = [_lol_match(queue_id=9100 + index, game_mode="CLASSIC") for index in range(20)]
        assert len("Мы " + lol_recent_text(many, PUUID)) < 400

    def test_lol_skips_matches_without_streamer(self):
        match = _lol_match()
        match.info.participants = []
        assert lol_recent_text([match], PUUID) == ""

    def test_tft(self):
        matches = [_tft_match(placement=p) for p in (1, 2, 5, 8, 4)]
        assert tft_recent_text(matches, PUUID) == "5 каток, топ-4 в 3"

    def test_tft_singular_and_zero_top4(self):
        assert tft_recent_text([_tft_match(placement=7)], PUUID) == "1 катка, без топ-4"
        assert tft_recent_text([_tft_match(placement=2), _tft_match(placement=6)], PUUID) == "2 катки, топ-4 в 1"
        assert tft_recent_text([], PUUID) == ""

    async def test_service_combines_games(self, service, account, riot):
        account.tft_platform = "ru"
        riot.get_lol_match_ids.return_value = ["RU_1", "RU_2"]
        riot.get_lol_match.side_effect = [_lol_match(win=True), _lol_match(win=False)]
        riot.get_tft_match_ids.return_value = ["RU_9"]
        riot.get_tft_match.return_value = _tft_match(placement=1)

        text = await service.recent_text(account)

        assert text == "Мы играли 2 раза в ранги, победили в 1; в TFT — 1 катка, топ-4 в 1"
        for call in (*riot.get_lol_match_ids.await_args_list, *riot.get_tft_match_ids.await_args_list):
            # Окно с шагом 5 минут — иначе список матчей никогда не берётся из кэша повторно
            assert call.kwargs["start_time"] > 0
            assert call.kwargs["start_time"] % 300 == 0
            assert call.kwargs["count"] == 20

    async def test_service_no_games(self, service, account):
        assert await service.recent_text(account) == "За последние 6 часов каток не было"

    async def test_service_tft_only(self, service, account, riot):
        account.lol_platform = None
        account.tft_platform = "ru"
        riot.get_tft_match_ids.return_value = ["RU_9"]
        riot.get_tft_match.return_value = _tft_match(placement=3)

        assert await service.recent_text(account) == "Мы играли в TFT — 1 катка, топ-4 в 1"

    async def test_service_one_failed_match_does_not_break_answer(self, service, account, riot):
        riot.get_lol_match_ids.return_value = ["RU_1", "RU_2"]
        riot.get_lol_match.side_effect = [_lol_match(win=True), RiotUnavailableError("boom")]

        assert await service.recent_text(account) == "Мы играли 1 раз в ранги, победили в 1"

    async def test_only_custom_games_means_no_answer(self, service, account, riot):
        riot.get_lol_match_ids.return_value = ["RU_1"]
        riot.get_lol_match.return_value = _lol_match(queue_id=0)

        assert await service.recent_text(account) == "За последние 6 часов каток не было"


class TestLastGame:
    def test_lol_victory(self):
        last = lol_last_text(_lol_match(win=True), PUUID, CHAMPIONS)
        assert last is not None
        assert last.text == "Последняя: Ранговая соло/дуо — победа, чемпион Ахри, 8/3/12, 24:15"

    def test_lol_defeat_unknown_champion(self):
        match = _lol_match(win=False)
        match.info.participants[0].champion_id = 99999
        last = lol_last_text(match, PUUID, CHAMPIONS)
        assert last is not None
        assert last.text == "Последняя: Ранговая соло/дуо — поражение, 8/3/12, 24:15"

    def test_lol_without_streamer_or_time(self):
        match = _lol_match()
        match.info.participants = []
        assert lol_last_text(match, PUUID, CHAMPIONS) is None
        match = _lol_match()
        match.info.game_start_timestamp = None
        match.info.game_creation = None
        assert lol_last_text(match, PUUID, CHAMPIONS) is None

    def test_tft(self):
        last = tft_last_text(_tft_match(placement=4), PUUID, SimpleNamespace(name="Ранговая"))
        assert last is not None
        assert last.text == "Последняя: Ранговая — 4-е место"

    async def test_service_picks_latest_across_games(self, service, account, riot):
        account.tft_platform = "ru"
        riot.get_lol_match_ids.return_value = ["RU_1"]
        riot.get_lol_match.return_value = _lol_match(win=True, started=datetime(2026, 11, 30, 10, 0, tzinfo=UTC))
        riot.get_tft_match_ids.return_value = ["RU_9"]
        riot.get_tft_match.return_value = _tft_match(placement=1, started=datetime(2026, 11, 30, 11, 0, tzinfo=UTC))

        assert await service.last_game_text(account) == "Последняя: Ранговая — 1-е место"

    async def test_service_no_games(self, service, account):
        assert await service.last_game_text(account) == "Каток пока не было"

    async def test_service_lol_only(self, service, account, riot):
        riot.get_lol_match_ids.return_value = ["RU_1"]
        riot.get_lol_match.return_value = _lol_match(win=False)

        assert (
            await service.last_game_text(account)
            == "Последняя: Ранговая соло/дуо — поражение, чемпион Ахри, 8/3/12, 24:15"
        )
        # Список из пары матчей живёт минуту: законченная игра не должна пять минут выдавать предыдущую
        riot.get_lol_match_ids.assert_awaited_once_with(PUUID, "ru", count=3, cache_ttl=60)

    async def test_service_skips_custom_game(self, service, account, riot):
        riot.get_lol_match_ids.return_value = ["RU_1", "RU_2"]
        riot.get_lol_match.side_effect = [_lol_match(queue_id=0), _lol_match(win=True, queue_id=450, game_mode="ARAM")]

        assert await service.last_game_text(account) == "Последняя: ARAM — победа, чемпион Ахри, 8/3/12, 24:15"


class TestLiveGame:
    async def test_lol_in_game(self, service, account, riot):
        started = datetime.now(UTC) - timedelta(seconds=1172)
        riot.get_lol_live_game.return_value = _live_game(start=started)

        game = await service.live_game(account)

        assert game is not None
        assert game.game.value == "lol"
        assert not game.loading
        assert game.info.kind is MatchKind.RANKED
        assert [p.puuid for p in game.teammates] == [BUDDY, None]
        assert [p.puuid for p in game.opponents] == [ENEMY, STRANGER]
        riot.get_tft_live_game.assert_not_awaited()

    async def test_lol_loading_screen(self, service, account, riot):
        started = datetime.now(UTC) + timedelta(seconds=20)
        riot.get_lol_live_game.return_value = _live_game(start=started, length=0)

        game = await service.live_game(account)

        assert game is not None
        assert game.loading

    async def test_tft_when_not_in_lol(self, service, account, riot):
        account.tft_platform = "ru"
        riot.get_tft_live_game.return_value = _live_game(
            start=datetime.now(UTC) - timedelta(seconds=65), length=65, queue_id=1160, game_mode="rgba"
        )

        game = await service.live_game(account)

        assert game is not None
        assert game.game.value == "tft"
        assert game.info.name == "Двойной Удар"
        assert game.teammates == ()
        assert game.opponents == ()

    async def test_tft_name_falls_back_to_builtin_dict(self, service, account, riot, static):
        account.tft_platform = "ru"
        static.tft_queues.return_value = {}
        riot.get_tft_live_game.return_value = _live_game(
            start=datetime.now(UTC) - timedelta(seconds=300), queue_id=1100, game_mode="rgba"
        )

        game = await service.live_game(account)

        assert game is not None
        assert game.info.name == "Ранговая"

    async def test_not_in_game(self, service, account):
        assert await service.live_game(account) is None
        assert await service.live_game(account) is None

    async def test_without_platforms_asks_nothing(self, service, account, riot):
        account.lol_platform = None
        account.tft_platform = None

        assert await service.live_game(account) is None
        riot.get_lol_live_game.assert_not_awaited()
        riot.get_tft_live_game.assert_not_awaited()

    async def test_streamer_missing_from_participants(self, service, account, riot):
        raw = _live_game(start=datetime.now(UTC))
        raw.participants = []
        riot.get_lol_live_game.return_value = raw

        assert await service.live_game(account) is None

    async def test_streamer_is_found_by_puuid_not_by_position(self, service, account, riot):
        """Riot отдаёт всех игроков обеих команд в неизвестном порядке: «я» — только по PUUID."""
        raw = _live_game(start=datetime.now(UTC) - timedelta(seconds=1172))
        streamer = raw.participants[0]
        raw.participants = [
            _participant(ENEMY, team_id=200, champion_id=15),
            _participant(STRANGER, team_id=200, champion_id=67),
            streamer,
            _participant(BUDDY, team_id=100, champion_id=222),
            _participant("puuid-other", team_id=200, champion_id=412, bot=True),
        ]
        riot.get_lol_live_game.return_value = raw

        game = await service.live_game(account)

        assert game is not None
        assert game.me.puuid == PUUID
        assert game.me.champion_id == 51
        assert [p.puuid for p in game.teammates] == [BUDDY]
        assert [p.puuid for p in game.opponents] == [ENEMY, STRANGER, "puuid-other"]
        assert await service.match_text(account) == (
            "Сейчас: Ранговая соло/дуо, идёт 19:32, чемпион — Ахри; команда: Джинкс; соперники: Физ, Ренектон и Зерат"
        )

    async def test_streamer_on_second_team(self, service, account, riot):
        raw = _live_game(start=datetime.now(UTC) - timedelta(seconds=1172))
        raw.participants[0].team_id = 200
        riot.get_lol_live_game.return_value = raw

        game = await service.live_game(account)

        assert game is not None
        assert [p.puuid for p in game.teammates] == [ENEMY, STRANGER]
        assert [p.puuid for p in game.opponents] == [BUDDY, None, "puuid-other"]

    async def test_tft_streamer_found_by_puuid(self, service, account, riot):
        account.tft_platform = "ru"
        raw = _live_game(start=datetime.now(UTC) - timedelta(seconds=65), queue_id=1160, game_mode="rgba")
        streamer = raw.participants[0]
        raw.participants = [_participant(ENEMY, team_id=200), streamer]
        riot.get_tft_live_game.return_value = raw

        game = await service.live_game(account)

        assert game is not None
        assert game.me.puuid == PUUID


class TestMatchText:
    async def test_lol_in_game_shows_team_and_opponents(self, service, account, riot):
        started = datetime.now(UTC) - timedelta(seconds=1172)
        riot.get_lol_live_game.return_value = _live_game(start=started)

        assert (
            await service.match_text(account)
            == "Сейчас: Ранговая соло/дуо, идёт 19:32, чемпион — Ахри; команда: Джинкс и Науталус; соперники: Физ и Ренектон"
        )

    async def test_lol_loading_hides_opponents(self, service, account, riot):
        started = datetime.now(UTC) + timedelta(seconds=20)
        riot.get_lol_live_game.return_value = _live_game(start=started, length=0)

        assert (
            await service.match_text(account)
            == "Сейчас: Ранговая соло/дуо, загрузка, чемпион — Ахри; команда: Джинкс и Науталус"
        )

    async def test_tft_only_mode_and_time(self, service, account, riot):
        account.tft_platform = "ru"
        riot.get_tft_live_game.return_value = _live_game(
            start=datetime.now(UTC) - timedelta(seconds=65), length=65, queue_id=1160, game_mode="rgba"
        )

        assert await service.match_text(account) == "Сейчас: Двойной Удар, идёт 01:05"

    async def test_not_in_game(self, service, account):
        assert await service.match_text(account) == "Сейчас не в игре"


class TestPlayingAndParty:
    @pytest.fixture(autouse=True)
    def beta(self, monkeypatch):
        monkeypatch.setattr(settings.riot, "beta_users", "quantum075")

    @staticmethod
    def _streamer(account):
        return SimpleNamespace(riot=account, login_name="Quantum075")

    async def test_playing_text_lol(self, service, account, riot):
        started = datetime.now(UTC) - timedelta(seconds=1172)
        riot.get_lol_live_game.return_value = _live_game(start=started)

        assert await service.playing_text(self._streamer(account)) == (
            "сейчас в League of Legends: Ранговая соло/дуо, идёт 19:32, чемпион — Ахри"
        )
        assert await service.live_title(account) == LOL_TITLE

    async def test_playing_text_tft(self, service, account, riot):
        account.lol_platform = None
        account.tft_platform = "ru"
        riot.get_tft_live_game.return_value = _live_game(
            start=datetime.now(UTC) - timedelta(seconds=65), length=65, queue_id=1100, game_mode="rgba"
        )

        assert await service.playing_text(self._streamer(account)) == "сейчас в Teamfight Tactics: Ранговая, идёт 01:05"
        assert await service.live_title(account) == TFT_TITLE

    async def test_playing_text_without_account_or_game(self, service, account, riot, monkeypatch):
        assert await service.playing_text(SimpleNamespace(riot=None, login_name="Quantum075")) is None
        assert await service.playing_text(self._streamer(account)) is None
        assert await service.live_title(account) is None
        # Вне беты живая игра не подставляется даже при привязанном аккаунте
        riot.get_lol_live_game.reset_mock()
        monkeypatch.setattr(settings.riot, "beta_users", "somebody")
        riot.get_lol_live_game.return_value = _live_game(start=datetime.now(UTC) - timedelta(seconds=1172))
        assert await service.playing_text(self._streamer(account)) is None
        riot.get_lol_live_game.assert_not_awaited()

    async def test_party_lists_linked_teammates(self, service, account, riot, sessions):
        riot.get_lol_live_game.return_value = _live_game(start=datetime.now(UTC))

        assert await service.party_text(account) == "Играем с @buddy"
        # Ищем только тиммейтов (без None-PUUID), не всех участников и не соперников
        assert len(sessions.sessions) == 1
        assert queried_puuids(sessions) == [BUDDY]

    async def test_party_never_names_opponents_as_teammates(self, service, account, riot, sessions):
        """Соперник первым в списке участников — он не «я», и в пати не попадает."""
        raw = _live_game(start=datetime.now(UTC) - timedelta(seconds=1172))
        streamer = raw.participants[0]
        raw.participants = [_participant(ENEMY, team_id=200, champion_id=15), streamer, _participant(BUDDY)]
        riot.get_lol_live_game.return_value = raw
        sessions.rows = []

        assert await service.party_text(account) == "В пати никого из наших — тиммейты не привязаны к боту"
        assert queried_puuids(sessions) == [BUDDY]

    async def test_party_nobody_linked(self, service, account, riot, sessions):
        sessions.rows = []
        riot.get_lol_live_game.return_value = _live_game(start=datetime.now(UTC))

        assert await service.party_text(account) == "В пати никого из наших — тиммейты не привязаны к боту"
        assert "puuid" in str(sessions.sessions[0].executed[0])

    async def test_party_without_teammates(self, service, account, riot, sessions):
        raw = _live_game(start=datetime.now(UTC))
        raw.participants = [raw.participants[0]]
        riot.get_lol_live_game.return_value = raw

        assert await service.party_text(account) == "Играет без пати"
        assert sessions.sessions == []

    async def test_party_tft_has_no_teams(self, service, account, riot):
        account.lol_platform = None
        account.tft_platform = "ru"
        riot.get_tft_live_game.return_value = _live_game(start=datetime.now(UTC), queue_id=1100, game_mode="rgba")

        assert await service.party_text(account) == "Сейчас в TFT — там пати не видно"

    async def test_party_not_in_game(self, service, account):
        assert await service.party_text(account) == "Сейчас не в игре"


class TestOpggAndMains:
    async def test_opgg_url_from_spec(self, service, account, riot):
        riot.get_account.return_value = SimpleNamespace(game_name="Eat Me OwO", tag_line="MEOW")

        assert (
            await service.opgg_text(account)
            == "Eat Me OwO#MEOW — https://op.gg/ru/lol/summoners/ru/Eat%20Me%20OwO-MEOW"
        )
        riot.get_account.assert_awaited_once_with(PUUID, "europe")

    async def test_opgg_refreshes_renamed_account(self, service, account, riot, sessions):
        riot.get_account.return_value = SimpleNamespace(game_name="New Name", tag_line="TAG1")

        text = await service.opgg_text(account)

        assert text.startswith("New Name#TAG1 — https://op.gg/")
        assert account.game_name == "New Name"
        assert account.tag_line == "TAG1"
        assert len(sessions.sessions) == 1

    async def test_opgg_keeps_stored_name_when_riot_unavailable(self, service, account, riot, sessions):
        riot.get_account.side_effect = RiotUnavailableError("down")

        text = await service.opgg_text(account)

        assert text.startswith("Eat Me OwO#MEOW — ")
        assert sessions.sessions == []

    async def test_opgg_tft_only_account_has_no_lol_link(self, service, account):
        account.lol_platform = None
        account.tft_platform = "ru"

        assert await service.opgg_text(account) == "Eat Me OwO#MEOW — в LoL не играет, профиля на op.gg нет"

    async def test_opgg_refresh_tries_other_clusters(self, service, account, riot):
        """Аккаунт найден не в europe — имя ищем и в остальных кластерах."""
        riot.get_account.side_effect = [None, SimpleNamespace(game_name="New Name", tag_line="TAG1")]

        assert (await service.opgg_text(account)).startswith("New Name#TAG1 — ")
        assert [call.args for call in riot.get_account.await_args_list] == [(PUUID, "europe"), (PUUID, "americas")]

    async def test_opgg_without_name(self, service, account):
        account.game_name = None

        assert await service.opgg_text(account) == "У аккаунта нет Riot ID — профиль недоступен"

    async def test_mains(self, service, account, riot):
        riot.get_top_masteries.return_value = [
            SimpleNamespace(champion_id=cid, champion_level=lvl)
            for cid, lvl in ((51, 7), (222, 7), (15, 6), (64, 5), (67, 5))
        ]

        assert await service.mains_text(account) == "Мейны: Ахри (7), Джинкс (7), Физ (6), Науталус (5) и Ренектон (5)"
        riot.get_top_masteries.assert_awaited_once_with(PUUID, "ru", count=5)

    async def test_mains_without_lol_or_mastery(self, service, account, riot):
        assert await service.mains_text(account) == "Мастерства пока нет"
        account.lol_platform = None
        assert await service.mains_text(account) == "В LoL пока не играли"
        riot.get_top_masteries.assert_awaited_once()


class TestKeysPerGame:
    """Ключ у Riot выдаётся на игру (одна заявка — одна игра): игра без ключа не спрашивается."""

    @staticmethod
    def _keys(*games: RiotGame):
        """``is_configured`` бота, у которого есть ключи только на эти игры."""
        return lambda game: game in games

    async def test_game_without_key_is_skipped(self, service, account, riot):
        """TFT без ключа не спрашивается и не ломает ответ по LoL."""
        riot.is_configured.side_effect = self._keys(RiotGame.LOL)
        account.tft_platform = "ru"
        riot.get_lol_league_entries.return_value = [
            RiotLeagueEntry(queue_type="RANKED_SOLO_5x5", tier="GOLD", rank="IV", league_points=86)
        ]

        assert await service.rank_text(account) == "Ранг: Золото IV, 86 LP"
        assert await service.recent_text(account) == "За последние 6 часов каток не было"
        assert await service.last_game_text(account) == "Каток пока не было"
        assert await service.match_text(account) == "Сейчас не в игре"
        for unused in (riot.get_tft_league_entries, riot.get_tft_match_ids, riot.get_tft_live_game):
            unused.assert_not_awaited()

    async def test_account_without_any_key_is_not_configured(self, service, account, riot):
        """Аккаунт играет в LoL, а ключа на LoL нет: команде нечем ответить — это «не настроено»."""
        riot.is_configured.side_effect = self._keys()

        for answer in (
            service.rank_text,
            service.recent_text,
            service.last_game_text,
            service.match_text,
            service.party_text,
            service.mains_text,
        ):
            with pytest.raises(RiotNotConfiguredError):
                await answer(account)
        for unused in (riot.get_lol_league_entries, riot.get_top_masteries, riot.get_lol_live_game):
            unused.assert_not_awaited()
        # «Что за игра» и категория не падают — ответ соберётся по Twitch и Steam
        assert await service.live_game(account) is None
        assert await service.live_title(account) is None

    async def test_valorant_only_account_is_unsupported(self, service, account, riot):
        """Из игр Riot аккаунт играет только в VALORANT, ключа на него нет: заглушка на любой запрос."""
        account.lol_platform = None
        riot.is_configured.side_effect = self._keys()

        for answer in (
            service.rank_text,
            service.opgg_text,
            service.match_text,
            service.recent_text,
            service.mains_text,
            service.last_game_text,
            service.party_text,
        ):
            with pytest.raises(RiotUnsupportedGameError):
                await answer(account)
        for unused in (
            riot.get_lol_league_entries,
            riot.get_tft_league_entries,
            riot.get_top_masteries,
            riot.get_lol_live_game,
            riot.get_account,
        ):
            unused.assert_not_awaited()
        # «Что за игра» и категория ответят по Twitch — без ошибки
        assert await service.live_game(account) is None
        assert await service.live_title(account) is None

    async def test_stub_only_for_valorant_without_key(self, service, account, riot):
        """Ключ на VALORANT появился, аккаунт играет в LoL или без игр Riot вовсе — заглушки нет."""
        unranked = "Ранга нет — в этом сезоне без ранговых игр"

        account.lol_platform = None
        riot.is_configured.return_value = True
        assert await service.rank_text(account) == unranked

        account.lol_platform = "ru"
        riot.is_configured.side_effect = self._keys(RiotGame.LOL)
        assert await service.rank_text(account) == unranked

        account.lol_platform = None
        account.val_shard = None
        assert await service.match_text(account) == "Сейчас не в игре"


def test_in_beta(monkeypatch):
    monkeypatch.setattr(settings.riot, "beta_users", "Quantum075, other")
    assert RiotIntegrationService.in_beta("quantum075")
    assert RiotIntegrationService.in_beta("Other")
    assert not RiotIntegrationService.in_beta("stranger")


def test_open_to_all(monkeypatch):
    monkeypatch.setattr(settings.riot, "beta_users", "*")
    assert RiotIntegrationService.in_beta("stranger")
    assert RiotIntegrationService.in_beta("")


class LinkDb:
    """Сессия для ``_link``/``unlink`` без БД: владелец PUUID, строка пользователя, что сделано."""

    def __init__(self, owner=None, existing=None):
        self.owner = owner
        self.existing = existing
        self.added: list = []
        self.deleted: list = []
        self.executed: list = []
        self.refreshed: list = []
        self.committed = False
        self.integrity_error = False
        self.raced = False

    async def scalar(self, query):
        return self.owner

    async def get(self, model, user_id):
        # До commit строки у пользователя нет; после rollback (гонка) читаем свежее
        # состояние — его эмулирует existing.
        return self.existing if self.raced else None

    def add(self, row):
        self.added.append(row)

    async def delete(self, row):
        self.deleted.append(row)

    async def execute(self, query):
        self.executed.append(query)

    async def flush(self):
        return None

    async def commit(self):
        if self.integrity_error:
            raise IntegrityError("INSERT INTO riot_accounts", {}, Exception("duplicate key"))
        self.committed = True

    async def rollback(self):
        self.raced = True

    async def refresh(self, obj, attribute_names=None):
        self.refreshed.append((obj, attribute_names))


class TestLink:
    @staticmethod
    def placements(riot, *, lol="euw1", tft=None, val=None):
        riot.get_account_region = AsyncMock(
            side_effect=lambda puuid, game, hosts=("europe",): (
                RiotAccountRegion(puuid=puuid, game=game.value, region=lol if game is RiotGame.LOL else tft)
                if (lol if game is RiotGame.LOL else tft)
                else None
            )
        )
        riot.get_active_shard = AsyncMock(
            return_value=RiotActiveShard(puuid=PUUID, game="val", active_shard=val) if val else None
        )
        return riot

    async def test_link_stores_platforms(self, service, riot):
        self.placements(riot, lol="euw1", tft="euw1", val="eu")
        db = LinkDb()

        result = await service._link(
            db,
            SimpleNamespace(id=1),
            puuid=PUUID,
            game_name="Eat Me OwO",
            tag_line="MEOW",
            region="europe",
            via="manual",
            lookup_hosts=("europe",),
        )

        assert result == LinkResult(True, "Riot-аккаунт Eat Me OwO#MEOW привязан.")
        (row,) = db.added
        assert (row.user_id, row.lol_platform, row.tft_platform, row.val_shard, row.linked_via) == (
            1,
            "euw1",
            "euw1",
            "eu",
            "manual",
        )
        assert db.committed

    async def test_platform_lookup_failure_is_tolerated(self, service, riot):
        """403/сбой на одной игре не мешает привязке: заявка на игру своя, аккаунт мог не играть в игру."""
        riot.get_account_region = AsyncMock(
            side_effect=[RiotAccountRegion(puuid=PUUID, game="lol", region="euw1"), None]
        )
        riot.get_active_shard = AsyncMock(side_effect=RiotForbiddenError("Forbidden"))
        db = LinkDb()

        result = await service._link(
            db,
            SimpleNamespace(id=1),
            puuid=PUUID,
            game_name="A",
            tag_line="TAG",
            region="europe",
            via="manual",
            lookup_hosts=("europe",),
        )

        assert result.ok
        (row,) = db.added
        assert row.lol_platform == "euw1"
        assert row.val_shard is None

    async def test_link_fails_when_every_lookup_fails(self, service, riot):
        riot.get_account_region = AsyncMock(side_effect=RiotAuthError("401"))
        riot.get_active_shard = AsyncMock(side_effect=RiotAuthError("401"))
        db = LinkDb()

        result = await service._link(
            db,
            SimpleNamespace(id=1),
            puuid=PUUID,
            game_name="A",
            tag_line="TAG",
            region="europe",
            via="manual",
            lookup_hosts=("europe",),
        )

        assert not result.ok
        assert "не настроен" in result.text
        assert db.added == []

    async def test_puuid_of_another_user_is_refused(self, service, riot):
        self.placements(riot)
        owner = FakeAccount(user_id=2, puuid=PUUID, game_name="A", tag_line="TAG", linked_via="manual")
        db = LinkDb(owner=owner)

        result = await service._link(
            db,
            SimpleNamespace(id=1),
            puuid=PUUID,
            game_name="A",
            tag_line="TAG",
            region="europe",
            via="manual",
            lookup_hosts=("europe",),
        )

        assert result.text == "Этот Riot-аккаунт уже привязан к другому каналу."
        assert db.added == []
        riot.get_account_region.assert_not_awaited()

    async def test_rso_owner_takes_over_manual_link(self, service, riot):
        """Ручной ввод (бета) мог занять чужой Riot ID: вход через Riot подтверждает владельца."""
        self.placements(riot)
        owner = FakeAccount(user_id=2, puuid=PUUID, game_name="A", tag_line="TAG", linked_via="manual")
        db = LinkDb(owner=owner)

        result = await service._link(
            db,
            SimpleNamespace(id=1),
            puuid=PUUID,
            game_name="A",
            tag_line="TAG",
            region="europe",
            via="rso",
            lookup_hosts=("europe",),
        )

        assert result.ok
        assert db.deleted == [owner]
        assert len(db.added) == 1
        assert "twitch_user_settings" in str(db.executed[0]).lower()
        assert "riot_rank" in str(db.executed[0])

    async def test_rso_does_not_take_over_another_rso_link(self, service, riot):
        self.placements(riot)
        owner = FakeAccount(user_id=2, puuid=PUUID, game_name="A", tag_line="TAG", linked_via="rso")
        db = LinkDb(owner=owner)

        result = await service._link(
            db,
            SimpleNamespace(id=1),
            puuid=PUUID,
            game_name="A",
            tag_line="TAG",
            region="europe",
            via="rso",
            lookup_hosts=("europe",),
        )

        assert not result.ok
        assert db.deleted == []

    async def test_manual_link_looks_up_platforms_where_account_was_found(self, service, riot):
        self.placements(riot)
        riot.find_account_by_riot_id = AsyncMock(
            return_value=(RiotAccountDto(puuid=PUUID, game_name="Eat Me OwO", tag_line="MEOW"), "americas")
        )

        result = await service.link_by_riot_id(LinkDb(), SimpleNamespace(id=1), "Eat Me OwO#MEOW")

        assert result.ok
        hosts = riot.get_account_region.await_args_list[0].kwargs["hosts"]
        assert hosts == ("americas", "europe", "asia", "sea")


class TestLinkRace:
    """Гонка двух запросов на привязку: commit падает по IntegrityError, в базе уже есть строка."""

    @staticmethod
    def placements(riot):
        riot.get_account_region = AsyncMock(return_value=RiotAccountRegion(puuid=PUUID, game="lol", region="euw1"))
        riot.get_active_shard = AsyncMock(return_value=None)

    async def _link(self, service, riot, existing):
        self.placements(riot)
        db = LinkDb(existing=existing)
        db.integrity_error = True
        result = await service._link(
            db,
            SimpleNamespace(id=1),
            puuid=PUUID,
            game_name="A",
            tag_line="TAG",
            region="europe",
            via="manual",
            lookup_hosts=("europe",),
        )
        return result, db

    async def test_same_account_is_reported_as_linked(self, service, riot):
        result, db = await self._link(service, riot, FakeAccount(user_id=1, puuid=PUUID, game_name="A", tag_line="TAG"))

        assert result.ok
        assert result.text == "Riot-аккаунт A#TAG уже привязан."
        assert db.raced

    async def test_other_account_of_same_user(self, service, riot):
        result, _ = await self._link(
            service, riot, FakeAccount(user_id=1, puuid="other", game_name="B", tag_line="TAG")
        )

        assert not result.ok
        assert result.text == "Вы уже привязали другой Riot-аккаунт. Сначала отвяжите его."

    async def test_account_taken_by_other_user(self, service, riot):
        result, _ = await self._link(service, riot, None)

        assert not result.ok
        assert result.text == "Этот Riot-аккаунт уже привязан к другому каналу."


class TestUnlink:
    async def test_unlink_deletes_resets_forgets_and_refreshes(self, service, riot, account):
        riot.forget_account = AsyncMock(return_value=3)
        db = LinkDb()
        user = SimpleNamespace(id=1, riot=account)

        await service.unlink(db, user)

        assert db.deleted == [account]
        assert db.committed
        assert "riot_rank" in str(db.executed[0])
        riot.forget_account.assert_awaited_once_with(PUUID, "Eat Me OwO", "MEOW")
        assert db.refreshed == [(user, ["riot"])]

    async def test_unlink_without_account_touches_nothing(self, service, riot):
        riot.forget_account = AsyncMock()
        db = LinkDb()

        await service.unlink(db, SimpleNamespace(id=1, riot=None))

        assert db.deleted == []
        assert db.executed == []
        riot.forget_account.assert_not_awaited()
