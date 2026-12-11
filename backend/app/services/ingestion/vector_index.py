from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from math import sqrt
import re
from typing import Any
from uuid import UUID

from pgvector.sqlalchemy import HALFVEC, Vector
from sqlalchemy import cast as sa_cast, delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.session import SessionLocal
from app.models.document_chunk import DocumentChunk
from app.services.ingestion.errors import ExternalDependencyError

_LEXICAL_TOKEN_RE = re.compile(r"[a-z0-9]+")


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

    async def query_hybrid(
        self,
        *,
        namespace: str,
        vector: list[float],
        query_text: str,
        top_k: int,
        metadata_filter: dict[str, Any] | None = None,
        rrf_k: int = 60,
    ) -> list[VectorSearchMatch]:
        _ = (query_text, rrf_k)
        if metadata_filter is not None:
            return await self.query(
                namespace=namespace,
                vector=vector,
                top_k=top_k,
                metadata_filter=metadata_filter,
            )
        return await self.query(namespace=namespace, vector=vector, top_k=top_k)


_LEXICAL_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _lexical_score(query_text: str, metadata: dict[str, Any]) -> float:
    query_terms = set(_LEXICAL_TOKEN_RE.findall(query_text.lower()))
    if not query_terms:
        return 0.0
    haystack = f"{metadata.get('source_name', '')} {metadata.get('chunk_text', '') or metadata.get('text', '')}".lower()
    doc_tokens = _LEXICAL_TOKEN_RE.findall(haystack)
    if not doc_tokens:
        return 0.0
    doc_term_set = set(doc_tokens)
    overlap = len(query_terms.intersection(doc_term_set))
    if overlap == 0:
        return 0.0
    coverage = overlap / len(query_terms)
    tf_boost = sum(min(doc_tokens.count(term), 5) for term in query_terms) / (len(query_terms) * 5.0)
    return (0.75 * coverage) + (0.25 * tf_boost)


def reciprocal_rank_fusion(
    dense_matches: list[VectorSearchMatch],
    lexical_matches: list[VectorSearchMatch],
    *,
    top_k: int,
    rrf_k: int = 60,
) -> list[VectorSearchMatch]:
    """Fuse dense and lexical rankings with Reciprocal Rank Fusion (1 / (k + rank))."""
    if top_k <= 0:
        return []
    k = max(rrf_k, 1)
    fused_scores: dict[str, float] = {}
    metadata_by_id: dict[str, dict[str, Any]] = {}

    for rank, match in enumerate(dense_matches, start=1):
        fused_scores[match.id] = fused_scores.get(match.id, 0.0) + (1.0 / (k + rank))
        metadata_by_id.setdefault(match.id, dict(match.metadata))

    for rank, match in enumerate(lexical_matches, start=1):
        fused_scores[match.id] = fused_scores.get(match.id, 0.0) + (1.0 / (k + rank))
        metadata_by_id.setdefault(match.id, dict(match.metadata))

    ordered = sorted(fused_scores.items(), key=lambda entry: (-entry[1], entry[0]))[:top_k]
    return [
        VectorSearchMatch(id=match_id, score=round(score, 8), metadata=metadata_by_id[match_id])
        for match_id, score in ordered
    ]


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

    async def query_hybrid(
        self,
        *,
        namespace: str,
        vector: list[float],
        query_text: str,
        top_k: int,
        metadata_filter: dict[str, Any] | None = None,
        rrf_k: int = 60,
    ) -> list[VectorSearchMatch]:
        candidate_k = max(top_k * 3, 15)
        dense_matches = await self.query(
            namespace=namespace,
            vector=vector,
            top_k=candidate_k,
            metadata_filter=metadata_filter,
        )
        if not query_text.strip():
            return dense_matches[:top_k]

        bucket = self._store.get(namespace, {})
        lexical_matches: list[VectorSearchMatch] = []
        for payload in bucket.values():
            if not _matches_filter(payload.metadata, metadata_filter):
                continue
            lex_score = _lexical_score(query_text, payload.metadata)
            if lex_score > 0.0:
                lexical_matches.append(
                    VectorSearchMatch(id=payload.id, score=lex_score, metadata=dict(payload.metadata))
                )
        lexical_matches.sort(key=lambda item: (-item.score, item.id))
        if not lexical_matches:
            return dense_matches[:top_k]
        return reciprocal_rank_fusion(
            dense_matches,
            lexical_matches[:candidate_k],
            top_k=top_k,
            rrf_k=rrf_k,
        )


