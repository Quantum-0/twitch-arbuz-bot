# ruff: noqa: S101

"""Награда «мемкоины» (services/eventsub/rewards/memealerts.py): начисление через Memealerts,
история покупок, таблица ошибок «исключение → (код, лог, ответ в чат)» и сценарий «нет токена»."""

import logging
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from twitchAPI.type import TwitchResourceNotFound

from exceptions import (
    MADuplicateUserError,
    MAInvalidScopeError,
    MAInvalidTokenError,
    MANoToken,
    MANotSupporterError,
    MATokenExpiredError,
    MAUnavailableError,
    MAUserNotFoundError,
)
from schemas.api import StatsType
from schemas.enums import MemealertsDepositError, MemealertsDepositStatus
from services.eventsub.rewards.memealerts import DISCONNECTED_REPLY
from tests.unit.fixtures.eventsub import (
    FakeStatistics,
    build_rewards,
    make_db_factory,
    make_fresh_db_factory,
)

REDEMPTION_ID = UUID("11111111-1111-1111-1111-111111111111")
UNEXPECTED_REPLY = "Непредвиденная ошибка начисления мемкоинов! О.О Баллы возвращены!"
RECONNECT_REPLY = "Ошибка авторизации MemeAlerts. @streamer, переподключи интеграцию в панели управления ботом."


def build_user() -> SimpleNamespace:
    return SimpleNamespace(
        id=1000,
        twitch_id="123",
        login_name="streamer",
        memealerts=SimpleNamespace(
            memealerts_reward="reward",
            access_token="oauth-token",
            coins_for_reward=2,
            memecoin_name_accusative=None,
            memecoin_name_genitive=None,
            memecoin_name_genitive_multiple=None,
        ),
    )


def no_token_user() -> SimpleNamespace:
    """Стример с настроенной наградой, но без OAuth-токена Memealerts."""
    user = build_user()
    user.memealerts.access_token = None
    return user


def build_payload() -> SimpleNamespace:
    return SimpleNamespace(
        event=SimpleNamespace(
            broadcaster_user_id=123,
            user_input="viewer-id",
            user_name="viewer",
            user_login="viewer",
            user_id=42,
            redemption_id=REDEMPTION_ID,
            reward=SimpleNamespace(cost=1000),
        ),
        subscription=SimpleNamespace(condition=SimpleNamespace(reward_id="reward")),
    )


def build(marker_id: int | None = 7) -> tuple[Any, list[Any], Any, SimpleNamespace]:
    """(rig, сессии истории, статистика, пользователь): ``marker_id=None`` — дубль доставки."""
    db_factory, sessions = make_db_factory(marker_id)
    statistics = FakeStatistics()
    rig = build_rewards(statistics=statistics, db_session_factory=db_factory)
    return rig, sessions, statistics, build_user()


def outcome(sessions: list[Any]) -> dict[str, Any]:
    """Параметры UPDATE истории покупок (фиксация исхода)."""
    return sessions[1].executed[0].compile().params


def record(order: list[str], name: str):
    """Побочный эффект мока: записать ``name`` в ``order`` (порядок побочных эффектов)."""

    async def side_effect(*_: Any) -> None:
        order.append(name)

    return side_effect


# ── История покупок: дедуп-маркер и исход ───────────────────────────────────


async def test_duplicate_webhook_skips_crediting() -> None:
    # ON CONFLICT: строка не вставлена → повторная доставка вебхука.
    rig, sessions, statistics, user = build(marker_id=None)

    await rig.dispatcher.dispatch(user, build_payload())

    rig.memealerts_v2.give_bonus.assert_not_awaited()
    rig.twitch.fulfill_redemption.assert_not_awaited()
    # Дубль не инкрементирует received — только отдельный счётчик duplicate.
    assert statistics.calls == [("reward_memecoins", "duplicate")]
    assert len(sessions) == 1  # фикса исхода не было


