"""Real Postgres regressions for the company permission boundary."""

import asyncio
import hashlib
import json
import os
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import models  # noqa: F401
from app.api.v1.routes import bins, chat, documents, messages, sessions, workspaces
from app.core.errors import AppError
from app.models.bin import Bin
from app.models.chat_message import ChatMessage
from app.models.chat_session import ChatSession
from app.models.item import Item, ItemSourceType
from app.models.user import User
from app.models.workspace import (
    BinGrant,
    Workspace,
    WorkspaceGroup,
    WorkspaceGroupMember,
    WorkspaceInvitation,
    WorkspaceMember,
)
from app.pipeline.state import GraphState
from app.services.authorization import (
    bin_capabilities,
    require_bin_access,
    require_workspace_member,
    validate_session_bins,
)
from app.services.workspaces import utcnow


@pytest_asyncio.fixture
async def company():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to an isolated, migrated Postgres database")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    users, members, collections = {}, {}, {}
    async with factory() as session:
        for role in ("owner", "admin", "editor", "viewer", "outsider"):
            users[role] = User(
                id=uuid4(), clerk_user_id=f"company-{uuid4()}", email=f"{role}@example.com", is_active=True
            )
            session.add(users[role])
        await session.flush()
        workspace = Workspace(id=uuid4(), name="Company", created_by=users["owner"].id)
        other = Workspace(id=uuid4(), name="Other company", created_by=users["outsider"].id)
        session.add_all([workspace, other])
        await session.flush()
        for role in ("owner", "admin", "editor", "viewer"):
            members[role] = WorkspaceMember(
                id=uuid4(), workspace_id=workspace.id, user_id=users[role].id, role=role, active=True
            )
            session.add(members[role])
        session.add(WorkspaceMember(workspace_id=other.id, user_id=users["outsider"].id, role="owner", active=True))
        for visibility in ("private", "workspace", "restricted"):
            collections[visibility] = Bin(
                id=uuid4(),
                user_id=users["owner"].id,
                workspace_id=workspace.id,
                visibility=visibility,
                title=visibility,
                vector_namespace=str(uuid4()),
                embedding_provider="deterministic",
                embedding_model="review-model",
                embedding_dimensions=3,
            )
            session.add(collections[visibility])
        await session.commit()
    try:
        yield SimpleNamespace(
            factory=factory, users=users, members=members, bins=collections, workspace=workspace, other=other
        )
    finally:
        await chat.shutdown_chat_streams()
        async with factory() as session:
            await session.execute(delete(Workspace).where(Workspace.id.in_([workspace.id, other.id])))
            await session.execute(delete(User).where(User.id.in_([user.id for user in users.values()])))
            await session.commit()
        await engine.dispose()


@pytest.mark.parametrize("role", ["owner", "admin", "editor", "viewer", "outsider"])
@pytest.mark.parametrize("visibility", ["private", "workspace", "restricted"])
async def test_role_and_visibility_matrix(company, role, visibility):
    readable = (
        role == "owner"
        or (role == "admin" and visibility != "private")
        or (visibility == "workspace" and role != "outsider")
    )
    editable = readable and role != "viewer"
    manageable = role == "owner" or (role == "admin" and visibility != "private")
    async with company.factory() as session:
        if not readable:
            with pytest.raises(AppError) as denied:
                await require_bin_access(session, bin_id=company.bins[visibility].id, user_id=company.users[role].id)
            assert denied.value.status_code == 404
        else:
            record = await require_bin_access(
                session, bin_id=company.bins[visibility].id, user_id=company.users[role].id
            )
            assert await bin_capabilities(session, record, company.users[role].id) == (editable, manageable)
            if not editable:
                with pytest.raises(AppError) as denied:
                    await require_bin_access(session, bin_id=record.id, user_id=company.users[role].id, write=True)
                assert denied.value.status_code == 403


