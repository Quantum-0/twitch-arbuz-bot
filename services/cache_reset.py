"""Админский сброс кэша и стейта Redis (секция на /admin, docs/redis.md).

Реестр ``GROUPS`` — единственная точка правды о том, какие данные Redis можно
сбрасывать и как они сгруппированы. Ключ, не попавший ни в одну группу, — это
данные, а не кэш (статистика, метрики хоста, локи на refresh токенов), и он не
трогается никогда. Заводя новый вид ключей в Redis, определите его в подходящую
группу (или осознанно оставьте несбрасываемым) и обновите таблицу в docs/redis.md.
"""

from __future__ import annotations

import fnmatch
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import redis.asyncio as aioredis

from schemas.api import AdminCacheGroupId

if TYPE_CHECKING:
    from services.redis_state_manager import RedisStateManager
    from twitch.chat.bot import ChatBot

# Шаг SCAN и порция удаления: keyspace обходится за минимум roundtrip'ов, а удаление
# идёт батчами — без одного блокирующего DEL на всё сразу
_SCAN_COUNT = 1000
_DELETE_BATCH_SIZE = 500


@dataclass(frozen=True)
class CacheGroup:
    id: AdminCacheGroupId
    title: str
    description: str
    # Glob-маски имён ключей; ключи всех групп с масками собираются одним SCAN
    patterns: tuple[str, ...] = ()
    # Ключи, подходящие под маску, но не сбрасываемые (реестры, которые нельзя терять)
    exclude: tuple[str, ...] = ()
    # Стейт команд считается и сбрасывается через StateManager, а не по маскам
    state_scope: Literal["all", "channel", "user"] | None = None

    @property
    def needs_scope(self) -> bool:
        return self.state_scope in ("channel", "user")


GROUPS: tuple[CacheGroup, ...] = (
    CacheGroup(
        id=AdminCacheGroupId.STATE_ALL,
        title="Стейт команд — всё",
        description=(
            "Весь стейт чат-бота по всем каналам: кулдауны, лурк, запоминаемые результаты, идущие розыгрыши трусов"
        ),
        state_scope="all",
    ),
    CacheGroup(
        id=AdminCacheGroupId.STATE_CHANNEL,
        title="Стейт команд — по каналу",
        description="Стейт команд одного канала: кулдауны и состояние всех пользователей канала",
        state_scope="channel",
    ),
    CacheGroup(
        id=AdminCacheGroupId.STATE_USER,
        title="Стейт команд — по пользователю",
        description="Стейт команд одного пользователя по всем каналам (twitch ID либо логин)",
        state_scope="user",
    ),
    CacheGroup(
        id=AdminCacheGroupId.USER_LIST,
        title="Активные зрители (UserListManager)",
        description=(
            "Списки активных чаттеров. Живут в памяти процесса, а не в Redis; заново наполняются сообщениями чата"
        ),
    ),
    CacheGroup(
        id=AdminCacheGroupId.TWITCH_API,
        title="Ответы API Twitch и Steam",
        description=(
            "Кэш ответов внешних API: токен приложения, награды канала, онлайн-стримы,"
            " данные профиля (онлайн-статус, фолловеры), признаки утилит Steam"
        ),
        patterns=(
            "cache:as_cached:*",
            "cache:twitch:*",
            "cache:online_streams",
            "cache:profile:is_live:*",
            "cache:profile:followers:*",
            "twitch:app_access_token",
            "cache:steam:*",
        ),
    ),
    CacheGroup(
        id=AdminCacheGroupId.WEB_CACHE,
        title="Кэш страниц",
        description=(
            "Кэш страниц сайта: баны пользователей, временные команды оверлеев, счётчик лендинга,"
            " ранг twitchtracker в профиле"
        ),
        patterns=("cache:bans:*", "cache:overlay_cmds:*", "cache:landing:*", "cache:profile:tt_rank:*"),
    ),
    CacheGroup(
        id=AdminCacheGroupId.RATE_LIMITS,
        title="Рейт-лимиты и кулдауны",
        description=(
            "Счётчики рейт-лимитов API и кулдауны уведомлений (шаутауты, проверки фоллоу,"
            " перезапуски стрима); после сброса считаются с нуля"
        ),
        patterns=(
            "rate_limit:*",
            "cache:shoutout:*",
            "cache:follow_admin_check:*",
            "cache:telegram:restart_notify_cd:*",
        ),
    ),
    CacheGroup(
        id=AdminCacheGroupId.EVENTSUB_MARKERS,
        title="Маркеры EventSub",
        description=(
            "Heartbeat оверлеев, отметки «подписка есть», ключи дедупа выкупов наград и отзывов"
            " подписок; реестры подписок не трогаются"
        ),
        patterns=(
            "cache:eventsub:*",
            "cache:reward_redemption:*",
            "cache:revocation_notified:*",
            "cache:reward_autofulfill_notified:*",
        ),
        # Реестры каналов с подписками: без них фоновые джобы не найдут подписки,
        # которые сами потом не удалятся (services/overlay_eventsub_cleanup.py, reward_eventsub.py)
        exclude=("cache:eventsub:overlay:users", "cache:eventsub:reward:users"),
    ),
)

