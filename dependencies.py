import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from config import settings
from container_runtime import get_container, set_container
from database.database import async_engine
from schemas.api import StatsType
from utils.enums import MQTTTopic
from utils.observability import setup_asyncio_exception_handler

if TYPE_CHECKING:
    from fastapi import FastAPI


async def get_db() -> AsyncGenerator:
    session_factory = get_container().db_session_factory()
    async with session_factory() as session:
        yield session


async def _startup_services(twitch, chat_bot, ai, tts_service, stickers_processor) -> None:
    await twitch.startup()
    await chat_bot.startup(twitch)
    await ai.startup()
    await tts_service.startup()
    await stickers_processor.start()
    if settings.app.update_bot_channels_on_startup:
        await chat_bot.update_bot_channels()


def _subscribe_mqtt_routes(mqtt, chat_bot, eventsub, slovotron) -> None:
    if not settings.app.direct_handle_messages:
        mqtt.subscribe(MQTTTopic.CHAT_MESSAGES, chat_bot.on_message)

    if not settings.app.direct_sending_messages:
        # Режим отправки сообщений через брокер не реализован.
        raise NotImplementedError

    if not settings.app.direct_handle_rewards:
        mqtt.subscribe(MQTTTopic.REWARD_REDEMPTIONS, eventsub.handle_reward_redemption)

    mqtt.subscribe(MQTTTopic.SLOVOTRON, slovotron.handle_webhook)


def _subscribe_telegram_mqtt(mqtt, db_session_factory, cache) -> None:
    # Telegram chat_connected — от TG-микросервиса при добавлении бота в чат.
    from services.telegram_integration import (
        handle_chat_connected,
        handle_chat_disconnected,
        handle_telegram_result,
    )

    async def _on_chat_connected(payload: dict) -> None:
        await handle_chat_connected(payload, db_session_factory())

    mqtt.subscribe(MQTTTopic.TELEGRAM_CHAT_CONNECTED, _on_chat_connected)

    async def _on_chat_disconnected(payload: dict) -> None:
        await handle_chat_disconnected(payload, db_session_factory())

    mqtt.subscribe(MQTTTopic.TELEGRAM_CHAT_DISCONNECTED, _on_chat_disconnected)

    async def _on_telegram_result(payload: dict) -> None:
        # Cache — для состояния тестовых событий панели; остальным результатам не нужен.
        await handle_telegram_result(payload, db_session_factory(), cache)

    mqtt.subscribe(MQTTTopic.TELEGRAM_RESULT, _on_telegram_result)


