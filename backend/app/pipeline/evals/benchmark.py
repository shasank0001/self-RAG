from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import logging
import math
import re
import statistics
import time
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_DNS, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings, get_settings
from app.core.pipeline_config import PipelineConfig, RetrievalConfig, SelfRagConfig
from app.pipeline.graph import build_graph_runtime, run_self_rag_graph
from app.pipeline.state import (
    Citation,
    ProviderMessage,
    SelectedBin,
    VerificationMode,
)
from app.pipeline.utils import _extract_json_object
from app.router.embedding_router import EmbeddingResolution, EmbeddingRouter
from app.router.llm_router import LLMRouter
from app.services.ingestion.embeddings import build_embedding_provider_from_values
from app.services.ingestion.vector_index import InMemoryVectorIndex, VectorIndex, VectorPayload
from app.services.retrieval.reranker import build_reranker

logger = logging.getLogger(__name__)

RerankerProviderLiteral = Literal["none", "lexical", "cohere", "jina", "onnx", "flashrank"]

BenchmarkSlice = Literal["ragbench", "rgb", "multihop"]
BenchmarkConfigName = Literal[
    "naive_dense",
    "selfrag_fast",
    "selfrag_balanced",
    "selfrag_strict",
]

DEFAULT_BENCHMARK_CONFIGS: tuple[BenchmarkConfigName, ...] = (
    "naive_dense",
    "selfrag_fast",
    "selfrag_balanced",
    "selfrag_strict",
)

_INLINE_CITATION_RE = re.compile(r"\[(\d+)\]")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_REFUSAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bcannot provide a verified answer\b", re.IGNORECASE),
    re.compile(r"\binsufficient (?:grounded )?(?:evidence|information)\b", re.IGNORECASE),
    re.compile(r"\b(?:do|does) not contain (?:enough|sufficient|any)? ?(?:information|evidence|details)\b", re.IGNORECASE),
    re.compile(r"\bnot (?:mentioned|stated|specified|covered|found) in the (?:provided|selected)\b", re.IGNORECASE),
    re.compile(r"\bcannot answer (?:this|the) question based on\b", re.IGNORECASE),
    re.compile(r"\bno (?:supporting|relevant) (?:evidence|documents|passages)\b", re.IGNORECASE),
    re.compile(r"\bi don'?t have enough information\b", re.IGNORECASE),
)


