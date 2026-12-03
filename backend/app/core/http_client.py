from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

_REAL_ASYNC_CLIENT = httpx.AsyncClient
_shared_client: httpx.AsyncClient | None = None
_shared_client_loop: asyncio.AbstractEventLoop | None = None


class _TimeoutBoundClient:
    """Thin proxy around the shared pooled AsyncClient that applies per-call timeouts."""

    def __init__(self, client: httpx.AsyncClient, timeout: float) -> None:
        self._client = client
        self._timeout = timeout

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        kwargs.setdefault("timeout", self._timeout)
        return await self._client.get(url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        kwargs.setdefault("timeout", self._timeout)
        return await self._client.post(url, **kwargs)

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        kwargs.setdefault("timeout", self._timeout)
        return await self._client.request(method, url, **kwargs)

    def stream(self, method: str, url: str, **kwargs: Any):
        kwargs.setdefault("timeout", self._timeout)
        return self._client.stream(method, url, **kwargs)


def _current_running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def get_http_client() -> httpx.AsyncClient:
    global _shared_client, _shared_client_loop
    current_loop = _current_running_loop()
    loop_mismatch = (
        _shared_client_loop is not None
        and (_shared_client_loop.is_closed() or (current_loop is not None and _shared_client_loop is not current_loop))
    )
    if _shared_client is None or _shared_client.is_closed or loop_mismatch:
        _shared_client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            timeout=httpx.Timeout(30.0),
        )
        _shared_client_loop = current_loop
    return _shared_client


async def close_http_client() -> None:
    global _shared_client, _shared_client_loop
    client = _shared_client
    client_loop = _shared_client_loop
    _shared_client = None
    _shared_client_loop = None
    if client is None or client.is_closed:
        return
    current_loop = _current_running_loop()
    if client_loop is not None and (client_loop.is_closed() or (current_loop is not None and client_loop is not current_loop)):
        return
    await client.aclose()


class ResponseSizeLimitExceeded(Exception):
    """Raised when an outbound HTTP response exceeds the configured byte limit."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(f"Response exceeded maximum allowed size ({max_bytes} bytes).")
        self.max_bytes = max_bytes


async def read_bounded_response(
    client: Any,
    method: str,
    url: str,
    *,
    max_bytes: int,
    **kwargs: Any,
) -> httpx.Response:
    """Send an HTTP request and enforce a streaming byte cap before buffering the full body in RAM."""
    stream_fn = getattr(client, "stream", None)
    if callable(stream_fn):
        async with stream_fn(method, url, **kwargs) as response:
            content_length = response.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                raise ResponseSizeLimitExceeded(max_bytes)
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise ResponseSizeLimitExceeded(max_bytes)
                chunks.append(chunk)
            body = b"".join(chunks)
            return httpx.Response(
                status_code=response.status_code,
                headers=response.headers,
                content=body,
                request=response.request,
            )

    if method.upper() == "GET" and callable(getattr(client, "get", None)):
        response = await client.get(url, **kwargs)
    else:
        response = await client.request(method, url, **kwargs)
    if len(response.content) > max_bytes:
        raise ResponseSizeLimitExceeded(max_bytes)
    return response


@asynccontextmanager
async def managed_http_client(
    client_cls: Any,
    *,
    timeout: float,
) -> AsyncIterator[Any]:
    """Yield a timeout-bound view of the shared pooled AsyncClient, or instantiate monkeypatched test clients."""
    if client_cls is _REAL_ASYNC_CLIENT:
        yield _TimeoutBoundClient(get_http_client(), timeout=timeout)
        return

    async with client_cls(timeout=timeout) as client:
        yield client
