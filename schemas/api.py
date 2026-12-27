from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from schemas.enums import (
    AIReferenceUsagePolicy,
    AIStickerModel,
    BalanceOperationAction,
    BalanceOperationType,
    ChatbotDefaultTargetBehaviour,
    MemealertsDepositError,
    MemealertsDepositStatus,
)


class UpdateSettingsForm(BaseModel):
    enable_chat_bot: bool | None = Field(None)

    enable_bite: bool | None = Field(None)
    enable_lick: bool | None = Field(None)
    enable_boop: bool | None = Field(None)
    enable_pat: bool | None = Field(None)
    enable_hug: bool | None = Field(None)
    enable_bonk: bool | None = Field(None)
    enable_feed: bool | None = Field(None)
    enable_scratch: bool | None = Field(None)

    enable_dice: bool | None = Field(None)
    enable_pasta: bool | None = Field(None)

    enable_tg_link: bool | None = Field(None)
    enable_ds_link: bool | None = Field(None)
    enable_tiktok_link: bool | None = Field(None)
    enable_youtube_link: bool | None = Field(None)
    enable_memealerts_link: bool | None = Field(None)
    enable_links_command: bool | None = Field(None)
    enable_steam_link: bool | None = Field(None)

    enable_banana: bool | None = Field(None)
    enable_treat: bool | None = Field(None)
    enable_whoami: bool | None = Field(None)
    enable_lurk: bool | None = Field(None)
    enable_horny_good: bool | None = Field(None)
    enable_horny_bad: bool | None = Field(None)
    enable_tail: bool | None = Field(None)

    enable_riot: bool | None = Field(None)
    enable_pants: bool | None = Field(None)
    enable_category: bool | None = Field(None)

    # Riot Games — LoL / TFT / VALORANT (docs/riot.md). Включать можно только
    # при привязанном аккаунте и в закрытой бете — проверяет update_settings.
    enable_riot_rank: bool | None = Field(None)
    enable_riot_tag: bool | None = Field(None)
    enable_riot_match: bool | None = Field(None)
    enable_riot_recent: bool | None = Field(None)
    enable_riot_mains: bool | None = Field(None)
    enable_riot_last: bool | None = Field(None)
    enable_riot_party: bool | None = Field(None)

    enable_pyramid: bool | None = Field(None)
    enable_pyramid_breaker: bool | None = Field(None)

    enable_shoutout_on_raid: bool | None = Field(None)

    # Extra
    allow_shared_chat: bool | None = Field(None)
    chatbot_default_target_behaviour: ChatbotDefaultTargetBehaviour | None = Field(None)

    ai_stickers_show_in_profile: bool | None = Field(None)
    ai_reference_show_in_profile: bool | None = Field(None)
    ai_sticker_model: AIStickerModel | None = Field(None)
    ai_reference_usage_policy: AIReferenceUsagePolicy | None = Field(None)
    ai_reference_allow_on_other_channels: bool | None = Field(None)
    ai_require_own_character: bool | None = Field(None)


class RiotLinkRequestSchema(BaseModel):
    """Тело POST /api/user/riot/link — Riot ID в свободной форме («Имя#ТЕГ» или «Имя ТЕГ»)."""

    riot_id: str = Field(..., min_length=3, max_length=40)


class UpdateMemealertsCoinsSchema(BaseModel):
    count: int = Field(..., ge=1, le=100)


class UpdateMemealertsRewardSchema(BaseModel):
    """PATCH /api/user/memealerts/reward: обновление награды (пока — только цена)."""

    cost: int | None = Field(None, ge=1, le=10_000_000)


class UpdateMemealertsCurrencySchema(BaseModel):
    """PATCH /api/user/memealerts/currency: пользовательские склонения валюты.

    Непустая строка (strip, 1-32 символа) — override; пустая строка — сброс
    поля к автоматическому значению Memealerts.
    """

    genitive: str | None = Field(None, max_length=32)
    accusative: str | None = Field(None, max_length=32)
    genitive_multiple: str | None = Field(None, max_length=32)
    accusative_multiple: str | None = Field(None, max_length=32)


