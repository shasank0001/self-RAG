from __future__ import annotations

import asyncio
import logging

from app.core.config import Settings, get_settings
from app.core.pipeline_config import get_pipeline_config
from app.pipeline.state import ProviderMessage
from app.router.llm_router import LLMRouter
from app.services.ingestion.chunking import ChunkRecord, build_contextual_embedding_text

logger = logging.getLogger(__name__)

_MAX_DOCUMENT_PREVIEW_CHARS = 6000
_MAX_PREFIX_CHARS = 360


def _build_document_excerpt(document_text: str) -> str:
    cleaned = document_text.strip()
    if len(cleaned) <= _MAX_DOCUMENT_PREVIEW_CHARS:
        return cleaned
    head = cleaned[:4000]
    tail = cleaned[-1800:]
    return f"{head}\n\n[... middle omitted ...]\n\n{tail}"


def _static_fallback_prefix(*, source_name: str, section_path: str) -> str:
    if section_path:
        return f"Excerpt from {source_name} under section {section_path}."
    return f"Excerpt from {source_name}."


async def generate_chunk_contexts(
    *,
    document_text: str,
    source_name: str,
    chunks: list[ChunkRecord],
    router: LLMRouter | None = None,
    settings: Settings | None = None,
    max_concurrency: int = 4,
    timeout_ms: int = 8000,
) -> list[ChunkRecord]:
    """Generate concise 1-2 sentence document context prefixes per chunk (Anthropic Contextual Retrieval).

    Always degrades cleanly to a static fallback prefix if LLM generation is unavailable or fails,
    so ingestion reliability is never compromised.
    """
    if not chunks:
        return []

    resolved_settings = settings or get_settings()
    active_router = router
    if active_router is None:
        try:
            active_router = LLMRouter(settings=resolved_settings, pipeline_config=get_pipeline_config())
        except Exception:  # noqa: BLE001
            logger.warning("Unable to initialize LLMRouter for contextual retrieval; using static fallback", exc_info=True)
            active_router = None

    doc_excerpt = _build_document_excerpt(document_text)
    semaphore = asyncio.Semaphore(max(1, max_concurrency))

    async def _contextualize_one(chunk: ChunkRecord) -> ChunkRecord:
        section_path = str(chunk.metadata.get("section_path") or "")
        prefix: str | None = None

        if active_router is not None:
            system_prompt = (
                "You generate succinct retrieval context for a document chunk. "
                "Given the document excerpt and one chunk, write 1-2 short sentences (under 45 words) "
                "situating this chunk within the overall document so hybrid search can match it accurately. "
                "Output ONLY the context sentences with no preamble or quotes."
            )
            user_prompt = (
                f"<document name=\"{source_name}\">\n{doc_excerpt}\n</document>\n\n"
                f"<chunk>\n{chunk.text}\n</chunk>\n\n"
                "Provide concise 1-2 sentence context for this chunk:"
            )
            try:
                async with semaphore:
                    result = await active_router.call_node(
                        node_name="retrieval_decision",
                        messages=[
                            ProviderMessage(role="system", content=system_prompt),
                            ProviderMessage(role="user", content=user_prompt),
                        ],
                        temperature=0.0,
                        timeout_ms=timeout_ms,
                    )
                candidate = " ".join((result.content or "").strip().split())
                if candidate:
                    prefix = candidate[:_MAX_PREFIX_CHARS]
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Contextual retrieval prefix generation failed for chunk %s; using static fallback",
                    chunk.chunk_id,
                    exc_info=True,
                )

        resolved_prefix = prefix or _static_fallback_prefix(source_name=source_name, section_path=section_path)
        chunk.context_prefix = resolved_prefix
        chunk.metadata["context_prefix"] = resolved_prefix
        chunk.embedding_text = build_contextual_embedding_text(
            source_name=source_name,
            section_path=section_path,
            chunk_text=chunk.text,
            context_prefix=resolved_prefix,
        )
        return chunk

    return list(await asyncio.gather(*[_contextualize_one(chunk) for chunk in chunks]))
