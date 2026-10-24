"""Company workspaces, membership and explicit bin sharing.

Revision ID: 20261024_0006
Revises: 20260321_0005
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "20261024_0006"
down_revision = "20260321_0005"
branch_labels = None
depends_on = None


def identity():
    return [
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def reference(name, target, nullable=False, ondelete="CASCADE", primary_key=False):
    return sa.Column(
        name,
        pg.UUID(as_uuid=True),
        sa.ForeignKey(target, ondelete=ondelete),
        nullable=nullable,
        primary_key=primary_key,
    )


def upgrade():
    op.create_table(
        "workspaces",
        *identity(),
        sa.Column("name", sa.String(120), nullable=False),
        reference("created_by", "users.id", True, "SET NULL"),
    )
    op.create_table(
        "workspace_members",
        *identity(),
        reference("workspace_id", "workspaces.id"),
        reference("user_id", "users.id"),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.UniqueConstraint("workspace_id", "user_id"),
        sa.CheckConstraint("role IN ('owner','admin','editor','viewer')", name="valid_role"),
    )
    op.create_table(
        "workspace_invitations",
        *identity(),
        reference("workspace_id", "workspaces.id"),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        reference("created_by", "users.id", True, "SET NULL"),
        sa.CheckConstraint("role IN ('admin','editor','viewer')", name="valid_role"),
        sa.CheckConstraint("status IN ('pending','accepted','revoked','expired')", name="valid_status"),
    )
    op.create_table(
        "workspace_groups",
        *identity(),
        reference("workspace_id", "workspaces.id"),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.CheckConstraint("kind IN ('department','project')", name="valid_kind"),
    )
    op.create_table(
        "workspace_group_members",
        reference("group_id", "workspace_groups.id", primary_key=True),
        reference("user_id", "users.id", primary_key=True),
    )
    op.add_column("bins", reference("workspace_id", "workspaces.id", True))
    op.add_column("bins", sa.Column("visibility", sa.String(16), nullable=False, server_default="private"))
    op.create_check_constraint(
        "valid_visibility",
        "bins",
        "visibility IN ('private','workspace','restricted') AND (workspace_id IS NOT NULL OR visibility = 'private')",
    )
    op.add_column("chat_sessions", reference("workspace_id", "workspaces.id", True))
    op.create_table(
        "bin_grants",
        *identity(),
        reference("bin_id", "bins.id"),
        reference("user_id", "users.id", True),
        reference("group_id", "workspace_groups.id", True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.UniqueConstraint("bin_id", "user_id", name="uq_bin_grants_bin_user"),
        sa.UniqueConstraint("bin_id", "group_id", name="uq_bin_grants_bin_group"),
        sa.CheckConstraint("(user_id IS NULL) <> (group_id IS NULL)", name="one_principal"),
        sa.CheckConstraint("role IN ('editor','viewer')", name="valid_role"),
    )
    op.create_table(
        "workspace_audit_events",
        *identity(),
        reference("workspace_id", "workspaces.id"),
        reference("actor_id", "users.id", True, "SET NULL"),
        sa.Column("action", sa.String(80), nullable=False),
        sa.Column("resource_type", sa.String(40), nullable=False),
        sa.Column("resource_id", sa.String(80), nullable=False),
        sa.Column("details", pg.JSONB(), nullable=False),
    )
    for table, column in [
        ("workspace_members", "workspace_id"),
        ("workspace_members", "user_id"),
        ("workspace_invitations", "workspace_id"),
        ("workspace_groups", "workspace_id"),
        ("bins", "workspace_id"),
        ("chat_sessions", "workspace_id"),
        ("bin_grants", "bin_id"),
    ]:
        op.create_index(f"ix_{table}_{column}", table, [column])
    op.create_index(
        "ix_workspace_audit_events_workspace_created", "workspace_audit_events", ["workspace_id", "created_at"]
    )


def downgrade():
    op.drop_table("workspace_audit_events")
    op.drop_table("bin_grants")
    op.drop_column("chat_sessions", "workspace_id")
    op.drop_constraint(op.f("ck_bins_valid_visibility"), "bins", type_="check")
    op.drop_column("bins", "visibility")
    op.drop_column("bins", "workspace_id")
    op.drop_table("workspace_group_members")
    op.drop_table("workspace_groups")
    op.drop_table("workspace_invitations")
    op.drop_table("workspace_members")
    op.drop_table("workspaces")