async def test_direct_and_group_grants_respect_role_ceiling_and_removal(company):
    record = company.bins["restricted"]
    async with company.factory() as session:
        group = WorkspaceGroup(id=uuid4(), workspace_id=company.workspace.id, name="Engineering", kind="department")
        session.add(group)
        await session.flush()
        session.add_all(
            [
                WorkspaceGroupMember(group_id=group.id, user_id=company.users["editor"].id),
                BinGrant(bin_id=record.id, group_id=group.id, role="editor"),
                BinGrant(bin_id=record.id, user_id=company.users["viewer"].id, role="editor"),
            ]
        )
        await session.commit()
        assert await bin_capabilities(session, record, company.users["editor"].id) == (True, False)
        assert await bin_capabilities(session, record, company.users["viewer"].id) == (False, False)
        await require_bin_access(session, bin_id=record.id, user_id=company.users["viewer"].id)
        await session.execute(delete(WorkspaceGroupMember).where(WorkspaceGroupMember.group_id == group.id))
        await session.commit()
        with pytest.raises(AppError):
            await require_bin_access(session, bin_id=record.id, user_id=company.users["editor"].id)


async def test_offboarding_cleans_grants_and_retains_documents(company):
    async with company.factory() as session:
        record = company.bins["restricted"]
        group = WorkspaceGroup(id=uuid4(), workspace_id=company.workspace.id, name="Project", kind="project")
        session.add(group)
        await session.flush()
        session.add_all(
            [
                WorkspaceGroupMember(group_id=group.id, user_id=company.users["editor"].id),
                BinGrant(bin_id=record.id, user_id=company.users["editor"].id, role="editor"),
            ]
        )
        await session.commit()
        await workspaces.remove_member(
            company.workspace.id, company.members["editor"].id, session, company.users["owner"]
        )
        assert await session.scalar(select(BinGrant.id).where(BinGrant.bin_id == record.id)) is None
        assert (
            await session.scalar(select(WorkspaceGroupMember.group_id).where(WorkspaceGroupMember.group_id == group.id))
            is None
        )
        assert await session.get(Bin, record.id) is not None
        with pytest.raises(AppError):
            await require_workspace_member(session, company.workspace.id, company.users["editor"].id)


async def test_last_owner_and_admin_ownership_escalation(company):
    async with company.factory() as session:
        with pytest.raises(AppError) as denied:
            await workspaces.update_member(
                company.workspace.id,
                company.members["owner"].id,
                workspaces.MemberInput(role="editor"),
                session,
                company.users["owner"],
            )
        assert denied.value.status_code == 409
        await session.rollback()
        with pytest.raises(AppError) as denied:
            await workspaces.update_member(
                company.workspace.id,
                company.members["editor"].id,
                workspaces.MemberInput(role="owner"),
                session,
                company.users["admin"],
            )
        assert denied.value.status_code == 403


async def test_concurrent_owner_demotions_leave_one_owner(company):
    async with company.factory() as session:
        member = await session.get(WorkspaceMember, company.members["admin"].id)
        member.role = "owner"
        await session.commit()

    async def demote(role):
        async with company.factory() as session:
            try:
                await workspaces.update_member(
                    company.workspace.id,
                    company.members[role].id,
                    workspaces.MemberInput(role="editor"),
                    session,
                    company.users[role],
                )
                return 200
            except AppError as exc:
                await session.rollback()
                return exc.status_code

    assert sorted(await asyncio.gather(demote("owner"), demote("admin"))) == [200, 409]