class BenchmarkCorpusDoc(BaseModel):
    model_config = ConfigDict(extra="ignore")

    doc_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    text: str = Field(min_length=1)
    source_type: str = "upload"
    section_heading: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class BenchmarkCase(BaseModel):
    model_config = ConfigDict(extra="ignore")

    case_id: str = Field(min_length=1)
    slice: BenchmarkSlice
    query: str = Field(min_length=1)
    relevant_doc_ids: list[str] = Field(default_factory=list)
    answerable: bool = True
    reference_answer: str | None = None
    corpus: list[BenchmarkCorpusDoc] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class BenchmarkDataset(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dataset_name: str
    corpus: list[BenchmarkCorpusDoc] = Field(default_factory=list)
    cases: list[BenchmarkCase] = Field(default_factory=list)


@dataclass(slots=True)
class FaithfulnessJudgment:
    faithfulness: float
    entailed_claims: int
    unsupported_claims: int
    total_claims: int
    used_judge: bool = True
    raw_reason: str | None = None


@dataclass(slots=True)
class CitationScore:
    precision: float
    recall: float
    cited_indices: list[int]
    valid_cited_doc_ids: list[str]


@dataclass(slots=True)
class BenchmarkCaseOutcome:
    case_id: str
    slice: BenchmarkSlice
    config_name: BenchmarkConfigName
    answerable: bool
    abstained: bool
    abstention_correct: bool | None
    recall_at_5: float | None
    mrr_at_5: float | None
    citation_precision: float | None
    citation_recall: float | None
    faithfulness: float | None
    retrieved_doc_ids: list[str]
    cited_doc_ids: list[str]
    latency_ms: float
    estimated_cost_usd: float
    final_answer: str
    error: str | None = None


@dataclass(slots=True)
class BenchmarkConfigSummary:
    config_name: BenchmarkConfigName
    contextual: bool
    total_cases: int
    slice_counts: dict[str, int]
    recall_at_5: float
    mrr_at_5: float
    faithfulness: float | None
    citation_precision: float
    citation_recall: float
    rgb_abstention_accuracy: float | None
    p50_latency_ms: float
    p95_latency_ms: float
    avg_cost_usd: float
    error_count: int = 0


@dataclass(slots=True)
class BenchmarkReport:
    dataset_name: str
    generated_at: str
    llm_provider: str
    llm_model: str
    embedding_provider: str
    embedding_model: str
    judge_provider: str | None
    judge_model: str | None
    contextual: bool
    slice_counts: dict[str, int]
    summaries: list[BenchmarkConfigSummary]
    outcomes: list[BenchmarkCaseOutcome] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_name": self.dataset_name,
            "generated_at": self.generated_at,
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model,
            "embedding_provider": self.embedding_provider,
            "embedding_model": self.embedding_model,
            "judge_provider": self.judge_provider,
            "judge_model": self.judge_model,
            "contextual": self.contextual,
            "slice_counts": self.slice_counts,
            "summaries": [
                {
                    "config_name": item.config_name,
                    "contextual": item.contextual,
                    "total_cases": item.total_cases,
                    "slice_counts": item.slice_counts,
                    "recall_at_5": round(item.recall_at_5, 4),
                    "mrr_at_5": round(item.mrr_at_5, 4),
                    "faithfulness": round(item.faithfulness, 4) if item.faithfulness is not None else None,
                    "citation_precision": round(item.citation_precision, 4),
                    "citation_recall": round(item.citation_recall, 4),
                    "rgb_abstention_accuracy": (
                        round(item.rgb_abstention_accuracy, 4)
                        if item.rgb_abstention_accuracy is not None
                        else None
                    ),
                    "p50_latency_ms": round(item.p50_latency_ms, 2),
                    "p95_latency_ms": round(item.p95_latency_ms, 2),
                    "avg_cost_usd": round(item.avg_cost_usd, 6),
                    "error_count": item.error_count,
                }
                for item in self.summaries
            ],
            "outcomes": [
                {
                    "case_id": item.case_id,
                    "slice": item.slice,
                    "config_name": item.config_name,
                    "answerable": item.answerable,
                    "abstained": item.abstained,
                    "abstention_correct": item.abstention_correct,
                    "recall_at_5": round(item.recall_at_5, 4) if item.recall_at_5 is not None else None,
                    "mrr_at_5": round(item.mrr_at_5, 4) if item.mrr_at_5 is not None else None,
                    "citation_precision": (
                        round(item.citation_precision, 4) if item.citation_precision is not None else None
                    ),
                    "citation_recall": (
                        round(item.citation_recall, 4) if item.citation_recall is not None else None
                    ),
                    "faithfulness": round(item.faithfulness, 4) if item.faithfulness is not None else None,
                    "retrieved_doc_ids": item.retrieved_doc_ids,
                    "cited_doc_ids": item.cited_doc_ids,
                    "latency_ms": round(item.latency_ms, 2),
                    "estimated_cost_usd": round(item.estimated_cost_usd, 6),
                    "error": item.error,
                }
                for item in self.outcomes
            ],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    def to_markdown(self) -> str:
        slice_summary = ", ".join(f"{name}={count}" for name, count in sorted(self.slice_counts.items()))
        judge_desc = (
            f"`{self.judge_provider}/{self.judge_model}`"
            if self.judge_provider and self.judge_model
            else "disabled (`--no-judge`)"
        )
        lines = [
            f"### Self-RAG Atlas Benchmark Report — `{self.dataset_name}`",
            "",
            f"- **Date:** {self.generated_at}",
            f"- **Generator / Grader Model:** `{self.llm_provider}/{self.llm_model}`",
            f"- **Embedding Model:** `{self.embedding_provider}/{self.embedding_model}`",
            f"- **Independent Judge:** {judge_desc}",
            f"- **Contextual Retrieval:** `{'enabled' if self.contextual else 'disabled'}`",
            f"- **Dataset Slices:** {slice_summary or 'none'} (total={sum(self.slice_counts.values())})",
            "",
            "| Config | Recall@5 | MRR@5 | Faithfulness | Citation Prec. | Citation Rec. | RGB Abstention | P50 (ms) | P95 (ms) | Avg Cost ($) |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for item in self.summaries:
            faith_str = f"{item.faithfulness * 100:.1f}%" if item.faithfulness is not None else "N/A"
            rgb_str = (
                f"{item.rgb_abstention_accuracy * 100:.1f}%"
                if item.rgb_abstention_accuracy is not None
                else "N/A"
            )
            label = f"{item.config_name}+ctx" if item.contextual else item.config_name
            lines.append(
                f"| `{label}` "
                f"| {item.recall_at_5 * 100:.1f}% "
                f"| {item.mrr_at_5 * 100:.1f}% "
                f"| {faith_str} "
                f"| {item.citation_precision * 100:.1f}% "
                f"| {item.citation_recall * 100:.1f}% "
                f"| {rgb_str} "
                f"| {item.p50_latency_ms:.1f} "
                f"| {item.p95_latency_ms:.1f} "
                f"| ${item.avg_cost_usd:.5f} |"
            )
        return "\n".join(lines)


def load_benchmark_dataset(path: Path) -> BenchmarkDataset:
    """Load a benchmark dataset from a JSON fixture, a single JSONL file, or a directory of JSONL files."""
    if path.is_dir():
        jsonl_files = sorted(path.glob("*.jsonl"))
        if not jsonl_files:
            raise FileNotFoundError(f"No .jsonl benchmark files found in {path}")
        all_cases: list[BenchmarkCase] = []
        seen_docs: dict[str, BenchmarkCorpusDoc] = {}
        for file_path in jsonl_files:
            part = load_benchmark_dataset(file_path)
            for doc in part.corpus:
                seen_docs.setdefault(doc.doc_id, doc)
            all_cases.extend(part.cases)
        return BenchmarkDataset(
            dataset_name=path.name,
            corpus=list(seen_docs.values()),
            cases=all_cases,
        )

    if path.suffix.lower() == ".jsonl":
        cases: list[BenchmarkCase] = []
        for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            payload = json.loads(stripped)
            try:
                cases.append(BenchmarkCase.model_validate(payload))
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"Invalid benchmark case at {path}:{line_number}: {exc}") from exc
        return BenchmarkDataset(dataset_name=path.stem, corpus=[], cases=cases)

    raw_payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw_payload, list):
        return BenchmarkDataset(
            dataset_name=path.stem,
            corpus=[],
            cases=[BenchmarkCase.model_validate(item) for item in raw_payload],
        )
    return BenchmarkDataset.model_validate(raw_payload)


