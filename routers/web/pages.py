import html
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

import sqlalchemy as sa
from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, HTTPException, Query, Security
from fastapi.params import Depends
from markupsafe import Markup
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.templating import Jinja2Templates

from config import settings
from container import Container
from database.models import CharacterInfo, GeneratedImage, User, UserLike
from dependencies import get_db
from routers.security_helpers import ADMIN_LOGIN, admin_auth, staff_auth, user_auth, user_auth_optional
from routers.web.overlays import get_temp_commands
from schemas.enums import ChatterRole, TTSTrigger
from schemas.profile import ProfileLinksView, ProfileSettingsView, ProfileView
from services import cache_reset
from services.achievements import AchievementsService
from services.bans import BanService
from services.boosty import BoostyService
from services.cache import Cache
from services.overlay_images import MAX_IMAGES_PER_USER, StarImageService
from services.pants import PantsService, is_twitch_login, resolve_collection_owner
from services.riot_integration import RiotIntegrationService
from services.twitch_rewards import read_cached_rewards
from services.twitchtracker import TwitchTrackerRankService
from services.users import load_user
from twitch.chat.bot import ChatBot
from twitch.chat.commands.riot import RIOT_COMMAND_NAMES
from twitch.client.twitch import Twitch
from twitch.state_manager import StateManager
from utils.misc import get_users_count
from utils.overlay_secret import ensure_overlay_secret
from utils.reference_moderation import MIN_REFERENCE_FOLLOWERS, ensure_reference_moderator, is_reference_admin
from utils.streamers import is_overlay_used_recently
from utils.template_globals import register_template_globals
from utils.tts import get_tts_settings
from utils.water_overlay import is_water_enabled

TTS_ROLE_LABELS: dict[str, str] = {
    ChatterRole.STREAMER.value: "Стример",
    ChatterRole.MODERATOR.value: "Модератор",
    ChatterRole.VIP.value: "VIP",
    ChatterRole.SUBSCRIBER.value: "Подписчик",
    ChatterRole.BOT.value: "Бот",
    ChatterRole.CHATTER.value: "Зритель",
}
TTS_ROLE_ICONS: dict[str, str] = {
    ChatterRole.STREAMER.value: "https://static-cdn.jtvnw.net/badges/v1/5527c58c-fb7d-422d-b71b-f309dcb85cc1/1",
    ChatterRole.MODERATOR.value: "https://static-cdn.jtvnw.net/badges/v1/3267646d-33f0-4b17-b3df-f923a41db1d0/1",
    ChatterRole.VIP.value: "https://static-cdn.jtvnw.net/badges/v1/b817aba4-fad8-49e2-b88a-7cc744dfa6ec/1",
    ChatterRole.SUBSCRIBER.value: "https://static-cdn.jtvnw.net/badges/v1/5d9f2208-5dd8-11e7-8513-2ff4adfae661/1",
    ChatterRole.BOT.value: "https://static-cdn.jtvnw.net/badges/v1/3ffa9565-c35b-4cad-800b-041e60659cf2/1",
}
TTS_TRIGGER_KEYS = [t.value for t in TTSTrigger]

templates = Jinja2Templates(directory="templates")
register_template_globals(templates)

router = APIRouter(prefix="", tags=["Basic Front-end"])


logger = logging.getLogger(__name__)


@router.get(
    "/",
    response_class=HTMLResponse,
    responses={
        200: {"description": "Главная страница сайта"},
        307: {"description": "Переход в панель управления ботом"},
    },
)
@inject
async def index_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
):
    if request.session.get("user_id"):
        return RedirectResponse(url="/panel")
    return templates.TemplateResponse(
        "main.html",
        {
            "request": request,
            "users_count": await get_users_count(db, cache),
        },
    )


# Разделы панели настроек: /panel/<section> (ИИ-стикеры и TTS — отдельные роуты ниже).
PANEL_SECTIONS: frozenset[str] = frozenset({"chatbot", "memealerts", "telegram", "overlays", "other"})


async def _panel_context(request: Request, db: AsyncSession, user: User) -> dict[str, Any]:
    """Общий контекст страниц панели настроек (хаб /panel и разделы /panel/<section>)."""
    overlay_secret = str(await ensure_overlay_secret(db, user))
    if "balance" in sa.inspect(user).unloaded:
        # ensure_overlay_secret мог сделать UPDATE+commit — после flush'а
        # computed-колонка balance экспайрится, а меню пользователя в base.html
        # читает её синхронно (ленивая загрузка вне greenlet роняет рендер).
        await db.refresh(user, attribute_names=["balance"])
    tg = user.telegram
    return {
        "request": request,
        "user": user,
        "settings": user.settings,
        "memealerts": {
            "coins_for_reward": user.memealerts.coins_for_reward,
            "enabled_v2": user.memealerts.access_token is not None,
            # Склонения названия валюты канала Memealerts (только отображение).
            "currency": [
                declension
                for declension in (
                    user.memealerts.memecoin_name_genitive,
                    user.memealerts.memecoin_name_accusative,
                    user.memealerts.memecoin_name_genitive_multiple,
                    user.memealerts.memecoin_name_accusative_multiple,
                )
                if declension
            ],
            # Родительный падеж ед. числа для лейбла «Стоимость 1 <валюты>: N баллов»
            # и множественное для шапки колонки истории. Список currency
            # фильтрует пустые — индексировать его нельзя.
            "currency_genitive": user.memealerts.memecoin_name_genitive or "мемкоина",
            "currency_multiple": user.memealerts.memecoin_name_accusative_multiple or "Мемкоины",
            # Форма редактирования склонений: value — текущий override (пусто = авто),
            # placeholder — автоматическое значение из Memealerts.
            "currency_edit": [
                {
                    "key": "genitive",
                    "label": "«начислены 2 …» (2-4 шт.)",
                    "value": user.memealerts.memecoin_name_genitive_override or "",
                    "placeholder": user.memealerts.ma_memecoin_name_genitive or "",
                },
                {
                    "key": "accusative",
                    "label": "«начислен 1 …» (1 шт.)",
                    "value": user.memealerts.memecoin_name_accusative_override or "",
                    "placeholder": user.memealerts.ma_memecoin_name_accusative or "",
                },
                {
                    "key": "genitive_multiple",
                    "label": "«начислено 5 …» (5+ шт.)",
                    "value": user.memealerts.memecoin_name_genitive_multiple_override or "",
                    "placeholder": user.memealerts.ma_memecoin_name_genitive_multiple or "",
                },
                {
                    "key": "accusative_multiple",
                    "label": "«Получить …» (название награды)",
                    "value": user.memealerts.memecoin_name_accusative_multiple_override or "",
                    "placeholder": user.memealerts.ma_memecoin_name_accusative_multiple or "",
                },
            ],
            "currency_overridden": any(
                (
                    user.memealerts.memecoin_name_genitive_override,
                    user.memealerts.memecoin_name_accusative_override,
                    user.memealerts.memecoin_name_genitive_multiple_override,
                    user.memealerts.memecoin_name_accusative_multiple_override,
                )
            ),
        },
        "slovotron_secret": overlay_secret,
        # Riot Games (docs/riot.md): раздел скрыт вне закрытой беты; команды
        # заблокированы, пока не привязан аккаунт.
        "riot_beta": RiotIntegrationService.in_beta(user.login_name),
        "riot_linked": user.riot is not None,
        "riot_manual_enabled": settings.riot.manual_link_enabled,
        "riot_rso_enabled": settings.riot.rso_client_id is not None
        and bool(settings.riot.rso_client_secret.get_secret_value()),
        # Кнопка «Привязать Telegram» (OIDC) видна только при настроенном client_id/secret.
        "telegram_login_enabled": settings.telegram.login_client_id is not None
        and bool(settings.telegram.login_client_secret.get_secret_value()),
        # Бейджи карточек на главной /panel: состояние интеграций по данным БД
        # (без сетевых проверок — живые статусы видны внутри разделов).
        "hub": {
            "chatbot": user.settings.enable_chat_bot,
            "memealerts": user.memealerts.access_token is not None,
            "telegram": tg is not None
            and any((tg.stream_chat_id, tg.clips_chat_id, tg.stickers_chat_id, tg.telegram_user_id)),
        },
    }


