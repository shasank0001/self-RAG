from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import Computed, DateTime, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        Index("ix_document_chunks_namespace", "namespace"),
        Index("ix_document_chunks_namespace_item_id", "namespace", "item_id"),
        Index("ix_document_chunks_namespace_item_chunk_index", "namespace", "item_id", "chunk_index"),
        Index("ix_document_chunks_namespace_parent_chunk_id", "namespace", "parent_chunk_id"),
        Index("ix_document_chunks_content_tsv", "content_tsv", postgresql_using="gin"),
        Index("ix_document_chunks_metadata_json", "metadata_json", postgresql_using="gin"),
    )

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128), nullable=False)
    bin_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    item_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    chunk_text: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    parent_chunk_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    parent_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_prefix: Mapped[str | None] = mapped_column(Text, nullable=True)
    embedding: Mapped[list[float]] = mapped_column(Vector(), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    content_tsv: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed(
            "to_tsvector('english', coalesce(context_prefix, '') || ' ' || coalesce(chunk_text, ''))",
            persisted=True,
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
