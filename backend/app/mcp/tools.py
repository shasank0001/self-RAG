from __future__ import annotations

import re
from typing import Any, Callable, Literal
from uuid import UUID, uuid4

from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.a2a.chat_delegation import execute_chat_peer_delegation, load_accessible_peer_for_chat
from app.auth.principal import (
    Principal,
    check_and_record_api_key_usage,
    resolve_principal_bin_write_access,
    resolve_principal_bins,
)
from app.core.errors import BadRequestError, ForbiddenError, UpstreamError
from app.models.a2a import A2APeer
from app.models.bin import Bin
from app.models.item import Item
from app.models.user import User
from app.pipeline.graph import GraphRuntime, build_graph_runtime, invoke_knowledge_search
from app.pipeline.nodes.retrieval import retrieval_node
from app.pipeline.state import GraphState, SelectedBin, VerificationMode
from app.router.embedding_router import EmbeddingAlignmentError
from app.router.llm_router import RouterCallError
from app.services.authorization import require_workspace_member
from app.services.documents import get_document_preview, update_document_text_version
from app.services.ingestion.errors import ExternalDependencyError
from app.services.ingestion.service import queue_text_ingestion
from app.services.ingestion.worker import dispatch_ingestion_job, schedule_ingestion_worker
from app.services.retrieval.filters import RetrievalFilters
from app.services.workspaces import audit

_RESOURCE_URI_RE = re.compile(
    r"^atlas://bins/(?P<bin_id>[0-9a-fA-F-]{36})/docs/(?P<item_id>[0-9a-fA-F-]{36})$"
)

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

MCP_WRITE_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "ingest_text",
        "description": "Ingest a new text or Markdown document into an authorized writable knowledge bin.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bin_id": {"type": "string", "description": "Target bin UUID."},
                "text": {"type": "string", "minLength": 1, "description": "Markdown or plain text content to ingest."},
                "source_name": {
                    "type": "string",
                    "description": "Optional filename/title (e.g. 'architecture-notes.md').",
                },
            },
            "required": ["bin_id", "text"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
        },
    },
    {
        "name": "append_document",
        "description": "Append to or replace an existing document as a new version (v{n+1}) in an authorized writable bin.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bin_id": {"type": "string", "description": "Target bin UUID."},
                "item_id": {"type": "string", "description": "Existing document item UUID."},
                "text": {"type": "string", "minLength": 1, "description": "Text/Markdown to append or replace with."},
                "mode": {
                    "type": "string",
                    "enum": ["append", "replace"],
                    "default": "append",
                    "description": "Whether to append to existing document text or replace it completely.",
                },
                "change_note": {
                    "type": "string",
                    "description": "Optional version history change note.",
                },
            },
            "required": ["bin_id", "item_id", "text"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
        },
    },
]

MCP_A2A_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_agents",
        "description": "List accessible registered A2A peer agents available for delegation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_disabled": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include disabled A2A peers in the listing.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
        },
    },
    {
        "name": "delegate_to_agent",
        "description": "Delegate a prompt to a registered A2A peer agent with policy, approval, RBAC, and SSRF guardrails.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "peer_id": {"type": "string", "description": "Registered A2A peer UUID."},
                "prompt": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 8000,
                    "description": "Task prompt to send to the remote A2A agent.",
                },
                "approved": {
                    "type": "boolean",
                    "default": False,
                    "description": "Explicit approval flag required when the peer enforces human/caller approval.",
                },
            },
            "required": ["peer_id", "prompt"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
        },
    },
]

MCP_RESOURCE_TEMPLATES: list[dict[str, Any]] = [
    {
        "uriTemplate": "atlas://bins/{bin_id}/docs/{item_id}",
        "name": "Knowledge Bin Document",
        "description": "Read normalized Markdown/text content and metadata for a document inside an authorized knowledge bin.",
        "mimeType": "text/markdown",
    }
]

