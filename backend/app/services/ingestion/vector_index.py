from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from math import sqrt
import re
from typing import Any
from uuid import UUID

from pgvector.sqlalchemy import HALFVEC, Vector
from sqlalchemy import cast as sa_cast, delete, func, select, text, tuple_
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
    parent_chunk_id: str | None = None
    parent_text: str | None = None
    context_prefix: str | None = None


@dataclass(slots=True)
class VectorSearchMatch:
    id: str
    score: float
    metadata: dict[str, Any]
    parent_chunk_id: str | None = None
    parent_text: str | None = None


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

    async def fetch_sibling_chunks(
        self,
        *,
        namespace: str,
        requests: list[tuple[UUID, int]],
        window: int = 1,
    ) -> dict[tuple[UUID, int], str]:
        """Return (item_id, chunk_index) -> chunk_text for sibling chunks within ±window."""
        _ = (namespace, requests, window)
        return {}


def _lexical_score(query_text: str, metadata: dict[str, Any], *, context_prefix: str | None = None) -> float:
    query_terms = set(_LEXICAL_TOKEN_RE.findall(query_text.lower()))
    if not query_terms:
        return 0.0
    prefix = context_prefix or metadata.get("context_prefix", "") or ""
    haystack = f"{metadata.get('source_name', '')} {prefix} {metadata.get('chunk_text', '') or metadata.get('text', '')}".lower()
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
    parent_by_id: dict[str, tuple[str | None, str | None]] = {}

    for rank, match in enumerate(dense_matches, start=1):
        fused_scores[match.id] = fused_scores.get(match.id, 0.0) + (1.0 / (k + rank))
        metadata_by_id.setdefault(match.id, dict(match.metadata))
        if match.id not in parent_by_id or (parent_by_id[match.id][1] is None and match.parent_text is not None):
            parent_by_id[match.id] = (match.parent_chunk_id, match.parent_text)

    for rank, match in enumerate(lexical_matches, start=1):
        fused_scores[match.id] = fused_scores.get(match.id, 0.0) + (1.0 / (k + rank))
        metadata_by_id.setdefault(match.id, dict(match.metadata))
        if match.id not in parent_by_id or (parent_by_id[match.id][1] is None and match.parent_text is not None):
            parent_by_id[match.id] = (match.parent_chunk_id, match.parent_text)

    ordered = sorted(fused_scores.items(), key=lambda entry: (-entry[1], entry[0]))[:top_k]
    return [
        VectorSearchMatch(
            id=match_id,
            score=round(score, 8),
            metadata=metadata_by_id[match_id],
            parent_chunk_id=parent_by_id.get(match_id, (None, None))[0],
            parent_text=parent_by_id.get(match_id, (None, None))[1],
        )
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
        matches: list[VectorSearchMatch] = []
        for payload in bucket.values():
            if not _matches_filter(payload.metadata, metadata_filter):
                continue
            meta = dict(payload.metadata)
            parent_chunk_id = payload.parent_chunk_id or (
                str(meta["parent_chunk_id"]) if isinstance(meta.get("parent_chunk_id"), str) else None
            )
            parent_text = payload.parent_text or (
                str(meta["parent_text"]) if isinstance(meta.get("parent_text"), str) else None
            )
            if parent_chunk_id and "parent_chunk_id" not in meta:
                meta["parent_chunk_id"] = parent_chunk_id
            if parent_text:
                meta["parent_text"] = parent_text
            matches.append(
                VectorSearchMatch(
                    id=payload.id,
                    score=_cosine_similarity(vector, payload.values),
                    metadata=meta,
                    parent_chunk_id=parent_chunk_id,
                    parent_text=parent_text,
                )
            )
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
            lex_score = _lexical_score(query_text, payload.metadata, context_prefix=payload.context_prefix)
            if lex_score > 0.0:
                meta = dict(payload.metadata)
                parent_chunk_id = payload.parent_chunk_id or (
                    str(meta["parent_chunk_id"]) if isinstance(meta.get("parent_chunk_id"), str) else None
                )
                parent_text = payload.parent_text or (
                    str(meta["parent_text"]) if isinstance(meta.get("parent_text"), str) else None
                )
                if parent_chunk_id and "parent_chunk_id" not in meta:
                    meta["parent_chunk_id"] = parent_chunk_id
                if parent_text:
                    meta["parent_text"] = parent_text
                lexical_matches.append(
                    VectorSearchMatch(
                        id=payload.id,
                        score=lex_score,
                        metadata=meta,
                        parent_chunk_id=parent_chunk_id,
                        parent_text=parent_text,
                    )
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

    async def fetch_sibling_chunks(
        self,
        *,
        namespace: str,
        requests: list[tuple[UUID, int]],
        window: int = 1,
    ) -> dict[tuple[UUID, int], str]:
        if not requests or window <= 0:
            return {}
        wanted: set[tuple[UUID, int]] = set()
        for item_id, idx in requests:
            for offset in range(-window, window + 1):
                candidate = idx + offset
                if candidate >= 0:
                    wanted.add((item_id, candidate))
        bucket = self._store.get(namespace, {})
        found: dict[tuple[UUID, int], str] = {}
        for payload in bucket.values():
            p_item_id = _parse_optional_uuid(payload.metadata.get("item_id"))
            raw_idx = payload.metadata.get("chunk_index")
            if p_item_id is None or not isinstance(raw_idx, int) or isinstance(raw_idx, bool):
                continue
            key = (p_item_id, raw_idx)
            if key in wanted:
                text_val = payload.metadata.get("chunk_text") or payload.metadata.get("text")
                if isinstance(text_val, str) and text_val.strip():
                    found[key] = text_val
        await asyncio.sleep(0)
        return found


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
        rows = []
        for vector in vectors:
            meta = dict(vector.metadata)
            raw_parent_id = vector.parent_chunk_id or meta.get("parent_chunk_id")
            parent_chunk_id = str(raw_parent_id) if isinstance(raw_parent_id, str) and raw_parent_id else None
            raw_parent_text = vector.parent_text or meta.pop("parent_text", None)
            parent_text = str(raw_parent_text) if isinstance(raw_parent_text, str) and raw_parent_text else None
            raw_prefix = vector.context_prefix or meta.get("context_prefix")
            context_prefix = str(raw_prefix) if isinstance(raw_prefix, str) and raw_prefix else None
            rows.append(
                {
                    "id": vector.id,
                    "namespace": namespace,
                    "bin_id": _parse_optional_uuid(meta.get("bin_id")),
                    "item_id": _parse_optional_uuid(meta.get("item_id")),
                    "chunk_index": int(meta.get("chunk_index", 0) or 0),
                    "chunk_text": str(meta.get("chunk_text", "")),
                    "parent_chunk_id": parent_chunk_id,
                    "parent_text": parent_text,
                    "context_prefix": context_prefix,
                    "embedding": [float(v) for v in vector.values],
                    "metadata_json": meta,
                    "updated_at": now,
                }
            )
        stmt = pg_insert(DocumentChunk).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=[DocumentChunk.id],
            set_={
                "namespace": stmt.excluded.namespace,
                "bin_id": stmt.excluded.bin_id,
                "item_id": stmt.excluded.item_id,
                "chunk_index": stmt.excluded.chunk_index,
                "chunk_text": stmt.excluded.chunk_text,
                "parent_chunk_id": stmt.excluded.parent_chunk_id,
                "parent_text": stmt.excluded.parent_text,
                "context_prefix": stmt.excluded.context_prefix,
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
        stmt = select(
            DocumentChunk.id,
            DocumentChunk.metadata_json,
            DocumentChunk.parent_chunk_id,
            DocumentChunk.parent_text,
            (1.0 - distance).label("score"),
        ).where(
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

        return [self._row_to_match(row) for row in rows]

    @staticmethod
    def _row_to_match(row: Any) -> VectorSearchMatch:
        metadata = dict(getattr(row, "metadata_json", None) or {})
        parent_chunk_id = getattr(row, "parent_chunk_id", None)
        parent_text = getattr(row, "parent_text", None)
        if isinstance(parent_chunk_id, str) and parent_chunk_id and "parent_chunk_id" not in metadata:
            metadata["parent_chunk_id"] = parent_chunk_id
        if isinstance(parent_text, str) and parent_text:
            metadata["parent_text"] = parent_text
        return VectorSearchMatch(
            id=str(row.id),
            score=float(row.score) if row.score is not None else 0.0,
            metadata=metadata,
            parent_chunk_id=parent_chunk_id if isinstance(parent_chunk_id, str) else None,
            parent_text=parent_text if isinstance(parent_text, str) else None,
        )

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
        stmt = select(
            DocumentChunk.id,
            DocumentChunk.metadata_json,
            DocumentChunk.parent_chunk_id,
            DocumentChunk.parent_text,
            rank_expr.label("score"),
        ).where(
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

        lexical_matches = [self._row_to_match(row) for row in rows]
        if not lexical_matches:
            return dense_matches[:top_k]
        return reciprocal_rank_fusion(
            dense_matches,
            lexical_matches,
            top_k=top_k,
            rrf_k=rrf_k,
        )

    async def fetch_sibling_chunks(
        self,
        *,
        namespace: str,
        requests: list[tuple[UUID, int]],
        window: int = 1,
    ) -> dict[tuple[UUID, int], str]:
        if not requests or window <= 0:
            return {}
        pairs: list[tuple[UUID, int]] = sorted(
            {
                (item_id, idx + offset)
                for item_id, idx in requests
                for offset in range(-window, window + 1)
                if (idx + offset) >= 0
            }
        )
        if not pairs:
            return {}

        stmt = select(
            DocumentChunk.item_id,
            DocumentChunk.chunk_index,
            DocumentChunk.chunk_text,
            DocumentChunk.metadata_json,
        ).where(
            DocumentChunk.namespace == namespace,
            tuple_(DocumentChunk.item_id, DocumentChunk.chunk_index).in_(pairs),
        )
        try:
            async with self._session_factory() as session:
                rows = (await session.execute(stmt)).all()
        except Exception as exc:  # noqa: BLE001
            raise ExternalDependencyError(
                stage="query",
                message="Failed to fetch sibling chunks from pgvector",
            ) from exc

        row_map: dict[tuple[UUID, int], tuple[str, str]] = {}
        for row in rows:
            if row.item_id is not None and isinstance(row.chunk_text, str) and row.chunk_text.strip():
                raw_meta = getattr(row, "metadata_json", None)
                meta = raw_meta if isinstance(raw_meta, dict) else {}
                section = str(meta.get("section_path") or meta.get("section_heading") or "")
                row_map[(row.item_id, int(row.chunk_index))] = (row.chunk_text, section)

        found: dict[tuple[UUID, int], str] = {}
        for item_id, center_idx in requests:
            center_entry = row_map.get((item_id, center_idx))
            center_section = center_entry[1] if center_entry is not None else ""
            for offset in range(-window, window + 1):
                target_idx = center_idx + offset
                if target_idx < 0:
                    continue
                candidate = row_map.get((item_id, target_idx))
                if candidate is None:
                    continue
                cand_text, cand_section = candidate
                # Respect section boundaries when section metadata is present.
                if offset != 0 and center_section and cand_section and cand_section != center_section:
                    continue
                found[(item_id, target_idx)] = cand_text
        return found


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
