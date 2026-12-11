from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.v1.routes import api_keys as api_key_routes
from app.api.v1.routes import workspaces as workspace_routes
from app.auth.dependencies import get_current_user
from app.auth.principal import (
    Principal,
    check_and_record_api_key_usage,
    resolve_principal_bin_write_access,
)
from app.core.errors import ForbiddenError, TooManyRequestsError
from app.db.session import get_db_session
from app.main import create_app
from app.models.api_key import ApiKey
from app.models.bin import Bin
from app.models.user import User
from app.models.workspace import WorkspaceAuditEvent


@pytest.mark.asyncio
async def test_viewer_cannot_mint_write_api_key_and_readonly_bin_denied(monkeypatch) -> None:
    user = User(id=uuid4(), clerk_user_id="usr_viewer", email="viewer@example.com")
    ws_id = uuid4()
    bin_id = uuid4()
    ws_bin = Bin(id=bin_id, user_id=uuid4(), title="Shared", vector_namespace="ns_shared", workspace_id=ws_id)

    class FakeSession:
        def add(self, obj: object) -> None:
            if getattr(obj, "id", None) is None and hasattr(obj, "id"):
                obj.id = uuid4()

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

    async def viewer_member(*_args, **_kwargs):
        return SimpleNamespace(role="viewer")

    monkeypatch.setattr(api_key_routes, "require_workspace_member", viewer_member)

    with pytest.raises(ForbiddenError, match="viewers cannot create API keys with write scope"):
        await api_key_routes.create_api_key(
            payload=api_key_routes.ApiKeyCreateRequest(name="Write Attempt", scopes=["read", "write"]),
            current_user=user,
            session=FakeSession(),  # type: ignore[arg-type]
            workspace_id=ws_id,
        )

    # Editor who only has read access on a restricted bin also cannot mint a write key for that bin.
    async def editor_member(*_args, **_kwargs):
        return SimpleNamespace(role="editor")

    async def accessible_bins(*_args, **_kwargs):
        return [ws_bin]

    async def no_writable_bins(*_args, **_kwargs):
        return []

    monkeypatch.setattr(api_key_routes, "require_workspace_member", editor_member)
    monkeypatch.setattr(api_key_routes, "list_accessible_bins", accessible_bins)
    monkeypatch.setattr(api_key_routes, "list_writable_bins", no_writable_bins)

    with pytest.raises(ForbiddenError, match="write access to every selected bin"):
        await api_key_routes.create_api_key(
            payload=api_key_routes.ApiKeyCreateRequest(
                name="Restricted Write",
                scopes=["read", "write"],
                allowed_bin_ids=[bin_id],
            ),
            current_user=user,
            session=FakeSession(),  # type: ignore[arg-type]
            workspace_id=ws_id,
        )

    # When editor has write access on the bin, write + a2a:delegate key with budgets succeeds.
    async def writable_bins(*_args, **_kwargs):
        return [ws_bin]

    monkeypatch.setattr(api_key_routes, "list_writable_bins", writable_bins)
    created = await api_key_routes.create_api_key(
        payload=api_key_routes.ApiKeyCreateRequest(
            name="Agent Write Key",
            scopes=["read", "write", "a2a:delegate"],
            allowed_bin_ids=[bin_id],
            max_requests_per_day=250,
            max_cost_usd_per_day=5.5,
        ),
        current_user=user,
        session=FakeSession(),  # type: ignore[arg-type]
        workspace_id=ws_id,
    )
    assert sorted(created.scopes) == ["a2a:delegate", "read", "write"]
    assert created.max_requests_per_day == 250
    assert created.max_cost_usd_per_day == pytest.approx(5.5)
    assert created.requests_today == 0
    assert created.cost_usd_today == 0.0


@pytest.mark.asyncio
async def test_resolve_principal_bin_write_access_enforces_scope_and_allowlist(monkeypatch) -> None:
    user_id = uuid4()
    ws_id = uuid4()
    bin_id = uuid4()
    other_bin_id = uuid4()
    writable_bin = Bin(id=bin_id, user_id=user_id, title="Docs", vector_namespace="ns_docs", workspace_id=ws_id)

    readonly_principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read"}),
        allowed_bin_ids=frozenset({bin_id}),
        api_key_id=uuid4(),
        actor_label="api_key:srk_ro",
    )
    with pytest.raises(ForbiddenError) as exc_info:
        await resolve_principal_bin_write_access(object(), readonly_principal, bin_id=bin_id)  # type: ignore[arg-type]
    assert exc_info.value.code == "scope_denied"

    write_principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=ws_id,
        scopes=frozenset({"read", "write"}),
        allowed_bin_ids=frozenset({bin_id}),
        api_key_id=uuid4(),
        actor_label="api_key:srk_rw",
    )
    with pytest.raises(ForbiddenError, match="outside your authorized scope"):
        await resolve_principal_bin_write_access(object(), write_principal, bin_id=other_bin_id)  # type: ignore[arg-type]

    async def fake_require_bin_access(_session, *, bin_id, user_id, write=False, manage=False):
        assert write is True
        return writable_bin

    monkeypatch.setattr("app.auth.principal.require_bin_access", fake_require_bin_access)
    resolved = await resolve_principal_bin_write_access(object(), write_principal, bin_id=bin_id)  # type: ignore[arg-type]
    assert resolved.id == bin_id


