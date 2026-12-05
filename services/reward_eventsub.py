"""EventSub-подписка «на все награды канала» для SSE-канала reward (docs/overlays.md).

Подписка ``channel.channel_points_custom_reward_redemption.add`` без ``reward_id``
живёт, пока у канала открыто хотя бы одно SSE-соединение канала reward, и снимается
через несколько минут после закрытия последнего. «Живость» отмечает сам SSE-цикл
(routers/sse.py), клиентского heartbeat нет.

Состояние в Redis (через Cache, с префиксом ``cache:``):
  ``eventsub:reward:alive:{twitch_id}`` — канал жив, продлевается каждые 15 с (ALIVE_TTL_S);
  ``eventsub:reward:sub:{twitch_id}`` — id подписки на Twitch (SUB_MARKER_TTL_S): пока
  отметка жива, Twitch не переспрашивается;
  ``eventsub:reward:users`` — каналы с подпиской (для минутной уборки и остановки сервиса).

После потери данных Redis всё восстанавливается само: SSE-цикл замечает пропавшую
отметку на ближайшем тике, а осиротевшие подписки снимает часовой reconcile.

Сервис однопроцессный, поэтому гонки «уборка против повторного открытия» закрыты
замками канала: «обеспечить подписку» и «снять подписку» не выполняются одновременно.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from typing import TYPE_CHECKING, Any

import httpx
from twitchAPI.type import TwitchResourceNotFound

from services.cache import Cache
from utils.enums import REWARD_REDEMPTION_SUB_TYPE, SSEChannel

if TYPE_CHECKING:
    from services.sse_manager import SSEManager
    from twitch.client.twitch import Twitch

logger = logging.getLogger(__name__)

# Ключ «канал жив»: SSE-цикл продлевает его на каждом heartbeat-тике (15 с).
# Запас в 3 минуты переживает обычный рестарт сервиса, пока OBS переподключается,
# и задаёт лаг на удаление подписки после закрытия оверлея.
ALIVE_TTL_S = 3 * 60
# Отметка «подписка есть» (хранит id подписки). Пока не истекла, Twitch не
# переспрашиваем; после — ближайший тик заметит молча отозванную подписку.
SUB_MARKER_TTL_S = 30 * 60
USERS_SET_TTL_S = 24 * 60 * 60
# Раз во столько heartbeat-тиков SSE-цикла (15 с) перепроверяется живая отметка.
# Пропавшую отметку (рестарт Redis, гонка с уборкой) лечит ближайший тик.
ENSURE_EVERY_TICKS = 20
# Пауза после сбоя Twitch: пока он недоступен, не переспрашивать каждые 15 с.
ENSURE_RETRY_DELAY_S = 60
# Бюджет на снятие подписок при остановке сервиса: остановка не должна висеть на Twitch.
SHUTDOWN_BUDGET_S = 5.0

_ALIVE_KEY = "eventsub:reward:alive:{}"
_SUB_KEY = "eventsub:reward:sub:{}"
_USERS_SET = "eventsub:reward:users"

_channel_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_users_lock = asyncio.Lock()
_ensure_blocked_until: dict[str, float] = {}


def is_channel_wide_reward_subscription(subscription: Any) -> bool:
    """Подписка «на все награды»: тип — выкуп наград, а в условии нет ``reward_id``.

    ``subscription.condition`` — dict (ответ Helix) или pydantic-модель (webhook).
    """
    if getattr(subscription, "type", None) != REWARD_REDEMPTION_SUB_TYPE:
        return False
    condition: Any = getattr(subscription, "condition", None)
    if not isinstance(condition, dict):
        condition = condition.model_dump() if hasattr(condition, "model_dump") else {}
    return condition.get("broadcaster_user_id") is not None and condition.get("reward_id") is None


def _decode(values: set[Any]) -> set[str]:
    return {v.decode() if isinstance(v, bytes) else str(v) for v in values}


async def _users(cache: Cache) -> set[str]:
    return _decode(await cache.get_set(_USERS_SET))


async def _remember_user(cache: Cache, twitch_id: str) -> None:
    async with _users_lock:
        users = await _users(cache)
        users.add(str(twitch_id))
        await cache.set_set(_USERS_SET, users, ttl=USERS_SET_TTL_S)


async def _forget_user(cache: Cache, twitch_id: str) -> None:
    async with _users_lock:
        users = await _users(cache)
        users.discard(str(twitch_id))
        await cache.set_set(_USERS_SET, users, ttl=USERS_SET_TTL_S)


async def keep_alive(cache: Cache, twitch_id: str) -> None:
    await cache.set_str(_ALIVE_KEY.format(twitch_id), "1", ttl=ALIVE_TTL_S)


async def is_alive(cache: Cache, ssem: SSEManager, twitch_id: str) -> bool:
    """Канал жив, пока SSE-цикл продлевает ключ или в памяти висит его соединение.

    Вторая проверка — страховка на окно между рестартом Redis (ключ потерян) и
    ближайшим продлением (до 15 с): живой оверлей не должен потерять подписку.
    """
    if await cache.get_str(_ALIVE_KEY.format(twitch_id)) is not None:
        return True
    return twitch_id.isdigit() and await ssem.has_clients(int(twitch_id), SSEChannel.REWARD)


async def _unsubscribe(twitch: Twitch, sub_id: str) -> None:
    try:
        await twitch.unsubscribe_event_sub(sub_id)
    except TwitchResourceNotFound:
        pass  # Twitch уже снял подписку сам (revocation)
    except Exception:
        logger.warning("reward_eventsub: не удалось снять подписку %s", sub_id, exc_info=True)


async def _create_subscription(twitch: Twitch, twitch_id: str) -> str:
    try:
        return await twitch.subscribe_channel_rewards(twitch_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 409:
            raise
        # Гонка: параллельное подключение уже создало такую же подписку — забираем её.
        found = await twitch.find_channel_reward_subscriptions(twitch_id)
        if not found:
            raise
        return str(found[0]["id"])


async def ensure_subscription(cache: Cache, twitch: Twitch, twitch_id: str, *, force: bool = False) -> None:
    """Подписка «на все награды» канала существует, отметка о ней продлена.

    Пока жива отметка, Twitch не переспрашивается (``force`` — переспросить всё равно,
    для периодической сверки). Иначе — ищем подписку на Twitch: активную запоминаем,
    сломанные и дубли снимаем, при отсутствии создаём. Ошибки прокидываются:
    вызывающий код решает, критичны ли они.
    """
    async with _channel_locks[twitch_id]:
        marker = _SUB_KEY.format(twitch_id)
        if not force and await cache.get_str(marker) is not None:
            return

        existing = await twitch.find_channel_reward_subscriptions(twitch_id)
        enabled = next((sub for sub in existing if sub.get("status") == "enabled"), None)
        for sub in existing:
            if enabled is None or sub["id"] != enabled["id"]:
                await _unsubscribe(twitch, sub["id"])
        sub_id = str(enabled["id"]) if enabled is not None else await _create_subscription(twitch, twitch_id)

        await cache.set_str(marker, sub_id, ttl=SUB_MARKER_TTL_S)
        await _remember_user(cache, twitch_id)


async def _ensure_after_failure_pause(cache: Cache, twitch: Twitch, twitch_id: str, *, force: bool = False) -> None:
    """``ensure_subscription`` с паузой после сбоя: Twitch недоступен — не долбим его каждым тиком."""
    if time.monotonic() < _ensure_blocked_until.get(twitch_id, 0.0):
        return
    try:
        await ensure_subscription(cache, twitch, twitch_id, force=force)
    except Exception:
        _ensure_blocked_until[twitch_id] = time.monotonic() + ENSURE_RETRY_DELAY_S
        raise


async def attach(cache: Cache, twitch: Twitch, twitch_id: str) -> None:
    """Открылось SSE-соединение канала reward: отметить канал живым и позаботиться о подписке.

    Ошибка подписки не мешает соединению: SSE-цикл перепроверит её на ближайшем тике.
    """
    await keep_alive(cache, twitch_id)
    try:
        await _ensure_after_failure_pause(cache, twitch, twitch_id)
    except Exception:
        logger.warning("reward_eventsub: не удалось обеспечить подписку канала %s", twitch_id, exc_info=True)


async def on_heartbeat_tick(cache: Cache, twitch: Twitch, twitch_id: str, tick: int) -> None:
    """Вызывается SSE-циклом канала reward на каждом таймауте ожидания события (15 с).

    Продлевает «живость» канала. Подписку сверяет с Twitch, когда отметки нет (рестарт
    Redis, снятая уборкой подписка — лечит за один тик), а при живой отметке — раз в
    ENSURE_EVERY_TICKS принудительно (молча отозванная подписка, потерянный revocation).
    """
    await keep_alive(cache, twitch_id)
    marker_gone = await cache.get_str(_SUB_KEY.format(twitch_id)) is None
    periodic = tick % ENSURE_EVERY_TICKS == 0
    if not marker_gone and not periodic:
        return
    try:
        await _ensure_after_failure_pause(cache, twitch, twitch_id, force=periodic)
    except Exception:
        logger.warning(
            "reward_eventsub: периодическая проверка подписки канала %s не удалась", twitch_id, exc_info=True
        )


async def _remove(cache: Cache, twitch: Twitch, twitch_id: str) -> None:
    """Снять подписку канала и убрать его отметки (вызывается под замком канала)."""
    marker = _SUB_KEY.format(twitch_id)
    sub_id = await cache.get_str(marker)
    if sub_id:
        await _unsubscribe(twitch, sub_id)
    else:
        # Отметка потеряна (Redis перезапускался) — ищем подписку на самом Twitch.
        for sub in await twitch.find_channel_reward_subscriptions(twitch_id):
            await _unsubscribe(twitch, sub["id"])
    await cache.delete(marker)
    await _forget_user(cache, twitch_id)


async def forget(cache: Cache, twitch: Twitch, twitch_id: str, *, ssem: SSEManager | None = None) -> bool:
    """Оверлей закрыт: снять подписку «на все награды» канала и убрать его отметки.

    ``ssem`` задан — под замком канала сначала перепроверяется живость: оверлей могли
    открыть, пока уборка шла до сюда. Возвращает True, если подписка снята.
    """
    async with _channel_locks[twitch_id]:
        if ssem is not None and await is_alive(cache, ssem, twitch_id):
            return False
        await _remove(cache, twitch, twitch_id)
        return True


async def cleanup_idle(cache: Cache, twitch: Twitch, ssem: SSEManager) -> int:
    """Каждую минуту: снять подписку каналам без живого SSE-соединения.

    Возвращает число снятых подписок.
    """
    removed = 0
    for twitch_id in sorted(await _users(cache)):
        try:
            if not await forget(cache, twitch, twitch_id, ssem=ssem):
                continue
            removed += 1
            logger.info("reward_eventsub: подписка «на все награды» снята, оверлей закрыт (channel=%s)", twitch_id)
        except Exception:
            logger.warning("reward_eventsub: cleanup_idle не удался для канала %s", twitch_id, exc_info=True)
    return removed


async def reconcile(cache: Cache, twitch: Twitch, ssem: SSEManager) -> int:
    """Раз в час: по списку самого Twitch снять подписки «на все награды» каналов без
    живого соединения.

    Страховка от осиротевших подписок, о которых Redis не знает (данные потеряны,
    пока оверлей был закрыт). Возвращает число снятых подписок.
    """
    removed = 0
    for sub in await twitch.find_channel_reward_subscriptions():
        twitch_id = str((sub.get("condition") or {}).get("broadcaster_user_id") or "")
        async with _channel_locks[twitch_id]:
            if await is_alive(cache, ssem, twitch_id):
                continue
            await _unsubscribe(twitch, sub["id"])
            await cache.delete(_SUB_KEY.format(twitch_id))
            await _forget_user(cache, twitch_id)
        removed += 1
        logger.info("reward_eventsub: осиротевшая подписка снята (channel=%s)", twitch_id)
    return removed


async def reset_markers(cache: Cache) -> None:
    """При старте сервиса забыть отметки «подписка есть».

    За время простоя Twitch мог отозвать подписку, и событие revocation дошло бы
    до выключенного сервиса. Первое же переподключение оверлея сверится с Twitch заново.
    """
    for twitch_id in await _users(cache):
        await cache.delete(_SUB_KEY.format(twitch_id))


async def on_revoked(cache: Cache, twitch: Twitch, ssem: SSEManager, twitch_id: str) -> None:
    """Twitch отозвал подписку «на все награды» канала: забыть отметку и, пока оверлей
    жив, создать подписку заново."""
    async with _channel_locks[twitch_id]:
        await cache.delete(_SUB_KEY.format(twitch_id))
    if not await is_alive(cache, ssem, twitch_id):
        return
    try:
        await _ensure_after_failure_pause(cache, twitch, twitch_id)
    except Exception:
        logger.warning(
            "reward_eventsub: не удалось пересоздать отозванную подписку канала %s", twitch_id, exc_info=True
        )


async def shutdown_cleanup(cache: Cache, twitch: Twitch) -> int:
    """Остановка сервиса: снять подписки всех каналов.

    Вместе с сервисом рвутся все SSE-соединения — ни один оверлей больше не держит
    подписку, а без уборки она провисела бы на Twitch всё время простоя. Открытые
    оверлеи получат подписку заново, когда сервис вернётся. Возвращает число снятых.
    """
    removed = 0
    for twitch_id in sorted(await _users(cache)):
        try:
            async with _channel_locks[twitch_id]:
                await _remove(cache, twitch, twitch_id)
            removed += 1
        except Exception:
            logger.warning(
                "reward_eventsub: не удалось снять подписку канала %s при остановке", twitch_id, exc_info=True
            )
    return removed
