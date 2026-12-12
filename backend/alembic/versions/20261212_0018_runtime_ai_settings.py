"""Add ai_provider_settings table for DB-backed encrypted LLM/RAG configuration.

Revision ID: 20261212_0018
Revises: 20261211_0017
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261212_0018"
down_revision: Union[str, Sequence[str], None] = "20261211_0017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ai_provider_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("llm_provider", sa.String(length=64), nullable=True),
        sa.Column("llm_model", sa.String(length=160), nullable=True),
        sa.Column("llm_base_url", sa.String(length=512), nullable=True),
        sa.Column("embedding_provider", sa.String(length=64), nullable=True),
        sa.Column("embedding_model", sa.String(length=160), nullable=True),
        sa.Column("embedding_dimensions", sa.Integer(), nullable=True),
        sa.Column("reranker_provider", sa.String(length=32), nullable=True),
        sa.Column("reranker_model", sa.String(length=160), nullable=True),
        sa.Column(
            "default_verification_mode",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'balanced'"),
        ),
        sa.Column("retrieval_top_k", sa.Integer(), nullable=True),
        sa.Column("encrypted_api_keys_json", sa.Text(), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_ai_provider_settings_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_ai_provider_settings_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"],
            ["users.id"],
            name=op.f("fk_ai_provider_settings_updated_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_provider_settings")),
    )
    op.create_index(
        "uq_ai_provider_settings_personal",
        "ai_provider_settings",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("workspace_id IS NULL"),
    )
    op.create_index(
        "uq_ai_provider_settings_workspace",
        "ai_provider_settings",
        ["workspace_id"],
        unique=True,
        postgresql_where=sa.text("workspace_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_ai_provider_settings_workspace", table_name="ai_provider_settings")
    op.drop_index("uq_ai_provider_settings_personal", table_name="ai_provider_settings")
    op.drop_table("ai_provider_settings")
