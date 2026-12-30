from enum import StrEnum


class ChatbotDefaultTargetBehaviour(StrEnum):
    TIP = "tip"
    RANDOM = "random"
    STREAMER = "streamer"


class FileStorageDir(StrEnum):
    AI_GENERATED_STICKER = "ai-gen-stickers"
    REFS = "refs"
    # Свои картинки оверлея «Звёздочка» (docs/overlays.md), платная функция бустеров.
    STAR_IMAGES = "star-images"


class AIStickerModel(StrEnum):
    MINI = "mini"
    FLARE = "flare"
    SUNBURST = "sunburst"


class AIReferenceUsagePolicy(StrEnum):
    DENY = "deny"
    WITH_MY_CHARACTER = "with_my_character"
    ALLOW = "allow"


class ChatterRole(StrEnum):
    """Роль чаттера по старшинству (используется для матрицы TTS-разрешений)."""

    STREAMER = "streamer"
    MODERATOR = "moderator"
    VIP = "vip"
    SUBSCRIBER = "subscriber"
    BOT = "bot"
    CHATTER = "chatter"


class TTSTrigger(StrEnum):
    """Способ триггера TTS (колонки матрицы разрешений). Награда — отдельно."""

    ALL = "all"
    ALL_NO_REPLIES = "all_no_replies"
    STREAMER_TAG = "streamer_tag"
    COMMAND = "command"


class BanFeature(StrEnum):
    """Функция, ограничиваемая баном (список `bans.features`).

    Фичи применяются к пользователю КАК К ЗРИТЕЛЮ — ограничивают его действия
    в чатах/наградах, но не работу бота на его собственном канале:
    - ``chat_bot`` — команды и хендлеры чат-бота (`ChatBot.on_message`);
    - ``memecoins`` — награда начисления мемкоинов;
    - ``ai_stickers`` — награда генерации ИИ-стикера;
    - ``tts`` — озвучка (награда и чат-триггеры);
    - ``site`` — доступ к сайту/панели: редирект на ``/banned``.
    """

    CHAT_BOT = "chat_bot"
    MEMECOINS = "memecoins"
    AI_STICKERS = "ai_stickers"
    TTS = "tts"
    SITE = "site"


# Все зрительские фичи — дефолт для канального бана через !бан.
VIEWER_BAN_FEATURES: frozenset[BanFeature] = frozenset(
    {
        BanFeature.CHAT_BOT,
        BanFeature.MEMECOINS,
        BanFeature.AI_STICKERS,
        BanFeature.TTS,
    }
)

# Полный бан — все зрительские фичи + доступ к сайту. Справочное множество
# (стафф собирает такой набор галочками в панели /bans).
FULL_BAN_FEATURES: frozenset[BanFeature] = VIEWER_BAN_FEATURES | {BanFeature.SITE}


class BanScope(StrEnum):
    """Радиус действия бана: весь сервис или конкретный канал."""

    GLOBAL = "global"
    CHANNEL = "channel"


class BanIssuerRole(StrEnum):
    """Кто выдал бан (аудит; влияет на права управления баном)."""

    ADMIN = "admin"
    MODERATOR = "moderator"
    STREAMER = "streamer"
    CHAT = "chat"


class BalanceOperationType(StrEnum):
    """Тип операции по балансу (balance_operations.type)."""

    DEPOSIT = "deposit"
    SPEND = "spend"


class BalanceOperationAction(StrEnum):
    """Повод операции по балансу (balance_operations.action)."""

    # Пополнение администратором через /api/admin/balance/deposit
    ADMIN_DEPOSIT = "admin_deposit"
    # Генерация ИИ-стикера (списание, сумма уже с наценкой сервиса)
    AI_STICKER = "ai_sticker"
    # Синтетическое «историческое пополнение» на текущий баланс при внедрении истории
    INITIAL_BALANCE = "initial_balance"


class MemealertsDepositStatus(StrEnum):
    """Исход покупки мемкоинов через награду (memealerts_deposits.status).

    ``pending`` — маркер вставлен, но обработка не дошла до финального UPDATE
    (краш процесса между INSERT и UPDATE); в UI отображается бейджем
    «Обрабатывается», колонка «Получено» — «—».
    """

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    PENDING = "pending"


class MemealertsDepositError(StrEnum):
    """Причина провала покупки мемкоинов (memealerts_deposits.error), NULL при успехе."""

    # give_bonus вернул False — получатель не найден среди саппортеров
    USER_NOT_FOUND = "user_not_found"
    # Зритель ещё не саппортер канала в Memealerts (не забрал welcome bonus)
    NOT_SUPPORTER = "not_supporter"
    # Найдено несколько пользователей с одинаковым именем — нужен ID
    DUPLICATE_USER = "duplicate_user"
    # Истёк/невалиден токен интеграции (стримеру нужно переподключить)
    TOKEN_EXPIRED = "token_expired"  # noqa: S105 - не секрет, значение статуса
    TOKEN_INVALID = "token_invalid"  # noqa: S105 - не секрет, значение статуса
    # Memealerts ответил 5xx
    MA_UNAVAILABLE = "ma_unavailable"
    # Всё остальное
    UNEXPECTED = "unexpected"


class ClipDeliveryKind(StrEnum):
    """Что доставляется в Telegram (clip_deliveries.kind)."""

    CLIP = "clip"
    HIGHLIGHT = "highlight"


class ClipDeliveryStatus(StrEnum):
    """Статус доставки в Telegram (clip_deliveries.status), спека — docs/clips.md.

    ``pending`` — брокер ещё не принял команду (или строка ждёт паузу после
    ошибки); ``sent`` — PUBACK получен, ждём результат TG-сервиса;
    ``success`` / ``failed`` — финальные.
    """

    PENDING = "pending"
    SENT = "sent"
    SUCCESS = "success"
    FAILED = "failed"
