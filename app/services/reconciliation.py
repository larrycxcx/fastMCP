"""Reconcile a tenant's orders with its (simulated) ERP records.

Orders and ERP records are paired by the order's external ID within the tenant. Amounts are
compared as ``Decimal``. The ERP only tracks money, so the expected ERP status of a paid or
fulfilled order is ``paid`` and of a refunded order ``refunded``.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ErpRecord, Order, OrderStatus
from app.schemas import (
    AmountMismatch,
    MissingInApp,
    MissingInErp,
    ReconciliationReport,
    StatusMismatch,
)
from app.services.orders import ERP_STATUSES

AnyMismatch = MissingInErp | AmountMismatch | StatusMismatch | MissingInApp

_TYPE_ORDER = {"missing_in_erp": 0, "amount_mismatch": 1, "status_mismatch": 2, "missing_in_app": 3}


def expected_erp_status(status: OrderStatus) -> str | None:
    """ERP status an order in ``status`` should have; ``None`` if it shouldn't be in the ERP."""
    if status == OrderStatus.refunded:
        return "refunded"
    if status in (OrderStatus.paid, OrderStatus.fulfilled):
        return "paid"
    return None


def reconcile_erp(db: Session, tenant_id: uuid.UUID) -> ReconciliationReport:
    """Compare the tenant's orders with its ERP records and list every difference."""
    orders = db.scalars(select(Order).where(Order.tenant_id == tenant_id)).all()
    records = {
        record.order_external_id: record
        for record in db.scalars(select(ErpRecord).where(ErpRecord.tenant_id == tenant_id))
    }

    mismatches: list[AnyMismatch] = []
    checked = matched = 0
    for order in orders:
        record = records.pop(order.external_id, None)
        if order.status in ERP_STATUSES:
            checked += 1
            found = _compare(order, record)
            matched += not found
            mismatches += found
        elif record is not None:
            # In the ERP although the order never involved money (pending or cancelled).
            mismatches.append(_status_mismatch(order, record))

    mismatches += [  # records left over have no order at all
        MissingInApp(
            erp_reference=record.erp_reference,
            order_external_id=record.order_external_id,
            erp_amount=record.amount,
            erp_currency=record.currency,
        )
        for record in records.values()
    ]
    mismatches.sort(key=lambda m: (_TYPE_ORDER[m.type], m.order_external_id))
    return ReconciliationReport(checked=checked, matched=matched, mismatches=mismatches)


def _compare(order: Order, record: ErpRecord | None) -> list[AnyMismatch]:
    """Differences between an in-scope order and its ERP record (empty if they agree)."""
    if record is None:
        return [
            MissingInErp(
                order_external_id=order.external_id,
                app_amount=order.total_amount,
                app_currency=order.currency,
                app_status=order.status,
                erp_sync_status=order.erp_sync_status,
            )
        ]
    found: list[AnyMismatch] = []
    if record.amount != order.total_amount or record.currency != order.currency:
        found.append(
            AmountMismatch(
                order_external_id=order.external_id,
                erp_reference=record.erp_reference,
                app_amount=order.total_amount,
                erp_amount=record.amount,
                app_currency=order.currency,
                erp_currency=record.currency,
            )
        )
    if record.status != expected_erp_status(order.status):
        found.append(_status_mismatch(order, record))
    return found


def _status_mismatch(order: Order, record: ErpRecord) -> StatusMismatch:
    return StatusMismatch(
        order_external_id=order.external_id,
        erp_reference=record.erp_reference,
        app_status=order.status,
        erp_status=record.status,
    )
