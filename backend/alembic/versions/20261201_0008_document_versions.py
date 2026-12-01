"""Add document version tracking (item_versions table and items version columns).

Revision ID: 20261201_0008
Revises: 20261201_0007
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "20261201_0008"
down_revision = "20261201_0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("items", sa.Column("current_version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("items", sa.Column("change_note", sa.String(500), nullable=True))

    op.create_table(
        "item_versions",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("item_id", pg.UUID(as_uuid=True), sa.ForeignKey("items.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("uploaded_by", pg.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("source_name", sa.String(255), nullable=False),
        sa.Column("media_type", sa.String(100), nullable=True),
        sa.Column("storage_path", sa.Text(), nullable=True),
        sa.Column("raw_text", sa.Text(), nullable=True),
        sa.Column("content_hash", sa.String(64), nullable=True),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("change_note", sa.String(500), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("item_id", "version_number"),
        sa.CheckConstraint("status IN ('queued','running','ready','failed','superseded')", name="valid_status"),
    )
    op.create_index("ix_item_versions_item_id", "item_versions", ["item_id"])
    op.create_index("ix_item_versions_item_created", "item_versions", ["item_id", "created_at"])

    # Backfill existing items as version 1 so history is populated immediately.
    op.execute(
        """
        INSERT INTO item_versions (
            item_id, version_number, uploaded_by, source_name, media_type,
            storage_path, raw_text, content_hash, chunk_count, status, created_at
        )
        SELECT
            id, 1, user_id, source_name, media_type,
            storage_path, raw_text, content_hash, chunk_count,
            CASE WHEN last_ingested_at IS NOT NULL THEN 'ready' ELSE 'queued' END,
            created_at
        FROM items
        """
    )


def downgrade() -> None:
    op.drop_index("ix_item_versions_item_created", table_name="item_versions")
    op.drop_index("ix_item_versions_item_id", table_name="item_versions")
    op.drop_table("item_versions")
    op.drop_column("items", "change_note")
    op.drop_column("items", "current_version")
