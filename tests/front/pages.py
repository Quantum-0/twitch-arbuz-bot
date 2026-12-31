"""Каталог мок-контекстов страниц — одна точка правды для фронтенда без бэка.

Используется:
  * тестами рендера шаблонов (tests/front/test_templates.py);
  * браузерными тестами (мини-сервер из server.py отдаёт страницы каталога);
  * дев-сервером без бэка (python -m tests.front.dev_server).

Здесь живёт изолированное Jinja2-окружение (те же глобалы, что у приложения:
static_url/site_url/is_staff) со StrictUndefined — рендер падает при обращении
к несуществующей переменной шаблона, а не молча выводит пустоту.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from fastapi.templating import Jinja2Templates
from jinja2 import StrictUndefined

from routers.web.pages import FAQ_SECTIONS, TTS_ROLE_ICONS, TTS_ROLE_LABELS, TTS_TRIGGER_KEYS
from schemas.profile import ProfileLinksView, ProfileSettingsView, ProfileView
from services import cache_reset
from services.achievements import AchievementView
from tests.front import api_mocks
from utils.template_globals import register_template_globals

# 1x1 прозрачный PNG — безопасная подстановка для аватарок/картинок.
AVATAR_PNG = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAf"
    "FcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

TEMPLATES_ENV = Jinja2Templates(directory="templates")
register_template_globals(TEMPLATES_ENV)
TEMPLATES_ENV.env.undefined = StrictUndefined


class MockRequest:
    """Минимальная замена starlette.Request для рендера шаблонов."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.url = base_url
        self.query_params: dict[str, str] = {}
        self.session: dict[str, Any] = {}


# ── Фабрики мок-объектов ─────────────────────────────────────────────────────

# Командные тумблеры чат-бота (templates/panel/chatbot.html).
_CHATBOT_TOGGLE_SETTINGS = [
    "enable_bite",
    "enable_lick",
    "enable_boop",
    "enable_pat",
    "enable_scratch",
    "enable_hug",
    "enable_banana",
    "enable_lurk",
    "enable_horny_good",
    "enable_tail",
    "enable_dice",
    "enable_bonk",
    "enable_pants",
    "enable_whoami",
    "enable_treat",
    "enable_feed",
    "enable_pasta",
    "enable_tg_link",
    "enable_ds_link",
    "enable_tiktok_link",
    "enable_youtube_link",
    "enable_memealerts_link",
    "enable_links_command",
    "enable_steam_link",
    "enable_category",
    # Riot Games (templates/panel/chatbot.html, категория «LoL / Valorant / TFT»)
    "enable_riot_rank",
    "enable_riot_tag",
    "enable_riot_match",
    "enable_riot_recent",
    "enable_riot_mains",
    "enable_riot_last",
    "enable_riot_party",
]


def make_settings(**overrides: Any) -> SimpleNamespace:
    settings: dict[str, Any] = {
        # чат-бот
        "enable_chat_bot": True,
        "allow_shared_chat": False,
        "chatbot_default_target_behaviour": "tip",
        "enable_shoutout_on_raid": False,
        # ИИ-стикеры (templates/ai_stickers.html)
        "ai_sticker_model": "mini",
        "ai_reference_usage_policy": "allow",
        "ai_stickers_show_in_profile": True,
        "ai_require_own_character": False,
        "ai_reference_show_in_profile": True,
        "ai_reference_allow_on_other_channels": True,
    }
    settings.update(dict.fromkeys(_CHATBOT_TOGGLE_SETTINGS, True))
    settings.update(overrides)
    return SimpleNamespace(**settings)


def make_user(**overrides: Any) -> SimpleNamespace:
    """Мок User с атрибутным покрытием base.html + страниц каталога."""
    user = SimpleNamespace(
        id=1,
        twitch_id=42,
        login_name="mock_user",
        profile_image_url=AVATAR_PNG,
        in_beta_test=False,
        balance=100,
        followers_count=10,
        boosty_dismissed_at=None,
        boosty_offer_eligible=False,
        followed_to_admin=False,
        settings=make_settings(),
        telegram=SimpleNamespace(telegram_user_id=None, telegram_username=None),
        links=SimpleNamespace(steam_id=None),
        riot=None,
    )
    for key, value in overrides.items():
        setattr(user, key, value)
    return user