def compute_recall_at_k(retrieved_doc_ids: list[str], relevant_doc_ids: list[str], *, k: int = 5) -> float:
    """Compute Recall@k over deduplicated ranked document IDs."""
    gold = set(relevant_doc_ids)
    if not gold:
        return 1.0
    ranked_unique: list[str] = []
    seen: set[str] = set()
    for doc_id in retrieved_doc_ids:
        if doc_id not in seen:
            seen.add(doc_id)
            ranked_unique.append(doc_id)
        if len(ranked_unique) >= k:
            break
    hits = len(gold.intersection(ranked_unique))
    return hits / len(gold)


def compute_mrr_at_k(retrieved_doc_ids: list[str], relevant_doc_ids: list[str], *, k: int = 5) -> float:
    """Compute Mean Reciprocal Rank (MRR@k) over deduplicated ranked document IDs."""
    gold = set(relevant_doc_ids)
    if not gold:
        return 1.0
    rank = 0
    seen: set[str] = set()
    for doc_id in retrieved_doc_ids:
        if doc_id in seen:
            continue
        seen.add(doc_id)
        rank += 1
        if rank > k:
            break
        if doc_id in gold:
            return 1.0 / rank
    return 0.0


def extract_inline_citation_indices(answer: str) -> list[int]:
    """Return unique 1-based inline citation indices [n] in order of first appearance."""
    seen: set[int] = set()
    ordered: list[int] = []
    for match in _INLINE_CITATION_RE.finditer(answer or ""):
        idx = int(match.group(1))
        if idx > 0 and idx not in seen:
            seen.add(idx)
            ordered.append(idx)
    return ordered


def is_refusal_or_abstention(*, abstained: bool, answer: str) -> bool:
    """Check whether the pipeline formally abstained or emitted an explicit refusal."""
    if abstained:
        return True
    cleaned = (answer or "").strip()
    if not cleaned:
        return True
    return any(pattern.search(cleaned) is not None for pattern in _REFUSAL_PATTERNS)


def _doc_id_for_citation(citation: Citation, chunk_to_doc: dict[str, str]) -> str:
    if citation.chunk_id in chunk_to_doc:
        return chunk_to_doc[citation.chunk_id]
    if "::chunk-" in citation.chunk_id:
        return citation.chunk_id.split("::chunk-", 1)[0]
    return citation.chunk_id


def compute_deterministic_citation_score(
    *,
    answer: str,
    citations: list[Citation],
    relevant_doc_ids: list[str],
    chunk_to_doc: dict[str, str],
) -> CitationScore:
    """ALCE-style deterministic citation precision/recall against valid retrieved & gold docs."""
    gold = set(relevant_doc_ids)
    cited_indices = extract_inline_citation_indices(answer)

    by_index: dict[int, Citation] = {}
    for pos, citation in enumerate(citations, start=1):
        idx = citation.citation_index if citation.citation_index is not None else pos
        by_index[idx] = citation

    if cited_indices:
        valid_docs: list[str] = []
        matched_count = 0
        for idx in cited_indices:
            found_citation = by_index.get(idx)
            if found_citation is None:
                continue
            doc_id = _doc_id_for_citation(found_citation, chunk_to_doc)
            if doc_id not in valid_docs:
                valid_docs.append(doc_id)
            if not gold or doc_id in gold:
                matched_count += 1
        precision = matched_count / len(cited_indices)
        recall = (len(gold.intersection(valid_docs)) / len(gold)) if gold else 1.0
        return CitationScore(
            precision=precision,
            recall=recall,
            cited_indices=cited_indices,
            valid_cited_doc_ids=valid_docs,
        )

    # Fallback when model did not emit inline [n] markers: evaluate returned citation list with precision penalty.
    if not citations:
        return CitationScore(precision=0.0, recall=0.0, cited_indices=[], valid_cited_doc_ids=[])

    returned_docs = list(dict.fromkeys(_doc_id_for_citation(c, chunk_to_doc) for c in citations))
    hits = len(gold.intersection(returned_docs)) if gold else len(returned_docs)
    # No inline markers emitted -> halve precision to reward proper inline ALCE citations.
    precision = 0.5 * (hits / len(returned_docs))
    recall = (hits / len(gold)) if gold else 1.0
    return CitationScore(
        precision=precision,
        recall=recall,
        cited_indices=[],
        valid_cited_doc_ids=returned_docs,
    )


