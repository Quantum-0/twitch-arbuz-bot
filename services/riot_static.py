"""Справочник названий Riot: русские имена чемпионов, режимы, ранги, ссылки op.gg.

Названия режимов — справочник, а не enum: у Riot десятки временных режимов (KIWI —
это «ARAM: Хаос»), часть кодов отсутствует в официальном gameModes.json. Название
ищется по ``queueId``, затем по ``gameMode``, затем показывается сырой код.
``MatchKind`` — укрупнённый вид режима, нужен только для группировки в статистике
(«играли 4 раза в ранги, ещё в ARAM: Хаос 7 раз»).

Источники данных — docs/riot-api.md, раздел 6.
"""

import asyncio
import functools
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import quote

import httpx

from schemas.riot import RiotLeagueEntry
from services.cache import Cache

logger = logging.getLogger(__name__)

DATA_DRAGON = "https://ddragon.leagueoflegends.com"
DATA_DRAGON_LOCALE = "ru_RU"
STATIC_HTTP_TIMEOUT_S = 5.0
# В памяти процесс живёт час, в Redis — сутки (Data Dragon меняется раз в патч).
STATIC_MEM_TTL_S = 3600
STATIC_REDIS_TTL_S = 24 * 3600
# Неудачная загрузка тоже помнится — иначе каждый вызов платит таймаут.
STATIC_FAIL_TTL_S = 60

OPGG_LOL_URL = "https://op.gg/ru/lol/summoners/{platform}/{riot_id}"
# Слаг платформы в адресе op.gg. Проверен живьём только «ru».
OPGG_PLATFORM_SLUG: dict[str, str] = {
    "br1": "br",
    "eun1": "eune",
    "euw1": "euw",
    "jp1": "jp",
    "kr": "kr",
    "la1": "lan",
    "la2": "las",
    "me1": "me",
    "na1": "na",
    "oc1": "oce",
    "ph2": "ph",
    "ru": "ru",
    "sg2": "sg",
    "th2": "th",
    "tr1": "tr",
    "tw2": "tw",
    "vn2": "vn",
}


class MatchKind(StrEnum):
    """Вид режима для группировки; для вывода пользователям не используется."""

    RANKED = "ranked"
    NORMAL = "normal"
    ARAM = "aram"
    KIWI = "kiwi"  # ARAM: Mayhem
    ARENA = "arena"
    BRAWL = "brawl"
    TFT_RANKED = "tft_ranked"
    TFT_NORMAL = "tft_normal"
    OTHER = "other"


@dataclass(frozen=True)
class QueueInfo:
    """Название режима и его вид.

    ``acc`` — форма для фразы «играли в …», если «в {name}» звучит плохо.
    """

    name: str
    kind: MatchKind
    acc: str | None = None

    @property
    def accusative(self) -> str:
        return self.acc or f"в {self.name}"


# «играли в …» для укрупнённых видов: соло и флекс считаются вместе — «в ранги».
KIND_ACCUSATIVE: dict[MatchKind, str] = {
    MatchKind.RANKED: "в ранги",
    MatchKind.NORMAL: "в обычные игры",
    MatchKind.ARAM: "в ARAM",
    MatchKind.KIWI: "в ARAM: Хаос",
    MatchKind.ARENA: "в Арену",
    MatchKind.BRAWL: "в Brawl",
    MatchKind.TFT_RANKED: "в ранги",
    MatchKind.TFT_NORMAL: "в обычные игры",
}

_BOTS = QueueInfo("Игра с ботами", MatchKind.OTHER, "в игру с ботами")
_CLASH = QueueInfo("Клэш", MatchKind.OTHER)
_NEXUS_BLITZ = QueueInfo("Нексус Блиц", MatchKind.OTHER)
_SWARM = QueueInfo("Рой", MatchKind.OTHER)
_ARENA = QueueInfo("Арена", MatchKind.ARENA)
_TUTORIAL = QueueInfo("Обучение", MatchKind.OTHER)