def make_tts_settings(**overrides: Any) -> SimpleNamespace:
    tts = SimpleNamespace(
        enabled=True,
        read_username=True,
        model="neco-arc",
        max_length=300,
        cooldown_per_user=60,
        cooldown_per_channel=10,
        permissions=SimpleNamespace(roles={}),
        external_key="mock-key",
    )
    for key, value in overrides.items():
        setattr(tts, key, value)
    return tts


# ── Контексты страниц ────────────────────────────────────────────────────────


def _main(base_url: str) -> dict[str, Any]:
    # user=None явно: StrictUndefined строг даже к {% if user %} (в проде туда
    # просто не передают user, дефолтный Undefined молча даёт falsy).
    return {"request": MockRequest(base_url), "users_count": 1234, "user": None}


def _panel(base_url: str) -> dict[str, Any]:
    user = make_user(
        telegram=SimpleNamespace(telegram_user_id=99, telegram_username="mock_tg"),
        links=SimpleNamespace(steam_id="7656119"),
        riot=SimpleNamespace(
            riot_id="Eat Me OwO#MEOW", lol_platform="ru", tft_platform="ru", val_shard="eu", linked_via="manual"
        ),
    )
    return {
        "request": MockRequest(base_url),
        "user": user,
        "settings": user.settings,
        "memealerts": {
            "enabled_v2": True,
            "coins_for_reward": 10,
            "currency": ["мемкоина", "мемкоин", "мемкоинов", "мемкоины"],
            "currency_genitive": "мемкоина",
            "currency_multiple": "Мемкоины",
            # Форма редактирования склонений (структура как в _panel_context).
            "currency_edit": [
                {"key": "genitive", "label": "«начислены 2 …» (2-4 шт.)", "value": "", "placeholder": "мемкоина"},
                {"key": "accusative", "label": "«начислен 1 …» (1 шт.)", "value": "", "placeholder": "мемкоин"},
                {
                    "key": "genitive_multiple",
                    "label": "«начислено 5 …» (5+ шт.)",
                    "value": "",
                    "placeholder": "мемкоинов",
                },
                {
                    "key": "accusative_multiple",
                    "label": "«Получить …» (название награды)",
                    "value": "",
                    "placeholder": "Мемкоины",
                },
            ],
            "currency_overridden": False,
        },
        "slovotron_secret": "mock-secret",
        # Автозагрузка клипов — платная функция (pages._tg_clips_context): мок-пользователь — подписчик,
        # раздел клипов в /panel/telegram рабочий; закрытый раздел — страница /panel/telegram-locked.
        "tg_clips_enabled": True,
        "telegram_login_enabled": True,
        # Riot Games: закрытая бета, аккаунт привязан (категория команд разблокирована)
        "riot_beta": True,
        "riot_linked": True,
        "riot_manual_enabled": True,
        "riot_rso_enabled": False,
        # Бейджи главной /panel (panel.html).
        "hub": {"chatbot": True, "memealerts": True, "telegram": True},
        # Своя картинка оверлея «Звёздочка» (pages._star_images_context): мок-пользователь — не бустер.
        "star_images_enabled": False,
        "star_images": [],
        "star_images_limit": 10,
    }


def _panel_star_images(*, subscribed: bool, image_ids: list[str]) -> Callable[[str], dict[str, Any]]:
    """/panel/overlays от имени бустера со своими картинками «Звёздочки» (docs/overlays.md):
    флаг «Подписан» и список uuid приходят из pages._star_images_context."""

    def context(base_url: str) -> dict[str, Any]:
        return {
            **_panel(base_url),
            "star_images_enabled": subscribed,
            "star_images": image_ids,
        }

    return context


def _panel_telegram(*, clips_enabled: bool) -> Callable[[str], dict[str, Any]]:
    """/panel/telegram с рабочим разделом клипов (подписчик Boosty) и закрытым — серым, с предложением
    подписки (docs/clips.md): флаг «Подписан» приходит из pages._tg_clips_context."""

    def context(base_url: str) -> dict[str, Any]:
        return {**_panel(base_url), "tg_clips_enabled": clips_enabled}

    return context


