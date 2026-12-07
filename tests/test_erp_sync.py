import uuid
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, Role, Tenant
from tests.helpers import bearer, put_customer, put_order

MakeKey = Callable[[Tenant, Role], str]


@pytest.fixture
def admin(db_client: TestClient, tenant_a: Tenant, make_key: MakeKey) -> dict[str, str]:
    headers = bearer(make_key(tenant_a, Role.admin))
    put_customer(db_client, headers, "CUST-001")
    return headers


def sync(
    client: TestClient, headers: dict[str, str], order_id: object, reference: str = "INV-1"
) -> tuple[int, dict[str, object]]:
    response = client.post(
        f"/api/v1/orders/{order_id}/mark-erp-synced",
        json={"erp_reference": reference},
        headers=headers,
    )
    return response.status_code, response.json()


@pytest.mark.parametrize("role", [Role.admin, Role.operator, Role.agent])
def test_writers_can_mark_synced(
    db_client: TestClient, admin: dict[str, str], tenant_a: Tenant, make_key: MakeKey, role: Role
) -> None:
    order = put_order(db_client, admin, "SHOP-1", status="paid").json()

    code, body = sync(db_client, bearer(make_key(tenant_a, role)), order["id"])

    assert code == 200
    assert (body["erp_sync_status"], body["erp_reference"]) == ("synced", "INV-1")
    assert body["version"] == order["version"] + 1


def test_mark_synced_is_idempotent_and_audited_once(
    db_client: TestClient, db_session: Session, admin: dict[str, str]
) -> None:
    order = put_order(db_client, admin, "SHOP-1", status="fulfilled").json()

    first = sync(db_client, admin, order["id"])
    second = sync(db_client, admin, order["id"])

    assert first[0] == second[0] == 200
    assert second[1]["version"] == first[1]["version"]
    rows = db_session.scalars(
        select(AuditLog).where(
            AuditLog.entity_id == uuid.UUID(order["id"]),
            AuditLog.action == "order.mark_erp_synced",
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].before is not None and rows[0].before["erp_sync_status"] == "not_synced"
    assert rows[0].after is not None and rows[0].after["erp_reference"] == "INV-1"


def test_different_reference_conflicts(db_client: TestClient, admin: dict[str, str]) -> None:
    order = put_order(db_client, admin, "SHOP-1", status="paid").json()
    sync(db_client, admin, order["id"], "INV-1")

    code, body = sync(db_client, admin, order["id"], "INV-2")

    assert code == 409
    assert body["error"]["code"] == "erp_reference_conflict"
    assert "INV-1" in body["error"]["message"]


@pytest.mark.parametrize("status", ["pending", "cancelled"])
def test_orders_without_money_cannot_be_synced(
    db_client: TestClient, admin: dict[str, str], status: str
) -> None:
    order = put_order(db_client, admin, "SHOP-1", status=status).json()

    code, body = sync(db_client, admin, order["id"])

    assert code == 409
    assert body["error"]["code"] == "order_not_syncable"


def test_refunded_order_can_be_synced(db_client: TestClient, admin: dict[str, str]) -> None:
    order = put_order(db_client, admin, "SHOP-1", status="refunded").json()

    assert sync(db_client, admin, order["id"])[0] == 200


def test_viewer_cannot_mark_synced(
    db_client: TestClient, admin: dict[str, str], tenant_a: Tenant, make_key: MakeKey
) -> None:
    order = put_order(db_client, admin, "SHOP-1", status="paid").json()

    assert sync(db_client, bearer(make_key(tenant_a, Role.viewer)), order["id"])[0] == 403


def test_other_tenant_gets_404(
    db_client: TestClient, admin: dict[str, str], tenant_b: Tenant, make_key: MakeKey
) -> None:
    order = put_order(db_client, admin, "SHOP-1", status="paid").json()

    assert sync(db_client, bearer(make_key(tenant_b, Role.admin)), order["id"])[0] == 404
    assert sync(db_client, admin, uuid.uuid4())[0] == 404


def test_reference_is_validated(db_client: TestClient, admin: dict[str, str]) -> None:
    order = put_order(db_client, admin, "SHOP-1", status="paid").json()

    assert sync(db_client, admin, order["id"], "")[0] == 422