async def test_invitation_email_expiry_hash_reuse_and_existing_role(company, monkeypatch):
    async def emails(user):
        return {user.email}

    monkeypatch.setattr(workspaces, "verified_emails", emails)
    async with company.factory() as session:
        invite = await workspaces.create_invitation(
            company.workspace.id,
            workspaces.InvitationInput(email="EDITOR@example.com", role="admin"),
            session,
            company.users["owner"],
        )
        stored = await session.get(WorkspaceInvitation, invite["id"])
        assert stored.token_hash == hashlib.sha256(invite["token"].encode()).hexdigest()
        assert invite["token"] not in json.dumps(stored.__dict__, default=str)
        with pytest.raises(AppError) as wrong:
            await workspaces.accept_invitation(
                workspaces.TokenInput(token=invite["token"]), session, company.users["viewer"]
            )
        assert wrong.value.status_code == 403
        accepted = await workspaces.accept_invitation(
            workspaces.TokenInput(token=invite["token"]), session, company.users["editor"]
        )
        assert accepted["role"] == "editor"  # Existing members never gain roles by accepting links.
        with pytest.raises(AppError):
            await workspaces.accept_invitation(
                workspaces.TokenInput(token=invite["token"]), session, company.users["editor"]
            )
        invitation2 = await workspaces.create_invitation(
            company.workspace.id,
            workspaces.InvitationInput(email="viewer@example.com"),
            session,
            company.users["owner"],
        )
        stored2 = await session.get(WorkspaceInvitation, invitation2["id"])
        stored2.expires_at = utcnow() - timedelta(seconds=1)
        await session.commit()
        with pytest.raises(AppError):
            await workspaces.accept_invitation(
                workspaces.TokenInput(token=invitation2["token"]), session, company.users["viewer"]
            )


async def test_cross_company_grant_and_mixed_session_scope_are_denied(company):
    async with company.factory() as session:
        record = await session.get(Bin, company.bins["restricted"].id)
        with pytest.raises(AppError):
            await bins.set_access(
                record.id,
                bins.AccessInput(
                    visibility="restricted",
                    expected_updated_at=record.updated_at,
                    grants=[bins.GrantInput(user_id=company.users["outsider"].id)],
                ),
                session,
                company.users["owner"],
            )
        await session.rollback()
        with pytest.raises(AppError):
            await validate_session_bins(
                session, user_id=company.users["owner"].id, bin_ids=[company.bins["restricted"].id], workspace_id=None
            )


async def test_sharing_updates_reject_stale_forms(company):
    async with company.factory() as session:
        record = await session.get(Bin, company.bins["private"].id)
        original = record.updated_at
        await bins.set_access(
            record.id,
            bins.AccessInput(visibility="workspace", expected_updated_at=original),
            session,
            company.users["owner"],
        )
        with pytest.raises(AppError) as stale:
            await bins.set_access(
                record.id,
                bins.AccessInput(visibility="private", expected_updated_at=original),
                session,
                company.users["owner"],
            )
        assert stale.value.status_code == 409


async def test_history_replay_download_and_status_recheck_revoked_access(company):
    from app.services.ingestion.service import get_job_for_user
    from app.models.ingestion_job import IngestionJob, IngestionStatus

    async with company.factory() as session:
        record = await session.get(Bin, company.bins["workspace"].id)
        thread = ChatSession(
            id=uuid4(),
            workspace_id=company.workspace.id,
            user_id=company.users["editor"].id,
            title="My chat",
            initial_bin_ids=[record.id],
            last_active_bin_ids=[record.id],
        )
        item = Item(
            id=uuid4(),
            user_id=company.users["owner"].id,
            bin_id=record.id,
            source_name="secret.txt",
            source_type=ItemSourceType.TEXT,
            raw_text="secret source",
        )
        session.add_all([thread, item])
        await session.flush()
        assistant = ChatMessage(
            id=uuid4(),
            session_id=thread.id,
            user_id=company.users["editor"].id,
            role="assistant",
            content="secret answer",
            bin_ids_used=[record.id],
            citations=[{"chunk_excerpt": "secret source"}],
            provider_metadata={"stream": {"status": "completed", "events": []}},
            prompt_versions={},
        )
        job = IngestionJob(
            id=uuid4(),
            user_id=company.users["owner"].id,
            bin_id=record.id,
            item_id=item.id,
            source_name=item.source_name,
            status=IngestionStatus.SUCCEEDED,
            attempt_count=1,
            max_attempts=3,
        )
        session.add_all([assistant, job])
        await session.commit()
        assert (await messages.list_messages(thread.id, session, company.users["editor"]))[0].content == "secret answer"
        assert (await documents.list_documents(record.id, session, company.users["editor"], 0, 50))[0]["id"] == item.id
        assert (await get_job_for_user(session, user_id=company.users["editor"].id, job_id=job.id)).id == job.id
        record.visibility = "private"
        await session.commit()
        result = (await messages.list_messages(thread.id, session, company.users["editor"]))[0]
        assert result.access_changed and result.citations == [] and result.provider_metadata == {}
        assert "secret" not in result.model_dump_json()
        with pytest.raises(AppError):
            await chat._load_resume_events(
                session, current_user=company.users["editor"], session_id=thread.id, cursor=f"{assistant.id}:0"
            )
        with pytest.raises(AppError):
            await documents.download_document(record.id, item.id, session, company.users["editor"])
        with pytest.raises(AppError):
            await get_job_for_user(session, user_id=company.users["editor"].id, job_id=job.id)
        await session.rollback()


