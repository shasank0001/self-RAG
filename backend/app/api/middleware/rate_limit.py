from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import ipaddress
import logging
import re
import time
from typing import Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)
_ACTIVE_RATE_LIMITERS: set["RateLimitMiddleware"] = set()
_UUID_SEGMENT_RE = re.compile(
    r"/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?=/|$)"
)
_INT_SEGMENT_RE = re.compile(r"/\d+(?=/|$)")


def normalize_rate_limit_path(path: str) -> str:
    """Collapse dynamic UUID and numeric path IDs so callers cannot bypass limits via random IDs."""
    normalized = _UUID_SEGMENT_RE.sub("/:id", path or "/")
    return _INT_SEGMENT_RE.sub("/:id", normalized)


_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_trusted_proxy_networks(raw: str) -> tuple[_IPNetwork, ...]:
    networks: list[_IPNetwork] = []
    for item in (raw or "").split(","):
        entry = item.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXY_IPS entry: %r", entry)
    return tuple(networks)


def _is_trusted_proxy(host: str, trusted_proxies: tuple[_IPNetwork, ...]) -> bool:
    if not trusted_proxies or not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in net for net in trusted_proxies)


def _extract_forwarded_client_ip(header_value: str, trusted_proxies: tuple[_IPNetwork, ...]) -> str | None:
    """Return the right-most untrusted IP from X-Forwarded-For to prevent client spoofing."""
    hops = [part.strip() for part in header_value.split(",") if part.strip()]
    if not hops:
        return None
    for candidate in reversed(hops):
        if not _is_trusted_proxy(candidate, trusted_proxies):
            return candidate
    return hops[0]


async def close_rate_limit_redis() -> None:
    for middleware in list(_ACTIVE_RATE_LIMITERS):
        client = middleware._redis_client
        middleware._redis_client = None
        middleware._redis_script = None
        if client is not None:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                logger.debug("Ignoring Redis close error during shutdown", exc_info=True)
    _ACTIVE_RATE_LIMITERS.clear()

_REDIS_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local burst = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])

local data = redis.call("HMGET", key, "tokens", "updated_at")
local tokens = tonumber(data[1])
local updated_at = tonumber(data[2])

if tokens == nil or updated_at == nil then
    tokens = burst
    updated_at = now
else
    local elapsed = math.max(now - updated_at, 0)
    tokens = math.min(burst, tokens + elapsed * rate)
    updated_at = now
end

if tokens >= 1.0 then
    tokens = tokens - 1.0
    redis.call("HSET", key, "tokens", tokens, "updated_at", updated_at)
    redis.call("EXPIRE", key, ttl)
    return {1, 0}
end