class BoolResponseSchema(BaseModel):
    result: bool


class CheckStatusResponseSchema(BoolResponseSchema):
    problems: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class PairCardSchema(BaseModel):
    id: str
    img: str
    caption: str


class PairDeckSchema(BaseModel):
    cards: list[PairCardSchema]
    # В сетке нечётное число клеток — колода содержит особую «спиральную» карточку.
    spiral: bool = False


class CheckMemealertsRewardStatusResponseSchema(CheckStatusResponseSchema):
    state: Literal["missing"] | Literal["broken"] | Literal["ok"]


class UUIDResponseSchema(BaseModel):
    id_: UUID = Field(alias="id")


class BaseErrorSchema(BaseModel):
    detail: str = Field(examples=["Error description"])


class StatsType(StrEnum):
    """Типы метрик, собираемых подсистемой статистики.

    Категории агрегации (см. ``services/statistics.py``):
    - **Counter** (по умолчанию): ``value = sum(count)`` за бакет (инкрементируются).
    - **Gauge** (``GAUGE_TYPES``): ``value = avg(count)`` — мгновенное значение
      (перезаписывается при каждом snapshot'е). Для SSE-подключений.
    - **Timing** (``TIMING_TYPES``): ``value = sum(sum_ms) / sum(count)`` — среднее
      время. ``count`` — число замеров, ``sum_ms`` — суммарное время.
    - **Sum** (``SUM_TYPES``): ``value = sum(sum_ms)`` — суммарный объём (байты и т.п.).
      ``count`` — число событий, ``sum_ms`` — суммарный объём.
    """

    MESSAGE_INCOMING = "message_incoming"
    MESSAGE_OUTGOING = "message_outgoing"
    REWARD_MEMECOINS = "reward_memecoins"
    REWARD_AI_STICKERS = "reward_ai_stickers"
    COMMAND_HANDLED = "command_handled"
    # Timing-метрика: avg время (мс) полного пути сообщения чата — от входа в
    # обработку до её завершения, по замеру на сообщение-кандидат (команда или хендлер).
    # В таблице: count — число замеров, sum_ms — суммарное время.
    MESSAGE_PROCESSING_TIME = "message_processing_time"
    # Count-метрика: число уникальных каналов, на которых были входящие/исходящие
    # сообщения за бакет. В таблице: count = размер сета channel_id, sum_ms=0.
    # Subtype: "incoming" | "outgoing".
    ACTIVE_CHANNELS = "active_channels"
    # Gauge-метрика: мгновенное число активных SSE-подключений (snapshot раз в
    # минуту). Subtype: "total" | "unique_users" | "unique_pairs" | <channel_name>.
    SSE_CONNECTIONS = "sse_connections"
    # Counter: число проксированных сообщений Heat (upstream → SSE-клиенты).
    HEAT_PROXY_MESSAGES = "heat_proxy_messages"
    # Sum-метрика: объём проксированных данных Heat в байтах. count — число
    # сообщений, sum_ms — суммарные байты.
    HEAT_PROXY_BYTES = "heat_proxy_bytes"
    # Timing-метрика: avg время (мс) этапов генерации ИИ-стикеров.
    # Subtype: "gen_mini" (gpt-image-1-mini HTTP), "gen_flare" (gpt-image-2.5-flare
    # HTTP), "gen_sunburst" (gpt-image-2.5-sunburst HTTP), "gen_quality" (legacy
    # gpt-image-2), "post_processing" (пост-обработка: обводка/тень по альфа-каналу).
    AI_STICKER_PROCESSING_TIME = "ai_sticker_processing_time"
    # Counter: исходы обновления OAuth-токена MemeAlerts.
    # Subtype: "success" | "invalid_grant" | "invalid_client" | "invalid_request" |
    # "unsupported_grant_type" | "server_error" | "network_error" | "expired".
    MA_TOKEN_REFRESH = "ma_token_refresh"  # noqa: S105
    # Особая кумулятивная метрика: число пользователей бота на момент бакета.
    # Не хранится в таблице statistics — считается на лету из User.created_at.
    # В API/фронте обрабатывается отдельным endpoint'ом, тут — только чтобы
    # попасть в селект типов на фронте.
    USERS_COUNT = "users_count"
    # Counter: число сообщений, озвученных через TTS (handler / награда / внешний ключ).
    TTS_MESSAGES = "tts_messages"
    # Counter: число сообщений, заблокированных модерацией при попытке TTS.
    # Subtype — триггер ("command" / "reward" / "external" / ...).
    TTS_BLOCKED = "tts_blocked"
    # Counter: число действий, отклонённых из-за бана пользователя.
    # Subtype — заблокированная функция (значение BanFeature: chat_bot / memecoins / ...).
    BAN_BLOCKED = "ban_blocked"
    # Timing-метрика: avg время (мс) синтеза TTS во внешнем API.
    TTS_PROCESSING_TIME = "tts_processing_time"
    # ── Live-метрики карты потоков /flowviz (см. services/live_metrics.py).
    # Высокочастотные (SQL/Redis/SSE/Twitch API) пишутся только в live-реестр
    # процесса и раз в 10 с переносятся в Redis-бакеты джобой flush_live_metrics,
    # поэтому видны и в /stats. Остальные инкрементятся обычным inc(). ──
    # Counter: входящие HTTP-запросы. Subtype — первый сегмент пути (api/panel/sse/…).
    HTTP_REQUESTS = "http_requests"
    # Counter: SQL-запросы приложения (event на единственном async_engine).
    # Subtype — глагол запроса (SELECT/INSERT/UPDATE/…).
    DB_QUERIES = "db_queries"
    # Counter: команды Redis обоих клиентов (включая pipeline). Subtype — имя команды.
    REDIS_OPS = "redis_ops"
    # Counter: публикации в MQTT (MQTTClient.publish). Subtype — первый уровень топика.
    MQTT_PUBLISH = "mqtt_publish"
    # Counter: входящие сообщения MQTT. Subtype — первый уровень топика.
    MQTT_MESSAGES = "mqtt_messages"
    # Counter: входящие EventSub-вебхуки. Subtype — subscription type.
    EVENTSUB_EVENTS = "eventsub_events"
    # Counter: события, доставленные в SSE-подключения (broadcast). Subtype — канал.
    SSE_EVENTS = "sse_events"
    # Counter: вызовы Twitch API: клиент библиотеки twitchAPI (подкласс CountingTwitch,
    # helix) + прямые httpx-вызовы (helix/oauth). Subtype: "helix" | "oauth".
    TWITCH_API_CALLS = "twitch_api_calls"
    # Counter: серверные операции PostgreSQL по текущей базе приложения
    # (опросщик services/pg_stats.py, pg_stat_database, раз в 10 минут).
    # Subtype: "blks_read" | "blks_hit" | "tup_returned" | "tup_fetched" |
    # "tup_inserted" | "tup_updated" | "tup_deleted" | "xact_commit" | "xact_rollback".
    PG_IO = "pg_io"


