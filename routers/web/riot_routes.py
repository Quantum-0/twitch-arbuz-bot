"""Riot Sign On — маршруты привязки Riot-аккаунта и файл верификации домена.

- ``GET /auth/riot`` — state + PKCE в сессию, редирект на auth.riotgames.com;
- ``GET /auth/riot/callback`` — проверка state, обмен кода на аккаунт, привязка
  (``RiotIntegrationService.link_from_rso``), редирект на ``/panel/other``;
- ``GET /riot.txt`` — строка верификации домена для production-заявки Riot
  (``RIOT_SITE_VERIFICATION``); без настройки — 404.
"""

import logging
import secrets
from typing import Annotated

from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, HTTPException, Security
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from config import settings
from container import Container
from database.models import User
from dependencies import get_db
from routers.security_helpers import user_auth
from services.riot_integration import RiotIntegrationService
from services.riot_oauth import RIOT_CALLBACK_PATH, RiotLoginService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="", tags=["Service"])

# Ключи сессии для RSO state / PKCE-верифаера (anti-CSRF + anti-replay).
_SESSION_STATE_KEY = "riot_rso_state"
_SESSION_VERIFIER_KEY = "riot_rso_verifier"

_FAILED_URL = "/panel/other?riot_link=failed"
_DONE_URL = "/panel/other"


@router.get("/auth/riot", response_class=RedirectResponse)
@inject
async def riot_auth(
    request: Request,
    login: Annotated[RiotLoginService, Depends(Provide[Container.riot_login_service])],
    user: Annotated[User, Security(user_auth)],
):
    """Инициировать привязку Riot-аккаунта — редирект на auth.riotgames.com."""
    if not login.is_configured or not RiotIntegrationService.in_beta(user.login_name):
        logger.warning("RSO не настроен или пользователь вне беты (user_id=%s), редирект в /panel/other", user.id)
        return RedirectResponse(url=_DONE_URL)

    state = secrets.token_urlsafe(24)
    verifier = login.generate_pkce_verifier()
    request.session[_SESSION_STATE_KEY] = state
    request.session[_SESSION_VERIFIER_KEY] = verifier
    return RedirectResponse(login.build_auth_url(state, login.pkce_challenge(verifier)))


@router.get(RIOT_CALLBACK_PATH, response_class=RedirectResponse)
@inject
async def riot_callback(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    login: Annotated[RiotLoginService, Depends(Provide[Container.riot_login_service])],
    integration: Annotated[RiotIntegrationService, Depends(Provide[Container.riot_integration])],
    user: Annotated[User, Security(user_auth)],
    code: str | None = None,
    state: str | None = None,
):
    """Приём ответа auth.riotgames.com: state → обмен кода → привязка аккаунта."""
    # Дальше user может быть просрочен (rollback после гонки привязок): id сохраняем заранее.
    user_id = user.id
    if not RiotIntegrationService.in_beta(user.login_name):
        logger.warning("Riot callback: channel left beta list (user_id=%s)", user_id)
        return RedirectResponse(url=_FAILED_URL)

    expected_state = request.session.get(_SESSION_STATE_KEY)
    verifier = request.session.pop(_SESSION_VERIFIER_KEY, None)
    request.session.pop(_SESSION_STATE_KEY, None)

    if not code or not state or not verifier or not expected_state or not secrets.compare_digest(state, expected_state):
        logger.warning("Riot callback: invalid state or missing code (user_id=%s)", user_id)
        return RedirectResponse(url=_FAILED_URL)

    account = await login.exchange_code(code, verifier)
    if account is None:
        logger.warning("Riot callback: code exchange failed (user_id=%s)", user_id)
        return RedirectResponse(url=_FAILED_URL)

    result = await integration.link_from_rso(db, user, account.puuid, account.game_name, account.tag_line)
    if not result.ok:
        logger.warning("Riot callback: link refused (user_id=%s): %s", user_id, result.text)
    return RedirectResponse(url=_DONE_URL if result.ok else _FAILED_URL)


@router.get("/riot.txt", response_class=PlainTextResponse, include_in_schema=False)
async def riot_site_verification() -> PlainTextResponse:
    """Файл верификации домена: Riot проверяет https://<домен>/riot.txt при подаче
    production-заявки (docs/riot-api.md, 2.2). Строка — только из окружения."""
    value = settings.riot.site_verification.get_secret_value()
    if not value:
        raise HTTPException(status_code=404)
    return PlainTextResponse(value)
