from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.pipeline_config import SelfRagConfig
from app.pipeline.nodes.retrieval import retrieval_node
from app.pipeline.state import GraphState, RetrievedDocument, SelectedBin
from app.router.embedding_router import EmbeddingRouter
from app.services.ingestion.vector_index import (
    InMemoryVectorIndex,
    PgVectorIndex,
    VectorPayload,
    VectorSearchMatch,
    reciprocal_rank_fusion,
)
from app.services.retrieval.reranker import CohereReranker, LexicalCrossReranker, NoOpReranker


def test_reciprocal_rank_fusion_promotes_consensus_matches() -> None:
    dense = [
        VectorSearchMatch(id="doc-a", score=0.92, metadata={"chunk_text": "general overview"}),
        VectorSearchMatch(id="doc-b", score=0.80, metadata={"chunk_text": "ERR_CONN_POOL_42 remediation"}),
    ]
    lexical = [
        VectorSearchMatch(id="doc-b", score=0.99, metadata={"chunk_text": "ERR_CONN_POOL_42 remediation"}),
        VectorSearchMatch(id="doc-c", score=0.40, metadata={"chunk_text": "pool sizing"}),
    ]

    fused = reciprocal_rank_fusion(dense, lexical, top_k=3, rrf_k=60)
    assert fused[0].id == "doc-b"
    assert len(fused) == 3


@pytest.mark.asyncio
async def test_in_memory_hybrid_search_boosts_exact_keyword_match() -> None:
    index = InMemoryVectorIndex()
    bin_id = uuid4()
    item_id = uuid4()
    await index.upsert(
        namespace="ns-eng",
        vectors=[
            VectorPayload(
                id="dense-only",
                values=[1.0, 0.0, 0.0],
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(item_id),
                    "chunk_id": "dense-only",
                    "source_name": "notes.txt",
                    "chunk_text": "General database deployment tips.",
                },
            ),
            VectorPayload(
                id="exact-code",
                values=[0.85, 0.52, 0.0],
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(item_id),
                    "chunk_id": "exact-code",
                    "source_name": "runbook.md",
                    "chunk_text": "Fix error ERR_PGVEC_409 by rebuilding the HNSW index.",
                },
            ),
        ],
    )

    hybrid = await index.query_hybrid(
        namespace="ns-eng",
        vector=[1.0, 0.0, 0.0],
        query_text="ERR_PGVEC_409 HNSW index",
        top_k=2,
    )
    assert hybrid[0].id == "exact-code"


@pytest.mark.asyncio
async def test_pgvector_hybrid_executes_dense_and_fulltext_queries() -> None:
    calls = 0

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, _stmt):
            nonlocal calls
            calls += 1
            if calls == 1:
                return FakeResult(
                    [
                        SimpleNamespace(id="c1", score=0.9, metadata_json={"chunk_text": "overview"}),
                        SimpleNamespace(id="c2", score=0.7, metadata_json={"chunk_text": "exact match"}),
                    ]
                )
            return FakeResult(
                [
                    SimpleNamespace(id="c2", score=0.85, metadata_json={"chunk_text": "exact match"}),
                ]
            )

    index = PgVectorIndex(session_factory=lambda: FakeSession())
    matches = await index.query_hybrid(
        namespace="ns-pg",
        vector=[0.1, 0.2],
        query_text="exact match",
        top_k=2,
    )
    assert calls == 2
    assert matches[0].id == "c2"


@pytest.mark.asyncio
async def test_lexical_reranker_promotes_exact_phrase_match() -> None:
    bin_id = uuid4()
    docs = [
        RetrievedDocument(
            chunk_id="c-weak",
            chunk_text="This section covers weekly sprint ceremonies.",
            item_name="agile.md",
            bin_id=bin_id,
            bin_title="Engineering",
            score=0.9,
        ),
        RetrievedDocument(
            chunk_id="c-strong",
            chunk_text="Set CELERY_BROKER_URL to redis://redis:6379/0 before starting workers.",
            item_name="ops.md",
            bin_id=bin_id,
            bin_title="Engineering",
            score=0.7,
        ),
    ]

    reranked = await LexicalCrossReranker().rerank(
        query="CELERY_BROKER_URL redis workers",
        documents=docs,
        top_n=2,
    )
    assert reranked[0].chunk_id == "c-strong"
    assert (await NoOpReranker().rerank(query="anything", documents=docs, top_n=1))[0].chunk_id == "c-weak"


@pytest.mark.asyncio
async def test_cohere_reranker_falls_back_when_key_missing() -> None:
    bin_id = uuid4()
    docs = [
        RetrievedDocument(
            chunk_id="c1",
            chunk_text="Unrelated text.",
            item_name="a.md",
            bin_id=bin_id,
            bin_title="Eng",
            score=0.9,
        ),
        RetrievedDocument(
            chunk_id="c2",
            chunk_text="PostgreSQL pgvector cosine similarity search.",
            item_name="b.md",
            bin_id=bin_id,
            bin_title="Eng",
            score=0.7,
        ),
    ]
    reranked = await CohereReranker(api_key="").rerank(
        query="pgvector cosine similarity",
        documents=docs,
        top_n=2,
    )
    assert reranked[0].chunk_id == "c2"


@pytest.mark.asyncio
async def test_retrieval_node_runs_hybrid_and_reranker() -> None:
    bin_id = uuid4()
    item_id = uuid4()
    selected = SelectedBin(
        id=bin_id,
        title="Engineering",
        vector_namespace="ns-eng",
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=8,
    )
    index = InMemoryVectorIndex()
    embed_router = EmbeddingRouter()
    v1, _ = await embed_router.embed_query(query="database failover", selected_bins=[selected])
    await index.upsert(
        namespace="ns-eng",
        vectors=[
            VectorPayload(
                id="c1",
                values=v1,
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(item_id),
                    "chunk_id": "c1",
                    "source_name": "failover.md",
                    "chunk_text": "Database failover runbook: promote the standby replica.",
                },
            ),
        ],
    )

    config = SelfRagConfig()
    result = await retrieval_node(
        GraphState(user_query="database failover standby replica", selected_bins=[selected]),
        vector_index=index,
        embedding_router=embed_router,
        pipeline_config=config,
    )
    assert len(result["retrieved_documents"]) == 1
    assert result["retrieved_documents"][0].chunk_id == "c1"
