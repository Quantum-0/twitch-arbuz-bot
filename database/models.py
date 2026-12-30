import json
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    event,
    false,
    func,
    text,
    true,
)
from sqlalchemy import (
    inspect as sa_inspect,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from database.encrypted_string import EncryptedString
from utils.cryptography import decrypt_value, encrypt_value


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "twitch_bot_users"
    __table_args__ = (
        # GIN-индекс pg_trgm для нечёткого поиска по логину (utils/user_search.py);
        # объявлен в метаданных, чтобы alembic autogenerate не пытался его дропать.
        Index(
            "ix_twitch_bot_users_login_trgm",
            "login_name",
            postgresql_using="gin",
            postgresql_ops={"login_name": "gin_trgm_ops"},
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    twitch_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    login_name: Mapped[str] = mapped_column(String, unique=True, index=True)
    profile_image_url: Mapped[str] = mapped_column(String)
    followers_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    in_beta_test: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    # role: Mapped[str] = mapped_column(
    #     String, default=None, nullable=True,
    # ) # default, beta-tester, owner, donater
    donated: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    interacted_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default="2026-01-01 00:00:00",
        nullable=False,
    )

    overlays_last_usage: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    # Per-user секретный ключ для оверлеев (temp-commands auth, slovotron webhook_secret).
    # Для существующих пользователей лениво генерируется из slovotron_secret (uuid3);
    # новые получают случайный uuid4. Сбрасывается кнопкой в панели управления.
    overlay_secret: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)

    total_deposited: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), server_default="0", nullable=False
    )

    total_spent: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), server_default="0", nullable=False
    )

    # Факт согласия с использованием cookies (ФЗ-152): дата принятия.
    # NULL = согласие ещё не зафиксировано. Для анонимов согласие хранится только в localStorage.
    cookie_consent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # Дата последнего закрытия/перехода по boosty-предложению. Не показываем предложение минимум месяц.
    boosty_dismissed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # Счётчик переходов на boosty со страницы Сервиса (грубая оценка факта подписки).
    boosty_clicks: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Зафолловлен ли пользователь на канал создателя бота (quantum075) в Twitch.
    # NULL = ещё не проверено; True/False — результат проверки через Twitch API.
    followed_to_admin: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)

    # Вычисляемый баланс
    balance: Mapped[Decimal] = mapped_column(Numeric(12, 2), Computed(total_deposited - total_spent))

    _access_token: Mapped[str | None] = mapped_column("access_token", String, nullable=True)
    _refresh_token: Mapped[str | None] = mapped_column("refresh_token", String, nullable=True)
    # Срок действия Twitch access token (UTC, без timezone). None — старые токены до миграции.
    twitch_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    # Связи
    settings: Mapped["TwitchUserSettings"] = relationship(
        "TwitchUserSettings",
        uselist=False,
        back_populates="user",
        cascade="all, delete",
    )
    memealerts: Mapped["MemealertsSettings"] = relationship(
        "MemealertsSettings",
        uselist=False,
        back_populates="user",
        cascade="all, delete",
    )
    links: Mapped["Links"] = relationship(
        "Links",
        uselist=False,
        back_populates="user",
        cascade="all, delete",
    )
    tts: Mapped["TTSSettings | None"] = relationship(
        "TTSSettings",
        uselist=False,
        back_populates="user",
        cascade="all, delete",
    )
    telegram: Mapped["TelegramSettings | None"] = relationship(
        "TelegramSettings",
        uselist=False,
        back_populates="user",
        cascade="all, delete",
    )
    riot: Mapped["RiotAccount | None"] = relationship(
        "RiotAccount",
        uselist=False,
        back_populates="user",
        cascade="all, delete",
    )
    boosty: Mapped["BoostySupporter | None"] = relationship(
        "BoostySupporter",
        uselist=False,
        back_populates="user",
        cascade="all, delete",
    )
    star_images: Mapped[list["StarImage"]] = relationship(
        "StarImage",
        back_populates="user",
        cascade="all, delete",
    )
    likes_given: Mapped[list["UserLike"]] = relationship(
        "UserLike",
        foreign_keys="UserLike.from_user_id",
        back_populates="from_user",
        cascade="all, delete-orphan",
    )
    likes_received: Mapped[list["UserLike"]] = relationship(
        "UserLike",
        foreign_keys="UserLike.to_user_id",
        back_populates="to_user",
        cascade="all, delete-orphan",
    )

    @property
    def access_token(self) -> str:
        return decrypt_value(self._access_token)  # type: ignore

    @access_token.setter
    def access_token(self, value: str) -> None:
        encrypted_value = encrypt_value(value)
        if not encrypted_value:
            raise ValueError("encrypt_value returned empty result")
        self._access_token = encrypted_value

    @property
    def refresh_token(self) -> str:
        return decrypt_value(self._refresh_token)  # type: ignore

    @refresh_token.setter
    def refresh_token(self, value: str) -> None:
        encrypted_value = encrypt_value(value)
        if not encrypted_value:
            raise ValueError("encrypt_value returned empty result")
        self._refresh_token = encrypted_value

    def __repr__(self):
        # sentry/GlitchTip сериализует неизвестные объекты через repr — без него в
        # ивентах видно только <database.models.User object at 0x...>.
        return f"<User id={self.id} twitch_id='{self.twitch_id}' login='{self.login_name}'>"

    @property
    def boosty_offer_eligible(self) -> bool:
        """Whether the user has had enough time and product usage to see the support prompt."""
        # Подписчикам Boosty (флаг «Подписан» реестра, docs/boosty.md) предложение не показываем.
        # Связь приходит eager из services.users.USER_RELATIONS; у объекта вне загрузчика она
        # может быть не загружена — ленивую загрузку в async не тянем, считаем «не подписчик».
        if "boosty" not in sa_inspect(self).unloaded and self.boosty is not None and self.boosty.is_subscribed:
            return False
        if self.created_at > datetime.now() - timedelta(hours=3):
            return False

        enabled_setting = any(
            bool(getattr(self.settings, column.name))
            for column in self.settings.__table__.columns
            if column.name.startswith("enable_")
        )
        return bool(
            enabled_setting
            or self.overlays_last_usage is not None
            or self.memealerts.access_token
            or self.settings.ai_sticker_reward_id
            or (self.tts is not None and self.tts.enabled)
        )


