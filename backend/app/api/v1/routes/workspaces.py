from datetime import timedelta
import hashlib
import secrets
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import delete, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.core.errors import AppError, ForbiddenError, NotFoundError
from app.db.session import get_db_session
from app.models.bin import Bin
from app.models.user import User
from app.models.workspace import (
    BinGrant,
    Workspace,
    WorkspaceAuditEvent,
    WorkspaceGroup,
    WorkspaceGroupMember,
    WorkspaceInvitation,
    WorkspaceMember,
)
from app.services.authorization import require_workspace_member, require_workspace_members
from app.services.workspaces import audit, lock_workspace, utcnow, verified_emails

router = APIRouter(prefix="/workspaces", tags=["workspaces"])
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Role = Literal["owner", "admin", "editor", "viewer"]
Session = Annotated[AsyncSession, Depends(get_db_session)]
Actor = Annotated[User, Depends(get_current_user)]


class WorkspaceInput(BaseModel):
    name: Name


class MemberInput(BaseModel):
    role: Role


class InvitationInput(BaseModel):
    email: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=320, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    ]
    role: Literal["admin", "editor", "viewer"] = "editor"


class TokenInput(BaseModel):
    token: str = Field(min_length=20, max_length=200)


class GroupInput(BaseModel):
    name: Name
    kind: Literal["department", "project"] = "department"
    user_ids: list[UUID] = Field(default_factory=list, max_length=500)
    expected_user_ids: list[UUID] | None = Field(default=None, max_length=500)


def conflict(message: str) -> AppError:
    return AppError(409, "conflict", message)


def invitation_view(invitation: WorkspaceInvitation) -> dict:
    status = invitation.status
    if status == "pending" and invitation.expires_at <= utcnow():
        status = "expired"
    return {
        "id": invitation.id,
        "email": invitation.email,
        "role": invitation.role,
        "status": status,
        "expires_at": invitation.expires_at,
    }


@router.get("")
async def list_workspaces(session: Session, user: Actor) -> list[dict[str, Any]]:
    result = await session.execute(
        select(Workspace, WorkspaceMember.role)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .where(WorkspaceMember.user_id == user.id, WorkspaceMember.active.is_(True))
        .order_by(Workspace.name)
        .limit(200)
    )
    return [{"id": workspace.id, "name": workspace.name, "role": role} for workspace, role in result]


@router.post("", status_code=201)
async def create_workspace(payload: WorkspaceInput, session: Session, user: Actor) -> dict[str, Any]:
    workspace = Workspace(id=uuid4(), name=payload.name, created_by=user.id)
    session.add(workspace)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role="owner"))
    audit(session, workspace.id, user.id, "workspace.created", "workspace", workspace.id)
    await session.commit()
    return {"id": workspace.id, "name": workspace.name, "role": "owner"}


@router.patch("/{workspace_id}")
async def rename_workspace(
    workspace_id: UUID, payload: WorkspaceInput, session: Session, user: Actor
) -> dict[str, Any]:
    member = await lock_workspace(session, workspace_id, user.id)
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None:
        raise NotFoundError(message="Workspace not found")
    workspace.name = payload.name
    audit(session, workspace_id, user.id, "workspace.renamed", "workspace", workspace_id)
    await session.commit()
    return {"id": workspace.id, "name": workspace.name, "role": member.role}


@router.get("/{workspace_id}/members")
async def list_members(
    workspace_id: UUID,
    session: Session,
    user: Actor,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, Any]]:
    await require_workspace_member(session, workspace_id, user.id)
    result = await session.execute(
        select(WorkspaceMember, User.email)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.active.is_(True),
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
        .order_by(WorkspaceMember.created_at, WorkspaceMember.id)
        .offset(offset)
        .limit(limit)
    )
    return [
        {
            "id": member.id,
            "user_id": member.user_id,
            "email": email,
            "role": member.role,
            "is_you": member.user_id == user.id,
        }
        for member, email in result
    ]


