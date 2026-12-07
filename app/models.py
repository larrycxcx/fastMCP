"""SQLAlchemy models (SPEC §4).

Conventions:
- Every table has a UUID ``id`` plus timezone-aware ``created_at`` / ``updated_at``.
- Money is ``Numeric(12, 2)`` mapped to ``Decimal``.
- Enums are stored as strings guarded by a CHECK constraint (no native Postgres enum types),
  so adding a value later is a simple constraint change.
- Constraint names follow a fixed naming convention so Alembic migrations stay deterministic.
"""

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    MetaData,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base with shared metadata and type mappings."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map: ClassVar[dict[Any, Any]] = {
        datetime: DateTime(timezone=True),
        Decimal: Numeric(12, 2),
    }


class Role(enum.StrEnum):
    """API key roles (SPEC §5)."""

    admin = "admin"
    operator = "operator"
    viewer = "viewer"
    agent = "agent"


class OrderStatus(enum.StrEnum):
    """Order lifecycle states."""

    pending = "pending"
    paid = "paid"
    fulfilled = "fulfilled"
    cancelled = "cancelled"
    refunded = "refunded"


class McpOutcome(enum.StrEnum):
    """How an MCP tool call ended (SPEC §7.1)."""

    ok = "ok"
    rejected = "rejected"  # 4xx from the API or invalid tool input
    error = "error"  # 5xx, network failure or unexpected exception


class ErpSyncStatus(enum.StrEnum):
    """Whether an order has been pushed to the ERP."""

    not_synced = "not_synced"
    synced = "synced"
    failed = "failed"


def _str_enum(enum_cls: type[enum.StrEnum], name: str) -> Enum:
    """A string column restricted to ``enum_cls`` values by a named CHECK constraint."""
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=20,
        validate_strings=True,
        values_callable=lambda members: [member.value for member in members],
    )


class TimestampedBase(Base):
    """Abstract base adding ``id``, ``created_at`` and ``updated_at``."""

    __abstract__ = True

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Tenant(TimestampedBase):
    """A company using the service."""

    __tablename__ = "tenants"

    name: Mapped[str] = mapped_column(String(200), unique=True)
    slug: Mapped[str] = mapped_column(String(63), unique=True)


class ApiKey(TimestampedBase):
    """An API key. Only the SHA-256 hash of the raw key is stored."""

    __tablename__ = "api_keys"

    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    key_prefix: Mapped[str] = mapped_column(String(8))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[Role] = mapped_column(_str_enum(Role, "api_key_role"))
    is_active: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    last_used_at: Mapped[datetime | None]


class Customer(TimestampedBase):
    """A customer as known by the source system."""

    __tablename__ = "customers"
    __table_args__ = (UniqueConstraint("tenant_id", "external_id"),)

    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    external_id: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320))


class Order(TimestampedBase):
    """An order. ``total_amount`` always equals the sum of its items (service-layer rule)."""

    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("tenant_id", "external_id"),
        CheckConstraint("total_amount >= 0", name="total_amount_non_negative"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_iso4217"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_orders_tenant_id_created_at", "tenant_id", "created_at"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id"), index=True)
    external_id: Mapped[str] = mapped_column(String(100))
    currency: Mapped[str] = mapped_column(String(3))
    total_amount: Mapped[Decimal]
    status: Mapped[OrderStatus] = mapped_column(
        _str_enum(OrderStatus, "order_status"),
        default=OrderStatus.pending,
        server_default=OrderStatus.pending.value,
    )
    source: Mapped[str] = mapped_column(String(50))
    erp_sync_status: Mapped[ErpSyncStatus] = mapped_column(
        _str_enum(ErpSyncStatus, "erp_sync_status"),
        default=ErpSyncStatus.not_synced,
        server_default=ErpSyncStatus.not_synced.value,
    )
    erp_reference: Mapped[str | None] = mapped_column(String(100))
    version: Mapped[int] = mapped_column(default=1, server_default=text("1"))

    customer: Mapped[Customer] = relationship()
    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        # Items are replaced as a set, so they share created_at; sort for a stable output.
        order_by=lambda: (OrderItem.sku, OrderItem.id),
    )


class OrderItem(TimestampedBase):
    """A line on an order."""

    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_price >= 0", name="unit_price_non_negative"),
    )

    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    sku: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(String(500))
    quantity: Mapped[int]
    unit_price: Mapped[Decimal]

    order: Mapped[Order] = relationship(back_populates="items")


class AuditLog(TimestampedBase):
    """One row per write: who did what to which entity, with before/after snapshots."""

    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_tenant_id_created_at", "tenant_id", "created_at"),)

    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    actor_key_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_keys.id"))
    actor_role: Mapped[str | None] = mapped_column(String(20))
    action: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[uuid.UUID | None]
    request_id: Mapped[str | None] = mapped_column(String(128))
    # Set when the write came from an MCP tool call (X-MCP-Call-ID).
    mcp_call_id: Mapped[str | None] = mapped_column(String(128))
    # none_as_null: a missing snapshot is SQL NULL, not the JSON value null.
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))


class ErpRecord(TimestampedBase):
    """A record on the simulated ERP side, used for reconciliation."""

    __tablename__ = "erp_records"
    # The simulated ERP holds at most one invoice per order.
    __table_args__ = (
        UniqueConstraint("tenant_id", "erp_reference"),
        UniqueConstraint("tenant_id", "order_external_id"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    order_external_id: Mapped[str] = mapped_column(String(100))
    erp_reference: Mapped[str] = mapped_column(String(100))
    amount: Mapped[Decimal]
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(20))


class McpToolCall(TimestampedBase):
    """Usage log: one row per MCP tool call (SPEC §7.1). Append-only, not audited."""

    __tablename__ = "mcp_tool_calls"
    __table_args__ = (
        UniqueConstraint("tenant_id", "call_id"),
        CheckConstraint("duration_ms >= 0", name="duration_ms_non_negative"),
        Index("ix_mcp_tool_calls_tenant_id_created_at", "tenant_id", "created_at"),
        Index("ix_mcp_tool_calls_tenant_id_tool_created_at", "tenant_id", "tool", "created_at"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    key_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("api_keys.id"))
    call_id: Mapped[str] = mapped_column(String(128))
    # X-Request-ID of every API request the call made, in order (retries included).
    request_ids: Mapped[list[str]] = mapped_column(ARRAY(String(128)))
    tool: Mapped[str] = mapped_column(String(64))
    arguments: Mapped[dict[str, Any]] = mapped_column(JSONB)
    reason: Mapped[str | None] = mapped_column(String(500))
    outcome: Mapped[McpOutcome] = mapped_column(_str_enum(McpOutcome, "mcp_outcome"))
    http_status: Mapped[int | None]
    error_code: Mapped[str | None] = mapped_column(String(64))
    duration_ms: Mapped[int]
    client_name: Mapped[str | None] = mapped_column(String(100))
    client_version: Mapped[str | None] = mapped_column(String(50))
