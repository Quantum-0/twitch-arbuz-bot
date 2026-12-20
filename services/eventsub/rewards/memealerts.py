"""Награда «мемкоины»: начисление через Memealerts (OAuth) и история покупок."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from database.models import User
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
from schemas.enums import BanFeature, MemealertsDepositError, MemealertsDepositStatus
from schemas.twitch import PointRewardRedemptionWebhookSchema
from services.eventsub.rewards.base import RewardDeps, RewardHandler
from services.eventsub.rewards.deposits import finish_deposit, try_insert_deposit
from services.memes_v2 import MemealertsOAuthService, MemealertsV2Service

logger = logging.getLogger(__name__)

# У стримера нет OAuth-токена Memealerts: интеграция не подключена или отключена.
DISCONNECTED_REPLY = "Интеграция с Memealerts отключена. Стример, зайди на сайт бота и переподключи интеграцию"


@dataclass(frozen=True)
class _Failure:
    """Известная ошибка Memealerts: что записать в историю покупок, в лог и в чат.

    ``log`` и ``reply`` — шаблоны ``str.format`` с контекстом ``supporter`` (введённый
    зритель при неоднозначности), ``login`` (логин стримера), ``input`` (ввод награды).
    """

    error: MemealertsDepositError
    log: str
    reply: str


class MemealertsReward(RewardHandler):
    ban_feature = BanFeature.MEMECOINS
    ban_stats = StatsType.REWARD_MEMECOINS

    # Ошибка Memealerts → исход покупки. Проверяется сверху вниз, как каскад except.
    _FAILURES: tuple[tuple[type[Exception] | tuple[type[Exception], ...], _Failure], ...] = (
        (
            MADuplicateUserError,
            _Failure(
                MemealertsDepositError.DUPLICATE_USER,
                "Found duplicate MA user = {supporter}",
                'Найдено несколько пользователей с именем "{supporter}". Баллы возвращены. '
                "Для начисления мемкоинов используйте ID.",
            ),
        ),
        (
            MAUserNotFoundError,
            _Failure(
                MemealertsDepositError.USER_NOT_FOUND,
                "MA supporter not found: {input}",
                "Пользователь не найден в MemeAlerts. Баллы возвращены. "
                "Проверьте ID или имя; новому зрителю может потребоваться забрать приветственный бонус.",
            ),
        ),
        (
            MANotSupporterError,
            _Failure(
                MemealertsDepositError.NOT_SUPPORTER,
                "MA user is not a supporter of this streamer: {input}",
                "Зритель ещё не является саппортером канала в MemeAlerts. Баллы возвращены. "
                "Зрителю нужно зайти на страницу мемалёртса и забрать приветственный бонус.",
            ),
        ),
        (
            MATokenExpiredError,
            _Failure(
                MemealertsDepositError.TOKEN_EXPIRED,
                "MA Token expired",
                "Ошибка начисления мемкоинов. @{login}, истёк срок действия токена. "
                "Пожалуйста, переподключите интеграцию в панели управления ботом.",
            ),
        ),
        (
            (MAInvalidTokenError, MAInvalidScopeError),
            _Failure(
                MemealertsDepositError.TOKEN_INVALID,
                "MA v2 authorization is invalid",
                "Ошибка авторизации MemeAlerts. @{login}, переподключи интеграцию в панели управления ботом.",
            ),
        ),
        # Плюс деактивация награды на Twitch — см. handle: без токена интеграции
        # каждый новый выкуп отбивался бы возвратом баллов.
        (
            MANoToken,
            _Failure(
                MemealertsDepositError.TOKEN_INVALID,
                "MA integration is disconnected: no OAuth token for {login}",
                DISCONNECTED_REPLY,
            ),
        ),
    )

    _UNEXPECTED_REPLY = "Непредвиденная ошибка начисления мемкоинов! О.О Баллы возвращены!"

    def __init__(
        self,
        deps: RewardDeps,
        memealerts_v2: MemealertsV2Service,
        memealerts_auth: MemealertsOAuthService,
        db_session_factory: Callable[[], AsyncSession],
    ) -> None:
        super().__init__(deps)
        self._memealerts_v2 = memealerts_v2
        self._memealerts_auth = memealerts_auth
        self._db_session_factory = db_session_factory

    def matches(self, user: User, reward_id: str | UUID) -> bool:
        return user.memealerts.memealerts_reward == reward_id

    async def handle(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        # Цена награды — из самого вебхука (event.reward.cost): это цена на
        # момент выкупа, без дополнительного Helix-вызова.
        reward = getattr(payload.event, "reward", None)
        points_spent = reward.cost if reward is not None else None

        # Дедуп-маркер: повторная доставка вебхука не должна ни начислять
        # мемкоины второй раз, ни писать вторую строку в историю покупок.
        is_duplicate, deposit_id = await try_insert_deposit(self._db_session_factory, user, payload, points_spent)
        if is_duplicate:
            logger.warning(
                "Повторная доставка вебхука redemption=%s — начисление мемкоинов пропущено",
                payload.event.redemption_id,
            )
            self._inc("duplicate", StatsType.REWARD_MEMECOINS)
            return

        # Счётчик «received» считает уникальные выкупы, а не доставки вебхука
        # (дубли выше не инкрементируются вовсе — см. inc("duplicate")).
        self._inc("received", StatsType.REWARD_MEMECOINS)
        # Исход для истории покупок: обновляется в каждой ветке ниже (до
        # побочных эффектов), дефолт покрывает проход без явного исхода.
        # finally гарантирует фиксацию даже при исключении из чат-бота/отмены
        # награды — иначе строка зависла бы в pending навсегда, а дедуп-маркер
        # не дал бы повторной доставке вебхука доисправить её.
        status = MemealertsDepositStatus.FAILED
        error: MemealertsDepositError | None = MemealertsDepositError.UNEXPECTED
        try:
            if await self._give_bonus(user, payload):
                # Мемкоины уже начислены — фиксируем успех до побочных эффектов
                # (сообщение/fulfill): их сбой не должен записывать провал.
                status, error = MemealertsDepositStatus.SUCCEEDED, None
                await self._announce(user, payload)
                await self._actions.fulfill(user, payload)
                self._inc("succeed", StatsType.REWARD_MEMECOINS)
            else:
                await self._chat.send_message(
                    user,
                    "Ошибка начисления >.< Баллы возвращены 👀. Проверьте имя пользователя на мемалёрте!",
                )
                await self._actions.cancel(user, payload)
                self._inc("failed", StatsType.REWARD_MEMECOINS)
                status, error = MemealertsDepositStatus.FAILED, MemealertsDepositError.USER_NOT_FOUND
        except Exception as exc:
            # Исход истории фиксируем до побочных эффектов (чат, отмена): их исключение
            # не должно оставить строку с дефолтным исходом.
            status, error, reply = self._failure(exc, user, payload, status, error)
            self._inc("failed", StatsType.REWARD_MEMECOINS)
            await self._chat.send_message(user, reply)
            await self._actions.cancel(user, payload)
            if isinstance(exc, MANoToken):
                await self._actions.disable_reward(user, payload.subscription.condition.reward_id)
        finally:
            # Единственный await в finally — UPDATE истории (свои try/except внутри).
            # При отмене задачи (CancelledError — BaseException) до UPDATE дело может
            # не дойти и строка останется pending — принятая цена, как при краше процесса.
            await finish_deposit(self._db_session_factory, deposit_id, status, error)

    async def _give_bonus(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> bool:
        """Начислить мемкоины зрителю; ``False`` — Memealerts не нашёл получателя.

        Без OAuth-токена у стримера — ``MANoToken`` (строка в ``_FAILURES``).
        """
        token = await self._memealerts_auth.get_token_of_user(user)
        return await self._memealerts_v2.give_bonus(
            ma_token=token,
            streamer=user.login_name,
            supporter=payload.event.user_input,
            amount=user.memealerts.coins_for_reward,
        )

    async def _announce(self, user: User, payload: PointRewardRedemptionWebhookSchema) -> None:
        """Сообщение в чат о начислении."""
        try:  # TODO: Проверить что работает, потом убрать
            msg = "Начислен"
            if user.memealerts.coins_for_reward % 10 == 1 and user.memealerts.coins_for_reward != 11:
                coins_name = user.memealerts.memecoin_name_accusative or "Мемкоин"
            elif 1 < user.memealerts.coins_for_reward % 10 < 5 and user.memealerts.coins_for_reward != 11:
                coins_name = user.memealerts.memecoin_name_genitive or "Мемкоина"
                msg += "ы"
            else:
                coins_name = user.memealerts.memecoin_name_genitive_multiple or "Мемкоинов"
                msg += "о"

            msg += f" {user.memealerts.coins_for_reward} {coins_name} для {payload.event.user_input} :з"
            await self._chat.send_message(user, msg)
        except Exception:
            await self._chat.send_message(user, f"Мемкоины для {payload.event.user_name} начислены :з")

    def _failure(
        self,
        exc: Exception,
        user: User,
        payload: PointRewardRedemptionWebhookSchema,
        status: MemealertsDepositStatus,
        error: MemealertsDepositError | None,
    ) -> tuple[MemealertsDepositStatus, MemealertsDepositError | None, str]:
        """Провал начисления → (исход истории покупок, ответ в чат); заодно логирует.

        Ошибка из таблицы ``_FAILURES`` и любая непредвиденная перезаписывают исход;
        исключение — уже присвоенный ``SUCCEEDED``: мемкоины могли быть начислены
        (сбой fulfill/сообщения после give_bonus), и история отражает факт начисления,
        а не исход побочных эффектов.
        """
        ctx = {
            "supporter": exc.supporter if isinstance(exc, MADuplicateUserError) else "",
            "login": user.login_name,
            "input": payload.event.user_input,
        }
        for exc_type, failure in self._FAILURES:
            if isinstance(exc, exc_type):
                logger.warning(failure.log.format(**ctx))
                return MemealertsDepositStatus.FAILED, failure.error, failure.reply.format(**ctx)

        logger.error("Error handling redemption", exc_info=True)
        if status is not MemealertsDepositStatus.SUCCEEDED:
            status = MemealertsDepositStatus.FAILED
            error = (
                MemealertsDepositError.MA_UNAVAILABLE
                if isinstance(exc, MAUnavailableError)
                else MemealertsDepositError.UNEXPECTED
            )
        return status, error, self._UNEXPECTED_REPLY
