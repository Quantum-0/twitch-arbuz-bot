import logging

from database.models import TwitchUserSettings, User
from services.pants import PantsService, TopEntry
from twitch.chat.base.cooldown_command import SimpleCDCommand
from twitch.state_manager import StateManager
from twitch.user_list_manager import UserListManager

logger = logging.getLogger(__name__)

# Личные команды статистики (!моитрусы, !коллекциятрусов): антифлуд только на юзера.
# Канального КД нет — ответ адресный и про самого спрашивающего, соседям не мешает.
# КД вешается за ответ (SimpleCDCommand): при сбое БД команды возвращают пустой ответ,
# текст «попробуй ещё раз» за них отправляет базовый класс уже без КД.
PANTS_PERSONAL_USER_COOLDOWN_SEC = 5 * 60

# Формы после числа: «1 уникальная пара трусов», «2 уникальные пары…», «5 уникальных пар…»;
# зритель — одушевлённое, с предлогом «от»: «от 1 уникального зрителя», «от 2/5 уникальных зрителей»
_KIND_FORMS = ("уникальная пара трусов", "уникальные пары трусов", "уникальных пар трусов")
_VIEWER_FORMS = ("уникального зрителя", "уникальных зрителей", "уникальных зрителей")


def _count_with_form(count: int, forms: tuple[str, str, str]) -> str:
    """Число с формой слова после него (один / два-четыре / пять и больше)."""
    one, few, many = forms
    last_two, last_digit = count % 100, count % 10
    if last_digit == 1 and last_two != 11:
        form = one
    elif 2 <= last_digit <= 4 and not 12 <= last_two <= 14:
        form = few
    else:
        form = many
    return f"{count} {form}"


def _join_tags(names: list[str]) -> str:
    """«@A, @B и @C» — перечень имён тегами."""
    tags = [f"@{name}" for name in names]
    if len(tags) == 1:
        return tags[0]
    return ", ".join(tags[:-1]) + " и " + tags[-1]


def _join_top(entries: list[TopEntry]) -> str:
    """«@A — 7, @B — 4 и @C — 3» — строки топа: тег чаттера и число трусов."""
    items = [f"@{entry.display_name} — {entry.count}" for entry in entries]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " и " + items[-1]


class _PantsServiceCommand(SimpleCDCommand):
    """Общее для команд, читающих сервис трусов: сам сервис (конструктор, не контейнер)."""

    def __init__(
        self,
        sm: StateManager,
        send_message,
        db_session_factory=None,
        *,
        chatters: UserListManager | None = None,
        pants: PantsService,
    ):
        super().__init__(sm, send_message, db_session_factory, chatters=chatters)
        self._pants = pants


class MyPantsCommand(_PantsServiceCommand):
    """``!моитрусы`` — какие трусы на тебе сейчас и кто их в последний раз таскал."""

    command_name = "my_pants"
    command_aliases = ["моитрусы", "mypants"]
    command_description = "Какие трусы на тебе сейчас и кто их последние воры"

    cooldown_timer_per_chat = None
    cooldown_timer_per_user = PANTS_PERSONAL_USER_COOLDOWN_SEC
    unanswered_reply = "@{user}, что-то сломалось в стиралке, и твои трусы не нашлись :с Попробуй ещё раз чуть позже!"

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        chatter = await self.chatters.get_active_chatter(streamer.login_name, user)
        # Без twitch-id пару не найти (ключ pants_current)
        if chatter is None or not chatter.twitch_id:
            return "Не вижу тебя в чате :<"

        info = await self._pants.my_current(chatter.twitch_id, chatter.login, chatter.name)
        if info is None:
            return None
        worn = f"@{user}, на тебе сейчас {info.style.title()}"
        if not info.thieves:
            return f"{worn}, эта пара ещё никем не украдена :с"
        if len(info.thieves) == 1:
            return f"{worn}, последний раз их у тебя стащил: @{info.thieves[0]}"
        return f"{worn}, последний раз их у тебя стащили: {_join_tags(info.thieves)}"

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return None


class PantsCollectionCommand(_PantsServiceCommand):
    """``!коллекциятрусов`` — коллекция на канале: уникальные пары, у скольких зрителей
    утащены, последняя пара.

    Формулировки без рода и без глаголов в прошедшем времени к спрашивающему:
    пол чаттера неизвестен («ты собрал/украл» нельзя).
    """

    command_name = "pants_collection"
    command_aliases = ["коллекциятрусов", "pantscollection"]
    command_description = "Твоя коллекция трусов на этом канале"

    cooldown_timer_per_chat = None
    cooldown_timer_per_user = PANTS_PERSONAL_USER_COOLDOWN_SEC
    unanswered_reply = (
        "@{user}, что-то сломалось в стиралке, и твои трусы не посчитались :с Попробуй ещё раз чуть позже!"
    )

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        chatter = await self.chatters.get_active_chatter(streamer.login_name, user)
        if chatter is None or not chatter.twitch_id:
            return "Не вижу тебя в чате :<"

        summary = await self._pants.my_summary(int(streamer.twitch_id), chatter.twitch_id)
        if summary is None:
            return None
        if summary.total == 0:
            return f"@{user}, в твоей коллекции с этого канала пока пусто :с"
        collected = (
            f"@{user}, в твоей коллекции {_count_with_form(summary.unique_kinds, _KIND_FORMS)}"
            f" от {_count_with_form(summary.unique_targets, _VIEWER_FORMS)}"
        )
        if summary.last_style is None:
            return collected
        if summary.last_is_self:
            return f"{collected}, последние {summary.last_style.title()} — твои собственные"
        return f"{collected}, последние {summary.last_style.title()} от @{summary.last_target_display_name}"

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return None


class PantsChannelTopCommand(_PantsServiceCommand):
    """``!трусыканала`` — топ-3 забравших и терявших за последний месяц."""

    command_name = "pants_channel_top"
    command_aliases = ["трусыканала"]
    command_description = "Топ трусов канала за последний месяц"

    cooldown_timer_per_chat = 30
    cooldown_timer_per_user = 60

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        tops = await self._pants.channel_month_top(int(streamer.twitch_id), limit=3)
        if tops is None:
            return "Что-то сломалось в стиралке, и рейтинг трусов не посчитался :с Попробуй ещё раз чуть позже!"
        stolen, lost = tops
        if not stolen and not lost:
            return "За последний месяц на этом канале трусы ни разу не разыгрывались"
        parts = []
        if stolen:
            parts.append(f"больше всего трусов забрали: {_join_top(stolen)}")
        if lost:
            lead = "Чаще" if parts else "чаще"
            parts.append(f"{lead} всего теряли свои трусы: {_join_top(lost)}")
        return "За последний месяц на этом канале " + ". ".join(parts)

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return None


class PantsRatingCommand(SimpleCDCommand):
    """``!рейтингтрусов`` — ссылка на веб-рейтинг канала."""

    command_name = "pants_rating"
    command_aliases = ["рейтингтрусов", "топтрусов", "pantstop"]
    command_description = "Ссылка на рейтинг трусов канала"

    cooldown_timer_per_chat = 10
    cooldown_timer_per_user = 30

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        return f"Рейтинг трусов канала: https://bot.quantum0.ru/pants/{streamer.login_name}"

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return None