MCP_PROMPT_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "grounded_qa",
        "description": "Answer a question strictly from authorized Self-RAG Atlas bins with inline source citations.",
        "arguments": [
            {"name": "question", "description": "The question to answer.", "required": True},
            {"name": "bin_ids", "description": "Optional comma-separated bin UUIDs to scope retrieval.", "required": False},
        ],
    },
    {
        "name": "strict_verification",
        "description": "Verify a factual claim in strict Self-RAG mode with mandatory abstention if unsupported.",
        "arguments": [
            {"name": "claim", "description": "The claim or policy statement to verify.", "required": True},
            {"name": "bin_ids", "description": "Optional comma-separated bin UUIDs to scope verification.", "required": False},
        ],
    },
    {
        "name": "compare_sources",
        "description": "Compare how multiple documents across authorized bins address a topic, highlighting agreements and contradictions.",
        "arguments": [
            {"name": "topic", "description": "The topic or design decision to compare across sources.", "required": True},
            {"name": "bin_ids", "description": "Optional comma-separated bin UUIDs to compare within.", "required": False},
        ],
    },
]


def get_mcp_tools_for_principal(principal: Principal) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    if principal.has_scope("read"):
        tools.extend(MCP_TOOL_DEFINITIONS)
    if principal.has_scope("write"):
        tools.extend(MCP_WRITE_TOOL_DEFINITIONS)
    if principal.has_scope("a2a:delegate"):
        tools.extend(MCP_A2A_TOOL_DEFINITIONS)
    return tools


def get_mcp_prompt(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    args = arguments or {}
    bin_ids_raw = str(args.get("bin_ids") or "").strip()
    scope_hint = f" Restrict your tool calls to bin_ids=[{bin_ids_raw}]." if bin_ids_raw else ""

    if name == "grounded_qa":
        question = str(args.get("question") or "").strip()
        if not question:
            raise BadRequestError(code="invalid_mcp_argument", message="Prompt 'grounded_qa' requires 'question'")
        return {
            "description": "Grounded Q&A workflow with inline citations.",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"Answer the following question using the Self-RAG Atlas `ask_bins` tool "
                            f"(verification_mode='balanced'). Cite every factual claim with inline [1], [2] "
                            f"references tied to returned citations.{scope_hint}\n\nQuestion: {question}"
                        ),
                    },
                }
            ],
        }

    if name == "strict_verification":
        claim = str(args.get("claim") or "").strip()
        if not claim:
            raise BadRequestError(code="invalid_mcp_argument", message="Prompt 'strict_verification' requires 'claim'")
        return {
            "description": "Strict compliance verification workflow with mandatory abstention.",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"Verify the following claim using `ask_bins` with verification_mode='strict'. "
                            f"Report whether `grounded` is true or `abstained` is true, quote supporting passages, "
                            f"and explicitly abstain if the evidence is insufficient.{scope_hint}\n\nClaim: {claim}"
                        ),
                    },
                }
            ],
        }

    if name == "compare_sources":
        topic = str(args.get("topic") or "").strip()
        if not topic:
            raise BadRequestError(code="invalid_mcp_argument", message="Prompt 'compare_sources' requires 'topic'")
        return {
            "description": "Cross-document comparison workflow.",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"Use `search_bins` and `resources/read` to inspect relevant documents on the topic below. "
                            f"Summarize points of consensus, highlight contradictions or version differences, "
                            f"and cite exact document names and versions.{scope_hint}\n\nTopic: {topic}"
                        ),
                    },
                }
            ],
        }

    raise BadRequestError(code="unknown_mcp_prompt", message=f"Unknown MCP prompt: {name}")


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
    action: str = "mcp.tool_called",
    **extra: Any,
) -> None:
    if principal.workspace_id is None:
        return
    audit(
        session,
        principal.workspace_id,
        principal.user_id,
        action,
        "mcp_tool",
        principal.api_key_id or principal.user_id,
        tool=tool_name,
        actor=principal.actor_label,
        bin_count=bin_count,
        **extra,
    )


