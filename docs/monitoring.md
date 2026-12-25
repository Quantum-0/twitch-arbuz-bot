# Мониторинг: статистика, live-метрики, метрики хоста

> Справочник. При изменении поведения — обнови этот файл в том же коммите.

## Подсистема статистики (`/stats`)

Метрики агрегируются по 10-минутным бакетам. Модель `Statistics`
(`database/models.py`), сервис `StatisticsService` (`services/statistics.py`),
API `/api/user/stats`, фронт `/stats` (`templates/stats.html` + `static/js/stats.js`).

### Таблица `statistics`

- `bucket_ts` (timestamptz) — начало 10-минутного бакета (UTC).
- `type` (varchar64) — тип метрики (см. `StatsType` в `schemas/api.py`).
- `subtype` (varchar64, default `""`) — для `reward_*`: `received`/`succeed`/`failed`/...;
  для `command_handled` — имя команды; для `active_channels` — `incoming`/`outgoing`;
  для `sse_connections` — `total`/`unique_users`/`unique_pairs`/`<channel_name>`
  (всего / по пользователям / по типам / по каналам в UI).
- `channel_id` (bigint, NULL) — **всегда NULL**: per-channel статистика не собирается.
- `count` (int) — счётчик или gauge-значение.
- `sum_ms` (bigint, nullable) — для timing/sum-метрик.
- Unique index `statistics_pk` по `(bucket_ts, type, subtype, channel_id)`
  с `NULLS NOT DISTINCT`.

### Категории метрик

- **Counter** (по умолчанию): `value = sum(count)`. Сообщения, награды, команды.
- **`GAUGE_TYPES`** = `{SSE_CONNECTIONS, ACTIVE_CHANNELS}`: `value = avg(count)`.
  В Redis — `hset` (перезапись), в БД — `ON CONFLICT DO UPDATE set count = EXCLUDED.count`.
- **`TIMING_TYPES`** = `{MESSAGE_PROCESSING_TIME, AI_STICKER_PROCESSING_TIME}`:
  `value = sum(sum_ms) / sum(count)` (avg ms). Пишутся через `inc_timing()`.
- **`SUM_TYPES`** = `{HEAT_PROXY_BYTES}`: `value = sum(sum_ms)` (суммарный объём).
- Расширяемо: добавить значение в `StatsType` + в соответствующее множество + точку инкремента.

### Накопление и дамп

- Счётчики накапливаются в Redis-хэшах `statistics:bucket:<ISO-UTC>` (TTL 2ч),
  инкремент — `hincrby`.
- `inc()` / `inc_timing()` / `set_gauge()` / `mark_channel()` — **синхронные**,
  fire-and-forget (через `asyncio.create_task`), вызываются без `await`.
- `flush_to_db()` — APScheduler-джоба раз в 10 мин: SCAN `statistics:bucket:*`,
  `HGETALL`, батч `INSERT ... ON CONFLICT DO UPDATE`. После успешного INSERT ключ
  в Redis удаляется.
- `cleanup_old_data()` — раз в сутки (04:00 UTC), удаляет строки старше 90 дней.
- `SUM_MS_SUFFIX = "__sum_ms"` (без двоеточия!) — суффикс для sum_ms-полей в Redis,
  чтобы `_parse_field` не разбил их в отдельный subtype.

### Точки инкремента

- `twitch/chat/bot.py:_process_candidate` — полный путь `on_message` (сообщение совпало
  с командой или хендлером) → `inc("message_incoming")` + `mark_channel("incoming")`
  + `inc_timing("message_processing_time")` (обёртка `_measure_processing_time`, по
  замеру на сообщение). Быстрый путь считает входящие в `_try_fast_path`
  (subtype `prefiltered`), бан-гейт — в `_drop_for_bans`.
- `twitch/chat/bot.py:send_message` → `inc("message_outgoing")` + `mark_channel("outgoing")`.
- `twitch/chat/command_manager.py:handle` → `inc("command_handled", subtype=cmd.command_name)`.
- `services/eventsub/rewards/` → `inc("reward_memecoins"/"reward_ai_stickers"/"tts_messages"/"tts_blocked", subtype=...)`.
- `services/heat_upstream.py:_run` → `inc("heat_proxy_messages")` + `inc_timing("heat_proxy_bytes")`.
- `dependencies.py:snapshot_sse_job` (раз в минуту) → `set_gauge("sse_connections", snapshot)`.
- `services/ai.py` + `services/stickers.py` → `inc_timing("ai_sticker_processing_time", subtype=...)`.
- `dependencies.py:poll_pg_io_job` (раз в 10 мин) → дельты `pg_io` из `pg_stat_database`
  (см. «Метрика `pg_io`»).

