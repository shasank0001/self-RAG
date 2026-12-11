from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse
from uuid import uuid4

import httpx

from app.core.config import Settings, get_settings
from app.core.errors import BadRequestError, UpstreamError
from app.core.http_client import ResponseSizeLimitExceeded, managed_http_client, read_bounded_response
from app.services.connectors.base import ConnectorError
from app.services.connectors.web_crawler import (
    ResolvedPublicTarget,
    build_pinned_http_request,
    resolve_public_http_url_async,
)

_MAX_A2A_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_REDIRECTS = 3


def _allowed_internal_hosts(settings: Settings | None = None) -> set[str]:
    resolved = settings or get_settings()
    return {
        host.strip().lower()
        for host in resolved.a2a_allowed_internal_hosts.split(",")
        if host.strip()
    }


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


async def _resolve_a2a_target(
    url: str,
    *,
    settings: Settings | None = None,
    resolve_dns: bool = True,
    allow_internal_host: str | None = None,
) -> ResolvedPublicTarget:
    trimmed = (url or "").strip()
    parsed = urlparse(trimmed)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise BadRequestError(code="invalid_a2a_url", message="A2A URL must be a valid http:// or https:// URL.")
    hostname = parsed.hostname.strip().lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    allowed_hosts = _allowed_internal_hosts(settings)
    if hostname in allowed_hosts:
        if allow_internal_host is None or allow_internal_host == hostname:
            return ResolvedPublicTarget(url=trimmed, hostname=hostname, port=port, pinned_ip=None)
        raise BadRequestError(
            code="invalid_a2a_url",
            message="Public A2A peers cannot redirect or point to internal allowlisted hosts.",
        )
    try:
        return await resolve_public_http_url_async(trimmed, resolve_dns=resolve_dns)
    except ConnectorError as exc:
        raise BadRequestError(code="invalid_a2a_url", message=str(exc)) from exc


async def validate_a2a_url(
    url: str,
    *,
    settings: Settings | None = None,
    resolve_dns: bool = True,
    allow_internal_host: str | None = None,
) -> str:
    target = await _resolve_a2a_target(
        url,
        settings=settings,
        resolve_dns=resolve_dns,
        allow_internal_host=allow_internal_host,
    )
    return target.url


@dataclass(slots=True)
class DiscoveredAgentCard:
    name: str
    description: str
    endpoint_url: str
    capabilities: dict[str, Any] = field(default_factory=dict)
    skills: list[dict[str, Any]] = field(default_factory=list)


async def _fetch_json_safe(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    settings: Settings | None = None,
    resolve_dns: bool = True,
) -> dict[str, Any]:
    initial_host = (urlparse(url).hostname or "").strip().lower()
    allowed_internal = initial_host if initial_host in _allowed_internal_hosts(settings) else ""
    target = await _resolve_a2a_target(
        url,
        settings=settings,
        resolve_dns=resolve_dns,
        allow_internal_host=allowed_internal,
    )
    current = target.url
    active_headers = dict(headers or {})

    for _ in range(_MAX_REDIRECTS + 1):
        request_url, req_headers, extensions = build_pinned_http_request(
            current,
            pinned_ip=target.pinned_ip,
            headers=active_headers,
        )
        extra_kwargs: dict[str, Any] = {}
        if extensions is not None:
            extra_kwargs["extensions"] = extensions
        try:
            response = await read_bounded_response(
                client,
                method,
                request_url,
                max_bytes=_MAX_A2A_RESPONSE_BYTES,
                headers=req_headers,
                json=json_body,
                follow_redirects=False,
                **extra_kwargs,
            )
        except ResponseSizeLimitExceeded as exc:
            raise UpstreamError(message="A2A peer response exceeded size limit.") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(message=f"Failed contacting A2A peer at {current}: {exc}") from exc

        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("location")
            if not location:
                raise UpstreamError(message=f"A2A peer returned redirect ({response.status_code}) without Location.")
            next_url = urljoin(current, location.strip())
            next_target = await _resolve_a2a_target(
                next_url,
                settings=settings,
                resolve_dns=resolve_dns,
                allow_internal_host=allowed_internal,
            )
            next_validated = next_target.url
            prev_origin = _origin_tuple(current)
            next_origin = _origin_tuple(next_validated)
            if method.upper() == "POST":
                if response.status_code in {301, 302, 303} or prev_origin != next_origin:
                    raise UpstreamError(
                        message="Refused cross-origin or method-changing redirect during A2A POST delegation."
                    )
            elif prev_origin != next_origin:
                # Never forward Authorization or Cookie headers across origins or scheme downgrades.
                active_headers = {
                    k: v for k, v in active_headers.items() if k.lower() not in {"authorization", "cookie"}
                }
            target = next_target
            current = next_validated
            continue

        if response.status_code >= 400:
            raise UpstreamError(message=f"A2A peer returned HTTP {response.status_code}.")
        if len(response.content) > _MAX_A2A_RESPONSE_BYTES:
            raise UpstreamError(message="A2A peer response exceeded size limit.")
        try:
            payload = response.json()
        except ValueError as exc:
            raise UpstreamError(message="A2A peer returned invalid JSON.") from exc
        if not isinstance(payload, dict):
            raise UpstreamError(message="A2A peer returned unexpected JSON payload.")
        return payload

    raise UpstreamError(message="Too many redirects contacting A2A peer.")


