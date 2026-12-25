import logging.config
from collections.abc import MutableMapping
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import sentry_sdk
import uvicorn
from fastapi import FastAPI
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from opentelemetry import propagate, trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.propagators.b3 import B3MultiFormat
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_fastapi_instrumentator import Instrumentator as PrometheusInstrumentator
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from starlette import status
from starlette.datastructures import Headers
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp

from config import settings
from database.database import async_engine
from dependencies import lifespan as lifespan_dep
from exceptions import UserBannedError
from routers.routers import api_router, router_for_robots, user_router
from schemas.api import StatsType
from services.live_instrumentation import install_db_query_counter
from services.live_metrics import live_metrics
from utils.logging_conf import LOGGING_CONFIG
from utils.misc import scrub_sentry_event

# Настройка логирования — до первой записи (в т.ч. предупреждения ниже): единственное
# место, где применяется dictConfig (AGENTS.md, «Логирование»).
logging.config.dictConfig(LOGGING_CONFIG)

if settings.app.sentry_dsn:
    sentry_sdk.init(
        dsn=str(settings.app.sentry_dsn),
        integrations=[StarletteIntegration(), FastApiIntegration()],
        # Ключ Riot API не должен уходить в GlitchTip ни локальными переменными, ни телом запроса.
        before_send=scrub_sentry_event,
    )
else:
    logging.getLogger(__name__).warning("Sentry DSN is not defined!")


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with lifespan_dep(app):
        yield


app = FastAPI(lifespan=lifespan)

# OTEL
# ParentBased: дети sampled-родителя доезжают целиком, корни режутся по вероятности.
trace_provider = TracerProvider(sampler=ParentBased(TraceIdRatioBased(settings.app.otel_traces_sample_percent / 100)))
trace_processor = BatchSpanProcessor(OTLPSpanExporter(endpoint=str(settings.app.otel_endpoint)))
trace_provider.add_span_processor(trace_processor)
trace.set_tracer_provider(trace_provider)
tracer = trace.get_tracer(__name__)

propagate.set_global_textmap(
    CompositePropagator(
        [
            TraceContextTextMapPropagator(),  # Читает/пишет W3C (traceparent)
            B3MultiFormat(),  # Читает/пишет B3 (x-b3-traceid)
        ]
    )
)

FastAPIInstrumentor.instrument_app(
    app,
    excluded_urls="/sse/.*,/static.*",
)
if not HTTPXClientInstrumentor().is_instrumented_by_opentelemetry:
    HTTPXClientInstrumentor().instrument()

# Live-счётчик SQL-запросов для карты потоков /flowviz (метрика db_queries) —
# engine-level event на единственном engine приложения. Ставится здесь, а не в
# database/database.py: инфраструктурный слой не зависит от сервисного.
install_db_query_counter(async_engine.sync_engine)


@app.exception_handler(RequestValidationError)
async def sentry_request_validation_handler(request: Request, exc: RequestValidationError):
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("type", "request_validation_error")
        scope.set_extra("path", str(request.url))
        scope.set_extra("errors", exc.errors())
        try:
            body = await request.body()
            scope.set_extra("raw_body", body.decode("utf-8", errors="replace"))
        except Exception:
            logger.debug("Failed to read request body for Sentry scope", exc_info=True)
        sentry_sdk.capture_exception(exc)
    return await request_validation_exception_handler(request, exc)


PrometheusInstrumentator().instrument(app).expose(app)
# app.add_middleware(
#     CORSMiddleware,
#     # Разрешаем все поддомены Twitch через регулярное выражение
#     allow_origin_regex=r"https://.*\.ext-twitch\.tv",
#     # Если хотите временно разрешить вообще всё для теста,
#     # закомментируйте строку выше и раскомментируйте строку ниже:
#     # allow_origins=["*"],
#     allow_credentials=True,
#     allow_methods=["GET", "POST", "OPTIONS"],
#     allow_headers=["Content-Type", "Authorization"],
# )

SESSION_COOKIE_NAME = "session"

app.add_middleware(
    SessionMiddleware,
    secret_key=settings.app.middleware_secret_key.get_secret_value(),
    session_cookie=SESSION_COOKIE_NAME,
    # HttpOnly ставит сама Starlette; SameSite=Lax — явно, Secure — по конфигу
    # (SESSION_COOKIE_HTTPS_ONLY, на проде true).
    https_only=settings.app.session_cookie_https_only,
    same_site="lax",
)


# Вторая линия CSRF-защиты после SameSite=Lax: изменяющий запрос (POST/PUT/PATCH/
# DELETE) с cookie сессии, пришедший с чужого сайта, получает 403. Держит запросы
# «та же site, чужой origin» (другой поддомен) и старые браузеры, которые шлют Origin,
# но не Sec-Fetch-Site. Запрос без обоих признаков проходит: такие браузеры
# современный веб не выпускает, а старым SameSite=Lax уже не отдаёт cookie на
# межсайтовый POST. Чужой сайт — Sec-Fetch-Site: cross-site либо Origin, чей хост
# не совпадает с Host запроса. X-Forwarded-Host намеренно не учитывается:
# nginx-proxy-manager его не ставит (передаёт только Host), прийти он может лишь
# от клиента. Запросы без cookie сессии не затрагиваются: оверлеи OBS и док-панели
# (секрет в заголовке), вебхуки Twitch, расширение Twitch, curl с ключом. Чистый
# ASGI-middleware (как ESModulesNoCacheMiddleware): без задач на запрос — иначе
# тест чистоты event-loop (TestBackgroundTaskNoLeak) ловит зависшие корутины.
class SessionCrossSiteGuardMiddleware:
    _UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: MutableMapping[str, Any], receive, send) -> None:  # type: ignore[no-untyped-def]
        if scope["type"] == "http" and self._is_cross_site(scope):
            response = JSONResponse({"detail": "Cross-site request rejected"}, status_code=status.HTTP_403_FORBIDDEN)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @classmethod
    def _is_cross_site(cls, scope: MutableMapping[str, Any]) -> bool:
        if str(scope.get("method", "")).upper() not in cls._UNSAFE_METHODS:
            return False
        headers = Headers(scope=scope)
        if not cls._has_session_cookie(headers):
            return False
        if headers.get("sec-fetch-site", "").lower() == "cross-site":
            return True
        origin = headers.get("origin")
        if origin is None:
            return False
        return urlsplit(origin).netloc.lower() != headers.get("host", "").lower()

    @staticmethod
    def _has_session_cookie(headers: Headers) -> bool:
        return any(part.strip().startswith(f"{SESSION_COOKIE_NAME}=") for part in headers.get("cookie", "").split(";"))