# Параметры ссылки оверлея «Звёздочка» (routers/web/overlays.py:overlay_star): имя в запросе →
# (ключ контекста шаблона, тип). Значение ``image`` в проде уже проверено сервером.
_STAR_QUERY_PARAMS: dict[str, tuple[str, type]] = {
    "image": ("image", str),
    "pos": ("position", float),
    "size": ("size", int),
    "color": ("color", str),
    "length": ("length", float),
    "break_chance": ("break_chance", float),
}


def _overlay_star(base_url: str, query: dict[str, str] | None = None) -> dict[str, Any]:
    """Страница оверлея «Звёздочка» (overlays/star.html): параметры из ссылки, которую собирает
    карточка в /panel/overlays. Параметры запроса к мини-серверу разбираются как в роуте —
    без них дефолтная звёздочка (каркас базового шаблона не используется)."""
    context: dict[str, Any] = {
        "request": MockRequest(base_url),
        "channel_id": 42,
        "image": "star",
        "position": 0.5,
        "size": 16,
        "color": "#ffd45a",
        "length": 0.39,
        "break_chance": 0.015,
        "chat_control": False,
        "channel_name": "",
    }
    for name, value in (query or {}).items():
        key, caster = _STAR_QUERY_PARAMS.get(name, ("", None))
        if caster is not None:
            context[key] = caster(value)
    return context


def _tts(base_url: str) -> dict[str, Any]:
    return {
        "request": MockRequest(base_url),
        "user": make_user(),
        "tts": make_tts_settings(),
        "tts_roles": dict(TTS_ROLE_LABELS),
        "tts_role_icons": dict(TTS_ROLE_ICONS),
        "trigger_keys": list(TTS_TRIGGER_KEYS),
    }


def _panel_overlays_water(rewards: list[dict[str, Any]]) -> Callable[[str], dict[str, Any]]:
    """/panel/overlays от имени владельца приватного оверлея «Вода» (quantum075).

    В проде контекст карточки собирает ``pages._water_context``: награды — из
    Redis-кэша ручки /api/user/rewards, ``water_occupied`` — награды, занятые
    другими фичами бота (для оверлея выбирать нельзя).
    """

    def context(base_url: str) -> dict[str, Any]:
        panel = _panel(base_url)
        panel["user"].login_name = "quantum075"
        return {
            **panel,
            "water_rewards": rewards,
            "water_occupied": {api_mocks.REWARDS[2]["id"]: "мемкоины"},
        }

    return context


def _ai_stickers(base_url: str) -> dict[str, Any]:
    return {
        "request": MockRequest(base_url),
        "user": make_user(),
        "settings": make_settings(),
        "reference": SimpleNamespace(
            description="маленькая зелёная арбузная лисичка", approved=True, file_id="ref.png"
        ),
        "reference_upload_allowed": True,
        "ai_stickers": [],
    }


def _user_only(base_url: str) -> dict[str, Any]:
    return {"request": MockRequest(base_url), "user": make_user()}


def _clips_history(*, clips_enabled: bool) -> Callable[[str], dict[str, Any]]:
    """/clips-history открыт всем авторизованным; без флага «Подписан» над таблицей — пометка
    о подписке (routers/web/pages.py:clips_history_page)."""

    def context(base_url: str) -> dict[str, Any]:
        return {**_user_only(base_url), "tg_clips_enabled": clips_enabled}

    return context


def _overlay_water(base_url: str) -> dict[str, Any]:
    """Страница приватного оверлея «Вода»: параметры из ссылки, которую собирает
    карточка в /panel/overlays (каркас базового шаблона не используется)."""
    return {
        "request": MockRequest(base_url),
        "channel_id": 42,
        "reward_id": api_mocks.REWARDS[0]["id"],
        "secret": "mock-secret",
        "color": "1a94cc",
        "x": 0.5,
        "y": 0,
    }


