"""Фейковые ответы /api/* для фронтенда без бэка.

Используются дев-сервером (server.py отвечает ими на /api/*) и браузерными
тестами (helpers.mock_api перехватывает запросы ещё в браузере). Реальные
внешние сервисы (twitch/memealerts/ai-tunnel) не вызываются никогда.
"""

from typing import Any

OK_MESSAGE = {"title": "Мок", "message": "Сохранено (мок-режим без бэка)"}

# GET /api/user/rewards: награды канала (формат services/twitch_rewards.py;
# id из этого списка использует карточка оверлея «Вода» в pages.py).
REWARDS: list[dict[str, Any]] = [
    {"id": "11111111-1111-4111-8111-111111111111", "title": "Вылить воду", "cost": 5000, "is_enabled": True},
    {"id": "22222222-2222-4222-8222-222222222222", "title": "Наводнение", "cost": 10000, "is_enabled": False},
    {"id": "33333333-3333-4333-8333-333333333333", "title": "Озвучить текст", "cost": 300, "is_enabled": True},
    # Награда, которой нет в серверном рендере карточки, — появляется после обновления списка.
    {"id": "44444444-4444-4444-8444-444444444444", "title": "Цунами", "cost": 20000, "is_enabled": True},
]

# Статус ключа Riot для карточки /admin (все методы /api/admin/riot/key; сам ключ не отдаётся).
RIOT_KEY_STATUS: dict[str, Any] = {
    "source": "env",
    "masked": "RGAPI-1234…6666",
    "updated_at": None,
    "rejected": [],
    "warning": None,
}

# Ответы GET /api/user/check/<name>: формат CheckStatusResponseSchema.
CHECK_RESPONSES: dict[str, dict[str, Any]] = {
    "/api/user/check/sse": {"result": True, "problems": [], "warnings": []},
    "/api/user/check/heat-installed": {"result": True, "problems": [], "warnings": []},
    "/api/user/check/memealerts-token": {
        "result": True,
        "problems": [],
        # warning — чтобы в дев-режиме было видно жёлтое состояние карточки
        "warnings": ["welcome-bonus выключен на Memealerts (мок)"],
    },
    "/api/user/check/memealerts-reward": {
        "result": False,
        "problems": [],
        "warnings": [],
        "state": "missing",
    },
    "/api/user/check/ai-stickers-reward": {"result": True, "problems": [], "warnings": []},
    "/api/user/check/telegram": {
        "result": True,
        "problems": [],
        "warnings": ["какой-то нюанс (мок)"],
    },
    # Специально для харнесса компонентов (tests/front/static/components.html):
    # карточка с проблемой токена — рендер allowlist-ссылки «Переавторизуйтесь».
    "/api/user/check/reauth": {
        "result": False,
        "problems": ["twitch_token_invalid"],
        "warnings": [],
        "state": "missing",
    },
    "/api/user/check/tts-overlay": {"result": True, "problems": [], "warnings": []},
    "/api/user/check/tts-reward": {"result": True, "problems": [], "warnings": []},
    "/api/user/check/tts-server": {"result": True, "problems": [], "warnings": []},
}

TELEGRAM_SETTINGS: dict[str, Any] = {
    "stream_chat_id": 100,
    "stream_chat_title": "Мок-канал",
    "stream_notification_enabled": True,
    "stream_link_preview_enabled": True,
    "stream_offline_behavior": "keep",
    "stream_restart_behavior": "silent",
    "stream_message_template": "",
    # None — кнопки по умолчанию («Смотреть | {link}»), "" — пост без кнопок.
    "stream_buttons": None,
    "stream_offline_message_template": "",
    # Кнопки под сообщением об окончании: None — по умолчанию («Канал | {link}»).
    "stream_offline_buttons": None,
    "stream_restart_message_template": "",
    "clips_chat_id": None,
    "clips_chat_title": None,
    "clips_enabled": False,
    "clips_mode": "all",
    "clips_delivery": "link",
    "clips_orientation": "landscape",
    "stickers_chat_id": 200,
    "stickers_chat_title": "Мок-личка",
    "stickers_enabled": True,
    "stickers_mode": "photo",
}

