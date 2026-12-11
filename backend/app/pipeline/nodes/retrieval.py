from __future__ import annotations

import asyncio
import logging
from collections import deque

from app.core.tracing import start_span
from app.core.pipeline_config import SelfRagConfig
from app.observability.events import LogEvent
from app.observability.metrics import get_metrics_registry
from app.pipeline.state import GraphState, NodeOutcome, RetrievedDocument, RetrievalMode, SelectedBin
from app.router.embedding_router import EmbeddingRouter
from app.services.ingestion.vector_index import VectorIndex, VectorSearchMatch
from app.services.retrieval.filters import extract_auto_filters
from app.services.retrieval.reranker import Reranker, build_reranker

logger = logging.getLogger(__name__)
metrics = get_metrics_registry()


def _coerce_uuid(value: object):
    from uuid import UUID

    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            return None
    return None


def _to_retrieved_document(match: VectorSearchMatch, bin_lookup: dict[str, SelectedBin]) -> RetrievedDocument | None:
    metadata = match.metadata
    bin_id_raw = metadata.get("bin_id")
    chunk_id_raw = metadata.get("chunk_id")
    chunk_text_raw = metadata.get("chunk_text") or metadata.get("text")

    if not isinstance(bin_id_raw, str):
        return None
    if not isinstance(chunk_id_raw, str):
        return None
    if not isinstance(chunk_text_raw, str):
        return None

    bin_obj = bin_lookup.get(bin_id_raw)
    if bin_obj is None:
        return None

    item_id = _coerce_uuid(metadata.get("item_id"))
    item_name = metadata.get("source_name")
    if not isinstance(item_name, str):
        item_name = "unknown-item"

    return RetrievedDocument(
        chunk_id=chunk_id_raw,
        chunk_text=chunk_text_raw,
        item_id=item_id,
        item_name=item_name,
        bin_id=bin_obj.id,
        bin_title=bin_obj.title,
        score=match.score,
        metadata={str(key): value for key, value in metadata.items()},
    )


def _round_robin_merge(
    *,
    grouped_matches: dict[str, list[RetrievedDocument]],
    merged_top_n: int,
) -> list[RetrievedDocument]:
    queues: dict[str, deque[RetrievedDocument]] = {
        namespace: deque(items)
        for namespace, items in grouped_matches.items()
    }
    ordered_namespaces = list(queues.keys())
    merged: list[RetrievedDocument] = []
    seen_chunk_ids: set[str] = set()

    while ordered_namespaces and len(merged) < merged_top_n:
        next_round: list[str] = []
        for namespace in ordered_namespaces:
            queue = queues[namespace]
            while queue:
                candidate = queue.popleft()
                if candidate.chunk_id in seen_chunk_ids:
                    continue
                merged.append(candidate)
                seen_chunk_ids.add(candidate.chunk_id)
                break
            if queue:
                next_round.append(namespace)
            if len(merged) >= merged_top_n:
                break
        ordered_namespaces = next_round

    return merged


_FOLLOWUP_STARTERS = (
    "what about",
    "how about",
    "and ",
    "why ",
    "it ",
    "that ",
    "this ",
    "those ",
    "they ",
    "explain more",
    "tell me more",
)


def _contextualize_retrieval_query(state: GraphState) -> str:
    """Enrich short follow-up queries with the previous user turn before first-pass retrieval."""
    base_query = state.active_query
    if state.rewritten_query or not state.conversation_history:
        return base_query
    lowered = base_query.strip().lower()
    words = lowered.split()
    is_followup = len(words) <= 7 or any(lowered.startswith(prefix) for prefix in _FOLLOWUP_STARTERS)
    if not is_followup:
        return base_query
    for msg in reversed(state.conversation_history):
        if msg.role == "user" and msg.content.strip():
            prev = " ".join(msg.content.strip().split())[:200]
            if prev.lower() != lowered:
                return f"{prev} | {base_query}"
            break
    return base_query