# Актуальные queueId LoL (static.developer.riotgames.com/docs/lol/queues.json).
LOL_QUEUE_INFO: dict[int, QueueInfo] = {
    0: QueueInfo("Кастомная игра", MatchKind.OTHER, "в кастомку"),
    400: QueueInfo("Обычная (все выборы)", MatchKind.NORMAL),
    420: QueueInfo("Ранговая соло/дуо", MatchKind.RANKED),
    430: QueueInfo("Обычная (слепой выбор)", MatchKind.NORMAL),
    440: QueueInfo("Ранговая флекс", MatchKind.RANKED),
    450: QueueInfo("ARAM", MatchKind.ARAM),
    480: QueueInfo("Свифтоплей", MatchKind.NORMAL),
    490: QueueInfo("Быстрая игра", MatchKind.NORMAL),
    700: _CLASH,
    720: QueueInfo("Клэш ARAM", MatchKind.OTHER),
    830: _BOTS,
    840: _BOTS,
    850: _BOTS,
    870: _BOTS,
    880: _BOTS,
    890: _BOTS,
    1200: _NEXUS_BLITZ,
    1300: _NEXUS_BLITZ,
    1400: QueueInfo("Ultimate Spellbook", MatchKind.OTHER),
    1700: _ARENA,
    1710: _ARENA,
    1810: _SWARM,
    1820: _SWARM,
    1830: _SWARM,
    1840: _SWARM,
    1900: QueueInfo("Pick URF", MatchKind.OTHER),
    2000: _TUTORIAL,
    2010: _TUTORIAL,
    2020: _TUTORIAL,
    2300: QueueInfo("Brawl", MatchKind.BRAWL),
    2400: QueueInfo("ARAM: Хаос", MatchKind.KIWI),
}

# Фолбэк по gameMode — для очередей, которых нет в справочнике (новые режимы).
# ``acc`` обязателен у русских названий: «играли 2 раза в <acc>».
LOL_MODE_INFO: dict[str, QueueInfo] = {
    "ARAM": QueueInfo("ARAM", MatchKind.ARAM),
    "ARENA": _ARENA,
    "ARSR": QueueInfo("Все случайные", MatchKind.OTHER, "во Все случайные"),
    "ASCENSION": QueueInfo("Восхождение", MatchKind.OTHER, "в Восхождение"),
    "BRAWL": QueueInfo("Brawl", MatchKind.BRAWL),
    "CHERRY": _ARENA,
    "CLASSIC": QueueInfo("Классика", MatchKind.OTHER, "в Классику"),
    "DOOMBOTSTEEMO": QueueInfo("Дум-боты", MatchKind.OTHER, "в Дум-боты"),
    "FIRSTBLOOD": QueueInfo("Снежный переполох", MatchKind.OTHER, "в Снежный переполох"),
    "GAMEMODEX": _NEXUS_BLITZ,
    "KIWI": QueueInfo("ARAM: Хаос", MatchKind.KIWI),
    "KINGPORO": QueueInfo("Легенда о Поро-короле", MatchKind.OTHER, "в Легенду о Поро-короле"),
    "NEXUSBLITZ": _NEXUS_BLITZ,
    "ONEFORALL": QueueInfo("Один за всех", MatchKind.OTHER, "в «Один за всех»"),
    "PRACTICETOOL": QueueInfo("Практика", MatchKind.OTHER, "в Практику"),
    "SWARM": _SWARM,
    "SWIFTPLAY": QueueInfo("Свифтоплей", MatchKind.NORMAL, "в Свифтоплей"),
    "TUTORIAL": _TUTORIAL,
    "ULTBOOK": QueueInfo("Ultimate Spellbook", MatchKind.OTHER),
    "URF": QueueInfo("УРФ", MatchKind.OTHER),
}

# Очереди TFT на случай, когда Data Dragon недоступен (сверено 30.11.2026, версия 16.23.1).
TFT_QUEUE_FALLBACK: dict[int, tuple[str, str]] = {
    1090: ("ОБЫЧНАЯ", "NORMAL_TFT"),
    1100: ("РАНГОВАЯ", "RANKED_TFT"),
    1110: ("ОБУЧЕНИЕ", "TUTORIAL_TFT"),
    1130: ("ВА-БАНК", "RANKED_TFT_TURBO"),
    1160: ("ДВОЙНОЙ УДАР", "RANKED_TFT_DOUBLE_UP"),
    1170: ("УЛЫБКА УДАЧИ", "NORMAL_TFT"),
    6000: ("НОВЫЙ ПИР ЗВЕРЕЙ", "LNY24_TFT"),
    6100: ("КОЛИЗЕЙ K.O. БРЮХАЧА", "SET_REVIVAL_TFT"),
    6120: ("ПИНГВИНЬЯ ВЕЧЕРИНКА", "FIVE_YEAR_ANNIVERSARY_TFT"),
    1210: ("СОКРОВИЩЕ БРЮХАЧА CLASSIC", "CHONCC_TREASURE"),
    1220: ("ИСПЫТАНИЯ ТИКТАКЧИКА", "PVE_PUZZLE_TFT"),
    6130: ("ПУТЬ АО ШИНЯ", "PROMETHIUM_TFT"),
}