# GET /api/user/telegram/test_event: состояния тестовых событий («Проверить в Telegram»);
# none — событие ещё не отправляли.
TEST_EVENT_NONE: dict[str, Any] = {
    "status": "none",
    "message_id": None,
    "message_link": None,
    "error": None,
    "at": None,
}
TEST_EVENT_STATES: dict[str, Any] = {
    "stream_online": TEST_EVENT_NONE,
    "stream_offline": TEST_EVENT_NONE,
    "clip": TEST_EVENT_NONE,
}


# GET /api/user/telegram/clips: история доставок клипов в Telegram
# (формат ClipDeliverySchema; даты — naive UTC ISO). По строке на каждый статус;
# next_cursor задан, чтобы кнопка «Показать ещё» была видна (пагинацию проверяет
# браузерный тест по факту второго запроса с before_id).
CLIPS_HISTORY: dict[str, Any] = {
    "items": [
        {
            "id": 41,
            "kind": "clip",
            "title": "Эпичный клатч на последнем раунде",
            "url": "https://clips.twitch.tv/ClutchClipId",
            "creator_name": "SomeCreator",
            "thumbnail_url": "https://clips-media-assets2.twitch.tv/thumbnails/41-preview-260x147.jpg",
            "twitch_created_at": "2026-12-14T18:30:00",
            "status": "success",
            "attempts": 1,
            "error": None,
            "message_link": "https://t.me/example_channel/123",
            "uploaded_at": "2026-12-14T18:31:00",
            "next_attempt_at": None,
            "created_at": "2026-12-14T18:30:30",
        },
        {
            # sent: брокер принял, результата ещё нет — ни превью, ни ссылки на пост.
            "id": 40,
            "kind": "highlight",
            "title": "Яркий момент: рейд с 400 зрителями",
            "url": "https://clips.twitch.tv/HighlightMomentId",
            "creator_name": None,
            "thumbnail_url": None,
            "twitch_created_at": "2026-12-13T20:00:00",
            "status": "sent",
            "attempts": 1,
            "error": None,
            "message_link": None,
            "uploaded_at": None,
            "next_attempt_at": None,
            "created_at": "2026-12-13T20:00:10",
        },
        {
            "id": 39,
            "kind": "clip",
            "title": "Клип с ошибкой доставки",
            "url": "https://clips.twitch.tv/FailedClipId",
            "creator_name": "AnotherCreator",
            "thumbnail_url": "https://clips-media-assets2.twitch.tv/thumbnails/39-preview-260x147.jpg",
            "twitch_created_at": "2026-12-12T10:00:00",
            "status": "failed",
            "attempts": 2,
            "error": "TG-сервис недоступен: превышено время ожидания ответа на отправку сообщения",
            "message_link": None,
            "uploaded_at": None,
            "next_attempt_at": None,
            "created_at": "2026-12-12T10:00:05",
        },
        {
            "id": 38,
            "kind": "clip",
            "title": "Клип в очереди",
            "url": "https://clips.twitch.tv/PendingClipId",
            "creator_name": None,
            "thumbnail_url": "https://clips-media-assets2.twitch.tv/thumbnails/38-preview-260x147.jpg",
            "twitch_created_at": "2026-12-11T09:00:00",
            "status": "pending",
            "attempts": 3,
            "error": None,
            "message_link": None,
            "uploaded_at": None,
            # Далёкое будущее: строка «Повтор: …» не зависит от даты прогона тестов.
            "next_attempt_at": "2030-01-01T00:00:00",
            "created_at": "2026-12-11T09:00:05",
        },
    ],
    "next_cursor": 38,
}


# GET /api/admin/flowviz: снимок live-скоростей карты потоков (FlowVizResponseSchema).
# Числа правдоподобные, чтобы в дев-режиме схема «жила».
FLOWVIZ_RESPONSE: dict[str, Any] = {
    "ts": 0,
    "rates": {
        "message_incoming": {"": 12.4},
        "message_outgoing": {"": 3.1},
        # чат идёт через EventSub channel.chat.message — число совпадает
        # с message_incoming (иначе карта врёт на ребре twitch→бот)
        "eventsub_events": {"channel.chat.message": 12.4, "stream.online": 0.01},
        "heat_proxy_messages": {"": 6.8},
        "http_requests": {"api": 1.7, "panel": 0.4},
        "db_queries": {"SELECT": 4.2, "INSERT": 0.3, "UPDATE": 0.2},
        "redis_ops": {"get": 22.5, "set": 8.1, "hincrby": 5.0},
        "mqtt_publish": {"telegram": 0.02, "system": 0.0},
        "mqtt_messages": {"telegram": 0.02},
        "sse_events": {"heat": 6.8, "twitch-events": 0.1},
        "twitch_api_calls": {"helix": 0.8, "oauth": 0.01},
    },
    "sse": {"total": 14, "unique_users": 9, "unique_pairs": 11, "heat": 8},
    "active_channels": 37,
}


