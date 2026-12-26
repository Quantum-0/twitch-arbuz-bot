"""Юнит-тесты списка кнопок под постом о начале стрима (services/stream_buttons.py)."""

import json
import logging
import re
from pathlib import Path

import pytest
from annotated_types import MaxLen

from schemas.telegram import InlineButton, SendMessageRequest
from services.stream_buttons import (
    BUTTON_TEXT_LIMIT,
    BUTTON_URL_LIMIT,
    DEFAULT_STREAM_BUTTONS,
    DEFAULT_STREAM_OFFLINE_BUTTONS,
    MAX_RAW_LENGTH,
    MAX_STREAM_BUTTONS,
    STREAM_BUTTON_PLACEHOLDERS,
    URL_SCHEMES,
    StreamButtonsError,
    build_stream_buttons,
    parse_stream_buttons,
    substitute_placeholders,
)

PANEL_JS = Path(__file__).resolve().parents[2] / "static" / "js" / "panel-telegram.js"
FORBIDDEN_IN_URL = "Строка 1: в ссылке есть невидимый или управляющий символ"

VALUES = {
    "streamer": "Quantum075",
    "login": "quantum075",
    "title": "Вечерний стрим",
    "category": "Just Chatting",
    "link": "https://twitch.tv/quantum075",
}


def parsed(raw: str) -> list[tuple[str, str]]:
    return [(button.text, button.url) for button in parse_stream_buttons(raw)]


# ── parse_stream_buttons ───────────────────────────────────────────────────


def test_default_list_is_one_watch_button() -> None:
    assert parsed(DEFAULT_STREAM_BUTTONS) == [("Смотреть", "{link}")]


def test_empty_and_blank_lines_mean_no_buttons() -> None:
    assert parse_stream_buttons("") == []
    assert parse_stream_buttons("  \n \t\n") == []


def test_lines_are_trimmed_and_blank_lines_skipped() -> None:
    raw = "  Смотреть | https://twitch.tv/x  \r\n\n\tПоддержать | https://boosty.to/y\n   \n"
    assert parsed(raw) == [
        ("Смотреть", "https://twitch.tv/x"),
        ("Поддержать", "https://boosty.to/y"),
    ]


def test_link_only_url_and_all_schemes_accepted() -> None:
    raw = "Канал | {link}\nЧат | tg://resolve?domain=x\nСайт | HTTPS://example.com\nСтрим | http://twitch.tv/x"
    assert [button.url for button in parse_stream_buttons(raw)] == [
        "{link}",
        "tg://resolve?domain=x",
        "HTTPS://example.com",
        "http://twitch.tv/x",
    ]


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("Смотреть", "Строка 1: ожидается «Текст | ссылка»"),
        ("\n\nСмотреть", "Строка 3: ожидается «Текст | ссылка»"),  # номер — как в поле, с пустыми строками
        ("Текст | https://a.b | ещё", "Строка 1: ожидается «Текст | ссылка»"),
        ("| https://a.b", "Строка 1: не заполнен текст кнопки"),
        ("Текст |", "Строка 1: не заполнена ссылка"),
        ("Текст | ftp://a.b", f"Строка 1: ссылка должна начинаться с {' или '.join(URL_SCHEMES)}"),
        ("Чат | {category}", f"Строка 1: ссылка должна начинаться с {' или '.join(URL_SCHEMES)}"),
        ("Сайт | https://a.b/путь с пробелом", "Строка 1: в ссылке не должно быть пробелов"),
        ("Смотреть {nope} | https://a.b", "Строка 1: неизвестный плейсхолдер {nope} — доступны {streamer}, {login}"),
        ("Канал | https://a.b/{Title}", "Строка 1: неизвестный плейсхолдер {Title}"),
        # Без хоста / цели Telegram кнопку не примет — а с ней весь пост.
        ("Сайт | https://", "Строка 1: в ссылке не заполнен адрес после https://"),
        ("Путь | https:///only/path", "Строка 1: в ссылке не заполнен адрес после https://"),
        ("Телега | tg://", "Строка 1: в ссылке не заполнен адрес после tg://"),
        ("Упр | https://a.b/\x00", FORBIDDEN_IN_URL),
        ("Упр | https://a.b/\x1b[31m", FORBIDDEN_IN_URL),
        ("Сайт | https://a.b/\ufeffx", FORBIDDEN_IN_URL),  # BOM внутри ссылки
        ("Кноп\x00ка | https://a.b", "Строка 1: в тексте кнопки есть управляющий символ"),
    ],
)
def test_invalid_line_reports_its_number(raw: str, message: str) -> None:
    with pytest.raises(StreamButtonsError) as caught:
        parse_stream_buttons(raw)
    assert message in str(caught.value)