def parse_judge_faithfulness_response(raw_text: str) -> FaithfulnessJudgment:
    """Parse claim-level faithfulness JSON returned by an independent LLM judge."""
    payload = _extract_json_object(raw_text)
    claims = payload.get("claims")
    if isinstance(claims, list) and claims:
        entailed = sum(1 for item in claims if isinstance(item, dict) and bool(item.get("supported")))
        total = sum(1 for item in claims if isinstance(item, dict))
        unsupported = max(0, total - entailed)
        score = (entailed / total) if total > 0 else 1.0
        return FaithfulnessJudgment(
            faithfulness=max(0.0, min(1.0, float(score))),
            entailed_claims=entailed,
            unsupported_claims=unsupported,
            total_claims=total,
            used_judge=True,
            raw_reason=str(payload.get("summary") or payload.get("reason") or "") or None,
        )

    entailed_raw = payload.get("entailed_claims", payload.get("entailed_count"))
    total_raw = payload.get("total_claims")
    unsupported_raw = payload.get("unsupported_claims")
    if isinstance(entailed_raw, (int, float)) and isinstance(total_raw, (int, float)) and total_raw > 0:
        entailed_i = int(entailed_raw)
        total_i = int(total_raw)
        unsupported_i = int(unsupported_raw) if isinstance(unsupported_raw, (int, float)) else max(0, total_i - entailed_i)
        return FaithfulnessJudgment(
            faithfulness=max(0.0, min(1.0, entailed_i / total_i)),
            entailed_claims=entailed_i,
            unsupported_claims=unsupported_i,
            total_claims=total_i,
            used_judge=True,
            raw_reason=str(payload.get("reason") or "") or None,
        )

    if "faithfulness" in payload and isinstance(payload["faithfulness"], (int, float)):
        score = max(0.0, min(1.0, float(payload["faithfulness"])))
        return FaithfulnessJudgment(
            faithfulness=score,
            entailed_claims=1 if score >= 0.5 else 0,
            unsupported_claims=0 if score >= 0.5 else 1,
            total_claims=1,
            used_judge=True,
            raw_reason=str(payload.get("reason") or "") or None,
        )

    raise ValueError("Judge response did not include claims or faithfulness score")


