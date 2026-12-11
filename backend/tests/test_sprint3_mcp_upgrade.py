from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from app.auth.principal import Principal, get_current_principal
from app.core.errors import ForbiddenError
from app.db.session import get_db_session
from app.main import create_app
from app.mcp import server as mcp_server
from app.mcp import tools as mcp_tools
from app.models.api_key import ApiKey
from app.models.bin import Bin
from app.models.ingestion_job import IngestionStatus
from app.models.item import Item, ItemSourceType
from app.models.workspace import WorkspaceAuditEvent


def test_mcp_stateful_sessions_sse_and_delete(monkeypatch) -> None:
    mcp_server._MCP_SESSIONS.clear()
    user_a = uuid4()
    user_b = uuid4()
    ws_id = uuid4()
    key_a = uuid4()

    active_principal = Principal(
        kind="api_key",
        user_id=user_a,
        workspace_id=ws_id,
        scopes=frozenset({"read"}),
        api_key_id=key_a,
        actor_label="api_key:srk_a",
    )
    other_principal = Principal(
        kind="api_key",
        user_id=user_b,
        workspace_id=ws_id,
        scopes=frozenset({"read"}),
        api_key_id=uuid4(),
        actor_label="api_key:srk_b",
    )

    current = {"p": active_principal}

    class FakeSession:
        async def scalar(self, _stmt):
            return None

        async def commit(self) -> None:
            return None

    app = create_app()
    app.dependency_overrides[get_current_principal] = lambda: current["p"]

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        # 1. Initialize creates stateful session and advertises resources + prompts + tools.
        init_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_resp.status_code == 200
        sid = init_resp.headers["Mcp-Session-Id"]
        caps = init_resp.json()["result"]["capabilities"]
        assert "tools" in caps and "resources" in caps and "prompts" in caps

        # 2. Valid session works on POST /mcp.
        ping_ok = client.post(
            "/mcp",
            headers={"Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
        )
        assert ping_ok.status_code == 200
        assert ping_ok.json()["result"] == {}

        # 3. Unknown session returns 404.
        unknown = client.post(
            "/mcp",
            headers={"Mcp-Session-Id": "nonexistent-session"},
            json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
        )
        assert unknown.status_code == 404

        # 4. Foreign principal cannot hijack session -> 401.
        current["p"] = other_principal
        hijack = client.post(
            "/mcp",
            headers={"Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
        )
        assert hijack.status_code == 401

        # 5. GET /mcp without Accept: text/event-stream -> 405; with Accept + valid session -> SSE stream.
        current["p"] = active_principal
        no_sse = client.get("/mcp", headers={"Mcp-Session-Id": sid, "Accept": "application/json"})
        assert no_sse.status_code == 405

        with client.stream(
            "GET",
            "/mcp?max_heartbeats=0",
            headers={"Mcp-Session-Id": sid, "Accept": "text/event-stream"},
        ) as sse_resp:
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers["content-type"]
            body = "".join(sse_resp.iter_text())
            assert ": mcp-sse-connected" in body

        # 6. DELETE /mcp terminates session; reuse fails with 404.
        deleted = client.delete("/mcp", headers={"Mcp-Session-Id": sid})
        assert deleted.status_code == 204

        after_delete = client.post(
            "/mcp",
            headers={"Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 5, "method": "ping"},
        )
        assert after_delete.status_code == 404


def test_mcp_resources_and_prompts_with_rbac(monkeypatch) -> None:
    user_id = uuid4()
    ws_id = uuid4()
    bin_id = uuid4()
    other_bin_id = uuid4()
    item_id = uuid4()

    principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read"}),
        allowed_bin_ids=frozenset({bin_id}),
        api_key_id=uuid4(),
        actor_label="api_key:srk_res",
    )
    authorized_bin = Bin(id=bin_id, user_id=user_id, title="Runbooks", vector_namespace="ns_rb", workspace_id=ws_id)
    doc_item = Item(
        id=item_id,
        user_id=user_id,
        bin_id=bin_id,
        source_type=ItemSourceType.TEXT,
        source_name="incident-checklist.md",
        current_version=3,
    )
    audits: list[WorkspaceAuditEvent] = []

    class FakeSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, WorkspaceAuditEvent):
                audits.append(obj)

        async def scalar(self, _stmt):
            return None

        async def scalars(self, _stmt):
            return [doc_item]

        async def commit(self) -> None:
            return None

    async def fake_resolve_bins(_session, _principal, *, requested_bin_ids=None):
        if requested_bin_ids and any(bid != bin_id for bid in requested_bin_ids):
            raise ForbiddenError(message="Requested bin is outside your authorized scope")
        return [authorized_bin]

    async def fake_preview(_session, *, bin_id, item_id, **_kwargs):
        return {
            "id": item_id,
            "bin_id": bin_id,
            "name": "incident-checklist.md",
            "version": 3,
            "updated_at": datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
            "chunks": [
                {"chunk_id": "c1", "chunk_index": 0, "text": "Step 1: Page on-call."},
                {"chunk_id": "c2", "chunk_index": 1, "text": "Step 2: Check Postgres replication lag."},
            ],
        }

    monkeypatch.setattr(mcp_tools, "resolve_principal_bins", fake_resolve_bins)
    monkeypatch.setattr(mcp_tools, "get_document_preview", fake_preview)

    app = create_app()
    app.dependency_overrides[get_current_principal] = lambda: principal

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        tpl_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "resources/templates/list"})
        assert tpl_resp.json()["result"]["resourceTemplates"][0]["uriTemplate"] == "atlas://bins/{bin_id}/docs/{item_id}"

        list_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
        resources = list_resp.json()["result"]["resources"]
        assert len(resources) == 1
        uri = resources[0]["uri"]
        assert uri == f"atlas://bins/{bin_id}/docs/{item_id}"

        read_resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": uri}},
        )
        content = read_resp.json()["result"]["contents"][0]
        assert content["mimeType"] == "text/markdown"
        assert "Step 1: Page on-call." in content["text"]
        assert content["_meta"]["bin_title"] == "Runbooks"
        assert content["_meta"]["version"] == 3

        # Unauthorized bin denied.
        denied = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "resources/read",
                "params": {"uri": f"atlas://bins/{other_bin_id}/docs/{item_id}"},
            },
        )
        assert denied.json()["error"]["code"] == -32000

        # Invalid URI format -> -32602.
        bad_uri = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "http://evil/doc"}},
        )
        assert bad_uri.json()["error"]["code"] == -32602

        # Prompts list & get.
        prompts_list = client.post("/mcp", json={"jsonrpc": "2.0", "id": 6, "method": "prompts/list"})
        names = [p["name"] for p in prompts_list.json()["result"]["prompts"]]
        assert names == ["grounded_qa", "strict_verification", "compare_sources"]

        prompt_get = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "prompts/get",
                "params": {"name": "strict_verification", "arguments": {"claim": "RPO is 5 minutes"}},
            },
        )
        msgs = prompt_get.json()["result"]["messages"]
        assert "verification_mode='strict'" in msgs[0]["content"]["text"]
        assert "RPO is 5 minutes" in msgs[0]["content"]["text"]

        # Missing required prompt argument -> -32602.
        missing_arg = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 8, "method": "prompts/get", "params": {"name": "grounded_qa", "arguments": {}}},
        )
        assert missing_arg.json()["error"]["code"] == -32602

        assert [a.action for a in audits] == ["mcp.resources_list", "mcp.resources_read"]