async def test_marker_inserts_payload_fields() -> None:
    # Маркер пишет данные вебхука: цену награды из event.reward.cost (на момент
    # выкупа), чаттера, введённый ник и настройки канала.
    rig, sessions, _, user = build()

    await rig.dispatcher.dispatch(user, build_payload())

    marker = sessions[0].executed[0].compile().params
    assert marker["twitch_id"] == "123"
    assert marker["redemption_id"] == REDEMPTION_ID
    assert marker["chatter_twitch_id"] == "42"
    assert marker["chatter_login"] == "viewer"
    assert marker["memealerts_username"] == "viewer-id"
    assert marker["points_spent"] == 1000
    assert marker["memecoins"] == 2
    assert marker["status"] == MemealertsDepositStatus.PENDING.value


async def test_reward_without_cost_records_null_points() -> None:
    # Защита от будущих изменений формата: reward не приехал → цена NULL.
    rig, sessions, _, user = build()
    payload = build_payload()
    payload.event.reward = None

    await rig.dispatcher.dispatch(user, payload)

    assert sessions[0].executed[0].compile().params["points_spent"] is None


async def test_marker_db_error_does_not_block_crediting() -> None:
    def broken_factory() -> Any:
        raise RuntimeError("db down")

    rig = build_rewards(db_session_factory=broken_factory)

    await rig.dispatcher.dispatch(build_user(), build_payload())

    rig.memealerts_v2.give_bonus.assert_awaited_once()
    rig.twitch.fulfill_redemption.assert_awaited_once()


async def test_success_records_deposit() -> None:
    rig, sessions, _, user = build()

    await rig.dispatcher.dispatch(user, build_payload())

    rig.twitch.fulfill_redemption.assert_awaited_once()
    rig.twitch.disable_reward.assert_not_awaited()  # награду гасим только без OAuth-токена
    assert len(sessions) == 2  # маркер + фиксация исхода
    assert outcome(sessions)["status"] == MemealertsDepositStatus.SUCCEEDED.value
    assert outcome(sessions)["error"] is None


async def test_supporter_not_found_records_failure() -> None:
    rig, sessions, _, user = build()
    rig.memealerts_v2.give_bonus.return_value = False

    await rig.dispatcher.dispatch(user, build_payload())

    rig.twitch.cancel_redemption.assert_awaited_once()
    assert outcome(sessions)["status"] == MemealertsDepositStatus.FAILED.value
    assert outcome(sessions)["error"] == MemealertsDepositError.USER_NOT_FOUND.value


async def test_branch_exception_still_finishes_deposit() -> None:
    # Исключение из чат-бота внутри обработки ошибки не должно оставлять строку
    # навсегда в pending: finally фиксирует уже присвоенный исход.
    rig, sessions, _, user = build()
    rig.memealerts_v2.give_bonus.side_effect = MAUserNotFoundError
    rig.chat.send_message.side_effect = RuntimeError("chat down")

    with pytest.raises(RuntimeError, match="chat down"):
        await rig.dispatcher.dispatch(user, build_payload())

    assert outcome(sessions)["status"] == MemealertsDepositStatus.FAILED.value
    assert outcome(sessions)["error"] == MemealertsDepositError.USER_NOT_FOUND.value


async def test_success_status_survives_fulfill_failure() -> None:
    # Мемкоины начислены до fulfill. Сбой fulfill ловится веткой непредвиденной ошибки
    # (как и раньше: cancel + сообщение), но история обязана остаться SUCCEEDED —
    # факт начисления не изменился.
    rig, sessions, _, user = build()
    rig.twitch.fulfill_redemption.side_effect = RuntimeError("twitch down")

    await rig.dispatcher.dispatch(user, build_payload())

    rig.twitch.cancel_redemption.assert_awaited_once()
    # Сообщение об успехе уже ушло; поверх — предупреждение о непредвиденной ошибке
    assert rig.chat.send_message.await_args.args == (user, UNEXPECTED_REPLY)
    assert outcome(sessions)["status"] == MemealertsDepositStatus.SUCCEEDED.value
    assert outcome(sessions)["error"] is None