# GET /api/admin/cache/stats: счётчики групп сброса кэша (AdminCacheStatsResponseSchema,
# реестр групп — services/cache_reset.py). У групп с областью без канала/пользователя
# count = null — на странице это «—».
CACHE_STATS_RESPONSE: dict[str, Any] = {
    "groups": [
        {"id": "state_all", "title": "Стейт команд — всё", "count": 1234, "needs_scope": False},
        {"id": "state_channel", "title": "Стейт команд — по каналу", "count": None, "needs_scope": True},
        {"id": "state_user", "title": "Стейт команд — по пользователю", "count": None, "needs_scope": True},
        {"id": "user_list", "title": "Активные зрители (UserListManager)", "count": 37, "needs_scope": False},
        {"id": "twitch_api", "title": "Ответы API Twitch и Steam", "count": 5, "needs_scope": False},
        {"id": "web_cache", "title": "Кэш страниц", "count": 2, "needs_scope": False},
        {"id": "rate_limits", "title": "Рейт-лимиты и кулдауны", "count": 0, "needs_scope": False},
        {"id": "eventsub_markers", "title": "Маркеры EventSub", "count": 9, "needs_scope": False},
    ],
    "other_keys": 210,
    "total_keys": 1497,
}

# POST /api/admin/cache/reset: форма ответа (AdminCacheResetResponseSchema).
CACHE_RESET_RESPONSE: dict[str, Any] = {
    "title": "Кэш сброшен",
    "message": "Стейт команд — всё: 1234 · Активные зрители (UserListManager): 37",
    "results": [
        {"id": "state_all", "title": "Стейт команд — всё", "deleted": 1234},
        {"id": "user_list", "title": "Активные зрители (UserListManager)", "deleted": 37},
    ],
    "total": 1271,
}

# Аватар в моках: хост twitch-картинок в браузерных тестах гасится заглушкой (STUBBED_HOSTS).
_AVATAR = "https://static-cdn.jtvnw.net/jtv_user_pictures/mock-profile_image-70x70.png"

# GET /api/admin/boosters: реестр бустеров Boosty (формат AdminBoosterSchema, docs/boosty.md).
# Строку адресует user_id (первичный ключ); порядок сервера — свежие изменения сверху;
# даты — naive UTC ISO.
BOOSTERS: list[dict[str, Any]] = [
    {
        "user_id": 3,
        "user": {"login": "mock_streamer", "twitch_id": "123456", "avatar_url": _AVATAR},
        "boosty_name": "MockOnBoosty",
        "is_subscribed": True,
        "water_bundle": False,
        "note": "оплачен до 26.01.2027",
        "created_at": "2026-11-02T10:00:00",
        "updated_at": "2026-12-20T18:30:00",
    },
    {
        "user_id": 2,
        "user": {"login": "second_channel", "twitch_id": "777", "avatar_url": _AVATAR},
        "boosty_name": None,
        "is_subscribed": False,
        "water_bundle": True,
        "note": None,
        "created_at": "2026-11-10T12:00:00",
        "updated_at": "2026-12-05T09:15:00",
    },
    {
        "user_id": 1,
        "user": {"login": "third_channel", "twitch_id": "555", "avatar_url": _AVATAR},
        "boosty_name": "Third",
        "is_subscribed": False,
        "water_bundle": False,
        "note": "писал в личку",
        "created_at": "2026-10-01T08:00:00",
        "updated_at": "2026-11-28T22:00:00",
    },
]
# Отметка «после правки»: время в строке таблицы меняется после тумблера.
BOOSTER_UPDATED_AT = "2026-12-26T12:00:00"

