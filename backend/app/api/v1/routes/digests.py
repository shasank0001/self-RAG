from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.auth.dependencies import get_current_user
from app.core.errors import AppError, ForbiddenError, NotFoundError
from app.db.session import get_db_session
from app.models.bin import Bin
from app.models.memory_and_digest import (
    DigestCadence,
    DigestRun,
    DigestRunStatus,
    DigestSchedule,
)
from app.models.user import User
from app.services.authorization import bin_access_clause, require_bin_access, require_workspace_member
from app.services.digests import dispatch_digest_run, is_schedule_in_flight
from app.services.workspaces import audit

router = APIRouter(prefix="/digests", tags=["digests"])

ScheduleName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class DigestScheduleCreateRequest(BaseModel):
    name: ScheduleName
    bin_id: UUID | None = None
    cadence: DigestCadence = DigestCadence.DAILY
    enabled: bool = True


class DigestScheduleUpdateRequest(BaseModel):
    name: ScheduleName | None = None
    cadence: DigestCadence | None = None
    enabled: bool | None = None


class DigestScheduleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID | None = None
    bin_id: UUID | None = None
    bin_title: str | None = None
    name: str
    cadence: DigestCadence
    enabled: bool
    last_run_at: datetime | None = None
    last_run_status: str | None = None
    can_manage: bool = False
    created_at: datetime | None = None


class DigestRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    schedule_id: UUID
    schedule_name: str | None = None
    status: DigestRunStatus
    trigger: str
    window_start: datetime | None = None
    window_end: datetime | None = None
    items_covered: int = 0
    summary_markdown: str = ""
    citations: list[dict[str, Any]] = Field(default_factory=list)
    error_message: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime | None = None


def _serialize_schedule(schedule: DigestSchedule, *, can_manage: bool = False) -> DigestScheduleResponse:
    return DigestScheduleResponse(
        id=schedule.id,
        workspace_id=schedule.workspace_id,
        bin_id=schedule.bin_id,
        bin_title=schedule.bin.title if schedule.bin is not None else None,
        name=schedule.name,
        cadence=schedule.cadence,
        enabled=schedule.enabled,
        last_run_at=schedule.last_run_at,
        last_run_status=schedule.last_run_status,
        can_manage=can_manage,
        created_at=schedule.created_at,
    )


def _serialize_run(run: DigestRun, *, schedule_name: str | None = None) -> DigestRunResponse:
    return DigestRunResponse(
        id=run.id,
        schedule_id=run.schedule_id,
        schedule_name=schedule_name or (run.schedule.name if run.schedule is not None else None),
        status=run.status,
        trigger=run.trigger,
        window_start=run.window_start,
        window_end=run.window_end,
        items_covered=run.items_covered or 0,
        summary_markdown=run.summary_markdown or "",
        citations=list(run.citations_json or []),
        error_message=run.error_message,
        started_at=run.started_at,
        completed_at=run.completed_at,
        created_at=run.created_at,
    )


def _schedule_visibility_clause(user_id: UUID, workspace_id: UUID | None):
    """Enforce bin-level RBAC on digest schedules & runs so private/restricted bin digests never leak.

    - Personal schedules: visible only to their creator.
    - Workspace schedules with bin_id=None ("all accessible bins"): visible only to their creator,
      because they summarize bins under the creator's personal access scope.
    - Workspace schedules pinned to a specific bin_id: visible only to workspace members who
      have read access to that specific bin via bin_access_clause(user_id).
    """
    if workspace_id is None:
        return and_(DigestSchedule.workspace_id.is_(None), DigestSchedule.created_by == user_id)

    accessible_bin_exists = (
        select(Bin.id)
        .where(Bin.id == DigestSchedule.bin_id, bin_access_clause(user_id))
        .correlate(DigestSchedule)
        .exists()
    )
    return and_(
        DigestSchedule.workspace_id == workspace_id,
        or_(
            and_(DigestSchedule.bin_id.is_(None), DigestSchedule.created_by == user_id),
            and_(DigestSchedule.bin_id.is_not(None), accessible_bin_exists),
        ),
    )


