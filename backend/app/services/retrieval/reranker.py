from __future__ import annotations

import asyncio
import importlib
import logging
import math
import re
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from app.core.config import Settings, get_settings
from app.core.http_client import managed_http_client
from app.core.pipeline_config import SelfRagConfig

if TYPE_CHECKING:
    from app.pipeline.state import RetrievedDocument

logger = logging.getLogger(__name__)
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_ONNX_MODEL_CACHE: dict[tuple[str, str], tuple[str, Any]] = {}


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _bigrams(tokens: list[str]) -> set[tuple[str, str]]:
    if len(tokens) < 2:
        return set()
    return {(tokens[idx], tokens[idx + 1]) for idx in range(len(tokens) - 1)}


def normalize_rerank_score(raw_score: float, *, from_logits: bool = False) -> float:
    """Calibrate raw reranker outputs (probabilities or unbounded logits) cleanly onto [0.0, 1.0]."""
    value = float(raw_score)
    if math.isnan(value):
        return 0.0
    if math.isinf(value):
        return 1.0 if value > 0 else 0.0
    if from_logits or value < 0.0 or value > 1.0:
        clamped = max(-30.0, min(30.0, value))
        value = 1.0 / (1.0 + math.exp(-clamped))
    return round(max(0.0, min(1.0, value)), 6)


class Reranker(Protocol):
    async def rerank(
        self,
        *,
        query: str,
        documents: list[RetrievedDocument],
        top_n: int,
    ) -> list[RetrievedDocument]:
        ...


class NoOpReranker:
    async def rerank(
        self,
        *,
        query: str,
        documents: list[RetrievedDocument],
        top_n: int,
    ) -> list[RetrievedDocument]:
        _ = query
        return documents[: max(top_n, 0)]


class LexicalCrossReranker:
    """Fast zero-dependency reranker blending base retrieval score, term coverage, IDF, and phrase overlap."""

    async def rerank(
        self,
        *,
        query: str,
        documents: list[RetrievedDocument],
        top_n: int,
    ) -> list[RetrievedDocument]:
        if not documents or top_n <= 0:
            return []

        query_tokens = _tokenize(query)
        if not query_tokens:
            return documents[:top_n]

        query_terms = set(query_tokens)
        query_bigrams = _bigrams(query_tokens)
        normalized_query = " ".join(query_tokens)

        doc_token_sets = [set(_tokenize(f"{doc.item_name} {doc.chunk_text}")) for doc in documents]
        num_docs = len(documents)
        idf: dict[str, float] = {}
        for term in query_terms:
            doc_freq = sum(1 for token_set in doc_token_sets if term in token_set)
            idf[term] = math.log((num_docs + 1.0) / (doc_freq + 1.0)) + 1.0
        max_idf_sum = sum(idf.values()) or 1.0

        max_base = max((doc.score for doc in documents), default=1.0)
        min_base = min((doc.score for doc in documents), default=0.0)
        base_span = max(max_base - min_base, 1e-6)

        has_lexical_signal = any(
            bool(query_terms.intersection(doc_tokens)) for doc_tokens in doc_token_sets
        )
        if not has_lexical_signal:
            return documents[:top_n]

        scored: list[tuple[float, int, RetrievedDocument]] = []
        for idx, (doc, doc_tokens) in enumerate(zip(documents, doc_token_sets, strict=True)):
            base_norm = (doc.score - min_base) / base_span if max_base != min_base else 1.0
            matched_idf = sum(idf[term] for term in query_terms if term in doc_tokens)
            term_coverage = matched_idf / max_idf_sum

            chunk_tokens = _tokenize(doc.chunk_text)
            bigram_overlap = (
                len(query_bigrams.intersection(_bigrams(chunk_tokens))) / len(query_bigrams)
                if query_bigrams
                else 0.0
            )
            phrase_bonus = 0.15 if normalized_query and normalized_query in " ".join(chunk_tokens) else 0.0

            combined = (0.45 * base_norm) + (0.40 * term_coverage) + (0.15 * bigram_overlap) + phrase_bonus
            scored.append((normalize_rerank_score(min(combined, 1.0)), idx, doc))

        scored.sort(key=lambda entry: (-entry[0], entry[1]))
        reranked: list[RetrievedDocument] = []
        for score, _idx, doc in scored[:top_n]:
            reranked.append(doc.model_copy(update={"score": score}))
        return reranked


