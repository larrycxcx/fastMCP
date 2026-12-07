"""Order endpoints."""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response, status

from app.auth import CurrentPrincipal, WriterPrincipal
from app.models import ErpSyncStatus, Order, OrderStatus
from app.pagination import DEFAULT_LIMIT, CursorParam, LimitParam
from app.routers.common import AUTH_ERRORS, WRITE_ERRORS, DbSession, ExternalId, error_example
from app.schemas import (
    ErpSyncRequest,
    OrderDetail,
    OrderItemOut,
    OrderPage,
    OrderSummary,
    OrderUpsert,
    StatusChange,
)
from app.services import orders as service

router = APIRouter(prefix="/orders", tags=["orders"])

_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: error_example("order_not_found", "Order not found")
}


def to_summary(order: Order) -> OrderSummary:
    """Order -> list representation."""
    return OrderSummary(
        id=order.id,
        external_id=order.external_id,
        customer_external_id=order.customer.external_id,
        currency=order.currency,
        total_amount=order.total_amount,
        status=order.status,
        source=order.source,
        erp_sync_status=order.erp_sync_status,
        erp_reference=order.erp_reference,
        version=order.version,
        created_at=order.created_at,
        updated_at=order.updated_at,
    )


def to_detail(order: Order) -> OrderDetail:
    """Order -> representation with items."""
    return OrderDetail(
        **to_summary(order).model_dump(),
        items=[
            OrderItemOut.model_validate(item)
            for item in sorted(order.items, key=lambda i: (i.sku, i.description, i.id))
        ],
    )


def _as_utc(value: datetime | None) -> datetime | None:
    """Treat naive datetimes as UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


@router.put(
    "/by-external-id/{external_id}",
    response_model=OrderDetail,
    summary="Upsert an order by external ID (idempotent)",
    description=(
        "Creates the order (201) or updates it (200). The server computes `total_amount` from "
        "the items. Sending the same body again changes nothing. Items, currency and customer "
        "can only change while the order is `pending`; a `status` on update must be an allowed "
        "transition."
    ),
    responses={
        201: {"description": "Order created", "model": OrderDetail},
        **WRITE_ERRORS,
        409: error_example("order_not_editable", "Order 'SHOP-1001' is paid; items can't change"),
        422: error_example("customer_not_found", "Customer 'CUST-999' not found"),
    },
)
def upsert_order(
    external_id: ExternalId,
    body: OrderUpsert,
    principal: WriterPrincipal,
    db: DbSession,
    response: Response,
) -> OrderDetail:
    """Create or update an order."""
    result = service.upsert_order(db, principal, principal.tenant_id, external_id, body)
    response.status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
    return to_detail(result.order)


@router.get(
    "",
    response_model=OrderPage,
    summary="List orders",
    description="Filtered, newest first, cursor-paginated. Items are not included.",
    responses=AUTH_ERRORS,
)
def list_orders(
    principal: CurrentPrincipal,
    db: DbSession,
    status_filter: Annotated[OrderStatus | None, Query(alias="status")] = None,
    customer_external_id: Annotated[str | None, Query(max_length=100)] = None,
    erp_sync_status: ErpSyncStatus | None = None,
    created_from: Annotated[
        datetime | None, Query(description="Inclusive. Naive values are UTC.")
    ] = None,
    created_to: Annotated[
        datetime | None, Query(description="Exclusive. Naive values are UTC.")
    ] = None,
    limit: LimitParam = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> OrderPage:
    """List the tenant's orders."""
    filters = service.OrderFilters(
        status=status_filter,
        customer_external_id=customer_external_id,
        erp_sync_status=erp_sync_status,
        created_from=_as_utc(created_from),
        created_to=_as_utc(created_to),
    )
    page = service.list_orders(db, principal.tenant_id, filters, limit, cursor)
    return OrderPage(items=[to_summary(o) for o in page.items], next_cursor=page.next_cursor)


@router.get(
    "/by-external-id/{external_id}",
    response_model=OrderDetail,
    summary="Get an order by external ID",
    responses={**AUTH_ERRORS, **_NOT_FOUND},
)
def get_order_by_external_id(
    external_id: ExternalId, principal: CurrentPrincipal, db: DbSession
) -> OrderDetail:
    """Get one order, with items, by its external ID."""
    return to_detail(service.get_order_by_external_id(db, principal.tenant_id, external_id))


@router.get(
    "/{order_id}",
    response_model=OrderDetail,
    summary="Get an order",
    responses={**AUTH_ERRORS, **_NOT_FOUND},
)
def get_order(order_id: uuid.UUID, principal: CurrentPrincipal, db: DbSession) -> OrderDetail:
    """Get one order, with items, by ID."""
    return to_detail(service.get_order(db, principal.tenant_id, order_id))


@router.post(
    "/{order_id}/status",
    response_model=OrderDetail,
    summary="Change an order's status",
    description=(
        "Allowed transitions: pending → paid | cancelled; paid → fulfilled | refunded | "
        "cancelled; fulfilled → refunded. `expected_version` must equal the order's current "
        "`version` (optimistic locking). Agents may not cancel or refund."
    ),
    responses={
        **WRITE_ERRORS,
        **_NOT_FOUND,
        409: error_example(
            "invalid_status_transition", "Cannot change status from 'pending' to 'fulfilled'"
        ),
    },
)
def change_status(
    order_id: uuid.UUID, body: StatusChange, principal: WriterPrincipal, db: DbSession
) -> OrderDetail:
    """Change an order's status."""
    order = service.change_status(db, principal, order_id, body.status, body.expected_version)
    return to_detail(order)


@router.post(
    "/{order_id}/mark-erp-synced",
    response_model=OrderDetail,
    summary="Mark an order as synced to the ERP",
    description=(
        "Sets `erp_sync_status=synced` and `erp_reference`. Idempotent: repeating the call with "
        "the same reference changes nothing. Only paid, fulfilled or refunded orders can be "
        "synced."
    ),
    responses={
        **WRITE_ERRORS,
        **_NOT_FOUND,
        409: error_example(
            "erp_reference_conflict", "Order 'SHOP-1001' is already synced as 'INV-9001'"
        ),
    },
)
def mark_erp_synced(
    order_id: uuid.UUID, body: ErpSyncRequest, principal: WriterPrincipal, db: DbSession
) -> OrderDetail:
    """Mark an order as synced to the ERP."""
    return to_detail(service.mark_erp_synced(db, principal, order_id, body.erp_reference))
