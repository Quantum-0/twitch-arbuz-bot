# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Тесты routers/robots/for_robots.py: sitemap.xml и robots.txt (docs/seo.md).

Страницы трусов в sitemap — из журнала той же БД, что у приложения (``get_db`` подменён
фикстурой ``session_override``), поэтому тесты end-to-end: запись в журнал → адрес в sitemap.
"""

from datetime import datetime
from xml.etree import ElementTree as ET

import pytest
from httpx import ASGITransport, AsyncClient

from database.models import Chatter, PantsTransfer
from main import app
from routers.robots.for_robots import (
    get_disallowed_patterns_from_robots,
    is_disallowed,
    pants_sitemap_paths,
    render_sitemap,
    static_sitemap_paths,
)
from services.pants import SitemapEntry
from tests.unit.test_pants_service import add_site_user

NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


@pytest.fixture
async def client(session_override):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


def parse_locs(xml_text: str) -> list[str]:
    root = ET.fromstring(xml_text)  # noqa: S314
    return [el.text for el in root.iter(f"{NS}loc") if el.text]


def _lastmod(url: ET.Element) -> str | None:
    lastmod = url.find(f"{NS}lastmod")
    return lastmod.text if lastmod is not None else None


class TestDisallowedPatterns:
    def test_reads_real_robots_txt(self):
        patterns = get_disallowed_patterns_from_robots()
        assert "/api/" in patterns  # значения как в файле — без добавленных «*»
        assert "/metrics" in patterns
        assert "/login-callback" in patterns
        assert "/auth/riot*" in patterns
        # Редиректы: панель целиком, /pants/collection — только точный адрес
        assert "/panel" in patterns
        assert "/pants/collection$" in patterns
        # Админ-страницы целиком
        assert "/admin" in patterns
        assert all(pattern.startswith("/") for pattern in patterns)

    def test_missing_file_returns_empty(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        assert get_disallowed_patterns_from_robots() == []


class TestIsDisallowed:
    def test_rule_is_a_prefix(self):
        """Правило без «$» — префикс, как его читает краулер: /panel закрывает и разделы панели."""
        assert is_disallowed("/panel", ["/panel"])
        assert is_disallowed("/panel/tts", ["/panel"])
        assert is_disallowed("/panel/chatbot", ["/panel"])
        assert not is_disallowed("/pants", ["/panel"])

    def test_dollar_anchors_exact_url(self):
        patterns = ["/pants/collection$"]
        assert is_disallowed("/pants/collection", patterns)
        assert not is_disallowed("/pants/collection/collector", patterns)
        assert not is_disallowed("/pants/collections", patterns)

    def test_wildcard(self):
        assert is_disallowed("/auth/riot/callback", ["/auth/riot*"])
        assert not is_disallowed("/auth/steam", ["/auth/riot*"])

    def test_admin_pages_are_closed_as_a_prefix(self):
        """/admin закрывает и страницу реестра бустеров: админ-страницы только у владельца."""
        assert is_disallowed("/admin", ["/admin"])
        assert is_disallowed("/admin/boosters", ["/admin"])

    def test_any_pattern_blocks(self):
        assert is_disallowed("/pants/collection", ["/api/", "/pants/collection$"])

    def test_no_patterns(self):
        assert not is_disallowed("/panel", [])


class TestStaticSitemapPaths:
    def test_brace_params_and_trailing_slash_dropped(self):
        paths = static_sitemap_paths(["/", "/profile/{login}", "/pants/{channel_login}", "/api/pants/{x}"], [])

        assert paths == ["/"]

    def test_disallowed_dropped(self):
        all_paths = ["/faq", "/panel", "/panel/tts", "/panel/ai-stickers", "/pants", "/pants/collection", "/api/user"]

        paths = static_sitemap_paths(all_paths, get_disallowed_patterns_from_robots())

        assert paths == ["/faq", "/pants"]

    def test_service_paths_ignored(self):
        assert static_sitemap_paths(["/sitemap.xml", "/openapi.json", "/docs", "/redoc"], []) == []


class TestPantsSitemapPaths:
    def test_collections_then_channels_with_lastmod(self):
        collections = [SitemapEntry(login="collector", last_at=datetime(2026, 12, 10))]
        channels = [SitemapEntry(login="streamer", last_at=datetime(2026, 12, 9))]

        pages = pants_sitemap_paths(collections, channels, ["/pants/collection$"])

        assert pages == [
            ("/pants/collection/collector", datetime(2026, 12, 10)),
            ("/pants/streamer", datetime(2026, 12, 9)),
        ]

    def test_respects_robots(self):
        collections = [SitemapEntry(login="collector", last_at=datetime(2026, 12, 10))]

        assert pants_sitemap_paths(collections, [], ["/pants/collection/"]) == []


class TestRenderSitemap:
    def test_xml_declaration_and_namespaced_urlset(self):
        xml = render_sitemap("https://example.ru", ["/"], [])

        assert xml.startswith(b"<?xml version='1.0' encoding='utf-8'?>")
        assert ET.fromstring(xml).tag == f"{NS}urlset"  # noqa: S314

    def test_static_priority(self):
        xml = render_sitemap(
            "https://example.ru", ["/", "/faq", "/about", "/streamers", "/kinda_roadmap", "/agreement"], []
        )
        priorities = {
            url.find(f"{NS}loc").text: url.find(f"{NS}priority").text
            for url in ET.fromstring(xml).findall(f"{NS}url")  # noqa: S314
        }

        assert priorities["https://example.ru/"] == "1"
        assert priorities["https://example.ru/agreement"] == "0.5"

    def test_lastmod_only_for_dynamic(self):
        xml = render_sitemap(
            "https://example.ru", ["/pants"], [("/pants/collection/a&b", datetime(2026, 12, 10, 12, 30, 45))]
        )
        static, dynamic = ET.fromstring(xml).findall(f"{NS}url")  # noqa: S314

        assert static.find(f"{NS}lastmod") is None
        assert dynamic.find(f"{NS}loc").text == "https://example.ru/pants/collection/a&b"
        assert b"a&amp;b" in xml  # амперсанд экранирован в самом XML
        assert dynamic.find(f"{NS}lastmod").text == "2026-12-10T12:30:45+00:00"
        assert dynamic.find(f"{NS}changefreq").text == "weekly"
        assert dynamic.find(f"{NS}priority").text == "0.5"


class TestSitemap:
    async def test_returns_xml(self, client):
        resp = await client.get("/sitemap.xml")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/xml")

    async def test_public_pages_present(self, client):
        locs = parse_locs((await client.get("/sitemap.xml")).text)
        assert "http://test/" in locs
        assert "http://test/streamers" in locs
        assert "http://test/faq" in locs
        assert "http://test/pants" in locs

    async def test_redirecting_pages_excluded(self, client):
        """Панель и /pants/collection — редиректы: закрыты в robots.txt и в sitemap не попадают."""
        locs = parse_locs((await client.get("/sitemap.xml")).text)
        assert not any(loc.startswith("http://test/panel") for loc in locs)
        assert "http://test/pants/collection" not in locs

    async def test_admin_pages_excluded(self, client):
        """Админ-страницы — Basic-auth, только владелец: в sitemap их нет, поискам там нечего делать."""
        locs = parse_locs((await client.get("/sitemap.xml")).text)
        assert not any(loc.startswith("http://test/admin") for loc in locs)

    async def test_disallowed_paths_excluded(self, client):
        locs = parse_locs((await client.get("/sitemap.xml")).text)
        assert not any("/api/" in loc for loc in locs)
        assert not any(loc.endswith("/metrics") for loc in locs)
        assert "http://test/login" not in locs
        assert "http://test/login-callback" not in locs

    async def test_pants_pages_with_lastmod(self, client, db_session):
        """Страницы трусов — из журнала той же БД, что и у приложения: коллекция победителя
        и канал с пользователем сайта; lastmod — время последней передачи."""
        db_session.add_all(
            [
                Chatter(twitch_id=778, login="victim", display_name="Victim"),
                Chatter(twitch_id=777, login="collector", display_name="Collector"),
            ]
        )
        await db_session.flush()
        db_session.add(
            PantsTransfer(
                channel_id=10,
                target_chatter_id=778,
                winner_chatter_id=777,
                color=1,
                adj=1,
                noun=1,
                participants_count=3,
                created_at=datetime(2026, 12, 10, 12, 30, 45),
            )
        )
        await add_site_user(db_session, 10, "streamer")
        await db_session.flush()

        resp = await client.get("/sitemap.xml")
        urls = {url.find(f"{NS}loc").text: url for url in ET.fromstring(resp.text).findall(f"{NS}url")}  # noqa: S314

        assert "http://test/pants/collection/victim" not in urls  # жертве пара не досталась
        assert _lastmod(urls["http://test/pants/collection/collector"]) == "2026-12-10T12:30:45+00:00"
        assert _lastmod(urls["http://test/pants/streamer"]) == "2026-12-10T12:30:45+00:00"

    async def test_no_brace_params_in_locs(self, client):
        locs = parse_locs((await client.get("/sitemap.xml")).text)
        assert all("{" not in loc and "}" not in loc for loc in locs)

    async def test_priorities(self, client):
        resp = await client.get("/sitemap.xml")
        root = ET.fromstring(resp.text)  # noqa: S314
        priorities = {url.find(f"{NS}loc").text: url.find(f"{NS}priority").text for url in root.findall(f"{NS}url")}
        assert priorities["http://test/"] == "1"
        assert priorities["http://test/streamers"] == "1"
        assert "0.5" in priorities.values()

    async def test_port_included_in_base_url(self):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver:8080") as ac:
            locs = parse_locs((await ac.get("/sitemap.xml")).text)

        assert locs
        assert all(loc.startswith("http://testserver:8080") for loc in locs)

    async def test_standard_ports_omitted(self):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver:443") as ac:
            resp = await ac.get("/sitemap.xml")

        assert "<loc>https://testserver/</loc>" in resp.text


class TestRobotsTxt:
    async def test_serves_static_file(self, client):
        resp = await client.get("/robots.txt")
        assert resp.status_code == 200
        assert "Disallow: /api/" in resp.text
        assert "Sitemap:" in resp.text

    async def test_redirecting_pages_are_disallowed(self, client):
        text = (await client.get("/robots.txt")).text
        assert "Disallow: /panel\n" in text
        assert "Disallow: /pants/collection$\n" in text

    async def test_admin_pages_are_disallowed(self, client):
        text = (await client.get("/robots.txt")).text
        assert "Disallow: /admin\n" in text
