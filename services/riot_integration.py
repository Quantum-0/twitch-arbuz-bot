"""Riot-интеграция: привязка аккаунта, текущая игра и тексты команд (docs/riot.md).

Здесь данные ``RiotService`` превращаются в ответы для чата и панели. Ограничения
политики Riot (docs/riot-api.md, 3.6): ранг только официальный, без расчётов;
текущий матч — только то, что видно на экране загрузки (чемпионы), без рун,
заклинаний, рангов и никнеймов; в TFT — ничего о соперниках; история кастомных игр
публично не показывается.
"""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database.models import RiotAccount, TwitchUserSettings, User
from schemas.riot import (
    RiotAccountRegion,
    RiotActiveShard,
    RiotCurrentGame,
    RiotCurrentGameParticipant,
    RiotLeagueEntry,
    RiotMatch,
    RiotTftMatch,
)
from services.riot import (
    ACCOUNT_SEARCH_HOSTS,
    RiotAuthError,
    RiotError,
    RiotForbiddenError,
    RiotGame,
    RiotNotConfiguredError,
    RiotRateLimitError,
    RiotService,
    RiotUnsupportedGameError,
)
from services.riot_static import (
    KIND_ACCUSATIVE,
    MatchKind,
    QueueInfo,
    RiotStaticDataService,
    lol_queue_info,
    opgg_lol_url,
    queue_type_ru,
    rank_ru,
    tft_queue_info,
)
from utils.misc import plural_ru

logger = logging.getLogger(__name__)

LOL_TITLE = "League of Legends"
TFT_TITLE = "Teamfight Tactics"
# Ответ в чат на любую команду и вопрос, пока VALORANT не поддерживается: personal-ключей
# для него Riot не выдаёт, а данные игрока — только после RSO (docs/riot-api.md, 3.4).
VALORANT_UNSUPPORTED_REPLY = "К сожалению, на данный момент Valorant не поддерживается :с"

# Флаги команд Riot в TwitchUserSettings (сбрасываются при отвязке аккаунта).
RIOT_FLAGS: tuple[str, ...] = (
    "enable_riot_rank",
    "enable_riot_tag",
    "enable_riot_match",
    "enable_riot_recent",
    "enable_riot_mains",
    "enable_riot_last",
    "enable_riot_party",
)

# Окно статистики для «как катки проходят» и лимит матчей в нём. Окно берём с шагом
# в пять минут: иначе секунда в start_time меняет ключ кэша, и список матчей никогда
# не берётся из кэша повторно.
RECENT_WINDOW_SECONDS = 6 * 3600
RECENT_WINDOW_STEP = 300
RECENT_MATCH_LIMIT = 20
# Групп режимов в ответе не больше — Twitch не примет сообщение длиннее 500 символов.
RECENT_MAX_GROUPS = 4
MASTERY_TOP = 5
# «Последняя катка»: список из одного матча живёт меньше стандартного, чтобы законченная
# игра не выдавала предыдущую ещё пять минут.
LAST_GAME_IDS_TTL = 60
LAST_GAME_CANDIDATES = 3
# Значение RIOT_BETA_USERS, открывающее фичу всем.
RIOT_OPEN_TO_ALL = "*"
# Очередь «Кастомная игра»: Riot запрещает показывать историю кастомок публично без
# отдельного согласия игрока; обучение и практика в историю не годятся по той же причине.
LOL_CUSTOM_QUEUE_ID = 0
LOL_PRIVATE_MODES = frozenset({"PRACTICETOOL", "TUTORIAL"})

# Только «Имя#ТЕГ» с явным разделителем: тег — 3–5 латинских букв/цифр. Форму «Имя ТЕГ»
# не принимаем намеренно — «Eat Me OwO» разбилось бы на чужой аккаунт «Eat Me#OwO».
_RE_RIOT_ID = re.compile(r"^(?P<name>[^#]+?)\s*#\s*(?P<tag>[A-Za-z0-9]{3,5})$")
_RE_TAG = re.compile(r"^[A-Za-z0-9]{3,5}$")


@dataclass(frozen=True)
class LinkResult:
    ok: bool
    text: str