# ── Ошибки получателя и авторизации ─────────────────────────────────────────


async def test_business_error_keeps_its_meaning() -> None:
    # Ошибка получателя не маскируется под проблему с токеном.
    rig = build_rewards()
    rig.memealerts_v2.give_bonus.side_effect = MAUserNotFoundError

    await rig.dispatcher.dispatch(build_user(), build_payload())

    rig.twitch.cancel_redemption.assert_awaited_once()
    message = rig.chat.send_message.await_args.args[1]
    assert "не найден" in message
    assert "токен" not in message.lower()
    rig.twitch.disable_reward.assert_not_awaited()


@pytest.mark.parametrize("exc", [MAInvalidTokenError, MAInvalidScopeError])
async def test_auth_error_asks_to_reconnect_and_keeps_reward(exc: Exception) -> None:
    """Токен есть, но негоден: награду не гасим — после переподключения она продолжит работать.
    Отозванный токен удаляется сам, и следующий выкуп уже попадёт в сценарий «нет токена»."""
    rig = build_rewards()
    rig.memealerts_v2.give_bonus.side_effect = exc
    user = build_user()

    await rig.dispatcher.dispatch(user, build_payload())

    rig.twitch.cancel_redemption.assert_awaited_once()
    rig.chat.send_message.assert_awaited_once_with(user, RECONNECT_REPLY)
    rig.twitch.disable_reward.assert_not_awaited()


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (MATokenExpiredError, MemealertsDepositError.TOKEN_EXPIRED),
        (MAInvalidTokenError, MemealertsDepositError.TOKEN_INVALID),
    ],
)
async def test_token_errors_record_reason(exc: Exception, error: MemealertsDepositError) -> None:
    rig, sessions, _, user = build()
    rig.memealerts_v2.give_bonus.side_effect = exc

    await rig.dispatcher.dispatch(user, build_payload())

    rig.twitch.cancel_redemption.assert_awaited_once()
    rig.twitch.disable_reward.assert_not_awaited()
    assert outcome(sessions)["status"] == MemealertsDepositStatus.FAILED.value
    assert outcome(sessions)["error"] == error.value


# ── Нет OAuth-токена: сообщение в чат и деактивация награды ─────────────────


async def test_no_token_cancels_notifies_and_disables_reward() -> None:
    """Интеграция не подключена: стример получает указание, баллы возвращаются, награда гаснет."""
    rig, sessions, statistics, _ = build()
    rig.memealerts_auth.get_token_of_user.side_effect = MANoToken
    user = no_token_user()
    order: list[str] = []
    rig.chat.send_message.side_effect = record(order, "message")
    rig.twitch.cancel_redemption.side_effect = record(order, "cancel")
    rig.twitch.disable_reward.side_effect = record(order, "disable")

    await rig.dispatcher.dispatch(user, build_payload())

    assert order == ["message", "cancel", "disable"]
    rig.chat.send_message.assert_awaited_once_with(user, DISCONNECTED_REPLY)
    rig.twitch.disable_reward.assert_awaited_once_with(user, "reward")
    rig.memealerts_v2.give_bonus.assert_not_awaited()
    rig.twitch.fulfill_redemption.assert_not_awaited()
    assert outcome(sessions)["status"] == MemealertsDepositStatus.FAILED.value
    assert outcome(sessions)["error"] == MemealertsDepositError.TOKEN_INVALID.value
    assert ("reward_memecoins", "failed") in statistics.calls


async def test_no_token_reenabled_reward_is_disabled_again() -> None:
    """Стример включил награду вручную: новый выкуп гасит её снова, пока не переподключит интеграцию."""
    rig = build_rewards(db_session_factory=make_fresh_db_factory())
    rig.memealerts_auth.get_token_of_user.side_effect = MANoToken
    await rig.dispatcher.dispatch(no_token_user(), build_payload())
    payload = build_payload()
    payload.event.redemption_id = UUID("22222222-2222-2222-2222-222222222222")

    await rig.dispatcher.dispatch(no_token_user(), payload)

    assert rig.twitch.disable_reward.await_count == 2
    assert rig.chat.send_message.await_count == 2


