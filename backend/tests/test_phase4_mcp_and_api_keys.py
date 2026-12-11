from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.v1.routes import api_keys as api_key_routes
from app.auth.dependencies import get_current_user
from app.auth.principal import (
    Principal,
    generate_api_key,
    get_current_principal,
    hash_api_key,
    resolve_principal_from_bearer,
)
from app.core.errors import ForbiddenError, UnauthorizedError
from app.db.session import get_db_session
from app.main import create_app
from app.mcp import tools as mcp_tools
from app.models.api_key import ApiKey
from app.models.bin import Bin
from app.models.user import User
from app.models.workspace import WorkspaceAuditEvent
from app.pipeline.graph import build_graph_runtime
from app.pipeline.state import Citation, RetrievalMode
from app.router.embedding_router import EmbeddingRouter
from app.services.ingestion.vector_index import InMemoryVectorIndex, VectorPayload


def test_generate_api_key_format_and_sha256_hash() -> None:
    raw, prefix, digest = generate_api_key()
    assert raw.startswith("srk_")
    assert prefix == raw[:12]
    assert len(digest) == 64
    assert digest == hash_api_key(raw)
    assert raw != digest


@pytest.mark.asyncio
async def test_resolve_principal_validates_revoked_expired_and_workspace(monkeypatch) -> None:
    user_id = uuid4()
    ws_id = uuid4()
    other_ws_id = uuid4()
    bin_id = uuid4()
    raw_key, prefix, key_hash = generate_api_key()
    active_user = User(id=user_id, clerk_user_id="usr_key_owner", email="owner@example.com", is_active=True)

    key_record = ApiKey(
        id=uuid4(),
        workspace_id=ws_id,
        created_by=user_id,
        name="Cursor MCP",
        key_prefix=prefix,
        key_hash=key_hash,
        scopes=["read"],
        allowed_bin_ids=[str(bin_id)],
        expires_at=datetime.now(UTC) + timedelta(days=30),
        revoked_at=None,
    )

    class FakeSession:
        def __init__(self) -> None:
            self.commits = 0

        async def scalar(self, stmt):
            sql = str(stmt)
            if "FROM api_keys" in sql:
                return key_record
            if "FROM users" in sql:
                return active_user
            return None

        async def commit(self) -> None:
            self.commits += 1

    async def fake_member(*_args, **_kwargs):
        return SimpleNamespace(role="editor")

    monkeypatch.setattr("app.auth.principal.require_workspace_member", fake_member)

    session = FakeSession()
    principal = await resolve_principal_from_bearer(session, raw_token=raw_key, workspace_id_header=ws_id)  # type: ignore[arg-type]
    assert principal.kind == "api_key"
    assert principal.user_id == user_id
    assert principal.workspace_id == ws_id
    assert principal.allowed_bin_ids == frozenset({bin_id})
    assert principal.has_scope("read") is True
    assert principal.has_scope("write") is False
    assert key_record.last_used_at is not None

    # Mismatched workspace header is rejected.
    with pytest.raises(ForbiddenError):
        await resolve_principal_from_bearer(session, raw_token=raw_key, workspace_id_header=other_ws_id)  # type: ignore[arg-type]

    # Expired key is rejected.
    key_record.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    with pytest.raises(UnauthorizedError):
        await resolve_principal_from_bearer(session, raw_token=raw_key)  # type: ignore[arg-type]

    # Revoked key is rejected.
    key_record.expires_at = None
    key_record.revoked_at = datetime.now(UTC)
    with pytest.raises(UnauthorizedError):
        await resolve_principal_from_bearer(session, raw_token=raw_key)  # type: ignore[arg-type]


