from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.api.v1.routes.chat import _thinking_completed_detail, _thinking_step_payload
from app.core.pipeline_config import SelfRagConfig
from app.pipeline.nodes.retrieval import retrieval_node
from app.pipeline.nodes.retrieval_decision import retrieval_decision_node
from app.pipeline.prompts.registry import PromptRegistry
from app.pipeline.state import (
    GraphState,
    NodeOutcome,
    ProviderMessage,
    ProviderTraceEntry,
    RetrievalMode,
    SelectedBin,
)
from app.router.llm_router import LLMRouter, RouterCallResult
from app.services.ingestion.vector_index import VectorSearchMatch
from app.services.retrieval.reranker import NoOpReranker


class _CapturingRouter(LLMRouter):
    def __init__(self, response_json: dict[str, Any]) -> None:
        self._response_json = response_json
        self.captured_messages: list[ProviderMessage] = []

    async def call_node(
        self,
        *,
        node_name: str,
        messages: list[ProviderMessage],
        temperature: float = 0.0,
        timeout_ms: int | None = None,
        response_format: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> RouterCallResult:
        _ = (temperature, timeout_ms, response_format)
        self.captured_messages = list(messages)
        content = json.dumps(self._response_json)
        return RouterCallResult(
            provider="test",
            model="test-model",
            content=content,
            raw_payload={"content": content},
            trace=[
                ProviderTraceEntry(
                    node_name=node_name,
                    provider="test",
                    model="test-model",
                    attempt=1,
                    success=True,
                    duration_ms=1.0,
                )
            ],
        )


def _bin(title: str, description: str | None = None) -> SelectedBin:
    return SelectedBin(
        id=uuid4(),
        title=title,
        description=description,
        vector_namespace=f"ns-{title.lower()}",
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=4,
    )


@pytest.mark.asyncio
async def test_query_planner_injects_bin_metadata_and_history_and_handles_skip() -> None:
    router = _CapturingRouter({"decision": "skip", "sub_queries": [], "reason": "general knowledge"})
    state = GraphState(
        user_query="What is 2 + 2?",
        selected_bins=[_bin("Security Policies", "SOC2 access control and incident runbooks")],
        conversation_history=[
            ProviderMessage(role="user", content="Hi there"),
            ProviderMessage(role="assistant", content="Hello! How can I help?"),
        ],
    )

    result = await retrieval_decision_node(state, router=router, prompt_registry=PromptRegistry())

    assert result["next_step"] == NodeOutcome.SKIP
    assert result["retrieval_mode"] == RetrievalMode.PARAMETRIC
    assert result["query_plan_mode"] == "skip"
    assert result["sub_queries"] == []
    assert result["edge_transitions"] == ["retrieval_decision:skip"]
    system_prompt = router.captured_messages[0].content
    assert "Security Policies: SOC2 access control and incident runbooks" in system_prompt
    assert "user: Hi there" in system_prompt


@pytest.mark.asyncio
async def test_query_planner_accepts_single_and_legacy_retrieve_identically() -> None:
    for raw_decision in ("single", "retrieve"):
        router = _CapturingRouter({"decision": raw_decision, "reason": "needs docs"})
        state = GraphState(user_query="What is our PTO policy?", selected_bins=[_bin("HR")])
        result = await retrieval_decision_node(state, router=router, prompt_registry=PromptRegistry())

        assert result["next_step"] == NodeOutcome.RETRIEVE
        assert result["retrieval_mode"] == RetrievalMode.GROUNDED
        assert result["query_plan_mode"] == "single"
        assert result["sub_queries"] == []
        assert result["edge_transitions"] == [f"retrieval_decision:{raw_decision}"]


@pytest.mark.asyncio
async def test_query_planner_decompose_normalizes_and_caps_sub_queries() -> None:
    router = _CapturingRouter(
        {
            "decision": "decompose",
            "sub_queries": [
                "  pgvector HNSW memory usage ",
                "pgvector IVFFlat recall tradeoffs",
                "pgvector HNSW memory usage",  # duplicate
                "pgvector index build time benchmarks",
                "extra fourth query should be capped",
            ],
            "reason": "comparison query",
        }
    )
    state = GraphState(
        user_query="Compare HNSW vs IVFFlat on memory, recall, and build time",
        selected_bins=[_bin("Database", "Postgres tuning guides")],
    )

    result = await retrieval_decision_node(state, router=router, prompt_registry=PromptRegistry())

    assert result["next_step"] == NodeOutcome.RETRIEVE
    assert result["retrieval_mode"] == RetrievalMode.GROUNDED
    assert result["query_plan_mode"] == "decompose"
    assert result["sub_queries"] == [
        "pgvector HNSW memory usage",
        "pgvector IVFFlat recall tradeoffs",
        "pgvector index build time benchmarks",
    ]
    assert result["edge_transitions"] == ["retrieval_decision:decompose"]

    # Thinking step metadata includes decomposed sub-queries
    detail = _thinking_completed_detail("retrieval_decision", result)
    assert "Decomposed into 3 sub-queries" in detail
    step_payload = _thinking_step_payload(
        step_id="retrieval_decision:1",
        node_name="retrieval_decision",
        status="completed",
        detail=detail,
        attempt=1,
        result=result,
    )
    assert step_payload["query_plan_mode"] == "decompose"
    assert step_payload["sub_queries"] == result["sub_queries"]


@pytest.mark.asyncio
async def test_retrieval_runs_decomposed_sub_queries_in_parallel_and_fuses_via_rrf() -> None:
    bin_obj = _bin("Architecture", "System design docs")
    seen_queries: list[str] = []

    class _FakeEmbedRouter:
        async def embed_query(self, *, query: str, selected_bins: Any) -> tuple[list[float], Any]:
            seen_queries.append(query)
            return [1.0, 0.0, 0.0, 0.0], SimpleNamespace(provider="test", model="emb", dimensions=4)

    class _PerQueryIndex:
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
            _ = (namespace, vector, top_k, metadata_filter, rrf_k)
            if "hnsw" in query_text.lower():
                return [
                    VectorSearchMatch(
                        id="shared",
                        score=0.80,
                        metadata={
                            "bin_id": str(bin_obj.id),
                            "chunk_id": "shared",
                            "source_name": "compare.md",
                            "chunk_text": "Both HNSW and IVFFlat support cosine distance.",
                        },
                    ),
                    VectorSearchMatch(
                        id="hnsw-only",
                        score=0.95,
                        metadata={
                            "bin_id": str(bin_obj.id),
                            "chunk_id": "hnsw-only",
                            "source_name": "hnsw.md",
                            "chunk_text": "HNSW builds a hierarchical navigable graph.",
                        },
                    ),
                ]
            return [
                VectorSearchMatch(
                    id="shared",
                    score=0.85,
                    metadata={
                        "bin_id": str(bin_obj.id),
                        "chunk_id": "shared",
                        "source_name": "compare.md",
                        "chunk_text": "Both HNSW and IVFFlat support cosine distance.",
                    },
                ),
                VectorSearchMatch(
                    id="ivf-only",
                    score=0.92,
                    metadata={
                        "bin_id": str(bin_obj.id),
                        "chunk_id": "ivf-only",
                        "source_name": "ivfflat.md",
                        "chunk_text": "IVFFlat clusters vectors into inverted lists.",
                    },
                ),
            ]

    state = GraphState(
        user_query="Compare HNSW and IVFFlat",
        selected_bins=[bin_obj],
        query_plan_mode="decompose",
        sub_queries=["HNSW graph index properties", "IVFFlat inverted list properties"],
    )

    result = await retrieval_node(
        state,
        vector_index=_PerQueryIndex(),  # type: ignore[arg-type]
        embedding_router=_FakeEmbedRouter(),  # type: ignore[arg-type]
        pipeline_config=SelfRagConfig(),
        reranker=NoOpReranker(),
    )

    assert sorted(seen_queries) == sorted(state.sub_queries)
    chunk_ids = [doc.chunk_id for doc in result["retrieved_documents"]]
    assert set(chunk_ids) == {"shared", "hnsw-only", "ivf-only"}
    # Document ranked in BOTH sub-query result sets rises to #1 via RRF consensus
    assert chunk_ids[0] == "shared"
