"""Хелперы observability: фоновые задачи без потери ошибок, анти-шторм логов.

Ключевая проблема «голого» ``asyncio.create_task`` в fire-and-forget-коде:
если задача падает и её исключение никто не забирает, оно всплывает только
на GC («Task exception was never retrieved») — без контекста и с задержкой.
``spawn_logged_task`` логирует падение сразу с трейсбеком
(error → GlitchTip через дефолтную LoggingIntegration sentry-sdk).

``error_throttled`` защищает от лог-штормов при повторяющихся ошибках одного
источника (Redis недоступен и т.п.): error не чаще раза в период, повторы — debug.
"""

import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import Any, TypeVar

from opentelemetry import trace

logger = logging.getLogger(__name__)

T = TypeVar("T")


def spawn_logged_task(coro: Coroutine[Any, Any, T], name: str | None = None) -> asyncio.Task[T]:
    """``asyncio.create_task`` для fire-and-forget: падение задачи логируется сразу.

    Не заменяет try/except внутри самой корутины (нет ретраев и т.п.) —
    гарантирует только видимость ошибки в логах/GlitchTip.
    """
    task = asyncio.create_task(coro, name=name)
    task.add_done_callback(_log_task_exception)
    return task


def _log_task_exception(fut: asyncio.Future[Any]) -> None:
    if fut.cancelled():
        return
    exc = fut.exception()
    if exc is not None:
        name = fut.get_name() if isinstance(fut, asyncio.Task) else repr(fut)
        logger.error("Background task `%s` crashed", name, exc_info=exc)


def asyncio_exception_handler(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:  # noqa: ARG001
    """Обработчик непойманных ошибок asyncio-loop (``loop.set_exception_handler``).

    Страховка для ``create_task``-вызовов вне ``spawn_logged_task``: логируем
    сразу с трейсбеком вместо отложенного безликого сообщения на GC.
    """
    exc = context.get("exception")
    message = context.get("message") or "unhandled exception in asyncio"
    if exc is not None:
        logger.error("Unhandled asyncio exception: %s", message, exc_info=exc)
    else:
        logger.error("Unhandled asyncio exception: %s | context=%r", message, context)


def setup_asyncio_exception_handler() -> None:
    """Установить обработчик ошибок текущего loop'а (вызывается один раз в lifespan)."""
    asyncio.get_running_loop().set_exception_handler(asyncio_exception_handler)


# ----------------------------------------------------------------------
# Анти-шторм error-логов
# ----------------------------------------------------------------------

_throttle_last: dict[str, float] = {}


def should_log(key: str, period: float = 30.0) -> bool:
    """True не чаще одного раза в ``period`` секунд по ключу (монотонное время)."""
    now = time.monotonic()
    last = _throttle_last.get(key)
    if last is not None and now - last < period:
        return False
    _throttle_last[key] = now
    return True


def error_throttled(loggr: logging.Logger, key: str, msg: str, *args: Any, period: float = 30.0) -> None:
    """Error с трейсбеком не чаще раза в ``period`` по ключу; повторы — debug.

    Для повторяющихся ошибок одного источника (Redis недоступен и т.п.):
    без троттлинга каждый вызов пишет error+traceback (а Redis-оперы зовутся
    на каждое сообщение чата) — заливает stdout и GlitchTip.
    """
    if should_log(key, period):
        loggr.error(msg, *args, exc_info=True)
    else:
        loggr.debug(msg, *args, exc_info=True)


# ----------------------------------------------------------------------
# Связь логов с трейсами (Jaeger)
# ----------------------------------------------------------------------


class OTelTraceFilter(logging.Filter):
    """Инжектит ``trace_id`` текущего span'а в запись лога.

    Ставится фильтром на default-хендлер в ``utils/logging_conf.py``; формат
    ``[trace=%(trace_id)s]`` позволяет из строки лога найти трейс в Jaeger.
    Без активного span'а пишет ``-``.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        context = trace.get_current_span().get_span_context()
        record.trace_id = f"{context.trace_id:032x}" if context.is_valid else "-"  # type: ignore[attr-defined]
        return True