async def test_live_company_stream_stops_before_delivering_revoked_answer(company, monkeypatch):
    release = asyncio.Event()
    async with company.factory() as session:
        thread = ChatSession(
            id=uuid4(),
            workspace_id=company.workspace.id,
            user_id=company.users["editor"].id,
            title="Chat",
            initial_bin_ids=[],
            last_active_bin_ids=[company.bins["workspace"].id],
        )
        session.add(thread)
        await session.commit()

    async def graph(**kwargs):
        yield "tasks", {"id": "task", "name": "answer_generator", "input": {}}
        await release.wait()
        yield "values", GraphState(user_query="question", final_answer="secret answer").model_dump(mode="json")

    monkeypatch.setattr(chat, "SessionLocal", company.factory)
    monkeypatch.setattr(chat, "stream_self_rag_graph", graph)
    monkeypatch.setattr(chat, "get_settings", lambda: SimpleNamespace(chat_stream_heartbeat_interval_ms=20))
    response = await chat.create_chat_turn(
        thread.id,
        chat.ChatTurnRequest(message="question"),
        current_user=company.users["editor"],
        session=None,
        last_event_id=None,
    )
    while "event: thinking" not in await asyncio.wait_for(anext(response.body_iterator), 3):
        pass
    async with company.factory() as session:
        record = await session.get(Bin, company.bins["workspace"].id)
        record.visibility = "private"
        await session.commit()
    release.set()
    frames = "".join([frame async for frame in response.body_iterator])
    assert "secret answer" not in frames and "event: done" not in frames and "event: error" in frames


async def test_ownership_transfer_is_explicit_and_preserves_private_boundary(company):
    async with company.factory() as session:
        record = company.bins["private"]
        await bins.transfer_ownership(
            record.id, bins.OwnershipInput(user_id=company.users["editor"].id), session, company.users["owner"]
        )
        with pytest.raises(AppError):
            await require_bin_access(session, bin_id=record.id, user_id=company.users["owner"].id)
        await require_bin_access(session, bin_id=record.id, user_id=company.users["editor"].id, manage=True)
        with pytest.raises(AppError):
            await require_bin_access(session, bin_id=record.id, user_id=company.users["admin"].id)


async def test_offboarded_creator_loses_company_history_and_owned_bins(company):
    async with company.factory() as session:
        record = Bin(
            id=uuid4(),
            user_id=company.users["editor"].id,
            workspace_id=company.workspace.id,
            visibility="workspace",
            title="Retained work",
            vector_namespace=str(uuid4()),
        )
        thread = ChatSession(
            id=uuid4(),
            workspace_id=company.workspace.id,
            user_id=company.users["editor"].id,
            title="Own chat",
            initial_bin_ids=[],
            last_active_bin_ids=[],
        )
        session.add_all([record, thread])
        await session.commit()
        record_id, thread_id = record.id, thread.id
        await workspaces.remove_member(
            company.workspace.id, company.members["editor"].id, session, company.users["owner"]
        )
        with pytest.raises(AppError):
            await sessions.get_session(thread_id, session, company.users["editor"])
        with pytest.raises(AppError):
            await require_bin_access(session, bin_id=record_id, user_id=company.users["editor"].id)
        await require_bin_access(session, bin_id=record_id, user_id=company.users["admin"].id)


