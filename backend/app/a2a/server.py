from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import logging
from datetime import UTC, datetime
from typing import Any, AsyncIterator
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import (
    Principal,
    check_and_record_api_key_usage,
    get_current_principal,
    resolve_principal_bins,
    resolve_principal_from_bearer,
)
from app.core.config import get_settings
from app.core.errors import AppError, BadRequestError, ForbiddenError, UnauthorizedError
from app.db.session import get_db_session
from app.mcp.tools import _to_selected_bins
from app.models.a2a import A2ATask
from app.models.bin import Bin
from app.pipeline.graph import build_graph_runtime, invoke_knowledge_search, stream_self_rag_graph
from app.pipeline.state import GraphState, VerificationMode
from app.pipeline.utils import compute_grounding_contract
from app.router.llm_router import ProviderMessage
from app.services.authorization import list_accessible_bin_ids
from app.services.retrieval.filters import RetrievalFilters
from app.services.workspaces import audit

logger = logging.getLogger(__name__)

router = APIRouter(tags=["a2a"])

# Track live in-flight A2A task coroutines so `tasks/cancel` cancels execution immediately
# and prevents race conditions where a finished coroutine overwrites `canceled` -> `completed`.
_ACTIVE_A2A_TASKS: dict[UUID, asyncio.Task[Any]] = {}
_CANCELED_A2A_TASKS: OrderedDict[UUID, None] = OrderedDict()
_MAX_CANCELED_TOMBSTONES = 4096
_CONTEXT_HISTORY_TURNS = 4


def _mark_task_canceled(task_id: UUID) -> bool:
    while len(_CANCELED_A2A_TASKS) >= _MAX_CANCELED_TOMBSTONES:
        _CANCELED_A2A_TASKS.popitem(last=False)
    _CANCELED_A2A_TASKS[task_id] = None
    _CANCELED_A2A_TASKS.move_to_end(task_id)
    active = _ACTIVE_A2A_TASKS.get(task_id)
    if active is not None and not active.done():
        active.cancel()
        return True
    return False


async def _is_task_canceled(session: AsyncSession, task_id: UUID) -> bool:
    if task_id in _CANCELED_A2A_TASKS:
        return True
    if hasattr(session, "scalar"):
        state = await session.scalar(select(A2ATask.state).where(A2ATask.id == task_id))
        if isinstance(state, str) and state == "canceled":
            return True
    return False


async def _persist_a2a_terminal_state(
    session: AsyncSession,
    task: A2ATask,
    *,
    desired_state: str,
    result_json: dict[str, Any] | None = None,
    error_message: str | None = None,
) -> str:
    """Atomically persist terminal task state without overwriting a concurrent `canceled` status."""
    if desired_state == "canceled" or await _is_task_canceled(session, task.id):
        task.state = "canceled"
        return "canceled"

    if isinstance(session, AsyncSession):
        update_values: dict[str, Any] = {"state": desired_state}
        if result_json is not None:
            update_values["result_json"] = result_json
        if error_message is not None:
            update_values["error_message"] = error_message
        res = await session.execute(
            update(A2ATask)
            .where(A2ATask.id == task.id, A2ATask.state != "canceled")
            .values(**update_values)
        )
        if getattr(res, "rowcount", 1) == 0:
            task.state = "canceled"
            return "canceled"

    task.state = desired_state
    if result_json is not None:
        task.result_json = result_json
    if error_message is not None:
        task.error_message = error_message
    return desired_state