async def _load_schedule_for_user(
    session: AsyncSession,
    *,
    schedule_id: UUID,
    user: User,
    workspace_id: UUID | None,
    write: bool = False,
    for_update: bool = False,
) -> DigestSchedule:
    is_admin = False
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, user.id)
        is_admin = member.role in {"owner", "admin"}
        if write and member.role == "viewer":
            raise ForbiddenError(message="Workspace viewers cannot manage digest schedules.")

    stmt = (
        select(DigestSchedule)
        .where(
            DigestSchedule.id == schedule_id,
            _schedule_visibility_clause(user.id, workspace_id),
        )
        .options(selectinload(DigestSchedule.bin))
    )
    if for_update and isinstance(session, AsyncSession):
        stmt = stmt.with_for_update(of=DigestSchedule)

    schedule = await session.scalar(stmt)
    if schedule is None or schedule.workspace_id != workspace_id:
        raise NotFoundError(message="Digest schedule not found")
    if workspace_id is None and schedule.created_by != user.id:
        raise NotFoundError(message="Digest schedule not found")
    # For bin_id=None schedules in a workspace, only the creator can modify/trigger (never another admin).
    if schedule.bin_id is None and schedule.created_by != user.id:
        raise NotFoundError(message="Digest schedule not found")
    if write and workspace_id is not None and schedule.created_by != user.id and not is_admin:
        raise ForbiddenError(message="Only the creator or a workspace admin can modify this digest schedule.")
    return schedule


@router.get("/schedules", response_model=list[DigestScheduleResponse])
async def list_digest_schedules(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> list[DigestScheduleResponse]:
    is_admin = False
    is_viewer = False
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, current_user.id)
        is_admin = member.role in {"owner", "admin"}
        is_viewer = member.role == "viewer"

    stmt = select(DigestSchedule).where(_schedule_visibility_clause(current_user.id, workspace_id))
    schedules = list(
        await session.scalars(
            stmt.options(selectinload(DigestSchedule.bin)).order_by(DigestSchedule.created_at.desc())
        )
    )
    return [
        _serialize_schedule(
            s,
            can_manage=(not is_viewer)
            and (
                s.created_by == current_user.id
                or (workspace_id is not None and is_admin and s.bin_id is not None)
            ),
        )
        for s in schedules
    ]


@router.post("/schedules", response_model=DigestScheduleResponse, status_code=status.HTTP_201_CREATED)
async def create_digest_schedule(
    payload: DigestScheduleCreateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> DigestScheduleResponse:
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, current_user.id)
        if member.role == "viewer":
            raise ForbiddenError(message="Workspace viewers cannot create digest schedules.")

    target_bin = None
    if payload.bin_id is not None:
        target_bin = await require_bin_access(
            session,
            bin_id=payload.bin_id,
            user_id=current_user.id,
            write=False,
        )
        if target_bin.workspace_id != workspace_id:
            raise ForbiddenError(message="Selected bin does not belong to the active workspace.")

    schedule = DigestSchedule(
        workspace_id=workspace_id,
        bin_id=payload.bin_id,
        created_by=current_user.id,
        name=payload.name,
        cadence=payload.cadence,
        enabled=payload.enabled,
    )
    session.add(schedule)
    await session.flush()

    if workspace_id is not None:
        audit(
            session,
            workspace_id,
            current_user.id,
            "digest_schedule.created",
            "digest_schedule",
            schedule.id,
            cadence=payload.cadence.value,
            bin_id=str(payload.bin_id) if payload.bin_id else "all",
        )
    await session.commit()
    schedule.bin = target_bin
    return _serialize_schedule(schedule, can_manage=True)


