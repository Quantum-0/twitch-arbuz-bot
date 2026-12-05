from datetime import datetime
from typing import Any, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import AnyHttpUrl, BaseModel, Field, model_validator

from config import settings


class RedemptionRewardSchema(BaseModel):
    """Вложенный объект reward в redemption-вебхуке.

    Объявляем только используемые поля (id, cost): title/prompt Twitch тоже
    присылает, но pydantic их игнорирует — меньше полей, меньше шансов упасть
    при изменении формата. Поля Optional: частичное изменение формата не должно
    ронять весь вебхук (422 = необработанный выкуп) — цена просто уйдёт в NULL.
    """

    id: UUID | None = None
    cost: int | None = None


class PointRewardRedemptionWebhookEventSchema(BaseModel):
    redemption_id: UUID = Field(..., alias="id")
    status: str = Field(..., examples=["unfulfilled"])
    user_id: int = Field(..., description="ID зрителя")
    user_name: str = Field(..., examples=["Quantum075"])
    user_input: str = Field(...)
    user_login: str = Field(..., examples=["quantum075"])
    reward: RedemptionRewardSchema | None = Field(
        None,
        description="Выкупленная награда; по документации Twitch присылается всегда, "
        "None — защита от будущих изменений формата (цена уйдёт в NULL)",
    )
    redeemed_at: datetime = Field(...)
    broadcaster_user_id: int = Field(...)
    broadcaster_user_name: str = Field(..., examples=["Quantum075"])
    broadcaster_user_login: str = Field(..., examples=["quantum075"])


class WebhookSubscriptionRewardRedemptionConditionSchema(BaseModel):
    reward_id: UUID = Field(...)
    broadcaster_user_id: int = Field(...)


class WebhookSubscriptionRaidConditionSchema(BaseModel):
    from_broadcaster_user_id: int | Literal[""] = Field(...)
    to_broadcaster_user_id: int | Literal[""] = Field(...)


class WebhookTransportSchema(BaseModel):
    method: str = Field(..., examples=["webhook"])
    callback: AnyHttpUrl = Field(..., examples=[str(settings.twitch.reward_redemption_webhook) + "/123"])


T = TypeVar("T", bound=BaseModel)


class WebhookSubscriptionSchema(BaseModel, Generic[T]):
    subscription_id: UUID = Field(..., alias="id")
    cost: int = Field(...)
    type: str = Field(
        ...,
        examples=[
            "channel.channel_points_custom_reward_redemption.add",
            "channel.raid",
        ],
    )
    status: str = Field(..., examples=["enabled"])
    version: int = Field(..., examples=[1])
    condition: T
    transport: WebhookTransportSchema
    created_at: datetime = Field(...)


class PointRewardRedemptionWebhookSchema(BaseModel):
    """Вебхук channel.channel_points_custom_reward_redemption.add.

    У подписки «на все награды» (SSE-канал reward, docs/overlays.md) в условии нет
    ``reward_id`` — Twitch присылает тогда ``subscription.condition`` только с
    ``broadcaster_user_id``. Обработчики читают id награды из ``condition``, поэтому
    для таких доставок подставляем туда ``event.reward.id``.
    """

    event: PointRewardRedemptionWebhookEventSchema
    subscription: WebhookSubscriptionSchema[WebhookSubscriptionRewardRedemptionConditionSchema]

    @model_validator(mode="before")
    @classmethod
    def _fill_missing_reward_id(cls, data: Any) -> Any:
        subscription = data.get("subscription") if isinstance(data, dict) else None
        event = data.get("event") if isinstance(data, dict) else None
        reward = event.get("reward") if isinstance(event, dict) else None
        if isinstance(subscription, dict) and isinstance(reward, dict):
            condition = subscription.get("condition")
            if isinstance(condition, dict) and not condition.get("reward_id") and reward.get("id"):
                condition["reward_id"] = reward["id"]
        return data


class TwitchChallengeSchema(BaseModel):
    challenge: str


class WebhookSubscriptionRevocationConditionSchema(BaseModel):
    """Condition из revocation-уведомления: состав полей зависит от типа подписки."""

    broadcaster_user_id: int | None = None
    to_broadcaster_user_id: int | Literal[""] | None = None
    from_broadcaster_user_id: int | Literal[""] | None = None
    user_id: int | None = None
    reward_id: UUID | None = None


class EventSubRevocationSchema(BaseModel):
    """Revocation-уведомление (Twitch-Eventsub-Message-Type: revocation).

    Twitch присылает только ``subscription`` без поля ``event``: подписка отозвана
    (``authorization_revoked`` — пользователь отозвал авторизацию приложения,
    ``user_removed`` — удалил аккаунт).
    """

    subscription: WebhookSubscriptionSchema[WebhookSubscriptionRevocationConditionSchema]


class RaidWebhookEventSchema(BaseModel):
    from_broadcaster_user_id: int = Field(...)
    from_broadcaster_user_name: str = Field(..., examples=["Quantum075"])
    from_broadcaster_user_login: str = Field(..., examples=["quantum075"])
    to_broadcaster_user_id: int = Field(...)
    to_broadcaster_user_name: str = Field(..., examples=["Quantum075"])
    to_broadcaster_user_login: str = Field(..., examples=["quantum075"])
    viewers: int = Field(...)


class RaidWebhookSchema(BaseModel):
    subscription: WebhookSubscriptionSchema[WebhookSubscriptionRaidConditionSchema]
    event: RaidWebhookEventSchema


class MessageFragmentCheermoteSchema(BaseModel):
    prefix: str
    bits: int
    tier: int


class MessageFragmentEmoteSchema(BaseModel):
    id: str
    emote_set_id: str
    owner_id: str
    format: list[str]


