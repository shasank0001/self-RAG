from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, AsyncIterator
from urllib.parse import urlparse
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal, get_current_principal, resolve_principal_from_bearer
from app.core.config import get_settings
from app.core.errors import AppError, UnauthorizedError
from app.db.session import SessionLocal, get_db_session
from app.mcp.tools import (
    MCP_PROMPT_DEFINITIONS,
    MCP_RESOURCE_TEMPLATES,
    execute_mcp_tool,
    get_mcp_prompt,
    get_mcp_tools_for_principal,
    list_mcp_resources,
    read_mcp_resource,
)

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_SERVER_INFO = {
    "name": "self-rag-knowledge-os",
    "version": "1.1.0",
}

_MAX_MCP_SESSIONS = 2048
_MCP_SESSION_TTL_SECONDS = 3600.0


@dataclass(slots=True)
class _McpSessionState:
    session_id: str
    user_id: UUID
    workspace_id: UUID | None
    api_key_id: UUID | None
    created_at: float
    last_seen_at: float
    closed: bool = False
    queue: asyncio.Queue[dict[str, Any] | None] = field(default_factory=lambda: asyncio.Queue(maxsize=64))


_MCP_SESSIONS: OrderedDict[str, _McpSessionState] = OrderedDict()

router = APIRouter(prefix="/mcp", tags=["mcp"])


def _close_mcp_session_state(state: _McpSessionState) -> None:
    """Close an MCP session and guarantee delivery of the None sentinel to any active SSE listener."""
    state.closed = True
    if state.queue.full():
        try:
            state.queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        state.queue.put_nowait(None)
    except asyncio.QueueFull:
        logger.debug("MCP session %s queue remained full while delivering close sentinel", state.session_id)


def _evict_expired_sessions(now: float) -> None:
    expired = [
        sid
        for sid, state in _MCP_SESSIONS.items()
        if (now - state.last_seen_at) > _MCP_SESSION_TTL_SECONDS
    ]
    for sid in expired:
        state = _MCP_SESSIONS.pop(sid, None)
        if state is not None:
            _close_mcp_session_state(state)


def _create_mcp_session(principal: Principal) -> _McpSessionState:
    now = time.monotonic()
    _evict_expired_sessions(now)
    while len(_MCP_SESSIONS) >= _MAX_MCP_SESSIONS:
        _, oldest = _MCP_SESSIONS.popitem(last=False)
        _close_mcp_session_state(oldest)
    session_id = uuid4().hex
    state = _McpSessionState(
        session_id=session_id,
        user_id=principal.user_id,
        workspace_id=principal.workspace_id,
        api_key_id=principal.api_key_id,
        created_at=now,
        last_seen_at=now,
    )
    _MCP_SESSIONS[session_id] = state
    return state


def _validate_mcp_session(
    mcp_session_id: str,
    principal: Principal,
) -> tuple[_McpSessionState | None, JSONResponse | None]:
    now = time.monotonic()
    _evict_expired_sessions(now)
    state = _MCP_SESSIONS.get(mcp_session_id)
    if state is None or state.closed:
        return None, _jsonrpc_error(
            None,
            code=-32001,
            message="MCP session not found or expired. Re-run 'initialize'.",
            http_status=status.HTTP_404_NOT_FOUND,
        )
    if (
        state.user_id != principal.user_id
        or state.workspace_id != principal.workspace_id
        or state.api_key_id != principal.api_key_id
    ):
        return None, _jsonrpc_error(
            None,
            code=-32001,
            message="MCP session does not belong to the authenticated principal.",
            http_status=status.HTTP_401_UNAUTHORIZED,
        )
    state.last_seen_at = now
    _MCP_SESSIONS.move_to_end(mcp_session_id)
    return state, None


def _jsonrpc_result(req_id: Any, result: dict[str, Any], *, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": req_id, "result": jsonable_encoder(result)},
        headers=headers,
    )


def _jsonrpc_error(
    req_id: Any,
    *,
    code: int,
    message: str,
    http_status: int = status.HTTP_200_OK,
) -> JSONResponse:
    return JSONResponse(
        status_code=http_status,
        content={
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        },
    )


