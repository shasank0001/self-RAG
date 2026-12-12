from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.auth.dependencies import get_current_user
from app.core.config import get_settings
from app.core.crypto import CredentialCipherError, build_key_hint, encrypt_secret_payload
from app.core.errors import AppError, BadRequestError, ForbiddenError, NotFoundError
from app.db.session import get_db_session
from app.models.bin import Bin
from app.models.connector import (
    Connector,
    ConnectorCredential,
    ConnectorProvider,
    ConnectorSchedule,
    SyncRun,
    SyncRunStatus,
    SyncTrigger,
)
from app.models.user import User
from app.services.authorization import bin_access_clause, require_bin_access, require_workspace_member
from app.services.connectors.base import ConnectorError
from app.services.connectors.github import validate_github_repo_slug
from app.services.connectors.local_folder import parse_allowed_local_roots, resolve_and_validate_local_folder
from app.services.connectors.sync_engine import dispatch_connector_sync, is_connector_sync_in_flight
from app.services.connectors.web_crawler import validate_public_http_url
from app.services.workspaces import audit

router = APIRouter(prefix="/connectors", tags=["connectors"])

ConnectorName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class ConnectorCreateRequest(BaseModel):
    bin_id: UUID
    provider: ConnectorProvider
    name: ConnectorName
    config: dict[str, Any] = Field(default_factory=dict)
    credentials: dict[str, Any] | None = None
    sync_schedule: ConnectorSchedule = ConnectorSchedule.MANUAL
    enabled: bool = True


class ConnectorUpdateRequest(BaseModel):
    name: ConnectorName | None = None
    config: dict[str, Any] | None = None
    credentials: dict[str, Any] | None = None
    sync_schedule: ConnectorSchedule | None = None
    enabled: bool | None = None


class ConnectorResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID | None = None
    bin_id: UUID
    bin_title: str | None = None
    provider: ConnectorProvider
    name: str
    config: dict[str, Any] = Field(default_factory=dict)
    sync_schedule: ConnectorSchedule
    enabled: bool
    has_credentials: bool = False
    key_hint: str | None = None
    last_synced_at: datetime | None = None
    last_sync_status: str | None = None
    last_error: str | None = None
    can_edit: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None


class SyncRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    connector_id: UUID
    status: SyncRunStatus
    trigger: SyncTrigger
    items_added: int = 0
    items_updated: int = 0
    items_deleted: int = 0
    items_skipped: int = 0
    error_message: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime | None = None


def _validate_connector_inputs(
    *,
    provider: ConnectorProvider,
    config: dict[str, Any],
    credentials: dict[str, Any] | None,
    require_credentials: bool,
) -> dict[str, Any]:
    cleaned_config = dict(config)
    if provider == ConnectorProvider.WEB:
        raw_url = str(cleaned_config.get("url") or "").strip()
        if not raw_url:
            raise BadRequestError(code="invalid_connector_config", message="Web crawler requires a URL.")
        try:
            cleaned_config["url"] = validate_public_http_url(raw_url, resolve_dns=False)
        except ConnectorError as exc:
            raise BadRequestError(code="invalid_connector_url", message=str(exc)) from exc
        mode = str(cleaned_config.get("mode") or "crawl").strip().lower()
        if mode not in {"single", "crawl", "sitemap"}:
            raise BadRequestError(
                code="invalid_connector_config",
                message="Web crawler mode must be single, crawl, or sitemap.",
            )
        cleaned_config["mode"] = mode
        if "max_pages" in cleaned_config and cleaned_config["max_pages"] is not None:
            try:
                max_pages = int(cleaned_config["max_pages"])
            except (TypeError, ValueError) as exc:
                raise BadRequestError(code="invalid_connector_config", message="max_pages must be an integer.") from exc
            cleaned_config["max_pages"] = max(1, min(max_pages, get_settings().connector_web_max_pages))

    elif provider == ConnectorProvider.NOTION:
        if require_credentials:
            token = str((credentials or {}).get("token") or (credentials or {}).get("access_token") or "").strip()
            if not token:
                raise BadRequestError(
                    code="missing_connector_credentials",
                    message="Notion connector requires an integration or OAuth token.",
                )

    elif provider == ConnectorProvider.GDRIVE:
        if require_credentials:
            access_token = str((credentials or {}).get("access_token") or (credentials or {}).get("token") or "").strip()
            refresh_token = str((credentials or {}).get("refresh_token") or "").strip()
            if not access_token and not refresh_token:
                raise BadRequestError(
                    code="missing_connector_credentials",
                    message="Google Drive connector requires an access_token or refresh_token.",
                )

    elif provider == ConnectorProvider.GITHUB:
        raw_repo = str(cleaned_config.get("repo") or "").strip()
        try:
            cleaned_config["repo"] = validate_github_repo_slug(raw_repo)
        except ConnectorError as exc:
            raise BadRequestError(code="invalid_connector_config", message=str(exc)) from exc
        if "branch" in cleaned_config and cleaned_config["branch"] is not None:
            cleaned_config["branch"] = str(cleaned_config["branch"]).strip()
        if "path_prefix" in cleaned_config and cleaned_config["path_prefix"] is not None:
            cleaned_config["path_prefix"] = str(cleaned_config["path_prefix"]).strip().strip("/")

    elif provider == ConnectorProvider.LOCAL_FOLDER:
        raw_path = str(cleaned_config.get("path") or "").strip()
        allowed_roots = parse_allowed_local_roots(get_settings().local_folder_connector_roots)
        try:
            resolved_dir, _ = resolve_and_validate_local_folder(raw_path, allowed_roots=allowed_roots)
        except ConnectorError as exc:
            raise BadRequestError(code="invalid_connector_config", message=str(exc)) from exc
        cleaned_config["path"] = str(resolved_dir)

    return cleaned_config