def _dock_slovotron(base_url: str) -> dict[str, Any]:
    """Dock-панель словотрона (routers/web/obs_dock.py): секрет — в SSE-ссылке и в кнопках."""
    return {
        "request": MockRequest(base_url),
        "secret": "mock-secret",
        "user": SimpleNamespace(twitch_id=42, login_name="mock_streamer"),
    }


def _overlay_ai_sticker(base_url: str) -> dict[str, Any]:
    """Оверлей ИИ-стикеров — без секрета, как заведены ссылки в OBS у стримеров."""
    return {
        "request": MockRequest(base_url),
        "channel_id": 42,
        "sticker_lifetime": 30,
        "sticker_size": 192,
    }


def _overlay_tts(base_url: str) -> dict[str, Any]:
    """Оверлей TTS: канал без своих настроек — модель по умолчанию
    (routers/web/overlays.py:overlay_tts)."""
    return {
        "request": MockRequest(base_url),
        "channel_id": 42,
        "model": "neco-arc",
        "tts_speech_url": f"{base_url}overlay/tts/speech",
    }


def _overlay_halloween(base_url: str) -> dict[str, Any]:
    """Оверлей Halloween без ключа в ссылке: подписка EventSub и временные команды
    пропускаются, остаются SSE twitch-events и чат."""
    return {
        "request": MockRequest(base_url),
        "channel_id": 42,
        "channel_name": "mock_streamer",
    }


def _ui_demo(base_url: str) -> dict[str, Any]:
    return {"request": MockRequest(base_url), "user": None}


def _streamers(base_url: str) -> dict[str, Any]:
    return {"request": MockRequest(base_url), "user": make_user(), "streamers": []}


def _faq(base_url: str) -> dict[str, Any]:
    """Реальный контент FAQ (routers/web/pages.py): рендер-тесты проверяют и его Schema.org-разметку."""
    return {"request": MockRequest(base_url), "user": None, "faq_sections": FAQ_SECTIONS}


def _roadmap(base_url: str) -> dict[str, Any]:
    return {
        "request": MockRequest(base_url),
        "user": make_user(),
        "roadmap": [
            {"date": "Ноябрь 2026", "text": "Рефакторинг панели на веб-компоненты"},
            {"date": "Декабрь 2026", "text": "Что-нибудь ещё"},
        ],
        "todos": ["TODO из мока"],
    }


def _cmdlist(base_url: str) -> dict[str, Any]:
    return {
        "request": MockRequest(base_url),
        "user": make_user(),
        "streamer_name": "mock_user",
        "streamer_pic": AVATAR_PNG,
        "commands": [
            ("!кусь", "кусить, кус", "Укусить зрителя"),
            ("!обнять", "hug", "Обнять зрителя"),
        ],
        # Дисклеймер Riot под списком — только каналам, у которых есть Riot-команды.
        "riot_listed": False,
    }


_TWO_ACHIEVEMENTS = (
    # Панель «Достижения»: две ачивки, одна уровневая (римская II).
    AchievementView(
        code="easter_dots",
        name="Ловец точек",
        icon="achievements/easter_dots.svg",
        level=1,
        roman=None,
        unlocked_at=datetime(2026, 11, 1),
    ),
    AchievementView(
        code="memecoins_sold",
        name="Мем-магнат",
        icon="achievements/memecoins_sold.svg",
        level=2,
        roman="II",
        unlocked_at=datetime(2026, 10, 1),
    ),
)


