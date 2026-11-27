"""add enable_category

Revision ID: 438279c565a1
Revises: eb7b6dc6a0ec
Create Date: 2026-11-25 03:05:24.338118

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "438279c565a1"
down_revision: str | Sequence[str] | None = "eb7b6dc6a0ec"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "twitch_user_settings",
        sa.Column("enable_category", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("twitch_user_settings", "enable_category")