# Свои картинки оверлея «Звёздочка» (docs/overlays.md): uuid картинок мок-бустера и uuid, который
# возвращает «загрузка». Сами файлы отдаёт мини-сервер (star_image_webp). Последняя — анимированная.
STAR_IMAGES_API = "/api/user/overlay/star-images"
STAR_IMAGE_IDS: list[str] = [
    "aaaaaaaa-0000-4000-8000-000000000001",
    "aaaaaaaa-0000-4000-8000-000000000002",
    "aaaaaaaa-0000-4000-8000-000000000003",
]
STAR_IMAGE_UPLOADED_ID = "bbbbbbbb-0000-4000-8000-0000000000ff"


def star_image_ids(count: int) -> list[str]:
    """``count`` uuid своих картинок мок-бустера по порядку (первые три — STAR_IMAGE_IDS)."""
    prefix = STAR_IMAGE_IDS[0][:-1]
    return [f"{prefix}{index:012d}" for index in range(1, count + 1)]


# GET /api/user/search?context=generic: подсказки логина в форме бустера (UserSearchResponseSchema).
USER_SEARCH: dict[str, Any] = {
    "users": [{"login": "mock_streamer", "twitch_id": "123456", "avatar_url": _AVATAR, "source": "user"}],
    "chatters": [],
}

# Ручки с одним фиксированным ответом независимо от параметров: (метод, путь) → тело.
EXACT_RESPONSES: dict[tuple[str, str], dict[str, Any]] = {
    ("GET", "/api/admin/flowviz"): FLOWVIZ_RESPONSE,
    ("GET", "/api/admin/cache/stats"): CACHE_STATS_RESPONSE,
    ("POST", "/api/admin/cache/reset"): CACHE_RESET_RESPONSE,
    ("GET", "/api/admin/riot/key"): RIOT_KEY_STATUS,
    ("POST", "/api/admin/riot/key"): RIOT_KEY_STATUS,
    ("DELETE", "/api/admin/riot/key"): RIOT_KEY_STATUS,
    ("GET", "/api/user/telegram/clips"): CLIPS_HISTORY,
}

# GET-ручки с одним фиксированным ответом независимо от параметров: путь → тело.
GET_RESPONSES: dict[str, Any] = {
    "/api/user/search": USER_SEARCH,
    "/api/user/telegram/settings": TELEGRAM_SETTINGS,
    "/api/user/telegram/test_event": TEST_EVENT_STATES,
    "/api/user/rewards": REWARDS,
    "/api/user/memealerts/reward": {"cost": 5000},
    "/api/user/staff-badges": {"server_alerts": 0, "pending_references": 0},
    "/api/user/streamers": [],
}


# Рейтинги трусов (/pants, /pants/<канал>): правдоподобные данные страниц.
PANTS_TOP = {
    "items": [
        {"login": "thief1", "display_name": "ThiefOne", "count": 12},
        {"login": "thief2", "display_name": "ThiefTwo", "count": 7},
    ]
}
PANTS_TRANSFER = {
    "target_login": "vasya",
    "target_display_name": "Vasya",
    "winner_login": "thief1",
    "winner_display_name": "ThiefOne",
    "style": "красные кружевные трусы",
    "participants_count": 4,
    "created_at": "2026-11-20T12:00:00",
}
# «Лучшие коллекционеры» (/pants) и коллекция чаттера (/pants/collection/<login>).
# Виды — int-коды реестра utils/pants.py; сумма count по видам равна total.
PANTS_COLLECTORS = {
    "items": [
        {"login": "thief1", "display_name": "ThiefOne", "unique_kinds": 37},
        {"login": "thief2", "display_name": "ThiefTwo", "unique_kinds": 21},
    ]
}


def _pants_kind(color: int, adj: int, noun: int, title: str, count: int) -> dict[str, Any]:
    return {"color": color, "adj": adj, "noun": noun, "title": title, "count": count}


PANTS_COLLECTION_KINDS = [
    _pants_kind(4, 1, 1, "розовые кружевные трусы", 9),
    _pants_kind(1, 5, 2, "красные в горошек трусики", 7),
    _pants_kind(12, 8, 3, "золотые полосатые шортики", 6),
    _pants_kind(2, 7, 4, "чёрные в сеточку стринги", 5),
    _pants_kind(13, 4, 1, "радужные в сердечки трусы", 4),
    _pants_kind(14, 13, 2, "леопардовые вязаные трусики", 3),
    _pants_kind(3, 14, 3, "белые с дыркой шортики", 3),
    _pants_kind(9, 12, 4, "фиолетовые бархатные стринги", 2),
    _pants_kind(11, 15, 1, "серые застиранные трусы", 1),
]


