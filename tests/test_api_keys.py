import uuid
from collections.abc import Callable

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ApiKey, AuditLog, Role, Tenant
from tests.helpers import bearer

MakeKey = Callable[[Tenant, Role], str]
KEYS_URL = "/api/v1/api-keys"


def test_create_returns_raw_key_once(
    db_client: TestClient, tenant_a: Tenant, make_key: MakeKey
) -> None:
    admin = bearer(make_key(tenant_a, Role.admin))

    response = db_client.post(KEYS_URL, json={"name": "sync", "role": "operator"}, headers=admin)

    assert response.status_code == 201
    body = response.json()
    assert body["api_key"].startswith(f"oo_{body['key_prefix']}_")
    assert body["role"] == "operator"
    assert body["is_active"] is True
    assert "key_hash" not in body

    listing = db_client.get(KEYS_URL, headers=admin).json()["items"]
    listed = next(item for item in listing if item["id"] == body["id"])
    assert "api_key" not in listed
    assert "key_hash" not in listed
    assert listed["key_prefix"] == body["key_prefix"]


def test_created_key_authenticates_with_its_role(
    db_client: TestClient, tenant_a: Tenant, make_key: MakeKey
) -> None:
    admin = bearer(make_key(tenant_a, Role.admin))
    created = db_client.post(KEYS_URL, json={"name": "ro", "role": "viewer"}, headers=admin).json()

    response = db_client.get(KEYS_URL, headers=bearer(created["api_key"]))

    assert response.status_code == 403  # authenticated, but viewers can't manage keys


def test_create_validates_body(db_client: TestClient, tenant_a: Tenant, make_key: MakeKey) -> None:
    admin = bearer(make_key(tenant_a, Role.admin))

    empty_name = db_client.post(KEYS_URL, json={"name": "", "role": "viewer"}, headers=admin)
    bad_role = db_client.post(KEYS_URL, json={"name": "x", "role": "root"}, headers=admin)

    assert empty_name.status_code == 422
    assert bad_role.status_code == 422
    assert bad_role.json()["error"]["code"] == "validation_error"


def test_list_only_shows_own_tenant(
    db_client: TestClient, tenant_a: Tenant, tenant_b: Tenant, make_key: MakeKey
) -> None:
    admin_a = make_key(tenant_a, Role.admin)
    make_key(tenant_b, Role.admin)

    items = db_client.get(KEYS_URL, headers=bearer(admin_a)).json()["items"]

    assert len(items) == 1
    assert items[0]["key_prefix"] == admin_a.split("_")[1]


def test_deactivate_disables_key_and_is_idempotent(
    db_client: TestClient, db_session: Session, tenant_a: Tenant, make_key: MakeKey
) -> None:
    admin = bearer(make_key(tenant_a, Role.admin))
    created = db_client.post(KEYS_URL, json={"name": "tmp", "role": "agent"}, headers=admin).json()

    first = db_client.delete(f"{KEYS_URL}/{created['id']}", headers=admin)
    second = db_client.delete(f"{KEYS_URL}/{created['id']}", headers=admin)

    assert first.status_code == 204
    assert first.content == b""
    assert second.status_code == 204
    assert db_client.get(KEYS_URL, headers=bearer(created["api_key"])).status_code == 401
    deactivations = db_session.scalars(
        select(AuditLog).where(AuditLog.action == "api_key.deactivate")
    ).all()
    assert len(deactivations) == 1


def test_cannot_deactivate_other_tenants_key(
    db_client: TestClient,
    db_session: Session,
    tenant_a: Tenant,
    tenant_b: Tenant,
    make_key: MakeKey,
) -> None:
    make_key(tenant_b, Role.admin)
    other_key = db_session.scalars(select(ApiKey).where(ApiKey.tenant_id == tenant_b.id)).one()

    response = db_client.delete(
        f"{KEYS_URL}/{other_key.id}", headers=bearer(make_key(tenant_a, Role.admin))
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "api_key_not_found"
    db_session.refresh(other_key)
    assert other_key.is_active is True


def test_deactivate_unknown_key_returns_404(
    db_client: TestClient, tenant_a: Tenant, make_key: MakeKey
) -> None:
    response = db_client.delete(
        f"{KEYS_URL}/{uuid.uuid4()}", headers=bearer(make_key(tenant_a, Role.admin))
    )

    assert response.status_code == 404


def test_key_writes_are_audited(
    db_client: TestClient, db_session: Session, tenant_a: Tenant, make_key: MakeKey
) -> None:
    admin_raw = make_key(tenant_a, Role.admin)
    admin_key = db_session.scalars(
        select(ApiKey).where(ApiKey.tenant_id == tenant_a.id, ApiKey.role == Role.admin)
    ).one()
    headers = {**bearer(admin_raw), "X-Request-ID": "audit-req-1"}

    created = db_client.post(KEYS_URL, json={"name": "a", "role": "viewer"}, headers=headers).json()
    db_client.delete(f"{KEYS_URL}/{created['id']}", headers=headers)

    rows = db_session.scalars(
        select(AuditLog)
        .where(AuditLog.entity_id == uuid.UUID(created["id"]))
        .order_by(AuditLog.created_at, AuditLog.action)
    ).all()
    by_action = {row.action: row for row in rows}
    assert set(by_action) == {"api_key.create", "api_key.deactivate"}

    create = by_action["api_key.create"]
    assert create.before is None
    assert create.after is not None and create.after["role"] == "viewer"
    assert create.actor_key_id == admin_key.id
    assert create.actor_role == "admin"
    assert create.tenant_id == tenant_a.id
    assert create.request_id == "audit-req-1"

    deactivate = by_action["api_key.deactivate"]
    assert deactivate.before is not None and deactivate.before["is_active"] is True
    assert deactivate.after is not None and deactivate.after["is_active"] is False
    for snapshot in (create.after, deactivate.before, deactivate.after):
        assert "key_hash" not in snapshot
