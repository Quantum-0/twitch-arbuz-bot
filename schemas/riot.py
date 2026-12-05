"""Pydantic-схемы ответов Riot Games API (LoL / TFT / VALORANT).

Поля названы в стиле проекта (snake_case), а читаются из ответа Riot по camelCase-алиасам:
базовая ``RiotModel`` включает ``alias_generator=to_camel`` и ``populate_by_name`` —
работают оба варианта (``game_name`` и ``gameName``). Сверять поля с reference:
https://developer.riotgames.com/api-details/<группа>.

Riot не возвращает пустых значений (null, [], "") — поэтому все поля, кроме PUUID,
опциональны; неизвестные поля игнорируются. Поля, которые политика Riot запрещает
показывать (руны, заклинания, ранги соперников), в схемы не включаются вовсе —
см. docs/riot-api.md, раздел 3.
"""

from __future__ import annotations

from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class RiotModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


# --- Account (account-v1, региональный хост) ---


class RiotAccount(RiotModel):
    """AccountDto: puuid — ровно 78 символов; имя и тег могут отсутствовать."""

    puuid: str
    game_name: str | None = None
    tag_line: str | None = None

    @property
    def riot_id(self) -> str:
        """«GameName#TAG» (или только имя/тег, если второго нет)."""
        if self.game_name and self.tag_line:
            return f"{self.game_name}#{self.tag_line}"
        return self.game_name or self.tag_line or ""


class RiotActiveShard(RiotModel):
    """ActiveShardDto: активный шард VALORANT/LoR/2XKO у аккаунта."""

    puuid: str
    game: str
    active_shard: str | None = None


class RiotAccountRegion(RiotModel):
    """AccountRegionDTO: активная платформа LoL/TFT у аккаунта."""

    puuid: str
    game: str
    region: str | None = None


# --- Общее для LoL и TFT (платформенный хост) ---


class RiotSummoner(RiotModel):
    """SummonerDTO (lol/summoner/v4 и tft/summoner/v1)."""

    puuid: str
    profile_icon_id: int | None = None
    revision_date: int | None = None
    summoner_level: int | None = None


class RiotMiniSeries(RiotModel):
    """Промо-серия: wins/losses в серии, target — сколько побед нужно."""

    wins: int | None = None
    losses: int | None = None
    progress: str | None = None
    target: int | None = None


class RiotLeagueEntry(RiotModel):
    """LeagueEntryDTO (lol/league/v4 и tft/league/v1).

    В TFT для очереди RANKED_TFT_TURBO вместо tier/rank/league_points приходят
    rated_tier/rated_rating, а wins/losses считаются по топ-4. У высших рангов
    (MASTER и выше) rank всегда «I» и не показывается.
    """

    league_id: str | None = None
    puuid: str | None = None
    queue_type: str | None = None
    tier: str | None = None
    rank: str | None = None
    league_points: int | None = None
    wins: int | None = None
    losses: int | None = None
    hot_streak: bool | None = None
    veteran: bool | None = None
    fresh_blood: bool | None = None
    inactive: bool | None = None
    mini_series: RiotMiniSeries | None = None
    rated_tier: str | None = None
    rated_rating: int | None = None


# --- Текущая игра (spectator-v5, spectator-tft-v5; платформенный хост) ---


class RiotCurrentGameParticipant(RiotModel):
    """Участник текущей игры. Только то, что видно на экране загрузки:
    чемпион, команда, PUUID. Руны и заклинания намеренно не моделируются."""

    puuid: str | None = None
    team_id: int | None = None
    champion_id: int | None = None
    bot: bool | None = None
    # Есть в живых ответах, но отсутствует в reference — не полагаться.
    riot_id: str | None = None


class RiotCurrentGame(RiotModel):
    """CurrentGameInfo. game_start_time — мс и может быть в будущем (экран загрузки);
    game_length — секунды с начала игры."""

    game_id: int | None = None
    game_type: str | None = None
    game_start_time: int | None = None
    map_id: int | None = None
    game_length: int | None = None
    platform_id: str | None = None
    game_mode: str | None = None
    game_queue_config_id: int | None = None
    participants: list[RiotCurrentGameParticipant] = Field(default_factory=list)


# --- Мастерство чемпионов (champion-mastery-v4; платформенный хост) ---


class RiotChampionMastery(RiotModel):
    """ChampionMasteryDto: champion_level 1–7."""

    puuid: str | None = None
    champion_id: int | None = None
    champion_level: int | None = None
    champion_points: int | None = None
    last_play_time: int | None = None
    chest_granted: bool | None = None


# --- Матч LoL (match-v5, региональный хост) ---


class RiotMatchParticipant(RiotModel):
    """ParticipantDto match-v5 — только то, что нужно для текста команд.
    summoner_name у Riot пустой; имя берём из riot_id_game_name/riot_id_tagline."""

    puuid: str | None = None
    riot_id_game_name: str | None = None
    riot_id_tagline: str | None = None
    champion_id: int | None = None
    champion_name: str | None = None
    team_id: int | None = None
    team_position: str | None = None
    kills: int | None = None
    deaths: int | None = None
    assists: int | None = None
    win: bool | None = None
    champ_level: int | None = None
    total_minions_killed: int | None = None


class RiotMatchTeam(RiotModel):
    """TeamDto match-v5: нужен только team_id/win («кто в пати» и исход)."""

    team_id: int | None = None
    win: bool | None = None


