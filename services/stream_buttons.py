"""Кнопки-ссылки под постами о стриме: список ``Текст | ссылка``.

Список поста о начале — ``telegram_settings.stream_buttons``, сообщения об окончании —
``stream_offline_buttons``; формат и правила у них одни.

Чистые функции без I/O: разбор списка (проверка при сохранении и перед отправкой)
и подстановка плейсхолдеров. Поведение — ``docs/telegram.md``. Правила проверки
продублированы в панели (``static/js/panel-telegram.js``) для живой подсказки;
истина — здесь: API отвечает пользователю тем же текстом. Константы панели сверяются
с этим модулем тестом.

Значение колонки со списком:

- ``None`` — список по умолчанию (``DEFAULT_STREAM_BUTTONS`` / ``DEFAULT_STREAM_OFFLINE_BUTTONS``);
- ``""`` (или одни пробелы) — пост без кнопок;
- иначе — по кнопке в строке ``Текст | ссылка``; пустые строки пропускаются.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)

DEFAULT_STREAM_BUTTONS = "Смотреть | {link}"
# Кнопки под сообщением об окончании — отдельным сообщением или вместо поста о начале.
DEFAULT_STREAM_OFFLINE_BUTTONS = "Канал | {link}"
# twibot-tg кладёт все кнопки одной строкой клавиатуры — больше не влезет.
MAX_STREAM_BUTTONS = 8
# Лимиты Telegram. Длина — в UTF-16 кодовых единицах, как считает сам Telegram (эмодзи — две).
BUTTON_TEXT_LIMIT = 64
BUTTON_URL_LIMIT = 255
URL_SCHEMES = ("http://", "https://", "tg://")
# Плейсхолдеры — те же, что в шаблоне поста, плюс ``{login}``: ник латиницей, для ссылок
# (``{streamer}`` — отображаемое имя, в нём бывают пробелы).
STREAM_BUTTON_PLACEHOLDERS = ("streamer", "login", "title", "category", "link")
# Потолок длины самого поля: корректный список укладывается примерно в 2600 символов,
# всё сверх — не список, а мусор, который незачем разбирать по строкам.
MAX_RAW_LENGTH = 4096

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_LINK_PLACEHOLDER = "{link}"
# Строки делятся только по \r\n, \r, \n — как в панели; \v, \u2028 и т.п. остаются внутри строки.
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
# Срезка краёв строки — тот же набор, что trim() в JS (его \s включает BOM).
_EDGE_RE = re.compile(r"^[\s\ufeff]+|[\s\ufeff]+$")
# http(s)-ссылка — с непустым хостом, tg:// — с непустой целью: «https://» и голое «tg://»
# Telegram не примет, а одна такая кнопка роняет весь пост.
_HTTP_URL_RE = re.compile(r"^https?://[^\s/?#]+", re.IGNORECASE)
_TG_URL_RE = re.compile(r"^tg://[^\s/?#]", re.IGNORECASE)
# Категории Unicode символов, которых в кнопке быть не может. В тексте разрешены форматные (Cf):
# ZWJ/ZWNJ держат эмодзи-последовательности. В ссылке запрещены и они (BOM, невидимые пробелы),
# как и всё управляющее — PostgreSQL не хранит \x00, Telegram такие ссылки не принимает.
_FORBIDDEN_IN_TEXT = frozenset({"Cc", "Cs"})
_FORBIDDEN_IN_URL = frozenset({"Cc", "Cf", "Cs"})


class StreamButtonsError(ValueError):
    """Список не проходит проверку. ``message`` — текст для панели с номером строки."""


@dataclass(frozen=True)
class StreamButton:
    """Кнопка с подставленными значениями — в том виде, в каком уходит в Telegram."""

    text: str
    url: str


def _utf16_len(value: str) -> int:
    """Длина в UTF-16 кодовых единицах. Одиночный суррогат не роняет подсчёт."""
    return len(value.encode("utf-16-le", errors="replace")) // 2


def _trim(value: str) -> str:
    return _EDGE_RE.sub("", value)


def _has_forbidden(value: str, categories: frozenset[str]) -> bool:
    return any(unicodedata.category(char) in categories for char in value)


def _check_placeholders(number: int, *parts: str) -> None:
    names = [name for part in parts for name in _PLACEHOLDER_RE.findall(part)]
    unknown = next((name for name in names if name not in STREAM_BUTTON_PLACEHOLDERS), None)
    if unknown is not None:
        known = ", ".join(f"{{{name}}}" for name in STREAM_BUTTON_PLACEHOLDERS)
        raise StreamButtonsError(f"Строка {number}: неизвестный плейсхолдер {{{unknown}}} — доступны {known}")


def _check_text(number: int, text: str) -> None:
    if _utf16_len(text) > BUTTON_TEXT_LIMIT:
        raise StreamButtonsError(f"Строка {number}: текст кнопки длиннее {BUTTON_TEXT_LIMIT} символов")
    if _has_forbidden(text, _FORBIDDEN_IN_TEXT):
        raise StreamButtonsError(f"Строка {number}: в тексте кнопки есть управляющий символ")


def _check_url(number: int, url: str) -> None:
    """Ссылка — по её тексту до подстановки; ``{link}`` в начале заменяем адресом стрима."""
    if _utf16_len(url) > BUTTON_URL_LIMIT:
        raise StreamButtonsError(f"Строка {number}: ссылка длиннее {BUTTON_URL_LIMIT} символов")
    if _has_forbidden(url, _FORBIDDEN_IN_URL):
        raise StreamButtonsError(f"Строка {number}: в ссылке есть невидимый или управляющий символ")
    if any(char.isspace() for char in url):
        raise StreamButtonsError(f"Строка {number}: в ссылке не должно быть пробелов")
    scheme_probe = url.replace(_LINK_PLACEHOLDER, "https://twitch.tv", 1) if url.startswith(_LINK_PLACEHOLDER) else url
    if not scheme_probe.lower().startswith(URL_SCHEMES):
        raise StreamButtonsError(f"Строка {number}: ссылка должна начинаться с {' или '.join(URL_SCHEMES)}")
    if not _HTTP_URL_RE.match(scheme_probe) and not _TG_URL_RE.match(scheme_probe):
        scheme = scheme_probe.split("://", 1)[0] + "://"
        raise StreamButtonsError(f"Строка {number}: в ссылке не заполнен адрес после {scheme}")


def _parse_line(line: str, number: int) -> StreamButton:
    raw_text, separator, raw_url = line.partition("|")
    if not separator or "|" in raw_url:
        raise StreamButtonsError(f"Строка {number}: ожидается «Текст | ссылка»")
    text, url = _trim(raw_text), _trim(raw_url)
    if not text:
        raise StreamButtonsError(f"Строка {number}: не заполнен текст кнопки")
    if not url:
        raise StreamButtonsError(f"Строка {number}: не заполнена ссылка")
    _check_text(number, text)
    _check_url(number, url)
    _check_placeholders(number, text, url)
    return StreamButton(text=text, url=url)


def parse_stream_buttons(raw: str) -> list[StreamButton]:
    """Разобрать список и проверить всё, что проверяемо до подстановки.

    Пустой список (только пробелы) — без кнопок, это не ошибка. Ошибка —
    ``StreamButtonsError`` с номером строки, как её видит пользователь в поле.
    """
    if _utf16_len(raw) > MAX_RAW_LENGTH:
        raise StreamButtonsError(f"Список кнопок длиннее {MAX_RAW_LENGTH} символов")
    buttons: list[StreamButton] = []
    for number, source in enumerate(_LINE_BREAK_RE.split(raw), start=1):
        line = _trim(source)
        if not line:
            continue
        if len(buttons) >= MAX_STREAM_BUTTONS:
            raise StreamButtonsError(f"Строка {number}: кнопок не больше {MAX_STREAM_BUTTONS}")
        buttons.append(_parse_line(line, number))
    return buttons


def substitute_placeholders(value: str, values: Mapping[str, str]) -> str:
    """Заменить известные плейсхолдеры значениями; остальное оставить как есть.

    Не ``str.format`` (как в шаблонах текста): без доступа к атрибутам через плейсхолдер
    и без падения на одиночной «{». Плейсхолдер, для которого нет значения, остаётся
    как есть.
    """
    return _PLACEHOLDER_RE.sub(lambda match: values.get(match.group(1), match.group(0)), value)


def _text_reason(text: str) -> str | None:
    """Почему текст кнопки с подстановкой не годится для Telegram (None — годится)."""
    if not text:
        return "пустой текст"
    if _utf16_len(text) > BUTTON_TEXT_LIMIT:
        return f"текст длиннее {BUTTON_TEXT_LIMIT}"
    if _has_forbidden(text, _FORBIDDEN_IN_TEXT):
        return "в тексте управляющий символ"
    return None


def _url_reason(url: str) -> str | None:
    """Почему ссылка с подстановкой не годится для Telegram (None — годится). Правила — как в ``_check_url``."""
    if not url:
        return "пустая ссылка"
    if any(char.isspace() for char in url):
        return "в ссылке есть пробелы"
    if _has_forbidden(url, _FORBIDDEN_IN_URL):
        return "в ссылке невидимый символ"
    if _utf16_len(url) > BUTTON_URL_LIMIT:
        return f"ссылка длиннее {BUTTON_URL_LIMIT}"
    if not url.lower().startswith(URL_SCHEMES):
        return "ссылка не на http(s) или tg://"
    if not _HTTP_URL_RE.match(url) and not _TG_URL_RE.match(url):
        return "в ссылке не заполнен адрес"
    return None


def build_stream_buttons(
    raw: str | None, values: Mapping[str, str], *, default: str = DEFAULT_STREAM_BUTTONS
) -> list[StreamButton]:
    """Кнопки поста о начале стрима с подставленными значениями (``[]`` — без кнопок).

    ``default`` — список для ``None`` и для списка, что не проходит разбор (его больше
    не пропустило бы сохранение): заменяется кнопками по умолчанию — как шаблон текста
    на дефолтный. Кнопка, ставшая некорректной после подстановки (пробел или лишняя длина
    в значении плейсхолдера), пропускается с warning: одна плохая кнопка роняет весь пост
    в Telegram, поэтому пост уходит без неё.
    """
    if raw is None:
        raw = default
    if not raw.strip():
        return []
    try:
        parsed = parse_stream_buttons(raw)
    except StreamButtonsError as exc:
        logger.warning("stream_buttons не проходит проверку, отправляю кнопки по умолчанию: %s", exc)
        parsed = parse_stream_buttons(default)

    buttons: list[StreamButton] = []
    for button in parsed:
        missing = next((name for name in _PLACEHOLDER_RE.findall(button.text + button.url) if name not in values), None)
        if missing is not None:
            # Ссылку в лог не пишем: в ней бывает токен личного кабинета стримера.
            logger.warning(
                "Кнопка под постом о начале стрима пропущена (нет значения для {%s}): text=%r", missing, button.text
            )
            continue
        text = " ".join(substitute_placeholders(button.text, values).split())
        url = substitute_placeholders(button.url, values)
        reason = _text_reason(text) or _url_reason(url)
        if reason is not None:
            logger.warning("Кнопка под постом о начале стрима пропущена (%s): text=%r", reason, text)
            continue
        buttons.append(StreamButton(text=text, url=url))
    return buttons