async def _load_context_history(
    session: AsyncSession,
    *,
    principal: Principal,
    context_id: str,
    limit: int = _CONTEXT_HISTORY_TURNS,
) -> list[ProviderMessage]:
    if not hasattr(session, "scalars"):
        return []
    ws_clause = (
        A2ATask.workspace_id == principal.workspace_id
        if principal.workspace_id is not None
        else A2ATask.workspace_id.is_(None)
    )
    rows = list(
        await session.scalars(
            select(A2ATask)
            .where(
                A2ATask.user_id == principal.user_id,
                ws_clause,
                A2ATask.context_id == context_id,
                A2ATask.state == "completed",
            )
            .order_by(A2ATask.created_at.desc(), A2ATask.id.desc())
            .limit(limit * 2)
        )
    )
    if not rows:
        return []

    # Collect all referenced bin UUIDs across candidate turns and verify live RBAC + API key scope
    # so a bin-scoped key or revoked user can never pull prior answers from inaccessible bins.
    referenced_bins: set[UUID] = set()
    parsed_task_bins: dict[UUID, list[UUID]] = {}
    for prior in rows:
        raw_bins = (prior.result_json or {}).get("bin_ids_used") or []
        task_bins: list[UUID] = []
        valid_ids = True
        for raw_bid in raw_bins:
            try:
                task_bins.append(UUID(str(raw_bid)))
            except (ValueError, TypeError):
                valid_ids = False
                break
        if not valid_ids:
            parsed_task_bins[prior.id] = []
            continue
        parsed_task_bins[prior.id] = task_bins
        referenced_bins.update(task_bins)

    accessible_bins: set[UUID] = set()
    if referenced_bins:
        accessible_bins = await list_accessible_bin_ids(
            session,
            user_id=principal.user_id,
            bin_ids=referenced_bins,
            workspace_id=principal.workspace_id,
        )

    authorized_rows: list[A2ATask] = []
    for prior in rows:
        task_bins = parsed_task_bins.get(prior.id, [])
        if principal.allowed_bin_ids is not None and any(bid not in principal.allowed_bin_ids for bid in task_bins):
            continue
        if any(bid not in accessible_bins for bid in task_bins):
            continue
        authorized_rows.append(prior)
        if len(authorized_rows) >= limit:
            break

    history: list[ProviderMessage] = []
    for prior in reversed(authorized_rows):
        if prior.input_text:
            history.append(ProviderMessage(role="user", content=prior.input_text))
        answer = str((prior.result_json or {}).get("answer") or "").strip()
        if answer:
            history.append(ProviderMessage(role="assistant", content=answer))
    return history


