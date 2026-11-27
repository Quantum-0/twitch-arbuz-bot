import logging

from database.models import TwitchUserSettings, User
from services.pants import TopEntry
from twitch.chat.base.cooldown_command import SimpleCDCommand
from utils.pants import pants_count

logger = logging.getLogger(__name__)

# Личные команды статистики (!моитрусы, !коллекциятрусов): антифлуд только на юзера.
# Канального КД нет — ответ адресный и про самого спрашивающего, соседям не мешает.
PANTS_PERSONAL_USER_COOLDOWN_SEC = 5 * 60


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


class MyPantsCommand(SimpleCDCommand):
    """``!моитрусы`` — какие трусы на тебе сейчас и кто их в последний раз таскал."""

    command_name = "my_pants"
    command_aliases = ["моитрусы", "mypants"]
    command_description = "Какие трусы на тебе сейчас и кто их последние воры"

    cooldown_timer_per_chat = None
    cooldown_timer_per_user = PANTS_PERSONAL_USER_COOLDOWN_SEC

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        chatter = await self.chat_bot.get_active_chatter(streamer.login_name, user)
        # Без twitch-id пару не найти (ключ pants_current)
        if chatter is None or not chatter.twitch_id:
            return "Не вижу тебя в чате :<"

        from container_runtime import get_container

        info = await get_container().pants().my_current(chatter.twitch_id, chatter.login, chatter.name)
        if info is None:
            return f"@{user}, что-то сломалось в стиралке, и твои трусы не нашлись :с Попробуй ещё раз чуть позже!"
        worn = f"@{user}, на тебе сейчас {info.style.title()}"
        if not info.thieves:
            return f"{worn}, эта пара ещё никем не украдена :с"
        return f"{worn}, последний раз их у тебя стащили: {_join_tags(info.thieves)}"

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return None


class PantsCollectionCommand(SimpleCDCommand):
    """``!коллекциятрусов`` — коллекция на канале: сколько набрано + последнее пополнение.

    Формулировки без рода и без глаголов в прошедшем времени к спрашивающему:
    пол чаттера неизвестен («ты собрал/украл» — нельзя).
    """

    command_name = "pants_collection"
    command_aliases = ["коллекциятрусов", "pantscollection"]
    command_description = "Твоя коллекция трусов на этом канале"

    cooldown_timer_per_chat = None
    cooldown_timer_per_user = PANTS_PERSONAL_USER_COOLDOWN_SEC

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        chatter = await self.chat_bot.get_active_chatter(streamer.login_name, user)
        if chatter is None:
            return "Не вижу тебя в чате :<"

        from container_runtime import get_container

        summary = await get_container().pants().my_summary(int(streamer.twitch_id), chatter.twitch_id)
        if summary is None:
            return f"@{user}, что-то сломалось в стиралке, и твои трусы не посчитались :с Попробуй ещё раз чуть позже!"
        collected = f"@{user}, в твоей коллекции с этого канала {pants_count(summary.total)}"
        if summary.total == 0:
            return f"@{user}, в твоей коллекции с этого канала пока пусто :с"
        if summary.last_style is None:
            return collected
        if summary.last_is_self:
            return f"{collected}, последнее пополнение — твои собственные {summary.last_style.title()}"
        return (
            f"{collected}, последнее пополнение — {summary.last_style.title()} от @{summary.last_target_display_name}"
        )

    async def _cooldown_reply(self, user: str, delay: int) -> str | None:
        return None


class PantsChannelTopCommand(SimpleCDCommand):
    """``!трусыканала`` — топ-3 забравших и терявших за последний месяц."""

    command_name = "pants_channel_top"
    command_aliases = ["трусыканала"]
    command_description = "Топ трусов канала за последний месяц"

    cooldown_timer_per_chat = 30
    cooldown_timer_per_user = 60

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        from container_runtime import get_container

        tops = await get_container().pants().channel_month_top(int(streamer.twitch_id), limit=3)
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
