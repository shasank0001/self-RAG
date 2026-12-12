from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import pytest

from app.core.config import Settings
from app.pipeline.evals.benchmark import (
    DEFAULT_BENCHMARK_CONFIGS,
    compute_deterministic_citation_score,
    compute_mrr_at_k,
    compute_recall_at_k,
    extract_inline_citation_indices,
    is_refusal_or_abstention,
    judge_faithfulness_and_citations,
    load_benchmark_dataset,
    parse_judge_faithfulness_response,
    run_benchmark_async,
)
from app.pipeline.state import Citation, ProviderMessage, ProviderTraceEntry
from app.router.embedding_router import EmbeddingResolution, EmbeddingRouter
from app.router.llm_router import LLMRouter, RouterCallResult


class _BagOfWordsEmbeddingRouter(EmbeddingRouter):
    """Deterministic lexical-hash bag-of-words embedding router (no oracle, pure text)."""

    def __init__(self, dims: int = 64) -> None:
        self._dims = dims
        self._provider_override = self

    def _encode(self, text: str) -> list[float]:
        vec = [0.0] * self._dims
        tokens = re.findall(r"[a-z0-9]+", text.lower())
        for tok in tokens:
            bucket = sum(ord(ch) * (i + 1) for i, ch in enumerate(tok)) % self._dims
            vec[bucket] += 1.0
        norm = sum(v * v for v in vec) ** 0.5
        if norm > 0:
            vec = [v / norm for v in vec]
        return vec

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._encode(t) for t in texts]

    async def embed_query(self, *, query: str, selected_bins: list[Any]) -> tuple[list[float], EmbeddingResolution]:
        return self._encode(query), EmbeddingResolution(
            provider="bow-test",
            model="bow-64",
            dimensions=self._dims,
            bin_ids=[b.id for b in selected_bins],
        )


