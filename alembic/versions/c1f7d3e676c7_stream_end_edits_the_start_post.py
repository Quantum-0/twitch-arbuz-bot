"""stream end edits the start post

Revision ID: c1f7d3e676c7
Revises: e4c83cc96b8f
Create Date: 2026-12-26 18:41:33.299134

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c1f7d3e676c7"
down_revision: Union[str, Sequence[str], None] = "e4c83cc96b8f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Окончание стрима: кнопки под сообщением об окончании и данные стрима, сохранённые
    при отправке поста о начале (для редактирования поста и длительности)."""
    op.add_column("telegram_settings", sa.Column("stream_offline_buttons", sa.Text(), nullable=True))
    op.add_column(
        "telegram_settings", sa.Column("last_stream_meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("telegram_settings", "last_stream_meta")
    op.drop_column("telegram_settings", "stream_offline_buttons")