async def list_mcp_resources(
    session: AsyncSession,
    *,
    principal: Principal,
    limit: int = 200,
) -> list[dict[str, Any]]:
    if not principal.has_scope("read"):
        raise ForbiddenError(code="scope_denied", message="Principal lacks read scope for MCP resources")

    await check_and_record_api_key_usage(session, principal)
    bins = await resolve_principal_bins(session, principal)
    if not bins:
        return []

    bin_by_id = {b.id: b for b in bins}
    items = list(
        await session.scalars(
            select(Item)
            .where(Item.bin_id.in_(list(bin_by_id.keys())), Item.deleted_at.is_(None))
            .order_by(Item.updated_at.desc(), Item.id.desc())
            .limit(limit)
        )
    )
    _record_mcp_audit(
        session,
        principal=principal,
        tool_name="resources/list",
        bin_count=len(bins),
        action="mcp.resources_list",
    )
    if principal.workspace_id is not None:
        await session.commit()

    return [
        {
            "uri": f"atlas://bins/{item.bin_id}/docs/{item.id}",
            "name": item.source_name,
            "description": f"Bin: {bin_by_id[item.bin_id].title} (v{item.current_version or 1})",
            "mimeType": "text/markdown",
        }
        for item in items
        if item.bin_id in bin_by_id
    ]


async def read_mcp_resource(
    session: AsyncSession,
    *,
    principal: Principal,
    uri: str,
) -> dict[str, Any]:
    if not principal.has_scope("read"):
        raise ForbiddenError(code="scope_denied", message="Principal lacks read scope for MCP resources")

    match = _RESOURCE_URI_RE.match((uri or "").strip())
    if not match:
        raise BadRequestError(
            code="invalid_mcp_argument",
            message="Invalid resource URI. Expected 'atlas://bins/{bin_id}/docs/{item_id}'.",
        )
    try:
        bin_id = UUID(match.group("bin_id"))
        item_id = UUID(match.group("item_id"))
    except ValueError as exc:
        raise BadRequestError(code="invalid_mcp_argument", message="Invalid UUID in resource URI") from exc

    await check_and_record_api_key_usage(session, principal)
    authorized_bins = await resolve_principal_bins(session, principal, requested_bin_ids=[bin_id])
    if not authorized_bins:
        raise ForbiddenError(message="Requested resource bin is outside your authorized scope")
    target_bin = authorized_bins[0]

    preview = await get_document_preview(session, bin_id=bin_id, item_id=item_id)
    _record_mcp_audit(
        session,
        principal=principal,
        tool_name="resources/read",
        bin_count=1,
        action="mcp.resources_read",
        bin_id=str(bin_id),
        item_id=str(item_id),
    )
    if principal.workspace_id is not None:
        await session.commit()

    updated_at = preview.get("updated_at") or preview.get("created_at")
    updated_iso = (
        updated_at.isoformat() if updated_at is not None and hasattr(updated_at, "isoformat") else str(updated_at or "")
    )
    source_name = str(preview.get("name") or "")
    version = int(preview.get("version") or 1)
    chunks = preview.get("chunks") or []
    body_text = "\n\n".join(str(chunk.get("text") or "") for chunk in chunks if chunk.get("text"))
    header = (
        f"# {source_name}\n"
        f"- Bin: {target_bin.title} ({bin_id})\n"
        f"- Version: v{version}\n"
        f"- Updated: {updated_iso}\n\n"
    )
    return {
        "contents": [
            {
                "uri": f"atlas://bins/{bin_id}/docs/{item_id}",
                "mimeType": "text/markdown",
                "text": header + body_text,
                "_meta": {
                    "bin_id": str(bin_id),
                    "bin_title": target_bin.title,
                    "item_id": str(item_id),
                    "source_name": source_name,
                    "version": version,
                    "updated_at": updated_iso,
                },
            }
        ]
    }


