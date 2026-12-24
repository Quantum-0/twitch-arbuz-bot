import logging
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

# Алиасы спец-целей «случайный бот»/«случайный модератор» — публичные: команды
# проверяют их в тексте, чтобы отличить «цель не указана» от «ботов/модов нет».
BOT_ALIAS: frozenset[str] = frozenset(
    {
        "бот",
        "бота",
        "боту",
        "боте",
        "ботиком",
        "ботика",
        "ботику",
        "ботяра",
        "ботяры",
        "ботяре",
        "ботяру",
    }
)
MOD_ALIAS: frozenset[str] = frozenset(
    {
        "модер",
        "модера",
        "модеру",
        "модером",
        "модере",
        "модератора",
        "модератору",
        "модератором",
        "модераторша",
        "модераторшу",
        "модераторши",
    }
)


async def _replace_named_alias(
    o: str,
    streamer_name: str,
    self_name: str,
    func_get_random_user: Callable[..., Awaitable[str]],
) -> str:
    """Замена слов-алиасов «стримера/себя/рандом» на «@имя»; чужое слово — как есть."""
    if o in STREAMER_ALIAS:
        return "@" + streamer_name
    if o in SELF_ALIAS:
        return "@" + self_name
    if o in RANDOM_USER_ALIAS:
        return "@" + await func_get_random_user()
    return o


async def _resolve_special_target(
    word: str,
    func_get_random_bot: Callable[..., Awaitable[str | None]] | None,
    func_get_random_mod: Callable[..., Awaitable[str | None]] | None,
) -> str | None:
    """Резолв «@бот»/«@модер» из спец-алиаса. None — алиаса нет или в чате
    нет активных ботов/модераторов (таргет пропускается)."""
    if word in BOT_ALIAS and func_get_random_bot is not None:
        return await func_get_random_bot()
    if word in MOD_ALIAS and func_get_random_mod is not None:
        return await func_get_random_mod()
    return None


# fmt: off
STREAMER_ALIAS: frozenset[str] = frozenset(
    {
        "стримера", "стримеру", "стример",
        "стримлера", "стримлеру", "стримлер",
        "стримерша", "стримершу", "стримерши",
        "стримерка", "стримерку",
        "стримлерка", "стримлерша",
    }
)
SELF_ALIAS: frozenset[str] = frozenset(
    {
        "себя", "я", "себе", "меня", "мне", "мои",
    }
)
RANDOM_USER_ALIAS: frozenset[str] = frozenset(
    {
        "когото", "кого-то", "кого-нибудь", "когонибудь",
        "когонибуть", "кавота", "каво-та", "каво-то",
        "каво-нибудь", "рандом", "рандома", "рандому",
    }
)
ALL_USERS_ALIAS: frozenset[str] = frozenset(
    {
        "все", "всех", "all", "всем",
        "чат", "чач", "чатик",
        "чаттерсы", "чатерсов", "чатерсы", "чаттерсов", "чаттерсам", "чатерсам",
        "зрителей", "зрители",
    }
)
# fmt: on


async def extract_targets(
    text: str,
    streamer_name: str,
    self_name: str,
    func_get_random_user: Callable[..., Awaitable[str]],
    func_get_active_users: Callable[..., list[tuple[str, float]]],
    func_get_random_bot: Callable[..., Awaitable[str | None]] | None = None,
    func_get_random_mod: Callable[..., Awaitable[str | None]] | None = None,
) -> list[str]:
    # m = re.match("!\\w+ @.*[ $]", text)
    # if m:
    #     return m.lastgroup
    # else:
    #     return None
    all_users = ALL_USERS_ALIAS
    command, *other = text.split()
    other = [
        o
        for o in other
        if (o.startswith("@") and len(o) > 1)
        or o.lower()
        in [
            *list(ALL_USERS_ALIAS),
            *list(RANDOM_USER_ALIAS),
            *list(STREAMER_ALIAS),
            *list(SELF_ALIAS),
            *list(BOT_ALIAS),
            *list(MOD_ALIAS),
        ]
    ]

    result: list[str] = []
    for o in other:
        logger.debug("Handle target `%s`", o)
        # Алиасы-слова матчим без регистра («!трусы Бота»); @ники не трогаем
        if not o.startswith("@"):
            o = o.lower()
        o = await _replace_named_alias(o, streamer_name, self_name, func_get_random_user)
        if o in BOT_ALIAS or o in MOD_ALIAS:
            special = await _resolve_special_target(o, func_get_random_bot, func_get_random_mod)
            if special is None:
                # Нет активных ботов/модераторов: таргет не добавляется,
                # вызывающая команда отвечает своим «не нашли»
                logger.debug("No active bots/mods in chat, target skipped")
                continue
            o = "@" + special
            logger.debug("Target replaced to %s", o)
        if o in all_users:
            all_users = func_get_active_users(timeout=30 * 60)  # type: ignore[assignment]  # берём последних за пол часа
            if len(all_users) < 7:
                result.extend("@" + usr[0] for usr in all_users)
                continue
        if o not in result:
            result.append(o)

    return result


def join_targets(targets) -> str | None:
    if not targets:
        return None
    if len(targets) == 1:
        return targets[0]
    return ", ".join(targets[:-1]) + " и " + targets[-1]


def delay_to_seconds(delay: float | int) -> str:
    delay = int(delay)

    if delay > 300:
        mins = delay // 60
        return f"{mins} минут"

    tens = delay // 10 % 10
    ones = delay % 10
    if ones == 1 and tens != 1:
        return f"{delay} секунду"
    if ones in (2, 3, 4) and tens != 1:
        return f"{delay} секунды"
    return f"{delay} секунд"