def test_lone_surrogate_is_an_error_not_a_crash() -> None:
    """Одиночный суррогат не кодируется в UTF-16 (и не хранится в PostgreSQL): раньше на нём
    был 500 в подсчёте длины, теперь — та же понятная ошибка 400."""
    with pytest.raises(StreamButtonsError, match="в ссылке есть невидимый или управляющий символ"):
        parse_stream_buttons("Кнопка | https://a.b/\ud800")
    with pytest.raises(StreamButtonsError, match="в тексте кнопки есть управляющий символ"):
        parse_stream_buttons("Кноп\ud800ка | https://a.b")


def test_text_length_limit_counts_utf16_units() -> None:
    assert parse_stream_buttons(f"{'a' * BUTTON_TEXT_LIMIT} | https://a.b")
    with pytest.raises(StreamButtonsError, match=f"Строка 1: текст кнопки длиннее {BUTTON_TEXT_LIMIT}"):
        parse_stream_buttons(f"{'a' * (BUTTON_TEXT_LIMIT + 1)} | https://a.b")
    # Эмодзи — две UTF-16 единицы: 32 эмодзи занимают весь лимит, 33 — уже больше.
    assert parse_stream_buttons(f"{'🎥' * 32} | https://a.b")
    with pytest.raises(StreamButtonsError, match="текст кнопки длиннее"):
        parse_stream_buttons(f"{'🎥' * 33} | https://a.b")


def test_url_length_limit() -> None:
    url = "https://a.b/" + "x" * (BUTTON_URL_LIMIT - len("https://a.b/"))
    assert len(url) == BUTTON_URL_LIMIT
    assert parse_stream_buttons(f"Текст | {url}")
    with pytest.raises(StreamButtonsError, match=f"Строка 1: ссылка длиннее {BUTTON_URL_LIMIT}"):
        parse_stream_buttons(f"Текст | {url}x")


def test_ninth_button_is_rejected_at_its_own_line() -> None:
    eight = "\n".join(f"Кнопка {i} | https://a.b/{i}" for i in range(1, MAX_STREAM_BUTTONS + 1))
    assert len(parse_stream_buttons(eight)) == MAX_STREAM_BUTTONS
    with pytest.raises(
        StreamButtonsError, match=f"Строка {MAX_STREAM_BUTTONS + 1}: кнопок не больше {MAX_STREAM_BUTTONS}"
    ):
        parse_stream_buttons(f"{eight}\nДевятая | https://a.b/9")


def test_huge_field_is_rejected_without_parsing() -> None:
    with pytest.raises(StreamButtonsError, match=f"Список кнопок длиннее {MAX_RAW_LENGTH}"):
        parse_stream_buttons("x" * (MAX_RAW_LENGTH + 1))


