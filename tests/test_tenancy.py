"""A tenant can never read or change another tenant's data; it looks like it doesn't exist."""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Order, OrderStatus, Role, Tenant
from tests.helpers import bearer, put_customer, put_order

MakeKey = Callable[[Tenant, Role], str]
URL = "/api/v1/orders"
Setup = tuple[dict[str, str], dict[str, str], dict[str, object]]


@pytest.fixture
def setup(db_client: TestClient, tenant_a: Tenant, tenant_b: Tenant, make_key: MakeKey) -> Setup:
    """Tenant A owns customer CUST-A and paid order SHOP-1; tenant B owns customer CUST-B."""
    headers_a = bearer(make_key(tenant_a, Role.admin))
    headers_b = bearer(make_key(tenant_b, Role.admin))
    put_customer(db_client, headers_a, "CUST-A")
    put_customer(db_client, headers_b, "CUST-B")
    order = put_order(db_client, headers_a, "SHOP-1", customer="CUST-A", status="paid").json()
    return headers_a, headers_b, order


def test_cannot_read_other_tenants_order(db_client: TestClient, setup: Setup) -> None:
    _, headers_b, order = setup

    by_id = db_client.get(f"{URL}/{order['id']}", headers=headers_b)
    by_ext = db_client.get(f"{URL}/by-external-id/SHOP-1", headers=headers_b)

    assert by_id.status_code == by_ext.status_code == 404
    assert by_id.json()["error"]["code"] == "order_not_found"


def test_list_filters_never_reveal_other_tenants_orders(
    db_client: TestClient, setup: Setup
) -> None:
    _, headers_b, _ = setup

    for params in (
        {},
        {"customer_external_id": "CUST-A"},
        {"status": "paid"},
        {"erp_sync_status": "not_synced"},
    ):
        response = db_client.get(URL, params=params, headers=headers_b)
        assert response.status_code == 200
        assert response.json()["items"] == []


def test_cannot_change_other_tenants_order_status(
    db_client: TestClient, db_session: Session, setup: Setup
) -> None:
    _, headers_b, order = setup

    response = db_client.post(
        f"{URL}/{order['id']}/status",
        json={"status": "fulfilled", "expected_version": order["version"]},
        headers=headers_b,
    )

    assert response.status_code == 404
    stored = db_session.scalars(select(Order).where(Order.external_id == "SHOP-1")).one()
    db_session.refresh(stored)
    assert stored.status == OrderStatus.paid


def test_same_external_id_is_separate_per_tenant(
    db_client: TestClient, db_session: Session, setup: Setup
) -> None:
    headers_a, headers_b, order = setup

    response = put_order(db_client, headers_b, "SHOP-1", customer="CUST-B")

    assert response.status_code == 201
    assert response.json()["id"] != order["id"]
    a_view = db_client.get(f"{URL}/by-external-id/SHOP-1", headers=headers_a).json()
    assert a_view["status"] == "paid"
    assert a_view["customer_external_id"] == "CUST-A"
    assert len(db_session.scalars(select(Order).where(Order.external_id == "SHOP-1")).all()) == 2


def test_cannot_use_other_tenants_customer(db_client: TestClient, setup: Setup) -> None:
    _, headers_b, _ = setup

    response = put_order(db_client, headers_b, "SHOP-9", customer="CUST-A")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "customer_not_found"
