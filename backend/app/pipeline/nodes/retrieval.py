from __future__ import annotations

import asyncio
from collections import deque
from hashlib import sha256
import logging
from uuid import UUID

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

    normalized_meta = {str(key): value for key, value in metadata.items()}
    if match.parent_chunk_id and "parent_chunk_id" not in normalized_meta:
        normalized_meta["parent_chunk_id"] = match.parent_chunk_id
    if match.parent_text and "parent_text" not in normalized_meta:
        normalized_meta["parent_text"] = match.parent_text

    return RetrievedDocument(
        chunk_id=chunk_id_raw,
        chunk_text=chunk_text_raw,
        item_id=item_id,
        item_name=item_name,
        bin_id=bin_obj.id,
        bin_title=bin_obj.title,
        score=match.score,
        metadata=normalized_meta,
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


def _extract_chunk_index(metadata: dict[str, object]) -> int | None:
    raw = metadata.get("chunk_index")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int) and raw >= 0:
        return raw
    return None


async def expand_and_deduplicate_context(
    documents: list[RetrievedDocument],
    *,
    vector_index: VectorIndex,
    bin_lookup: dict[str, SelectedBin],
    sibling_window: int = 1,
) -> list[RetrievedDocument]:
    """Expand retrieved child chunks to parent sections or sibling windows and deduplicate overlaps."""
    if not documents:
        return []

    sibling_requests_by_ns: dict[str, list[tuple[UUID, int]]] = {}
    for doc in documents:
        parent_text = doc.metadata.get("parent_text")
        if isinstance(parent_text, str) and parent_text.strip():
            continue
        if sibling_window <= 0 or doc.item_id is None:
            continue
        chunk_idx = _extract_chunk_index(doc.metadata)
        if chunk_idx is None:
            continue
        bin_obj = bin_lookup.get(str(doc.bin_id))
        if bin_obj is None:
            continue
        sibling_requests_by_ns.setdefault(bin_obj.vector_namespace, []).append((doc.item_id, chunk_idx))

    siblings_by_ns: dict[str, dict[tuple[UUID, int], str]] = {}
    fetch_siblings_fn = getattr(vector_index, "fetch_sibling_chunks", None)
    if sibling_requests_by_ns and callable(fetch_siblings_fn):
        ns_keys = list(sibling_requests_by_ns.keys())

        async def _safe_fetch(ns: str, reqs: list[tuple[UUID, int]]) -> dict[tuple[UUID, int], str]:
            try:
                return await fetch_siblings_fn(namespace=ns, requests=reqs, window=sibling_window)
            except Exception:  # noqa: BLE001
                logger.warning("sibling chunk expansion lookup failed; continuing with child chunks", exc_info=True)
                return {}

        fetched = await asyncio.gather(*[_safe_fetch(ns, sibling_requests_by_ns[ns]) for ns in ns_keys])
        for ns, mapping in zip(ns_keys, fetched, strict=True):
            siblings_by_ns[ns] = mapping

    expanded_docs: list[RetrievedDocument] = []
    seen_parent_keys: set[str] = set()
    seen_chunk_ids: set[str] = set()
    # Track sibling-window entries per (bin_id, item_id) -> list of (output_index, set_of_indices, ns)
    sibling_entries: dict[tuple[UUID, UUID], list[tuple[int, set[int], str]]] = {}

    for doc in documents:
        if doc.chunk_id in seen_chunk_ids:
            continue

        raw_parent_text = doc.metadata.get("parent_text")
        if isinstance(raw_parent_text, str) and raw_parent_text.strip():
            parent_text = raw_parent_text.strip()
            raw_parent_id = doc.metadata.get("parent_chunk_id")
            if isinstance(raw_parent_id, str) and raw_parent_id.strip():
                parent_key = f"parent:{doc.bin_id}:{raw_parent_id.strip()}"
            else:
                digest = sha256(parent_text.encode("utf-8")).hexdigest()[:16]
                parent_key = f"parent_hash:{doc.bin_id}:{digest}"

            if parent_key in seen_parent_keys:
                continue
            seen_parent_keys.add(parent_key)
            seen_chunk_ids.add(doc.chunk_id)

            new_meta = {k: v for k, v in doc.metadata.items() if k != "parent_text"}
            if parent_text != doc.chunk_text:
                new_meta["child_chunk_text"] = doc.chunk_text
                new_meta["context_expanded"] = "parent"
            expanded_docs.append(doc.model_copy(update={"chunk_text": parent_text, "metadata": new_meta}))
            continue

        chunk_idx = _extract_chunk_index(doc.metadata)
        bin_obj = bin_lookup.get(str(doc.bin_id))
        ns = bin_obj.vector_namespace if bin_obj is not None else ""
        ns_siblings = siblings_by_ns.get(ns, {})

        if doc.item_id is not None and chunk_idx is not None and sibling_window > 0 and ns_siblings:
            window_indices = {
                idx
                for idx in range(max(0, chunk_idx - sibling_window), chunk_idx + sibling_window + 1)
                if (doc.item_id, idx) in ns_siblings
            }
            if len(window_indices) > 1:
                item_key = (doc.bin_id, doc.item_id)
                existing_windows = sibling_entries.setdefault(item_key, [])
                merged_into_existing = False
                for entry_pos, (out_idx, existing_indices, entry_ns) in enumerate(existing_windows):
                    if existing_indices.intersection(window_indices):
                        union_indices = existing_indices.union(window_indices)
                        existing_windows[entry_pos] = (out_idx, union_indices, entry_ns)
                        ordered_text = "\n\n".join(
                            siblings_by_ns[entry_ns][(doc.item_id, i)] for i in sorted(union_indices)
                        )
                        existing_doc = expanded_docs[out_idx]
                        updated_meta = {
                            **existing_doc.metadata,
                            "context_expanded": "sibling_window",
                            "sibling_window_indices": sorted(union_indices),
                        }
                        expanded_docs[out_idx] = existing_doc.model_copy(
                            update={"chunk_text": ordered_text, "metadata": updated_meta}
                        )
                        seen_chunk_ids.add(doc.chunk_id)
                        merged_into_existing = True
                        break
                if merged_into_existing:
                    continue

                ordered_text = "\n\n".join(ns_siblings[(doc.item_id, i)] for i in sorted(window_indices))
                new_meta = {
                    **doc.metadata,
                    "child_chunk_text": doc.chunk_text,
                    "context_expanded": "sibling_window",
                    "sibling_window_indices": sorted(window_indices),
                }
                seen_chunk_ids.add(doc.chunk_id)
                out_idx = len(expanded_docs)
                expanded_docs.append(doc.model_copy(update={"chunk_text": ordered_text, "metadata": new_meta}))
                existing_windows.append((out_idx, window_indices, ns))
                continue

        seen_chunk_ids.add(doc.chunk_id)
        expanded_docs.append(doc)

    return expanded_docs


