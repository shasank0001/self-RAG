from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.a2a import chat_delegation
from app.a2a import server as a2a_server
from app.auth.principal import Principal, get_current_principal
from app.db.session import get_db_session
from app.main import create_app
from app.mcp import tools as mcp_tools
from app.models.a2a import A2APeer, A2ATask
from app.models.api_key import ApiKey
from app.models.bin import Bin
from app.models.workspace import WorkspaceAuditEvent


@pytest.mark.asyncio
async def test_a2a_real_task_cancellation_and_no_overwrite_race(monkeypatch) -> None:
    user_id = uuid4()
    ws_id = uuid4()
    bin_id = uuid4()
    principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read"}),
        allowed_bin_ids=frozenset({bin_id}),
        api_key_id=uuid4(),
        actor_label="api_key:srk_cancel",
    )
    target_bin = Bin(
        id=bin_id,
        user_id=user_id,
        title="Docs",
        vector_namespace="ns_cancel",
        workspace_id=ws_id,
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=8,
    )

    started = asyncio.Event()
    cancelled_inside = False
    stored_tasks: list[A2ATask] = []

    class FakeSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, A2ATask):
                stored_tasks.append(obj)

        async def commit(self) -> None:
            return None

        async def scalar(self, _stmt):
            return None

    async def fake_resolve_bins(_session, _principal, *, requested_bin_ids=None):
        return [target_bin]

    async def slow_invoke(**_kwargs):
        nonlocal cancelled_inside
        started.set()
        try:
            await asyncio.sleep(30)
            return {"answer": "Should never complete", "error": None}
        except asyncio.CancelledError:
            cancelled_inside = True
            raise

    monkeypatch.setattr(a2a_server, "resolve_principal_bins", fake_resolve_bins)
    monkeypatch.setattr(a2a_server, "invoke_knowledge_search", slow_invoke)
    monkeypatch.setattr(a2a_server, "build_graph_runtime", lambda: SimpleNamespace())

    runner = asyncio.create_task(
        a2a_server._execute_a2a_message(
            FakeSession(),  # type: ignore[arg-type]
            principal=principal,
            params={"message": {"role": "user", "parts": [{"kind": "text", "text": "Slow question"}]}},
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert len(stored_tasks) == 1
    task_id = stored_tasks[0].id
    assert task_id in a2a_server._ACTIVE_A2A_TASKS

    canceled_live = a2a_server._mark_task_canceled(task_id)
    assert canceled_live is True

    result_task = await asyncio.wait_for(runner, timeout=2.0)
    assert cancelled_inside is True
    assert result_task.state == "canceled"
    assert task_id not in a2a_server._ACTIVE_A2A_TASKS
    assert task_id not in a2a_server._CANCELED_A2A_TASKS

    # Even if coroutine finishes cleanly AFTER cancel tombstone is set, state stays "canceled".
    async def fast_invoke_that_finishes_during_cancel(**_kwargs):
        active_id = stored_tasks[-1].id
        a2a_server._CANCELED_A2A_TASKS[active_id] = None
        return {"answer": "Late answer", "error": None}

    monkeypatch.setattr(a2a_server, "invoke_knowledge_search", fast_invoke_that_finishes_during_cancel)
    raced_task = await a2a_server._execute_a2a_message(
        FakeSession(),  # type: ignore[arg-type]
        principal=principal,
        params={"message": {"role": "user", "parts": [{"kind": "text", "text": "Race question"}]}},
    )
    assert raced_task.state == "canceled"


@pytest.mark.asyncio
async def test_a2a_context_id_injects_prior_turns_as_conversation_history(monkeypatch) -> None:
    user_id = uuid4()
    ws_id = uuid4()
    bin_id = uuid4()
    ctx_id = "thread-ctx-42"

    principal = Principal(
        kind="user",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read", "write", "a2a:delegate"}),
        actor_label=f"user:{user_id}",
    )
    target_bin = Bin(
        id=bin_id,
        user_id=user_id,
        title="Arch",
        vector_namespace="ns_arch",
        workspace_id=ws_id,
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=8,
    )
    # Returned in created_at DESC order as SQL query does.
    prior_tasks = [
        A2ATask(
            id=uuid4(),
            context_id=ctx_id,
            user_id=user_id,
            workspace_id=ws_id,
            state="completed",
            input_text="What port does Postgres use?",
            result_json={"answer": "Postgres defaults to port 5432."},
        ),
        A2ATask(
            id=uuid4(),
            context_id=ctx_id,
            user_id=user_id,
            workspace_id=ws_id,
            state="completed",
            input_text="Which database does Atlas use?",
            result_json={"answer": "Atlas runs on PostgreSQL 17."},
        ),
    ]
    captured_history: list[tuple[str, str]] = []

    class FakeSession:
        def add(self, _obj: object) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def scalar(self, _stmt):
            return None

        async def scalars(self, _stmt):
            return prior_tasks

    async def fake_resolve_bins(_session, _principal, *, requested_bin_ids=None):
        return [target_bin]

    async def fake_invoke(**kwargs):
        for msg in kwargs.get("conversation_history") or []:
            captured_history.append((msg.role, msg.content))
        return {
            "answer": "You can override it with POSTGRES_PORT.",
            "retrieval_mode": "grounded",
            "grounded": True,
            "abstained": False,
            "verification_mode": "balanced",
            "confidence": 0.9,
            "citations": [],
            "bin_ids_used": [str(bin_id)],
            "error": None,
        }

    monkeypatch.setattr(a2a_server, "resolve_principal_bins", fake_resolve_bins)
    monkeypatch.setattr(a2a_server, "invoke_knowledge_search", fake_invoke)
    monkeypatch.setattr(a2a_server, "build_graph_runtime", lambda: SimpleNamespace())

    task = await a2a_server._execute_a2a_message(
        FakeSession(),  # type: ignore[arg-type]
        principal=principal,
        params={
            "contextId": ctx_id,
            "message": {"role": "user", "parts": [{"kind": "text", "text": "How do I change it?"}]},
        },
    )
    assert task.state == "completed"
    assert task.context_id == ctx_id
    assert captured_history == [
        ("user", "Which database does Atlas use?"),
        ("assistant", "Atlas runs on PostgreSQL 17."),
        ("user", "What port does Postgres use?"),
        ("assistant", "Postgres defaults to port 5432."),
    ]


def test_dynamic_caller_scoped_agent_card_and_a2a_budget(monkeypatch) -> None:
    user_id = uuid4()
    ws_id = uuid4()
    bin_a = Bin(id=uuid4(), user_id=user_id, title="SRE Runbooks", description="On-call playbooks", vector_namespace="ns_a", workspace_id=ws_id)
    key_id = uuid4()

    principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read"}),
        allowed_bin_ids=frozenset({bin_a.id}),
        api_key_id=key_id,
        actor_label="api_key:srk_card",
    )
    capped_key = ApiKey(
        id=key_id,
        workspace_id=ws_id,
        created_by=user_id,
        name="Capped A2A Key",
        key_prefix="srk_card1234",
        key_hash="c" * 64,
        scopes=["read"],
        max_requests_per_day=1,
        requests_today=1,
        cost_usd_today=Decimal("0"),
        usage_window_date=datetime.now(UTC).date(),
    )

    class FakeSession:
        async def scalar(self, _stmt):
            return capped_key

        async def commit(self) -> None:
            return None

    async def fake_resolve_bearer(_session, *, raw_token, workspace_id_header=None):
        assert raw_token == "srk_valid_token"
        return principal

    async def fake_resolve_bins(_session, _principal, *, requested_bin_ids=None):
        return [bin_a]

    monkeypatch.setattr(a2a_server, "resolve_principal_from_bearer", fake_resolve_bearer)
    monkeypatch.setattr(a2a_server, "resolve_principal_bins", fake_resolve_bins)

    app = create_app()
    app.dependency_overrides[get_current_principal] = lambda: principal

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        # Public card has only default skills.
        pub = client.get("/.well-known/agent.json")
        assert pub.status_code == 200
        assert {s["id"] for s in pub.json()["skills"]} == {"knowledge_qa", "knowledge_search"}

        # Authenticated card dynamically appends caller's authorized bin skill.
        scoped = client.get(
            "/.well-known/agent-card.json",
            headers={"Authorization": "Bearer srk_valid_token", "X-Workspace-ID": str(ws_id)},
        )
        assert scoped.status_code == 200
        skill_ids = {s["id"] for s in scoped.json()["skills"]}
        assert f"bin:{bin_a.id}" in skill_ids
        bin_skill = next(s for s in scoped.json()["skills"] if s["id"] == f"bin:{bin_a.id}")
        assert bin_skill["name"] == "SRE Runbooks"

        # Invalid auth scheme returns 401.
        bad_auth = client.get("/.well-known/agent.json", headers={"Authorization": "Basic abc"})
        assert bad_auth.status_code == 401

        # A2A message/send blocked with HTTP 429 when daily key cap is reached.
        blocked = client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "message/send",
                "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "Hi"}]}},
            },
        )
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == -32029


