import asyncio
import logging
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from operator import itemgetter
from time import time
from typing import Any

import sqlalchemy as sa
from opentelemetry import trace
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import PantsDeny, TwitchUserSettings, User
from schemas.enums import ChatterRole
from services.achievements import AchievementsService
from services.pants import PantsService
from twitch.chat.base.cooldown_command import SimpleCDCommand
from twitch.state_manager import SMParam, StateManager, cooldown_ttl
from twitch.user_list_manager import ActiveChatter, UserListManager
from twitch.utils import BOT_ALIAS, MOD_ALIAS, extract_targets
from utils.misc import call_with_delay, run_in_clean_otel_context
from utils.observability import spawn_logged_task
from utils.pants import PantsStyle

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

# Ачивка «Вернул своё»: минимум участников, претендующих на трусы стримера.
PANTS_ACHIEVEMENT_MIN_PARTICIPANTS = 5

# «Драка за трусы»: в больших розыгрышах с шансом PANTS_FIGHT_CHANCE между барабанной
# дробью и объявлением победителя появляется сценка борьбы за пару. Условие —
# участников строго больше PANTS_FIGHT_MIN_PARTICIPANTS.
PANTS_FIGHT_MIN_PARTICIPANTS = 7
PANTS_FIGHT_CHANCE = 0.02
# Пауза после сценки, чтобы она не склеилась с объявлением победителя
PANTS_FIGHT_PAUSE_SEC = 2

# Стейт розыгрыша общий для ``!трусы`` и ``!сменитьтрусы``: на канале всегда один розыгрыш.
RAFFLE_COMMAND_NAME = "pants"
# От старта до финала и драматическая пауза перед объявлением победителя.
RAFFLE_FINISH_DELAY_SEC = 60
RAFFLE_FINAL_PAUSE_SEC = 3
# Потолок длительности розыгрыша: финал + обе паузы + запас. Отделяет живой
# розыгрыш от потерянного (get_live_raffle_target).
RAFFLE_MAX_DURATION_SEC = RAFFLE_FINISH_DELAY_SEC + RAFFLE_FINAL_PAUSE_SEC + PANTS_FIGHT_PAUSE_SEC + 15
# TTL ключей розыгрыша. Финишёр — фоновая задача процесса: при рестарте или сбое
# она погибает, а стейт в Redis остаётся. Дольше RAFFLE_MAX_DURATION_SEC он не имеет
# смысла, дефолтные 24 ч держали бы заблокированный канал до истечения ключей.
RAFFLE_STATE_TTL_SEC = 5 * 60


def pants_achievement_earned(channel_login: str, target: str, winner: str, participants_count: int) -> bool:
    """Стример выиграл розыгрыш собственных трусов (зрители пытались украсть,
    он поставил «+» и победил) при достаточном числе участников."""
    return (
        participants_count >= PANTS_ACHIEVEMENT_MIN_PARTICIPANTS
        and winner.lower() == target.lower() == channel_login.lower()
    )


def _target_key(target_ids: dict[str, int], name: str) -> str | int:
    """Ключ TARGET_COOLDOWN: twitch-id цели (резолв по имени из снапшота активных,
    см. _handle), фолбэк — имя. По имени ключ коллизит (одинаковые display name)
    и обходится сменой ника."""
    return target_ids.get(name.lower(), name)


@dataclass(frozen=True)
class RaffleContext:
    """Контекст идущего розыгрыша (Redis, SMParam.RAFFLE_INFO).

    ``target`` — тройка (twitch_id, login, display_name) цели; ``style`` —
    снапшот вида разыгрываемой пары; ``mode``: ``raffle`` — обычный розыгрыш,
    ``change`` — розыгрыш сменённой пары (``!сменитьтрусы``); ``started_at`` —
    ``time()`` старта (по умолчанию — сейчас), по нему ``get_live_raffle_target``
    отличает живой розыгрыш от потерянного.
    """

    target_id: int | None
    target_login: str | None
    target_name: str
    style: PantsStyle | None
    mode: str = "raffle"
    started_at: float = field(default_factory=time)

    def to_state(self) -> dict[str, Any]:
        return {
            "target": [self.target_id, self.target_login, self.target_name],
            "style": [self.style.color, self.style.adj, self.style.noun] if self.style else None,
            "mode": self.mode,
            "started_at": self.started_at,
        }

    @classmethod
    def from_state(cls, raw: dict[str, Any] | None) -> "RaffleContext | None":
        """None — контекста нет или стейт повреждён (тогда розыгрыш завершится
        анонимно и без записи в журнал, но стейт будет вычищен)."""
        if not raw:
            return None
        try:
            target = raw.get("target") or []
            style_raw = raw.get("style")
            return cls(
                target_id=target[0] if len(target) > 0 else None,
                target_login=target[1] if len(target) > 1 else None,
                target_name=target[2] if len(target) > 2 else "",
                style=PantsStyle(*style_raw) if style_raw else None,
                mode=raw.get("mode", "raffle"),
                started_at=float(raw.get("started_at") or 0),
            )
        except Exception:
            logger.warning("Pants: malformed raffle context state: %r", raw, exc_info=True)
            return None