async def change_member(
    workspace_id: UUID, member_id: UUID, role: str | None, session: AsyncSession, user: User
) -> dict[str, Any]:
    actor = await lock_workspace(session, workspace_id, user.id)
    target = await session.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.id == member_id,
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.active.is_(True),
        )
    )
    if target is None:
        raise NotFoundError(message="Member not found")
    if actor.role != "owner" and (target.role == "owner" or role == "owner"):
        raise ForbiddenError(message="Only an owner can change ownership")
    if target.role == "owner" and role != "owner":
        owners = await session.scalar(
            select(func.count())
            .select_from(WorkspaceMember)
            .join(User, User.id == WorkspaceMember.user_id)
            .where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.role == "owner",
                WorkspaceMember.active.is_(True),
                User.is_active.is_(True),
                User.deleted_at.is_(None),
            )
        )
        if (owners or 0) <= 1:
            raise conflict("Add another owner before removing or demoting the last owner")
    previous_role = target.role
    if role is None:
        target.active = False
        group_ids = select(WorkspaceGroup.id).where(WorkspaceGroup.workspace_id == workspace_id)
        bin_ids = select(Bin.id).where(Bin.workspace_id == workspace_id)
        await session.execute(
            delete(WorkspaceGroupMember).where(
                WorkspaceGroupMember.user_id == target.user_id, WorkspaceGroupMember.group_id.in_(group_ids)
            )
        )
        await session.execute(delete(BinGrant).where(BinGrant.user_id == target.user_id, BinGrant.bin_id.in_(bin_ids)))
    else:
        target.role = role
    audit(
        session,
        workspace_id,
        user.id,
        "member.removed" if role is None else "member.role_changed",
        "member",
        target.id,
        previous_role=previous_role,
        role=role,
    )
    await session.commit()
    return {"id": target.id, "role": target.role, "active": target.active}


@router.patch("/{workspace_id}/members/{member_id}")
async def update_member(
    workspace_id: UUID, member_id: UUID, payload: MemberInput, session: Session, user: Actor
) -> dict[str, Any]:
    return await change_member(workspace_id, member_id, payload.role, session, user)


@router.delete("/{workspace_id}/members/{member_id}", status_code=204)
async def remove_member(workspace_id: UUID, member_id: UUID, session: Session, user: Actor) -> None:
    await change_member(workspace_id, member_id, None, session, user)


@router.get("/{workspace_id}/invitations")
async def list_invitations(workspace_id: UUID, session: Session, user: Actor) -> list[dict[str, Any]]:
    await require_workspace_member(session, workspace_id, user.id, admin=True)
    records = await session.scalars(
        select(WorkspaceInvitation)
        .where(WorkspaceInvitation.workspace_id == workspace_id)
        .order_by(WorkspaceInvitation.created_at.desc())
        .limit(100)
    )
    return [invitation_view(record) for record in records]


@router.post("/{workspace_id}/invitations", status_code=201)
async def create_invitation(
    workspace_id: UUID, payload: InvitationInput, session: Session, user: Actor
) -> dict[str, Any]:
    await lock_workspace(session, workspace_id, user.id)
    email = payload.email.casefold()
    duplicate = await session.scalar(
        select(WorkspaceInvitation.id).where(
            WorkspaceInvitation.workspace_id == workspace_id,
            WorkspaceInvitation.email == email,
            WorkspaceInvitation.status == "pending",
            WorkspaceInvitation.expires_at > utcnow(),
        )
    )
    if duplicate:
        raise conflict("A pending invitation already exists. Revoke it before creating a new link.")
    token = secrets.token_urlsafe(32)
    invitation = WorkspaceInvitation(
        id=uuid4(),
        workspace_id=workspace_id,
        email=email,
        role=payload.role,
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
        status="pending",
        expires_at=utcnow() + timedelta(days=7),
        created_by=user.id,
    )
    session.add(invitation)
    audit(session, workspace_id, user.id, "invitation.created", "invitation", invitation.id, role=payload.role)
    await session.commit()
    return {**invitation_view(invitation), "token": token}


@router.delete("/{workspace_id}/invitations/{invitation_id}", status_code=204)
async def revoke_invitation(workspace_id: UUID, invitation_id: UUID, session: Session, user: Actor) -> None:
    await lock_workspace(session, workspace_id, user.id)
    invitation = await session.scalar(
        select(WorkspaceInvitation).where(
            WorkspaceInvitation.id == invitation_id, WorkspaceInvitation.workspace_id == workspace_id
        )
    )
    if invitation is None:
        raise NotFoundError(message="Invitation not found")
    if invitation.status == "pending":
        invitation.status = "revoked"
        audit(session, workspace_id, user.id, "invitation.revoked", "invitation", invitation.id)
    await session.commit()