async def execute_mcp_tool(
    session: AsyncSession,
    *,
    principal: Principal,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    runtime_factory: Callable[[], GraphRuntime] | None = None,
) -> dict[str, Any]:
    args = arguments or {}

    if tool_name in {"list_bins", "search_bins", "ask_bins", "get_document"}:
        if not principal.has_scope("read"):
            raise ForbiddenError(code="scope_denied", message="Principal lacks 'read' scope for MCP tools")
    elif tool_name in {"ingest_text", "append_document"}:
        if not principal.has_scope("write"):
            raise ForbiddenError(code="scope_denied", message="Principal lacks 'write' scope for mutating MCP tools")
    elif tool_name in {"list_agents", "delegate_to_agent"}:
        if not principal.has_scope("a2a:delegate"):
            raise ForbiddenError(
                code="scope_denied",
                message="Principal lacks 'a2a:delegate' scope for A2A peer delegation tools",
            )
    else:
        raise BadRequestError(code="unknown_mcp_tool", message=f"Unknown MCP tool: {tool_name}")

    await check_and_record_api_key_usage(session, principal)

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

        estimated_cost = float(result.get("estimated_cost_usd") or 0.0)
        if estimated_cost > 0:
            await check_and_record_api_key_usage(
                session,
                principal,
                increment_request=False,
                estimated_cost_usd=estimated_cost,
            )

        encoded = jsonable_encoder(result)
        citations = encoded.get("citations") or []
        return {
            "answer": encoded.get("answer", ""),
            "retrieval_mode": encoded.get("retrieval_mode", "grounded"),
            "grounded": bool(encoded.get("grounded", bool(citations))),
            "abstained": bool(encoded.get("abstained", False)),
            "verification_mode": encoded.get("verification_mode") or verification_mode or "balanced",
            "confidence": float(encoded.get("confidence", 0.0)),
            "citations": citations,
            "bin_ids_used": encoded.get("bin_ids_used") or [str(b.id) for b in selected_bins],
            "error": encoded.get("error"),
        }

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

    if tool_name == "ingest_text":
        bin_id = _parse_uuid(args.get("bin_id"), field_name="bin_id")
        text = str(args.get("text") or "").strip()
        if not text:
            raise BadRequestError(code="invalid_mcp_argument", message="'text' is required and must not be empty")
        if len(text.encode("utf-8")) > 512_000:
            raise BadRequestError(code="invalid_mcp_argument", message="'text' exceeds 512 KB limit")
        raw_name = args.get("source_name")
        source_name = str(raw_name).strip() if raw_name and str(raw_name).strip() else f"note-{uuid4().hex[:8]}.md"
        if len(source_name) > 255:
            raise BadRequestError(code="invalid_mcp_argument", message="'source_name' must be 255 characters or fewer")

        target_bin = await resolve_principal_bin_write_access(session, principal, bin_id=bin_id)
        actor_user = User(id=principal.user_id, clerk_user_id=principal.actor_label or str(principal.user_id))
        queued = await queue_text_ingestion(
            session,
            user=actor_user,
            bin_record=target_bin,
            text=text,
            source_name=source_name,
        )
        if not await dispatch_ingestion_job(queued.job.id):
            await schedule_ingestion_worker()
        _record_mcp_audit(
            session,
            principal=principal,
            tool_name=tool_name,
            bin_count=1,
            action="mcp.ingest_text",
            bin_id=str(bin_id),
            item_id=str(queued.item.id),
            source_name=queued.item.source_name,
        )
        if principal.workspace_id is not None:
            await session.commit()
        return {
            "item_id": str(queued.item.id),
            "job_id": str(queued.job.id),
            "status": queued.job.status.value if hasattr(queued.job.status, "value") else str(queued.job.status),
            "bin_id": str(bin_id),
            "source_name": queued.item.source_name,
            "version": queued.item.current_version or 1,
        }

    if tool_name == "append_document":
        bin_id = _parse_uuid(args.get("bin_id"), field_name="bin_id")
        item_id = _parse_uuid(args.get("item_id"), field_name="item_id")
        text = str(args.get("text") or "").strip()
        if not text:
            raise BadRequestError(code="invalid_mcp_argument", message="'text' is required and must not be empty")
        raw_mode = str(args.get("mode") or "append").strip().lower()
        if raw_mode not in {"append", "replace"}:
            raise BadRequestError(code="invalid_mcp_argument", message="'mode' must be 'append' or 'replace'")
        mode: Literal["append", "replace"] = raw_mode  # type: ignore[assignment]
        change_note = str(args.get("change_note")).strip() if args.get("change_note") else None

        await resolve_principal_bin_write_access(session, principal, bin_id=bin_id)
        queued = await update_document_text_version(
            session,
            user_id=principal.user_id,
            bin_id=bin_id,
            item_id=item_id,
            text=text,
            mode=mode,
            change_note=change_note,
        )
        if not await dispatch_ingestion_job(queued.job.id):
            await schedule_ingestion_worker()
        _record_mcp_audit(
            session,
            principal=principal,
            tool_name=tool_name,
            bin_count=1,
            action="mcp.append_document",
            bin_id=str(bin_id),
            item_id=str(item_id),
            version=queued.item.current_version or 1,
            mode=mode,
        )
        if principal.workspace_id is not None:
            await session.commit()
        return {
            "item_id": str(queued.item.id),
            "job_id": str(queued.job.id),
            "status": queued.job.status.value if hasattr(queued.job.status, "value") else str(queued.job.status),
            "bin_id": str(bin_id),
            "version": queued.item.current_version or 1,
            "mode": mode,
            "change_note": queued.item.change_note,
        }

    if tool_name == "list_agents":
        include_disabled = bool(args.get("include_disabled", False))
        if principal.workspace_id is not None:
            member = await require_workspace_member(session, principal.workspace_id, principal.user_id)
            if member.role == "viewer":
                raise ForbiddenError(message="Workspace viewers cannot list or delegate to external A2A agents")
            stmt = select(A2APeer).where(A2APeer.workspace_id == principal.workspace_id)
        else:
            stmt = select(A2APeer).where(
                A2APeer.workspace_id.is_(None),
                A2APeer.created_by == principal.user_id,
            )
        if not include_disabled:
            stmt = stmt.where(A2APeer.enabled.is_(True))
        peers = list(await session.scalars(stmt.order_by(A2APeer.created_at.desc()).limit(100)))
        _record_mcp_audit(
            session,
            principal=principal,
            tool_name=tool_name,
            bin_count=0,
            action="mcp.list_agents",
            peer_count=len(peers),
        )
        if principal.workspace_id is not None:
            await session.commit()
        return {
            "agents": [
                {
                    "id": str(peer.id),
                    "name": peer.name,
                    "enabled": peer.enabled,
                    "require_approval": peer.require_approval,
                    "capabilities": dict(peer.capabilities_json or {}),
                    "skills": list(peer.skills_json or []),
                }
                for peer in peers
            ]
        }

    if tool_name == "delegate_to_agent":
        peer_id = _parse_uuid(args.get("peer_id"), field_name="peer_id")
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            raise BadRequestError(code="invalid_mcp_argument", message="'prompt' is required and must not be empty")
        if len(prompt) > 8000:
            raise BadRequestError(code="invalid_mcp_argument", message="'prompt' must be 8000 characters or fewer")
        approved = bool(args.get("approved", False))

        peer = await load_accessible_peer_for_chat(
            session,
            peer_id=peer_id,
            user_id=principal.user_id,
            workspace_id=principal.workspace_id,
        )
        if peer.require_approval and (principal.kind == "api_key" or not approved):
            reason = "autonomous_approval_blocked" if principal.kind == "api_key" else "approval_required"
            _record_mcp_audit(
                session,
                principal=principal,
                tool_name=tool_name,
                bin_count=0,
                action="mcp.delegate_to_agent_blocked",
                peer_id=str(peer.id),
                peer_name=peer.name,
                reason=reason,
            )
            if principal.workspace_id is not None:
                await session.commit()
            error_msg = (
                f"A2A peer '{peer.name}' requires human approval and cannot be delegated autonomously via an API key. "
                "Disable require_approval on this peer for autonomous MCP delegation, or delegate interactively in Chat."
                if principal.kind == "api_key"
                else f"Delegation to A2A peer '{peer.name}' requires explicit approval (pass approved=true)."
            )
            return {
                "peer_id": str(peer.id),
                "peer_name": peer.name,
                "status": "approval_required",
                "code": "approval_required",
                "require_approval": True,
                "error": error_msg,
            }

        outcome = await execute_chat_peer_delegation(
            session,
            peer=peer,
            user_id=principal.user_id,
            workspace_id=principal.workspace_id,
            prompt=prompt,
            source="mcp",
            record_audit=False,
        )
        _record_mcp_audit(
            session,
            principal=principal,
            tool_name=tool_name,
            bin_count=0,
            action="mcp.delegate_to_agent",
            peer_id=str(peer.id),
            peer_name=peer.name,
            status=outcome.status,
        )
        if principal.workspace_id is not None:
            await session.commit()
        return {
            "peer_id": str(outcome.peer_id),
            "peer_name": outcome.peer_name,
            "status": outcome.status,
            "text": outcome.text,
            "summary": outcome.summary,
            "error": outcome.error_message,
        }

    raise BadRequestError(code="unknown_mcp_tool", message=f"Unknown MCP tool: {tool_name}")