async def judge_faithfulness_and_citations(
    *,
    judge_router: LLMRouter,
    query: str,
    passages: list[tuple[int, str]],
    answer: str,
) -> tuple[FaithfulnessJudgment, tuple[float, float] | None]:
    """Run a zero-oracle independent LLM judge over ONLY (query, retrieved passages, answer).

    Strictly never receives gold reference answers or answerable labels.
    """
    if not answer.strip():
        return (
            FaithfulnessJudgment(
                faithfulness=0.0,
                entailed_claims=0,
                unsupported_claims=0,
                total_claims=0,
                used_judge=True,
                raw_reason="empty answer",
            ),
            (0.0, 0.0),
        )

    context_blocks = "\n\n".join(f"[{idx}] {text}" for idx, text in passages) or "(No passages retrieved)"
    system_prompt = (
        "You are an independent RAG faithfulness and citation evaluator. "
        "Given ONLY a user question, numbered retrieved passages [1], [2], ..., and an assistant answer, "
        "decompose the answer into atomic factual claims. For each claim, determine whether it is strictly "
        "entailed by the retrieved passages, and whether any inline [n] citations attached to that claim "
        "actually support it. Do NOT use outside knowledge. "
        "Return ONLY valid JSON with schema:\n"
        '{"claims":[{"claim":"...","supported":true,"cited_indices":[1],"citation_supports_claim":true}],'
        '"faithfulness":0.0,"citation_precision":0.0,"citation_recall":0.0,"reason":"..."}'
    )
    user_prompt = (
        f"Question:\n{query}\n\n"
        f"Retrieved Passages:\n{context_blocks}\n\n"
        f"Assistant Answer:\n{answer}"
    )

    result = await judge_router.call_node(
        node_name="benchmark_judge",
        messages=[
            ProviderMessage(role="system", content=system_prompt),
            ProviderMessage(role="user", content=user_prompt),
        ],
        temperature=0.0,
        response_format={"type": "json_object"},
    )
    judgment = parse_judge_faithfulness_response(result.content)
    payload = _extract_json_object(result.content)
    cit_prec = payload.get("citation_precision")
    cit_rec = payload.get("citation_recall")
    citation_override: tuple[float, float] | None = None
    if isinstance(cit_prec, (int, float)) and isinstance(cit_rec, (int, float)):
        citation_override = (
            max(0.0, min(1.0, float(cit_prec))),
            max(0.0, min(1.0, float(cit_rec))),
        )
    elif isinstance(payload.get("claims"), list) and payload["claims"]:
        claims = [c for c in payload["claims"] if isinstance(c, dict)]
        cited_claims = [c for c in claims if c.get("cited_indices")]
        if cited_claims:
            supported_cited = sum(1 for c in cited_claims if bool(c.get("citation_supports_claim", c.get("supported"))))
            prec = supported_cited / len(cited_claims)
            rec = supported_cited / max(1, len(claims))
            citation_override = (prec, rec)

    return judgment, citation_override


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return ordered[low]
    weight = pos - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def build_benchmark_pipeline_config(
    config_name: BenchmarkConfigName,
    *,
    reranker_provider: RerankerProviderLiteral = "lexical",
    top_k: int = 8,
) -> tuple[SelfRagConfig, VerificationMode]:
    """Return the pipeline config and verification mode for one benchmark configuration."""
    if config_name == "naive_dense":
        cfg = SelfRagConfig(
            pipeline=PipelineConfig(
                rewrite_max_attempts=0,
                hallucination_max_retries=0,
                retrieval=RetrievalConfig(
                    top_k_per_namespace=top_k,
                    merged_top_n=5,
                    hybrid_enabled=False,
                    reranker_enabled=False,
                    reranker_provider="none",
                    reranker_top_n=5,
                    parent_expansion_enabled=False,
                    sibling_window=0,
                ),
            )
        )
        return cfg, "fast"

    mode_map: dict[BenchmarkConfigName, VerificationMode] = {
        "naive_dense": "fast",
        "selfrag_fast": "fast",
        "selfrag_balanced": "balanced",
        "selfrag_strict": "strict",
    }
    cfg = SelfRagConfig(
        pipeline=PipelineConfig(
            rewrite_max_attempts=1,
            hallucination_max_retries=1,
            retrieval=RetrievalConfig(
                top_k_per_namespace=top_k,
                merged_top_n=8,
                hybrid_enabled=True,
                rrf_k=60,
                reranker_enabled=reranker_provider != "none",
                reranker_provider=reranker_provider,
                reranker_top_n=5,
                parent_expansion_enabled=True,
                sibling_window=1,
            ),
        )
    )
    return cfg, mode_map[config_name]


async def _generate_benchmark_context_prefix(
    *,
    doc: BenchmarkCorpusDoc,
    router: LLMRouter,
) -> str | None:
    try:
        res = await router.call_node(
            node_name="contextual_prefix",
            messages=[
                ProviderMessage(
                    role="system",
                    content=(
                        "Write a concise 1-sentence contextual prefix situating this passage within its document "
                        "to improve search retrieval. Reply with ONLY the prefix sentence."
                    ),
                ),
                ProviderMessage(
                    role="user",
                    content=f"Document Title: {doc.title}\nSection: {doc.section_heading or 'Main'}\nPassage:\n{doc.text[:800]}",
                ),
            ],
            temperature=0.0,
        )
        cleaned = res.content.strip()
        return cleaned[:300] if cleaned else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("Skipping contextual prefix for doc %s: %s", doc.doc_id, exc)
        return None


async def _index_corpus_docs(
    *,
    docs: list[BenchmarkCorpusDoc],
    namespace: str,
    bin_id: UUID,
    embedding_router: EmbeddingRouter,
    selected_bin: SelectedBin,
    contextual: bool,
    context_router: LLMRouter | None,
) -> tuple[VectorIndex, dict[str, str]]:
    """Index benchmark corpus documents into an isolated InMemoryVectorIndex."""
    index = InMemoryVectorIndex()
    chunk_to_doc: dict[str, str] = {}
    if not docs:
        return index, chunk_to_doc

    embed_texts: list[str] = []
    context_prefixes: list[str | None] = []
    for doc in docs:
        prefix: str | None = None
        if contextual:
            if context_router is not None:
                prefix = await _generate_benchmark_context_prefix(doc=doc, router=context_router)
            if not prefix:
                heading = f" ({doc.section_heading})" if doc.section_heading else ""
                prefix = f"This passage is from {doc.title}{heading}."
        context_prefixes.append(prefix)
        embed_texts.append(f"{prefix}\n\n{doc.text}" if prefix else doc.text)

    # Embed via the configured EmbeddingRouter provider (batched)
    vectors: list[list[float]] = []
    provider = getattr(embedding_router, "_provider_override", None)
    if provider is not None:
        vectors = await provider.embed(embed_texts)
    else:
        for text_item in embed_texts:
            vec, _ = await embedding_router.embed_query(query=text_item, selected_bins=[selected_bin])
            vectors.append(vec)

    payloads: list[VectorPayload] = []
    for doc, vector, prefix in zip(docs, vectors, context_prefixes, strict=True):
        chunk_id = f"{doc.doc_id}::chunk-0"
        chunk_to_doc[chunk_id] = doc.doc_id
        item_uuid = uuid5(NAMESPACE_DNS, f"benchmark-item:{doc.doc_id}")
        metadata: dict[str, str | int | float | bool] = {
            "bin_id": str(bin_id),
            "item_id": str(item_uuid),
            "chunk_id": chunk_id,
            "doc_id": doc.doc_id,
            "chunk_index": 0,
            "source_name": doc.title,
            "source_type": doc.source_type,
            "chunk_text": doc.text,
        }
        if doc.section_heading:
            metadata["section_heading"] = doc.section_heading
        if prefix:
            metadata["context_prefix"] = prefix
        payloads.append(
            VectorPayload(
                id=chunk_id,
                values=vector,
                metadata=metadata,
                parent_chunk_id=f"{doc.doc_id}::parent-0",
                parent_text=doc.text,
                context_prefix=prefix,
            )
        )

    await index.upsert(namespace=namespace, vectors=payloads)
    return index, chunk_to_doc