TIER_RU: dict[str, str] = {
    "IRON": "Железо",
    "BRONZE": "Бронза",
    "SILVER": "Серебро",
    "GOLD": "Золото",
    "PLATINUM": "Платина",
    "EMERALD": "Изумруд",
    "DIAMOND": "Алмаз",
    "MASTER": "Мастер",
    "GRANDMASTER": "Грандмастер",
    "CHALLENGER": "Претендент",
    "UNRANKED": "Без ранга",
}
# Высшие ранги без дивизиона.
APEX_TIERS: frozenset[str] = frozenset({"MASTER", "GRANDMASTER", "CHALLENGER"})
# Цветные ранги «ВА-Банка» (RANKED_TFT_TURBO): ratedTier вместо tier/rank.
TFT_TURBO_TIER_RU: dict[str, str] = {
    "GREY": "Серый",
    "GREEN": "Зелёный",
    "BLUE": "Синий",
    "PURPLE": "Фиолетовый",
    "ORANGE": "Оранжевый",
}
QUEUE_TYPE_RU: dict[str, str] = {
    "RANKED_SOLO_5x5": "Ранговая соло/дуо",
    "RANKED_FLEX_SR": "Ранговая флекс",
    "RANKED_TFT": "Ранговая TFT",
    "RANKED_TFT_TURBO": "ВА-Банк",
    "RANKED_TFT_DOUBLE_UP": "Двойной удар",
}


def lol_queue_info(queue_id: int | None, game_mode: str | None = None) -> QueueInfo:
    """Режим LoL: очередь → код режима → сырой код."""
    if queue_id is not None:
        info = LOL_QUEUE_INFO.get(queue_id)
        if info is not None:
            return info
    if game_mode:
        info = LOL_MODE_INFO.get(game_mode.upper())
        if info is not None:
            return info
    raw = str(queue_id) if queue_id is not None else (game_mode or "?")
    return QueueInfo(f"Режим {raw}", MatchKind.OTHER, f"в режим {raw}")


def tft_queue_info(queue_id: int | None, queue_type: str | None = None, name: str | None = None) -> QueueInfo:
    """Режим TFT по данным Data Dragon (``name`` — название очереди, если оно получено)."""
    kind = tft_queue_kind(queue_type)
    if name:
        return QueueInfo(_prettify(name), kind)
    fallback = TFT_QUEUE_FALLBACK.get(queue_id) if queue_id is not None else None
    if fallback is not None:
        return QueueInfo(_prettify(fallback[0]), tft_queue_kind(fallback[1]))
    raw = str(queue_id) if queue_id is not None else "?"
    return QueueInfo(f"Режим {raw}", kind, f"в режим {raw}")


def tft_queue_kind(queue_type: str | None) -> MatchKind:
    queue_type = (queue_type or "").upper()
    if queue_type.startswith("RANKED"):
        return MatchKind.TFT_RANKED
    if queue_type == "NORMAL_TFT":
        return MatchKind.TFT_NORMAL
    return MatchKind.OTHER


def _prettify(name: str) -> str:
    """Data Dragon отдаёт названия TFT в верхнем регистре: «ВА-БАНК» → «Ва-банк»."""
    words = []
    for word in name.split(" "):
        alphabetic = all(part.isalpha() for part in word.split("-") if part)
        words.append(word.capitalize() if alphabetic and len(word) > 2 and word.isupper() else word)
    return " ".join(words)


def queue_type_ru(queue_type: str | None) -> str:
    return QUEUE_TYPE_RU.get(queue_type or "", queue_type or "Ранг")


def rank_ru(entry: RiotLeagueEntry) -> str:
    """Официальный ранг одной записи лиги: «Золото IV, 86 LP».

    Только то, что вернул Riot, — никаких расчётов MMR/ELO (политика Riot).
    """
    if entry.rated_tier:
        tier = TFT_TURBO_TIER_RU.get(entry.rated_tier.upper(), entry.rated_tier)
        return f"{tier}, {entry.rated_rating if entry.rated_rating is not None else '?'}"
    tier_raw = (entry.tier or "").upper()
    if tier_raw in ("", "NONE"):
        # Плейсменты: запись лиги есть, а лиги у игрока ещё нет.
        return "плейсменты"
    tier = TIER_RU.get(tier_raw, entry.tier or "?")
    rank = (entry.rank or "").upper()
    if tier_raw not in APEX_TIERS and rank and rank != "NONE":
        tier = f"{tier} {entry.rank}"
    if entry.league_points is not None:
        tier = f"{tier}, {entry.league_points} LP"
    series = entry.mini_series
    if series and series.wins is not None and series.target:
        tier = f"{tier} (промо {series.wins}/{series.target})"
    return tier


def winrate(wins: int | None, losses: int | None) -> int | None:
    """Процент побед или ``None``, если матчей нет."""
    wins = wins or 0
    losses = losses or 0
    total = wins + losses
    return round(wins * 100 / total) if total else None