INDEXED_VECTOR_DIMS: frozenset[int] = frozenset({384, 768, 1024, 1536})
INDEXED_HALFVEC_DIMS: frozenset[int] = frozenset({3072})


def hnsw_cast_embedding(column: Any, dim: int) -> Any:
    """Cast an untyped pgvector column to match the partial HNSW expression index for `dim`."""
    if dim in INDEXED_VECTOR_DIMS:
        return sa_cast(column, Vector(dim))
    if dim in INDEXED_HALFVEC_DIMS:
        return sa_cast(column, HALFVEC(dim))
    return column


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
        embedding_expr = hnsw_cast_embedding(DocumentChunk.embedding, len(vector))
        distance = embedding_expr.cosine_distance(vector)
        stmt = select(DocumentChunk.id, DocumentChunk.metadata_json, (1.0 - distance).label("score")).where(
            DocumentChunk.namespace == namespace,
            func.vector_dims(DocumentChunk.embedding) == len(vector),
        )
        if metadata_filter:
            stmt = stmt.where(DocumentChunk.metadata_json.contains(metadata_filter))
        stmt = stmt.order_by(distance.asc(), DocumentChunk.id.asc()).limit(top_k)

        try:
            async with self._session_factory() as session:
                # Enable pgvector 0.8+ iterative HNSW scan so filtered namespace queries
                # never under-fetch on smaller bins. Safe no-op on pgvector < 0.8.
                try:
                    async with session.begin_nested():
                        await session.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
                except Exception:  # noqa: BLE001
                    pass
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

    async def query_hybrid(
        self,
        *,
        namespace: str,
        vector: list[float],
        query_text: str,
        top_k: int,
        metadata_filter: dict[str, Any] | None = None,
        rrf_k: int = 60,
    ) -> list[VectorSearchMatch]:
        if top_k <= 0:
            return []
        candidate_k = max(top_k * 3, 15)
        dense_matches = await self.query(
            namespace=namespace,
            vector=vector,
            top_k=candidate_k,
            metadata_filter=metadata_filter,
        )
        if not query_text.strip():
            return dense_matches[:top_k]

        or_terms = [tok for tok in _LEXICAL_TOKEN_RE.findall(query_text.lower()) if len(tok) >= 2][:16]
        if or_terms:
            ts_query = func.to_tsquery("english", " | ".join(dict.fromkeys(or_terms)))
        else:
            ts_query = func.plainto_tsquery("english", query_text)
        rank_expr = func.ts_rank_cd(DocumentChunk.content_tsv, ts_query)
        stmt = select(DocumentChunk.id, DocumentChunk.metadata_json, rank_expr.label("score")).where(
            DocumentChunk.namespace == namespace,
            DocumentChunk.content_tsv.op("@@")(ts_query),
        )
        if metadata_filter:
            stmt = stmt.where(DocumentChunk.metadata_json.contains(metadata_filter))
        stmt = stmt.order_by(rank_expr.desc(), DocumentChunk.id.asc()).limit(candidate_k)

        try:
            async with self._session_factory() as session:
                rows = (await session.execute(stmt)).all()
        except Exception as exc:
            raise ExternalDependencyError(stage="query", message="Failed to query pgvector full-text index") from exc

        lexical_matches = [
            VectorSearchMatch(
                id=str(row.id),
                score=float(row.score) if row.score is not None else 0.0,
                metadata=dict(row.metadata_json or {}),
            )
            for row in rows
        ]
        if not lexical_matches:
            return dense_matches[:top_k]
        return reciprocal_rank_fusion(
            dense_matches,
            lexical_matches,
            top_k=top_k,
            rrf_k=rrf_k,
        )


class PineconeVectorIndex(VectorIndex):
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: Any = None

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
                from pinecone import Pinecone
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
            if not isinstance(match_id, str) or not isinstance(score, (int, float, str)):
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