async def discover_agent_card(
    agent_card_url: str,
    *,
    auth_header: str | None = None,
    settings: Settings | None = None,
    resolve_dns: bool = True,
) -> DiscoveredAgentCard:
    headers: dict[str, str] = {"Accept": "application/json"}
    if auth_header:
        headers["Authorization"] = auth_header

    initial_host = (urlparse(agent_card_url).hostname or "").strip().lower()
    allowed_internal = initial_host if initial_host in _allowed_internal_hosts(settings) else ""

    async with managed_http_client(httpx.AsyncClient, timeout=15.0) as client:
        card = await _fetch_json_safe(
            client,
            "GET",
            agent_card_url,
            headers=headers,
            settings=settings,
            resolve_dns=resolve_dns,
        )

    endpoint_url = str(card.get("url") or "").strip()
    if not endpoint_url and isinstance(card.get("supportedInterfaces"), list):
        for iface in card["supportedInterfaces"]:
            if isinstance(iface, dict) and iface.get("url"):
                endpoint_url = str(iface["url"]).strip()
                break
    if not endpoint_url:
        parsed = urlparse(agent_card_url)
        endpoint_url = f"{parsed.scheme}://{parsed.netloc}/a2a"

    validated_endpoint = await validate_a2a_url(
        endpoint_url,
        settings=settings,
        resolve_dns=resolve_dns,
        allow_internal_host=allowed_internal,
    )
    raw_capabilities = card.get("capabilities")
    capabilities: dict[str, Any] = raw_capabilities if isinstance(raw_capabilities, dict) else {}
    raw_skills = card.get("skills")
    skills = [s for s in raw_skills if isinstance(s, dict)] if isinstance(raw_skills, list) else []

    return DiscoveredAgentCard(
        name=str(card.get("name") or "External A2A Agent")[:160],
        description=str(card.get("description") or "")[:500],
        endpoint_url=validated_endpoint,
        capabilities=capabilities,
        skills=skills,
    )


async def delegate_to_a2a_peer(
    *,
    endpoint_url: str,
    message: str,
    auth_header: str | None = None,
    metadata: dict[str, Any] | None = None,
    settings: Settings | None = None,
    resolve_dns: bool = True,
) -> dict[str, Any]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if auth_header:
        headers["Authorization"] = auth_header

    rpc_payload = {
        "jsonrpc": "2.0",
        "id": uuid4().hex,
        "method": "message/send",
        "params": {
            "message": {
                "role": "user",
                "messageId": uuid4().hex,
                "parts": [{"kind": "text", "text": message}],
            },
            "metadata": metadata or {},
        },
    }

    async with managed_http_client(httpx.AsyncClient, timeout=30.0) as client:
        response = await _fetch_json_safe(
            client,
            "POST",
            endpoint_url,
            headers=headers,
            json_body=rpc_payload,
            settings=settings,
            resolve_dns=resolve_dns,
        )

    if isinstance(response.get("error"), dict):
        err_msg = str(response["error"].get("message") or "Remote A2A agent returned an error.")
        raise UpstreamError(message=err_msg)

    result = response.get("result")
    if not isinstance(result, dict):
        raise UpstreamError(message="Remote A2A agent returned an empty result.")

    # Extract plain text summary from artifacts or status message.
    text_parts: list[str] = []
    data_artifacts: list[dict[str, Any]] = []
    artifacts = result.get("artifacts")
    if isinstance(artifacts, list):
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                continue
            parts = artifact.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    if part.get("kind") == "text" and isinstance(part.get("text"), str):
                        text_parts.append(part["text"])
                    elif part.get("kind") == "data" and isinstance(part.get("data"), dict):
                        data_artifacts.append(part["data"])

    raw_status = result.get("status")
    status_obj: dict[str, Any] = raw_status if isinstance(raw_status, dict) else {}
    state = str(status_obj.get("state") or result.get("state") or "completed")

    return {
        "task_id": str(result.get("id") or ""),
        "state": state,
        "text": "\n\n".join(text_parts).strip(),
        "data": data_artifacts,
        "raw": result,
    }
