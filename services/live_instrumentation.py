"""Инструментация сторонних клиентов для live-метрик карты потоков ``/flowviz``.

Клей между third-party библиотеками и листовым реестром ``services.live_metrics``:
знает имена метрик (``StatsType``) и документированные точки расширения самих
библиотек. Присваиваний атрибутам чужих классов здесь нет — только механизмы,
которые переживают обновление зависимостей и не зависят от порядка инструментации
(сторож: ``tests/unit/test_no_monkey_patching.py``):

* httpx — ``event_hooks`` клиента: все прямые запросы к Twitch создаются через
  :func:`twitch_http_client`;
* SQLAlchemy — engine-level event на единственном engine приложения
  (:func:`install_db_query_counter`, ставится в ``main.py``);
* twitchAPI — публичного шва у библиотеки нет, счётчик живёт в подклассе клиента
  :class:`CountingTwitch`.

Двойного счёта между httpx и twitchAPI нет: twitchAPI ходит через aiohttp.
"""

import logging
from typing import Any

import httpx
from sqlalchemy import Engine, event
from twitchAPI.twitch import Twitch

from schemas.api import StatsType
from services.live_metrics import live_metrics

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# httpx: прямые запросы к Twitch
# ----------------------------------------------------------------------

# Хосты Twitch → подтип метрики twitch_api_calls.
_TWITCH_HOST_SUBTYPE: dict[str, str] = {
    "api.twitch.tv": "helix",
    "id.twitch.tv": "oauth",
}


async def _count_twitch_request(request: httpx.Request) -> None:
    """event-hook ``request``: один вызов на каждый отправленный клиентом запрос."""
    subtype = _TWITCH_HOST_SUBTYPE.get(request.url.host)
    if subtype is not None:
        live_metrics().bump(StatsType.TWITCH_API_CALLS, subtype)


def twitch_http_client(**kwargs: Any) -> httpx.AsyncClient:
    """``httpx.AsyncClient`` для прямых запросов к Twitch — со счётчиком ``twitch_api_calls``.

    Единственный способ создать httpx-клиент к хостам Twitch: hook вызывается внутри
    ``send()`` самого httpx, поэтому счётчик не зависит от того, обёрнут ли ``send``
    OTel-инструментацией, и не трогает чужой класс. Считаются только хосты из
    ``_TWITCH_HOST_SUBTYPE``. Остальные аргументы — как у ``httpx.AsyncClient``
    (``event_hooks`` передавать нельзя: hook счётчика один на клиента).
    """
    return httpx.AsyncClient(event_hooks={"request": [_count_twitch_request]}, **kwargs)


# ----------------------------------------------------------------------
# SQLAlchemy: счётчик SQL-запросов
# ----------------------------------------------------------------------


def _count_db_query(
    conn: Any,  # noqa: ARG001
    cursor: Any,  # noqa: ARG001
    statement: str,
    parameters: Any,  # noqa: ARG001
    context: Any,  # noqa: ARG001
    executemany: bool,  # noqa: ARG001
) -> None:
    verb = statement.strip().split(None, 1)[0].upper()[:24] if statement else "OTHER"
    live_metrics().bump(StatsType.DB_QUERIES, verb)


def install_db_query_counter(sync_engine: Engine) -> None:
    """Повесить счётчик SQL-запросов (``db_queries``) на engine приложения. Идемпотентен.

    ``before_cursor_execute`` ловит 100 % SQL приложения (все сессии идут через
    один ``async_engine``). Колбэк синхронный — работает в greenlet-контексте
    SQLAlchemy async, поэтому инкрементит только live-реестр (никаких
    ``create_task``). SQL jobstore'а APScheduler ходит через собственный
    sync-engine и сюда не попадает (осознанно — служебный шум).
    """
    if event.contains(sync_engine, "before_cursor_execute", _count_db_query):
        return
    event.listen(sync_engine, "before_cursor_execute", _count_db_query)


# ----------------------------------------------------------------------
# twitchAPI: вызовы Helix через библиотеку
# ----------------------------------------------------------------------


class CountingTwitch(Twitch):
    """twitchAPI-клиент с live-счётчиком вызовов Helix (``twitch_api_calls``, subtype ``helix``).

    twitchAPI не ведёт счётчиков и не даёт публичной точки, через которую проходят
    запросы: сессию ``aiohttp`` он создаёт сам. Единственная воронка — приватный
    ``_api_request``; здесь он переопределён в подклассе, а не подменён на экземпляре:
    счётчик есть у каждого клиента, включая пересозданные и user-token'ые.

    Сигнатура не дублируется (``*args``/``**kwargs``) — смена параметров при апгрейде
    библиотеки ничего не ломает. Если метод переименуют, переопределение тихо
    перестанет вызываться: об этом предупреждает проверка при импорте модуля, а
    контракт с библиотекой закреплён тестом на реальном пути вызова
    (``tests/unit/test_live_instrumentation.py``).
    """

    async def _api_request(self, *args: Any, **kwargs: Any) -> Any:
        live_metrics().bump(StatsType.TWITCH_API_CALLS, "helix")
        return await super()._api_request(*args, **kwargs)  # noqa: SLF001


# Контракт с twitchAPI держится на приватном имени. Метод пропал — счётчик
# перестаёт считаться сам по себе; предупреждаем, ничего не ломая.
if not hasattr(Twitch, "_api_request"):
    logger.warning("twitchAPI Twitch has no _api_request: twitch_api_calls does not count twitchAPI calls")
