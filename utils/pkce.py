"""PKCE (RFC 7636) для OAuth-клиентов с публичным кодовым вызовом: Telegram Login, Riot Sign On."""

import base64
import hashlib
import secrets


def generate_pkce_verifier() -> str:
    """code_verifier — 43 символа base64url из 32 случайных байт."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def pkce_challenge(verifier: str) -> str:
    """code_challenge (S256) для code_verifier — base64url без padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
