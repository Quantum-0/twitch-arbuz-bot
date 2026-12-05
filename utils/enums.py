from enum import StrEnum


class UserRole(StrEnum):
    DEFAULT = "default"
    BETA_TESTER = "beta-tester"
    OWNER = "owner"


class SSEChannel(StrEnum):
    AI_STICKER = "ai-sticker"
    MESSAGE = "msg"
    HEAT = "heat"
    SLOVOTRON = "slovotron"
    TTS = "tts"
    TWITCH_EVENTS = "twitch-events"
    # Выкупы всех наград канала для приватного оверлея «Вода» (docs/overlays.md).
    REWARD = "reward"


# Тип EventSub-подписки на выкуп наград. Без reward_id в условии подписка покрывает
# все награды канала (services/reward_eventsub.py).
REWARD_REDEMPTION_SUB_TYPE = "channel.channel_points_custom_reward_redemption.add"


class MQTTTopic(StrEnum):
    """Топики MQTT для подписок (wildcard-паттерны как в EMQX)."""

    CHAT_MESSAGES = "twitch/+/message"
    REWARD_REDEMPTIONS = "twitch/+/reward-redemption"
    SLOVOTRON = "slovotron/+/+"
    TELEGRAM_CHAT_CONNECTED = "telegram/chat_connected"
    TELEGRAM_CHAT_DISCONNECTED = "telegram/chat_disconnected"
    TELEGRAM_RESULT = "telegram/result/+"