class UserLike(Base):
    __tablename__ = "user_likes"
    __table_args__ = (
        PrimaryKeyConstraint("from_user_id", "to_user_id", name="pk_user_likes"),
        Index("ix_user_likes_from_user_id", "from_user_id"),
        Index("ix_user_likes_to_user_id", "to_user_id"),
        CheckConstraint("from_user_id <> to_user_id", name="ck_user_likes_not_self"),
    )

    from_user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("twitch_bot_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    to_user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("twitch_bot_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    from_user: Mapped["User"] = relationship("User", foreign_keys=[from_user_id], back_populates="likes_given")
    to_user: Mapped["User"] = relationship("User", foreign_keys=[to_user_id], back_populates="likes_received")


class TwitchUserSettings(Base):
    __tablename__ = "twitch_user_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("twitch_bot_users.id", ondelete="CASCADE"), nullable=False)

    enable_chat_bot: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    enable_pasta: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_tg_link: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_ds_link: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_tiktok_link: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_youtube_link: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_memealerts_link: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_links_command: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_steam_link: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    enable_bite: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_lick: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_feed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_boop: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_pat: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_hug: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_bonk: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_scratch: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    enable_banana: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_treat: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_dice: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_tail: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_whoami: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_lurk: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    enable_riot: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_pants: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    enable_horny_good: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_horny_bad: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    enable_pyramid: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_pyramid_breaker: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    enable_shoutout_on_raid: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )

    enable_category: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    # Riot Games — LoL / TFT / VALORANT (docs/riot.md). Работают только при
    # привязанном аккаунте (User.riot). Колонка enable_riot выше — другая фича,
    # к этим командам отношения не имеет.
    enable_riot_rank: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_riot_tag: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_riot_match: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_riot_recent: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_riot_mains: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_riot_last: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    enable_riot_party: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    personal_pasta: Mapped[str] = mapped_column(String, default=None, nullable=True)

    memealerts_link: Mapped[str] = mapped_column(  # TODO: перенести в линкс по аналогии с другими
        String,
        default=None,
        nullable=True,
    )

    ai_sticker_reward_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    ai_stickers_show_in_profile: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    ai_reference_show_in_profile: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    ai_sticker_model: Mapped[str] = mapped_column(String, default="flare", server_default="flare", nullable=False)
    ai_reference_usage_policy: Mapped[str] = mapped_column(
        String, default="with_my_character", server_default="with_my_character", nullable=False
    )
    ai_reference_allow_on_other_channels: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    ai_require_own_character: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )

    # Серверный дефолт — true, как в миграции, добавившей колонку (b7b5e3d6f5a1), и как Python-дефолт.
    allow_shared_chat: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(), nullable=False)
    chatbot_default_target_behaviour: Mapped[str] = mapped_column(
        String,
        default="tip",
        server_default="tip",
        nullable=False,
    )

    user: Mapped["User"] = relationship("User", back_populates="settings")


class MemealertsSettings(Base):
    __tablename__ = "memealerts_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("twitch_bot_users.id", ondelete="CASCADE"), nullable=False)
    memealerts_reward: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    coins_for_reward: Mapped[int] = mapped_column(
        "coins_for_reward", Integer, nullable=False, server_default="2", default=2
    )
    # Склонения названия валюты канала. ``ma_*`` — автоматические значения из
    # Memealerts: синхронизация (OAuth-callback) пишет только их и никогда не
    # трогает пользовательские. ``*_override`` — значения, введённые стримером
    # на /panel/memealerts (MA часто криво склоняет выдуманные названия).
    # Эффективное значение — property ``memecoin_name_*`` = override или ma_
    # или None; читатели (чат-сообщение, заголовок награды, панель) работают
    # с property, ничего не зная о разделении.
    ma_memecoin_name_genitive: Mapped[str | None] = mapped_column(
        "ma_memecoin_name_genitive", String, nullable=True, default=None
    )
    ma_memecoin_name_accusative: Mapped[str | None] = mapped_column(
        "ma_memecoin_name_accusative", String, nullable=True, default=None
    )
    ma_memecoin_name_genitive_multiple: Mapped[str | None] = mapped_column(
        "ma_memecoin_name_genitive_multiple", String, nullable=True, default=None
    )
    ma_memecoin_name_accusative_multiple: Mapped[str | None] = mapped_column(
        "ma_memecoin_name_accusative_multiple", String, nullable=True, default=None
    )
    memecoin_name_genitive_override: Mapped[str | None] = mapped_column(
        "memecoin_name_genitive_override", String(32), nullable=True, default=None
    )
    memecoin_name_accusative_override: Mapped[str | None] = mapped_column(
        "memecoin_name_accusative_override", String(32), nullable=True, default=None
    )
    memecoin_name_genitive_multiple_override: Mapped[str | None] = mapped_column(
        "memecoin_name_genitive_multiple_override", String(32), nullable=True, default=None
    )
    memecoin_name_accusative_multiple_override: Mapped[str | None] = mapped_column(
        "memecoin_name_accusative_multiple_override", String(32), nullable=True, default=None
    )

    @property
    def memecoin_name_genitive(self) -> str | None:
        return self.memecoin_name_genitive_override or self.ma_memecoin_name_genitive

    @property
    def memecoin_name_accusative(self) -> str | None:
        return self.memecoin_name_accusative_override or self.ma_memecoin_name_accusative

    @property
    def memecoin_name_genitive_multiple(self) -> str | None:
        return self.memecoin_name_genitive_multiple_override or self.ma_memecoin_name_genitive_multiple

    @property
    def memecoin_name_accusative_multiple(self) -> str | None:
        return self.memecoin_name_accusative_multiple_override or self.ma_memecoin_name_accusative_multiple

    access_token: Mapped[str | None] = mapped_column("access_token", EncryptedString, nullable=True, default=None)
    refresh_token: Mapped[str | None] = mapped_column("refresh_token", EncryptedString, nullable=True, default=None)
    token_expires_at: Mapped[datetime | None] = mapped_column("token_expires_at", DateTime, nullable=True, default=None)
    token_refresh_expires_at: Mapped[datetime | None] = mapped_column(
        "token_refresh_expires_at", DateTime, nullable=True, default=None
    )
    token_created_at: Mapped[datetime | None] = mapped_column("token_created_at", DateTime, nullable=True, default=None)
    token_scopes: Mapped[str | None] = mapped_column("token_scopes", String, nullable=True, default=None)

    user: Mapped["User"] = relationship("User", back_populates="memealerts")