@dataclass(frozen=True)
class LiveGame:
    """Текущая игра стримера — только разрешённые политикой данные."""

    game: RiotGame
    info: QueueInfo
    duration: timedelta  # сколько идёт игра; 0 на экране загрузки
    loading: bool  # игра ещё не началась (gameStartTime в будущем)
    me: RiotCurrentGameParticipant
    teammates: tuple[RiotCurrentGameParticipant, ...] = ()
    opponents: tuple[RiotCurrentGameParticipant, ...] = ()


@dataclass
class _Agg:
    """Счётчик матчей одной группы для «как катки проходят»."""

    acc: str  # «в ранги»
    total: int = 0
    wins: int = 0


@dataclass(frozen=True)
class _LastGame:
    started_at: datetime
    text: str


@dataclass(frozen=True)
class _Games:
    """Игры аккаунта, которые бот может спросить: платформа известна и есть ключ."""

    lol: bool
    tft: bool
    # Игра, из-за которой ответить нечем: VALORANT — единственная игра аккаунта и ключа на неё
    # нет («не поддерживается»); LoL/TFT — когда нет ключа ни на одну игру аккаунта.
    blocked: RiotGame | None


def parse_riot_id(text: str) -> tuple[str, str] | None:
    """«Eat Me OwO#MEOW» → («Eat Me OwO», «MEOW»); ``None`` — не Riot ID."""
    match = _RE_RIOT_ID.match(text.strip().lstrip("@"))
    if match is None:
        return None
    name = re.sub(r"\s+", " ", match.group("name")).strip()
    if not 3 <= len(name) <= 16 or not _RE_TAG.fullmatch(match.group("tag")):
        return None
    return name, match.group("tag")


def _clock(seconds: float | None) -> str:
    total = max(0, int(seconds or 0))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def _join_and(items: list[str]) -> str:
    return ", ".join(items[:-1]) + " и " + items[-1] if len(items) > 1 else (items[0] if items else "")


def _failure_text(exc: RiotError) -> str:
    if isinstance(exc, RiotNotConfiguredError | RiotAuthError):
        return "Riot временно не настроен на стороне бота — попробуйте позже."
    if isinstance(exc, RiotRateLimitError):
        return "Riot ограничил запросы, попробуйте через минуту."
    if isinstance(exc, RiotForbiddenError):
        return "Riot не отдал данные для этого аккаунта — попробуйте позже."
    return "Riot не отвечает, попробуйте позже."


def _started_at(timestamp_ms: int | None) -> datetime | None:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC) if timestamp_ms else None


def _is_loading(started: datetime | None) -> bool:
    return started is not None and started > datetime.now(UTC)


def _is_public_lol_match(match: RiotMatch) -> bool:
    """Кастомки, обучение и практику в историю не показываем (политика Riot)."""
    return match.info.queue_id != LOL_CUSTOM_QUEUE_ID and (match.info.game_mode or "").upper() not in LOL_PRIVATE_MODES


async def _reset_flags(db: AsyncSession, user_id: int) -> None:
    """Выключить все команды Riot пользователя (после отвязки или утраты аккаунта)."""
    await db.execute(
        sa.update(TwitchUserSettings)
        .where(TwitchUserSettings.user_id == user_id)
        .values(**dict.fromkeys(RIOT_FLAGS, False))
    )


def _entry_text(entry: RiotLeagueEntry) -> str:
    text = rank_ru(entry)
    if entry.wins is not None and entry.losses is not None:
        text += f" ({entry.wins}W/{entry.losses}L)"
    return text


def lol_rank_text(entries: list[RiotLeagueEntry]) -> str:
    """«соло — Золото IV, 86 LP (34W/49L)»; пусто — ранга нет."""
    solo = next((e for e in entries if e.queue_type == "RANKED_SOLO_5x5"), None)
    flex = next((e for e in entries if e.queue_type == "RANKED_FLEX_SR"), None)
    if solo is not None and flex is not None:
        return f"соло — {_entry_text(solo)}, флекс — {_entry_text(flex)}"
    if solo is not None:
        return _entry_text(solo)
    if flex is not None:
        return f"флекс — {_entry_text(flex)}"
    return ""


def tft_rank_text(entries: list[RiotLeagueEntry]) -> str:
    """«Двойной удар — Золото IV, 0 LP»; для обычной ранговой очередь не подписывается."""
    ranked = [e for e in entries if (e.queue_type or "").startswith("RANKED")]
    if not ranked:
        return ""
    parts = []
    for entry in ranked:
        label = "" if entry.queue_type == "RANKED_TFT" else f"{queue_type_ru(entry.queue_type)} — "
        parts.append(f"{label}{rank_ru(entry)}")
    return ", ".join(parts)


