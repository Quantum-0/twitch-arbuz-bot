import logging

from database.models import TwitchUserSettings, User
from services.pants import TopEntry
from twitch.chat.base.cooldown_command import SimpleCDCommand

logger = logging.getLogger(__name__)


def _join_names(entries: list[TopEntry]) -> str:
    """«A, B и C» — перечисление имён для сообщений топа."""
    names = [entry.display_name for entry in entries]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " и " + names[-1]


class MyPantsCommand(SimpleCDCommand):
    """``!моитрусы`` — сколько трусов собрал на канале + последняя кража."""

    command_name = "my_pants"
    command_aliases = ["моитрусы", "mypants"]
    command_description = "Сколько трусов ты собрал на канале"

    cooldown_timer_per_chat = 5
    cooldown_timer_per_user = 30

    def is_enabled(self, streamer_settings: TwitchUserSettings) -> bool:
        return streamer_settings.enable_pants

    async def _handle(self, streamer: User, user: str, message: str) -> str | None:
        chatter = await self.chat_bot.get_active_chatter(streamer.login_name, user)
        if chatter is None:
            return "Не вижу тебя в чате :<"

        from container_runtime import get_container

        summary = await get_container().pants().my_summary(int(streamer.twitch_id), chatter.twitch_id)
        if summary is None or summary.total == 0:
            return f"@{user}, ты пока не собрал ни одних трусов на этом канале :с"
        if summary.last_style is None:
            return f"@{user}, ты собрал на этом канале {summary.total} трусов"
        if summary.last_is_self:
            return (
                f"@{user}, ты собрал на этом канале {summary.total} трусов,"
                f" последние {summary.last_style.title()} ты оставил у себя"
            )
        return (
            f"@{user}, ты собрал на этом канале {summary.total} трусов,"
            f" последние {summary.last_style.title()} ты украл у @{summary.last_target_display_name}"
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

        stolen, lost = await get_container().pants().channel_month_top(int(streamer.twitch_id), limit=3)
        if not stolen and not lost:
            return f"За последний месяц на канале {streamer.login_name} ещё никто ничего не таскал :с"
        parts = [f"За последний месяц на канале {streamer.login_name}"]
        if stolen:
            parts.append(f"{_join_names(stolen)} забрали больше всех трусов")
        if lost:
            parts.append(f"{_join_names(lost)} чаще всего теряли свои трусы")
        return ", ".join(parts)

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
