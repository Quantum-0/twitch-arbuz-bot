"""Telegram-уведомления о начале/окончании/перезапуске стрима.

Выделено из бывшего ``TwitchEventSubService`` (остальные EventSub-домены — награды,
мемкоины, стикеры, TTS, revocation, рейды — теперь пакет ``services/eventsub/``).
Спецификация поведения — ``docs/telegram.md``.

Модель (W = ``settings.app.stream_restart_window_minutes``, дефолт 15 мин):

- ``stream.offline`` → ничего не делает сразу: ставит APScheduler-джобу
  ``stream_offline_deferred:{user_id}`` на ``now + W`` (``replace_existing`` —
  серия падений перезапускает таймер).
- ``stream.online`` при живой джобе → быстрый перезапуск: джоба отменяется;
  ``silent``/``edit`` — тишина, ``notify`` — сообщение о рестарте не чаще
  одного за W (Redis-CD ``telegram:restart_notify_cd``).
- ``stream.online`` без джобы → новый стрим: обычный пост «начало стрима» с кнопками-ссылками
  из ``stream_buttons`` (``services/stream_buttons.py``).
- Джоба (``process_deferred_stream_offline``) → проверка Get Streams: онлайн →
  тихо выйти (гонка offline/online); офлайн → подтверждённое окончание:
  ``delete``/``message``/``edit``/``keep`` по ``stream_offline_behavior``. Текст и
  кнопки об окончании — одни на ``message`` (отдельным сообщением) и ``edit`` (вместо
  поста о начале): название и категория берутся из ``last_stream_meta``, ``{length}`` —
  от ``started_at`` события stream.online до момента события stream.offline.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from apscheduler.jobstores.base import JobLookupError
from opentelemetry import trace
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from config import settings
from database.models import TelegramSettings, User
from schemas.telegram import InlineButton
from schemas.twitch import StreamOfflineSchema, StreamOnlineSchema
from services.cache import Cache
from services.stream_buttons import DEFAULT_STREAM_OFFLINE_BUTTONS, build_stream_buttons
from services.telegram_gateway import TelegramGateway
from services.telegram_test_events import (
    TEST_KEEP_MESSAGE,
    TEST_ONLINE_REQUIRED_MESSAGE,
    TEST_UNAVAILABLE_MESSAGE,
    TestEventError,
    TestEventKind,
    request_id_for,
)
from twitch.client.twitch import Twitch
from utils.observability import spawn_logged_task

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

_STREAM_ONLINE_REQUEST_PREFIX = "stream_online"
_STREAM_OFFLINE_REQUEST_PREFIX = "stream_offline"
# Текст об окончании по умолчанию; панель повторяет его в TG_DEFAULT_OFFLINE_TEMPLATE.
DEFAULT_STREAM_OFFLINE_TEMPLATE = "Стрим {title} завершён.\nДлительность: {length}."
_STREAM_RESTART_TEXT = "🟠 Стрим упал, но был перезапущен."
# Длительность неизвестна (пост о начале не отправлялся или время старта не сохранилось).
_UNKNOWN_LENGTH = "—"
# Redis-ключ CD сообщений о рестарте (режим notify): не чаще одного за окно.
_RESTART_NOTIFY_CD_REDIS_KEY = "telegram:restart_notify_cd"

# Префикс APScheduler-джобы подтверждения окончания стрима (docs/telegram.md):
# ставится в handle_stream_offline, снимается быстрым перезапуском или
# исполняется как подтверждённое окончание.
_DEFERRED_OFFLINE_JOB_PREFIX = "stream_offline_deferred"
# Ретрай подтверждения, если Get Streams недоступен в момент срабатывания джобы
# (live=None): до _DEFERRED_OFFLINE_MAX_ATTEMPTS проверок суммарно
# с интервалом _DEFERRED_OFFLINE_RETRY_MINUTES.
_DEFERRED_OFFLINE_MAX_ATTEMPTS = 3
_DEFERRED_OFFLINE_RETRY_MINUTES = 2
# Чем отвечает str.format на шаблоне стримера, который не годится: неизвестное поле,
# обращение по индексу или атрибуту ({title[a]}, {title.upper()}), неверная спецификация.
# Это ошибка шаблона: текст уходит дефолтный, а не теряется вместе с постом.
_TEMPLATE_FORMAT_ERRORS = (AttributeError, IndexError, KeyError, TypeError, ValueError)

# Значения тестового события из панели, когда данных стрима нет (не в эфире и last_stream_meta
# пуста) — те же строки, что подставляет предпросмотр кнопок в панели (panel-telegram.js).
_TEST_STREAM_TITLE = "Название стрима"
_TEST_STREAM_CATEGORY = "Название категории"
_TEST_STREAM_LENGTH = "2ч 15м"


def _task_wrapper(func):
    async def wrapped(*args, **kwargs):
        spawn_logged_task(func(*args, **kwargs))

    return wrapped


def render_stream_restart_message(tg: TelegramSettings, streamer: str, link: str) -> str:
    """Сформировать текст уведомления о перезапуске стрима.

    Если задан ``stream_restart_message_template`` — использует его с
    плейсхолдерами ``{streamer}``, ``{link}``. При ошибке форматирования —
    fallback на дефолтный текст.
    """
    template = tg.stream_restart_message_template
    if not template or not template.strip():
        return _STREAM_RESTART_TEXT
    try:
        return template.format(streamer=streamer, link=link)
    except _TEMPLATE_FORMAT_ERRORS:
        logger.warning(
            "Ошибка форматирования шаблона stream_restart_message_template, использую дефолт. template=%r",
            template,
        )
        return _STREAM_RESTART_TEXT


def render_stream_online_message(
    tg: TelegramSettings, streamer: str, title: str, category: str, link: str, login: str = ""
) -> str:
    """Сформировать текст уведомления о начале стрима.

    Если задан ``stream_message_template`` — использует его с плейсхолдерами
    ``{streamer}``, ``{title}``, ``{category}``, ``{link}`` и ``{login}`` (ник латиницей;
    его же можно писать в кнопках — без него шаблон с ``{login}`` падал бы на дефолт).
    При ошибке форматирования (неизвестный плейсхолдер) — fallback на дефолтный текст.
    """
    default = f"🔴 {streamer} начинает стрим!"
    template = tg.stream_message_template
    if not template or not template.strip():
        lines = [default]
        if title:
            lines.append(title)
        if category:
            lines.append(category)
        lines.append("")
        lines.append(link)
        return "\n".join(lines)
    try:
        return template.format(streamer=streamer, title=title, category=category, link=link, login=login)
    except _TEMPLATE_FORMAT_ERRORS:
        logger.warning(
            "Ошибка форматирования шаблона stream_message_template, используем дефолт. template=%r",
            template,
        )
        lines = [default]
        if title:
            lines.append(title)
        if category:
            lines.append(category)
        lines.append("")
        lines.append(link)
        return "\n".join(lines)


@dataclass(frozen=True)
class StreamMeta:
    """Данные стрима из ``last_stream_meta`` — на момент отправки поста о начале."""

    streamer: str
    login: str
    title: str
    category: str
    started_at: datetime | None


def parse_stream_meta(raw: Any) -> StreamMeta | None:
    """``last_stream_meta`` → :class:`StreamMeta`; ``None`` — данных нет или JSON битый.

    ``started_at`` без зоны (так записал бы наивный источник) считается UTC.
    """
    if not isinstance(raw, dict):
        return None
    started_at: datetime | None = None
    if raw.get("started_at"):
        try:
            started_at = datetime.fromisoformat(str(raw["started_at"]))
        except ValueError:
            logger.warning("last_stream_meta: started_at не разбирается, длительность стрима неизвестна")
        else:
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=UTC)
    return StreamMeta(
        streamer=str(raw.get("streamer") or ""),
        login=str(raw.get("login") or ""),
        title=str(raw.get("title") or ""),
        category=str(raw.get("category") or ""),
        started_at=started_at,
    )


def format_stream_length(delta: timedelta) -> str:
    """Сколько шёл стрим — для ``{length}``: ``2ч 15м``, ``45м``; короче минуты — «меньше минуты»."""
    minutes = int(delta.total_seconds() // 60)
    if minutes <= 0:
        return "меньше минуты"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}ч {minutes}м" if hours else f"{minutes}м"


def _parse_offline_at(value: str | None) -> datetime | None:
    """Момент окончания из kwargs джобы (ISO) → datetime; пустое или битое — None."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        logger.warning("stream_offline_deferred: offline_at не разбирается, длительность стрима неизвестна")
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def stream_offline_values(user: User, tg: TelegramSettings, offline_at: datetime | None) -> dict[str, str]:
    """Плейсхолдеры текста и кнопок об окончании.

    Название, категория, отображаемое имя и время старта — из ``last_stream_meta``
    (сохраняется при отправке поста о начале: в конце стрима Get Streams уже пуст).
    ``{length}`` — от старта до ``offline_at`` (момент события stream.offline, он
    фиксируется в джобе и не сдвигается на окно подтверждения). Данных нет — пост о
    начале не отправлялся (стрим шёл до включения уведомлений): вместо названия —
    ник стримера, вместо длительности — «—».
    """
    meta = parse_stream_meta(tg.last_stream_meta)
    login = meta.login if meta is not None and meta.login else user.login_name
    streamer = meta.streamer if meta is not None and meta.streamer else login
    length = _UNKNOWN_LENGTH
    if meta is not None and meta.started_at is not None and offline_at is not None:
        length = format_stream_length(offline_at - meta.started_at)
    return {
        "streamer": streamer,
        "login": login,
        "link": f"https://twitch.tv/{login}",
        "title": (meta.title if meta is not None else "") or streamer,
        "category": meta.category if meta is not None else "",
        "length": length,
    }


