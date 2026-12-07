"""one erp record per order

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-07 14:48:25.240301

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_index(op.f("ix_erp_records_tenant_id_order_external_id"), table_name="erp_records")
    op.create_unique_constraint(
        op.f("uq_erp_records_tenant_id_order_external_id"),
        "erp_records",
        ["tenant_id", "order_external_id"],
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        op.f("uq_erp_records_tenant_id_order_external_id"), "erp_records", type_="unique"
    )
    op.create_index(
        op.f("ix_erp_records_tenant_id_order_external_id"),
        "erp_records",
        ["tenant_id", "order_external_id"],
        unique=False,
    )