def test_api_keys_crud_one_time_secret_and_audit(monkeypatch) -> None:
    user = User(id=uuid4(), clerk_user_id="usr_keys_api", email="keys@example.com")
    ws_id = uuid4()
    bin_id = uuid4()
    ws_bin = Bin(id=bin_id, user_id=user.id, title="Engineering", vector_namespace="ns_eng", workspace_id=ws_id)
    stored: list[object] = []

    class FakeSession:
        def add(self, obj: object) -> None:
            if getattr(obj, "id", None) is None and hasattr(obj, "id"):
                obj.id = uuid4()
            stored.append(obj)

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def scalars(self, _stmt):
            return [obj for obj in stored if isinstance(obj, ApiKey)]

        async def scalar(self, _stmt):
            keys = [obj for obj in stored if isinstance(obj, ApiKey)]
            return keys[0] if keys else None

    async def fake_member(*_args, **_kwargs):
        return SimpleNamespace(role="owner")

    async def fake_accessible_bins(*_args, **_kwargs):
        return [ws_bin]

    monkeypatch.setattr(api_key_routes, "require_workspace_member", fake_member)
    monkeypatch.setattr(api_key_routes, "list_accessible_bins", fake_accessible_bins)

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        # Unknown scope rejected by Pydantic AllowedScope Literal.
        bad_scope = client.post(
            "/api/v1/api-keys",
            headers={"X-Workspace-ID": str(ws_id)},
            json={"name": "Bad", "scopes": ["admin"]},
        )
        assert bad_scope.status_code == 422

        # Creating a valid key returns plaintext once and audits creation.
        created = client.post(
            "/api/v1/api-keys",
            headers={"X-Workspace-ID": str(ws_id)},
            json={"name": "Claude Desktop", "allowed_bin_ids": [str(bin_id)], "expires_in_days": 30},
        )
        assert created.status_code == 201
        body = created.json()
        assert body["api_key"].startswith("srk_")
        assert body["key_prefix"] == body["api_key"][:12]
        assert body["allowed_bin_ids"] == [str(bin_id)]

        # Listing keys NEVER exposes plaintext or hash.
        listed = client.get("/api/v1/api-keys", headers={"X-Workspace-ID": str(ws_id)})
        assert listed.status_code == 200
        assert body["api_key"] not in listed.text
        assert listed.json()[0]["key_prefix"] == body["key_prefix"]

        # Revoking marks revoked_at and audits revocation.
        revoked = client.delete(f"/api/v1/api-keys/{body['id']}", headers={"X-Workspace-ID": str(ws_id)})
        assert revoked.status_code == 204
        audits = [obj for obj in stored if isinstance(obj, WorkspaceAuditEvent)]
        assert [a.action for a in audits] == ["api_key.created", "api_key.revoked"]


