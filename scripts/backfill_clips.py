"""Записать в журнал доставок клипы и яркие моменты за период.

Когда нужен: поллер не видел контент (баг курсора, простой TG-сервиса дольше срока
доставки), и его нужно доставить «задним числом». Скрипт переспрашивает Twitch за
окно и записывает строки журнала (``clip_deliveries``) — уникальность
``(user_id, kind, twitch_id)`` не даст записать то, что уже доставлено.
Публикуют строки сами поллеры на проде в течение ~5 минут (не больше 20 постов
за опрос на пользователя), поэтому скрипту не нужен MQTT: его можно запускать
локально с туннелем к прод-БД. Курсоры ``last_clip_date`` / ``last_highlight_date``
скрипт не трогает.

Запуск:

    poetry run python -m scripts.backfill_clips --login quantum075 \\
        --from 2026-11-17T00:00:00Z --to 2026-12-17T18:00:00Z \\
        [--include-highlights | --only-highlights] [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import joinedload

from database.database import AsyncSessionLocal
from database.models import TelegramSettings, User
from schemas.enums import ClipDeliveryKind
from services.boosty import subscriber_exists
from services.clips_enrich import ClipsMetaResolver
from services.clips_ledger import ClipsLedgerService
from services.clips_poller import ClipsPollerService
from services.twitch_token_service import TwitchTokenExpiredError, TwitchTokenService

logger = logging.getLogger(__name__)


def parse_dt(value: str) -> datetime:
    """ISO дата/дата-время → naive UTC ('2026-11-17', '2026-11-17T00:00:00Z', '+03:00'-зоны)."""
    normalized = value.strip().replace(" ", "T")
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _created_at(item: dict[str, Any]) -> datetime:
    return ClipsPollerService._parse_created_at(item.get("created_at", ""))


def window_items(
    items: list[dict[str, Any]], from_dt: datetime, to_dt: datetime, key: Any = None
) -> list[dict[str, Any]]:
    """Оставить элементы, у которых момент создания в [from_dt, to_dt] (naive UTC).

    ``key`` — функция момента элемента; по умолчанию ``created_at`` (клипы).
    """
    get_moment = key or _created_at
    return [item for item in items if from_dt <= get_moment(item) <= to_dt]


async def select_users(logins: list[str] | None) -> list[User]:
    """Пользователи, кого опрашивал бы поллер (включённые клипы, чат, токен, подписка Boosty);
    при указании — только данные логины. Без подписки строки журнала поллер не доставит."""
    q = (
        sa.select(User)
        .options(joinedload(User.telegram))
        .join(TelegramSettings, TelegramSettings.user_id == User.id)
        .where(
            TelegramSettings.clips_enabled.is_(True),
            TelegramSettings.clips_chat_id.is_not(None),
            User._access_token.is_not(None),
            subscriber_exists(),
        )
    )
    if logins:
        q = q.where(User.login_name.in_(logins))
    async with AsyncSessionLocal() as db:
        return list((await db.execute(q)).scalars().all())


async def _backfill_clips(
    ledger: ClipsLedgerService,
    user: User,
    access_token: str,
    from_dt: datetime,
    to_dt: datetime,
    *,
    dry_run: bool,
) -> tuple[int, int]:
    """Клипы за окно. Возвращает (найдено, записано)."""
    clips = await ClipsPollerService._fetch_clips(
        access_token=access_token, broadcaster_id=user.twitch_id, started_at=from_dt
    )
    clips = window_items(clips, from_dt, to_dt)
    if dry_run:
        for clip in clips:
            print(f"  [dry-run] клип {clip.get('id')} ({clip.get('created_at', '')}): {clip.get('title', '')}")
        return (len(clips), 0)
    if not clips:
        return (0, 0)
    metas = await ClipsMetaResolver().resolve_clips(access_token, clips)
    recorded = await ledger.record(user.id, ClipDeliveryKind.CLIP, ClipsPollerService._clip_items(user, clips, metas))
    return (len(clips), recorded)


async def _backfill_highlights(
    ledger: ClipsLedgerService,
    user: User,
    access_token: str,
    from_dt: datetime,
    to_dt: datetime,
    *,
    dry_run: bool,
) -> tuple[int, int]:
    """Яркие моменты за окно. Возвращает (найдено, записано)."""
    videos = await ClipsPollerService._fetch_highlights(
        access_token=access_token, user_id=user.twitch_id, threshold=from_dt
    )
    # Окно — по тому же моменту, по которому их видит поллер (published_at).
    videos = window_items(videos, from_dt, to_dt, key=ClipsPollerService._video_key)
    if dry_run:
        for video in videos:
            print(f"  [dry-run] момент {video.get('id')} ({video.get('created_at', '')}): {video.get('title', '')}")
        return (len(videos), 0)
    if not videos:
        return (0, 0)
    recorded = await ledger.record(
        user.id, ClipDeliveryKind.HIGHLIGHT, ClipsPollerService._highlight_items(user, videos)
    )
    return (len(videos), recorded)


async def backfill_user(
    token_service: TwitchTokenService,
    ledger: ClipsLedgerService,
    user: User,
    from_dt: datetime,
    to_dt: datetime,
    *,
    include_clips: bool,
    include_highlights: bool,
    dry_run: bool,
) -> tuple[int, int, int, int]:
    """Бэкфилл одного пользователя. Возвращает (клипов найдено, записано, моментов найдено, записано)."""
    tg = user.telegram
    if tg is None or not tg.clips_chat_id:
        print(f"  {user.login_name}: clips-чат не подключён, пропускаем")
        return (0, 0, 0, 0)

    try:
        access_token = await token_service.get_valid_access_token(user)
    except TwitchTokenExpiredError as e:
        print(f"  {user.login_name}: Twitch-токен истёк ({e}), пропускаем — нужно перелогиниться")
        return (0, 0, 0, 0)

    clips_found, clips_recorded = (0, 0)
    if include_clips:
        clips_found, clips_recorded = await _backfill_clips(ledger, user, access_token, from_dt, to_dt, dry_run=dry_run)
    highlights_found, highlights_recorded = (0, 0)
    if include_highlights:
        highlights = await _backfill_highlights(ledger, user, access_token, from_dt, to_dt, dry_run=dry_run)
        highlights_found, highlights_recorded = highlights
    return (clips_found, clips_recorded, highlights_found, highlights_recorded)


async def run(args: argparse.Namespace) -> int:
    ledger = ClipsLedgerService(AsyncSessionLocal)
    token_service = TwitchTokenService(db_session_factory=AsyncSessionLocal)

    users = await select_users(args.logins)
    if args.logins:
        found = {user.login_name for user in users}
        missing = [login for login in args.logins if login not in found]
        if missing:
            print(f"Не найдены (нет подписки Boosty, включённой рассылки клипов или токена): {', '.join(missing)}")
    if not users:
        print("Подходящих пользователей нет — нечего записывать.")
        return 0

    mode = " [dry-run]" if args.dry_run else ""
    print(
        f"Бэкфилл клипов за {args.from_dt.isoformat()}Z .. {args.to_dt.isoformat()}Z{mode}, юзеров: {len(users)}. "
        "Опубликуют поллеры на проде в течение ~5 минут."
    )

    totals = [0, 0, 0, 0]
    for user in users:
        counts = await backfill_user(
            token_service,
            ledger,
            user,
            args.from_dt,
            args.to_dt,
            include_clips=not args.only_highlights,
            include_highlights=args.include_highlights or args.only_highlights,
            dry_run=args.dry_run,
        )
        totals = [total + count for total, count in zip(totals, counts, strict=True)]
        print(
            f"  {user.login_name}: клипов найдено {counts[0]}, записано {counts[1]}; "
            f"моментов найдено {counts[2]}, записано {counts[3]}"
        )

    suffix = " (dry-run, ничего не записано)" if args.dry_run else ""
    print(
        f"Готово: клипов найдено {totals[0]}, записано {totals[1]}; "
        f"моментов найдено {totals[2]}, записано {totals[3]}{suffix}"
    )
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Записать клипы/яркие моменты за период в журнал доставок (публикуют поллеры на проде)."
    )
    parser.add_argument(
        "--from",
        dest="from_dt",
        required=True,
        type=parse_dt,
        help="начало окна, ISO (напр. 2026-11-17T00:00:00Z)",
    )
    parser.add_argument("--to", dest="to_dt", type=parse_dt, default=None, help="конец окна (по умолчанию — сейчас)")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--login", nargs="+", metavar="LOGIN", help="логины Twitch через пробел")
    group.add_argument(
        "--all",
        dest="all_users",
        action="store_true",
        help="все юзеры с подпиской Boosty и включённой рассылкой клипов",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--include-highlights", action="store_true", help="клипы и яркие моменты за окно")
    scope.add_argument("--only-highlights", action="store_true", help="только яркие моменты за окно")
    parser.add_argument("--dry-run", action="store_true", help="показать, что будет записано, без записи в БД")
    args = parser.parse_args()

    if args.to_dt is None:
        args.to_dt = datetime.now(UTC).replace(tzinfo=None)
    if args.from_dt >= args.to_dt:
        parser.error("--from должен быть раньше --to")
    args.logins = None if args.all_users else list(args.login or [])
    return args


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = parse_args()
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