def _pants_channel_row(login: str, count: int, last_at: str) -> dict[str, Any]:
    return {"login": login, "avatar_url": None, "count": count, "last_at": last_at}


def _pants_target_row(login: str, display_name: str, count: int, last_at: str) -> dict[str, Any]:
    return {"login": login, "display_name": display_name, "count": count, "last_at": last_at}


PANTS_COLLECTION = {
    "login": "mock_chatter",
    "display_name": "MockChatter",
    "total": sum(kind["count"] for kind in PANTS_COLLECTION_KINDS),
    "unique_kinds": len(PANTS_COLLECTION_KINDS),
    "unique_targets": 21,
    "streamers_pants": 4,
    "channels_stolen": [
        _pants_channel_row("mock_streamer", 12, "2026-11-26T19:00:00"),
        _pants_channel_row("second_channel", 8, "2026-11-25T19:00:00"),
    ],
    "targets": [
        _pants_target_row("victim1", "VictimOne", 6, "2026-11-26T20:00:00"),
        _pants_target_row("victim2", "VictimTwo", 2, "2026-11-22T20:00:00"),
    ],
    "kinds": PANTS_COLLECTION_KINDS,
}

# Случайные каналы на странице 404 коллекции (сервис PantsService.random_channels).
PANTS_NOT_FOUND_CHANNELS = [
    {"login": "mock_streamer", "avatar_url": None},
    {"login": "second_channel", "avatar_url": None},
    {"login": "third_channel", "avatar_url": None},
]

PANTS_RESPONSES: dict[str, Any] = {
    "/api/pants/global/totals": {"total": 1234, "month": 56},
    "/api/pants/global/collectors": PANTS_COLLECTORS,
    "/api/pants/collection/mock_chatter": PANTS_COLLECTION,
    "/api/pants/channels": {"items": [{"login": "mock_streamer", "avatar_url": None, "total": 30, "month": 12}]},
    "/api/pants/me": {"won": [PANTS_TRANSFER], "lost": [PANTS_TRANSFER], "self_wins": 2},
    "/api/pants/me/channels": {
        "won": [{"login": "mock_streamer", "avatar_url": None, "count": 8}],
        "lost": [{"login": "mock_streamer", "avatar_url": None, "count": 3}],
    },
}


def _pants_response(path: str) -> tuple[int, Any] | None:
    """Мок ручек рейтингов трусов: top/recent/totals с параметрами запроса."""
    if path in PANTS_RESPONSES:
        return 200, PANTS_RESPONSES[path]
    if path.startswith("/api/pants/"):
        if path.endswith("/top"):
            return 200, PANTS_TOP
        if path.endswith("/recent"):
            return 200, {"items": [PANTS_TRANSFER]}
        if path.endswith("/totals"):
            return 200, {"channel_total": 30, "channel_month": 12, "global_total": 1234}
    return None


def _booster_response(method: str, path: str, body: Any) -> tuple[int, Any] | None:
    """Мок реестра бустеров (/admin/boosters): список, добавление, правка и удаление строки по id.

    Правка «сохраняется» в рамках ответа — строка возвращается с полями из тела запроса;
    состояние мок не хранит: после перезагрузки список снова исходный.
    """
    fields = body if isinstance(body, dict) else {}
    if path == "/api/admin/boosters":
        if method == "GET":
            return 200, BOOSTERS
        return 200, {
            "user_id": 99,
            "user": {"login": str(fields.get("twitch_login", "")), "twitch_id": "0", "avatar_url": _AVATAR},
            "boosty_name": fields.get("boosty_name"),
            "is_subscribed": bool(fields.get("is_subscribed")),
            "water_bundle": bool(fields.get("water_bundle")),
            "note": fields.get("note"),
            "created_at": BOOSTER_UPDATED_AT,
            "updated_at": BOOSTER_UPDATED_AT,
        }
    if path.startswith("/api/admin/boosters/"):
        row = next(
            (booster for booster in BOOSTERS if path == f"/api/admin/boosters/{booster['user_id']}"),
            None,
        )
        if row is None:
            return 404, {"detail": "Booster not found"}
        if method == "DELETE":
            return 200, {"result": True}
        return 200, {**row, **fields, "updated_at": BOOSTER_UPDATED_AT}
    return None


