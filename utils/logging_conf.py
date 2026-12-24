"""Конфигурация логирования. Применяет её ``main.py`` (``logging.config.dictConfig``).

Здесь только словарь: ``dictConfig`` при импорте модуля — глобальный побочный эффект
(перетирает хендлеры посреди процесса, например в тестах).
"""

import os

# Уровень root-логгера. Прод-дефолт — INFO: root DEBUG заливал stdout
# пер-сообщными debug-строками (35 из 39 debug-точек кода). Для локальной
# отладки — env LOG_LEVEL=DEBUG.
_LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
if _LOG_LEVEL not in {"DEBUG", "INFO", "WARN", "WARNING", "ERROR", "CRITICAL"}:
    _LOG_LEVEL = "INFO"

LOGGING_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,  # сохраняем стандартные логгеры uvicorn
    "filters": {
        # trace_id текущего span'а в каждую запись: [trace=...] → поиск трейса в Jaeger
        "otel_trace": {"()": "utils.observability.OTelTraceFilter"},
    },
    "formatters": {
        "default": {
            "format": "[%(asctime)s] [%(levelname)s] [trace=%(trace_id)s] %(name)s: %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
        "uvicorn": {
            "format": "%(levelprefix)s %(message)s",
            "()": "uvicorn.logging.DefaultFormatter",
        },
    },
    "handlers": {
        "default": {
            "formatter": "default",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "filters": ["otel_trace"],
        },
        "uvicorn": {
            "formatter": "uvicorn",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
        },
    },
    "root": {  # корневой логгер
        "level": _LOG_LEVEL,
        "handlers": ["default"],
    },
    "loggers": {
        "uvicorn": {
            "handlers": ["uvicorn"],
            "level": "INFO",
            "propagate": False,
        },
        "uvicorn.error": {"level": "INFO", "propagate": True},
        "uvicorn.access": {
            "handlers": ["uvicorn"],
            "level": "INFO",
            "propagate": False,
        },
        "twitchAPI": {"level": "INFO", "propagate": False},
        "python_multipart.multipart": {"level": "WARN", "propagate": False},
        "asyncio": {"level": "WARN", "propagate": False},
        "urllib3.connectionpool": {"level": "WARN", "propagate": False},
        "httpcore.connection": {"level": "INFO", "propagate": False},
        "httpcore.http11": {"level": "INFO", "propagate": False},
        "websockets.client": {"level": "WARN", "propagate": False},
        "botocore": {"level": "WARN", "propagate": False},
        # CRITICAL, а не ERROR: sentry-sdk перехватывает логи через monkeypatch
        # logging.Logger.callHandlers, поэтому propagate=False не спасает от GlitchTip.
        # Экспортёры OTel шумят именно на ERROR («Failed to export traces to ...»).
        "opentelemetry.exporter.otlp.proto.grpc.exporter": {"level": "CRITICAL", "propagate": False},
        "aiobotocore.regions": {"level": "WARN", "propagate": False},
        "openai._base_client": {"level": "INFO", "propagate": False},
        # "twitch.bot": {"level": "DEBUG", "propagate": False},
        # twitch.chat.command_manager / twitch.chat.handlers.handlers и
        # routers.api.twitch_eventsub отдельной настройкой больше не нужны:
        # пер-сообщные (пер-вебхукные) INFO понижены до debug в коде, логгеры
        # наследуют root (INFO) — см. git-историю, если понадобится заглушить.
    },
}
