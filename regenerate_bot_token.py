import asyncio
import os
from pathlib import Path

from twitchAPI.oauth import UserAuthenticator
from twitchAPI.twitch import Twitch

from config import bot_scope, settings

# Токены бота — только в файл с правами владельца: stdout уходит в историю терминала,
# скриншоты и логи сессии. Файл в .gitignore; значения переносятся в .env вручную.
TOKENS_FILE = Path(".bot_tokens.env")


def write_tokens_file(token: str, refresh_token: str, path: Path = TOKENS_FILE) -> Path:
    """Записать токены строками ``BOT_ACCESS_TOKEN`` / ``BOT_REFRESH_TOKEN`` (имена — как в .env).

    Права 0600 — и при создании, и если файл уже существовал с более широкими.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(f"BOT_ACCESS_TOKEN={token}\n")
        file.write(f"BOT_REFRESH_TOKEN={refresh_token}\n")
    path.chmod(0o600)
    return path


async def obtain_and_store_tokens(path: Path = TOKENS_FILE) -> Path:
    """Авторизовать бота в браузере и сохранить свежие токены в ``path``."""
    twitch = await Twitch(settings.twitch.client_id, settings.twitch.client_secret.get_secret_value())

    # Создаем UserAuthenticator с нужными scope
    # target_scope = [s.value for s in bot_scope]  # список строк для scope
    auth = UserAuthenticator(twitch, bot_scope, force_verify=False)

    # Откроет браузер для авторизации
    token, refresh_token = await auth.authenticate()
    await twitch.close()

    return write_tokens_file(token, refresh_token, path)


async def generate_bot_tokens():
    path = await obtain_and_store_tokens()
    print(f"\nНовые токены бота записаны в файл: {path} (права 0600). Перенесите значения в .env.")


if __name__ == "__main__":
    asyncio.run(generate_bot_tokens())
