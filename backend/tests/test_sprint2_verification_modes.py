from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.a2a.server import _extract_optional_verification_mode
from app.core.errors import BadRequestError
from app.core.pipeline_config import SelfRagConfig
from app.mcp.tools import MCP_TOOL_DEFINITIONS, _parse_verification_mode
from app.pipeline.graph import build_graph_runtime, run_self_rag_graph, stream_self_rag_graph
from app.pipeline.state import (
    STRICT_ABSTENTION_MESSAGE,
    ProviderMessage,
    ProviderTraceEntry,
    RetrievedDocument,
    SelectedBin,
)
from app.router.llm_router import LLMRouter, RouterCallResult
from app.services.ingestion.vector_index import InMemoryVectorIndex, VectorPayload
from app.services.retrieval.reranker import LexicalCrossReranker, NoOpReranker


class _RecordingRouter(LLMRouter):
    def __init__(self, outputs: dict[str, list[str]]) -> None:
        self._outputs = {k: list(v) for k, v in outputs.items()}
        self.calls: list[str] = []

    async def call_node(
        self,
        *,
        node_name: str,
        messages: list[ProviderMessage],
        temperature: float = 0.0,
        timeout_ms: int | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> RouterCallResult:
        _ = (messages, temperature, timeout_ms, response_format)
        self.calls.append(node_name)
        queue = self._outputs.get(node_name)
        if not queue:
            raise AssertionError(f"Unexpected LLM call to node '{node_name}' (calls so far: {self.calls})")
        content = queue.pop(0)
        return RouterCallResult(
            provider="fake",
            model="fake-model",
            content=content,
            raw_payload={"content": content},
            trace=[
                ProviderTraceEntry(
                    node_name=node_name,
                    provider="fake",
                    model="fake-model",
                    attempt=1,
                    success=True,
                    duration_ms=1.0,
                )
            ],
        )

    async def stream_node(
        self,
        *,
        node_name: str,
        messages: list[ProviderMessage],
        temperature: float = 0.0,
        timeout_ms: int | None = None,
    ):
        result = await self.call_node(node_name=node_name, messages=messages, temperature=temperature, timeout_ms=timeout_ms)
        yield SimpleNamespace(kind="token", text=result.content, result=None)
        yield SimpleNamespace(kind="final", text="", result=result)


class _FakeEmbedRouter:
    async def embed_query(self, *, query: str, selected_bins: Any) -> tuple[list[float], Any]:
        _ = (query, selected_bins)
        return [1.0, 0.0, 0.0, 0.0], SimpleNamespace(provider="fake", model="emb", dimensions=4)


class _CalibratedStubReranker:
    is_calibrated_neural = True

    def __init__(self, scores: list[float]) -> None:
        self._scores = scores

    async def rerank(
        self,
        *,
        query: str,
        documents: list[RetrievedDocument],
        top_n: int,
    ) -> list[RetrievedDocument]:
        _ = query
        out: list[RetrievedDocument] = []
        for idx, doc in enumerate(documents[:top_n]):
            score = self._scores[idx] if idx < len(self._scores) else 0.2
            out.append(doc.model_copy(update={"score": score, "metadata": {**doc.metadata, "reranker_calibrated": True}}))
        out.sort(key=lambda d: d.score, reverse=True)
        return out


async def _seed_bin_and_index() -> tuple[SelectedBin, InMemoryVectorIndex]:
    bin_id = uuid4()
    item_a = uuid4()
    item_b = uuid4()
    selected = SelectedBin(
        id=bin_id,
        title="Policies",
        description="Company policies",
        vector_namespace="ns-mode-test",
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=4,
    )
    index = InMemoryVectorIndex()
    await index.upsert(
        namespace="ns-mode-test",
        vectors=[
            VectorPayload(
                id="c1",
                values=[1.0, 0.0, 0.0, 0.0],
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(item_a),
                    "chunk_id": "c1",
                    "chunk_index": 0,
                    "source_name": "pto.md",
                    "chunk_text": "Employees receive 20 days of paid time off per year.",
                },
            ),
            VectorPayload(
                id="c2",
                values=[0.95, 0.05, 0.0, 0.0],
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(item_b),
                    "chunk_id": "c2",
                    "chunk_index": 0,
                    "source_name": "carryover.md",
                    "chunk_text": "Unused PTO carries over up to 5 days into the next calendar year.",
                },
            ),
        ],
    )
    return selected, index