### Метрика `message_processing_time`

Время полного пути сообщения чата — от входа в обработку до её завершения, мс.
Замер — обёртка `_measure_processing_time` вокруг `ChatBot._process_candidate`
(`twitch/chat/bot.py`): одно значение на сообщение, сколько бы ответов ни ушло и из
каких задач. Ответ из detached-задачи (паузы `IAmBotHandler`, `finish_raffle`)
отдельного замера не даёт. Обработка закончилась исключением — замер всё равно записан.

Замеряются только сообщения-кандидаты (совпали с командой или хендлером). Забаненные
на чат-бота зрители и сообщения, отсеянные префильтром, не замеряются: иначе среднее
схлопывалось бы в нуль — почти весь чат отсекается префильтром за доли миллисекунды.

`send_message` в замере не участвует: между ним и `on_message` не передаётся никакого
состояния (до TWI-21 метрика шла от `on_message` до первого `send_message` в той же
задаче — через два ContextVar).

### Метрика `pg_io` (серверная статистика PostgreSQL)

Counter, 9 подтипов из `pg_stat_database`: `blks_read`/`blks_hit` (блочный I/O:
чтение с диска / из кэша буферов), `tup_returned`/`tup_fetched`/`tup_inserted`/
`tup_updated`/`tup_deleted` (строчные операции), `xact_commit`/`xact_rollback`
(транзакции).

- **Опросщик** `services/pg_stats.py:poll_pg_io`, джоба `poll_pg_io`
  (cron `5-59/10 * * * *`, second=15): сэмпл в середине 10-минутного бакета —
  одна дельта на бакет, разнесено с `flush_statistics` (second=0).
- **Изоляция:** запрос фильтрует `WHERE datname = current_database()` —
  учитывается ТОЛЬКО база приложения. Соседние базы кластера (postgres,
  template*, базы других сервисов) и синтетическая строка `_shared_` (PG 15+,
  общие каталоги) не считаются. Фильтр убирать нельзя.
- **Дельты:** счётчики кумулятивны, предыдущий снапшот хранится в Redis
  `pg_stats:prev` (JSON, TTL 40 мин — переживает рестарты приложения). Первый
  сэмпл только фиксирует базу; уменьшение счётчиков (рестарт PG /
  `pg_stat_reset`) → дельты пропускаются, снапшот перезаписывается. Снапшот
  сохраняется ДО записи дельт — интервал гарантированно не задваивается: сбой
  до сохранения снапшота перенесёт дельту в следующий сэмпл, сбой после
  сохранения (но до записи) потеряет её один раз. NULL-колонки (отключённый
  сбор статистики, `track_counts=off`) — сэмпл пропускается целиком.
- Дельты пишутся через `flush_live_delta` (без live-реестра): в `/flowviz`
  метрика не выводится — дельта раз в 10 мин бессмысленна для окна ~2 с.
- Тесты: `tests/unit/test_pg_stats.py`.

### API

- `GET /api/user/stats` — single-line график. Query: `type`, `subtype`, `period`, `from`/`to` (UTC).
- `GET /api/user/stats/series` — multi-line (топ-N подтипов). Query: `type`, `period`, `top`, `from`/`to`.
- `GET /api/user/stats/users-count` — кумулятивный график пользователей
  (из `User.created_at`, не из `statistics`).
- Параметр `channel` удалён (per-channel статистика не собирается).

### Фронт `/stats`

Chart.js (CDN v4). Селекторы type/subtype/period/dates + preset-диапазоны (1ч–7д) +
auto-refresh (раз в 10 мин). Фильтры синхронизируются с URL (shareable links).
Для `command_handled`/`sse_connections`/`ai_sticker_processing_time` доступен режим
«раздельно» (по командам / по каналам / по этапам — top-N подтипов на одном графике).
Для gauge-метрик (`sse_connections`, `active_channels`) «(все)» убран — выбирается
конкретный подтип (`total`/`incoming`/...).