@router.get(
    "/panel",
    response_class=HTMLResponse,
    responses={
        200: {"description": "Панель управления ботом (выбор раздела настроек)"},
        307: {"description": "Возврат на главную страницу, если не авторизован"},
    },
)
async def control_panel(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User | None, Security(user_auth_optional)],
):
    # if not user.in_beta_test:
    #     return templates.TemplateResponse("beta-test.html", {"request": request})
    if not user:
        return RedirectResponse("/")
    return templates.TemplateResponse("panel.html", await _panel_context(request, db, user))


@router.get("/ui-demo", response_class=HTMLResponse, include_in_schema=False)
async def ui_demo_page(request: Request):
    """Витрина библиотеки веб-компонентов q0ui (для разработки, не в навигации)."""
    return templates.TemplateResponse("ui-demo.html", {"request": request})


@router.get("/panel/ai-stickers", response_class=HTMLResponse)
async def ai_stickers_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User | None, Security(user_auth_optional)],
):
    if not user:
        return RedirectResponse("/")
    reference = await db.scalar(sa.select(CharacterInfo).where(CharacterInfo.name == user.login_name.lower()))
    stickers = (
        (
            await db.execute(
                sa.select(GeneratedImage)
                .where(GeneratedImage.on_channel == int(user.twitch_id))
                .where(GeneratedImage.file_id.is_not(None))
                .where(
                    GeneratedImage.created_at
                    > sa.func.now() - sa.text(f"interval '{settings.s3.sticker_expires_days} days'")
                )
                .order_by(GeneratedImage.created_at.desc())
                .limit(10)
            )
        )
        .scalars()
        .all()
    )
    return templates.TemplateResponse(
        "ai_stickers.html",
        {
            "request": request,
            "user": user,
            "settings": user.settings,
            "reference": reference,
            "reference_upload_allowed": user.followers_count is not None
            and user.followers_count >= MIN_REFERENCE_FOLLOWERS
            or is_reference_admin(user.login_name),
            "ai_stickers": stickers,
        },
    )


@router.get("/ai-stickers", response_class=RedirectResponse, include_in_schema=False)
async def ai_stickers_redirect():
    """Редирект со старого пути (страница переехала в раздел панели)."""
    return RedirectResponse(url="/panel/ai-stickers")


@router.get("/tts", response_class=RedirectResponse, include_in_schema=False)
async def tts_settings_redirect():
    """Редирект со старого пути (страница переехала в раздел панели)."""
    return RedirectResponse(url="/panel/tts")


@router.get("/panel/tts", response_class=HTMLResponse)
async def tts_settings_page(
    request: Request,
    user: Annotated[User | None, Security(user_auth_optional)],
):
    if not user:
        return RedirectResponse("/")
    return templates.TemplateResponse(
        "tts.html",
        {
            "request": request,
            "user": user,
            "tts": get_tts_settings(user),
            "tts_roles": TTS_ROLE_LABELS,
            "tts_role_icons": TTS_ROLE_ICONS,
            "trigger_keys": TTS_TRIGGER_KEYS,
        },
    )


async def _water_context(cache: Cache, user: User) -> dict[str, Any]:
    """Данные карточки приватного оверлея «Вода» в /panel/overlays (docs/overlays.md).

    Награды читаются из Redis-кэша ручки ``/api/user/rewards`` — при рендере Twitch
    не вызывается; при холодном кэше список пустой, фронт подтянет его сам.
    ``water_occupied`` — награды, занятые фичами бота (их выкуп обрабатывает своя
    подписка), для оверлея выбирать нельзя.
    """
    if not is_water_enabled(user.login_name):
        return {"water_rewards": [], "water_occupied": {}}
    occupied = {
        str(reward_id): label
        for reward_id, label in (
            (user.memealerts.memealerts_reward, "мемкоины"),
            (user.settings.ai_sticker_reward_id, "ИИ-стикеры"),
            (user.tts.tts_reward_id if user.tts is not None else None, "TTS"),
        )
        if reward_id
    }
    return {
        "water_rewards": await read_cached_rewards(cache, user.twitch_id) or [],
        "water_occupied": occupied,
    }


async def _star_images_context(boosty: BoostyService, star_images: StarImageService, user: User) -> dict[str, Any]:
    """Свои картинки оверлея «Звёздочка» в /panel/overlays (docs/overlays.md).

    ``star_images`` — всегда список пользователя: убрать свои файлы можно и после
    окончания подписки. ``star_images_enabled`` (флаг «Подписан», docs/boosty.md)
    открывает выбор и загрузку; без него картинка в оверлее заменяется звёздочкой.
    """
    return {
        "star_images_enabled": (await boosty.flags(user.id)).is_subscribed,
        "star_images": await star_images.list_ids(user.id),
        "star_images_limit": MAX_IMAGES_PER_USER,
    }


async def _tg_clips_context(boosty: BoostyService, user: User) -> dict[str, Any]:
    """Автозагрузка клипов в /panel/telegram (docs/clips.md) — платная функция по флагу
    «Подписан» (docs/boosty.md): без него раздел рендерится серым с предложением подписки."""
    return {"tg_clips_enabled": await boosty.is_subscribed(user.id)}


@router.get(
    "/panel/{section}",
    response_class=HTMLResponse,
    responses={
        200: {"description": "Раздел панели управления ботом"},
        307: {"description": "Возврат на главную страницу, если не авторизован"},
        404: {"description": "Неизвестный раздел панели"},
    },
)
@inject
async def control_panel_section(
    section: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User | None, Security(user_auth_optional)],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
    boosty: Annotated[BoostyService, Depends(Provide[Container.boosty])],
    star_images: Annotated[StarImageService, Depends(Provide[Container.star_images])],
):
    if section not in PANEL_SECTIONS:
        raise HTTPException(status_code=404, detail="Unknown panel section")
    if not user:
        return RedirectResponse("/")
    context = await _panel_context(request, db, user)
    context.update(await _water_context(cache, user))
    if section == "overlays":
        context.update(await _star_images_context(boosty, star_images, user))
    if section == "telegram":
        context.update(await _tg_clips_context(boosty, user))
    return templates.TemplateResponse(f"panel/{section}.html", context)


@router.get("/agreement", response_class=HTMLResponse)
async def user_agreement(
    request: Request,
    user: Annotated[User | None, Security(user_auth_optional)],
):
    return templates.TemplateResponse("legal/agreement.html", {"request": request, "user": user})


@router.get("/privacy", response_class=HTMLResponse)
async def privacy(
    request: Request,
    user: Annotated[User | None, Security(user_auth_optional)],
):
    return templates.TemplateResponse("legal/privacy.html", {"request": request, "user": user})


_FAQ_BLOCK_TAG_RE = re.compile(r"</(?:p|li|ol|ul)>|<br\s*/?>|<li[^>]*>", re.IGNORECASE)
_FAQ_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_text(html_text: str) -> str:
    """HTML-ответ FAQ → текст: блочные теги дают перевод строки, остальные теги снимаются."""
    with_breaks = _FAQ_BLOCK_TAG_RE.sub("\n", html_text)
    lines = html.unescape(_FAQ_TAG_RE.sub("", with_breaks)).splitlines()
    return "\n".join(" ".join(line.split()) for line in lines if line.split())


@dataclass(frozen=True)
class FaqItem:
    """Пункт FAQ. Ответ — HTML (доверенные строки из этого модуля): абзацы, списки, команды в ``<code>``."""

    question: str
    answer: Markup

    @property
    def answer_text(self) -> str:
        """Ответ без тегов — для FAQPage-разметки (те же слова, что видит пользователь на странице)."""
        return _html_to_text(self.answer)


@dataclass(frozen=True)
class FaqSection:
    """Раздел FAQ; ``id`` — якорь ``#faq-<id>``, на него же ссылаются ответы внутри страницы."""

    id: str
    title: str
    items: Sequence[FaqItem]


