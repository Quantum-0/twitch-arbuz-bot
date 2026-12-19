"""Согласованность объявленных в моделях дефолтов с реальной схемой БД (миграциями)."""

# ruff: noqa: S101

import sqlalchemy as sa

from database.models import TwitchUserSettings

_ALLOW_SHARED_CHAT_DEFAULT = """
SELECT column_default FROM information_schema.columns
WHERE table_name = 'twitch_user_settings' AND column_name = 'allow_shared_chat'
"""


async def test_allow_shared_chat_default_is_true_in_model_and_db(test_engine):
    """Python-дефолт, серверный дефолт в модели и дефолт в базе — одно значение (true).

    Раньше в модели был серверный `false` при Python-дефолте `True` и `true` в миграции,
    добавившей колонку.
    """
    column = TwitchUserSettings.__table__.c.allow_shared_chat

    assert column.default is not None
    assert column.default.arg is True
    assert column.server_default is not None
    assert str(column.server_default.arg).lower() == "true"

    async with test_engine.connect() as conn:
        db_default = await conn.scalar(sa.text(_ALLOW_SHARED_CHAT_DEFAULT))

    assert db_default is not None
    assert db_default.lower() == "true"