class MemealertsSupporters(Base):
    __tablename__ = "memealerts_supporters"

    id: Mapped[str] = mapped_column(String, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, index=True)
    link: Mapped[str] = mapped_column(String, index=True)

    __table_args__ = (
        # Индекс на LOWER(name)
        Index("idx_memealerts_supporters_lower_name", func.lower(name)),
        # Индекс на LOWER(link) — также необходим для вашего sa.or_ запроса
        Index("idx_memealerts_supporters_lower_link", func.lower(link)),
    )


class PantsDeny(Base):
    __tablename__ = "pants_deny"

    # id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, primary_key=True)  # in lower case


class Chatter(Base):
    """Справочник чаттеров Twitch: twitch-id → login/display_name.

    Чаттер — любой писавший в чат, не обязательно пользователь сайта (FK на
    ``twitch_bot_users`` не нужен). Заполняется лениво — только теми, кто попал
    в события фич (розыгрыш трусов: target при старте, winner при финале), чтобы
    рейтинги отдавали имена без запросов к Twitch API. ``login``/``display_name``
    обновляются upsert'ом — Twitch-ники меняются.
    """

    __tablename__ = "chatters"

    # autoincrement=False: twitch_id — внешний идентификатор, не суррогатный
    twitch_id: Mapped[int] = mapped_column(BigInteger, autoincrement=False, primary_key=True)
    login: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)


class PantsCurrent(Base):
    """Какую пару трусов чаттер носит сейчас (вид = коды ``utils/pants.py``).

    ``updated_at`` — момент последней смены вида (команда ``!сменитьтрусы``,
    первая генерация или недельный авто-ресет): пара старше
    ``PANTS_STYLE_RESET_AFTER_DAYS`` дней тихо перегенерируется при следующем
    розыгрыше её владельца.
    """

    __tablename__ = "pants_current"

    chatter_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chatters.twitch_id", ondelete="CASCADE"), primary_key=True
    )
    color: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    adj: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    noun: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("(now() at time zone 'utc')"), nullable=False
    )


class PantsTransfer(Base):
    """Иммутабельный журнал передач трусов: одна строка = один выигранный розыгрыш.

    Транзакции финальны — колонки обновления нет. ``color/adj/noun`` — **снапшот**
    вида пары на момент передачи (коды ``utils/pants.py``): если владелец потом
    сменил трусы, у украденной пары останется старый вид. ``channel_id`` — int
    twitch-ID канала (join с ``users`` делается в приложении через str-конверсию).
    ``winner == target`` — выиграл собственные трусы.
    """

    __tablename__ = "pants_transfers"
    __table_args__ = (
        Index("ix_pants_transfers_channel_created", "channel_id", "created_at"),
        Index("ix_pants_transfers_winner_created", "winner_chatter_id", "created_at"),
        Index("ix_pants_transfers_target_created", "target_chatter_id", "created_at"),
        Index("ix_pants_transfers_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    target_chatter_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chatters.twitch_id", ondelete="CASCADE"), nullable=False
    )
    winner_chatter_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chatters.twitch_id", ondelete="CASCADE"), nullable=False
    )
    color: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    adj: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    noun: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    participants_count: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("(now() at time zone 'utc')"), nullable=False
    )


class GeneratedImage(Base):
    __tablename__ = "generated_image"

    id: Mapped[uuid.UUID] = mapped_column(UUID(True), primary_key=True, default=uuid.uuid4)
    prompt: Mapped[str] = mapped_column(String, index=True, nullable=False)

    by_chatter: Mapped[str] = mapped_column(String)
    on_channel: Mapped[int] = mapped_column(Integer, index=True)

    image: Mapped[str | None] = mapped_column(String, nullable=True)  # deprecated, remove later

    file_id: Mapped[uuid.UUID] = mapped_column(UUID(True))
    shown_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=None, nullable=True)
    cost: Mapped[float] = mapped_column(
        Float,
        server_default="0",
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        nullable=False,
        index=True,
    )