# FAQ (docs/seo.md): контент видимый страницы и FAQPage-разметка строятся из одного списка.
# Команды в ответах сверяются с реестром алиасов тестом tests/unit/test_faq.py.
FAQ_SECTIONS: Sequence[FaqSection] = (
    FaqSection(
        id="commands",
        title="Как подключить команды на Твиче",
        items=(
            FaqItem(
                question="Как подключить команды бота на свой канал Twitch?",
                answer=Markup(
                    "<p>Подключение занимает пару минут, и ничего устанавливать не нужно — бот работает на сервере.</p>"
                    "<ol>"
                    '<li>Откройте сайт <a href="/">bot.quantum0.ru</a>, отметьте согласие с пользовательским'
                    " соглашением и политикой обработки персональных данных и нажмите «Login with Twitch».</li>"
                    "<li>Авторизуйте бота через Twitch — после входа учётная запись @Quantum075Bot получит"
                    " на вашем канале роль бота и права модератора.</li>"
                    "<li>В панели управления откройте раздел «Чат-бот» и включите переключатель"
                    " «Включить чат-бота».</li>"
                    "<li>Включите нужные команды — по одной переключателем или сразу все в категории кнопкой"
                    " «Включить все».</li>"
                    "</ol>"
                    "<p>Готово: бот подключится к чату канала и начнёт отвечать на команды. Настройки применяются"
                    " сразу, перезапускать ничего не нужно.</p>"
                ),
            ),
            FaqItem(
                question="Какие команды есть у бота?",
                answer=Markup(
                    "<p>Команды сгруппированы по категориям, в панели управления каждую можно включить по отдельности:</p>"
                    "<ul>"
                    "<li><b>Взаимодействие между чаттерсами</b> — <code>!кусь</code>, <code>!лизь</code>,"
                    " <code>!обнять</code>, <code>!boop</code>, <code>!bonk</code>, <code>!pat</code>,"
                    " <code>!почесать</code>, <code>!покормить</code>;</li>"
                    "<li><b>Ссылки на соцсети</b> — <code>!тг</code>, <code>!тикток</code>, <code>!ютуб</code>,"
                    " <code>!дискорд</code>, <code>!стим</code>, <code>!мемы</code>, <code>!ссылки</code>;</li>"
                    "<li><b>Рандомайзеры</b> — <code>!dice</code>, <code>!якто</code>, <code>!хвост</code>,"
                    " <code>!банан</code>, <code>!вкусняшка</code>, <code>!хорни</code>;</li>"
                    "<li><b>Другие команды</b> — <code>!паста</code>, <code>!лурк</code>, <code>!трусы</code>,"
                    " <code>!категория</code>.</li>"
                    "</ul>"
                    "<p>Список команд, включённых именно на вашем канале, всегда можно посмотреть командой"
                    " <code>!cmdlist</code>.</p>"
                ),
            ),
            FaqItem(
                question="Как включить или выключить отдельную команду?",
                answer=Markup(
                    "<p>В панели управления откройте раздел «Чат-бот» и переключите тумблер нужной команды —"
                    " она сразу начнёт или перестанет отвечать в чате. Кнопка «Включить все» включает сразу"
                    " всю категорию, а раскрывающаяся справка подсказывает, как пользоваться командами.</p>"
                ),
            ),
            FaqItem(
                question="Как пользоваться командами с целью — например !кусь?",
                answer=Markup(
                    "<p>Команды-действия из категории «Взаимодействие между чаттерсами» адресуются одному"
                    " или нескольким зрителям:</p>"
                    "<ul>"
                    "<li><code>!кусь @Ник</code> — по нику;</li>"
                    "<li><code>!лизь @A @B @C</code> — несколько целей сразу;</li>"
                    "<li>ответом на чужое сообщение — целью станет его автор.</li>"
                    "</ul>"
                    "<p>Есть и особые цели — команды <code>стримера</code>, <code>себя</code>,"
                    " <code>кого-нибудь</code> или <code>рандом</code>, <code>всех</code> или <code>чат</code>:"
                    " стример, вы сами, случайный активный зритель или все активные зрители (если их меньше семи)."
                    " Если вызвать команду без цели, бот поведёт себя так, как задано в настройке"
                    " «Дефолтное поведение Target-команд».</p>"
                ),
            ),
            FaqItem(
                question="Как посмотреть список команд бота?",
                answer=Markup(
                    "<p>На канале, где подключён данный бот, вы можете написать !cmdlist и получить ссылку"
                    " на страницу со списком всех доступных в чате команд.</p>"
                ),
            ),
            FaqItem(
                question="Как настроить команды !паста, !тг, !дис?",
                answer=Markup(
                    "<p>Эти команды сохраняют значение, введённое стримером, после чего пользователи могут"
                    " вызывать её, и бот будет выдавать сохранённое ранее значение. То есть стример пишет:"
                    ' "!паста всем кусь", после этого зрители пишут "!паста" и получают от бота ответ:'
                    ' "всем кусь"</p>'
                ),
            ),
        ),
    ),
    FaqSection(
        id="chatbot",
        title="Как настроить чат-бота",
        items=(
            FaqItem(
                question="Как настроить чат-бота Quantum075Bot под свой канал?",
                answer=Markup(
                    "<p>Все настройки чат-бота находятся в панели управления, раздел «Чат-бот»:</p>"
                    "<ul>"
                    "<li>переключатель «Включить чат-бота» подключает бота к чату канала или отключает его;</li>"
                    "<li>категории команд — выбор команд, которые будут отвечать в чате;</li>"
                    "<li>«Разрешить работать в общих чатах» — реагирует ли бот на сообщения из общих чатов;</li>"
                    "<li>«Дефолтное поведение Target-команд» — что делает команда без указанной цели.</li>"
                    "</ul>"
                ),
            ),
            FaqItem(
                question="Что будет, если вызвать команду без цели?",
                answer=Markup(
                    "<p>Это зависит от настройки «Дефолтное поведение Target-команд» (например, <code>!кусь</code>)"
                    " в разделе «Чат-бот». Можно выбрать один из вариантов:</p>"
                    "<ul>"
                    "<li>подсказывать пользователю, что нужно указать цель;</li>"
                    "<li>выбирать случайную цель среди активных зрителей чата;</li>"
                    "<li>выбирать в качестве цели стримера.</li>"
                    "</ul>"
                ),
            ),
            FaqItem(
                question="Работает ли бот в общих чатах?",
                answer=Markup(
                    "<p>Да, по умолчанию бот отвечает и зрителям из общего чата (shared chat). Если нужно, чтобы"
                    " команды работали только для зрителей вашего канала, выключите «Разрешить работать в общих"
                    " чатах» в разделе «Чат-бот».</p>"
                ),
            ),
            FaqItem(
                question="Есть ли ограничение на частоту команд?",
                answer=Markup(
                    "<p>Да, у команд есть кулдауны — на чат и на отдельного пользователя, поэтому бот не флудит,"
                    " даже если команду вызывают часто.</p>"
                ),
            ),
            FaqItem(
                question="Как работает чат-бот?",
                answer=Markup(
                    "<p>После того как вы включите чатбот, учётная запись @Quantum075Bot подключится к вашему"
                    " каналу и будет читать сообщения. Вы сами выбираете какие команды будут работать в чате.</p>"
                ),
            ),
            FaqItem(
                question="Что происходит после авторизации в сервисе?",
                answer=Markup("<p>Бот с ником Quantum075Bot получит права модератора на вашем канале и роль бота.</p>"),
            ),
            FaqItem(
                question="Зачем боту права модератора?",
                answer=Markup(
                    "<p>Бот добавлен на множество каналов, читает большое количество сообщений и отвечает на"
                    " адресованные ему команды. Без роли модератора, твич разрешает боту отвечать не более чем на"
                    " 60 сообщений в минуту для ВСЕХ каналов, а с учётом количества стримеров, использующих бота -"
                    " скорость его ответов может опуститься до 1 сообщения в минуту. Поэтому боту требуется роль"
                    " модератора, чтоб Twitch не ограничивал его возможность писать в чат.</p>"
                ),
            ),
        ),
    ),
    FaqSection(
        id="pants",
        title="Трусы на Твиче: команда !трусы, розыгрыш, коллекция и рейтинг",
        items=(
            FaqItem(
                question="Что за розыгрыш трусов на Твиче?",
                answer=Markup(
                    "<p>Розыгрыш трусов — это развлечение для чата Twitch: команда чат-бота Quantum075Bot,"
                    " которая случайным образом выбирает, кто «украдёт» пару трусов одного из зрителей."
                    " У каждого зрителя есть своя виртуальная пара — цвет, фасон и крой придумывает бот.</p>"
                    "<p>Как проходит розыгрыш:</p>"
                    "<ol>"
                    "<li>кто-нибудь пишет в чат <code>!трусы</code> — бот объявляет, чью пару разыгрывают;</li>"
                    "<li>целую минуту желающие ставят «+» в чат, чтобы участвовать;</li>"
                    "<li>бот выбирает случайного победителя и объявляет, что теперь эта пара досталась ему.</li>"
                    "</ol>"
                    "<p>Разыграть можно только трусы того, кто сейчас пишет в чат. Если человек не хочет отдавать"
                    " свои трусы, он ставит «-», и розыгрыш отменяется. Не хотите участвовать в игре совсем —"
                    " напишите <code>!запретитьтрусы</code>: ваши трусы перестанут разыгрывать, а вы не будете"
                    " попадать в число участников (повторная команда всё вернёт).</p>"
                ),
            ),
            FaqItem(
                question="Команда трусы на Твиче: как запустить розыгрыш?",
                answer=Markup(
                    "<p>Розыгрыш запускает команда <code>!трусы</code> (она же <code>!pants</code>). Напишите её"
                    " в чате канала, где подключён бот Quantum075Bot:</p>"
                    "<ul>"
                    "<li><code>!трусы</code> — разыграть трусы случайного зрителя из тех, кто сейчас в чате;</li>"
                    "<li><code>!трусы @ник</code> — трусы конкретного зрителя;</li>"
                    "<li><code>!трусы стримера</code>, <code>!трусы себя</code>, <code>!трусы рандом</code>,"
                    " <code>!трусы бота</code>, <code>!трусы модера</code> — трусы стримера, свои собственные,"
                    " случайного зрителя, бота или модератора канала.</li>"
                    "</ul>"
                    "<p>Затем ставьте «+», чтобы побороться за пару. На канале одновременно идёт один розыгрыш,"
                    " а трусы одного зрителя можно разыгрывать не чаще чем раз в 20 минут.</p>"
                ),
            ),
            FaqItem(
                question="Почему на Твиче разыгрывают трусы?",
                answer=Markup(
                    '<p>Команду «трусы» придумал <a href="https://www.twitch.tv/quantum075">Quantum075</a> —'
                    " сначала для собственного канала. Первая версия была JS-скриптом в виде оверлея и"
                    " запускалась через MixItUp, поэтому работала только у него. Осенью 2025 года Quantum075"
                    " сделал общедоступного чат-бота и переписал логику этой команды для чата на"
                    ' <a href="https://www.python.org/">Python</a> — с тех пор розыгрыш трусов работает на любом'
                    " канале, где подключён бот Quantum075Bot. Кстати, именно ради этой команды Quantum075 ушёл"
                    " от готовых чат-ботов и написал своего.</p>"
                    "<p>Сегодня это самая популярная команда бесплатного чат-бота Quantum075Bot: зрители"
                    " разыгрывают и крадут трусы друг у друга, собирают коллекции и следят за рейтингами.</p>"
                    "<p>По многочисленным просьбам в декабре 2026 года был добавлен рейтинг трусов: команда"
                    " обновилась до версии 2.0, теперь каждая передача трусов фиксируется, и бот собирает"
                    " статистику, сколько трусов кто у кого украл.</p>"
                ),
            ),
            FaqItem(
                question="Как сделать розыгрыш трусов на своём канале?",
                answer=Markup(
                    "<p>Подключите бота по инструкции из раздела"
                    ' <a href="#faq-commands">«Как подключить команды на Твиче</a>» и включите команду'
                    " <code>!трусы</code> — её переключатель находится в категории «Другие команды» раздела"
                    " «Чат-бот». Вместе с ней заработают и остальные команды про трусы:</p>"
                    "<ul>"
                    "<li><code>!моитрусы</code> — какие трусы на вас сейчас надеты;</li>"
                    "<li><code>!сменитьтрусы</code> — сменить свою пару;</li>"
                    "<li><code>!коллекциятрусов</code> — ваша коллекция на этом канале;</li>"
                    "<li><code>!трусыканала</code> — топ забравших и терявших трусы за последний месяц;</li>"
                    "<li><code>!рейтингтрусов</code> — ссылка на рейтинг трусов канала;</li>"
                    "<li><code>!запретитьтрусы</code> — не участвовать в розыгрышах.</li>"
                    "</ul>"
                ),
            ),
            FaqItem(
                question="Как узнать, какие трусы на мне сейчас?",
                answer=Markup(
                    "<p>Напишите в чате <code>!моитрусы</code> — бот ответит, какая пара на вас надета прямо"
                    " сейчас, и кто последним её у вас стащил. Если эту пару ещё никто не крал, он так и скажет."
                    " Команда работает на любом канале, где включены трусы; повторять её можно раз в 5 минут.</p>"
                ),
            ),
            FaqItem(
                question="Как поменять трусы на Твиче?",
                answer=Markup(
                    "<p>Командой <code>!сменитьтрусы</code> (или <code>!changepants</code>). Бот подберёт вам"
                    " новую пару — цвет, фасон и крой будут уже другими, — а старая сразу уйдёт в обычный"
                    " розыгрыш: поставьте «+», чтобы попробовать вернуть её. Если старую пару никто не захочет"
                    " забрать, она улетает в стирку навсегда.</p>"
                    "<p>Менять трусы можно раз в 6 часов. А если специально не менять, вид пары сам обновится"
                    " через 7 дней.</p>"
                ),
            ),
            FaqItem(
                question="Как посмотреть коллекцию своих трусов?",
                answer=Markup(
                    "<p>В чате канала — команда <code>!коллекциятрусов</code>: бот расскажет, сколько уникальных"
                    " пар трусов в вашей коллекции с этого канала, у скольких зрителей вы их добыли и какая пара"
                    " последняя.</p>"
                    "<p>Коллекцию сразу по всем каналам смотрите на сайте бота: войдите через Twitch и нажмите"
                    ' «Моя коллекция» на <a href="/pants">странице рейтинга трусов</a> либо откройте адрес'
                    " <code>bot.quantum0.ru/pants/collection/ваш_ник</code>. Там видно, сколько пар добыто,"
                    " какие виды собраны (с картинками) и у кого вы таскали трусы чаще всего.</p>"
                ),
            ),
            FaqItem(
                question="Как посмотреть коллекцию трусов конкретного пользователя?",
                answer=Markup(
                    "<p>Коллекция трусов каждого зрителя публична и лежит на сайте бота. Откройте адрес</p>"
                    '<p class="faq-url"><code>bot.quantum0.ru/pants/collection/<i>ник</i></code></p>'
                    "<p>— вместо <i>ник</i> подставьте логин зрителя на Twitch. Например, коллекция Quantum075:"
                    ' <a href="/pants/collection/quantum075">bot.quantum0.ru/pants/collection/quantum075</a>.</p>'
                    "<p>На странице видно, сколько пар трусов добыто за всё время, сколько среди них уникальных"
                    " видов, у скольких зрителей и на каких каналах чаще всего стащены трусы, а также сама"
                    " коллекция — все виды с картинками. Коллекция собирается по всем каналам, где работает бот.</p>"
                ),
            ),
            FaqItem(
                question="Как узнать, сколько трусов я собрал?",
                answer=Markup(
                    "<p>Общее число собранных пар — на странице вашей коллекции. Войдите на сайт через Twitch и"
                    ' откройте <a href="/pants">«Мою коллекцию»</a> на странице рейтинга либо перейдите по'
                    " адресу <code>bot.quantum0.ru/pants/collection/ваш_ник</code>. В шапке страницы — сколько"
                    " пар трусов добыто за всё время, сколько среди них уникальных видов и у скольких зрителей"
                    " вы их стащили; ниже — каналы, где вы таскали чаще всего, и сами трусы из коллекции.</p>"
                    "<p>Статистику по отдельному каналу покажет команда <code>!коллекциятрусов</code> в его чате.</p>"
                ),
            ),
            FaqItem(
                question="Где посмотреть общий рейтинг трусов по Твичу?",
                answer=Markup(
                    '<p>На сайте бота — <a href="/pants">общий рейтинг трусов</a>, адрес'
                    " <code>bot.quantum0.ru/pants</code>. Там видно, сколько пар трусов передано по всем каналам,"
                    " кто больше всех таскает, чьи трусы воровали чаще всего, лучшие коллекционеры и рейтинг"
                    " каналов.</p>"
                    "<p>Рейтинг отдельного канала открывается по адресу <code>bot.quantum0.ru/pants/канал</code>"
                    " (команда <code>!рейтингтрусов</code> пришлёт ссылку прямо в чат), а топ укравших и"
                    " терявших за последний месяц покажет команда <code>!трусыканала</code>.</p>"
                ),
            ),
        ),
    ),
    FaqSection(
        id="memealerts",
        title="Мемкоины и Memealerts",
        items=(
            FaqItem(
                question="Как работает выдача мемкоинов?",
                answer=Markup(
                    "<p>Вы подключаете интеграцию с Memealerts, после чего зрители смогут покупать мемкоины за"
                    " баллы канала. Выдача будет автоматической. Важно: для получения мемкоинов зритель ОБЯЗАТЕЛЬНО"
                    " должен получить приветственный бонус на мемалертсе.</p>"
                ),
            ),
            FaqItem(
                question="Как подключить автоматическую выдачу мемкоинов на Twitch?",
                answer=Markup(
                    "<p>Перейдите на сайт сервиса bot.quantum0.ru, авторизуйтесь через твич, откройте в панели"
                    " управления раздел Memealerts и нажмите «Включить интеграцию Memealerts», после чего"
                    " подтвердите доступ на сайте Memealerts. Награда на Twitch создастся автоматически.</p>"
                ),
            ),
            FaqItem(
                question="Могу ли я переименовать награду для автоматической выдачи мемкоинов?",
                answer=Markup(
                    "<p>Да, вы можете менять название, описание, цену и изображение награды. Пропускать очередь на"
                    " обработку наград выключать не нужно - бот определяет, успешно ли выданы мемкоины. В случае"
                    " успеха - сам помечает награду выполненно, а в случае ошибки - возвращает баллы канала"
                    " зрителю.</p>"
                ),
            ),
        ),
    ),
    FaqSection(
        id="general",
        title="Общие вопросы",
        items=(
            FaqItem(
                question="Какие функции есть у сервиса?",
                answer=Markup(
                    "<p>Выдача мемкоинов с сервиса Memealerts за баллы канала, чат-бот для вашего канала Twitch,"
                    " интерактивные оверлеи для OBS, словотрон, автоматический shoutout на рейды на Twitch,"
                    " ИИ-стикеры, а также розыгрыш трусов с рейтингом и коллекциями.</p>"
                ),
            ),
            FaqItem(
                question="Насколько сервис безопаснен?",
                answer=Markup(
                    "<p>Вход в аккаунт происходит полностью на стороне твича. Данный сайт не имеет доступа к вашему"
                    " логину и паролю. Данные, связанные с вашим аккаунтом Twitch и Memealerts сохраняются во"
                    " внутренней базе данных, и шифруются дополнительным ключом безопасности, поэтому даже в случае"
                    " взлома сайта и базы данных, доступ к вашим аккаунтам останется в сохранности.</p>"
                ),
            ),
        ),
    ),
)


