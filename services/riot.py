"""Riot Games API: единая точка запросов, кэш в Redis и лимитер.

Что здесь происходит:
- все запросы идут через ``RiotService._request`` — авторизация, лимитер, кэш,
  обработка ошибок и повторов;
- кэш и отрицательный кэш (404/403) лежат в Redis и именуются по отпечатку ключа,
  поэтому смена ключа на лету не наследует старые ответы;
- ключ читается перед каждым запросом: сначала заданный вручную (карточка /admin,
  хранится в Redis в зашифрованном виде, с копией в памяти процесса), иначе из
  окружения ``RIOT_*``;
- ``RiotRateLimiter`` — скользящие окна на хост (лимиты у Riot считаются на регион),
  лимиты подстраиваются под заголовок ``X-App-Rate-Limit`` самого ключа;
- отклонённый ключ (401, а также 403 — так Riot отвечает на истёкший development-ключ)
  ставит пятиминутную паузу для пары «ключ, игра», чтобы не долбить Riot.

Ключ передаётся только заголовком ``X-Riot-Token``: URL исходящих запросов попадает
в трейсы вместе с query, заголовки — нет. Справочник API и политики — docs/riot-api.md.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from collections import deque
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
from cryptography.fernet import InvalidToken
from pydantic import BaseModel, SecretStr, TypeAdapter, ValidationError

from config import settings
from schemas.riot import (
    RiotAccount,
    RiotAccountRegion,
    RiotActiveShard,
    RiotChampionMastery,
    RiotChampionRotations,
    RiotCurrentGame,
    RiotLeagueEntry,
    RiotMatch,
    RiotPlatformStatus,
    RiotSummoner,
    RiotTftMatch,
    RiotValorantContent,
    RiotValorantMatch,
    RiotValorantMatchlist,
)
from services.cache import Cache
from utils.cryptography import decrypt_value, encrypt_value
from utils.misc import mask_secret

logger = logging.getLogger(__name__)

RIOT_API_BASE = "https://{host}.api.riotgames.com"
# Кластеры, по которым ищется аккаунт по Riot ID (порядок = частота для нашей аудитории).
ACCOUNT_SEARCH_HOSTS: tuple[str, ...] = ("europe", "americas", "asia", "sea")
# Платформа → региональный хост для match-v5 / tft-match-v1 (docs/riot-api.md, 4.1).
REGION_BY_PLATFORM: dict[str, str] = {
    "br1": "americas",
    "la1": "americas",
    "la2": "americas",
    "na1": "americas",
    "eun1": "europe",
    "euw1": "europe",
    "me1": "europe",
    "ru": "europe",
    "tr1": "europe",
    "jp1": "asia",
    "kr": "asia",
    "oc1": "sea",
    "ph2": "sea",
    "sg2": "sea",
    "th2": "sea",
    "tw2": "sea",
    "vn2": "sea",
}
DEFAULT_ACCOUNT_HOST = "europe"

# Таймаут одного запроса: чат ждёт ответ, а повторов два — итого не дольше ~11 с.
HTTP_TIMEOUT_S = 5.0
RETRY_DELAY_S = 0.5
MAX_RETRIES = 1
# Лимитер: доля лимита, которую считаем доступной нам (запас на погрешность окон).
LIMITER_MARGIN = 0.9
# Суммарно больше этого не ждём слоты в окнах — чат должен получить ответ быстро.
MAX_LIMITER_WAIT_S = 10.0
# После отклонённого ключа не ходим в Riot с ним столько секунд (dev-ключ живёт сутки).
AUTH_PAUSE_S = 300
# 403 на стольких разных методах одной группы подряд — отклонён ключ, а не закрыт один метод.
KEY_REJECTED_ENDPOINTS = 2
FORBIDDEN_NEGATIVE_TTL = 3600
# Блокировка хоста после 429 не дольше, даже если Retry-After просит больше.
MAX_429_BLOCK_S = 600.0

RUNTIME_KEY_CACHE = "riot:api_key:override"
RUNTIME_KEY_TTL = 30 * 24 * 3600

# Сроки кэша, секунды. Отрицательный кэш по умолчанию — минута.
TTL_ACCOUNT_BY_RIOT_ID = 24 * 3600
TTL_ACCOUNT_BY_PUUID = 3600
TTL_REGION = 7 * 24 * 3600
TTL_LEAGUE = 300
TTL_LIVE_GAME = 30
TTL_SUMMONER = 3600
TTL_MASTERY = 3600
TTL_MATCH_IDS = 300
TTL_MATCH = 6 * 3600
TTL_STATIC = 24 * 3600
TTL_STATUS = 60
NEGATIVE_TTL_DEFAULT = 60
NEGATIVE_TTL_ACCOUNT = 600
# «Аккаунт в эту игру не играл» — на сутки: повторная привязка не должна снова ходить по кластерам.
NEGATIVE_TTL_PLACEMENT = 24 * 3600

ModelT = TypeVar("ModelT", bound=BaseModel)


class RiotGame(StrEnum):
    LOL = "lol"
    TFT = "tft"
    VAL = "val"


class RiotError(Exception):
    """Базовая ошибка Riot API."""


class RiotNotConfiguredError(RiotError):
    """Ключ не задан ни в окружении, ни вручную."""


class RiotUnsupportedGameError(RiotError):
    """Игра не поддерживается: ключа на неё нет, и это штатное состояние, а не сбой настройки.

    Для LoL и TFT отсутствие ключа — ошибка настройки (``RiotNotConfiguredError``), а для
    VALORANT — норма: personal-ключей для него Riot не выдаёт, данные игрока — только после RSO.
    """

    def __init__(self, game: RiotGame) -> None:
        super().__init__(f"Игра не поддерживается: нет ключа ({game.value})")
        self.game = game


class RiotNotFoundError(RiotError):
    """404: аккаунт, матч или текущая игра не найдены."""


class RiotAuthError(RiotError):
    """401: ключ не принят."""


class RiotForbiddenError(RiotError):
    """403: метод недоступен этому ключу (или путь не существует)."""


class RiotRateLimitError(RiotError):
    """429: лимит исчерпан, ждать дольше допустимого."""


class RiotUnavailableError(RiotError):
    """5xx, сеть или неожиданный формат ответа."""


class RiotBadRequestError(RiotError):
    """400: неверные параметры запроса."""


# Какая ошибка поднимается при повторном чтении отрицательного кэша.
_ERROR_CLASSES: dict[str, type[RiotError]] = {
    RiotNotFoundError.__name__: RiotNotFoundError,
    RiotAuthError.__name__: RiotAuthError,
    RiotForbiddenError.__name__: RiotForbiddenError,
    RiotBadRequestError.__name__: RiotBadRequestError,
}


def region_for_platform(platform: str) -> str:
    """Региональный хост для платформы; неизвестная платформа — europe."""
    return REGION_BY_PLATFORM.get(platform.lower(), "europe")


_RE_NUMBER = re.compile(r"[0-9]{1,9}")


def _parse_rate_buckets(header: str | None) -> list[tuple[int, int]]:
    """«5:120,1:1» → [(5, 120), (1, 1)]; мусор игнорируется (isdigit верен и для «²»)."""
    buckets: list[tuple[int, int]] = []
    for part in (header or "").split(","):
        count, _, window = part.strip().partition(":")
        if _RE_NUMBER.fullmatch(count) and _RE_NUMBER.fullmatch(window) and int(window) > 0:
            buckets.append((int(count), int(window)))
    return buckets


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("retry-after", "")
    try:
        return max(0.0, float(value))
    except ValueError:
        return 1.0


def _error_message(response: httpx.Response) -> str:
    """Сообщение об ошибке из любого из двух форматов тела (docs/riot-api.md, 4.4)."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(body, dict):
        status = body.get("status")
        if isinstance(status, dict) and status.get("message"):
            return str(status["message"])
        if body.get("message"):
            return str(body["message"])
    return ""


