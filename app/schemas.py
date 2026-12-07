"""Pydantic request and response models."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.config import JsonDict

from app.models import ErpSyncStatus, OrderStatus, Role


class ApiKeyCreate(BaseModel):
    """Request body for creating an API key."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"name": "shopify-sync", "role": "operator"}]}
    )

    name: str = Field(min_length=1, max_length=100, description="Human-readable label.")
    role: Role = Field(description="Permissions granted to the key.")


class ApiKeyOut(BaseModel):
    """An API key as shown in listings. Never contains the hash or the raw key."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    key_prefix: str = Field(description="First segment of the key, for recognising it.")
    role: Role
    is_active: bool
    last_used_at: datetime | None
    created_at: datetime


class ApiKeyCreated(ApiKeyOut):
    """Response to key creation: includes the raw key, shown only this once."""

    api_key: str = Field(description="The full key. Store it now; it cannot be retrieved later.")


class ApiKeyList(BaseModel):
    """A list of API keys."""

    items: list[ApiKeyOut]


# --- Customers -----------------------------------------------------------------------------

EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class CustomerUpsert(BaseModel):
    """Full customer record (PUT semantics: omitted optional fields are cleared)."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"name": "Jane Doe", "email": "jane@example.com"}]}
    )

    name: str = Field(min_length=1, max_length=200)
    email: str | None = Field(default=None, max_length=320, pattern=EMAIL_PATTERN)


class CustomerOut(BaseModel):
    """A customer."""

    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "examples": [
                {
                    "id": "5b8e0a52-6f0e-4a8e-9d6c-2f3f0f2b9a11",
                    "external_id": "CUST-001",
                    "name": "Jane Doe",
                    "email": "jane@example.com",
                    "created_at": "2026-12-01T10:00:00Z",
                    "updated_at": "2026-12-01T10:00:00Z",
                }
            ]
        },
    )

    id: uuid.UUID
    external_id: str
    name: str
    email: str | None
    created_at: datetime
    updated_at: datetime


class CustomerPage(BaseModel):
    """A page of customers."""

    items: list[CustomerOut]
    next_cursor: str | None = Field(description="Pass as `cursor` to get the next page.")


# --- Orders --------------------------------------------------------------------------------

Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]

_ORDER_EXAMPLE: JsonDict = {
    "id": "0f6f3c1e-2a43-4d7b-a1f4-6b8e5d9c7a10",
    "external_id": "SHOP-1001",
    "customer_external_id": "CUST-001",
    "currency": "CAD",
    "total_amount": "120.00",
    "status": "paid",
    "source": "shopify",
    "erp_sync_status": "not_synced",
    "erp_reference": None,
    "version": 2,
    "created_at": "2026-12-01T10:00:00Z",
    "updated_at": "2026-12-01T10:05:00Z",
}
_ITEM_EXAMPLE: JsonDict = {
    "sku": "MUG-01",
    "description": "Ceramic mug",
    "quantity": 4,
    "unit_price": "30.00",
}


class OrderItemIn(BaseModel):
    """An order line in an upsert request."""

    sku: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    quantity: int = Field(gt=0, le=1_000_000, description="Must be greater than 0.")
    unit_price: Money


class OrderUpsert(BaseModel):
    """Order upsert body. ``total_amount`` is always computed by the server from the items."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "customer_external_id": "CUST-001",
                    "currency": "CAD",
                    "items": [_ITEM_EXAMPLE],
                    "status": "pending",
                    "source": "shopify",
                }
            ]
        }
    )

    customer_external_id: str = Field(
        min_length=1, max_length=100, description="Must already exist (upsert the customer first)."
    )
    currency: str = Field(pattern=r"^[A-Za-z]{3}$", description="ISO 4217 code, e.g. CAD.")
    items: list[OrderItemIn] = Field(min_length=1, max_length=500)
    status: OrderStatus | None = Field(
        default=None,
        description="Initial status on create (default pending); on update, a status change "
        "that must follow the transition rules.",
    )
    source: str | None = Field(
        default=None, min_length=1, max_length=50, description="Default `manual` on create."
    )

    @field_validator("currency")
    @classmethod
    def _uppercase_currency(cls, value: str) -> str:
        return value.upper()


class OrderItemOut(BaseModel):
    """An order line."""

    model_config = ConfigDict(from_attributes=True)

    sku: str
    description: str
    quantity: int
    unit_price: Decimal


class OrderSummary(BaseModel):
    """An order without its items (used in lists)."""

    model_config = ConfigDict(json_schema_extra={"examples": [_ORDER_EXAMPLE]})

    id: uuid.UUID
    external_id: str
    customer_external_id: str
    currency: str
    total_amount: Decimal
    status: OrderStatus
    source: str
    erp_sync_status: ErpSyncStatus
    erp_reference: str | None
    version: int = Field(description="Pass as `expected_version` when changing the status.")
    created_at: datetime
    updated_at: datetime


class OrderDetail(OrderSummary):
    """An order with its items."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{**_ORDER_EXAMPLE, "items": [_ITEM_EXAMPLE]}]}
    )

    items: list[OrderItemOut]


class OrderPage(BaseModel):
    """A page of orders, newest first."""

    items: list[OrderSummary]
    next_cursor: str | None = Field(description="Pass as `cursor` to get the next page.")


class StatusChange(BaseModel):
    """Request body for an order status change."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"status": "fulfilled", "expected_version": 2}]}
    )

    status: OrderStatus
    expected_version: int = Field(ge=1, description="The order's current `version`.")