class CharacterInfo(Base):
    __tablename__ = "character_info"

    id: Mapped[uuid.UUID] = mapped_column(UUID(True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    file_id: Mapped[uuid.UUID | None] = mapped_column(UUID(True), nullable=True)
    approved: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None, server_default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        nullable=False,
        index=True,
    )


class RaidPasta(Base):
    __tablename__ = "twitch_pasta"

    id: Mapped[uuid.UUID] = mapped_column(UUID(True), primary_key=True, default=uuid.uuid4)
    text: Mapped[str] = mapped_column(String, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class Links(Base):
    __tablename__ = "links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("twitch_bot_users.id", ondelete="CASCADE"), nullable=False)
    telegram: Mapped[str] = mapped_column(
        String,
        default=None,
        nullable=True,
    )
    youtube: Mapped[str] = mapped_column(
        String,
        default=None,
        nullable=True,
    )
    discord: Mapped[str] = mapped_column(
        String,
        default=None,
        nullable=True,
    )
    memealerts: Mapped[str] = mapped_column(
        String,
        default=None,
        nullable=True,
    )
    tiktok: Mapped[str] = mapped_column(
        String,
        default=None,
        nullable=True,
    )
    # Steam OpenID: steamID64 (например, 76561198073593788). NULL — Steam не привязан.
    steam_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # profileurl из ISteamUser/GetPlayerSummaries (например,
    # https://steamcommunity.com/profiles/76561198073593788/ или .../id/customname/).
    steam: Mapped[str | None] = mapped_column(String, nullable=True, default=None)

    user: Mapped["User"] = relationship("User", back_populates="links")


# Дефолтная матрица разрешений TTS: 6 ролей × 4 триггера.
# Награда не входит в матрицу — доступна всем, если создана.
# Единый каноничный источник: миграция и ORM server_default используют этот dict.
DEFAULT_TTS_PERMISSIONS: dict[str, Any] = {
    "roles": {
        "streamer": {"all": False, "all_no_replies": False, "streamer_tag": False, "command": True},
        "moderator": {"all": False, "all_no_replies": False, "streamer_tag": True, "command": True},
        "vip": {"all": False, "all_no_replies": False, "streamer_tag": False, "command": True},
        "subscriber": {"all": False, "all_no_replies": False, "streamer_tag": False, "command": True},
        "bot": {"all": False, "all_no_replies": False, "streamer_tag": False, "command": False},
        "chatter": {"all": False, "all_no_replies": False, "streamer_tag": False, "command": False},
    },
}

# JSON-литерал для server_default ORM (dollar-quoting чтобы не экранировать кавычки).
_DEFAULT_TTS_PERMS_JSON = json.dumps(DEFAULT_TTS_PERMISSIONS, ensure_ascii=False)
_DEFAULT_TTS_PERMS_SERVER_DEFAULT = text(f"$${_DEFAULT_TTS_PERMS_JSON}$$::jsonb")


class TTSSettings(Base):
    """Настройки TTS-оверлея для стримера (1:1 с User, lazy-создание).

    Строка НЕ создаётся при регистрации пользователя — только когда стример
    реально начинает настраивать TTS. До этого используются дефолты (см.
    ``utils/tts.py:get_tts_settings`` / ``ensure_tts_settings``).

    ``user_id`` — первичный ключ (отдельного суррогатного ``id`` нет, чтобы
    не плодить sequence/счётчики и держать строгую 1:1).
    """

    __tablename__ = "tts_settings"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("twitch_bot_users.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    tts_reward_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    read_username: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    # Матрица разрешений 6 ролей × 4 триггера.
    # Структура: {"roles": {"<role>": {"all","all_no_replies","streamer_tag","command"}}}
    permissions: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=DEFAULT_TTS_PERMISSIONS, server_default=_DEFAULT_TTS_PERMS_SERVER_DEFAULT
    )
    cooldown_per_user: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    cooldown_per_channel: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    max_length: Mapped[int] = mapped_column(Integer, default=500, server_default="500", nullable=False)
    model: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    external_key: Mapped[str | None] = mapped_column(String, nullable=True, default=None, unique=True)

    user: Mapped["User"] = relationship("User", back_populates="tts")


class Statistics(Base):
    """10-минутные бакеты агрегированных метрик мониторинга сервиса.

    Группа ключа (``bucket_ts``, ``type``, ``subtype``, ``channel_id``) уникальна
    (см. ``statistics_pk`` с ``NULLS NOT DISTINCT`` — иначе ``channel_id=NULL``
    не схлопывался бы при ``ON CONFLICT DO UPDATE``). ``subtype`` для метрик без
    разделения хранится как пустая строка (``""``), а не NULL.
    """

    __tablename__ = "statistics"
    __table_args__ = (
        # Уникальный индекс-«первичный ключ» с NULLS NOT DISTINCT, чтобы строки
        # с channel_id=NULL участвовали в ON CONFLICT DO UPDATE (регулярный PG PK
        # считает NULL-ы различными и не отрабатывал бы конфликты). Суррогатный
        # ``id`` ниже нужен только чтобы SQLAlchemy-маппер собрался.
        Index(
            "statistics_pk",
            "bucket_ts",
            "type",
            "subtype",
            "channel_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_statistics_type_bucket", "type", "bucket_ts"),
        Index("ix_statistics_bucket_ts", "bucket_ts"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bucket_ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        doc="Начало 10-минутного бакета (UTC, округлено вниз).",
    )
    type: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        doc="message_incoming | message_outgoing | reward_memecoins | reward_ai_stickers | command_handled",
    )
    subtype: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="",
        server_default="",
        doc="Для reward_*: received/succeed/failed/duplicate/failed_on_moderation/success "
        "(duplicate — повторная доставка вебхука, отфильтрованная дедупом); "
        "для command_handled — имя команды; иначе пустая строка.",
    )
    channel_id: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
        default=None,
        doc="twitch_id канала (на будущее для разбивки по каналам). В MVP всегда NULL — тотал по сервису.",
    )
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    sum_ms: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
        default=0,
        server_default="0",
        doc=(
            "Сумма миллисекунд для timing-метрик (например, message_processing_time): "
            "count — число замеров, sum_ms — суммарное время. avg = sum_ms / count. "
            "Для count-метрик остаётся 0/NULL."
        ),
    )