@pytest.mark.asyncio
async def test_api_key_budget_caps_and_utc_midnight_reset() -> None:
    key_id = uuid4()
    user_id = uuid4()
    today = date(2026, 12, 11)
    tomorrow = today + timedelta(days=1)

    record = ApiKey(
        id=key_id,
        workspace_id=None,
        created_by=user_id,
        name="Capped Key",
        key_prefix="srk_capped12",
        key_hash="a" * 64,
        scopes=["read"],
        max_requests_per_day=2,
        max_cost_usd_per_day=Decimal("0.050000"),
        requests_today=0,
        cost_usd_today=Decimal("0"),
        usage_window_date=today,
    )
    principal = Principal(
        kind="api_key",
        user_id=user_id,
        workspace_id=None,
        scopes=frozenset({"read"}),
        api_key_id=key_id,
        actor_label="api_key:srk_capped12",
    )

    class FakeSession:
        def __init__(self) -> None:
            self.commits = 0

        async def scalar(self, _stmt):
            return record

        async def commit(self) -> None:
            self.commits += 1

    session = FakeSession()

    # First two requests succeed.
    await check_and_record_api_key_usage(session, principal, today=today)  # type: ignore[arg-type]
    assert record.requests_today == 1
    await check_and_record_api_key_usage(
        session, principal, increment_request=False, estimated_cost_usd=0.02, today=today
    )  # type: ignore[arg-type]
    assert record.cost_usd_today == Decimal("0.020000")

    await check_and_record_api_key_usage(session, principal, today=today)  # type: ignore[arg-type]
    assert record.requests_today == 2

    # Third request exceeds max_requests_per_day -> 429 api_key_budget_exceeded.
    with pytest.raises(TooManyRequestsError) as req_exc:
        await check_and_record_api_key_usage(session, principal, today=today)  # type: ignore[arg-type]
    assert req_exc.value.status_code == 429
    assert req_exc.value.code == "api_key_budget_exceeded"
    assert req_exc.value.details and req_exc.value.details["limit_type"] == "max_requests_per_day"

    # Raise request limit, exceed USD cap -> 429 api_key_budget_exceeded.
    record.max_requests_per_day = 100
    await check_and_record_api_key_usage(
        session, principal, increment_request=False, estimated_cost_usd=0.035, today=today
    )  # type: ignore[arg-type]
    assert record.cost_usd_today == Decimal("0.055000")
    with pytest.raises(TooManyRequestsError) as cost_exc:
        await check_and_record_api_key_usage(session, principal, today=today)  # type: ignore[arg-type]
    assert cost_exc.value.status_code == 429
    assert cost_exc.value.code == "api_key_budget_exceeded"
    assert cost_exc.value.details and cost_exc.value.details["limit_type"] == "max_cost_usd_per_day"

    # Next UTC day resets both counters cleanly and allows new requests.
    await check_and_record_api_key_usage(session, principal, today=tomorrow)  # type: ignore[arg-type]
    assert record.usage_window_date == tomorrow
    assert record.requests_today == 1
    assert record.cost_usd_today == Decimal("0")


def test_agent_audit_filters_on_workspace_activity_and_api_keys_audit(monkeypatch) -> None:
    user = User(id=uuid4(), clerk_user_id="usr_audit", email="audit@example.com")
    ws_id = uuid4()
    captured_sql: list[str] = []

    sample_events = [
        WorkspaceAuditEvent(
            id=uuid4(),
            workspace_id=ws_id,
            actor_id=user.id,
            action="mcp.tool_called",
            resource_type="mcp_tool",
            resource_id=str(uuid4()),
            details={"tool": "ask_bins", "actor": "api_key:srk_abc"},
            created_at=datetime.now(UTC),
        ),
    ]

    class FakeSession:
        async def scalars(self, stmt):
            captured_sql.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
            return sample_events

    async def fake_member(*_args, **_kwargs):
        return SimpleNamespace(role="owner")

    monkeypatch.setattr(workspace_routes, "require_workspace_member", fake_member)
    monkeypatch.setattr(api_key_routes, "require_workspace_member", fake_member)

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        resp = client.get(
            f"/api/v1/workspaces/{ws_id}/activity",
            params={"actor_type": "agent", "action_prefix": "mcp."},
        )
        assert resp.status_code == 200
        assert len(resp.json()) == 1
        assert resp.json()[0]["action"] == "mcp.tool_called"
        assert "mcp.%" in captured_sql[-1]
        assert "a2a.%" in captured_sql[-1]

        user_resp = client.get(
            f"/api/v1/workspaces/{ws_id}/activity",
            params={"actor_type": "user"},
        )
        assert user_resp.status_code == 200
        assert "NOT (" in captured_sql[-1]

        key_audit = client.get(
            "/api/v1/api-keys/audit",
            headers={"X-Workspace-ID": str(ws_id)},
            params={"action_prefix": "mcp."},
        )
        assert key_audit.status_code == 200
        assert key_audit.json()[0]["action"] == "mcp.tool_called"
        assert "api_key.%" in captured_sql[-1]
