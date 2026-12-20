"""remove legacy memealerts token

Revision ID: b383db977988
Revises: 4dded4859e5b
Create Date: 2026-12-20 23:16:04.604343

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b383db977988"
down_revision: str | Sequence[str] | None = "4dded4859e5b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Убрать токен старой (ручной) интеграции Memealerts: остался только OAuth."""
    op.drop_column("memealerts_settings", "memealerts_token")


def downgrade() -> None:
    """Downgrade schema."""
    op.add_column("memealerts_settings", sa.Column("memealerts_token", sa.String(), autoincrement=False, nullable=True))
