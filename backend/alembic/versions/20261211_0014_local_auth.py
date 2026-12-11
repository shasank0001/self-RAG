"""Add local auth columns (auth_provider, password_hash) to users.

Revision ID: 20261211_0014
Revises: 20261203_0013
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "20261211_0014"
down_revision: Union[str, Sequence[str], None] = "20261203_0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("auth_provider", sa.String(length=32), server_default=sa.text("'clerk'"), nullable=False),
    )
    op.add_column(
        "users",
        sa.Column("password_hash", sa.Text(), nullable=True),
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_users_local_email_lower
        ON users (lower(email))
        WHERE auth_provider = 'local' AND email IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_users_local_email_lower")
    op.drop_column("users", "password_hash")
    op.drop_column("users", "auth_provider")
