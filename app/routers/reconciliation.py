"""Reconciliation endpoints."""

from fastapi import APIRouter

from app.auth import CurrentPrincipal
from app.routers.common import AUTH_ERRORS, DbSession
from app.schemas import ReconciliationReport
from app.services import reconciliation as service

router = APIRouter(prefix="/reconciliation", tags=["reconciliation"])


@router.get(
    "/erp",
    response_model=ReconciliationReport,
    summary="Reconcile orders with the ERP",
    description=(
        "Compares the tenant's paid, fulfilled and refunded orders with its ERP records and "
        "lists four kinds of difference: `missing_in_erp`, `amount_mismatch`, "
        "`status_mismatch` and `missing_in_app`. Amounts are compared exactly (Decimal). "
        "Read-only; available to every role."
    ),
    responses=AUTH_ERRORS,
)
def reconcile_erp(principal: CurrentPrincipal, db: DbSession) -> ReconciliationReport:
    """Run the ERP reconciliation for the caller's tenant."""
    return service.reconcile_erp(db, principal.tenant_id)