def _register_scheduler_jobs(
    scheduler,
    *,
    container,
    twitch,
    memealerts_auth,
    twitch_token_service,
    clips_poller,
    statistics,
    server_metrics,
    sse_manager,
    cache,
) -> None:
    from services.telegram_integration import reconcile_stream_subscriptions

    scheduler.add_job(
        memealerts_auth.run_periodic_update,
        trigger="cron",
        hour="*/3",
        minute="0",
        second="0",
        id="update_memealerts_tokens",
        replace_existing=True,
    )
    scheduler.add_job(
        twitch_token_service.run_periodic_update,
        trigger="cron",
        hour="*/6",
        minute="45",
        second="0",
        id="update_twitch_tokens",
        replace_existing=True,
    )
    # Пуллинг новых клипов Twitch → Telegram (раз в 5 минут).
    scheduler.add_job(
        clips_poller.run_periodic_poll,
        trigger="cron",
        minute="*/5",
        second="30",
        id="poll_clips",
        replace_existing=True,
    )
    # Сверка EventSub-подписок stream.online/offline (раз в час).
    # Если подписки слетели — пытается пересоздать; при неудаче снимает галочку
    # «уведомления о стриме» в панели управления.
    scheduler.add_job(
        reconcile_stream_subscriptions,
        args=[container.db_session_factory()],
        trigger="cron",
        minute="15",
        second="0",
        id="reconcile_stream_subs",
        replace_existing=True,
    )
    # Дамп 10-минутных бакетов статистики из Redis в БД.
    scheduler.add_job(
        statistics.flush_to_db,
        trigger="cron",
        minute="*/10",
        second="0",
        id="flush_statistics",
        replace_existing=True,
    )
    # Суточная очистка статистики старше RETENTION_DAYS (~3 месяца).
    scheduler.add_job(
        statistics.cleanup_old_data,
        trigger="cron",
        hour="4",
        minute="0",
        second="0",
        id="cleanup_old_statistics",
        replace_existing=True,
    )
    # ── Мониторинг хоста (страница «Сервер») ──
    # Тик раз в 5 минут: сэмпл нагрузки хоста (через ro-маунты) → Redis-буфер.
    # second=45 — чтобы разнести с другими пятиминутными джобами (clips: 30).
    scheduler.add_job(
        server_metrics.tick,
        trigger="cron",
        minute="*/5",
        second="45",
        id="server_metrics_tick",
        replace_existing=True,
    )
    # Агрегация буфера закрытых 6-часовых окон в таблицу server_metrics.
    scheduler.add_job(
        server_metrics.flush_to_db,
        trigger="cron",
        hour="*/6",
        minute="1",
        second="0",
        id="server_metrics_flush",
        replace_existing=True,
    )
    # Суточная очистка метрик хоста (ретеншен 30 дней; minute=10 — после statistics).
    scheduler.add_job(
        server_metrics.cleanup_old_data,
        trigger="cron",
        hour="4",
        minute="10",
        second="0",
        id="cleanup_server_metrics",
        replace_existing=True,
    )

    # Ежеминутный snapshot активных SSE-подключений (gauge-метрика).
    # Раз в минуту берём мгновенное состояние из SSEManager и перезаписываем
    # значение в Redis-хэше текущего бакета (через set_gauge, не инкремент).
    # При следующем flush_to_db это значение попадёт в БД как последнее
    # наблюдаемое в рамках бакета.
    async def snapshot_sse_job() -> None:
        try:
            values = await sse_manager.snapshot()
            statistics.set_gauge(StatsType.SSE_CONNECTIONS, values)
        except Exception:
            logging.getLogger(__name__).error("snapshot_sse_job failed", exc_info=True)

    scheduler.add_job(
        snapshot_sse_job,
        trigger="cron",
        minute="*",
        second="0",
        id="snapshot_sse",
        replace_existing=True,
    )

    # Перенос live-счётчиков (/flowviz: SQL/Redis/SSE/Twitch API) в обычную
    # статистику каждые 10 с — они попадают в Redis-бакеты и графики /stats.
    from services.live_metrics import flush_live_metrics

    async def flush_live_metrics_job() -> None:
        try:
            await flush_live_metrics(statistics)
        except Exception:
            logging.getLogger(__name__).error("flush_live_metrics failed", exc_info=True)

    scheduler.add_job(
        flush_live_metrics_job,
        trigger="cron",
        second="*/10",
        id="flush_live_metrics",
        replace_existing=True,
    )

    # Опрос серверной статистики PostgreSQL (pg_stat_database, только текущая
    # база): дельты кумулятивных счётчиков → метрика pg_io на /stats.
    # Сэмпл в середине бакета (minute=5-59/10): одна дельта на 10-минутный
    # бакет; second=15 — разнести с flush_statistics (second=0).
    from services.pg_stats import poll_pg_io

    async def poll_pg_io_job() -> None:
        try:
            await poll_pg_io(statistics, container.db_session_factory(), container.redis())
        except Exception:
            logging.getLogger(__name__).error("poll_pg_io failed", exc_info=True)

    scheduler.add_job(
        poll_pg_io_job,
        trigger="cron",
        minute="5-59/10",
        second="15",
        id="poll_pg_io",
        replace_existing=True,
    )

    # Cleanup overlay-managed EventSub подписок (раз в 3 минуты).
    # Если heartbeat истёк и нет SSE-клиентов — отписываемся.
    from services.overlay_eventsub_cleanup import cleanup_overlay_eventsub

    async def cleanup_overlay_eventsub_job() -> None:
        try:
            await cleanup_overlay_eventsub(twitch, sse_manager, cache, container.db_session_factory())
        except Exception:
            logging.getLogger(__name__).error("cleanup_overlay_eventsub_job failed", exc_info=True)

    scheduler.add_job(
        cleanup_overlay_eventsub_job,
        trigger="cron",
        minute="*/3",
        second="0",
        id="cleanup_overlay_eventsub",
        replace_existing=True,
    )

    _register_reward_eventsub_jobs(scheduler, twitch, sse_manager, cache)


