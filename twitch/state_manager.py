from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import AsyncIterator
from enum import StrEnum, auto


class SMParam(StrEnum):
    DEFAULT = auto()
    COOLDOWN = auto()
    CALL_COUNT = auto()
    # COUNT_RECEIVED = auto()
    PREVIOUS_VALUE = auto()
    PREVIOUS_VALUE_TIME = auto()
    LAST_APPLY = auto()

    # Pyramid
    USER = auto()
    EMOTE = auto()
    HEIGHT = auto()
    DIRECTION = auto()

    # Pants
    TARGET_COOLDOWN = auto()
    PARTICIPANTS = auto()
    RAFFLE_INFO = auto()


COMMAND_TYPE = str
CHANNEL_TYPE = str
# Юзер — twitch-ID (int) или логин (str): часть команд кладёт стейт по ID,
# часть (лурк, пирамидки) — по логину; оба варианта поддерживаются рантаймом.
USER_TYPE = str | int
VALUE_TYPE = str | int | float | set[str] | list | dict | bool | None
PARAM_TYPE = SMParam

COMMON_CHANNEL: CHANNEL_TYPE = "COMMON"
COMMON_USER: USER_TYPE = -1
COMMON_COMMAND: COMMAND_TYPE = "ALL_COMMANDS"

# Запас к TTL ключей кулдаунов, которые ставятся простой записью (``!бан``,
# ``!сменитьтрусы``, «что за игра», КД целей ``!трусы``, ``CALL_COUNT``/``LAST_APPLY``).
# Значение такого ключа — timestamp, кулдаун проверяется сравнением времени, поэтому
# ключу достаточно пережить сам кулдаун: без явного TTL он живёт дефолтные 24 ч
# (container.py), и в стейте копятся тысячи мёртвых ключей секундных кулдаунов.
# Кулдауны базовых классов команд и TTS занимает ``take_cooldown`` — их ключ живёт
# ровно срок кулдауна, без запаса (twitch/chat/base/cooldown.py).
COOLDOWN_TTL_MARGIN_SEC = 60


def cooldown_ttl(cooldown_sec: int | float | None) -> int | None:
    """TTL ключа кулдауна: длительность КД + запас; None — КД нет (ключ и не пишется)."""
    return int(cooldown_sec) + COOLDOWN_TTL_MARGIN_SEC if cooldown_sec else None


class StateManager(ABC):
    @abstractmethod
    async def get_state(
        self,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
    ):
        raise NotImplementedError

    @abstractmethod
    async def set_state(
        self,
        value: VALUE_TYPE,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
        ttl: int | None = None,
    ):
        """Записать стейт.

        ``ttl`` — срок жизни ключа в секундах (Redis); None — дефолтный TTL
        менеджера (24 ч, container.py). Для ключей кулдаунов, которые ставятся
        этой записью, — ``cooldown_ttl()``: их значение имеет смысл только пока
        действует кулдаун.
        """
        raise NotImplementedError

    @abstractmethod
    async def set_state_nx(
        self,
        value: VALUE_TYPE,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
        ttl: int,
    ) -> bool:
        """Записать стейт, только если ключа ещё нет (Redis: ``SET NX EX``).

        True — ключ записан этим вызовом, False — ключ уже существует. Атомарно:
        из двух одновременных вызовов True получает ровно один.
        """
        raise NotImplementedError

    @abstractmethod
    async def del_state(
        self,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
    ):
        raise NotImplementedError

    @abstractmethod
    def get_all_from_channel(
        self,
        *,
        channel: str = COMMON_CHANNEL,
    ) -> AsyncIterator[tuple[USER_TYPE, COMMAND_TYPE, PARAM_TYPE, VALUE_TYPE]]:
        raise NotImplementedError


