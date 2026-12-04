from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.a2a import client as a2a_client
from app.a2a import server as a2a_server
from app.api.v1.routes import a2a_peers as a2a_peers_routes
from app.auth.dependencies import get_current_user
from app.auth.principal import Principal, get_current_principal
from app.core.errors import BadRequestError, ForbiddenError
from app.db.session import get_db_session
from app.main import create_app
from app.models.a2a import A2APeer, A2ATask
from app.models.bin import Bin
from app.models.user import User
from app.models.workspace import WorkspaceAuditEvent
from app.pipeline.state import Citation, RetrievalMode


def test_agent_card_published_at_both_well_known_paths() -> None:
    app = create_app()
    with TestClient(app) as client:
        for path in ("/.well-known/agent.json", "/.well-known/agent-card.json"):
            resp = client.get(path)
            assert resp.status_code == 200
            card = resp.json()
            assert card["name"] == "Self-RAG Knowledge OS"
            assert card["url"].endswith("/a2a")
            assert card["capabilities"]["streaming"] is True
            assert {s["id"] for s in card["skills"]} == {"knowledge_qa", "knowledge_search"}


def test_inbound_a2a_message_send_stream_and_tasks_get(monkeypatch) -> None:
    user_id = uuid4()
    ws_id = uuid4()
    bin_id = uuid4()
    item_id = uuid4()

    principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read"}),
        allowed_bin_ids=frozenset({bin_id}),
        api_key_id=uuid4(),
        actor_label="api_key:srk_a2a1234",
    )
    target_bin = Bin(
        id=bin_id,
        user_id=user_id,
        title="Platform Docs",
        vector_namespace="ns_a2a",
        workspace_id=ws_id,
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=8,
    )
    tasks: dict[str, A2ATask] = {}
    audits: list[WorkspaceAuditEvent] = []

    class FakeSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, A2ATask):
                if obj.id is None:
                    obj.id = uuid4()
                if obj.updated_at is None:
                    obj.updated_at = datetime.now(UTC)
                tasks[str(obj.id)] = obj
            elif isinstance(obj, WorkspaceAuditEvent):
                audits.append(obj)

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def scalar(self, _stmt):
            return next(iter(tasks.values()), None)

    async def fake_resolve_bins(_session, _principal, *, requested_bin_ids=None):
        if requested_bin_ids is not None and any(b != bin_id for b in requested_bin_ids):
            raise ForbiddenError(message="Unauthorized bin requested")
        return [target_bin]

    async def fake_invoke_search(*, runtime, query, selected_bins, retrieval_filters=None):
        _ = (runtime, retrieval_filters)
        return {
            "answer": f"Grounded A2A answer for: {query}",
            "retrieval_mode": RetrievalMode.GROUNDED.value,
            "citations": [
                Citation(
                    item_name="arch.md",
                    chunk_excerpt="Hybrid search uses pgvector.",
                    bin_title="Platform Docs",
                    chunk_id="c-1",
                    bin_id=bin_id,
                    item_id=item_id,
                    version=1,
                ).model_dump(mode="json")
            ],
            "bin_ids_used": [str(b.id) for b in selected_bins],
            "error": None,
        }

    async def fake_stream_graph(*, runtime, user_query, selected_bins, retrieval_filters=None):
        yield ("custom", {"type": "token", "text": "Bad draft "})
        yield ("custom", {"type": "draft_reset", "attempt": 2, "reason": "hallucination_retry"})
        yield ("custom", {"type": "token", "text": f"Grounded A2A stream: {user_query}"})
        yield (
            "values",
            {
                "final_answer": f"Grounded A2A stream: {user_query}",
                "retrieval_mode": "grounded",
                "citations": [
                    Citation(
                        item_name="arch.md",
                        chunk_excerpt="Hybrid search uses pgvector.",
                        bin_title="Platform Docs",
                        chunk_id="c-1",
                        bin_id=bin_id,
                        item_id=item_id,
                        version=1,
                    ).model_dump(mode="json")
                ],
                "error": None,
            },
        )

    monkeypatch.setattr(a2a_server, "resolve_principal_bins", fake_resolve_bins)
    monkeypatch.setattr(a2a_server, "invoke_knowledge_search", fake_invoke_search)
    monkeypatch.setattr(a2a_server, "stream_self_rag_graph", fake_stream_graph)
    monkeypatch.setattr(a2a_server, "build_graph_runtime", lambda: SimpleNamespace())

    app = create_app()
    app.dependency_overrides[get_current_principal] = lambda: principal

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        # 1. message/send
        send_resp = client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": "req-1",
                "method": "message/send",
                "params": {
                    "message": {
                        "role": "user",
                        "parts": [{"kind": "text", "text": "How does hybrid search work?"}],
                    },
                    "metadata": {"bin_ids": [str(bin_id)]},
                },
            },
        )
        assert send_resp.status_code == 200
        task_obj = send_resp.json()["result"]
        assert task_obj["status"]["state"] == "completed"
        assert "Grounded A2A answer" in task_obj["artifacts"][0]["parts"][0]["text"]
        assert len(task_obj["artifacts"][0]["parts"][1]["data"]["citations"]) == 1

        # 2. tasks/get
        get_resp = client.post(
            "/a2a",
            json={"jsonrpc": "2.0", "id": "req-2", "method": "tasks/get", "params": {"id": task_obj["id"]}},
        )
        assert get_resp.status_code == 200
        assert get_resp.json()["result"]["id"] == task_obj["id"]

        # 3. message/stream SSE
        stream_resp = client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": "req-3",
                "method": "message/stream",
                "params": {
                    "message": {
                        "role": "user",
                        "parts": [{"kind": "text", "text": "Stream pgvector details"}],
                    }
                },
            },
        )
        assert stream_resp.status_code == 200
        assert "text/event-stream" in stream_resp.headers["content-type"]
        events = [
            json.loads(line.removeprefix("data: "))
            for line in stream_resp.text.splitlines()
            if line.startswith("data: ")
        ]
        assert [e["result"]["kind"] for e in events] == [
            "status-update",
            "artifact-update",
            "artifact-update",
            "artifact-update",
            "artifact-update",
            "status-update",
        ]
        # Reset event replaces prior draft (append=False) and final artifact-update carries citations data.
        assert events[2]["result"]["append"] is False
        assert events[4]["result"]["artifact"]["parts"][0]["kind"] == "data"
        assert len(events[4]["result"]["artifact"]["parts"][0]["data"]["citations"]) == 1
        assert events[-1]["result"]["status"]["state"] == "completed"
        assert events[-1]["result"]["final"] is True

        # 4. Unauthorized bin rejected
        denied = client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": "req-4",
                "method": "message/send",
                "params": {
                    "message": {"role": "user", "parts": [{"kind": "text", "text": "secret"}]},
                    "metadata": {"bin_ids": [str(uuid4())]},
                },
            },
        )
        assert denied.json()["error"]["code"] == -32000
        assert len(audits) == 2


