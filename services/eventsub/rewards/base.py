"""Общий контракт обработчиков наград: зависимости, действия над выкупом, диспетчер.

Выкуп награды (``channel.channel_points_custom_reward_redemption.add``) обрабатывает
класс с интерфейсом ``RewardHandler`` — по одному на фичу бота (мемкоины, ИИ-стикер,
TTS). ``RewardDispatcher`` находит обработчик по ``reward_id``, применяет бан-гейт
и единый контракт ошибок ``RewardRedemptionProcessingError``.
"""

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from opentelemetry import trace
from sqlalchemy.ext.asyncio import AsyncSession
from twitchAPI.type import TwitchResourceNotFound

from database.models import User
from schemas.api import StatsType
from schemas.enums import BanFeature
from schemas.twitch import PointRewardRedemptionWebhookSchema
from services.bans import BanService
from services.cache import Cache
from services.eventsub.users import load_user
from services.sse_manager import SSEManager
from services.statistics import StatisticsService
from services.stickers import ModerationBlockedException, RewardRedemptionProcessingError
from services.telegram_gateway import TelegramGateway
from twitch.chat.bot import ChatBot
from twitch.client.twitch import Twitch
from utils.observability import spawn_logged_task

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


def inc_reward(statistics: StatisticsService | None, subtype: str, type_: StatsType) -> None:
    """Fire-and-forget инкремент счётчика наград (без if-обёрток в вызывающем коде)."""
    if statistics is not None:
        statistics.inc(type_, subtype=subtype)


@dataclass(frozen=True)
class RewardDeps:
    """Зависимости, общие для всех обработчиков наград."""

    chat: ChatBot
    sse: SSEManager
    actions: "RedemptionActions"
    statistics: StatisticsService | None = None


