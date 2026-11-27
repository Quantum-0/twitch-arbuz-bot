"""Транслитерация кириллицы в латиницу — для поиска англоязычных названий, набранных по-русски."""

from __future__ import annotations

import re

# Базовая («академическая») раскладка: одна буква — одна латинская последовательность.
# х → h, й → y, ё → e: так русскоязычные игроки чаще всего печатают английские названия.
_BASE = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "sch",
    "ъ": "",
    "ы": "y",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
}
# Русское написание английских слов регулярно расходится с оригиналом. Даём варианты
# с английскими соответствиями; поиск Twitch префиксный, поэтому важно угадать начало слова.
# «майн» — mine, «гейт» — gate, «джой» — joy:
_ENGLISH = {"ай": "i", "ей": "a", "дж": "j"}
# «сайбер» — cyber, «апекс» — apex:
_ENGLISH_2 = {"сай": "cy", "кс": "x"}
# «крафт» — craft, «сивилизация» — civilization:
_LATIN = {"к": "c", "с": "c", "ци": "ci", "ция": "tion"}
# «вар» — war, «вачдогс» — watchdogs:
_WAR = {"ва": "wa"}

_CYRILLIC_RE = re.compile(r"[а-яё]")


def _compile(*tables: dict[str, str]) -> tuple[re.Pattern[str], dict[str, str]]:
    # Длинные ключи вперёд: «ция» должна побеждать «ц».
    merged: dict[str, str] = {}
    for part in tables:
        merged.update(part)
    alternation = "|".join(re.escape(key) for key in sorted(merged, key=len, reverse=True))
    return re.compile(alternation), merged


_TABLE_CHOICES: tuple[tuple[dict[str, str], ...], ...] = (
    (_BASE,),
    (_BASE, _ENGLISH),
    (_BASE, _ENGLISH, _LATIN),
    (_BASE, _ENGLISH, _ENGLISH_2),
    (_BASE, _ENGLISH, _ENGLISH_2, _LATIN),
    (_BASE, _ENGLISH, _WAR),
)
_TABLES = tuple(_compile(*parts) for parts in _TABLE_CHOICES)


def has_cyrillic(text: str) -> bool:
    return bool(_CYRILLIC_RE.search(text.lower()))


def _translate(pattern: re.Pattern[str], table: dict[str, str], text: str) -> str:
    return pattern.sub(lambda match: table[match[0]], text)


def translit_variants(text: str) -> list[str]:
    """Все варианты транслитерации строки (в нижнем регистре), без повторов.

    Латиница, цифры и пробелы остаются как есть; строка без кириллицы даёт один вариант — себя.
    """
    lowered = text.lower()
    return list(dict.fromkeys(_translate(pattern, table, lowered) for pattern, table in _TABLES))