async def clear_raffle_state(sm: StateManager, channel_login: str) -> None:
    for param in (SMParam.USER, SMParam.PARTICIPANTS, SMParam.RAFFLE_INFO):
        await sm.del_state(channel=channel_login, command=RAFFLE_COMMAND_NAME, param=param)


async def get_live_raffle_target(sm: StateManager, channel_login: str) -> str | None:
    """Имя цели идущего розыгрыша или ``None``, если розыгрыша нет либо он потерян.

    Финишёр — фоновая задача процесса: она гибнет при рестарте или падает сама
    (сбой отправки в финале), а стейт в Redis остаётся и блокирует канал. Живой
    розыгрыш длится не дольше ``RAFFLE_MAX_DURATION_SEC``, поэтому более старый
    стейт — как и записанный без времени старта (прошлая версия кода) — считаем
    потерянным и чистим.
    """
    target = await sm.get_state(channel=channel_login, command=RAFFLE_COMMAND_NAME, param=SMParam.USER)
    if not target:
        return None
    ctx = RaffleContext.from_state(
        await sm.get_state(channel=channel_login, command=RAFFLE_COMMAND_NAME, param=SMParam.RAFFLE_INFO)
    )
    if ctx is not None and ctx.started_at and time() - ctx.started_at <= RAFFLE_MAX_DURATION_SEC:
        return target
    logger.warning(
        "Pants: lost raffle on channel %s (target %s, started %s), clearing state",
        channel_login,
        target,
        ctx.started_at if ctx is not None else None,
    )
    await clear_raffle_state(sm, channel_login)
    return None


def _participants_phrase(count: int) -> str:
    """«принял участие аж целый N человек/человека» — склонение количества."""
    if count % 10 == 1 and count % 100 != 11:
        return f"принял участие аж целый {count} человек!"
    few = 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14
    return f"приняло участие аж целых {count} {'человека' if few else 'человек'}!"


def _winner_message(style: PantsStyle | None, winner: str, target: str) -> str:
    """Сообщение победителю; вид пары — родительный падеж («обладателем ...»)."""
    if winner.lower() == target.lower():
        own = f" собственных {style.title(genitive=True)}!" if style else " собственных трусов!"
        return (
            f"@{winner} ! Поздравляем, сегодня ты становишься счастливым обладателем{own}"
            f" Надевай их скорее обратно! И больше не снимай!"
        )
    pants_phrase = f" {style.title(genitive=True)} @{target} !" if style else f" трусов @{target} !"
    return f"@{winner} ! Поздравляем, сегодня ты становишься счастливым обладателем{pants_phrase}"


def _fight_rival(participants: Sequence[list[Any]], winner_entry: list[Any]) -> list[Any] | None:
    """Соперник победителя в «драке за трусы» или ``None``, если драки не будет.

    Драка — редкое событие больших розыгрышей: участников строго больше
    ``PANTS_FIGHT_MIN_PARTICIPANTS`` и сработал шанс ``PANTS_FIGHT_CHANCE``.
    Соперник — случайный участник, но не сам победитель.
    """
    if len(participants) <= PANTS_FIGHT_MIN_PARTICIPANTS or random.random() >= PANTS_FIGHT_CHANCE:
        return None
    rivals = [entry for entry in participants if entry[1] != winner_entry[1]]
    return random.choice(rivals) if rivals else None


def _fight_message(winner: str, rival: str, target: str) -> str:
    """Сценка «драка за трусы»: победитель вырывает пару у соперника."""
    return (
        f"@{winner} и @{rival} буквально дерутся за трусы @{target},"
        f" но по итогу @{winner} прям зубами вырывает их из коварных лапищ @{rival} и убегает, коварно хихикая"
    )


