from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from math import sqrt
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.session import SessionLocal
from app.models.document_chunk import DocumentChunk
from app.services.ingestion.errors import ExternalDependencyError


@dataclass(slots=True)
class VectorPayload:
    id: str
    values: list[float]
    metadata: dict[str, str | int | float | bool]


@dataclass(slots=True)
class VectorSearchMatch:
    id: str
    score: float
    metadata: dict[str, Any]


class VectorIndex:
    async def upsert(self, *, namespace: str, vectors: list[VectorPayload]) -> None:
        raise NotImplementedError

    async def delete_by_item_id(self, *, namespace: str, item_id: UUID) -> None:
        raise NotImplementedError

    async def delete_namespace(self, *, namespace: str) -> None:
        raise NotImplementedError

    async def query(
        self,
        *,
        namespace: str,
        vector: list[float],
        top_k: int,
        metadata_filter: dict[str, Any] | None = None,
    ) -> list[VectorSearchMatch]:
        raise NotImplementedError


def _cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or not right:
        return 0.0

    limit = min(len(left), len(right))
    numerator = sum(left[index] * right[index] for index in range(limit))
    left_norm = sqrt(sum(value * value for value in left[:limit]))
    right_norm = sqrt(sum(value * value for value in right[:limit]))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return numerator / (left_norm * right_norm)


def _match_attr(match: object, name: str) -> object:
    if isinstance(match, dict):
        return match.get(name)
    return getattr(match, name, None)


def _match_metadata(match: object) -> dict[str, Any]:
    metadata = _match_attr(match, "metadata")
    if isinstance(metadata, dict):
        return {str(key): value for key, value in metadata.items()}
    return {}


def _parse_optional_uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return UUID(value.strip())
        except ValueError:
            return None
    return None


def _matches_filter(metadata: dict[str, Any], metadata_filter: dict[str, Any] | None) -> bool:
    if not metadata_filter:
        return True
    for key, expected in metadata_filter.items():
        if metadata.get(key) != expected:
            return False
    return True


class InMemoryVectorIndex(VectorIndex):
    def __init__(self) -> None:
        self._store: dict[str, dict[str, VectorPayload]] = {}

    async def upsert(self, *, namespace: str, vectors: list[VectorPayload]) -> None:
        bucket = self._store.setdefault(namespace, {})
        for vector in vectors:
            bucket[vector.id] = vector
        await asyncio.sleep(0)

    async def delete_by_item_id(self, *, namespace: str, item_id: UUID) -> None:
        bucket = self._store.get(namespace, {})
        target = str(item_id)
        to_delete = [key for key, vector in bucket.items() if str(vector.metadata.get("item_id")) == target]
        for key in to_delete:
            bucket.pop(key, None)
        await asyncio.sleep(0)

    async def delete_namespace(self, *, namespace: str) -> None:
        self._store.pop(namespace, None)

    async def query(
        self,
        *,
        namespace: str,
        vector: list[float],
        top_k: int,
        metadata_filter: dict[str, Any] | None = None,
    ) -> list[VectorSearchMatch]:
        bucket = self._store.get(namespace, {})
        matches = [
            VectorSearchMatch(
                id=payload.id,
                score=_cosine_similarity(vector, payload.values),
                metadata=dict(payload.metadata),
            )
            for payload in bucket.values()
            if _matches_filter(payload.metadata, metadata_filter)
        ]
        matches.sort(key=lambda item: (-item.score, item.id))
        await asyncio.sleep(0)
        return matches[:top_k]