def _serialize_connector(
    connector: Connector,
    *,
    bin_title: str | None = None,
    can_edit: bool = False,
) -> ConnectorResponse:
    cred = connector.credential
    return ConnectorResponse(
        id=connector.id,
        workspace_id=connector.workspace_id,
        bin_id=connector.bin_id,
        bin_title=bin_title or (connector.bin.title if connector.bin is not None else None),
        provider=connector.provider,
        name=connector.name,
        config=dict(connector.config_json or {}),
        sync_schedule=connector.sync_schedule,
        enabled=connector.enabled,
        has_credentials=cred is not None,
        key_hint=cred.key_hint if cred is not None else None,
        last_synced_at=connector.last_synced_at,
        last_sync_status=connector.last_sync_status,
        last_error=connector.last_error,
        can_edit=can_edit,
        created_at=connector.created_at,
        updated_at=connector.updated_at,
    )


async def _load_connector_for_user(
    session: AsyncSession,
    *,
    connector_id: UUID,
    user_id: UUID,
    workspace_id: UUID | None,
    write: bool = False,
    for_update: bool = False,
) -> tuple[Connector, Bin]:
    stmt = (
        select(Connector)
        .where(Connector.id == connector_id)
        .options(selectinload(Connector.credential), selectinload(Connector.bin))
    )
    if for_update and isinstance(session, AsyncSession):
        stmt = stmt.with_for_update(of=Connector)
    connector = await session.scalar(stmt)
    if connector is None or connector.workspace_id != workspace_id:
        raise NotFoundError(message="Connector not found")
    target_bin = await require_bin_access(
        session,
        bin_id=connector.bin_id,
        user_id=user_id,
        write=write,
    )
    if target_bin.workspace_id != workspace_id:
        raise NotFoundError(message="Connector not found")
    return connector, target_bin