def _register_reward_eventsub_jobs(scheduler, twitch, sse_manager, cache) -> None:
    """Подписка EventSub «на все награды» для SSE-канала reward (docs/overlays.md).
    Создание и продление — в routers/sse.py, здесь только уборка и сверка."""
    from services import reward_eventsub

    # Каждую минуту снимаем подписку каналам без живого оверлея, чтобы она не
    # висела на Twitch после закрытия страницы.
    async def cleanup_reward_eventsub_job() -> None:
        try:
            await reward_eventsub.cleanup_idle(cache, twitch, sse_manager)
        except Exception:
            logging.getLogger(__name__).error("cleanup_reward_eventsub_job failed", exc_info=True)

    scheduler.add_job(
        cleanup_reward_eventsub_job,
        trigger="cron",
        minute="*",
        second="20",
        id="cleanup_reward_eventsub",
        replace_existing=True,
    )

    # Раз в час — сверка с самим Twitch: снимает осиротевшие подписки, о которых
    # Redis уже не знает (данные потеряны, пока оверлей был закрыт).
    async def reconcile_reward_eventsub_job() -> None:
        try:
            await reward_eventsub.reconcile(cache, twitch, sse_manager)
        except Exception:
            logging.getLogger(__name__).error("reconcile_reward_eventsub_job failed", exc_info=True)

    scheduler.add_job(
        reconcile_reward_eventsub_job,
        trigger="cron",
        minute="40",
        second="0",
        id="reconcile_reward_eventsub",
        replace_existing=True,
    )


@asynccontextmanager
async def lifespan(app: "FastAPI | None" = None):
    # Ошибки необработанных фоновых задач — сразу в лог/GlitchTip,
    # а не безликим «Task exception was never retrieved» на GC.
    setup_asyncio_exception_handler()

    from container import Container

    container = Container()
    set_container(container)
    container.wire()

    # Fail-fast: пингуем Redis-клиент и включаем keyspace-events
    # ('Egx' — ловим и DEL, и TTL-истечения; настройка серверная, применяется один раз).
    redis = container.redis()
    await redis.config_set("notify-keyspace-events", "Egx")
    await redis.ping()

    twitch = container.twitch()
    chat_bot = container.chat_bot()
    ai = container.ai()
    mqtt = container.mqtt()
    slovotron = container.slovotron()
    state_manager = container.state_manager()
    cache = container.cache()
    statistics = container.statistics()
    server_metrics = container.server_metrics()
    sse_manager = container.sse_manager()
    scheduler = container.scheduler()
    memealerts_auth = container.memealerts_auth()
    twitch_token_service = container.twitch_token_service()
    clips_poller = container.clips_poller()
    stickers_processor = container.stickers_processor()
    tts_service = container.tts_service()

    # Отметки «подписка на все награды есть» могли устареть за время простоя
    # (Twitch отзывает подписки при сбоях доставки): переподключения оверлеев
    # должны свериться с Twitch заново (services/reward_eventsub.py).
    from services import reward_eventsub

    await reward_eventsub.reset_markers(cache)

    await _startup_services(twitch, chat_bot, ai, tts_service, stickers_processor)

    eventsub = container.eventsub_dispatcher()

    _subscribe_mqtt_routes(mqtt, chat_bot, eventsub, slovotron)
    _subscribe_telegram_mqtt(mqtt, container.db_session_factory, cache)

    if app is not None:
        app.container = container  # type: ignore[attr-defined]

    _register_scheduler_jobs(
        scheduler,
        container=container,
        twitch=twitch,
        memealerts_auth=memealerts_auth,
        twitch_token_service=twitch_token_service,
        clips_poller=clips_poller,
        statistics=statistics,
        server_metrics=server_metrics,
        sse_manager=sse_manager,
        cache=cache,
    )
    scheduler.start()
    logging.getLogger(__name__).info("Планировщик запущен")

    async with mqtt.lifespan(), state_manager.lifespan():
        yield

    scheduler.shutdown()
    logging.getLogger(__name__).info("Планировщик остановлен")

    # Подписки EventSub «на все награды» держали открытые оверлеи — вместе с сервисом рвутся
    # и их SSE-соединения; снимаем подписки, чтобы они не висели на Twitch всё время простоя.
    try:
        await asyncio.wait_for(
            reward_eventsub.shutdown_cleanup(cache, twitch), timeout=reward_eventsub.SHUTDOWN_BUDGET_S
        )
    except Exception:
        logging.getLogger(__name__).warning("reward_eventsub: подписки не сняты при остановке", exc_info=True)

    await twitch.close()  # общий httpx-клиент прямых запросов к Helix
    await tts_service.shutdown()
    await stickers_processor.stop()
    await async_engine.dispose()
    await redis.aclose()
    container.unwire()
    set_container(None)