@pytest.mark.asyncio
async def test_fast_mode_skips_planner_and_graders_for_single_llm_call() -> None:
    selected, index = await _seed_bin_and_index()
    router = _RecordingRouter(outputs={"answer_generator": ["Employees receive 20 PTO days [1]."]})
    runtime = build_graph_runtime(
        pipeline_config=SelfRagConfig(),
        router=router,
        embedding_router=_FakeEmbedRouter(),  # type: ignore[arg-type]
        vector_index=index,
        reranker=NoOpReranker(),
    )

    result = await run_self_rag_graph(
        runtime=runtime,
        user_query="How many PTO days do employees get?",
        selected_bins=[selected],
        verification_mode="fast",
    )

    assert router.calls == ["answer_generator"]
    assert result.state.verification_mode == "fast"
    assert result.state.abstained is False
    # Fast mode skips hallucination verification so it must NOT claim grounded=True.
    assert result.state.grounded is False
    assert "20 PTO days" in (result.state.final_answer or "")


@pytest.mark.asyncio
async def test_balanced_mode_short_circuits_relevance_grader_on_calibrated_high_scores() -> None:
    selected, index = await _seed_bin_and_index()
    router = _RecordingRouter(
        outputs={
            "retrieval_decision": ['{"decision":"single","sub_queries":[],"reason":"needs policy"}'],
            "answer_generator": ["Employees get 20 days of PTO and can carry over 5 days [1]."],
            "hallucination_grader": ['{"grounded":true,"reason":"supported"}'],
        }
    )
    runtime = build_graph_runtime(
        pipeline_config=SelfRagConfig(),
        router=router,
        embedding_router=_FakeEmbedRouter(),  # type: ignore[arg-type]
        vector_index=index,
        reranker=_CalibratedStubReranker([0.88, 0.82]),
    )

    result = await run_self_rag_graph(
        runtime=runtime,
        user_query="What is the PTO policy?",
        selected_bins=[selected],
        verification_mode="balanced",
    )

    assert "relevance_grader" not in router.calls
    assert router.calls == ["retrieval_decision", "answer_generator", "hallucination_grader"]
    assert "relevance_grader:rerank_short_circuit" in result.state.edge_transitions
    assert result.state.grounded is True
    assert result.state.abstained is False


@pytest.mark.asyncio
async def test_balanced_mode_does_not_short_circuit_for_lexical_reranker_or_mid_band_scores() -> None:
    selected, index = await _seed_bin_and_index()

    # 1. LexicalCrossReranker must NEVER trigger short-circuit even with high lexical scores
    router_lex = _RecordingRouter(
        outputs={
            "retrieval_decision": ['{"decision":"single","sub_queries":[],"reason":"policy"}'],
            "relevance_grader": ['{"grades":[{"index":0,"relevant":true,"score":0.9},{"index":1,"relevant":true,"score":0.8}]}'],
            "answer_generator": ["20 days PTO [1]."],
            "hallucination_grader": ['{"grounded":true,"reason":"ok"}'],
        }
    )
    runtime_lex = build_graph_runtime(
        pipeline_config=SelfRagConfig(),
        router=router_lex,
        embedding_router=_FakeEmbedRouter(),  # type: ignore[arg-type]
        vector_index=index,
        reranker=LexicalCrossReranker(),
    )
    res_lex = await run_self_rag_graph(
        runtime=runtime_lex,
        user_query="Employees receive 20 days of paid time off per year.",
        selected_bins=[selected],
        verification_mode="balanced",
    )
    assert "relevance_grader" in router_lex.calls
    assert "relevance_grader:rerank_short_circuit" not in res_lex.state.edge_transitions

    # 2. Mid-band calibrated neural scores (0.68, 0.61) fall back to LLM relevance grader
    router_mid = _RecordingRouter(
        outputs={
            "retrieval_decision": ['{"decision":"single","sub_queries":[],"reason":"policy"}'],
            "relevance_grader": ['{"grades":[{"index":0,"relevant":true,"score":0.85},{"index":1,"relevant":false,"score":0.2}]}'],
            "answer_generator": ["20 days PTO [1]."],
            "hallucination_grader": ['{"grounded":true,"reason":"ok"}'],
        }
    )
    runtime_mid = build_graph_runtime(
        pipeline_config=SelfRagConfig(),
        router=router_mid,
        embedding_router=_FakeEmbedRouter(),  # type: ignore[arg-type]
        vector_index=index,
        reranker=_CalibratedStubReranker([0.68, 0.61]),
    )
    res_mid = await run_self_rag_graph(
        runtime=runtime_mid,
        user_query="PTO days",
        selected_bins=[selected],
        verification_mode="balanced",
    )
    assert "relevance_grader" in router_mid.calls
    assert "relevance_grader:rerank_short_circuit" not in res_mid.state.edge_transitions


