"""Order business rules: idempotent upsert, totals, status transitions, optimistic locking.

Every query is filtered by the caller's tenant. Rows being changed are locked with
``SELECT ... FOR UPDATE`` so concurrent writers serialize instead of overwriting each other.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.orm import Session, selectinload

from app.audit import record_audit
from app.auth import Principal
from app.errors import AppError
from app.models import Customer, ErpSyncStatus, Order, OrderItem, OrderStatus, Role
from app.pagination import Page, paginate
from app.schemas import OrderItemIn, OrderUpsert

CENT = Decimal("0.01")
MAX_TOTAL = Decimal("9999999999.99")  # Numeric(12, 2)
DEFAULT_SOURCE = "manual"

ALLOWED_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.pending: frozenset({OrderStatus.paid, OrderStatus.cancelled}),
    OrderStatus.paid: frozenset(
        {OrderStatus.fulfilled, OrderStatus.refunded, OrderStatus.cancelled}
    ),
    OrderStatus.fulfilled: frozenset({OrderStatus.refunded}),
    OrderStatus.cancelled: frozenset(),
    OrderStatus.refunded: frozenset(),
}

# Orders that involve money and therefore belong in the ERP (reconciled, syncable).
ERP_STATUSES = frozenset({OrderStatus.paid, OrderStatus.fulfilled, OrderStatus.refunded})

# Agents may move orders forward but never cancel or refund them (SPEC §5, §7).
AGENT_FORBIDDEN_STATUSES = frozenset({OrderStatus.cancelled, OrderStatus.refunded})

ItemKey = tuple[str, str, int, Decimal]


@dataclass(frozen=True)
class OrderUpsertResult:
    """The order and whether this call created it."""

    order: Order
    created: bool


@dataclass(frozen=True)
class OrderFilters:
    """Optional filters for listing orders."""

    status: OrderStatus | None = None
    customer_external_id: str | None = None
    erp_sync_status: ErpSyncStatus | None = None
    created_from: datetime | None = None  # inclusive
    created_to: datetime | None = None  # exclusive


# --- Pure rules ----------------------------------------------------------------------------


def compute_total(items: list[OrderItemIn]) -> Decimal:
    """Sum of ``quantity * unit_price``, exact to the cent."""
    total = sum((item.unit_price * item.quantity for item in items), Decimal("0"))
    return total.quantize(CENT)


def check_status_permission(actor: Principal | None, new_status: OrderStatus) -> None:
    """403 if the actor's role may not set ``new_status``. ``None`` is the system (seed)."""
    if actor is None:
        return
    if actor.role == Role.viewer or (
        actor.role == Role.agent and new_status in AGENT_FORBIDDEN_STATUSES
    ):
        raise AppError(
            403,
            "insufficient_role",
            f"Role '{actor.role}' is not allowed to set an order to '{new_status}'",
        )


def check_transition(current: OrderStatus, new_status: OrderStatus) -> None:
    """409 ``invalid_status_transition`` unless ``current -> new_status`` is allowed."""
    if new_status not in ALLOWED_TRANSITIONS[current]:
        allowed = ", ".join(sorted(ALLOWED_TRANSITIONS[current])) or "none"
        raise AppError(
            409,
            "invalid_status_transition",
            f"Cannot change status from '{current}' to '{new_status}' (allowed: {allowed})",
        )


def _item_keys(items: Iterable[OrderItemIn | OrderItem]) -> list[ItemKey]:
    """Order-independent comparison key for a set of items."""
    return sorted((i.sku, i.description, i.quantity, i.unit_price.quantize(CENT)) for i in items)


def snapshot(order: Order) -> dict[str, Any]:
    """Audit snapshot of an order, including its items."""
    return {
        "id": order.id,
        "external_id": order.external_id,
        "customer_id": order.customer_id,
        "currency": order.currency,
        "total_amount": order.total_amount,
        "status": order.status,
        "source": order.source,
        "erp_sync_status": order.erp_sync_status,
        "erp_reference": order.erp_reference,
        "version": order.version,
        "items": [
            {
                "sku": i.sku,
                "description": i.description,
                "quantity": i.quantity,
                "unit_price": i.unit_price,
            }
            for i in sorted(order.items, key=lambda i: (i.sku, i.description))
        ],
    }


