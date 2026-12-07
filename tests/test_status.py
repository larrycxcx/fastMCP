import itertools
import uuid
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, OrderStatus, Role, Tenant
from app.services.orders import ALLOWED_TRANSITIONS
from tests.helpers import bearer, put_customer, put_order

MakeKey = Callable[[Tenant, Role], str]

ALLOWED = sorted((src, dst) for src, dsts in ALLOWED_TRANSITIONS.items() for dst in dsts)
DISALLOWED = sorted(
    (src, dst)
    for src, dst in itertools.product(OrderStatus, OrderStatus)
    if dst not in ALLOWED_TRANSITIONS[src]
)


def test_transition_table_matches_spec() -> None:
    assert (
        sorted(
            [
                (OrderStatus.pending, OrderStatus.paid),
                (OrderStatus.pending, OrderStatus.cancelled),
                (OrderStatus.paid, OrderStatus.fulfilled),
                (OrderStatus.paid, OrderStatus.refunded),
                (OrderStatus.paid, OrderStatus.cancelled),
                (OrderStatus.fulfilled, OrderStatus.refunded),
            ]
        )
        == ALLOWED
    )
    assert len(DISALLOWED) == 25 - len(ALLOWED)


@pytest.fixture
def admin(db_client: TestClient, tenant_a: Tenant, make_key: MakeKey) -> dict[str, str]:
    headers = bearer(make_key(tenant_a, Role.admin))
    put_customer(db_client, headers, "CUST-001")
    return headers


def create_order(
    client: TestClient, headers: dict[str, str], status: OrderStatus, external_id: str = "SHOP-1"
) -> dict[str, object]:
    response = put_order(client, headers, external_id, status=status.value)
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


def change(
    client: TestClient,
    headers: dict[str, str],
    order: dict[str, object],
    status: str,
    version: object,
) -> dict[str, object]:
    response = client.post(
        f"/api/v1/orders/{order['id']}/status",
        json={"status": status, "expected_version": version},
        headers=headers,
    )
    return {"code": response.status_code, "body": response.json()}


@pytest.mark.parametrize(("source", "target"), ALLOWED)
def test_allowed_transitions_succeed(
    db_client: TestClient, admin: dict[str, str], source: OrderStatus, target: OrderStatus
) -> None:
    order = create_order(db_client, admin, source)

    result = change(db_client, admin, order, target.value, order["version"])

    assert result["code"] == 200
    assert result["body"]["status"] == target.value
    assert result["body"]["version"] == 2


@pytest.mark.parametrize(("source", "target"), DISALLOWED)
def test_disallowed_transitions_return_409(
    db_client: TestClient, admin: dict[str, str], source: OrderStatus, target: OrderStatus
) -> None:
    order = create_order(db_client, admin, source)

    result = change(db_client, admin, order, target.value, order["version"])

    assert result["code"] == 409
    assert result["body"]["error"]["code"] == "invalid_status_transition"


def test_stale_version_returns_409(db_client: TestClient, admin: dict[str, str]) -> None:
    order = create_order(db_client, admin, OrderStatus.pending)
    assert change(db_client, admin, order, "paid", 1)["code"] == 200

    result = change(db_client, admin, order, "fulfilled", 1)  # still thinks version is 1

    assert result["code"] == 409
    assert result["body"]["error"]["code"] == "version_conflict"
    assert "current version is 2" in result["body"]["error"]["message"]


def test_status_change_is_audited(
    db_client: TestClient, db_session: Session, admin: dict[str, str]
) -> None:
    order = create_order(db_client, admin, OrderStatus.pending)

    change(db_client, admin, order, "paid", 1)
    change(db_client, admin, order, "fulfilled", 1)  # rejected: writes no audit row

    rows = db_session.scalars(
        select(AuditLog).where(
            AuditLog.entity_id == uuid.UUID(str(order["id"])),
            AuditLog.action == "order.status_change",
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].before is not None and rows[0].before["status"] == "pending"
    assert rows[0].after is not None and rows[0].after["status"] == "paid"
    assert rows[0].after["version"] == 2
    assert rows[0].actor_role == "admin"


@pytest.mark.parametrize("target", ["refunded", "cancelled"])
def test_agent_cannot_refund_or_cancel(
    db_client: TestClient, admin: dict[str, str], tenant_a: Tenant, make_key: MakeKey, target: str
) -> None:
    order = create_order(db_client, admin, OrderStatus.paid)
    agent = bearer(make_key(tenant_a, Role.agent))

    result = change(db_client, agent, order, target, order["version"])

    assert result["code"] == 403
    assert result["body"]["error"]["code"] == "insufficient_role"


def test_agent_can_fulfil(
    db_client: TestClient, admin: dict[str, str], tenant_a: Tenant, make_key: MakeKey
) -> None:
    order = create_order(db_client, admin, OrderStatus.paid)
    agent = bearer(make_key(tenant_a, Role.agent))

    assert change(db_client, agent, order, "fulfilled", order["version"])["code"] == 200


def test_agent_cannot_refund_or_cancel_through_upsert(
    db_client: TestClient, admin: dict[str, str], tenant_a: Tenant, make_key: MakeKey
) -> None:
    create_order(db_client, admin, OrderStatus.paid)
    agent = bearer(make_key(tenant_a, Role.agent))

    via_update = put_order(db_client, agent, "SHOP-1", status="refunded")
    via_create = put_order(db_client, agent, "SHOP-2", status="cancelled")

    assert via_update.status_code == 403
    assert via_create.status_code == 403


def test_viewer_cannot_change_status(
    db_client: TestClient, admin: dict[str, str], tenant_a: Tenant, make_key: MakeKey
) -> None:
    order = create_order(db_client, admin, OrderStatus.pending)
    viewer = bearer(make_key(tenant_a, Role.viewer))

    assert change(db_client, viewer, order, "paid", 1)["code"] == 403


def test_operator_can_refund(
    db_client: TestClient, admin: dict[str, str], tenant_a: Tenant, make_key: MakeKey
) -> None:
    order = create_order(db_client, admin, OrderStatus.fulfilled)
    operator = bearer(make_key(tenant_a, Role.operator))

    assert change(db_client, operator, order, "refunded", 1)["code"] == 200


def test_status_body_is_validated(db_client: TestClient, admin: dict[str, str]) -> None:
    order = create_order(db_client, admin, OrderStatus.pending)

    assert change(db_client, admin, order, "shipped", 1)["code"] == 422
    assert change(db_client, admin, order, "paid", 0)["code"] == 422


def test_status_change_on_missing_order_returns_404(
    db_client: TestClient, admin: dict[str, str]
) -> None:
    result = change(db_client, admin, {"id": uuid.uuid4()}, "paid", 1)

    assert result["code"] == 404
