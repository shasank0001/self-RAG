from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.v1.routes import (
    api_keys as api_key_routes,
    bins as bin_routes,
    messages as message_routes,
    workspaces as workspace_routes,
)
from app.auth.dependencies import get_current_user
from app.core.errors import ForbiddenError, NotFoundError
from app.db.session import get_db_session
from app.main import create_app
from app.models.chat_message import ChatMessage, MessageRole
from app.models.user import User


@pytest.mark.asyncio
async def test_list_messages_batches_workspace_bin_access_into_single_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid4()
    user_id = uuid4()
    workspace_id = uuid4()
    allowed_bin = uuid4()
    revoked_bin = uuid4()

    rows = [
        ChatMessage(
            id=uuid4(),
            session_id=session_id,
            user_id=user_id,
            role=MessageRole.ASSISTANT,
            content=f"msg-{idx}",
            bin_ids_used=[allowed_bin if idx % 2 == 0 else revoked_bin],
            retrieval_mode=None,
            citations=[],
            provider_metadata={},
            prompt_versions={},
        )
        for idx in range(10)
    ]

    class _FakeSession:
        async def execute(self, _stmt: Any) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

    lookup_calls: list[set[UUID]] = []

    async def fake_require_owner(_session: Any, *, session_id: UUID, owner_user_id: UUID) -> Any:
        return SimpleNamespace(id=session_id, workspace_id=workspace_id)

    async def fake_batch_accessible(_session: Any, *, user_id: UUID, bin_ids: Any, workspace_id: UUID | None) -> set[UUID]:
        lookup_calls.append(set(bin_ids))
        return {allowed_bin}

    monkeypatch.setattr(message_routes, "require_session_owner", fake_require_owner)
    monkeypatch.setattr(message_routes, "list_accessible_bin_ids", fake_batch_accessible)

    result = await message_routes.list_messages(
        session_id=session_id,
        session=_FakeSession(),  # type: ignore[arg-type]
        current_user=User(id=user_id, clerk_user_id="u-batch", email="batch@example.com"),
    )

    assert len(lookup_calls) == 1
    assert lookup_calls[0] == {allowed_bin, revoked_bin}
    assert len(result) == 10
    assert result[0].access_changed is False
    assert result[0].content == "msg-0"
    assert result[1].access_changed is True
    assert "unavailable" in result[1].content