def _profile(
    *,
    in_beta_test: bool = False,
    tt_rank: int | None = 42,
    achievements: Sequence[AchievementView] | None = None,
) -> Callable[[str], dict[str, Any]]:
    """Публичный профиль с ачивками: панель «Достижения» (server-side render).

    ``profile_user`` — та же модель, что собирает ``profile_page`` (schemas/profile.py):
    у dataclass нет полей, которых не знает шаблон, — опечатка в ключе больше не пройдёт.
    """
    profile_user = ProfileView(
        id=7,
        twitch_id="123456",
        login_name="mock_streamer",
        profile_image_url=AVATAR_PNG,
        created_at=datetime(2026, 1, 15, 12, 0),
        interacted_at=datetime(2026, 11, 1, 12, 0),
        donated=0,
        in_beta_test=in_beta_test,
        likes_count=3,
        likes_given_count=5,
        is_liked=False,
        is_live=False,
        tt_rank=tt_rank,
        memealerts_enabled=True,
        overlays_used_recently=True,
        settings=ProfileSettingsView(
            memealerts_link="mock_streamer",
            enable_chat_bot=True,
            ai_sticker_reward_id="11111111-1111-1111-1111-111111111111",
            enable_shoutout_on_raid=False,
        ),
        links=ProfileLinksView(
            tiktok="mock_tt",
            youtube="c/mock",
            telegram="mock_tg",
            discord="https://discord.gg/mock",
        ),
        # Панель «Достижения»: две ачивки, одна уровневая (римская II).
        achievements=list(_TWO_ACHIEVEMENTS if achievements is None else achievements),
    )

    def context(base_url: str) -> dict[str, Any]:
        return {
            "request": MockRequest(base_url),
            "user": None,
            "profile_user": profile_user,
            "profile_followers_count": 142,
            # Стикеры выключены: их секция лениво фетчит /api/profile/... —
            # для каталога профиля этот флоу не нужен.
            "ai_stickers_enabled": False,
            "reference": None,
        }

    return context


def _pants_channel(base_url: str) -> dict[str, Any]:
    return {"request": MockRequest(base_url), "user": make_user(), "channel_login": "mock_streamer"}


def _pants_collection(base_url: str) -> dict[str, Any]:
    """Коллекция чаттера /pants/collection/<login> (данные — мок /api/pants/collection/<login>)."""
    return {
        "request": MockRequest(base_url),
        "user": make_user(),
        "chatter_login": "mock_chatter",
        "chatter_name": "MockChatter",
    }


def _pants_collection_404(base_url: str) -> dict[str, Any]:
    """Страница 404 коллекции: незнакомый логин, картинка + случайные каналы."""
    return {
        "request": MockRequest(base_url),
        "user": make_user(),
        "channels": api_mocks.PANTS_NOT_FOUND_CHANNELS,
    }


def _admin(base_url: str) -> dict[str, Any]:
    """Админ-панель и её разделы: строки «Сброс кэша Redis» рендерятся из реестра групп.

    Раздел бустеров (/admin/boosters) получает только ``user``: строки реестра
    приходят из /api/admin/boosters в static/js/admin_boosters.js.
    """
    return {
        "request": MockRequest(base_url),
        "user": make_user(login_name="quantum075"),
        "cache_groups": cache_reset.GROUPS,
    }


@dataclass(frozen=True)
class PageSpec:
    url_path: str
    template: str
    context: Callable[[str], dict[str, Any]]
    # Страница, чей контекст зависит от параметров запроса (как у настоящих роутов): тогда
    # мини-сервер вместо ``context`` зовёт ``from_query`` с разобранной строкой запроса.
    from_query: Callable[[str, dict[str, str]], dict[str, Any]] | None = None