class ServerMetric(Base):
    """Агрегированные метрики нагрузки хоста (6-часовые окна) для страницы «Сервер».

    Коллектор (``services/server_metrics.py``) раз в 5 минут снимает сэмпл нагрузки
    хоста через read-only маунты (``/:/host:ro``, ``/proc:/host/proc:ro`` — паттерн
    node-exporter) и буферизует сэмплы в Redis, а раз в 6 часов агрегирует их в одну
    строку этой таблицы: avg/max для CPU и load average, последнее наблюдение для
    диска/RAM, сумма дельт для сети. ``NULL`` в колонке — данных за окно не было
    (например, все тики без предыдущих кумулятивных каунтеров после рестарта).
    """

    __tablename__ = "server_metrics"
    __table_args__ = (
        # Одно 6-часовое окно — одна строка; уникальность нужна для идемпотентного
        # повторного flush (ON CONFLICT DO NOTHING).
        Index("server_metrics_bucket_ts_key", "bucket_ts", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bucket_ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        doc="Начало 6-часового окна агрегации (UTC, кратно 6 часам).",
    )
    cpu_avg: Mapped[float | None] = mapped_column(Float, nullable=True, doc="Средняя загрузка CPU за окно, %.")
    cpu_max: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        doc="Пиковая загрузка CPU за окно (max по 5-минутным сэмплам), %.",
    )
    load1_avg: Mapped[float | None] = mapped_column(Float, nullable=True, doc="Средний load average (1 мин) за окно.")
    load5_avg: Mapped[float | None] = mapped_column(Float, nullable=True, doc="Средний load average (5 мин) за окно.")
    load15_avg: Mapped[float | None] = mapped_column(Float, nullable=True, doc="Средний load average (15 мин) за окно.")
    load5_max: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        doc="Пиковый load average (5 мин) за окно (max по 5-минутным сэмплам).",
    )
    mem_used_percent: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        doc="Занятая RAM, % (последнее наблюдение окна).",
    )
    disk_used_percent: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        doc="Занятый диск, % (последнее наблюдение окна).",
    )
    disk_free_gb: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        doc="Свободное место на диске, ГБ (последнее наблюдение окна).",
    )
    net_rx_mb: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        doc="Принято сетью (трафик сервиса, rx) за окно, МБ.",
    )
    net_tx_mb: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        doc="Отправлено сетью (трафик сервиса, tx) за окно, МБ.",
    )


class Ban(Base):
    """Бан зрителя или стримера (подсистема банов, см. ``services/bans.py``).

    Ключи — twitch-ID (строки), а не внутренние ``User.id``: зритель может не
    быть пользователем сайта (нет FK на target), а бан канала должен пережить
    пересоздание строки ``User``. Логины хранятся денормализованно только для
    отображения (логин в Twitch может смениться).

    Уникальность ``(target_twitch_id, scope, channel_twitch_id)`` с
    ``NULLS NOT DISTINCT``: повторный бан того же человека в том же радиусе —
    upsert с мерджем ``features``. ``features`` — список значений
    ``schemas.enums.BanFeature``. Бан действует, пока ``expires_at`` не
    наступил (NULL — бессрочный).
    """

    __tablename__ = "bans"
    __table_args__ = (
        Index(
            "bans_target_scope_channel_key",
            "target_twitch_id",
            "scope",
            "channel_twitch_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_bans_channel_twitch_id", "channel_twitch_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    target_twitch_id: Mapped[str] = mapped_column(String, nullable=False)
    target_login: Mapped[str] = mapped_column(String, nullable=False)
    target_name: Mapped[str] = mapped_column(String, nullable=False)

    scope: Mapped[str] = mapped_column(String, nullable=False)
    # twitch_id канала для scope=channel; NULL для scope=global.
    channel_twitch_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    channel_login: Mapped[str | None] = mapped_column(String, nullable=True, default=None)

    features: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")

    reason: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)

    created_by_twitch_id: Mapped[str] = mapped_column(String, nullable=False)
    created_by_login: Mapped[str] = mapped_column(String, nullable=False)
    created_by_role: Mapped[str] = mapped_column(String, nullable=False)

    # naive-UTC: now() at time zone 'utc' не зависит от TimeZone сессии БД
    # (прямой func.now() писал бы локальное время сервера).
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("(now() at time zone 'utc')"), nullable=False
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)


