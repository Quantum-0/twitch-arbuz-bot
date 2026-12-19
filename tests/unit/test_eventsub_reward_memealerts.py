# ruff: noqa: S101

"""Награда «мемкоины» (services/eventsub/rewards/memealerts.py): начисление через Memealerts
(v2 с фолбэком на v1), история покупок и таблица ошибок «исключение → (код, лог, ответ в чат)»."""

import logging
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from memealerts.types.exceptions import MAUserNotFoundError

from exceptions import (
    MADuplicateUserError,
    MAInvalidScopeError,
    MAInvalidTokenError,
    MANoToken,
    MANotSupporterError,
    MATokenExpiredError,
    MATokenInvalidError,
    MAUnavailableError,
)
from schemas.api import StatsType
from schemas.enums import MemealertsDepositError, MemealertsDepositStatus
from services.eventsub.rewards.memealerts import MEMEALERTS_V1_MIGRATION_MESSAGE
from tests.unit.fixtures.eventsub import FakeStatistics, build_rewards, make_db_factory

REDEMPTION_ID = UUID("11111111-1111-1111-1111-111111111111")
UNEXPECTED_REPLY = "Непредвиденная ошибка начисления мемкоинов! О.О Баллы возвращены!"


def build_user() -> SimpleNamespace:
    return SimpleNamespace(
        id=1000,  # выше порога уведомления о миграции v1 → v2
        twitch_id="123",
        login_name="streamer",
        memealerts=SimpleNamespace(
            memealerts_reward="reward",
            access_token="oauth-token",
            memealerts_token="legacy-token",
            coins_for_reward=2,
            memecoin_name_accusative=None,
            memecoin_name_genitive=None,
            memecoin_name_genitive_multiple=None,
        ),
    )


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


# ── v1 / v2 ─────────────────────────────────────────────────────────────────


async def test_v1_path_records_deposit() -> None:
    rig, sessions, _, user = build()
    user.memealerts.access_token = None

    await rig.dispatcher.dispatch(user, build_payload())

    rig.memealerts.give_bonus.assert_awaited_once()
    rig.memealerts_v2.give_bonus.assert_not_awaited()
    assert outcome(sessions)["status"] == MemealertsDepositStatus.SUCCEEDED.value


async def test_v2_business_error_does_not_fallback_to_v1() -> None:
    rig = build_rewards()
    rig.memealerts_v2.give_bonus.side_effect = MAUserNotFoundError

    await rig.dispatcher.dispatch(build_user(), build_payload())

    rig.memealerts.give_bonus.assert_not_awaited()
    rig.twitch.cancel_redemption.assert_awaited_once()
    message = rig.chat.send_message.await_args.args[1]
    assert "не найден" in message
    assert "токен" not in message.lower()


async def test_v2_token_error_falls_back_to_v1() -> None:
    rig = build_rewards()
    rig.memealerts_v2.give_bonus.side_effect = MAInvalidTokenError
    rig.memealerts.give_bonus.return_value = True

    await rig.dispatcher.dispatch(build_user(), build_payload())

    rig.memealerts.give_bonus.assert_awaited_once()
    rig.twitch.fulfill_redemption.assert_awaited_once()
    rig.twitch.cancel_redemption.assert_not_awaited()


async def test_v1_streamer_gets_migration_message() -> None:
    rig = build_rewards()
    user = build_user()
    user.id = 10
    user.memealerts.access_token = None

    await rig.dispatcher.dispatch(user, build_payload())

    messages = [call.args[1] for call in rig.chat.send_message.await_args_list]
    assert messages[-1] == MEMEALERTS_V1_MIGRATION_MESSAGE


