"""robots.txt и sitemap.xml (docs/seo.md).

Sitemap собирается из двух частей: статические адреса — пути схемы OpenAPI минус
заблокированные в robots.txt, динамические — страницы трусов из журнала передач
(``services.pants.fetch_sitemap_pages``).
"""

import re
from collections.abc import Iterable, Sequence
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated
from xml.etree import ElementTree as ET

from fastapi import APIRouter, Depends, Request, Response
from fastapi.openapi.utils import get_openapi
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import FileResponse

from dependencies import get_db
from services.pants import SitemapEntry, fetch_sitemap_pages

router = APIRouter(prefix="", tags=["Robots"])

SITEMAP_IGNORED_PATHS = ("/sitemap.xml", "/openapi.json", "/docs", "/redoc")
SITEMAP_PRIORITY_1_PATHS = frozenset({"/", "/faq", "/about", "/streamers", "/kinda_roadmap"})
# Динамических адресов трусов одного вида (коллекции, каналы) в sitemap не больше: у протокола
# лимит 50 000 <url> на файл, остальное — статические страницы.
SITEMAP_MAX_PANTS_PATHS = 20_000

_SITEMAP_XMLNS = "http://www.sitemaps.org/schemas/sitemap/0.9"
# W3C Datetime для <lastmod>: created_at в журнале — наивное время в UTC
_LASTMOD_FORMAT = "%Y-%m-%dT%H:%M:%S+00:00"


def get_disallowed_patterns_from_robots() -> list[str]:
    """Читает static/robots.txt и возвращает значения всех ``Disallow`` как есть."""
    disallowed = []
    try:
        # Читаем локальный файл robots.txt
        with Path("static/robots.txt").open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.lower().startswith("disallow:"):
                    path = line.split(":", 1)[1].strip()
                    if path:
                        disallowed.append(path)
    except FileNotFoundError:
        # Если файла нет, возвращаем пустой список
        pass
    return disallowed


@lru_cache(maxsize=64)
def _robots_regex(pattern: str) -> re.Pattern[str]:
    """Шаблон robots.txt → регулярка: совпадение с началом адреса (правило без ``$`` — префикс),
    ``*`` — любые символы, ``$`` в конце шаблона — конец адреса."""
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = "".join(".*" if char == "*" else re.escape(char) for char in body)
    return re.compile(regex + (r"\Z" if anchored else ""))


def is_disallowed(path: str, patterns: Iterable[str]) -> bool:
    """Заблокирован ли адрес правилами robots.txt — так же, как его читает поисковый краулер."""
    return any(_robots_regex(pattern).match(path) for pattern in patterns)


def static_sitemap_paths(all_paths: Iterable[str], disallowed_patterns: Sequence[str]) -> list[str]:
    """Адреса схемы OpenAPI, которым место в sitemap: без параметров и не заблокированные в robots.txt."""
    paths = []
    for path in all_paths:
        # Игнорируем сам sitemap и роуты документации
        if path in SITEMAP_IGNORED_PATHS:
            continue

        # Превращаем пути со swagger-параметрами вроде /items/{item_id} в чистый путь /items/
        # (Поисковикам нельзя сканировать фигурные скобки)
        clean_path = re.sub(r"\{.*?\}", "", path)
        # Вычищенный параметр оставляет хвостовой слэш (/panel/, /profile/) —
        # такой страницы нет (редирект/404), в sitemap ей не место.
        if clean_path != "/" and clean_path.endswith("/"):
            continue

        if not is_disallowed(clean_path, disallowed_patterns) and not is_disallowed(path, disallowed_patterns):
            paths.append(clean_path)
    return paths


def _url_element(base_url: str, path: str, *, lastmod: datetime | None = None, priority: str = "0.5") -> ET.Element:
    url_el = ET.Element("url")
    ET.SubElement(url_el, "loc").text = f"{base_url}{path}"
    if lastmod is not None:
        ET.SubElement(url_el, "lastmod").text = lastmod.strftime(_LASTMOD_FORMAT)
    ET.SubElement(url_el, "changefreq").text = "weekly"
    ET.SubElement(url_el, "priority").text = priority
    return url_el


def pants_sitemap_paths(
    collections: Sequence[SitemapEntry], channels: Sequence[SitemapEntry], disallowed_patterns: Sequence[str]
) -> list[tuple[str, datetime]]:
    """Динамические адреса трусов с датой последней передачи: коллекции, затем каналы.

    robots.txt применяется и к ним: адрес, попавший под ``Disallow``, в sitemap не попадает.
    """
    pages = [(f"/pants/collection/{entry.login}", entry.last_at) for entry in collections]
    pages += [(f"/pants/{entry.login}", entry.last_at) for entry in channels]
    return [(path, lastmod) for path, lastmod in pages if not is_disallowed(path, disallowed_patterns)]


def render_sitemap(
    base_url: str, static_paths: Sequence[str], extra_paths: Sequence[tuple[str, datetime]] = ()
) -> bytes:
    """XML sitemap: статические адреса, затем динамические (с ``lastmod``)."""
    root = ET.Element("urlset", xmlns=_SITEMAP_XMLNS)
    for path in static_paths:
        priority = "1" if path in SITEMAP_PRIORITY_1_PATHS else "0.5"
        root.append(_url_element(base_url, path, priority=priority))
    for path, lastmod in extra_paths:
        root.append(_url_element(base_url, path, lastmod=lastmod))
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _base_url(request: Request) -> str:
    # Автоматически определяет схему и домен, например https://quantum0.ru
    base_url = f"{request.url.scheme}://{request.url.hostname}"
    if request.url.port and request.url.port not in (80, 443):
        base_url += f":{request.url.port}"
    return base_url


@router.get("/sitemap.xml", response_class=Response)
async def generate_sitemap(request: Request, db: Annotated[AsyncSession, Depends(get_db)]):
    disallowed_patterns = get_disallowed_patterns_from_robots()

    # Достаем все пути из встроенной схемы OpenAPI (Swagger)
    openapi_schema = get_openapi(
        title=request.app.title,
        version=request.app.version,
        routes=request.app.routes,
    )
    static_paths = static_sitemap_paths(openapi_schema.get("paths", {}), disallowed_patterns)

    # Страницы трусов: /pants/collection/<чаттер> и /pants/<канал>
    collections, channels = await fetch_sitemap_pages(db, limit=SITEMAP_MAX_PANTS_PATHS)
    extra_paths = pants_sitemap_paths(collections, channels, disallowed_patterns)

    return Response(content=render_sitemap(_base_url(request), static_paths, extra_paths), media_type="application/xml")


@router.get("/robots.txt", response_class=FileResponse)
async def robots_txt():
    return FileResponse("static/robots.txt")