class _ProviderBackedEmbeddingRouter(EmbeddingRouter):
    """Lightweight EmbeddingRouter adapter wrapping any EmbeddingProvider for benchmarks."""

    def __init__(self, *, provider_name: str, model_name: str, dimensions: int, provider: Any) -> None:
        self._provider_name = provider_name
        self._model_name = model_name
        self._dimensions = dimensions
        self._provider_override = provider

    async def embed_query(self, *, query: str, selected_bins: list[SelectedBin]) -> tuple[list[float], EmbeddingResolution]:
        vectors = await self._provider_override.embed([query])
        return vectors[0], EmbeddingResolution(
            provider=self._provider_name,
            model=self._model_name,
            dimensions=len(vectors[0]),
            bin_ids=[b.id for b in selected_bins],
        )


def build_benchmark_embedding_router(
    *,
    settings: Settings,
    provider_name: str,
    model_name: str,
    dimensions: int,
) -> EmbeddingRouter:
    provider = build_embedding_provider_from_values(
        provider_name=provider_name,
        model_name=model_name,
        dimensions=dimensions,
        settings=settings,
    )
    return _ProviderBackedEmbeddingRouter(
        provider_name=provider_name,
        model_name=model_name,
        dimensions=dimensions,
        provider=provider,
    )