def test_mcp_to_a2a_bridge_scope_gate_approval_and_delegation(monkeypatch) -> None:
    user_id = uuid4()
    ws_id = uuid4()
    peer_id = uuid4()

    ro_principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read"}),
        api_key_id=uuid4(),
        actor_label="api_key:srk_ro",
    )
    delegate_principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read", "a2a:delegate"}),
        api_key_id=uuid4(),
        actor_label="api_key:srk_del",
    )
    current = {"p": ro_principal}

    peer = A2APeer(
        id=peer_id,
        workspace_id=ws_id,
        created_by=user_id,
        name="Security Reviewer Agent",
        agent_card_url="http://companion-agent:8010/.well-known/agent.json",
        endpoint_url="http://companion-agent:8010/a2a",
        enabled=True,
        require_approval=True,
        capabilities_json={"streaming": True},
        skills_json=[{"id": "review", "name": "Code Review"}],
    )
    audits: list[WorkspaceAuditEvent] = []
    delegated_calls: list[str] = []

    class FakeSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, WorkspaceAuditEvent):
                audits.append(obj)

        async def scalar(self, _stmt):
            return None

        async def scalars(self, _stmt):
            return [peer]

        async def commit(self) -> None:
            return None

    async def fake_member(*_args, **_kwargs):
        return SimpleNamespace(role="editor")

    async def fake_load_peer(_session, *, peer_id, user_id, workspace_id):
        assert peer_id == peer.id
        return peer

    async def fake_execute_delegation(
        _session,
        *,
        peer,
        user_id,
        workspace_id,
        prompt,
        settings=None,
        source="chat",
        record_audit=True,
    ):
        assert source == "mcp"
        assert record_audit is False
        delegated_calls.append(prompt)
        return chat_delegation.ChatDelegationOutcome(
            peer_id=peer.id,
            peer_name=peer.name,
            status="ok",
            text="No critical vulnerabilities found.",
            summary="No critical vulnerabilities found.",
        )

    monkeypatch.setattr(mcp_tools, "require_workspace_member", fake_member)
    monkeypatch.setattr(mcp_tools, "load_accessible_peer_for_chat", fake_load_peer)
    monkeypatch.setattr(mcp_tools, "execute_chat_peer_delegation", fake_execute_delegation)

    app = create_app()
    app.dependency_overrides[get_current_principal] = lambda: current["p"]

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        # 1. Read-only key does NOT see bridge tools and cannot call delegate_to_agent.
        ro_list = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert "delegate_to_agent" not in [t["name"] for t in ro_list.json()["result"]["tools"]]

        denied = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "delegate_to_agent", "arguments": {"peer_id": str(peer_id), "prompt": "Audit auth"}},
            },
        )
        assert denied.json()["result"]["isError"] is True
        assert "a2a:delegate" in denied.json()["result"]["content"][0]["text"]

        # 2. Key with a2a:delegate sees list_agents & delegate_to_agent.
        current["p"] = delegate_principal
        del_list = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tool_names = [t["name"] for t in del_list.json()["result"]["tools"]]
        assert "list_agents" in tool_names and "delegate_to_agent" in tool_names

        # 3. list_agents returns peer metadata cleanly.
        agents_resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_agents", "arguments": {}}},
        )
        agents_data = agents_resp.json()["result"]["structuredContent"]
        assert len(agents_data["agents"]) == 1
        assert agents_data["agents"][0]["name"] == "Security Reviewer Agent"
        assert agents_data["agents"][0]["require_approval"] is True

        # 4. Autonomous API key CANNOT self-approve a peer with require_approval=True (even with approved=True).
        blocked_self_approve = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "delegate_to_agent",
                    "arguments": {"peer_id": str(peer_id), "prompt": "Audit auth", "approved": True},
                },
            },
        )
        assert blocked_self_approve.json()["result"]["isError"] is True
        assert blocked_self_approve.json()["result"]["structuredContent"]["code"] == "approval_required"
        assert delegated_calls == []

        # 5. Once peer is configured for autonomous delegation (require_approval=False), API key executes and audits.
        peer.require_approval = False
        ok = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "delegate_to_agent",
                    "arguments": {"peer_id": str(peer_id), "prompt": "Audit auth"},
                },
            },
        )
        assert ok.json()["result"]["isError"] is False
        ok_data = ok.json()["result"]["structuredContent"]
        assert ok_data["status"] == "ok"
        assert "No critical vulnerabilities" in ok_data["text"]
        assert delegated_calls == ["Audit auth"]
        assert [a.action for a in audits] == [
            "mcp.list_agents",
            "mcp.delegate_to_agent_blocked",
            "mcp.delegate_to_agent",
        ]