def build_agent_card(accessible_bins: list[Bin] | None = None) -> dict[str, Any]:
    settings = get_settings()
    base = settings.api_base_url.rstrip("/")
    a2a_url = f"{base}/a2a"
    skills: list[dict[str, Any]] = [
        {
            "id": "knowledge_qa",
            "name": "Grounded Knowledge Q&A",
            "description": "Answer engineering and documentation questions grounded in authorized bins with source citations.",
            "tags": ["rag", "citations", "knowledge-base"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain", "application/json"],
        },
        {
            "id": "knowledge_search",
            "name": "Hybrid Knowledge Search",
            "description": "Search authorized bins using dense + BM25 hybrid retrieval and cross-reranking.",
            "tags": ["search", "hybrid", "pgvector"],
            "inputModes": ["text/plain"],
            "outputModes": ["application/json"],
        },
    ]
    if accessible_bins:
        for b in accessible_bins:
            skills.append(
                {
                    "id": f"bin:{b.id}",
                    "name": b.title,
                    "description": (b.description or f"Query grounded knowledge in bin '{b.title}'."),
                    "tags": ["bin", "rag", "grounded"],
                    "inputModes": ["text/plain"],
                    "outputModes": ["text/plain", "application/json"],
                }
            )
    return {
        "name": "Self-RAG Knowledge OS",
        "description": "Grounded, citation-backed engineering knowledge agent with hybrid search and bin-level RBAC.",
        "version": "1.1.0",
        "url": a2a_url,
        "supportedInterfaces": [
            {
                "url": a2a_url,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {
            "streaming": True,
            "pushNotifications": False,
            "stateTransitionHistory": False,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "securitySchemes": {
            "bearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "API Key (srk_...) or JWT",
            }
        },
        "security": [{"bearerAuth": []}],
        "skills": skills,
    }


@router.get("/.well-known/agent.json")
@router.get("/.well-known/agent-card.json")
async def get_agent_card(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> JSONResponse:
    auth_header = (request.headers.get("authorization") or "").strip()
    if not auth_header:
        return JSONResponse(content=build_agent_card())

    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise UnauthorizedError(code="invalid_auth_header", message="Expected Bearer authorization header")

    principal = await resolve_principal_from_bearer(
        session,
        raw_token=parts[1].strip(),
        workspace_id_header=workspace_id,
    )
    bins = await resolve_principal_bins(session, principal) if principal.has_scope("read") else []
    return JSONResponse(content=build_agent_card(accessible_bins=bins))


def _jsonrpc_ok(req_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse(content={"jsonrpc": "2.0", "id": req_id, "result": jsonable_encoder(result)})


def _jsonrpc_err(req_id: Any, *, code: int, message: str, http_status: int = status.HTTP_200_OK) -> JSONResponse:
    return JSONResponse(
        status_code=http_status,
        content={"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
    )


def _extract_message_text(params: dict[str, Any]) -> str:
    msg = params.get("message")
    if not isinstance(msg, dict):
        raise BadRequestError(code="invalid_a2a_params", message="Missing 'message' object in params.")
    parts = msg.get("parts")
    if not isinstance(parts, list) or not parts:
        raise BadRequestError(code="invalid_a2a_params", message="'message.parts' must be a non-empty list.")
    texts: list[str] = []
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            text = part["text"].strip()
            if text:
                texts.append(text)
    combined = "\n".join(texts).strip()
    if not combined:
        raise BadRequestError(code="invalid_a2a_params", message="Message contains no text parts.")
    return combined


def _extract_optional_verification_mode(metadata: dict[str, Any]) -> VerificationMode | None:
    raw = metadata.get("verification_mode")
    if raw is None:
        return None
    normalized = str(raw).strip().lower()
    if normalized not in {"fast", "balanced", "strict"}:
        raise BadRequestError(
            code="invalid_a2a_params",
            message="'metadata.verification_mode' must be one of: fast, balanced, strict.",
        )
    return normalized  # type: ignore[return-value]


def _extract_optional_bin_ids(metadata: dict[str, Any]) -> list[UUID] | None:
    raw = metadata.get("bin_ids")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise BadRequestError(code="invalid_a2a_params", message="'metadata.bin_ids' must be a list of UUIDs.")
    parsed: list[UUID] = []
    for entry in raw:
        try:
            parsed.append(UUID(str(entry)))
        except ValueError as exc:
            raise BadRequestError(code="invalid_a2a_params", message=f"Invalid bin UUID: {entry}") from exc
    return parsed


def _extract_optional_filters(metadata: dict[str, Any]) -> RetrievalFilters | None:
    raw = metadata.get("retrieval_filters")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise BadRequestError(code="invalid_a2a_params", message="'metadata.retrieval_filters' must be an object.")
    try:
        parsed = RetrievalFilters.model_validate(raw)
    except ValidationError as exc:
        raise BadRequestError(code="invalid_a2a_params", message=f"Invalid retrieval_filters: {exc.errors()[0]['msg']}") from exc
    return None if parsed.is_empty() else parsed


def _format_a2a_task(task: A2ATask) -> dict[str, Any]:
    result = task.result_json or {}
    answer = str(result.get("answer") or "")
    citations = result.get("citations") or []
    artifacts: list[dict[str, Any]] = []
    if answer or citations:
        artifacts.append(
            {
                "artifactId": f"art-{task.id.hex[:12]}",
                "name": "knowledge_response",
                "parts": [
                    {"kind": "text", "text": answer},
                    {
                        "kind": "data",
                        "data": {
                            "retrieval_mode": result.get("retrieval_mode", "grounded"),
                            "grounded": result.get("grounded", False),
                            "abstained": result.get("abstained", False),
                            "verification_mode": result.get("verification_mode", "balanced"),
                            "confidence": result.get("confidence", 0.0),
                            "citations": citations,
                            "bin_ids_used": result.get("bin_ids_used", []),
                        },
                    },
                ],
            }
        )

    status_payload: dict[str, Any] = {
        "state": task.state,
        "timestamp": (task.updated_at or datetime.now(UTC)).isoformat(),
    }
    if task.error_message:
        status_payload["message"] = {
            "role": "agent",
            "parts": [{"kind": "text", "text": task.error_message}],
        }

    return {
        "id": str(task.id),
        "contextId": task.context_id,
        "status": status_payload,
        "artifacts": artifacts,
    }


async def _execute_a2a_message(
    session: AsyncSession,
    *,
    principal: Principal,
    params: dict[str, Any],
) -> A2ATask:
    if not principal.has_scope("read"):
        raise ForbiddenError(message="Principal lacks read scope for A2A tasks.")

    prompt = _extract_message_text(params)
    raw_metadata = params.get("metadata")
    metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
    requested_bin_ids = _extract_optional_bin_ids(metadata)
    filters = _extract_optional_filters(metadata)
    verification_mode = _extract_optional_verification_mode(metadata)
    explicit_context = params.get("contextId") or metadata.get("context_id")
    context_id = str(explicit_context or uuid4().hex)[:128]

    await check_and_record_api_key_usage(session, principal)
    bins = await resolve_principal_bins(session, principal, requested_bin_ids=requested_bin_ids)
    selected_bins = _to_selected_bins(bins)
    history = (
        await _load_context_history(session, principal=principal, context_id=context_id)
        if explicit_context
        else []
    )

    task = A2ATask(
        id=uuid4(),
        context_id=context_id,
        user_id=principal.user_id,
        workspace_id=principal.workspace_id,
        state="working",
        input_text=prompt,
        result_json={"bin_ids_used": [str(b.id) for b in bins]},
    )
    session.add(task)
    # Commit working state BEFORE long LLM/RAG execution so no DB transaction stays open
    # across network I/O and in-flight tasks are visible to tasks/get and tasks/cancel.
    await session.commit()

    estimated_cost = 0.0
    try:
        if not selected_bins:
            search_result: dict[str, Any] = {
                "answer": "No indexed knowledge bins are available in your authorized scope to answer this request.",
                "retrieval_mode": "grounded",
                "grounded": False,
                "abstained": True,
                "verification_mode": verification_mode or "balanced",
                "confidence": 0.0,
                "citations": [],
                "bin_ids_used": [],
                "error": None,
            }
        else:
            runtime = build_graph_runtime()
            invoke_kwargs: dict[str, Any] = {
                "runtime": runtime,
                "query": prompt,
                "selected_bins": selected_bins,
                "retrieval_filters": filters,
            }
            if verification_mode is not None:
                invoke_kwargs["verification_mode"] = verification_mode
            if history:
                invoke_kwargs["conversation_history"] = history

            exec_task = asyncio.create_task(invoke_knowledge_search(**invoke_kwargs))
            _ACTIVE_A2A_TASKS[task.id] = exec_task
            search_result = await exec_task
            estimated_cost = float(search_result.get("estimated_cost_usd") or 0.0)

        if await _is_task_canceled(session, task.id):
            await _persist_a2a_terminal_state(session, task, desired_state="canceled")
        elif search_result.get("error"):
            await _persist_a2a_terminal_state(
                session,
                task,
                desired_state="failed",
                result_json=jsonable_encoder(search_result),
                error_message=str(search_result["error"].get("message") or "Self-RAG execution failed."),
            )
        else:
            await _persist_a2a_terminal_state(
                session,
                task,
                desired_state="completed",
                result_json=jsonable_encoder(search_result),
            )
    except asyncio.CancelledError:
        task.state = "canceled"
    except AppError as exc:
        if await _is_task_canceled(session, task.id):
            task.state = "canceled"
        else:
            await _persist_a2a_terminal_state(
                session,
                task,
                desired_state="failed",
                error_message=exc.message,
            )
    except Exception:  # noqa: BLE001
        if await _is_task_canceled(session, task.id):
            task.state = "canceled"
        else:
            logger.exception("Unexpected error during inbound A2A execution")
            await _persist_a2a_terminal_state(
                session,
                task,
                desired_state="failed",
                error_message="Internal error executing A2A task.",
            )
    finally:
        _ACTIVE_A2A_TASKS.pop(task.id, None)
        _CANCELED_A2A_TASKS.pop(task.id, None)

    if principal.workspace_id is not None and task.state != "canceled":
        audit(
            session,
            principal.workspace_id,
            principal.user_id,
            "a2a.task_completed",
            "a2a_task",
            task.id,
            actor=principal.actor_label,
            state=task.state,
            bin_count=len(selected_bins),
        )
    await session.commit()
    if estimated_cost > 0:
        await check_and_record_api_key_usage(
            session,
            principal,
            increment_request=False,
            estimated_cost_usd=estimated_cost,
        )
    return task


@router.post("/a2a")
async def a2a_endpoint(
    request: Request,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return _jsonrpc_err(None, code=-32700, message="Parse error: invalid JSON", http_status=400)

    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return _jsonrpc_err(None, code=-32600, message="Invalid Request: expected JSON-RPC 2.0 object", http_status=400)

    method = body.get("method")
    req_id = body.get("id")
    raw_params = body.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return _jsonrpc_err(req_id, code=-32602, message="Invalid params: expected JSON object")
    params: dict[str, Any] = raw_params or {}

    if not isinstance(method, str):
        return _jsonrpc_err(req_id, code=-32600, message="Invalid Request: missing method", http_status=400)

    if method == "message/send":
        try:
            task = await _execute_a2a_message(session, principal=principal, params=params)
            return _jsonrpc_ok(req_id, _format_a2a_task(task))
        except AppError as exc:
            if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
                return _jsonrpc_err(req_id, code=-32029, message=exc.message, http_status=429)
            code = -32602 if exc.code == "invalid_a2a_params" else -32000
            return _jsonrpc_err(req_id, code=code, message=exc.message)

    if method == "message/stream":
        if not principal.has_scope("read"):
            return _jsonrpc_err(req_id, code=-32000, message="Principal lacks read scope for A2A tasks.")
        try:
            prompt = _extract_message_text(params)
            raw_metadata = params.get("metadata")
            metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
            requested_bin_ids = _extract_optional_bin_ids(metadata)
            filters = _extract_optional_filters(metadata)
            verification_mode = _extract_optional_verification_mode(metadata)
            explicit_context = params.get("contextId") or metadata.get("context_id")
            context_id = str(explicit_context or uuid4().hex)[:128]
            await check_and_record_api_key_usage(session, principal)
            bins = await resolve_principal_bins(session, principal, requested_bin_ids=requested_bin_ids)
            history = (
                await _load_context_history(session, principal=principal, context_id=context_id)
                if explicit_context
                else []
            )
        except AppError as exc:
            if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
                return _jsonrpc_err(req_id, code=-32029, message=exc.message, http_status=429)
            code = -32602 if exc.code == "invalid_a2a_params" else -32000
            return _jsonrpc_err(req_id, code=code, message=exc.message)

        selected_bins = _to_selected_bins(bins)
        task = A2ATask(
            id=uuid4(),
            context_id=context_id,
            user_id=principal.user_id,
            workspace_id=principal.workspace_id,
            state="working",
            input_text=prompt,
            result_json={"bin_ids_used": [str(b.id) for b in bins]},
        )
        session.add(task)
        await session.commit()

        async def event_stream() -> AsyncIterator[str]:
            task_id_str = str(task.id)
            current_task = asyncio.current_task()
            if current_task is not None:
                _ACTIVE_A2A_TASKS[task.id] = current_task

            working_evt = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "kind": "status-update",
                    "taskId": task_id_str,
                    "contextId": task.context_id,
                    "status": {"state": "working"},
                    "final": False,
                },
            }
            yield f"data: {json.dumps(working_evt)}\n\n"

            live_streamed_tokens = False
            estimated_cost = 0.0

            try:
                if not selected_bins:
                    search_result: dict[str, Any] = {
                        "answer": "No indexed knowledge bins are available in your authorized scope to answer this request.",
                        "retrieval_mode": "grounded",
                        "grounded": False,
                        "abstained": True,
                        "verification_mode": verification_mode or "balanced",
                        "confidence": 0.0,
                        "citations": [],
                        "bin_ids_used": [],
                        "error": None,
                    }
                else:
                    runtime = build_graph_runtime()
                    last_values: dict[str, Any] | None = None
                    stream_kwargs: dict[str, Any] = {
                        "runtime": runtime,
                        "user_query": prompt,
                        "selected_bins": selected_bins,
                    }
                    if filters is not None:
                        stream_kwargs["retrieval_filters"] = filters
                    if verification_mode is not None:
                        stream_kwargs["verification_mode"] = verification_mode
                    if history:
                        stream_kwargs["conversation_history"] = history

                    async for mode, data in stream_self_rag_graph(**stream_kwargs):
                        if task.id in _CANCELED_A2A_TASKS:
                            raise asyncio.CancelledError()
                        if mode == "values" and isinstance(data, dict):
                            last_values = data
                        elif mode == "custom" and isinstance(data, dict) and data.get("type") == "draft_reset":
                            live_streamed_tokens = False
                            reset_evt = {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {
                                    "kind": "artifact-update",
                                    "taskId": task_id_str,
                                    "contextId": task.context_id,
                                    "append": False,
                                    "artifact": {
                                        "artifactId": f"{task_id_str}-answer",
                                        "name": "knowledge_answer",
                                        "parts": [{"kind": "text", "text": ""}],
                                    },
                                },
                            }
                            yield f"data: {json.dumps(reset_evt)}\n\n"
                        elif mode == "custom" and isinstance(data, dict) and data.get("type") == "token" and data.get("text"):
                            live_streamed_tokens = True
                            delta_evt = {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {
                                    "kind": "artifact-update",
                                    "taskId": task_id_str,
                                    "contextId": task.context_id,
                                    "append": True,
                                    "artifact": {
                                        "artifactId": f"{task_id_str}-answer",
                                        "name": "knowledge_answer",
                                        "parts": [{"kind": "text", "text": str(data["text"])}],
                                    },
                                },
                            }
                            yield f"data: {json.dumps(delta_evt)}\n\n"

                    final_state = last_values or {}
                    raw_mode = final_state.get("retrieval_mode")
                    mode_str = (
                        raw_mode.value
                        if raw_mode is not None and hasattr(raw_mode, "value")
                        else str(raw_mode or "grounded")
                    )
                    try:
                        validated_state = GraphState.model_validate(final_state)
                        contract = compute_grounding_contract(validated_state)
                        estimated_cost = validated_state.total_estimated_cost_usd
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "Failed validating streamed A2A graph state for grounding contract; using conservative fallback",
                            exc_info=True,
                        )
                        eff_mode = str(final_state.get("verification_mode") or verification_mode or "balanced")
                        abstained_val = bool(final_state.get("abstained", False))
                        contract = {
                            "grounded": False,
                            "abstained": abstained_val,
                            "verification_mode": eff_mode,
                            "confidence": 0.0 if abstained_val else 0.35,
                            "citations": final_state.get("citations") or [],
                        }
                    search_result = {
                        "answer": str(final_state.get("final_answer") or ""),
                        "retrieval_mode": mode_str,
                        **contract,
                        "bin_ids_used": [str(b.id) for b in selected_bins],
                        "error": final_state.get("error"),
                    }

                if await _is_task_canceled(session, task.id):
                    await _persist_a2a_terminal_state(session, task, desired_state="canceled")
                elif search_result.get("error"):
                    await _persist_a2a_terminal_state(
                        session,
                        task,
                        desired_state="failed",
                        result_json=jsonable_encoder(search_result),
                        error_message=str(search_result["error"].get("message") or "Self-RAG execution failed."),
                    )
                else:
                    await _persist_a2a_terminal_state(
                        session,
                        task,
                        desired_state="completed",
                        result_json=jsonable_encoder(search_result),
                    )
            except asyncio.CancelledError:
                task.state = "canceled"
            except AppError as exc:
                if await _is_task_canceled(session, task.id):
                    task.state = "canceled"
                else:
                    await _persist_a2a_terminal_state(
                        session,
                        task,
                        desired_state="failed",
                        error_message=exc.message,
                    )
            except Exception:  # noqa: BLE001
                if await _is_task_canceled(session, task.id):
                    task.state = "canceled"
                else:
                    logger.exception("Unexpected error during streaming A2A execution")
                    await _persist_a2a_terminal_state(
                        session,
                        task,
                        desired_state="failed",
                        error_message="Internal error executing A2A task.",
                    )
            finally:
                _ACTIVE_A2A_TASKS.pop(task.id, None)
                _CANCELED_A2A_TASKS.pop(task.id, None)

            if principal.workspace_id is not None and task.state != "canceled":
                audit(
                    session,
                    principal.workspace_id,
                    principal.user_id,
                    "a2a.task_completed",
                    "a2a_task",
                    task.id,
                    actor=principal.actor_label,
                    state=task.state,
                    bin_count=len(selected_bins),
                )
            await session.commit()
            if estimated_cost > 0:
                await check_and_record_api_key_usage(
                    session,
                    principal,
                    increment_request=False,
                    estimated_cost_usd=estimated_cost,
                )

            formatted = jsonable_encoder(_format_a2a_task(task))
            if task.state != "canceled":
                for artifact in formatted.get("artifacts", []):
                    if live_streamed_tokens:
                        # Text answer was already streamed as token deltas; still emit structured data/citations.
                        data_parts = [p for p in artifact.get("parts", []) if isinstance(p, dict) and p.get("kind") != "text"]
                        if not data_parts:
                            continue
                        artifact = {**artifact, "parts": data_parts}
                    art_evt = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "kind": "artifact-update",
                            "taskId": formatted["id"],
                            "contextId": formatted["contextId"],
                            "artifact": artifact,
                        },
                    }
                    yield f"data: {json.dumps(art_evt)}\n\n"

            final_evt = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "kind": "status-update",
                    "taskId": formatted["id"],
                    "contextId": formatted["contextId"],
                    "status": formatted["status"],
                    "final": True,
                },
            }
            yield f"data: {json.dumps(final_evt)}\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    if method in {"tasks/get", "tasks/cancel"}:
        if not principal.has_scope("read"):
            return _jsonrpc_err(req_id, code=-32000, message="Principal lacks read scope for A2A tasks.")

        raw_task_id = params.get("id")
        try:
            task_id = UUID(str(raw_task_id))
        except (TypeError, ValueError):
            return _jsonrpc_err(req_id, code=-32602, message="Invalid params: valid task 'id' UUID is required.")

        existing_task = await session.scalar(
            select(A2ATask).where(
                A2ATask.id == task_id,
                A2ATask.user_id == principal.user_id,
                A2ATask.workspace_id == principal.workspace_id
                if principal.workspace_id is not None
                else A2ATask.workspace_id.is_(None),
            )
        )
        if existing_task is None:
            return _jsonrpc_err(req_id, code=-32001, message="Task not found.")
        task = existing_task

        # Enforce both API-key bin scope and live workspace/bin ACLs (including in-flight tasks).
        if principal.allowed_bin_ids is not None and task.result_json is None:
            return _jsonrpc_err(req_id, code=-32001, message="Task not found.")

        raw_bins_used = (task.result_json or {}).get("bin_ids_used") or []
        parsed_bin_ids: list[UUID] = []
        for used_id in raw_bins_used:
            try:
                parsed_bin_ids.append(UUID(str(used_id)))
            except ValueError:
                return _jsonrpc_err(req_id, code=-32001, message="Task not found.")

        if parsed_bin_ids:
            if principal.allowed_bin_ids is not None:
                for bid in parsed_bin_ids:
                    if bid not in principal.allowed_bin_ids:
                        return _jsonrpc_err(req_id, code=-32001, message="Task not found.")
            try:
                await resolve_principal_bins(session, principal, requested_bin_ids=parsed_bin_ids)
            except AppError:
                return _jsonrpc_err(req_id, code=-32001, message="Task not found.")

        if method == "tasks/cancel" and task.state not in {"completed", "failed", "canceled"}:
            _mark_task_canceled(task.id)
            task.state = "canceled"
            if principal.workspace_id is not None:
                audit(
                    session,
                    principal.workspace_id,
                    principal.user_id,
                    "a2a.task_canceled",
                    "a2a_task",
                    task.id,
                    actor=principal.actor_label,
                )
            await session.commit()

        return _jsonrpc_ok(req_id, _format_a2a_task(task))

    return _jsonrpc_err(req_id, code=-32601, message=f"Method not found: {method}")