@pytest.mark.asyncio
async def test_a2a_url_validation_allows_companion_and_blocks_metadata() -> None:
    allowed = await a2a_client.validate_a2a_url("http://companion-agent:8010/.well-known/agent.json", resolve_dns=False)
    assert allowed == "http://companion-agent:8010/.well-known/agent.json"

    with pytest.raises(BadRequestError):
        await a2a_client.validate_a2a_url("http://169.254.169.254/latest/meta-data/", resolve_dns=False)

    # Public peer must NEVER pivot to an allowlisted internal host.
    with pytest.raises(BadRequestError, match="internal allowlisted"):
        await a2a_client.validate_a2a_url(
            "http://companion-agent:8010/a2a",
            resolve_dns=False,
            allow_internal_host="",
        )


@pytest.mark.asyncio
async def test_a2a_client_strips_auth_on_cross_origin_get_redirect(monkeypatch) -> None:
    seen_headers: list[dict[str, str]] = []

    class RedirectingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method: str, url: str, headers=None, **_kwargs):
            seen_headers.append(dict(headers or {}))
            if url.startswith("https://peer-a.example.com"):
                return httpx.Response(302, headers={"location": "https://peer-b.example.com/.well-known/agent.json"})
            return httpx.Response(
                200,
                json={"name": "Peer B", "url": "https://peer-b.example.com/a2a"},
            )

    monkeypatch.setattr(httpx, "AsyncClient", RedirectingClient)
    card = await a2a_client.discover_agent_card(
        "https://peer-a.example.com/.well-known/agent.json",
        auth_header="Bearer top_secret",
        resolve_dns=False,
    )
    assert card.name == "Peer B"
    assert "Authorization" in seen_headers[0]
    assert "Authorization" not in seen_headers[1]