class PantsRaffleMixin:
    """Общий движок розыгрыша трусов: стейт, таймер финала, запись в журнал.

    Используется ``PantsCommand`` (обычный розыгрыш) и ``PantsChangeCommand``
    (розыгрыш сменённой пары). Работает поверх атрибутов ``Command``
    (аннотированы ниже): ``_state_manager`` / ``send_response``; стейт-ключи —
    общие, под ``PantsCommand.command_name`` (розыгрыш на канале всегда один).
    Сервисы ``_pants`` (журнал передач) и ``_achievements`` (ачивка «Вернул своё»)
    команда получает конструктором.
    """

    _state_manager: StateManager
    send_response: Callable[..., Awaitable[None]]
    _pants: PantsService
    _achievements: AchievementsService

    @property
    def _raffle_command_name(self) -> str:
        return RAFFLE_COMMAND_NAME

    async def _clear_raffle_state(self, channel_login: str) -> None:
        await clear_raffle_state(self._state_manager, channel_login)

    async def start_raffle(self, channel: User, target: ActiveChatter, style: PantsStyle | None, mode: str) -> None:
        """Поставить стейт розыгрыша и запустить 60-секундный таймер финала.

        Сообщение-анонс возвращает вызывающая команда (единый поток ответа
        SimpleCDCommand), здесь — только механика.
        """
        ctx = RaffleContext(
            target_id=target.twitch_id,
            target_login=target.login,
            target_name=target.name,
            style=style,
            mode=mode,
            started_at=time(),
        )
        # Флаг-замок (USER) ставим последним: читатель, увидевший его, всегда
        # застанет на месте и контекст — иначе get_live_raffle_target принял бы
        # только что начатый розыгрыш за потерянный
        for param, value in (
            (SMParam.PARTICIPANTS, []),
            (SMParam.RAFFLE_INFO, ctx.to_state()),
            (SMParam.USER, target.name),
        ):
            await self._state_manager.set_state(
                value,
                channel=channel.login_name,
                command=RAFFLE_COMMAND_NAME,
                param=param,
                ttl=RAFFLE_STATE_TTL_SEC,
            )
        spawn_logged_task(
            call_with_delay(
                RAFFLE_FINISH_DELAY_SEC, run_in_clean_otel_context(self.finish_raffle(channel, target.name))
            ),
            name=f"pants_raffle_finish:{channel.login_name}",
        )

    async def _raffle_intact(self, channel: User, target: str, winner_entry: list[Any]) -> bool:
        """Розыгрыш не отменён и не заменён: имя цели то же и победитель всё ещё
        в списке участников. Сверка после пауз финала."""
        user_after_pause = await self._state_manager.get_state(
            channel=channel.login_name, command=self._raffle_command_name, param=SMParam.USER
        )
        participants_after_pause = await self._state_manager.get_state(
            channel=channel.login_name, command=self._raffle_command_name, param=SMParam.PARTICIPANTS
        )
        return bool(
            user_after_pause
            and user_after_pause.lower() == target.lower()
            and isinstance(participants_after_pause, list)
            and winner_entry in participants_after_pause
        )

    async def _play_fight(self, channel: User, target: str, winner_entry: list[Any], rival: list[Any]) -> bool:
        """Сценка «драка за трусы»: сообщение, пауза, повторная сверка стейта.

        ``False`` — во время паузы розыгрыш отменили «-» или заменили: финал
        сворачивается, победителя не объявляем.
        """
        await self.send_response(chat=channel, message=_fight_message(winner_entry[2], rival[2], target))
        await asyncio.sleep(PANTS_FIGHT_PAUSE_SEC)
        return await self._raffle_intact(channel, target, winner_entry)

    async def finish_raffle(self, channel: User, target: str) -> None:
        """Финал: выбор победителя, анонс, запись передачи в журнал, ачивка."""
        logger.info("Finishing raffle for channel %s", channel.login_name)
        with tracer.start_as_current_span("Pants Raffle: Processing Result"):
            target_from_sm = await self._state_manager.get_state(
                channel=channel.login_name, command=self._raffle_command_name, param=SMParam.USER
            )
            participants: list[list[Any]] | None = await self._state_manager.get_state(
                channel=channel.login_name, command=self._raffle_command_name, param=SMParam.PARTICIPANTS
            )
            ctx_raw = await self._state_manager.get_state(
                channel=channel.login_name, command=self._raffle_command_name, param=SMParam.RAFFLE_INFO
            )
            ctx = RaffleContext.from_state(ctx_raw)
            logger.info("Participants: %s", participants)
            if participants is None or not target_from_sm or target_from_sm.lower() != target.lower():
                logger.info("Raffle was canceled")
                return
            # Защита от кривого/легаси стейта (деплой посреди розыгрыша: раньше
            # участники были set'ом имён) — такой розыгрыш не финишируем по данным.
            # Валидный пустой список («никто не ставил +») — не легаси.
            if any(not isinstance(p, list) or len(p) != 3 for p in participants):
                logger.warning("Raffle has malformed participants state, dropping raffle")
                await self._clear_raffle_state(channel.login_name)
                return

            if len(participants) == 0:
                logger.info("Nobody entered")
                if ctx is not None and ctx.mode == "change":
                    message = (
                        f"Розыгрыш окончен! Но старые трусы @{target} никто не захотел забирать,"
                        f" поэтому они улетают в стирку навсегда :c"
                    )
                else:
                    message = (
                        f"Розыгрыш окончен! Но, к сожалению, никто не принял участие в розыгрыше"
                        f" твоих трусов, @{target}, поэтому они остаются при тебе :с"
                    )
                await self.send_response(chat=channel, message=message)
                await self._clear_raffle_state(channel.login_name)
                return

            winner_entry: list[Any] = random.choice(list(participants))
            winner_name: str = winner_entry[2]
            fight_rival = _fight_rival(participants, winner_entry)
            logger.info("winner = %s", winner_name)

            # Информируем об окончании розыгрыша
            participants_count = len(participants)
            msg = (
                f"Розыгрыш трусов окончен! В нашей лотерее {_participants_phrase(participants_count)}"
                f" Время объявлять победителя! Итак.. Трусы @{target} сегодня получааааает... *барабанная дробь*"
            )
            await self.send_response(chat=channel, message=msg)

        await asyncio.sleep(RAFFLE_FINAL_PAUSE_SEC)

        with tracer.start_as_current_span("Pants Raffle: Announce Winner"):
            # Жертва могла отменить розыгрыш «-» во время драматической паузы:
            # хендлер уже почистил стейт и ответил «розыгрыш отменяется» —
            # победителя не объявляем и передачу не пишем. Сверяем и имя цели,
            # и что победитель всё ещё в списке участников: иначе при отмене
            # и мгновенном новом розыгрыше той же цели финал старого украл бы
            # результат нового
            if not await self._raffle_intact(channel, target, winner_entry):
                logger.info("Raffle was canceled/replaced during the final pause")
                return

            # «Драка за трусы» — до объявления победителя. Пауза после неё — ещё одно
            # окно для отмены «-», поэтому стейт сверяем повторно
            if fight_rival is not None and not await self._play_fight(channel, target, winner_entry, fight_rival):
                logger.info("Raffle was canceled/replaced during the fight pause")
                return

            # Объявляем победителя (склонение — внутри хелпера)
            style = ctx.style if ctx is not None else None
            if winner_name.lower() == target.lower():
                logger.info("Winner = self")
            await self.send_response(chat=channel, message=_winner_message(style, winner_name, target))

            await self._clear_raffle_state(channel.login_name)
            logger.info("State for pants raffle is erased")

            await self._record_transfer(channel, ctx, winner_entry, participants_count)

            # Ачивка «Вернул своё»: свой канал, свои трусы, победа при 5+ участниках.
            # Только обычный розыгрыш: выигрыш своей сменённой пары — не «зрители
            # пытались украсть». После очистки стейтов и под try: сбой ачивки
            # не должен ломать розыгрыш.
            if (
                ctx is not None
                and ctx.mode == "raffle"
                and pants_achievement_earned(channel.login_name, target, winner_name, participants_count)
            ):
                try:
                    await self._achievements.unlock(channel.twitch_id, "pants_kept")
                except Exception:
                    logger.warning("Pants achievement unlock failed", exc_info=True)

    async def _record_transfer(
        self, channel: User, ctx: RaffleContext | None, winner_entry: list[Any], participants_count: int
    ) -> None:
        """Записать передачу в журнал (сервис глушит свои ошибки сам).

        Без снапшота вида (БД лежала при старте) запись пропускаем: фейковый
        вид в журнале хуже отсутствия записи.
        """
        if ctx is None or not ctx.target_id or not winner_entry[0] or ctx.style is None:
            logger.warning("Pants: skip transfer record, no raffle context, target id or style")
            return
        try:
            await self._pants.record_win(
                channel_id=int(channel.twitch_id),
                target=(ctx.target_id, ctx.target_login or "", ctx.target_name),
                winner=(winner_entry[0], winner_entry[1], winner_entry[2]),
                style=ctx.style,
                participants_count=participants_count,
            )
        except Exception:
            logger.warning("Pants: transfer record failed", exc_info=True)


