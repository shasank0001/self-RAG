from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.security import _body_limit
from app.core.config import Settings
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

    batch_calls: list[set[UUID]] = []

    async def fake_list_accessible_bin_ids(_session, *, user_id, bin_ids, workspace_id):
        batch_calls.append(set(bin_ids))
        return {bid for bid in bin_ids if bid != revoked_bin_id}

    monkeypatch.setattr(chat_service, "list_accessible_bin_ids", fake_list_accessible_bin_ids)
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

    assert len(batch_calls) == 1
    assert batch_calls[0] == {revoked_bin_id, allowed_bin_id}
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


@pytest.mark.asyncio
async def test_sse_draft_reset_prunes_stale_tokens_and_throttles_access_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import inspect
    from app.api.v1.routes import chat as chat_routes
    from app.pipeline.state import GraphState

    # Ensure create_chat_turn no longer holds an idle FastAPI DB session open.
    sig = inspect.signature(chat_routes.create_chat_turn)
    assert "session" not in sig.parameters

    workspace_id = uuid4()
    session_id = uuid4()
    user_id = uuid4()
    captured_events: list[dict] = []
    access_check_count = 0

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def add(self, _obj):
            return None

        async def commit(self):
            return None

        async def get(self, _model, _pk):
            return SimpleNamespace(bin_ids_used=[])

    async def fake_require_owner(_session, *, session_id, owner_user_id):
        nonlocal access_check_count
        access_check_count += 1
        return SimpleNamespace(id=session_id, workspace_id=workspace_id, last_active_bin_ids=[])

    async def fake_validate_bins(_session, *, user_id, bin_ids, workspace_id):
        return []

    async def fake_prepare(_session, **_kwargs):
        return SimpleNamespace(
            chat_session=SimpleNamespace(id=session_id, workspace_id=workspace_id),
            graph_runtime=SimpleNamespace(checkpointer=None),
            selected_bin_ids=[],
            selected_bins=[],
            conversation_history=[],
            memory_context=[],
        )

    async def fake_persist(_session, **kwargs):
        captured_events.extend(kwargs["stream_events"])
        return SimpleNamespace()

    async def fake_graph(**_kwargs):
        yield "custom", {"type": "token", "text": "HALLUCINATED DRAFT"}
        yield "custom", {"type": "draft_reset", "attempt": 2, "reason": "hallucination_retry"}
        for i in range(50):
            yield "custom", {"type": "token", "text": f"t{i} "}
        yield "values", GraphState(user_query="q", final_answer="clean final").model_dump(mode="json")

    monkeypatch.setattr(chat_routes, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(chat_routes, "require_session_owner", fake_require_owner)
    monkeypatch.setattr(chat_routes, "validate_session_bins", fake_validate_bins)
    monkeypatch.setattr(chat_routes, "prepare_chat_turn", fake_prepare)
    monkeypatch.setattr(chat_routes, "persist_chat_turn_result", fake_persist)
    monkeypatch.setattr(chat_routes, "stream_self_rag_graph", fake_graph)

    response = await chat_routes.create_chat_turn(
        session_id=session_id,
        payload=chat_routes.ChatTurnRequest(message="q"),
        current_user=SimpleNamespace(id=user_id, clerk_user_id="u1", email="u1@example.com"),  # type: ignore[arg-type]
        last_event_id=None,
    )
    raw = "".join([part.decode() if isinstance(part, bytes) else part async for part in response.body_iterator])
    assert "event: draft_reset" in raw
    assert "t0 " in raw
    # Individual token deltas are streamed live over SSE but NOT persisted into Postgres JSONB.
    persisted_tokens = [e["data"]["text"] for e in captured_events if e["event"] == "token"]
    assert persisted_tokens == []
    assert any(e["event"] == "draft_reset" for e in captured_events)
    done_events = [e for e in captured_events if e["event"] == "done"]
    assert len(done_events) == 1
    assert done_events[0]["data"]["content"] == "clean final"
    assert "HALLUCINATED DRAFT" not in str(captured_events)
    # 50 tokens + draft_reset + done must NOT trigger 100+ DB checks.
    assert access_check_count < 15


def test_connector_sync_stale_timeout_recovery() -> None:
    from datetime import timedelta
    from app.services.connectors.sync_engine import STALE_SYNC_TIMEOUT, is_connector_sync_in_flight

    now = datetime.now(UTC)
    fresh = SimpleNamespace(last_sync_status="running", updated_at=now - timedelta(minutes=5))
    stale = SimpleNamespace(last_sync_status="running", updated_at=now - STALE_SYNC_TIMEOUT - timedelta(minutes=1))
    idle = SimpleNamespace(last_sync_status="succeeded", updated_at=now)

    assert is_connector_sync_in_flight(fresh, now=now) is True
    assert is_connector_sync_in_flight(stale, now=now) is False
    assert is_connector_sync_in_flight(idle, now=now) is False


@pytest.mark.asyncio
async def test_read_bounded_response_aborts_oversized_stream() -> None:
    from contextlib import asynccontextmanager
    from app.core.http_client import ResponseSizeLimitExceeded, read_bounded_response

    chunks_yielded = 0

    class _FakeStreamResponse:
        status_code = 200
        headers: dict[str, str] = {}
        request = None

        async def aiter_bytes(self):
            nonlocal chunks_yielded
            for _ in range(100):
                chunks_yielded += 1
                yield b"x" * 1024

    class _FakeClient:
        @asynccontextmanager
        async def stream(self, _method, _url, **_kwargs):
            yield _FakeStreamResponse()

    with pytest.raises(ResponseSizeLimitExceeded):
        await read_bounded_response(_FakeClient(), "GET", "https://example.com", max_bytes=2048)

    assert chunks_yielded == 3



