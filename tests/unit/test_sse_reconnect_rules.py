# ruff: noqa: S101

"""EventSource на страницах оверлеев создаёт только модуль реконнекта (TWI-46).

После HTTP-ошибки (502 от прокси, пока сервис перезапускается) браузер закрывает
EventSource насовсем — оверлей в OBS замолкает до перезагрузки источника, а награды
возвращают баллы. Соединение создают через static/js/sse-reconnect.js
(docs/overlays.md, «SSE-инфраструктура»).

Проверка — по тексту: обращение к конструктору через глобал (`new window.EventSource(`)
ловится, запись конструктора в переменную (`const ES = EventSource; new ES(…)`) — нет."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRONT_SOURCES = (ROOT / "templates", ROOT / "static")
FRONT_SUFFIXES = {".html", ".js"}

EVENTSOURCE_CONSTRUCTOR = re.compile(r"new\s+(?:(?:window|globalThis|self)\s*\.\s*)?EventSource\s*\(")

# Где EventSource создаётся напрямую, минуя sse-reconnect.js. Новое имя — только
# вместе с причиной.
OWN_RECONNECT = {
    "static/js/sse-reconnect.js",  # сам модуль
    "static/js/water.js",  # своя копия пересоздания соединения (tests/front/test_water_overlay.py)
    "static/js/heat-ws.js",  # свой реконнект с фолбэком на WebSocket
    "static/js/chat-listener.js",  # свой реконнект с фолбэком на IRC
}
KNOWN_GAPS = {
    # После переката сервера не переподключается; сознательно вне рамок TWI-46.
    "templates/docks/slovotron.html",
}


def _files_creating_eventsource() -> set[str]:
    return {
        path.relative_to(ROOT).as_posix()
        for source_dir in FRONT_SOURCES
        for path in sorted(source_dir.rglob("*"))
        if path.suffix in FRONT_SUFFIXES and EVENTSOURCE_CONSTRUCTOR.search(path.read_text(encoding="utf-8"))
    }


def test_eventsource_is_created_only_by_the_reconnect_module() -> None:
    offenders = _files_creating_eventsource() - OWN_RECONNECT - KNOWN_GAPS

    assert offenders == set(), "EventSource — только через connectEventSource (static/js/sse-reconnect.js)"


def test_exception_lists_have_no_stale_entries() -> None:
    """Файл из списка исключений либо всё ещё создаёт EventSource сам, либо его
    перевели на модуль — тогда имя убирают из списка."""
    stale = (OWN_RECONNECT | KNOWN_GAPS) - _files_creating_eventsource()

    assert stale == set(), "устаревшие исключения — уберите из списков"


def test_constructor_is_spotted_through_global_objects() -> None:
    """Защиту не обходят `new window.EventSource(…)` и прочие обращения к конструктору
    через глобал; упоминания без конструктора не считаются."""
    for source in (
        "new EventSource(url)",
        "new window.EventSource(url)",
        "new globalThis.EventSource(url)",
        "new self.EventSource (url)",
    ):
        assert EVENTSOURCE_CONSTRUCTOR.search(source), source

    assert not EVENTSOURCE_CONSTRUCTOR.search("EventSource.OPEN")
    assert not EVENTSOURCE_CONSTRUCTOR.search("window.EventSource.prototype")
