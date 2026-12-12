import asyncio
import base64
import enum
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import wraps
from typing import Any, TypeVar, overload
from uuid import UUID

import httpx
import jwt
import redis.asyncio as aioredis
from more_itertools.recipes import batched
from opentelemetry import trace
from twitchAPI.chat import Chat
from twitchAPI.object.api import (
    ChannelFollowersResult,
    CustomReward,
    EventSubSubscription,
    Moderator,
    SearchCategoryResult,
    SendMessageResponse,
    Stream,
    TwitchUser,
    UserActiveExtensions,
)
from twitchAPI.twitch import Twitch as TwitchClient
from twitchAPI.type import (
    AuthScope,
    CustomRewardRedemptionStatus,
    InvalidRefreshTokenException,
    InvalidTokenException,
    MissingScopeException,
    TwitchResourceNotFound,
    UnauthorizedException,
)

from config import bot_scope, settings, user_scope
from container_runtime import get_container
from database.models import User
from schemas.api import StatsType
from services.live_metrics import live_metrics
from services.twitch_token_service import TwitchTokenExpiredError
from utils.enums import REWARD_REDEMPTION_SUB_TYPE
from utils.singleton import singleton

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

_ReturnTypeT = TypeVar("_ReturnTypeT")

# Ошибки twitchAPI, означающие, что user-токен мёртв (отозван, смена пароля,
# отозваны скоупы) и лечится только повторной авторизацией.
_REAUTH_ERRORS = (InvalidRefreshTokenException, InvalidTokenException, MissingScopeException, UnauthorizedException)


def _reauth_on_auth_error(
    func: Callable[..., Awaitable[_ReturnTypeT]],
) -> Callable[..., Awaitable[_ReturnTypeT]]:
    """Конвертировать ошибки авторизации twitchAPI в :class:`TwitchTokenExpiredError`.

    UX «переавторизуйтесь» в роутах построен на ``TwitchTokenExpiredError``
    (``routers/api/user_api.py:_REAUTH_ERROR``, ``routers/api/user/checks.py:REAUTH_PROBLEM``).
    Декоратор применяется к методам, работающим через user-токен: ошибки авторизации
    twitchAPI (401, инвалидация refresh-токена, отсутствие нужного скоупа) приводятся
    к тому же типу, вместо необработанного 500. Прочие исключения проходят насквозь.
    """

    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> _ReturnTypeT:
        try:
            return await func(*args, **kwargs)
        except _REAUTH_ERRORS as exc:
            logger.warning(
                "Twitch отклонил авторизацию в %s (%s), требуется переавторизация",
                func.__name__,
                type(exc).__name__,
            )
            raise TwitchTokenExpiredError("twitch_auth_failed", "Требуется повторная авторизация") from exc

    return wrapper


async def _user_twitch_client(user: User, scope: list[AuthScope] | None = None) -> TwitchClient:
    """Аутентифицировать Twitch-клиент актуальным токеном пользователя.

    Токен берётся у :meth:`TwitchTokenService.get_valid_access_token`: при
    необходимости он обновляется с сохранением в БД. Проверка ``validate=False``
    намеренно пропускает повторную валидацию — токен только что проверен
    токен-сервисом. Отсутствующие токены и безвозвратно невалидный refresh
    приводят к :class:`TwitchTokenExpiredError`, чтобы вызывающий код показал
    просьбу переавторизоваться вместо необработанного 500.
    """
    if not user.access_token or not user.refresh_token:
        raise TwitchTokenExpiredError("no_token", "У пользователя нет токенов Twitch")
    token_service = get_container().twitch_token_service()
    access_token = await token_service.get_valid_access_token(user)
    twitch_user = await TwitchClient(settings.twitch.client_id, settings.twitch.client_secret.get_secret_value())
    await twitch_user.set_user_authentication(
        access_token,
        user_scope if scope is None else scope,
        user.refresh_token,
        validate=False,
    )
    return twitch_user


# Кэш app access token в Redis (client_credentials grant).
# Twitch выдаёт токен на ~8 часов, но мы храним 5 минут для безопасности и
# автоматической инвалидации при перезапуске/смене client_secret.
_APP_TOKEN_REDIS_KEY = "twitch:app_access_token"  # noqa: S105
_APP_TOKEN_TTL = 300

# ── Подписка «на все награды канала» для SSE-канала reward (services/reward_eventsub.py) ──
_EVENTSUB_SUBSCRIPTIONS_URL = "https://api.twitch.tv/helix/eventsub/subscriptions"
# Страховка от бесконечной пагинации (размер страницы выбирает Twitch).
_EVENTSUB_MAX_PAGES = 200

# ── Авто-shoutout: POST /helix/chat/shoutouts напрямую, в обход twitchAPI ────
# twitchAPI на 429 молча засыпает до Ratelimit-Reset и возвращает None, не повторив
# запрос; статус и заголовок Ratelimit-Reset доступны только при прямом вызове.
_SHOUTOUT_URL = "https://api.twitch.tv/helix/chat/shoutouts"
_SHOUTOUT_MODERATOR_ID = "957818216"
_SHOUTOUT_NOT_MODERATOR_MARKERS = (
    "must be a channel moderator",
    "not one of the broadcaster's moderators",
)
_SHOUTOUT_NOT_LIVE_MARKER = "not streaming live"
_SHOUTOUT_REFRESH_TIMEOUT = (
    15  # сек на refresh_used_token после 401 (у либы нет таймаута и есть само-отравляющийся лок)
)
# 429-сообщение о 60-минутном лимите на ту же цель: "The broadcaster exceeded the
# number of Shoutouts they may send the same broadcaster within a given window."
_SHOUTOUT_SAME_TARGET_MARKER = "the same broadcaster"


