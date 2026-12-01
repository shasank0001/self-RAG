"""Add A2A peers and durable inbound A2A tasks tables.

Revision ID: 20261201_0011
Revises: 20261201_0010
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "20261201_0011"
down_revision = "20261201_0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "a2a_peers",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("workspace_id", pg.UUID(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True),
        sa.Column("created_by", pg.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("agent_card_url", sa.Text(), nullable=False),
        sa.Column("endpoint_url", sa.Text(), nullable=True),
        sa.Column("encrypted_auth_header", sa.Text(), nullable=True),
        sa.Column("key_hint", sa.String(64), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("require_approval", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("capabilities_json", pg.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("skills_json", pg.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("last_discovered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_a2a_peers_workspace_id", "a2a_peers", ["workspace_id"])
    op.create_index("ix_a2a_peers_created_by", "a2a_peers", ["created_by"])

    op.create_table(
        "a2a_tasks",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("context_id", sa.String(128), nullable=False),
        sa.Column("user_id", pg.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("workspace_id", pg.UUID(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True),
        sa.Column("state", sa.String(32), nullable=False, server_default="submitted"),
        sa.Column("input_text", sa.Text(), nullable=False),
        sa.Column("result_json", pg.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_a2a_tasks_owner_workspace", "a2a_tasks", ["user_id", "workspace_id"])
    op.create_index("ix_a2a_tasks_created_at", "a2a_tasks", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_a2a_tasks_created_at", table_name="a2a_tasks")
    op.drop_index("ix_a2a_tasks_owner_workspace", table_name="a2a_tasks")
    op.drop_table("a2a_tasks")

    op.drop_index("ix_a2a_peers_created_by", table_name="a2a_peers")
    op.drop_index("ix_a2a_peers_workspace_id", table_name="a2a_peers")
    op.drop_table("a2a_peers")
