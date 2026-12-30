# Архитектура сервиса

> Справочник по устройству приложения. При изменении архитектуры (новые компоненты,
> джобы, потоки данных) — обнови этот файл в том же коммите.

## Компоненты

- **Приложение** (этот репозиторий) — FastAPI, однопроцессный uvicorn (без `--workers`;
  иначе live-метрики `/flowviz` станут per-worker).
- **PostgreSQL** — asyncpg + SQLAlchemy 2.x async, миграции Alembic.
- **Redis** — универсальный кэш (`services.cache.Cache`, префикс `cache:`), стейт
  чат-бота (`services.redis_state_manager.RedisStateManager`, ключи `sm:*`), бакеты
  статистики (`statistics:bucket:*`), кулдауны/дедупы. Один клиент (`decode_responses=True`).
  Какие ключи для чего и сколько живут, сброс по группам из `/admin` — `docs/redis.md`.
- **MQTT/EMQX** (`services.mqtt.MQTTClient`, aiomqtt) — шина для внешних потребителей:
  сервис публикует в `twibot/twitch/*` копии входящих событий EventSub, вебхук
  словотрона маршрутизируется через `slovotron/*`, через `telegram/*` идёт общение
  с TG-микросервисом (единственная точка этого контракта — шлюз
  `services.telegram_gateway.TelegramGateway`). Собственные публикации обратно не приходят (`noLocal=True`),
  поэтому Twitch-события обрабатываются напрямую, без круга через брокера.
- **twibot-tg** (соседний репозиторий `../twibot-tg`, aiogram 3, сервер vds-ams) —
  единственный, кто ходит в Telegram Bot API; прямой доступ к Telegram из этого
  сервиса отсутствует.
- **S3** (`services.s3.FileStorage`, aioboto3) — файлы стикеров, референсов и своих картинок
  оверлея «Звёздочка» (`services.overlay_images`), раздача через `/files/{dir}/{file_id}`.
- **Twitch** — Helix API (клиент бота из env-токенов + per-user токены) и
  EventSub-вебхуки (`POST /api/twitch/*`).
- **Riot Games API** (`services.riot.RiotService`, `docs/riot-service.md`) —
  запросы LoL/TFT/VALORANT, кэш в Redis, лимитер; статика Data Dragon —
  `services.riot_static.py`; фича — `services.riot_integration.py` (docs/riot.md).
- **Внешние сервисы**: aitunnel (генерация картинок, env `OPENAI_BASE_URL`),
  внешний TTS API, Memealerts, Heat (wss-апстрим), Slovotron (вебхуки), Riot Games,
  TwitchTracker (ранг в профиле — `services/twitchtracker.py`: страница не ждёт его
  ответа, ранг подтягивается фоновой задачей в кэш).

## Поток сообщений чата

Бот не держит IRC-соединение: Twitch присылает каждое сообщение чата вебхуком
EventSub `channel.chat.message` → `routers/api/twitch_eventsub.py` (проверка HMAC,
парсинг) → при `AppSettings.direct_handle_messages=True` (дефолт) роутер сам запускает
`ChatBot.on_message()` фоновой задачей → команды/хендлеры → ответ через Helix
`send_chat_message` (`direct_sending_messages=True`; отправка через брокер не
реализована). Так же напрямую обрабатываются выкупы наград (`direct_handle_rewards`) и рейды;
параллельно роутер публикует копии событий в MQTT. MQTT-подписки на чат и reward
включаются только при выключенных флагах и в однопроцессной поставке не срабатывают
(подписка с `noLocal=True`). Схема — в `README.md`.

## События EventSub (`services/eventsub/`)

Роутер `routers/api/twitch_eventsub.py` (проверка HMAC, парсинг, дедуп выкупов)
принимает вебхуки и передаёт их обработчикам пакета — по домену на модуль. Входная
точка — `EventSubDispatcher` (`dispatcher.py`, провайдер
`Container.eventsub_dispatcher`); он только пересылает вызов под-сервису:

- `users.py` — `load_user`: стример канала по twitch-id/логину с подгруженными связями;
- `raids.py` — `RaidService`: рейд в канал (событие оверлея + авто-shoutout с очередью
  на кулдаунах Twitch, docs/chatbot.md);
