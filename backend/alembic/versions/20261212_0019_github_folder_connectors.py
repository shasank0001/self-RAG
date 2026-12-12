"""Add github and local_folder values to connector_provider and item_source_type enums.

Revision ID: 20261212_0019
Revises: 20261212_0018
"""

from typing import Sequence, Union

from alembic import op

revision: str = "20261212_0019"
down_revision: Union[str, Sequence[str], None] = "20261212_0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE connector_provider ADD VALUE IF NOT EXISTS 'github'")
        op.execute("ALTER TYPE connector_provider ADD VALUE IF NOT EXISTS 'local_folder'")
        op.execute("ALTER TYPE item_source_type ADD VALUE IF NOT EXISTS 'github'")
        op.execute("ALTER TYPE item_source_type ADD VALUE IF NOT EXISTS 'local_folder'")


def downgrade() -> None:
    # PostgreSQL ENUM values cannot be dropped in-place without recreating types;
    # keep downgrade as a documented no-op consistent with 20261201_0009_connectors.py.
    pass
