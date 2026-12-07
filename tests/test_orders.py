import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, ErpSyncStatus, Order, Role, Tenant
from tests.helpers import bearer, item, put_customer, put_order

MakeKey = Callable[[Tenant, Role], str]
URL = "/api/v1/orders"


@pytest.fixture
def headers(db_client: TestClient, tenant_a: Tenant, make_key: MakeKey) -> dict[str, str]:
    """Operator headers for tenant A, with customers CUST-001 and CUST-002."""
    result = bearer(make_key(tenant_a, Role.operator))
    put_customer(db_client, result, "CUST-001")
    put_customer(db_client, result, "CUST-002")
    return result


# --- Idempotency and totals ----------------------------------------------------------------


def test_upsert_twice_yields_one_order(
    db_client: TestClient, db_session: Session, headers: dict[str, str]
) -> None:
    body = {"items": [item("A", 2, "10.00"), item("B", 1, "5.50")]}

    first = put_order(db_client, headers, "SHOP-1", **body)
    second = put_order(db_client, headers, "SHOP-1", **body)

    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["id"] == second.json()["id"]
    assert first.json()["total_amount"] == second.json()["total_amount"] == "25.50"
    assert second.json()["version"] == 1
    count = db_session.scalars(select(Order).where(Order.external_id == "SHOP-1")).all()
    assert len(count) == 1
    audits = db_session.scalars(
        select(AuditLog).where(AuditLog.entity_id == uuid.UUID(first.json()["id"]))
    ).all()
    assert len(audits) == 1  # the repeat wrote nothing


def test_item_order_does_not_matter_for_idempotency(
    db_client: TestClient, headers: dict[str, str]
) -> None:
    put_order(db_client, headers, "SHOP-1", items=[item("A"), item("B")])

    response = put_order(db_client, headers, "SHOP-1", items=[item("B"), item("A")])

    assert response.status_code == 200
    assert response.json()["version"] == 1


def test_total_is_exact_decimal(db_client: TestClient, headers: dict[str, str]) -> None:
    response = put_order(
        db_client, headers, "SHOP-1", items=[item("A", 3, "0.10"), item("B", 1, "19.99")]
    )

    assert response.json()["total_amount"] == "20.29"  # float math would give 20.290000000000003


def test_client_cannot_set_total(db_client: TestClient, headers: dict[str, str]) -> None:
    response = put_order(db_client, headers, "SHOP-1", total_amount="1.00")

    assert response.status_code == 201
    assert response.json()["total_amount"] == "10.00"


@pytest.mark.parametrize(
    "bad_item",
    [
        item(quantity=0),
        item(quantity=-1),
        item(unit_price="-1.00"),
        item(unit_price="1.234"),
        {"sku": "", "quantity": 1, "unit_price": "1.00"},
    ],
)
def test_invalid_items_are_rejected(
    db_client: TestClient, headers: dict[str, str], bad_item: dict[str, object]
) -> None:
    response = put_order(db_client, headers, "SHOP-1", items=[bad_item])

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize(
    "overrides", [{"items": []}, {"currency": "CA"}, {"currency": "C4D"}, {"status": "shipped"}]
)
def test_invalid_order_fields_are_rejected(
    db_client: TestClient, headers: dict[str, str], overrides: dict[str, object]
) -> None:
    assert put_order(db_client, headers, "SHOP-1", **overrides).status_code == 422


def test_currency_is_normalized(db_client: TestClient, headers: dict[str, str]) -> None:
    assert put_order(db_client, headers, "SHOP-1", currency="cad").json()["currency"] == "CAD"


def test_total_out_of_range_is_rejected(db_client: TestClient, headers: dict[str, str]) -> None:
    huge = item(quantity=1_000_000, unit_price="9999999999.99")

    response = put_order(db_client, headers, "SHOP-1", items=[huge])

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "total_out_of_range"


def test_unknown_customer_is_rejected(db_client: TestClient, headers: dict[str, str]) -> None:
    response = put_order(db_client, headers, "SHOP-1", customer="CUST-404")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "customer_not_found"
    assert "CUST-404" in response.json()["error"]["message"]


# --- Updates -------------------------------------------------------------------------------


def test_pending_order_items_can_change(
    db_client: TestClient, db_session: Session, headers: dict[str, str]
) -> None:
    order_id = put_order(db_client, headers, "SHOP-1").json()["id"]

    response = put_order(
        db_client, headers, "SHOP-1", customer="CUST-002", items=[item("X", 2, "7.25")]
    )

    body = response.json()
    assert response.status_code == 200
    assert body["version"] == 2
    assert body["total_amount"] == "14.50"
    assert body["customer_external_id"] == "CUST-002"
    assert [i["sku"] for i in body["items"]] == ["X"]
    audit = db_session.scalars(
        select(AuditLog).where(
            AuditLog.entity_id == uuid.UUID(order_id), AuditLog.before.is_not(None)
        )
    ).one()
    assert audit.before is not None and audit.before["total_amount"] == "10.00"
    assert audit.after is not None and audit.after["items"][0]["unit_price"] == "7.25"


def test_paid_order_items_cannot_change(db_client: TestClient, headers: dict[str, str]) -> None:
    put_order(db_client, headers, "SHOP-1", status="paid")

    response = put_order(db_client, headers, "SHOP-1", items=[item("OTHER")])

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "order_not_editable"


