"""Schema.org JSON-LD публичных страниц (SEO).

Граф собирается словарём и печатается в шаблоне одним тегом::

    {% set graph = jsonld.page_graph(
        page_url=self.canonical_url() | trim,
        name=self.title() | trim,
        description=self.description() | trim,
        crumbs=[("Главная", site_url ~ "/"), ("Рейтинг трусов", site_url ~ "/pants")]
    ) %}
    <script type="application/ld+json">{{ graph | tojson(indent=2) }}</script>

Название, описание и адрес страница передаёт из собственных блоков (``self.title()``
и т.п.), поэтому разметка не расходится с ``<title>``/``<meta name="description">``/canonical.
``tojson`` экранирует ``<``, ``>`` и ``&`` как ``\\uXXXX`` — вставка в ``<script>`` безопасна.
"""

from collections.abc import Sequence
from typing import Any

TWITCH_URL = "https://twitch.tv/{login}"


def breadcrumb_list(crumbs: Sequence[tuple[str, str]], breadcrumb_id: str) -> dict[str, Any]:
    """Навигационная цепочка: ``crumbs`` — (название, URL) от главной до текущей страницы."""
    return {
        "@type": "BreadcrumbList",
        "@id": breadcrumb_id,
        "itemListElement": [
            {"@type": "ListItem", "position": position, "name": name, "item": url}
            for position, (name, url) in enumerate(crumbs, start=1)
        ],
    }


def twitch_person(login: str, name: str | None = None) -> dict[str, Any]:
    """Владелец twitch-аккаунта: ``name`` — отображаемое имя, ``sameAs`` — канал на Twitch."""
    person: dict[str, Any] = {"@type": "Person", "name": name or login, "sameAs": TWITCH_URL.format(login=login)}
    if name and name != login:
        person["alternateName"] = login
    return person


def page_graph(
    *,
    page_url: str,
    name: str,
    description: str,
    crumbs: Sequence[tuple[str, str]],
    about: dict[str, Any] | None = None,
    page_type: str = "WebPage",
) -> dict[str, Any]:
    """Страница + её навигационная цепочка.

    ``crumbs`` — (название, URL) от главной до текущей страницы включительно;
    название последнего звена — как в заголовке страницы (H1), а не ``name`` из ``<title>``.
    ``about`` — сущность, о которой страница (например ``twitch_person``).
    """
    breadcrumb_id = f"{page_url}#breadcrumb"
    page: dict[str, Any] = {
        "@type": page_type,
        "@id": f"{page_url}#webpage",
        "url": page_url,
        "name": name,
        "description": description,
        "inLanguage": "ru",
        "breadcrumb": {"@id": breadcrumb_id},
    }
    if about is not None:
        page["about"] = about
    return {"@context": "https://schema.org", "@graph": [breadcrumb_list(crumbs, breadcrumb_id), page]}
