from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal, get_current_principal
from app.core.config import get_settings
from app.core.errors import AppError
from app.db.session import get_db_session
from app.mcp.tools import MCP_TOOL_DEFINITIONS, execute_mcp_tool

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_SERVER_INFO = {
    "name": "self-rag-knowledge-os",
    "version": "1.0.0",
}

router = APIRouter(prefix="/mcp", tags=["mcp"])


def _jsonrpc_result(req_id: Any, result: dict[str, Any], *, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": req_id, "result": result},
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


@router.get("")
async def mcp_get_not_supported() -> Response:
    return Response(
        status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
        headers={"Allow": "POST, DELETE"},
    )


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def mcp_delete_session(
    _principal: Principal = Depends(get_current_principal),
) -> Response:
    return Response(status_code=status.HTTP_204_NO_CONTENT)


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

    # JSON-RPC 2.0 notifications omit "id" and must not receive a JSON-RPC response body.
    if is_notification:
        return Response(status_code=status.HTTP_202_ACCEPTED)

    if method == "initialize":
        session_header = mcp_session_id or uuid4().hex
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": MCP_SERVER_INFO,
            },
            headers={"Mcp-Session-Id": session_header},
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": MCP_TOOL_DEFINITIONS})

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
