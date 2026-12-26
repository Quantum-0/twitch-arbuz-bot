"""Юнит-тесты списка кнопок под постом о начале стрима (services/stream_buttons.py)."""

import logging

import pytest

from services.stream_buttons import (
    BUTTON_TEXT_LIMIT,
    BUTTON_URL_LIMIT,
    DEFAULT_STREAM_BUTTONS,
    MAX_RAW_LENGTH,
    MAX_STREAM_BUTTONS,
    URL_SCHEMES,
    StreamButtonsError,
    build_stream_buttons,
    parse_stream_buttons,
    substitute_placeholders,
)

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
    ],
)
def test_invalid_line_reports_its_number(raw: str, message: str) -> None:
    with pytest.raises(StreamButtonsError) as caught:
        parse_stream_buttons(raw)
    assert message in str(caught.value)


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


def test_button_without_a_value_for_placeholder_is_skipped(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="services.stream_buttons")
    assert build_stream_buttons("Чат | https://t.me/{login}", {}) == []
    assert "нет значения для {login}" in caplog.records[0].getMessage()


def test_stored_list_that_no_longer_parses_falls_back_to_default(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="services.stream_buttons")
    assert built("Смотреть") == [("Смотреть", "https://twitch.tv/quantum075")]
    assert "кнопки по умолчанию" in caplog.records[0].getMessage()