Группа **«Инфраструктура»** (optgroup в селекте типов): `pg_io` (подтипы — 9 операций
PG, «(все)» убран, доступен «раздельно по операциям») и live-счётчики `db_queries` /
`redis_ops` / `http_requests` / `twitch_api_calls` / `mqtt_publish` / `mqtt_messages` /
`eventsub_events` / `sse_events` — они уже пишутся в таблицу джобой
`flush_live_metrics` (см. /flowviz), здесь только открываются в UI; подтипы у них
динамические → «(все)» + «раздельно» (top-N).

## Live-метрики и карта потоков (`/flowviz`)

Живая схема трафика: частицы между узлами (Twitch, бот, PostgreSQL, Redis, MQTT,
twibot-tg, Telegram, Heat, пользователи) летят по кривым Безье с частотой,
пропорциональной реальным скоростям (шапка — суммарные метрики, у рёбер — подписи
с настоящими числами). PoC-исходник движка: `poc/architecture-viz.html`.

- **Страница** `GET /flowviz` (`routers/web/pages.py:flowviz_page`, `staff_auth`),
  движок `static/js/flowviz.js` (canvas, без зависимостей), шаблон
  `templates/flowviz.html` — standalone тёмная страница, НЕ наследует `base.html`.
- **API** `GET /api/admin/flowviz` (`routers/api/admin_api.py:flowviz_rates`,
  `staff_auth`): `{ts, rates: {type: {subtype: rate/с}}, sse: {...}, active_channels}`;
  фронт поллит раз в 1 с, при обрыве — индикатор «нет связи» и затухание потоков.
- **LiveRegistry** (`services/live_metrics.py`) — модульный синглтон кумулятивных
  счётчиков процесса и **листовый модуль**: не импортирует ничего из проекта, на него
  может опираться любой слой (сторож — `tests/unit/test_live_metrics.py`). Имена
  метрик и сторонние клиенты — в точках инкремента и
  `services/live_instrumentation.py`. `bump()` синхронный (dict-инкремент, без
  `create_task`) — можно звать из sync-колбэков (SQLAlchemy-ивенты); `rates()` — дифф
  сэмплов за окно ~2 с (лениво сэмплит при каждом вызове). **Валидно только пока
  приложение однопроцессное** (uvicorn без `--workers`) — иначе числа per-worker.
- **Интеграция со статистикой:** `StatisticsService.inc()` дублирует инкремент
  в реестр (`bump_persisted` — не попадает в pending); высокочастотные метрики
  (SQL/Redis/SSE/Twitch API) пишут только `bump()`; джоба `flush_live_metrics`
  (каждые 10 с, dependencies.py) передаёт `StatisticsService` в
  `flush_live_metrics(statistics)` листового модуля, тот переносит дельты через
  `StatisticsService.flush_live_delta` → таблица `statistics` → графики `/stats`.
  `count_active_channels()` — live-SCARD SET'а активных каналов текущего бакета.
- **Новые StatsType** (`schemas/api.py`): `http_requests`, `db_queries`, `redis_ops`,
  `mqtt_publish`, `mqtt_messages`, `eventsub_events`, `sse_events`,
  `twitch_api_calls` — все обычные counter'ы.
