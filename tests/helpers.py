"""Small helpers shared by tests."""

import io
import logging
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi.testclient import TestClient
from httpx import Response

from app.logging import JsonFormatter


def bearer(raw_key: str) -> dict[str, str]:
    """Authorization header for a raw API key."""
    return {"Authorization": f"Bearer {raw_key}"}


@contextmanager
def capture_logs() -> Iterator[io.StringIO]:
    """Capture JSON output of the ``order_ops`` logger tree."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("order_ops")
    logger.addHandler(handler)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)


def item(
    sku: str = "MUG-01", quantity: int = 1, unit_price: str = "10.00", description: str = "Mug"
) -> dict[str, object]:
    """An order item payload."""
    return {"sku": sku, "description": description, "quantity": quantity, "unit_price": unit_price}


def order_body(
    customer: str = "CUST-001",
    currency: str = "CAD",
    items: list[dict[str, object]] | None = None,
    **extra: object,
) -> dict[str, object]:
    """An order upsert payload."""
    return {
        "customer_external_id": customer,
        "currency": currency,
        "items": items if items is not None else [item()],
        **extra,
    }


def put_customer(
    client: TestClient, headers: dict[str, str], external_id: str = "CUST-001", name: str = "Jane"
) -> Response:
    """Upsert a customer through the API."""
    return client.put(
        f"/api/v1/customers/by-external-id/{external_id}", json={"name": name}, headers=headers
    )


def put_order(
    client: TestClient, headers: dict[str, str], external_id: str, **body: object
) -> Response:
    """Upsert an order through the API (``body`` overrides ``order_body`` arguments)."""
    return client.put(
        f"/api/v1/orders/by-external-id/{external_id}",
        json=order_body(**body),
        headers=headers,  # type: ignore[arg-type]
    )