def test_raw_length_limit_counts_utf16_units_like_the_panel() -> None:
    """Панель меряет поле ``.length`` (UTF-16): 2049 эмодзи там уже больше лимита."""
    with pytest.raises(StreamButtonsError, match=f"Список кнопок длиннее {MAX_RAW_LENGTH}"):
        parse_stream_buttons("🎥" * (MAX_RAW_LENGTH // 2 + 1))
    # 4094 единицы укладываются в потолок поля — доходит до обычной проверки строки.
    within_limit = "🎥" * 2040 + " | https://a.b"
    assert len(within_limit.encode("utf-16-le")) // 2 == MAX_RAW_LENGTH - 2
    with pytest.raises(StreamButtonsError, match="текст кнопки длиннее"):
        parse_stream_buttons(within_limit)


def test_cyrillic_braces_are_literal_text_not_a_placeholder() -> None:
    assert parsed("{ссылка} | https://a.b") == [("{ссылка}", "https://a.b")]


def test_emoji_zwj_sequence_is_allowed_in_text() -> None:
    """ZWJ (категория Cf) держит составные эмодзи — в тексте кнопки он не запрещён."""
    assert parsed("🧑‍💻 Код | https://a.b") == [("🧑‍💻 Код", "https://a.b")]


def test_line_edges_are_trimmed_like_the_panel_does() -> None:
    """BOM в начале и NEL в конце срезаются — как ``trim()`` в панели."""
    assert parsed("\ufeffСмотреть | https://a.b\x85") == [("Смотреть", "https://a.b")]
    assert parsed("\u2028Смотреть | https://a.b") == [("Смотреть", "https://a.b")]


def test_only_crlf_split_lines_like_in_the_panel() -> None:
    """``str.splitlines`` делил бы строки ещё и по \\v, \\u2028 — номер строки в ошибке
    расходился бы с тем, что видит пользователь в поле."""
    with pytest.raises(StreamButtonsError, match="Строка 1: в тексте кнопки есть управляющий символ"):
        parse_stream_buttons("Кноп\x0bка | https://a.b")
    with pytest.raises(StreamButtonsError, match="Строка 1: в ссылке не должно быть пробелов"):
        parse_stream_buttons("Смотреть | https://a.b/\u2028x")


def _max_length(model, field: str) -> int:
    (constraint,) = [item for item in model.model_fields[field].metadata if isinstance(item, MaxLen)]
    assert constraint.max_length is not None
    return constraint.max_length


def test_limits_match_the_mqtt_contract() -> None:
    """Лимиты — это контракт с twibot-tg (``schemas/telegram.py`` = его ``schemas.py``):
    девятая кнопка или длиннее 64 — ValidationError на той стороне и несостоявшийся пост."""
    assert MAX_STREAM_BUTTONS == 8
    assert _max_length(SendMessageRequest, "inline_buttons") == MAX_STREAM_BUTTONS
    assert _max_length(InlineButton, "text") == BUTTON_TEXT_LIMIT
    assert _max_length(InlineButton, "url") == BUTTON_URL_LIMIT


def test_panel_constants_mirror_python() -> None:
    """Панель повторяет константы модуля в ``static/js/panel-telegram.js``: при расхождении
    она показала бы не то, что уйдёт в Telegram."""
    source = PANEL_JS.read_text(encoding="utf-8")

    def js_const(name: str):
        match = re.search(rf"^const {name} = (.+?);$", source, re.MULTILINE | re.DOTALL)
        assert match is not None, name
        return json.loads(match.group(1))

    assert js_const("TG_DEFAULT_STREAM_BUTTONS") == DEFAULT_STREAM_BUTTONS
    assert js_const("TG_DEFAULT_OFFLINE_BUTTONS") == DEFAULT_STREAM_OFFLINE_BUTTONS
    assert js_const("TG_BUTTONS_MAX") == MAX_STREAM_BUTTONS
    assert js_const("TG_BUTTON_TEXT_LIMIT") == BUTTON_TEXT_LIMIT
    assert js_const("TG_BUTTON_URL_LIMIT") == BUTTON_URL_LIMIT
    assert js_const("TG_BUTTON_RAW_LIMIT") == MAX_RAW_LENGTH
    assert js_const("TG_BUTTON_SCHEMES") == list(URL_SCHEMES)
    assert js_const("TG_BUTTON_PLACEHOLDERS") == list(STREAM_BUTTON_PLACEHOLDERS)


# ── substitute_placeholders ────────────────────────────────────────────────


def test_substitute_known_placeholders_and_leave_the_rest() -> None:
    template = "{streamer} играет в {category}: {title} {link} {login} {unknown} {{x}} { {0}"
    assert substitute_placeholders(template, VALUES) == (
        "Quantum075 играет в Just Chatting: Вечерний стрим https://twitch.tv/quantum075 quantum075 "
        "{unknown} {{x}} { {0}"
    )


def test_substitute_does_not_traverse_attributes_or_backslashes() -> None:
    # str.format умел бы {title.__class__} и ломался бы на value с обратной косой чертой.
    assert substitute_placeholders("{title.__class__}", VALUES) == "{title.__class__}"
    assert substitute_placeholders("{title}", {"title": "C:\\path"}) == "C:\\path"


# ── build_stream_buttons ───────────────────────────────────────────────────


def built(raw: str | None, values: dict[str, str] | None = None) -> list[tuple[str, str]]:
    return [(button.text, button.url) for button in build_stream_buttons(raw, values or VALUES)]


def test_none_means_default_button() -> None:
    assert built(None) == [("Смотреть", "https://twitch.tv/quantum075")]


def test_empty_list_means_no_buttons() -> None:
    assert built("") == []
    assert built("   \n ") == []


def test_placeholders_are_substituted_in_text_and_url() -> None:
    raw = "\n".join(
        [
            "{streamer} | https://twitch.tv/{login}",
            "Категория | {link}",
            "Стрим «{title}» ({category}) | https://twitch.tv/{login}/schedule",
        ]
    )
    assert built(raw) == [
        ("Quantum075", "https://twitch.tv/quantum075"),
        ("Категория", "https://twitch.tv/quantum075"),
        ("Стрим «Вечерний стрим» (Just Chatting)", "https://twitch.tv/quantum075/schedule"),
    ]


def test_substituted_whitespace_in_text_is_collapsed() -> None:
    values = {**VALUES, "title": "  Вечерний\n  стрим  "}
    assert built("{title} | {link}", values) == [("Вечерний стрим", "https://twitch.tv/quantum075")]


def test_button_broken_by_substitution_is_skipped(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="services.stream_buttons")
    long_title = "очень длинное название стрима " * 10
    values = {
        **VALUES,
        "category": "Just Chatting",  # пробел — ссылка ломается
        "title": long_title,
        "streamer": "",
    }
    raw = "\n".join(
        [
            "Категория | https://twitch.tv/directory/game/{category}",
            "Стрим | https://a.b",
            "{title} | https://a.b",  # текст длиннее 64
            "{streamer} | https://a.b",  # текст пустой
            "Хорошая | {link}",
        ]
    )
    # Пост не падает целиком: уходят те кнопки, что остались корректными.
    assert built(raw, values) == [
        ("Стрим", "https://a.b"),
        ("Хорошая", "https://twitch.tv/quantum075"),
    ]
    reasons = [record.getMessage() for record in caplog.records]
    assert len(reasons) == 3
    assert "в ссылке есть пробелы" in reasons[0]
    assert "текст длиннее 64" in reasons[1]
    assert "пустой текст" in reasons[2]


def test_button_with_too_long_url_after_substitution_is_skipped(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="services.stream_buttons")
    assert built("Название | https://a.b/?q={title}", {**VALUES, "title": "я" * 300}) == []
    assert "ссылка длиннее 255" in caplog.records[0].getMessage()


def test_button_left_without_host_after_substitution_is_skipped(caplog: pytest.LogCaptureFixture) -> None:
    """Пустое значение плейсхолдера оставило «https://» без хоста — Telegram не примет."""
    caplog.set_level(logging.WARNING, logger="services.stream_buttons")
    assert built("Канал | https://{category}", {**VALUES, "category": ""}) == []
    assert "в ссылке не заполнен адрес" in caplog.records[0].getMessage()


def test_button_without_a_value_for_placeholder_is_skipped(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="services.stream_buttons")
    assert build_stream_buttons("Чат | https://t.me/{login}", {}) == []
    assert "нет значения для {login}" in caplog.records[0].getMessage()


def test_stored_list_that_no_longer_parses_falls_back_to_default(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="services.stream_buttons")
    assert built("Смотреть") == [("Смотреть", "https://twitch.tv/quantum075")]
    assert "кнопки по умолчанию" in caplog.records[0].getMessage()


def test_offline_list_has_its_own_default() -> None:
    """Кнопки об окончании — отдельный список со своим умолчанием: None и значение, что не
    разбирается, дают «Канал», а не «Смотреть»."""

    def offline(raw: str | None) -> list[tuple[str, str]]:
        return [
            (button.text, button.url)
            for button in build_stream_buttons(raw, VALUES, default=DEFAULT_STREAM_OFFLINE_BUTTONS)
        ]

    assert parsed(DEFAULT_STREAM_OFFLINE_BUTTONS) == [("Канал", "{link}")]
    assert offline(None) == [("Канал", "https://twitch.tv/quantum075")]
    assert offline("Смотреть") == [("Канал", "https://twitch.tv/quantum075")]  # нет «|» — не разбирается
    assert offline("") == []
