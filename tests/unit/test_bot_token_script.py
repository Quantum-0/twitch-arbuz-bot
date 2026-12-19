# ruff: noqa: S101, ARG001, ARG002

"""``regenerate_bot_token.py``: токены бота — в файл с правами 0600, не в stdout."""

import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock

import regenerate_bot_token as script


def test_tokens_file_is_private_and_uses_env_names(tmp_path):
    path = tmp_path / ".bot_tokens.env"

    written = script.write_tokens_file("access-token", "refresh-token", path)

    assert written == path
    assert path.read_text(encoding="utf-8") == "BOT_ACCESS_TOKEN=access-token\nBOT_REFRESH_TOKEN=refresh-token\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_existing_file_is_rewritten_and_tightened(tmp_path):
    path = tmp_path / ".bot_tokens.env"
    path.write_text("OLD=1\n", encoding="utf-8")
    path.chmod(0o644)

    script.write_tokens_file("access-token", "refresh-token", path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "OLD" not in path.read_text(encoding="utf-8")


async def test_obtain_and_store_tokens_keeps_secrets_out_of_stdout(tmp_path, monkeypatch, capsys):
    """Токены — только в файл: stdout уходит в историю терминала, скриншоты и логи сессии."""
    twitch = SimpleNamespace(close=AsyncMock())
    authenticator = SimpleNamespace(authenticate=AsyncMock(return_value=("access-token", "refresh-token")))

    def fake_authenticator(*_args, **_kwargs):
        return authenticator

    monkeypatch.setattr(script, "Twitch", AsyncMock(return_value=twitch))
    monkeypatch.setattr(script, "UserAuthenticator", fake_authenticator)
    target = tmp_path / ".bot_tokens.env"

    path = await script.obtain_and_store_tokens(target)

    assert path == target
    assert "BOT_ACCESS_TOKEN=access-token" in path.read_text(encoding="utf-8")
    assert capsys.readouterr().out == ""
    twitch.close.assert_awaited_once()


async def test_generate_bot_tokens_prints_path_only(tmp_path, monkeypatch, capsys):
    stored = tmp_path / ".bot_tokens.env"
    monkeypatch.setattr(script, "obtain_and_store_tokens", AsyncMock(return_value=stored))

    await script.generate_bot_tokens()

    out = capsys.readouterr().out
    assert str(stored) in out