@pytest.mark.asyncio
async def test_create_api_key_batches_allowed_bin_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    ws_id = uuid4()
    other_ws_id = uuid4()
    user = User(id=uuid4(), clerk_user_id="u-keys", email="keys@example.com")
    bin_a, bin_b = uuid4(), uuid4()
    batch_calls: list[list[UUID]] = []

    class _FakeSession:
        def add(self, obj: Any) -> None:
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

    async def fake_member(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(role="owner")

    async def fake_accessible(_session: Any, *, user_id: UUID, bin_ids: Any) -> list[Any]:
        batch_calls.append(list(bin_ids))
        return [
            SimpleNamespace(id=bin_a, workspace_id=ws_id),
            SimpleNamespace(id=bin_b, workspace_id=ws_id),
        ]

    monkeypatch.setattr(api_key_routes, "require_workspace_member", fake_member)
    monkeypatch.setattr(api_key_routes, "list_accessible_bins", fake_accessible)

    created = await api_key_routes.create_api_key(
        payload=api_key_routes.ApiKeyCreateRequest(name="Agent Key", allowed_bin_ids=[bin_a, bin_b, bin_a]),
        current_user=user,
        session=_FakeSession(),  # type: ignore[arg-type]
        workspace_id=ws_id,
    )
    assert len(batch_calls) == 1
    assert set(batch_calls[0]) == {bin_a, bin_b}
    assert created.allowed_bin_ids == [bin_a, bin_b]

    # Cross-workspace bin raises 403 ForbiddenError.
    async def fake_wrong_ws(_session: Any, *, user_id: UUID, bin_ids: Any) -> list[Any]:
        return [SimpleNamespace(id=bin_a, workspace_id=other_ws_id)]

    monkeypatch.setattr(api_key_routes, "list_accessible_bins", fake_wrong_ws)
    with pytest.raises(ForbiddenError):
        await api_key_routes.create_api_key(
            payload=api_key_routes.ApiKeyCreateRequest(name="Bad WS", allowed_bin_ids=[bin_a]),
            current_user=user,
            session=_FakeSession(),  # type: ignore[arg-type]
            workspace_id=ws_id,
        )

    # Missing bin raises 404 NotFoundError.
    async def fake_missing(_session: Any, *, user_id: UUID, bin_ids: Any) -> list[Any]:
        return []

    monkeypatch.setattr(api_key_routes, "list_accessible_bins", fake_missing)
    with pytest.raises(NotFoundError):
        await api_key_routes.create_api_key(
            payload=api_key_routes.ApiKeyCreateRequest(name="Missing", allowed_bin_ids=[bin_a]),
            current_user=user,
            session=_FakeSession(),  # type: ignore[arg-type]
            workspace_id=ws_id,
        )


@pytest.mark.asyncio
async def test_save_group_and_set_access_batch_member_and_group_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_id = uuid4()
    admin = User(id=uuid4(), clerk_user_id="u-admin", email="admin@example.com")
    m1, m2, m3 = uuid4(), uuid4(), uuid4()
    g1, g2 = uuid4(), uuid4()
    member_batches: list[set[UUID]] = []

    class _FakeSession:
        def __init__(self) -> None:
            self.scalar_queries = 0

        def add(self, _obj: Any) -> None:
            return None

        def add_all(self, _objs: Any) -> None:
            return None

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def refresh(self, _obj: Any) -> None:
            return None

        async def execute(self, _stmt: Any) -> Any:
            return SimpleNamespace()

        async def scalars(self, _stmt: Any) -> list[UUID]:
            self.scalar_queries += 1
            return [g1, g2]

    async def fake_lock(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(role="owner")

    async def fake_batch_members(_session: Any, _ws_id: UUID, user_ids: Any) -> set[UUID]:
        ids = set(user_ids)
        member_batches.append(ids)
        return ids

    monkeypatch.setattr(workspace_routes, "lock_workspace", fake_lock)
    monkeypatch.setattr(workspace_routes, "require_workspace_members", fake_batch_members)

    fake_session = _FakeSession()
    group = await workspace_routes.save_group(
        ws_id,
        workspace_routes.GroupInput(name="Platform", kind="department", user_ids=[m1, m2, m3]),
        fake_session,  # type: ignore[arg-type]
        admin,
    )
    assert len(member_batches) == 1
    assert member_batches[0] == {m1, m2, m3}
    assert set(group["user_ids"]) == {m1, m2, m3}

    # Verify set_access batches both user grants and group grants into 1 lookup each.
    now = datetime.now(UTC)
    bin_id = uuid4()
    bin_record = SimpleNamespace(
        id=bin_id,
        user_id=admin.id,
        workspace_id=ws_id,
        visibility="restricted",
        updated_at=now,
        title="Docs",
        description=None,
        vector_namespace="ns",
    )

    async def fake_require_bin(*_args: Any, **_kwargs: Any) -> Any:
        return bin_record

    async def fake_response_for(_session: Any, record: Any, _user: Any) -> Any:
        return bin_routes.BinResponse(
            id=record.id,
            user_id=record.user_id,
            title=record.title,
            description=record.description,
            vector_namespace=record.vector_namespace,
            workspace_id=record.workspace_id,
            visibility=record.visibility,
            can_edit=True,
            can_manage=True,
        )

    monkeypatch.setattr(bin_routes, "require_bin_access", fake_require_bin)
    monkeypatch.setattr(bin_routes, "lock_workspace", fake_lock)
    monkeypatch.setattr(bin_routes, "require_workspace_members", fake_batch_members)
    monkeypatch.setattr(bin_routes, "response_for", fake_response_for)

    member_batches.clear()
    await bin_routes.set_access(
        bin_id,
        bin_routes.AccessInput(
            visibility="restricted",
            expected_updated_at=now,
            grants=[
                bin_routes.GrantInput(user_id=m1, role="viewer"),
                bin_routes.GrantInput(user_id=m2, role="editor"),
                bin_routes.GrantInput(group_id=g1, role="viewer"),
                bin_routes.GrantInput(group_id=g2, role="editor"),
            ],
        ),
        fake_session,  # type: ignore[arg-type]
        admin,
    )
    assert len(member_batches) == 1
    assert member_batches[0] == {m1, m2}
    assert fake_session.scalar_queries == 1


@pytest.mark.parametrize(
    ("path", "invalid_query"),
    [
        ("/api/v1/sessions", "?limit=0"),
        ("/api/v1/sessions", "?limit=501"),
        ("/api/v1/sessions", "?offset=-1"),
        (f"/api/v1/sessions/{uuid4()}/messages", "?limit=1001"),
        (f"/api/v1/sessions/{uuid4()}/messages", "?offset=-5"),
        ("/api/v1/memories", "?limit=501"),
        ("/api/v1/connectors", "?limit=501"),
        ("/api/v1/api-keys", "?limit=501"),
    ],
)
def test_list_endpoints_enforce_pagination_bounds(path: str, invalid_query: str) -> None:
    user = User(id=uuid4(), clerk_user_id="u-page", email="page@example.com")
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user

    async def override_db():
        yield SimpleNamespace()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        res = client.get(f"{path}{invalid_query}")
        assert res.status_code == 422
