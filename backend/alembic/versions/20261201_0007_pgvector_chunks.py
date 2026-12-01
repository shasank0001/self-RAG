"""Add pgvector extension and document_chunks table for dense + full-text retrieval.

Revision ID: 20261201_0007
Revises: 20261024_0006
"""

from alembic import op
from pgvector.sqlalchemy import Vector
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "20261201_0007"
down_revision = "20261024_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "document_chunks",
        sa.Column("id", sa.String(255), primary_key=True),
        sa.Column("namespace", sa.String(128), nullable=False),
        sa.Column("bin_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("item_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("chunk_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("chunk_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("embedding", Vector(), nullable=False),
        sa.Column("metadata_json", pg.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "content_tsv",
            pg.TSVECTOR(),
            sa.Computed("to_tsvector('english', coalesce(chunk_text, ''))", persisted=True),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_index("ix_document_chunks_namespace", "document_chunks", ["namespace"])
    op.create_index("ix_document_chunks_namespace_item_id", "document_chunks", ["namespace", "item_id"])
    op.create_index("ix_document_chunks_content_tsv", "document_chunks", ["content_tsv"], postgresql_using="gin")
    op.create_index("ix_document_chunks_metadata_json", "document_chunks", ["metadata_json"], postgresql_using="gin")


def downgrade() -> None:
    op.drop_index("ix_document_chunks_metadata_json", table_name="document_chunks")
    op.drop_index("ix_document_chunks_content_tsv", table_name="document_chunks")
    op.drop_index("ix_document_chunks_namespace_item_id", table_name="document_chunks")
    op.drop_index("ix_document_chunks_namespace", table_name="document_chunks")
    op.drop_table("document_chunks")