class BalanceOperation(Base):
    """Операция по балансу стримера (начисление/списание, история для /balance-history).

    ``twitch_id`` — twitch-ID пользователя (не суррогатный ``User.id``): по нему
    джойнится выдача всех операций пользователя. ``amount`` при списании — полная
    сумма с наценкой сервиса (``cost * ai.cost_multiplier + ai.cost_single_call``).
    ``balance_after`` — снимок баланса сразу после операции (разбор споров).
    ``details`` — контекст: промпт/чаттер стикера, логин админа при пополнении.
    ``type``/``action`` — значения ``schemas.enums.BalanceOperationType`` /
    ``BalanceOperationAction`` (строками, как ``bans.features``).
    """

    __tablename__ = "balance_operations"
    __table_args__ = (
        Index("ix_balance_operations_twitch_created", "twitch_id", "created_at"),
        CheckConstraint("amount > 0", name="ck_balance_operations_amount_positive"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    twitch_id: Mapped[str] = mapped_column(
        String, ForeignKey("twitch_bot_users.twitch_id", ondelete="CASCADE"), nullable=False
    )

    type: Mapped[str] = mapped_column(String(16), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)

    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    balance_after: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)

    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True, default=None)

    # naive-UTC: now() at time zone 'utc' не зависит от TimeZone сессии БД
    # (прямой func.now() писал бы локальное время сервера).
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("(now() at time zone 'utc')"), nullable=False
    )


class MemealertsDeposit(Base):
    """Покупка мемкоинов через награду за баллы канала (история для /panel/memealerts).

    ``twitch_id`` — twitch-ID стримера-владельца награды (не суррогатный ``User.id``):
    по нему джойнится история канала. ``chatter_*`` — денормализованные данные
    зрителя, купившего награду (логин в Twitch может смениться — храним как было).
    ``memealerts_username`` — что зритель ввёл при выкупе (``user_input``): ник или
    24-hex ID на Memealerts. ``points_spent`` — цена награды на момент выкупа
    (NULL, если Helix не ответил); ``memecoins`` — ``coins_for_reward`` на момент
    выкупа. UNIQUE на ``redemption_id`` — дедупликация повторной доставки вебхука
    EventSub (дубль не начисляется и не записывается дважды).
    ``status``/``error`` — значения ``schemas.enums.MemealertsDepositStatus`` /
    ``MemealertsDepositError`` (строками, как ``balance_operations.type``).
    """

    __tablename__ = "memealerts_deposits"
    __table_args__ = (
        Index("memealerts_deposits_redemption_id_key", "redemption_id", unique=True),
        Index("ix_memealerts_deposits_twitch_id_id", "twitch_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    twitch_id: Mapped[str] = mapped_column(
        String, ForeignKey("twitch_bot_users.twitch_id", ondelete="CASCADE"), nullable=False
    )
    redemption_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)

    chatter_twitch_id: Mapped[str] = mapped_column(String, nullable=False)
    chatter_login: Mapped[str] = mapped_column(String(25), nullable=False)
    memealerts_username: Mapped[str] = mapped_column(String(200), nullable=False)

    points_spent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    memecoins: Mapped[int] = mapped_column(Integer, nullable=False)

    status: Mapped[str] = mapped_column(String(16), nullable=False)
    error: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # naive-UTC: now() at time zone 'utc' не зависит от TimeZone сессии БД
    # (прямой func.now() писал бы локальное время сервера).
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("(now() at time zone 'utc')"), nullable=False
    )


class UserAchievement(Base):
    """Полученная стримером ачивка (реестр — ``utils/achievements.py``).

    Строка существует только для **полученной** ачивки (``level >= 1``).
    ``twitch_id`` — twitch-ID пользователя (как у ``balance_operations``):
    по нему джойнятся все ачивки юзера. ``code`` — значение из
    ``utils.achievements.ACHIEVEMENTS``. ``level`` — текущий уровень
    (римская цифра на профиле); уровневые ачивки растут при пересчёте,
    одноуровневые всегда 1. Уровень только увеличивается — ачивка не может
    пропасть или понизиться (правило заморозки: достигнутый максимальный
    уровень источник больше не перепроверяет, см. ``services/achievements.py``).
    ``unlocked_at`` — момент получения (для ленивых — первый просмотр профиля
    после выполнения условия); ``updated_at`` — последнее повышение уровня.
    """

    __tablename__ = "user_achievements"
    __table_args__ = (Index("uq_user_achievements_twitch_code", "twitch_id", "code", unique=True),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    twitch_id: Mapped[str] = mapped_column(
        String, ForeignKey("twitch_bot_users.twitch_id", ondelete="CASCADE"), nullable=False
    )
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    level: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default="1")

    # naive-UTC: now() at time zone 'utc' не зависит от TimeZone сессии БД
    # (прямой func.now() писал бы локальное время сервера).
    unlocked_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("(now() at time zone 'utc')"), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)


