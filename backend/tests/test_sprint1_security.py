from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.a2a import client as a2a_client
from app.api.middleware.rate_limit import RateLimitMiddleware, parse_trusted_proxy_networks
from app.core.config import Settings
from app.core.errors import BadRequestError
from app.services.connectors.base import ConnectorError
from app.services.connectors.web_crawler import WebCrawlerConnector, build_pinned_http_request
from app.services.storage import LocalObjectStore


def test_rate_limit_ignores_spoofed_xff_without_trusted_proxy() -> None:
    app = FastAPI()
    settings = Settings(
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_RPS=0.01,
        RATE_LIMIT_BURST=1,
        RATE_LIMIT_USE_REDIS=False,
        TRUSTED_PROXY_IPS="",
    )
    app.add_middleware(RateLimitMiddleware, settings=settings)

    @app.get("/api/v1/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "true"}

    with TestClient(app) as client:
        first = client.get("/api/v1/ping", headers={"X-Forwarded-For": "198.51.100.1"})
        second = client.get("/api/v1/ping", headers={"X-Forwarded-For": "198.51.100.2"})
        assert first.status_code == 200
        assert second.status_code == 429


def test_rate_limit_honors_rightmost_untrusted_xff_from_trusted_proxy() -> None:
    trusted = parse_trusted_proxy_networks("10.0.0.0/8, 172.16.0.5/32")
    scope = {
        "type": "http",
        "path": "/api/v1/chat",
        "client": ("10.1.2.3", 4321),
        # Attacker spoofed 1.2.3.4 on the left; trusted proxy appended real client 198.51.100.9.
        "headers": [(b"x-forwarded-for", b"1.2.3.4, 198.51.100.9, 172.16.0.5")],
    }
    assert RateLimitMiddleware._client_key_from_scope(scope, trusted) == "198.51.100.9:/api/v1/chat"


def test_a2a_allowed_internal_hosts_defaults_empty_in_production() -> None:
    dev_settings = Settings(APP_ENV="development")
    assert dev_settings.a2a_allowed_internal_hosts == "companion-agent"

    prod_settings = Settings(APP_ENV="production")
    assert prod_settings.a2a_allowed_internal_hosts == ""

    prod_explicit = Settings(APP_ENV="production", A2A_ALLOWED_INTERNAL_HOSTS="companion-agent")
    assert prod_explicit.a2a_allowed_internal_hosts == "companion-agent"


@pytest.mark.asyncio
async def test_a2a_blocks_companion_agent_by_default_in_production() -> None:
    prod_settings = Settings(APP_ENV="production")
    with pytest.raises(BadRequestError):
        await a2a_client.validate_a2a_url(
            "http://companion-agent:8010/.well-known/agent.json",
            settings=prod_settings,
            resolve_dns=False,
        )


def test_build_pinned_http_request_rewrites_host_and_sni_for_ipv4_and_ipv6() -> None:
    url4, headers4, ext4 = build_pinned_http_request(
        "https://docs.example.com:8443/guide?v=1",
        pinned_ip="93.184.216.34",
        headers={"User-Agent": "Test"},
    )
    assert url4 == "https://93.184.216.34:8443/guide?v=1"
    assert headers4["Host"] == "docs.example.com:8443"
    assert headers4["Connection"] == "close"
    assert ext4 == {"sni_hostname": "docs.example.com"}

    url6, headers6, ext6 = build_pinned_http_request(
        "http://docs.example.com/guide",
        pinned_ip="2606:2800:220:1:248:1893:25c8:1946",
    )
    assert url6 == "http://[2606:2800:220:1:248:1893:25c8:1946]/guide"
    assert headers6["Host"] == "docs.example.com"
    assert ext6 is None


@pytest.mark.asyncio
async def test_web_crawler_pins_resolved_ip_and_uses_async_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    dns_calls: list[tuple[str, int]] = []

    async def fake_getaddrinfo(host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        dns_calls.append((host, int(port)))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port)))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)

    captured_requests: list[dict[str, Any]] = []

    class CapturingClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> CapturingClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, headers: dict[str, str] | None = None, **kwargs: Any) -> httpx.Response:
            captured_requests.append({"url": url, "headers": dict(headers or {}), "kwargs": dict(kwargs)})
            return httpx.Response(
                200,
                text="<html><title>Pinned</title><body><p>Hello world</p></body></html>",
                headers={"content-type": "text/html"},
            )

    monkeypatch.setattr(httpx, "AsyncClient", CapturingClient)

    crawler = WebCrawlerConnector(
        config={"url": "https://docs.example.com/page", "mode": "single"},
        resolve_dns=True,
    )
    await crawler.validate_credentials()
    assert dns_calls == [("docs.example.com", 443)]

    result = await crawler.fetch_changes()
    assert len(result.documents) == 1
    assert result.documents[0].external_id == "https://docs.example.com/page"
    assert len(captured_requests) == 1
    assert captured_requests[0]["url"] == "https://93.184.216.34/page"
    assert captured_requests[0]["headers"]["Host"] == "docs.example.com"
    assert captured_requests[0]["kwargs"]["extensions"] == {"sni_hostname": "docs.example.com"}


