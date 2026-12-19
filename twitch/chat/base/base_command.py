from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from opentelemetry import trace
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import TwitchUserSettings, User
from schemas.twitch import ChatMessageWebhookEventSchema
from twitch.state_manager import StateManager
from twitch.user_list_manager import UserListManager

tracer = trace.get_tracer(__name__)


class Command(ABC):
    """База команды чата.

    Зависимости приходят только конструктором: StateManager, отправка сообщения,
    фабрика сессий БД и ``chatters`` — активные чаттеры (``UserListManager``).
    Сервисы, нужные конкретной команде, тоже объявляются её конструктором и
    передаются при регистрации (``CommandsManager.register(cls, **services)``).
    Глобальный контейнер команды не используют: их можно собрать и проверить
    с явными фейками, без ``ChatBot``.
    """

    @property
    @abstractmethod
    def command_name(self) -> str:
        raise NotImplementedError

    @property
    @abstractmethod
    def command_description(self) -> str:
        raise NotImplementedError

    @property
    @abstractmethod
    def command_aliases(self) -> list[str]:
        raise NotImplementedError

    @abstractmethod
    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        raise NotImplementedError

    def is_available_for(self, streamer: User) -> bool:
        """Доступна ли команда каналу вне зависимости от его настроек (закрытая бета).

        False — команда не выполняется и не попадает в список команд (/cmdlist).
        """
        return True

    def __init__(
        self,
        sm: StateManager,
        send_message: Callable[..., Awaitable[None]],
        db_session_factory: Callable[[], AsyncSession] | None = None,
        *,
        chatters: UserListManager | None = None,
    ):
        self._state_manager = sm
        self.send_response = send_message
        self._db_session_factory = db_session_factory
        # Менеджер передаёт общий для конвейера чата экземпляр (тот же, что ведёт
        # ChatBot). Команда, собранная без него (тест, скрипт), видит пустой чат.
        self.chatters = chatters if chatters is not None else UserListManager()
        if len(self.command_aliases) == 0:
            raise RuntimeError("Command has no trigger aliases")

    def _get_db_session_factory(self) -> Callable[[], AsyncSession]:
        if self._db_session_factory is None:
            raise RuntimeError("DB session factory was not configured for command")
        return self._db_session_factory

    @asynccontextmanager
    async def db_session(self) -> AsyncIterator[AsyncSession]:
        async with self._get_db_session_factory()() as session:
            yield session

    @abstractmethod
    async def handle(self, streamer: User, message: ChatMessageWebhookEventSchema):
        current_span = trace.get_current_span()
        if current_span.is_recording():
            current_span.set_attribute("command.type", self.__class__.__name__)