async def retrieval_node(
    state: GraphState,
    *,
    vector_index: VectorIndex,
    embedding_router: EmbeddingRouter,
    pipeline_config: SelfRagConfig,
    reranker: Reranker | None = None,
) -> dict:
    if state.retrieval_mode == RetrievalMode.PARAMETRIC:
        return {
            "next_step": NodeOutcome.GENERATE,
            "edge_transitions": [*state.edge_transitions, "retrieval:skip_parametric"],
            "retrieved_documents": [],
            "relevant_documents": [],
            "relevance_scores": {},
        }

    retrieval_cfg = pipeline_config.pipeline.retrieval
    top_k = retrieval_cfg.top_k_per_namespace
    merged_top_n = retrieval_cfg.merged_top_n
    hybrid_enabled = retrieval_cfg.hybrid_enabled
    rrf_k = retrieval_cfg.rrf_k
    reranker_enabled = retrieval_cfg.reranker_enabled
    reranker_top_n = min(retrieval_cfg.reranker_top_n, merged_top_n)

    logger.info(
        LogEvent.RETRIEVAL_STARTED,
        extra={
            "bin_count": len(state.selected_bins),
            "top_k": top_k,
            "hybrid_enabled": hybrid_enabled,
            "reranker_enabled": reranker_enabled,
        },
    )
    with start_span(
        "graph.retrieval",
        attributes={
            "bin_count": len(state.selected_bins),
            "top_k_per_namespace": top_k,
            "merged_top_n": merged_top_n,
            "hybrid_enabled": hybrid_enabled,
            "reranker_enabled": reranker_enabled,
        },
    ) as span:
        retrieval_query = _contextualize_retrieval_query(state)
        query_vector, resolution = await embedding_router.embed_query(query=retrieval_query, selected_bins=state.selected_bins)

        bin_lookup = {str(item.id): item for item in state.selected_bins}

        explicit_filter = (
            state.retrieval_filters.to_metadata_filter()
            if state.retrieval_filters is not None and not state.retrieval_filters.is_empty()
            else {}
        )
        auto_filter = {} if explicit_filter else extract_auto_filters(retrieval_query).to_metadata_filter()
        active_filter = explicit_filter or auto_filter
        using_auto_filter = bool(auto_filter)

        async def _query_namespace(
            bin_item: SelectedBin,
            *,
            metadata_filter: dict | None,
        ) -> tuple[str, list[RetrievedDocument]]:
            namespace = bin_item.vector_namespace
            hybrid_fn = getattr(vector_index, "query_hybrid", None)
            if hybrid_enabled and callable(hybrid_fn) and retrieval_query.strip():
                matches = await hybrid_fn(
                    namespace=namespace,
                    vector=query_vector,
                    query_text=retrieval_query,
                    top_k=top_k,
                    metadata_filter=metadata_filter,
                    rrf_k=rrf_k,
                )
            elif metadata_filter is not None:
                matches = await vector_index.query(
                    namespace=namespace,
                    vector=query_vector,
                    top_k=top_k,
                    metadata_filter=metadata_filter,
                )
            else:
                matches = await vector_index.query(namespace=namespace, vector=query_vector, top_k=top_k)
            normalized: list[RetrievedDocument] = []
            for match in matches:
                document = _to_retrieved_document(match, bin_lookup)
                if document is None:
                    continue
                normalized.append(document)

            normalized.sort(key=lambda item: item.score, reverse=True)
            return (f"{namespace}:{bin_item.id}", normalized)

        async def _run_batch(metadata_filter: dict | None) -> list[RetrievedDocument]:
            grouped: dict[str, list[RetrievedDocument]] = {}
            queried = await asyncio.gather(
                *[_query_namespace(item, metadata_filter=metadata_filter) for item in state.selected_bins]
            )
            for group_key, normalized in queried:
                grouped[group_key] = normalized
            return _round_robin_merge(grouped_matches=grouped, merged_top_n=merged_top_n)

        merged = await _run_batch(active_filter or None)
        if not merged and using_auto_filter:
            # Safe fallback: never let an auto-extracted filter hurt recall.
            merged = await _run_batch(None)

        if merged and reranker_enabled:
            active_reranker = reranker or build_reranker(pipeline_config)
            merged = await active_reranker.rerank(
                query=retrieval_query,
                documents=merged,
                top_n=reranker_top_n,
            )
        relevance_scores = {item.chunk_id: item.score for item in merged}

        next_step = NodeOutcome.REWRITE if not merged else NodeOutcome.GENERATE
        edge_label = "retrieval:empty" if not merged else "retrieval:docs"

        used_bins = [bin_item.id for bin_item in state.selected_bins]
        retrieval_mode = state.retrieval_mode or RetrievalMode.GROUNDED
        span.set_attribute("retrieved_docs_count", len(merged))

    metrics.observe("selfrag_retrieval_docs_count", float(len(merged)), mode=retrieval_mode.value)
    if not merged:
        logger.info(LogEvent.RETRIEVAL_EMPTY, extra={"retrieval_mode": retrieval_mode.value})
    else:
        logger.info(
            LogEvent.RETRIEVAL_COMPLETED,
            extra={"retrieval_mode": retrieval_mode.value, "document_count": len(merged)},
        )

    preserved_relevant = merged if merged else list(state.relevant_documents)
    preserved_scores = relevance_scores if merged else dict(state.relevance_scores)

    return {
        "next_step": next_step,
        "retrieval_mode": retrieval_mode,
        "retrieved_documents": merged if merged else [],
        "relevant_documents": preserved_relevant,
        "relevance_scores": preserved_scores,
        "bin_ids_used": used_bins,
        "edge_transitions": [*state.edge_transitions, edge_label],
        "prompt_versions": {
            **state.prompt_versions,
            "embedding_resolution": f"{resolution.provider}:{resolution.model}:{resolution.dimensions}",
        },
    }