GROUPS_BY_ID: dict[AdminCacheGroupId, CacheGroup] = {group.id: group for group in GROUPS}


@dataclass(frozen=True)
class ResetResult:
    id: AdminCacheGroupId
    deleted: int


def _matches(group: CacheGroup, key: str) -> bool:
    return key not in group.exclude and any(fnmatch.fnmatchcase(key, pattern) for pattern in group.patterns)


def classify_key(key: str) -> AdminCacheGroupId | None:
    """Группа, к которой относится ключ, или ``None`` — ключ несбрасываемый."""
    for group in GROUPS:
        if _matches(group, key):
            return group.id
    return None


def missing_scope(group_ids: Sequence[AdminCacheGroupId], *, channel: str | None, user: str | None) -> str | None:
    """Название первой группы, которой не хватило области сброса; ``None`` — все заданы."""
    for group_id in group_ids:
        group = GROUPS_BY_ID[group_id]
        if (group.state_scope == "channel" and not channel) or (group.state_scope == "user" and not user):
            return group.title
    return None


@dataclass(frozen=True)
class CacheStats:
    counts: dict[AdminCacheGroupId, int | None]  # None — у группы не задана область (канал/пользователь)
    other: int  # несбрасываемые ключи
    total: int  # все ключи Redis


async def get_stats(
    redis: aioredis.Redis,
    state_manager: RedisStateManager,
    chat_bot: ChatBot,
    *,
    channel: str | None = None,
    user: str | None = None,
) -> CacheStats:
    """Число записей в каждой группе, несбрасываемых («прочих») и всех ключей.

    Один SCAN по keyspace; стейт команд считает сам StateManager — у области канала
    и пользователя свои ключи.
    """
    # Группы с областью (канал/пользователь) до её задания не посчитаны
    counts: dict[AdminCacheGroupId, int | None] = {group.id: None if group.needs_scope else 0 for group in GROUPS}
    by_patterns: dict[AdminCacheGroupId, int] = {}
    other = 0
    index_keys = 0
    total = 0
    async for key in redis.scan_iter(count=_SCAN_COUNT):
        total += 1
        if key.startswith("idx:"):
            index_keys += 1
        elif not key.startswith("sm:"):
            group_id = classify_key(key)
            if group_id is None:
                other += 1
            else:
                by_patterns[group_id] = by_patterns.get(group_id, 0) + 1
    counts.update(by_patterns)
    counts[AdminCacheGroupId.STATE_ALL] = index_keys + await _count(state_manager.iter_state_keys())
    if channel:
        counts[AdminCacheGroupId.STATE_CHANNEL] = await _count(state_manager.iter_state_keys(channel=channel))
    if user:
        counts[AdminCacheGroupId.STATE_USER] = await _count(state_manager.iter_state_keys(user=user))
    counts[AdminCacheGroupId.USER_LIST] = chat_bot.count_active_users()
    return CacheStats(counts=counts, other=other, total=total)


async def _count(keys: AsyncIterator[str]) -> int:
    total = 0
    async for _ in keys:
        total += 1
    return total


async def _delete_pattern_groups(redis: aioredis.Redis, groups: Sequence[CacheGroup]) -> dict[AdminCacheGroupId, int]:
    """Удалить ключи групп с масками (один SCAN на все) → число удалённых по группам."""
    if not groups:
        return {}
    doomed: dict[AdminCacheGroupId, list[str]] = {group.id: [] for group in groups}
    async for key in redis.scan_iter(count=_SCAN_COUNT):
        group_id = classify_key(key)
        if group_id in doomed:
            doomed[group_id].append(key)
    for group in groups:
        keys = doomed[group.id]
        for start in range(0, len(keys), _DELETE_BATCH_SIZE):
            await redis.delete(*keys[start : start + _DELETE_BATCH_SIZE])
    return {group.id: len(doomed[group.id]) for group in groups}


async def reset(
    redis: aioredis.Redis,
    state_manager: RedisStateManager,
    chat_bot: ChatBot,
    group_ids: Sequence[AdminCacheGroupId],
    *,
    channel: str | None = None,
    user: str | None = None,
) -> list[ResetResult]:
    """Сбросить выбранные группы; области должны быть проверены до вызова (``missing_scope``).

    Ошибки Redis пробрасывает: к этому моменту часть групп может уже быть сброшена.
    """
    selected = [GROUPS_BY_ID[group_id] for group_id in dict.fromkeys(group_ids)]
    deleted = await _delete_pattern_groups(redis, [group for group in selected if group.patterns])
    for group in selected:
        if group.state_scope == "channel":
            deleted[group.id] = await state_manager.reset_state(channel=channel)
        elif group.state_scope == "user":
            deleted[group.id] = await state_manager.reset_state(user=user)
        elif group.state_scope == "all":
            deleted[group.id] = await state_manager.reset_state()
        elif group.id == AdminCacheGroupId.USER_LIST:
            deleted[group.id] = chat_bot.reset_active_users()
    return [ResetResult(group.id, deleted[group.id]) for group in selected]
