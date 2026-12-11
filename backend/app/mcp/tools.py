from __future__ import annotations

from typing import Any, Callable
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal, resolve_principal_bins
from app.core.errors import BadRequestError, ForbiddenError, UpstreamError
from app.models.bin import Bin
from app.models.item import Item
from app.pipeline.graph import GraphRuntime, build_graph_runtime, invoke_knowledge_search
from app.pipeline.nodes.retrieval import retrieval_node
from app.pipeline.state import GraphState, SelectedBin, VerificationMode
from app.router.embedding_router import EmbeddingAlignmentError
from app.router.llm_router import RouterCallError
from app.services.documents import get_document_preview
from app.services.ingestion.errors import ExternalDependencyError
from app.services.retrieval.filters import RetrievalFilters
from app.services.workspaces import audit

MCP_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_bins",
        "description": "List knowledge bins accessible to the authenticated principal.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
        },
    },
    {
        "name": "search_bins",
        "description": "Run hybrid semantic + BM25 + reranked search across authorized knowledge bins.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "description": "Search query."},
                "bin_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of bin UUIDs to search. Defaults to all authorized bins.",
                },
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "default": 5,
                    "description": "Maximum number of passages to return.",
                },
                "source_type": {
                    "type": "string",
                    "enum": ["upload", "text", "web", "notion", "gdrive"],
                    "description": "Optional source type filter.",
                },
                "file_ext": {
                    "type": "string",
                    "description": "Optional file extension filter (e.g. 'md', 'pdf').",
                },
                "source_name": {
                    "type": "string",
                    "description": "Optional exact document filename filter.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
        },
    },
    {
        "name": "ask_bins",
        "description": "Ask a question and receive a Self-RAG grounded answer with citations across authorized bins.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "minLength": 1, "description": "Question to answer."},
                "bin_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of bin UUIDs to ground the answer in.",
                },
                "source_type": {
                    "type": "string",
                    "enum": ["upload", "text", "web", "notion", "gdrive"],
                },
                "file_ext": {"type": "string"},
                "source_name": {"type": "string"},
                "verification_mode": {
                    "type": "string",
                    "enum": ["fast", "balanced", "strict"],
                    "default": "balanced",
                    "description": "Self-RAG verification rigor: 'fast' (single LLM call), 'balanced' (rerank-gated), or 'strict' (mandatory abstention if ungrounded).",
                },
            },
            "required": ["question"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": False,
        },
    },
    {
        "name": "get_document",
        "description": "Retrieve document metadata, version history, and text chunks for an authorized bin.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bin_id": {"type": "string", "description": "Bin UUID."},
                "item_id": {"type": "string", "description": "Document item UUID."},
            },
            "required": ["bin_id", "item_id"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
        },
    },
]


def _parse_uuid_list(raw: Any, *, field_name: str) -> list[UUID] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise BadRequestError(code="invalid_mcp_argument", message=f"'{field_name}' must be a list of UUIDs")
    parsed: list[UUID] = []
    for entry in raw:
        try:
            parsed.append(UUID(str(entry)))
        except ValueError as exc:
            raise BadRequestError(
                code="invalid_mcp_argument",
                message=f"Invalid UUID in '{field_name}': {entry}",
            ) from exc
    return parsed


def _parse_uuid(raw: Any, *, field_name: str) -> UUID:
    if not raw:
        raise BadRequestError(code="invalid_mcp_argument", message=f"'{field_name}' is required")
    try:
        return UUID(str(raw))
    except ValueError as exc:
        raise BadRequestError(code="invalid_mcp_argument", message=f"Invalid UUID for '{field_name}'") from exc


def _parse_top_k(raw: Any, *, default: int = 5) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise BadRequestError(code="invalid_mcp_argument", message="'top_k' must be an integer between 1 and 20")
    if raw < 1 or raw > 20:
        raise BadRequestError(code="invalid_mcp_argument", message="'top_k' must be between 1 and 20")
    return raw


def _parse_verification_mode(raw: Any) -> VerificationMode | None:
    if raw is None:
        return None
    normalized = str(raw).strip().lower()
    if normalized not in {"fast", "balanced", "strict"}:
        raise BadRequestError(
            code="invalid_mcp_argument",
            message="'verification_mode' must be one of: fast, balanced, strict",
        )
    return normalized  # type: ignore[return-value]