# --- Queries -------------------------------------------------------------------------------


def _tenant_orders(tenant_id: uuid.UUID) -> Select[Order]:
    return (
        select(Order)
        .where(Order.tenant_id == tenant_id)
        .options(selectinload(Order.customer), selectinload(Order.items))
    )


def get_order(db: Session, tenant_id: uuid.UUID, order_id: uuid.UUID) -> Order:
    """One order of the tenant; 404 if missing or owned by another tenant."""
    order = db.scalar(_tenant_orders(tenant_id).where(Order.id == order_id))
    if order is None:
        raise AppError(404, "order_not_found", "Order not found")
    return order


def get_order_by_external_id(db: Session, tenant_id: uuid.UUID, external_id: str) -> Order:
    """One order of the tenant by external ID; 404 if missing."""
    order = db.scalar(_tenant_orders(tenant_id).where(Order.external_id == external_id))
    if order is None:
        raise AppError(404, "order_not_found", f"Order '{external_id}' not found")
    return order


def list_orders(
    db: Session, tenant_id: uuid.UUID, filters: OrderFilters, limit: int, cursor: str | None
) -> Page[Order]:
    """A filtered page of the tenant's orders, newest first."""
    query = select(Order).where(Order.tenant_id == tenant_id).options(selectinload(Order.customer))
    if filters.status is not None:
        query = query.where(Order.status == filters.status)
    if filters.erp_sync_status is not None:
        query = query.where(Order.erp_sync_status == filters.erp_sync_status)
    if filters.customer_external_id is not None:
        query = query.join(Customer, Order.customer_id == Customer.id).where(
            Customer.tenant_id == tenant_id,
            Customer.external_id == filters.customer_external_id,
        )
    if filters.created_from is not None:
        query = query.where(Order.created_at >= filters.created_from)
    if filters.created_to is not None:
        query = query.where(Order.created_at < filters.created_to)
    return paginate(db, query, Order, limit, cursor)


# --- Writes --------------------------------------------------------------------------------


def upsert_order(
    db: Session,
    actor: Principal | None,
    tenant_id: uuid.UUID,
    external_id: str,
    data: OrderUpsert,
) -> OrderUpsertResult:
    """Create or update an order by external ID. Commits.

    Repeating the same body changes nothing (no version bump, no audit row). Items, currency
    and customer can only change while the order is pending. A status in the body is the
    initial status on create, and a checked transition on update.
    """
    customer = db.scalar(
        select(Customer).where(
            Customer.tenant_id == tenant_id, Customer.external_id == data.customer_external_id
        )
    )
    if customer is None:
        raise AppError(
            422,
            "customer_not_found",
            f"Customer '{data.customer_external_id}' not found; upsert the customer first",
        )
    total = compute_total(data.items)
    if total > MAX_TOTAL:
        raise AppError(422, "total_out_of_range", f"Order total {total} exceeds {MAX_TOTAL}")

    order = db.scalar(
        select(Order)
        .where(Order.tenant_id == tenant_id, Order.external_id == external_id)
        .with_for_update()
    )
    if order is None:
        order = _create_order(db, actor, tenant_id, external_id, customer, data, total)
        return OrderUpsertResult(order, created=True)

    before = snapshot(order)
    changed = _apply_content_changes(order, customer, data, total)
    if data.source is not None and data.source != order.source:
        order.source = data.source
        changed = True
    if data.status is not None and data.status != order.status:
        check_status_permission(actor, data.status)
        check_transition(order.status, data.status)
        order.status = data.status
        changed = True

    if changed:
        order.version += 1
        db.flush()
        _audit(db, actor, order, "order.upsert", before)
    db.commit()
    return OrderUpsertResult(order, created=False)