def _wins_text(wins: int, with_them: bool) -> str:
    if wins == 0:
        return ", без побед"
    return f", победили в {wins}" + (" из них" if with_them else "")


def lol_recent_text(matches: list[RiotMatch], puuid: str) -> str:
    """«играли 4 раза в ранги, победили в 3, ещё играли в ARAM: Хаос 7 раз, победили в 5 из них».

    Группы — в порядке свежести; групп не больше ``RECENT_MAX_GROUPS``, остальные — одной строкой.
    """
    groups: dict[str, _Agg] = {}
    for match in matches:
        if not _is_public_lol_match(match):
            continue
        me = next((p for p in match.info.participants if p.puuid == puuid), None)
        if me is None:
            continue
        info = lol_queue_info(match.info.queue_id, match.info.game_mode)
        key = info.accusative if info.kind is MatchKind.OTHER else KIND_ACCUSATIVE[info.kind]
        agg = groups.setdefault(key, _Agg(key))
        agg.total += 1
        agg.wins += int(bool(me.win))
    ordered = list(groups.values())
    shown, rest = ordered[:RECENT_MAX_GROUPS], ordered[RECENT_MAX_GROUPS:]
    chunks = []
    for index, agg in enumerate(shown):
        count = f"{agg.total} {plural_ru(agg.total, ('раз', 'раза', 'раз'))}"
        if index == 0:
            chunk = f"играли {count} {agg.acc}" + _wins_text(agg.wins, with_them=False)
        else:
            chunk = f"ещё играли {agg.acc} {count}" + _wins_text(agg.wins, with_them=True)
        chunks.append(chunk)
    rest_total = sum(agg.total for agg in rest)
    if rest_total:
        count = f"{rest_total} {plural_ru(rest_total, ('раз', 'раза', 'раз'))}"
        chunks.append(f"и ещё {count} в других режимах" + _wins_text(sum(agg.wins for agg in rest), with_them=False))
    return ", ".join(chunks)


def tft_recent_text(matches: list[RiotTftMatch], puuid: str) -> str:
    """«7 каток, топ-4 в 5»; пусто — каток нет."""
    total = top4 = 0
    for match in matches:
        me = next((p for p in match.info.participants if p.puuid == puuid), None)
        if me is None or me.placement is None:
            continue
        total += 1
        top4 += int(me.placement <= 4)
    if not total:
        return ""
    games = plural_ru(total, ("катка", "катки", "каток"))
    return f"{total} {games}, топ-4 в {top4}" if top4 else f"{total} {games}, без топ-4"


def lol_last_text(match: RiotMatch, puuid: str, champion_names: dict[int, str]) -> _LastGame | None:
    me = next((p for p in match.info.participants if p.puuid == puuid), None)
    started = _started_at(match.info.game_start_timestamp or match.info.game_creation)
    if me is None or started is None or not _is_public_lol_match(match):
        return None
    info = lol_queue_info(match.info.queue_id, match.info.game_mode)
    champion = champion_names.get(me.champion_id or -1)
    head = "победа" if me.win else "поражение"
    parts = [info.name, head]
    # Имя чемпиона — в именительном падеже: склонять названия Riot ненадёжно.
    if champion:
        parts.append(f"чемпион {champion}")
    if me.kills is not None and me.deaths is not None and me.assists is not None:
        parts.append(f"{me.kills}/{me.deaths}/{me.assists}")
    parts.append(_clock(match.info.game_duration))
    return _LastGame(started, "Последняя: " + " — ".join(parts[:2]) + ", " + ", ".join(parts[2:]))


def tft_last_text(match: RiotTftMatch, puuid: str, queue_info: QueueInfo) -> _LastGame | None:
    me = next((p for p in match.info.participants if p.puuid == puuid), None)
    started = _started_at(match.info.game_datetime)
    if me is None or started is None or me.placement is None:
        return None
    return _LastGame(started, f"Последняя: {queue_info.name} — {me.placement}-е место")