def _is_allowed_mcp_origin(origin: str | None) -> bool:
    """Validate Origin header per MCP Streamable HTTP spec against DNS rebinding."""
    if not origin:
        return True
    parsed = urlparse(origin.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    normalized = f"{parsed.scheme}://{parsed.netloc}".lower()
    if parsed.hostname.lower() in {"localhost", "127.0.0.1"}:
        return True
    settings = get_settings()
    allowed: set[str] = set()
    api_parsed = urlparse(settings.api_base_url or "")
    if api_parsed.scheme and api_parsed.netloc:
        allowed.add(f"{api_parsed.scheme}://{api_parsed.netloc}".lower())
    for raw in (settings.cors_allowed_origins or "").split(","):
        candidate = raw.strip().rstrip("/").lower()
        if candidate:
            allowed.add(candidate)
    return normalized in allowed


async def _resolve_short_lived_principal(
    request: Request,
    workspace_id_header: UUID | None,
) -> Principal:
    """Authenticate principal using a short-lived DB session so SSE streams never pin a pooled connection."""
    override = request.app.dependency_overrides.get(get_current_principal)
    if override is not None:
        resolved = override()
        return await resolved if asyncio.iscoroutine(resolved) else resolved

    auth_header = (request.headers.get("authorization") or "").strip()
    if not auth_header.lower().startswith("bearer "):
        raise UnauthorizedError(message="Missing bearer token or API key")
    token = auth_header[7:].strip()
    if not token:
        raise UnauthorizedError(message="Missing bearer token or API key")

    async with SessionLocal() as short_session:
        return await resolve_principal_from_bearer(
            short_session,
            raw_token=token,
            workspace_id_header=workspace_id_header,
        )


@router.get("")
async def mcp_get_sse_stream(
    request: Request,
    mcp_session_id: str | None = Header(default=None, alias="Mcp-Session-Id"),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
    max_heartbeats: int | None = Query(default=None, ge=0, le=100, include_in_schema=False),
) -> Response:
    if not _is_allowed_mcp_origin(request.headers.get("origin")):
        return _jsonrpc_error(None, code=-32000, message="Forbidden: invalid Origin header", http_status=403)

    principal = await _resolve_short_lived_principal(request, workspace_id)

    accept_header = (request.headers.get("accept") or "").lower()
    if "text/event-stream" not in accept_header:
        return Response(
            status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
            headers={"Allow": "GET, POST, DELETE"},
        )

    session_state: _McpSessionState | None = None
    if mcp_session_id is not None:
        session_state, error_response = _validate_mcp_session(mcp_session_id, principal)
        if error_response is not None:
            return error_response

    async def event_stream() -> AsyncIterator[str]:
        yield ": mcp-sse-connected\n\n"
        beats = 0
        while True:
            if await request.is_disconnected():
                break
            if session_state is not None and session_state.closed:
                break
            if max_heartbeats is not None and beats >= max_heartbeats:
                break
            if session_state is not None:
                try:
                    item = await asyncio.wait_for(session_state.queue.get(), timeout=15.0)
                    if item is None:
                        break
                    yield f"event: message\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                    continue
                except TimeoutError:
                    beats += 1
                    yield ": keepalive\n\n"
            else:
                await asyncio.sleep(15.0)
                beats += 1
                yield ": keepalive\n\n"

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    if session_state is not None:
        headers["Mcp-Session-Id"] = session_state.session_id
    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def mcp_delete_session(
    request: Request,
    principal: Principal = Depends(get_current_principal),
    mcp_session_id: str | None = Header(default=None, alias="Mcp-Session-Id"),
) -> Response:
    if not _is_allowed_mcp_origin(request.headers.get("origin")):
        return _jsonrpc_error(None, code=-32000, message="Forbidden: invalid Origin header", http_status=403)
    if mcp_session_id is not None:
        state, error_response = _validate_mcp_session(mcp_session_id, principal)
        if error_response is not None:
            return error_response
        if state is not None:
            _MCP_SESSIONS.pop(mcp_session_id, None)
            _close_mcp_session_state(state)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("")
async def mcp_endpoint(
    request: Request,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_db_session),
    mcp_session_id: str | None = Header(default=None, alias="Mcp-Session-Id"),
) -> Response:
    if not _is_allowed_mcp_origin(request.headers.get("origin")):
        return _jsonrpc_error(None, code=-32000, message="Forbidden: invalid Origin header", http_status=403)

    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return _jsonrpc_error(None, code=-32700, message="Parse error: invalid JSON payload", http_status=400)

    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return _jsonrpc_error(None, code=-32600, message="Invalid Request: expected JSON-RPC 2.0 object", http_status=400)

    method = body.get("method")
    is_notification = "id" not in body
    req_id = body.get("id")
    raw_params = body.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        if is_notification:
            return Response(status_code=status.HTTP_202_ACCEPTED)
        return _jsonrpc_error(req_id, code=-32602, message="Invalid params: expected JSON object")
    params: dict[str, Any] = raw_params or {}

    if not isinstance(method, str):
        return _jsonrpc_error(req_id, code=-32600, message="Invalid Request: missing method", http_status=400)

    if method != "initialize" and mcp_session_id is not None:
        _, session_error = _validate_mcp_session(mcp_session_id, principal)
        if session_error is not None:
            return session_error

    # JSON-RPC 2.0 notifications omit "id" and must not receive a JSON-RPC response body.
    if is_notification:
        return Response(status_code=status.HTTP_202_ACCEPTED)

    if method == "initialize":
        created = _create_mcp_session(principal)
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": MCP_SERVER_INFO,
            },
            headers={"Mcp-Session-Id": created.session_id},
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": get_mcp_tools_for_principal(principal)})

    if method == "resources/templates/list":
        return _jsonrpc_result(req_id, {"resourceTemplates": MCP_RESOURCE_TEMPLATES})

    if method == "resources/list":
        try:
            resources = await list_mcp_resources(session, principal=principal)
            return _jsonrpc_result(req_id, {"resources": resources})
        except AppError as exc:
            if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
                return _jsonrpc_error(req_id, code=-32029, message=exc.message, http_status=429)
            return _jsonrpc_error(req_id, code=-32000, message=exc.message)

    if method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            return _jsonrpc_error(req_id, code=-32602, message="Invalid params: resource 'uri' is required")
        try:
            result = await read_mcp_resource(session, principal=principal, uri=uri)
            return _jsonrpc_result(req_id, result)
        except AppError as exc:
            if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
                return _jsonrpc_error(req_id, code=-32029, message=exc.message, http_status=429)
            if exc.code == "invalid_mcp_argument":
                return _jsonrpc_error(req_id, code=-32602, message=exc.message)
            return _jsonrpc_error(req_id, code=-32000, message=exc.message)

    if method == "prompts/list":
        return _jsonrpc_result(req_id, {"prompts": MCP_PROMPT_DEFINITIONS})

    if method == "prompts/get":
        prompt_name = params.get("name")
        prompt_args = params.get("arguments")
        if not isinstance(prompt_name, str) or not prompt_name.strip():
            return _jsonrpc_error(req_id, code=-32602, message="Invalid params: prompt 'name' is required")
        if prompt_args is not None and not isinstance(prompt_args, dict):
            return _jsonrpc_error(req_id, code=-32602, message="Invalid params: 'arguments' must be an object")
        try:
            return _jsonrpc_result(req_id, get_mcp_prompt(prompt_name.strip(), prompt_args or {}))
        except AppError as exc:
            return _jsonrpc_error(req_id, code=-32602, message=exc.message)

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return _jsonrpc_error(req_id, code=-32602, message="Invalid params: tool 'name' is required")
        if arguments is not None and not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, code=-32602, message="Invalid params: 'arguments' must be an object")

        try:
            result = await execute_mcp_tool(
                session,
                principal=principal,
                tool_name=tool_name.strip(),
                arguments=arguments or {},
            )
            encoded = jsonable_encoder(result)
            has_tool_error = isinstance(encoded, dict) and bool(encoded.get("error"))
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(encoded, ensure_ascii=False)}],
                    "structuredContent": encoded,
                    "isError": has_tool_error,
                },
            )
        except AppError as exc:
            if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
                return _jsonrpc_error(req_id, code=-32029, message=exc.message, http_status=429)
            if exc.code in {"unknown_mcp_tool", "invalid_mcp_argument"}:
                return _jsonrpc_error(req_id, code=-32602, message=exc.message)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": exc.message}],
                    "isError": True,
                },
            )
        except Exception:  # noqa: BLE001
            logger.exception("MCP tool '%s' execution failed", tool_name)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": "Internal server error executing MCP tool."}],
                    "isError": True,
                },
            )

    return _jsonrpc_error(req_id, code=-32601, message=f"Method not found: {method}")
