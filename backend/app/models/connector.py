from __future__ import annotations

import enum
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, DateTime, Enum, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.bin import Bin
    from app.models.user import User


class ConnectorProvider(str, enum.Enum):
    WEB = "web"
    NOTION = "notion"
    GDRIVE = "gdrive"
    GITHUB = "github"
    LOCAL_FOLDER = "local_folder"


class ConnectorSchedule(str, enum.Enum):
    MANUAL = "manual"
    HOURLY = "hourly"
    DAILY = "daily"


class SyncRunStatus(str, enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class SyncTrigger(str, enum.Enum):
    MANUAL = "manual"
    SCHEDULED = "scheduled"


class Connector(Base):
    __tablename__ = "connectors"
    __table_args__ = (
        Index("ix_connectors_workspace_id", "workspace_id"),
        Index("ix_connectors_bin_id", "bin_id"),
        Index("ix_connectors_enabled_schedule", "enabled", "sync_schedule"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    workspace_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True
    )
    bin_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("bins.id", ondelete="CASCADE"), nullable=False
    )
    created_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    provider: Mapped[ConnectorProvider] = mapped_column(
        Enum(
            ConnectorProvider,
            name="connector_provider",
            values_callable=lambda enum_cls: [item.value for item in enum_cls],
        ),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    sync_schedule: Mapped[ConnectorSchedule] = mapped_column(
        Enum(
            ConnectorSchedule,
            name="connector_schedule",
            values_callable=lambda enum_cls: [item.value for item in enum_cls],
        ),
        nullable=False,
        default=ConnectorSchedule.MANUAL,
        server_default="manual",
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    sync_cursor: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    bin: Mapped["Bin"] = relationship()
    creator: Mapped["User | None"] = relationship()
    credential: Mapped["ConnectorCredential | None"] = relationship(
        back_populates="connector",
        cascade="all, delete-orphan",
        uselist=False,
    )
    sync_runs: Mapped[list["SyncRun"]] = relationship(
        back_populates="connector",
        cascade="all, delete-orphan",
        order_by="SyncRun.created_at.desc()",
    )


class ConnectorCredential(Base):
    __tablename__ = "connector_credentials"

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    connector_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("connectors.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )
    encrypted_payload: Mapped[str] = mapped_column(Text, nullable=False)
    key_hint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    connector: Mapped["Connector"] = relationship(back_populates="credential")


class SyncRun(Base):
    __tablename__ = "sync_runs"
    __table_args__ = (
        Index("ix_sync_runs_connector_created", "connector_id", "created_at"),
        CheckConstraint("status IN ('queued','running','succeeded','failed')", name="valid_sync_run_status"),
        CheckConstraint("trigger IN ('manual','scheduled')", name="valid_sync_run_trigger"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    connector_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("connectors.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[SyncRunStatus] = mapped_column(
        Enum(
            SyncRunStatus,
            name="sync_run_status",
            values_callable=lambda enum_cls: [item.value for item in enum_cls],
        ),
        nullable=False,
        default=SyncRunStatus.QUEUED,
        server_default="queued",
    )
    trigger: Mapped[SyncTrigger] = mapped_column(
        Enum(
            SyncTrigger,
            name="sync_run_trigger",
            values_callable=lambda enum_cls: [item.value for item in enum_cls],
        ),
        nullable=False,
        default=SyncTrigger.MANUAL,
        server_default="manual",
    )
    items_added: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    items_updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    items_deleted: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    items_skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    connector: Mapped["Connector"] = relationship(back_populates="sync_runs")