class StatsPeriod(StrEnum):
    """Период агрегации данных для графика."""

    TEN_MIN = "10m"
    ONE_HOUR = "1h"
    THREE_HOURS = "3h"
    SIX_HOURS = "6h"
    ONE_DAY = "1d"


class FlowVizResponseSchema(BaseModel):
    """Снимок live-скоростей для карты потоков /flowviz (GET /api/admin/flowviz)."""

    ts: float = Field(description="Unix-time снимка")
    # type → subtype → единиц/сек (сглажено окном ~2 с в LiveRegistry.rates)
    rates: dict[str, dict[str, float]]
    # Мгновенный снапшот SSE-подключений (SSEManager.snapshot)
    sse: dict[str, int]
    # Число активных каналов (SCARD SET'а текущего бакета, incoming)
    active_channels: int


class StatsPointSchema(BaseModel):
    """Одна точка графика: начало бакета (UTC) и агрегированное значение."""

    datetime: datetime
    value: int


class StatsResponseSchema(BaseModel):
    """Ответ ручки /api/user/stats: ряд точек для графика."""

    type: str
    subtype: str | None = None
    period: str
    points: list[StatsPointSchema]


class StatsSeriesPointSchema(BaseModel):
    """Одна точка multi-line графика (для ручки /api/user/stats/series)."""

    datetime: datetime
    value: int