class PgVectorIndex(VectorIndex):
    """Postgres + pgvector default vector index with JSONB metadata filtering."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession] | None = None) -> None:
        self._session_factory = session_factory or SessionLocal

    async def upsert(self, *, namespace: str, vectors: list[VectorPayload]) -> None:
        if not vectors:
            return
        now = datetime.now(UTC)
        rows = [
            {
                "id": vector.id,
                "namespace": namespace,
                "bin_id": _parse_optional_uuid(vector.metadata.get("bin_id")),
                "item_id": _parse_optional_uuid(vector.metadata.get("item_id")),
                "chunk_index": int(vector.metadata.get("chunk_index", 0) or 0),
                "chunk_text": str(vector.metadata.get("chunk_text", "")),
                "embedding": [float(v) for v in vector.values],
                "metadata_json": dict(vector.metadata),
                "updated_at": now,
            }
            for vector in vectors
        ]
        stmt = pg_insert(DocumentChunk).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=[DocumentChunk.id],
            set_={
                "namespace": stmt.excluded.namespace,
                "bin_id": stmt.excluded.bin_id,
                "item_id": stmt.excluded.item_id,
                "chunk_index": stmt.excluded.chunk_index,
                "chunk_text": stmt.excluded.chunk_text,
                "embedding": stmt.excluded.embedding,
                "metadata_json": stmt.excluded.metadata_json,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        try:
            async with self._session_factory() as session:
                await session.execute(stmt)
                await session.commit()
        except Exception as exc:
            raise ExternalDependencyError(stage="upsert", message="Failed to upsert vectors to pgvector") from exc

    async def delete_by_item_id(self, *, namespace: str, item_id: UUID) -> None:
        try:
            async with self._session_factory() as session:
                await session.execute(
                    delete(DocumentChunk).where(
                        DocumentChunk.namespace == namespace,
                        DocumentChunk.item_id == item_id,
                    )
                )
                await session.commit()
        except Exception as exc:
            raise ExternalDependencyError(
                stage="delete",
                message="Failed to delete stale vectors by item_id from pgvector",
                retriable=True,
            ) from exc

    async def delete_namespace(self, *, namespace: str) -> None:
        try:
            async with self._session_factory() as session:
                await session.execute(delete(DocumentChunk).where(DocumentChunk.namespace == namespace))
                await session.commit()
        except Exception as exc:
            raise ExternalDependencyError(
                stage="delete",
                message="Failed to delete vector namespace from pgvector",
                retriable=True,
            ) from exc

    async def query(
        self,
        *,
        namespace: str,
        vector: list[float],
        top_k: int,
        metadata_filter: dict[str, Any] | None = None,
    ) -> list[VectorSearchMatch]:
        if not vector or top_k <= 0:
            return []
        distance = DocumentChunk.embedding.cosine_distance(vector)
        stmt = select(DocumentChunk.id, DocumentChunk.metadata_json, (1.0 - distance).label("score")).where(
            DocumentChunk.namespace == namespace,
            func.vector_dims(DocumentChunk.embedding) == len(vector),
        )
        if metadata_filter:
            stmt = stmt.where(DocumentChunk.metadata_json.contains(metadata_filter))
        stmt = stmt.order_by(distance.asc(), DocumentChunk.id.asc()).limit(top_k)

        try:
            async with self._session_factory() as session:
                rows = (await session.execute(stmt)).all()
        except Exception as exc:
            raise ExternalDependencyError(stage="query", message="Failed to query pgvector index") from exc

        return [
            VectorSearchMatch(
                id=str(row.id),
                score=float(row.score) if row.score is not None else 0.0,
                metadata=dict(row.metadata_json or {}),
            )
            for row in rows
        ]


class PineconeVectorIndex(VectorIndex):
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = None

    def _index(self, *, stage: str):
        if not self._settings.pinecone_api_key:
            raise ExternalDependencyError(stage=stage, message="PINECONE_API_KEY is required", retriable=False)
        if not self._settings.pinecone_host and not self._settings.pinecone_index_name:
            raise ExternalDependencyError(
                stage=stage,
                message="PINECONE_HOST or PINECONE_INDEX_NAME is required",
                retriable=False,
            )

        if self._client is None:
            try:
                from pinecone import Pinecone  # type: ignore[import-not-found]
            except ImportError as exc:
                raise ExternalDependencyError(
                    stage=stage,
                    message="pinecone package is not installed",
                    retriable=False,
                ) from exc
            self._client = Pinecone(api_key=self._settings.pinecone_api_key)

        if self._settings.pinecone_host:
            return self._client.Index(host=self._settings.pinecone_host)
        return self._client.Index(self._settings.pinecone_index_name)

    async def upsert(self, *, namespace: str, vectors: list[VectorPayload]) -> None:
        payload = [
            {
                "id": vector.id,
                "values": vector.values,
                "metadata": vector.metadata,
            }
            for vector in vectors
        ]
        index = self._index(stage="upsert")
        try:
            await asyncio.to_thread(index.upsert, vectors=payload, namespace=namespace)
        except Exception as exc:
            raise ExternalDependencyError(stage="upsert", message="Failed to upsert vectors to Pinecone") from exc

    async def delete_by_item_id(self, *, namespace: str, item_id: UUID) -> None:
        index = self._index(stage="delete")
        try:
            await asyncio.to_thread(index.delete, namespace=namespace, filter={"item_id": str(item_id)})
        except Exception as exc:
            raise ExternalDependencyError(
                stage="delete",
                message="Failed to delete stale vectors by item_id",
                retriable=True,
            ) from exc

    async def delete_namespace(self, *, namespace: str) -> None:
        index = self._index(stage="delete")
        try:
            await asyncio.to_thread(index.delete, namespace=namespace, delete_all=True)
        except Exception as exc:
            raise ExternalDependencyError(stage="delete", message="Failed to delete vector namespace", retriable=True) from exc

    async def query(
        self,
        *,
        namespace: str,
        vector: list[float],
        top_k: int,
        metadata_filter: dict[str, Any] | None = None,
    ) -> list[VectorSearchMatch]:
        index = self._index(stage="query")
        query_kwargs: dict[str, Any] = {
            "vector": vector,
            "top_k": top_k,
            "namespace": namespace,
            "include_values": False,
            "include_metadata": True,
        }
        if metadata_filter:
            query_kwargs["filter"] = metadata_filter
        try:
            response = await asyncio.to_thread(index.query, **query_kwargs)
        except Exception as exc:
            raise ExternalDependencyError(stage="query", message="Failed to query Pinecone vectors") from exc

        raw_matches = _match_attr(response, "matches")
        if not isinstance(raw_matches, list):
            return []

        matches: list[VectorSearchMatch] = []
        for raw_match in raw_matches:
            match_id = _match_attr(raw_match, "id")
            score = _match_attr(raw_match, "score")
            if not isinstance(match_id, str) or score is None:
                continue
            matches.append(
                VectorSearchMatch(
                    id=match_id,
                    score=float(score),
                    metadata=_match_metadata(raw_match),
                )
            )
        return matches


def build_vector_index(settings: Settings) -> VectorIndex:
    backend = settings.vector_index_backend.lower()
    if backend == "memory":
        return InMemoryVectorIndex()
    if backend == "pinecone":
        return PineconeVectorIndex(settings)
    return PgVectorIndex()
