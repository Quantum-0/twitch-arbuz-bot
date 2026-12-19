"""EventSub revocation: Twitch отозвал подписку — отключаем соответствующий функционал."""

import logging
from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import TelegramSettings, TwitchUserSettings, User
from schemas.twitch import EventSubRevocationSchema, WebhookSubscriptionRevocationConditionSchema
from services import reward_eventsub
from services.cache import Cache
from services.eventsub.users import load_user
from services.reward_eventsub import is_channel_wide_reward_subscription
from services.sse_manager import SSEManager
from services.telegram_gateway import TelegramGateway
from twitch.client.twitch import Twitch
from utils.observability import spawn_logged_task

logger = logging.getLogger(__name__)


class RevocationService:
    def __init__(
        self,
        twitch: Twitch,
        sse: SSEManager,
        db_session_factory: Callable[[], AsyncSession],
        cache: Cache | None = None,
        telegram: TelegramGateway | None = None,
    ) -> None:
        self._twitch = twitch
        self._sse = sse
        self._db_session_factory = db_session_factory
        self._cache = cache
        self._telegram = telegram if telegram is not None else TelegramGateway(None)

    async def _load_user(self, id_or_login: str | int) -> User:
        return await load_user(self._db_session_factory, id_or_login)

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
            spawn_logged_task(
                self.notify_revocation(broadcaster_id, payload.subscription.type),
                name=f"eventsub:revocation_notify:{broadcaster_id}",
            )

    async def _handle_reward_subscription_revocation(
        self, condition: WebhookSubscriptionRevocationConditionSchema
    ) -> None:
        """Twitch отозвал подписку «на все награды» канала: забыть отметку и, пока
        оверлей жив, создать подписку заново."""
        if condition.broadcaster_user_id is None or self._cache is None:
            return
        twitch_id = str(condition.broadcaster_user_id)
        logger.warning("EventSub revocation: подписка «на все награды» отозвана, channel=%s", twitch_id)
        await reward_eventsub.on_revoked(self._cache, self._twitch, self._sse, twitch_id)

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
            user = await self._load_user(user_id)
            tg: TelegramSettings | None = user.telegram

            if kind in self._REVOCATION_STREAM_TYPES:
                from services.telegram_integration import disable_stream_notification

                await disable_stream_notification(user.id, self._db_session_factory)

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
            await self._telegram.send_message(chat_id, text, request_id=f"revocation:{user_id}")
            logger.info("Revocation-уведомление отправлено: user_id=%s kind=%s", user_id, kind)
        except Exception:
            logger.error("notify_revocation: ошибка отправки уведомления user_id=%s", user_id, exc_info=True)