@pytest.mark.asyncio
async def test_a2a_client_pins_resolved_ip_on_public_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port)))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    captured: list[dict[str, Any]] = []

    class CapturingClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> CapturingClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def request(
            self,
            method: str,
            url: str,
            headers: dict[str, str] | None = None,
            **kwargs: Any,
        ) -> httpx.Response:
            captured.append({"method": method, "url": url, "headers": dict(headers or {}), "kwargs": dict(kwargs)})
            return httpx.Response(
                200,
                json={"name": "Pinned Peer", "url": "https://peer.example.com/a2a"},
            )

    monkeypatch.setattr(httpx, "AsyncClient", CapturingClient)
    card = await a2a_client.discover_agent_card(
        "https://peer.example.com/.well-known/agent.json",
        resolve_dns=True,
    )
    assert card.name == "Pinned Peer"
    assert card.endpoint_url == "https://peer.example.com/a2a"
    assert captured[0]["url"] == "https://93.184.216.34/.well-known/agent.json"
    assert captured[0]["headers"]["Host"] == "peer.example.com"
    assert captured[0]["kwargs"]["extensions"] == {"sni_hostname": "peer.example.com"}


@pytest.mark.asyncio
async def test_web_crawler_rejects_dns_resolving_to_private_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()

    async def fake_rebind(_host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_rebind)
    crawler = WebCrawlerConnector(
        config={"url": "https://rebind.example.com/secret", "mode": "single"},
        resolve_dns=True,
    )
    with pytest.raises(ConnectorError, match="disallowed non-global"):
        await crawler.validate_credentials()


@pytest.mark.asyncio
async def test_local_object_store_blocks_traversal_on_get_and_delete_and_supports_async(tmp_path: Path) -> None:
    root = tmp_path / "uploads"
    store = LocalObjectStore(str(root))
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"top secret")

    traversal_path = str(root / ".." / "secret.txt")

    with pytest.raises(ValueError, match="escapes object store root"):
        store.get(str(outside))
    with pytest.raises(ValueError, match="escapes object store root"):
        store.get(traversal_path)
    with pytest.raises(ValueError, match="escapes object store root"):
        await store.get_async(traversal_path)

    with pytest.raises(ValueError, match="escapes object store root"):
        store.delete(str(outside))
    with pytest.raises(ValueError, match="escapes object store root"):
        await store.delete_async(traversal_path)

    assert outside.exists()

    stored_path = await store.put_async(source_name="report.pdf", content=b"pdf-bytes")
    assert await store.get_async(stored_path) == b"pdf-bytes"
    await store.delete_async(stored_path)
    assert not Path(stored_path).exists()


def test_rate_limit_joins_multiple_x_forwarded_for_headers() -> None:
    trusted = parse_trusted_proxy_networks("10.0.0.0/8")
    scope = {
        "type": "http",
        "path": "/api/v1/bins",
        "client": ("10.0.0.5", 443),
        "headers": [
            (b"x-forwarded-for", b"1.1.1.1"),
            (b"x-forwarded-for", b"203.0.113.42"),
        ],
    }
    key = RateLimitMiddleware._client_key_from_scope(scope, trusted_proxies=trusted)
    assert key == "203.0.113.42:/api/v1/bins"


def test_pinned_http_request_strips_userinfo_and_prefers_ipv4() -> None:
    from app.services.connectors.web_crawler import _extract_validated_ips

    pinned_url, headers, extensions = build_pinned_http_request(
        "https://alice:secret@docs.example.com:8443/guide",
        pinned_ip="93.184.216.34",
    )
    assert pinned_url == "https://93.184.216.34:8443/guide"
    assert headers["Host"] == "docs.example.com:8443"
    assert "alice" not in headers["Host"]
    assert "secret" not in headers["Host"]
    assert extensions == {"sni_hostname": "docs.example.com"}

    ips = _extract_validated_ips(
        [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ],
        "docs.example.com",
    )
    assert ips[0] == "93.184.216.34"