local retry_after = (1.0 - tokens) / rate
redis.call("HSET", key, "tokens", tokens, "updated_at", updated_at)
redis.call("EXPIRE", key, ttl)
return {0, retry_after}
"""


@dataclass(slots=True)
class _Bucket:
    tokens: float
    updated_at: float


class RateLimitMiddleware:
    """Pure ASGI token-bucket rate limiter (avoids BaseHTTPMiddleware SSE buffering caveats)."""

    def __init__(self, app: ASGIApp, settings: Settings | None = None) -> None:
        self.app = app
        self._settings = settings or get_settings()
        self._trusted_proxies = parse_trusted_proxy_networks(self._settings.trusted_proxy_ips)
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()
        self._max_buckets = max(self._settings.rate_limit_max_buckets, 100)
        self._lock = asyncio.Lock()
        self._redis_client: Any = None
        self._redis_script: Any = None
        self._redis_disabled_until = 0.0
        _ACTIVE_RATE_LIMITERS.add(self)

    @staticmethod
    def _client_key_from_scope(
        scope: Scope,
        trusted_proxies: tuple[_IPNetwork, ...] = (),
    ) -> str:
        client = scope.get("client")
        client_host = client[0] if client else "unknown"
        if _is_trusted_proxy(client_host, trusted_proxies):
            xff_values = [
                header_val.decode("latin-1")
                for header_name, header_val in (scope.get("headers") or ())
                if header_name == b"x-forwarded-for"
            ]
            if xff_values:
                forwarded_ip = _extract_forwarded_client_ip(
                    ", ".join(xff_values),
                    trusted_proxies,
                )
                if forwarded_ip:
                    client_host = forwarded_ip
        path = normalize_rate_limit_path(str(scope.get("path") or "/"))
        return f"{client_host}:{path}"

    def _get_redis(self):
        if not self._settings.rate_limit_use_redis or not self._settings.redis_url:
            return None, None
        if time.monotonic() < self._redis_disabled_until:
            return None, None
        if self._redis_client is None:
            try:
                from redis.asyncio import Redis

                self._redis_client = Redis.from_url(
                    self._settings.redis_url,
                    socket_connect_timeout=0.5,
                    socket_timeout=0.5,
                    decode_responses=True,
                )
                self._redis_script = self._redis_client.register_script(_REDIS_TOKEN_BUCKET_LUA)
            except Exception:
                self._redis_disabled_until = time.monotonic() + 30.0
                return None, None
        return self._redis_client, self._redis_script

    async def _allow_redis(self, key: str, refill_rate: float, burst: int) -> tuple[bool, float] | None:
        client, script = self._get_redis()
        if client is None or script is None:
            return None
        ttl_seconds = max(int((burst / refill_rate) * 2) + 60, 60)
        try:
            allowed_flag, retry_after = await script(
                keys=[f"ratelimit:{key}"],
                args=[f"{time.time():.6f}", f"{refill_rate:.6f}", str(burst), str(ttl_seconds)],
            )
            return bool(int(allowed_flag)), max(float(retry_after), 0.0)
        except Exception:
            logger.warning("redis rate limiter unavailable; falling back to local bounded limiter")
            self._redis_disabled_until = time.monotonic() + 30.0
            return None

    async def _allow_local(self, key: str, refill_rate: float, burst: int) -> tuple[bool, float]:
        now = time.monotonic()
        stale_after = max((burst / refill_rate) * 2.0, 60.0)

        async with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                # Evict stale/oldest entries before inserting to keep memory strictly bounded.
                while len(self._buckets) >= self._max_buckets:
                    oldest_key, oldest_bucket = next(iter(self._buckets.items()))
                    if (now - oldest_bucket.updated_at) >= stale_after or len(self._buckets) >= self._max_buckets:
                        self._buckets.pop(oldest_key, None)
                    else:
                        break
                bucket = _Bucket(tokens=float(burst), updated_at=now)
                self._buckets[key] = bucket
            else:
                self._buckets.move_to_end(key)

            elapsed = max(now - bucket.updated_at, 0.0)
            bucket.tokens = min(float(burst), bucket.tokens + elapsed * refill_rate)
            bucket.updated_at = now

            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return True, 0.0

            retry_after = (1.0 - bucket.tokens) / refill_rate
            return False, max(retry_after, 0.001)

    async def _allow(self, key: str) -> tuple[bool, float]:
        refill_rate = max(self._settings.rate_limit_rps, 0.001)
        burst = max(self._settings.rate_limit_burst, 1)

        redis_result = await self._allow_redis(key, refill_rate, burst)
        if redis_result is not None:
            return redis_result

        return await self._allow_local(key, refill_rate, burst)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not self._settings.rate_limit_enabled:
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "/")
        if path in {"/api/v1/health", "/api/v1/ready", "/metrics"}:
            await self.app(scope, receive, send)
            return

        allowed, retry_after = await self._allow(
            self._client_key_from_scope(scope, self._trusted_proxies)
        )
        if not allowed:
            response = JSONResponse(
                status_code=429,
                content={
                    "error": {
                        "code": "rate_limit_exceeded",
                        "message": "Request rate limit exceeded",
                        "details": {"retry_after_seconds": round(retry_after, 3)},
                    }
                },
                headers={"Retry-After": str(max(int(retry_after), 1))},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)