class TelegramSettings(Base):
    """Настройки Telegram-интеграции для стримера (1:1 с User, lazy-создание).

    Строка НЕ создаётся при регистрации пользователя — только когда стример
    начинает настраивать Telegram-интеграцию. До этого используются дефолты.

    ``user_id`` — первичный ключ (отдельного суррогатного ``id`` нет, чтобы
    не плодить sequence/счётчики и держать строгую 1:1).

    Три независимых чата: stream (уведомления о стриме), clips (клипы),
    stickers (AI-стикеры). Каждый подключается отдельным deep-link flow.
    """

    __tablename__ = "telegram_settings"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("twitch_bot_users.id", ondelete="CASCADE"), primary_key=True
    )

    # ── Stream chat ──
    stream_chat_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    stream_chat_type: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    stream_chat_title: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    stream_connected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    # ── Clips chat ──
    clips_chat_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    clips_chat_type: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    clips_chat_title: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    clips_connected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    # ── Stickers chat ──
    stickers_chat_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    stickers_chat_type: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    stickers_chat_title: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    stickers_connected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    # ── Stream notifications ──
    stream_notification_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    stream_offline_behavior: Mapped[str] = mapped_column(String, default="keep", server_default="keep", nullable=False)
    stream_message_template: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    # Кнопки-ссылки под постом о начале стрима: список «Текст | ссылка» по кнопке в строке.
    # NULL — список по умолчанию, пустая строка — пост без кнопок (services/stream_buttons.py).
    stream_buttons: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    last_stream_message_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    stream_link_preview_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )
    stream_offline_message_template: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    # Кнопки-ссылки под сообщением об окончании: тот же формат, что stream_buttons.
    # NULL — список по умолчанию, пустая строка — без кнопок.
    stream_offline_buttons: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    # server_default="edit" оставлен без миграции: сырые SQL-insert'ы не используются,
    # ORM-дефолт для новых записей — silent (edit ≡ silent, см. docs/telegram.md).
    stream_restart_behavior: Mapped[str] = mapped_column(
        String, default="silent", server_default="edit", nullable=False
    )
    stream_restart_message_template: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    last_stream_offline_message_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Данные стрима на момент отправки поста о начале (streamer, login, title, category,
    # started_at): в конце стрима Get Streams уже пуст — брать их неоткуда, а текст об
    # окончании пишет название и длительность. Сбрасывается вместе с last_stream_message_id.
    last_stream_meta: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True, default=None)

    # ── Clips ──
    clips_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    clips_mode: Mapped[str] = mapped_column(String, default="all", server_default="all", nullable=False)
    clips_delivery: Mapped[str] = mapped_column(String, default="link", server_default="link", nullable=False)
    # Ориентация видео клипа: landscape | portrait (портретного варианта может не быть —
    # тогда уходит альбомный, см. services/clips_poller.py).
    clips_orientation: Mapped[str] = mapped_column(
        String, default="landscape", server_default="landscape", nullable=False
    )
    last_clip_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    # ── Яркие моменты (highlights) ──
    # Курсор дедупликации ярких моментов (аналог last_clip_date для клипов).
    last_highlight_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    # ── AI Stickers ──
    stickers_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    stickers_mode: Mapped[str] = mapped_column(String, default="photo", server_default="photo", nullable=False)

    # ── Chat mirroring (future, не реализуем в MVP) ──
    twitch_to_tg_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    tg_to_twitch_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    # ── Личный Telegram-аккаунт (приватные уведомления) ──
    # Telegram user id (он же chat_id личного чата с ботом) и username
    # (для отображения в панели; заполняется при привязке и может быть
    # None — username у TG-аккаунта бывает не задан).
    telegram_user_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    telegram_username: Mapped[str | None] = mapped_column(String, nullable=True, default=None)

    user: Mapped["User"] = relationship("User", back_populates="telegram")


class ClipDelivery(Base):
    """Журнал доставок клипов и ярких моментов в Telegram (спека — docs/clips.md).

    Строка создаётся поллером ДО отправки и меняет статус по подтверждениям:
    ``pending`` (брокер ещё не принял) → ``sent`` (PUBACK получен, ждём результат
    TG-сервиса) → ``success`` | ``failed``. Уникальность ``(user_id, kind, twitch_id)``
    — дедуп: один клип постится ровно один раз, повторы идут по той же строке
    (``request_id = clip:<id>``).
    """

    __tablename__ = "clip_deliveries"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "twitch_id", name="uq_clip_deliveries_user_kind_twitch"),
        Index("ix_clip_deliveries_user_id_id", "user_id", "id"),
        Index("ix_clip_deliveries_user_id_status", "user_id", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("twitch_bot_users.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    twitch_id: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    creator_name: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    # Шаблон превью Twitch с %{width}x%{height} — размеры подставляются при выдаче.
    thumbnail_url: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    # Когда клип создан на Twitch (naive UTC) — не путать с created_at строки.
    twitch_created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    message_id: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    message_link: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    # Когда TG-сервис подтвердил отправку (время результата).
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # До этого момента строка не берётся в работу (пауза после ошибки).
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # Данные для сборки поста: логин автора, категория, название стрима, длительность,
    # video_id/vod_offset и т.п. — чтобы повторная отправка не ходила в Twitch.
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("(now() at time zone 'utc')"), nullable=False
    )


class RiotAccount(Base):
    """Привязанный Riot-аккаунт стримера (docs/riot.md).

    Хранятся только идентификаторы: PUUID (ровно 78 символов) и Riot ID. Игровые
    данные (ранг, матчи, текущая игра) не сохраняются — только кэш RiotService
    в Redis. Строка удаляется при отвязке и вместе с пользователем.
    """

    __tablename__ = "riot_accounts"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("twitch_bot_users.id", ondelete="CASCADE"), primary_key=True
    )
    # Один Riot-аккаунт — один пользователь сайта.
    puuid: Mapped[str] = mapped_column(String(78), unique=True, nullable=False)
    game_name: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    tag_line: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
    # Региональный кластер (europe/americas/asia/sea) — где аккаунт нашёлся по Riot ID.
    region: Mapped[str] = mapped_column(String, nullable=False, default="europe", server_default="europe")
    # Платформы, где аккаунт играл (region/by-game и active-shards): без них нельзя
    # звать платформенные эндпоинты — None = в игру не играл.
    lol_platform: Mapped[str | None] = mapped_column(String(16), nullable=True, default=None)
    tft_platform: Mapped[str | None] = mapped_column(String(16), nullable=True, default=None)
    val_shard: Mapped[str | None] = mapped_column(String(16), nullable=True, default=None)
    # manual — по Riot ID (personal-ключ), rso — через Riot Sign On.
    linked_via: Mapped[str] = mapped_column(String(8), nullable=False, default="manual", server_default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    user: Mapped["User"] = relationship("User", back_populates="riot")

    @property
    def riot_id(self) -> str:
        """«GameName#TAG»; если имени нет — только PUUID."""
        if self.game_name and self.tag_line:
            return f"{self.game_name}#{self.tag_line}"
        return self.game_name or self.tag_line or self.puuid


class BoostySupporter(Base):
    """Бустер — пользователь сайта, который платит на Boosty (docs/boosty.md).

    Ручной реестр: API у Boosty нет, статус платящего вносит владелец на
    ``/admin/boosters``. Строка есть — бустер, строки нет — не бустер. У
    пользователя без строки (все, кто зарегистрирован до появления реестра)
    связь ``User.boosty`` равна ``None``, оплаченные флаги — выключены.
    ``user_id`` — пользователь сайта, он же первичный ключ (1:1, ``User.boosty``).
    Почту не храним: человек сопоставляется с кабинетом Boosty по нику
    ``boosty_name``.
    Флаги независимы: ``is_subscribed`` («Подписан» — полное расширение LurkMate
    и автозагрузка клипов) и ``water_bundle`` («Бандл „Вода“» — оверлей «Вода»).
    ``updated_at`` меняется при каждом UPDATE и задаёт порядок таблицы (свежие
    сверху). Строка не создаётся хуком ``after_insert`` пользователя — только
    вручную.
    """

    __tablename__ = "boosty_supporters"

    # Один пользователь сайта — одна строка реестра: первичный ключ — сам пользователь.
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("twitch_bot_users.id", ondelete="CASCADE"), primary_key=True
    )

    boosty_name: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    is_subscribed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    water_bundle: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)

    # naive-UTC: now() at time zone 'utc' не зависит от TimeZone сессии БД
    # (прямой func.now() писал бы локальное время сервера).
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("(now() at time zone 'utc')"), nullable=False
    )
    # onupdate — каждое UPDATE через SQLAlchemy (ORM и Core) ставит отметку заново.
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=text("(now() at time zone 'utc')"),
        onupdate=text("(now() at time zone 'utc')"),
        nullable=False,
    )

    user: Mapped["User"] = relationship("User", back_populates="boosty")


