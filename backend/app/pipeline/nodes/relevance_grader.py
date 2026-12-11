from __future__ import annotations

import asyncio
import inspect
import json
import logging
from typing import Any

from app.core.pipeline_config import SelfRagConfig
from app.pipeline.prompts.registry import PromptRegistry
from app.pipeline.state import GraphState, NodeOutcome, ProviderMessage, RelevanceGradePayload
from app.pipeline.utils import parse_model_from_text
from app.router.llm_router import LLMRouter

logger = logging.getLogger(__name__)
_GRADE_CONCURRENCY = 4


def _parse_batched_grades(raw_content: str, doc_count: int) -> dict[int, RelevanceGradePayload] | None:
    """Parse batched grader JSON `{grades: [{index, relevant, score, reason}]}` if present."""
    text = (raw_content or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None

    if not isinstance(parsed, dict) or not isinstance(parsed.get("grades"), list):
        return None

    results: dict[int, RelevanceGradePayload] = {}
    for entry in parsed["grades"]:
        if not isinstance(entry, dict):
            continue
        idx = entry.get("index")
        if not isinstance(idx, int) or idx < 0 or idx >= doc_count:
            continue
        try:
            results[idx] = RelevanceGradePayload.model_validate(
                {
                    "relevant": entry.get("relevant", False),
                    "score": entry.get("score", 0.0),
                }
            )
        except Exception:  # noqa: BLE001
            continue
    return results if results else None


def _supports_batched_grading(router: Any) -> bool:
    call_fn = getattr(router, "call_node", None)
    if not callable(call_fn):
        return False
    try:
        sig = inspect.signature(call_fn)
    except (TypeError, ValueError):
        return False
    return "response_format" in sig.parameters


async def _call_grader(
    router: LLMRouter,
    messages: list[ProviderMessage],
) -> Any:
    try:
        return await router.call_node(
            node_name="relevance_grader",
            messages=messages,
            response_format={"type": "json_object"},
        )
    except TypeError:
        # Compatibility with minimal test stubs that omit response_format.
        return await router.call_node(node_name="relevance_grader", messages=messages)


def _should_short_circuit_rerank(
    state: GraphState,
    documents: list[Any],
    pipeline_config: SelfRagConfig,
) -> bool:
    """Return True when calibrated neural cross-encoder scores are confident enough to skip LLM grading."""
    pipe_cfg = pipeline_config.pipeline
    if state.verification_mode != "balanced":
        return False
    if not pipe_cfg.rerank_short_circuit_enabled:
        return False
    if not state.reranker_calibrated:
        return False
    if not documents:
        return False

    scores = sorted((float(doc.score) for doc in documents), reverse=True)
    if scores[0] >= pipe_cfg.rerank_short_circuit_single_threshold:
        return True
    strong_hits = sum(1 for score in scores if score >= pipe_cfg.rerank_short_circuit_threshold)
    return strong_hits >= pipe_cfg.rerank_short_circuit_min_hits


async def relevance_grader_node(
    state: GraphState,
    *,
    router: LLMRouter,
    prompt_registry: PromptRegistry,
    pipeline_config: SelfRagConfig,
) -> dict:
    documents = state.retrieved_documents
    if not documents:
        return {
            "next_step": NodeOutcome.REWRITE,
            "relevant_documents": list(state.relevant_documents),
            "relevance_scores": dict(state.relevance_scores),
            "edge_transitions": [*state.edge_transitions, "relevance_grader:no_docs_rewrite"],
        }

    threshold = pipeline_config.pipeline.relevance_threshold
    if _should_short_circuit_rerank(state, documents, pipeline_config):
        relevance_scores = dict(state.relevance_scores)
        kept = [doc for doc in documents if float(doc.score) >= threshold]
        if not kept:
            kept = [documents[0]]
        kept.sort(key=lambda doc: float(doc.score), reverse=True)
        for doc in documents:
            relevance_scores[doc.chunk_id] = float(doc.score)
        return {
            "next_step": NodeOutcome.GENERATE,
            "relevant_documents": kept,
            "relevance_scores": relevance_scores,
            "provider_trace": list(state.provider_trace),
            "prompt_versions": dict(state.prompt_versions),
            "edge_transitions": [*state.edge_transitions, "relevance_grader:rerank_short_circuit"],
        }

    prompt_spec = prompt_registry.get("relevance_grader")
    relevance_scores = dict(state.relevance_scores)
    provider_trace = [*state.provider_trace]
    graded_by_index: dict[int, RelevanceGradePayload] = {}

    # Prefer a single batched JSON grading call when >1 document to cut latency & cost ~5x.
    if len(documents) > 1 and _supports_batched_grading(router):
        numbered_chunks = "\n\n".join(
            f"[Chunk {idx}]\n{doc.chunk_text}" for idx, doc in enumerate(documents)
        )
        batch_system = (
            "You are a strict relevance grader. Grade each numbered chunk for whether it helps answer the query.\n"
            'Return ONLY valid JSON of the form: {"grades": [{"index": 0, "relevant": true, "score": 0.9, "reason": "..."}]}\n'
            "Include one entry per chunk index. score must be between 0.0 and 1.0."
        )
        batch_user = f"Query: {state.active_query}\n\nChunks:\n{numbered_chunks}"
        batch_response = await _call_grader(
            router,
            [
                ProviderMessage(role="system", content=batch_system),
                ProviderMessage(role="user", content=batch_user),
            ],
        )
        provider_trace.extend(batch_response.trace)
        parsed_batch = _parse_batched_grades(batch_response.content, len(documents))
        if parsed_batch is not None:
            graded_by_index.update(parsed_batch)

    # Grade any remaining ungraded chunks (e.g., single-doc or single-response test stubs) with bounded concurrency.
    missing_indices = [idx for idx in range(len(documents)) if idx not in graded_by_index]
    if missing_indices:
        semaphore = asyncio.Semaphore(_GRADE_CONCURRENCY)

        async def _grade_single(index: int):
            document = documents[index]
            prompt = prompt_spec.template.format(query=state.active_query, chunk=document.chunk_text)
            async with semaphore:
                response = await _call_grader(
                    router,
                    [
                        ProviderMessage(role="system", content=prompt),
                        ProviderMessage(role="user", content=state.active_query),
                    ],
                )
            try:
                payload = parse_model_from_text(response.content, RelevanceGradePayload)
            except ValueError:
                logger.warning("Malformed relevance grader output for chunk %s; treating as irrelevant", document.chunk_id)
                payload = RelevanceGradePayload(relevant=False, score=0.0)
            return index, payload, response.trace

        single_results = await asyncio.gather(*[_grade_single(idx) for idx in missing_indices])
        for idx, payload, trace in single_results:
            provider_trace.extend(trace)
            graded_by_index[idx] = payload

    threshold = pipeline_config.pipeline.relevance_threshold
    current_chunk_ids = {doc.chunk_id for doc in documents}

    # Merge new relevant docs with previously verified relevant docs ONLY on rewrite passes
    # (exclude docs being re-graded in this pass and any docs below threshold).
    merged_relevant: dict[str, tuple[float, int, Any]] = {}
    if state.rewrite_attempts > 0:
        for prev_idx, prev_doc in enumerate(state.relevant_documents):
            prev_score = state.relevance_scores.get(prev_doc.chunk_id)
            if prev_doc.chunk_id not in current_chunk_ids and prev_score is not None and prev_score >= threshold:
                merged_relevant[prev_doc.chunk_id] = (
                    prev_score,
                    prev_idx,
                    prev_doc,
                )

    for index, document in enumerate(documents):
        payload = graded_by_index.get(index)
        if payload is None:
            continue
        relevance_scores[document.chunk_id] = payload.score
        if payload.relevant:
            existing = merged_relevant.get(document.chunk_id)
            if existing is None or payload.score > existing[0]:
                merged_relevant[document.chunk_id] = (payload.score, len(state.relevant_documents) + index, document)

    ordered_relevant = sorted(merged_relevant.values(), key=lambda item: (-item[0], item[1]))
    relevant_docs = [doc for _, _, doc in ordered_relevant]

    # Rewrite only when we have zero relevant docs or even our best relevant hit is below threshold.
    # Averaging over all retrieved docs caused strong 1.0 hits to be discarded by noisy tail chunks.
    best_relevant_score = max(
        (relevance_scores.get(doc.chunk_id, doc.score) for doc in relevant_docs),
        default=0.0,
    )
    route_to_rewrite = (not relevant_docs) or (best_relevant_score < threshold)

    next_step = NodeOutcome.REWRITE if route_to_rewrite else NodeOutcome.GENERATE
    edge_label = "relevance_grader:rewrite" if route_to_rewrite else "relevance_grader:generate"

    return {
        "next_step": next_step,
        "relevant_documents": relevant_docs,
        "relevance_scores": relevance_scores,
        "provider_trace": provider_trace,
        "prompt_versions": {
            **state.prompt_versions,
            prompt_spec.id: prompt_spec.version,
        },
        "edge_transitions": [*state.edge_transitions, edge_label],
    }