def render_stream_offline_message(tg: TelegramSettings, values: Mapping[str, str]) -> str:
    """Сформировать текст об окончании стрима — один на «message» и «edit».

    ``values`` — из ``stream_offline_values``: ``{streamer}``, ``{login}``, ``{link}``,
    ``{title}``, ``{category}``, ``{length}``. Если задан ``stream_offline_message_template``
    — использует его; при ошибке форматирования (неизвестный плейсхолдер) — fallback
    на дефолтный текст.
    """
    template = tg.stream_offline_message_template
    if not template or not template.strip():
        return DEFAULT_STREAM_OFFLINE_TEMPLATE.format(**values)
    try:
        return template.format(**values)
    except _TEMPLATE_FORMAT_ERRORS:
        logger.warning(
            "Ошибка форматирования шаблона stream_offline_message_template, использую дефолт. template=%r",
            template,
        )
        return DEFAULT_STREAM_OFFLINE_TEMPLATE.format(**values)


class StreamNotificationsService:
    """stream.online / stream.offline → Telegram-уведомления (docs/telegram.md).

    Вызывается из EventSub-роутера ``routers/api/twitch_eventsub.py``.
    """

    def __init__(
        self,
        twitch: Twitch,
        db_session_factory: Callable[[], AsyncSession],
        telegram: TelegramGateway | None = None,
        cache: Cache | None = None,
    ):
        self._twitch = twitch
        self._db_session_factory = db_session_factory
        # Без шлюза (нет MQTT) уведомления не уходят — шлюз логирует warning.
        self._telegram = telegram if telegram is not None else TelegramGateway(None)
        self._cache = cache

    async def _get_user(self, id_or_login: str | int) -> User:
        """Загрузить пользователя по twitch_id или login_name (с telegram-настройками)."""
        if not isinstance(id_or_login, int | str) or id_or_login == "":
            raise ValueError

        if isinstance(id_or_login, str) and id_or_login.isdigit():
            id_or_login = int(id_or_login)

        query: sa.Select[tuple[User]] = sa.Select(User).options(selectinload(User.telegram))
        if isinstance(id_or_login, str):
            query = query.where(User.login_name == id_or_login.lower())
        else:
            query = query.where(User.twitch_id == str(id_or_login))
        async with self._db_session_factory() as db:
            result = await db.execute(query)
            user = result.scalar_one_or_none()
            if user is None:
                raise Exception(f"User not found: `{id_or_login}`")
        return user

    @_task_wrapper
    @tracer.start_as_current_span("StreamNotifications: stream online")
    async def handle_stream_online(self, payload: StreamOnlineSchema | dict[str, Any]) -> None:
        """stream.online EventSub → отправить уведомление в Telegram-чат стрима.

        Cost = 0, scopes не требуются (app access token).
        request_id = ``stream_online:{user_id}`` — используется для корреляции
        результата (message_id) в ``handle_telegram_result``.

        Если offline-джоба ещё жива (стрим упал < W минут назад и его окончание
        не подтверждено) — это быстрый перезапуск: джоба отменяется, поведение
        по ``stream_restart_behavior`` (см. ``_handle_quick_restart``).
        Иначе — новый стрим, обычное уведомление.

        Заголовок и категория стрима подтягиваются отдельным запросом
        ``GET /helix/streams`` (app access token) — в самом событии stream.online
        этих полей нет (schema v1 содержит только broadcaster + started_at).
        """
        if isinstance(payload, dict):
            payload = StreamOnlineSchema.model_validate(payload, by_name=True)

        user = await self._get_user(payload.event.broadcaster_user_id)
        tg: TelegramSettings | None = user.telegram

        if tg is None or not tg.stream_notification_enabled or not tg.stream_chat_id:
            return

        channel_name = payload.event.broadcaster_user_name
        channel_login = payload.event.broadcaster_user_login
        stream_url = f"https://twitch.tv/{channel_login}"

        # Быстрый перезапуск (< W после stream.offline): отменяем подтверждение окончания.
        if await self._cancel_deferred_stream_offline(user.id):
            await self._handle_quick_restart(user, tg, channel_name, stream_url)
            return

        # Новый стрим — обычное уведомление.
        # stream.online v1 не содержит title/категорию — подтягиваем через Get Streams.
        title, category = await self._fetch_stream_meta(user)

        message_text = render_stream_online_message(tg, channel_name, title, category, stream_url, login=channel_login)
        # Кнопки-ссылки под постом: список стримера с подставленными значениями, по умолчанию «Смотреть».
        buttons = build_stream_buttons(
            tg.stream_buttons,
            {
                "streamer": channel_name,
                "login": channel_login,
                "title": title,
                "category": category,
                "link": stream_url,
            },
        )

        # Данные стрима — для текста и кнопок об окончании: в конце стрима Get Streams уже пуст.
        # Быстрый перезапуск сюда не попадает — отсчёт длительности остаётся от первого старта.
        await self._save_stream_meta(
            user.id,
            {
                "streamer": channel_name,
                "login": channel_login,
                "title": title,
                "category": category,
                "started_at": payload.event.started_at.isoformat(),
            },
        )

        # Старый offline-msg больше не актуален (на случай потерянного stream.offline).
        await self._set_stream_message_ids(user.id, online_message_id=tg.last_stream_message_id)

        request_id = f"{_STREAM_ONLINE_REQUEST_PREFIX}:{user.id}"
        await self._telegram.send_message(
            tg.stream_chat_id,
            message_text,
            request_id=request_id,
            disable_web_page_preview=not tg.stream_link_preview_enabled,
            inline_buttons=[InlineButton(text=button.text, url=button.url) for button in buttons] or None,
        )

    async def _cancel_deferred_stream_offline(self, user_id: int) -> bool:
        """Отменить отложенную джобу подтверждения окончания стрима.

        Возвращает True, если джоба существовала — т.е. стрим упал < W минут
        назад и это быстрый перезапуск, а не новый стрим.
        """
        from container_runtime import get_container

        try:
            get_container().scheduler().remove_job(f"{_DEFERRED_OFFLINE_JOB_PREFIX}:{user_id}")
            return True
        except JobLookupError:
            return False

    async def _handle_quick_restart(
        self,
        user: User,
        tg: TelegramSettings,
        channel_name: str,
        stream_url: str,
    ) -> None:
        """Обработать быстрый перезапуск стрима (< W после stream.offline).

        Окончание не подтверждено, offline-действия не применялись, пост о
        начале стрима остаётся на месте. Поведение по ``stream_restart_behavior``
        (docs/telegram.md):

        - ``silent``/``edit`` — тишина: ничего не удаляем и не редактируем,
          будто стрим не прерывался (``edit`` ≡ ``silent``, сохранён для
          совместимости).
        - ``notify`` — сразу отправить сообщение о перезапуске, но не чаще
          одного за окно: Redis-CD ``telegram:restart_notify_cd:{user_id}``
          с TTL = W (анти-спам на серию падений).
        """
        behavior = tg.stream_restart_behavior or "edit"
        chat_id = tg.stream_chat_id
        if not chat_id:  # проверено в handle_stream_online, защита для независимых вызовов
            return
        if behavior != "notify":
            logger.info(
                "Перезапуск стрима (< %d мин) скрыт для user_id=%s (behavior=%s)",
                settings.app.stream_restart_window_minutes,
                user.id,
                behavior,
            )
            return

        if self._cache is not None:
            cd_key = f"{_RESTART_NOTIFY_CD_REDIS_KEY}:{user.id}"
            if await self._cache.get_str(cd_key) is not None:
                logger.info("Перезапуск user_id=%s: CD активен, сообщение о рестарте не дублируем", user.id)
                return
            await self._cache.set_str(cd_key, "1", ttl=settings.app.stream_restart_window_minutes * 60)

        restart_text = render_stream_restart_message(tg, channel_name, stream_url)
        await self._telegram.send_message(
            chat_id, restart_text, disable_web_page_preview=not tg.stream_link_preview_enabled
        )
        logger.info("Перезапуск стрима: отправлено сообщение для user_id=%s", user.id)

    async def _is_stream_live(self, user: User) -> bool | None:
        """Проверить через Get Streams, что стрим сейчас идёт.

        Возвращает None при ошибке API — статус неизвестен (не подтверждён
        ни офлайн, ни онлайн): деструктивные действия не выполняем.
        """
        try:
            streams = await self._twitch.get_streams([user])
        except Exception:
            logger.warning("_is_stream_live: ошибка Get Streams для user_id=%s", user.id, exc_info=True)
            return None
        return streams.get(user) is not None

    async def _fetch_stream_meta(self, user: User) -> tuple[str, str]:
        """Получить title и категорию текущего стрима через ``GET /helix/streams``.

        Возвращает ``("", "")`` если стрим ещё не виден в Helix (бывает задержка
        между событием stream.online и появлением данных в Get Streams) или при
        ошибке API — уведомление всё равно отправляется, но без заголовка.
        """
        try:
            streams = await self._twitch.get_streams([user])
            stream = streams.get(user)
            if stream is None:
                return "", ""
            return stream.title or "", stream.game_name or ""
        except Exception:
            logger.warning("Не удалось получить title/категорию стрима для user_id=%s", user.id, exc_info=True)
            return "", ""

    @_task_wrapper
    @tracer.start_as_current_span("StreamNotifications: stream offline")
    async def handle_stream_offline(self, payload: StreamOfflineSchema | dict[str, Any]) -> None:
        """stream.offline EventSub → отложить подтверждение окончания на W минут.

        Ничего не отправляет и не удаляет сразу (docs/telegram.md): ставит
        APScheduler-джобу ``stream_offline_deferred:{user_id}`` в персистентный
        SQL jobstore (переживает рестарт приложения); ``replace_existing=True`` —
        серия падений просто перезапускает таймер. Джоба через W проверит
        Get Streams и только при подтверждённом офлайне выполнит
        ``stream_offline_behavior``:

        - ``delete``  → удалить сообщение о начале стрима (``last_stream_message_id``);
        - ``message`` → отправить сообщение об окончании (request_id =
          ``stream_offline:{user_id}``, message_id сохранится в
          ``last_stream_offline_message_id``);
        - ``edit``    → тот же текст и кнопки — вместо поста о начале (тот же request_id);
        - ``keep``    → ничего.

        ``last_stream_message_id`` здесь НЕ чистится — он нужен джобе.
        """
        if isinstance(payload, dict):
            payload = StreamOfflineSchema.model_validate(payload, by_name=True)

        user = await self._get_user(payload.event.broadcaster_user_id)
        tg: TelegramSettings | None = user.telegram

        if tg is None or not tg.stream_notification_enabled or not tg.stream_chat_id:
            return

        from container_runtime import get_container

        run_date = datetime.now(UTC) + timedelta(minutes=settings.app.stream_restart_window_minutes)
        # Момент окончания фиксируется здесь и уходит в джобу (и в её перепланирования):
        # иначе к длительности стрима прибавилось бы окно подтверждения.
        offline_at = datetime.now(UTC).isoformat()
        try:
            get_container().scheduler().add_job(
                process_deferred_stream_offline,
                trigger="date",
                run_date=run_date,
                id=f"{_DEFERRED_OFFLINE_JOB_PREFIX}:{user.id}",
                replace_existing=True,
                misfire_grace_time=None,
                kwargs={"user_id": user.id, "offline_at": offline_at},
            )
        except Exception:
            logger.error(
                "stream.offline user_id=%s: не удалось поставить stream_offline_deferred джобу",
                user.id,
                exc_info=True,
            )
            return
        logger.info(
            "stream.offline user_id=%s: подтверждение окончания отложено на %d мин",
            user.id,
            settings.app.stream_restart_window_minutes,
        )

    # ── message_id текущих постов и данные стрима в БД ─────────────────────

    async def _set_stream_message_ids(
        self,
        user_id: int,
        online_message_id: str | None = None,
        offline_message_id: str | None = None,
    ) -> None:
        """Обновить message_id последнего онлайн/оффлайн-сообщения в БД."""
        async with self._db_session_factory() as db:
            await db.execute(
                sa.update(TelegramSettings)
                .where(TelegramSettings.user_id == user_id)
                .values(
                    last_stream_message_id=online_message_id,
                    last_stream_offline_message_id=offline_message_id,
                )
            )
            await db.commit()

    async def _save_stream_meta(self, user_id: int, meta: Mapping[str, Any]) -> None:
        """Запомнить данные стрима (``last_stream_meta``) при отправке поста о начале."""
        async with self._db_session_factory() as db:
            await db.execute(
                sa.update(TelegramSettings)
                .where(TelegramSettings.user_id == user_id)
                .values(last_stream_meta=dict(meta))
            )
            await db.commit()

    async def _clear_online_message_id(self, user_id: int, *, stream_meta: Mapping[str, Any] | None = None) -> None:
        """Обнулить ``last_stream_message_id`` и данные стрима (``last_stream_meta``).

        ``last_stream_offline_message_id`` не трогаем: его записывает колбэк
        ``handle_telegram_result`` по результату доставки «Завершён», и общая
        очистка могла бы затереть его (race publish → cleanup → callback).

        ``stream_meta`` — данные стрима, которые джоба прочитала в начале работы. Очистка
        условная, по времени старта в них: если за время джобы начался новый стрим и успел
        записать свои данные (перезапуск на границе окна W), они остаются — иначе конец
        нового стрима остался бы без названия и длительности.
        """
        read_start = stream_meta.get("started_at") if isinstance(stream_meta, dict) else None
        async with self._db_session_factory() as db:
            await db.execute(
                sa.update(TelegramSettings)
                .where(
                    TelegramSettings.user_id == user_id,
                    # NULL IS NOT DISTINCT FROM NULL: без данных стрима чистим, пока их не появилось.
                    TelegramSettings.last_stream_meta["started_at"].astext.is_not_distinct_from(
                        str(read_start) if read_start is not None else None
                    ),
                )
                .values(last_stream_message_id=None, last_stream_meta=None)
            )
            await db.commit()

    def _stream_end(
        self, user: User, tg: TelegramSettings, offline_at: datetime | None
    ) -> tuple[str, list[InlineButton], str]:
        """Текст об окончании, его кнопки и request_id — одни на «message» и «edit»."""
        values = stream_offline_values(user, tg, offline_at)
        text = render_stream_offline_message(tg, values)
        buttons = build_stream_buttons(tg.stream_offline_buttons, values, default=DEFAULT_STREAM_OFFLINE_BUTTONS)
        inline_buttons = [InlineButton(text=button.text, url=button.url) for button in buttons]
        return text, inline_buttons, f"{_STREAM_OFFLINE_REQUEST_PREFIX}:{user.id}"

    async def _apply_stream_offline_behavior(
        self, user: User, tg: TelegramSettings, offline_at: datetime | None
    ) -> None:
        """Подтверждённое окончание стрима: действие по ``stream_offline_behavior``.

        ``keep`` — ничего; ``delete`` — удалить пост о начале; ``message`` — текст об
        окончании отдельным сообщением; ``edit`` — тот же текст и кнопки вместо поста
        о начале. Без поста о начале (``last_stream_message_id`` пуст) ``delete`` и
        ``edit`` ничего не делают.
        """
        chat_id = tg.stream_chat_id
        if not chat_id:  # проверено в handle_stream_offline, защита для независимых вызовов
            return
        behavior = tg.stream_offline_behavior or "keep"
        message_id = tg.last_stream_message_id
        preview_off = not tg.stream_link_preview_enabled
        if behavior == "delete":
            if message_id:
                await self._telegram.delete_message(chat_id, message_id)
            return
        if behavior == "edit" and message_id:
            text, buttons, request_id = self._stream_end(user, tg, offline_at)
            # Кнопки передаём всегда списком, пустой — убрать кнопки поста о начале: Bot API
            # не гарантирует их сохранение при редактировании. Пост удалили вручную —
            # TG-сервис отправит тот же текст отдельным сообщением.
            await self._telegram.edit_message(
                chat_id,
                message_id,
                text,
                request_id=request_id,
                fallback_message_text=text,
                disable_web_page_preview=preview_off,
                inline_buttons=buttons,
            )
            return
        if behavior == "message":
            text, buttons, request_id = self._stream_end(user, tg, offline_at)
            await self._telegram.send_message(
                chat_id,
                text,
                request_id=request_id,
                disable_web_page_preview=preview_off,
                inline_buttons=buttons or None,
            )

    # ── Тестовые события из панели (services/telegram_test_events.py) ────────

    async def send_test_event(
        self, user: User, tg: TelegramSettings, kind: TestEventKind, *, online_message_id: str | None = None
    ) -> None:
        """Отправить тестовое начало/окончание стрима в чат стримера.

        Текст и кнопки собирают те же функции, что настоящие уведомления, по сохранённым
        настройкам. Различие — в данных и в том, чего тест не делает: не пишет
        ``last_stream_meta`` / ``last_stream_message_id`` и не трогает планировщик;
        ``request_id`` тестовый, результат не попадает в ``telegram_settings``.

        ``online_message_id`` — message_id тестового поста о начале: тестовое окончание в
        режимах ``edit`` / ``delete`` действует на него, как настоящее — на настоящий пост.
        """
        chat_id = tg.stream_chat_id
        if not chat_id:
            raise TestEventError("Чат для уведомлений о стриме не подключён.")

        login = user.login_name
        stream_url = f"https://twitch.tv/{login}"
        title, category = await self._test_stream_meta(user, tg)
        preview_off = not tg.stream_link_preview_enabled
        request_id = request_id_for(kind, user.id)

        if kind == TestEventKind.STREAM_ONLINE:
            text = render_stream_online_message(tg, login, title, category, stream_url, login=login)
            buttons = build_stream_buttons(
                tg.stream_buttons,
                {"streamer": login, "login": login, "title": title, "category": category, "link": stream_url},
            )
            inline_buttons = [InlineButton(text=button.text, url=button.url) for button in buttons]
            ok = await self._telegram.send_message(
                chat_id,
                text,
                request_id=request_id,
                disable_web_page_preview=preview_off,
                inline_buttons=inline_buttons or None,
            )
        else:
            values = {
                "streamer": login,
                "login": login,
                "link": stream_url,
                "title": title,
                "category": category,
                "length": _TEST_STREAM_LENGTH,
            }
            text = render_stream_offline_message(tg, values)
            buttons = build_stream_buttons(tg.stream_offline_buttons, values, default=DEFAULT_STREAM_OFFLINE_BUTTONS)
            inline_buttons = [InlineButton(text=button.text, url=button.url) for button in buttons]
            behavior = tg.stream_offline_behavior or "keep"
            if behavior == "keep":
                raise TestEventError(TEST_KEEP_MESSAGE)
            if behavior in ("delete", "edit"):
                if not online_message_id:
                    raise TestEventError(TEST_ONLINE_REQUIRED_MESSAGE)
                if behavior == "delete":
                    ok = await self._telegram.delete_message(chat_id, online_message_id, request_id=request_id)
                else:
                    # Кнопки передаём всегда списком, пустой — убрать кнопки поста о начале (как в настоящем edit).
                    ok = await self._telegram.edit_message(
                        chat_id,
                        online_message_id,
                        text,
                        request_id=request_id,
                        fallback_message_text=text,
                        disable_web_page_preview=preview_off,
                        inline_buttons=inline_buttons,
                    )
            else:
                ok = await self._telegram.send_message(
                    chat_id,
                    text,
                    request_id=request_id,
                    disable_web_page_preview=preview_off,
                    inline_buttons=inline_buttons or None,
                )

        logger.info("Тестовое событие в Telegram: kind=%s user_id=%s published=%s", kind.value, user.id, ok)
        if not ok:
            raise TestEventError(TEST_UNAVAILABLE_MESSAGE, status_code=502)

    async def _test_stream_meta(self, user: User, tg: TelegramSettings) -> tuple[str, str]:
        """Название и категория для тестового события: текущий стрим, иначе последний
        (``last_stream_meta``), иначе плейсхолдеры."""
        title, category = await self._fetch_stream_meta(user)
        if not title and not category:
            meta = parse_stream_meta(tg.last_stream_meta)
            if meta is not None:
                title, category = meta.title, meta.category
        return title or _TEST_STREAM_TITLE, category or _TEST_STREAM_CATEGORY