def test_mcp_streamable_http_protocol_and_all_four_tools(monkeypatch) -> None:
    user_id = uuid4()
    ws_id = uuid4()
    bin_id = uuid4()
    item_id = uuid4()
    api_key_id = uuid4()

    principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read"}),
        allowed_bin_ids=frozenset({bin_id}),
        api_key_id=api_key_id,
        actor_label="api_key:srk_test1234",
    )
    authorized_bin = Bin(
        id=bin_id,
        user_id=user_id,
        title="Runbooks",
        description="SRE runbooks",
        vector_namespace="ns_mcp_runbooks",
        workspace_id=ws_id,
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=8,
    )
    audits: list[WorkspaceAuditEvent] = []

    class FakeSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, WorkspaceAuditEvent):
                audits.append(obj)

        async def commit(self) -> None:
            return None

    async def fake_resolve_bins(_session, _principal, *, requested_bin_ids=None):
        if requested_bin_ids is not None and any(bid != bin_id for bid in requested_bin_ids):
            raise ForbiddenError(message="One or more requested bins are outside your authorized scope")
        return [authorized_bin]

    vector_index = InMemoryVectorIndex()
    embed_router = EmbeddingRouter()

    async def fake_get_preview(_session, *, bin_id, item_id, **_kwargs):
        return {
            "id": item_id,
            "bin_id": bin_id,
            "name": "failover.md",
            "version": 2,
            "created_at": datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
            "chunks": [{"chunk_id": "c1", "chunk_index": 0, "text": "Failover steps."}],
        }

    async def fake_invoke_search(*, runtime, query, selected_bins, retrieval_filters=None):
        _ = (runtime, retrieval_filters)
        return {
            "answer": f"Grounded answer for: {query}",
            "retrieval_mode": RetrievalMode.GROUNDED.value,
            "citations": [
                Citation(
                    item_name="failover.md",
                    chunk_excerpt="Failover steps.",
                    bin_title="Runbooks",
                    chunk_id="c1",
                    bin_id=bin_id,
                    item_id=item_id,
                    version=2,
                ).model_dump(mode="json")
            ],
            "bin_ids_used": [str(b.id) for b in selected_bins],
            "error": None,
        }

    # Seed one chunk in the in-memory vector index for search_bins.
    import asyncio

    vec, _ = asyncio.run(
        embed_router.embed_query(
            query="failover",
            selected_bins=[
                mcp_tools._to_selected_bins([authorized_bin])[0],
            ],
        )
    )
    asyncio.run(
        vector_index.upsert(
            namespace="ns_mcp_runbooks",
            vectors=[
                VectorPayload(
                    id="c1",
                    values=vec,
                    metadata={
                        "bin_id": str(bin_id),
                        "item_id": str(item_id),
                        "chunk_id": "c1",
                        "source_name": "failover.md",
                        "chunk_text": "Failover steps for primary Postgres.",
                        "version": 2,
                    },
                )
            ],
        )
    )

    monkeypatch.setattr(mcp_tools, "resolve_principal_bins", fake_resolve_bins)
    monkeypatch.setattr(mcp_tools, "get_document_preview", fake_get_preview)
    monkeypatch.setattr(mcp_tools, "invoke_knowledge_search", fake_invoke_search)
    monkeypatch.setattr(
        mcp_tools,
        "build_graph_runtime",
        lambda: build_graph_runtime(
            embedding_router=embed_router,
            vector_index=vector_index,
        ),
    )

    app = create_app()
    app.dependency_overrides[get_current_principal] = lambda: principal

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        # 1. initialize
        init_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_resp.status_code == 200
        assert init_resp.headers.get("Mcp-Session-Id")
        assert init_resp.json()["result"]["serverInfo"]["name"] == "self-rag-knowledge-os"

        # 2. notifications/initialized
        notif_resp = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert notif_resp.status_code == 202

        # 3. tools/list
        list_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = [t["name"] for t in list_resp.json()["result"]["tools"]]
        assert tool_names == ["list_bins", "search_bins", "ask_bins", "get_document"]
        assert all(t["annotations"]["readOnlyHint"] is True for t in list_resp.json()["result"]["tools"])

        # 4. list_bins
        bins_resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_bins", "arguments": {}}},
        )
        bins_data = bins_resp.json()["result"]["structuredContent"]
        assert bins_data["bins"][0]["title"] == "Runbooks"

        # 5. search_bins
        search_resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "search_bins", "arguments": {"query": "failover", "top_k": 3}},
            },
        )
        search_data = search_resp.json()["result"]["structuredContent"]
        assert search_data["results"][0]["item_name"] == "failover.md"

        # 6. ask_bins
        ask_resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "ask_bins", "arguments": {"question": "How do I fail over?"}},
            },
        )
        ask_data = ask_resp.json()["result"]["structuredContent"]
        assert ask_data["retrieval_mode"] == "grounded"
        assert len(ask_data["citations"]) == 1

        # 7. get_document
        doc_resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "get_document", "arguments": {"bin_id": str(bin_id), "item_id": str(item_id)}},
            },
        )
        doc_data = json.loads(doc_resp.json()["result"]["content"][0]["text"])
        assert doc_data["name"] == "failover.md"

        # 8. Unauthorized bin_id returns MCP isError=True
        denied_resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "search_bins", "arguments": {"query": "secret", "bin_ids": [str(uuid4())]}},
            },
        )
        assert denied_resp.json()["result"]["isError"] is True
        assert "authorized scope" in denied_resp.json()["result"]["content"][0]["text"]

        # Workspace audit events recorded for each successful MCP tool call.
        assert [a.details["tool"] for a in audits] == ["list_bins", "search_bins", "ask_bins", "get_document"]

        # 9. Invalid top_k returns JSON-RPC -32602 (never opaque 500)
        bad_top_k = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "search_bins", "arguments": {"query": "failover", "top_k": True}},
            },
        )
        assert bad_top_k.json()["error"]["code"] == -32602

        # 10. Arbitrary JSON-RPC notification returns 202 Accepted
        cancel_notif = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
        )
        assert cancel_notif.status_code == 202


@pytest.mark.asyncio
async def test_empty_allowed_bin_ids_never_bypasses_authorization() -> None:
    from app.auth.principal import resolve_principal_bins

    empty_scope_principal = Principal(
        kind="api_key",
        user_id=uuid4(),
        workspace_id=None,
        scopes=frozenset({"read"}),
        allowed_bin_ids=frozenset(),
        api_key_id=uuid4(),
        actor_label="api_key:srk_empty",
    )

    class DummySession:
        pass

    assert await resolve_principal_bins(DummySession(), empty_scope_principal) == []  # type: ignore[arg-type]
    with pytest.raises(ForbiddenError):
        await resolve_principal_bins(DummySession(), empty_scope_principal, requested_bin_ids=[uuid4()])  # type: ignore[arg-type]