def _build_filters(arguments: dict[str, Any]) -> RetrievalFilters | None:
    filter_data: dict[str, Any] = {}
    for key in ("source_type", "file_ext", "source_name"):
        val = arguments.get(key)
        if val is not None and str(val).strip():
            filter_data[key] = str(val).strip()
    if not filter_data:
        return None
    try:
        filters = RetrievalFilters.model_validate(filter_data)
    except ValidationError as exc:
        raise BadRequestError(code="invalid_mcp_argument", message=f"Invalid retrieval filter: {exc.errors()[0]['msg']}") from exc
    return None if filters.is_empty() else filters


def _to_selected_bins(bins: list[Bin]) -> list[SelectedBin]:
    selected: list[SelectedBin] = []
    for b in bins:
        if not (b.embedding_provider and b.embedding_model and b.embedding_dimensions):
            continue
        selected.append(
            SelectedBin(
                id=b.id,
                title=b.title,
                description=getattr(b, "description", None),
                vector_namespace=b.vector_namespace,
                embedding_provider=b.embedding_provider,
                embedding_model=b.embedding_model,
                embedding_dimensions=b.embedding_dimensions,
            )
        )
    return selected


def _record_mcp_audit(
    session: AsyncSession,
    *,
    principal: Principal,
    tool_name: str,
    bin_count: int,
) -> None:
    if principal.workspace_id is None:
        return
    audit(
        session,
        principal.workspace_id,
        principal.user_id,
        "mcp.tool_called",
        "mcp_tool",
        principal.api_key_id or principal.user_id,
        tool=tool_name,
        actor=principal.actor_label,
        bin_count=bin_count,
    )


