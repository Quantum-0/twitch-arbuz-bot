import pytest

from utils.translit import has_cyrillic, translit_variants


def test_latin_only_returns_itself():
    assert translit_variants("ELDEN RING") == ["elden ring"]


def test_variants_are_unique():
    variants = translit_variants("Балдурс гейт 3")
    assert len(variants) == len(set(variants))


def test_base_table():
    assert "dark souls" in translit_variants("Дарк Соулс")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("майнкрафт", "minkraft"),  # «майн» — mine
        ("майнкрафт", "mincraft"),  # «крафт» — craft
        ("балдурс гейт 3", "baldurs gat 3"),  # «гейт» — gate
        ("апекс легендс", "apex legends"),  # «кс» — x
        ("сайберпанк 2077", "cyberpank 2077"),  # «сай» — cy («панк» остаётся «pank» — Twitch прощает опечатку)
        ("год оф вар", "god of war"),  # «ва» — wa
        ("сивилизация", "civilization"),  # «ция» — tion
    ],
)
def test_english_spelling_variants(source, expected):
    assert expected in translit_variants(source)


@pytest.mark.parametrize("text", ["дота", "Дота 2", "ъ Ё"])
def test_has_cyrillic(text):
    assert has_cyrillic(text)


@pytest.mark.parametrize("text", ["dota 2", "123", ""])
def test_has_no_cyrillic(text):
    assert not has_cyrillic(text)