@router.get(
    "/faq",
    response_class=HTMLResponse,
    responses={
        200: {"description": "FAQ"},
    },
)
async def read_faq(request: Request):
    return templates.TemplateResponse("faq.html", {"request": request, "faq_sections": FAQ_SECTIONS})


# Кэш данных профиля из Helix (онлайн-статус, число фолловеров): JSON-строки в Redis.
_PROFILE_TWITCH_TTL_S = 120


async def _cached_str(cache: Cache, key: str, fetch: Callable[[], Awaitable[str]]) -> str:
    cached = await cache.get_str(key)
    if cached is not None:
        return cached
    value = await fetch()
    await cache.set_str(key, value, ttl=_PROFILE_TWITCH_TTL_S)
    return value


async def _profile_is_live(cache: Cache, twitch: Twitch, twitch_id: str, login: str) -> bool:
    async def fetch() -> str:
        streams = await twitch.get_streams([login])
        return "1" if any(stream is not None for stream in streams.values()) else "0"

    return await _cached_str(cache, f"profile:is_live:{twitch_id}", fetch) == "1"


async def _profile_followers_count(cache: Cache, twitch: Twitch, profile_user: User) -> int:
    async def fetch() -> str:
        return str(await twitch.get_followers_count(profile_user))

    return int(await _cached_str(cache, f"profile:followers:{profile_user.twitch_id}", fetch))