@pytest.mark.asyncio
async def test_a2a_context_history_filters_out_inaccessible_or_out_of_scope_bins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid4()
    allowed_bin = uuid4()
    secret_bin = uuid4()
    principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=None,
        scopes=frozenset({"read"}),
        allowed_bin_ids=frozenset({allowed_bin}),
        api_key_id=uuid4(),
        actor_label="api_key:srk_scoped",
    )

    t_allowed = A2ATask(
        id=uuid4(),
        user_id=user_id,
        workspace_id=None,
        context_id="ctx-shared",
        state="completed",
        input_text="Public question",
        result_json={"answer": "Public answer", "bin_ids_used": [str(allowed_bin)]},
        created_at=datetime.now(UTC),
    )
    t_secret = A2ATask(
        id=uuid4(),
        user_id=user_id,
        workspace_id=None,
        context_id="ctx-shared",
        state="completed",
        input_text="Secret HR question",
        result_json={"answer": "Top secret salary data", "bin_ids_used": [str(secret_bin)]},
        created_at=datetime.now(UTC),
    )

    class _FakeSession:
        async def scalars(self, _stmt):
            return [t_secret, t_allowed]

    async def fake_accessible(_session, *, user_id, bin_ids, workspace_id=None):
        return {allowed_bin, secret_bin}

    monkeypatch.setattr(a2a_server, "list_accessible_bin_ids", fake_accessible)
    history = await a2a_server._load_context_history(
        _FakeSession(),  # type: ignore[arg-type]
        principal=principal,
        context_id="ctx-shared",
    )
    contents = [m.content for m in history]
    assert "Public question" in contents
    assert "Public answer" in contents
    assert "Secret HR question" not in contents
    assert "Top secret salary data" not in contents