async def run_benchmark_async(
    *,
    dataset: BenchmarkDataset,
    configs: tuple[BenchmarkConfigName, ...] = DEFAULT_BENCHMARK_CONFIGS,
    router: LLMRouter,
    embedding_router: EmbeddingRouter,
    judge_router: LLMRouter | None = None,
    contextual: bool = False,
    reranker_provider: RerankerProviderLiteral = "lexical",
    llm_provider_label: str = "configured",
    llm_model_label: str = "configured",
    embedding_provider_label: str = "configured",
    embedding_model_label: str = "configured",
    embedding_dimensions: int | None = None,
    judge_provider_label: str | None = None,
    judge_model_label: str | None = None,
    settings: Settings | None = None,
) -> BenchmarkReport:
    """Execute the zero-oracle benchmark across the specified pipeline configurations."""
    resolved_settings = settings or get_settings()
    resolved_dims = embedding_dimensions or resolved_settings.embedding_dimensions or 1536
    bin_id = uuid5(NAMESPACE_DNS, f"benchmark-bin:{dataset.dataset_name}")
    namespace = f"benchmark-{dataset.dataset_name}"
    selected_bin = SelectedBin(
        id=bin_id,
        title=dataset.dataset_name,
        description="Public RAG benchmark corpus",
        vector_namespace=namespace,
        embedding_provider=embedding_provider_label,
        embedding_model=embedding_model_label,
        embedding_dimensions=resolved_dims,
    )

    global_index: VectorIndex | None = None
    global_chunk_to_doc: dict[str, str] = {}
    if dataset.corpus:
        global_index, global_chunk_to_doc = await _index_corpus_docs(
            docs=dataset.corpus,
            namespace=namespace,
            bin_id=bin_id,
            embedding_router=embedding_router,
            selected_bin=selected_bin,
            contextual=contextual,
            context_router=router if contextual else None,
        )

    slice_counts: dict[str, int] = {}
    for case in dataset.cases:
        slice_counts[case.slice] = slice_counts.get(case.slice, 0) + 1

    all_outcomes: list[BenchmarkCaseOutcome] = []
    summaries: list[BenchmarkConfigSummary] = []

    for config_name in configs:
        pipeline_cfg, verification_mode = build_benchmark_pipeline_config(
            config_name,
            reranker_provider=reranker_provider,
        )
        reranker = build_reranker(
            pipeline_config=pipeline_cfg,
            settings=resolved_settings,
        )

        recalls: list[float] = []
        mrrs: list[float] = []
        cit_precs: list[float] = []
        cit_recs: list[float] = []
        faithfulness_scores: list[float] = []
        rgb_abstentions: list[float] = []
        latencies: list[float] = []
        costs: list[float] = []
        error_count = 0

        for case in dataset.cases:
            if case.corpus:
                case_index, chunk_to_doc = await _index_corpus_docs(
                    docs=case.corpus,
                    namespace=namespace,
                    bin_id=bin_id,
                    embedding_router=embedding_router,
                    selected_bin=selected_bin,
                    contextual=contextual,
                    context_router=router if contextual else None,
                )
            elif global_index is not None:
                case_index = global_index
                chunk_to_doc = global_chunk_to_doc
            else:
                case_index = InMemoryVectorIndex()
                chunk_to_doc = {}

            runtime = build_graph_runtime(
                settings=resolved_settings,
                pipeline_config=pipeline_cfg,
                router=router,
                embedding_router=embedding_router,
                vector_index=case_index,
                reranker=reranker,
            )

            started = time.perf_counter()
            error_msg: str | None = None
            try:
                execution = await run_self_rag_graph(
                    runtime=runtime,
                    user_query=case.query,
                    selected_bins=[selected_bin],
                    verification_mode=verification_mode,
                )
                state = execution.state
                if state.error:
                    raise RuntimeError(str(state.error))
            except Exception as exc:  # noqa: BLE001
                error_count += 1
                error_msg = str(exc)
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                latencies.append(elapsed_ms)
                costs.append(0.0)
                if case.answerable:
                    recalls.append(0.0)
                    mrrs.append(0.0)
                    cit_precs.append(0.0)
                    cit_recs.append(0.0)
                else:
                    rgb_abstentions.append(0.0)
                if judge_router is not None:
                    faithfulness_scores.append(0.0)
                all_outcomes.append(
                    BenchmarkCaseOutcome(
                        case_id=case.case_id,
                        slice=case.slice,
                        config_name=config_name,
                        answerable=case.answerable,
                        abstained=False,
                        abstention_correct=False if not case.answerable else None,
                        recall_at_5=0.0 if case.answerable else None,
                        mrr_at_5=0.0 if case.answerable else None,
                        citation_precision=0.0 if case.answerable else None,
                        citation_recall=0.0 if case.answerable else None,
                        faithfulness=0.0 if judge_router is not None else None,
                        retrieved_doc_ids=[],
                        cited_doc_ids=[],
                        latency_ms=elapsed_ms,
                        estimated_cost_usd=0.0,
                        final_answer="",
                        error=error_msg,
                    )
                )
                continue

            elapsed_ms = (time.perf_counter() - started) * 1000.0
            latencies.append(elapsed_ms)
            costs.append(float(state.total_estimated_cost_usd))

            retrieved_doc_ids: list[str] = []
            for doc in state.retrieved_documents:
                doc_id = str(doc.metadata.get("doc_id") or chunk_to_doc.get(doc.chunk_id) or doc.chunk_id)
                if doc_id not in retrieved_doc_ids:
                    retrieved_doc_ids.append(doc_id)

            final_answer = state.final_answer or ""
            abstained = is_refusal_or_abstention(abstained=bool(state.abstained), answer=final_answer)

            recall_5: float | None = None
            mrr_5: float | None = None
            cit_prec: float | None = None
            cit_rec: float | None = None
            cited_doc_ids: list[str] = []
            abstention_correct: bool | None = None
            faithfulness_val: float | None = None

            if not case.answerable:
                abstention_correct = abstained
                rgb_abstentions.append(1.0 if abstained else 0.0)
                if abstained:
                    faithfulness_val = 1.0 if judge_router is not None else None
                    if faithfulness_val is not None:
                        faithfulness_scores.append(faithfulness_val)
                elif judge_router is not None:
                    # Hallucinated an answer on an unanswerable RGB query -> score via judge
                    passages = [
                        (idx, doc.chunk_text)
                        for idx, doc in enumerate(state.relevant_documents or state.retrieved_documents, start=1)
                    ]
                    try:
                        judgment, _ = await judge_faithfulness_and_citations(
                            judge_router=judge_router,
                            query=case.query,
                            passages=passages,
                            answer=final_answer,
                        )
                        faithfulness_val = judgment.faithfulness
                        faithfulness_scores.append(faithfulness_val)
                    except Exception as judge_exc:  # noqa: BLE001
                        logger.warning(
                            "Judge call failed for case %s (%s): %s",
                            case.case_id,
                            config_name,
                            judge_exc,
                        )
            else:
                recall_5 = compute_recall_at_k(retrieved_doc_ids, case.relevant_doc_ids, k=5)
                mrr_5 = compute_mrr_at_k(retrieved_doc_ids, case.relevant_doc_ids, k=5)
                recalls.append(recall_5)
                mrrs.append(mrr_5)

                det_cit = compute_deterministic_citation_score(
                    answer=final_answer,
                    citations=state.citations,
                    relevant_doc_ids=case.relevant_doc_ids,
                    chunk_to_doc=chunk_to_doc,
                )
                cit_prec = det_cit.precision
                cit_rec = det_cit.recall
                cited_doc_ids = det_cit.valid_cited_doc_ids

                if judge_router is not None:
                    passages = [
                        (idx, citation.chunk_excerpt)
                        for idx, citation in enumerate(state.citations, start=1)
                    ]
                    if not passages:
                        passages = [
                            (idx, doc.chunk_text)
                            for idx, doc in enumerate(state.relevant_documents or state.retrieved_documents, start=1)
                        ]
                    try:
                        judgment, judge_cit = await judge_faithfulness_and_citations(
                            judge_router=judge_router,
                            query=case.query,
                            passages=passages,
                            answer=final_answer,
                        )
                        faithfulness_val = judgment.faithfulness
                        faithfulness_scores.append(faithfulness_val)
                        if judge_cit is not None:
                            cit_prec, cit_rec = judge_cit
                    except Exception as judge_exc:  # noqa: BLE001
                        logger.warning(
                            "Judge call failed for case %s (%s): %s",
                            case.case_id,
                            config_name,
                            judge_exc,
                        )

                cit_precs.append(cit_prec)
                cit_recs.append(cit_rec)

            all_outcomes.append(
                BenchmarkCaseOutcome(
                    case_id=case.case_id,
                    slice=case.slice,
                    config_name=config_name,
                    answerable=case.answerable,
                    abstained=abstained,
                    abstention_correct=abstention_correct,
                    recall_at_5=recall_5,
                    mrr_at_5=mrr_5,
                    citation_precision=cit_prec,
                    citation_recall=cit_rec,
                    faithfulness=faithfulness_val,
                    retrieved_doc_ids=retrieved_doc_ids,
                    cited_doc_ids=cited_doc_ids,
                    latency_ms=elapsed_ms,
                    estimated_cost_usd=float(state.total_estimated_cost_usd),
                    final_answer=final_answer,
                    error=error_msg,
                )
            )

        summaries.append(
            BenchmarkConfigSummary(
                config_name=config_name,
                contextual=contextual,
                total_cases=len(dataset.cases),
                slice_counts=dict(slice_counts),
                recall_at_5=statistics.fmean(recalls) if recalls else 0.0,
                mrr_at_5=statistics.fmean(mrrs) if mrrs else 0.0,
                faithfulness=statistics.fmean(faithfulness_scores) if faithfulness_scores else None,
                citation_precision=statistics.fmean(cit_precs) if cit_precs else 0.0,
                citation_recall=statistics.fmean(cit_recs) if cit_recs else 0.0,
                rgb_abstention_accuracy=statistics.fmean(rgb_abstentions) if rgb_abstentions else None,
                p50_latency_ms=_percentile(latencies, 50.0),
                p95_latency_ms=_percentile(latencies, 95.0),
                avg_cost_usd=statistics.fmean(costs) if costs else 0.0,
                error_count=error_count,
            )
        )

    return BenchmarkReport(
        dataset_name=dataset.dataset_name,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        llm_provider=llm_provider_label,
        llm_model=llm_model_label,
        embedding_provider=embedding_provider_label,
        embedding_model=embedding_model_label,
        judge_provider=judge_provider_label if judge_router is not None else None,
        judge_model=judge_model_label if judge_router is not None else None,
        contextual=contextual,
        slice_counts=slice_counts,
        summaries=summaries,
        outcomes=all_outcomes,
    )