class RiotMatchInfo(RiotModel):
    """InfoDto match-v5: время в мс, длительность в секундах."""

    game_id: int | None = None
    game_creation: int | None = None
    game_start_timestamp: int | None = None
    game_end_timestamp: int | None = None
    game_duration: int | None = None
    game_mode: str | None = None
    game_type: str | None = None
    game_version: str | None = None
    map_id: int | None = None
    platform_id: str | None = None
    queue_id: int | None = None
    participants: list[RiotMatchParticipant] = Field(default_factory=list)
    teams: list[RiotMatchTeam] = Field(default_factory=list)


class RiotMatchMetadata(RiotModel):
    match_id: str | None = None
    data_version: str | None = None
    participants: list[str] = Field(default_factory=list)


class RiotMatch(RiotModel):
    """MatchDto match-v5."""

    metadata: RiotMatchMetadata = Field(default_factory=RiotMatchMetadata)
    info: RiotMatchInfo = Field(default_factory=RiotMatchInfo)


# --- Матч TFT (tft-match-v1, региональный хост) ---


class RiotTftMatchParticipant(RiotModel):
    """ParticipantDto tft-match-v1: placement 1–8, win = топ-4."""

    puuid: str | None = None
    riot_id_game_name: str | None = None
    riot_id_tagline: str | None = None
    placement: int | None = None
    win: bool | None = None
    level: int | None = None
    last_round: int | None = None
    gold_left: int | None = None
    total_damage_to_players: int | None = None
    time_eliminated: float | None = None


class RiotTftMatchInfo(RiotModel):
    """InfoDto tft-match-v1. Время — game_datetime в мс, game_length в секундах."""

    game_datetime: int | None = None
    game_length: float | None = None
    # Riot отдаёт очередь и как queue_id, и как queueId (второй объявлен deprecated).
    queue_id: int | None = Field(default=None, validation_alias=AliasChoices("queue_id", "queueId"))
    tft_game_type: str | None = None
    tft_set_core_name: str | None = None
    tft_set_number: int | None = None
    map_id: int | None = None
    game_version: str | None = None
    participants: list[RiotTftMatchParticipant] = Field(default_factory=list)


class RiotTftMatchMetadata(RiotModel):
    data_version: str | None = None
    match_id: str | None = None
    participants: list[str] = Field(default_factory=list)


class RiotTftMatch(RiotModel):
    """MatchDto tft-match-v1."""

    metadata: RiotTftMatchMetadata = Field(default_factory=RiotTftMatchMetadata)
    info: RiotTftMatchInfo = Field(default_factory=RiotTftMatchInfo)


# --- VALORANT (платформенный хост; заготовки до появления production-ключа и RSO) ---


class RiotValorantMatchlistEntry(RiotModel):
    match_id: str
    game_start_time_millis: int | None = None
    queue_id: str | None = None


class RiotValorantMatchlist(RiotModel):
    """MatchlistDto: история матчей без исходов — за каждым матчем отдельный запрос."""

    puuid: str | None = None
    history: list[RiotValorantMatchlistEntry] = Field(default_factory=list)


class RiotValorantMatchInfo(RiotModel):
    match_id: str | None = None
    map_id: str | None = None
    game_length_millis: int | None = None
    game_start_millis: int | None = None
    region: str | None = None
    is_completed: bool | None = None
    queue_id: str | None = None
    game_mode: str | None = None
    is_ranked: bool | None = None
    season_id: str | None = None


class RiotValorantPlayerStats(RiotModel):
    score: int | None = None
    rounds_played: int | None = None
    kills: int | None = None
    deaths: int | None = None
    assists: int | None = None


class RiotValorantPlayer(RiotModel):
    puuid: str | None = None
    game_name: str | None = None
    tag_line: str | None = None
    team_id: str | None = None
    party_id: str | None = None
    character_id: str | None = None
    competitive_tier: int | None = None
    stats: RiotValorantPlayerStats | None = None


class RiotValorantMatch(RiotModel):
    """MatchDto val-match-v1: match_info + players."""

    match_info: RiotValorantMatchInfo = Field(default_factory=RiotValorantMatchInfo)
    players: list[RiotValorantPlayer] = Field(default_factory=list)


class RiotValorantContentItem(RiotModel):
    """ContentItemDto val-content-v1: имя уже локализовано, если задан locale."""

    name: str | None = None
    localized_names: dict[str, str] | None = None
    id: str | None = None
    asset_name: str | None = None
    asset_path: str | None = None


class RiotValorantContent(RiotModel):
    version: str | None = None
    characters: list[RiotValorantContentItem] = Field(default_factory=list)
    maps: list[RiotValorantContentItem] = Field(default_factory=list)
    game_modes: list[RiotValorantContentItem] = Field(default_factory=list)
    acts: list[RiotValorantContentItem] = Field(default_factory=list)


# --- Прочее ---


class RiotChampionRotations(RiotModel):
    """ChampionInfo: ID бесплатных чемпионов (free_champion_ids — для всех,
    free_champion_ids_for_new_players — до ``max_new_player_level``).

    Поля — как в теле ответа (freeChampionIds…), а не в примере DTO справочника (sr/newplayer).
    """

    free_champion_ids: list[int] = Field(default_factory=list)
    free_champion_ids_for_new_players: list[int] = Field(default_factory=list)
    max_new_player_level: int = 10


class RiotPlatformStatus(RiotModel):
    """PlatformDataDto (lol/status/v4, tft/status/v1, val/status/v1): аварии и техработы.

    maintenances/incidents остаются словарями — их формат меняется от игры к игре.
    """

    id: str | None = None
    name: str | None = None
    maintenances: list[dict[str, Any]] = Field(default_factory=list)
    incidents: list[dict[str, Any]] = Field(default_factory=list)