class InMemoryStateManager(StateManager):
    async def get_all_from_channel(
        self,
        *,
        channel: str = COMMON_CHANNEL,
    ) -> AsyncIterator[tuple[USER_TYPE, COMMAND_TYPE, PARAM_TYPE, VALUE_TYPE]]:
        if channel not in self._storage:
            return
        for user in self._storage[channel]:
            for command in self._storage[channel][user]:
                for param in self._storage[channel][user][command]:
                    yield (
                        user,
                        command,
                        param,
                        self._storage[channel][user][command][param],
                    )

    async def del_state(
        self,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
    ):
        await self.set_state(value=None, channel=channel, user=user, command=command, param=param)

    def __init__(self, channels_size: int = 30, users_size: int = 100):
        self.channels_size = channels_size
        self.users_size = users_size
        self._storage: OrderedDict[
            CHANNEL_TYPE,
            OrderedDict[
                USER_TYPE,
                OrderedDict[COMMAND_TYPE, OrderedDict[PARAM_TYPE, VALUE_TYPE]],
            ],
        ] = OrderedDict[
            CHANNEL_TYPE,
            OrderedDict[
                USER_TYPE,
                OrderedDict[COMMAND_TYPE, OrderedDict[PARAM_TYPE, VALUE_TYPE]],
            ],
        ]()

    async def get_state(
        self,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
    ) -> VALUE_TYPE:
        channel = channel.lower()
        command = command.lower()
        param = PARAM_TYPE(param.lower())
        if isinstance(user, str):
            user = user.lower()
        if channel in self._storage:
            if user in self._storage[channel]:
                if command in self._storage[channel][user]:
                    if param in self._storage[channel][user][command]:
                        return self._storage[channel][user][command][param]
        return None

    async def set_state(
        self,
        value: VALUE_TYPE,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
        ttl: int | None = None,  # noqa: ARG002 — in-memory хранилище без TTL
    ):
        channel = channel.lower()
        command = command.lower()
        param = PARAM_TYPE(param.lower())
        if isinstance(user, str):
            user = user.lower()
        if channel not in self._storage:
            self._storage[channel] = OrderedDict[USER_TYPE, OrderedDict[str, OrderedDict[SMParam, VALUE_TYPE]]]()
        if user not in self._storage[channel]:
            self._storage[channel][user] = OrderedDict[str, OrderedDict[SMParam, VALUE_TYPE]]()
        if command not in self._storage[channel][user]:
            self._storage[channel][user][command] = OrderedDict[SMParam, VALUE_TYPE]()
        if value is None and param in self._storage[channel][user][command]:
            del self._storage[channel][user][command][param]
        else:
            self._storage[channel][user][command][param] = value

    async def set_state_nx(
        self,
        value: VALUE_TYPE,
        *,
        channel: str = COMMON_CHANNEL,
        user: USER_TYPE = COMMON_USER,
        command: str = COMMON_COMMAND,
        param: PARAM_TYPE = PARAM_TYPE.DEFAULT,
        ttl: int,  # noqa: ARG002 — in-memory хранилище без TTL
    ) -> bool:
        # Без await между проверкой и записью: в одном event loop операция атомарна
        existing = await self.get_state(channel=channel, user=user, command=command, param=param)
        if existing is not None:
            return False
        await self.set_state(value, channel=channel, user=user, command=command, param=param, ttl=ttl)
        return True


async def acquire_cooldown(
    sm: StateManager, *, channel: str, user: USER_TYPE, command: str, cooldown_sec: int, now: float
) -> bool:
    """Занять кулдаун атомарно. True — занят этим вызовом, False — ключ уже существует.

    Ключ живёт ровно срок кулдауна (без запаса ``COOLDOWN_TTL_MARGIN_SEC``): пока
    он есть, кулдаун действует. Поэтому отдельной проверки «не действует ли уже»
    перед записью нет — занятие и есть проверка, и два одновременных вызова не
    проходят оба.
    """
    return await sm.set_state_nx(
        now,
        channel=channel,
        user=user,
        command=command,
        param=SMParam.COOLDOWN,
        ttl=max(1, int(cooldown_sec)),
    )