def _sorted_specs(specs: tuple[tuple[int, int], ...]) -> tuple[tuple[int, int], ...]:
    """Лимиты по возрастанию окна: порядок в заголовке Riot не должен влиять на сравнение."""
    return tuple(sorted(specs, key=lambda spec: spec[1]))


class _Window:
    """Скользящее окно: не более ``limit`` запросов за ``seconds``."""

    __slots__ = ("entries", "limit", "seconds")

    def __init__(self, limit: int, seconds: int) -> None:
        self.entries: deque[float] = deque()
        self.limit = max(1, limit)
        self.seconds = seconds

    def prune(self, now: float) -> None:
        while self.entries and self.entries[0] <= now - self.seconds:
            self.entries.popleft()

    def wait_for_slot(self, now: float) -> float:
        self.prune(now)
        if len(self.entries) < self.limit:
            return 0.0
        return self.entries[0] + self.seconds - now


class RiotRateLimiter:
    """Лимитер запросов Riot: скользящие окна на хост, в памяти процесса.

    Лимиты задаются парами «лимит, окно-секунд» как в заголовке ``X-App-Rate-Limit``
    и пересобираются, когда Riot сообщает другие. Лимиты считаются на регион, поэтому
    справочник лимитов и окна — свои у каждого хоста: смена лимитов одного хоста
    (другой ключ на игру, другой тариф) не трогает счётчики остальных. ``sync`` подгоняет
    окна под счётчик ``X-App-Rate-Limit-Count`` — если ключ тратил кто-то ещё, его
    запросы раскладываются равномерно по окну (самые старые освобождаются первыми).
    """

    def __init__(
        self,
        specs: tuple[tuple[int, int], ...] = ((20, 1), (100, 120)),
        margin: float = LIMITER_MARGIN,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._margin = margin
        self._default_specs = _sorted_specs(specs)
        self._specs: dict[str, tuple[tuple[int, int], ...]] = {}
        self._windows: dict[str, dict[int, _Window]] = {}
        self._blocked_until: dict[str, float] = {}

    def _host_windows(self, host: str) -> dict[int, _Window]:
        windows = self._windows.get(host)
        if windows is None:
            specs = self._specs.get(host, self._default_specs)
            windows = {seconds: _Window(int(limit * self._margin), seconds) for limit, seconds in specs}
            self._windows[host] = windows
        return windows

    def _apply_limits(self, host: str, specs: tuple[tuple[int, int], ...]) -> None:
        specs = _sorted_specs(specs)
        if specs and specs != self._specs.get(host, self._default_specs):
            self._specs[host] = specs
            self._windows.pop(host, None)

    def acquire(self, host: str) -> float:
        """Занять слот. Вернуть 0, если слот занят, иначе сколько секунд ждать."""
        now = self._clock()
        wait = max(0.0, self._blocked_until.get(host, 0.0) - now)
        windows = self._host_windows(host)
        for window in windows.values():
            wait = max(wait, window.wait_for_slot(now))
        if wait > 0:
            return wait
        for window in windows.values():
            window.entries.append(now)
        return 0.0

    def sync(self, host: str, app_rate_limit: str | None, app_rate_limit_count: str | None) -> None:
        """Учесть лимиты и счётчики из заголовков ответа Riot."""
        self._apply_limits(host, tuple(_parse_rate_buckets(app_rate_limit)))
        if not app_rate_limit_count:
            return
        now = self._clock()
        windows = self._host_windows(host)
        for count, seconds in _parse_rate_buckets(app_rate_limit_count):
            window = windows.get(seconds)
            if window is None:
                continue
            window.prune(now)
            missing = count - len(window.entries)
            if missing <= 0:
                continue
            spread = [now - seconds * (i + 1) / (missing + 1) for i in range(missing)]
            window.entries = deque(sorted([*window.entries, *spread]))

    def block(self, host: str, seconds: float) -> None:
        """Riot ответил 429: не ходить на хост ``seconds`` секунд."""
        self._blocked_until[host] = max(self._blocked_until.get(host, 0.0), self._clock() + seconds)

    def reset(self) -> None:
        self._specs.clear()
        self._windows.clear()
        self._blocked_until.clear()


@dataclass(frozen=True)
class RiotKeyStatus:
    """Откуда сервис берёт ключ (для карточки /admin). Сам ключ не отдаётся.

    ``rejected`` — чем Riot отклоняет ключ прямо сейчас (пусто, если ключ принимается);
    ``warning`` — последний ответ 403, если он был за последний час.
    """

    source: str  # «override» — задан вручную, «env» — из окружения, «none» — не задан
    masked: str | None
    updated_at: datetime | None = None
    rejected: tuple[str, ...] = ()
    warning: str | None = None


@dataclass(frozen=True)
class RiotKeyCheck:
    """Результат живой проверки ключа."""

    ok: bool
    status: int | None
    message: str | None = None
    app_rate_limit: str | None = None


_MISS = object()


class RiotService:
    """Все запросы к Riot Games API. Возвращает объекты схем ``schemas.riot``.

    Методы, которые могут «не найти» данные (аккаунт, текущая игра, матч), возвращают
    ``None``; список лиги без ранга — пустой список. Остальные ошибки — исключения
    ``RiotError``: вызывающий код решает, что отвечать пользователю.
    """

    def __init__(
        self, cache: Cache, limiter: RiotRateLimiter | None = None, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._cache = cache
        self._clock = clock
        self._limiter = limiter or RiotRateLimiter(clock=clock)
        # «отпечаток ключа:игра» → (до каких пор не ходить после отклонённого ключа, причина; monotonic).
        self._auth_paused: dict[str, tuple[float, str]] = {}
        # Методы, ответившие 403 с последнего успешного ответа, — для распознавания отклонённого ключа.
        self._forbidden_seen: dict[str, set[str]] = {}
        self._last_forbidden: dict[str, tuple[float, str]] = {}
        # Последний прочитанный ручной ключ: если Redis недоступен, берём его, а не .env.
        self._runtime_key_memory: tuple[str, datetime | None] | None = None

    # --- Ключ ---

    @staticmethod
    def _secret(value: SecretStr) -> str:
        return (value.get_secret_value() or "").strip()

    @classmethod
    def _env_key(cls, game: RiotGame | None) -> str | None:
        riot = settings.riot
        per_game = {
            RiotGame.LOL: cls._secret(riot.api_key_lol),
            RiotGame.TFT: cls._secret(riot.api_key_tft),
            RiotGame.VAL: cls._secret(riot.api_key_val),
        }
        common = cls._secret(riot.api_key)
        if game is not None:
            return (per_game[game] or common) or None
        for candidate in RiotGame:
            key = (per_game[candidate] or common) or None
            if key:
                return key
        return None

    async def _runtime_key(self) -> tuple[str, datetime | None] | None:
        try:
            raw = await self._cache.get_str(RUNTIME_KEY_CACHE, no_error=False)
        except Exception:
            # Cache уже залогировал ошибку. По «нет ключа» при недоступном Redis нельзя
            # молча уйти в .env — берём то, что последний раз расшифровали.
            logger.warning("Riot: Redis недоступен, ручной ключ взят из памяти процесса")
            return self._runtime_key_memory
        if not raw:
            self._runtime_key_memory = None
            return None
        try:
            payload = json.loads(raw)
            key = decrypt_value(payload.get("v"))
            updated_at = datetime.fromisoformat(payload["updated_at"]) if payload.get("updated_at") else None
        except (ValueError, KeyError, TypeError, AttributeError, InvalidToken):
            # Сменился FERNET_KEY или запись побилась — тихо возвращаемся к окружению.
            logger.warning("Riot: ручной ключ не читается, используется ключ из окружения")
            self._runtime_key_memory = None
            return None
        self._runtime_key_memory = (key, updated_at) if key else None
        return self._runtime_key_memory

    async def _api_key(self, game: RiotGame | None) -> str | None:
        runtime = await self._runtime_key()
        if runtime is not None:
            return runtime[0]
        return self._env_key(game)

    async def is_configured(self, game: RiotGame | None = None) -> bool:
        return await self._api_key(game) is not None

    def _key_health(self, status: RiotKeyStatus, key: str) -> RiotKeyStatus:
        """Дополнить статус ключа активными паузами и последним 403 (для карточки /admin)."""
        if status.masked is None or key is None:
            return status
        prefix = f"{self._fingerprint(key)}:"
        now = time.monotonic()
        rejected = tuple(
            reason for scope, (until, reason) in self._auth_paused.items() if scope.startswith(prefix) and now < until
        )
        warning = None
        recent = [
            entry for scope, entry in self._last_forbidden.items() if scope.startswith(prefix) and now - entry[0] < 3600
        ]
        if recent:
            stamp, where = max(recent)
            warning = f"Riot отвечал 403 на {where} {max(1, int((now - stamp) // 60))} мин назад"
        return replace(status, rejected=rejected, warning=warning)

    async def key_status(self) -> RiotKeyStatus:
        runtime = await self._runtime_key()
        if runtime is not None:
            key, updated_at = runtime
            return self._key_health(RiotKeyStatus("override", mask_secret(key), updated_at), key)
        env_key = self._env_key(None)
        if env_key:
            return self._key_health(RiotKeyStatus("env", mask_secret(env_key)), env_key)
        return RiotKeyStatus("none", None)

    async def set_runtime_key(self, key: str) -> datetime:
        """Сохранить ручной ключ (зашифрован, 30 дней) и сбросить состояние лимитера."""
        updated_at = datetime.now(UTC)
        payload = json.dumps({"v": encrypt_value(key), "updated_at": updated_at.isoformat()})
        await self._cache.set_str(RUNTIME_KEY_CACHE, payload, ttl=RUNTIME_KEY_TTL, no_error=False)
        self._runtime_key_memory = (key, updated_at)
        self.reset_state()
        return updated_at

    async def clear_runtime_key(self) -> None:
        await self._cache.delete(RUNTIME_KEY_CACHE, no_error=False)
        self._runtime_key_memory = None
        self.reset_state()

    def reset_state(self) -> None:
        """Смена ключа: снять паузы после отклонённого ключа и обнулить окна лимитера."""
        self._auth_paused.clear()
        self._forbidden_seen.clear()
        self._last_forbidden.clear()
        self._limiter.reset()

    @staticmethod
    def _fingerprint(key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()[:12]

    @staticmethod
    def _scope(fingerprint: str, game: RiotGame | None) -> str:
        """Пауза после отклонённого ключа — на пару «ключ, игра»: у production-ключей
        заявка на игру своя, и 403 только для TFT не должен останавливать LoL."""
        return f"{fingerprint}:{game.value if game is not None else 'account'}"

    @staticmethod
    def _game_label(scope: str) -> str:
        """Человекоческое имя группы запросов для сообщений об отклонённом ключе."""
        return {"lol": "LoL", "tft": "TFT", "val": "VALORANT", "account": "аккаунты"}.get(
            scope.rsplit(":", 1)[-1], "Riot"
        )

    @staticmethod
    def _endpoint_id(path: str) -> str:
        """Метод без идентификаторов в хвосте (…/by-summoner/<puuid> → …/by-summoner)."""
        return "/".join(path.split("/")[:6])

    def _pause(self, scope: str, reason: str) -> RiotAuthError:
        self._auth_paused[scope] = (time.monotonic() + AUTH_PAUSE_S, reason)
        logger.warning("Riot: ключ отклонён (%s) — пауза на %s с", reason, AUTH_PAUSE_S)
        return RiotAuthError(reason)

    def _note_forbidden(self, scope: str, host: str, path: str) -> bool:
        """Запомнить 403; ``True`` — по совокупности видно, что отклонён ключ, а не закрыт метод.

        Riot отвечает 403 и на метод, недоступный ключу, и на истёкший development-ключ.
        Один и тот же метод — первое; разные методы подряд (успешный ответ сбрасывает
        счётчик) — второе.
        """
        seen = self._forbidden_seen.setdefault(scope, set())
        seen.add(f"{host}{self._endpoint_id(path)}")
        if len(seen) < KEY_REJECTED_ENDPOINTS:
            return False
        seen.clear()
        return True

    async def verify_api_key(self, key: str) -> RiotKeyCheck:
        """Проверить ключ живым запросом (без кэша и лимитера — ключ ещё не наш).

        Запрос заведомо несуществующего Riot ID: только 404 подтверждает, что ключ принят
        (200 — на случай, если Riot начнёт отвечать пустым аккаунтом). 401/403 — отклонён;
        прочие коды доказательством не считаются (редирект или 400 может дать любой ключ).
        """
        url = RIOT_API_BASE.format(host=DEFAULT_ACCOUNT_HOST) + "/riot/account/v1/accounts/by-riot-id/keycheck0000/0000"
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(url, headers={"X-Riot-Token": key}, timeout=HTTP_TIMEOUT_S)
        except httpx.HTTPError as exc:
            return RiotKeyCheck(False, None, f"Riot недоступен: {exc.__class__.__name__}")
        status = response.status_code
        if status in (401, 403):
            return RiotKeyCheck(False, status, _error_message(response) or "ключ отклонён")
        if status in (200, 404):
            return RiotKeyCheck(True, status, app_rate_limit=response.headers.get("x-app-rate-limit"))
        if status >= 429:
            return RiotKeyCheck(False, status, "Riot временно не отвечает, ключ не сохранён")
        return RiotKeyCheck(False, status, f"Неожиданный ответ Riot ({status}), ключ не сохранён")

    # --- Транспорт ---

    @staticmethod
    def _cache_key(fingerprint: str, name: str) -> str:
        return f"riot:{fingerprint}:{name}"

    async def _cache_get(self, cache_key: str) -> Any:
        """Значение из кэша или ``_MISS``; хранящаяся ошибка поднимается заново."""
        raw = await self._cache.get_str(cache_key)
        if raw is None:
            return _MISS
        try:
            envelope = json.loads(raw)
        except ValueError:
            return _MISS
        if not isinstance(envelope, dict):
            return _MISS
        if "ok" in envelope:
            return envelope["ok"]
        error = envelope.get("error")
        if isinstance(error, dict):
            error_class = _ERROR_CLASSES.get(error.get("kind", ""))
            if error_class is not None:
                raise error_class(error.get("message") or error_class.__doc__ or "Riot API")
        return _MISS

    async def _cache_set(self, cache_key: str, ttl: int, *, ok: Any = _MISS, error: RiotError | None = None) -> None:
        if ttl <= 0:
            return
        if error is not None:
            payload = {"error": {"kind": type(error).__name__, "message": str(error)}}
        else:
            payload = {"ok": ok}
        await self._cache.set_str(cache_key, json.dumps(payload, ensure_ascii=False), ttl=ttl)

    async def _request(
        self,
        game: RiotGame | None,
        host: str,
        path: str,
        *,
        params: dict[str, str | int] | None = None,
        cache_name: str | None = None,
        cache_ttl: int = 0,
        negative_ttl: int | None = None,
        validate: Callable[[Any], Any] | None = None,
        scope_game: RiotGame | None = None,
    ) -> Any:
        """GET ``https://{host}.api.riotgames.com{path}`` с кэшем и лимитером.

        :param cache_name: суффикс ключа кэша (префикс с отпечатком ключа добавляется).
        :param cache_ttl: срок успешного ответа; 0 — не кэшировать.
        :param negative_ttl: срок ошибки 404/403; по умолчанию минута, если ответ кэшируется.
        :param validate: проверка схемы ответа **до** записи в кэш — «кривой» 200 не должен
            держаться в кэше полные TTL.
        :param scope_game: в чьём счёте держать 403 и паузу отклонённого ключа, когда ключ взят
            общий (``game=None``). Запрос про игру X не должен вместе с запросом про игру Y
            «доказывать», что общий ключ отклонён: у ключей заявка на игру своя.
        """
        key = await self._api_key(game)
        if not key:
            if game is RiotGame.VAL:
                # Не «не настроено», а «не поддерживается»: для VALORANT это штатное состояние.
                raise RiotUnsupportedGameError(RiotGame.VAL)
            raise RiotNotConfiguredError("Ключ Riot API не задан")
        fingerprint = self._fingerprint(key)
        cache_key = self._cache_key(fingerprint, cache_name) if cache_name else ""

        if cache_key:
            cached = await self._cache_get(cache_key)
            if cached is not _MISS:
                return cached

        scope = self._scope(fingerprint, scope_game if scope_game is not None else game)
        paused = self._auth_paused.get(scope)
        if paused is not None and time.monotonic() < paused[0]:
            raise RiotAuthError(paused[1])

        response = await self._send(host, path, params, key)
        return await self._process(response, scope, host, path, cache_key, cache_ttl, negative_ttl, validate)

    async def _send(
        self,
        host: str,
        path: str,
        params: dict[str, str | int] | None,
        key: str,
    ) -> httpx.Response:
        """GET с лимитером и повторами; вернувшийся ответ — не 429 и не 5xx.

        Слоты в окнах ждём суммарно не дольше ``MAX_LIMITER_WAIT_S`` — иначе чат не получит
        ответ вовсе. Повторяем один раз: при сетевой ошибке и 5xx — через ``RETRY_DELAY_S``,
        при 429 — через ``Retry-After``, если ждать недолго. На любой 429 хост блокируется:
        Riot просит остановить запросы на время ``Retry-After``, даже если повторять
        мы себе позволить не можем.
        """
        url = RIOT_API_BASE.format(host=host) + path
        deadline = self._clock() + MAX_LIMITER_WAIT_S
        attempt = 0
        while True:
            wait = self._limiter.acquire(host)
            if wait > 0:
                if wait > MAX_LIMITER_WAIT_S or self._clock() + wait > deadline:
                    raise RiotRateLimitError(f"Лимит Riot API исчерпан, ждать {wait:.0f} с")
                await asyncio.sleep(wait)
                continue
            try:
                async with httpx.AsyncClient() as client:
                    response = await client.get(
                        url, params=params, headers={"X-Riot-Token": key}, timeout=HTTP_TIMEOUT_S
                    )
            except httpx.HTTPError as exc:
                if attempt < MAX_RETRIES:
                    attempt += 1
                    await asyncio.sleep(RETRY_DELAY_S)
                    continue
                raise RiotUnavailableError("Riot API недоступен") from exc

            self._limiter.sync(
                host,
                response.headers.get("x-app-rate-limit"),
                response.headers.get("x-app-rate-limit-count"),
            )
            status = response.status_code
            if status == 429:
                retry_after = min(_retry_after(response), MAX_429_BLOCK_S)
                self._limiter.block(host, retry_after)
                if attempt < MAX_RETRIES and retry_after <= MAX_LIMITER_WAIT_S:
                    attempt += 1
                    continue
                raise RiotRateLimitError(f"Лимит Riot API исчерпан, ждать {retry_after:.0f} с")
            if status >= 500:
                if attempt < MAX_RETRIES:
                    attempt += 1
                    await asyncio.sleep(RETRY_DELAY_S)
                    continue
                raise RiotUnavailableError(f"Riot API ответил {status}")
            return response

    async def _process(
        self,
        response: httpx.Response,
        scope: str,
        host: str,
        path: str,
        cache_key: str,
        cache_ttl: int,
        negative_ttl: int | None,
        validate: Callable[[Any], Any] | None,
    ) -> Any:
        """Разобрать ответ 2xx/4xx: вернуть JSON либо поднять ошибку и запомнить её в кэше."""
        status = response.status_code
        if status == 200:
            if not response.content:
                data: Any = {}
            else:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise RiotUnavailableError("Riot API вернул не-JSON") from exc
            if validate is not None:
                validate(data)
            self._forbidden_seen.pop(scope, None)
            await self._cache_set(cache_key, cache_ttl, ok=data)
            return data

        message = _error_message(response)
        error = self._classify_error(status, message, scope, host, path)

        # Отклонённый ключ не кэшируем: пауза и так держит запросы, а при смене ключа
        # она снимается через reset_state(). 403 на один метод кэшируем надолго —
        # метод этому ключу недоступен, долбить Riot бессмысленно.
        if status in (400, 403, 404) and not isinstance(error, RiotAuthError):
            ttl = negative_ttl if negative_ttl is not None else (NEGATIVE_TTL_DEFAULT if cache_ttl else 0)
            if status == 403:
                ttl = max(ttl, FORBIDDEN_NEGATIVE_TTL)
            await self._cache_set(cache_key, ttl, error=error)
        raise error

    def _classify_error(self, status: int, message: str, scope: str, host: str, path: str) -> RiotError:
        """Ошибка по коду ответа; попутно распознаёт отклонённый ключ и ставит паузу."""
        if status == 400:
            return RiotBadRequestError(message or "Неверный запрос")
        if status == 401:
            return self._pause(
                scope, f"Riot отклонил ключ (401, {self._game_label(scope)}): {message or 'ключ не принят'}"
            )
        if status == 403:
            self._last_forbidden[scope] = (time.monotonic(), f"{host} {self._endpoint_id(path)}")
            if self._note_forbidden(scope, host, path):
                reason = message or "Forbidden"
                return self._pause(scope, f"Riot отклоняет ключ (403, {self._game_label(scope)}): {reason}")
            return RiotForbiddenError(message or "Метод недоступен")
        if status == 404:
            return RiotNotFoundError(message or "Не найдено")
        return RiotError(f"Riot API ответил {status}: {message}")

    async def _optional(self, request: Coroutine[Any, Any, Any], model: type[ModelT], what: str) -> ModelT | None:
        """Запрос, для которого 404 — нормальный исход («сущности нет») → ``None``."""
        try:
            data = await request
        except RiotNotFoundError:
            return None
        return self._model(data, model, what)

    @staticmethod
    def _model(data: Any, model: type[ModelT], what: str) -> ModelT:
        try:
            return model.model_validate(data)
        except ValidationError as exc:
            raise RiotUnavailableError(f"Неожиданный формат ответа Riot ({what})") from exc

    @classmethod
    def _models(cls, data: Any, model: type[ModelT], what: str) -> list[ModelT]:
        if not isinstance(data, list):
            raise RiotUnavailableError(f"Неожиданный формат ответа Riot ({what})")
        adapter = TypeAdapter(list[model])  # type: ignore[valid-type]
        try:
            return adapter.validate_python(data)
        except ValidationError as exc:
            raise RiotUnavailableError(f"Неожиданный формат ответа Riot ({what})") from exc

    @staticmethod
    def _string_ids(data: Any) -> list[str]:
        if not isinstance(data, list):
            raise RiotUnavailableError("Неожиданный формат ответа Riot (список матчей)")
        return [item for item in data if isinstance(item, str)]

    def _validator(self, model: type[ModelT], what: str, *, many: bool = False) -> Callable[[Any], Any]:
        """Проверка ответа для ``_request(validate=...)``: ошибка формата → не кэшировать."""
        if many:
            return lambda data: self._models(data, model, what)
        return lambda data: self._model(data, model, what)

    async def forget_account(self, puuid: str, game_name: str | None = None, tag_line: str | None = None) -> int:
        """Удалить из кэша всё, что успели узнать об аккаунте (отвязка; Riot — удалять данные).

        Ключи кэша содержат PUUID или «имя:тег», поэтому чистим по маске — независимо от
        платформы, параметров запроса и отпечатка ключа. Кэш матчей — общие объекты
        (в матче десять игроков), он живёт не дольше ``TTL_MATCH``. Возвращает число
        удалённых ключей.
        """
        patterns = [f"riot:*:*{self._glob_escape(puuid)}*"]
        if game_name and tag_line:
            riot_id = f"{self._glob_escape(game_name.lower())}:{self._glob_escape(tag_line.lower())}"
            patterns.append(f"riot:*:account:riot:{riot_id}:*")
        deleted = 0
        for pattern in patterns:
            deleted += await self._cache.delete_by_pattern(pattern)
        logger.info("Riot: кэш аккаунта очищен, удалено ключей: %s", deleted)
        return deleted

    @staticmethod
    def _glob_escape(value: str) -> str:
        return re.sub(r"([\\*?\[\]])", r"\\\1", value)

    # --- Account (региональный хост) ---

    async def get_account_by_riot_id(self, game_name: str, tag_line: str) -> RiotAccount | None:
        """Аккаунт по «имя#тег»; ищется по всем кластерам, ``None`` — не найден."""
        found = await self.find_account_by_riot_id(game_name, tag_line)
        return found[0] if found else None

    async def find_account_by_riot_id(self, game_name: str, tag_line: str) -> tuple[RiotAccount, str] | None:
        """Аккаунт и кластер, где он нашёлся; ``None`` — аккаунта нет нигде.

        Следующий кластер пробуем только после 404: любая другая ошибка (сеть, 5xx,
        отклонённый ключ) относится ко всему Riot, и долбить остальные кластеры незачем.
        """
        path = f"/riot/account/v1/accounts/by-riot-id/{quote(game_name, safe='')}/{quote(tag_line, safe='')}"
        name = f"account:riot:{game_name.lower()}:{tag_line.lower()}"
        for host in ACCOUNT_SEARCH_HOSTS:
            try:
                data = await self._request(
                    None,
                    host,
                    path,
                    # Хост в ключе: «нет на europe» не должно закрывать остальные кластеры.
                    cache_name=f"{name}:{host}",
                    cache_ttl=TTL_ACCOUNT_BY_RIOT_ID,
                    negative_ttl=NEGATIVE_TTL_ACCOUNT,
                    validate=self._validator(RiotAccount, "account"),
                )
            except RiotNotFoundError:
                continue
            return self._model(data, RiotAccount, "account"), host
        return None

    async def get_account(self, puuid: str, host: str = DEFAULT_ACCOUNT_HOST) -> RiotAccount | None:
        return await self._optional(
            self._request(
                None,
                host,
                f"/riot/account/v1/accounts/by-puuid/{quote(puuid, safe='')}",
                cache_name=f"account:puuid:{host}:{puuid}",
                cache_ttl=TTL_ACCOUNT_BY_PUUID,
                validate=self._validator(RiotAccount, "account"),
            ),
            RiotAccount,
            "account",
        )

    async def _account_placement(
        self,
        kind: str,
        game: str,
        puuid: str,
        hosts: Sequence[str],
        model: type[ModelT],
        scope_game: RiotGame | None = None,
    ) -> ModelT | None:
        """Платформа/шард аккаунта: искать по кластерам ``hosts``, пока не найдётся.

        ``None`` — аккаунт в игру не играл (404 везде). «Нет на этом кластере» кэшируем
        надолго: повторная привязка не должна ходить в Riot по четыре раза за игру.

        Ключ берём любой доступный: платформы нужны все, даже те, на игру которых ключа ещё
        нет — иначе ключ, появившийся позже, потребовал бы перепривязки аккаунта. Счёт 403
        при этом ведём на игру (``scope_game``): 403 на чужой игре не останавливает аккаунтные
        запросы этим же ключом.
        """
        path = {
            "region": f"/riot/account/v1/region/by-game/{game}/by-puuid/{quote(puuid, safe='')}",
            "shard": f"/riot/account/v1/active-shards/by-game/{game}/by-puuid/{quote(puuid, safe='')}",
        }[kind]
        for host in hosts:
            try:
                data = await self._request(
                    None,
                    host,
                    path,
                    cache_name=f"{kind}:{game}:{host}:{puuid}",
                    cache_ttl=TTL_REGION,
                    negative_ttl=NEGATIVE_TTL_PLACEMENT,
                    validate=self._validator(model, kind),
                    scope_game=scope_game,
                )
            except RiotNotFoundError:
                continue
            return self._model(data, model, kind)
        return None

    async def get_account_region(
        self,
        puuid: str,
        game: RiotGame,
        hosts: Sequence[str] = (DEFAULT_ACCOUNT_HOST,),
    ) -> RiotAccountRegion | None:
        """Активная платформа LoL/TFT у аккаунта; ``None`` — аккаунт в игру не играл."""
        region = await self._account_placement("region", game.value, puuid, hosts, RiotAccountRegion, game)
        return region if region is not None and region.region else None

    async def get_active_shard(
        self,
        puuid: str,
        game: str = "val",
        hosts: Sequence[str] = (DEFAULT_ACCOUNT_HOST,),
    ) -> RiotActiveShard | None:
        """Активный шард VALORANT/LoR/2XKO у аккаунта; ``None`` — не играло."""
        scope_game = RiotGame.VAL if game == RiotGame.VAL.value else None
        shard = await self._account_placement("shard", game, puuid, hosts, RiotActiveShard, scope_game)
        return shard if shard is not None and shard.active_shard else None

    # --- LoL ---

    async def get_lol_summoner(self, puuid: str, platform: str) -> RiotSummoner | None:
        return await self._optional(
            self._request(
                RiotGame.LOL,
                platform,
                f"/lol/summoner/v4/summoners/by-puuid/{quote(puuid, safe='')}",
                cache_name=f"lol:summoner:{platform}:{puuid}",
                cache_ttl=TTL_SUMMONER,
                validate=self._validator(RiotSummoner, "lol summoner"),
            ),
            RiotSummoner,
            "lol summoner",
        )

    async def get_lol_league_entries(self, puuid: str, platform: str) -> list[RiotLeagueEntry]:
        """Официальный ранг LoL; без ранга — пустой список."""
        data = await self._request(
            RiotGame.LOL,
            platform,
            f"/lol/league/v4/entries/by-puuid/{quote(puuid, safe='')}",
            cache_name=f"lol:league:{platform}:{puuid}",
            cache_ttl=TTL_LEAGUE,
            validate=self._validator(RiotLeagueEntry, "lol league", many=True),
        )
        return self._models(data, RiotLeagueEntry, "lol league")

    async def get_lol_live_game(self, puuid: str, platform: str) -> RiotCurrentGame | None:
        """Текущая игра LoL или ``None`` («не в игре» кэшируется на те же 30 секунд)."""
        return await self._optional(
            self._request(
                RiotGame.LOL,
                platform,
                f"/lol/spectator/v5/active-games/by-summoner/{quote(puuid, safe='')}",
                cache_name=f"lol:live:{platform}:{puuid}",
                cache_ttl=TTL_LIVE_GAME,
                negative_ttl=TTL_LIVE_GAME,
                validate=self._validator(RiotCurrentGame, "lol live game"),
            ),
            RiotCurrentGame,
            "lol live game",
        )

    async def get_top_masteries(
        self,
        puuid: str,
        platform: str,
        count: int = 5,
    ) -> list[RiotChampionMastery]:
        """Топ чемпионов по очкам мастерства."""
        data = await self._request(
            RiotGame.LOL,
            platform,
            f"/lol/champion-mastery/v4/champion-masteries/by-puuid/{quote(puuid, safe='')}/top",
            params={"count": count},
            cache_name=f"lol:mastery:{platform}:{puuid}:{count}",
            cache_ttl=TTL_MASTERY,
            validate=self._validator(RiotChampionMastery, "lol mastery", many=True),
        )
        return self._models(data, RiotChampionMastery, "lol mastery")

    async def get_lol_match_ids(
        self,
        puuid: str,
        platform: str,
        *,
        count: int = 20,
        start_time: int | None = None,
        end_time: int | None = None,
        queue: int | None = None,
        cache_ttl: int = TTL_MATCH_IDS,
    ) -> list[str]:
        """ID матчей LoL от новых к старым; время — epoch секунды."""
        params: dict[str, str | int] = {"count": min(max(count, 0), 100)}
        if start_time is not None:
            params["startTime"] = start_time
        if end_time is not None:
            params["endTime"] = end_time
        if queue is not None:
            params["queue"] = queue
        name = f"lol:match-ids:{platform}:{puuid}:{count}:{start_time}:{end_time}:{queue}"
        data = await self._request(
            RiotGame.LOL,
            region_for_platform(platform),
            f"/lol/match/v5/matches/by-puuid/{quote(puuid, safe='')}/ids",
            params=params,
            cache_name=name,
            cache_ttl=cache_ttl,
            validate=self._string_ids,
        )
        return self._string_ids(data)

    async def get_lol_match(self, match_id: str, platform: str) -> RiotMatch | None:
        return await self._optional(
            self._request(
                RiotGame.LOL,
                region_for_platform(platform),
                f"/lol/match/v5/matches/{quote(match_id, safe='')}",
                cache_name=f"lol:match:{match_id}",
                cache_ttl=TTL_MATCH,
                validate=self._validator(RiotMatch, "lol match"),
            ),
            RiotMatch,
            "lol match",
        )

    async def get_champion_rotations(self, platform: str = "ru") -> RiotChampionRotations:
        data = await self._request(
            RiotGame.LOL,
            platform,
            "/lol/platform/v3/champion-rotations",
            cache_name=f"lol:rotations:{platform}",
            cache_ttl=TTL_STATIC,
            validate=self._validator(RiotChampionRotations, "champion rotations"),
        )
        return self._model(data, RiotChampionRotations, "champion rotations")

    # --- TFT ---

    async def get_tft_summoner(self, puuid: str, platform: str) -> RiotSummoner | None:
        return await self._optional(
            self._request(
                RiotGame.TFT,
                platform,
                f"/tft/summoner/v1/summoners/by-puuid/{quote(puuid, safe='')}",
                cache_name=f"tft:summoner:{platform}:{puuid}",
                cache_ttl=TTL_SUMMONER,
                validate=self._validator(RiotSummoner, "tft summoner"),
            ),
            RiotSummoner,
            "tft summoner",
        )

    async def get_tft_league_entries(self, puuid: str, platform: str) -> list[RiotLeagueEntry]:
        data = await self._request(
            RiotGame.TFT,
            platform,
            f"/tft/league/v1/by-puuid/{quote(puuid, safe='')}",
            cache_name=f"tft:league:{platform}:{puuid}",
            cache_ttl=TTL_LEAGUE,
            validate=self._validator(RiotLeagueEntry, "tft league", many=True),
        )
        return self._models(data, RiotLeagueEntry, "tft league")

    async def get_tft_live_game(self, puuid: str, platform: str) -> RiotCurrentGame | None:
        return await self._optional(
            self._request(
                RiotGame.TFT,
                platform,
                f"/lol/spectator/tft/v5/active-games/by-puuid/{quote(puuid, safe='')}",
                cache_name=f"tft:live:{platform}:{puuid}",
                cache_ttl=TTL_LIVE_GAME,
                negative_ttl=TTL_LIVE_GAME,
                validate=self._validator(RiotCurrentGame, "tft live game"),
            ),
            RiotCurrentGame,
            "tft live game",
        )

    async def get_tft_match_ids(
        self,
        puuid: str,
        platform: str,
        *,
        count: int = 20,
        start_time: int | None = None,
        end_time: int | None = None,
        cache_ttl: int = TTL_MATCH_IDS,
    ) -> list[str]:
        params: dict[str, str | int] = {"count": min(max(count, 0), 100)}
        if start_time is not None:
            params["startTime"] = start_time
        if end_time is not None:
            params["endTime"] = end_time
        name = f"tft:match-ids:{platform}:{puuid}:{count}:{start_time}:{end_time}"
        data = await self._request(
            RiotGame.TFT,
            region_for_platform(platform),
            f"/tft/match/v1/matches/by-puuid/{quote(puuid, safe='')}/ids",
            params=params,
            cache_name=name,
            cache_ttl=cache_ttl,
            validate=self._string_ids,
        )
        return self._string_ids(data)

    async def get_tft_match(self, match_id: str, platform: str) -> RiotTftMatch | None:
        return await self._optional(
            self._request(
                RiotGame.TFT,
                region_for_platform(platform),
                f"/tft/match/v1/matches/{quote(match_id, safe='')}",
                cache_name=f"tft:match:{match_id}",
                cache_ttl=TTL_MATCH,
                validate=self._validator(RiotTftMatch, "tft match"),
            ),
            RiotTftMatch,
            "tft match",
        )

    # --- Служебное ---

    async def get_platform_status(self, game: RiotGame, platform: str) -> RiotPlatformStatus:
        path = {
            RiotGame.LOL: "/lol/status/v4/platform-data",
            RiotGame.TFT: "/tft/status/v1/platform-data",
            RiotGame.VAL: "/val/status/v1/platform-data",
        }[game]
        data = await self._request(
            game,
            platform,
            path,
            cache_name=f"status:{game.value}:{platform}",
            cache_ttl=TTL_STATUS,
            validate=self._validator(RiotPlatformStatus, "platform status"),
        )
        return self._model(data, RiotPlatformStatus, "platform status")

    # --- VALORANT (заготовки: personal-ключей нет, данные — только после RSO) ---

    async def get_valorant_content(self, platform: str = "eu", locale: str = "ru-RU") -> RiotValorantContent:
        data = await self._request(
            RiotGame.VAL,
            platform,
            "/val/content/v1/contents",
            params={"locale": locale} if locale else None,
            cache_name=f"val:content:{locale}",
            cache_ttl=TTL_STATIC,
            validate=self._validator(RiotValorantContent, "val content"),
        )
        return self._model(data, RiotValorantContent, "val content")

    async def get_valorant_matchlist(self, puuid: str, platform: str) -> RiotValorantMatchlist | None:
        return await self._optional(
            self._request(
                RiotGame.VAL,
                platform,
                f"/val/match/v1/matchlists/by-puuid/{quote(puuid, safe='')}",
                cache_name=f"val:matchlist:{platform}:{puuid}",
                cache_ttl=TTL_MATCH_IDS,
                validate=self._validator(RiotValorantMatchlist, "val matchlist"),
            ),
            RiotValorantMatchlist,
            "val matchlist",
        )

    async def get_valorant_match(self, match_id: str, platform: str) -> RiotValorantMatch | None:
        return await self._optional(
            self._request(
                RiotGame.VAL,
                platform,
                f"/val/match/v1/matches/{quote(match_id, safe='')}",
                cache_name=f"val:match:{match_id}",
                cache_ttl=TTL_STATIC,
                validate=self._validator(RiotValorantMatch, "val match"),
            ),
            RiotValorantMatch,
            "val match",
        )
