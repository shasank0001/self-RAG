"""Add user_memories, digest_schedules, and digest_runs tables.

Revision ID: 20261201_0012
Revises: 20261201_0011
"""

from alembic import op
from pgvector.sqlalchemy import Vector
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "20261201_0012"
down_revision = "20261201_0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    memory_kind = pg.ENUM("semantic", "episodic", name="memory_kind", create_type=False)
    digest_cadence = pg.ENUM("daily", "weekly", name="digest_cadence", create_type=False)
    digest_run_status = pg.ENUM("queued", "running", "succeeded", "failed", name="digest_run_status", create_type=False)

    memory_kind.create(op.get_bind(), checkfirst=True)
    digest_cadence.create(op.get_bind(), checkfirst=True)
    digest_run_status.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "user_memories",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", pg.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("workspace_id", pg.UUID(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True),
        sa.Column("kind", memory_kind, nullable=False, server_default="semantic"),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("source_session_id", pg.UUID(as_uuid=True), sa.ForeignKey("chat_sessions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("embedding", Vector(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_user_memories_user_workspace", "user_memories", ["user_id", "workspace_id"])
    op.create_index("ix_user_memories_kind_enabled", "user_memories", ["kind", "enabled"])

    op.create_table(
        "digest_schedules",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("workspace_id", pg.UUID(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True),
        sa.Column("bin_id", pg.UUID(as_uuid=True), sa.ForeignKey("bins.id", ondelete="CASCADE"), nullable=True),
        sa.Column("created_by", pg.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("cadence", digest_cadence, nullable=False, server_default="daily"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_status", sa.String(20), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_digest_schedules_workspace_id", "digest_schedules", ["workspace_id"])
    op.create_index("ix_digest_schedules_created_by", "digest_schedules", ["created_by"])
    op.create_index("ix_digest_schedules_enabled_cadence", "digest_schedules", ["enabled", "cadence"])

    op.create_table(
        "digest_runs",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("schedule_id", pg.UUID(as_uuid=True), sa.ForeignKey("digest_schedules.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", digest_run_status, nullable=False, server_default="queued"),
        sa.Column("trigger", sa.String(20), nullable=False, server_default="manual"),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("items_covered", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("summary_markdown", sa.Text(), nullable=False, server_default=""),
        sa.Column("citations_json", pg.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_digest_runs_schedule_id", "digest_runs", ["schedule_id"])
    op.create_index("ix_digest_runs_schedule_created", "digest_runs", ["schedule_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_digest_runs_schedule_created", table_name="digest_runs")
    op.drop_index("ix_digest_runs_schedule_id", table_name="digest_runs")
    op.drop_table("digest_runs")

    op.drop_index("ix_digest_schedules_enabled_cadence", table_name="digest_schedules")
    op.drop_index("ix_digest_schedules_created_by", table_name="digest_schedules")
    op.drop_index("ix_digest_schedules_workspace_id", table_name="digest_schedules")
    op.drop_table("digest_schedules")

    op.drop_index("ix_user_memories_kind_enabled", table_name="user_memories")
    op.drop_index("ix_user_memories_user_workspace", table_name="user_memories")
    op.drop_table("user_memories")

    pg.ENUM(name="digest_run_status").drop(op.get_bind(), checkfirst=True)
    pg.ENUM(name="digest_cadence").drop(op.get_bind(), checkfirst=True)
    pg.ENUM(name="memory_kind").drop(op.get_bind(), checkfirst=True)
