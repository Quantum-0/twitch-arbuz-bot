"""Riot Sign On (RSO) — привязка Riot-аккаунта через официальный вход Riot.

Authorization Code + PKCE (S256), проверка ``state``. RSO-клиент выдаёт Riot после
одобрения production-заявки (docs/riot-api.md, разделы 2.2 и 7), поэтому флоу
доступен только при заданных ``RIOT_RSO_CLIENT_ID``/``RIOT_RSO_CLIENT_SECRET``.
Токены не хранятся: код сразу обменивается на аккаунт через
``GET /riot/account/v1/accounts/me`` (Bearer).

Маршруты — ``routers/web/riot_routes.py``.
"""

import logging
from typing import Any
from urllib.parse import urlencode

import httpx
from pydantic import ValidationError

from config import settings
from schemas.riot import RiotAccount
from utils.pkce import generate_pkce_verifier, pkce_challenge

logger = logging.getLogger(__name__)

RSO_AUTH_ENDPOINT = "https://auth.riotgames.com/authorize"
RSO_EXCHANGE_URL = "https://auth.riotgames.com/token"
# Кластер для /accounts/me: «accounts data return from each cluster is identical».
RSO_ACCOUNT_HOST = "europe"
RIOT_CALLBACK_PATH = "/auth/riot/callback"
# Минимальные scopes из документации Riot.
RSO_SCOPES = "openid offline_access"
RSO_TIMEOUT_S = 10.0


class RiotLoginService:
    """RSO-клиент: построение auth-URL и обмен кода на аккаунт."""

    generate_pkce_verifier = staticmethod(generate_pkce_verifier)
    pkce_challenge = staticmethod(pkce_challenge)

    @property
    def is_configured(self) -> bool:
        return bool(settings.riot.rso_client_id) and bool(settings.riot.rso_client_secret.get_secret_value())

    @staticmethod
    def redirect_uri() -> str:
        return str(settings.riot.rso_redirect_url)

    def build_auth_url(self, state: str, code_challenge: str) -> str:
        params = {
            "client_id": settings.riot.rso_client_id or "",
            "redirect_uri": self.redirect_uri(),
            "response_type": "code",
            "scope": RSO_SCOPES,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return f"{RSO_AUTH_ENDPOINT}?{urlencode(params)}"

    async def exchange_code(self, code: str, code_verifier: str) -> RiotAccount | None:
        """Обменять authorization code на аккаунт вошедшего игрока.

        ``None`` — Riot отклонил код или недоступен; причина — в логе (без секретов).
        """
        async with httpx.AsyncClient(timeout=RSO_TIMEOUT_S) as client:
            access_token = await self._request_token(client, code, code_verifier)
            if access_token is None:
                return None
            return await self._fetch_account(client, access_token)

    @staticmethod
    async def _request_token(client: httpx.AsyncClient, code: str, code_verifier: str) -> str | None:
        try:
            response = await client.post(
                RSO_EXCHANGE_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": RiotLoginService.redirect_uri(),
                    "code_verifier": code_verifier,
                },
                # Client Secret Basic — заголовок Authorization собирает httpx.
                auth=(settings.riot.rso_client_id or "", settings.riot.rso_client_secret.get_secret_value()),
            )
        except httpx.HTTPError as exc:
            logger.warning("RSO token request failed: %r", exc)
            return None
        if response.status_code != 200:
            logger.warning("RSO token request rejected: status=%s", response.status_code)
            return None
        try:
            body: Any = response.json()
        except ValueError:
            logger.warning("RSO token response is not JSON")
            return None
        access_token = body.get("access_token") if isinstance(body, dict) else None
        return access_token if isinstance(access_token, str) and access_token else None

    @staticmethod
    async def _fetch_account(client: httpx.AsyncClient, access_token: str) -> RiotAccount | None:
        url = f"https://{RSO_ACCOUNT_HOST}.api.riotgames.com/riot/account/v1/accounts/me"
        try:
            response = await client.get(url, headers={"Authorization": f"Bearer {access_token}"})
            response.raise_for_status()
            return RiotAccount.model_validate(response.json())
        except (httpx.HTTPError, ValueError, ValidationError) as exc:
            logger.warning("RSO account request failed: %r", exc)
            return None
