"""Сервис пуллинга клипов и ярких моментов Twitch и доставки их в Telegram.

APScheduler-джоба: раз в 5 минут обходит пользователей, у которых включена
автозагрузка (``clips_enabled`` и ``clips_chat_id``) и действует подписка Boosty
(флаг «Подписан» реестра бустеров, docs/boosty.md — автозагрузка платная).
Спека — docs/clips.md. Настройки при снятии флага не трогаются: пуллер просто
перестаёт выбирать пользователя, недоставленные строки закрывает ``_expire_overdue``.

Алгоритм за опрос:
1. Строки журнала, не доставленные за 7 суток, закрываются как ``failed`` —
   всем пользователям, а не только опрашиваемым (см. ``_expire_overdue``).
2. Для каждого пользователя с включённой автозагрузкой — клипы: GET /helix/clips
   ``?broadcaster_id=&started_at=<курсор>``. Всё созданное после курсора
   записывается в журнал доставок (уникальность ``(user_id, kind, twitch_id)`` —
   повторно один клип не запишется). Попутно достаём логин автора, категорию
   и название стрима (``ClipsMetaResolver``).
3. Яркие моменты: GET /helix/videos?type=highlight — то же, дедуп по ``published_at``.
4. Доставка: строки в работе публикуются в MQTT с QoS 1; без PUBACK брокера
   команда считается неотправленной и повторяется на следующем опросе.

Курсор (``last_clip_date`` / ``last_highlight_date``) — только граница запроса
к Twitch, дедуп делает журнал:
- пустой (первый запуск) — окно «последние 6 минут»: закрывает зазор между
  включением настройки и первым опросом, но не заливает чат историей;
- хранится на минуту позади самого нового клипа, чтобы не пропускать клипы,
  которые Twitch индексирует с задержкой.

Способ отправки клипов — ``clips_delivery``: ``link`` (ссылкой) или ``video``
(видео-файлом; ориентация — ``clips_orientation``). Яркие моменты всегда
ссылкой: длятся минутами и не проходят в лимит Telegram sendVideo.

thumbnail_url workaround — запасной способ получить MP4 без доп. API-вызова
(всегда альбомный).
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Protocol

import httpx
import sqlalchemy as sa
from sqlalchemy.orm import joinedload

from config import settings
from database.models import ClipDelivery, TelegramSettings, User
from schemas.enums import ClipDeliveryKind
from schemas.telegram import InlineButton, SendMessageRequest, SendVideoRequest
from services.boosty import subscriber_exists
from services.clips_enrich import ClipsMetaResolver
from services.clips_ledger import ClipsLedgerService, request_id_for, utcnow
from services.clips_messages import ClipPost, post_for_row
from services.live_instrumentation import twitch_http_client
from services.telegram_gateway import TelegramGateway
from services.telegram_test_events import (
    TEST_REAUTH_MESSAGE,
    TEST_TWITCH_UNAVAILABLE_MESSAGE,
    TEST_UNAVAILABLE_MESSAGE,
    TestEventError,
    TestEventKind,
)
from services.telegram_test_events import (
    request_id_for as test_request_id_for,
)
from services.twitch_token_service import TwitchTokenExpiredError, TwitchTokenRefreshError, TwitchTokenService

logger = logging.getLogger(__name__)

_CLIPS_URL = "https://api.twitch.tv/helix/clips"
_CLIPS_DOWNLOAD_URL = "https://api.twitch.tv/helix/clips/downloads"
_VIDEOS_URL = "https://api.twitch.tv/helix/videos"
_CLIPS_PAGE_SIZE = 100
_CLIPS_LOOKBACK_DAYS = 7
# Интервал опроса — 5 минут (dependencies.py): окно первого запуска чуть шире.
_FIRST_RUN_LOOKBACK = timedelta(minutes=6)
# Курсор держим на минуту позади самого нового клипа (поздняя индексация Twitch).
_CURSOR_LAG = timedelta(seconds=60)
_CLIPS_DELIVERY_VIDEO = "video"
_ORIENTATION_LANDSCAPE = "landscape"
_ORIENTATION_PORTRAIT = "portrait"

# Паттерн для извлечения MP4 URL из thumbnail_url Twitch клипа.
# thumbnail_url: https://clips-media-assets2.twitch.tv/<ID>-offset-NNN-preview-%{width}x%{height}.jpg
# MP4 URL:       https://clips-media-assets2.twitch.tv/<ID>-offset-NNN.mp4
_THUMBNAIL_PREVIEW_RE = re.compile(r"-preview-(?:%\{width\}x%\{height\}|\d+x\d+)\.jpg$")


class _ClipVideoSource(Protocol):
    """Что ``_resolve_video_url`` читает из строки: настоящая из журнала или тестовая
    из панели (собирается в памяти, в БД не пишется)."""

    twitch_id: str
    thumbnail_url: str | None


class TwitchClipsError(Exception):
    """Get Clips ответил ошибочным статусом (строгий режим ``_fetch_clips`` — тестовый клип из
    панели): без строгого режима ответ без ``is_success`` читался бы как «клипов нет»."""

    def __init__(self, status_code: int):
        super().__init__(f"Twitch Get Clips: HTTP {status_code}")
        self.status_code = status_code


# Get Videos отдаёт created_at с наносекундной точностью (9 цифр дробной части),
# datetime.fromisoformat понимает максимум 6 — усекаем до микросекунд.
_VIDEO_TS_FRACTION_RE = re.compile(r"(\.\d{6})\d+")


class ClipsPollerService:
    """Периодически находит новые клипы и яркие моменты Twitch и доставляет их в Telegram."""

    def __init__(
        self,
        db_session_factory: Any,
        twitch_token_service: TwitchTokenService,
        telegram: TelegramGateway,
        ledger: ClipsLedgerService,
    ) -> None:
        self._db_session_factory = db_session_factory
        self._token_service = twitch_token_service
        self._telegram = telegram
        self._ledger = ledger
        self._meta_resolver = ClipsMetaResolver()

    async def run_periodic_poll(self) -> None:
        """APScheduler-джоба: закрыть просроченные строки и опросить клипы всех подходящих пользователей."""
        logger.debug("Запуск пуллинга клипов")

        await self._expire_overdue(utcnow())

        async with self._db_session_factory() as db:
            q = (
                sa.select(User)
                .options(joinedload(User.telegram))
                .join(TelegramSettings, TelegramSettings.user_id == User.id)
                .where(
                    TelegramSettings.clips_enabled.is_(True),
                    TelegramSettings.clips_chat_id.is_not(None),
                    User._access_token.is_not(None),
                    # Платная функция: без действующей подписки настройки не трогаем, но не опрашиваем.
                    subscriber_exists(),
                )
            )
            users: list[User] = (await db.execute(q)).scalars().all()

        if not users:
            return

        logger.info("Пуллинг клипов: проверяем %d пользователей", len(users))

        for user in users:
            try:
                await self._poll_user(user)
            except TwitchTokenExpiredError:
                logger.warning(
                    "Пуллинг клипов: токен истёк для user_id=%s (%s), пропускаем",
                    user.id,
                    user.login_name,
                )
            except Exception:
                logger.error(
                    "Пуллинг клипов: ошибка для user_id=%s (%s)",
                    user.id,
                    user.login_name,
                    exc_info=True,
                )

    async def _expire_overdue(self, now: datetime) -> None:
        """Закрыть просроченные строки журнала.

        Одним запросом по всем пользователям: те, кто выключил клипы, из опроса
        выпадают, а их недоставленные строки должны закрываться сроком, а не
        ждать повторного включения. Ошибка здесь не должна мешать опросу.
        """
        try:
            expired = await self._ledger.expire_overdue(now)
        except Exception:
            logger.error("Пуллинг клипов: не удалось закрыть просроченные строки", exc_info=True)
            return
        if expired:
            logger.info("Пуллинг клипов: истёк срок доставки у %d строк", expired)

    async def _poll_user(self, user: User) -> None:
        """Опросить клипы и яркие моменты одного пользователя и доставить очередь.

        Этапы независимы: ошибка в одном (например, Twitch недоступен) не мешает
        повторам уже записанных строк.
        """
        tg = user.telegram
        if tg is None or not tg.clips_chat_id:
            return

        now = utcnow()
        access_token = await self._token_service.get_valid_access_token(user)

        try:
            await self._poll_user_clips(access_token, user, tg, now)
        except Exception:
            logger.error(
                "Пуллинг клипов: ошибка для user_id=%s (%s)",
                user.id,
                user.login_name,
                exc_info=True,
            )
        try:
            await self._poll_user_highlights(access_token, user, tg, now)
        except Exception:
            logger.error(
                "Пуллинг ярких моментов: ошибка для user_id=%s (%s)",
                user.id,
                user.login_name,
                exc_info=True,
            )
        try:
            await self._deliver_pending(access_token, user, tg, now)
        except Exception:
            logger.error(
                "Пуллинг клипов: ошибка доставки для user_id=%s (%s)",
                user.id,
                user.login_name,
                exc_info=True,
            )

    # ── Поиск нового ──────────────────────────────────────────────────────────

    async def _poll_user_clips(self, access_token: str, user: User, tg: TelegramSettings, now: datetime) -> None:
        """Записать в журнал клипы, созданные после курсора ``last_clip_date``."""
        cursor = tg.last_clip_date
        since = cursor if cursor is not None else now - _FIRST_RUN_LOOKBACK
        # Давно не опрашивали (курсор старше недели) — не заливаем чат старым.
        started_at = max(since, now - timedelta(days=_CLIPS_LOOKBACK_DAYS))

        clips = await self._fetch_clips(
            access_token=access_token,
            broadcaster_id=user.twitch_id,
            started_at=started_at,
        )
        new_clips = [clip for clip in clips if self._parse_created_at(clip.get("created_at", "")) > since]
        if not new_clips:
            # Первый запуск: курсор пишем всегда, иначе он не инициализируется никогда.
            if cursor is None:
                await self._update_last_clip_date(user.id, since)
            return

        metas = await self._meta_resolver.resolve_clips(access_token, new_clips)
        created = await self._ledger.record(user.id, ClipDeliveryKind.CLIP, self._clip_items(user, new_clips, metas))
        newest = max(self._parse_created_at(clip.get("created_at", "")) for clip in new_clips)
        await self._update_last_clip_date(user.id, max(since, newest - _CURSOR_LAG))
        logger.info(
            "Пуллинг клипов: новых %d (в журнал записано %d) для user_id=%s (%s)",
            len(new_clips),
            created,
            user.id,
            user.login_name,
        )

    async def _poll_user_highlights(self, access_token: str, user: User, tg: TelegramSettings, now: datetime) -> None:
        """Записать в журнал яркие моменты, опубликованные после ``last_highlight_date``.

        Get Videos не имеет серверного фильтра по дате и сортирует по времени
        публикации — поэтому и остановка пагинации, и дедуп идут по
        ``published_at`` (fallback ``created_at``): момент, созданный раньше
        короткого, но опубликованный позже, не теряется.
        """
        cursor = tg.last_highlight_date
        threshold = cursor if cursor is not None else now - _FIRST_RUN_LOOKBACK
        threshold = max(threshold, now - timedelta(days=_CLIPS_LOOKBACK_DAYS))

        videos = await self._fetch_highlights(
            access_token=access_token,
            user_id=user.twitch_id,
            threshold=threshold,
        )
        new_videos = [video for video in videos if self._video_key(video) > threshold]
        if not new_videos:
            if cursor is None:
                await self._update_last_highlight_date(user.id, threshold)
            return

        created = await self._ledger.record(
            user.id, ClipDeliveryKind.HIGHLIGHT, self._highlight_items(user, new_videos)
        )
        newest = max(self._video_key(video) for video in new_videos)
        await self._update_last_highlight_date(user.id, max(threshold, newest - _CURSOR_LAG))
        logger.info(
            "Пуллинг ярких моментов: новых %d (в журнал записано %d) для user_id=%s (%s)",
            len(new_videos),
            created,
            user.id,
            user.login_name,
        )

    @staticmethod
    def _clip_items(user: User, clips: list[dict[str, Any]], metas: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for clip in clips:
            clip_id = str(clip.get("id", ""))
            meta = dict(metas.get(clip_id, {}))
            meta["broadcaster_login"] = user.login_name
            items.append(
                {
                    "twitch_id": clip_id,
                    "title": clip.get("title", ""),
                    "creator_name": clip.get("creator_name") or None,
                    "url": clip.get("url") or ClipsPollerService._build_clip_url(clip_id),
                    "thumbnail_url": clip.get("thumbnail_url") or None,
                    "twitch_created_at": ClipsPollerService._parse_created_at(clip.get("created_at", "")),
                    "meta": meta,
                }
            )
        return items

    @staticmethod
    def _highlight_items(user: User, videos: list[dict[str, Any]]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for video in videos:
            video_id = str(video.get("id", ""))
            items.append(
                {
                    "twitch_id": video_id,
                    "title": video.get("title", ""),
                    # Кто сделал момент, Helix не отдаёт — только владелец канала.
                    "creator_name": video.get("user_name") or video.get("user_login") or None,
                    "url": video.get("url") or ClipsPollerService._build_highlight_url(video_id),
                    "thumbnail_url": video.get("thumbnail_url") or None,
                    "twitch_created_at": ClipsPollerService._parse_created_at(video.get("created_at", "")),
                    "meta": {
                        "broadcaster_login": video.get("user_login") or user.login_name,
                        "broadcaster_name": video.get("user_name"),
                        "duration": video.get("duration"),
                        "language": video.get("language"),
                    },
                }
            )
        return items

    # ── Доставка ──────────────────────────────────────────────────────────────

    async def _deliver_pending(self, access_token: str, user: User, tg: TelegramSettings, now: datetime) -> None:
        """Опубликовать строки журнала, дошедшие до очереди (новые и повторы)."""
        chat_id = tg.clips_chat_id
        if not chat_id:
            return
        rows = await self._ledger.due(user.id, now)
        if not rows:
            return

        delivery = tg.clips_delivery or "link"
        orientation = tg.clips_orientation or _ORIENTATION_LANDSCAPE
        published = 0
        for row in rows:
            try:
                ok = await self._deliver_row(access_token, user.twitch_id, chat_id, row, delivery, orientation)
            except Exception:
                # Ошибка одной строки (например, Twitch не отдал ссылку на видео) не мешает
                # остальным: строка остаётся в pending и повторится на следующем опросе.
                logger.error("Пуллинг клипов: ошибка доставки delivery_id=%s", row.id, exc_info=True)
                continue
            if not ok:
                # Брокер не принял команду — остальные тоже не уйдут, повтор на следующем опросе.
                logger.warning(
                    "Пуллинг клипов: публикация не удалась, delivery_id=%s — повтор на следующем опросе", row.id
                )
                break
            await self._ledger.mark_published(row.id, now)
            published += 1

        logger.info(
            "Пуллинг клипов: опубликовано %d из %d строк user_id=%s (%s)",
            published,
            len(rows),
            user.id,
            user.login_name,
        )

    async def _deliver_row(
        self,
        access_token: str,
        broadcaster_id: str,
        chat_id: str,
        row: ClipDelivery,
        delivery: str,
        orientation: str,
    ) -> bool:
        """Отправить одну строку журнала: клип — видео (если получилось) или ссылкой.

        ``request_id = clip:<id строки>`` и ``idempotent``: повторная публикация
        той же строки не даёт дубль поста — TG-сервис дедуплицирует по request_id.
        """
        post: ClipPost = post_for_row(row)
        request_id = request_id_for(row.id)

        video_url: str | None = None
        if row.kind == ClipDeliveryKind.CLIP and delivery == _CLIPS_DELIVERY_VIDEO:
            video_url = await self._resolve_video_url(access_token, broadcaster_id, row, orientation)
            if not video_url:
                logger.warning("Пуллинг клипов: нет video URL для delivery_id=%s, отправляю ссылкой", row.id)

        return await self._publish_post(
            post,
            request_id=request_id,
            chat_id=chat_id,
            source_url=row.url,
            video_url=video_url,
        )

    async def _publish_post(
        self,
        post: ClipPost,
        *,
        request_id: str,
        chat_id: str,
        source_url: str,
        video_url: str | None,
        idempotent: bool = True,
    ) -> bool:
        """Опубликовать пост клипа: видео-файлом, если есть прямая ссылка, иначе текстом.

        ``idempotent`` — для журнала: повтор команды с тем же ``request_id`` не постит
        второй раз. Тестовый клип из панели идёт без дедупа — каждый клик должен давать пост.
        """
        if video_url:
            return await self._telegram.publish(
                SendVideoRequest(
                    request_id=request_id,
                    chat_id=chat_id,
                    video_url=video_url,
                    caption=post.text,
                    source_url=source_url,
                    parse_mode="HTML",
                    inline_buttons=[InlineButton(**button) for button in post.buttons],
                    idempotent=idempotent,
                ),
                qos=1,
            )

        return await self._telegram.publish(
            SendMessageRequest(
                request_id=request_id,
                chat_id=chat_id,
                message_text=post.text,
                parse_mode="HTML",
                inline_buttons=[InlineButton(**button) for button in post.buttons],
                idempotent=idempotent,
            ),
            qos=1,
        )

    async def _resolve_video_url(
        self, access_token: str, broadcaster_id: str, row: _ClipVideoSource, orientation: str
    ) -> str | None:
        """Прямой MP4 URL клипа тремя способами (по порядку):
        1. Get Clips Download API — ориентация из настройки; портретной версии
           может не быть — тогда уходит альбомная.
        2. thumbnail_url workaround (0 доп. API-вызовов, всегда альбомный).
        3. None — пост уйдёт ссылкой.
        """
        urls = await self._fetch_clip_download_urls(access_token, broadcaster_id, row.twitch_id)
        video_url = urls.get(orientation)
        if not video_url and urls.get(_ORIENTATION_LANDSCAPE):
            logger.info(
                "Пуллинг клипов: %s-версия клипа %s недоступна, отправляю альбомную", orientation, row.twitch_id
            )
            video_url = urls[_ORIENTATION_LANDSCAPE]
        if not video_url:
            video_url = self._get_mp4_from_thumbnail_url(row.thumbnail_url or "")
            if video_url:
                logger.info("Пуллинг клипов: video URL из thumbnail_url для clip_id=%s", row.twitch_id)
        return video_url

    # ── Тестовый клип из панели (services/telegram_test_events.py) ──────────

    async def send_test_clip(self, user: User, tg: TelegramSettings) -> None:
        """Отправить в clips-чат последний клип канала настоящим пайплайном.

        Пост собирается и доставляется так же, как автозагрузкой (``clips_delivery`` /
        ``clips_orientation``), но мимо журнала: строки в ``clip_deliveries`` нет —
        поллер не подхватит тест, и он не попадёт в историю загрузки. ``request_id``
        тестовый и без дедупа: каждый клик даёт новый пост.

        В отличие от джобы поллера, здесь нет внешнего ``try``: ошибка Twitch превращается в
        ``TestEventError``, чтобы панель получила понятный ответ, а не 500 — сетевая
        (у ``_fetch_clips`` она не глушится), таймаут токен-сервиса и ошибочный статус
        Get Clips (строгий режим: иначе «ошибка» читалась бы как «клипов нет»).
        """
        chat_id = tg.clips_chat_id
        if not chat_id:
            raise TestEventError("Чат для клипов не подключён.")

        access_token = await self._test_access_token(user)
        post, source_url, video_url = await self._test_clip_post(user, tg, access_token)

        ok = await self._publish_post(
            post,
            request_id=test_request_id_for(TestEventKind.CLIP, user.id),
            chat_id=chat_id,
            source_url=source_url,
            video_url=video_url,
            idempotent=False,
        )
        logger.info("Тестовый клип в Telegram: user_id=%s published=%s", user.id, ok)
        if not ok:
            raise TestEventError(TEST_UNAVAILABLE_MESSAGE, status_code=502)

    async def _test_access_token(self, user: User) -> str:
        """Токен для тестового клипа. Ошибка Twitch — ``TestEventError``: панели нужен текст,
        а не 500."""
        try:
            return await self._token_service.get_valid_access_token(user)
        except TwitchTokenRefreshError:
            raise TestEventError(TEST_REAUTH_MESSAGE) from None
        except httpx.HTTPError:
            # После ретраев токен-сервис пробрасывает сетевую ошибку Twitch как есть; исключение
            # гасится (панели — текст), поэтому трейсбек обязан уйти в лог.
            logger.warning("Тестовый клип: Twitch недоступен (токен) user_id=%s", user.id, exc_info=True)
            raise TestEventError(TEST_TWITCH_UNAVAILABLE_MESSAGE, status_code=502) from None

    async def _test_clip_post(
        self, user: User, tg: TelegramSettings, access_token: str
    ) -> tuple[ClipPost, str, str | None]:
        """Пост последнего клипа канала — как его собрала бы автозагрузка: текст с кнопками,
        ссылка на клип и URL видео (``None`` — уйдёт ссылкой). Ошибка Twitch — ``TestEventError``."""
        try:
            clip = await self._latest_clip(access_token, user.twitch_id)
            if clip is None:
                raise TestEventError("На канале нет ни одного клипа — отправить нечего. Создайте клип и повторите.")

            metas = await self._meta_resolver.resolve_clips(access_token, [clip])
            # Строка журнала без записи в БД: post_for_row и _resolve_video_url читают только атрибуты.
            row = SimpleNamespace(kind=ClipDeliveryKind.CLIP, **self._clip_items(user, [clip], metas)[0])

            video_url: str | None = None
            if (tg.clips_delivery or "link") == _CLIPS_DELIVERY_VIDEO:
                video_url = await self._resolve_video_url(
                    access_token, user.twitch_id, row, tg.clips_orientation or _ORIENTATION_LANDSCAPE
                )
                if not video_url:
                    logger.info("Тестовый клип: нет video URL для clip_id=%s, отправляю ссылкой", row.twitch_id)
        except httpx.HTTPError:
            logger.warning("Тестовый клип: Twitch недоступен user_id=%s", user.id, exc_info=True)
            raise TestEventError(TEST_TWITCH_UNAVAILABLE_MESSAGE, status_code=502) from None
        except TwitchClipsError as exc:
            # 401/403: токен отозван на стороне Twitch, а локальный срок ещё не истёк.
            if exc.status_code in (401, 403):
                raise TestEventError(TEST_REAUTH_MESSAGE) from None
            raise TestEventError(TEST_TWITCH_UNAVAILABLE_MESSAGE, status_code=502) from None

        return post_for_row(row), row.url, video_url

    async def _latest_clip(self, access_token: str, broadcaster_id: str) -> dict[str, Any] | None:
        """Свежий клип за неделю — из тех, что вообще попадают в чат. За неделю ничего нет —
        самый просматриваемый за всё время: без окна Get Clips сортирует по просмотрам, поэтому
        берём первый результат и не листаем дальше. ``None`` — у канала нет клипов; ошибочный
        статус Twitch не читается как «пусто» (строгий режим ``_fetch_clips``)."""
        clips = await self._fetch_clips(
            access_token, broadcaster_id, utcnow() - timedelta(days=_CLIPS_LOOKBACK_DAYS), strict=True
        )
        if clips:
            return max(clips, key=lambda clip: self._parse_created_at(clip.get("created_at", "")))
        top = await self._fetch_clips(access_token, broadcaster_id, None, first=1, max_pages=1, strict=True)
        return top[0] if top else None

    # ── Twitch API ────────────────────────────────────────────────────────────

    @staticmethod
    def _helix_headers(access_token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {access_token}",
            "Client-Id": settings.twitch.client_id,
        }

    @staticmethod
    async def _fetch_clips(
        access_token: str,
        broadcaster_id: str,
        started_at: datetime | None,
        *,
        first: int = _CLIPS_PAGE_SIZE,
        max_pages: int = 10,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """Получить клипы через Twitch Helix API (с пагинацией).

        ``started_at`` — нижняя граница окна запроса; ``None`` — без окна: Twitch отдаёт
        самые просматриваемые клипы канала за всё время (так ищет тестовый клип, когда
        за неделю ничего нет). ``first`` — размер страницы, ``max_pages`` — лимит страниц.
        Ошибки сети не глушатся: джоба поллера ловит их снаружи (``_poll_user``).
        Ответ с ошибочным статусом джоба читает как «за эту страницу ничего нет» (строка
        повторится на следующем опросе); ``strict`` — для пути, где повтора нет и путать
        «пусто» с «ошибка» нельзя: бросает :class:`TwitchClipsError`.
        """
        params: dict[str, str] = {"broadcaster_id": broadcaster_id, "first": str(first)}
        if started_at is not None:
            params["started_at"] = started_at.strftime("%Y-%m-%dT%H:%M:%SZ")

        all_clips: list[dict[str, Any]] = []
        cursor: str | None = None
        pages = 0

        async with twitch_http_client() as client:
            while pages < max_pages:
                if cursor:
                    params["after"] = cursor

                response = await client.get(
                    _CLIPS_URL,
                    params=params,
                    headers=ClipsPollerService._helix_headers(access_token),
                    timeout=15,
                )

                if not response.is_success:
                    logger.warning(
                        "Twitch Get Clips error: status=%s, body=%s",
                        response.status_code,
                        response.text[:300],
                    )
                    if strict:
                        raise TwitchClipsError(response.status_code)
                    return all_clips

                data = response.json()
                clips_data = data.get("data", [])
                all_clips.extend(clips_data)

                cursor = data.get("pagination", {}).get("cursor")
                if not cursor or len(clips_data) < first:
                    break

                pages += 1

        return all_clips

    @staticmethod
    def _video_key(video: dict[str, Any]) -> datetime:
        """Момент времени, по которому Get Videos сортирует: published_at, иначе created_at."""
        return ClipsPollerService._parse_created_at(video.get("published_at") or video.get("created_at", ""))

    @staticmethod
    async def _fetch_highlights(
        access_token: str,
        user_id: str,
        threshold: datetime,
    ) -> list[dict[str, Any]]:
        """Получить яркие моменты канала через Twitch Get Videos API (type=highlight).

        Свежие отдаются первыми (сортировка по времени публикации), пагинация
        прекращается на первом элементе не новее threshold (или при исчерпании
        cursor / лимита страниц, как у клипов — 10 × 100).
        """
        all_highlights: list[dict[str, Any]] = []
        cursor: str | None = None
        pages = 0

        async with twitch_http_client() as client:
            while pages < 10:
                params: dict[str, str] = {
                    "user_id": user_id,
                    "type": "highlight",
                    "first": str(_CLIPS_PAGE_SIZE),
                }
                if cursor:
                    params["after"] = cursor

                response = await client.get(
                    _VIDEOS_URL,
                    params=params,
                    headers=ClipsPollerService._helix_headers(access_token),
                    timeout=15,
                )

                if not response.is_success:
                    logger.warning(
                        "Twitch Get Videos (highlights) error: status=%s, body=%s",
                        response.status_code,
                        response.text[:300],
                    )
                    return all_highlights

                data = response.json()
                videos_data = data.get("data", [])

                for video in videos_data:
                    if ClipsPollerService._video_key(video) <= threshold:
                        return all_highlights
                    all_highlights.append(video)

                cursor = data.get("pagination", {}).get("cursor")
                if not cursor or len(videos_data) < _CLIPS_PAGE_SIZE:
                    break

                pages += 1

        return all_highlights

    async def _fetch_clip_download_urls(
        self, access_token: str, broadcaster_id: str, clip_id: str
    ) -> dict[str, str | None]:
        """Прямые URL клипа через Twitch Get Clips Download API.

        Endpoint: GET https://api.twitch.tv/helix/clips/downloads
        Требует user token со scope editor:manage:clips (или channel:manage:clips);
        URL временные — запрашиваются заново на каждую попытку.

        Возвращает ``{"landscape": url | None, "portrait": url | None}``,
        пустой словарь — при ошибке.
        """
        async with twitch_http_client() as client:
            response = await client.get(
                _CLIPS_DOWNLOAD_URL,
                params={
                    "editor_id": broadcaster_id,
                    "broadcaster_id": broadcaster_id,
                    "clip_id": clip_id,
                },
                headers=self._helix_headers(access_token),
                timeout=15,
            )

        if not response.is_success:
            logger.warning(
                "Twitch Get Clips Download error: status=%s, body=%s, clip_id=%s",
                response.status_code,
                response.text[:500],
                clip_id,
            )
            return {}

        data = response.json().get("data", [])
        if not data:
            logger.warning("Twitch Get Clips Download: пустой data для clip_id=%s", clip_id)
            return {}

        logger.info("Пуллинг клипов: URL из Get Clips Download API для clip_id=%s", clip_id)
        return {
            "landscape": data[0].get("landscape_download_url"),
            "portrait": data[0].get("portrait_download_url"),
        }

    @staticmethod
    def _get_mp4_from_thumbnail_url(thumbnail_url: str) -> str | None:
        """Получить прямой MP4 URL из thumbnail_url клипа (workaround, 0 доп. API-вызовов).

        thumbnail_url Twitch содержит шаблон вида:
          https://clips-media-assets2.twitch.tv/<ID>-offset-NNN-preview-%{width}x%{height}.jpg
        MP4 URL получается заменой ``-preview-...jpg`` на ``.mp4``:
          https://clips-media-assets2.twitch.tv/<ID>-offset-NNN.mp4

        Возвращает None если URL не matches паттерн.
        """
        if not thumbnail_url:
            return None
        mp4_url = _THUMBNAIL_PREVIEW_RE.sub(".mp4", thumbnail_url)
        if mp4_url == thumbnail_url:
            # Паттерн не совпал — Twitch мог изменить формат CDN URL.
            logger.debug("thumbnail_url workaround: паттерн не совпал: %s", thumbnail_url[:200])
            return None
        return mp4_url

    # ── Курсоры и утилиты ─────────────────────────────────────────────────────

    async def _update_last_clip_date(self, user_id: int, last_clip_date: datetime) -> None:
        """Обновить last_clip_date в БД."""
        async with self._db_session_factory() as db:
            await db.execute(
                sa.update(TelegramSettings)
                .where(TelegramSettings.user_id == user_id)
                .values(last_clip_date=last_clip_date)
            )
            await db.commit()

    async def _update_last_highlight_date(self, user_id: int, last_highlight_date: datetime) -> None:
        """Обновить last_highlight_date в БД."""
        async with self._db_session_factory() as db:
            await db.execute(
                sa.update(TelegramSettings)
                .where(TelegramSettings.user_id == user_id)
                .values(last_highlight_date=last_highlight_date)
            )
            await db.commit()

    @staticmethod
    def _build_clip_url(clip_id: str) -> str:
        """Построить URL клипа из ID (fallback если url не пришёл)."""
        return f"https://clips.twitch.tv/{clip_id}"

    @staticmethod
    def _build_highlight_url(video_id: str) -> str:
        """Построить URL яркого момента из ID (fallback если url не пришёл)."""
        return f"https://www.twitch.tv/videos/{video_id}"

    @staticmethod
    def _parse_created_at(created_at_str: str) -> datetime:
        """Парсинг ISO 8601 из Twitch API → naive UTC datetime.

        Клипы: '2026-09-16T02:45:30Z'. Видео (highlights): наносекундная точность
        '2018-01-25T04:00:12.254375332+00:00' — дробная часть усекается до 6 цифр
        (максимум datetime.fromisoformat).
        """
        try:
            normalized = _VIDEO_TS_FRACTION_RE.sub(r"\1", created_at_str.replace("Z", "+00:00"))
            return datetime.fromisoformat(normalized).replace(tzinfo=None)
        except (ValueError, AttributeError):
            return datetime.now(UTC).replace(tzinfo=None)
