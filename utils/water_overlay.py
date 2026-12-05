"""Приватный оверлей «Вода» (docs/overlays.md): кому он доступен."""

# Логины Twitch, которым доступны страница оверлея, SSE-канал reward и карточка
# в /panel/overlays. Всем остальным — 404. Регистр не важен.
WATER_OVERLAY_LOGINS: frozenset[str] = frozenset({"quantum075"})


def is_water_enabled(login_name: str | None) -> bool:
    """Логин Twitch в списке допущенных к оверлею «Вода» (без учёта регистра)."""
    login = (login_name or "").lower()
    return bool(login) and any(login == allowed.lower() for allowed in WATER_OVERLAY_LOGINS)