def test_mcp_write_tools_scope_gate_and_budget_enforcement(monkeypatch) -> None:
    user_id = uuid4()
    ws_id = uuid4()
    bin_id = uuid4()
    item_id = uuid4()
    job_id = uuid4()
    key_id = uuid4()

    api_key_record = ApiKey(
        id=key_id,
        workspace_id=ws_id,
        created_by=user_id,
        name="Agent RW Key",
        key_prefix="srk_rw123456",
        key_hash="b" * 64,
        scopes=["read", "write"],
        max_requests_per_day=3,
        max_cost_usd_per_day=Decimal("1.000000"),
        requests_today=0,
        cost_usd_today=Decimal("0"),
        usage_window_date=datetime.now(UTC).date(),
    )

    ro_principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read"}),
        allowed_bin_ids=frozenset({bin_id}),
        api_key_id=key_id,
        actor_label="api_key:srk_ro",
    )
    rw_principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read", "write"}),
        allowed_bin_ids=frozenset({bin_id}),
        api_key_id=key_id,
        actor_label="api_key:srk_rw123456",
    )
    current = {"p": ro_principal}
    target_bin = Bin(
        id=bin_id,
        user_id=user_id,
        title="Notes",
        vector_namespace="ns_notes",
        workspace_id=ws_id,
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=8,
    )
    audits: list[WorkspaceAuditEvent] = []
    dispatched: list[object] = []

    class FakeSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, WorkspaceAuditEvent):
                audits.append(obj)

        async def scalar(self, _stmt):
            return api_key_record

        async def commit(self) -> None:
            return None

    async def fake_write_access(_session, principal, *, bin_id):
        if not principal.has_scope("write"):
            raise ForbiddenError(code="scope_denied", message="Principal lacks 'write' scope")
        return target_bin

    async def fake_queue_text(_session, *, user, bin_record, text, source_name):
        return SimpleNamespace(
            item=SimpleNamespace(id=item_id, source_name=source_name, current_version=1),
            job=SimpleNamespace(id=job_id, status=IngestionStatus.QUEUED),
        )

    async def fake_update_text(_session, *, user_id, bin_id, item_id, text, mode, change_note):
        return SimpleNamespace(
            item=SimpleNamespace(id=item_id, current_version=2, change_note=change_note),
            job=SimpleNamespace(id=job_id, status=IngestionStatus.QUEUED),
        )

    async def fake_dispatch(jid):
        dispatched.append(jid)
        return True

    async def fake_resolve_bins(_session, _principal, *, requested_bin_ids=None):
        return [target_bin]

    async def fake_invoke_search(**kwargs):
        assert kwargs.get("verification_mode") == "strict"
        return {
            "answer": "Verified answer [1].",
            "retrieval_mode": "grounded",
            "grounded": True,
            "abstained": False,
            "verification_mode": "strict",
            "confidence": 0.92,
            "citations": [{"item_name": "note.md", "chunk_excerpt": "fact"}],
            "bin_ids_used": [str(bin_id)],
            "estimated_cost_usd": 0.0125,
            "error": None,
        }

    monkeypatch.setattr(mcp_tools, "resolve_principal_bin_write_access", fake_write_access)
    monkeypatch.setattr(mcp_tools, "resolve_principal_bins", fake_resolve_bins)
    monkeypatch.setattr(mcp_tools, "queue_text_ingestion", fake_queue_text)
    monkeypatch.setattr(mcp_tools, "update_document_text_version", fake_update_text)
    monkeypatch.setattr(mcp_tools, "dispatch_ingestion_job", fake_dispatch)
    monkeypatch.setattr(mcp_tools, "invoke_knowledge_search", fake_invoke_search)

    app = create_app()
    app.dependency_overrides[get_current_principal] = lambda: current["p"]

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        # Read-only key does NOT list write tools and is denied on direct tools/call.
        ro_tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert "ingest_text" not in [t["name"] for t in ro_tools.json()["result"]["tools"]]

        denied_write = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ingest_text", "arguments": {"bin_id": str(bin_id), "text": "hello"}},
            },
        )
        assert denied_write.json()["result"]["isError"] is True
        assert "write" in denied_write.json()["result"]["content"][0]["text"].lower()
        assert api_key_record.requests_today == 0  # scope denial doesn't consume budget

        # Switch to write-scoped key.
        current["p"] = rw_principal
        rw_tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        rw_names = [t["name"] for t in rw_tools.json()["result"]["tools"]]
        assert "ingest_text" in rw_names and "append_document" in rw_names

        # Request 1: ingest_text
        ingested = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "ingest_text",
                    "arguments": {"bin_id": str(bin_id), "text": "# Runbook", "source_name": "rb.md"},
                },
            },
        )
        ing_data = ingested.json()["result"]["structuredContent"]
        assert ing_data["item_id"] == str(item_id)
        assert ing_data["status"] == "queued"

        # Request 2: append_document
        appended = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "append_document",
                    "arguments": {
                        "bin_id": str(bin_id),
                        "item_id": str(item_id),
                        "text": "Added section 2",
                        "change_note": "Add section 2",
                    },
                },
            },
        )
        app_data = appended.json()["result"]["structuredContent"]
        assert app_data["version"] == 2
        assert app_data["mode"] == "append"

        # Request 3: ask_bins (strict mode + records estimated_cost_usd)
        asked = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "ask_bins",
                    "arguments": {"question": "What is the policy?", "verification_mode": "strict"},
                },
            },
        )
        ask_data = asked.json()["result"]["structuredContent"]
        assert ask_data["grounded"] is True
        assert ask_data["abstained"] is False
        assert ask_data["verification_mode"] == "strict"
        assert ask_data["confidence"] == 0.92
        assert api_key_record.requests_today == 3
        assert api_key_record.cost_usd_today == Decimal("0.012500")

        # Request 4: exceeds max_requests_per_day=3 -> HTTP 429 JSON-RPC -32029!
        blocked = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "list_bins", "arguments": {}},
            },
        )
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == -32029

        assert [a.action for a in audits] == ["mcp.ingest_text", "mcp.append_document", "mcp.tool_called"]
        assert len(dispatched) == 2

        # DELETE /mcp enforces Origin validation just like POST / GET.
        bad_origin_delete = client.delete("/mcp", headers={"Origin": "https://evil.example.com"})
        assert bad_origin_delete.status_code == 403