class RiotIntegrationService:
    """Привязка Riot-аккаунта и тексты команд. Данные — из ``RiotService`` (кэш в Redis)."""

    def __init__(
        self,
        db_session_factory: Callable[[], AsyncSession],
        riot: RiotService,
        static: RiotStaticDataService,
    ) -> None:
        self._db_session_factory = db_session_factory
        self._riot = riot
        self._static = static

    @staticmethod
    def in_beta(login: str) -> bool:
        """Закрытая бета: на personal-ключе публичное использование запрещено.

        ``RIOT_BETA_USERS=*`` — фича открыта всем (после получения production-ключа).
        """
        users = settings.riot.beta_user_logins
        return RIOT_OPEN_TO_ALL in users or login.lower() in users

    @staticmethod
    async def _safe(request: Awaitable[Any]) -> Any:
        """Запрос, чей сбой не должен ломать общий ответ (один матч из списка)."""
        try:
            return await request
        except RiotError as exc:
            logger.debug("Riot request skipped: %r", exc)
            return None

    # ── Игры аккаунта и ключи на них ──────────────────────────────────────────

    async def _games(self, account: RiotAccount) -> _Games:
        """Какие игры аккаунта бот может спросить.

        Ключ у Riot выдаётся на игру (одна заявка — одна игра), поэтому игра без ключа не
        спрашивается: ответ собирается по остальным. Платформы при этом известны все — их
        ищет любой доступный ключ, так что ключ, заданный позже, подхватывается без перепривязки.
        """
        lol = account.lol_platform is not None
        tft = account.tft_platform is not None
        if lol and not await self._riot.is_configured(RiotGame.LOL):
            lol = False
        if tft and not await self._riot.is_configured(RiotGame.TFT):
            tft = False
        blocked = None
        if not (lol or tft):
            if account.lol_platform is not None:
                blocked = RiotGame.LOL
            elif account.tft_platform is not None:
                blocked = RiotGame.TFT
            elif account.val_shard is not None and not await self._riot.is_configured(RiotGame.VAL):
                # В LoL и TFT аккаунт не играет: из игр Riot остаётся только VALORANT.
                blocked = RiotGame.VAL
        return _Games(lol, tft, blocked)

    @staticmethod
    def _require_supported(games: _Games) -> None:
        """VALORANT без ключа не поддерживается — выполнить команду или вопрос нечем."""
        if games.blocked is RiotGame.VAL:
            raise RiotUnsupportedGameError(RiotGame.VAL)

    @classmethod
    def _require_configured(cls, games: _Games) -> None:
        """Для команд, которым без ключа нечего показать: нужен ключ хотя бы на одну игру."""
        cls._require_supported(games)
        if games.blocked is not None:
            raise RiotNotConfiguredError("Нет ключа Riot API ни для одной игры аккаунта")

    # ── Привязка ──────────────────────────────────────────────────────────────

    async def link_by_riot_id(self, db: AsyncSession, user: User, riot_id: str) -> LinkResult:
        """Привязать аккаунт по вручную введённому Riot ID."""
        parsed = parse_riot_id(riot_id)
        if parsed is None:
            return LinkResult(False, "Riot ID выглядит так: «Имя#ТЕГ», например Eat Me OwO#MEOW.")
        try:
            found = await self._riot.find_account_by_riot_id(*parsed)
        except RiotError as exc:
            return LinkResult(False, _failure_text(exc))
        if found is None:
            return LinkResult(False, "Аккаунт не найден. Проверьте имя и тег — как в клиенте игры.")
        account, region = found
        # Кластер, где аккаунт нашёлся, — первый (и обычно единственный) для поиска платформ.
        hosts = (region, *(host for host in ACCOUNT_SEARCH_HOSTS if host != region))
        return await self._link(
            db,
            user,
            puuid=account.puuid,
            game_name=account.game_name,
            tag_line=account.tag_line,
            region=region,
            via="manual",
            lookup_hosts=hosts,
        )

    async def link_from_rso(
        self, db: AsyncSession, user: User, puuid: str, game_name: str | None, tag_line: str | None
    ) -> LinkResult:
        """Привязать аккаунт, подтверждённый входом через Riot Sign On.

        Домашний кластер аккаунта неизвестен (``accounts/me`` отвечает из любого), поэтому
        платформы ищем по всем — начиная с europe.
        """
        return await self._link(
            db,
            user,
            puuid=puuid,
            game_name=game_name,
            tag_line=tag_line,
            region=ACCOUNT_SEARCH_HOSTS[0],
            via="rso",
            lookup_hosts=ACCOUNT_SEARCH_HOSTS,
        )

    async def _link(
        self,
        db: AsyncSession,
        user: User,
        *,
        puuid: str,
        game_name: str | None,
        tag_line: str | None,
        region: str,
        via: str,
        lookup_hosts: Sequence[str],
    ) -> LinkResult:
        user_id = user.id
        owner = await db.scalar(sa.select(RiotAccount).where(RiotAccount.puuid == puuid))
        if owner is not None and owner.user_id != user_id:
            if via != "rso" or owner.linked_via != "manual":
                return LinkResult(False, "Этот Riot-аккаунт уже привязан к другому каналу.")
            # Вход через Riot подтверждает настоящего владельца: ручная привязка другого
            # пользователя (в бете ручной ввод разрешён) заняла чужой Riot ID — она уступает.
            logger.warning("Riot: RSO-владелец забирает аккаунт у ручной привязки user_id=%s", owner.user_id)
            await self._release(db, owner)

        # Платформы — по возможности: у ключа может не быть доступа к игре (заявка на игру
        # своя), аккаунт мог не играть в игру. Ошибкой считаем только «упало всё сразу».
        results = await asyncio.gather(
            self._riot.get_account_region(puuid, RiotGame.LOL, hosts=lookup_hosts),
            self._riot.get_account_region(puuid, RiotGame.TFT, hosts=lookup_hosts),
            self._riot.get_active_shard(puuid, "val", hosts=lookup_hosts),
            return_exceptions=True,
        )
        errors = [item for item in results if isinstance(item, RiotError)]
        if len(errors) == len(results):
            return LinkResult(False, _failure_text(errors[0]))
        for exc in errors:
            logger.warning("Riot: платформа не определена при привязке: %r", exc)
        lol = results[0] if isinstance(results[0], RiotAccountRegion) else None
        tft = results[1] if isinstance(results[1], RiotAccountRegion) else None
        val = results[2] if isinstance(results[2], RiotActiveShard) else None

        row = await db.get(RiotAccount, user_id)
        if row is None:
            row = RiotAccount(user_id=user_id)
            db.add(row)
        row.puuid = puuid
        row.game_name = game_name
        row.tag_line = tag_line
        row.region = region
        row.lol_platform = lol.region if lol else None
        row.tft_platform = tft.region if tft else None
        row.val_shard = val.active_shard if val else None
        row.linked_via = via
        try:
            await db.commit()
        except IntegrityError:
            # Гонка двух запросов на привязку. После rollback объекты сессии просрочены —
            # читать их синхронно нельзя, ходим в базу новым запросом по сохранённому id.
            await db.rollback()
            row = await db.get(RiotAccount, user_id)
            if row is not None and row.puuid == puuid:
                return LinkResult(True, f"Riot-аккаунт {row.riot_id} уже привязан.")
            if row is not None:
                return LinkResult(False, "Вы уже привязали другой Riot-аккаунт. Сначала отвяжите его.")
            return LinkResult(False, "Этот Riot-аккаунт уже привязан к другому каналу.")
        await db.refresh(row)
        logger.info("Riot linked: user_id=%s via=%s lol=%s tft=%s", user_id, via, row.lol_platform, row.tft_platform)
        return LinkResult(True, f"Riot-аккаунт {row.riot_id} привязан.")

    @staticmethod
    async def _release(db: AsyncSession, account: RiotAccount) -> None:
        """Снять чужую привязку (строку и флаги команд этого пользователя)."""
        released_id = account.user_id
        await db.delete(account)
        await _reset_flags(db, released_id)
        await db.flush()

    async def unlink(self, db: AsyncSession, user: User) -> None:
        """Отвязать аккаунт: удалить запись, выключить команды и вычистить кэш Riot.

        Политика Riot — удалять данные игрока по его требованию, поэтому чистится и Redis.
        """
        account = user.riot
        if account is None:
            return
        puuid, game_name, tag_line = account.puuid, account.game_name, account.tag_line
        user_id = user.id
        await db.delete(account)
        await _reset_flags(db, user_id)
        await db.commit()
        # После commit связь не истекает (expire_on_commit=False) и держит удалённую строку.
        await db.refresh(user, attribute_names=["riot"])
        await self._riot.forget_account(puuid, game_name, tag_line)

    async def refresh_riot_id(self, account: RiotAccount) -> RiotAccount:
        """Обновить имя и тег, если игрок их сменил (аккаунт по PUUID кэшируется час)."""
        fresh = None
        for host in (account.region, *(host for host in ACCOUNT_SEARCH_HOSTS if host != account.region)):
            fresh = await self._safe(self._riot.get_account(account.puuid, host))
            if fresh is not None:
                break
        if fresh is None or (fresh.game_name == account.game_name and fresh.tag_line == account.tag_line):
            return account
        account.game_name, account.tag_line = fresh.game_name, fresh.tag_line
        async with self._db_session_factory() as db:
            await db.execute(
                sa.update(RiotAccount)
                .where(RiotAccount.user_id == account.user_id)
                .values(game_name=fresh.game_name, tag_line=fresh.tag_line)
            )
            await db.commit()
        return account

    # ── Текущая игра ──────────────────────────────────────────────────────────

    async def live_game(self, account: RiotAccount) -> LiveGame | None:
        """Игра, идущая прямо сейчас: LoL, затем TFT. ``None`` — не в игре.

        Игры, которые бот спросить не может (нет ключа; одна только VALORANT), — как будто
        нет: «что за игра» ответит по Twitch. Стримера в списке участников находим по PUUID:
        Riot отдаёт всех игроков обеих команд, порядок не гарантирован.
        """
        return await self._live_game(account, await self._games(account))

    async def _live_game(self, account: RiotAccount, games: _Games) -> LiveGame | None:
        lol = account.lol_platform if games.lol else None
        tft = account.tft_platform if games.tft else None
        if lol:
            raw = await self._riot.get_lol_live_game(account.puuid, lol)
            if raw is not None:
                game = self._lol_game(raw, account.puuid)
                if game is not None:
                    return game
        if tft:
            raw = await self._riot.get_tft_live_game(account.puuid, tft)
            if raw is not None:
                game = await self._tft_game(raw, account.puuid)
                if game is not None:
                    return game
        return None

    @staticmethod
    def _participant(raw: RiotCurrentGame, puuid: str) -> RiotCurrentGameParticipant | None:
        return next((p for p in raw.participants if p.puuid == puuid), None)

    @classmethod
    def _lol_game(cls, raw: RiotCurrentGame, puuid: str) -> LiveGame | None:
        me = cls._participant(raw, puuid)
        if me is None or me.team_id is None:
            return None
        return LiveGame(
            game=RiotGame.LOL,
            info=lol_queue_info(raw.game_queue_config_id, raw.game_mode),
            duration=timedelta(seconds=raw.game_length or 0),
            loading=_is_loading(_started_at(raw.game_start_time)),
            me=me,
            teammates=tuple(p for p in raw.participants if p.team_id == me.team_id and p.puuid != puuid and not p.bot),
            opponents=tuple(p for p in raw.participants if p.team_id != me.team_id),
        )

    async def _tft_game(self, raw: RiotCurrentGame, puuid: str) -> LiveGame | None:
        me = self._participant(raw, puuid)
        if me is None:
            return None
        queue_id = raw.game_queue_config_id
        # Название TFT-режима — только по ID очереди (справочник Data Dragon с запасным).
        queues = await self._static.tft_queues()
        name, queue_type = (queues.get(queue_id) if queue_id is not None else None) or (None, None)
        return LiveGame(
            game=RiotGame.TFT,
            info=tft_queue_info(queue_id, queue_type, name),
            duration=timedelta(seconds=raw.game_length or 0),
            loading=_is_loading(_started_at(raw.game_start_time)),
            me=me,
        )

    async def playing_text(self, streamer: User) -> str | None:
        """«Во что играешь»: живая игра Riot или ``None`` (не привязан / вне беты / не в игре)."""
        if streamer.riot is None or not self.in_beta(streamer.login_name):
            return None
        game = await self.live_game(streamer.riot)
        if game is None:
            return None
        return await self._live_text(game, with_title=True)

    async def live_title(self, account: RiotAccount) -> str | None:
        """Название игры для категории Twitch: League of Legends / Teamfight Tactics."""
        game = await self.live_game(account)
        if game is None:
            return None
        return LOL_TITLE if game.game is RiotGame.LOL else TFT_TITLE

    async def linked_teammates(self, puuids: list[str]) -> list[str]:
        """Twitch-логины пользователей, привязавших указанные PUUID (для «кто в пати»)."""
        if not puuids:
            return []
        query = (
            sa.select(User.login_name)
            .join(RiotAccount, RiotAccount.user_id == User.id)
            .where(RiotAccount.puuid.in_(puuids))
        )
        async with self._db_session_factory() as db:
            return list((await db.execute(query)).scalars().all())

    async def party_text(self, account: RiotAccount) -> str | None:
        """«Играем с @a, @b и @c» — только тиммейты, привязанные к боту."""
        games = await self._games(account)
        self._require_configured(games)
        game = await self._live_game(account, games)
        if game is None:
            return "Сейчас не в игре"
        if game.game is RiotGame.TFT:
            # Политика Riot по TFT: о других игроках — ничего.
            return "Сейчас в TFT — там пати не видно"
        if not game.teammates:
            return "Играет без пати"
        logins = await self.linked_teammates([p.puuid for p in game.teammates if p.puuid])
        if not logins:
            return "В пати никого из наших — тиммейты не привязаны к боту"
        return f"Играем с {_join_and(['@' + login for login in logins])}"

    # ── Тексты команд ─────────────────────────────────────────────────────────

    async def rank_text(self, account: RiotAccount) -> str:
        """Официальный ранг LoL и TFT — ровно как у Riot, без расчётов."""
        games = await self._games(account)
        self._require_configured(games)
        lol = tft = ""
        if games.lol and account.lol_platform:
            lol = lol_rank_text(await self._riot.get_lol_league_entries(account.puuid, account.lol_platform))
        if games.tft and account.tft_platform:
            tft = tft_rank_text(await self._riot.get_tft_league_entries(account.puuid, account.tft_platform))
        if lol and tft:
            return f"Ранг: LoL — {lol}; TFT — {tft}"
        if lol:
            return f"Ранг: {lol}"
        if tft:
            return f"Ранг TFT: {tft}"
        return "Ранга нет — в этом сезоне без ранговых игр"

    async def opgg_text(self, account: RiotAccount) -> str:
        """Riot ID и ссылка на профиль op.gg (имя и тег обновляются, если сменились)."""
        # Ссылка собирается без запросов к данным игры, так что хватит и «игра поддерживается».
        self._require_supported(await self._games(account))
        account = await self.refresh_riot_id(account)
        if not account.game_name or not account.tag_line:
            return "У аккаунта нет Riot ID — профиль недоступен"
        if not account.lol_platform:
            # Ссылка ведёт на профиль LoL: для игрока только в TFT она была бы чужой.
            return f"{account.riot_id} — в LoL не играет, профиля на op.gg нет"
        return f"{account.riot_id} — {opgg_lol_url(account.lol_platform, account.game_name, account.tag_line)}"

    async def _champion_names(self, champion_ids: list[int | None]) -> list[str]:
        names = await self._static.champion_names()
        return [names[cid] for cid in champion_ids if cid is not None and cid in names]

    async def _live_text(self, game: LiveGame, with_title: bool) -> str:
        state = "загрузка" if game.loading else f"идёт {_clock(game.duration.total_seconds())}"
        if game.game is RiotGame.TFT:
            # В TFT о соперниках не рассказываем (политика Riot).
            title = TFT_TITLE
            return (
                f"сейчас в {title}: {game.info.name}, {state}" if with_title else f"Сейчас: {game.info.name}, {state}"
            )
        names = await self._static.champion_names()
        me = names.get(game.me.champion_id or -1, "неизвестный чемпион")
        # Имена чемпионов — в именительном падеже: склонять названия Riot ненадёжно.
        if with_title:
            return f"сейчас в {LOL_TITLE}: {game.info.name}, {state}, чемпион — {me}"
        text = f"Сейчас: {game.info.name}, {state}, чемпион — {me}"
        team = [names[p.champion_id] for p in game.teammates if p.champion_id in names]
        if team:
            text += f"; команда: {_join_and(team)}"
        if not game.loading:
            # Соперников показываем только после старта игры (политика Riot).
            enemies = [names[p.champion_id] for p in game.opponents if p.champion_id in names]
            if enemies:
                text += f"; соперники: {_join_and(enemies)}"
        return text

    async def match_text(self, account: RiotAccount) -> str:
        games = await self._games(account)
        self._require_configured(games)
        game = await self._live_game(account, games)
        if game is None:
            return "Сейчас не в игре"
        return await self._live_text(game, with_title=False)

    async def recent_text(self, account: RiotAccount) -> str:
        """Статистика за последние 6 часов по режимам."""
        games = await self._games(account)
        self._require_configured(games)
        since = (int(time.time()) - RECENT_WINDOW_SECONDS) // RECENT_WINDOW_STEP * RECENT_WINDOW_STEP
        lol = tft = ""
        if games.lol and account.lol_platform:
            ids = await self._safe(
                self._riot.get_lol_match_ids(
                    account.puuid, account.lol_platform, count=RECENT_MATCH_LIMIT, start_time=since
                )
            )
            matches = await asyncio.gather(
                *(self._safe(self._riot.get_lol_match(match_id, account.lol_platform)) for match_id in ids or [])
            )
            lol = lol_recent_text([m for m in matches if isinstance(m, RiotMatch)], account.puuid)
        if games.tft and account.tft_platform:
            ids = await self._safe(
                self._riot.get_tft_match_ids(
                    account.puuid, account.tft_platform, count=RECENT_MATCH_LIMIT, start_time=since
                )
            )
            matches = await asyncio.gather(
                *(self._safe(self._riot.get_tft_match(match_id, account.tft_platform)) for match_id in ids or [])
            )
            tft = tft_recent_text([m for m in matches if isinstance(m, RiotTftMatch)], account.puuid)
        if lol and tft:
            return f"Мы {lol}; в TFT — {tft}"
        if lol:
            return f"Мы {lol}"
        if tft:
            return f"Мы играли в TFT — {tft}"
        return "За последние 6 часов каток не было"

    async def mains_text(self, account: RiotAccount) -> str:
        self._require_configured(await self._games(account))
        if not account.lol_platform:
            return "В LoL пока не играли"
        masteries = await self._riot.get_top_masteries(account.puuid, account.lol_platform, count=MASTERY_TOP)
        if not masteries:
            return "Мастерства пока нет"
        names = await self._static.champion_names()
        items = [f"{names[m.champion_id]} ({m.champion_level})" for m in masteries if m.champion_id in names]
        return f"Мейны: {_join_and(items)}" if items else "Имена чемпионов временно недоступны"

    async def _last_lol(self, account: RiotAccount) -> _LastGame | None:
        platform = account.lol_platform
        if platform is None:
            return None
        ids = await self._safe(
            self._riot.get_lol_match_ids(
                account.puuid, platform, count=LAST_GAME_CANDIDATES, cache_ttl=LAST_GAME_IDS_TTL
            )
        )
        for match_id in ids or []:
            match = await self._safe(self._riot.get_lol_match(match_id, platform))
            if not isinstance(match, RiotMatch):
                continue
            last = lol_last_text(match, account.puuid, await self._static.champion_names())
            if last is not None:
                return last
        return None

    async def _last_tft(self, account: RiotAccount) -> _LastGame | None:
        platform = account.tft_platform
        if platform is None:
            return None
        ids = await self._safe(
            self._riot.get_tft_match_ids(
                account.puuid, platform, count=LAST_GAME_CANDIDATES, cache_ttl=LAST_GAME_IDS_TTL
            )
        )
        queues = await self._static.tft_queues()
        for match_id in ids or []:
            match = await self._safe(self._riot.get_tft_match(match_id, platform))
            if not isinstance(match, RiotTftMatch):
                continue
            queue_id = match.info.queue_id
            name, queue_type = (queues.get(queue_id) if queue_id is not None else None) or (None, None)
            last = tft_last_text(match, account.puuid, tft_queue_info(queue_id, queue_type, name))
            if last is not None:
                return last
        return None

    async def last_game_text(self, account: RiotAccount) -> str:
        games = await self._games(account)
        self._require_configured(games)
        candidates: list[_LastGame] = []
        if games.lol:
            last = await self._last_lol(account)
            if last is not None:
                candidates.append(last)
        if games.tft:
            last = await self._last_tft(account)
            if last is not None:
                candidates.append(last)
        if not candidates:
            return "Каток пока не было"
        return max(candidates, key=lambda item: item.started_at).text
