"""Рейд в канал: событие для оверлея и авто-shoutout рейдера с очередью на кулдаунах Twitch."""

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from opentelemetry import trace
from sqlalchemy.ext.asyncio import AsyncSession
from twitchAPI.type import TwitchAPIException

from database.models import TwitchUserSettings, User
from schemas.twitch import RaidWebhookSchema
from services.cache import Cache
from services.eventsub.users import load_user
from services.sse_manager import SSEManager
from twitch.client.twitch import ShoutoutResult, ShoutoutStatus, Twitch
from utils.enums import SSEChannel

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class RaidService:
    """Обработчик ``channel.raid``. Фоновый запуск — забота роутера (``handle_raid`` — обычная корутина)."""

    def __init__(
        self,
        twitch: Twitch,
        sse: SSEManager,
        db_session_factory: Callable[[], AsyncSession],
        cache: Cache | None = None,
    ) -> None:
        self._twitch = twitch
        self._sse = sse
        self._db_session_factory = db_session_factory
        self._cache = cache
        # Кулдаун-очередь авто-shoutout (один процесс uvicorn): сериализация
        # отправок и счётчик отложенных попыток на канал.
        self._shoutout_locks: dict[str, asyncio.Lock] = {}
        self._shoutout_pending: dict[str, int] = {}

    async def _load_user(self, id_or_login: str | int) -> User:
        return await load_user(self._db_session_factory, id_or_login)

    @tracer.start_as_current_span("Twitch Eventsub: Raid")
    async def handle_raid(self, payload: RaidWebhookSchema | dict[str, Any]) -> None:
        if isinstance(payload, dict):
            payload = RaidWebhookSchema.model_validate(payload, by_name=True)

        user = await self._load_user(payload.event.to_broadcaster_user_id)
        user_settings: TwitchUserSettings = user.settings

        broadcaster_id = payload.event.to_broadcaster_user_id
        if await self._sse.has_clients(broadcaster_id, SSEChannel.TWITCH_EVENTS):
            event = json.dumps(
                {"type": "raid", "user": payload.event.from_broadcaster_user_name, "count": payload.event.viewers},
                ensure_ascii=False,
            )
            await self._sse.broadcast(broadcaster_id, SSEChannel.TWITCH_EVENTS, event)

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