app.add_middleware(SessionCrossSiteGuardMiddleware)
app.include_router(router=api_router)
app.include_router(router=user_router)
app.include_router(router=router_for_robots)
app.mount("/static", StaticFiles(directory="static"), name="static")


# ES-модули (static/js/ui/*, panel-telegram.js) импортируют друг друга по
# относительным путям — cache-busting «?v=» из static_url до них не доходит.
# Отдаём их с no-cache: браузер каждый раз ре-валидирует (ETag/304), поэтому
# после деплоя не склеивается связка «новый вход + старые модули из кэша».
# Чистый ASGI-middleware (не BaseHTTPMiddleware): не порождает задачи на
# каждый запрос — иначе тест чистоты event-loop (TestBackgroundTaskNoLeak)
# ловит зависшие корутины.
class ESModulesNoCacheMiddleware:
    _NO_CACHE_PREFIX = "/static/js/ui/"
    _NO_CACHE_PATHS = ("/static/js/panel.js", "/static/js/panel-telegram.js")

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: MutableMapping[str, Any], receive, send) -> None:  # type: ignore[no-untyped-def]
        if scope["type"] != "http" or not self._is_no_cache(str(scope.get("path", ""))):
            await self.app(scope, receive, send)
            return

        async def send_with_no_cache(message) -> None:  # type: ignore[no-untyped-def]
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                headers.append((b"cache-control", b"no-cache"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_no_cache)

    @classmethod
    def _is_no_cache(cls, path: str) -> bool:
        return path.startswith(cls._NO_CACHE_PREFIX) or path in cls._NO_CACHE_PATHS


app.add_middleware(ESModulesNoCacheMiddleware)


# Live-счётчик входящих HTTP-запросов для карты потоков /flowviz (метрика
# http_requests, subtype — первый сегмент пути). Чистый ASGI-middleware по
# образцу ESModulesNoCacheMiddleware: без задач на запрос; инкремент —
# дешёвый dict-бамп live-реестра. /static и /metrics исключены (шум).
class HttpRequestCounterMiddleware:
    _SKIP_PREFIXES = ("/static", "/metrics")

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: MutableMapping[str, Any], receive, send) -> None:  # type: ignore[no-untyped-def]
        if scope["type"] == "http":
            path = str(scope.get("path", ""))
            if not path.startswith(self._SKIP_PREFIXES):
                segment = (path.strip("/") or "root").split("/")[0][:24]
                live_metrics().bump(StatsType.HTTP_REQUESTS, segment)
        await self.app(scope, receive, send)


app.add_middleware(HttpRequestCounterMiddleware)

# Разрешаем Твичу встраивать этот iframe
# (Используем те же домены, что Твич просит в своей политике)
# @app.middleware("http")
# async def add_security_headers_for_twitch(request: Request, call_next):
#     response: Response = await call_next(request)
#
#     twitch_domains = (
#         "https://supervisor.ext-twitch.tv "
#         "https://twitch.tv "
#         "https://*.twitch.tv "
#         "https://*.twitch.tech"
#     )
#
#     response.headers["Content-Security-Policy"] = f"frame-ancestors 'self' {twitch_domains};"
#
#     if "X-Frame-Options" in response.headers:
#         del response.headers["X-Frame-Options"]
#
#     return response

logger = logging.getLogger(__name__)


@app.exception_handler(UserBannedError)
async def user_banned_handler(request: Request, exc: UserBannedError):  # noqa: ARG001
    """Забаненный стример (global-бан с фичей site): любой HTML-URL → /banned, API → 403."""
    if request.url.path.startswith("/api"):
        return JSONResponse(content={"detail": "Access denied: user is banned"}, status_code=403)
    return RedirectResponse(url="/banned", status_code=status.HTTP_303_SEE_OTHER)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):  # noqa: ARG001
    """Необработанное исключение: для /api/user — JSON (панель показывает title/message),
    для остальных адресов — страница 500.

    Код ответа всегда 500, текст исключения наружу не отдаём. В GlitchTip ошибка
    попадает не здесь: Starlette перевыбрасывает исключение уже после обработчика,
    и его ловит Sentry-интеграция — явный capture_exception не нужен
    (tests/unit/test_error_handling.py).
    """
    if "/api/user" in request.url.path:
        return JSONResponse(
            content={
                "title": "Простите, но всё сломалося",
                "message": "Создатель сервиса дурачок и не обработал ошибку. Подробности у него в логах — чинит.",
            },
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    return FileResponse("static/500.html", status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",  # noqa: S104
        port=8000,
        log_level="debug",
        reload=False,
        # ssl_keyfile="./localhost+2-key.pem",
        # ssl_certfile="./localhost+2.pem"
    )