def test_a2a_peers_crud_and_human_in_the_loop_approval(monkeypatch) -> None:
    user = User(id=uuid4(), clerk_user_id="usr_a2a_peers", email="a2a@example.com")
    ws_id = uuid4()
    stored_peers: list[A2APeer] = []
    audits: list[WorkspaceAuditEvent] = []

    class FakeSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, A2APeer):
                if obj.id is None:
                    obj.id = uuid4()
                stored_peers.append(obj)
            elif isinstance(obj, WorkspaceAuditEvent):
                audits.append(obj)

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def scalars(self, _stmt):
            return list(stored_peers)

        async def scalar(self, _stmt):
            return stored_peers[0] if stored_peers else None

        async def delete(self, obj: object) -> None:
            if obj in stored_peers:
                stored_peers.remove(obj)  # type: ignore[arg-type]

    async def fake_member(*_args, **_kwargs):
        return SimpleNamespace(role="owner")

    async def fake_discover(url: str, **_kwargs):
        return a2a_client.DiscoveredAgentCard(
            name="Research Companion",
            description="Demo research peer",
            endpoint_url="http://companion-agent:8010/a2a",
            capabilities={"streaming": False},
            skills=[{"id": "web-research", "name": "Research"}],
        )

    async def fake_delegate(**_kwargs):
        return {
            "task_id": "remote-task-1",
            "state": "completed",
            "text": "Companion agent summary: pgvector 0.8 supports iterative index scans.",
            "data": [{"source": "companion-agent"}],
            "raw": {},
        }

    monkeypatch.setattr(a2a_peers_routes, "require_workspace_member", fake_member)
    monkeypatch.setattr(a2a_peers_routes, "discover_agent_card", fake_discover)
    monkeypatch.setattr(a2a_peers_routes, "delegate_to_a2a_peer", fake_delegate)

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        created = client.post(
            "/api/v1/a2a/peers",
            headers={"X-Workspace-ID": str(ws_id)},
            json={
                "agent_card_url": "http://companion-agent:8010/.well-known/agent.json",
                "auth_header": "Bearer peer_secret_1234",
                "require_approval": True,
            },
        )
        assert created.status_code == 201
        peer = created.json()
        assert peer["name"] == "Research Companion"
        assert peer["has_auth_header"] is True
        assert peer["key_hint"] == "••••1234"
        assert "peer_secret" not in created.text

        # Without explicit approval, delegation returns 409 approval_required.
        blocked = client.post(
            f"/api/v1/a2a/peers/{peer['id']}/delegate",
            headers={"X-Workspace-ID": str(ws_id)},
            json={"message": "Check pgvector 0.8 release notes", "approved": False},
        )
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "approval_required"

        # With explicit approval, delegation succeeds and audits.
        ok = client.post(
            f"/api/v1/a2a/peers/{peer['id']}/delegate",
            headers={"X-Workspace-ID": str(ws_id)},
            json={"message": "Check pgvector 0.8 release notes", "approved": True},
        )
        assert ok.status_code == 200
        assert "pgvector 0.8" in ok.json()["text"]
        assert [a.action for a in audits] == ["a2a_peer.created", "a2a_peer.delegated"]