- `stream_events.py` — `StreamEventsService`: follow/sub/resub → SSE `twitch_events`;
- `revocation.py` — `RevocationService`: отзыв подписки → отключение фич и
  TG-уведомление (docs/telegram.md);
- `rewards/` — выкупы наград: `RewardDispatcher` (стример → обработчик по `reward_id`
  → бан-гейт по фиче награды → общий контракт ошибок `RewardRedemptionProcessingError`),
  обработчики фич — в реестре `REWARD_HANDLERS` (мемкоины, ИИ-стикер, TTS; последний,
  `OverlayReward`, подходит под любую награду и уходит в SSE `reward`). Общие для
  обработчиков зависимости — `RewardDeps`, отмена/подтверждение выкупа в Twitch и
  деактивация награды — `RedemptionActions`. Новый вид награды = класс `RewardHandler` + провайдер в
  контейнере (тот же порядок, что в реестре — проверяет
  `test_eventsub_rewards.py::TestRegistry`), существующие обработчики не правятся.

Методы обработчиков — обычные корутины; что запускать в фоне, решает роутер:
follow/sub/resub/raid/выкуп награды — `spawn_logged_task` (ответ 204 не ждёт
обработки, упавшая задача логируется, Twitch вебхук не ретраит), revocation
ожидается. Обработчик награды не идемпотентен (генерация стикера стоит денег), поэтому
падение фоновой задачи не освобождает слот дедупа в роутере — повтор доставки
пропускается (docs/overlays.md).

## Жизненный цикл (dependencies.py: lifespan)

1. Обработчик необработанных исключений asyncio (лог + GlitchTip).
2. DI-контейнер (`container.Container`, wiring ~28 модулей роутеров; доступ из
   не-endpoint кода — `container_runtime.get_container()`). Исключение — команды и
   хендлеры чата: они контейнер не читают, нужные им сервисы собирает
   `Container.chat_services`, а `ChatBot.startup()` выдаёт их командам при регистрации
   (docs/chatbot.md, «Система команд»).
3. Redis fail-fast: `config set notify-keyspace-events Egx` + ping обоих клиентов.
4. Инстанцирование сервисов-синглтонов; сброс отметок «подписка на все награды
   есть» (`services.reward_eventsub.reset_markers`) — за простоем Twitch мог её
   отозвать, переподключения оверлеев сверятся с Twitch заново (docs/overlays.md).
5. Старт сервисов: `twitch.startup()` (Helix-клиент бота, twitchAPI сам рефрешит
   по BOT_REFRESH_TOKEN; клиент — подкласс `CountingTwitch` с live-метрикой вызовов),
   `chat_bot.startup()`
   (регистрация команд и хендлеров с явными зависимостями) + `chat_bot.update_bot_channels()` (сверка
   подписок `channel.chat.message` с юзерами `enable_chat_bot`), `ai.startup()`,
   `tts_service.startup()`, фоновый поток `stickers_processor` (rembg).
6. MQTT-подписки: slovotron; `telegram/*` (результаты доставок,
   chat_connected/disconnected); чат-сообщения → `chat_bot.on_message` и redemption →
   `eventsub_dispatcher.handle_reward_redemption` — только при выключенных
   `direct_handle_messages` / `direct_handle_rewards` (по умолчанию их вызывает сам роутер).
7. Регистрация APScheduler-джоб (таблица ниже), `scheduler.start()`.
8. Супервизоры на время жизни приложения: `mqtt.lifespan()` (реконнект backoff
   1..60с, деградированный режим без брокера) и `state_manager.lifespan()`
   (keyspace-listener чистит индексы истёкших `sm:*`-ключей).
9. Shutdown: scheduler → снятие подписок EventSub «на все награды» оверлея
   (`services.reward_eventsub.shutdown_cleanup`, бюджет 5 с — SSE-соединения рвутся
   вместе с сервисом, держать подписки некому) → tts → stickers_processor → dispose
   engine → close Redis → unwire контейнера.

## APScheduler-джобы