def _create_order(
    db: Session,
    actor: Principal | None,
    tenant_id: uuid.UUID,
    external_id: str,
    customer: Customer,
    data: OrderUpsert,
    total: Decimal,
) -> Order:
    status = data.status or OrderStatus.pending
    check_status_permission(actor, status)
    order = Order(
        tenant_id=tenant_id,
        customer=customer,
        external_id=external_id,
        currency=data.currency,
        total_amount=total,
        status=status,
        source=data.source or DEFAULT_SOURCE,
        erp_sync_status=ErpSyncStatus.not_synced,
        version=1,
        items=_build_items(data.items),
    )
    db.add(order)
    db.flush()
    _audit(db, actor, order, "order.upsert", before=None)
    db.commit()
    return order


def _apply_content_changes(
    order: Order, customer: Customer, data: OrderUpsert, total: Decimal
) -> bool:
    """Apply customer/currency/item changes; 409 if the order is no longer pending."""
    same = (
        order.customer_id == customer.id
        and order.currency == data.currency
        and _item_keys(order.items) == _item_keys(data.items)
    )
    if same:
        return False
    if order.status != OrderStatus.pending:
        raise AppError(
            409,
            "order_not_editable",
            f"Order '{order.external_id}' is {order.status}; items, currency and customer "
            "can only change while it is pending",
        )
    order.customer = customer
    order.currency = data.currency
    order.items = _build_items(data.items)
    order.total_amount = total
    return True


def _build_items(items: list[OrderItemIn]) -> list[OrderItem]:
    return [
        OrderItem(
            sku=i.sku, description=i.description, quantity=i.quantity, unit_price=i.unit_price
        )
        for i in items
    ]


def change_status(
    db: Session,
    principal: Principal,
    order_id: uuid.UUID,
    new_status: OrderStatus,
    expected_version: int,
) -> Order:
    """Change an order's status with optimistic locking. Commits.

    Checks, in order: the order exists in the tenant (404), the role may set the status (403),
    ``expected_version`` matches (409 ``version_conflict``), the transition is allowed (409).
    """
    order = db.scalar(
        select(Order)
        .where(Order.id == order_id, Order.tenant_id == principal.tenant_id)
        .with_for_update()
    )
    if order is None:
        raise AppError(404, "order_not_found", "Order not found")
    check_status_permission(principal, new_status)
    if order.version != expected_version:
        raise AppError(
            409,
            "version_conflict",
            f"Order was modified: current version is {order.version}, "
            f"expected {expected_version}. Reload it and retry.",
        )
    check_transition(order.status, new_status)

    before = snapshot(order)
    order.status = new_status
    order.version += 1
    db.flush()
    _audit(db, principal, order, "order.status_change", before)
    db.commit()
    return order


def _audit(
    db: Session,
    actor: Principal | None,
    order: Order,
    action: str,
    before: dict[str, Any] | None,
) -> None:
    record_audit(
        db,
        tenant_id=order.tenant_id,
        actor=actor,
        action=action,
        entity_type="order",
        entity_id=order.id,
        before=before,
        after=snapshot(order),
    )


def mark_erp_synced(
    db: Session, principal: Principal, order_id: uuid.UUID, erp_reference: str
) -> Order:
    """Record that an order was pushed to the ERP. Idempotent. Commits.

    409 ``erp_reference_conflict`` if it was already synced under another reference, and
    409 ``order_not_syncable`` unless the order is paid, fulfilled or refunded.
    """
    order = db.scalar(
        select(Order)
        .where(Order.id == order_id, Order.tenant_id == principal.tenant_id)
        .with_for_update()
    )
    if order is None:
        raise AppError(404, "order_not_found", "Order not found")
    if order.erp_sync_status == ErpSyncStatus.synced:
        if order.erp_reference != erp_reference:
            raise AppError(
                409,
                "erp_reference_conflict",
                f"Order '{order.external_id}' is already synced as '{order.erp_reference}'",
            )
        db.commit()  # nothing to change; release the row lock
        return order
    if order.status not in ERP_STATUSES:
        raise AppError(
            409,
            "order_not_syncable",
            f"Order '{order.external_id}' is {order.status}; only paid, fulfilled or refunded "
            "orders can be synced to the ERP",
        )

    before = snapshot(order)
    order.erp_sync_status = ErpSyncStatus.synced
    order.erp_reference = erp_reference
    order.version += 1
    db.flush()
    _audit(db, principal, order, "order.mark_erp_synced", before)
    db.commit()
    return order
