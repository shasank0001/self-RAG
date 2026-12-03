from __future__ import annotations

import enum
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.bin import Bin
    from app.models.user import User


class MemoryKind(str, enum.Enum):
    SEMANTIC = "semantic"
    EPISODIC = "episodic"


class DigestCadence(str, enum.Enum):
    DAILY = "daily"
    WEEKLY = "weekly"


class DigestRunStatus(str, enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class UserMemory(Base):
    __tablename__ = "user_memories"
    __table_args__ = (
        Index("ix_user_memories_user_workspace", "user_id", "workspace_id"),
        Index("ix_user_memories_kind_enabled", "kind", "enabled"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[MemoryKind] = mapped_column(
        Enum(
            MemoryKind,
            name="memory_kind",
            values_callable=lambda enum_cls: [item.value for item in enum_cls],
        ),
        nullable=False,
        default=MemoryKind.SEMANTIC,
        server_default="semantic",
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source_session_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("chat_sessions.id", ondelete="SET NULL"), nullable=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    embedding: Mapped[list[float] | None] = mapped_column(Vector(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    user: Mapped["User"] = relationship()


class DigestSchedule(Base):
    __tablename__ = "digest_schedules"
    __table_args__ = (
        Index("ix_digest_schedules_workspace_id", "workspace_id"),
        Index("ix_digest_schedules_created_by", "created_by"),
        Index("ix_digest_schedules_enabled_cadence", "enabled", "cadence"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    workspace_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True
    )
    bin_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("bins.id", ondelete="CASCADE"), nullable=True
    )
    created_by: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    cadence: Mapped[DigestCadence] = mapped_column(
        Enum(
            DigestCadence,
            name="digest_cadence",
            values_callable=lambda enum_cls: [item.value for item in enum_cls],
        ),
        nullable=False,
        default=DigestCadence.DAILY,
        server_default="daily",
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    bin: Mapped["Bin | None"] = relationship()
    creator: Mapped["User"] = relationship()
    runs: Mapped[list["DigestRun"]] = relationship(
        back_populates="schedule",
        cascade="all, delete-orphan",
        order_by="DigestRun.created_at.desc()",
    )


class DigestRun(Base):
    __tablename__ = "digest_runs"
    __table_args__ = (Index("ix_digest_runs_schedule_created", "schedule_id", "created_at"),)

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    schedule_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("digest_schedules.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[DigestRunStatus] = mapped_column(
        Enum(
            DigestRunStatus,
            name="digest_run_status",
            values_callable=lambda enum_cls: [item.value for item in enum_cls],
        ),
        nullable=False,
        default=DigestRunStatus.QUEUED,
        server_default="queued",
    )
    trigger: Mapped[str] = mapped_column(String(20), nullable=False, default="manual", server_default="manual")
    window_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    window_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    items_covered: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    summary_markdown: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    citations_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )

    schedule: Mapped["DigestSchedule"] = relationship(back_populates="runs")