async def test_no_token_disable_failure_keeps_cancellation(caplog: pytest.LogCaptureFixture) -> None:
    rig, sessions, _, _ = build()
    rig.memealerts_auth.get_token_of_user.side_effect = MANoToken
    rig.twitch.disable_reward.side_effect = RuntimeError("twitch down")

    with caplog.at_level(logging.ERROR, logger="services.eventsub.rewards.base"):
        await rig.dispatcher.dispatch(no_token_user(), build_payload())

    rig.twitch.cancel_redemption.assert_awaited_once()
    rig.chat.send_message.assert_awaited_once()
    assert outcome(sessions)["error"] == MemealertsDepositError.TOKEN_INVALID.value
    # Сбой деактивации — ошибка с трейсбеком (уходит в GlitchTip), не проглоченная молча.
    assert [record for record in caplog.records if record.exc_info]


async def test_no_token_reward_already_deleted_on_twitch(caplog: pytest.LogCaptureFixture) -> None:
    rig, sessions, _, _ = build()
    rig.memealerts_auth.get_token_of_user.side_effect = MANoToken
    rig.twitch.disable_reward.side_effect = TwitchResourceNotFound("Reward not found")

    with caplog.at_level(logging.WARNING, logger="services.eventsub.rewards.base"):
        await rig.dispatcher.dispatch(no_token_user(), build_payload())

    rig.twitch.cancel_redemption.assert_awaited_once()
    assert outcome(sessions)["error"] == MemealertsDepositError.TOKEN_INVALID.value
    # Награды на Twitch нет — гасить нечего, это не ошибка.
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


# ── Сообщение об успехе ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("coins", "message"),
    [
        (1, "Начислен 1 Мемкоин для viewer-id :з"),
        (3, "Начислены 3 Мемкоина для viewer-id :з"),
        (5, "Начислено 5 Мемкоинов для viewer-id :з"),
        (11, "Начислено 11 Мемкоинов для viewer-id :з"),
        (21, "Начислен 21 Мемкоин для viewer-id :з"),
    ],
)
async def test_success_message_declension(coins: int, message: str) -> None:
    rig = build_rewards()
    user = build_user()
    user.memealerts.coins_for_reward = coins

    await rig.dispatcher.dispatch(user, build_payload())

    assert rig.chat.send_message.await_args.args[1] == message


async def test_success_message_uses_streamer_currency_names() -> None:
    rig = build_rewards()
    user = build_user()
    user.memealerts.coins_for_reward = 2
    user.memealerts.memecoin_name_genitive = "Арбузика"

    await rig.dispatcher.dispatch(user, build_payload())

    assert rig.chat.send_message.await_args.args[1] == "Начислены 2 Арбузика для viewer-id :з"


async def test_chat_failure_after_crediting_falls_back_to_plain_message() -> None:
    """Первое сообщение в чат упало — уходит запасное, начисление и fulfill продолжаются."""
    rig, sessions, _, user = build()
    rig.chat.send_message.side_effect = [RuntimeError("chat down"), None]

    await rig.dispatcher.dispatch(user, build_payload())

    assert rig.chat.send_message.await_args.args[1] == "Мемкоины для viewer начислены :з"
    rig.twitch.fulfill_redemption.assert_awaited_once()
    assert outcome(sessions)["status"] == MemealertsDepositStatus.SUCCEEDED.value


# ── Таблица ошибок: исключение Memealerts → история, лог, чат ──────────────