class StatsSeriesItemSchema(BaseModel):
    """Один ряд (подтип) multi-line графика."""

    subtype: str
    points: list[StatsSeriesPointSchema]


class StatsSeriesResponseSchema(BaseModel):
    """Ответ ручки /api/user/stats/series: топ-N подтипов с рядами точек."""

    type: str
    period: str
    series: list[StatsSeriesItemSchema]


class ServerMetricsPeriod(StrEnum):
    """Период выборки метрик хоста (разрешение строк — 6 часов)."""

    ONE_DAY = "1d"
    THREE_DAYS = "3d"
    SEVEN_DAYS = "7d"
    THIRTY_DAYS = "30d"


class ServerAlertSchema(BaseModel):
    """Сработавший лимит метрики хоста (плашка на /server + бейджи меню)."""

    metric: str = Field(examples=["disk", "cpu", "mem", "load5"])
    value: float
    limit: float
    severity: str = Field(examples=["warning", "critical"])


class ServerMetricPointSchema(BaseModel):
    """Одна точка (6-часовое окно) метрик хоста. None — данных за окно не было."""

    datetime: datetime
    cpu_avg: float | None = None
    cpu_max: float | None = None
    load1_avg: float | None = None
    load5_avg: float | None = None
    load15_avg: float | None = None
    load5_max: float | None = None
    mem_used_percent: float | None = None
    disk_used_percent: float | None = None
    disk_free_gb: float | None = None
    net_rx_mb: float | None = None
    net_tx_mb: float | None = None


class ServerMetricsResponseSchema(BaseModel):
    """Ответ ручки /api/user/server-metrics: ряд точек + активные алерты."""

    points: list[ServerMetricPointSchema]
    alerts: list[ServerAlertSchema]


class StaffBadgesSchema(BaseModel):
    """Ответ ручки /api/user/staff-badges: счётчики для значков в меню (только штат)."""

    server_alerts: int = Field(ge=0)
    pending_references: int = Field(ge=0)


class TTSRoleTriggerSchema(BaseModel):
    """Разрешения одной роли по триггерам (строка матрицы 6×4)."""

    all: bool = False
    all_no_replies: bool = False
    streamer_tag: bool = False
    command: bool = False


class TTSPermissionsSchema(BaseModel):
    """Матрица TTS-разрешений (6 ролей × 4 триггера). Награда доступна всем, если включена."""

    roles: dict[str, TTSRoleTriggerSchema] = Field(default_factory=dict)


class TTSSettingsSchema(BaseModel):
    """Все скалярные настройки TTS для страницы /tts (lazy-defaults подставляются)."""

    enabled: bool = False
    read_username: bool = False
    cooldown_per_user: int = 0
    cooldown_per_channel: int = 0
    max_length: int = 500
    model: str | None = None
    external_key: str | None = None
    permissions: TTSPermissionsSchema = Field(default_factory=TTSPermissionsSchema)


class TTSSettingsUpdateSchema(BaseModel):
    """Частичное обновление скалярных TTS-настроек."""

    enabled: bool | None = None
    read_username: bool | None = None
    cooldown_per_user: int | None = Field(None, ge=0, le=3600)
    cooldown_per_channel: int | None = Field(None, ge=0, le=3600)
    max_length: int | None = Field(None, ge=10, le=2000)
    model: str | None = None


