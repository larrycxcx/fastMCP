"""Customer upsert, listing and lookup, always scoped to one tenant."""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.auth import Principal
from app.errors import AppError
from app.models import Customer
from app.pagination import Page, paginate
from app.schemas import CustomerUpsert


@dataclass(frozen=True)
class CustomerUpsertResult:
    """The customer and whether this call created it."""

    customer: Customer
    created: bool


def snapshot(customer: Customer) -> dict[str, Any]:
    """Audit snapshot of a customer."""
    return {
        "id": customer.id,
        "external_id": customer.external_id,
        "name": customer.name,
        "email": customer.email,
    }


def upsert_customer(
    db: Session,
    actor: Principal | None,
    tenant_id: uuid.UUID,
    external_id: str,
    data: CustomerUpsert,
) -> CustomerUpsertResult:
    """Create or replace a customer by external ID. A no-op call writes nothing. Commits."""
    customer = db.scalar(
        select(Customer)
        .where(Customer.tenant_id == tenant_id, Customer.external_id == external_id)
        .with_for_update()
    )
    if customer is None:
        customer = Customer(
            tenant_id=tenant_id, external_id=external_id, name=data.name, email=data.email
        )
        db.add(customer)
        db.flush()
        _audit(db, actor, customer, before=None)
        db.commit()
        return CustomerUpsertResult(customer, created=True)

    if (customer.name, customer.email) != (data.name, data.email):
        before = snapshot(customer)
        customer.name = data.name
        customer.email = data.email
        db.flush()
        _audit(db, actor, customer, before=before)
    db.commit()
    return CustomerUpsertResult(customer, created=False)


def _audit(
    db: Session, actor: Principal | None, customer: Customer, before: dict[str, Any] | None
) -> None:
    record_audit(
        db,
        tenant_id=customer.tenant_id,
        actor=actor,
        action="customer.upsert",
        entity_type="customer",
        entity_id=customer.id,
        before=before,
        after=snapshot(customer),
    )


def list_customers(
    db: Session, tenant_id: uuid.UUID, limit: int, cursor: str | None
) -> Page[Customer]:
    """A page of the tenant's customers, newest first."""
    query = select(Customer).where(Customer.tenant_id == tenant_id)
    return paginate(db, query, Customer, limit, cursor)


def get_customer(db: Session, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> Customer:
    """One customer of the tenant; 404 if missing or owned by another tenant."""
    customer = db.scalar(
        select(Customer).where(Customer.id == customer_id, Customer.tenant_id == tenant_id)
    )
    if customer is None:
        raise AppError(404, "customer_not_found", "Customer not found")
    return customer