class PantsCommand(PantsRaffleMixin, SimpleCDCommand):
    command_name = RAFFLE_COMMAND_NAME
    command_aliases = ["трусы", "pants"]
    command_description = "Запустить розыгрыш трусов"

    cooldown_timer_per_chat = 3
    cooldown_timer_per_user = 5
    cooldown_timer_per_target = 1200

    def __init__(
        self,
        sm: StateManager,
        send_message: Callable[..., Awaitable[None]],
        db_session_factory: Callable[[], AsyncSession] | None = None,
        *,
        chatters: UserListManager | None = None,
        pants: PantsService,
        achievements: AchievementsService,
    ) -> None:
        super().__init__(sm, send_message, db_session_factory, chatters=chatters)
        self._pants = pants
        self._achievements = achievements

    async def check_denied(self, *names: str) -> Sequence[PantsDeny]:
        async with self.db_session() as session:
            result = await session.execute(sa.select(PantsDeny).where(PantsDeny.name.in_([n.lower() for n in names])))
            return result.scalars().all()

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    async def _explicit_target(
        self, streamer: User, user: str, message: str, active_users: list[str]
    ) -> tuple[str | None, str | None]:
        """Явная цель «!трусы @имя/стримера/бота/модера/...»: (target, None) при
        успехе, (None, ответ-отказ) при ошибке, (None, None) — цель не указана.
        Здесь же — валидация цели (активность, deny-лист)."""
        targets = await extract_targets(
            message,
            streamer.login_name,
            user,
            partial(self.chatters.get_random_active_user, streamer),
            partial(self.chatters.get_active_users, streamer.login_name),
            # Наш бот не участвует в розыгрыше трусов: его исходящие не приходят
            # вебхуком, в списке активных он не бывает
            partial(self.chatters.get_random_active_bot, streamer, include_self=False),
            partial(self.chatters.get_random_active_mod, streamer),
        )
        logger.debug("Target = %s", targets)
        if not targets:
            words = {word.lower() for word in message.split()}
            if words & BOT_ALIAS:
                return None, "Не нашлось активных ботов, чьи трусы можно стащить :с"
            if words & MOD_ALIAS:
                return None, "Не нашлось модераторов, чьи трусы можно стащить :с"
            # «!трусы @» без ника: юзер явно хотел цель — не подсовываем рандом
            if any(word.startswith("@") for word in message.split()[1:]):
                return (
                    None,
                    'Не вижу такого пользователя :< Разыгрывать трусы можно только тех людей, кто писал в чатик ^^"',
                )
            return None, None
        if len(targets) > 1:
            return (
                None,
                "Для розыгрыша трусов нужно выбрать только одну цель! Нельзя утаскивать трусы у людей массово, это неприлично!",
            )
        target = targets[0][1:]
        if target.lower() not in {usr.lower() for usr in active_users}:
            return (
                None,
                'Не вижу такого пользователя :< Разыгрывать трусы можно только тех людей, кто писал в чатик ^^"',
            )
        if await self.check_denied(target):
            return None, "К сожалению, данный пользователь запретил разыгрывать свои трусы :с Выбери другую жертву!"
        return target, None

    async def _random_target(
        self, streamer: User, active_users: list[str], target_ids: dict[str, int]
    ) -> tuple[str | None, str | None]:
        """Случайная цель без КД и deny: (target, None) или (None, ответ-отказ)."""
        users_last_ts: dict[str, float | None] = {
            usr: await self._state_manager.get_state(
                channel=streamer.login_name,
                command=self.command_name,
                user=_target_key(target_ids, usr),
                param=SMParam.TARGET_COOLDOWN,
            )
            for usr in active_users
        }
        # Фильтруем по КД и запрещённым
        targets = [
            usr
            for usr in active_users
            if (users_last_ts[usr] is None) or (time() - (users_last_ts[usr] or 0.0) > self.cooldown_timer_per_target)
        ]
        targets = [usr for usr in targets if not (await self.check_denied(usr))]
        if len(targets) > 0:
            target = random.choice(targets)
            logger.debug("Chosen random target: %s", target)
            return target, None

        logger.debug("No targets")
        users_with_cd = [(k, v) for k, v in users_last_ts.items() if v is not None]
        if not users_with_cd:
            return None, "К сожалению, в чате нет пользователей, чьи трусы можно было бы разыграть"
        min_item: tuple[str, float] = min(users_with_cd, key=itemgetter(1))
        min_delta = time() - min_item[1]
        return None, (
            f"К сожалению, все трусы текущих чатерсов были разыграны"
            f" за последние {int(self.cooldown_timer_per_target / 60)} минут,"
            f" поэтому пока нет трусов для розыгрыша :<"
            f" Трусы @{min_item[0]} разыграть можно будет через {self.cooldown_timer_per_target - int(min_delta)} секунд!"
        )

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        logger.debug("Handle pants raffle")

        # Проверка — идёт ли уже розыгрыш (потерянный после рестарта/сбоя
        # финишёра чистится прямо здесь и пускает новый)
        pants_user = await get_live_raffle_target(self._state_manager, streamer.login_name)
        if pants_user:
            logger.debug("Cancel, because raffle is active on channel")
            return f"Невозможно начать новый розыгрыш трусов, пока не разыграли трусы @{pants_user}"

        # Берём активных чаттерсов: имя + twitch-id (ключ TARGET_COOLDOWN — по id,
        # чтобы одинаковые display name не склеивались, а смена ника не обходила КД)
        active_entries: list[tuple[str, int]] = await self.chatters.get_last_active_users_with_ids(streamer.login_name)
        active_users: list[str] = [name for name, _ in active_entries]
        target_ids: dict[str, int] = {name.lower(): twitch_id for name, twitch_id in active_entries}

        # Выбор цели (валидация явной цели — внутри хелпера)
        target, reject = await self._explicit_target(streamer, user, message, active_users)
        if reject:
            return reject

        logger.debug("Parsed target: %s", target)

        # Выбор рандомной цели
        if not target:
            target, reject = await self._random_target(streamer, active_users, target_ids)
            if reject:
                return reject

        # К этому моменту цель гарантированно выбрана: явная назначена хелпером
        # (иначе вернули отказ), случайная — выше (иначе вернули ответ).
        if target is None:
            return None

        # Проверяем кулдаун для цели
        last_ts = await self._state_manager.get_state(
            channel=streamer.login_name,
            command=self.command_name,
            user=_target_key(target_ids, target),
            param=SMParam.TARGET_COOLDOWN,
        )
        logger.debug(
            "last_ts for target = %s, time = %s, delta = %s",
            last_ts,
            time(),
            (time() - last_ts) if last_ts else None,
        )
        if last_ts and time() - last_ts < self.cooldown_timer_per_target:
            return f"Трусы @{target} уже были недавно разыграны. Давайте позволим @{target} сперва найти и надеть новые трусы, а потом уже разыграем их"

        # Полная запись цели (id, login, name) — для стейта и справочника чаттеров
        target_entry = await self.chatters.get_active_chatter(streamer.login_name, target)
        if target_entry is None:
            target_entry = ActiveChatter(
                name=target,
                twitch_id=target_ids.get(target.lower(), 0),
                login=target.lower(),
                ts=time(),
                role=ChatterRole.CHATTER,
            )

        # Вид пары цели (генерация при первом розыгрыше + недельный авто-ресет);
        # None — БД недоступна, играем анонимными «трусами»
        style = await self._target_style(target_entry)

        # Запускаем розыгрыш
        await self.start_raffle(streamer, target_entry, style, mode="raffle")

        # Ставим кулдаун
        await self._state_manager.set_state(
            value=time(),
            channel=streamer.login_name,
            command=self.command_name,
            user=_target_key(target_ids, target),
            param=SMParam.TARGET_COOLDOWN,
            ttl=cooldown_ttl(self.cooldown_timer_per_target),
        )
        if style is not None:
            return (
                f"Внимание, объявляется розыгрыш {style.title(genitive=True)} @{target} !"
                f" Ставьте '+' в чат, чтобы принять участие в розыгрыше!"
            )
        return (
            f"Внимание, объявляется розыгрыш трусов @{target} ! Ставьте '+' в чат, чтобы принять участие в розыгрыше!"
        )

    async def _target_style(self, target: ActiveChatter) -> PantsStyle | None:
        if not target.twitch_id:
            return None
        try:
            return await self._pants.get_or_create_current(target.twitch_id, target.login, target.name)
        except Exception:
            logger.warning("Pants: target style lookup failed", exc_info=True)
            return None

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return ""
