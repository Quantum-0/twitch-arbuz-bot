# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""services/cache_reset.py: классификация ключей Redis по сбрасываемым группам,
счётчики для /admin и сам сброс (docs/redis.md)."""

from fnmatch import fnmatchcase

import pytest
from redis.exceptions import RedisError

from schemas.api import AdminCacheGroupId as G
from services import cache_reset
from services.redis_state_manager import RedisStateManager
from tests.unit.fixtures.fake_redis import FakeRedis

# По ключу на каждый вид из реестра GROUPS
GROUP_KEYS: dict[G, tuple[str, ...]] = {
    G.TWITCH_API: (
        "cache:as_cached:get_streams:abc",
        "cache:twitch:rewards:123",
        "cache:profile:is_live:123",
        "cache:profile:followers:123",
        "twitch:app_access_token",
        "cache:steam:app_is_utility:42",
    ),
    G.WEB_CACHE: (
        "cache:bans:u:123",
        "cache:overlay_cmds:5:hi",
        "cache:landing:users_count",
        "cache:profile:tt_rank:streamer",
    ),
    G.RATE_LIMITS: (
        "rate_limit:custom_cmds:5:hi",
        "cache:shoutout:cd:123",
        "cache:shoutout:target:123",
        "cache:follow_admin_check:7",
        "cache:telegram:restart_notify_cd:7",
    ),
    G.EVENTSUB_MARKERS: (
        "cache:eventsub:overlay:123",
        "cache:eventsub:reward:alive:123",
        "cache:eventsub:reward:sub:123",
        "cache:reward_redemption:r1",
        "cache:revocation_notified:123",
        "cache:reward_autofulfill_notified:123:r1",
    ),
}
# Тот же расклад для ключей-множеств
GROUP_SETS: dict[G, tuple[str, ...]] = {G.TWITCH_API: ("cache:online_streams",), G.EVENTSUB_MARKERS: ()}
# Данные, а не кэш: несброшенная статистика, буфер метрик хоста, локи, grace-окно SSE
UNTOUCHABLE = (
    "statistics:bucket:2026-12-05T10:00:00",
    "statistics:channels:outgoing:2026-12-05T10:00:00",
    "server_metrics:buffer",
    "server_metrics:prev",
    "server_metrics:last",
    "pg_stats:prev",
    "twitch:refresh:7",
    "ma:refresh:7",
    "sse:grace:123:reward",
)
# Реестры каналов с подписками: подходят под маску маркеров, но терять их нельзя
REGISTRIES = ("cache:eventsub:overlay:users", "cache:eventsub:reward:users")
STATE_KEYS = ("sm:chan:pants:-1:user", "sm:chan:bite:5:cooldown", "sm:other:lurk:5:default")


def seeded() -> FakeRedis:
    fake = FakeRedis()
    for keys in [*GROUP_KEYS.values(), UNTOUCHABLE]:
        for key in keys:
            fake.values[key] = "v"
    for keys in GROUP_SETS.values():
        for key in keys:
            fake.sets[key] = {"x"}
    for key in REGISTRIES:
        fake.sets[key] = {"123"}
    return fake


def all_keys(fake: FakeRedis) -> set[str]:
    return set(fake.values) | set(fake.sets) | set(fake.lists) | set(fake.hashes)


class BotStub:
    """ChatBot для сброса: активные чаттеры считаются в памяти."""

    def __init__(self, active: int = 4) -> None:
        self.active = active
        self.resets = 0

    def count_active_users(self) -> int:
        return self.active

    def reset_active_users(self) -> int:
        forgotten, self.active = self.active, 0
        self.resets += 1
        return forgotten


class TestRegistry:
    def test_every_enum_member_has_exactly_one_group(self):
        ids = [group.id for group in cache_reset.GROUPS]

        assert len(ids) == len(set(ids))
        assert set(ids) == set(G)

    @pytest.mark.parametrize(("group", "key"), [(g, k) for g, ks in GROUP_KEYS.items() for k in ks])
    def test_string_key_belongs_to_group(self, group, key):
        assert cache_reset.classify_key(key) == group

    @pytest.mark.parametrize(("group", "key"), [(g, k) for g, ks in GROUP_SETS.items() for k in ks])
    def test_set_key_belongs_to_group(self, group, key):
        assert cache_reset.classify_key(key) == group

    @pytest.mark.parametrize("key", UNTOUCHABLE)
    def test_data_keys_are_never_resettable(self, key):
        assert cache_reset.classify_key(key) is None

    @pytest.mark.parametrize("key", REGISTRIES)
    def test_subscription_registries_are_never_resettable(self, key):
        assert cache_reset.classify_key(key) is None

    def test_every_pattern_matches_a_real_key(self):
        """Страховка от опечатки в маске: каждая маска реестра ловит хотя бы один ключ."""
        keys = all_keys(seeded())

        for group in cache_reset.GROUPS:
            for pattern in group.patterns:
                assert any(fnmatchcase(key, pattern) for key in keys), pattern

    def test_only_scoped_state_groups_need_scope(self):
        assert [group.id for group in cache_reset.GROUPS if group.needs_scope] == [G.STATE_CHANNEL, G.STATE_USER]

    @pytest.mark.parametrize(
        ("group_ids", "channel", "user", "missing"),
        [
            ([G.STATE_CHANNEL, G.STATE_USER], "chan", "5", None),
            ([G.STATE_ALL, G.WEB_CACHE, G.TWITCH_API], None, None, None),
            ([G.STATE_CHANNEL, G.STATE_USER], None, "5", "Стейт команд — по каналу"),
            ([G.STATE_CHANNEL, G.STATE_USER], "chan", None, "Стейт команд — по пользователю"),
            # Пользователь не спасает группу, которой нужен канал, и наоборот
            ([G.STATE_CHANNEL], None, "5", "Стейт команд — по каналу"),
            ([G.STATE_USER], "chan", None, "Стейт команд — по пользователю"),
        ],
    )
    def test_missing_scope(self, group_ids, channel, user, missing):
        assert cache_reset.missing_scope(group_ids, channel=channel, user=user) == missing


class TestGetStats:
    async def test_counts_by_group_without_scope(self):
        fake = seeded()
        for key in STATE_KEYS:
            fake.values[key] = "v"
        for i in range(3):
            fake.sets[f"idx:user:{i}"] = set()

        stats = await cache_reset.get_stats(fake, RedisStateManager(fake), BotStub(active=4))

        for group, keys in GROUP_KEYS.items():
            assert stats.counts[group] == len(keys) + len(GROUP_SETS.get(group, ())), group
        assert stats.counts[G.STATE_ALL] == len(STATE_KEYS) + 3
        assert stats.counts[G.STATE_CHANNEL] is None  # область не задана
        assert stats.counts[G.STATE_USER] is None
        assert stats.counts[G.USER_LIST] == 4
        assert stats.other == len(UNTOUCHABLE) + len(REGISTRIES)
        assert stats.total == len(all_keys(fake))

    async def test_scoped_counts(self):
        fake = seeded()
        sm = RedisStateManager(fake)
        await sm.set_state("v", channel="chan", user=5, command="bite")
        await sm.set_state("v", channel="chan", user=7, command="bite")
        await sm.set_state("v", channel="other", user=5, command="lurk")

        stats = await cache_reset.get_stats(fake, sm, BotStub(), channel="chan", user="5")

        assert stats.counts[G.STATE_CHANNEL] == 2
        assert stats.counts[G.STATE_USER] == 2


class TestReset:
    async def test_deletes_only_selected_groups(self):
        fake = seeded()
        before = all_keys(fake)

        results = await cache_reset.reset(fake, RedisStateManager(fake), BotStub(), [G.WEB_CACHE, G.RATE_LIMITS])

        assert [(r.id, r.deleted) for r in results] == [
            (G.WEB_CACHE, len(GROUP_KEYS[G.WEB_CACHE])),
            (G.RATE_LIMITS, len(GROUP_KEYS[G.RATE_LIMITS])),
        ]
        assert all_keys(fake) == before - set(GROUP_KEYS[G.WEB_CACHE]) - set(GROUP_KEYS[G.RATE_LIMITS])

    async def test_eventsub_markers_keep_subscription_registries(self):
        fake = seeded()

        results = await cache_reset.reset(fake, RedisStateManager(fake), BotStub(), [G.EVENTSUB_MARKERS])

        assert results[0].deleted == len(GROUP_KEYS[G.EVENTSUB_MARKERS])
        assert set(REGISTRIES) <= all_keys(fake)

    @pytest.mark.parametrize("group", list(GROUP_KEYS))
    async def test_data_and_other_groups_survive_any_single_reset(self, group):
        fake = seeded()
        before = all_keys(fake)

        await cache_reset.reset(fake, RedisStateManager(fake), BotStub(), [group])

        assert all_keys(fake) == before - set(GROUP_KEYS[group]) - set(GROUP_SETS.get(group, ()))
        assert set(REGISTRIES) <= all_keys(fake)

    async def test_state_channel_goes_through_state_manager(self):
        fake = seeded()
        sm = RedisStateManager(fake)
        await sm.set_state("v", channel="chan", user=5, command="bite")
        await sm.set_state("v", channel="chan", command="bite")
        await sm.set_state("v", channel="chan", user=5, command="lurk")
        await sm.set_state("v", channel="other", user=5, command="bite")

        results = await cache_reset.reset(fake, sm, BotStub(), [G.STATE_CHANNEL], channel="chan")

        assert results[0].deleted == 3
        assert "sm:other:bite:5:default" in fake.values
        assert not [key for key in fake.values if key.startswith("sm:chan:")]
        assert await fake.smembers("idx:channel:chan") == set()
        assert await fake.smembers("idx:command:bite") == {"sm:other:bite:5:default"}
        assert await fake.smembers("idx:user:5") == {"sm:other:bite:5:default"}

    async def test_state_user_and_state_all(self):
        fake = seeded()
        sm = RedisStateManager(fake)
        await sm.set_state("v", channel="chan", user=5, command="bite")
        await sm.set_state("v", channel="other", user=7, command="bite")

        results = await cache_reset.reset(fake, sm, BotStub(), [G.STATE_USER], user="5")

        assert results[0].deleted == 1
        assert "sm:other:bite:7:default" in fake.values

        results = await cache_reset.reset(fake, sm, BotStub(), [G.STATE_ALL])

        assert results[0].deleted == 1
        assert not [key for key in all_keys(fake) if key.startswith(("sm:", "idx:"))]

    async def test_user_list_resets_memory_not_redis(self):
        fake = seeded()
        before = all_keys(fake)
        bot = BotStub(active=7)

        results = await cache_reset.reset(fake, RedisStateManager(fake), bot, [G.USER_LIST])

        assert results[0].deleted == 7
        assert bot.active == 0
        assert bot.resets == 1
        assert all_keys(fake) == before

    async def test_results_follow_request_order_without_duplicates(self):
        fake = seeded()

        results = await cache_reset.reset(
            fake, RedisStateManager(fake), BotStub(), [G.RATE_LIMITS, G.STATE_ALL, G.RATE_LIMITS]
        )

        assert [r.id for r in results] == [G.RATE_LIMITS, G.STATE_ALL]

    async def test_empty_groups_report_zero(self):
        fake = FakeRedis()

        results = await cache_reset.reset(fake, RedisStateManager(fake), BotStub(active=0), list(G))

        assert [r.deleted for r in results] == [0] * len(G)

    async def test_redis_error_propagates(self):
        class DownRedis(FakeRedis):
            async def scan_iter(self, match=None, count=None):
                raise RedisError("connection lost")
                yield  # unreachable: превращает метод в асинхронный генератор

        with pytest.raises(RedisError):
            await cache_reset.reset(DownRedis(), RedisStateManager(DownRedis()), BotStub(), [G.WEB_CACHE])
