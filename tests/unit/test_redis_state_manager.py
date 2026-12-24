# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Юнит-тесты RedisStateManager: кодирование значений, индексы, wildcard-удаления,
keyspace-listener очистки и устойчивость к RedisError."""

import asyncio
import json
from typing import Any

import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError

import services.redis_state_manager as rsm
from services.redis_state_manager import RedisStateManager, init_redis
from tests.unit.fixtures.fake_redis import FakePubSub, FakeRedis
from twitch.state_manager import COMMON_CHANNEL, COMMON_COMMAND, COMMON_USER, SMParam

KEY = "sm:chan:cmd:5:user"
DEFAULT_KEY = "sm:chan:cmd:5:default"
KEY2 = "sm:chan:cmd2:7:target_cooldown"
KEY3 = "sm:other:cmd:9:default"


@pytest.fixture
def fake() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def sm(fake: FakeRedis) -> RedisStateManager:
    return RedisStateManager(fake)


class TestEncodeDecode:
    async def test_encode_types(self):
        assert await RedisStateManager._encode_value(1.5) == "f1.5"
        assert await RedisStateManager._encode_value(42) == "i42"
        assert await RedisStateManager._encode_value("abc") == "sabc"
        assert sorted(json.loads((await RedisStateManager._encode_value({"a", "b"}))[1:])) == ["a", "b"]
        assert await RedisStateManager._encode_value(True) == "b1"
        assert await RedisStateManager._encode_value(False) == "b0"
        assert await RedisStateManager._encode_value(None) == ""

    async def test_encode_unsupported_raises(self):
        with pytest.raises(TypeError):
            await RedisStateManager._encode_value((1, 2))  # type: ignore[arg-type]

    async def test_decode_types(self):
        assert await RedisStateManager._decode_value("sabc") == "abc"
        assert await RedisStateManager._decode_value("f1.5") == 1.5
        assert await RedisStateManager._decode_value("i42") == 42
        assert await RedisStateManager._decode_value('j["a","b"]') == ["a", "b"]
        assert await RedisStateManager._decode_value("b1") is True
        assert await RedisStateManager._decode_value("b0") is False
        assert await RedisStateManager._decode_value("") is None

    async def test_decode_unknown_prefix_raises(self):
        with pytest.raises(TypeError):
            await RedisStateManager._decode_value("x123")

    async def test_decode_bytes(self):
        assert await RedisStateManager._decode_value(b"sabc") == "abc"

    def test_ensure_str(self):
        assert RedisStateManager._ensure_str(b"abc") == "abc"
        assert RedisStateManager._ensure_str("abc") == "abc"
        with pytest.raises(TypeError):
            RedisStateManager._ensure_str(42)  # type: ignore[arg-type]


class TestSetGetState:
    async def test_str_roundtrip_and_index_sets(self, fake, sm):
        await sm.set_state("target_name", channel="chan", user=5, command="cmd", param=SMParam.USER)

        assert await sm.get_state(channel="chan", user=5, command="cmd", param=SMParam.USER) == "target_name"
        assert fake.values[KEY] == "starget_name"
        # Ключ проиндексирован во всех четырёх idx-множествах
        assert await fake.smembers("idx:channel:chan") == {KEY}
        assert await fake.smembers("idx:command:cmd") == {KEY}
        assert await fake.smembers("idx:user:5") == {KEY}
        assert await fake.smembers("idx:param:user") == {KEY}

    async def test_default_ttl_applied(self, fake, sm):
        await sm.set_state("v", channel="chan", user=5, command="cmd")
        assert fake.ttls[KEY.replace(":user", ":default")] == 4 * 60 * 60

    async def test_custom_ttl(self, fake):
        sm2 = RedisStateManager(fake, default_ttl=60)
        await sm2.set_state("v", channel="chan", user=5, command="cmd")
        assert fake.ttls["sm:chan:cmd:5:default"] == 60

    async def test_per_call_ttl_overrides_default(self, fake, sm):
        """Явный ttl бьёт дефолтный: нужно для КД длиннее default_ttl
        (6-часовой КД смены трусов против 4-часового дефолта)."""
        await sm.set_state("v", channel="chan", user=5, command="cmd", ttl=6 * 60 * 60)
        assert fake.ttls["sm:chan:cmd:5:default"] == 6 * 60 * 60
        # Без ttl — по-прежнему дефолт менеджера
        await sm.set_state("v2", channel="chan", user=5, command="cmd", param=SMParam.COOLDOWN)
        assert fake.ttls["sm:chan:cmd:5:cooldown"] == 4 * 60 * 60

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(42, 42), (1.5, 1.5), (True, True), (False, False)],
    )
    async def test_typed_roundtrip(self, sm, value, expected):
        await sm.set_state(value, channel="chan", user=5, command="cmd")
        assert await sm.get_state(channel="chan", user=5, command="cmd") == expected

    async def test_set_roundtrips_to_list(self, sm):
        # set сериализуется в JSON и возвращается списком (потребители оборачивают set(...))
        await sm.set_state({"a", "b"}, channel="chan", user=5, command="cmd")
        result = await sm.get_state(channel="chan", user=5, command="cmd")
        assert isinstance(result, list)
        assert set(result) == {"a", "b"}

    async def test_bool_is_bool_not_int(self, sm):
        # Регрессия: раньше bool кодировался как int ("i1"), ветка "b" была мёртвой
        await sm.set_state(True, channel="chan", user=5, command="cmd")
        result = await sm.get_state(channel="chan", user=5, command="cmd")
        assert result is True
        assert isinstance(result, bool)

    async def test_set_none_deletes(self, fake, sm):
        await sm.set_state("v", channel="chan", user=5, command="cmd")
        await sm.set_state(None, channel="chan", user=5, command="cmd")
        assert await sm.get_state(channel="chan", user=5, command="cmd") is None
        assert "sm:chan:cmd:5:default" not in fake.values

    async def test_get_missing_returns_none(self, sm):
        assert await sm.get_state(channel="chan", user=5, command="cmd") is None

    async def test_common_defaults_key_format(self, fake, sm):
        await sm.set_state("v")
        assert "sm:COMMON:ALL_COMMANDS:-1:default" in fake.values
        assert await sm.get_state() == "v"
        assert COMMON_CHANNEL == "COMMON"
        assert COMMON_COMMAND == "ALL_COMMANDS"
        assert COMMON_USER == -1


CD_KEY = "sm:chan:cmd:5:cooldown"


async def take_cooldown_key(sm: RedisStateManager, value: float = 1000.0) -> bool:
    return await sm.set_state_nx(value, channel="chan", user=5, command="cmd", param=SMParam.COOLDOWN, ttl=300)


class TestSetStateNx:
    """``set_state_nx`` — занятие кулдауна одной командой ``SET NX EX``: проверка «ключа ещё нет»
    и запись неотделимы, поэтому два одновременных вызова не проходят оба (docs/redis.md)."""

    async def test_free_key_is_taken_with_ttl_and_indexes(self, fake, sm):
        assert await take_cooldown_key(sm, 1000.5) is True

        assert await sm.get_state(channel="chan", user=5, command="cmd", param=SMParam.COOLDOWN) == 1000.5
        assert fake.ttls[CD_KEY] == 300  # срок кулдауна, а не дефолтный TTL менеджера
        for index in ("idx:channel:chan", "idx:command:cmd", "idx:user:5", "idx:param:cooldown"):
            assert await fake.smembers(index) == {CD_KEY}

    async def test_taken_key_stays_with_its_owner(self, fake, sm):
        assert await take_cooldown_key(sm, 1000.0) is True

        assert await take_cooldown_key(sm, 2000.0) is False

        # Ни значение, ни срок первого владельца не тронуты
        assert await sm.get_state(channel="chan", user=5, command="cmd", param=SMParam.COOLDOWN) == 1000.0
        assert fake.ttls[CD_KEY] == 300

    async def test_expired_key_is_free_again(self, fake, sm):
        await take_cooldown_key(sm)
        del fake.values[CD_KEY]  # TTL истёк

        assert await take_cooldown_key(sm, 2000.0) is True
        assert await sm.get_state(channel="chan", user=5, command="cmd", param=SMParam.COOLDOWN) == 2000.0


class TestGetFromRedis:
    async def test_exact_key_hit(self, sm):
        await sm.set_state("v1", channel="chan", user=5, command="cmd")
        data = await sm.get_from_redis(channel="chan", command="cmd", user=5, param=SMParam.DEFAULT)
        assert data == {"sm:chan:cmd:5:default": "v1"}

    async def test_exact_key_miss(self, sm):
        assert await sm.get_from_redis(channel="chan", command="cmd", user=5, param=SMParam.DEFAULT) == {}

    async def test_by_channel(self, sm):
        await sm.set_state("v1", channel="chan", user=5, command="cmd", param=SMParam.USER)
        await sm.set_state("v2", channel="chan", user=7, command="cmd2", param=SMParam.TARGET_COOLDOWN)
        data = await sm.get_from_redis(channel="chan")
        assert data == {KEY: "v1", KEY2: "v2"}

    async def test_by_channel_and_command_intersection(self, sm):
        await sm.set_state("v1", channel="chan", user=5, command="cmd", param=SMParam.USER)
        await sm.set_state("v2", channel="chan", user=7, command="cmd2", param=SMParam.TARGET_COOLDOWN)
        data = await sm.get_from_redis(channel="chan", command="cmd2")
        assert data == {KEY2: "v2"}

    async def test_by_user(self, sm):
        await sm.set_state("v1", channel="chan", user=5, command="cmd")
        await sm.set_state("v2", channel="other", user=5, command="cmd")
        data = await sm.get_from_redis(user=5)
        assert data == {"sm:chan:cmd:5:default": "v1", "sm:other:cmd:5:default": "v2"}

    async def test_no_filters_scans_all_sm_keys(self, fake, sm):
        await sm.set_state("v1", channel="chan", user=5, command="cmd")
        await sm.set_state("v2", channel="other", user=9, command="cmd")
        fake.values["statistics:bucket:x"] = "1"  # не-sm ключ не должен попасть
        data = await sm.get_from_redis()
        assert data == {"sm:chan:cmd:5:default": "v1", KEY3: "v2"}

    async def test_stale_index_entry_filtered(self, fake, sm):
        # Реальный сценарий: ключ истёк по TTL, но keyspace-событие ещё не обработано
        await sm.set_state("v1", channel="chan", user=5, command="cmd")
        await fake.delete("sm:chan:cmd:5:default")  # значение удалено, idx остался
        assert await sm.get_from_redis(channel="chan") == {}


class TestDelState:
    async def test_exact_delete(self, fake, sm):
        await sm.set_state("v", channel="chan", user=5, command="cmd")
        assert await sm.del_state(channel="chan", user=5, command="cmd") == 1
        assert "sm:chan:cmd:5:default" not in fake.values
        assert await sm.del_state(channel="chan", user=5, command="cmd") == 0

    async def test_delete_by_channel(self, fake, sm):
        await sm.set_state("v1", channel="chan", user=5, command="cmd", param=SMParam.USER)
        await sm.set_state("v2", channel="chan", user=7, command="cmd2", param=SMParam.TARGET_COOLDOWN)
        await sm.set_state("v3", channel="other", user=9, command="cmd")

        # command/user нужно явно занулить: дефолты COMMON_* ведут в exact-путь
        assert await sm.del_state(channel="chan", command=None, user=None, param=None) == 2
        assert KEY not in fake.values
        assert KEY2 not in fake.values
        assert KEY3 in fake.values

    async def test_delete_all_wildcard(self, sm):
        await sm.set_state("v1", channel="chan", user=5, command="cmd")
        await sm.set_state("v2", channel="other", user=9, command="cmd")
        assert await sm.del_state(channel=None, command=None, user=None, param=None) == 2
        assert await sm.get_from_redis() == {}

    async def test_channel_command_param_uses_common_user_exact_key(self, fake, sm):
        # Паттерн pants-розыгрыша: user опущен и в set, и в del — ключи совпадают
        await sm.set_state("User2", channel="chan", command="pants", param=SMParam.USER)
        assert "sm:chan:pants:-1:user" in fake.values
        assert await sm.del_state(channel="chan", command="pants", param=SMParam.USER) == 1
        assert "sm:chan:pants:-1:user" not in fake.values

    async def test_delete_nothing(self, sm):
        assert await sm.del_state(channel="ghost") == 0


class TestRedisOutage:
    async def test_get_returns_empty_on_redis_error(self, monkeypatch):
        broken = FakeRedis()

        async def boom(*args: Any, **kwargs: Any) -> Any:
            raise RedisError("connection lost")

        monkeypatch.setattr(broken, "get", boom)
        monkeypatch.setattr(broken, "sinter", boom)
        monkeypatch.setattr(broken, "scan_iter", boom)
        sm2 = RedisStateManager(broken)
        assert await sm2.get_state(channel="c", user=1, command="x") is None
        assert await sm2.get_from_redis(channel="c") == {}

    async def test_set_swallows_redis_error(self, monkeypatch):
        broken = FakeRedis()

        async def boom(*args: Any, **kwargs: Any) -> Any:
            raise RedisError("connection lost")

        monkeypatch.setattr(broken, "set", boom)
        sm2 = RedisStateManager(broken)
        await sm2.set_state("v", channel="c", user=1, command="x")  # не падает

    async def test_set_nx_treats_key_as_taken_on_redis_error(self, monkeypatch):
        """Redis недоступен: как и ``set_state``, сбой не оставляет команду без ответа — ключ «занят»."""
        broken = FakeRedis()

        async def boom(*args: Any, **kwargs: Any) -> Any:
            raise RedisError("connection lost")

        monkeypatch.setattr(broken, "set", boom)
        assert await take_cooldown_key(RedisStateManager(broken)) is True

    async def test_del_returns_zero_on_redis_error(self, monkeypatch):
        broken = FakeRedis()

        async def boom(*args: Any, **kwargs: Any) -> Any:
            raise RedisError("connection lost")

        monkeypatch.setattr(broken, "delete", boom)
        monkeypatch.setattr(broken, "sinter", boom)
        sm2 = RedisStateManager(broken)
        assert await sm2.del_state(channel="c") == 0


class TestGetAllFromChannel:
    async def test_yields_parsed_entries(self, sm):
        await sm.set_state("winner", channel="chan", user=5, command="pants", param=SMParam.USER)
        await sm.set_state(123.5, channel="chan", user=7, command="pants", param=SMParam.TARGET_COOLDOWN)

        entries = [entry async for entry in sm.get_all_from_channel(channel="chan")]
        assert (5, "pants", SMParam.USER, "winner") in entries
        assert (7, "pants", SMParam.TARGET_COOLDOWN, 123.5) in entries
        assert len(entries) == 2

    async def test_non_numeric_user_stays_str(self, sm):
        await sm.set_state("v", channel="chan", user="somename", command="cmd")
        entries = [entry async for entry in sm.get_all_from_channel(channel="chan")]
        assert entries == [("somename", "cmd", SMParam.DEFAULT, "v")]

    async def test_malformed_keys_skipped(self, fake, sm):
        await sm.set_state("v", channel="chan", user=5, command="cmd")
        # Битый ключ: 4 части вместо 5
        fake.values["sm:a:b:c"] = "sv"
        fake.sets.setdefault("idx:channel:chan", set()).add("sm:a:b:c")
        entries = [entry async for entry in sm.get_all_from_channel(channel="chan")]
        assert entries == [(5, "cmd", SMParam.DEFAULT, "v")]


class TestKeyListener:
    @staticmethod
    def _expired_event(key: str) -> dict[str, str]:
        return {"type": "message", "data": key, "channel": "__keyevent@0__:expired"}

    async def test_expired_key_cleans_index_sets(self, fake, sm, monkeypatch):
        await sm.set_state("v", channel="chan", user=5, command="cmd")
        assert DEFAULT_KEY in await fake.smembers("idx:channel:chan")
        ps = FakePubSub()
        ps.queue = [self._expired_event(DEFAULT_KEY), asyncio.CancelledError()]
        monkeypatch.setattr(fake, "pubsub", lambda: ps)

        await RedisStateManager.redis_event_listener(fake)

        assert DEFAULT_KEY not in await fake.smembers("idx:channel:chan")
        assert DEFAULT_KEY not in await fake.smembers("idx:command:cmd")
        assert DEFAULT_KEY not in await fake.smembers("idx:user:5")
        assert DEFAULT_KEY not in await fake.smembers("idx:param:default")
        assert ps.closed

    async def test_non_sm_key_ignored(self, fake, sm, monkeypatch):
        await sm.set_state("v", channel="chan", user=5, command="cmd")
        ps = FakePubSub()
        ps.queue = [self._expired_event("statistics:bucket:x"), asyncio.CancelledError()]
        monkeypatch.setattr(fake, "pubsub", lambda: ps)

        await RedisStateManager.redis_event_listener(fake)

        assert DEFAULT_KEY in await fake.smembers("idx:channel:chan")  # не тронут
        assert ps.closed

    async def test_malformed_sm_key_ignored(self, fake, sm, monkeypatch):
        await sm.set_state("v", channel="chan", user=5, command="cmd")
        ps = FakePubSub()
        ps.queue = [self._expired_event("sm:a:b:c"), asyncio.CancelledError()]
        monkeypatch.setattr(fake, "pubsub", lambda: ps)

        await RedisStateManager.redis_event_listener(fake)

        assert await fake.smembers("idx:channel:chan") == {DEFAULT_KEY}

    async def test_redis_error_reconnects(self, fake, monkeypatch):
        async def fast_sleep(delay: float) -> None:  # noqa: ARG001
            return None

        monkeypatch.setattr(asyncio, "sleep", fast_sleep)
        ps1 = FakePubSub()
        ps1.queue = [RedisError("connection lost"), asyncio.CancelledError()]
        ps2 = FakePubSub()
        ps2.queue = [asyncio.CancelledError()]
        made = iter([ps1, ps2])
        monkeypatch.setattr(fake, "pubsub", lambda: next(made))

        await RedisStateManager.redis_event_listener(fake)

        # После ошибки создана новая подписка, обе закрыты
        assert ps1.closed
        assert ps2.closed
        assert set(ps2.subscribed) == {"__keyevent@0__:expired", "__keyevent@0__:del"}

    async def test_lifespan_cancels_listener(self, fake, sm, monkeypatch):
        ps = FakePubSub()
        ps.hang_when_empty = True
        monkeypatch.setattr(fake, "pubsub", lambda: ps)

        async with sm.lifespan():
            await asyncio.sleep(0.05)
            assert set(ps.subscribed) == {"__keyevent@0__:expired", "__keyevent@0__:del"}

        # После выхода из lifespan слушатель остановлен и отписан
        assert ps.closed
        assert ps.unsubscribe_calls


LURK_KEY = "sm:other:lurk:5:default"


class TestResetState:
    """Админский сброс стейта (/admin, docs/redis.md): ключи канала / пользователя / все
    удаляются вместе с записями индексных множеств — сразу, без keyspace-событий."""

    @staticmethod
    async def seed(sm: RedisStateManager) -> None:
        await sm.set_state("v1", channel="chan", user=5, command="cmd", param=SMParam.USER)
        await sm.set_state("v2", channel="chan", user=7, command="cmd2", param=SMParam.TARGET_COOLDOWN)
        await sm.set_state("v3", channel="other", user=9, command="cmd")
        await sm.set_state("v4", channel="other", user=5, command="lurk")

    @staticmethod
    async def keys(source) -> set[str]:
        return {key async for key in source}

    async def test_iter_all_skips_foreign_keys(self, fake, sm):
        await self.seed(sm)
        fake.values["statistics:bucket:x"] = "1"

        assert await self.keys(sm.iter_state_keys()) == {KEY, KEY2, KEY3, LURK_KEY}

    async def test_iter_by_channel(self, sm):
        await self.seed(sm)

        assert await self.keys(sm.iter_state_keys(channel="chan")) == {KEY, KEY2}

    async def test_iter_channel_prefix_does_not_capture_longer_login(self, sm):
        await sm.set_state("v", channel="chan2", user=5, command="cmd")

        assert await self.keys(sm.iter_state_keys(channel="chan")) == set()

    async def test_iter_by_user_across_channels_including_common(self, sm):
        """Пользователь — twitch-id или логин; стейт с ним живёт и в псевдоканале COMMON."""
        await self.seed(sm)
        await sm.set_state("v", channel=COMMON_CHANNEL, user=5, command="banana", param=SMParam.PREVIOUS_VALUE)
        await sm.set_state("v", channel="chan", user="somename", command="lurk")

        by_id = await self.keys(sm.iter_state_keys(user=5))
        assert by_id == {KEY, LURK_KEY, "sm:COMMON:banana:5:previous_value"}
        assert await self.keys(sm.iter_state_keys(user="somename")) == {"sm:chan:lurk:somename:default"}

    async def test_reset_channel_cleans_indexes_and_keeps_other_channels(self, fake, sm):
        await self.seed(sm)

        assert await sm.reset_state(channel="chan") == 2

        assert KEY not in fake.values
        assert KEY2 not in fake.values
        assert KEY3 in fake.values
        assert LURK_KEY in fake.values
        assert await fake.smembers("idx:channel:chan") == set()
        assert await fake.smembers("idx:command:cmd") == {KEY3}
        assert await fake.smembers("idx:user:5") == {LURK_KEY}
        assert await fake.smembers("idx:param:user") == set()
        assert await fake.smembers("idx:command:lurk") == {LURK_KEY}

    async def test_reset_user_keeps_neighbours(self, fake, sm):
        await self.seed(sm)

        assert await sm.reset_state(user=5) == 2

        assert KEY not in fake.values
        assert LURK_KEY not in fake.values
        assert KEY2 in fake.values
        assert KEY3 in fake.values
        assert await fake.smembers("idx:user:5") == set()
        assert await fake.smembers("idx:channel:chan") == {KEY2}
        assert await fake.smembers("idx:channel:other") == {KEY3}

    async def test_reset_user_by_login(self, fake, sm):
        await sm.set_state("v", channel="chan", user="somename", command="lurk")

        assert await sm.reset_state(user="somename") == 1

        assert fake.values == {}

    async def test_reset_all_drops_state_and_indexes_only(self, fake, sm):
        await self.seed(sm)
        # «Битая» ссылка в индексе: ключ давно удалён, событие слушатель пропустил
        fake.sets.setdefault("idx:command:ghost", set()).add("sm:chan:ghost:1:default")
        fake.values["statistics:bucket:x"] = "1"
        fake.values["cache:twitch:rewards:123"] = "[]"

        assert await sm.reset_state() == 4

        assert [key for key in fake.values if key.startswith("sm:")] == []
        assert [key for key in fake.sets if key.startswith("idx:")] == []
        assert "statistics:bucket:x" in fake.values
        assert "cache:twitch:rewards:123" in fake.values

    async def test_reset_deletes_every_key_across_batches(self, fake, sm, monkeypatch):
        """Ключей больше одной порции — удаляются все, а не только первая порция."""
        monkeypatch.setattr(rsm, "_RESET_BATCH_SIZE", 2)
        for i in range(5):
            await sm.set_state("v", channel="chan", user=i, command="cmd")

        assert await sm.reset_state(channel="chan") == 5

        assert [key for key in fake.values if key.startswith("sm:")] == []
        assert await fake.smembers("idx:channel:chan") == set()
        assert await fake.smembers("idx:command:cmd") == set()
        assert await fake.smembers("idx:param:default") == set()

    async def test_reset_nothing(self, fake, sm):
        assert await sm.reset_state() == 0
        assert await sm.reset_state(channel="ghost") == 0
        assert await sm.reset_state(user=42) == 0
        assert fake.sets == {}

    async def test_reset_propagates_redis_error(self, monkeypatch):
        """В отличие от get/set/del сброс не глушит ошибки: админ должен видеть неудачу."""

        class DownRedis(FakeRedis):
            async def scan_iter(self, match=None, count=None):  # noqa: ARG002
                raise RedisError("connection lost")
                yield  # unreachable: превращает метод в асинхронный генератор

        with pytest.raises(RedisError):
            await RedisStateManager(DownRedis()).reset_state()

        broken = FakeRedis()
        sm2 = RedisStateManager(broken)
        await sm2.set_state("v", channel="chan", user=5, command="cmd")

        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RedisError("connection lost")

        monkeypatch.setattr(broken, "pipeline", boom)

        with pytest.raises(RedisError):
            await sm2.reset_state()


class TestInitRedis:
    async def test_single_text_client(self):
        """Один клиент приложения, с decode_responses: binary-клиент был только для pickle-кэша."""
        client = init_redis("redis://localhost:6379/0")
        try:
            assert isinstance(client, Redis)
            assert client.connection_pool.connection_kwargs["decode_responses"] is True
        finally:
            await client.aclose()