def _twitch_error_message(resp: httpx.Response) -> str:
    """Текст ошибки Twitch из тела ответа (защищён от не-JSON и не-dict JSON)."""
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:200]
    return str(data.get("message", "")) if isinstance(data, dict) else resp.text[:200]


class ShoutoutStatus(enum.Enum):
    SUCCESS = "success"
    RATE_LIMITED = "rate_limited"  # глобальный кулдаун Twitch (2 мин), reset известен
    SAME_TARGET = "same_target"  # 429 same-broadcaster: цель уже получала shoutout в течение 60 мин
    NOT_MODERATOR = "not_moderator"
    NOT_LIVE = "not_live"
    ERROR = "error"


@dataclass
class ShoutoutResult:
    status: ShoutoutStatus
    retry_at: float | None = None  # RATE_LIMITED: unix-ts сброса кулдауна из Ratelimit-Reset
    message: str = ""  # текст ошибки Twitch (для ERROR и логов)
    http_status: int | None = None


# ── Категория канала: PATCH /helix/channels напрямую, в обход twitchAPI ─────────
# twitchAPI.modify_channel_information требует объявленный скоуп channel:manage:broadcast
# (а токенам наших стримеров хватает уже выданного user:edit:broadcast) и на 429 молча
# засыпает до Ratelimit-Reset — статус ответа нужен вызывающему коду.
_CHANNELS_URL = "https://api.twitch.tv/helix/channels"


class SetChannelGameStatus(enum.Enum):
    SUCCESS = "success"
    INVALID_GAME = "invalid_game"  # 400: Twitch не знает game_id или не даёт его поставить
    REAUTH_REQUIRED = "reauth_required"  # 401: токен стримера недействителен
    RATE_LIMITED = "rate_limited"  # 429
    ERROR = "error"


@dataclass
class SetChannelGameResult:
    status: SetChannelGameStatus
    message: str = ""  # текст ошибки Twitch (для ERROR и логов)
    http_status: int | None = None


def make_ebs_jwt(channel_id: str, user_id: str = "") -> str:
    now = int(time.time())
    payload = {
        "role": "external",
        "user_id": user_id,
        "channel_id": channel_id,
        "iat": now,
        "exp": now + 300,
    }
    return jwt.encode(
        payload,
        base64.b64decode(settings.twitch.extension_secret.get_secret_value()),
        algorithm="HS256",
    )


