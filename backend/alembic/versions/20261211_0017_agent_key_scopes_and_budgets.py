"""Add daily request and USD cost budget columns to api_keys for scoped agent governance.

Revision ID: 20261211_0017
Revises: 20261211_0016
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "20261211_0017"
down_revision: Union[str, Sequence[str], None] = "20261211_0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("api_keys", sa.Column("max_requests_per_day", sa.Integer(), nullable=True))
    op.add_column("api_keys", sa.Column("max_cost_usd_per_day", sa.Numeric(12, 6), nullable=True))
    op.add_column(
        "api_keys",
        sa.Column("requests_today", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "api_keys",
        sa.Column("cost_usd_today", sa.Numeric(12, 6), nullable=False, server_default=sa.text("0")),
    )
    op.add_column("api_keys", sa.Column("usage_window_date", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("api_keys", "usage_window_date")
    op.drop_column("api_keys", "cost_usd_today")
    op.drop_column("api_keys", "requests_today")
    op.drop_column("api_keys", "max_cost_usd_per_day")
    op.drop_column("api_keys", "max_requests_per_day")