PAGES: tuple[PageSpec, ...] = (
    PageSpec("/", "main.html", _main),
    PageSpec("/panel", "panel.html", _panel),
    # Разделы панели: общий мок-контекст _panel (StrictUndefined требует
    # все переменные каркаса panel/base_section.html).
    PageSpec("/panel/chatbot", "panel/chatbot.html", _panel),
    PageSpec("/panel/memealerts", "panel/memealerts.html", _panel),
    PageSpec("/panel/telegram", "panel/telegram.html", _panel),
    # Раздел клипов — платная функция по подписке Boosty (docs/clips.md): без флага «Подписан»
    # раздел серый, управление выключено, сверху предложение подписки.
    PageSpec("/panel/telegram-locked", "panel/telegram.html", _panel_telegram(clips_enabled=False)),
    PageSpec("/panel/overlays", "panel/overlays.html", _panel),
    # Свои картинки «Звёздочки» (docs/overlays.md): бустер с тремя картинками (последняя — «гифка»)
    # и бустер после окончания подписки — картинки только удалить.
    PageSpec(
        "/panel/overlays-star-images",
        "panel/overlays.html",
        _panel_star_images(subscribed=True, image_ids=api_mocks.STAR_IMAGE_IDS),
    ),
    PageSpec(
        "/panel/overlays-star-images-lapsed",
        "panel/overlays.html",
        _panel_star_images(subscribed=False, image_ids=api_mocks.STAR_IMAGE_IDS[:2]),
    ),
    # Потолок достигнут (10 из 10): загрузка недоступна.
    PageSpec(
        "/panel/overlays-star-images-full",
        "panel/overlays.html",
        _panel_star_images(subscribed=True, image_ids=api_mocks.star_image_ids(10)),
    ),
    # Оверлей «Вода» видит только quantum075. Три награды из серверного рендера
    # — первые три из api_mocks.REWARDS (четвёртую фронт получает только от API).
    PageSpec("/panel/overlays-water", "panel/overlays.html", _panel_overlays_water(api_mocks.REWARDS[:3])),
    # Холодный кэш наград: карточка без вариантов, список дотягивает сам фронт.
    PageSpec("/panel/overlays-water-cold", "panel/overlays.html", _panel_overlays_water([])),
    PageSpec("/panel/other", "panel/other.html", _panel),
    PageSpec("/panel/tts", "tts.html", _tts),
    PageSpec("/panel/ai-stickers", "ai_stickers.html", _ai_stickers),
    PageSpec("/overlay/water", "overlays/water.html", _overlay_water),
    PageSpec("/overlay/star", "overlays/star.html", _overlay_star, from_query=_overlay_star),
    PageSpec("/overlay/ai-sticker", "overlays/imggen.html", _overlay_ai_sticker),
    PageSpec("/overlay/tts", "overlays/tts.html", _overlay_tts),
    PageSpec("/overlay/halloween", "overlays/halloween.html", _overlay_halloween),
    PageSpec("/dock/slovotron", "docks/slovotron.html", _dock_slovotron),
    PageSpec("/ui-demo", "ui-demo.html", _ui_demo),
    PageSpec("/streamers", "streamers.html", _streamers),
    PageSpec("/stats", "stats.html", _user_only),
    PageSpec("/flowviz", "flowviz.html", _user_only),
    PageSpec("/balance-history", "balance_history.html", _user_only),
    # История загрузки клипов: подписчику — без пометки, остальным — с предложением подписки.
    PageSpec("/clips-history", "clips_history.html", _clips_history(clips_enabled=True)),
    PageSpec("/clips-history-locked", "clips_history.html", _clips_history(clips_enabled=False)),
    PageSpec("/bans", "bans.html", _user_only),
    PageSpec("/admin", "admin.html", _admin),
    # Реестр бустеров Boosty (docs/boosty.md): каркас, данные — из /api/admin/boosters.
    PageSpec("/admin/boosters", "admin_boosters.html", _admin),
    PageSpec("/about", "about.html", _user_only),
    PageSpec("/faq", "faq.html", _faq),
    PageSpec("/kinda_roadmap", "roadmap.html", _roadmap),
    PageSpec("/cmdlist", "streamer-commands.html", _cmdlist),
    PageSpec("/profile/mock_streamer", "profile.html", _profile()),
    # Профиль бета-тестера: бейдж «β» (ранг twitchtracker ещё не подтянулся — кнопка без «Rank #»).
    PageSpec("/profile/beta_streamer", "profile.html", _profile(in_beta_test=True, tt_rank=None)),
    PageSpec("/pants", "pants_global.html", _user_only),
    PageSpec("/pants/collection/mock_chatter", "pants_collection.html", _pants_collection),
    PageSpec("/pants/collection/nobody", "pants_collection_404.html", _pants_collection_404),
    PageSpec("/pants/mock_streamer", "pants.html", _pants_channel),
)

PAGES_BY_PATH: dict[str, PageSpec] = {spec.url_path: spec for spec in PAGES}