@router.post("/invitations/inspect")
async def inspect_invitation(payload: TokenInput, session: Session, user: Actor) -> dict[str, Any]:
    invitation = await session.scalar(
        select(WorkspaceInvitation).where(
            WorkspaceInvitation.token_hash == hashlib.sha256(payload.token.encode()).hexdigest()
        )
    )
    if invitation is None or invitation.status != "pending" or invitation.expires_at <= utcnow():
        raise NotFoundError(message="Invitation is invalid, expired, or already used")
    if invitation.email not in await verified_emails(user):
        raise ForbiddenError(message="Sign in with a verified email matching this invitation")
    workspace = await session.get(Workspace, invitation.workspace_id)
    if workspace is None:
        raise NotFoundError(message="Workspace not found")
    return {"name": workspace.name, "role": invitation.role, "expires_at": invitation.expires_at}


@router.post("/invitations/accept")
async def accept_invitation(payload: TokenInput, session: Session, user: Actor) -> dict[str, Any]:
    emails = await verified_emails(user)
    invitation = await session.scalar(
        select(WorkspaceInvitation).where(
            WorkspaceInvitation.token_hash == hashlib.sha256(payload.token.encode()).hexdigest()
        )
    )
    if invitation is None or invitation.status != "pending" or invitation.expires_at <= utcnow():
        raise NotFoundError(message="Invitation is invalid, expired, or already used")
    if invitation.email not in emails:
        raise ForbiddenError(message="Sign in with a verified email matching this invitation")
    await session.execute(select(Workspace.id).where(Workspace.id == invitation.workspace_id).with_for_update())
    await session.refresh(invitation)
    if invitation.status != "pending" or invitation.expires_at <= utcnow():
        raise conflict("Invitation is no longer available")
    # Inviter must still hold administration rights when a delayed link is used.
    inviter = await session.scalar(
        select(WorkspaceMember.id)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            WorkspaceMember.workspace_id == invitation.workspace_id,
            WorkspaceMember.user_id == invitation.created_by,
            WorkspaceMember.active.is_(True),
            WorkspaceMember.role.in_(("owner", "admin")),
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
    )
    if inviter is None:
        raise conflict("Ask a workspace administrator for a new invitation")
    member = await session.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == invitation.workspace_id, WorkspaceMember.user_id == user.id
        )
    )
    if member is None:
        member = WorkspaceMember(
            workspace_id=invitation.workspace_id, user_id=user.id, role=invitation.role, active=True
        )
        session.add(member)
    elif not member.active:
        member.active = True
        member.role = invitation.role
    invitation.status = "accepted"
    audit(session, invitation.workspace_id, user.id, "invitation.accepted", "invitation", invitation.id)
    workspace = await session.get(Workspace, invitation.workspace_id)
    if workspace is None:
        raise NotFoundError(message="Workspace not found")
    await session.commit()
    return {"id": workspace.id, "name": workspace.name, "role": member.role}


@router.get("/{workspace_id}/groups")
async def list_groups(workspace_id: UUID, session: Session, user: Actor) -> list[dict[str, Any]]:
    await require_workspace_member(session, workspace_id, user.id)
    groups = list(
        await session.scalars(
            select(WorkspaceGroup)
            .where(WorkspaceGroup.workspace_id == workspace_id)
            .order_by(WorkspaceGroup.name)
            .limit(500)
        )
    )
    memberships = (
        list(
            await session.execute(
                select(WorkspaceGroupMember.group_id, WorkspaceGroupMember.user_id).where(
                    WorkspaceGroupMember.group_id.in_([group.id for group in groups])
                )
            )
        )
        if groups
        else []
    )
    return [
        {
            "id": group.id,
            "name": group.name,
            "kind": group.kind,
            "user_ids": [user_id for group_id, user_id in memberships if group_id == group.id],
        }
        for group in groups
    ]