@pytest.mark.asyncio
async def test_chat_a2a_delegation_requires_hitl_approval_then_emits_handoff(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.api.v1.routes import chat as chat_routes
    from app.a2a import chat_delegation
    from app.pipeline.state import GraphState

    user_id = uuid4()
    session_id = uuid4()
    peer_id = uuid4()
    peer = A2APeer(
        id=peer_id,
        workspace_id=None,
        created_by=user_id,
        name="Companion Analyst",
        agent_card_url="http://companion-agent:8010/.well-known/agent.json",
        endpoint_url="http://companion-agent:8010/a2a",
        enabled=True,
        require_approval=True,
    )

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def add(self, _obj):
            return None

        async def commit(self):
            return None

    async def fake_require_owner(_session, *, session_id, owner_user_id):
        return SimpleNamespace(id=session_id, workspace_id=None, last_active_bin_ids=[])

    async def fake_prepare(_session, **_kwargs):
        return SimpleNamespace(
            chat_session=SimpleNamespace(id=session_id, workspace_id=None),
            graph_runtime=SimpleNamespace(checkpointer=None),
            selected_bin_ids=[],
            selected_bins=[],
            conversation_history=[],
            memory_context=[],
        )

    captured_memories: list[str] = []

    async def fake_graph(**kwargs):
        captured_memories.extend(kwargs.get("memory_context") or [])
        yield "values", GraphState(
            user_query="Analyze Q4",
            final_answer="Synthesized with Companion Analyst.",
        ).model_dump(mode="json")

    monkeypatch.setattr(chat_routes, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(chat_routes, "require_session_owner", fake_require_owner)
    monkeypatch.setattr(chat_routes, "prepare_chat_turn", fake_prepare)
    monkeypatch.setattr(chat_routes, "persist_chat_turn_result", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(chat_routes, "stream_self_rag_graph", fake_graph)
    monkeypatch.setattr(chat_delegation, "load_accessible_peer_for_chat", AsyncMock(return_value=peer))
    monkeypatch.setattr(
        chat_delegation,
        "execute_chat_peer_delegation",
        AsyncMock(
            return_value=chat_delegation.ChatDelegationOutcome(
                peer_id=peer_id,
                peer_name="Companion Analyst",
                status="ok",
                text="Action items: ship HNSW index and verify recall.",
                summary="Action items: ship HNSW index and verify recall.",
            )
        ),
    )

    # 1. Without approve_delegation -> HITL approval prompt returned cleanly
    unapproved = await chat_routes.create_chat_turn(
        session_id=session_id,
        payload=chat_routes.ChatTurnRequest(
            message="Analyze Q4",
            delegate_peer_id=peer_id,
            approve_delegation=False,
        ),
        current_user=SimpleNamespace(id=user_id, clerk_user_id="u1", email="u1@example.com"),  # type: ignore[arg-type]
        last_event_id=None,
    )
    unapproved_raw = "".join([p.decode() if isinstance(p, bytes) else p async for p in unapproved.body_iterator])
    assert "awaiting_approval" in unapproved_raw
    assert "a2a_approval_required" in unapproved_raw

    # 2. With approve_delegation=True -> emits tool_call, agent_handoff, tool_result and feeds into graph
    approved = await chat_routes.create_chat_turn(
        session_id=session_id,
        payload=chat_routes.ChatTurnRequest(
            message="Analyze Q4",
            delegate_peer_id=peer_id,
            approve_delegation=True,
        ),
        current_user=SimpleNamespace(id=user_id, clerk_user_id="u1", email="u1@example.com"),  # type: ignore[arg-type]
        last_event_id=None,
    )
    approved_raw = "".join([p.decode() if isinstance(p, bytes) else p async for p in approved.body_iterator])
    assert "event: tool_call" in approved_raw
    assert "event: agent_handoff" in approved_raw
    assert "event: tool_result" in approved_raw
    assert any("External A2A Agent 'Companion Analyst'" in m for m in captured_memories)