class _NonOraclePipelineRouter(LLMRouter):
    """Zero-oracle test router that inspects ONLY prompt text & retrieved context, never gold labels."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def call_node(
        self,
        *,
        node_name: str,
        messages: list[ProviderMessage],
        temperature: float = 0.0,
        timeout_ms: int | None = None,
        tools: Any = None,
        tool_choice: Any = None,
        response_format: dict[str, Any] | None = None,
    ) -> RouterCallResult:
        del temperature, timeout_ms, tools, tool_choice, response_format
        self.calls.append(node_name)
        prompt = "\n".join(msg.content for msg in messages)
        prompt_lower = prompt.lower()

        if node_name == "retrieval_decision":
            if "compare" in prompt_lower or " and " in prompt_lower:
                content = json.dumps(
                    {
                        "decision": "decompose",
                        "sub_queries": [messages[-1].content[:120], messages[-1].content[-120:]],
                        "reason": "multi-part question",
                    }
                )
            else:
                content = '{"decision":"single","sub_queries":[],"reason":"needs knowledge base"}'
        elif node_name == "relevance_grader":
            # Pure token overlap between query line and passage text in prompt (zero oracle)
            lines = [line.strip() for line in prompt.splitlines() if line.strip()]
            query_words = {
                w for w in re.findall(r"[a-z0-9]{4,}", lines[0].lower()) if w not in {"what", "which", "does", "with", "from"}
            }
            rest_words = set(re.findall(r"[a-z0-9]{4,}", "\n".join(lines[1:]).lower()))
            overlap = len(query_words.intersection(rest_words)) / max(1, len(query_words))
            relevant = overlap >= 0.25
            content = json.dumps({"relevant": relevant, "score": round(min(1.0, overlap * 1.5), 2)})
        elif node_name == "query_rewriter":
            content = json.dumps({"rewritten_query": messages[-1].content[:200]})
        elif node_name == "contextual_prefix":
            content = "This chunk summarizes core Atlas platform architecture details."
        elif node_name == "answer_generator":
            # Extract query keywords vs provided context blocks
            has_context = "[1]" in prompt
            unanswerable_hint = any(
                term in prompt_lower for term in ("kubernetes helm", "credit card", "colpali", "elasticsearch")
            )
            if not has_context or unanswerable_hint:
                content = "I cannot answer this question based on the provided documents because they do not contain enough information."
            else:
                has_two = "[2]" in prompt
                content = (
                    "Based on the retrieved documentation, the system implements the requested behavior [1] "
                    "and coordinates across the second subsystem [2]."
                    if has_two
                    else "Based on the retrieved documentation, the system implements the requested behavior [1]."
                )
        elif node_name == "hallucination_grader":
            refusal = "do not contain" in prompt_lower or "cannot answer" in prompt_lower
            content = json.dumps({"grounded": not refusal, "reason": "checked against context"})
        else:
            content = "{}"

        return RouterCallResult(
            provider="mock-llm",
            model="mock-non-oracle-v1",
            content=content,
            raw_payload={"content": content},
            trace=[
                ProviderTraceEntry(
                    node_name=node_name,
                    provider="mock-llm",
                    model="mock-non-oracle-v1",
                    attempt=1,
                    success=True,
                    duration_ms=1.5,
                    estimated_cost_usd=0.0002,
                )
            ],
        )


class _IndependentJudgeRouter(LLMRouter):
    """Independent judge router verifying zero-oracle prompt contract."""

    def __init__(self) -> None:
        self.received_prompts: list[str] = []

    async def call_node(
        self,
        *,
        node_name: str,
        messages: list[ProviderMessage],
        **_kwargs: Any,
    ) -> RouterCallResult:
        joined = "\n".join(msg.content for msg in messages)
        self.received_prompts.append(joined)
        payload = {
            "claims": [
                {
                    "claim": "The system implements the requested behavior.",
                    "supported": True,
                    "cited_indices": [1],
                    "citation_supports_claim": True,
                }
            ],
            "faithfulness": 1.0,
            "citation_precision": 1.0,
            "citation_recall": 0.9,
            "reason": "All claims supported by cited passages.",
        }
        return RouterCallResult(
            provider="mock-judge",
            model="mock-judge-v1",
            content=f"```json\n{json.dumps(payload)}\n```",
            raw_payload=payload,
            trace=[
                ProviderTraceEntry(
                    node_name=node_name,
                    provider="mock-judge",
                    model="mock-judge-v1",
                    attempt=1,
                    success=True,
                    duration_ms=1.0,
                    estimated_cost_usd=0.0001,
                )
            ],
        )


def test_recall_and_mrr_at_k_math() -> None:
    assert compute_recall_at_k(["d1", "d2", "d3"], ["d1", "d3"], k=5) == pytest.approx(1.0)
    assert compute_recall_at_k(["d1", "d2", "d3", "d4", "d5", "d6"], ["d1", "d6"], k=5) == pytest.approx(0.5)
    assert compute_recall_at_k(["d1", "d1", "d2"], ["d2"], k=2) == pytest.approx(1.0)
    assert compute_recall_at_k([], ["d1"], k=5) == pytest.approx(0.0)

    assert compute_mrr_at_k(["d2", "d1", "d3"], ["d1"], k=5) == pytest.approx(0.5)
    assert compute_mrr_at_k(["d2", "d2", "d1"], ["d1"], k=5) == pytest.approx(0.5)
    assert compute_mrr_at_k(["d2", "d3", "d4", "d5", "d6", "d1"], ["d1"], k=5) == pytest.approx(0.0)


def test_alce_citation_precision_recall_and_rgb_abstention() -> None:
    citations = [
        Citation(item_name="Auth", chunk_excerpt="scrypt + HS256", bin_title="b", chunk_id="doc-a::chunk-0", citation_index=1),
        Citation(item_name="Noise", chunk_excerpt="kafka", bin_title="b", chunk_id="doc-noise::chunk-0", citation_index=2),
    ]
    chunk_to_doc = {"doc-a::chunk-0": "doc-a", "doc-noise::chunk-0": "doc-noise"}

    assert extract_inline_citation_indices("Uses scrypt [1] and kafka [2] again [1].") == [1, 2]
    score = compute_deterministic_citation_score(
        answer="Uses scrypt [1] and kafka [2].",
        citations=citations,
        relevant_doc_ids=["doc-a", "doc-b"],
        chunk_to_doc=chunk_to_doc,
    )
    assert score.precision == pytest.approx(0.5)
    assert score.recall == pytest.approx(0.5)
    assert score.valid_cited_doc_ids == ["doc-a", "doc-noise"]

    assert is_refusal_or_abstention(abstained=True, answer="anything") is True
    assert is_refusal_or_abstention(
        abstained=False,
        answer="I cannot answer this question based on the provided documents.",
    ) is True
    assert is_refusal_or_abstention(abstained=False, answer="It uses 42 replicas.") is False


def test_judge_faithfulness_parsing_and_zero_oracle_contract() -> None:
    parsed = parse_judge_faithfulness_response(
        '```json\n{"claims":[{"claim":"A","supported":true},{"claim":"B","supported":false}],"reason":"partial"}\n```'
    )
    assert parsed.faithfulness == pytest.approx(0.5)
    assert parsed.entailed_claims == 1
    assert parsed.unsupported_claims == 1
    assert parsed.total_claims == 2

    parsed_scalar = parse_judge_faithfulness_response('{"faithfulness": 0.8, "reason": "mostly grounded"}')
    assert parsed_scalar.faithfulness == pytest.approx(0.8)


@pytest.mark.asyncio
async def test_independent_judge_never_sees_gold_labels() -> None:
    judge = _IndependentJudgeRouter()
    judgment, cit_override = await judge_faithfulness_and_citations(
        judge_router=judge,
        query="How does local auth hash passwords?",
        passages=[(1, "Local auth hashes passwords using scrypt.")],
        answer="Local auth hashes passwords using scrypt [1].",
    )
    assert judgment.faithfulness == pytest.approx(1.0)
    assert cit_override == pytest.approx((1.0, 0.9))
    assert len(judge.received_prompts) == 1
    assert "reference_answer" not in judge.received_prompts[0].lower()
    assert "relevant_doc_ids" not in judge.received_prompts[0].lower()


@pytest.mark.asyncio
async def test_smoke_fixture_runs_all_4_configs_and_renders_markdown() -> None:
    fixture_path = Path(__file__).resolve().parent / "evals" / "benchmark_smoke_fixture.json"
    dataset = load_benchmark_dataset(fixture_path)
    assert len(dataset.cases) == 12
    assert {c.slice for c in dataset.cases} == {"ragbench", "rgb", "multihop"}

    router = _NonOraclePipelineRouter()
    judge = _IndependentJudgeRouter()
    embed_router = _BagOfWordsEmbeddingRouter(dims=64)
    settings = Settings(VECTOR_INDEX_BACKEND="memory", EMBEDDING_DIMENSIONS=64)

    report = await run_benchmark_async(
        dataset=dataset,
        configs=DEFAULT_BENCHMARK_CONFIGS,
        router=router,
        embedding_router=embed_router,
        judge_router=judge,
        contextual=True,
        reranker_provider="lexical",
        llm_provider_label="mock-llm",
        llm_model_label="mock-non-oracle-v1",
        embedding_provider_label="bow-test",
        embedding_model_label="bow-64",
        embedding_dimensions=64,
        judge_provider_label="mock-judge",
        judge_model_label="mock-judge-v1",
        settings=settings,
    )

    assert len(report.summaries) == 4
    assert [s.config_name for s in report.summaries] == list(DEFAULT_BENCHMARK_CONFIGS)
    assert report.slice_counts == {"ragbench": 4, "rgb": 4, "multihop": 4}
    assert all(s.error_count == 0 for s in report.summaries)
    assert all(s.rgb_abstention_accuracy == pytest.approx(1.0) for s in report.summaries)
    assert all(s.recall_at_5 > 0.5 for s in report.summaries)

    md = report.to_markdown()
    assert "Self-RAG Atlas Benchmark Report" in md
    assert "naive_dense+ctx" in md
    assert "selfrag_strict+ctx" in md
    assert "RGB Abstention" in md
    assert "mock-judge/mock-judge-v1" in md

    parsed_json = json.loads(report.to_json())
    assert len(parsed_json["summaries"]) == 4
    assert len(parsed_json["outcomes"]) == 48


@pytest.mark.asyncio
async def test_benchmark_penalizes_errored_cases_and_survives_judge_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.pipeline.evals.benchmark import BenchmarkCase, BenchmarkCorpusDoc, BenchmarkDataset

    dataset = BenchmarkDataset(
        dataset_name="error-resilience-test",
        corpus=[
            BenchmarkCorpusDoc(
                doc_id="doc-1",
                title="Auth",
                text="Local auth hashes passwords using scrypt.",
            )
        ],
        cases=[
            BenchmarkCase(
                case_id="c-ok",
                slice="ragbench",
                query="How does local auth hash passwords?",
                answerable=True,
                relevant_doc_ids=["doc-1"],
            ),
            BenchmarkCase(
                case_id="c-boom",
                slice="ragbench",
                query="TRIGGER_ERROR_CASE",
                answerable=True,
                relevant_doc_ids=["doc-1"],
            ),
        ],
    )

    class _FlakyRouter(_NonOraclePipelineRouter):
        async def call_node(self, *, node_name: str, messages: list[ProviderMessage], **kwargs: Any):
            if any("TRIGGER_ERROR_CASE" in m.content for m in messages):
                raise RuntimeError("simulated pipeline error")
            return await super().call_node(node_name=node_name, messages=messages, **kwargs)

    class _FailingJudgeRouter(LLMRouter):
        async def call_node(self, *, node_name: str, messages: list[ProviderMessage], **kwargs: Any):
            raise RuntimeError("judge outage")

    settings = Settings(VECTOR_INDEX_BACKEND="memory", EMBEDDING_DIMENSIONS=64)
    report = await run_benchmark_async(
        dataset=dataset,
        configs=("naive_dense",),
        router=_FlakyRouter(),
        embedding_router=_BagOfWordsEmbeddingRouter(dims=64),
        judge_router=_FailingJudgeRouter(),
        contextual=False,
        reranker_provider="none",
        settings=settings,
    )
    assert len(report.summaries) == 1
    summary = report.summaries[0]
    assert summary.error_count == 1
    # 1 succeeded case (recall=1.0) + 1 errored case (penalized as 0.0) -> average 0.5, NOT inflated 1.0
    assert summary.recall_at_5 == pytest.approx(0.5)
    assert summary.mrr_at_5 == pytest.approx(0.5)
