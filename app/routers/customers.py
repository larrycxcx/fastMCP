"""Customer endpoints."""

import uuid
from typing import Any

from fastapi import APIRouter, Response, status

from app.auth import CurrentPrincipal, WriterPrincipal
from app.pagination import DEFAULT_LIMIT, CursorParam, LimitParam
from app.routers.common import AUTH_ERRORS, WRITE_ERRORS, DbSession, ExternalId, error_example
from app.schemas import CustomerOut, CustomerPage, CustomerUpsert
from app.services import customers as service

router = APIRouter(prefix="/customers", tags=["customers"])

_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: error_example("customer_not_found", "Customer not found")
}


@router.put(
    "/by-external-id/{external_id}",
    response_model=CustomerOut,
    summary="Upsert a customer by external ID",
    description="Creates the customer (201) or replaces its fields (200). Idempotent.",
    responses={201: {"description": "Customer created", "model": CustomerOut}, **WRITE_ERRORS},
)
def upsert_customer(
    external_id: ExternalId,
    body: CustomerUpsert,
    principal: WriterPrincipal,
    db: DbSession,
    response: Response,
) -> CustomerOut:
    """Create or update a customer."""
    result = service.upsert_customer(db, principal, principal.tenant_id, external_id, body)
    response.status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
    return CustomerOut.model_validate(result.customer)


@router.get(
    "",
    response_model=CustomerPage,
    summary="List customers",
    description="Newest first, cursor-paginated.",
    responses=AUTH_ERRORS,
)
def list_customers(
    principal: CurrentPrincipal,
    db: DbSession,
    limit: LimitParam = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> CustomerPage:
    """List the tenant's customers."""
    page = service.list_customers(db, principal.tenant_id, limit, cursor)
    return CustomerPage(
        items=[CustomerOut.model_validate(c) for c in page.items], next_cursor=page.next_cursor
    )


@router.get(
    "/{customer_id}",
    response_model=CustomerOut,
    summary="Get a customer",
    responses={**AUTH_ERRORS, **_NOT_FOUND},
)
def get_customer(customer_id: uuid.UUID, principal: CurrentPrincipal, db: DbSession) -> CustomerOut:
    """Get one customer by ID."""
    return CustomerOut.model_validate(service.get_customer(db, principal.tenant_id, customer_id))