@pytest.mark.parametrize(
    ("exc", "error", "reply"),
    [
        (
            MADuplicateUserError("dup"),
            MemealertsDepositError.DUPLICATE_USER,
            'Найдено несколько пользователей с именем "dup". Баллы возвращены. Для начисления мемкоинов используйте ID.',
        ),
        (
            MAUserNotFoundError,
            MemealertsDepositError.USER_NOT_FOUND,
            "Пользователь не найден в MemeAlerts. Баллы возвращены. Проверьте ID или имя; новому зрителю может "
            "потребоваться забрать приветственный бонус.",
        ),
        (
            MANotSupporterError,
            MemealertsDepositError.NOT_SUPPORTER,
            "Зритель ещё не является саппортером канала в MemeAlerts. Баллы возвращены. Зрителю нужно зайти на "
            "страницу мемалёртса и забрать приветственный бонус.",
        ),
        (
            MATokenExpiredError,
            MemealertsDepositError.TOKEN_EXPIRED,
            "Ошибка начисления мемкоинов. @streamer, истёк срок действия токена. Пожалуйста, переподключите "
            "интеграцию в панели управления ботом.",
        ),
        (MAInvalidTokenError, MemealertsDepositError.TOKEN_INVALID, RECONNECT_REPLY),
        (MAInvalidScopeError, MemealertsDepositError.TOKEN_INVALID, RECONNECT_REPLY),
        (MANoToken, MemealertsDepositError.TOKEN_INVALID, DISCONNECTED_REPLY),
    ],
)
async def test_known_error_is_reported_and_cancelled(
    exc: Exception, error: MemealertsDepositError, reply: str, caplog: pytest.LogCaptureFixture
) -> None:
    rig, sessions, statistics, user = build()
    rig.memealerts_v2.give_bonus.side_effect = exc
    with caplog.at_level(logging.WARNING, logger="services.eventsub.rewards.memealerts"):
        await rig.dispatcher.dispatch(user, build_payload())

    rig.chat.send_message.assert_awaited_once_with(user, reply)
    rig.twitch.cancel_redemption.assert_awaited_once()
    rig.twitch.fulfill_redemption.assert_not_awaited()
    assert outcome(sessions)["status"] == MemealertsDepositStatus.FAILED.value
    assert outcome(sessions)["error"] == error.value
    # Известная ошибка — предупреждение без стектрейса (не ошибка в GlitchTip)
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert ("reward_memecoins", "failed") in statistics.calls


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (MAUnavailableError, MemealertsDepositError.MA_UNAVAILABLE),
        (RuntimeError("boom"), MemealertsDepositError.UNEXPECTED),
    ],
)
async def test_other_errors_record_reason(exc: Exception, error: MemealertsDepositError) -> None:
    """Недоступный API и непредвиденные ошибки: исход в истории — своя причина."""
    rig, sessions, _, user = build()
    rig.memealerts_v2.give_bonus.side_effect = exc

    await rig.dispatcher.dispatch(user, build_payload())

    rig.twitch.cancel_redemption.assert_awaited_once()
    rig.twitch.disable_reward.assert_not_awaited()
    assert outcome(sessions)["status"] == MemealertsDepositStatus.FAILED.value
    assert outcome(sessions)["error"] == error.value


async def test_unexpected_error_is_logged_with_traceback(caplog: pytest.LogCaptureFixture) -> None:
    rig, _, _, user = build()
    rig.memealerts_v2.give_bonus.side_effect = RuntimeError("boom")
    with caplog.at_level(logging.ERROR, logger="services.eventsub.rewards.memealerts"):
        await rig.dispatcher.dispatch(user, build_payload())

    assert rig.chat.send_message.await_args.args[1] == UNEXPECTED_REPLY
    assert [record for record in caplog.records if record.exc_info]


async def test_received_counts_unique_redemptions_only() -> None:
    rig, _, statistics, user = build()

    await rig.dispatcher.dispatch(user, build_payload())

    assert statistics.calls.count(("reward_memecoins", "received")) == 1
    assert statistics.calls.count(("reward_memecoins", "succeed")) == 1
    assert StatsType.REWARD_MEMECOINS.value == "reward_memecoins"
