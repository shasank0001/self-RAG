"""Add partial expression HNSW indexes for 1536-dim pgvector embeddings.

Revision ID: 20261203_0013
Revises: 20261201_0012
"""

from alembic import op

revision = "20261203_0013"
down_revision = "20261201_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_document_chunks_embedding_hnsw_1536
        ON document_chunks
        USING hnsw ((embedding::vector(1536)) vector_cosine_ops)
        WHERE vector_dims(embedding) = 1536
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_user_memories_embedding_hnsw_1536
        ON user_memories
        USING hnsw ((embedding::vector(1536)) vector_cosine_ops)
        WHERE embedding IS NOT NULL AND vector_dims(embedding) = 1536
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_user_memories_embedding_hnsw_1536")
    op.execute("DROP INDEX IF EXISTS ix_document_chunks_embedding_hnsw_1536")
