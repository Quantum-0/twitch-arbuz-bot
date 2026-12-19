import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from opentelemetry import trace
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from twitchAPI.type import TwitchAPIException, TwitchResourceNotFound

from config import settings
from database.models import Base, MemealertsDeposit, TelegramSettings, TTSSettings, TwitchUserSettings, User
from exceptions import (
    MADuplicateUserError,
    MAInvalidScopeError,
    MAInvalidTokenError,
    MANoToken,
    MANotSupporterError,
    MATokenExpiredError,
    MATokenInvalidError,
    MAUnavailableError,
    MAUserNotFoundError,
)
from schemas.api import StatsType
from schemas.enums import BanFeature, FileStorageDir, MemealertsDepositError, MemealertsDepositStatus
from schemas.twitch import (
    EventSubRevocationSchema,
    FollowWebhookSchema,
    PointRewardRedemptionWebhookSchema,
    RaidWebhookSchema,
    SubscribeWebhookSchema,
    SubscriptionMessageWebhookSchema,
    WebhookSubscriptionRevocationConditionSchema,
)
from services import reward_eventsub
from services.bans import BanService
from services.cache import Cache
from services.memes import MemealertsService
from services.memes_v2 import MemealertsOAuthService, MemealertsV2Service
from services.moderation import ModerationService
from services.mqtt import MQTTClient
from services.reward_eventsub import is_channel_wide_reward_subscription
from services.sse_manager import SSEManager
from services.statistics import StatisticsService
from services.stickers import ModerationBlockedException, RewardRedemptionProcessingError, StickersService
from services.tts import TTSService
from twitch.chat.bot import ChatBot
from twitch.client.twitch import ShoutoutResult, ShoutoutStatus, Twitch
from utils.enums import SSEChannel
from utils.observability import spawn_logged_task
from utils.tts import clean_tts_text, clean_tts_username, truncate_tts

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

# TODO: убрать после полного перехода пользователей на v2.
# Порог user_id для поэтапного уведомления v1-пользователей о миграции на v2.
# Постепенно увеличиваем, пока не покроем всех.
MEMEALERTS_V1_MIGRATION_USER_ID_THRESHOLD = 500
MEMEALERTS_V1_MIGRATION_MESSAGE = (
    "Добрый день, многоувлажняемый стримлер. Текущая интеграция с мемкоинами по токену более неактуальна, "
    "т.к. мы с коллегами из Memealerts договорились и сделали нативную интеграцию. "
    "Вам необходимо зайти в панель управления ботом после стрима и подключить новую интеграцию, "
    "иначе награда в скором времени перестанет работать. Мяу <3"
)

# Legacy v1 can only help when the streamer's v2 authorization is unusable.
# Business/API errors must keep their original meaning instead of being masked by an old v1 token error.
MEMEALERTS_V2_FALLBACK_ERRORS = (MAInvalidTokenError, MAInvalidScopeError, MANoToken, MATokenExpiredError)


