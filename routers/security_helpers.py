import hashlib
import hmac
import logging
import secrets
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import Depends, Header, HTTPException, Query, Security
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from opentelemetry import trace
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status
from starlette.requests import Request

from config import settings
from container_runtime import get_container
from database.models import User
from dependencies import get_db
from exceptions import UserBannedError
from services.bans import BanService
from services.follow_check import refresh_followed_to_admin
from services.users import load_user
from utils.observability import error_throttled, spawn_logged_task
from utils.overlay_secret import ensure_overlay_secret, overlay_secret_matches
from utils.staff import is_staff

# Login создателя бота — для него скипаем проверку зафолловленности (отладка).
ADMIN_LOGIN = "quantum075"

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


def get_bans_service() -> BanService:
    """BanService из контейнера — точка подмены для тестов.

    Без инициализированного контейнера исключение наружу: проверка бана не должна
    молча превращаться в «не забанен».
    """
    return get_container().bans()


def get_user_interactor() -> Callable[[str], Coroutine[Any, Any, None]]:
    """Отметка ``interacted_at`` (``services/user_activity.py``)."""
    return get_container().user_interactions().touch


def get_follow_checker() -> Callable[[int], Coroutine[Any, Any, None]]:
    """Фоновая перепроверка зафолловленности на создателя бота."""
    return refresh_followed_to_admin


DbSession = Annotated[AsyncSession, Depends(get_db)]
Bans = Annotated[BanService, Depends(get_bans_service)]
UserInteractor = Annotated[Callable[[str], Coroutine[Any, Any, None]], Depends(get_user_interactor)]
FollowChecker = Annotated[Callable[[int], Coroutine[Any, Any, None]], Depends(get_follow_checker)]


async def _ensure_not_banned(bans: BanService, user: User) -> None:
    """Редирект-блок забаненного стримера (global-бан с фичей ``site``) — fail-closed.

    Вызывается из user_auth / user_auth_optional после загрузки пользователя.
    HTML-запросы обработчик в main.py редиректит на /banned, API получают 403.
    Сбой самой проверки (БД недоступна; сбой Redis гасится кэшем бан-сервиса) —
    503: без уверенности «не забанен» сайт не открываем (docs/bans.md).
    """
    try:
        if await bans.is_site_banned(user.twitch_id):
            raise UserBannedError(user.twitch_id)
    except UserBannedError:
        raise
    except Exception:
        error_throttled(logger, "auth:ban_check", "Ban check failed for user %s, rejecting request", user.twitch_id)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Ban check unavailable") from None


@tracer.start_as_current_span("Twitch signature verification")
async def verify_eventsub_signature(
    request: Request,
    msg_id: str = Header(..., alias="Twitch-Eventsub-Message-Id"),
    msg_ts: str = Header(..., alias="Twitch-Eventsub-Message-Timestamp"),
    msg_type: str = Header(..., alias="Twitch-Eventsub-Message-Type"),
    msg_sig: str = Header(..., alias="Twitch-Eventsub-Message-Signature"),
) -> str:
    body = await request.body()
    hmac_msg = msg_id + msg_ts + body.decode("utf-8")
    expected = (
        "sha256="
        + hmac.new(
            key=settings.twitch.webhook_secret.get_secret_value().encode(),
            msg=hmac_msg.encode(),
            digestmod=hashlib.sha256,
        ).hexdigest()
    )
    if not hmac.compare_digest(expected, msg_sig):
        raise HTTPException(status_code=403, detail="Invalid signature")
    _ensure_fresh_eventsub_timestamp(msg_ts)
    return msg_type


# Допуск по свежести метки доставки EventSub — 10 минут, по рекомендации Twitch:
# подпись не защищает от повтора перехваченного тела. Плата за допуск — ретрай
# Twitch с исходной меткой, добравшийся позже окна (простой дольше 10 минут),
# отклоняется; принято осознанно (docs/auth.md, «Принятые риски»).
EVENTSUB_MAX_TIMESTAMP_SKEW_S = 600


def _ensure_fresh_eventsub_timestamp(msg_ts: str) -> None:
    """Метка RFC 3339 — не старше и не из будущего дальше допуска; иначе 403."""
    try:
        moment = datetime.fromisoformat(msg_ts)
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid timestamp") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    if abs(datetime.now(UTC) - moment) > timedelta(seconds=EVENTSUB_MAX_TIMESTAMP_SKEW_S):
        raise HTTPException(status_code=403, detail="Stale timestamp")


def _session_user_id(request: Request) -> str | None:
    return request.session.get("user_id") if request.session else None


def _set_span_attributes(attributes: dict[str, Any]) -> None:
    current_span = trace.get_current_span()
    if current_span.is_recording():
        for name, value in attributes.items():
            current_span.set_attribute(name, value)


