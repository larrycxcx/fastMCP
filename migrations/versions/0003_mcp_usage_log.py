"""mcp usage log

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-07 16:58:25.578988

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "mcp_tool_calls",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("key_id", sa.Uuid(), nullable=False),
        sa.Column("call_id", sa.String(length=128), nullable=False),
        sa.Column("request_ids", postgresql.ARRAY(sa.String(length=128)), nullable=False),
        sa.Column("tool", sa.String(length=64), nullable=False),
        sa.Column("arguments", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column(
            "outcome",
            sa.Enum(
                "ok",
                "rejected",
                "error",
                name="mcp_outcome",
                native_enum=False,
                create_constraint=True,
                length=20,
            ),
            nullable=False,
        ),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("client_name", sa.String(length=100), nullable=True),
        sa.Column("client_version", sa.String(length=50), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "duration_ms >= 0", name=op.f("ck_mcp_tool_calls_duration_ms_non_negative")
        ),
        sa.ForeignKeyConstraint(
            ["key_id"], ["api_keys.id"], name=op.f("fk_mcp_tool_calls_key_id_api_keys")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_mcp_tool_calls_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mcp_tool_calls")),
        sa.UniqueConstraint(
            "tenant_id", "call_id", name=op.f("uq_mcp_tool_calls_tenant_id_call_id")
        ),
    )
    op.create_index(
        "ix_mcp_tool_calls_tenant_id_created_at",
        "mcp_tool_calls",
        ["tenant_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_mcp_tool_calls_tenant_id_tool_created_at",
        "mcp_tool_calls",
        ["tenant_id", "tool", "created_at"],
        unique=False,
    )
    op.add_column("audit_logs", sa.Column("mcp_call_id", sa.String(length=128), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("audit_logs", "mcp_call_id")
    op.drop_index("ix_mcp_tool_calls_tenant_id_tool_created_at", table_name="mcp_tool_calls")
    op.drop_index("ix_mcp_tool_calls_tenant_id_created_at", table_name="mcp_tool_calls")
    op.drop_table("mcp_tool_calls")