async def process_deferred_stream_offline(user_id: int, attempt: int = 1, offline_at: str | None = None) -> None:
    """APScheduler-джоба ``stream_offline_deferred:{user_id}`` — подтверждённое окончание стрима.

    Ставится в ``StreamNotificationsService.handle_stream_offline`` через W минут
    после stream.offline (docs/telegram.md). Проверяет через Get Streams, что
    стрим действительно офлайн, и только тогда выполняет
    ``stream_offline_behavior`` (delete → удалить пост о начале /
    message → «Завершён» / edit → «Завершён» вместо поста / keep → ничего) и чистит
    ``last_stream_message_id``.

    ``offline_at`` (ISO) — момент события stream.offline, зафиксированный при постановке
    джобы: от него считается длительность стрима. Перепланирования переносят его как есть.
    ``None`` — джоба поставлена до того, как момент начали сохранять: длительность
    неизвестна.

    Если Get Streams недоступен (статус неизвестен) — перезапланируется на
    ``_DEFERRED_OFFLINE_RETRY_MINUTES`` минут, всего не более
    ``_DEFERRED_OFFLINE_MAX_ATTEMPTS`` попыток.

    Top-level функция (не метод класса) — обязательное требование сериализации
    в персистентный SQL jobstore APScheduler.
    """
    from container_runtime import get_container

    container = get_container()
    service: StreamNotificationsService = container.stream_notifications()

    async with service._db_session_factory() as db:  # noqa: SLF001
        result = await db.execute(sa.select(User).options(selectinload(User.telegram)).where(User.id == user_id))
        user = result.scalar_one_or_none()

    if user is None:
        return
    tg = user.telegram
    if tg is None or not tg.stream_notification_enabled or not tg.stream_chat_id:
        return

    live = await service._is_stream_live(user)  # noqa: SLF001
    if live is None:
        if attempt >= _DEFERRED_OFFLINE_MAX_ATTEMPTS:
            logger.error(
                "stream_offline_deferred: user_id=%s — Get Streams недоступен (%d попыток), "
                "окончание не подтверждено, больше не повторяю",
                user_id,
                attempt,
            )
            return
        retry_at = datetime.now(UTC) + timedelta(minutes=_DEFERRED_OFFLINE_RETRY_MINUTES)
        try:
            container.scheduler().add_job(
                process_deferred_stream_offline,
                trigger="date",
                run_date=retry_at,
                id=f"{_DEFERRED_OFFLINE_JOB_PREFIX}:{user_id}",
                replace_existing=True,
                misfire_grace_time=None,
                kwargs={"user_id": user_id, "attempt": attempt + 1, "offline_at": offline_at},
            )
        except Exception:
            logger.error(
                "stream_offline_deferred: user_id=%s — не удалось перезапланировать попытку %d",
                user_id,
                attempt + 1,
                exc_info=True,
            )
            return
        logger.warning(
            "stream_offline_deferred: user_id=%s — Get Streams недоступен, окончание не подтверждено, "
            "повтор через %d мин (попытка %d/%d)",
            user_id,
            _DEFERRED_OFFLINE_RETRY_MINUTES,
            attempt + 1,
            _DEFERRED_OFFLINE_MAX_ATTEMPTS,
        )
        return
    if live:
        logger.info(
            "stream_offline_deferred: user_id=%s — стрим снова онлайн (гонка/отменённый рестарт), ничего не делаю",
            user_id,
        )
        return

    # Данные стрима (last_stream_meta) читаются внутри — до того как очистятся вместе с online-id;
    # очистка условная: данные стрима, начавшегося уже во время джобы, не трогаются.
    await service._apply_stream_offline_behavior(user, tg, _parse_offline_at(offline_at))  # noqa: SLF001
    # Чистим только online-id (и данные стрима): offline-id заполняет колбэк доставки «Завершён».
    await service._clear_online_message_id(user_id, stream_meta=tg.last_stream_meta)  # noqa: SLF001
    logger.info(
        "stream_offline_deferred: user_id=%s — окончание подтверждено, применён behavior=%s",
        user_id,
        tg.stream_offline_behavior or "keep",
    )