- **Точки инкремента** (каждая — единственная воронка):
  - HTTP — pure-ASGI `HttpRequestCounterMiddleware` (`main.py`), subtype = первый
    сегмент пути; `/static` и `/metrics` исключены;
  - SQL — engine event `before_cursor_execute` на `async_engine.sync_engine`
    (`install_db_query_counter`, `services/live_instrumentation.py`; ставит `main.py` —
    не `database/`, инфраструктура не зависит от сервисного слоя), subtype = глагол
    (SELECT/…); SQL jobstore'а APScheduler идёт через собственный engine и не
    считается (осознанно);
  - Redis — `CountingRedis` + `CountingPipeline` (`services/redis_state_manager.py`):
    фабрика `init_redis` возвращает субкласс; pipeline-команды буферизуются мимо
    `execute_command`, поэтому Pipeline субклассится отдельно;
  - MQTT — `MQTTClient.publish` (на входе, включая дропнутые) и цикл `__listen`
    (`services/mqtt.py`), subtype = первый уровень топика (`telegram`/…).
    Подписка — с `noLocal=True` (MQTT v5): собственные публикации не возвращаются
    эхом и не попадают в `mqtt_messages`;
  - EventSub — `routers/helpers.py:parse_eventsub_payload`, subtype =
    `Twitch-Eventsub-Subscription-Type` (считаются все доставки, включая невалидные);
  - SSE — `SSEManager.broadcast` после проверки «0 клиентов» (только доставленные),
    subtype = канал;
  - Twitch API — две непересекающиеся воронки (twitchAPI ходит через aiohttp, прямые
    запросы — через httpx), обе в `services/live_instrumentation.py`:
    - библиотека twitchAPI — подкласс `CountingTwitch` с переопределённым
      `_api_request` (subtype `helix`). Все клиенты библиотеки — бот, пересозданный
      бот-клиент, user-токеные — создаются только через `_new_twitch_client`
      (`twitch/client/twitch.py`). Контракт держится на приватном имени библиотеки:
      если метод пропадёт при апгрейде, предупреждение при импорте, а тест на
      настоящем пути вызова (`tests/unit/test_live_instrumentation.py`) роняет suite;
    - прямые httpx-запросы — фабрика `twitch_http_client`: event-hook `request`
      клиента (`twitch/client/twitch.py`, `services/clips_poller.py`,
      `services/clips_enrich.py`, `services/twitch_token_service.py`,
      `services/healthcheck.py`), subtype по хосту: `api.twitch.tv` → `helix`,
      `id.twitch.tv` → `oauth`. Hook срабатывает внутри `send()` самого httpx на каждый
      отправленный запрос (хопы редиректа — отдельно; прежний патч `send` считал один
      вызов `send()`), поэтому счётчику не важно, как OTel инструментировал библиотеку.
- **Никаких присваиваний чужим атрибутам** (monkey-patch): до TWI-21 счётчики были
  глобальным патчем `httpx.AsyncClient.send` и обёрткой на экземпляре twitchAPI.
  Страж по всему коду приложения — `tests/unit/test_no_monkey_patching.py`;
  инструментация сторонних клиентов — только через точки расширения библиотеки
  (`event_hooks`, engine events) или подкласс, в `services/live_instrumentation.py`.
- **Честные ограничения (v1):** ребро users→Twitch показывает наблюдаемый ботом
  чат (`message_incoming`), users→Heat — наблюдаемый Heat-трафик, а не весь Twitch;
  twitch→бот — все доставки `eventsub_events` (чат идёт через EventSub
  `channel.chat.message`, IRC-путь отключён — `message_incoming` на этом ребре
  считался бы дважды); twibot-tg→Telegram = скорость наших
  `mqtt_publish(telegram/*)` (Bot API зовёт соседний сервис, собственной
  экспорт-статистики у него нет). Эффект наблюдателя не исключён: открытая
  страница /flowviz сама создаёт ~1 HTTP-запрос/с и SCARD/SELECT на поллинг.
- **Тесты:** `tests/unit/test_live_metrics.py` (реестр, перенос дельт, листовость),
  `tests/unit/test_live_instrumentation.py` (httpx, SQL, twitchAPI),
  `tests/unit/test_no_monkey_patching.py` (сторож); фронт — страница в каталоге
  `tests/front/pages.py`, мок `/api/admin/flowviz` в `tests/front/api_mocks.py`.

## Метрики хоста (`/server`)

`services/server_metrics.py` (`ServerMetricsService`): метрики хоста без доступа
к файлам хоста (CPU/RAM/load из `/proc` контейнера, диск — statvfs, сеть — veth),
буфер в Redis, агрегация 6-часовых окон, ретеншен 30 дней, алерты. Джобы:
`server_metrics_tick` (*/5мин), `server_metrics_flush` (*/6ч),
`cleanup_server_metrics` (04:10). Страница `/server` (staff) +
`GET /api/user/server-metrics`; healthcheck соседних подсистем —
`services/healthcheck.py` (параллельные дешёвые проверки SELECT 1 / PING / GET,
`GET /api/admin/healthcheck`).

Прод-ошибки — GlitchTip; workflow разбора — в `AGENTS.md`.