def test_upsert_can_change_status_and_source(
    db_client: TestClient, headers: dict[str, str]
) -> None:
    put_order(db_client, headers, "SHOP-1")

    response = put_order(db_client, headers, "SHOP-1", status="paid", source="shopify")

    assert response.json()["status"] == "paid"
    assert response.json()["source"] == "shopify"
    assert response.json()["version"] == 2


def test_upsert_status_change_follows_transition_rules(
    db_client: TestClient, headers: dict[str, str]
) -> None:
    put_order(db_client, headers, "SHOP-1")

    response = put_order(db_client, headers, "SHOP-1", status="fulfilled")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_status_transition"


def test_new_order_defaults(db_client: TestClient, headers: dict[str, str]) -> None:
    body = put_order(db_client, headers, "SHOP-1").json()

    assert body["status"] == "pending"
    assert body["source"] == "manual"
    assert body["erp_sync_status"] == "not_synced"
    assert body["erp_reference"] is None
    assert body["version"] == 1


# --- Reads ---------------------------------------------------------------------------------


def test_get_by_id_and_external_id_include_items(
    db_client: TestClient, headers: dict[str, str]
) -> None:
    order_id = put_order(db_client, headers, "SHOP-1", items=[item("B"), item("A")]).json()["id"]

    by_id = db_client.get(f"{URL}/{order_id}", headers=headers)
    by_ext = db_client.get(f"{URL}/by-external-id/SHOP-1", headers=headers)

    assert by_id.json() == by_ext.json()
    assert [i["sku"] for i in by_id.json()["items"]] == ["A", "B"]


def test_get_missing_order_returns_404(db_client: TestClient, headers: dict[str, str]) -> None:
    assert db_client.get(f"{URL}/{uuid.uuid4()}", headers=headers).status_code == 404
    missing = db_client.get(f"{URL}/by-external-id/NOPE", headers=headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "order_not_found"


def test_viewer_can_read(
    db_client: TestClient, headers: dict[str, str], tenant_a: Tenant, make_key: MakeKey
) -> None:
    put_order(db_client, headers, "SHOP-1")
    viewer = bearer(make_key(tenant_a, Role.viewer))

    assert db_client.get(URL, headers=viewer).status_code == 200
    assert db_client.get(f"{URL}/by-external-id/SHOP-1", headers=viewer).status_code == 200
    assert put_order(db_client, viewer, "SHOP-2").status_code == 403


def test_list_filters(db_client: TestClient, db_session: Session, headers: dict[str, str]) -> None:
    put_order(db_client, headers, "P1")
    put_order(db_client, headers, "P2", customer="CUST-002", status="paid")
    put_order(db_client, headers, "P3", status="paid")
    synced = db_session.scalars(select(Order).where(Order.external_id == "P3")).one()
    synced.erp_sync_status = ErpSyncStatus.synced
    db_session.flush()

    def ids(**params: str) -> set[str]:
        items = db_client.get(URL, params=params, headers=headers).json()["items"]
        return {o["external_id"] for o in items}

    assert ids() == {"P1", "P2", "P3"}
    assert ids(status="paid") == {"P2", "P3"}
    assert ids(customer_external_id="CUST-002") == {"P2"}
    assert ids(erp_sync_status="not_synced", status="paid") == {"P2"}
    assert ids(customer_external_id="CUST-404") == set()


def test_list_date_range_and_sort_order(
    db_client: TestClient, db_session: Session, headers: dict[str, str]
) -> None:
    base = datetime(2026, 11, 1, tzinfo=UTC)
    for offset, external_id in enumerate(["OLD", "MID", "NEW"]):
        put_order(db_client, headers, external_id)
        order = db_session.scalars(select(Order).where(Order.external_id == external_id)).one()
        order.created_at = base + timedelta(days=offset)
    db_session.flush()

    def ids(**params: str) -> list[str]:
        items = db_client.get(URL, params=params, headers=headers).json()["items"]
        return [o["external_id"] for o in items]

    assert ids() == ["NEW", "MID", "OLD"]
    assert ids(created_from="2026-11-02T00:00:00Z") == ["NEW", "MID"]
    assert ids(created_to="2026-11-02T00:00:00Z") == ["OLD"]
    assert ids(created_from="2026-11-02T00:00:00", created_to="2026-11-03T00:00:00") == ["MID"]


def test_list_pagination(db_client: TestClient, headers: dict[str, str]) -> None:
    for n in range(5):
        put_order(db_client, headers, f"SHOP-{n}")

    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, str | int] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = db_client.get(URL, params=params, headers=headers).json()
        seen += [o["external_id"] for o in page["items"]]
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert pages == 3
    assert sorted(seen) == [f"SHOP-{n}" for n in range(5)]
    assert "items" not in db_client.get(URL, headers=headers).json()["items"][0]


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}])
def test_list_limit_bounds(
    db_client: TestClient, headers: dict[str, str], params: dict[str, int]
) -> None:
    assert db_client.get(URL, params=params, headers=headers).status_code == 422


@pytest.mark.parametrize(
    "cursor", ["not-base64!", "eyJ4IjogMX0", "eyJjIjogIjIwMjYtMDEtMDEiLCAiaSI6ICJ4In0"]
)
def test_invalid_cursor_returns_400(
    db_client: TestClient, headers: dict[str, str], cursor: str
) -> None:
    response = db_client.get(URL, params={"cursor": cursor}, headers=headers)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_cursor"
