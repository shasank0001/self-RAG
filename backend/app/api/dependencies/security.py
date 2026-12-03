from __future__ import annotations

import re

from typing import Any

from fastapi import HTTPException, Request, status
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Scope, Receive, Send

from app.core.config import Settings, get_settings


def enforce_request_size_limit(request: Request, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    limit = max(settings.request_body_limit_bytes, 1)
    content_length = request.headers.get("content-length")
    if content_length is None:
        return

    try:
        size = int(content_length)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": {"code": "invalid_content_length", "message": "Invalid Content-Length header"}},
        ) from exc

    if size > limit:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={
                "error": {
                    "code": "request_too_large",
                    "message": "Request body exceeds configured limit",
                    "details": {"limit_bytes": limit},
                }
            },
        )


def guard_text_payload(*, text: str, field_name: str, max_chars: int = 12000) -> None:
    if len(text) > max_chars:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={
                "error": {
                    "code": "text_too_large",
                    "message": f"Field '{field_name}' exceeds max length",
                    "details": {"field": field_name, "max_chars": max_chars},
                }
            },
        )


def _body_limit(scope: Scope, settings: Settings) -> int:
    path = scope.get("path", "")
    if scope.get("method") == "POST" and (
        re.fullmatch(r"/api/v1/bins/[^/]+/items/upload", path)
        or re.fullmatch(r"/api/v1/bins/[^/]+/documents/[^/]+/replace", path)
    ):
        return max(settings.upload_max_mb, 1) * 1024 * 1024 + 64 * 1024
    return max(settings.request_body_limit_bytes, 1)


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, settings: Settings | None = None) -> None:
        self.app = app
        self.settings = settings or get_settings()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = _body_limit(scope, self.settings)
        request = Request(scope)
        content_length = request.headers.get("content-length")
        try:
            size = int(content_length) if content_length else 0
            if size < 0:
                raise ValueError
        except ValueError:
            await JSONResponse(status_code=400, content={"error": {"code": "invalid_content_length", "message": "Invalid Content-Length header"}})(scope, receive, send)
            return

        async def reject() -> None:
            await JSONResponse(status_code=413, content={"error": {"code": "request_too_large", "message": "Request body exceeds configured limit", "details": {"limit_bytes": limit}}})(scope, receive, send)

        if size > limit:
            await reject()
            return
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > limit:
                await reject()
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        delivered = False

        async def replay() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def dependency_guard_payload(request: Request) -> dict[str, Any]:
    enforce_request_size_limit(request)
    return {}
