"""API привязки Riot-аккаунта: статус, привязка по Riot ID, отвязка.

Префикс ``/riot`` подключается в ``routers/api/user_api.py`` → ``/api/user/riot``.
Вход через Riot Sign On — отдельные маршруты ``routers/web/riot_routes.py``.
Закрытая бета: пользователю вне ``RIOT_BETA_USERS`` закрыта новая привязка. Статус
и отвязка доступны всем: удалить свои данные (PUUID, Riot ID) можно в любой момент,
даже если канал убрали из списка беты.
"""

from typing import Annotated

from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, Security
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse

from config import settings
from container import Container
from database.models import User
from dependencies import get_db
from routers.helpers import enforce_rate_limit
from routers.security_helpers import user_auth
from schemas.api import RiotLinkRequestSchema
from services.cache import Cache
from services.riot import RiotService
from services.riot_integration import RiotIntegrationService

router = APIRouter(prefix="/riot", tags=["Riot"])

_BETA_LOCKED = ({"title": "Недоступно", "message": "Интеграция Riot пока в закрытом тесте."}, 403)
_MANUAL_DISABLED = (
    {"title": "Недоступно", "message": "Привязка Riot-аккаунта — только через кнопку «Войти через Riot»."},
    403,
)
_NOT_CONFIGURED = ({"title": "Недоступно", "message": "Riot временно не настроен на стороне бота."}, 503)
# Каждый неизвестный Riot ID — до четырёх запросов к Riot (по кластерам), а лимит у ключа общий на всех.
LINK_ATTEMPTS = 10
LINK_ATTEMPT_WINDOW_S = 600


@router.get("")
@inject
async def riot_status(
    riot: Annotated[RiotService, Depends(Provide[Container.riot])],
    user: Annotated[User, Security(user_auth)],
):
    """Статус привязки: аккаунт, платформы, настроен ли ключ."""
    account = user.riot
    return {
        "linked": account is not None,
        "riot_id": account.riot_id if account else None,
        "lol": account.lol_platform if account else None,
        "tft": account.tft_platform if account else None,
        "linked_via": account.linked_via if account else None,
        "configured": await riot.is_configured(),
    }


@router.post("/link", response_class=JSONResponse)
@inject
async def riot_link(
    db: Annotated[AsyncSession, Depends(get_db)],
    riot: Annotated[RiotService, Depends(Provide[Container.riot])],
    integration: Annotated[RiotIntegrationService, Depends(Provide[Container.riot_integration])],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
    user: Annotated[User, Security(user_auth)],
    data: RiotLinkRequestSchema,
):
    """Привязать аккаунт по Riot ID: поиск в Riot, проверка уникальности, платформы."""
    if not RiotIntegrationService.in_beta(user.login_name):
        return JSONResponse(*_BETA_LOCKED)
    if not settings.riot.manual_link_enabled:
        return JSONResponse(*_MANUAL_DISABLED)
    if not await riot.is_configured():
        return JSONResponse(*_NOT_CONFIGURED)
    if not await enforce_rate_limit(cache, f"riot_link:{user.id}", limit=LINK_ATTEMPTS, window_s=LINK_ATTEMPT_WINDOW_S):
        return JSONResponse({"title": "Подождите", "message": "Слишком много попыток — попробуйте позже."}, 429)
    result = await integration.link_by_riot_id(db, user, data.riot_id)
    if not result.ok:
        return JSONResponse({"title": "Ошибка", "message": result.text}, 400)
    await db.refresh(user, attribute_names=["riot"])
    return {
        "title": "Готово",
        "message": result.text,
        "linked": True,
        "riot_id": user.riot.riot_id if user.riot else None,
    }


@router.post("/unlink", response_class=JSONResponse)
@inject
async def riot_unlink(
    db: Annotated[AsyncSession, Depends(get_db)],
    integration: Annotated[RiotIntegrationService, Depends(Provide[Container.riot_integration])],
    user: Annotated[User, Security(user_auth)],
):
    """Отвязать аккаунт: удалить запись, выключить команды Riot, вычистить кэш."""
    await integration.unlink(db, user)
    return JSONResponse({"title": "Готово", "message": "Riot-аккаунт отвязан."}, 200)
