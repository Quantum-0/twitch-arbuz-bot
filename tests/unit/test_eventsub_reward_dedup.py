# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Дедуп доставок reward redemption (routers/api/twitch_eventsub.py) и нормализация
payload'а подписки «на все награды» (schemas/twitch.py).

Twitch доставляет события «хотя бы один раз» (повторяет при таймауте ответа), а при
подписке «на все награды» (services/reward_eventsub.py) выкупы TTS/стикеров/мемкоинов
приходят дважды — от каждой из подписок. Дедуп — атомарный SET NX по id выкупа до
всякой обработки; сбой публикации снимает метку, чтобы повтор от Twitch не потерялся.
Сбой самого обработчика награды метку не снимает (обработчик не идемпотентен: повтор означал
бы, например, вторую генерацию стикера) — повтор доставки пропускается. Пока Redis недоступен,
дедуп ведётся в памяти процесса.
"""

import asyncio
import hashlib
import hmac
import inspect
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from config import settings
from main import app
from routers.api import twitch_eventsub
from routers.api.twitch_eventsub import eventsub_handler
from routers.security_helpers import EVENTSUB_MAX_TIMESTAMP_SKEW_S
from schemas.twitch import EventSubRevocationSchema, PointRewardRedemptionWebhookSchema
from services.reward_eventsub import is_channel_wide_reward_subscription

BROADCASTER_ID = "123456"
WATER_REWARD = "11111111-1111-4111-8111-111111111111"
TTS_REWARD = "22222222-2222-4222-8222-222222222222"
REDEMPTION_1 = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
REDEMPTION_2 = "b1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
SUB_TYPE = "channel.channel_points_custom_reward_redemption.add"
MQTT_TOPIC = f"twitch/{BROADCASTER_ID}/reward-redemption"
DEDUP_KEY_1 = f"reward_redemption:{REDEMPTION_1}"


@pytest.fixture(autouse=True)
def clean_local_claims(monkeypatch):
    """Запасной дедуп — состояние модуля: выкупи одного теста не должны глушить другой."""
    monkeypatch.setattr(twitch_eventsub, "_local_claims", {})


class DedupCache:
    """In-memory SET NX по правилам Cache.set_str_nx: ключ занимает первый записавший и живёт
    до delete(). ``redis_down`` — недоступный Redis: исключение в строгом режиме (fail_open=False)."""

    def __init__(self, redis_down: bool = False) -> None:
        self.keys: set[str] = set()
        self.deletes: list[str] = []
        self.nx_calls: list[tuple[str, str, int, bool]] = []
        self.redis_down = redis_down

    async def set_str_nx(self, name: str, value: str, ttl: int = 3600, *, fail_open: bool = False) -> bool:
        self.nx_calls.append((name, value, ttl, fail_open))
        if self.redis_down:
            if not fail_open:
                raise ConnectionError("redis down")
            return True  # как Cache с fail_open: слот считается нашим
        if name in self.keys:
            return False
        self.keys.add(name)
        return True

    async def delete(self, name: str, no_error: bool = True) -> None:
        self.keys.discard(name)
        self.deletes.append(name)


def webhook_body(reward_id: str, redemption_id: str, *, channel_wide: bool = True) -> dict[str, Any]:
    """Payload Twitch: у подписки «на все награды» в condition нет reward_id."""
    condition: dict[str, str] = {"broadcaster_user_id": BROADCASTER_ID}
    if not channel_wide:
        condition["reward_id"] = reward_id
    return {
        "subscription": {
            "id": "7f0f1c2a-54f7-45b5-9948-8d2b3e4c5a6b",
            "status": "enabled",
            "type": SUB_TYPE,
            "version": "1",
            "condition": condition,
            "transport": {
                "method": "webhook",
                "callback": "https://bot.quantum0.ru/api/twitch/eventsub/123456",
            },
            "created_at": "2026-12-03T12:00:00Z",
            "cost": 0,
        },
        "event": {
            "id": redemption_id,
            "broadcaster_user_id": int(BROADCASTER_ID),
            "broadcaster_user_login": "quantum075",
            "broadcaster_user_name": "Quantum075",
            "user_id": 42,
            "user_login": "viewer",
            "user_name": "Viewer",
            "user_input": "",
            "status": "unfulfilled",
            "redeemed_at": "2026-12-03T12:00:01.123456789Z",
            "reward": {"id": reward_id, "title": "Вылить воду", "cost": 5000, "prompt": ""},
        },
    }


def payload(
    reward_id: str = WATER_REWARD,
    redemption_id: str = REDEMPTION_1,
    *,
    channel_wide: bool = True,
) -> PointRewardRedemptionWebhookSchema:
    return PointRewardRedemptionWebhookSchema.model_validate(
        webhook_body(reward_id, redemption_id, channel_wide=channel_wide)
    )


def make_dependencies() -> tuple[DedupCache, SimpleNamespace, SimpleNamespace]:
    cache = DedupCache()
    mqtt = SimpleNamespace(publish=AsyncMock())
    service = SimpleNamespace(handle_reward_redemption=AsyncMock())
    return cache, mqtt, service


async def drain(ticks: int = 3) -> None:
    """Обработчик награды роутер запускает в фоне: даём задаче выполниться (и упасть, если суждено)."""
    for _ in range(ticks):
        await asyncio.sleep(0)


async def handle(cache: DedupCache, mqtt: SimpleNamespace, service: SimpleNamespace, model) -> None:
    await twitch_eventsub._handle_reward_redemption(model, mqtt, service, cache)
    await drain()


def direct_mode(monkeypatch, enabled: bool) -> None:
    monkeypatch.setattr(twitch_eventsub.settings.app, "direct_handle_rewards", enabled)


# ── Схема: подписка «на все награды» ─────────────────────────────────────────


def test_channel_wide_payload_takes_reward_id_from_event() -> None:
    model = payload(TTS_REWARD)

    assert str(model.subscription.condition.reward_id) == TTS_REWARD
    assert model.subscription.condition.broadcaster_user_id == int(BROADCASTER_ID)
    assert str(model.event.redemption_id) == REDEMPTION_1


def test_per_reward_payload_keeps_condition_reward_id() -> None:
    """Подписка на отдельную награду: condition не трогаем, даже если event.reward расходится."""
    body = webhook_body(TTS_REWARD, REDEMPTION_1, channel_wide=False)
    body["event"]["reward"]["id"] = WATER_REWARD

    model = PointRewardRedemptionWebhookSchema.model_validate(body)

    assert str(model.subscription.condition.reward_id) == TTS_REWARD


def test_channel_wide_subscription_is_recognized_in_both_formats() -> None:
    """Признак подписки «на все награды»: тип — выкуп наград, в условии нет reward_id."""
    subscription = webhook_body(WATER_REWARD, REDEMPTION_1)["subscription"]
    revocation = EventSubRevocationSchema.model_validate(
        {"subscription": {**subscription, "status": "notification_failures_exceeded"}}
    )
    per_reward = EventSubRevocationSchema.model_validate(
        {"subscription": webhook_body(TTS_REWARD, REDEMPTION_1, channel_wide=False)["subscription"]}
    )

    assert is_channel_wide_reward_subscription(revocation.subscription)
    assert is_channel_wide_reward_subscription(
        SimpleNamespace(type=SUB_TYPE, condition={"broadcaster_user_id": BROADCASTER_ID})
    )
    assert not is_channel_wide_reward_subscription(per_reward.subscription)
    assert not is_channel_wide_reward_subscription(
        SimpleNamespace(type="channel.chat.message", condition={"broadcaster_user_id": BROADCASTER_ID})
    )


# ── Дедуп на уровне обработчика ──────────────────────────────────────────────


@pytest.mark.parametrize("direct", [True, False])
async def test_first_delivery_is_published_and_handled(direct: bool, monkeypatch) -> None:
    """MQTT получает событие всегда; прямой обработчик — только в direct-режиме."""
    direct_mode(monkeypatch, direct)
    cache, mqtt, service = make_dependencies()

    await handle(cache, mqtt, service, payload())

    assert mqtt.publish.await_count == 1
    assert mqtt.publish.await_args.args[0] == MQTT_TOPIC
    assert service.handle_reward_redemption.await_count == (1 if direct else 0)
    # Метка дедупа — по id выкупа, на час (дольше любых ретраев Twitch). Режим строгий
    # (fail_open=False): ошибка Redis видна роуту и включает запасной дедуп в памяти.
    assert cache.nx_calls == [(DEDUP_KEY_1, "1", twitch_eventsub.REDEMPTION_DEDUP_TTL_S, False)]
    assert twitch_eventsub.REDEMPTION_DEDUP_TTL_S == 60 * 60


@pytest.mark.parametrize("direct", [True, False])
async def test_duplicate_delivery_is_skipped(direct: bool, monkeypatch) -> None:
    """Повтор доставки (ретрай Twitch или вторая подписка на тот же выкуп) не обрабатывается."""
    direct_mode(monkeypatch, direct)
    cache, mqtt, service = make_dependencies()

    await handle(cache, mqtt, service, payload())
    await handle(cache, mqtt, service, payload())

    assert mqtt.publish.await_count == 1
    assert service.handle_reward_redemption.await_count == (1 if direct else 0)


async def test_feature_reward_from_both_subscriptions_is_handled_once(monkeypatch) -> None:
    """Выкуп TTS-награды приходит от подписки «на все награды» и от подписки на саму награду:
    обработчик награды вызывается один раз, id награды во второй доставке не потерян."""
    direct_mode(monkeypatch, True)
    cache, mqtt, service = make_dependencies()

    await handle(cache, mqtt, service, payload(TTS_REWARD, channel_wide=True))
    await handle(cache, mqtt, service, payload(TTS_REWARD, channel_wide=False))

    assert service.handle_reward_redemption.await_count == 1
    assert mqtt.publish.await_count == 1
    handled = service.handle_reward_redemption.await_args.args[0]
    assert str(handled.subscription.condition.reward_id) == TTS_REWARD


async def test_concurrent_deliveries_are_processed_once(monkeypatch) -> None:
    """Две подписки доставляют один выкуп одновременно: атомарность SET NX — ровно одна обработка."""
    direct_mode(monkeypatch, True)
    cache, mqtt, service = make_dependencies()

    await asyncio.gather(*(handle(cache, mqtt, service, payload()) for _ in range(10)))

    assert mqtt.publish.await_count == 1
    assert service.handle_reward_redemption.await_count == 1


async def test_distinct_redemptions_are_not_deduplicated(monkeypatch) -> None:
    direct_mode(monkeypatch, True)
    cache, mqtt, service = make_dependencies()

    await handle(cache, mqtt, service, payload(redemption_id=REDEMPTION_1))
    await handle(cache, mqtt, service, payload(redemption_id=REDEMPTION_2))

    assert service.handle_reward_redemption.await_count == 2
    assert cache.keys == {DEDUP_KEY_1, f"reward_redemption:{REDEMPTION_2}"}


async def test_publish_failure_releases_dedup_key(monkeypatch) -> None:
    """MQTT недоступен: метка снята, ошибка прокинута (Twitch ретраит) — повтор обработается."""
    direct_mode(monkeypatch, False)
    cache, mqtt, service = make_dependencies()
    mqtt.publish.side_effect = RuntimeError("mqtt down")

    with pytest.raises(RuntimeError, match="mqtt down"):
        await handle(cache, mqtt, service, payload())

    assert cache.keys == set()
    assert cache.deletes == [DEDUP_KEY_1]

    mqtt.publish.side_effect = None
    await handle(cache, mqtt, service, payload())

    assert mqtt.publish.await_count == 2


async def test_handler_failure_keeps_dedup_key(monkeypatch, caplog) -> None:
    """Упавший обработчик метку не снимает: он не идемпотентен (генерация стикера стоит денег),
    поэтому повтор доставки Twitch пропускается, а не обрабатывается заново. Ошибка обработчика
    логируется фоновой задачей; вебхук уже получил 204 — ретрая от Twitch нет."""
    direct_mode(monkeypatch, True)
    cache, mqtt, service = make_dependencies()
    service.handle_reward_redemption.side_effect = RuntimeError("db down")

    with caplog.at_level(logging.ERROR, logger="utils.observability"):
        await handle(cache, mqtt, service, payload())  # не бросает: обработчик — фоновая задача

    assert cache.keys == {DEDUP_KEY_1}
    assert any("eventsub:reward:" in record.getMessage() for record in caplog.records)

    service.handle_reward_redemption.side_effect = None
    await handle(cache, mqtt, service, payload())

    assert service.handle_reward_redemption.await_count == 1
    assert mqtt.publish.await_count == 1


@pytest.mark.parametrize("direct", [True, False])
async def test_redis_down_dedups_in_process_memory(direct: bool, monkeypatch) -> None:
    """Недоступный Redis: обе доставки выкупа (подписка «на все награды» + подписка на
    награду) приходят в один процесс — дубль отсекается и без Redis."""
    direct_mode(monkeypatch, direct)
    cache, mqtt, service = make_dependencies()
    cache.redis_down = True

    await handle(cache, mqtt, service, payload(TTS_REWARD, channel_wide=True))
    await handle(cache, mqtt, service, payload(TTS_REWARD, channel_wide=False))
    await handle(cache, mqtt, service, payload(TTS_REWARD, channel_wide=False))

    assert mqtt.publish.await_count == 1
    assert service.handle_reward_redemption.await_count == (1 if direct else 0)


async def test_redis_down_keeps_distinct_redemptions_and_failed_delivery_stays_claimed(monkeypatch) -> None:
    """Памятка дедупа в памяти ведёт себя как Redis-метка: разные выкупы не склеиваются, слот
    выкупа, чей обработчик упал, остаётся занятым — повтор не обрабатывается заново."""
    direct_mode(monkeypatch, True)
    cache, mqtt, service = make_dependencies()
    cache.redis_down = True
    service.handle_reward_redemption.side_effect = RuntimeError("db down")

    await handle(cache, mqtt, service, payload())
    service.handle_reward_redemption.side_effect = None
    await handle(cache, mqtt, service, payload())  # повтор упавшего выкупа — дубль
    await handle(cache, mqtt, service, payload(redemption_id=REDEMPTION_2))
    await handle(cache, mqtt, service, payload(redemption_id=REDEMPTION_2))

    assert service.handle_reward_redemption.await_count == 2


async def test_redis_recovery_switches_dedup_back_to_redis(monkeypatch) -> None:
    """Redis вернулся: слоты снова занимаются в Redis. Памятка сбоя не переносится в Redis,
    поэтому выкуп, обработанный во время сбоя, Twitch может доставить ещё раз — окно
    в секунды между двумя доставками одного выкупа, когда Redis как раз поднялся."""
    direct_mode(monkeypatch, True)
    cache, mqtt, service = make_dependencies()
    cache.redis_down = True
    await handle(cache, mqtt, service, payload())

    cache.redis_down = False
    await handle(cache, mqtt, service, payload())  # в Redis слота ещё нет — обрабатывается
    await handle(cache, mqtt, service, payload())  # слот в Redis занят — дубль

    assert service.handle_reward_redemption.await_count == 2
    assert cache.keys == {DEDUP_KEY_1}
    assert REDEMPTION_1 in twitch_eventsub._local_claims


def test_local_claims_prune_expired_entries(monkeypatch) -> None:
    """Запасная памятка не растёт бесконечно: по накоплении просроченные слоты вычищаются."""
    now = 1_000_000.0
    claims = {}
    # Подменяем имя ``time`` в модуле, а не time.monotonic целиком: по нему считают таймеры pytest и event loop.
    monkeypatch.setattr(twitch_eventsub, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(twitch_eventsub, "_local_claims", claims)
    monkeypatch.setattr(twitch_eventsub, "_LOCAL_CLAIMS_PRUNE_AT", 3)

    assert twitch_eventsub._claim_locally("fresh") is True
    assert twitch_eventsub._claim_locally("fresh") is False  # дубль
    twitch_eventsub._claim_locally("another")
    now += twitch_eventsub.REDEMPTION_DEDUP_TTL_S + 1  # час спустя: сроки слотов вышли
    assert twitch_eventsub._claim_locally("fresh") is True  # выкуп снова «новый»
    twitch_eventsub._claim_locally("third")
    twitch_eventsub._claim_locally("fourth")  # накопилось PRUNE_AT — просроченные вычищены

    assert set(claims) == {"fresh", "third", "fourth"}


# ── Сквозной тест через приложение: подпись Twitch → разбор → дедуп ───────────


def _make_override(fake):
    # NB: `lambda f=fake: f` нельзя — callable-default FastAPI воспринимает как
    # factory и вызывает fake() (см. AGENTS.md, «Готча dependency_overrides»).
    def override():
        return fake

    return override


def provide(route, fakes: dict) -> list:
    """Подменяет Provide-зависимости роута; возвращает ключи для app.dependency_overrides."""
    keys = []
    for name, fake in fakes.items():
        dep = inspect.signature(route).parameters[name].annotation.__metadata__[0].dependency
        app.dependency_overrides[dep] = _make_override(fake)
        keys.append(dep)
    return keys


def twitch_timestamp(offset: timedelta = timedelta(0)) -> str:
    """Метка доставки в формате Twitch (RFC 3339): «сейчас» со сдвигом."""
    return (datetime.now(UTC) + offset).strftime("%Y-%m-%dT%H:%M:%SZ")


async def signed_webhook(client, body: dict[str, Any], msg_id: str, msg_ts: str | None = None):
    """POST вебхука с настоящей HMAC-подписью (routers/security_helpers.verify_eventsub_signature).

    ``msg_ts`` по умолчанию — текущее время: подписанная доставка принимается только
    пока метка свежая.
    """
    raw = json.dumps(body).encode()
    msg_ts = msg_ts if msg_ts is not None else twitch_timestamp()
    signature = (
        "sha256="
        + hmac.new(
            settings.twitch.webhook_secret.get_secret_value().encode(),
            f"{msg_id}{msg_ts}".encode() + raw,
            hashlib.sha256,
        ).hexdigest()
    )
    return await client.post(
        f"/api/twitch/eventsub/{BROADCASTER_ID}",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Twitch-Eventsub-Message-Id": msg_id,
            "Twitch-Eventsub-Message-Timestamp": msg_ts,
            "Twitch-Eventsub-Message-Type": "notification",
            "Twitch-Eventsub-Message-Signature": signature,
            "Twitch-Eventsub-Subscription-Type": SUB_TYPE,
            "Twitch-Eventsub-Subscription-Version": "1",
        },
    )


async def test_webhook_duplicate_returns_204_and_is_handled_once(client, monkeypatch) -> None:
    direct_mode(monkeypatch, True)
    cache = DedupCache()
    mqtt = SimpleNamespace(publish=AsyncMock())
    service = SimpleNamespace(handle_reward_redemption=AsyncMock())
    keys = provide(
        eventsub_handler,
        {
            "chat_bot": SimpleNamespace(),
            "mqtt": mqtt,
            "service": service,
            "stream_notifications": SimpleNamespace(),
            "cache": cache,
        },
    )
    try:
        body = webhook_body(WATER_REWARD, REDEMPTION_1)
        first = await signed_webhook(client, body, "msg-1")
        # Другие message id и подпись, тот же выкуп: ретрай Twitch или вторая подписка.
        second = await signed_webhook(client, body, "msg-2")
        await drain()

        assert first.status_code == 204
        assert second.status_code == 204
        assert service.handle_reward_redemption.await_count == 1
        assert mqtt.publish.await_count == 1
        # Подписка без reward_id: обработчик всё равно видит id награды.
        handled = service.handle_reward_redemption.await_args.args[0]
        assert str(handled.subscription.condition.reward_id) == WATER_REWARD
    finally:
        for key in keys:
            app.dependency_overrides.pop(key, None)


async def test_webhook_rejects_bad_signature(client) -> None:
    body = json.dumps(webhook_body(WATER_REWARD, REDEMPTION_1)).encode()
    resp = await client.post(
        f"/api/twitch/eventsub/{BROADCASTER_ID}",
        content=body,
        headers={
            "Content-Type": "application/json",
            "Twitch-Eventsub-Message-Id": "msg-9",
            "Twitch-Eventsub-Message-Timestamp": twitch_timestamp(),
            "Twitch-Eventsub-Message-Type": "notification",
            "Twitch-Eventsub-Message-Signature": "sha256=" + "0" * 64,
            "Twitch-Eventsub-Subscription-Type": SUB_TYPE,
        },
    )

    assert resp.status_code == 403
    assert resp.json()["detail"] == "Invalid signature"


# ── Свежесть метки доставки ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("offset", "detail"),
    [
        (timedelta(seconds=-(EVENTSUB_MAX_TIMESTAMP_SKEW_S + 60)), "Stale timestamp"),  # повтор старой доставки
        (timedelta(seconds=EVENTSUB_MAX_TIMESTAMP_SKEW_S + 60), "Stale timestamp"),  # из будущего
    ],
)
async def test_webhook_rejects_signed_delivery_outside_skew(client, offset: timedelta, detail: str) -> None:
    """Подпись верна, но метка вне допуска: подпись не защищает от повтора, метка — защищает."""
    resp = await signed_webhook(client, webhook_body(WATER_REWARD, REDEMPTION_1), "msg-old", twitch_timestamp(offset))

    assert resp.status_code == 403
    assert resp.json()["detail"] == detail


async def test_webhook_rejects_malformed_timestamp(client) -> None:
    resp = await signed_webhook(client, webhook_body(WATER_REWARD, REDEMPTION_1), "msg-bad-ts", "yesterday")

    assert resp.status_code == 403
    assert resp.json()["detail"] == "Invalid timestamp"


@pytest.mark.parametrize("offset", [timedelta(0), timedelta(seconds=-(EVENTSUB_MAX_TIMESTAMP_SKEW_S - 60))])
async def test_webhook_accepts_signed_delivery_within_skew(client, monkeypatch, offset: timedelta) -> None:
    """Внутри допуска (в т.ч. ретрай Twitch с исходной меткой) доставка обрабатывается."""
    direct_mode(monkeypatch, True)
    keys = provide(
        eventsub_handler,
        {
            "chat_bot": SimpleNamespace(),
            "mqtt": SimpleNamespace(publish=AsyncMock()),
            "service": SimpleNamespace(handle_reward_redemption=AsyncMock()),
            "stream_notifications": SimpleNamespace(),
            "cache": DedupCache(),
        },
    )
    try:
        resp = await signed_webhook(
            client, webhook_body(WATER_REWARD, REDEMPTION_1), "msg-fresh", twitch_timestamp(offset)
        )
        await drain()
    finally:
        for key in keys:
            app.dependency_overrides.pop(key, None)

    assert resp.status_code == 204