# Смоук-маркеры: что обязано быть в отрендеренном HTML страницы.
PAGE_MARKERS: dict[str, tuple[str, ...]] = {
    "/panel": (
        "panel-hub",
        "/panel/chatbot",
        "/panel/memealerts",
        "/panel/telegram",
        "/panel/ai-stickers",
        "/panel/tts",
        "/panel/overlays",
        "/panel/other",
        "resizer.quantum0.ru",
        "cut.quantum0.ru",
    ),
    "/panel/chatbot": ("q0ui-switch", "command-category", "toggle-all-btn", "command-help", "cmd-category-links-grid"),
    "/panel/memealerts": ("q0ui-status-card", "coin-count", "memealerts-reward-btn", "reward-cost", "Название валюты"),
    "/panel/telegram": (
        "telegram-panel",
        "tg-link-btn",
        "tg-stream-notif-toggle",
        "tg-stream-buttons",
        "tg-offline-buttons",
        "tg-choice-row",
        "tg-clips-orientation",
        "tg-clips-history-link",
        "tg-stream-test-row",
        "tg-clips-test-row",
    ),
    "/panel/telegram-locked": (
        'id="tg-clips-block" data-locked>',
        "функционал доступен при подписке на бусти",
        "потому что требует дополнительные расходы на сервер. будьте котиками, поддержите разработку ^-^",
        "tg-clips-toggle",
        "tg-clips-history-link",
        "tg-clips-connect-btns",
        "tg-stickers-toggle",
    ),
    "/panel/overlays": (
        "overlay-card",
        "q0ui-slider",
        "q0ui-point-picker",
        "overlay-link",
        "panel/tts",
        "star-figure-options",
        "подписчиков на Boosty",
    ),
    "/panel/overlays-star-images": (
        'value="star" checked',
        "star-figure-heart",
        "star-gallery-toggle",
        "star-gallery-upload",
        "3 / 10",
        *[f"/files/star-images/{image_id}" for image_id in api_mocks.STAR_IMAGE_IDS],
    ),
    "/panel/overlays-star-images-lapsed": (
        "Подписка Boosty закончилась",
        "star-gallery-tile unavailable",
        "star-gallery-delete",
    ),
    "/panel/overlays-star-images-full": ("10 / 10", "star-gallery-delete"),
    "/overlay/star": ("static/js/star.js", 'const IMAGE = "star";', "static/js/heat-ws.js"),
    "/panel/overlays-water": (
        "overlay/water",
        "reward-select",
        "reward-refresh-btn",
        "q0ui-point-picker",
        "Вылить воду",
        "Наводнение — 10000 (выключена)",
        "Озвучить текст — 300 (занята: мемкоины)",
        "data-required-param",
    ),
    "/panel/overlays-water-cold": ("overlay/water", "reward-select", "reward-refresh-btn", "Сначала выберите награду"),
    "/panel/other": ("enable_shoutout_on_raid", "reset-overlay-secret-btn", "steam-unlink-btn", "riot-link-form"),
    "/panel/tts": ("toggle-switch", "tts.js"),
    "/panel/ai-stickers": ("balance-card", "ai-stickers.js"),
    "/overlay/water": ("static/js/water.js", "sse/${CHANNEL_ID}/reward", "background: transparent"),
    "/overlay/ai-sticker": ("/sse/42/ai-sticker", "api/user/not-shown-sticker-id?channel=42", "js/sse-reconnect.js"),
    "/overlay/tts": ("/sse/${CHANNEL_ID}/tts", "overlay/tts/speech", "js/sse-reconnect.js"),
    "/overlay/halloween": ("js/sse-reconnect.js", "js/halloween-overlay.js", "const CHANNEL_ID = 42;"),
    "/dock/slovotron": (
        "sse/42/slovotron?secret=mock-secret",
        "'X-Overlay-Secret': 'mock-secret'",
        "api/user/slovotron/tip?channel=mock_streamer",
        "api/user/slovotron/restart?channel=mock_streamer",
    ),
    "/ui-demo": ("q0ui-switch", "q0ui-slider", "ui/index.js"),
    "/streamers": ("streamerCardTemplate",),
    "/stats": ("chart", "stats.js"),
    "/flowviz": ("flowviz-stage", "flowviz.js", "карта потоков"),
    "/balance-history": ("balance-current-banner", "balance_history.js"),
    "/clips-history": ("clipsTable", "clips_history.js"),
    "/clips-history-locked": (
        "clipsTable",
        "clips_history.js",
        "boosty-lock-badge",
        "функционал доступен при подписке на бусти",
    ),
    "/bans": ("user-suggest.js",),
    "/admin": (
        # карточка ключа Riot
        "riotKeyInput",
        "riotKeySaveBtn",
        "riotKeyResetBtn",
        # строки списка — из реестра групп services/cache_reset.py
        "Сброс кэша и стейта Redis",
        "cacheResetBtn",
        "cacheResetChannel",
        "cacheResetUser",
        "Стейт команд — по каналу",
        "Активные зрители (UserListManager)",
        "Маркеры EventSub",
        "cacheCount-state_all",
        "js/admin.js",
        # разделы админки
        "/admin/boosters",
    ),
    "/admin/boosters": (
        "Бустеры Boosty",
        'href="/admin"',
        # форма добавления/правки
        "boosterForm",
        "boosterLogin",
        "boosterName",
        "boosterSubscribed",
        "boosterWater",
        "boosterNote",
        "boosterSubmit",
        # таблица и её инструменты
        "boostersSearch",
        "boostersOnlySubscribed",
        "boostersTableBody",
        "Пользователь",
        "Ник на Boosty",
        "Бандл «Вода»",
        "q0ui-switch",
        "ui/index.js",
        "js/admin_boosters.js",
        "user-suggest.js",
    ),
    "/faq": ("FAQPage", "faq-toc", "Как подключить команды на Твиче", "Розыгрыш трусов"),
    "/kinda_roadmap": ("Рефакторинг панели",),
    "/cmdlist": ("!кусь",),
    "/pants": (
        "pants-big-number",
        "pants.js",
        "Каналы",
        "Забрали больше всех",
        "pants-period-switch",
        "За 90 дней",
        "Лучшие коллекционеры",
        "pantsCollectorsTable",
        "/pants/collection",
    ),
    "/pants/collection/mock_chatter": (
        "pants-collection",
        "← Глобальный рейтинг трусов",
        'href="/pants"',
        "Коллекция трусов — MockChatter",
        "https://twitch.tv/mock_chatter",
        "Перейти на твич",
        "pants-stats",
        "пар трусов добыто за всё время",
        "Виды трусов в коллекции",
        "pantsCollectionGrid",
        "pantsCollectionTotal",
        "pantsCollectionKinds",
        "pantsCollectionStolen",
        "pantsCollectionTargets",
        "Больше всего стащено у чаттеров",
        "уникальных зрителей, у которых стащены трусы",
        "пар трусов стримеров забрано на их каналах",
        "pantsCollectionViewers",
        "pantsCollectionStreamers",
        "pants_art.js",
        "pants.js",
    ),
    "/pants/collection/nobody": (
        "pants-notfound",
        "← Глобальный рейтинг трусов",
        "images/pants_collection_404.webp",
        "Простите, но такого пользователя нет :с",
        "Вся статистика по трусам",
        'href="/pants/mock_streamer"',
        'href="/pants/second_channel"',
        'href="/pants/third_channel"',
        "noindex",
    ),
    "/pants/mock_streamer": (
        "pants-totals",
        "pants.js",
        "Последние розыгрыши",
        "Трусы канала mock_streamer",
        "pants-period-switch",
        "Перейти в профиль",
        "Перейти на канал",
    ),
    "/profile/mock_streamer": (
        "profile-achievements",
        "Ловец точек",
        "Мем-магнат",
        "achievement-level",
        "data-ach-scroll",
        "Rank #42",
    ),
    "/profile/beta_streamer": ("Бета-тестер сервиса", "TwitchTracker</button>"),
}


def render_page(url_path: str, base_url: str, query: dict[str, str] | None = None) -> str:
    """Рендер страницы каталога. Поднимает исключения Jinja как есть.
    ``query`` — параметры запроса (последнее значение каждого): уходят в ``from_query`` страницы."""
    spec = PAGES_BY_PATH[url_path]
    context = spec.from_query(base_url, query or {}) if spec.from_query else spec.context(base_url)
    return TEMPLATES_ENV.get_template(spec.template).render(**context)