class TwitchEventSubService:
    # startup - subscribe topics if need

    def __init__(
        self,
        twitch: Twitch,
        chatbot: ChatBot,
        ssem: SSEManager,
        db_session_factory: Callable[[], AsyncSession],
        stickers: StickersService,
        memealerts: MemealertsService,
        memealerts_v2: MemealertsV2Service,
        memealerts_auth: MemealertsOAuthService,
        moderation: ModerationService,
        tts_service: TTSService,
        mqtt: MQTTClient | None = None,
        statistics: StatisticsService | None = None,
        cache: Cache | None = None,
        bans: BanService | None = None,
    ):
        self._twitch = twitch
        self._chatbot = chatbot
        self._ssem = ssem
        self._db_session_factory = db_session_factory
        self._stickers = stickers
        self._memealerts = memealerts
        self._memealerts_v2 = memealerts_v2
        self._memealerts_auth = memealerts_auth
        self._moderation = moderation
        self._tts = tts_service
        self._mqtt = mqtt
        self._statistics = statistics
        self._cache = cache
        self._bans = bans
        # Кулдаун-очередь авто-shoutout (один процесс uvicorn): сериализация
        # отправок и счётчик отложенных попыток на канал.
        self._shoutout_locks: dict[str, asyncio.Lock] = {}
        self._shoutout_pending: dict[str, int] = {}

    def _inc_reward(self, subtype: str, type_: StatsType) -> None:
        """Fire-and-forget инкремент счётчика наград (без if-обёрток в вызывающем коде)."""
        if self._statistics is not None:
            self._statistics.inc(type_, subtype=subtype)

    @staticmethod
    def task_wrapper(func):
        async def wrapped(*args, **kwargs):
            spawn_logged_task(func(*args, **kwargs))

        return wrapped

    async def _get_user_by_id_or_login(self, id_or_login: str | int, selectin: list[Base] | None = None) -> User:
        selectins: list[Any] = (
            [User.settings, User.memealerts, User.links, User.tts, User.telegram] if selectin is None else selectin
        )

        if not isinstance(id_or_login, int | str) or id_or_login == "":
            raise ValueError

        if isinstance(id_or_login, str) and id_or_login.isdigit():
            id_or_login = int(id_or_login)

        query: sa.Select[Any] = sa.Select(User)
        for rel in selectins:
            query = query.options(selectinload(rel))
        if isinstance(id_or_login, str):
            query = query.where(User.login_name == id_or_login.lower())
        else:
            query = query.where(User.twitch_id == str(id_or_login))
        async with self._db_session_factory() as db:
            result = await db.execute(query)
            user = result.scalar_one_or_none()
            if user is None:
                raise Exception(f"User not found: `{id_or_login}`")
        return user

    @task_wrapper
    @tracer.start_as_current_span("Twitch Eventsub: Raid")
    async def handle_raid(self, payload: RaidWebhookSchema | dict[str, Any]) -> None:
        if isinstance(payload, dict):
            payload = RaidWebhookSchema.model_validate(payload, by_name=True)

        user = await self._get_user_by_id_or_login(payload.event.to_broadcaster_user_id)
        user_settings: TwitchUserSettings = user.settings

        broadcaster_id = payload.event.to_broadcaster_user_id
        if await self._ssem.has_clients(broadcaster_id, SSEChannel.TWITCH_EVENTS):
            event = json.dumps(
                {"type": "raid", "user": payload.event.from_broadcaster_user_name, "count": payload.event.viewers},
                ensure_ascii=False,
            )
            await self._ssem.broadcast(broadcaster_id, SSEChannel.TWITCH_EVENTS, event)

        if not user_settings.enable_shoutout_on_raid:
            await self._twitch.unsubscribe_raid(subscription_id=payload.subscription.subscription_id)
            logger.warning(
                "Raid from user without shoutout-on-raid enabled, unsubscribed (user_id=%s)",
                payload.event.to_broadcaster_user_id,
            )
            return
        # NB: если shoutout включён, raid-подписка принадлежит shoutout-функции и не отписывается.
        # Overlay не управляет channel.raid самостоятельно в этом случае — после первого же рейда
        # подписка остаётся активной только пока включён enable_shoutout_on_raid.

        await self._shoutout_with_cooldown(user=user, payload=payload)

    # ── Авто-shoutout: кулдауны Twitch и очередь при серии рейдов ──────────────
    # Лимиты Twitch: один shoutout раз в 2 минуты, той же цели — раз в 60 минут.
    # Наши отправки трекаем в Redis; ручной shoutout стримера в Redis не виден —
    # такой кулдаун ловим реактивно (429 + Ratelimit-Reset) и ретраим один раз
    # в пределах окна ожидания. Молча (warning в лог), чат не спамим.

    _SHOUTOUT_CD_KEY = "shoutout:cd:{twitch_id}"  # значение = unix-ts окончания кулдауна
    _SHOUTOUT_TARGET_KEY = "shoutout:target:{twitch_id}"  # значение = twitch_id последней цели
    _SHOUTOUT_CD_TTL = 120
    _SHOUTOUT_TARGET_TTL = 3600
    _SHOUTOUT_QUEUE_CAP = 3  # максимум отложенных шаутаутов на канал
    _SHOUTOUT_MAX_WAIT = 150.0  # окно ожидания: чуть больше глобального кулдауна Twitch (2 мин)
    _SHOUTOUT_RATE_LIMIT_RETRIES = 2  # максимум повторных попыток после 429 (ручной shoutout / коллизии)
    _SHOUTOUT_DEFER_MARGIN = 0.1  # запас при ожидании собственного кулдауна (пишет этот же процесс)

    def _shoutout_lock(self, twitch_id: str) -> asyncio.Lock:
        """Лок на отправку+запись кулдаунов, чтобы отложенные задачи не выстрелили одновременно."""
        return self._shoutout_locks.setdefault(twitch_id, asyncio.Lock())

    async def _shoutout_with_cooldown(self, user: User, payload: RaidWebhookSchema) -> None:
        raider_id = str(payload.event.from_broadcaster_user_id)
        cd_key = self._SHOUTOUT_CD_KEY.format(twitch_id=user.twitch_id)
        target_key = self._SHOUTOUT_TARGET_KEY.format(twitch_id=user.twitch_id)

        if self._cache is not None and await self._cache.get_str(target_key) == raider_id:
            logger.warning(
                "Shoutout skipped: цель уже получала shoutout в течение часа (twitch_id=%s, raider=%s)",
                user.twitch_id,
                raider_id,
            )
            return

        result: ShoutoutResult | None = None
        rate_limit_retries = 0
        while True:
            if not await self._wait_own_cooldown(user, cd_key):
                return
            result = await self._send_shoutout_locked(user, cd_key, target_key, raider_id)
            if result is None:
                continue
            if result.status is not ShoutoutStatus.RATE_LIMITED:
                break
            # 429: кулдаун, которого нет в нашем Redis — ручной shoutout стримера.
            wait_s = None if result.retry_at is None else result.retry_at - time.time()
            if (
                rate_limit_retries < self._SHOUTOUT_RATE_LIMIT_RETRIES
                and wait_s is not None
                and wait_s <= self._SHOUTOUT_MAX_WAIT
            ):
                rate_limit_retries += 1
                logger.warning(
                    "Shoutout отложен на ~%.0fс: кулдаун Twitch, вероятно ручной shoutout стримера (twitch_id=%s, raider=%s)",
                    wait_s,
                    user.twitch_id,
                    raider_id,
                )
                await asyncio.sleep(wait_s + 1.0)
                continue
            logger.warning(
                "Shoutout dropped: кулдаун Twitch дольше окна ожидания или бюджет ретраев исчерпан (twitch_id=%s, raider=%s, retry_at=%s)",
                user.twitch_id,
                raider_id,
                result.retry_at,
            )
            return
        if result is None:  # недостижимо: выход из цикла только через break после send
            return
        await self._finish_shoutout(result, user=user, payload=payload)

    async def _send_shoutout_locked(
        self, user: User, cd_key: str, target_key: str, raider_id: str
    ) -> ShoutoutResult | None:
        """Отправить под локом канала с перепроверкой собственного кулдауна.

        None — коллизия: другой ожидающий только что отправил (cd стал свежим),
        вызывающий уходит в повторное ожидание без расхода API-вызова.
        """
        async with self._shoutout_lock(user.twitch_id):
            if await self._own_cooldown_active(cd_key):
                return None
            result = await self._twitch.shoutout(user=user, shoutout_to=raider_id)
            if result.status is ShoutoutStatus.SUCCESS and self._cache is not None:
                await self._cache.set_str(cd_key, str(time.time() + self._SHOUTOUT_CD_TTL), ttl=self._SHOUTOUT_CD_TTL)
                await self._cache.set_str(target_key, raider_id, ttl=self._SHOUTOUT_TARGET_TTL)
            return result

    async def _own_cooldown_active(self, cd_key: str) -> bool:
        """Активен ли собственный кулдаун прямо сейчас (для перепроверки под локом)."""
        if self._cache is None:
            return False
        raw = await self._cache.get_str(cd_key)
        if not raw:
            return False
        try:
            return float(raw) > time.time()
        except ValueError:
            return False

    async def _wait_own_cooldown(self, user: User, cd_key: str) -> bool:
        """Подождать собственный кулдаун (наша недавняя отправка).

        False — попытка дропнута: очередь переполнена или ждать дольше окна.
        """
        if self._cache is None:
            return True
        raw = await self._cache.get_str(cd_key)
        if not raw:
            return True
        try:
            remaining = float(raw) - time.time()
        except ValueError:
            return True
        if remaining <= 0:
            return True
        pending = self._shoutout_pending.get(user.twitch_id, 0)
        if remaining > self._SHOUTOUT_MAX_WAIT or pending >= self._SHOUTOUT_QUEUE_CAP:
            logger.warning(
                "Shoutout dropped: очередь отложенных шаутаутов переполнена (twitch_id=%s, remaining=%.0fс, pending=%s)",
                user.twitch_id,
                remaining,
                pending,
            )
            return False
        self._shoutout_pending[user.twitch_id] = pending + 1
        try:
            await asyncio.sleep(remaining + self._SHOUTOUT_DEFER_MARGIN)
        finally:
            self._shoutout_pending[user.twitch_id] -= 1
        return True

    async def _finish_shoutout(self, result: ShoutoutResult, user: User, payload: RaidWebhookSchema) -> None:
        """Реакция на финальный статус отправки (SUCCESS обработан сразу в очереди)."""
        raider_id = str(payload.event.from_broadcaster_user_id)
        if result.status is ShoutoutStatus.NOT_MODERATOR:
            logger.warning(
                "Shoutout failed: бот не модератор в канале стримера, отключаем авто-shoutout (twitch_id=%s)",
                user.twitch_id,
            )
            await self._disable_shoutout_on_raid(str(user.twitch_id))
            await self._twitch.unsubscribe_raid(subscription_id=payload.subscription.subscription_id)
        elif result.status is ShoutoutStatus.NOT_LIVE:
            logger.warning(
                "Shoutout skipped: стример не в эфире или нет зрителей (twitch_id=%s, raider=%s)",
                user.twitch_id,
                raider_id,
            )
        elif result.status is ShoutoutStatus.SAME_TARGET:
            logger.warning(
                "Shoutout skipped: Twitch сообщил, что цель уже получала shoutout в течение часа (twitch_id=%s, raider=%s)",
                user.twitch_id,
                raider_id,
            )
            if self._cache is not None:
                key = self._SHOUTOUT_TARGET_KEY.format(twitch_id=user.twitch_id)
                await self._cache.set_str(key, raider_id, ttl=self._SHOUTOUT_TARGET_TTL)
        elif result.status is ShoutoutStatus.ERROR:
            raise TwitchAPIException(f"Shoutout API error {result.http_status}: {result.message}")

    async def _disable_shoutout_on_raid(self, broadcaster_id: str) -> None:
        """Отключить авто-shoutout на рейды (бот лишился модератора в канале)."""
        async with self._db_session_factory() as db:
            result = await db.execute(
                sa.update(TwitchUserSettings)
                .values(enable_shoutout_on_raid=False)
                .where(TwitchUserSettings.user_id.in_(sa.select(User.id).where(User.twitch_id == broadcaster_id)))
                .returning(TwitchUserSettings.user_id)
            )
            disabled = result.scalars().all()
            await db.commit()
        if disabled:
            logger.warning("Авто-shoutout отключён (бот не модератор): twitch_id=%s", broadcaster_id)

    @task_wrapper
    @tracer.start_as_current_span("Twitch Eventsub: Follow")
    async def handle_follow(self, payload: FollowWebhookSchema | dict[str, Any]) -> None:
        if isinstance(payload, dict):
            payload = FollowWebhookSchema.model_validate(payload, by_name=True)

        broadcaster_id = payload.event.broadcaster_user_id
        if await self._ssem.has_clients(broadcaster_id, SSEChannel.TWITCH_EVENTS):
            event = json.dumps(
                {"type": "follow", "user": payload.event.user_name},
                ensure_ascii=False,
            )
            await self._ssem.broadcast(broadcaster_id, SSEChannel.TWITCH_EVENTS, event)

    @task_wrapper
    @tracer.start_as_current_span("Twitch Eventsub: Subscribe")
    async def handle_subscribe(self, payload: SubscribeWebhookSchema | dict[str, Any]) -> None:
        if isinstance(payload, dict):
            payload = SubscribeWebhookSchema.model_validate(payload, by_name=True)

        broadcaster_id = payload.event.broadcaster_user_id
        if await self._ssem.has_clients(broadcaster_id, SSEChannel.TWITCH_EVENTS):
            event = json.dumps(
                {
                    "type": "sub",
                    "user": payload.event.user_name,
                    "tier": payload.event.tier,
                    "gift": payload.event.is_gift,
                },
                ensure_ascii=False,
            )
            await self._ssem.broadcast(broadcaster_id, SSEChannel.TWITCH_EVENTS, event)

    @task_wrapper
    @tracer.start_as_current_span("Twitch Eventsub: Subscription Message")
    async def handle_subscription_message(self, payload: SubscriptionMessageWebhookSchema | dict[str, Any]) -> None:
        if isinstance(payload, dict):
            payload = SubscriptionMessageWebhookSchema.model_validate(payload, by_name=True)

        broadcaster_id = payload.event.broadcaster_user_id
        if await self._ssem.has_clients(broadcaster_id, SSEChannel.TWITCH_EVENTS):
            event = json.dumps(
                {
                    "type": "resub",
                    "user": payload.event.user_name,
                    "months": payload.event.cumulative_months,
                },
                ensure_ascii=False,
            )
            await self._ssem.broadcast(broadcaster_id, SSEChannel.TWITCH_EVENTS, event)

    async def handle_revocation(self, payload: EventSubRevocationSchema) -> None:
        """EventSub revocation: Twitch отозвал подписку — отключаем соответствующий функционал.

        Приходит с ``Twitch-Eventsub-Message-Type: revocation``, без поля ``event``.
        ``authorization_revoked`` — пользователь отозвал авторизацию приложения,
        ``user_removed`` — удалил аккаунт.

        После основной обработки fire-and-forget отправляет юзеру TG-уведомление
        (``notify_revocation``): один реальный отзыв порождает несколько
        revocation-callback'ов, поэтому внутри — дедуп по Redis на 24 часа.

        Подписка «на все награды» оверлея сюда не относится: это не фича стримера,
        её пересоздаёт ``services/reward_eventsub.py``, пока оверлей открыт.
        """
        if is_channel_wide_reward_subscription(payload.subscription):
            await self._handle_reward_subscription_revocation(payload.subscription.condition)
            return

        await self._process_revocation(payload)

        condition = payload.subscription.condition
        broadcaster_id = condition.broadcaster_user_id or condition.to_broadcaster_user_id or None
        if broadcaster_id:
            asyncio.create_task(self.notify_revocation(broadcaster_id, payload.subscription.type))

    async def _handle_reward_subscription_revocation(
        self, condition: WebhookSubscriptionRevocationConditionSchema
    ) -> None:
        """Twitch отозвал подписку «на все награды» канала: забыть отметку и, пока
        оверлей жив, создать подписку заново."""
        if condition.broadcaster_user_id is None or self._cache is None:
            return
        twitch_id = str(condition.broadcaster_user_id)
        logger.warning("EventSub revocation: подписка «на все награды» отозвана, channel=%s", twitch_id)
        await reward_eventsub.on_revoked(self._cache, self._twitch, self._ssem, twitch_id)

    async def _process_revocation(self, payload: EventSubRevocationSchema) -> None:
        """Основная обработка revocation (отключение фич по типу подписки)."""
        sub = payload.subscription
        condition = sub.condition
        broadcaster_id = condition.broadcaster_user_id or condition.to_broadcaster_user_id or None
        logger.warning(
            "EventSub revocation: type=%s, status=%s, broadcaster=%s",
            sub.type,
            sub.status,
            broadcaster_id,
        )
        if not broadcaster_id:
            logger.warning("Revocation без broadcaster_user_id, пропускаем: condition=%s", condition.model_dump())
            return

        if sub.type == "channel.chat.message":
            # Чат-бот больше не получает сообщения канала — отключаем его у стримера.
            await self._disable_chat_bot(broadcaster_id)
            return

        if sub.type == "channel.channel_points_custom_reward_redemption.add":
            # Подписка на награду мертва: проверки в панели сами покажут
            # «Подписка на награду не найдена», вручную стейт не трогаем.
            return

        if sub.type in {"channel.follow", "channel.subscribe", "channel.subscription.message", "channel.raid"}:
            # Оверлейные подписки (heartbeat в Redis, см. routers/api/user/eventsub.py) —
            # убираем запись, чтобы не считались активными.
            if self._cache is not None:
                await self._cache.delete(f"eventsub:overlay:{broadcaster_id}")
            return

        # stream.online / stream.offline: уведомления просто прекратятся, лога выше достаточно.

    async def _disable_chat_bot(self, broadcaster_id: int) -> None:
        """Отключить чат-бот стримеру (EventSub chat.message отозван)."""
        async with self._db_session_factory() as db:
            result = await db.execute(
                sa.update(TwitchUserSettings)
                .values(enable_chat_bot=False)
                .where(TwitchUserSettings.user_id.in_(sa.select(User.id).where(User.twitch_id == str(broadcaster_id))))
                .returning(TwitchUserSettings.user_id)
            )
            disabled = result.scalars().all()
            await db.commit()
        if disabled:
            logger.warning("Чат-бот отключён из-за EventSub revocation: twitch_id=%s", broadcaster_id)

    # ── Revocation → Telegram notification ─────────────────────────────────

    # Дедуп-ключ уведомлений об отзыве (без префикса ``telegram:`` — так согласовано
    # в ТЗ docs/tz/telegram-revocation-notifications.md): один реальный отзыв
    # авторизации порождает несколько revocation-callback'ов.
    _REVOCATION_NOTIFIED_REDIS_KEY = "revocation_notified"
    _REVOCATION_TTL_SECONDS = 24 * 60 * 60
    _REVOCATION_STREAM_TYPES = {"stream.online", "stream.offline"}
    _REVOCATION_TEXTS = {
        "channel.chat.message": "Чат-бот отключён: Twitch отозвал авторизацию. Переавторизуйтесь на bot.quantum0.ru",
        "channel.channel_points_custom_reward_redemption.add": (
            "Награды отключены: Twitch отозвал авторизацию. Переавторизуйтесь на bot.quantum0.ru"
        ),
    }
    _REVOCATION_DEFAULT_TEXT = (
        "Twitch-интеграция отключена: Twitch отозвал авторизацию. Переавторизуйтесь на bot.quantum0.ru"
    )

    async def notify_revocation(self, user_id: int, kind: str) -> None:
        """Отправить юзеру TG-уведомление об отзыве авторизации Twitch.

        ``user_id`` — twitch_id (broadcaster). Сообщение уходит в личный чат
        юзера с ботом (``TelegramSettings.telegram_user_id``); без привязки —
        тихий выход.

        Для стрим-типов (stream.online/offline) дополнительно снимает тогл
        ``stream_notification_enabled`` — до guard'а привязки, чтобы сброс
        работал и без личной привязки TG.

        Дедуп: Redis-ключ ``revocation_notified:{user_id}`` с TTL 24 ч.
        ``request_id = revocation:{user_id}`` (без ``/`` — см. docs/telegram.md);
        результат доставки не обрабатывается (message_id не сохраняется).

        Ошибки логируются и глушатся: уведомление не должно ломать обработку
        revocation и 204-ответ Twitch.
        """
        try:
            user = await self._get_user_by_id_or_login(user_id)
            tg: TelegramSettings | None = user.telegram

            if kind in self._REVOCATION_STREAM_TYPES:
                from services.telegram_integration import _disable_stream_notification

                await _disable_stream_notification(user.id, self._db_session_factory)

            chat_id = tg.telegram_user_id if tg is not None else None
            if not chat_id:
                return

            dedup_key = f"{self._REVOCATION_NOTIFIED_REDIS_KEY}:{user_id}"
            # fail_open: при недоступном Redis дубль уведомления допустим, потеря — нет.
            if self._cache is not None and not await self._cache.set_str_nx(
                dedup_key, "1", ttl=self._REVOCATION_TTL_SECONDS, fail_open=True
            ):
                logger.info("Revocation-уведомление для user_id=%s уже отправлялось (дедуп)", user_id)
                return

            text = self._REVOCATION_TEXTS.get(kind, self._REVOCATION_DEFAULT_TEXT)
            await self._publish_send_message(chat_id, text, request_id=f"revocation:{user_id}")
            logger.info("Revocation-уведомление отправлено: user_id=%s kind=%s", user_id, kind)
        except Exception:
            logger.error("notify_revocation: ошибка отправки уведомления user_id=%s", user_id, exc_info=True)

    async def _publish_send_message(
        self,
        chat_id: str,
        message_text: str,
        request_id: str | None = None,
    ) -> None:
        """Отправить текстовое сообщение в Telegram через MQTT.

        Для revocation-/autofulfill-уведомлений. Стрим-уведомления используют
        свой экземпляр в ``services/stream_notifications.py``.
        """
        if self._mqtt is None:
            logger.warning(
                "MQTT недоступен, не могу отправить сообщение в Telegram (chat_id=%s request_id=%s)",
                chat_id,
                request_id,
            )
            return

        payload: dict[str, Any] = {
            "request_id": request_id or str(uuid.uuid4()),
            "chat_id": chat_id,
            "message_text": message_text,
        }
        await self._mqtt.publish("telegram/send_message", payload)

    @task_wrapper
    @tracer.start_as_current_span("Twitch Eventsub: Reward redemption")
    async def handle_reward_redemption(
        self,
        payload: PointRewardRedemptionWebhookSchema | dict[str, Any],
    ) -> None:
        if isinstance(payload, dict):
            payload_model = PointRewardRedemptionWebhookSchema.model_validate(payload, by_name=True)
        else:
            payload_model = payload

        user = await self._get_user_by_id_or_login(payload_model.event.broadcaster_user_id)

        # Бан стримера или зрителя → отмена награды (баллы возвращаются).
        if await self._is_reward_banned(user, payload_model):
            await self._cancel_redemption(user=user, payload=payload_model)
            return

        await self._dispatch_reward(user, payload_model)

    async def _dispatch_reward(
        self,
        user: User,
        payload_model: PointRewardRedemptionWebhookSchema,
    ) -> None:
        """Маршрутизация награды по reward_id: мемкоины / ИИ-стикер / TTS / оверлей."""
        if user.memealerts.memealerts_reward == payload_model.subscription.condition.reward_id:
            await self.reward_buy_memealerts(user=user, payload=payload_model)
        elif user.settings.ai_sticker_reward_id == payload_model.subscription.condition.reward_id:
            try:
                await self.reward_ai_sticker(user=user, payload=payload_model)
            except RewardRedemptionProcessingError as exc:
                if isinstance(exc, ModerationBlockedException):
                    self._inc_reward("failed_on_moderation", StatsType.REWARD_AI_STICKERS)
                await self._chatbot.send_message(user, exc.chatbot_response)
                if exc.cancel_redemption:
                    await self._cancel_redemption(user=user, payload=payload_model)
        elif user.tts is not None and user.tts.tts_reward_id == payload_model.subscription.condition.reward_id:
            try:
                await self.reward_tts(user=user, payload=payload_model)
            except RewardRedemptionProcessingError as exc:
                await self._chatbot.send_message(user, exc.chatbot_response)
                if exc.cancel_redemption:
                    await self._cancel_redemption(user=user, payload=payload_model)
        else:
            await self.relay_reward_to_overlay(user, payload_model)

    @tracer.start_as_current_span("Twitch Eventsub: Reward to overlay")
    async def relay_reward_to_overlay(
        self,
        user: User,
        payload_model: PointRewardRedemptionWebhookSchema,
    ) -> None:
        """Выкуп награды, не принадлежащей фичам бота: уходит в SSE-канал reward.

        Такие выкупы приходят только от подписки «на все награды»
        (services/reward_eventsub.py), которую держит открытый оверлей («Вода»,
        docs/overlays.md). Сервер не знает, какая награда у какого оверлея:
        событие уходит всем подключённым, каждый фильтрует по своему reward_id.
        Статус выкупа бот не трогает; дубли доставок отсекает
        routers/api/twitch_eventsub.py (дедуп по redemption_id).
        """
        await self._ssem.broadcast(
            int(user.twitch_id),
            SSEChannel.REWARD,
            json.dumps(
                {
                    "reward_id": str(payload_model.subscription.condition.reward_id),
                    "user_login": payload_model.event.user_login,
                    "user_name": payload_model.event.user_name,
                }
            ),
        )

    async def _is_reward_banned(
        self,
        user: User,
        payload_model: PointRewardRedemptionWebhookSchema,
    ) -> bool:
        """Забанен ли ВЫКУПАЮЩИЙ зритель по фиче этой награды.

        Фичи бана действуют на пользователя как на зрителя: global-бан блокирует
        награду во всех чатах, канальный — на канале выдавшего. Работа наград на
        собственном канале забаненного никаким баном не останавливается;
        ``site`` закрывает только доступ к сайту (``security_helpers``).
        Вызывающий код при True отменяет награду (баллы возвращаются зрителю).
        Побочный эффект: сообщение в чат и метрика.
        """
        if self._bans is None:
            return False

        # Фича, ограничиваемая баном, определяется типом награды.
        reward_feature: BanFeature | None = None
        stats_type: StatsType | None = None
        if user.memealerts.memealerts_reward == payload_model.subscription.condition.reward_id:
            reward_feature, stats_type = BanFeature.MEMECOINS, StatsType.REWARD_MEMECOINS
        elif user.settings.ai_sticker_reward_id == payload_model.subscription.condition.reward_id:
            reward_feature, stats_type = BanFeature.AI_STICKERS, StatsType.REWARD_AI_STICKERS
        elif user.tts is not None and user.tts.tts_reward_id == payload_model.subscription.condition.reward_id:
            # Блок бана TTS пишем в TTS_BLOCKED (семейство «заблокировано»),
            # а не в счётчик озвученных сообщений.
            reward_feature, stats_type = BanFeature.TTS, StatsType.TTS_BLOCKED
        if reward_feature is None:
            return False

        # Бан зрителя (global или канальный) по фиче этой награды.
        if not await self._bans.is_banned(str(payload_model.event.user_id), str(user.twitch_id), reward_feature):
            return False

        logger.info(
            "Redemption by banned chatter %s (%s) cancelled",
            payload_model.event.user_login,
            reward_feature.value,
        )
        if stats_type is not None:
            self._inc_reward("banned", stats_type)
        await self._chatbot.send_message(
            user,
            f"@{payload_model.event.user_login}, тебе ограничен доступ к этой награде хЪ",
        )
        return True

    async def _cancel_redemption(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        try:
            await self._twitch.cancel_redemption(
                user,
                payload.subscription.condition.reward_id,
                payload.event.redemption_id,
            )
        except TwitchResourceNotFound:
            # Ожидаемая гонка: redemption уже отменён/выполнен на стороне Twitch
            # (стример разрешил вручную или повторная доставка вебхука) — не шумим в GlitchTip.
            logger.warning(
                "Redemption уже разрешён на стороне Twitch, отмена пропущена: reward=%s redemption=%s",
                payload.subscription.condition.reward_id,
                payload.event.redemption_id,
            )
            # Redemption закрыт раньше бота: либо юзер включил «автоматически
            # выполнять» (should_redemptions_skip_request_queue), либо гонка
            # дублей вебхука. notify_reward_autofulfill отличает эти случаи
            # по фактическому флагу награды.
            asyncio.create_task(self.notify_reward_autofulfill(user, payload.subscription.condition.reward_id))

    async def _fulfill_redemption(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        try:
            await self._twitch.fulfill_redemption(
                user,
                payload.subscription.condition.reward_id,
                payload.event.redemption_id,
            )
        except TwitchResourceNotFound:
            logger.warning(
                "Redemption уже разрешён на стороне Twitch, подтверждение пропущено: reward=%s redemption=%s",
                payload.subscription.condition.reward_id,
                payload.event.redemption_id,
            )
            asyncio.create_task(self.notify_reward_autofulfill(user, payload.subscription.condition.reward_id))

    _REWARD_AUTOFULFILL_REDIS_KEY = "reward_autofulfill_notified"
    _REWARD_AUTOFULFILL_TTL_SECONDS = 24 * 60 * 60
    _REWARD_AUTOFULFILL_TEXT = (
        "У награды Twitch было включено «автоматически выполнять» — бот не мог "
        "подтверждать и возвращать баллы за неё. Мы выключили эту галочку сами. "
        "Проверьте настройки награды в панели: bot.quantum0.ru"
    )

    async def notify_reward_autofulfill(self, user: User, reward_id: str | UUID) -> None:
        """Авто-фикс «автоматически выполнять» у награды + TG-уведомление.

        Вызывается fire-and-forget из обработчиков ``TwitchResourceNotFound`` в
        ``_cancel_redemption`` / ``_fulfill_redemption``. Порядок:

        1. ``fix_reward_autofulfill`` — читает флаг награды и, если включён,
           выключает его; ``False`` (флаг уже выключен / награда удалена) —
           тихий выход, это гонка дублей вебхука, чинить нечего.
        2. Уведомление в личный TG (``telegram_user_id``), если привязан.

        Дедуп: атомарный Redis-ключ ``reward_autofulfill_notified:{twitch_id}:{reward_id}``
        (TTL 24 ч) — до отправки, чтобы параллельные redemption не дали дублей.
        ``request_id = reward_autofulfill:{twitch_id}``; результат доставки
        не обрабатывается. Ошибки логируются и глушатся.
        """
        try:
            fixed = await self._twitch.fix_reward_autofulfill(user, reward_id)
            if not fixed:
                return

            chat_id = user.telegram.telegram_user_id if user.telegram is not None else None
            if not chat_id:
                return

            dedup_key = f"{self._REWARD_AUTOFULFILL_REDIS_KEY}:{user.twitch_id}:{reward_id}"
            # fail_open: при недоступном Redis дубль уведомления допустим, потеря — нет.
            if self._cache is not None and not await self._cache.set_str_nx(
                dedup_key, "1", ttl=self._REWARD_AUTOFULFILL_TTL_SECONDS, fail_open=True
            ):
                return

            await self._publish_send_message(
                chat_id,
                self._REWARD_AUTOFULFILL_TEXT,
                request_id=f"reward_autofulfill:{user.twitch_id}",
            )
            logger.info("Авто-фикс «автоматически выполнять»: reward=%s user_id=%s", reward_id, user.twitch_id)
        except Exception:
            logger.error(
                "notify_reward_autofulfill: ошибка user_id=%s reward=%s",
                user.twitch_id,
                reward_id,
                exc_info=True,
            )

    async def _try_insert_deposit(
        self,
        user: User,
        payload: PointRewardRedemptionWebhookSchema,
        points_spent: int | None,
    ) -> tuple[bool, int | None]:
        """Атомарный дедуп-маркер покупки мемкоинов (status=pending).

        ``INSERT ... ON CONFLICT (redemption_id) DO NOTHING RETURNING id``:
        строка создаётся ровно один раз на redemption даже при параллельной
        повторной доставке вебхука EventSub. Возврат:

        - ``(True, None)`` — redemption уже записан, это дубль (начисление пропускаем);
        - ``(False, id)`` — маркер вставлен, ``id`` для финального UPDATE;
        - ``(False, None)`` — БД недоступна: историю не пишем, начисление не ломаем
          (дедуп на этот выкуп не действует — осознанный трейд-офф в пользу начисления).
        """
        try:
            stmt = (
                pg_insert(MemealertsDeposit)
                .values(
                    twitch_id=user.twitch_id,
                    redemption_id=payload.event.redemption_id,
                    chatter_twitch_id=str(payload.event.user_id),
                    chatter_login=payload.event.user_login,
                    # Twitch ограничивает ввод награды 200 символами — режим на всякий случай.
                    memealerts_username=payload.event.user_input[:200],
                    points_spent=points_spent,
                    memecoins=user.memealerts.coins_for_reward,
                    status=MemealertsDepositStatus.PENDING.value,
                )
                .on_conflict_do_nothing(index_elements=["redemption_id"])
                .returning(MemealertsDeposit.id)
            )
            async with self._db_session_factory() as db:
                deposit_id = (await db.execute(stmt)).scalar_one_or_none()
                await db.commit()
        except Exception:
            logger.error(
                "memealerts_deposits: не удалось записать маркер покупки redemption=%s",
                payload.event.redemption_id,
                exc_info=True,
            )
            return False, None
        if deposit_id is None:
            return True, None
        return False, deposit_id

    async def _finish_deposit(
        self,
        deposit_id: int | None,
        status: MemealertsDepositStatus,
        error: MemealertsDepositError | None,
    ) -> None:
        """Зафиксировать исход покупки в истории. Ошибки записи глушатся (лог)."""
        if deposit_id is None:
            return
        try:
            async with self._db_session_factory() as db:
                await db.execute(
                    sa.update(MemealertsDeposit)
                    .where(MemealertsDeposit.id == deposit_id)
                    .values(
                        status=status.value,
                        error=error.value if error is not None else None,
                    )
                )
                await db.commit()
        except Exception:
            logger.error("memealerts_deposits: не удалось зафиксировать исход id=%s", deposit_id, exc_info=True)

    async def reward_buy_memealerts(  # noqa: C901
        self,
        payload: PointRewardRedemptionWebhookSchema,
        user: User,
    ) -> None:
        # Цена награды — из самого вебхука (event.reward.cost): это цена на
        # момент выкупа, без дополнительного Helix-вызова.
        reward = getattr(payload.event, "reward", None)
        points_spent = reward.cost if reward is not None else None

        # Дедуп-маркер: повторная доставка вебхука не должна ни начислять
        # мемкоины второй раз, ни писать вторую строку в историю покупок.
        is_duplicate, deposit_id = await self._try_insert_deposit(user, payload, points_spent)
        if is_duplicate:
            logger.warning(
                "Повторная доставка вебхука redemption=%s — начисление мемкоинов пропущено",
                payload.event.redemption_id,
            )
            self._inc_reward("duplicate", StatsType.REWARD_MEMECOINS)
            return

        # Счётчик «received» считает уникальные выкупы, а не доставки вебхука
        # (дубли выше не инкрементируются вовсе — см. inc("duplicate")).
        self._inc_reward("received", StatsType.REWARD_MEMECOINS)
        # Исход для истории покупок: обновляется в каждой ветке ниже (до
        # побочных эффектов), дефолт покрывает проход без явного исхода.
        # finally гарантирует фиксацию даже при исключении из чат-бота/отмены
        # награды — иначе строка зависла бы в pending навсегда, а дедуп-маркер
        # не дал бы повторной доставке вебхука доисправить её.
        status = MemealertsDepositStatus.FAILED
        error: MemealertsDepositError | None = MemealertsDepositError.UNEXPECTED
        try:
            try:
                # Deprecated: keep the v1 path and v2-to-v1 fallback until all users migrate to v2.
                # TODO: Remove the v1 branch, fallback, dependency, and legacy token after migration is complete.
                if user.memealerts.access_token is None:
                    # Старый флоу
                    result = await self._memealerts.give_bonus(
                        user.memealerts.memealerts_token,
                        user.login_name,
                        supporter=payload.event.user_input,
                        amount=user.memealerts.coins_for_reward,
                    )
                else:
                    # Новый флоу
                    try:
                        token = await self._memealerts_auth.get_token_of_user(user)
                        result = await self._memealerts_v2.give_bonus(
                            ma_token=token,
                            streamer=user.login_name,
                            supporter=payload.event.user_input,
                            amount=user.memealerts.coins_for_reward,
                        )
                    except MEMEALERTS_V2_FALLBACK_ERRORS:
                        logger.warning("MemeAlerts v2 authorization failed; trying legacy v1 token", exc_info=True)
                        if not user.memealerts.memealerts_token:
                            raise
                        result = await self._memealerts.give_bonus(
                            user.memealerts.memealerts_token,
                            user.login_name,
                            supporter=payload.event.user_input,
                            amount=user.memealerts.coins_for_reward,
                        )

                if result:
                    # Мемкоины уже начислены — фиксируем успех до побочных эффектов
                    # (сообщение/fulfill): их сбой не должен записывать провал.
                    status, error = MemealertsDepositStatus.SUCCEEDED, None
                    try:  # TODO: Проверить что работает, потом убрать
                        msg = "Начислен"
                        if user.memealerts.coins_for_reward % 10 == 1 and user.memealerts.coins_for_reward != 11:
                            coins_name = user.memealerts.memecoin_name_accusative or "Мемкоин"
                        elif 1 < user.memealerts.coins_for_reward % 10 < 5 and user.memealerts.coins_for_reward != 11:
                            coins_name = user.memealerts.memecoin_name_genitive or "Мемкоина"
                            msg += "ы"
                        else:
                            coins_name = user.memealerts.memecoin_name_genitive_multiple or "Мемкоинов"
                            msg += "о"

                        msg += f" {user.memealerts.coins_for_reward} {coins_name} для {payload.event.user_input} :з"
                        await self._chatbot.send_message(user, msg)
                    except Exception:
                        await self._chatbot.send_message(user, f"Мемкоины для {payload.event.user_name} начислены :з")

                    # Deprecated v1: уведомляем стримера о необходимости миграции на v2.
                    # TODO: убрать после полного перехода пользователей на v2.
                    if (
                        user.memealerts.access_token is None
                        and user.memealerts.memealerts_token
                        and user.id <= MEMEALERTS_V1_MIGRATION_USER_ID_THRESHOLD
                    ):
                        await self._chatbot.send_message(user, MEMEALERTS_V1_MIGRATION_MESSAGE)

                    await self._fulfill_redemption(user, payload)
                    self._inc_reward("succeed", StatsType.REWARD_MEMECOINS)
                else:
                    await self._chatbot.send_message(
                        user,
                        "Ошибка начисления >.< Баллы возвращены 👀. Проверьте имя пользователя на мемалёрте!",
                    )
                    await self._cancel_redemption(user, payload)
                    self._inc_reward("failed", StatsType.REWARD_MEMECOINS)
                    status, error = MemealertsDepositStatus.FAILED, MemealertsDepositError.USER_NOT_FOUND
            except MADuplicateUserError as exc:
                logger.warning(f"Found duplicate MA user = {exc.supporter}")
                self._inc_reward("failed", StatsType.REWARD_MEMECOINS)
                status, error = MemealertsDepositStatus.FAILED, MemealertsDepositError.DUPLICATE_USER
                await self._chatbot.send_message(
                    user,
                    f'Найдено несколько пользователей с именем "{exc.supporter}". Баллы возвращены. Для начисления мемкоинов используйте ID.',
                )
                await self._cancel_redemption(user, payload)
            except MAUserNotFoundError:
                logger.warning("MA supporter not found: %s", payload.event.user_input)
                self._inc_reward("failed", StatsType.REWARD_MEMECOINS)
                status, error = MemealertsDepositStatus.FAILED, MemealertsDepositError.USER_NOT_FOUND
                await self._chatbot.send_message(
                    user,
                    "Пользователь не найден в MemeAlerts. Баллы возвращены. "
                    "Проверьте ID или имя; новому зрителю может потребоваться забрать приветственный бонус.",
                )
                await self._cancel_redemption(user, payload)
            except MANotSupporterError:
                logger.warning("MA user is not a supporter of this streamer: %s", payload.event.user_input)
                self._inc_reward("failed", StatsType.REWARD_MEMECOINS)
                status, error = MemealertsDepositStatus.FAILED, MemealertsDepositError.NOT_SUPPORTER
                await self._chatbot.send_message(
                    user,
                    "Зритель ещё не является саппортером канала в MemeAlerts. Баллы возвращены. "
                    "Зрителю нужно зайти на страницу мемалёртса и забрать приветственный бонус.",
                )
                await self._cancel_redemption(user, payload)
            except MATokenExpiredError:
                logger.warning("MA Token expired")
                self._inc_reward("failed", StatsType.REWARD_MEMECOINS)
                status, error = MemealertsDepositStatus.FAILED, MemealertsDepositError.TOKEN_EXPIRED
                await self._chatbot.send_message(
                    user,
                    f"Ошибка начисления мемкоинов. @{user.login_name}, истёк срок действия токена. "
                    "Пожалуйста, обновите токен в панели управления ботом.",
                )
                await self._cancel_redemption(user, payload)
            except MATokenInvalidError:
                logger.warning("MA Token invalid")
                self._inc_reward("failed", StatsType.REWARD_MEMECOINS)
                status, error = MemealertsDepositStatus.FAILED, MemealertsDepositError.TOKEN_INVALID
                await self._chatbot.send_message(
                    user,
                    "Ошибка начисления мемкоинов: Memealerts не принял установленный токен.",
                )
                await self._cancel_redemption(user, payload)
            except (MAInvalidTokenError, MAInvalidScopeError, MANoToken):
                logger.warning("MA v2 authorization is invalid")
                self._inc_reward("failed", StatsType.REWARD_MEMECOINS)
                status, error = MemealertsDepositStatus.FAILED, MemealertsDepositError.TOKEN_INVALID
                await self._chatbot.send_message(
                    user,
                    f"Ошибка авторизации MemeAlerts. @{user.login_name}, переподключи интеграцию в панели управления ботом.",
                )
                await self._cancel_redemption(user, payload)
            except Exception as exc:
                logger.error("Error handling redemption", exc_info=True)
                self._inc_reward("failed", StatsType.REWARD_MEMECOINS)
                # Мемкоины могли уже быть начислены (сбой fulfill/сообщения после
                # give_bonus): статус SUCCEEDED не перезабиваем — история отражает
                # факт начисления, а не исход побочных эффектов.
                if status is not MemealertsDepositStatus.SUCCEEDED:
                    if isinstance(exc, MAUnavailableError):
                        error = MemealertsDepositError.MA_UNAVAILABLE
                    else:
                        error = MemealertsDepositError.UNEXPECTED
                await self._chatbot.send_message(
                    user,
                    "Непредвиденная ошибка начисления мемкоинов! О.О Баллы возвращены!",
                )
                await self._cancel_redemption(user, payload)
        finally:
            # Единственный await в finally — UPDATE истории (свои try/except внутри).
            # При отмене задачи (CancelledError — BaseException) до UPDATE дело может
            # не дойти и строка останется pending — принятая цена, как при краше процесса.
            await self._finish_deposit(deposit_id, status, error)

    @tracer.start_as_current_span("Twitch Eventsub: Reward AI Sticker")
    async def reward_ai_sticker(
        self,
        user: User,
        payload: PointRewardRedemptionWebhookSchema,
    ) -> None:
        self._inc_reward("received", StatsType.REWARD_AI_STICKERS)

        if payload.event.user_input.strip() == "":
            await self._chatbot.send_message(user, "Нужно ввести текст награды О: Баллы возвращены!")
            await self._cancel_redemption(user, payload)
            return

        if not await self._ssem.has_clients(int(user.twitch_id), SSEChannel.AI_STICKER):
            logger.warning("AI-sticker reward: no user connected to SSE (user_id=%s)", user.twitch_id)
            await self._chatbot.send_message(user, "Оверлей для ИИ стикеров не подключён в OBS. Баллы возвращены!")
            await self._cancel_redemption(user, payload)
            return

        sticker_id = await self._stickers.build_sticker(
            prompt=payload.event.user_input, channel=user, chatter=payload.event.user_login
        )

        await self._ssem.broadcast(
            int(user.twitch_id),
            SSEChannel.AI_STICKER,
            json.dumps({"sticker_file_id": str(sticker_id)}),
        )
        self._inc_reward("success", StatsType.REWARD_AI_STICKERS)

        await self._maybe_send_sticker_to_telegram(user, sticker_id, payload.event.user_input, payload.event.user_name)

    @tracer.start_as_current_span("Twitch Eventsub: Reward TTS")
    async def reward_tts(
        self,
        user: User,
        payload: PointRewardRedemptionWebhookSchema,
    ) -> None:
        """Обработка награды «TTS». Reward redemption webhook: badges роли
        здесь нет, поэтому per-role матрица для награды не применяется —
        награда доступна всем, если создана.

        Штраф: при блокировке модерацией баллы НЕ возвращаем (fulfill), в чат
        кидаем предупреждение. Успех → озвучка через SSE TTS-оверлея.
        """
        self._inc_reward("received", StatsType.TTS_MESSAGES)

        raw_text = payload.event.user_input.strip()
        if not raw_text:
            await self._chatbot.send_message(user, "TTS: пустой текст награды. Баллы списаны как штраф 🌚")
            await self._fulfill_redemption(user, payload)
            return

        tts: TTSSettings | None = user.tts
        if tts is None or not tts.enabled:
            await self._chatbot.send_message(user, "TTS выключен у стримера. Баллы возвращены.")
            await self._cancel_redemption(user, payload)
            return

        if not await self._ssem.has_clients(int(user.twitch_id), SSEChannel.TTS):
            logger.warning("TTS reward: no overlay connected (user_id=%s)", user.twitch_id)
            await self._chatbot.send_message(user, "TTS-оверлей не подключён в OBS. Баллы возвращены!")
            await self._cancel_redemption(user, payload)
            return

        # Модерация: при бане баллы списываем (fulfill), не возвращаем.
        result = self._moderation.validate(raw_text)
        if result.is_banned:
            self._inc_reward("reward", StatsType.TTS_BLOCKED)
            await self._chatbot.send_message(
                user,
                "⚠️ TTS: сообщение заблокировано модерацией.",
            )
            try:
                await self._twitch.send_warning(
                    user,
                    str(payload.event.user_id),
                )
            except Exception:
                logger.error("TTS: failed to send warning to chatter", exc_info=True)
            await self._fulfill_redemption(user, payload)
            return

        text = clean_tts_text(raw_text)
        text = truncate_tts(text, tts.max_length)
        if tts.read_username:
            text = f"{clean_tts_username(payload.event.user_name)} говорит {text}"

        await self._ssem.broadcast(
            int(user.twitch_id),
            SSEChannel.TTS,
            json.dumps({"text": text, "model": tts.model}),
        )
        await self._fulfill_redemption(user, payload)
        self._inc_reward("success", StatsType.TTS_MESSAGES)

    # ── AI Stickers → Telegram ────────────────────────────────────────────

    async def _maybe_send_sticker_to_telegram(
        self, user: User, sticker_id: uuid.UUID, prompt: str, chatter_name: str
    ) -> None:
        """Отправить ИИ-стикер в Telegram-чат, если интеграция включена.

        Вызывается после успешной генерации стикера и broadcast в SSE.
        Если у юзера ``stickers_enabled=True`` и ``stickers_chat_id`` задан —
        отправляет фото (``send_photo``) или документ (``send_document``) через MQTT.
        TG-микросервис скачивает стикер по публичному URL.
        """
        tg: TelegramSettings | None = user.telegram
        if tg is None or not tg.stickers_enabled or not tg.stickers_chat_id:
            return

        if self._mqtt is None:
            logger.warning("MQTT не доступен, не могу отправить стикер в Telegram")
            return

        sticker_url = f"{settings.app.base_url}/files/{FileStorageDir.AI_GENERATED_STICKER}/{sticker_id}"
        caption = f"🎨 {chatter_name}: {prompt}"[:1024]
        request_id = f"sticker:{user.id}:{sticker_id}"

        topic = "telegram/send_document" if tg.stickers_mode == "document" else "telegram/send_photo"
        payload_key = "document_url" if tg.stickers_mode == "document" else "photo_url"

        await self._mqtt.publish(
            topic,
            {
                "request_id": request_id,
                "chat_id": tg.stickers_chat_id,
                payload_key: sticker_url,
                "caption": caption,
            },
        )
        logger.info("Стикер отправлен в Telegram для user_id=%s sticker_id=%s", user.id, sticker_id)
