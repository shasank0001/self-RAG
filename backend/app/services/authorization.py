from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Exists
from sqlalchemy.sql.elements import ColumnElement

from app.core.errors import ForbiddenError, NotFoundError
from app.models.bin import Bin
from app.models.chat_session import ChatSession
from app.models.user import User
from app.models.workspace import BinGrant, WorkspaceGroupMember, WorkspaceMember


def _member(user_id: UUID, roles: tuple[str, ...] | None = None) -> Exists:
    query = (
        select(WorkspaceMember.id)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            WorkspaceMember.workspace_id == Bin.workspace_id,
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.active.is_(True),
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
    )
    if roles:
        query = query.where(WorkspaceMember.role.in_(roles))
    return query.correlate(Bin).exists()


def bin_access_clause(user_id: UUID, *, write: bool = False, manage: bool = False) -> ColumnElement[bool]:
    own = Bin.user_id == user_id
    groups = select(WorkspaceGroupMember.group_id).where(WorkspaceGroupMember.user_id == user_id)
    grants = select(BinGrant.id).where(
        BinGrant.bin_id == Bin.id, or_(BinGrant.user_id == user_id, BinGrant.group_id.in_(groups))
    )
    if write:
        grants = grants.where(BinGrant.role == "editor")
    grant = grants.correlate(Bin).exists()
    admin = and_(Bin.visibility != "private", _member(user_id, ("owner", "admin")))
    scope = or_(own, admin)
    if not manage:
        scope = or_(scope, Bin.visibility == "workspace", and_(Bin.visibility == "restricted", grant))
    return or_(
        and_(Bin.workspace_id.is_(None), own),
        and_(
            Bin.workspace_id.is_not(None),
            _member(user_id, ("owner", "admin", "editor") if write or manage else None),
            scope,
        ),
    )


async def require_workspace_member(
    session: AsyncSession, workspace_id: UUID, user_id: UUID, *, admin: bool = False
) -> WorkspaceMember:
    result = await session.execute(
        select(WorkspaceMember)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.active.is_(True),
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    member = result.scalar_one_or_none()
    if member is None:
        raise NotFoundError(message="Workspace not found")
    if admin and member.role not in {"owner", "admin"}:
        raise ForbiddenError(message="Workspace administrator access required")
    return member


async def require_bin_access(
    session: AsyncSession, *, bin_id: UUID, user_id: UUID, write: bool = False, manage: bool = False
) -> Bin:
    result = await session.execute(
        select(Bin).where(Bin.id == bin_id, bin_access_clause(user_id)).execution_options(populate_existing=True)
    )
    record = result.scalar_one_or_none()
    if record is None:
        raise NotFoundError(message="Bin not found")
    if (write or manage) and record.workspace_id is not None:
        allowed = await session.execute(
            select(Bin.id).where(Bin.id == bin_id, bin_access_clause(user_id, write=write, manage=manage))
        )
        if allowed.scalar_one_or_none() is None:
            raise ForbiddenError(message="You have read-only access to this bin")
    return record


async def bin_capabilities(session: AsyncSession, record: Bin, user_id: UUID) -> tuple[bool, bool]:
    if record.workspace_id is None:
        return record.user_id == user_id, record.user_id == user_id
    result = await session.execute(
        select(bin_access_clause(user_id, write=True), bin_access_clause(user_id, manage=True))
        .select_from(Bin)
        .where(Bin.id == record.id)
    )
    row = result.one()
    return bool(row[0]), bool(row[1])


async def require_bin_owner(session: AsyncSession, *, bin_id: UUID, owner_user_id: UUID) -> Bin:
    return await require_bin_access(session, bin_id=bin_id, user_id=owner_user_id, manage=True)


async def require_session_owner(session: AsyncSession, *, session_id: UUID, owner_user_id: UUID) -> ChatSession:
    result = await session.execute(
        select(ChatSession)
        .where(ChatSession.id == session_id, ChatSession.user_id == owner_user_id)
        .execution_options(populate_existing=True)
    )
    record = result.scalar_one_or_none()
    if record is None:
        raise NotFoundError(message="Session not found")
    if record.workspace_id is not None:
        await require_workspace_member(session, record.workspace_id, owner_user_id)
    return record


async def require_workspace_members(
    session: AsyncSession, workspace_id: UUID, user_ids: Iterable[UUID]
) -> set[UUID]:
    unique_ids = set(user_ids)
    if not unique_ids:
        return set()
    rows = await session.scalars(
        select(WorkspaceMember.user_id)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id.in_(unique_ids),
            WorkspaceMember.active.is_(True),
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    found = set(rows.all())
    if found != unique_ids:
        raise NotFoundError(message="Workspace not found")
    return found


async def list_accessible_bins(
    session: AsyncSession,
    *,
    user_id: UUID,
    bin_ids: Iterable[UUID],
    write: bool = False,
) -> list[Bin]:
    unique_ids = set(bin_ids)
    if not unique_ids:
        return []
    result = await session.execute(
        select(Bin)
        .where(bin_access_clause(user_id, write=write), Bin.id.in_(unique_ids))
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def list_writable_bins(
    session: AsyncSession,
    *,
    user_id: UUID,
    bin_ids: Iterable[UUID],
) -> list[Bin]:
    return await list_accessible_bins(session, user_id=user_id, bin_ids=bin_ids, write=True)


async def list_accessible_bin_ids(
    session: AsyncSession,
    *,
    user_id: UUID,
    bin_ids: Iterable[UUID],
    workspace_id: UUID | None,
) -> set[UUID]:
    unique_ids = set(bin_ids)
    if not unique_ids:
        return set()
    ws_clause = Bin.workspace_id == workspace_id if workspace_id is not None else Bin.workspace_id.is_(None)
    result = await session.scalars(
        select(Bin.id)
        .where(bin_access_clause(user_id), ws_clause, Bin.id.in_(unique_ids))
        .execution_options(populate_existing=True)
    )
    return set(result.all())


async def list_owned_bins(session: AsyncSession, *, owner_user_id: UUID, bin_ids: list[UUID]) -> list[Bin]:
    if not bin_ids:
        return []
    result = await session.execute(
        select(Bin).where(bin_access_clause(owner_user_id), Bin.id.in_(bin_ids)).order_by(Bin.created_at.asc())
    )
    records = list(result.scalars().all())
    if len(records) != len(set(bin_ids)):
        raise NotFoundError(message="One or more selected bins are unavailable")
    return records


async def validate_session_bins(
    session: AsyncSession, *, user_id: UUID, bin_ids: list[UUID], workspace_id: UUID | None
) -> list[Bin]:
    records = await list_owned_bins(session, owner_user_id=user_id, bin_ids=bin_ids)
    if any(getattr(record, "workspace_id", None) != workspace_id for record in records):
        raise NotFoundError(message="One or more selected bins are unavailable in this workspace")
    return records