@router.get(
    "/profile/{profile_user:str}",
    response_class=HTMLResponse,
    responses={
        200: {"description": "Страница профиля пользователя"},
        404: {"description": "Профиль не найден"},
    },
)
@inject
async def profile_page(
    profile_user: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    achievements: Annotated[AchievementsService, Depends(Provide[Container.achievements])],
    twitchtracker: Annotated[TwitchTrackerRankService, Depends(Provide[Container.twitchtracker])],
    user: Annotated[User | None, Security(user_auth_optional)],
):
    """Публичный профиль стримера. Внешние сервисы не держат отдачу страницы:
    данные Helix — из 2-минутного кэша, ранг twitchtracker — только из кэша
    (``services/twitchtracker.py`` подтягивает его в фоне)."""
    likes_count = (
        sa.select(sa.func.count(UserLike.from_user_id))
        .where(UserLike.to_user_id == User.id)
        .correlate(User)
        .scalar_subquery()
    )
    likes_given_count = (
        sa.select(sa.func.count(UserLike.to_user_id))
        .where(UserLike.from_user_id == User.id)
        .correlate(User)
        .scalar_subquery()
    )
    is_liked = (
        sa.exists().where(UserLike.from_user_id == user.id, UserLike.to_user_id == User.id)
        if user is not None
        else sa.false()
    )
    profile_row = (
        await db.execute(
            sa.select(
                User,
                likes_count.label("likes_count"),
                likes_given_count.label("likes_given_count"),
                is_liked.label("is_liked"),
            )
            .options(joinedload(User.settings), joinedload(User.memealerts), joinedload(User.links))
            .where(User.login_name == profile_user)
        )
    ).one_or_none()
    if profile_row is None:
        raise HTTPException(404, "User not found")
    profile_user_data, profile_likes_count, profile_likes_given_count, profile_is_liked = profile_row
    reference = (
        await db.scalar(
            sa.select(CharacterInfo)
            .where(CharacterInfo.name == profile_user.lower())
            .where(CharacterInfo.approved.is_(True))
        )
        if profile_user_data.settings.ai_reference_show_in_profile
        else None
    )
    ai_stickers_enabled = profile_user_data.settings.ai_stickers_show_in_profile
    # Чтение из базы закончено, и сессия больше не нужна: закрываем её сразу, чтобы не
    # держать соединение пула во время внешних вызовов и работы второй сессии (ачивки).
    await db.close()

    profile = ProfileView(
        id=profile_user_data.id,
        twitch_id=profile_user_data.twitch_id,
        login_name=profile_user_data.login_name,
        profile_image_url=profile_user_data.profile_image_url,
        created_at=profile_user_data.created_at,
        interacted_at=profile_user_data.interacted_at,
        donated=profile_user_data.donated,
        in_beta_test=profile_user_data.in_beta_test,
        likes_count=profile_likes_count,
        likes_given_count=profile_likes_given_count,
        is_liked=bool(profile_is_liked),
        is_live=await _profile_is_live(cache, twitch, profile_user_data.twitch_id, profile_user_data.login_name),
        # None при промахе кэша — страница не ждёт twitchtracker, ранг доедет фоном.
        tt_rank=await twitchtracker.get_rank(profile_user_data.login_name),
        memealerts_enabled=profile_user_data.memealerts.memealerts_reward is not None,
        overlays_used_recently=is_overlay_used_recently(profile_user_data.overlays_last_usage),
        settings=ProfileSettingsView(
            memealerts_link=profile_user_data.settings.memealerts_link or "",
            enable_chat_bot=profile_user_data.settings.enable_chat_bot,
            ai_sticker_reward_id=(
                str(profile_user_data.settings.ai_sticker_reward_id)
                if profile_user_data.settings.ai_sticker_reward_id is not None
                else None
            ),
            enable_shoutout_on_raid=profile_user_data.settings.enable_shoutout_on_raid,
        ),
        links=ProfileLinksView(
            tiktok=profile_user_data.links.tiktok,
            youtube=profile_user_data.links.youtube,
            telegram=profile_user_data.links.telegram,
            discord=profile_user_data.links.discord,
        ),
        # Ленивый пересчёт по незамороженным источникам (лайки уже посчитаны выше)
        # + список полученных для панели «Достижения» (новые — первыми).
        achievements=await achievements.evaluate_and_get(
            profile_user_data, profile_likes_given_count, profile_likes_count
        ),
    )
    return templates.TemplateResponse(
        "profile.html",
        {
            "user": user,
            "profile_user": profile,
            # Живое число фолловеров из Helix; в БД у пользователя — значение на момент регистрации.
            # TODO: сохранять живое число в User.followers_count (см. TODO.md, followers_count refresh)
            "profile_followers_count": await _profile_followers_count(cache, twitch, profile_user_data),
            "request": request,
            "ai_stickers_enabled": ai_stickers_enabled,
            "reference": reference,
        },
    )


