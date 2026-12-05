import logging
from collections import defaultdict, deque
from time import time
from typing import NamedTuple

from opentelemetry import trace

from schemas.enums import ChatterRole
from schemas.twitch import ChatMessageWebhookEventSchema
from utils.chat_roles import classify_chatter

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class ActiveChatter(NamedTuple):
    """Запись об активном чаттере канала в UserListManager."""

    name: str  # display name (как его видит чат)
    twitch_id: int
    login: str
    ts: float  # last_active
    role: ChatterRole


class UserListManager:
    def __init__(self, max_users_per_channel: int = 300, forget_timeout: float = 3600):
        # twitch_id/login храним рядом с display name: ключи стейта по имени
        # коллизят (одинаковые display name, смена ника), см. TARGET_COOLDOWN в
        # PantsCommand; login нужен справочнику чаттеров (ссылки twitch.tv/<login>);
        # роль — для алиасов «бота»/«модера» в таргет-командах.
        self._last_messages: dict[str, deque[ActiveChatter]] = defaultdict(deque)
        self._last_cleanup: float = time()
        self._forget_timeout: float = forget_timeout
        self._max_users_per_channel: int = max_users_per_channel

    def cleanup(self) -> None:
        q: deque[ActiveChatter]
        dt = time()
        for q in self._last_messages.values():
            while q:
                if dt - q[0].ts > self._forget_timeout:
                    q.popleft()
                else:
                    break
        self._last_cleanup = dt

    def count(self) -> int:
        """Число записей активных чаттеров по всем каналам."""
        return sum(len(q) for q in self._last_messages.values())

    def reset(self) -> int:
        """Забыть активных чаттеров на всех каналах (админский сброс, docs/redis.md).

        Список заново наполняется сообщениями чата. Возвращает число забытых записей.
        """
        forgotten = self.count()
        self._last_messages.clear()
        return forgotten

    @tracer.start_as_current_span("ChatBot: Handle User List")
    async def handle(self, channel: str, message: ChatMessageWebhookEventSchema):
        entry = ActiveChatter(
            name=message.chatter_user_name,
            twitch_id=message.chatter_user_id,
            login=message.chatter_user_login,
            ts=time(),
            role=classify_chatter(message.badges, message.chatter_user_login),
        )
        q = self._last_messages[channel.lower()]

        # Очищаем, если пора
        if entry.ts - self._last_cleanup > 60:
            self.cleanup()

        # Обновляем время и переносим в начало, если нашли
        for i, item in enumerate(q):
            if item.name == entry.name:
                del q[i]
                q.append(entry)
                self._last_messages[channel.lower()] = q
                return

        # Раз не нашли: просто добавляем в начало
        q.append(entry)

        # Если вышли за максимальный размер - удаляем первый элемент
        if len(q) > self._max_users_per_channel:
            q.popleft()

        self._last_messages[channel.lower()] = q

    def is_user_active(self, channel: str, user: str, timeout: float | None = None) -> bool:
        for item in self._last_messages[channel.lower()]:
            if item.name.lower() == user.lower():
                return timeout is None or time() - item.ts < timeout
        return False

    def get_last_active(self, channel: str, user: str, timeout: float | None = None) -> float | None:
        for item in self._last_messages[channel.lower()]:
            if item.name.lower() == user.lower():
                if timeout is not None and time() - item.ts > timeout:
                    return None
                return item.ts
        return False

    def get_active_entries(self, channel: str, timeout: float | None = None) -> list[ActiveChatter]:
        """Активные чаттеры канала, свежие первыми."""
        result: list[ActiveChatter] = []
        for item in reversed(self._last_messages[channel.lower()]):
            if timeout is not None and time() - item.ts > timeout:
                break
            result.append(item)
        return result

    def get_active_users(self, channel: str, timeout: float | None = None) -> list[tuple[str, float]]:
        return [(entry.name, entry.ts) for entry in self.get_active_entries(channel, timeout)]

    def get_active_by_roles(
        self, channel: str, roles: tuple[ChatterRole, ...], timeout: float | None = None
    ) -> list[str]:
        """Display names активных чаттеров с любой из ролей (для «бота»/«модера»)."""
        return [entry.name for entry in self.get_active_entries(channel, timeout) if entry.role in roles]
