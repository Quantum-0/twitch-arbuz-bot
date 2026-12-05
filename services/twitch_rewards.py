"""Список наград канала (Helix Get Custom Rewards) с кэшем в Redis на 10 минут.

Ручка ``GET /api/user/rewards`` идёт по цепочке кэш → Twitch → кэш, а панель
оверлеев читает тот же кэш для server-side рендера выпадающего списка наград
(docs/overlays.md).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from services.cache import Cache

if TYPE_CHECKING:
    from collections.abc import Sequence

    from twitchAPI.object.api import CustomReward

    from database.models import User
    from twitch.client.twitch import Twitch

REWARDS_CACHE_TTL_S = 10 * 60


def rewards_cache_key(twitch_id: str) -> str:
    return f"twitch:rewards:{twitch_id}"


def _serialize(rewards: Sequence[CustomReward]) -> list[dict[str, Any]]:
    return [{"id": r.id, "title": r.title, "cost": r.cost, "is_enabled": r.is_enabled} for r in rewards]


async def read_cached_rewards(cache: Cache, twitch_id: str) -> list[dict[str, Any]] | None:
    """Награды из кэша; None — кэш холодный или испорчен. Twitch не вызывается."""
    raw = await cache.get_str(rewards_cache_key(twitch_id))
    if raw is None:
        return None
    try:
        cached = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return cached if isinstance(cached, list) else None


async def get_channel_rewards(
    cache: Cache, twitch: Twitch, user: User, *, force_refresh: bool = False
) -> list[dict[str, Any]]:
    """Награды канала: кэш → Helix → кэш.

    ``force_refresh`` игнорирует кэш и перезаписывает его (кнопка-рефреш в панели:
    ``/api/user/rewards?force_refresh=1``). Ошибки Twitch прокидываются вызывающему коду.
    """
    if not force_refresh:
        cached = await read_cached_rewards(cache, user.twitch_id)
        if cached is not None:
            return cached
    items = _serialize(await twitch.list_rewards(user))
    await cache.set_str(
        rewards_cache_key(user.twitch_id), json.dumps(items, ensure_ascii=False), ttl=REWARDS_CACHE_TTL_S
    )
    return items