def _rrf_fuse_documents(
    ranked_lists: list[list[RetrievedDocument]],
    *,
    top_n: int,
    rrf_k: int = 60,
) -> list[RetrievedDocument]:
    """Fuse ranked RetrievedDocument lists across decomposed sub-queries via Reciprocal Rank Fusion."""
    if top_n <= 0 or not ranked_lists:
        return []
    k = max(rrf_k, 1)
    scores: dict[str, float] = {}
    docs_by_id: dict[str, RetrievedDocument] = {}

    for docs in ranked_lists:
        for rank, doc in enumerate(docs, start=1):
            scores[doc.chunk_id] = scores.get(doc.chunk_id, 0.0) + (1.0 / (k + rank))
            if doc.chunk_id not in docs_by_id or doc.score > docs_by_id[doc.chunk_id].score:
                docs_by_id[doc.chunk_id] = doc

    ordered = sorted(scores.items(), key=lambda entry: (-entry[1], entry[0]))[:top_n]
    return [
        docs_by_id[chunk_id].model_copy(update={"score": round(score, 8)})
        for chunk_id, score in ordered
    ]


_SUB_QUERY_MAX_CONCURRENCY = 4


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
        use_sub_queries = (not state.rewritten_query) and len(state.sub_queries) > 1
        active_sub_queries = list(state.sub_queries) if use_sub_queries else [retrieval_query]

        bin_lookup = {str(item.id): item for item in state.selected_bins}

        explicit_filter = (
            state.retrieval_filters.to_metadata_filter()
            if state.retrieval_filters is not None and not state.retrieval_filters.is_empty()
            else {}
        )

        async def _query_namespace(
            bin_item: SelectedBin,
            *,
            query_text: str,
            query_vector: list[float],
            metadata_filter: dict | None,
        ) -> tuple[str, list[RetrievedDocument]]:
            namespace = bin_item.vector_namespace
            hybrid_fn = getattr(vector_index, "query_hybrid", None)
            if hybrid_enabled and callable(hybrid_fn) and query_text.strip():
                matches = await hybrid_fn(
                    namespace=namespace,
                    vector=query_vector,
                    query_text=query_text,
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

        async def _run_batch(
            *,
            query_text: str,
            query_vector: list[float],
            metadata_filter: dict | None,
        ) -> list[RetrievedDocument]:
            grouped: dict[str, list[RetrievedDocument]] = {}
            queried = await asyncio.gather(
                *[
                    _query_namespace(
                        item,
                        query_text=query_text,
                        query_vector=query_vector,
                        metadata_filter=metadata_filter,
                    )
                    for item in state.selected_bins
                ]
            )
            for group_key, normalized in queried:
                grouped[group_key] = normalized
            return _round_robin_merge(grouped_matches=grouped, merged_top_n=merged_top_n)

        semaphore = asyncio.Semaphore(_SUB_QUERY_MAX_CONCURRENCY)

        async def _retrieve_for_query(sub_query: str) -> tuple[list[RetrievedDocument], object]:
            async with semaphore:
                q_vec, q_res = await embedding_router.embed_query(
                    query=sub_query,
                    selected_bins=state.selected_bins,
                )
                auto_filter = {} if explicit_filter else extract_auto_filters(sub_query).to_metadata_filter()
                active_filter = explicit_filter or auto_filter
                using_auto = bool(auto_filter)
                batch_docs = await _run_batch(
                    query_text=sub_query,
                    query_vector=q_vec,
                    metadata_filter=active_filter or None,
                )
                if not batch_docs and using_auto:
                    # Safe fallback: never let an auto-extracted filter hurt recall.
                    batch_docs = await _run_batch(
                        query_text=sub_query,
                        query_vector=q_vec,
                        metadata_filter=None,
                    )
                return batch_docs, q_res

        if use_sub_queries:
            span.set_attribute("sub_query_count", len(active_sub_queries))
            sub_results = await asyncio.gather(*[_retrieve_for_query(sq) for sq in active_sub_queries])
            ranked_lists = [docs for docs, _ in sub_results if docs]
            resolution = sub_results[0][1]
            merged = _rrf_fuse_documents(ranked_lists, top_n=merged_top_n, rrf_k=rrf_k)
        else:
            merged, resolution = await _retrieve_for_query(retrieval_query)

        # Rerank concise child chunks FIRST so 512-token cross-encoders never truncate the matched child,
        # then expand top reranked winners into parent sections / sibling windows for LLM context.
        reranker_calibrated = False
        if merged and reranker_enabled:
            active_reranker = reranker or build_reranker(pipeline_config)
            merged = await active_reranker.rerank(
                query=retrieval_query,
                documents=merged,
                top_n=reranker_top_n,
            )
            if any(doc.metadata.get("reranker_calibrated") is True for doc in merged):
                reranker_calibrated = True
            elif any(doc.metadata.get("reranker_calibrated") is False for doc in merged):
                reranker_calibrated = False
            else:
                reranker_calibrated = bool(getattr(active_reranker, "is_calibrated_neural", False))

        if merged and retrieval_cfg.parent_expansion_enabled:
            merged = await expand_and_deduplicate_context(
                merged,
                vector_index=vector_index,
                bin_lookup=bin_lookup,
                sibling_window=retrieval_cfg.sibling_window,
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

    resolution_tag = (
        f"{getattr(resolution, 'provider', 'unknown')}:{getattr(resolution, 'model', 'unknown')}:{getattr(resolution, 'dimensions', 0)}"
        if resolution is not None
        else "unknown"
    )

    return {
        "next_step": next_step,
        "retrieval_mode": retrieval_mode,
        "retrieved_documents": merged if merged else [],
        "relevant_documents": preserved_relevant,
        "relevance_scores": preserved_scores,
        "reranker_calibrated": reranker_calibrated,
        "bin_ids_used": used_bins,
        "edge_transitions": [*state.edge_transitions, edge_label],
        "prompt_versions": {
            **state.prompt_versions,
            "embedding_resolution": resolution_tag,
        },
    }