def opgg_lol_url(platform: str | None, game_name: str, tag_line: str) -> str:
    """Профиль LoL на op.gg: https://op.gg/ru/lol/summoners/ru/Eat%20Me%20OwO-MEOW."""
    slug = OPGG_PLATFORM_SLUG.get((platform or "ru").lower(), "ru")
    return OPGG_LOL_URL.format(platform=slug, riot_id=f"{quote(game_name, safe='')}-{quote(tag_line, safe='')}")


class RiotStaticDataService:
    """Имена чемпионов и очередей TFT из Data Dragon (публичные файлы, без ключа).

    Слои кэша: память процесса (час) → Redis (сутки) → сеть. Если Data Dragon
    недоступен, методы возвращают ``None``, и вызывающий код показывает запасной
    вариант (английское имя чемпиона, справочник ``TFT_QUEUE_FALLBACK``). Неудача тоже
    кэшируется (на минуту), а параллельные запросы ждут одну загрузку — иначе каждый
    вызов из чата платил бы таймаут.
    """

    def __init__(self, cache: Cache) -> None:
        self._cache = cache
        self._mem: dict[str, tuple[float, Any]] = {}
        self._inflight: dict[str, asyncio.Task[Any]] = {}

    async def _load(self, name: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
        cached = self._mem.get(name)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        task = self._inflight.get(name)
        if task is None:
            task = asyncio.ensure_future(self._load_uncached(name, fetch))
            self._inflight[name] = task
            task.add_done_callback(functools.partial(self._drop_inflight, name))
            # Отмена одного ждущего не роняет общую загрузку (shield), поэтому её исключение
            # нужно забрать, даже если все ждущие отменятся.
            task.add_done_callback(self._retrieve_outcome)
        return await asyncio.shield(task)

    def _drop_inflight(self, name: str, task: asyncio.Task[Any]) -> None:  # noqa: ARG002
        self._inflight.pop(name, None)

    @staticmethod
    def _retrieve_outcome(task: asyncio.Task[Any]) -> None:
        if not task.cancelled():
            task.exception()

    async def _load_uncached(self, name: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
        redis_name = f"riot:static:{name}"
        value: Any = None
        raw = await self._cache.get_str(redis_name)
        if raw is not None:
            try:
                value = json.loads(raw)
            except ValueError:
                value = None
        if value is None:
            try:
                value = await fetch()
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                logger.warning("Riot static: не удалось загрузить %s", name, exc_info=True)
                self._mem[name] = (time.monotonic() + STATIC_FAIL_TTL_S, None)
                return None
            await self._cache.set_str(redis_name, json.dumps(value, ensure_ascii=False), ttl=STATIC_REDIS_TTL_S)
        self._mem[name] = (time.monotonic() + STATIC_MEM_TTL_S, value)
        return value

    @staticmethod
    async def _get_json(url: str) -> Any:
        async with httpx.AsyncClient() as client:
            response = await client.get(url, timeout=STATIC_HTTP_TIMEOUT_S)
            response.raise_for_status()
            return response.json()

    async def data_dragon_version(self) -> str | None:
        versions = await self._load("version", lambda: self._get_json(f"{DATA_DRAGON}/api/versions.json"))
        return versions[0] if isinstance(versions, list) and versions else None

    async def champion_names(self) -> dict[int, str]:
        """Числовой ID чемпиона → русское название."""
        version = await self.data_dragon_version()
        if not version:
            return {}

        async def fetch() -> dict[str, str]:
            data = await self._get_json(f"{DATA_DRAGON}/cdn/{version}/data/{DATA_DRAGON_LOCALE}/champion.json")
            return {str(item["key"]): str(item["name"]) for item in data["data"].values()}

        raw = await self._load(f"champions:{version}", fetch)
        return {int(key): name for key, name in raw.items()} if isinstance(raw, dict) else {}

    async def champion_name(self, champion_id: int) -> str | None:
        return (await self.champion_names()).get(champion_id)

    async def tft_queues(self) -> dict[int, tuple[str, str]]:
        """ID очереди TFT → (название, queueType) из Data Dragon."""
        version = await self.data_dragon_version()
        if not version:
            return {}
        url = f"{DATA_DRAGON}/cdn/{version}/data/{DATA_DRAGON_LOCALE}/tft-queues.json"

        async def fetch() -> dict[str, tuple[str, str]]:
            data = await self._get_json(url)
            return {str(key): (str(item["name"]), str(item.get("queueType", ""))) for key, item in data["data"].items()}

        raw = await self._load(f"tft-queues:{version}", fetch)
        return {int(key): value for key, value in raw.items()} if isinstance(raw, dict) else {}
