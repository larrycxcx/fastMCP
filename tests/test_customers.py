import uuid
from collections.abc import Callable

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, Role, Tenant
from tests.helpers import bearer, put_customer

MakeKey = Callable[[Tenant, Role], str]
URL = "/api/v1/customers"


def test_upsert_creates_then_updates(
    db_client: TestClient, tenant_a: Tenant, make_key: MakeKey
) -> None:
    headers = bearer(make_key(tenant_a, Role.operator))

    created = put_customer(db_client, headers, "CUST-1", "Jane")
    updated = db_client.put(
        f"{URL}/by-external-id/CUST-1",
        json={"name": "Jane D.", "email": "jane@example.com"},
        headers=headers,
    )

    assert created.status_code == 201
    assert updated.status_code == 200
    assert updated.json()["id"] == created.json()["id"]
    assert updated.json()["email"] == "jane@example.com"


def test_repeat_upsert_is_a_no_op(
    db_client: TestClient, db_session: Session, tenant_a: Tenant, make_key: MakeKey
) -> None:
    headers = bearer(make_key(tenant_a, Role.agent))

    first = put_customer(db_client, headers, "CUST-1")
    second = put_customer(db_client, headers, "CUST-1")

    assert (first.status_code, second.status_code) == (201, 200)
    audits = db_session.scalars(
        select(AuditLog).where(AuditLog.entity_id == uuid.UUID(first.json()["id"]))
    ).all()
    assert len(audits) == 1
    assert audits[0].before is None


def test_update_is_audited_with_before_and_after(
    db_client: TestClient, db_session: Session, tenant_a: Tenant, make_key: MakeKey
) -> None:
    headers = bearer(make_key(tenant_a, Role.admin))
    customer_id = put_customer(db_client, headers, "CUST-1", "Old").json()["id"]

    put_customer(db_client, headers, "CUST-1", "New")

    audits = db_session.scalars(
        select(AuditLog).where(
            AuditLog.entity_id == uuid.UUID(customer_id), AuditLog.before.is_not(None)
        )
    ).all()
    assert len(audits) == 1
    assert audits[0].action == "customer.upsert"
    assert audits[0].before is not None and audits[0].before["name"] == "Old"
    assert audits[0].after is not None and audits[0].after["name"] == "New"


def test_upsert_validates_body(db_client: TestClient, tenant_a: Tenant, make_key: MakeKey) -> None:
    headers = bearer(make_key(tenant_a, Role.admin))

    no_name = db_client.put(f"{URL}/by-external-id/C", json={"name": ""}, headers=headers)
    bad_email = db_client.put(
        f"{URL}/by-external-id/C", json={"name": "x", "email": "nope"}, headers=headers
    )

    assert no_name.status_code == 422
    assert bad_email.status_code == 422


def test_viewer_cannot_upsert(db_client: TestClient, tenant_a: Tenant, make_key: MakeKey) -> None:
    response = put_customer(db_client, bearer(make_key(tenant_a, Role.viewer)))

    assert response.status_code == 403


def test_list_paginates_and_get_by_id(
    db_client: TestClient, tenant_a: Tenant, make_key: MakeKey
) -> None:
    headers = bearer(make_key(tenant_a, Role.admin))
    ids = {put_customer(db_client, headers, f"CUST-{n}").json()["id"] for n in range(3)}

    first = db_client.get(URL, params={"limit": 2}, headers=headers).json()
    second = db_client.get(
        URL, params={"limit": 2, "cursor": first["next_cursor"]}, headers=headers
    ).json()

    assert len(first["items"]) == 2
    assert len(second["items"]) == 1
    assert second["next_cursor"] is None
    assert {c["id"] for c in first["items"] + second["items"]} == ids
    one = next(iter(ids))
    assert db_client.get(f"{URL}/{one}", headers=headers).json()["id"] == one


def test_other_tenants_customer_is_not_found(
    db_client: TestClient, tenant_a: Tenant, tenant_b: Tenant, make_key: MakeKey
) -> None:
    customer_id = put_customer(db_client, bearer(make_key(tenant_a, Role.admin))).json()["id"]
    headers_b = bearer(make_key(tenant_b, Role.admin))

    assert db_client.get(f"{URL}/{customer_id}", headers=headers_b).status_code == 404
    assert db_client.get(URL, headers=headers_b).json()["items"] == []
    assert db_client.get(f"{URL}/{uuid.uuid4()}", headers=headers_b).status_code == 404
