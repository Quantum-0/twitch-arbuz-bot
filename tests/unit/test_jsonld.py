# ruff: noqa: S101

"""Schema.org JSON-LD публичных страниц: utils/jsonld.py (docs/seo.md)."""

from utils import jsonld


class TestBreadcrumbList:
    def test_positions_start_from_one(self):
        breadcrumb = jsonld.breadcrumb_list(
            [("Главная", "https://example.ru/"), ("Рейтинг трусов", "https://example.ru/pants")],
            "https://example.ru/pants#breadcrumb",
        )

        assert breadcrumb == {
            "@type": "BreadcrumbList",
            "@id": "https://example.ru/pants#breadcrumb",
            "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": "Главная", "item": "https://example.ru/"},
                {"@type": "ListItem", "position": 2, "name": "Рейтинг трусов", "item": "https://example.ru/pants"},
            ],
        }


class TestTwitchPerson:
    def test_login_only(self):
        assert jsonld.twitch_person("streamer") == {
            "@type": "Person",
            "name": "streamer",
            "sameAs": "https://twitch.tv/streamer",
        }

    def test_display_name_keeps_login_as_alternate(self):
        person = jsonld.twitch_person("mock_chatter", "MockChatter")

        assert person == {
            "@type": "Person",
            "name": "MockChatter",
            "sameAs": "https://twitch.tv/mock_chatter",
            "alternateName": "mock_chatter",
        }

    def test_display_name_equal_to_login_is_not_duplicated(self):
        assert "alternateName" not in jsonld.twitch_person("streamer", "streamer")


class TestPageGraph:
    def test_page_and_breadcrumb_are_linked_by_id(self):
        crumbs = [("Главная", "https://example.ru/"), ("Коллекция трусов — X", "https://example.ru/pants/collection/x")]
        graph = jsonld.page_graph(
            page_url="https://example.ru/pants/collection/x",
            name="Коллекция трусов X — Quantum0's Bot",
            description="Описание",
            crumbs=crumbs,
            about=jsonld.twitch_person("x", "X"),
            page_type="CollectionPage",
        )

        breadcrumb, page = graph["@graph"]
        assert graph["@context"] == "https://schema.org"
        assert breadcrumb["@id"] == "https://example.ru/pants/collection/x#breadcrumb"
        assert page == {
            "@type": "CollectionPage",
            "@id": "https://example.ru/pants/collection/x#webpage",
            "url": "https://example.ru/pants/collection/x",
            "name": "Коллекция трусов X — Quantum0's Bot",
            "description": "Описание",
            "inLanguage": "ru",
            "breadcrumb": {"@id": "https://example.ru/pants/collection/x#breadcrumb"},
            "about": {"@type": "Person", "name": "X", "sameAs": "https://twitch.tv/x", "alternateName": "x"},
        }

    def test_subject_is_optional(self):
        graph = jsonld.page_graph(page_url="https://example.ru/pants", name="N", description="D", crumbs=[])

        page = graph["@graph"][1]
        assert page["@type"] == "WebPage"
        assert "about" not in page
