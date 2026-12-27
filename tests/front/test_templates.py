"""Рендер-слой: все шаблоны компилируются, страницы каталога рендерятся
в StrictUndefined (обращение к несуществующей переменной = провал)."""

import json
import re
from pathlib import Path

import pytest

from config import settings
from tests.front import pages

TEMPLATES_DIR = Path("templates")
ALL_TEMPLATES = sorted(str(p.relative_to(TEMPLATES_DIR)).replace("\\", "/") for p in TEMPLATES_DIR.rglob("*.html"))

LD_JSON_RE = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.DOTALL)


@pytest.mark.parametrize("template", ALL_TEMPLATES, ids=ALL_TEMPLATES)
def test_template_syntax(template: str) -> None:
    """Jinja-синтаксис каждого шаблона (включая legal/overlays/docks/partials)."""
    pages.TEMPLATES_ENV.get_template(template)  # бросает TemplateSyntaxError


@pytest.mark.parametrize("spec", pages.PAGES, ids=[s.url_path for s in pages.PAGES])
def test_page_renders_strict(spec: pages.PageSpec) -> None:
    """Полный рендер страницы каталога: ловит синтаксис, отсутствующие
    контекст-переменные и падения фильтров (StrictUndefined)."""
    html = pages.render_page(spec.url_path, "http://mock.local/")
    assert len(html) > 500, "подозрительно пустой результат рендера"
    assert "<html" in html.lower()


def test_page_markers() -> None:
    """Смоук-маркеры: в отрендеренных страницах есть ключевые конструкции."""
    for url_path, markers in pages.PAGE_MARKERS.items():
        html = pages.render_page(url_path, "http://mock.local/")
        for marker in markers:
            assert marker in html, f"{url_path}: в HTML нет маркера {marker!r}"


def test_water_card_is_rendered_only_for_overlay_owner() -> None:
    """Оверлей «Вода» приватный: обычному пользователю карточки и списка наград в разметке нет."""
    regular = pages.render_page("/panel/overlays", "http://mock.local/")

    assert "overlay/water" not in regular
    assert "reward-select" not in regular
    assert "q0ui-point-picker" in regular  # звёздочка — у всех

    owner = pages.render_page("/panel/overlays-water", "http://mock.local/")

    assert owner.count("overlay-card") > regular.count("overlay-card")
    assert "reward-refresh-btn" in owner


def test_boosty_links_come_from_config(monkeypatch) -> None:
    """Адрес подписки Boosty — из конфига (BOOSTY_SUBSCRIBE_URL, глобал boosty_subscribe_url):
    в шаблонах хардкода нет, смена адреса меняет все ссылки разом."""
    for name in ("base.html", "about.html"):
        assert "boosty.to/" not in (TEMPLATES_DIR / name).read_text(encoding="utf-8"), name

    monkeypatch.setattr(settings.boosty, "subscribe_url", "https://boosty.to/example")
    link = 'href="https://boosty.to/example"'

    # /about: футер base.html + кнопка промо-блока + строка в конце страницы
    assert pages.render_page("/about", "http://mock.local/").count(link) == 3
    # base.html: футер — всем, кнопка Boosty-модала — тем, кому предлагают поддержку
    base = pages.TEMPLATES_ENV.get_template("base.html")
    request = pages.MockRequest("http://mock.local/")
    assert base.render(request=request, user=pages.make_user()).count(link) == 1
    assert base.render(request=request, user=pages.make_user(boosty_offer_eligible=True)).count(link) == 2


def _json_ld_blocks(html: str) -> list[dict]:
    return [json.loads(block) for block in LD_JSON_RE.findall(html)]


def _pants_page_node(url_path: str) -> dict:
    """Узел страницы из графа Schema.org (страницы трусов, utils/jsonld.py)."""
    return _pants_graph(url_path)[1]


def _pants_graph(url_path: str) -> list[dict]:
    html = pages.render_page(url_path, "http://mock.local/")
    return next(block for block in _json_ld_blocks(html) if "@graph" in block)["@graph"]


@pytest.mark.parametrize("spec", pages.PAGES, ids=[s.url_path for s in pages.PAGES])
def test_json_ld_blocks_are_valid(spec: pages.PageSpec) -> None:
    """Каждый блок Schema.org парсится: сломанная разметка — невалидный JSON, поисковики её не читают."""
    for block in _json_ld_blocks(pages.render_page(spec.url_path, "http://mock.local/")):
        assert block["@context"] == "https://schema.org"


PANTS_CRUMBS = {
    "/pants": ["Главная", "Рейтинг трусов"],
    "/pants/mock_streamer": ["Главная", "Рейтинг трусов", "Трусы канала mock_streamer"],
    "/pants/collection/mock_chatter": ["Главная", "Рейтинг трусов", "Коллекция трусов — MockChatter"],
}


@pytest.mark.parametrize(("url_path", "crumbs"), PANTS_CRUMBS.items())
def test_pants_pages_breadcrumb_matches_title_and_canonical(url_path: str, crumbs: list[str]) -> None:
    """Хлебные крошки повторяют навигацию страницы; название и адрес в разметке —
    те же, что в <title> и canonical (разметка собрана из блоков самого шаблона)."""
    html = pages.render_page(url_path, "http://mock.local/")
    breadcrumb, page = _pants_graph(url_path)
    elements = breadcrumb["itemListElement"]

    assert breadcrumb["@type"] == "BreadcrumbList"
    assert [element["name"] for element in elements] == crumbs
    assert [element["position"] for element in elements] == list(range(1, len(crumbs) + 1))
    assert page["breadcrumb"] == {"@id": breadcrumb["@id"]}
    assert elements[-1]["item"] == page["url"]

    title = re.search(r"<title>(.*?)</title>", html, re.DOTALL).group(1).strip()
    canonical = re.search(r'rel="canonical" href="(.*?)"', html).group(1).strip()
    assert page["name"] == title
    assert page["url"] == canonical


def test_pants_pages_describe_their_twitch_owner() -> None:
    """Страницы канала и коллекции привязаны к владельцу (Person → Twitch); глобальный рейтинг — нет."""
    channel = _pants_page_node("/pants/mock_streamer")
    collection = _pants_page_node("/pants/collection/mock_chatter")

    assert channel["@type"] == "WebPage"
    assert channel["about"] == {"@type": "Person", "name": "mock_streamer", "sameAs": "https://twitch.tv/mock_streamer"}
    assert collection["@type"] == "CollectionPage"
    assert collection["about"] == {
        "@type": "Person",
        "name": "MockChatter",
        "sameAs": "https://twitch.tv/mock_chatter",
        "alternateName": "mock_chatter",
    }
    assert "about" not in _pants_page_node("/pants")


def test_collection_404_page_has_no_structured_data() -> None:
    """Заглушка 404 — noindex и без графа страниц трусов, иначе в индекс попадёт «пустышка»."""
    html = pages.render_page("/pants/collection/nobody", "http://mock.local/")

    assert '<meta name="robots" content="noindex"/>' in html
    assert all("@graph" not in block for block in _json_ld_blocks(html))
