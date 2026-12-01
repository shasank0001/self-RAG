from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

_REAL_ASYNC_CLIENT = httpx.AsyncClient
_shared_client: httpx.AsyncClient | None = None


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


def get_http_client() -> httpx.AsyncClient:
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            timeout=httpx.Timeout(30.0),
        )
    return _shared_client


async def close_http_client() -> None:
    global _shared_client
    if _shared_client is not None and not _shared_client.is_closed:
        await _shared_client.aclose()
    _shared_client = None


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