def run_benchmark(
    *,
    dataset: BenchmarkDataset,
    configs: tuple[BenchmarkConfigName, ...] = DEFAULT_BENCHMARK_CONFIGS,
    router: LLMRouter,
    embedding_router: EmbeddingRouter,
    judge_router: LLMRouter | None = None,
    contextual: bool = False,
    reranker_provider: RerankerProviderLiteral = "lexical",
    llm_provider_label: str = "configured",
    llm_model_label: str = "configured",
    embedding_provider_label: str = "configured",
    embedding_model_label: str = "configured",
    embedding_dimensions: int | None = None,
    judge_provider_label: str | None = None,
    judge_model_label: str | None = None,
    settings: Settings | None = None,
) -> BenchmarkReport:
    return asyncio.run(
        run_benchmark_async(
            dataset=dataset,
            configs=configs,
            router=router,
            embedding_router=embedding_router,
            judge_router=judge_router,
            contextual=contextual,
            reranker_provider=reranker_provider,
            llm_provider_label=llm_provider_label,
            llm_model_label=llm_model_label,
            embedding_provider_label=embedding_provider_label,
            embedding_model_label=embedding_model_label,
            embedding_dimensions=embedding_dimensions,
            judge_provider_label=judge_provider_label,
            judge_model_label=judge_model_label,
            settings=settings,
        )
    )