class RedemptionActions:
    """Статус выкупа в Twitch, деактивация награды и авто-фикс «автоматически выполнять»."""

    def __init__(self, twitch: Twitch, cache: Cache | None = None, telegram: TelegramGateway | None = None) -> None:
        self._twitch = twitch
        self._cache = cache
        self._telegram = telegram if telegram is not None else TelegramGateway(None)

    async def cancel(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        """Отменить выкуп — баллы возвращаются зрителю."""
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
            # дублей вебхука. notify_autofulfill отличает эти случаи
            # по фактическому флагу награды.
            self._notify_autofulfill_in_background(user, payload)

    async def fulfill(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        """Подтвердить выкуп — баллы списаны."""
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
            self._notify_autofulfill_in_background(user, payload)

    async def disable_reward(self, user: User, reward_id: str | UUID) -> None:
        """Деактивировать награду на Twitch — зрители больше не могут её выкупить.

        Вызывается, когда фича за наградой отключена (у мемкоинов — нет OAuth-токена
        Memealerts): иначе каждый новый выкуп отбивался бы возвратом баллов. Стример
        может включить награду снова — первый же выкуп вернёт её сюда.
        Сбой не пробрасывается: выкуп к этому моменту уже отменён, следующий выкуп
        повторит попытку.
        """
        try:
            await self._twitch.disable_reward(user, reward_id)
        except TwitchResourceNotFound:
            # Награда уже удалена на стороне Twitch — деактивировать нечего.
            logger.warning(
                "Награда не найдена на Twitch, деактивация пропущена: reward=%s user_id=%s",
                reward_id,
                user.twitch_id,
            )
            return
        except Exception:
            logger.error(
                "Не удалось деактивировать награду: reward=%s user_id=%s", reward_id, user.twitch_id, exc_info=True
            )
            return
        logger.info("Награда деактивирована: reward=%s user_id=%s", reward_id, user.twitch_id)

    def _notify_autofulfill_in_background(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        reward_id = payload.subscription.condition.reward_id
        spawn_logged_task(
            self.notify_autofulfill(user, reward_id),
            name=f"eventsub:reward_autofulfill:{user.twitch_id}",
        )

    _REWARD_AUTOFULFILL_REDIS_KEY = "reward_autofulfill_notified"
    _REWARD_AUTOFULFILL_TTL_SECONDS = 24 * 60 * 60
    _REWARD_AUTOFULFILL_TEXT = (
        "У награды Twitch было включено «автоматически выполнять» — бот не мог "
        "подтверждать и возвращать баллы за неё. Мы выключили эту галочку сами. "
        "Проверьте настройки награды в панели: bot.quantum0.ru"
    )

    async def notify_autofulfill(self, user: User, reward_id: str | UUID) -> None:
        """Авто-фикс «автоматически выполнять» у награды + TG-уведомление.

        Вызывается fire-and-forget из обработчиков ``TwitchResourceNotFound`` в
        ``cancel`` / ``fulfill``. Порядок:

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

            await self._telegram.send_message(
                chat_id, self._REWARD_AUTOFULFILL_TEXT, request_id=f"reward_autofulfill:{user.twitch_id}"
            )
            logger.info("Авто-фикс «автоматически выполнять»: reward=%s user_id=%s", reward_id, user.twitch_id)
        except Exception:
            logger.error(
                "notify_autofulfill: ошибка user_id=%s reward=%s",
                user.twitch_id,
                reward_id,
                exc_info=True,
            )


class RewardHandler(ABC):
    """Обработчик награды одной фичи бота.

    Атрибуты класса описывают место награды в общих механизмах диспетчера:

    - ``ban_feature`` — фича бана, действующая на выкупающего зрителя (``None`` — бан-гейт
      не применяется); ``ban_stats`` — счётчик, куда пишется блокировка;
    - ``moderation_stats`` — счётчик ``failed_on_moderation`` для наград с модерацией.
    """

    ban_feature: BanFeature | None = None
    ban_stats: StatsType | None = None
    moderation_stats: StatsType | None = None

    def __init__(self, deps: RewardDeps) -> None:
        self._chat = deps.chat
        self._sse = deps.sse
        self._actions = deps.actions
        self._statistics = deps.statistics

    def _inc(self, subtype: str, type_: StatsType) -> None:
        inc_reward(self._statistics, subtype, type_)

    @abstractmethod
    def matches(self, user: User, reward_id: str | UUID) -> bool:
        """Награда ``reward_id`` принадлежит этой фиче у стримера ``user``."""

    @abstractmethod
    async def handle(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        """Обработать выкуп.

        ``RewardRedemptionProcessingError`` можно поднимать напрямую: диспетчер отправит
        ``chatbot_response`` в чат и отменит выкуп, если ``cancel_redemption``.
        """


class RewardDispatcher:
    """Выкуп награды: стример → обработчик по ``reward_id`` → бан-гейт → обработка."""

    def __init__(
        self,
        deps: RewardDeps,
        handlers: Sequence[RewardHandler],
        db_session_factory: Callable[[], AsyncSession],
        bans: BanService | None = None,
    ) -> None:
        self._chat = deps.chat
        self._actions = deps.actions
        self._statistics = deps.statistics
        self._handlers = tuple(handlers)
        self._db_session_factory = db_session_factory
        self._bans = bans

    @tracer.start_as_current_span("Twitch Eventsub: Reward redemption")
    async def handle_redemption(self, payload: PointRewardRedemptionWebhookSchema | dict[str, Any]) -> None:
        if isinstance(payload, dict):
            payload = PointRewardRedemptionWebhookSchema.model_validate(payload, by_name=True)
        user = await load_user(self._db_session_factory, payload.event.broadcaster_user_id)
        await self.dispatch(user, payload)

    async def dispatch(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        """Обработать выкуп ``payload`` на канале ``user`` (связи пользователя подгружены)."""
        handler = self._handler_for(user, payload.subscription.condition.reward_id)
        if await self._is_banned(user, payload, handler):
            await self._actions.cancel(user, payload)
            return
        try:
            await handler.handle(user, payload)
        except RewardRedemptionProcessingError as exc:
            if isinstance(exc, ModerationBlockedException) and handler.moderation_stats is not None:
                inc_reward(self._statistics, "failed_on_moderation", handler.moderation_stats)
            await self._chat.send_message(user, exc.chatbot_response)
            if exc.cancel_redemption:
                await self._actions.cancel(user, payload)

    def _handler_for(self, user: User, reward_id: str | UUID) -> RewardHandler:
        """Первый подходящий обработчик; последний в реестре (оверлей) подходит под любую награду."""
        return next(handler for handler in self._handlers if handler.matches(user, reward_id))

    async def _is_banned(self, user: User, payload: PointRewardRedemptionWebhookSchema, handler: RewardHandler) -> bool:
        """Забанен ли ВЫКУПАЮЩИЙ зритель по фиче этой награды.

        Фичи бана действуют на пользователя как на зрителя: global-бан блокирует
        награду во всех чатах, канальный — на канале выдавшего. Работа наград на
        собственном канале забаненного никаким баном не останавливается;
        ``site`` закрывает только доступ к сайту (``security_helpers``).
        Вызывающий код при True отменяет награду (баллы возвращаются зрителю).
        Побочный эффект: сообщение в чат и метрика.
        """
        if handler.ban_feature is None or self._bans is None:
            return False

        # Бан зрителя (global или канальный) по фиче этой награды.
        if not await self._bans.is_banned(str(payload.event.user_id), str(user.twitch_id), handler.ban_feature):
            return False

        logger.info(
            "Redemption by banned chatter %s (%s) cancelled", payload.event.user_login, handler.ban_feature.value
        )
        if handler.ban_stats is not None:
            inc_reward(self._statistics, "banned", handler.ban_stats)
        await self._chat.send_message(user, f"@{payload.event.user_login}, тебе ограничен доступ к этой награде хЪ")
        return True
