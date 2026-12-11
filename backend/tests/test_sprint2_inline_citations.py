from __future__ import annotations

from uuid import uuid4

import pytest

from app.pipeline.nodes.answer_generator import (
    answer_generator_node,
    parse_and_validate_inline_citations,
)
from app.pipeline.prompts.registry import PromptRegistry
from app.pipeline.state import (
    Citation,
    GraphState,
    ProviderMessage,
    ProviderTraceEntry,
    RetrievedDocument,
    RetrievalMode,
    SelectedBin,
)
from app.pipeline.utils import compute_grounding_contract
from app.router.llm_router import LLMRouter, RouterCallResult


class _FixedAnswerRouter(LLMRouter):
    def __init__(self, answer_text: str) -> None:
        self._answer_text = answer_text

    async def call_node(
        self,
        *,
        node_name: str,
        messages: list[ProviderMessage],
        temperature: float = 0.0,
        timeout_ms: int | None = None,
    ) -> RouterCallResult:
        _ = (messages, temperature, timeout_ms)
        return RouterCallResult(
            provider="test",
            model="test-model",
            content=self._answer_text,
            raw_payload={"content": self._answer_text},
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


def test_parse_inline_citations_extracts_valid_strips_out_of_range_and_ignores_links() -> None:
    text = (
        "HNSW indexes support fast cosine search [2], as noted in [docs](https://example.com) "
        "and [1](https://example.com/ref). Hallucinated ref [9] and [0] should be stripped. "
        "Another claim cites [2] again."
    )
    cleaned, valid, invalid = parse_and_validate_inline_citations(text, max_index=3)

    assert valid == [2]
    assert invalid == [9, 0]
    assert "[2]" in cleaned
    assert "[9]" not in cleaned
    assert "[0]" not in cleaned
    # Markdown link `[1](https://...)` must NOT be touched or counted as inline citation [1]
    assert "[1](https://example.com/ref)" in cleaned


@pytest.mark.asyncio
async def test_answer_generator_prunes_uncited_chunks_and_assigns_citation_index() -> None:
    bin_id = uuid4()
    item_a = uuid4()
    item_b = uuid4()
    item_c = uuid4()
    docs = [
        RetrievedDocument(
            chunk_id="c1",
            chunk_text="Long parent section about Postgres HNSW parameters.",
            item_id=item_a,
            item_name="hnsw.md",
            bin_id=bin_id,
            bin_title="DB",
            score=0.92,
            metadata={"child_chunk_text": "Exact child excerpt for c1.", "version": 2},
        ),
        RetrievedDocument(
            chunk_id="c2",
            chunk_text="Unused chunk about Redis.",
            item_id=item_b,
            item_name="redis.md",
            bin_id=bin_id,
            bin_title="DB",
            score=0.80,
        ),
        RetrievedDocument(
            chunk_id="c3",
            chunk_text="Halfvec supports 3072-dim embeddings.",
            item_id=item_c,
            item_name="halfvec.md",
            bin_id=bin_id,
            bin_title="DB",
            score=0.88,
        ),
    ]
    state = GraphState(
        user_query="How do HNSW and halfvec work?",
        selected_bins=[
            SelectedBin(
                id=bin_id,
                title="DB",
                vector_namespace="ns-db",
                embedding_provider="deterministic",
                embedding_model="det",
                embedding_dimensions=4,
            )
        ],
        relevant_documents=docs,
        relevance_scores={"c1": 0.92, "c2": 0.80, "c3": 0.88},
    )

    result = await answer_generator_node(
        state,
        router=_FixedAnswerRouter("HNSW uses navigable graphs [1], while halfvec handles 3072 dims [3] [99]."),
        prompt_registry=PromptRegistry(),
    )

    assert "[99]" not in result["final_answer"]
    assert "[1]" in result["final_answer"]
    assert "[3]" in result["final_answer"]
    assert result["used_citation_indices"] == [1, 3]
    assert result["citation_pruned"] is True
    assert [(c.citation_index, c.chunk_id) for c in result["citations"]] == [(1, "c1"), (3, "c3")]
    # Parent-expanded chunk uses crisp child excerpt for citation display
    assert result["citations"][0].chunk_excerpt == "Exact child excerpt for c1."
    assert result["prompt_versions"]["answer_generator"] == "v2"


@pytest.mark.asyncio
async def test_answer_generator_keeps_citations_when_legacy_model_omits_inline_markers() -> None:
    bin_id = uuid4()
    docs = [
        RetrievedDocument(
            chunk_id="c1",
            chunk_text="Policy detail A.",
            item_name="a.md",
            bin_id=bin_id,
            bin_title="Policies",
            score=0.9,
        ),
        RetrievedDocument(
            chunk_id="c2",
            chunk_text="Policy detail B.",
            item_name="b.md",
            bin_id=bin_id,
            bin_title="Policies",
            score=0.8,
        ),
    ]
    state = GraphState(user_query="Summarize policies", relevant_documents=docs)

    result = await answer_generator_node(
        state,
        router=_FixedAnswerRouter("Policies cover detail A and detail B."),
        prompt_registry=PromptRegistry(),
    )

    assert result["used_citation_indices"] == []
    assert result["citation_pruned"] is False
    assert [(c.citation_index, c.chunk_id) for c in result["citations"]] == [(1, "c1"), (2, "c2")]


def test_compute_grounding_contract_calibrates_verified_unverified_fast_and_abstained() -> None:
    base_citation = Citation(
        item_name="spec.md",
        chunk_excerpt="Spec excerpt",
        bin_title="Eng",
        chunk_id="c1",
        citation_index=1,
        score=0.9,
    )

    verified = compute_grounding_contract(
        GraphState(
            user_query="q",
            retrieval_mode=RetrievalMode.GROUNDED,
            verification_mode="balanced",
            grounded=True,
            abstained=False,
            citations=[base_citation],
        )
    )
    assert verified["grounded"] is True
    assert verified["abstained"] is False
    assert verified["verification_mode"] == "balanced"
    assert 0.85 <= verified["confidence"] <= 1.0
    assert verified["citations"][0]["citation_index"] == 1

    unverified = compute_grounding_contract(
        GraphState(
            user_query="q",
            retrieval_mode=RetrievalMode.GROUNDED,
            verification_mode="balanced",
            grounded=False,
            abstained=False,
            citations=[base_citation],
            edge_transitions=["hallucination_grader:retry_cap_reached"],
        )
    )
    assert unverified["grounded"] is False
    assert unverified["abstained"] is False
    assert unverified["confidence"] <= 0.35

    abstained = compute_grounding_contract(
        GraphState(
            user_query="q",
            retrieval_mode=RetrievalMode.GROUNDED,
            verification_mode="strict",
            grounded=False,
            abstained=True,
            citations=[],
        )
    )
    assert abstained["grounded"] is False
    assert abstained["abstained"] is True
    assert abstained["verification_mode"] == "strict"
    assert abstained["confidence"] == 0.0

    fast = compute_grounding_contract(
        GraphState(
            user_query="q",
            retrieval_mode=RetrievalMode.GROUNDED,
            verification_mode="fast",
            grounded=False,
            abstained=False,
            citations=[base_citation],
        )
    )
    assert fast["grounded"] is False
    assert fast["verification_mode"] == "fast"
    assert 0.45 <= fast["confidence"] <= 0.80


def test_inline_citations_preserve_code_blocks_and_expand_multi_citations() -> None:
    raw = (
        "Summary from both sources [1, 2] and bad ref [1, 99].\n\n"
        "```python\n"
        "def pick(items):\n"
        "    return items[0] + items[99]\n"
        "```\n\n"
        "Also keep inline `arr[0]` and `arr[1]` intact."
    )
    cleaned, valid, invalid = parse_and_validate_inline_citations(raw, max_index=2)
    assert valid == [1, 2]
    assert invalid == [99]
    assert "[1][2]" in cleaned
    assert "    return items[0] + items[99]" in cleaned
    assert "`arr[0]`" in cleaned
    assert "`arr[1]`" in cleaned