async def test_group_update_rejects_stale_member_snapshot(company):
    async with company.factory() as session:
        group = await workspaces.create_group(
            company.workspace.id,
            workspaces.GroupInput(name="Team", user_ids=[company.users["editor"].id]),
            session,
            company.users["owner"],
        )
        await workspaces.update_group(
            company.workspace.id,
            group["id"],
            workspaces.GroupInput(
                name="Team", user_ids=[company.users["viewer"].id], expected_user_ids=[company.users["editor"].id]
            ),
            session,
            company.users["owner"],
        )
        with pytest.raises(AppError) as stale:
            await workspaces.update_group(
                company.workspace.id,
                group["id"],
                workspaces.GroupInput(name="Team", user_ids=[], expected_user_ids=[company.users["editor"].id]),
                session,
                company.users["owner"],
            )
        assert stale.value.status_code == 409


async def test_concurrent_invitation_acceptance_changes_membership_once(company, monkeypatch):
    async def emails(user):
        return {user.email}

    monkeypatch.setattr(workspaces, "verified_emails", emails)
    async with company.factory() as session:
        invite = await workspaces.create_invitation(
            company.workspace.id,
            workspaces.InvitationInput(email="outsider@example.com"),
            session,
            company.users["owner"],
        )

    async def accept():
        async with company.factory() as session:
            try:
                await workspaces.accept_invitation(
                    workspaces.TokenInput(token=invite["token"]), session, company.users["outsider"]
                )
                return 200
            except AppError as error:
                await session.rollback()
                return error.status_code

    statuses = sorted(await asyncio.gather(accept(), accept()))
    assert statuses in ([200, 409], [200, 404])


async def test_paginated_search_escapes_wildcards_and_hides_private_bins(company):
    async with company.factory() as session:
        record = await session.get(Bin, company.bins["workspace"].id)
        record.title = "100% policy"
        await session.commit()
        results = await bins.list_bins(
            session=session,
            current_user=company.users["viewer"],
            workspace_id=company.workspace.id,
            q="%",
            visibility=None,
            offset=0,
            limit=50,
        )
        assert len(results) == 1 and results[0].title == "100% policy"
        assert not results[0].can_edit and not results[0].can_manage
        results = await bins.list_bins(
            session=session,
            current_user=company.users["viewer"],
            workspace_id=company.workspace.id,
            q="private",
            visibility=None,
            offset=0,
            limit=50,
        )
        assert results == []


async def test_invitation_identity_uses_only_verified_backend_emails(monkeypatch):
    import httpx
    from app.services import workspaces as service

    original_client = httpx.AsyncClient

    def respond(request):
        assert request.url.path == "/v1/users/user_test"
        assert request.headers["Authorization"] == "Bearer synthetic-secret"
        return httpx.Response(
            200,
            json={
                "email_addresses": [
                    {"email_address": "MATCH@EXAMPLE.COM", "verification": {"status": "verified"}},
                    {"email_address": "unverified@example.com", "verification": None},
                    {"email_address": "pending@example.com", "verification": {"status": "unverified"}},
                ]
            },
        )

    monkeypatch.setattr(service, "get_settings", lambda: SimpleNamespace(clerk_secret_key="synthetic-secret"))
    monkeypatch.setattr(
        service.httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs)
    )
    assert await service.verified_emails(User(clerk_user_id="user_test")) == {"match@example.com"}
