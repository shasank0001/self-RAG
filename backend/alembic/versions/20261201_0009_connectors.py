"""Add automated data connectors, encrypted credentials, sync runs, and external item fields.

Revision ID: 20261201_0009
Revises: 20261201_0008
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "20261201_0009"
down_revision = "20261201_0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Extend existing item_source_type enum safely outside a transaction block for Postgres compatibility.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE item_source_type ADD VALUE IF NOT EXISTS 'web'")
        op.execute("ALTER TYPE item_source_type ADD VALUE IF NOT EXISTS 'notion'")
        op.execute("ALTER TYPE item_source_type ADD VALUE IF NOT EXISTS 'gdrive'")

    connector_provider = pg.ENUM("web", "notion", "gdrive", name="connector_provider", create_type=False)
    connector_schedule = pg.ENUM("manual", "hourly", "daily", name="connector_schedule", create_type=False)
    sync_run_status = pg.ENUM("queued", "running", "succeeded", "failed", name="sync_run_status", create_type=False)
    sync_run_trigger = pg.ENUM("manual", "scheduled", name="sync_run_trigger", create_type=False)

    connector_provider.create(op.get_bind(), checkfirst=True)
    connector_schedule.create(op.get_bind(), checkfirst=True)
    sync_run_status.create(op.get_bind(), checkfirst=True)
    sync_run_trigger.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "connectors",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("workspace_id", pg.UUID(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True),
        sa.Column("bin_id", pg.UUID(as_uuid=True), sa.ForeignKey("bins.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by", pg.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("provider", connector_provider, nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("config_json", pg.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("sync_schedule", connector_schedule, nullable=False, server_default="manual"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("sync_cursor", sa.Text(), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_status", sa.String(20), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_connectors_workspace_id", "connectors", ["workspace_id"])
    op.create_index("ix_connectors_bin_id", "connectors", ["bin_id"])
    op.create_index("ix_connectors_enabled_schedule", "connectors", ["enabled", "sync_schedule"])

    op.create_table(
        "connector_credentials",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "connector_id",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("connectors.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("encrypted_payload", sa.Text(), nullable=False),
        sa.Column("key_hint", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_connector_credentials_connector_id", "connector_credentials", ["connector_id"], unique=True)

    op.create_table(
        "sync_runs",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "connector_id",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("connectors.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sync_run_status, nullable=False, server_default="queued"),
        sa.Column("trigger", sync_run_trigger, nullable=False, server_default="manual"),
        sa.Column("items_added", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("items_updated", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("items_deleted", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("items_skipped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('queued','running','succeeded','failed')", name="valid_sync_run_status"),
        sa.CheckConstraint("trigger IN ('manual','scheduled')", name="valid_sync_run_trigger"),
    )
    op.create_index("ix_sync_runs_connector_id", "sync_runs", ["connector_id"])
    op.create_index("ix_sync_runs_connector_created", "sync_runs", ["connector_id", "created_at"])

    op.add_column(
        "items",
        sa.Column("connector_id", pg.UUID(as_uuid=True), sa.ForeignKey("connectors.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("items", sa.Column("external_id", sa.String(512), nullable=True))
    op.add_column("items", sa.Column("external_url", sa.Text(), nullable=True))
    op.add_column("items", sa.Column("source_content_hash", sa.String(64), nullable=True))
    op.add_column("items", sa.Column("source_updated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("items", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_items_connector_id", "items", ["connector_id"])
    op.create_index(
        "uq_items_connector_bin_external_id",
        "items",
        ["connector_id", "bin_id", "external_id"],
        unique=True,
        postgresql_where=sa.text("connector_id IS NOT NULL AND external_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_items_connector_bin_external_id", table_name="items")
    op.drop_index("ix_items_connector_id", table_name="items")
    op.drop_column("items", "deleted_at")
    op.drop_column("items", "source_updated_at")
    op.drop_column("items", "source_content_hash")
    op.drop_column("items", "external_url")
    op.drop_column("items", "external_id")
    op.drop_column("items", "connector_id")

    op.drop_index("ix_sync_runs_connector_created", table_name="sync_runs")
    op.drop_index("ix_sync_runs_connector_id", table_name="sync_runs")
    op.drop_table("sync_runs")

    op.drop_index("ix_connector_credentials_connector_id", table_name="connector_credentials")
    op.drop_table("connector_credentials")

    op.drop_index("ix_connectors_enabled_schedule", table_name="connectors")
    op.drop_index("ix_connectors_bin_id", table_name="connectors")
    op.drop_index("ix_connectors_workspace_id", table_name="connectors")
    op.drop_table("connectors")

    pg.ENUM(name="sync_run_trigger").drop(op.get_bind(), checkfirst=True)
    pg.ENUM(name="sync_run_status").drop(op.get_bind(), checkfirst=True)
    pg.ENUM(name="connector_schedule").drop(op.get_bind(), checkfirst=True)
    pg.ENUM(name="connector_provider").drop(op.get_bind(), checkfirst=True)
