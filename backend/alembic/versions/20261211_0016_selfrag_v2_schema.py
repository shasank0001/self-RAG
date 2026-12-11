"""Add Self-RAG v2 parent-child chunk columns, contextual prefix FTS support, and bin contextual retrieval flag.

Revision ID: 20261211_0016
Revises: 20261211_0015
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision: str = "20261211_0016"
down_revision: Union[str, Sequence[str], None] = "20261211_0015"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("document_chunks", sa.Column("parent_chunk_id", sa.String(length=128), nullable=True))
    op.add_column("document_chunks", sa.Column("parent_text", sa.Text(), nullable=True))
    op.add_column("document_chunks", sa.Column("context_prefix", sa.Text(), nullable=True))

    op.drop_index("ix_document_chunks_content_tsv", table_name="document_chunks")
    op.drop_column("document_chunks", "content_tsv")
    op.add_column(
        "document_chunks",
        sa.Column(
            "content_tsv",
            pg.TSVECTOR(),
            sa.Computed(
                "to_tsvector('english', coalesce(context_prefix, '') || ' ' || coalesce(chunk_text, ''))",
                persisted=True,
            ),
            nullable=True,
        ),
    )
    op.create_index("ix_document_chunks_content_tsv", "document_chunks", ["content_tsv"], postgresql_using="gin")
    op.create_index(
        "ix_document_chunks_namespace_item_chunk_index",
        "document_chunks",
        ["namespace", "item_id", "chunk_index"],
    )
    op.create_index(
        "ix_document_chunks_namespace_parent_chunk_id",
        "document_chunks",
        ["namespace", "parent_chunk_id"],
    )

    op.add_column(
        "bins",
        sa.Column(
            "contextual_retrieval_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("bins", "contextual_retrieval_enabled")

    op.drop_index("ix_document_chunks_namespace_parent_chunk_id", table_name="document_chunks")
    op.drop_index("ix_document_chunks_namespace_item_chunk_index", table_name="document_chunks")
    op.drop_index("ix_document_chunks_content_tsv", table_name="document_chunks")
    op.drop_column("document_chunks", "content_tsv")
    op.add_column(
        "document_chunks",
        sa.Column(
            "content_tsv",
            pg.TSVECTOR(),
            sa.Computed("to_tsvector('english', coalesce(chunk_text, ''))", persisted=True),
            nullable=True,
        ),
    )
    op.create_index("ix_document_chunks_content_tsv", "document_chunks", ["content_tsv"], postgresql_using="gin")

    op.drop_column("document_chunks", "context_prefix")
    op.drop_column("document_chunks", "parent_text")
    op.drop_column("document_chunks", "parent_chunk_id")
