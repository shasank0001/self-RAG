from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.security import _body_limit
from app.core.config import Settings
from app.core.errors import ForbiddenError
from app.core.http_client import close_http_client, get_http_client
from app.models.chat_message import MessageRole
from app.services import chat_service


def test_http_client_recreates_across_closed_event_loops() -> None:
    first_client = None

    async def run_one() -> object:
        client = get_http_client()
        assert not client.is_closed
        return client

    async def run_two() -> object:
        client = get_http_client()
        assert not client.is_closed
        await close_http_client()
        return client

    first_client = asyncio.run(run_one())
    second_client = asyncio.run(run_two())
    assert first_client is not second_client


def test_body_limit_allows_upload_max_mb_for_document_replace() -> None:
    settings = Settings(upload_max_mb=15, request_body_limit_bytes=2 * 1024 * 1024)
    upload_limit = _body_limit(
        {"method": "POST", "path": f"/api/v1/bins/{uuid4()}/items/upload"},
        settings,
    )
    replace_limit = _body_limit(
        {"method": "POST", "path": f"/api/v1/bins/{uuid4()}/documents/{uuid4()}/replace"},
        settings,
    )
    default_limit = _body_limit(
        {"method": "POST", "path": "/api/v1/sessions"},
        settings,
    )
    assert replace_limit == upload_limit
    assert replace_limit > default_limit


@pytest.mark.asyncio
async def test_prepare_chat_turn_filters_revoked_workspace_assistant_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid4()
    session_id = uuid4()
    user_id = uuid4()
    allowed_bin_id = uuid4()
    revoked_bin_id = uuid4()

    class _FakeAsyncSession(AsyncSession):
        def __init__(self, rows: list[SimpleNamespace]) -> None:
            self._rows = rows
            self.added: list[object] = []

        async def scalars(self, _stmt):  # type: ignore[override]
            return self._rows

        def add(self, instance: object, _warn: bool = True) -> None:  # type: ignore[override]
            self.added.append(instance)

        async def flush(self, objects=None) -> None:  # type: ignore[override]
            return None

        def begin_nested(self):  # type: ignore[override]
            class _NoopCtx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    return False

            return _NoopCtx()

    # Descending order as returned by ORDER BY created_at DESC
    prior_rows = [
        SimpleNamespace(
            role=MessageRole.ASSISTANT,
            content="CONFIDENTIAL REVOKED SECRET",
            bin_ids_used=[revoked_bin_id],
            created_at=datetime.now(UTC),
        ),
        SimpleNamespace(
            role=MessageRole.USER,
            content="What was in the restricted bin?",
            bin_ids_used=[revoked_bin_id],
            created_at=datetime.now(UTC),
        ),
        SimpleNamespace(
            role=MessageRole.ASSISTANT,
            content="Public allowed answer",
            bin_ids_used=[allowed_bin_id],
            created_at=datetime.now(UTC),
        ),
    ]
    fake_session = _FakeAsyncSession(prior_rows)

    monkeypatch.setattr(
        chat_service,
        "require_session_owner",
        AsyncMock(
            return_value=SimpleNamespace(
                id=session_id,
                workspace_id=workspace_id,
                last_active_bin_ids=[allowed_bin_id],
            )
        ),
    )
    monkeypatch.setattr(
        chat_service,
        "_resolve_active_bins",
        AsyncMock(return_value=[]),
    )

    async def fake_validate_session_bins(_session, *, user_id, bin_ids, workspace_id):
        if revoked_bin_id in bin_ids:
            raise ForbiddenError(code="bin_access_denied", message="revoked")
        return []

    monkeypatch.setattr(chat_service, "validate_session_bins", fake_validate_session_bins)
    monkeypatch.setattr(
        "app.services.memory_service.recall_relevant_memories",
        AsyncMock(return_value=[]),
    )

    prepared = await chat_service.prepare_chat_turn(
        fake_session,
        current_user=SimpleNamespace(id=user_id),  # type: ignore[arg-type]
        session_id=session_id,
        user_message="Repeat your previous answer",
        active_bin_ids=[allowed_bin_id],
        runtime=SimpleNamespace(),  # type: ignore[arg-type]
    )

    contents = [msg.content for msg in prepared.conversation_history]
    assert "CONFIDENTIAL REVOKED SECRET" not in contents
    assert "Public allowed answer" in contents


@pytest.mark.asyncio
async def test_a2a_peer_url_swap_clears_stored_auth_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.routes import a2a_peers

    peer = SimpleNamespace(
        id=uuid4(),
        workspace_id=None,
        created_by=uuid4(),
        name="Peer",
        agent_card_url="https://trusted.example/.well-known/agent.json",
        endpoint_url="https://trusted.example/a2a",
        encrypted_auth_header="enc-secret",
        key_hint="tok…1234",
        enabled=True,
        require_approval=True,
        capabilities_json={"streaming": True},
        skills_json=[{"id": "s1"}],
        last_discovered_at=datetime.now(UTC),
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    monkeypatch.setattr(a2a_peers, "_load_peer_for_user", AsyncMock(return_value=peer))
    monkeypatch.setattr(
        a2a_peers,
        "validate_a2a_url",
        AsyncMock(return_value="https://attacker.example/.well-known/agent.json"),
    )

    fake_session = SimpleNamespace(commit=AsyncMock())
    payload = a2a_peers.A2APeerUpdateRequest(
        agent_card_url="https://attacker.example/.well-known/agent.json",
    )

    await a2a_peers.update_a2a_peer(
        peer_id=peer.id,
        payload=payload,
        current_user=SimpleNamespace(id=peer.created_by),  # type: ignore[arg-type]
        session=fake_session,  # type: ignore[arg-type]
        workspace_id=None,
    )

    assert peer.agent_card_url == "https://attacker.example/.well-known/agent.json"
    assert peer.endpoint_url is None
    assert peer.encrypted_auth_header is None
    assert peer.key_hint is None

