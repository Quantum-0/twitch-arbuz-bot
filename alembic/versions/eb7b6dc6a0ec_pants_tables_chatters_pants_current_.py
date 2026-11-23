"""pants tables: chatters, pants_current, pants_transfers

Система учёта трусов (docs/pants.md): справочник чаттеров (id → login/display_name,
лениво заполняется участниками розыгрышей), текущий вид пары каждого чаттера
(перегенерация !сменитьтрусы + недельный авто-ресет) и иммутабельный журнал
передач (снапшот вида на момент кражи; коды видов — utils/pants.py).

Autogenerate нахватал несвязанный дрейф моделей (tts_settings external_key,
users.twitch_id unique, settings.tg_link/ds_link) — он вычищен: в миграции
только таблицы трусов.

Revision ID: eb7b6dc6a0ec
Revises: 6c48e386da09
Create Date: 2026-11-20 20:00:49.592120

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "eb7b6dc6a0ec"
down_revision: Union[str, Sequence[str], None] = "6c48e386da09"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "chatters",
        # autoincrement=False: twitch_id — внешний идентификатор, без него
        # колонка станет BIGSERIAL и разойдётся с моделью
        sa.Column("twitch_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("login", sa.String(length=64), nullable=False),
        sa.Column("display_name", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("twitch_id"),
    )
    op.create_index(op.f("ix_chatters_login"), "chatters", ["login"], unique=True)
    op.create_table(
        "pants_current",
        sa.Column("chatter_id", sa.BigInteger(), nullable=False),
        sa.Column("color", sa.SmallInteger(), nullable=False),
        sa.Column("adj", sa.SmallInteger(), nullable=False),
        sa.Column("noun", sa.SmallInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("(now() at time zone 'utc')"), nullable=False),
        sa.ForeignKeyConstraint(["chatter_id"], ["chatters.twitch_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("chatter_id"),
    )
    op.create_table(
        "pants_transfers",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("target_chatter_id", sa.BigInteger(), nullable=False),
        sa.Column("winner_chatter_id", sa.BigInteger(), nullable=False),
        sa.Column("color", sa.SmallInteger(), nullable=False),
        sa.Column("adj", sa.SmallInteger(), nullable=False),
        sa.Column("noun", sa.SmallInteger(), nullable=False),
        sa.Column("participants_count", sa.SmallInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(now() at time zone 'utc')"), nullable=False),
        sa.ForeignKeyConstraint(["target_chatter_id"], ["chatters.twitch_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["winner_chatter_id"], ["chatters.twitch_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_pants_transfers_channel_created", "pants_transfers", ["channel_id", "created_at"], unique=False)
    op.create_index("ix_pants_transfers_created", "pants_transfers", ["created_at"], unique=False)
    op.create_index(
        "ix_pants_transfers_target_created", "pants_transfers", ["target_chatter_id", "created_at"], unique=False
    )
    op.create_index(
        "ix_pants_transfers_winner_created", "pants_transfers", ["winner_chatter_id", "created_at"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_pants_transfers_winner_created", table_name="pants_transfers")
    op.drop_index("ix_pants_transfers_target_created", table_name="pants_transfers")
    op.drop_index("ix_pants_transfers_created", table_name="pants_transfers")
    op.drop_index("ix_pants_transfers_channel_created", table_name="pants_transfers")
    op.drop_table("pants_transfers")
    op.drop_table("pants_current")
    op.drop_index(op.f("ix_chatters_login"), table_name="chatters")
    op.drop_table("chatters")
