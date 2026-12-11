"""Add multi-dimension partial HNSW cosine indexes for document_chunks and user_memories.

Revision ID: 20261211_0015
Revises: 20261211_0014
"""

from typing import Sequence, Union

from alembic import op

revision: str = "20261211_0015"
down_revision: Union[str, Sequence[str], None] = "20261211_0014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_VECTOR_DIMS: tuple[int, ...] = (384, 768, 1024)
_HALFVEC_DIMS: tuple[int, ...] = (3072,)


def upgrade() -> None:
    for dim in _VECTOR_DIMS:
        op.execute(
            f"""
            CREATE INDEX IF NOT EXISTS ix_document_chunks_embedding_hnsw_{dim}
            ON document_chunks
            USING hnsw ((embedding::vector({dim})) vector_cosine_ops)
            WHERE vector_dims(embedding) = {dim}
            """
        )
        op.execute(
            f"""
            CREATE INDEX IF NOT EXISTS ix_user_memories_embedding_hnsw_{dim}
            ON user_memories
            USING hnsw ((embedding::vector({dim})) vector_cosine_ops)
            WHERE embedding IS NOT NULL AND vector_dims(embedding) = {dim}
            """
        )

    for dim in _HALFVEC_DIMS:
        # pgvector HNSW caps full-precision vector at 2000 dims; halfvec supports up to 4000 dims.
        op.execute(
            f"""
            CREATE INDEX IF NOT EXISTS ix_document_chunks_embedding_hnsw_{dim}
            ON document_chunks
            USING hnsw ((embedding::halfvec({dim})) halfvec_cosine_ops)
            WHERE vector_dims(embedding) = {dim}
            """
        )
        op.execute(
            f"""
            CREATE INDEX IF NOT EXISTS ix_user_memories_embedding_hnsw_{dim}
            ON user_memories
            USING hnsw ((embedding::halfvec({dim})) halfvec_cosine_ops)
            WHERE embedding IS NOT NULL AND vector_dims(embedding) = {dim}
            """
        )


def downgrade() -> None:
    for dim in (*_HALFVEC_DIMS, *_VECTOR_DIMS):
        op.execute(f"DROP INDEX IF EXISTS ix_user_memories_embedding_hnsw_{dim}")
        op.execute(f"DROP INDEX IF EXISTS ix_document_chunks_embedding_hnsw_{dim}")