| Джоба | Расписание | Что делает |
|---|---|---|
| `update_memealerts_tokens` | cron */3ч | refresh OAuth-токенов Memealerts |
| `update_twitch_tokens` | cron */6ч | refresh user-токенов Twitch (`TwitchTokenService`) |
| `poll_clips` | */5мин | новые клипы/хайлайты → Telegram |
| `reconcile_stream_subs` | час | сверка EventSub stream.online/offline |
| `flush_statistics` | */10мин | Redis-бакеты → таблица `statistics` |
| `cleanup_old_statistics` | 04:00 UTC | ретеншен ~90 дней |
| `server_metrics_tick` / `_flush` / `cleanup_...` | */5мин, */6ч, 04:10 | метрики хоста (см. monitoring.md) |
| `snapshot_sse` | каждую минуту | gauge числа SSE-подключений |
| `flush_live_metrics` | каждые 10с | live-счётчики `/flowviz` → статистика |
| `cleanup_overlay_eventsub` | */3мин | отписка overlay-EventSub без heartbeat/SSE-клиентов |
| `cleanup_reward_eventsub` | каждую минуту (:20) | снять подписку EventSub «на все награды» каналам без живого SSE-канала reward (оверлей «Вода», docs/overlays.md) |
| `reconcile_reward_eventsub` | час (:40) | сверка подписок «на все награды» со списком Twitch: снять осиротевшие |

JobStore — SQLAlchemy: джобы переживают рестарт.

## main.py

Sentry (DSN), OpenTelemetry (OTLP → Jaeger, инструментация FastAPI + httpx,
пропагаторы W3C+B3), Prometheus `/metrics` (без /sse и /static), SessionMiddleware
(cookie-сессии), ASGI-мидлвари (no-cache ES-модулей; HTTP-счётчик `/flowviz`).
Exception handlers: `UserBannedError` → редирект `/banned` (HTML) или 403 (API);
необработанные (`unhandled_exception_handler`) → для `/api/user` JSON 500 `{title, message}`
(панель показывает его тостом), для остальных адресов — `static/500.html` с кодом 500; текст
исключения клиенту не отдаётся. В GlitchTip необработанное попадает через Sentry-интеграцию
Starlette (перевыброс исключения уже после обработчика), явного `capture_exception` в
обработчике нет; RequestValidationError → Sentry с телом.

## Конфигурация

Все настройки — `config.py` (`AppSettings` из env). Ключевые группы: `twitch`
(токены бота, extension), `ai` (base_url — aitunnel), `mqtt`, `redis`, `postgres`,
`s3`, `telegram_login`. Токены юзеров в БД шифруются property-сеттерами
`EncryptedString` (`database/models.py`). Уровень логов — env `LOG_LEVEL`
(дефолт INFO; `utils/logging_conf.py`, формат включает `trace_id` текущего span'а).

Продовые адреса и секреты — только в env; дефолты в коде — `localhost` или пустые
значения (`tests/unit/test_config.py` держит это инвариантом). Обязательные без
дефолта: `BASE_URL` (публичный адрес сайта) и `TELEGRAM_SERVICE_API_KEY` (заглушка
`changeme` — ошибка старта). Без env `MQTT_HOST` и `TTS_API_URL` указывают на
localhost. `SESSION_COOKIE_HTTPS_ONLY` (по умолчанию False) ставит `Secure` у cookie
сессии — на проде `true` (`docs/auth.md`).

`env_prefix` действует только на переменные окружения. Из `.env` (pydantic-settings,
`DotEnvSettingsSource`) в **каждый** класс настроек попадают и все «чужие» имена —
и заполняют одноимённое поле. Голое имя (поле класса без префикса — `AppSettings`,
`DatabaseSettings` — или `validation_alias`) поэтому не должно совпадать с полем
класса с префиксом; такое поле получает собственный `validation_alias` (образец —
`AISettings.base_url`, TWI-45). Инвариант имён держит `tests/unit/test_config.py`;
адрес ИИ-провайдера, совпадающий с адресом сайта, — ошибка старта.

Ключевые файлы: `main.py`, `dependencies.py`, `container.py`, `config.py`,
`twitch/state_manager.py`, `services/redis_state_manager.py`.
