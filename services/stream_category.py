"""Категория канала Twitch: ответ «что за игра», поиск категории по названию, смена категории.

Общая логика хендлера ``GameQuestionHandler`` и команды ``!категория``:

- «что за игра» — сначала живая игра привязанного Riot-аккаунта (LoL / TFT,
  docs/riot.md), затем категория живого стрима; для «общих» категорий (Общение,
  Games + Demos…) — игра, запущенная в привязанном Steam (кроме стримерских утилит);
- нечёткий поиск категории: Twitch ``search/categories`` + собственное ранжирование
  (выдача Twitch отсортирована по ID, а не по релевантности), запрос на кириллице
  пробуется в нескольких вариантах транслита;
- постановка категории токеном стримера;
- общий per-channel КД ответа «что за игра».
"""

import asyncio
import logging
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from time import time
from typing import cast

import httpx
from rapidfuzz import fuzz
from twitchAPI.object.api import SearchCategoryResult, Stream

from database.models import User
from services.cache import Cache
from services.riot import RiotError
from services.riot_integration import RiotIntegrationService
from services.steam import SteamNowPlaying, SteamService
from services.twitch_token_service import TwitchTokenExpiredError, TwitchTokenRefreshError
from twitch.client.twitch import SetChannelGameStatus, Twitch
from twitch.state_manager import SMParam, StateManager, cooldown_ttl
from utils.translit import has_cyrillic, translit_variants

logger = logging.getLogger(__name__)

# Живая игра Riot стоит впереди Twitch/Steam в «что за игра» и !категория: дольше этого
# чат её не ждёт — ответ собирается по прежним источникам.
RIOT_BUDGET_S = 6.0

# ── Нормализация и сравнение названий ────────────────────────────────────────────
_TRADEMARK_RE = re.compile(r"[™®©℗]")
_APOSTROPHE_RE = re.compile(r"['’ʼ`]")
_INNER_DOT_RE = re.compile(r"(?<=\w)\.(?=\w)")
_NON_WORD_RE = re.compile(r"[^\w\s]|_")
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
_ROMAN_TAIL_RE = re.compile(r"^(.+?)([ivx]+)$")
_ROMAN_MAX = 39  # римскими нумеруют части; ограничение отсекает и слова («civ», «div»)
_SINGLE_ROMAN_LETTERS = frozenset("ivx")
_STOPWORDS = frozenset(
    {"the", "of", "a", "an", "and", "to", "in", "for", "on", "vs", "de", "la", "le", "du", "des", "del", "el", "il"}
)


def normalize_name(text: str) -> str:
    """Ключ сравнения названий: нижний регистр, без ™/® и знаков препинания, с одинарными пробелами.

    Апострофы и точки внутри слова убираются без пробела: «Baldur's Gate» → ``baldurs gate``,
    «S.T.A.L.K.E.R.» → ``stalker``.
    """
    text = _TRADEMARK_RE.sub("", text)
    text = unicodedata.normalize("NFKC", text).casefold()
    text = _APOSTROPHE_RE.sub("", text)
    text = _INNER_DOT_RE.sub("", text)
    text = _NON_WORD_RE.sub(" ", text)
    return " ".join(text.split())