class CohereReranker:
    """API-backed Cohere cross-encoder reranker with graceful fallback to LexicalCrossReranker."""

    def __init__(self, *, api_key: str, model: str = "rerank-english-v3.0") -> None:
        self._api_key = api_key
        self._model = model
        self._fallback = LexicalCrossReranker()

    async def rerank(
        self,
        *,
        query: str,
        documents: list[RetrievedDocument],
        top_n: int,
    ) -> list[RetrievedDocument]:
        if not documents or top_n <= 0:
            return []
        if not self._api_key:
            return await self._fallback.rerank(query=query, documents=documents, top_n=top_n)

        payload = {
            "model": self._model,
            "query": query,
            "documents": [doc.chunk_text for doc in documents],
            "top_n": min(top_n, len(documents)),
        }
        try:
            async with managed_http_client(httpx.AsyncClient, timeout=10.0) as client:
                response = await client.post(
                    "https://api.cohere.com/v2/rerank",
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
            if response.status_code >= 400:
                logger.warning("cohere reranker returned HTTP %s; falling back to lexical reranker", response.status_code)
                return await self._fallback.rerank(query=query, documents=documents, top_n=top_n)
            body = response.json()
            results = body.get("results")
            if not isinstance(results, list):
                return await self._fallback.rerank(query=query, documents=documents, top_n=top_n)

            reranked: list[RetrievedDocument] = []
            for entry in results:
                if not isinstance(entry, dict):
                    continue
                doc_index = entry.get("index")
                relevance = entry.get("relevance_score")
                if isinstance(doc_index, int) and 0 <= doc_index < len(documents):
                    raw_score = float(relevance) if relevance is not None else documents[doc_index].score
                    reranked.append(
                        documents[doc_index].model_copy(update={"score": normalize_rerank_score(raw_score)})
                    )
            return reranked[:top_n] if reranked else await self._fallback.rerank(
                query=query, documents=documents, top_n=top_n
            )
        except (httpx.HTTPError, OSError, TimeoutError, ValueError, KeyError):
            logger.warning("cohere reranker failed; falling back to lexical reranker", exc_info=True)
            return await self._fallback.rerank(query=query, documents=documents, top_n=top_n)


class JinaReranker:
    """API-backed Jina AI cross-encoder reranker with calibrated [0, 1] scores and lexical fallback."""

    def __init__(self, *, api_key: str, model: str = "jina-reranker-v2-base-multilingual") -> None:
        self._api_key = api_key
        self._model = model
        self._fallback = LexicalCrossReranker()

    async def rerank(
        self,
        *,
        query: str,
        documents: list[RetrievedDocument],
        top_n: int,
    ) -> list[RetrievedDocument]:
        if not documents or top_n <= 0:
            return []
        if not self._api_key:
            return await self._fallback.rerank(query=query, documents=documents, top_n=top_n)

        payload = {
            "model": self._model,
            "query": query,
            "documents": [doc.chunk_text for doc in documents],
            "top_n": min(top_n, len(documents)),
        }
        try:
            async with managed_http_client(httpx.AsyncClient, timeout=10.0) as client:
                response = await client.post(
                    "https://api.jina.ai/v1/rerank",
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
            if response.status_code >= 400:
                logger.warning("jina reranker returned HTTP %s; falling back to lexical reranker", response.status_code)
                return await self._fallback.rerank(query=query, documents=documents, top_n=top_n)
            body = response.json()
            results = body.get("results")
            if not isinstance(results, list):
                return await self._fallback.rerank(query=query, documents=documents, top_n=top_n)

            reranked: list[RetrievedDocument] = []
            for entry in results:
                if not isinstance(entry, dict):
                    continue
                doc_index = entry.get("index")
                relevance = entry.get("relevance_score")
                if isinstance(doc_index, int) and 0 <= doc_index < len(documents):
                    raw_score = float(relevance) if relevance is not None else documents[doc_index].score
                    reranked.append(
                        documents[doc_index].model_copy(update={"score": normalize_rerank_score(raw_score)})
                    )
            return reranked[:top_n] if reranked else await self._fallback.rerank(
                query=query, documents=documents, top_n=top_n
            )
        except (httpx.HTTPError, OSError, TimeoutError, ValueError, KeyError):
            logger.warning("jina reranker failed; falling back to lexical reranker", exc_info=True)
            return await self._fallback.rerank(query=query, documents=documents, top_n=top_n)


def _load_onnx_reranker_backend(model_name: str, preferred: str = "onnx") -> tuple[str, Any] | None:
    """Load and cache an optional local ONNX cross-encoder (flashrank or fastembed)."""
    cache_key = (preferred, model_name)
    if cache_key in _ONNX_MODEL_CACHE:
        return _ONNX_MODEL_CACHE[cache_key]

    order = ("flashrank", "fastembed") if preferred in {"flashrank", "onnx"} else ("fastembed", "flashrank")
    for backend_name in order:
        if backend_name == "flashrank":
            try:
                flashrank_mod = importlib.import_module("flashrank")
                ranker_cls = flashrank_mod.Ranker
                instance = ranker_cls(model_name=model_name)
                result = ("flashrank", (instance, flashrank_mod.RerankRequest))
                _ONNX_MODEL_CACHE[cache_key] = result
                return result
            except ImportError:
                continue
            except Exception:  # noqa: BLE001
                logger.warning("Failed initializing flashrank model %r; trying next backend", model_name, exc_info=True)
                continue
        if backend_name == "fastembed":
            try:
                ce_mod = importlib.import_module("fastembed.rerank.cross_encoder")
                ce_cls = ce_mod.TextCrossEncoder
                instance = ce_cls(model_name=model_name)
                result = ("fastembed", instance)
                _ONNX_MODEL_CACHE[cache_key] = result
                return result
            except ImportError:
                continue
            except Exception:  # noqa: BLE001
                logger.warning("Failed initializing fastembed cross-encoder %r", model_name, exc_info=True)
                continue
    return None


class LocalOnnxReranker:
    """Local CPU ONNX cross-encoder reranker (FlashRank or FastEmbed) with calibrated [0, 1] scores."""

    def __init__(
        self,
        *,
        model: str = "ms-marco-MiniLM-L-12-v2",
        preferred_backend: str = "onnx",
    ) -> None:
        self._model = model
        self._preferred_backend = preferred_backend
        self._fallback = LexicalCrossReranker()

    def _score_sync(
        self,
        query: str,
        documents: list[RetrievedDocument],
        top_n: int,
    ) -> list[RetrievedDocument] | None:
        loaded = _load_onnx_reranker_backend(self._model, preferred=self._preferred_backend)
        if loaded is None:
            return None
        backend_name, handle = loaded

        if backend_name == "flashrank":
            ranker, request_cls = handle
            passages = [{"id": idx, "text": doc.chunk_text} for idx, doc in enumerate(documents)]
            results = ranker.rerank(request_cls(query=query, passages=passages))
            scored: list[tuple[float, int, RetrievedDocument]] = []
            for entry in results:
                if not isinstance(entry, dict):
                    continue
                idx = entry.get("id")
                raw_score = entry.get("score")
                if isinstance(idx, int) and 0 <= idx < len(documents) and raw_score is not None:
                    scored.append((normalize_rerank_score(float(raw_score)), idx, documents[idx]))
            scored.sort(key=lambda item: (-item[0], item[1]))
            return [doc.model_copy(update={"score": score}) for score, _idx, doc in scored[:top_n]]

        if backend_name == "fastembed":
            raw_scores = list(handle.rerank(query, [doc.chunk_text for doc in documents]))
            scored_ce: list[tuple[float, int, RetrievedDocument]] = []
            for idx, (doc, raw_score) in enumerate(zip(documents, raw_scores, strict=False)):
                scored_ce.append(
                    (normalize_rerank_score(float(raw_score), from_logits=True), idx, doc)
                )
            scored_ce.sort(key=lambda item: (-item[0], item[1]))
            return [doc.model_copy(update={"score": score}) for score, _idx, doc in scored_ce[:top_n]]

        return None

    async def rerank(
        self,
        *,
        query: str,
        documents: list[RetrievedDocument],
        top_n: int,
    ) -> list[RetrievedDocument]:
        if not documents or top_n <= 0:
            return []
        try:
            reranked = await asyncio.to_thread(self._score_sync, query, documents, top_n)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Local ONNX reranker failed for model %r; falling back to LexicalCrossReranker",
                self._model,
                exc_info=True,
            )
            return await self._fallback.rerank(query=query, documents=documents, top_n=top_n)

        if not reranked:
            logger.warning(
                "Local ONNX reranker backend not installed (install optional extra 'local-models': "
                "flashrank or fastembed); falling back to LexicalCrossReranker"
            )
            return await self._fallback.rerank(query=query, documents=documents, top_n=top_n)
        return reranked


def build_reranker(
    pipeline_config: SelfRagConfig,
    settings: Settings | None = None,
) -> Reranker:
    retrieval_cfg = pipeline_config.pipeline.retrieval
    if not retrieval_cfg.reranker_enabled or retrieval_cfg.reranker_provider == "none":
        return NoOpReranker()
    if retrieval_cfg.reranker_provider == "cohere":
        resolved = settings or get_settings()
        return CohereReranker(api_key=resolved.cohere_api_key, model=retrieval_cfg.reranker_model)
    if retrieval_cfg.reranker_provider == "jina":
        resolved = settings or get_settings()
        return JinaReranker(api_key=resolved.jina_api_key, model=retrieval_cfg.reranker_model)
    if retrieval_cfg.reranker_provider in {"onnx", "flashrank"}:
        return LocalOnnxReranker(
            model=retrieval_cfg.reranker_model,
            preferred_backend=retrieval_cfg.reranker_provider,
        )
    return LexicalCrossReranker()
