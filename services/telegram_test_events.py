"""Тестовые события в Telegram: кнопки «Проверить в Telegram» панели (/panel/telegram).

Стример отправляет в свой чат тестовое начало стрима, окончание или клип тем же
пайплайном, что и настоящие уведомления (рендер → ``TelegramGateway`` → MQTT →
twibot-tg), и видит в панели результат доставки. Спека — docs/telegram.md.

Инварианты:

- ``request_id = tg_test:{kind}:{user_id}``. Префикс не должен начинаться с
  ``stream_online`` / ``stream_offline`` / ``clip:`` — по ним
  ``handle_telegram_result`` распознаёт настоящие события и пишет ``message_id`` в БД:
  тест с таким началом подменил бы ``last_stream_message_id``.
- Состояние доставки — только Redis (``telegram:test_event:{user_id}:{kind}``). Тест не
  трогает ни ``telegram_settings``, ни журнал ``clip_deliveries``.
- Тест «окончание» в режимах ``edit`` / ``delete`` действует на тестовый пост о начале только
  в том чате, куда тот был отправлен (``chat_id`` в состоянии): иначе после перепривязки чата
  команда ушла бы с ``message_id`` чужого чата.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from services.cache import Cache

if TYPE_CHECKING:
    from database.models import TelegramSettings, User
    from services.clips_poller import ClipsPollerService
    from services.stream_notifications import StreamNotificationsService

logger = logging.getLogger(__name__)

TEST_REQUEST_PREFIX = "tg_test:"
STATE_KEY_PREFIX = "telegram:test_event"
# Сколько живёт состояние: стример смотрит на результат в панели, а тест «окончание»
# (edit/delete) берёт из него message_id тестового поста о начале.
STATE_TTL_SECONDS = 15 * 60
# Команда опубликована, результата ещё нет: повторный клик в это окно — 429.
IN_FLIGHT_SECONDS = 60
# Лимит кнопок теста — на пользователя и вид события.
TEST_RATE_LIMIT = 5
TEST_RATE_WINDOW_SECONDS = 60

STATUS_SENT = "sent"
STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
_STATUSES = (STATUS_SENT, STATUS_SUCCESS, STATUS_FAILED)

TEST_ONLINE_REQUIRED_MESSAGE = (
    "Сначала отправьте тестовое начало стрима: тестовое окончание изменит или удалит этот пост."
)
TEST_KEEP_MESSAGE = "При поведении «Ничего не делать» сообщение об окончании не отправляется."
TEST_UNAVAILABLE_MESSAGE = "TG-сервис недоступен — команда не ушла в чат. Попробуйте позже."
TEST_TWITCH_UNAVAILABLE_MESSAGE = "Twitch не отвечает — попробуйте позже."
TEST_REAUTH_MESSAGE = "Авторизация Twitch истекла — переавторизуйтесь на сайте и повторите."


class TestEventKind(StrEnum):
    """Какое уведомление проиграть в чате стримера."""

    # Не класс тестов: pytest иначе пытается собрать классы с именем Test* из тестовых модулей.
    __test__ = False

    STREAM_ONLINE = "stream_online"
    STREAM_OFFLINE = "stream_offline"
    CLIP = "clip"


class TestEventError(Exception):
    """Тестовое событие не отправлено; ``message`` показывается в панели."""

    __test__ = False

    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class TestEventState:
    """Состояние доставки одного тестового события — что видит панель."""

    __test__ = False

    status: str
    message_id: str | None = None
    message_link: str | None = None
    error: str | None = None
    # Момент записи (ISO, UTC): панель отличает свежую отправку от зависшей.
    at: str | None = None
    # Чат, куда ушло событие: тест «окончание» (edit/delete) имеет право действовать на
    # тестовый пост о начале, только пока это тот же чат.
    chat_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def request_id_for(kind: TestEventKind, user_id: int) -> str:
    return f"{TEST_REQUEST_PREFIX}{kind.value}:{user_id}"


def parse_test_request_id(request_id: str) -> tuple[TestEventKind, int] | None:
    """``tg_test:{kind}:{user_id}`` → (kind, user_id); ``None`` — не тестовое событие."""
    if not request_id.startswith(TEST_REQUEST_PREFIX):
        return None
    kind_raw, _, user_raw = request_id[len(TEST_REQUEST_PREFIX) :].partition(":")
    try:
        return TestEventKind(kind_raw), int(user_raw)
    except ValueError:
        return None


def state_key(user_id: int, kind: TestEventKind) -> str:
    return f"{STATE_KEY_PREFIX}:{user_id}:{kind.value}"


async def read_state(cache: Cache | None, user_id: int, kind: TestEventKind) -> TestEventState | None:
    """Состояние события или ``None`` (ещё не отправляли / Redis недоступен / битое значение)."""
    if cache is None:
        return None
    raw = await cache.get_str(state_key(user_id, kind))
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("status") not in _STATUSES:
        return None
    try:
        return TestEventState(**data)
    except TypeError:
        return None


async def write_state(
    cache: Cache | None,
    user_id: int,
    kind: TestEventKind,
    *,
    status: str,
    message_id: str | None = None,
    message_link: str | None = None,
    error: str | None = None,
    chat_id: str | None = None,
) -> None:
    """Записать состояние (TTL заново). Без Redis — пропуск: шлюз ``Cache`` сам глушит сбой."""
    if cache is None:
        return
    state = TestEventState(
        status=status,
        message_id=message_id,
        message_link=message_link,
        error=error,
        at=datetime.now(UTC).isoformat(),
        chat_id=chat_id,
    )
    await cache.set_str(state_key(user_id, kind), json.dumps(state.to_dict()), ttl=STATE_TTL_SECONDS)


def is_in_flight(state: TestEventState | None, *, now: datetime | None = None) -> bool:
    """Опубликовали, результата ещё нет — и с момента публикации меньше ``IN_FLIGHT_SECONDS``."""
    if state is None or state.status != STATUS_SENT or not state.at:
        return False
    try:
        at = datetime.fromisoformat(state.at)
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment - at < timedelta(seconds=IN_FLIGHT_SECONDS)


async def dispatch_test_event(
    kind: TestEventKind,
    user: User,
    tg: TelegramSettings,
    *,
    stream_notifications: StreamNotificationsService,
    clips_poller: ClipsPollerService,
    cache: Cache | None,
) -> None:
    """Отправить тестовое событие: предусловия → «отправлено» → пайплайн → итог в состоянии.

    Чат и лимит частоты проверяет роутер. Любая ошибка оставляет в состоянии ``failed``
    с причиной для панели — в том числе непредвиденный сбой пайплайна (Twitch, MQTT):
    состояние «в полёте» нельзя оставлять висеть, иначе повторный клик минуту получает 429,
    а панель ждёт результат, которого не будет.
    """
    # Поведение при окончании имеет смысл только для теста «окончание».
    behavior = (tg.stream_offline_behavior or "keep") if kind is TestEventKind.STREAM_OFFLINE else None
    if behavior == "keep":
        raise TestEventError(TEST_KEEP_MESSAGE)

    if is_in_flight(await read_state(cache, user.id, kind)):
        raise TestEventError("Предыдущее тестовое событие ещё доставляется — подождите немного.", status_code=429)

    chat_id = tg.clips_chat_id if kind is TestEventKind.CLIP else tg.stream_chat_id

    # Тест «окончание» в режимах edit/delete действует на тестовый пост о начале — как настоящее
    # окончание на настоящий пост. message_id приходит с результатом его доставки, и это тот же
    # чат: после перепривязки message_id старого чата в новом — чужое сообщение.
    online_message_id: str | None = None
    if behavior in ("edit", "delete"):
        online = await read_state(cache, user.id, TestEventKind.STREAM_ONLINE)
        if online is None or online.status != STATUS_SUCCESS or not online.message_id or online.chat_id != chat_id:
            raise TestEventError(TEST_ONLINE_REQUIRED_MESSAGE)
        online_message_id = online.message_id

    await write_state(cache, user.id, kind, status=STATUS_SENT, chat_id=chat_id)
    try:
        if kind == TestEventKind.CLIP:
            await clips_poller.send_test_clip(user, tg)
        else:
            await stream_notifications.send_test_event(user, tg, kind, online_message_id=online_message_id)
    except TestEventError as exc:
        await write_state(cache, user.id, kind, status=STATUS_FAILED, error=exc.message, chat_id=chat_id)
        raise
    except Exception:
        logger.error(
            "Тестовое событие: непредвиденный сбой пайплайна kind=%s user_id=%s",
            kind.value,
            user.id,
            exc_info=True,
        )
        await write_state(cache, user.id, kind, status=STATUS_FAILED, error=TEST_UNAVAILABLE_MESSAGE, chat_id=chat_id)
        raise TestEventError(TEST_UNAVAILABLE_MESSAGE, status_code=502) from None