@router.get("/moderation/references", response_class=HTMLResponse)
async def reference_moderation_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Security(user_auth)],
):
    ensure_reference_moderator(user)
    rows = (
        await db.execute(
            sa.select(CharacterInfo, User.login_name, User.profile_image_url)
            .outerjoin(User, sa.func.lower(User.login_name) == CharacterInfo.name)
            .order_by(CharacterInfo.updated_at.desc(), CharacterInfo.created_at.desc())
        )
    ).all()
    return templates.TemplateResponse(
        "moderation/references.html",
        {"request": request, "user": user, "references": rows},
    )


@router.get(
    "/about",
    response_class=HTMLResponse,
)
async def about_page(
    request: Request,
    user: Annotated[User | None, Security(user_auth_optional)],
):
    return templates.TemplateResponse(
        "about.html",
        {
            "request": request,
            "user": user,
        },
    )


@router.get(
    "/debug",
    response_class=HTMLResponse,
)
@inject
async def debug_page(
    request: Request,
    chat_bot: Annotated[ChatBot, Depends(Provide[Container.chat_bot])],
    state_manager: Annotated[StateManager, Depends(Provide[Container.state_manager])],
    user: Annotated[User, Security(staff_auth)],
):
    """Отладочная страница: стейт команд и активные зрители — только штатным (модераторам).

    Стейт показывается канала самого зрителя и общий (COMMON), а не одного
    захардкоженного канала.
    """
    state_manager_data = []
    async for values in state_manager.get_all_from_channel(channel=user.login_name):
        state_manager_data.append(values)
    async for values in state_manager.get_all_from_channel():
        state_manager_data.append(values)
    return templates.TemplateResponse(
        "debug.html",
        {
            "user": user,
            "request": request,
            "state_manager_data": state_manager_data,
            "last_active": await chat_bot.get_last_active_users(user),
        },
    )


@router.get(
    "/admin",
    response_class=HTMLResponse,
)
async def admin_page(
    request: Request,
    user: Annotated[Any, Security(user_auth)],
    _: Annotated[None, Security(admin_auth)],
):
    if not user.login_name == "quantum075":
        raise HTTPException(status_code=403, detail="No access to admin panel")
    return templates.TemplateResponse(
        "admin.html",
        {
            "request": request,
            "user": user,
            # Группы сброса кэша Redis: строки списка рендерятся из реестра (docs/redis.md)
            "cache_groups": cache_reset.GROUPS,
        },
    )


@router.get(
    "/admin/boosters",
    response_class=HTMLResponse,
)
async def admin_boosters_page(
    request: Request,
    user: Annotated[Any, Security(user_auth)],
    _: Annotated[None, Security(admin_auth)],
):
    """Реестр бустеров Boosty (docs/boosty.md): тот же тройной гейт, что у /admin.

    Страница — только каркас; строки приходят из /api/admin/boosters в static/js/admin_boosters.js.
    """
    if user.login_name != ADMIN_LOGIN:
        raise HTTPException(status_code=403, detail="No access to admin panel")
    return templates.TemplateResponse(
        "admin_boosters.html",
        {
            "request": request,
            "user": user,
        },
    )


@router.get(
    "/stats",
    response_class=HTMLResponse,
)
async def stats_page(
    request: Request,
    user: Annotated[User | None, Security(user_auth_optional)],
):
    if not user:
        return RedirectResponse("/")
    return templates.TemplateResponse(
        "stats.html",
        {
            "request": request,
            "user": user,
        },
    )


@router.get("/balance-history", response_class=HTMLResponse)
async def balance_history_page(
    request: Request,
    user: Annotated[User | None, Security(user_auth_optional)],
):
    """История начислений и списаний баланса (переход с панельки «Баланс»)."""
    if not user:
        return RedirectResponse("/")
    return templates.TemplateResponse(
        "balance_history.html",
        {
            "request": request,
            "user": user,
        },
    )


@router.get("/clips-history", response_class=HTMLResponse)
@inject
async def clips_history_page(
    request: Request,
    boosty: Annotated[BoostyService, Depends(Provide[Container.boosty])],
    user: Annotated[User | None, Security(user_auth_optional)],
):
    """История загрузки клипов в Telegram (переход с раздела Telegram в панели).

    Открыта любому авторизованному — без проверки подписки: кто перестал быть подписчиком,
    видит прежние записи. Без действующей подписки над таблицей — пометка, что новые
    появляются только у подписчиков Boosty. Аноним — на главную (вход через Twitch),
    как у остальных страниц «только для авторизованных».
    """
    if not user:
        return RedirectResponse("/")
    return templates.TemplateResponse(
        "clips_history.html",
        {
            "request": request,
            "user": user,
            "tg_clips_enabled": await boosty.is_subscribed(user.id),
        },
    )


@router.get("/pants", response_class=HTMLResponse)
async def pants_global_page(
    request: Request,
    user: Annotated[User | None, Security(user_auth_optional)],
):
    """Глобальный рейтинг трусов по всем каналам (публичная)."""
    return templates.TemplateResponse(
        "pants_global.html",
        {
            "request": request,
            "user": user,
        },
    )


@router.get("/pants/collection", response_class=HTMLResponse)
async def pants_collection_my_page(
    user: Annotated[User | None, Security(user_auth_optional)],
):
    """Своя коллекция трусов: авторизован — редирект на /pants/collection/<login>.

    Анониму смотреть не на что — отправляем на главную (там вход через Twitch),
    как и остальные страницы «только для авторизованных». Роут объявлен выше
    ``/pants/{channel_login}``, иначе «collection» попадёт в параметр канала.
    """
    if user is None:
        return RedirectResponse(url="/")
    return RedirectResponse(url=f"/pants/collection/{user.login_name}")


@router.get("/pants/collection/{username}", response_class=HTMLResponse)
async def pants_collection_page(
    request: Request,
    username: str,
    user: Annotated[User | None, Security(user_auth_optional)],
    db: Annotated[AsyncSession, Depends(get_db)],
    pants: Annotated[PantsService, Depends(Provide[Container.pants])],
):
    """Коллекция трусов (публичная; данные грузит JS из /api/pants).

    Пользователь сайта без передач в журнале видит пустую коллекцию, а незнакомый
    логин — не голый 404, а страницу-заглушку: картинка, переход на глобальный
    рейтинг и случайные каналы, где трусы разыгрывались.
    """
    owner = await resolve_collection_owner(db, username)
    if owner is None:
        return templates.TemplateResponse(
            "pants_collection_404.html",
            {
                "request": request,
                "user": user,
                "channels": await pants.random_channels(),
            },
            status_code=404,
        )
    return templates.TemplateResponse(
        "pants_collection.html",
        {
            "request": request,
            "user": user,
            "chatter_login": owner.login,
            "chatter_name": owner.display_name,
        },
    )