class TTSExternalSpeechSchema(BaseModel):
    """Тело POST /api/user/tts/{key} — внешний ключ для озвучки."""

    input: str
    model: str | None = None


class AdminBalanceResponseSchema(BaseModel):
    """Ответ ручки просмотра баланса стримера /api/admin/balance."""

    twitch_login: str
    total_deposited: Decimal
    total_spent: Decimal
    balance: Decimal


class AdminDepositRequestSchema(BaseModel):
    """Тело POST /api/admin/balance/deposit — пополнение баланса стримера."""

    twitch_login: str
    amount: Decimal = Field(..., gt=0, le=500, max_digits=12, decimal_places=2)


class AdminDepositResponseSchema(BaseModel):
    """Ответ ручки пополнения: фактически начисленная сумма и итоговый баланс."""

    twitch_login: str
    deposited: Decimal
    balance: Decimal


class AdminCacheGroupId(StrEnum):
    """Группы сброса кэша Redis на /admin (реестр — services/cache_reset.py, docs/redis.md)."""

    STATE_ALL = "state_all"
    STATE_CHANNEL = "state_channel"
    STATE_USER = "state_user"
    USER_LIST = "user_list"
    TWITCH_API = "twitch_api"
    WEB_CACHE = "web_cache"
    RATE_LIMITS = "rate_limits"
    EVENTSUB_MARKERS = "eventsub_markers"


class AdminCacheGroupSchema(BaseModel):
    """Группа сброса в ответе /api/admin/cache/stats."""

    id: AdminCacheGroupId
    title: str
    count: int | None = Field(None, description="Записей в группе прямо сейчас; None — не задана область сброса")
    needs_scope: bool = Field(False, description="Нужна область сброса: канал или пользователь")


class AdminCacheStatsResponseSchema(BaseModel):
    """Ответ /api/admin/cache/stats: сколько лежит в каждой сбрасываемой группе."""

    groups: list[AdminCacheGroupSchema]
    other_keys: int = Field(..., description="Ключей вне групп — не сбрасываются")
    total_keys: int = Field(..., description="Все ключи Redis: группы и несбрасываемые")


class AdminCacheResetRequestSchema(BaseModel):
    """Тело POST /api/admin/cache/reset: группы и область для стейта по каналу/пользователю."""

    groups: list[AdminCacheGroupId] = Field(..., min_length=1)
    channel: str | None = Field(None, pattern=r"^[a-zA-Z0-9_]{1,64}$")
    user: str | None = Field(None, pattern=r"^[a-zA-Z0-9_]{1,64}$")


class AdminCacheResetResultSchema(BaseModel):
    """Итог сброса одной группы."""

    id: AdminCacheGroupId
    title: str
    deleted: int


class AdminCacheResetResponseSchema(BaseModel):
    """Ответ /api/admin/cache/reset; ``title``/``message`` — текст уведомления на /admin."""

    title: str
    message: str
    results: list[AdminCacheResetResultSchema]
    total: int


class AdminRiotKeyRequestSchema(BaseModel):
    """Тело POST /api/admin/riot/key — ручной ключ Riot Games API.

    Формат проверяет обработчик, а не схема: обработчик ошибок валидации
    отправляет тело запроса в GlitchTip, и ключ (пусть неверный) не должен
    туда попадать.
    """

    api_key: str = Field(..., min_length=1, max_length=200)


class AdminBoosterUserSchema(BaseModel):
    """Пользователь сайта в строке реестра бустеров."""

    login: str
    twitch_id: str
    avatar_url: str


