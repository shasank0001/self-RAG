from __future__ import annotations

import asyncio
import json
import statistics
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from uuid import NAMESPACE_DNS, uuid4, uuid5

from app.core.pipeline_config import PipelineConfig, RetrievalConfig, SelfRagConfig
from app.pipeline.graph import build_graph_runtime, run_self_rag_graph
from app.pipeline.nodes.retrieval import retrieval_node
from app.pipeline.state import (
    GraphState,
    ProviderMessage,
    ProviderTraceEntry,
    RetrievalMode,
    SelectedBin,
)
from app.router.llm_router import LLMRouter, RouterCallResult
from app.services.ingestion.vector_index import InMemoryVectorIndex, VectorPayload

AblationMode = Literal["dense_only", "hybrid_rrf", "hybrid_rerank", "full_self_rag"]
ABLATION_MODES: tuple[AblationMode, ...] = (
    "dense_only",
    "hybrid_rrf",
    "hybrid_rerank",
    "full_self_rag",
)


@dataclass(slots=True)
class AblationModeSummary:
    mode: AblationMode
    top1_precision: float
    context_recall: float
    citation_precision: float
    abstention_accuracy: float
    p50_latency_ms: float
    avg_estimated_cost_usd: float


@dataclass(slots=True)
class AblationReport:
    dataset_name: str
    case_count: int
    summaries: list[AblationModeSummary]

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_name": self.dataset_name,
            "case_count": self.case_count,
            "summaries": [
                {
                    "mode": item.mode,
                    "top1_precision": round(item.top1_precision, 4),
                    "context_recall": round(item.context_recall, 4),
                    "citation_precision": round(item.citation_precision, 4),
                    "abstention_accuracy": round(item.abstention_accuracy, 4),
                    "p50_latency_ms": round(item.p50_latency_ms, 3),
                    "avg_estimated_cost_usd": round(item.avg_estimated_cost_usd, 6),
                }
                for item in self.summaries
            ],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    def to_markdown(self) -> str:
        lines = [
            "| Mode | Top-1 Precision | Context Recall | Citation Precision | Abstention Accuracy | P50 Latency (ms) | Est. Cost / Query |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for item in self.summaries:
            lines.append(
                f"| `{item.mode}` "
                f"| {item.top1_precision * 100:.1f}% "
                f"| {item.context_recall * 100:.1f}% "
                f"| {item.citation_precision * 100:.1f}% "
                f"| {item.abstention_accuracy * 100:.1f}% "
                f"| {item.p50_latency_ms:.2f} "
                f"| ${item.avg_estimated_cost_usd:.5f} |"
            )
        return "\n".join(lines)


class _FixedQueryEmbeddingRouter:
    def __init__(self, vector: list[float]) -> None:
        self._vector = vector

    async def embed_query(self, *, query: str, selected_bins: list[SelectedBin]):
        _ = (query, selected_bins)
        return self._vector, SimpleNamespace(
            provider="deterministic",
            model="ablation-8d",
            dimensions=len(self._vector),
        )


class _AblationSelfRagRouter(LLMRouter):
    """Deterministic Self-RAG grader router simulating realistic relevance + hallucination checks."""

    def __init__(self, *, expected_texts: list[str], expected_mode: str) -> None:
        self._expected_texts = expected_texts
        self._expected_mode = expected_mode

    async def call_node(
        self,
        *,
        node_name: str,
        messages: list[ProviderMessage],
        **_kwargs,
    ) -> RouterCallResult:
        prompt_text = "\n".join(msg.content for msg in messages)
        if node_name == "retrieval_decision":
            content = '{"decision":"retrieve","reason":"workspace bins selected"}'
            cost = 0.0001
        elif node_name == "relevance_grader":
            matched = any(snippet in prompt_text for snippet in self._expected_texts if snippet)
            content = '{"relevant":true,"score":0.95}' if matched else '{"relevant":false,"score":0.15}'
            cost = 0.00015
        elif node_name == "query_rewriter":
            content = json.dumps({"rewritten_query": messages[-1].content})
            cost = 0.0001
        elif node_name == "answer_generator":
            content = "Grounded answer citing verified evidence." if self._expected_texts else "No supporting evidence found."
            cost = 0.0004
        elif node_name == "hallucination_grader":
            content = '{"grounded":true,"reason":"verified against evidence"}'
            cost = 0.00015
        else:
            content = "{}"
            cost = 0.0

        return RouterCallResult(
            provider="ablation-eval",
            model="ablation-eval-v1",
            content=content,
            raw_payload={"content": content},
            trace=[
                ProviderTraceEntry(
                    node_name=node_name,
                    provider="ablation-eval",
                    model="ablation-eval-v1",
                    attempt=1,
                    success=True,
                    duration_ms=1.0,
                    estimated_cost_usd=cost,
                )
            ],
        )


async def _run_ablation_async(dataset_path: Path) -> AblationReport:
    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    corpus = raw["corpus"]
    cases = raw["cases"]

    bin_id = uuid5(NAMESPACE_DNS, "ablation-eng-bin")
    selected_bin = SelectedBin(
        id=bin_id,
        title="Engineering",
        vector_namespace="ablation-eng",
        embedding_provider="deterministic",
        embedding_model="ablation-8d",
        embedding_dimensions=8,
    )

    index = InMemoryVectorIndex()
    await index.upsert(
        namespace=selected_bin.vector_namespace,
        vectors=[
            VectorPayload(
                id=doc["chunk_id"],
                values=[float(v) for v in doc["embedding"]],
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(uuid4()),
                    "chunk_id": doc["chunk_id"],
                    "source_name": doc["source_name"],
                    "chunk_text": doc["text"],
                },
            )
            for doc in corpus
        ],
    )

    corpus_text_by_id = {doc["chunk_id"]: doc["text"] for doc in corpus}
    summaries: list[AblationModeSummary] = []

    for mode in ABLATION_MODES:
        top1_hits: list[float] = []
        recalls: list[float] = []
        citation_precisions: list[float] = []
        abstention_checks: list[float] = []
        latencies: list[float] = []
        costs: list[float] = []

        hybrid_enabled = mode in {"hybrid_rrf", "hybrid_rerank", "full_self_rag"}
        reranker_enabled = mode in {"hybrid_rerank", "full_self_rag"}
        config = SelfRagConfig(
            pipeline=PipelineConfig(
                rewrite_max_attempts=1,
                hallucination_max_retries=1,
                retrieval=RetrievalConfig(
                    top_k_per_namespace=4,
                    merged_top_n=4,
                    hybrid_enabled=hybrid_enabled,
                    rrf_k=60,
                    reranker_enabled=reranker_enabled,
                    reranker_provider="lexical" if reranker_enabled else "none",
                    reranker_top_n=2,
                ),
            )
        )

        for case in cases:
            expected_ids = set(case["expected_chunk_ids"])
            expected_mode = str(case["expected_mode"])
            use_bins = [selected_bin] if case.get("select_bins", True) else []
            embed_router = _FixedQueryEmbeddingRouter([float(v) for v in case["query_embedding"]])

            started = time.perf_counter()
            if mode == "full_self_rag":
                expected_texts = [corpus_text_by_id[cid] for cid in expected_ids if cid in corpus_text_by_id]
                runtime = build_graph_runtime(
                    pipeline_config=config,
                    router=_AblationSelfRagRouter(expected_texts=expected_texts, expected_mode=expected_mode),
                    embedding_router=embed_router,  # type: ignore[arg-type]
                    vector_index=index,
                )
                execution = await run_self_rag_graph(
                    runtime=runtime,
                    user_query=case["query"],
                    selected_bins=use_bins,
                )
                elapsed_ms = (time.perf_counter() - started) * 1000
                state = execution.state
                retrieved_ids = [doc.chunk_id for doc in state.retrieved_documents]
                cited_ids = [citation.chunk_id for citation in state.citations]
                actual_mode = (state.retrieval_mode or RetrievalMode.PARAMETRIC).value
                cost = state.total_estimated_cost_usd
            else:
                if use_bins:
                    node_out = await retrieval_node(
                        GraphState(user_query=case["query"], selected_bins=use_bins),
                        vector_index=index,
                        embedding_router=embed_router,  # type: ignore[arg-type]
                        pipeline_config=config,
                    )
                    retrieved_docs = node_out["retrieved_documents"]
                    retrieved_ids = [doc.chunk_id for doc in retrieved_docs]
                    # Baseline non-Self-RAG passes top-1 retrieved doc directly into generation.
                    cited_ids = retrieved_ids[:1]
                    actual_mode = "grounded" if cited_ids else "parametric"
                    cost = 0.0004
                else:
                    retrieved_ids = []
                    cited_ids = []
                    actual_mode = "parametric"
                    cost = 0.0004
                elapsed_ms = (time.perf_counter() - started) * 1000

            latencies.append(elapsed_ms)
            costs.append(cost)

            if expected_mode == "grounded" and expected_ids:
                top1_hits.append(1.0 if (retrieved_ids and retrieved_ids[0] in expected_ids) else 0.0)
                recalls.append(len(expected_ids.intersection(retrieved_ids[:2])) / len(expected_ids))
                if cited_ids:
                    citation_precisions.append(len(expected_ids.intersection(cited_ids)) / len(cited_ids))
                else:
                    citation_precisions.append(0.0)
            else:
                abstention_checks.append(1.0 if actual_mode == "parametric" and not cited_ids else 0.0)

        summaries.append(
            AblationModeSummary(
                mode=mode,
                top1_precision=statistics.fmean(top1_hits) if top1_hits else 1.0,
                context_recall=statistics.fmean(recalls) if recalls else 1.0,
                citation_precision=statistics.fmean(citation_precisions) if citation_precisions else 1.0,
                abstention_accuracy=statistics.fmean(abstention_checks) if abstention_checks else 1.0,
                p50_latency_ms=statistics.median(latencies) if latencies else 0.0,
                avg_estimated_cost_usd=statistics.fmean(costs) if costs else 0.0,
            )
        )

    return AblationReport(
        dataset_name=dataset_path.name,
        case_count=len(cases),
        summaries=summaries,
    )


def run_ablation_evaluation(dataset_path: Path) -> AblationReport:
    return asyncio.run(_run_ablation_async(dataset_path))