@router.get("/pants/{channel_login}", response_class=HTMLResponse)
async def pants_channel_page(
    request: Request,
    channel_login: str,
    user: Annotated[User | None, Security(user_auth_optional)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Рейтинг трусов конкретного канала (публичная; данные грузит JS из /api/pants)."""
    if not is_twitch_login(channel_login):
        raise HTTPException(status_code=404, detail="Канал не найден")
    channel = (await db.execute(sa.select(User).where(User.login_name == channel_login.lower()))).scalar_one_or_none()
    if channel is None:
        raise HTTPException(status_code=404, detail="Канал не найден")
    return templates.TemplateResponse(
        "pants.html",
        {
            "request": request,
            "user": user,
            "channel_login": channel.login_name,
        },
    )


@router.get("/server", response_class=HTMLResponse)
async def server_page(
    request: Request,
    user: Annotated[User, Security(staff_auth)],
):
    """Страница мониторинга хоста (диск/CPU/RAM/сеть) — только модераторам."""
    return templates.TemplateResponse(
        "server.html",
        {
            "request": request,
            "user": user,
        },
    )


@router.get("/flowviz", response_class=HTMLResponse)
async def flowviz_page(
    request: Request,
    user: Annotated[User, Security(staff_auth)],
):
    """Живая карта потоков сервиса (live-метрики, поллинг /api/admin/flowviz).

    Только модераторам (staff_auth) — метрики глобальные на весь сервис.
    """
    return templates.TemplateResponse(
        "flowviz.html",
        {
            "request": request,
            "user": user,
        },
    )


@router.get(
    "/cmdlist",
    response_class=HTMLResponse,
)
@inject
async def command_list_page(
    request: Request,
    streamer: Annotated[str, Query(...)],
    db: Annotated[AsyncSession, Depends(get_db)],
    chat_bot: Annotated[ChatBot, Depends(Provide[Container.chat_bot])],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
    # streamer_id: int = Query(...),
    user: Annotated[User | None, Security(user_auth_optional)],
):
    result = await db.execute(
        # sa.select(User).options(selectinload(User.settings)).filter_by(twitch_id=str(streamer_id))
        sa.select(User).options(selectinload(User.settings)).filter_by(login_name=streamer)
    )
    streamer_user = result.scalar_one_or_none()
    if not streamer_user:
        raise HTTPException(404, "Streamer not found")
    commands = await chat_bot.get_commands(streamer_user)
    # Дисклеймер Riot (docs/riot-api.md, 3.2) — только каналам, у которых в списке
    # есть Riot-команды: они попадают в список лишь участникам закрытой беты.
    riot_listed = any(name in RIOT_COMMAND_NAMES for name, _, _ in commands)
    # Добавляем временные команды оверлеев (если оверлеи с chat_control подключены).
    temp_cmds = await get_temp_commands(cache, streamer_user.twitch_id)
    for cmd in temp_cmds:
        commands.append((cmd["name"], cmd["aliases"], cmd["description"]))
    return templates.TemplateResponse(
        "streamer-commands.html",
        {
            "user": user,
            "request": request,
            "streamer_name": streamer_user.login_name,
            "streamer_pic": streamer_user.profile_image_url,
            "commands": commands,
            "riot_listed": riot_listed,
        },
    )


@router.get(
    "/streamers",
    response_class=HTMLResponse,
)
async def get_streamers(
    request: Request,
    user: Annotated[User | None, Security(user_auth_optional)],
):
    return templates.TemplateResponse("streamers.html", {"request": request, "streamers": [], "user": user})


@router.get(
    "/kinda_roadmap",
    response_class=HTMLResponse,
)
async def roadmap_page(
    request: Request,
    user: Annotated[User | None, Security(user_auth_optional)],
):
    return templates.TemplateResponse(
        "roadmap.html",
        {
            "roadmap": [
                {
                    "date": "Апрель-Май 2025",
                    "text": "Идея об интеграции Memealerts в Twitch, добавление награды для начисления мемкоинов через баллы канала через Mix It Up.",
                },
                {
                    "date": "Июнь-Июль 2025",
                    "text": "Создание библиотечки для Python для взаимодействия с Memealerts.",
                },
                {
                    "date": "Начало июля 2025",
                    "text": "Идея о переносе команд чат-бота из Mix It Up и Stream Elements в собственный сервис и интеграция туда Memealerts для бóльшей стабильности.",
                },
                {
                    "date": "13 июля 2025",
                    "text": "Первая версия сервиса. Реализована авторизация через Twitch, интеграция бота в чат с 3 простыми командами и база данных для их включения/выключения.",
                },
                {
                    "date": "17-19 июля 2025",
                    "text": "Получение данных от Twitch о срабатывании наград на канале. Переработка скрипта из Mix It Up, подключение ранее реализованной библиотеки memealerts. Обновление дизайна сайта, переработка моделей, мониторинг ошибок.",
                },
                {
                    "date": "20 июля 2025",
                    "text": "Переработка взаимодействия с БД, ускорение обработки ответов. Отображение времени жизни токена Memealerts, автоматическое подтверждение или отклонение награды для возврата баллов. Исправление ошибок.",
                },
                {
                    "date": "27-31 июля 2025",
                    "text": "Полная переработка логики обработки команд в чате. Инструкция по подключению Memealerts. Добавление списка стримеров, использующих бота. Добавление новых команд в чат бота.",
                },
                {
                    "date": "27-31 июля 2025",
                    "text": "Больше команд. Админка. Авто-шаутаут на рейды. Исправление ошибок",
                },
                {
                    "date": "16 августа 2025",
                    "text": "Добавление роадмапа. Уже 20 пользователей - бета-тестеров.",
                },
                {
                    "date": "23 августа 2025",
                    "text": "Бот научился видеть реплаи и отвечать на пару сообщений адресованых ему.",
                },
                {
                    "date": "Сентябрь 2025",
                    "text": "Полная переработка системы сообщений на новый API твича. Интеграция тестов в проект.",
                },
                {
                    "date": "Октябрь-ноябрь 2025",
                    "text": "Рефакторинг кода, обработка 500-ой ошибки, возможность выбора случайного"
                    " пользователя в некоторых командах, обновление безопасности, новые команды",
                },
                {
                    "date": "Ноябрь 2025",
                    "text": "Много мелких исправлений, отдельная страничка для внутренней ошибки сайта, иконка сайта."
                    "добавлена возможность указания рандомного пользователя для команд, исправлена генерация рандома"
                    "для !хорни и !хвост. Новая команда !dice. Множество новых вариантов ответов для всех команд",
                },
                {
                    "date": "Декабрь 2025",
                    "text": "НАКОНЕЦ добавлена команад !трусы (ради которой я ушёл от прочих чат-ботов и создал своего). "
                    "Добавлена команда !якто. Добавлена возможность отказаться от участия в команде !трусы с помощью !запреттрусов",
                },
                {
                    "date": "Январь 2026",
                    "text": "Добавлен функционал с интерактивыми оверлеями. "
                    "Бот выходит из бета-теста, пользоваться ботом могут все желающие."
                    "Добавил оверлей со звёздочкой. Добавил обфускацию кода. Доработаю подключение к плагину Heat.",
                },
                {
                    "date": "Февраль 2026",
                    "text": "Начал работу над AI Stickers. Подключил очередь сообщений для развязки компонентов сервиса. "
                    "Новые команды: !вкусняшка !паста и !покормить. "
                    "Переработал визуально интерфейс сайта. Добавлена тёмная тема и эффект Liquid Glass. "
                    "Добавил кастомизацию для звёздочки, игры в пары. Улучшил стабильность работы с Heat. "
                    "Получил значок бота для учётки бота в чате твича.",
                },
                {
                    "date": "Март 2026",
                    "text": "Добавил словотрон. Добавил e2e тесты. Добавил страничку профиля пользователя. "
                    "Улучшим стабильность Heat. Добавил автоматическое исправление EventSub (если перестают работать награды или шаутаут на рейды). "
                    "Добавил обновление имени пользователя при перелогине. Подключил Dependency Injector. Добавил искорки к звёздочке.",
                },
                {
                    "date": "Апрель 2026",
                    "text": "Отрывание звёздочки. Фикс трусов. Команды !тг и !дис, вывод их в профиль. Добавил оверлей яндекс-музыки.",
                },
                {
                    "date": "Май 2026",
                    "text": "Вебхук для словотрона. AI стикеры переключены на S3. AI стикеры теперь умеют работать со ссылками на стримеров, подтягивая их рефы. "
                    "Сортировка стримеров по их последнему активу в панели управления ботом. Оптимизирован запрос в мемалёртс, добавлен кэш."
                    "Убраны дубликаты ответов для общих чатов.",
                },
                {
                    "date": "Июнь 2026",
                    "text": "Теперь команды умеют использовать алиас `себя` (напр. `!кусь себя`)"
                    "Исправлены мелкие баги в ответах. Переделана логика алиаса `всех`."
                    "Хранение временных данных, таких как cooldown по командам перенесено в Redis."
                    "Добавил в профиль ссылку на МА. Оптимизация скорости работы сервиса."
                    "",
                },
                {
                    "date": "Июль 2026",
                    "text": "Переработана интеграция с Memealerts (v2): новый oAuth-флоу, фоновое обновление токенов"
                    " , контроль награды для начисления мемкоинов из панели управления."
                    " Оптимизация кэша для AI-стикеров, переключение на gpt-image-2, локальное удаление фона,"
                    " Docker-кэш для AI-модели. Настройки AI-стикеров вынесены в отдельную страницу в профиле."
                    " Развитие Twitch-расширения: обновление заголовков EBS."
                    " Новые команды чат-бота: !ютуб, !мемы, !ссылки."
                    " Страница /streamers: Добавлены фильтры и сортировка."
                    " Реализована генерация статистики по боку:"
                    " суммарное количество обрабатываемых сообщений/наград, время обработки и т.п."
                    " Доработаны промпты и алгоритмы очистки ИИ-стикеров.",
                },
                {
                    "date": "Август 2026",
                    "text": "Запланирован переход на Memealerts V2, функционал протестирован; "
                    "Проведены эксперименты с добавлением TTS, но в виду высокой стоимости серверов - отложено до момента, когда сервис обретёт достаточную финансовую поддержку через донаты; "
                    "Проведены CEO оптимизации сайта, оптимизировано взаимодействие с МА, добавлена чат-бот команда !почесать, создан прототип для автомодерации на запретки;"
                    "В соответствии с ФЗ-152 добавлены черновики необходимых документов и согласие с использованием cookies.",
                },
                {
                    "date": "Сентябрь 2026",
                    "text": "Добавил возможность оверлеям взаимодействовать с чатам и самим добавлять команды в !cmdlist при открытии. "
                    "Добавил лайки для стримеров :з Модерация референсов. Множество прочих мелких доработок",
                },
                {
                    "date": "Октябрь 2026",
                    "text": "ИИ-стикеры переведены на новые модели gpt-image-2.5-flare и gpt-image-2.5-sunburst: "
                    "качество выше, прозрачный фон генерируется сразу (без нейронки удаления фона), "
                    "обводка и тень теперь рисуются по альфа-каналу. "
                    "В настройках появился выбор из трёх моделей: дешёвая, 2.5 Flare и 2.5 Sunburst. "
                    "Все пользователи старой «качественной» модели переведены на 2.5 Flare. "
                    "Добавлена система банов. "
                    "Всем пользователям открыт доступ к Telegram-интеграции: уведомления о начале стрима "
                    "и автозагрузка AI-стикеров (автозагрузка клипов — пока только бета-тестерам). "
                    "Запущен принудительный перенос пользователей на Memealerts API v2 "
                    "(уведомление о миграции получают первые 100 пользователей).",
                },
                {
                    "date": "Ноябрь 2026",
                    "text": "Добавлена поисковая система, доработана игра «Найди пару». "
                    "Панель настроек разделена на разделы, команды чат-бота сгруппированы по категориям со справкой. "
                    "В разделе Memealerts добавлена история пополнений мемкоинов через награду. Добавлена система ачивок. "
                    "Крупная доработка логики чат-бот (трусы). Ответ на «что за игра», смена категории. "
                    "Коллекции трусов: страница коллекции с картинками трусов, «Лучшие коллекционеры», "
                    "новая команда !коллекциятрусов и обновлённая !моитрусы. "
                    "Интеграция с Riot Games (закрытая бета): привязка аккаунта, 6 новых команд "
                    "(ранг, матч, катки, чемпионы), ответы на «с кем играешь?» и «кого мейнишь?».",
                },
                {
                    "date": "Декабрь 2026",
                    "text": "Функция отправки клипов и ярких моментов в Telegram. Добавлены кнопки под посты, "
                    "выбор ориентации видео, история загрузки клипов. "
                    "Переход на Memealerts API v2 завершён: старая интеграция по токену отключена. "
                    "Кнопки-ссылки под постом о начале стрима в Telegram с возможностью их редактировать. "
                    "Тестовые события в Telegram: вид сообщений о начале и окончании стрима и клипов "
                    "можно проверить прямо из панели. "
                    "Звёздочка: фигуры на выбор (звёздочка, шарик, сердечко) и свои картинки "
                    "с гифками для бустеров Boosty, фигуры качаются вместе с ниточкой. "
                    "Автозагрузка клипов и ярких моментов в Telegram стала платной функцией по подписке "
                    "Boosty, история загрузки остаётся у всех.",
                },
            ],
            "todos": [
                " самые активные стримеры (табличка activity_streamer, "
                "user + count, count++ при каждой команде или награде), "
                "самые активные юзеры. Так же проверять текущий статус онлайна",
                "Таблица статистики сообщений за 10 минут (тип/подтип), агрегатор в оперативке с батч-дампом в БД,"
                " API для отдачи графиков по 10мин/часу/дню",
                "Система обновления токенов Twitch пользователей по аналогии с memealerts oauth",
                "Глобальная обработка InvalidRefreshTokenException / UnauthorizedException — автоматический логаут",
                "Уведомление при смене пароля (награды и рейд отключены)",
            ],
            "request": request,
            "user": user,
        },
    )


@router.get("/bans", response_class=HTMLResponse)
async def bans_page(
    request: Request,
    user: Annotated[User, Security(user_auth)],
):
    """Управление банами: стример — свой канал, стафф — все баны + global-управление."""
    return templates.TemplateResponse(
        "bans.html",
        {
            "request": request,
            "user": user,
        },
    )


@router.get("/banned", response_class=HTMLResponse)
@inject
async def banned_page(
    request: Request,
    bans_service: Annotated[BanService, Depends(Provide[Container.bans])],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Страница-заглушка для забаненных (global-бан с фичей site).

    ВАЖНО: без user_auth/user_auth_optional — иначе редирект зациклится.
    Сессия и данные бана читаются вручную; пользователь — через ``load_user``: страница
    рендерится на ``base.html``, а ему нужны связи пользователя (меню, Boosty-предложение).
    """
    user_id: str | None = request.session.get("user_id") if request.session else None
    user: User | None = None
    ban = None
    if user_id:
        user = await load_user(db, user_id)
    if user is not None:
        try:
            ban = await bans_service.get_site_ban(user.twitch_id)
        except Exception:
            logger.exception("Failed to load site ban for /banned page")
    if ban is None:
        # Не забанен (или разбанен, но попал сюда по старой ссылке) — домой.
        return RedirectResponse(url="/panel" if user is not None else "/", status_code=303)
    return templates.TemplateResponse(
        "banned.html",
        {
            "request": request,
            "user": user,
            "ban": ban,
        },
    )