async def save_group(
    workspace_id: UUID, payload: GroupInput, session: AsyncSession, user: User, group_id: UUID | None = None
) -> dict[str, Any]:
    await lock_workspace(session, workspace_id, user.id)
    unique_member_ids = set(payload.user_ids)
    if unique_member_ids:
        await require_workspace_members(session, workspace_id, unique_member_ids)
    if group_id:
        group = await session.scalar(
            select(WorkspaceGroup).where(WorkspaceGroup.id == group_id, WorkspaceGroup.workspace_id == workspace_id)
        )
        if group is None:
            raise NotFoundError(message="Group not found")
        existing_users = set(
            await session.scalars(select(WorkspaceGroupMember.user_id).where(WorkspaceGroupMember.group_id == group_id))
        )
        if payload.expected_user_ids is None or existing_users != set(payload.expected_user_ids):
            raise conflict("Group membership changed. Reopen the group before saving.")
        await session.execute(delete(WorkspaceGroupMember).where(WorkspaceGroupMember.group_id == group_id))
        group.name, group.kind = payload.name, payload.kind
    else:
        group = WorkspaceGroup(id=uuid4(), workspace_id=workspace_id, name=payload.name, kind=payload.kind)
        session.add(group)
        await session.flush()
    session.add_all([WorkspaceGroupMember(group_id=group.id, user_id=user_id) for user_id in set(payload.user_ids)])
    audit(session, workspace_id, user.id, "group.saved", "group", group.id, members=len(set(payload.user_ids)))
    await session.commit()
    return {"id": group.id, "name": group.name, "kind": group.kind, "user_ids": list(set(payload.user_ids))}


@router.post("/{workspace_id}/groups", status_code=201)
async def create_group(workspace_id: UUID, payload: GroupInput, session: Session, user: Actor) -> dict[str, Any]:
    return await save_group(workspace_id, payload, session, user)


@router.put("/{workspace_id}/groups/{group_id}")
async def update_group(
    workspace_id: UUID, group_id: UUID, payload: GroupInput, session: Session, user: Actor
) -> dict[str, Any]:
    return await save_group(workspace_id, payload, session, user, group_id)


@router.delete("/{workspace_id}/groups/{group_id}", status_code=204)
async def delete_group(workspace_id: UUID, group_id: UUID, session: Session, user: Actor) -> None:
    await lock_workspace(session, workspace_id, user.id)
    group = await session.scalar(
        select(WorkspaceGroup).where(WorkspaceGroup.id == group_id, WorkspaceGroup.workspace_id == workspace_id)
    )
    if group is None:
        raise NotFoundError(message="Group not found")
    await session.delete(group)
    audit(session, workspace_id, user.id, "group.deleted", "group", group_id)
    await session.commit()


@router.get("/{workspace_id}/activity")
async def list_activity(
    workspace_id: UUID,
    session: Session,
    user: Actor,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    actor_type: Literal["all", "agent", "user"] = Query("all"),
    action_prefix: str | None = Query(default=None, max_length=64),
) -> list[dict[str, Any]]:
    await require_workspace_member(session, workspace_id, user.id, admin=True)
    stmt = select(WorkspaceAuditEvent).where(WorkspaceAuditEvent.workspace_id == workspace_id)
    agent_clause = or_(
        WorkspaceAuditEvent.action.like("mcp.%"),
        WorkspaceAuditEvent.action.like("a2a.%"),
        WorkspaceAuditEvent.action.like("a2a_peer.%"),
        WorkspaceAuditEvent.action.like("api_key.%"),
    )
    if actor_type == "agent":
        stmt = stmt.where(agent_clause)
    elif actor_type == "user":
        stmt = stmt.where(not_(agent_clause))
    if action_prefix and action_prefix.strip():
        escaped = action_prefix.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(WorkspaceAuditEvent.action.like(f"{escaped}%", escape="\\"))

    records = await session.scalars(
        stmt.order_by(WorkspaceAuditEvent.created_at.desc(), WorkspaceAuditEvent.id)
        .offset(offset)
        .limit(limit)
    )
    return [
        {
            "id": record.id,
            "actor_id": record.actor_id,
            "action": record.action,
            "resource_type": record.resource_type,
            "resource_id": record.resource_id,
            "details": record.details,
            "created_at": record.created_at,
        }
        for record in records
    ]
