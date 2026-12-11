from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.core.pipeline_config import SelfRagConfig
from app.models.document_chunk import DocumentChunk
from app.models.memory_and_digest import UserMemory
from app.pipeline.nodes.retrieval import retrieval_node
from app.pipeline.state import (
    GraphState,
    ProviderMessage,
    ProviderRequest,
    RetrievedDocument,
    SelectedBin,
)
from app.router.llm_router import OllamaAdapter
from app.services.ingestion.vector_index import VectorSearchMatch, hnsw_cast_embedding


@pytest.mark.asyncio
async def test_retrieval_passes_contextualized_query_to_hybrid_fts_and_reranker() -> None:
    bin_id = uuid4()
    seen_embed_queries: list[str] = []
    seen_hybrid_queries: list[str] = []
    seen_rerank_queries: list[str] = []

    class _FakeEmbedRouter:
        async def embed_query(self, *, query: str, selected_bins: Any) -> tuple[list[float], Any]:
            seen_embed_queries.append(query)
            return [1.0, 0.0], SimpleNamespace(provider="ollama", model="nomic-embed-text", dimensions=2)

    class _FakeHybridIndex:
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
            seen_hybrid_queries.append(query_text)
            return [
                VectorSearchMatch(
                    id="c-1",
                    score=0.9,
                    metadata={
                        "bin_id": str(bin_id),
                        "chunk_id": "c-1",
                        "chunk_text": "IVFFlat uses inverted lists and less memory than HNSW.",
                        "source_name": "pgvector.md",
                    },
                )
            ]

    class _CaptureReranker:
        async def rerank(
            self,
            *,
            query: str,
            documents: list[RetrievedDocument],
            top_n: int,
        ) -> list[RetrievedDocument]:
            seen_rerank_queries.append(query)
            return documents[:top_n]

    state = GraphState(
        user_query="What about the second one?",
        selected_bins=[
            SelectedBin(
                id=bin_id,
                title="DB",
                vector_namespace="ns-db",
                embedding_provider="ollama",
                embedding_model="nomic-embed-text",
                embedding_dimensions=2,
            )
        ],
        conversation_history=[
            ProviderMessage(role="user", content="Compare pgvector HNSW and IVFFlat indexes"),
            ProviderMessage(role="assistant", content="HNSW is fast; IVFFlat uses less RAM."),
        ],
    )

    result = await retrieval_node(
        state,
        vector_index=_FakeHybridIndex(),  # type: ignore[arg-type]
        embedding_router=_FakeEmbedRouter(),  # type: ignore[arg-type]
        pipeline_config=SelfRagConfig(),
        reranker=_CaptureReranker(),
    )

    assert len(result["relevant_documents"]) == 1
    assert len(seen_embed_queries) == 1
    expected_contextualized = seen_embed_queries[0]
    assert "Compare pgvector HNSW and IVFFlat indexes" in expected_contextualized
    assert "What about the second one?" in expected_contextualized
    # Hybrid FTS and reranker must receive the exact same contextualized query as dense embedding.
    assert seen_hybrid_queries == [expected_contextualized]
    assert seen_rerank_queries == [expected_contextualized]


@pytest.mark.asyncio
async def test_retrieval_preserves_prior_relevant_docs_when_rewrite_returns_empty() -> None:
    bin_id = uuid4()
    prior_doc = RetrievedDocument(
        chunk_id="prior-1",
        chunk_text="Original relevant snippet.",
        item_name="spec.md",
        bin_id=bin_id,
        bin_title="Specs",
        score=0.77,
    )

    class _FakeEmbedRouter:
        async def embed_query(self, *, query: str, selected_bins: Any) -> tuple[list[float], Any]:
            return [1.0, 0.0], SimpleNamespace(provider="ollama", model="nomic", dimensions=2)

    class _EmptyIndex:
        async def query_hybrid(self, **_kwargs: Any) -> list[VectorSearchMatch]:
            return []

    state = GraphState(
        user_query="original query",
        rewritten_query="narrower rewritten query",
        selected_bins=[
            SelectedBin(
                id=bin_id,
                title="Specs",
                vector_namespace="ns-specs",
                embedding_provider="ollama",
                embedding_model="nomic",
                embedding_dimensions=2,
            )
        ],
        relevant_documents=[prior_doc],
        relevance_scores={"prior-1": 0.77},
    )

    result = await retrieval_node(
        state,
        vector_index=_EmptyIndex(),  # type: ignore[arg-type]
        embedding_router=_FakeEmbedRouter(),  # type: ignore[arg-type]
        pipeline_config=SelfRagConfig(),
    )

    assert result["retrieved_documents"] == []
    assert result["relevant_documents"] == [prior_doc]
    assert result["relevance_scores"] == {"prior-1": 0.77}


def test_ollama_adapter_translates_json_response_format() -> None:
    adapter = OllamaAdapter(base_url="http://localhost:11434")

    json_obj_req = ProviderRequest(
        node_name="relevance_grader",
        provider="ollama",
        model="llama3.2",
        messages=[ProviderMessage(role="user", content="grade")],
        timeout_ms=5000,
        response_format={"type": "json_object"},
    )
    payload_obj = adapter._build_payload(json_obj_req, stream=False)
    assert payload_obj["format"] == "json"

    schema = {"type": "object", "properties": {"decision": {"type": "string"}}}
    json_schema_req = ProviderRequest(
        node_name="retrieval_decision",
        provider="ollama",
        model="llama3.2",
        messages=[ProviderMessage(role="user", content="decide")],
        timeout_ms=5000,
        response_format={"type": "json_schema", "json_schema": {"name": "decision", "schema": schema}},
    )
    payload_schema = adapter._build_payload(json_schema_req, stream=False)
    assert payload_schema["format"] == schema

    plain_req = ProviderRequest(
        node_name="answer_generator",
        provider="ollama",
        model="llama3.2",
        messages=[ProviderMessage(role="user", content="answer")],
        timeout_ms=5000,
    )
    assert "format" not in adapter._build_payload(plain_req, stream=False)


@pytest.mark.parametrize(
    ("dim", "expected_sql_fragment"),
    [
        (384, "CAST(document_chunks.embedding AS VECTOR(384))"),
        (768, "CAST(document_chunks.embedding AS VECTOR(768))"),
        (1024, "CAST(document_chunks.embedding AS VECTOR(1024))"),
        (1536, "CAST(document_chunks.embedding AS VECTOR(1536))"),
        (3072, "CAST(document_chunks.embedding AS HALFVEC(3072))"),
    ],
)
def test_hnsw_cast_embedding_matches_partial_index_expressions(
    dim: int,
    expected_sql_fragment: str,
) -> None:
    chunk_expr = hnsw_cast_embedding(DocumentChunk.embedding, dim)
    chunk_sql = str(select(chunk_expr.cosine_distance([0.0] * dim)).compile(dialect=postgresql.dialect()))
    assert expected_sql_fragment in chunk_sql

    mem_expr = hnsw_cast_embedding(UserMemory.embedding, dim)
    mem_sql = str(select(mem_expr.cosine_distance([0.0] * dim)).compile(dialect=postgresql.dialect()))
    assert expected_sql_fragment.replace("document_chunks", "user_memories") in mem_sql

    # Non-indexed custom dimension stays uncast.
    custom_expr = hnsw_cast_embedding(DocumentChunk.embedding, 512)
    custom_sql = str(select(custom_expr.cosine_distance([0.0] * 512)).compile(dialect=postgresql.dialect()))
    assert "CAST(" not in custom_sql