async def execute_mcp_tool(
    session: AsyncSession,
    *,
    principal: Principal,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    runtime_factory: Callable[[], GraphRuntime] | None = None,
) -> dict[str, Any]:
    if not principal.has_scope("read"):
        raise ForbiddenError(message="Principal lacks read scope for MCP tools")

    args = arguments or {}

    if tool_name == "list_bins":
        bins = await resolve_principal_bins(session, principal)
        doc_counts: dict[UUID, int] = {}
        if bins and isinstance(session, AsyncSession):
            rows = await session.execute(
                select(Item.bin_id, func.count(Item.id))
                .where(Item.bin_id.in_([b.id for b in bins]), Item.deleted_at.is_(None))
                .group_by(Item.bin_id)
            )
            doc_counts = {row[0]: int(row[1]) for row in rows.all()}

        _record_mcp_audit(session, principal=principal, tool_name=tool_name, bin_count=len(bins))
        if principal.workspace_id is not None:
            await session.commit()

        return {
            "bins": [
                {
                    "id": str(b.id),
                    "title": b.title,
                    "description": b.description,
                    "document_count": doc_counts.get(b.id, 0),
                }
                for b in bins
            ]
        }

    if tool_name == "search_bins":
        query = str(args.get("query") or "").strip()
        if not query:
            raise BadRequestError(code="invalid_mcp_argument", message="'query' is required")
        requested_bin_ids = _parse_uuid_list(args.get("bin_ids"), field_name="bin_ids")
        top_k = _parse_top_k(args.get("top_k"))
        filters = _build_filters(args)

        bins = await resolve_principal_bins(session, principal, requested_bin_ids=requested_bin_ids)
        selected_bins = _to_selected_bins(bins)
        _record_mcp_audit(session, principal=principal, tool_name=tool_name, bin_count=len(selected_bins))
        if principal.workspace_id is not None:
            await session.commit()

        if not selected_bins:
            return {"results": [], "bin_ids_searched": []}

        runtime = runtime_factory() if runtime_factory is not None else build_graph_runtime()
        # Ensure pipeline retrieval caps do not truncate a higher requested top_k (up to 20).
        retrieval_cfg = runtime.pipeline_config.pipeline.retrieval.model_copy(
            update={
                "top_k_per_namespace": max(runtime.pipeline_config.pipeline.retrieval.top_k_per_namespace, top_k),
                "merged_top_n": max(runtime.pipeline_config.pipeline.retrieval.merged_top_n, top_k),
                "reranker_top_n": max(runtime.pipeline_config.pipeline.retrieval.reranker_top_n, top_k),
            }
        )
        effective_config = runtime.pipeline_config.model_copy(
            update={
                "pipeline": runtime.pipeline_config.pipeline.model_copy(update={"retrieval": retrieval_cfg})
            }
        )
        state = GraphState(
            user_query=query,
            selected_bins=selected_bins,
            retrieval_filters=filters,
        )
        try:
            updated = await retrieval_node(
                state,
                vector_index=runtime.vector_index,
                embedding_router=runtime.embedding_router,
                pipeline_config=effective_config,
            )
        except EmbeddingAlignmentError as exc:
            raise BadRequestError(code="embedding_alignment_mismatch", message=str(exc)) from exc
        except (ExternalDependencyError, RouterCallError) as exc:
            raise UpstreamError(message=str(exc)) from exc

        docs = (updated.get("retrieved_documents") or [])[:top_k]
        return {
            "bin_ids_searched": [str(b.id) for b in selected_bins],
            "results": [
                {
                    "chunk_id": doc.chunk_id,
                    "bin_id": str(doc.bin_id),
                    "bin_title": doc.bin_title,
                    "item_id": str(doc.item_id) if doc.item_id else None,
                    "item_name": doc.item_name,
                    "version": doc.metadata.get("version"),
                    "section_heading": doc.metadata.get("section_heading"),
                    "score": doc.score,
                    "text": doc.chunk_text,
                }
                for doc in docs
            ],
        }

    if tool_name == "ask_bins":
        question = str(args.get("question") or "").strip()
        if not question:
            raise BadRequestError(code="invalid_mcp_argument", message="'question' is required")
        requested_bin_ids = _parse_uuid_list(args.get("bin_ids"), field_name="bin_ids")
        filters = _build_filters(args)
        verification_mode = _parse_verification_mode(args.get("verification_mode"))

        bins = await resolve_principal_bins(session, principal, requested_bin_ids=requested_bin_ids)
        selected_bins = _to_selected_bins(bins)
        _record_mcp_audit(session, principal=principal, tool_name=tool_name, bin_count=len(selected_bins))
        if principal.workspace_id is not None:
            await session.commit()

        if not selected_bins:
            return {
                "answer": "No indexed knowledge bins are available in your authorized scope to answer this question.",
                "retrieval_mode": "grounded",
                "verification_mode": verification_mode or "balanced",
                "grounded": False,
                "abstained": verification_mode == "strict",
                "confidence": 0.0,
                "citations": [],
                "bin_ids_used": [],
                "error": None,
            }

        runtime = runtime_factory() if runtime_factory is not None else build_graph_runtime()
        try:
            invoke_kwargs: dict[str, Any] = {
                "runtime": runtime,
                "query": question,
                "selected_bins": selected_bins,
                "retrieval_filters": filters,
            }
            if verification_mode is not None:
                invoke_kwargs["verification_mode"] = verification_mode
            result = await invoke_knowledge_search(**invoke_kwargs)
        except EmbeddingAlignmentError as exc:
            raise BadRequestError(code="embedding_alignment_mismatch", message=str(exc)) from exc
        except (ExternalDependencyError, RouterCallError) as exc:
            raise UpstreamError(message=str(exc)) from exc
        return jsonable_encoder(result)

    if tool_name == "get_document":
        bin_id = _parse_uuid(args.get("bin_id"), field_name="bin_id")
        item_id = _parse_uuid(args.get("item_id"), field_name="item_id")
        authorized_bins = await resolve_principal_bins(session, principal, requested_bin_ids=[bin_id])
        if not authorized_bins:
            raise ForbiddenError(message="Requested bin is outside your authorized scope")
        preview = await get_document_preview(session, bin_id=bin_id, item_id=item_id)
        _record_mcp_audit(session, principal=principal, tool_name=tool_name, bin_count=1)
        if principal.workspace_id is not None:
            await session.commit()
        return jsonable_encoder(preview)

    raise BadRequestError(code="unknown_mcp_tool", message=f"Unknown MCP tool: {tool_name}")