@router.get("", response_model=list[ConnectorResponse])
async def list_connectors(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[ConnectorResponse]:
    if workspace_id is not None:
        await require_workspace_member(session, workspace_id, current_user.id)
        bin_filter = Bin.workspace_id == workspace_id
    else:
        bin_filter = Bin.workspace_id.is_(None)

    rows = (
        await session.execute(
            select(Connector, bin_access_clause(current_user.id, write=True))
            .join(Bin, Bin.id == Connector.bin_id)
            .where(bin_filter, bin_access_clause(current_user.id))
            .options(selectinload(Connector.credential), selectinload(Connector.bin))
            .order_by(Connector.created_at.desc(), Connector.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()

    return [
        _serialize_connector(connector, can_edit=bool(can_edit))
        for connector, can_edit in rows
    ]


@router.post("", response_model=ConnectorResponse, status_code=status.HTTP_201_CREATED)
async def create_connector(
    payload: ConnectorCreateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> ConnectorResponse:
    target_bin = await require_bin_access(
        session,
        bin_id=payload.bin_id,
        user_id=current_user.id,
        write=True,
    )
    if target_bin.workspace_id != workspace_id:
        raise ForbiddenError(message="Selected bin does not belong to the active workspace")

    cleaned_config = _validate_connector_inputs(
        provider=payload.provider,
        config=payload.config,
        credentials=payload.credentials,
        require_credentials=True,
    )

    connector = Connector(
        workspace_id=target_bin.workspace_id,
        bin_id=target_bin.id,
        created_by=current_user.id,
        provider=payload.provider,
        name=payload.name,
        config_json=cleaned_config,
        sync_schedule=payload.sync_schedule,
        enabled=payload.enabled,
    )
    session.add(connector)
    await session.flush()

    credential: ConnectorCredential | None = None
    if payload.credentials:
        try:
            encrypted = encrypt_secret_payload(payload.credentials, settings=get_settings())
        except CredentialCipherError as exc:
            raise BadRequestError(code="encryption_unavailable", message=str(exc)) from exc
        credential = ConnectorCredential(
            connector_id=connector.id,
            encrypted_payload=encrypted,
            key_hint=build_key_hint(payload.credentials),
        )
        session.add(credential)

    if target_bin.workspace_id is not None:
        audit(
            session,
            target_bin.workspace_id,
            current_user.id,
            "connector.created",
            "connector",
            connector.id,
            provider=payload.provider.value,
            bin_id=str(target_bin.id),
        )

    await session.commit()
    connector.credential = credential
    connector.bin = target_bin
    return _serialize_connector(connector, bin_title=target_bin.title, can_edit=True)


@router.patch("/{connector_id}", response_model=ConnectorResponse)
async def update_connector(
    connector_id: UUID,
    payload: ConnectorUpdateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> ConnectorResponse:
    connector, target_bin = await _load_connector_for_user(
        session,
        connector_id=connector_id,
        user_id=current_user.id,
        workspace_id=workspace_id,
        write=True,
    )

    if payload.name is not None:
        connector.name = payload.name
    if payload.config is not None:
        connector.config_json = _validate_connector_inputs(
            provider=connector.provider,
            config=payload.config,
            credentials=payload.credentials,
            require_credentials=payload.credentials is not None,
        )
    elif payload.credentials is not None:
        _validate_connector_inputs(
            provider=connector.provider,
            config=connector.config_json or {},
            credentials=payload.credentials,
            require_credentials=True,
        )
    if payload.sync_schedule is not None:
        connector.sync_schedule = payload.sync_schedule
    if payload.enabled is not None:
        connector.enabled = payload.enabled

    if payload.credentials is not None:
        try:
            encrypted = encrypt_secret_payload(payload.credentials, settings=get_settings())
        except CredentialCipherError as exc:
            raise BadRequestError(code="encryption_unavailable", message=str(exc)) from exc
        hint = build_key_hint(payload.credentials)
        if connector.credential is None:
            cred = ConnectorCredential(
                connector_id=connector.id,
                encrypted_payload=encrypted,
                key_hint=hint,
            )
            session.add(cred)
            connector.credential = cred
        else:
            connector.credential.encrypted_payload = encrypted
            connector.credential.key_hint = hint

    if target_bin.workspace_id is not None:
        audit(
            session,
            target_bin.workspace_id,
            current_user.id,
            "connector.updated",
            "connector",
            connector.id,
            provider=connector.provider.value,
            enabled=connector.enabled,
        )

    await session.commit()
    connector.bin = target_bin
    return _serialize_connector(connector, bin_title=target_bin.title, can_edit=True)


@router.delete("/{connector_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connector(
    connector_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> Response:
    connector, target_bin = await _load_connector_for_user(
        session,
        connector_id=connector_id,
        user_id=current_user.id,
        workspace_id=workspace_id,
        write=True,
    )
    if target_bin.workspace_id is not None:
        audit(
            session,
            target_bin.workspace_id,
            current_user.id,
            "connector.deleted",
            "connector",
            connector.id,
            provider=connector.provider.value,
            bin_id=str(target_bin.id),
        )
    await session.delete(connector)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{connector_id}/sync", response_model=SyncRunResponse, status_code=status.HTTP_202_ACCEPTED)
async def trigger_connector_sync(
    connector_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> SyncRunResponse:
    connector, target_bin = await _load_connector_for_user(
        session,
        connector_id=connector_id,
        user_id=current_user.id,
        workspace_id=workspace_id,
        write=True,
        for_update=True,
    )
    if is_connector_sync_in_flight(connector):
        raise AppError(
            status_code=409,
            code="sync_in_progress",
            message="A sync is already queued or running for this source.",
        )
    sync_run = SyncRun(
        connector_id=connector.id,
        status=SyncRunStatus.QUEUED,
        trigger=SyncTrigger.MANUAL,
    )
    connector.last_sync_status = SyncRunStatus.QUEUED.value
    connector.last_error = None
    session.add(sync_run)
    if target_bin.workspace_id is not None:
        audit(
            session,
            target_bin.workspace_id,
            current_user.id,
            "connector.sync_triggered",
            "connector",
            connector.id,
            provider=connector.provider.value,
        )
    await session.commit()

    await dispatch_connector_sync(
        connector_id=connector.id,
        trigger=SyncTrigger.MANUAL,
        sync_run_id=sync_run.id,
    )
    return SyncRunResponse.model_validate(sync_run)


@router.get("/{connector_id}/runs", response_model=list[SyncRunResponse])
async def list_connector_runs(
    connector_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> list[SyncRunResponse]:
    connector, _target_bin = await _load_connector_for_user(
        session,
        connector_id=connector_id,
        user_id=current_user.id,
        workspace_id=workspace_id,
        write=False,
    )
    runs = list(
        await session.scalars(
            select(SyncRun)
            .where(SyncRun.connector_id == connector.id)
            .order_by(SyncRun.created_at.desc())
            .limit(20)
        )
    )
    return [SyncRunResponse.model_validate(run) for run in runs]