class MessageFragmentMentionSchema(BaseModel):
    user_id: str
    user_name: str
    user_login: str


class MessageFragmentSchema(BaseModel):
    type: str
    text: str
    cheermote: MessageFragmentCheermoteSchema | None
    emote: MessageFragmentEmoteSchema | None
    mention: MessageFragmentMentionSchema | None


class ChatMessageInnerSchema(BaseModel):
    text: str
    fragments: list[MessageFragmentSchema]


class ChatMessageBadge(BaseModel):
    set_id: str
    id: str
    info: str


class ChatMessageCheerMetadata(BaseModel):
    bits: int


class ChatMessageReplyMetadata(BaseModel):
    parent_message_id: str
    parent_message_body: str
    parent_user_id: str
    parent_user_name: str
    parent_user_login: str
    thread_message_id: str
    thread_user_id: str
    thread_user_name: str
    thread_user_login: str


class ChatMessageWebhookEventSchema(BaseModel):
    broadcaster_user_id: int = Field(...)
    broadcaster_user_login: str = Field(...)
    broadcaster_user_name: str = Field(...)
    chatter_user_id: int = Field(...)
    chatter_user_login: str = Field(...)
    chatter_user_name: str = Field(...)
    message_id: UUID = Field(...)
    message: ChatMessageInnerSchema = Field(...)
    color: str = Field(...)
    badges: list[ChatMessageBadge] = Field(...)
    cheer: ChatMessageCheerMetadata | None = Field(None)
    reply: ChatMessageReplyMetadata | None = Field(None)
    channel_points_custom_reward_id: str | None = Field(None)
    message_type: str = Field(...)
    source_broadcaster_user_id: int | None = Field(None)
    source_broadcaster_user_name: str | None = Field(None)
    source_broadcaster_user_login: str | None = Field(None)
    source_message_id: UUID | None = Field(None)
    source_badges: list[ChatMessageBadge] | None = Field(None)
    is_source_only: bool | None = Field(None)
    # Twitch НЕ присылает emotes в channel.chat.message v1 (эмуты — в message.fragments
    # с type="emote"). Поле — ожидание отключённого pyramid-хендлера; специально Any:
    # если Twitch когда-нибудь добавит emotes (в других событиях формат — список
    # {id, begin, end}), валидация не должна отвергнуть payload и потерять сообщение.
    emotes: Any | None = Field(None)


class WebhookSubscriptionChatMessageConditionSchema(BaseModel):
    broadcaster_user_id: int = Field(...)
    user_id: int = Field(...)


class ChatMessageSchema(BaseModel):
    subscription: WebhookSubscriptionSchema[WebhookSubscriptionChatMessageConditionSchema]
    event: ChatMessageWebhookEventSchema


class WebhookSubscriptionStreamConditionSchema(BaseModel):
    broadcaster_user_id: int = Field(...)


class StreamOnlineEventSchema(BaseModel):
    id: str = Field(...)
    broadcaster_user_id: int = Field(...)
    broadcaster_user_login: str = Field(...)
    broadcaster_user_name: str = Field(...)
    type: str = Field(...)
    started_at: datetime = Field(...)


class StreamOfflineEventSchema(BaseModel):
    broadcaster_user_id: int = Field(...)
    broadcaster_user_login: str = Field(...)
    broadcaster_user_name: str = Field(...)


class StreamOnlineSchema(BaseModel):
    subscription: WebhookSubscriptionSchema[WebhookSubscriptionStreamConditionSchema]
    event: StreamOnlineEventSchema


class StreamOfflineSchema(BaseModel):
    subscription: WebhookSubscriptionSchema[WebhookSubscriptionStreamConditionSchema]
    event: StreamOfflineEventSchema


class WebhookSubscriptionFollowConditionSchema(BaseModel):
    broadcaster_user_id: int = Field(...)
    moderator_user_id: int = Field(...)


class FollowWebhookEventSchema(BaseModel):
    user_id: int = Field(...)
    user_login: str = Field(...)
    user_name: str = Field(...)
    broadcaster_user_id: int = Field(...)
    broadcaster_user_login: str = Field(...)
    broadcaster_user_name: str = Field(...)
    followed_at: datetime = Field(...)


class FollowWebhookSchema(BaseModel):
    subscription: WebhookSubscriptionSchema[WebhookSubscriptionFollowConditionSchema]
    event: FollowWebhookEventSchema


class WebhookSubscriptionSubscribeConditionSchema(BaseModel):
    broadcaster_user_id: int = Field(...)


class SubscribeWebhookEventSchema(BaseModel):
    user_id: int = Field(...)
    user_login: str = Field(...)
    user_name: str = Field(...)
    broadcaster_user_id: int = Field(...)
    broadcaster_user_login: str = Field(...)
    broadcaster_user_name: str = Field(...)
    tier: str = Field(...)
    is_gift: bool = Field(...)


class SubscribeWebhookSchema(BaseModel):
    subscription: WebhookSubscriptionSchema[WebhookSubscriptionSubscribeConditionSchema]
    event: SubscribeWebhookEventSchema


class SubscriptionMessageWebhookEventSchema(BaseModel):
    user_id: int = Field(...)
    user_login: str = Field(...)
    user_name: str = Field(...)
    broadcaster_user_id: int = Field(...)
    broadcaster_user_login: str = Field(...)
    broadcaster_user_name: str = Field(...)
    tier: str = Field(...)
    cumulative_months: int = Field(...)
    streak_months: int | None = Field(None)
    duration_months: int = Field(...)


class SubscriptionMessageWebhookSchema(BaseModel):
    subscription: WebhookSubscriptionSchema[WebhookSubscriptionSubscribeConditionSchema]
    event: SubscriptionMessageWebhookEventSchema
