"""Список наград канала пользователя: GET /api/user/rewards."""

from typing import Annotated

from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, Query, Security
from starlette.responses import JSONResponse
from twitchAPI.type import TwitchAPIException

from container import Container
from database.models import User
from routers.security_helpers import user_auth
from services.cache import Cache
from services.twitch_rewards import get_channel_rewards
from services.twitch_token_service import TwitchTokenExpiredError
from twitch.client.twitch import Twitch

router = APIRouter(prefix="/rewards", tags=["Channel rewards"])

_REAUTH_ERROR = {"title": "Ошибка", "message": "Токен Twitch недействителен. Выйдите из аккаунта и войдите снова."}


@router.get("")
@inject
async def list_rewards(
    user: Annotated[User, Security(user_auth)],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    force_refresh: Annotated[bool, Query()] = False,
) -> JSONResponse:
    """Все награды канала вошедшего пользователя (services/twitch_rewards.py).

    ``force_refresh=1`` — мимо кэша Redis (10 минут): список заново берётся с Twitch
    и перезаписывает кэш. Ошибка токена — 400 с просьбой переавторизоваться.
    """
    try:
        rewards = await get_channel_rewards(cache, twitch, user, force_refresh=force_refresh)
    except TwitchTokenExpiredError:
        return JSONResponse(_REAUTH_ERROR, 400)
    except TwitchAPIException as exc:
        return JSONResponse({"title": "Ошибка", "message": str(exc)}, 400)
    return JSONResponse(rewards)