class StarImage(Base):
    """Своя картинка оверлея «Звёздочка» (docs/overlays.md) — платная функция бустеров.

    Одна строка — одна картинка пользователя, не больше ``MAX_IMAGES_PER_USER``
    (services/overlay_images.py): строка нужна для потолка и проверки владельца.
    Файл — WebP не больше 256×256 (статичный или анимированный) в S3 по ключу
    ``star-images/{id}.webp``; раздача — ``GET /files/star-images/{id}``.
    ``created_at`` — naive-UTC. Строка не создаётся хуком ``after_insert``
    пользователя — только загрузкой; удаляется вместе с ним.
    """

    __tablename__ = "star_images"

    id: Mapped[uuid.UUID] = mapped_column(UUID(True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("twitch_bot_users.id", ondelete="CASCADE"), nullable=False, index=True
    )

    # naive-UTC: now() at time zone 'utc' не зависит от TimeZone сессии БД.
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("(now() at time zone 'utc')"), nullable=False
    )

    user: Mapped["User"] = relationship("User", back_populates="star_images")


@event.listens_for(User, "after_insert")
def create_settings(mapper, connection, target):  # noqa: ARG001
    connection.execute(TwitchUserSettings.__table__.insert().values(user_id=target.id))  # noqa
    connection.execute(MemealertsSettings.__table__.insert().values(user_id=target.id))  # noqa
    connection.execute(Links.__table__.insert().values(user_id=target.id))  # noqa


"""move_links_to_separate_table
#
# Revision ID: <авто-id>
# Revises: <id_прошлой_миграции>
# Create Date: 2026-06-03
# """
# from alembic import op
# import sqlalchemy as sa
#
# # revision identifiers, used by Alembic.
# revision = '...'
# down_revision = '...'
# branch_labels = None
# depends_on = None
#
#
# def upgrade() -> None:
#     # Шаг 1: Создаем новую таблицу links
#     op.create_table(
#         'links',
#         sa.Column('id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
#         sa.Column('tg_link', sa.String(), nullable=True),
#         sa.Column('yt_link', sa.String(), nullable=True)
#     )
#
#     # Шаг 2: ПЕРЕНОС ДАННЫХ из settings в links
#     # Используем чистый SQL для надежности и скорости в PostgreSQL
#     op.execute("""
#         INSERT INTO links (id, tg_link, yt_link)
#         SELECT id, tg_link, yt_link
#         FROM settings
#         WHERE tg_link IS NOT NULL OR yt_link IS NOT NULL;
#     """)
#
#     # Шаг 3: Удаляем старые колонки из таблицы settings
#     op.drop_column('settings', 'tg_link')
#     op.drop_column('settings', 'yt_link')
#
#
# def downgrade() -> None:
#     # Откат миграции в случае проблем
#     # 1. Возвращаем колонки в settings
#     op.add_column('settings', sa.Column('tg_link', sa.String(), nullable=True))
#     op.add_column('settings', sa.Column('yt_link', sa.String(), nullable=True))
#
#     # 2. Переносим данные обратно
#     op.execute("""
#         UPDATE settings s
#         SET tg_link = l.tg_link, yt_link = l.yt_link
#         FROM links l
#         WHERE s.id = l.id;
#     """)
#
#     # 3. Удаляем таблицу links
#     op.drop_table('links')
