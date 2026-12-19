"""Модель данных страницы профиля (``templates/profile.html``).

Ровно те поля, которые читает шаблон. Собирается в ``routers/web/pages.py:profile_page``
из ORM-объектов: у dataclass нет «лишних» атрибутов, поэтому опечатка в шаблоне
(как когда-то ``is_beta_tester`` вместо ``in_beta_test``) не пройдёт незамеченной —
мок каталога ``tests/front/pages.py`` строится из этого же класса.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class ProfileAchievement(Protocol):
    """Полученная ачивка на панели профиля (структурно — ``services.achievements.AchievementView``)."""

    @property
    def code(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def icon(self) -> str: ...

    @property
    def level(self) -> int: ...

    @property
    def roman(self) -> str | None: ...

    @property
    def unlocked_at(self) -> datetime: ...


@dataclass(frozen=True, slots=True)
class ProfileSettingsView:
    memealerts_link: str
    enable_chat_bot: bool
    ai_sticker_reward_id: str | None
    enable_shoutout_on_raid: bool


@dataclass(frozen=True, slots=True)
class ProfileLinksView:
    tiktok: str | None
    youtube: str | None
    telegram: str | None
    discord: str | None


@dataclass(frozen=True, slots=True)
class ProfileView:
    id: int
    twitch_id: str
    login_name: str
    profile_image_url: str
    created_at: datetime
    interacted_at: datetime
    donated: int
    in_beta_test: bool

    # Вычисляется на странице: лайки полученные/отданные, поставил ли зритель лайк.
    likes_count: int
    likes_given_count: int
    is_liked: bool
    # Кэшируемые данные Twitch: идёт ли стрим, число фолловеров.
    is_live: bool
    # Ранг twitchtracker.com; None — неизвестен (сторонний сервис не ответил или ещё не успел).
    tt_rank: int | None
    # Награда Memealerts выбрана, оверлеи открывались за последние 14 дней.
    memealerts_enabled: bool
    overlays_used_recently: bool

    settings: ProfileSettingsView
    links: ProfileLinksView
    achievements: Sequence[ProfileAchievement]