class AdminBoosterSchema(BaseModel):
    """Строка реестра бустеров Boosty (docs/boosty.md): ответ /api/admin/boosters."""

    # Первичный ключ строки — сам пользователь сайта: им же адресуются правка и удаление.
    user_id: int
    user: AdminBoosterUserSchema
    boosty_name: str | None = Field(None, description="Ник на Boosty — для сверки с кабинетом")
    # Флаги независимы; за что отвечает каждый — docs/boosty.md.
    is_subscribed: bool = Field(False, description="«Подписан»: полное расширение LurkMate и автозагрузка клипов")
    water_bundle: bool = Field(False, description="«Бандл „Вода“»: оверлей «Вода»")
    note: str | None = None
    created_at: datetime
    updated_at: datetime


class AdminBoosterCreateSchema(BaseModel):
    """Тело POST /api/admin/boosters — добавить пользователя сайта в реестр."""

    twitch_login: str = Field(..., min_length=1, max_length=64)
    boosty_name: str | None = Field(None, max_length=64)
    is_subscribed: bool = False
    water_bundle: bool = False
    note: str | None = Field(None, max_length=1000)

    @field_validator("twitch_login")
    @classmethod
    def _login_is_not_blank(cls, value: str) -> str:
        if not value.strip().lstrip("@"):
            raise ValueError("twitch_login is blank")
        return value


class AdminBoosterUpdateSchema(BaseModel):
    """Тело POST /api/admin/boosters/{user_id} — правка: меняются только переданные поля.

    «Поле не передано» и «передан null» различаются по ``model_fields_set``:
    ``null`` у ника и комментария очищает поле. Флаги не nullable — ``null`` для
    них даёт 422, а не попытку записать NULL в NOT NULL-колонку.
    """

    boosty_name: str | None = Field(None, max_length=64)
    is_subscribed: bool = False
    water_bundle: bool = False
    note: str | None = Field(None, max_length=1000)


class HealthcheckServiceSchema(BaseModel):
    """Статус одного сервиса в ответе /api/admin/healthcheck."""

    status: Literal["ok", "error"]
    latency_ms: float | None = None
    error: str | None = None
    detail: str | None = None


class HealthcheckResponseSchema(BaseModel):
    """Ответ ручки /api/admin/healthcheck: статусы связанных сервисов (панель /server)."""

    overall: Literal["ok", "error"]
    services: dict[str, HealthcheckServiceSchema]


class UserSearchResultSchema(BaseModel):
    """Пользователь сайта в подсказках поиска (/api/user/search)."""

    login: str
    twitch_id: str
    avatar_url: str
    source: Literal["user", "chatter"] = "user"


class ChatterSuggestionSchema(BaseModel):
    """Чаттер канала в подсказках (UserListManager чат-бота, аватара нет)."""

    name: str
    source: Literal["chatter"] = "chatter"


class UserSearchResponseSchema(BaseModel):
    """Ответ /api/user/search: пользователи сайта + (для context=bans) чаттеры канала."""

    users: list[UserSearchResultSchema] = Field(default_factory=list)
    chatters: list[ChatterSuggestionSchema] = Field(default_factory=list)


class BalanceOperationSchema(BaseModel):
    """Одна операция по балансу в истории /balance-history."""

    id: int
    created_at: datetime
    type: BalanceOperationType
    action: BalanceOperationAction
    amount: Decimal
    balance_after: Decimal
    details: dict[str, Any] | None = None


class BalanceHistoryResponseSchema(BaseModel):
    """Ответ /api/user/balance/operations: страница истории + курсор следующей."""

    items: list[BalanceOperationSchema]
    next_cursor: int | None = None


class MemealertsDepositSchema(BaseModel):
    """Одна покупка мемкоинов через награду в истории /panel/memealerts."""

    id: int
    created_at: datetime
    chatter_login: str
    memealerts_username: str
    points_spent: int | None = None
    memecoins: int
    status: MemealertsDepositStatus
    error: MemealertsDepositError | None = None


class MemealertsDepositsResponseSchema(BaseModel):
    """Ответ /api/user/memealerts/deposits: страница истории + курсор следующей."""

    items: list[MemealertsDepositSchema]
    next_cursor: int | None = None