def _star_image_response(method: str, path: str) -> tuple[int, Any] | None:
    """Мок своих картинок «Звёздочки»: загрузка возвращает uuid новой, удалить можно только известную."""
    if path == STAR_IMAGES_API and method == "POST":
        return 201, {"id": STAR_IMAGE_UPLOADED_ID}
    if method == "DELETE" and path.startswith(f"{STAR_IMAGES_API}/"):
        return (
            (200, {"result": True})
            if _is_mock_star_image(path.rsplit("/", 1)[-1])
            else (404, {"detail": "Image not found"})
        )
    return None


def _is_mock_star_image(image_id: str) -> bool:
    """uuid из мок-каталога (STAR_IMAGE_IDS и их соседи по префиксу) или «загруженная» картинка."""
    return image_id.startswith(STAR_IMAGE_IDS[0][:-1]) or image_id == STAR_IMAGE_UPLOADED_ID


def star_image_webp(image_id: str) -> bytes | None:
    """Файл своей картинки для мини-сервера: прозрачный WebP 128×128 с фигурой, форма и цвет — по uuid.
    ``None`` — неизвестный uuid (404, как в проде после удаления)."""
    shapes = {
        STAR_IMAGE_IDS[0]: ("ball", (255, 64, 64, 255)),
        STAR_IMAGE_IDS[1]: ("star", (64, 200, 96, 255)),
        STAR_IMAGE_UPLOADED_ID: ("diamond", (170, 80, 255, 255)),
    }
    if image_id == STAR_IMAGE_IDS[2]:  # «гифка»: два кадра, сердце меняет цвет
        frames = [_star_image_frame("heart", color) for color in ((80, 160, 255, 255), (255, 80, 160, 255))]
        return _star_image_encode(frames, (300, 300))
    if _is_mock_star_image(image_id):
        shape, color = shapes.get(image_id, ("diamond", (200, 120, 60, 255)))
        return _star_image_encode([_star_image_frame(shape, color)], None)
    return None


def _star_image_frame(shape: str, color: tuple[int, int, int, int]) -> Any:
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    if shape == "ball":
        draw.ellipse((14, 14, 114, 114), fill=color)
        draw.ellipse((30, 30, 62, 62), fill=(255, 255, 255, 150))
    elif shape == "star":
        draw.polygon(_star_points(64, 64, 56, 26), fill=color)
    elif shape == "heart":
        draw.ellipse((14, 18, 64, 68), fill=color)
        draw.ellipse((64, 18, 114, 68), fill=color)
        draw.polygon([(15, 48), (113, 48), (64, 118)], fill=color)
    else:
        draw.polygon([(64, 8), (116, 64), (64, 120), (12, 64)], fill=color)
    return image


def _star_points(cx: int, cy: int, outer: int, inner: int) -> list[tuple[float, float]]:
    import math

    points = []
    for index in range(10):
        angle = math.radians(index * 36)  # первая вершина — вверх
        radius = outer if index % 2 == 0 else inner
        points.append((cx + radius * math.sin(angle), cy - radius * math.cos(angle)))
    return points


def _star_image_encode(frames: list[Any], durations: tuple[int, ...] | None) -> bytes:
    from io import BytesIO

    buf = BytesIO()
    if durations is None:
        frames[0].save(buf, "WEBP", lossless=True)
    else:
        frames[0].save(
            buf, "WEBP", save_all=True, append_images=frames[1:], duration=list(durations), loop=0, lossless=True
        )
    return buf.getvalue()


def default_for(method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any] | list[Any]]:
    """Дефолтный мок-ответ для запроса. Неизвестные ручки — тоже мок, чтобы
    дев-сервер не падал и фронт не ходил дальше нас. ``body`` — разобранный JSON
    тела (нужен мокам, отражающим правку в ответе)."""
    exact = EXACT_RESPONSES.get((method, path))
    if exact is not None:
        return 200, exact
    boosters = _booster_response(method, path, body)
    if boosters is not None:
        return boosters
    star_images = _star_image_response(method, path)
    if star_images is not None:
        return star_images
    if method == "GET":
        pants = _pants_response(path)
        if pants is not None:
            return pants
        if path in CHECK_RESPONSES:
            return 200, CHECK_RESPONSES[path]
        if path in GET_RESPONSES:
            return 200, GET_RESPONSES[path]
        return 200, {"result": True, "problems": [], "warnings": []}
    return 200, OK_MESSAGE