def _int_to_roman(number: int) -> str:
    result = []
    for value, numeral in ((10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while number >= value:
            result.append(numeral)
            number -= value
    return "".join(result)


def _roman_to_int(token: str) -> int | None:
    """Римское число (i, ii, iv, … xxix) → int; из одиночных букв — только i, v, x."""
    if len(token) == 1 and token not in _SINGLE_ROMAN_LETTERS:
        return None
    values: list[int] = []
    for char in token:
        value = _ROMAN_VALUES.get(char)
        if value is None:
            return None
        values.append(value)
    total = sum(
        -value if value < following else value for value, following in zip(values, values[1:] + [0], strict=True)
    )
    return total if 0 < total <= _ROMAN_MAX and _int_to_roman(total) == token else None


def _token_number(token: str) -> int | None:
    return int(token) if token.isdecimal() else _roman_to_int(token)


def _numbers(tokens: Iterable[str]) -> list[int]:
    return [number for number in map(_token_number, tokens) if number is not None]


def _compact_token(token: str) -> str:
    """Токен для сравнения аббревиатур: римские числа → арабские, в том числе хвост («gtav» → «gta5»)."""
    number = _token_number(token)
    if number is not None:
        return str(number)
    tail = _ROMAN_TAIL_RE.match(token)
    tail_number = _roman_to_int(tail[2]) if tail else None
    return f"{tail[1]}{tail_number}" if tail and tail_number is not None else token


def _acronym_match(query_tokens: Sequence[str], name_tokens: Sequence[str]) -> int:
    """:return: 2 — запрос целиком является аббревиатурой названия, 1 — её началом, 0 — нет."""
    compact = "".join(_compact_token(token) for token in query_tokens)
    if len(compact) < 2:
        return 0
    initials = "".join(_compact_token(token)[0] for token in name_tokens if token)
    if initials == compact:
        return 2
    return 1 if initials.startswith(compact) else 0


def _token_similarity(query_token: str, candidate_token: str) -> float:
    if query_token == candidate_token:
        return 100.0
    if any(char.isdecimal() for char in query_token + candidate_token):
        return 0.0  # числа и «2k24» равны только сами себе
    query_number, candidate_number = _roman_to_int(query_token), _roman_to_int(candidate_token)
    if query_number is not None or candidate_number is not None:
        return 100.0 if query_number == candidate_number else 0.0
    if len(query_token) >= 4 and candidate_token.startswith(query_token):
        return max(float(fuzz.ratio(query_token, candidate_token)), _PREFIX_MATCH_SCORE)  # «mine» → Minecraft
    return float(fuzz.ratio(query_token, candidate_token))


def _is_acronym_query(query_tokens: Sequence[str], name_tokens: Sequence[str]) -> bool:
    """Запрос — аббревиатура, а не обычные слова: ни одно его слово не совпадает со словом
    названия («the» не должно срабатывать на заглавия вида T… H… E…)."""
    return not set(query_tokens) & _STOPWORDS and not set(query_tokens) & set(name_tokens)


def _best_match(token: str, name_tokens: Sequence[str]) -> tuple[str, float]:
    return max(
        ((candidate, _token_similarity(token, candidate)) for candidate in name_tokens), key=lambda pair: pair[1]
    )


# ── Настройки ────────────────────────────────────────────────────────────────────
# КД ответа «что за игра»: один на канал, общий у хендлера и зрительского вызова команды.
ANSWER_COOLDOWN_SECONDS = 7 * 60
_COOLDOWN_KEY = "category"

# «Общие» категории: название не говорит, во что играют, — для них включается фолбэк в Steam.
# ID взяты из Get Games; имя — запасная проверка.
GENERIC_CATEGORIES: dict[str, str] = {
    "509658": "Just Chatting",
    "66082": "Games + Demos",
    "27284": "Retro",
    "509663": "Special Events",
}
_GENERIC_CATEGORY_KEYS = frozenset(GENERIC_CATEGORIES) | frozenset(
    normalize_name(n) for n in GENERIC_CATEGORIES.values()
)

_SEARCH_PAGE_SIZE = 100  # выдача Twitch идёт по ID, не по релевантности — берём с запасом
_MATCH_THRESHOLD = 80.0  # балл, с которого категория считается найденной
_HINT_THRESHOLD = 45.0  # балл кандидатов, которые показываем подсказкой, когда ничего не нашлось
_EXACT_SCORE = 100.0
_ALT_NAME_SCORE = 88.0  # кириллический запрос совпал с альтернативным именем категории в Twitch
_ACRONYM_SCORE = 90.0  # «bg3» → Baldur's Gate 3
_ACRONYM_PREFIX_SCORE = 84.0  # «gta» → Grand Theft Auto V
_TOKEN_MATCH_SCORE = 80.0
_TOKEN_FLOOR = 70.0  # ниже — слово запроса в названии не найдено
_SHORT_TOKEN_FLOOR = 85.0  # то же для слов из 1–3 букв: короткие легко совпадают случайно («var» ≈ «vr»)
_PREFIX_MATCH_SCORE = 90.0  # слово запроса — начало слова названия («mine» → Minecraft)
_EXTRA_WORD_PENALTY = 6.0  # каждое слово названия, которого нет в запросе
_NUMBER_MISSING_PENALTY = 24.0  # в запросе есть номер части, в названии его нет: «Portal» не подходит к «portal 2»
_ALTERNATIVES_LIMIT = 3

# Twitch даёт стримерам создавать категории с любым названием — в выдаче есть дубликаты
# («Dota», «Apex», «Warzone») с горсткой зрителей. Конкуренты, с которыми лучший можно
# перепутать (все слова запроса на месте, до двух лишних), разводятся по зрителям живых стримов.
_RIVAL_MIN_SCORE = 88.0
_RIVAL_WINDOW = 6.0  # …для нечёткого лучшего — только равные ему по баллу
_RIVALS_LIMIT = 8
_FUZZY_RIVALS_LIMIT = 12
_MIN_FUZZY_QUERY_LENGTH = 3  # короче — ищем только точное совпадение: «it» подходит к чему угодно
_TRUSTED_MAX_ID = 520_000  # ID категорий, созданных администрацией Twitch; позже появляются и пользовательские
_RIVAL_DOMINANCE = 5.0  # во столько раз конкурент должен обгонять по зрителям точное совпадение
_RIVAL_MIN_VIEWERS = 20

# Названия, которые в Twitch хранятся иначе, чем их пишут в чате: поиск по написанию промахивается
# (CS2 стримят в категории «Counter-Strike»). Ключ и значение — в нормализованном виде.
CATEGORY_ALIASES: dict[str, str] = {
    "cs2": "counter-strike",
    "cs 2": "counter-strike",
    "counter strike 2": "counter-strike",
    "csgo": "counter-strike",
    "cs go": "counter-strike",
    "cs": "counter-strike",
    "кс2": "counter-strike",
    "кс 2": "counter-strike",
    "ксго": "counter-strike",
    "кс го": "counter-strike",
    "кс": "counter-strike",
    "контра": "counter-strike",
    "контр страйк": "counter-strike",
}

# AppID сверены с магазином Steam.
UTILITY_APP_IDS: frozenset[str] = frozenset(
    {
        "2079120",  # Warudo
        "1325860",  # VTube Studio
        "1898830",  # VBridger
        "1943350",  # VBridger - Editor
        "665300",  # Stream Avatars
        "431960",  # Wallpaper Engine
        "629520",  # Soundpad
        "1118310",  # RetroArch
        "1364390",  # Animaze by FaceRig
        "871170",  # 3tene
    }
)
# Стримерские утилиты и «не игры», чаще всего запущенные во время стрима (не только из Steam).
UTILITY_NAMES: tuple[str, ...] = (
    "Warudo",
    "VTube Studio",
    "VBridger",
    "VBridger - Editor",
    "Stream Avatars",
    "Wallpaper Engine",
    "Luppet",
    "Animaze",
    "Animaze by FaceRig",
    "FaceRig",
    "PrprLive",
    "3tene",
    "VMagicMirror",
    "VSeeFace",
    "Soundpad",
    "VoiceMod",
    "Touch Portal",
    "Macro Deck",
    "Stream Deck",
    "Overwolf",
    "Medal",
    "Outplayed",
    "OBS Studio",
    "OBS",
    "Streamlabs Desktop",
    "Streamlabs OBS",
    "StreamElements",
    "Twitch Studio",
    "XSplit Broadcaster",
    "Lightstream",
    "PRISM Live Studio",
    "Spotify",
    "Yandex Music",
    "Яндекс Музыка",
    "VK Music",
    "Discord",
    "TeamSpeak 3",
    "Mumble",
    "Steam Big Picture",
    "Web Media Player",
)
# Начало имени — только для сторонних ярлыков: у них имя задаёт пользователь («OBS 29»,
# «Spotify Premium»), а среди приложений магазина префикс задевает игры («Observer»).
UTILITY_SHORTCUT_PREFIXES: tuple[str, ...] = (
    "obs",
    "wallpaper engine",
    "vtube studio",
    "voicemod",
    "voice mod",
    "stream deck",
    "spotify",
    "discord",
    "adobe",
    "photoshop",
    "premiere",
    "after effects",
    "illustrator",
    "lightroom",
    "unreal engine",
    "unity",
    "blender",
    "krita",
    "gimp",
    "aseprite",
    "clip studio",
    "davinci",
    "fl studio",
    "flstudio",
    "ableton",
    "cubase",
    "audacity",
    "visual studio",
    "figma",
    "google chrome",
    "firefox",
    "microsoft edge",
    "steam big picture",
    "web media player",
    "yandex music",
    "яндекс музык",
)
_UTILITY_NAME_KEYS = frozenset(normalize_name(name) for name in UTILITY_NAMES)
_UTILITY_PREFIX_KEYS = tuple(normalize_name(prefix) for prefix in UTILITY_SHORTCUT_PREFIXES)

# Жанры магазина Steam (``api/appdetails``). Тип приложения бесполезен — Warudo, VTube Studio и
# Wallpaper Engine имеют тип «game». «Не игра» — есть софтверный жанр и нет ни одного игрового
# (Casual, Indie, Free To Play, Early Access игровыми не считаются).
_SOFTWARE_GENRES = frozenset(
    {
        "Animation & Modeling",
        "Audio Production",
        "Design & Illustration",
        "Education",
        "Photo Editing",
        "Software Training",
        "Utilities",
        "Video Production",
        "Web Publishing",
    }
)
_GAMEPLAY_GENRES = frozenset(
    {"Action", "Adventure", "RPG", "Racing", "Simulation", "Sports", "Strategy", "Massively Multiplayer"}
)
_APP_UTILITY_CACHE_TTL = 30 * 24 * 60 * 60


# ── Оценка названий ──────────────────────────────────────────────────────────────
def _score_variant(query: str, name: str) -> float:
    """Насколько название подходит латинскому запросу: 100 — точное, ниже нуля — несовместимо."""
    if query == name:
        return _EXACT_SCORE
    query_tokens, name_tokens = query.split(), name.split()
    query_numbers, name_numbers = _numbers(query_tokens), _numbers(name_tokens)
    if query_numbers and name_numbers and name_numbers != query_numbers:
        return -1.0  # другая часть: «2» против «III»
    acronym = _acronym_match(query_tokens, name_tokens) if _is_acronym_query(query_tokens, name_tokens) else 0
    if acronym == 2:
        return _ACRONYM_SCORE
    matches = {token: _best_match(token, name_tokens) for token in query_tokens}
    content = [token for token in query_tokens if token not in _STOPWORDS and _token_number(token) is None]
    coverage = sum(matches[token][1] for token in content) / len(content) if content else 0.0
    if not acronym and any(
        matches[token][1] < (_SHORT_TOKEN_FLOOR if len(token) <= 3 else _TOKEN_FLOOR) for token in content
    ):
        return -1.0  # какого-то слова запроса в названии нет («souls» ≠ «blood»)
    # Каждый токен запроса «забирает» одно слово названия; оставшиеся слова — лишние.
    claimed = {candidate for candidate, similarity in matches.values() if similarity >= _TOKEN_MATCH_SCORE}
    extras = sum(1 for token in name_tokens if token not in claimed and token not in _STOPWORDS)
    score = coverage - _EXTRA_WORD_PENALTY * extras
    if query_numbers and not name_numbers:
        score -= _NUMBER_MISSING_PENALTY
    if acronym == 1:
        score = max(score, _ACRONYM_PREFIX_SCORE)
    return min(score, _EXACT_SCORE - 1)


def _score_alt_name(query: str, name: str) -> float:
    """Оценка для запроса не латиницей: Twitch нашёл категорию сам, по альтернативному имени
    («ведьмак 3» → The Witcher 3) — сравнить буквы нельзя, сверяем только номера частей."""
    if query == name:
        return _EXACT_SCORE
    query_numbers, name_numbers = _numbers(query.split()), _numbers(name.split())
    if query_numbers and name_numbers and query_numbers != name_numbers:
        return -1.0
    if query_numbers and not name_numbers:
        return _ALT_NAME_SCORE - _NUMBER_MISSING_PENALTY
    return _ALT_NAME_SCORE


def score_name(query_variants: Sequence[str], name: str) -> float:
    """Лучший балл названия по вариантам запроса (все — в нормализованном виде)."""
    normalized = normalize_name(name)
    return max(
        (
            _score_alt_name(variant, normalized) if has_cyrillic(variant) else _score_variant(variant, normalized)
            for variant in query_variants
        ),
        default=0.0,
    )


def _id_sort_key(category_id: str) -> tuple[int, int]:
    """Ключ «старшинства» ID: числовые — по значению, прочие (UUID старых категорий) — самые старые."""
    return (1, int(category_id)) if category_id.isdecimal() else (0, 0)


@dataclass(frozen=True)
class CategoryRef:
    id: str
    name: str


@dataclass(frozen=True)
class CategoryHits:
    """Находки одного поискового запроса и то, чем их оцениваем.

    :param tier: 0 — запрос как его написал пользователь (или явный псевдоним), 1 — транслит
        или запасное слово. При равных баллах приоритет у нулевого: транслит «кс2» → «x2»
        не должен перебивать псевдоним «Counter-Strike».
    """

    tier: int
    variants: tuple[str, ...]
    categories: tuple[CategoryRef, ...]


@dataclass(frozen=True)
class ScoredCategory:
    category: CategoryRef
    score: float
    tier: int


def _refs(categories: Iterable[SearchCategoryResult]) -> tuple[CategoryRef, ...]:
    return tuple(CategoryRef(category.id, category.name) for category in categories)


def rank_candidates(hits: Sequence[CategoryHits]) -> list[ScoredCategory]:
    """Отранжированные кандидаты: по баллу, затем по приоритету запроса, затем старшие ID первыми.

    Кандидат, найденный несколькими запросами, берёт лучший результат.
    """
    best: dict[str, ScoredCategory] = {}
    for hit in hits:
        for category in hit.categories:
            score = max(score_name(hit.variants, category.name), 0.0)
            current = best.get(category.id)
            if score >= _HINT_THRESHOLD and (current is None or (score, -hit.tier) > (current.score, -current.tier)):
                best[category.id] = ScoredCategory(category, score, hit.tier)
    return sorted(best.values(), key=lambda item: (-item.score, item.tier, _id_sort_key(item.category.id)))


def category_query_variants(query: str) -> list[tuple[int, str]]:
    """Варианты поискового запроса (нормализованные, без повторов) с приоритетом:
    оригинал, транслит, расшифровка псевдонима."""
    normalized = normalize_name(query)
    if not normalized:
        return []
    tiered: dict[str, int] = {normalized: 0}
    for variant in translit_variants(normalized):
        tiered.setdefault(variant, 1)
    for variant, alias in CATEGORY_ALIASES.items():
        if variant in tiered:
            tiered.setdefault(normalize_name(alias), 0)
    return [(tier, variant) for variant, tier in tiered.items()]


def _fallback_words(variants: Sequence[str]) -> list[str]:
    """Самое длинное слово каждого варианта — запасной запрос, когда Twitch не нашёл ничего целиком."""
    words = []
    for variant in variants:
        tokens = [token for token in variant.split() if len(token) >= 4 and _token_number(token) is None]
        if tokens:
            words.append(max(tokens, key=len))
    return list(dict.fromkeys(words))


def is_generic_category(game_id: str | int, game_name: str) -> bool:
    return str(game_id) in GENERIC_CATEGORIES or normalize_name(game_name) in _GENERIC_CATEGORY_KEYS


def genres_belong_to_utility(genres: Sequence[str]) -> bool:
    return bool(set(genres) & _SOFTWARE_GENRES) and not set(genres) & _GAMEPLAY_GENRES


def is_utility_name(name: str, *, shortcut: bool = False) -> bool:
    """:param shortcut: имя стороннего ярлыка (приложение не из магазина) — у них проверяем и начало имени
    («obs» подходит к «OBS 29.1», но не к «Observer»).
    """
    key = normalize_name(name)
    return key in _UTILITY_NAME_KEYS or (
        shortcut and any(key == prefix or key.startswith(f"{prefix} ") for prefix in _UTILITY_PREFIX_KEYS)
    )


# ── Сервис ──────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class CategoryMatch:
    id: str
    name: str
    exact: bool  # название совпало с запросом полностью
    alternatives: tuple[str, ...]  # похожие категории, когда совпадение не точное


@dataclass(frozen=True)
class CategorySearch:
    match: CategoryMatch | None
    hints: tuple[str, ...]  # ближайшие названия, когда порог не взят


@dataclass(frozen=True)
class ApplyResult:
    ok: bool
    text: str


_REAUTH_TEXT = (
    "не получилось сменить категорию — стримеру нужно перезайти на сайт через Twitch, чтобы обновить авторизацию"
)
_RATE_LIMITED_TEXT = "Twitch ограничил смену категории, попробуйте через минуту"
_TWITCH_ERROR_TEXT = "Twitch сейчас не даёт сменить категорию, попробуйте чуть позже"
_FAILURE_TEXTS = {
    SetChannelGameStatus.REAUTH_REQUIRED: _REAUTH_TEXT,
    SetChannelGameStatus.RATE_LIMITED: _RATE_LIMITED_TEXT,
}


def _with_hints(text: str, hints: Sequence[str]) -> str:
    return f"{text} (похожие: {', '.join(hints)})" if hints else text


class StreamCategoryService:
    def __init__(
        self,
        twitch: Twitch,
        steam_service: SteamService,
        cache: Cache,
        state_manager: StateManager,
        riot_integration: RiotIntegrationService | None = None,
    ):
        self._twitch = twitch
        self._steam = steam_service
        self._cache = cache
        self._sm = state_manager
        self._riot = riot_integration

    # ── «Что за игра» ──────────────────────────────────────────────────────
    async def answer_what_is_playing(self, streamer: User) -> str | None:
        """Текст ответа «что за игра» или ``None`` — молчим (КД, офлайн, общая категория без игры).

        КД ставится только при фактическом ответе: пока ответить нечего, вопрос не «сгорает».
        """
        if await self.is_on_answer_cooldown(streamer):
            return None
        answer = await self._riot_playing(streamer)
        if answer is None:
            answer = await self._twitch_playing(streamer)
        if answer is not None:
            await self._mark_answered(streamer)
        return answer

    async def _riot_playing(self, streamer: User) -> str | None:
        """Живая игра привязанного Riot-аккаунта; сбой или медленный Riot не мешают ответить по Twitch."""
        if self._riot is None:
            return None
        try:
            return await asyncio.wait_for(self._riot.playing_text(streamer), RIOT_BUDGET_S)
        except RiotError as exc:
            logger.warning("Riot live game unavailable on channel %s: %r", streamer.login_name, exc)
        except TimeoutError:
            logger.warning("Riot live game timed out on channel %s", streamer.login_name)
        return None

    async def _twitch_playing(self, streamer: User) -> str | None:
        streams = await self._twitch.get_streams([streamer.login_name])
        stream = cast("dict[str, Stream | None]", streams).get(streamer.login_name)
        if stream is None:
            return None
        if is_generic_category(stream.game_id, stream.game_name):
            game = await self._steam_game(streamer)
            if game is None:
                return None
            return f"категория на Twitch — «{stream.game_name}», но в Steam сейчас запущено «{game.name}»"
        return f"сейчас на стриме: «{stream.game_name}»"

    async def is_on_answer_cooldown(self, streamer: User) -> bool:
        last_answer = await self._sm.get_state(
            channel=streamer.login_name, command=_COOLDOWN_KEY, param=SMParam.COOLDOWN
        )
        return last_answer is not None and time() - last_answer < ANSWER_COOLDOWN_SECONDS

    async def _mark_answered(self, streamer: User) -> None:
        await self._sm.set_state(
            time(),
            channel=streamer.login_name,
            command=_COOLDOWN_KEY,
            param=SMParam.COOLDOWN,
            ttl=cooldown_ttl(ANSWER_COOLDOWN_SECONDS),
        )

    async def _steam_game(self, streamer: User) -> SteamNowPlaying | None:
        """Игра, запущенная в привязанном Steam стримера — только игра, не утилита."""
        steam_id = streamer.links.steam_id if streamer.links is not None else None
        if not steam_id:
            return None
        game = await self._steam.get_playing_info(steam_id)
        if game is None or await self._is_steam_utility(game):
            return None
        return game

    async def _is_steam_utility(self, game: SteamNowPlaying) -> bool:
        if is_utility_name(game.name, shortcut=game.app_id is None):
            return True
        if game.app_id is None:
            return False
        if game.app_id in UTILITY_APP_IDS:
            return True
        cache_name = f"steam:app_is_utility:{game.app_id}"
        cached = await self._cache.get_str(cache_name)
        if cached is not None:
            return cached == "1"
        try:
            genres = await self._steam.get_app_genres(game.app_id)
        except (httpx.HTTPError, ValueError):
            logger.warning("Steam store unavailable, utility check skipped for app %s", game.app_id, exc_info=True)
            return False
        verdict = genres is not None and genres_belong_to_utility(genres)
        await self._cache.set_str(cache_name, "1" if verdict else "0", ttl=_APP_UTILITY_CACHE_TTL)
        return verdict

    # ── Поиск и смена категории ────────────────────────────────────────────
    async def search_category(self, query: str) -> CategorySearch:
        """Найти категорию Twitch по названию (нечётко)."""
        variants = category_query_variants(query)
        if not variants:
            return CategorySearch(None, ())
        ranked = rank_candidates(await self._search_hits(variants))
        if len(variants[0][1].replace(" ", "")) < _MIN_FUZZY_QUERY_LENGTH:
            ranked = [item for item in ranked if item.score >= _EXACT_SCORE]
        if not ranked or ranked[0].score < _MATCH_THRESHOLD:
            return CategorySearch(None, tuple(item.category.name for item in ranked)[:_ALTERNATIVES_LIMIT])
        winner = await self._pick_winner(ranked)
        exact = winner.score >= _EXACT_SCORE
        alternatives = (
            ()
            if exact
            else tuple(item.category.name for item in ranked if item is not winner and item.score >= _MATCH_THRESHOLD)[
                :_ALTERNATIVES_LIMIT
            ]
        )
        return CategorySearch(
            CategoryMatch(id=winner.category.id, name=winner.category.name, exact=exact, alternatives=alternatives), ()
        )

    async def _search_hits(self, variants: Sequence[tuple[int, str]]) -> list[CategoryHits]:
        """Поиск по всем вариантам запроса; если ни один латинский вариант ничего не дал — ещё раз
        по самому длинному слову.

        Найденное латинским вариантом оценивается всеми латинскими вариантами (какой бы запрос
        ни сработал), найденное кириллицей — только самим запросом (по альтернативному имени).
        """
        latin = tuple(variant for _, variant in variants if not has_cyrillic(variant))
        pages = await self._search_all(variant for _, variant in variants)
        hits = [
            CategoryHits(tier, (variant,) if has_cyrillic(variant) else latin, _refs(page))
            for (tier, variant), page in zip(variants, pages, strict=True)
        ]
        if not any(page for (_, variant), page in zip(variants, pages, strict=True) if not has_cyrillic(variant)):
            words = _fallback_words(latin)
            hits.extend(CategoryHits(1, latin, _refs(page)) for page in await self._search_all(words))
        return hits

    async def _search_all(self, queries: Iterable[str]) -> list[list[SearchCategoryResult]]:
        return list(
            await asyncio.gather(*(self._twitch.search_categories(query, first=_SEARCH_PAGE_SIZE) for query in queries))
        )

    async def _pick_winner(self, ranked: list[ScoredCategory]) -> ScoredCategory:
        """Лучший кандидат с проверкой живых стримов.

        Twitch даёт стримерам создавать категории с любым названием — в выдаче есть дубликаты
        («Dota», «Apex», «Warzone») с горсткой зрителей. Категория с точным названием и
        «официальным» ID не вызывает сомнений. У остальных смотрим зрителей: точное совпадение
        уступает более старшей категории, только если та обгоняет его в разы; нечёткий лучший
        уступает, только если у него зрителей нет вовсе.
        """
        best = ranked[0]
        best_name = normalize_name(best.category.name)
        if best.score >= _EXACT_SCORE:
            if _id_sort_key(best.category.id) <= (1, _TRUSTED_MAX_ID):
                return best
            rivals = sorted(
                (
                    item
                    for item in ranked[1:]
                    if item.score >= _RIVAL_MIN_SCORE
                    and normalize_name(item.category.name) != best_name
                    and _id_sort_key(item.category.id) < _id_sort_key(best.category.id)
                ),
                key=lambda item: _id_sort_key(item.category.id),
            )[:_RIVALS_LIMIT]
            if not rivals:
                return best
            viewers = await self._live_viewers([best.category.id, *(item.category.id for item in rivals)])
            live = max(rivals, key=lambda item: viewers[item.category.id])
            return (
                live
                if viewers[live.category.id] >= max(viewers[best.category.id] * _RIVAL_DOMINANCE, _RIVAL_MIN_VIEWERS)
                else best
            )

        rivals = [item for item in ranked[1:] if item.score >= best.score - _RIVAL_WINDOW][:_FUZZY_RIVALS_LIMIT]
        if not rivals or (await self._live_viewers([best.category.id]))[best.category.id] > 0:
            return best
        viewers = await self._live_viewers([item.category.id for item in rivals])
        live = max(rivals, key=lambda item: viewers[item.category.id])
        return live if viewers[live.category.id] > 0 else best

    async def _live_viewers(self, category_ids: Sequence[str]) -> dict[str, int]:
        try:
            counts = await asyncio.gather(*(self._twitch.get_top_stream_viewers(id_) for id_ in category_ids))
        except Exception:
            logger.warning("Live viewers check failed, keeping score order", exc_info=True)
            return dict.fromkeys(category_ids, 0)
        return dict(zip(category_ids, counts, strict=True))

    async def search_and_apply(self, streamer: User, query: str) -> ApplyResult:
        """Найти категорию по названию и поставить её на канал."""
        search = await self.search_category(query)
        if search.match is None:
            return ApplyResult(False, _with_hints(f"не нашёл категорию «{query.strip()}» в Twitch", search.hints))
        return await self._apply(streamer, search.match)

    async def apply_current_game(self, streamer: User) -> ApplyResult:
        """Поставить категорию по игре прямо сейчас: Riot (LoL / TFT), затем Steam."""
        if self._riot is not None and streamer.riot is not None and RiotIntegrationService.in_beta(streamer.login_name):
            title = None
            try:
                title = await asyncio.wait_for(self._riot.live_title(streamer.riot), RIOT_BUDGET_S)
            except RiotError as exc:
                logger.warning("Riot live game unavailable on channel %s: %r", streamer.login_name, exc)
            except TimeoutError:
                logger.warning("Riot live game timed out on channel %s", streamer.login_name)
            if title is not None:
                return await self.search_and_apply(streamer, title)
        return await self.apply_steam_game(streamer)

    async def apply_steam_game(self, streamer: User) -> ApplyResult:
        """Поставить категорию по игре, запущенной в привязанном Steam."""
        steam_id = streamer.links.steam_id if streamer.links is not None else None
        if not steam_id:
            return ApplyResult(False, "Steam не привязан — укажите название: !категория <игра>")
        game = await self._steam.get_playing_info(steam_id)
        if game is None:
            return ApplyResult(
                False, "в Steam не вижу запущенной игры — проверьте, что Steam запущен, а профиль показывает игру"
            )
        if await self._is_steam_utility(game):
            return ApplyResult(False, f"в Steam сейчас запущено не игра, а «{game.name}»")
        search = await self.search_category(game.name)
        if search.match is None:
            return ApplyResult(
                False,
                _with_hints(f"в Steam запущено «{game.name}», но в Twitch не нашёл такую категорию", search.hints),
            )
        return await self._apply(streamer, search.match)

    async def _apply(self, streamer: User, match: CategoryMatch) -> ApplyResult:
        try:
            result = await self._twitch.set_channel_game(streamer, match.id)
        except TwitchTokenExpiredError:
            logger.warning("Re-auth required to change category on channel %s", streamer.login_name)
            return ApplyResult(False, _REAUTH_TEXT)
        except (TwitchTokenRefreshError, httpx.HTTPError) as exc:
            logger.warning("Category change failed on channel %s: %r", streamer.login_name, exc)
            return ApplyResult(False, _TWITCH_ERROR_TEXT)
        if result.status != SetChannelGameStatus.SUCCESS:
            logger.warning(
                "Twitch refused category «%s» on channel %s: %s %s",
                match.name,
                streamer.login_name,
                result.status.value,
                result.message,
            )
            return ApplyResult(False, _FAILURE_TEXTS.get(result.status, _TWITCH_ERROR_TEXT))
        logger.info("Category changed to «%s» (%s) on channel %s", match.name, match.id, streamer.login_name)
        return ApplyResult(True, _with_hints(f"Категория изменена: «{match.name}»", match.alternatives))
