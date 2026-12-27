from functools import lru_cache
from pathlib import Path

from config import settings
from utils import jsonld
from utils.staff import is_staff
from utils.water_overlay import is_water_enabled

_STATIC_DIR = Path("static")


@lru_cache(maxsize=128)
def _mtime(path: str) -> int:
    full = _STATIC_DIR / path.lstrip("/")
    try:
        return int(full.stat().st_mtime)
    except OSError:
        return 0


def static_url(path: str) -> str:
    """Возвращает URL статического файла с cache-busting-параметром ?v=<mtime>."""
    v = _mtime(path)
    sep = "&" if "?" in path else "?"
    return f"/static/{path.lstrip('/')}{sep}v={v}" if v else f"/static/{path.lstrip('/')}"


def water_enabled_for(user) -> bool:
    """Видит ли вошедший пользователь приватный оверлей «Вода» (docs/overlays.md)."""
    return is_water_enabled(getattr(user, "login_name", None))


def boosty_subscribe_url() -> str:
    """Адрес страницы подписки на Boosty (``BOOSTY_SUBSCRIBE_URL``, docs/boosty.md)."""
    return settings.boosty.subscribe_url


def register_template_globals(templates) -> None:
    """Регистрирует общие Jinja2-глобалы для экземпляра Jinja2Templates."""
    templates.env.globals["static_url"] = static_url
    templates.env.globals["site_url"] = settings.app.base_url.rstrip("/")
    # Проверка штатного доступа в шаблонах (видимость пунктов меню).
    templates.env.globals["is_staff"] = is_staff
    templates.env.globals["water_enabled_for"] = water_enabled_for
    templates.env.globals["boosty_subscribe_url"] = boosty_subscribe_url
    # Schema.org JSON-LD: страницы собирают граф в шаблоне и печатают через `| tojson`.
    templates.env.globals["jsonld"] = jsonld