@router.patch("/schedules/{schedule_id}", response_model=DigestScheduleResponse)
async def update_digest_schedule(
    schedule_id: UUID,
    payload: DigestScheduleUpdateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> DigestScheduleResponse:
    schedule = await _load_schedule_for_user(
        session,
        schedule_id=schedule_id,
        user=current_user,
        workspace_id=workspace_id,
        write=True,
    )
    if payload.name is not None:
        schedule.name = payload.name
    if payload.cadence is not None:
        schedule.cadence = payload.cadence
    if payload.enabled is not None:
        schedule.enabled = payload.enabled

    if workspace_id is not None:
        audit(
            session,
            workspace_id,
            current_user.id,
            "digest_schedule.updated",
            "digest_schedule",
            schedule.id,
            cadence=schedule.cadence.value,
            enabled=schedule.enabled,
        )
    await session.commit()
    return _serialize_schedule(schedule, can_manage=True)


@router.delete("/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_digest_schedule(
    schedule_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> Response:
    schedule = await _load_schedule_for_user(
        session,
        schedule_id=schedule_id,
        user=current_user,
        workspace_id=workspace_id,
        write=True,
    )
    if workspace_id is not None:
        audit(
            session,
            workspace_id,
            current_user.id,
            "digest_schedule.deleted",
            "digest_schedule",
            schedule.id,
            name=schedule.name,
        )
    await session.delete(schedule)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/schedules/{schedule_id}/run", response_model=DigestRunResponse, status_code=status.HTTP_202_ACCEPTED)
async def trigger_digest_run(
    schedule_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> DigestRunResponse:
    schedule = await _load_schedule_for_user(
        session,
        schedule_id=schedule_id,
        user=current_user,
        workspace_id=workspace_id,
        write=True,
        for_update=True,
    )
    if is_schedule_in_flight(schedule):
        raise AppError(
            status_code=409,
            code="digest_in_progress",
            message="A digest run is already queued or running for this schedule.",
        )

    run = DigestRun(
        schedule_id=schedule.id,
        status=DigestRunStatus.QUEUED,
        trigger="manual",
    )
    schedule.last_run_status = DigestRunStatus.QUEUED.value
    session.add(run)
    await session.flush()

    if workspace_id is not None:
        audit(
            session,
            workspace_id,
            current_user.id,
            "digest_schedule.run_triggered",
            "digest_schedule",
            schedule.id,
        )
    await session.commit()

    await dispatch_digest_run(schedule_id=schedule.id, trigger="manual", run_id=run.id)
    return _serialize_run(run, schedule_name=schedule.name)


@router.get("/runs", response_model=list[DigestRunResponse])
async def list_digest_runs(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> list[DigestRunResponse]:
    if workspace_id is not None:
        await require_workspace_member(session, workspace_id, current_user.id)

    runs = list(
        await session.scalars(
            select(DigestRun)
            .join(DigestSchedule, DigestSchedule.id == DigestRun.schedule_id)
            .where(_schedule_visibility_clause(current_user.id, workspace_id))
            .options(selectinload(DigestRun.schedule))
            .order_by(DigestRun.created_at.desc())
            .limit(30)
        )
    )
    return [_serialize_run(run) for run in runs]


@router.get("/runs/{run_id}/export")
async def export_digest_run_markdown(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> Response:
    if workspace_id is not None:
        await require_workspace_member(session, workspace_id, current_user.id)

    run = await session.scalar(
        select(DigestRun)
        .join(DigestSchedule, DigestSchedule.id == DigestRun.schedule_id)
        .where(
            DigestRun.id == run_id,
            _schedule_visibility_clause(current_user.id, workspace_id),
        )
        .options(selectinload(DigestRun.schedule))
    )
    if run is None or run.schedule is None or run.schedule.workspace_id != workspace_id:
        raise NotFoundError(message="Digest run not found")
    if workspace_id is None and run.schedule.created_by != current_user.id:
        raise NotFoundError(message="Digest run not found")
    if run.schedule.bin_id is None and run.schedule.created_by != current_user.id:
        raise NotFoundError(message="Digest run not found")

    filename = f"digest-{run.id.hex[:10]}.md"
    return Response(
        content=run.summary_markdown or "",
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