@pytest.mark.asyncio
async def test_strict_mode_never_short_circuits_and_abstains_with_draft_reset_on_ungrounded() -> None:
    selected, index = await _seed_bin_and_index()
    cfg = SelfRagConfig()
    cfg.pipeline.hallucination_max_retries = 1

    router = _RecordingRouter(
        outputs={
            "retrieval_decision": ['{"decision":"single","sub_queries":[],"reason":"policy"}'],
            "relevance_grader": ['{"grades":[{"index":0,"relevant":true,"score":0.95},{"index":1,"relevant":true,"score":0.9}]}'],
            "answer_generator": [
                "Employees receive unlimited helicopter rides.",
                "Still claiming helicopter rides.",
            ],
            "hallucination_grader": [
                '{"grounded":false,"reason":"No mention of helicopter rides"}',
                '{"grounded":false,"reason":"Still unsupported"}',
            ],
        }
    )
    runtime = build_graph_runtime(
        pipeline_config=cfg,
        router=router,
        embedding_router=_FakeEmbedRouter(),  # type: ignore[arg-type]
        vector_index=index,
        reranker=_CalibratedStubReranker([0.96, 0.91]),
    )

    custom_events: list[dict[str, Any]] = []
    final_values: dict[str, Any] = {}
    async for mode, data in stream_self_rag_graph(
        runtime=runtime,
        user_query="Do employees get helicopter rides?",
        selected_bins=[selected],
        verification_mode="strict",
    ):
        if mode == "custom" and isinstance(data, dict):
            custom_events.append(data)
        elif mode == "values" and isinstance(data, dict):
            final_values = data

    # Strict mode never short-circuited relevance_grader despite 0.96 calibrated score
    assert "relevance_grader" in router.calls
    assert "relevance_grader:rerank_short_circuit" not in final_values.get("edge_transitions", [])
    assert "hallucination_grader:strict_abstained" in final_values.get("edge_transitions", [])

    # Mandatory abstention replaced unverified draft and emitted draft_reset
    assert final_values["abstained"] is True
    assert final_values["grounded"] is False
    assert final_values["final_answer"] == STRICT_ABSTENTION_MESSAGE
    assert final_values["citations"] == []
    reset_reasons = [evt.get("reason") for evt in custom_events if evt.get("type") == "draft_reset"]
    assert "hallucination_retry" in reset_reasons
    assert "strict_abstention" in reset_reasons


def test_mcp_and_a2a_verification_mode_validation() -> None:
    ask_bins_def = next(tool for tool in MCP_TOOL_DEFINITIONS if tool["name"] == "ask_bins")
    assert ask_bins_def["inputSchema"]["properties"]["verification_mode"]["enum"] == ["fast", "balanced", "strict"]

    assert _parse_verification_mode(None) is None
    assert _parse_verification_mode("strict") == "strict"
    assert _parse_verification_mode("FAST") == "fast"
    with pytest.raises(BadRequestError):
        _parse_verification_mode("turbo")

    assert _extract_optional_verification_mode({}) is None
    assert _extract_optional_verification_mode({"verification_mode": "balanced"}) == "balanced"
    with pytest.raises(BadRequestError):
        _extract_optional_verification_mode({"verification_mode": "invalid"})