async def test_v2_streamer_gets_no_migration_message() -> None:
    rig = build_rewards()
    user = build_user()
    user.id = 10

    await rig.dispatcher.dispatch(user, build_payload())

    assert all(call.args[1] != MEMEALERTS_V1_MIGRATION_MESSAGE for call in rig.chat.send_message.await_args_list)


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
            "Ошибка начисления мемкоинов. @streamer, истёк срок действия токена. Пожалуйста, обновите токен в панели "
            "управления ботом.",
        ),
        (
            MATokenInvalidError,
            MemealertsDepositError.TOKEN_INVALID,
            "Ошибка начисления мемкоинов: Memealerts не принял установленный токен.",
        ),
        (
            MAInvalidTokenError,
            MemealertsDepositError.TOKEN_INVALID,
            "Ошибка авторизации MemeAlerts. @streamer, переподключи интеграцию в панели управления ботом.",
        ),
        (
            MAInvalidScopeError,
            MemealertsDepositError.TOKEN_INVALID,
            "Ошибка авторизации MemeAlerts. @streamer, переподключи интеграцию в панели управления ботом.",
        ),
    ],
)
async def test_known_error_is_reported_and_cancelled(
    exc: Exception, error: MemealertsDepositError, reply: str, caplog: pytest.LogCaptureFixture
) -> None:
    rig, sessions, statistics, user = build()
    rig.memealerts_v2.give_bonus.side_effect = exc
    # Ошибки авторизации v2 при живом v1-токене уходят в фолбэк, а не в таблицу.
    user.memealerts.memealerts_token = None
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
        (MANoToken, MemealertsDepositError.TOKEN_INVALID),
        (MATokenInvalidError, MemealertsDepositError.TOKEN_INVALID),
        (RuntimeError("boom"), MemealertsDepositError.UNEXPECTED),
    ],
)
async def test_v2_errors_record_reason(exc: Exception, error: MemealertsDepositError) -> None:
    """Ошибки v2-потока без v1-токена (re-raise из фолбэка) и непредвиденные."""
    rig, sessions, _, user = build()
    rig.memealerts_v2.give_bonus.side_effect = exc
    user.memealerts.memealerts_token = None

    await rig.dispatcher.dispatch(user, build_payload())

    rig.twitch.cancel_redemption.assert_awaited_once()
    rig.memealerts.give_bonus.assert_not_awaited()
    assert outcome(sessions)["status"] == MemealertsDepositStatus.FAILED.value
    assert outcome(sessions)["error"] == error.value


async def test_unexpected_error_is_logged_with_traceback(caplog: pytest.LogCaptureFixture) -> None:
    rig, _, _, user = build()
    rig.memealerts_v2.give_bonus.side_effect = RuntimeError("boom")
    with caplog.at_level(logging.ERROR, logger="services.eventsub.rewards.memealerts"):
        await rig.dispatcher.dispatch(user, build_payload())

    assert rig.chat.send_message.await_args.args[1] == UNEXPECTED_REPLY
    assert [record for record in caplog.records if record.exc_info]


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (MATokenExpiredError, MemealertsDepositError.TOKEN_EXPIRED),
        (MAInvalidTokenError, MemealertsDepositError.TOKEN_INVALID),
    ],
)
async def test_v2_fallback_errors_without_v1_token_record_reason(exc: Exception, error: MemealertsDepositError) -> None:
    # Эти ошибки входят в MEMEALERTS_V2_FALLBACK_ERRORS: при живом v1-токене
    # уходит в фолбэк; исход провала проверяем без v1-токена (re-raise).
    rig, sessions, _, user = build()
    rig.memealerts_v2.give_bonus.side_effect = exc
    user.memealerts.memealerts_token = None

    await rig.dispatcher.dispatch(user, build_payload())

    rig.memealerts.give_bonus.assert_not_awaited()
    rig.twitch.cancel_redemption.assert_awaited_once()
    assert outcome(sessions)["status"] == MemealertsDepositStatus.FAILED.value
    assert outcome(sessions)["error"] == error.value


async def test_received_counts_unique_redemptions_only() -> None:
    rig, _, statistics, user = build()

    await rig.dispatcher.dispatch(user, build_payload())

    assert statistics.calls.count(("reward_memecoins", "received")) == 1
    assert statistics.calls.count(("reward_memecoins", "succeed")) == 1
    assert StatsType.REWARD_MEMECOINS.value == "reward_memecoins"