async def _authorize(
    user_id: str,
    user: User,
    bans: BanService,
    touch: Callable[[str], Coroutine[Any, Any, None]],
    check_follow: Callable[[int], Coroutine[Any, Any, None]],
) -> None:
    """Общая часть user_auth / user_auth_optional: бан-гейт, атрибуты span'а, фоновые эффекты."""
    await _ensure_not_banned(bans, user)
    _set_span_attributes(
        {
            "auth.authorized": True,
            "auth.user_id": user.id,
            "auth.twitch_id": user.twitch_id,
            "auth.twitch_name": user.login_name,
        }
    )

    spawn_logged_task(touch(user_id), name="touch_user_interaction")

    # Фоновая перепроверка зафолловленности на создателя бота (не админ).
    # Throttle 30 мин — внутри refresh_followed_to_admin через Redis-ключ.
    if user.login_name != ADMIN_LOGIN:
        spawn_logged_task(check_follow(user.id), name="refresh_followed_to_admin")


# Транзакцию прочитанного пользователя зависимость не закрывает: граница — у хендлера
# и get_db. Коммит здесь был обходом «Transaction.rollback(): connection is closed»
# (коммит 4e04d2e); с pool_pre_ping / pool_recycle пула он не нужен.
@tracer.start_as_current_span("User Authentification")
async def user_auth(
    request: Request,
    db: DbSession,
    bans: Bans,
    touch: UserInteractor,
    check_follow: FollowChecker,
) -> User:
    user_id = _session_user_id(request)
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authorized")
    user = await load_user(db, user_id)
    if user is None:
        raise HTTPException(status_code=403, detail="User not found")
    await _authorize(user_id, user, bans, touch, check_follow)
    return user


@tracer.start_as_current_span("Staff Authentification")
async def staff_auth(user: Annotated[User, Security(user_auth)]) -> User:
    """Гейт штатного доступа (модератор/админ): страница «Сервер» и staff-API.

    Список — ``utils.staff.is_staff`` (источник ``REFERENCE_MODERATOR_LOGINS``,
    состав не меняем). Используется как Security-зависимость: неавторизованному
    — 401 (от user_auth), авторизованному не-штатному — 403 до вызова ручки.
    """
    if not is_staff(user):
        raise HTTPException(status_code=403, detail="No access to staff area")
    return user


@tracer.start_as_current_span("User Optional Authentification")
async def user_auth_optional(
    request: Request,
    db: DbSession,
    bans: Bans,
    touch: UserInteractor,
    check_follow: FollowChecker,
) -> User | None:
    user_id = _session_user_id(request)
    if not user_id:
        _set_span_attributes({"auth.authorized": False})
        return None
    user = await load_user(db, user_id)
    if user is None:
        _set_span_attributes({"auth.authorized": False})
        return None
    await _authorize(user_id, user, bans, touch, check_follow)
    return user


security = HTTPBasic()


@tracer.start_as_current_span("Admin Authentification")
def admin_auth(
    credentials: Annotated[HTTPBasicCredentials, Depends(security)],
):
    current_username_bytes = credentials.username.encode("utf8")
    correct_username_bytes = settings.app.admin_api_login.encode()
    is_correct_username = secrets.compare_digest(current_username_bytes, correct_username_bytes)
    current_password_bytes = credentials.password.encode("utf8")
    correct_password_bytes = settings.app.admin_api_password.get_secret_value().encode()
    is_correct_password = secrets.compare_digest(current_password_bytes, correct_password_bytes)
    if not (is_correct_username and is_correct_password):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


@tracer.start_as_current_span("Overlay Secret Check")
async def verify_overlay_secret(db: AsyncSession, user: User, provided: str | UUID | None) -> None:
    """Проверить overlay_secret канала в запросе без сессии (оверлей, dock, внешний сервис).

    Общая точка для всех роутов с секретом: 401 — не передан, 403 — не совпадает.
    Сравнение за постоянное время — ``utils.overlay_secret.overlay_secret_matches``.
    """
    if provided is None or not str(provided):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="No overlay secret provided")
    if not overlay_secret_matches(provided, await ensure_overlay_secret(db, user)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid overlay secret")


async def streamer_by_overlay_secret(
    db: Annotated[AsyncSession, Depends(get_db)],
    channel: Annotated[str, Query(description="Логин канала")],
    secret: Annotated[str | None, Header(alias="X-Overlay-Secret")] = None,
) -> User:
    """Зависимость для API, которые вызываются без сессии с ``channel`` в query:
    канал по логину + заголовок ``X-Overlay-Secret``."""
    user: User | None = (await db.execute(sa.select(User).where(User.login_name == channel))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    await verify_overlay_secret(db, user, secret)
    return user