@singleton
class Twitch:
    _twitch: TwitchClient = None  # type: ignore

    def __init__(self, redis: aioredis.Redis):
        self._redis = redis

    async def _get_app_access_token(self) -> str:
        """App access token (client_credentials grant) с кэшем в Redis (TTL 5 мин).

        Используется для EventSub-подписок stream.online / stream.offline / channel.raid.
        Все эти подписки cost=0 и не требуют user-scopes — достаточно app token.
        """
        cached = await self._redis.get(_APP_TOKEN_REDIS_KEY)
        if cached:
            return cached  # type: ignore[return-value]

        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://id.twitch.tv/oauth2/token",
                params={
                    "client_id": settings.twitch.client_id,
                    "client_secret": settings.twitch.client_secret.get_secret_value(),
                    "grant_type": "client_credentials",
                },
                timeout=10,
            )
            response.raise_for_status()
            token = response.json()["access_token"]

        await self._redis.set(_APP_TOKEN_REDIS_KEY, token, ex=_APP_TOKEN_TTL)
        return token

    async def startup(self):
        """Инициализация ботового клиента Helix.

        Access-токен из env почти всегда протухший (Twitch выдаёт их на часы):
        twitchAPI валидирует его, получает 401 и сам делает refresh по
        ``BOT_REFRESH_TOKEN`` — старый refresh-токен остаётся действительным,
        поэтому цепочка переживает рестарты без персистенции.
        """
        twitch = await TwitchClient(settings.twitch.client_id, settings.twitch.client_secret.get_secret_value())
        await twitch.set_user_authentication(
            settings.twitch.bot_access_token.get_secret_value(),
            bot_scope,
            settings.twitch.bot_refresh_token.get_secret_value(),
        )
        # Live-метрика twitch_api_calls: обёртка над приватным _api_request
        # twitchAPI ловит все вызовы Helix через клиент (они идут через aiohttp
        # мимо httpx-счётчика). Приватный метод — хрупкое место при апгрейде
        # twitchAPI (пин 4.5.x): если метод пропадёт — warning и без счётчика,
        # а не падение стартапа.
        orig_api_request = getattr(twitch, "_api_request", None)
        if orig_api_request is not None:

            async def _counting_api_request(*args: Any, **kwargs: Any) -> Any:
                live_metrics().bump(StatsType.TWITCH_API_CALLS, "helix")
                return await orig_api_request(*args, **kwargs)

            twitch._api_request = _counting_api_request  # type: ignore[method-assign]
        else:
            logger.warning("twitchAPI _api_request not found; twitch_api_calls live-metric disabled")
        self._twitch = twitch

    def get_bot_auth_token(self) -> str | None:
        """Текущий user-токен бот-аккаунта (None — клиент ещё не стартовал)."""
        if self._twitch is None:
            return None
        return self._twitch.get_user_auth_token()

    async def send_chat_message_raw(
        self,
        broadcaster_id: str,
        sender_id: str,
        message: str,
        reply_parent_message_id: str | None = None,
    ):
        async with httpx.AsyncClient() as client:
            payload = {
                "broadcaster_id": broadcaster_id,
                "sender_id": sender_id,
                "message": message,
            }

            if reply_parent_message_id:
                payload["reply_parent_message_id"] = reply_parent_message_id

            resp = await client.post(
                "https://api.twitch.tv/helix/chat/messages",
                headers={
                    "Authorization": f"Bearer {self._twitch.get_app_token()}",
                    "Client-Id": settings.twitch.client_id,
                    "Content-Type": "application/json",
                },
                json=payload,
            )

            if resp.status_code != 200:
                raise Exception(f"Twitch error: {resp.status_code} {resp.text}")

            return resp.json()

    @tracer.start_as_current_span("Twitch: Sending extension chat message")
    async def send_extension_chat_message(
        self,
        broadcaster_id: str,
        text: str,
        user_id: str = "",
    ) -> httpx.Response:
        token = make_ebs_jwt(broadcaster_id, user_id)
        current_span = trace.get_current_span()
        if current_span.is_recording():
            current_span.set_attribute("msg.text", text)
            current_span.set_attribute("msg.broadcaster_id", broadcaster_id)

        async with httpx.AsyncClient() as client:
            return await client.post(
                "https://api.twitch.tv/helix/extensions/chat",
                params={"broadcaster_id": broadcaster_id},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Client-Id": settings.twitch.extension_id,
                    "Content-Type": "application/json",
                },
                json={
                    "text": text[:280],
                    "extension_id": settings.twitch.extension_id,
                    "extension_version": settings.twitch.extension_version,
                },
            )

    async def build_chat_client(self) -> Chat:
        return await Chat(self._twitch)

    @tracer.start_as_current_span("Twitch: Shoutout")
    async def shoutout(self, user: User, shoutout_to: int | str) -> ShoutoutResult:
        """Отправить shoutout от имени стримера (bot-аккаунт как модератор).

        Идёт напрямую через httpx, а не twitchAPI.send_a_shoutout: библиотека на
        429 молча засыпает до Ratelimit-Reset и теряет отправку. Статус ответа и
        заголовок Ratelimit-Reset нужны cooldown-очереди в TwitchEventSubService.
        На 401 twitchAPI обновлял бы токен сам — raw-путь делает refresh_used_token
        и один повторный запрос.
        """
        resp: httpx.Response
        for attempt in (0, 1):
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    _SHOUTOUT_URL,
                    params={
                        "from_broadcaster_id": user.twitch_id,
                        "to_broadcaster_id": str(shoutout_to),
                        "moderator_id": _SHOUTOUT_MODERATOR_ID,
                    },
                    headers={
                        "Authorization": f"Bearer {self._twitch.get_user_auth_token()}",
                        "Client-Id": settings.twitch.client_id,
                    },
                )
            if resp.status_code != 401 or attempt:
                break
            try:
                # refresh_used_token без таймаута, а у twitchAPI его внутренний
                # _user_token_refresh_lock не снимается при ошибке refresh'а — зависший
                # вызов навечно занял бы лок канала в cooldown-очереди. Shield не отменяет
                # возможную ротацию токена (отмена могла бы потерять новый refresh-токен).
                await asyncio.wait_for(
                    asyncio.shield(self._twitch.refresh_used_token()), timeout=_SHOUTOUT_REFRESH_TIMEOUT
                )
            except TimeoutError:
                logger.warning("Shoutout: таймаут обновления bot-токена после 401")
                break
            except Exception:
                logger.warning("Shoutout: не удалось обновить bot-токен после 401", exc_info=True)
                break
        return self._parse_shoutout_response(resp)

    @staticmethod
    def _parse_shoutout_response(resp: httpx.Response) -> ShoutoutResult:
        if resp.status_code == 204:
            return ShoutoutResult(status=ShoutoutStatus.SUCCESS, http_status=204)
        message = _twitch_error_message(resp)
        if resp.status_code == 429:
            # По докам Twitch 429 покрывает оба лимита: глобальный (2 мин, известен
            # Ratelimit-Reset) и на ту же цель (60 мин, тело "... the same broadcaster ...").
            if _SHOUTOUT_SAME_TARGET_MARKER in message:
                return ShoutoutResult(status=ShoutoutStatus.SAME_TARGET, message=message, http_status=429)
            reset = resp.headers.get("Ratelimit-Reset", "")
            retry_at = float(reset) if reset.isdigit() else None
            return ShoutoutResult(status=ShoutoutStatus.RATE_LIMITED, retry_at=retry_at, http_status=429)
        if any(marker in message for marker in _SHOUTOUT_NOT_MODERATOR_MARKERS):
            status = ShoutoutStatus.NOT_MODERATOR
        elif _SHOUTOUT_NOT_LIVE_MARKER in message:
            status = ShoutoutStatus.NOT_LIVE
        else:
            status = ShoutoutStatus.ERROR
        return ShoutoutResult(status=status, message=message, http_status=resp.status_code)

    @staticmethod
    @_reauth_on_auth_error
    async def create_reward(
        user,
        reward_title: str,
        reward_cost: int,
        reward_description: str,
        is_user_input_required: bool,
    ) -> CustomReward:
        twitch_user = await _user_twitch_client(user)
        return await twitch_user.create_custom_reward(
            user.twitch_id,
            reward_title,
            reward_cost,
            reward_description,
            is_user_input_required=is_user_input_required,
        )

    @classmethod
    @_reauth_on_auth_error
    async def update_reward(
        cls,
        user: User,
        reward_id: UUID,
        *,
        is_enabled: bool,
        is_user_input_required: bool,
        should_redemptions_skip_request_queue: bool,
        cost: int | None = None,
    ):
        twitch_user = await _user_twitch_client(user)
        rewards = await twitch_user.get_custom_reward(
            user.twitch_id,
            reward_id=str(reward_id),
            only_manageable_rewards=True,
        )
        if len(rewards) == 0:
            raise TwitchResourceNotFound("Reward not found")
        if cost is not None:
            await twitch_user.update_custom_reward(
                broadcaster_id=user.twitch_id,
                reward_id=str(reward_id),
                is_enabled=is_enabled,
                is_user_input_required=is_user_input_required,
                should_redemptions_skip_request_queue=should_redemptions_skip_request_queue,
                cost=cost,
            )
        else:
            await twitch_user.update_custom_reward(
                broadcaster_id=user.twitch_id,
                reward_id=str(reward_id),
                is_enabled=is_enabled,
                is_user_input_required=is_user_input_required,
                should_redemptions_skip_request_queue=should_redemptions_skip_request_queue,
            )

        subs = await twitch_user.get_eventsub_subscriptions(
            user_id=user.twitch_id,
        )
        subs_for_rewards: list[EventSubSubscription] = [
            sub
            for sub in subs.data
            if sub.type == "channel.channel_points_custom_reward_redemption.add"
            and sub.condition.get("broadcaster_user_id") == user.twitch_id
        ]
        memecoins_reward_subscription: EventSubSubscription | None = None
        for sub in subs_for_rewards:
            if sub.condition.get("reward_id") not in {str(reward_id)}:
                continue
            memecoins_reward_subscription = sub

        if memecoins_reward_subscription and memecoins_reward_subscription.status != "enabled":
            await twitch_user.delete_eventsub_subscription(memecoins_reward_subscription.id)
            memecoins_reward_subscription = None

        if not memecoins_reward_subscription:
            await cls.subscribe_reward(user=user, reward_id=reward_id)

    @staticmethod
    @_reauth_on_auth_error
    async def get_reward(user: User, reward_id: UUID | str) -> CustomReward | None:
        """Награда канала пользователя или None, если удалена на стороне Twitch."""
        twitch_user = await _user_twitch_client(user)
        try:
            rewards = await twitch_user.get_custom_reward(
                user.twitch_id,
                reward_id=str(reward_id),
                only_manageable_rewards=True,
            )
        except TwitchResourceNotFound:
            return None
        return rewards[0] if rewards else None

    @staticmethod
    @_reauth_on_auth_error
    async def list_rewards(user: User) -> Sequence[CustomReward]:
        """Все награды канала пользователя, включая созданные вручную в кабинете Twitch
        (only_manageable_rewards=False)."""
        twitch_user = await _user_twitch_client(user)
        return await twitch_user.get_custom_reward(user.twitch_id, only_manageable_rewards=False)

    @staticmethod
    @_reauth_on_auth_error
    async def validate_reward_subscription(
        user: User,
        reward_id: str,
        subscription_id: str | None = None,
    ) -> list[str]:
        twitch_user = await _user_twitch_client(user)
        try:
            rewards = await twitch_user.get_custom_reward(
                user.twitch_id,
                reward_id=reward_id,
                only_manageable_rewards=True,
            )
        except TwitchResourceNotFound:
            # Награда удалена на стороне Twitch: get_custom_reward отвечает 404,
            # а не пустым списком — это ожидаемое состояние «missing» для панели.
            return ["Награда не найдена"]
        if len(rewards) == 0:
            return ["Награда не найдена"]

        problems = []
        if not rewards[0].is_enabled:
            problems.append("Награда отключена")
        if not rewards[0].is_user_input_required:
            problems.append("Ввод имени пользователя отключён")
        if rewards[0].should_redemptions_skip_request_queue:
            problems.append("Включён пропуск очереди на награды")
        if problems:
            return problems

        subs = await twitch_user.get_eventsub_subscriptions(
            user_id=user.twitch_id,
            subscription_id=subscription_id,
        )
        subs_for_rewards: list[EventSubSubscription] = [
            sub
            for sub in subs.data
            if sub.type == "channel.channel_points_custom_reward_redemption.add"
            and sub.condition.get("broadcaster_user_id") == user.twitch_id
        ]
        for sub in subs_for_rewards:
            if sub.condition.get("reward_id") not in {reward_id}:
                continue
            if sub.status == "enabled":
                return []
            return ["Подписка на награду не активна"]
        return ["Подписка на награду не найдена"]

    async def get_streams(
        self, users: Sequence[User] | Sequence[str]
    ) -> dict[User, Stream | None] | dict[str, Stream | None]:
        streams: dict[str, Stream] = {}
        for batch in batched(users, 100):
            streams.update(
                {
                    x.user_login: x
                    async for x in self._twitch.get_streams(
                        user_login=[(user if isinstance(user, str) else user.login_name) for user in batch]
                    )
                }
            )
        return {user: streams.get(user if isinstance(user, str) else user.login_name) for user in users}

    async def search_categories(self, query: str, first: int = 20) -> list[SearchCategoryResult]:
        """Поиск категорий по названию (GET /helix/search/categories) — только первая страница.

        twitchAPI читает выдачу генератором и сам идёт по курсору, поэтому
        останавливаем на ``first``.
        """
        categories: list[SearchCategoryResult] = []
        async for category in self._twitch.search_categories(query, first=first):
            categories.append(category)
            if len(categories) >= first:
                break
        return categories

    async def get_top_stream_viewers(self, game_id: str) -> int:
        """Зрители самого популярного живого стрима категории (0 — живых стримов нет).

        ``first=20``, а не 1: с единицей Twitch для популярных игр периодически отвечает
        пустым списком (проверено на Apex Legends — 8 пустых из 10).
        """
        async for stream in self._twitch.get_streams(game_id=[game_id], first=20):
            return stream.viewer_count
        return 0

    async def set_channel_game(self, user: User, game_id: str) -> SetChannelGameResult:
        """Сменить категорию канала от имени стримера (PATCH /helix/channels).

        ``broadcaster_id`` обязан совпадать с токеном — смена всегда идёт user-токеном
        стримера, даже когда команду вызвал модератор. Идёт напрямую через httpx (см. выше).

        :raises TwitchTokenRefreshError: нет действующего токена стримера.
        """
        if not user.access_token or not user.refresh_token:
            raise TwitchTokenExpiredError("no_token", "У пользователя нет токенов Twitch")
        token = await get_container().twitch_token_service().get_valid_access_token(user)
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.patch(
                _CHANNELS_URL,
                params={"broadcaster_id": user.twitch_id},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Client-Id": settings.twitch.client_id,
                    "Content-Type": "application/json",
                },
                json={"game_id": game_id},
            )
        if resp.status_code == 204:
            return SetChannelGameResult(SetChannelGameStatus.SUCCESS, http_status=204)
        statuses = {
            400: SetChannelGameStatus.INVALID_GAME,
            401: SetChannelGameStatus.REAUTH_REQUIRED,
            429: SetChannelGameStatus.RATE_LIMITED,
        }
        message = _twitch_error_message(resp)
        logger.warning(
            "Twitch PATCH /channels returned %s for channel %s: %s", resp.status_code, user.login_name, message
        )
        status = statuses.get(resp.status_code, SetChannelGameStatus.ERROR)
        return SetChannelGameResult(status, message=message, http_status=resp.status_code)

    @staticmethod
    @_reauth_on_auth_error
    async def delete_reward(user, reward_id: UUID | str):
        twitch_user = await _user_twitch_client(user)
        await twitch_user.delete_custom_reward(user.twitch_id, str(reward_id))

    @staticmethod
    @_reauth_on_auth_error
    async def disable_reward(user, reward_id: UUID | str):
        twitch_user = await _user_twitch_client(user)
        await twitch_user.update_custom_reward(user.twitch_id, str(reward_id), is_enabled=False)

    @staticmethod
    async def fix_reward_autofulfill(user: User, reward_id: UUID | str) -> bool:
        """Выключить у награды «автоматически выполнять», если она включена.

        Вызывается при TwitchResourceNotFound в fulfill/cancel redemption:
        включённый ``should_redemptions_skip_request_queue`` закрывает
        redemption раньше бота, и бот не может ни подтверждать, ни возвращать баллы.

        True — галочка была включена и выключена сейчас (нужно уведомить юзера);
        False — галочка уже выключена (404 — гонка дублей вебхука) или награда
        не найдена/удалена.
        """
        twitch_user = await _user_twitch_client(user)
        try:
            rewards = await twitch_user.get_custom_reward(
                user.twitch_id,
                reward_id=str(reward_id),
                only_manageable_rewards=True,
            )
        except TwitchResourceNotFound:
            return False
        if len(rewards) == 0 or not rewards[0].should_redemptions_skip_request_queue:
            return False
        await twitch_user.update_custom_reward(
            user.twitch_id,
            str(reward_id),
            should_redemptions_skip_request_queue=False,
        )
        return True

    @tracer.start_as_current_span("Twitch: Send warning")
    async def send_warning(
        self,
        user: User,
        warned_user_id: str,
        reason: str = "Нарушение правил площадки Twitch",
    ) -> None:
        current_span = trace.get_current_span()
        if current_span.is_recording():
            current_span.set_attribute("warn.user_id", warned_user_id)
            current_span.set_attribute("warn.reason", reason)
        await self._twitch.warn_chat_user(
            broadcaster_id=user.twitch_id,
            moderator_id="957818216",
            user_id=warned_user_id,
            reason=reason,
        )

    @tracer.start_as_current_span("Twitch: Delete message")
    async def delete_message(self, user: User, message_id: str) -> None:
        current_span = trace.get_current_span()
        if current_span.is_recording():
            current_span.set_attribute("msg.deleted_id", message_id)
        await self._twitch.delete_chat_message(
            broadcaster_id=user.twitch_id,
            moderator_id="957818216",
            message_id=message_id,
        )

    @tracer.start_as_current_span("Twitch: Sending message")
    async def send_chat_message(
        self,
        stream_channel_id: str,
        stream_channel_login: str,
        message: str,
        reply_parent_message_id: str | None = None,
        for_source_only: bool | None = None,
    ) -> SendMessageResponse:
        current_span = trace.get_current_span()
        if current_span.is_recording():
            current_span.set_attribute("msg.text", message)
            current_span.set_attribute("msg.channel", stream_channel_login)

        try:
            return await self.send_chat_message_raw(
                broadcaster_id=stream_channel_id,
                sender_id="957818216",
                message=message,
                reply_parent_message_id=reply_parent_message_id,
            )
        except Exception:
            return await self._twitch.send_chat_message(
                broadcaster_id=stream_channel_id,
                sender_id="957818216",
                message=message,
                reply_parent_message_id=reply_parent_message_id,
                for_source_only=for_source_only,
            )

    async def get_subscriptions(self) -> list[EventSubSubscription]:
        try:
            result = await self._twitch.get_eventsub_subscriptions()
            res = []
            async for item in result:
                res.append(item)
            return res
        except UnauthorizedException:
            # await self._twitch.refresh_used_token() ???
            twitch = await TwitchClient(settings.twitch.client_id, settings.twitch.client_secret.get_secret_value())
            await twitch.set_user_authentication(
                settings.twitch.bot_access_token.get_secret_value(),
                bot_scope,
                settings.twitch.bot_refresh_token.get_secret_value(),
            )
            self._twitch = twitch
            result = await self._twitch.get_eventsub_subscriptions()
        res = []
        async for item in result:
            res.append(item)
        return res

    async def subscribe_chat_messages(self, *users: User) -> AsyncGenerator[tuple[User, bool, dict[str, Any]]]:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://id.twitch.tv/oauth2/token",
                params={
                    "client_id": settings.twitch.client_id,
                    "client_secret": settings.twitch.client_secret.get_secret_value(),
                    "grant_type": "client_credentials",
                },
            )
            app_token = response.json()["access_token"]
            for user in users:
                logger.info(f"Subscribing to messages to channel `{user.login_name}`...")
                response = await client.post(
                    "https://api.twitch.tv/helix/eventsub/subscriptions",
                    headers={
                        "Authorization": "Bearer " + app_token,
                        "Client-Id": settings.twitch.client_id,
                        "Content-Type": "application/json",
                    },
                    json={
                        "type": "channel.chat.message",
                        "version": "1",
                        "condition": {
                            "broadcaster_user_id": str(user.twitch_id),
                            "user_id": "957818216",
                        },
                        "transport": {
                            "method": "webhook",
                            "callback": str(settings.twitch.reward_redemption_webhook) + f"/{user.twitch_id}",
                            "secret": settings.twitch.webhook_secret.get_secret_value(),
                        },
                    },
                )
                if not response.is_success:
                    logger.error(response.json())
                yield user, response.is_success, response.json()

    async def unsubscribe_event_sub(self, sub_id: UUID | str):
        await self._twitch.delete_eventsub_subscription(str(sub_id))

    @staticmethod
    async def subscribe_reward(user: User, reward_id: UUID | str):
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://id.twitch.tv/oauth2/token",
                params={
                    "client_id": settings.twitch.client_id,
                    "client_secret": settings.twitch.client_secret.get_secret_value(),
                    "grant_type": "client_credentials",
                },
            )
            app_token = response.json()["access_token"]
            response = await client.post(
                "https://api.twitch.tv/helix/eventsub/subscriptions",
                headers={
                    "Authorization": "Bearer " + app_token,
                    "Client-Id": settings.twitch.client_id,
                    "Content-Type": "application/json",
                },
                json={
                    "type": "channel.channel_points_custom_reward_redemption.add",
                    "version": "1",
                    "condition": {
                        "broadcaster_user_id": user.twitch_id,
                        "reward_id": str(reward_id),
                    },
                    "transport": {
                        "method": "webhook",
                        "callback": str(settings.twitch.reward_redemption_webhook) + f"/{user.twitch_id}",
                        "secret": settings.twitch.webhook_secret.get_secret_value(),
                    },
                },
            )
            response.raise_for_status()
            return response.json()

    async def subscribe_channel_rewards(self, twitch_id: str) -> str:
        """Подписка «на все награды канала» (без reward_id) — для SSE-канала reward.

        Возвращает id созданной подписки. Конфликт 409 (подписку только что создал
        параллельный запрос) не обрабатывает — прокидается как HTTPStatusError.
        """
        app_token = await self._get_app_access_token()
        async with httpx.AsyncClient() as client:
            response = await client.post(
                _EVENTSUB_SUBSCRIPTIONS_URL,
                headers={
                    "Authorization": "Bearer " + app_token,
                    "Client-Id": settings.twitch.client_id,
                    "Content-Type": "application/json",
                },
                json={
                    "type": REWARD_REDEMPTION_SUB_TYPE,
                    "version": "1",
                    "condition": {"broadcaster_user_id": str(twitch_id)},
                    "transport": {
                        "method": "webhook",
                        "callback": str(settings.twitch.reward_redemption_webhook) + f"/{twitch_id}",
                        "secret": settings.twitch.webhook_secret.get_secret_value(),
                    },
                },
            )
            response.raise_for_status()
            return str(response.json()["data"][0]["id"])

    async def find_channel_reward_subscriptions(self, twitch_id: str | None = None) -> list[dict[str, Any]]:
        """Подписки «на все награды» (без reward_id в условии) — одного канала или все приложения.

        Helix принимает только один фильтр (``type`` / ``status`` / ``user_id`` — иначе 400),
        поэтому для канала фильтруем по ``user_id``: приходят все типы, где канал упомянут
        в условии, и тип проверяем сами. ``twitch_id=None`` — фильтр по ``type``: все подписки
        приложения постранично, для часовой сверки (services/reward_eventsub.py:reconcile).
        Подписки на отдельные награды (TTS, ИИ-стикеры, мемкоины) отсеиваются по условию.
        """
        headers = {
            "Authorization": "Bearer " + await self._get_app_access_token(),
            "Client-Id": settings.twitch.client_id,
        }
        found: list[dict[str, Any]] = []
        after: str | None = None
        async with httpx.AsyncClient() as client:
            for _ in range(_EVENTSUB_MAX_PAGES):
                params: dict[str, str] = (
                    {"type": REWARD_REDEMPTION_SUB_TYPE} if twitch_id is None else {"user_id": str(twitch_id)}
                )
                if after:
                    params["after"] = after
                response = await client.get(_EVENTSUB_SUBSCRIPTIONS_URL, headers=headers, params=params)
                response.raise_for_status()
                body = response.json()
                for sub in body["data"]:
                    condition = sub.get("condition") or {}
                    if sub.get("type") != REWARD_REDEMPTION_SUB_TYPE or "reward_id" in condition:
                        continue
                    if twitch_id is None or condition.get("broadcaster_user_id") == twitch_id:
                        found.append(sub)
                after = (body.get("pagination") or {}).get("cursor") or None
                if not after:
                    break
        return found

    async def subscribe_raid(self, user: User):
        # result = await self._twitch.create_eventsub_subscription(
        #     "channel.raid",
        #     version="1",
        #     condition={
        #         "to_broadcaster_user_id": user.twitch_id,
        #     },
        #     transport={
        #         "method": "webhook",
        #         "callback": str(settings.twitch.reward_redemption_webhook) + f"/{user.twitch_id}",
        #         "secret": settings.twitch.webhook_secret.get_secret_value(),
        #     },
        # )
        # return result
        app_token = await self._get_app_access_token()
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.twitch.tv/helix/eventsub/subscriptions",
                headers={
                    "Authorization": "Bearer " + app_token,
                    "Client-Id": settings.twitch.client_id,
                    "Content-Type": "application/json",
                },
                json={
                    "type": "channel.raid",
                    "version": "1",
                    "condition": {
                        "to_broadcaster_user_id": user.twitch_id,
                    },
                    "transport": {
                        "method": "webhook",
                        "callback": str(settings.twitch.reward_redemption_webhook) + f"/{user.twitch_id}",
                        "secret": settings.twitch.webhook_secret.get_secret_value(),
                    },
                },
            )
            response.raise_for_status()
            return response.json()

    @overload
    async def unsubscribe_raid(self, *, user: User) -> bool | None: ...

    @overload
    async def unsubscribe_raid(self, *, subscription_id: UUID) -> bool | None: ...

    async def unsubscribe_raid(self, *, user: User | None = None, subscription_id: UUID | None = None) -> bool | None:
        if (user is None) == (subscription_id is None):
            raise ValueError("Required exactly one of user or subscription_id")
        if user:
            subscriptions = await self.get_subscriptions()
            for sub in subscriptions:
                if sub.type == "channel.raid" and sub.condition["to_broadcaster_user_id"] == str(user.twitch_id):
                    await self._twitch.delete_eventsub_subscription(subscription_id=sub.id)
                    return True
            return False
        if subscription_id:
            await self._twitch.delete_eventsub_subscription(subscription_id=str(subscription_id))
            return True

        return None

    async def _subscribe_eventsub(
        self,
        user: User,
        sub_type: str,
        version: str,
        condition: dict[str, str],
    ) -> dict:
        """Создать EventSub-подписку (webhook transport, app access token, cost=0 типы)."""
        app_token = await self._get_app_access_token()
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.twitch.tv/helix/eventsub/subscriptions",
                headers={
                    "Authorization": "Bearer " + app_token,
                    "Client-Id": settings.twitch.client_id,
                    "Content-Type": "application/json",
                },
                json={
                    "type": sub_type,
                    "version": version,
                    "condition": condition,
                    "transport": {
                        "method": "webhook",
                        "callback": str(settings.twitch.reward_redemption_webhook) + f"/{user.twitch_id}",
                        "secret": settings.twitch.webhook_secret.get_secret_value(),
                    },
                },
            )
            response.raise_for_status()
            return response.json()

    async def subscribe_follow(self, user: User) -> dict:
        """Подписаться на channel.follow v2 (cost=0, scope: moderator:read:followers)."""
        return await self._subscribe_eventsub(
            user,
            "channel.follow",
            "2",
            {
                "broadcaster_user_id": user.twitch_id,
                "moderator_user_id": user.twitch_id,
            },
        )

    async def subscribe_subscribe(self, user: User) -> dict:
        """Подписаться на channel.subscribe v1 (cost=0, scope: channel:read:subscriptions)."""
        return await self._subscribe_eventsub(
            user,
            "channel.subscribe",
            "1",
            {"broadcaster_user_id": user.twitch_id},
        )

    async def subscribe_subscription_message(self, user: User) -> dict:
        """Подписаться на channel.subscription.message v1 (cost=0, scope: channel:read:subscriptions)."""
        return await self._subscribe_eventsub(
            user,
            "channel.subscription.message",
            "1",
            {"broadcaster_user_id": user.twitch_id},
        )

    async def unsubscribe_by_type(self, user: User, sub_type: str) -> bool:
        """Отписаться от всех подписок заданного типа для пользователя.

        Удаляет ВСЕ совпадающие подписки (Twitch иногда создаёт дубликаты).
        Возвращает True если удалена хотя бы одна.
        """
        subscriptions = await self.get_subscriptions()
        removed = False
        for sub in subscriptions:
            if sub.type != sub_type:
                continue
            cond = sub.condition
            broadcaster_id = cond.get("broadcaster_user_id") or cond.get("to_broadcaster_user_id")
            if broadcaster_id == str(user.twitch_id):
                await self._twitch.delete_eventsub_subscription(subscription_id=sub.id)
                removed = True
        return removed

    async def subscribe_stream_online(self, user: User) -> dict:
        """Подписаться на stream.online EventSub (cost=0, scopes не требуются).

        Использует app access token (client_credentials grant) с кэшем в Redis.
        """
        app_token = await self._get_app_access_token()
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.twitch.tv/helix/eventsub/subscriptions",
                headers={
                    "Authorization": "Bearer " + app_token,
                    "Client-Id": settings.twitch.client_id,
                    "Content-Type": "application/json",
                },
                json={
                    "type": "stream.online",
                    "version": "1",
                    "condition": {
                        "broadcaster_user_id": user.twitch_id,
                    },
                    "transport": {
                        "method": "webhook",
                        "callback": str(settings.twitch.reward_redemption_webhook) + f"/{user.twitch_id}",
                        "secret": settings.twitch.webhook_secret.get_secret_value(),
                    },
                },
            )
            response.raise_for_status()
            return response.json()

    async def subscribe_stream_offline(self, user: User) -> dict:
        """Подписаться на stream.offline EventSub (cost=0, scopes не требуются).

        Использует app access token (client_credentials grant) с кэшем в Redis.
        """
        app_token = await self._get_app_access_token()
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.twitch.tv/helix/eventsub/subscriptions",
                headers={
                    "Authorization": "Bearer " + app_token,
                    "Client-Id": settings.twitch.client_id,
                    "Content-Type": "application/json",
                },
                json={
                    "type": "stream.offline",
                    "version": "1",
                    "condition": {
                        "broadcaster_user_id": user.twitch_id,
                    },
                    "transport": {
                        "method": "webhook",
                        "callback": str(settings.twitch.reward_redemption_webhook) + f"/{user.twitch_id}",
                        "secret": settings.twitch.webhook_secret.get_secret_value(),
                    },
                },
            )
            response.raise_for_status()
            return response.json()

    async def unsubscribe_stream_online(self, user: User) -> bool:
        """Отписаться от stream.online EventSub для конкретного пользователя."""
        subscriptions = await self.get_subscriptions()
        for sub in subscriptions:
            if sub.type == "stream.online" and sub.condition.get("broadcaster_user_id") == str(user.twitch_id):
                await self._twitch.delete_eventsub_subscription(subscription_id=sub.id)
                return True
        return False

    async def unsubscribe_stream_offline(self, user: User) -> bool:
        """Отписаться от stream.offline EventSub для конкретного пользователя."""
        subscriptions = await self.get_subscriptions()
        for sub in subscriptions:
            if sub.type == "stream.offline" and sub.condition.get("broadcaster_user_id") == str(user.twitch_id):
                await self._twitch.delete_eventsub_subscription(subscription_id=sub.id)
                return True
        return False

    @staticmethod
    async def get_user_access_refresh_tokens_by_authorization_code(
        authorization_code: str,
    ) -> tuple[str, str, int] | None:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://id.twitch.tv/oauth2/token",
                data={
                    "client_id": settings.twitch.client_id,
                    "client_secret": settings.twitch.client_secret.get_secret_value(),
                    "code": authorization_code,
                    "grant_type": "authorization_code",
                    "redirect_uri": settings.twitch.login_redirect_url,
                },
            )
            tokens = response.json()
            try:
                access_token = tokens["access_token"]
                refresh_token = tokens["refresh_token"]
                expires_in = tokens.get("expires_in", 0)
                return access_token, refresh_token, expires_in
            except KeyError:
                logger.error("Error getting tokens from Twitch oauth. Resp: %s", tokens)
                return None

    @staticmethod
    async def get_self(access_token, refresh_token) -> TwitchUser:
        twitch_user = await TwitchClient(settings.twitch.client_id, settings.twitch.client_secret.get_secret_value())
        await twitch_user.set_user_authentication(access_token, [], refresh_token)
        return await anext(twitch_user.get_users())

    @tracer.start_as_current_span("Twitch: Get user by login (bot client)")
    async def get_bot_user_by_login(self, login: str) -> TwitchUser | None:
        """Резолв логина Twitch в пользователя (id/login/display_name) от имени бота.

        Используется подсистемой банов: таргет может не быть пользователем сайта,
        поэтому identity достаётся из Helix по логину. None — логин не найден.
        """
        login = login.strip().lstrip("@").lower()
        if not login:
            return None
        async for user in self._twitch.get_users(logins=[login]):
            return user
        return None

    @staticmethod
    @_reauth_on_auth_error
    async def set_bot_moder(user: User) -> None:
        twitch_user = await _user_twitch_client(user, [AuthScope.CHANNEL_MANAGE_MODERATORS, AuthScope.MODERATION_READ])
        mods: AsyncGenerator[Moderator] = twitch_user.get_moderators(user.twitch_id, first=100)
        async for mod in mods:
            if mod.user_id == "957818216":
                return
        # return await twitch_user.get_channel_followers(user.twitch_id, user.twitch_id, first=100)
        await twitch_user.add_channel_moderator(user.twitch_id, "957818216")

    @staticmethod
    @_reauth_on_auth_error
    async def get_followers(user: User) -> ChannelFollowersResult:
        twitch_user = await _user_twitch_client(user, [AuthScope.MODERATOR_READ_FOLLOWERS])
        return await twitch_user.get_channel_followers(user.twitch_id, user.twitch_id, first=100)
        # TODO: load all via pagination

    async def get_followers_count(self, user: User) -> int:
        return (await self._twitch.get_channel_followers(user.twitch_id)).total

    async def check_user_follows_admin(self, admin_twitch_id: str, user_twitch_id: str) -> bool:
        """Проверяет, зафолловлен ли user на канал создателя бота (admin).

        Вызывается от имени бота-аккаунта (модератора канала admin).
        Требует scope MODERATOR_READ_FOLLOWERS в bot_scope.
        """
        result = await self._twitch.get_channel_followers(
            broadcaster_id=admin_twitch_id, user_id=user_twitch_id, first=1
        )
        return bool(result.data)

    @staticmethod
    @_reauth_on_auth_error
    async def cancel_redemption(user: User, reward_id: UUID, redemption_id: UUID):
        twitch_user = await _user_twitch_client(user, [AuthScope.CHANNEL_MANAGE_REDEMPTIONS])
        await twitch_user.update_redemption_status(
            user.twitch_id,
            str(reward_id),
            str(redemption_id),
            CustomRewardRedemptionStatus.CANCELED,
        )

    @staticmethod
    @_reauth_on_auth_error
    async def fulfill_redemption(user: User, reward_id: UUID, redemption_id: UUID):
        twitch_user = await _user_twitch_client(user, [AuthScope.CHANNEL_MANAGE_REDEMPTIONS])
        await twitch_user.update_redemption_status(
            user.twitch_id,
            str(reward_id),
            str(redemption_id),
            CustomRewardRedemptionStatus.FULFILLED,
        )

    @_reauth_on_auth_error
    async def get_user_active_ext(
        self,
        user: User,
    ) -> UserActiveExtensions:
        twitch_user = await _user_twitch_client(user, [AuthScope.USER_EDIT_BROADCAST, AuthScope.USER_READ_BROADCAST])
        return await twitch_user.get_user_active_extensions(user.twitch_id)

    @_reauth_on_auth_error
    async def install_heat_ext(
        self,
        user: User,
    ):
        twitch_user = await _user_twitch_client(user, [AuthScope.USER_EDIT_BROADCAST, AuthScope.USER_READ_BROADCAST])
        await twitch_user.update_user_extensions(
            UserActiveExtensions(
                overlay={"1": {"active": True, "id": "cr20njfkgll4okyrhag7xxph270sqk", "version": "2.1.1"}}
            )
        )
