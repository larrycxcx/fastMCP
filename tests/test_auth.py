import json
import re
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import generate_api_key, hash_api_key
from app.models import ApiKey, Role, Tenant
from tests.helpers import bearer, capture_logs

MakeKey = Callable[[Tenant, Role], str]
KEYS_URL = "/api/v1/api-keys"


def test_generated_key_format_and_hash() -> None:
    key = generate_api_key()

    assert re.fullmatch(r"oo_[a-z0-9]{8}_[A-Za-z0-9]{32}", key.raw)
    assert key.raw.split("_")[1] == key.prefix
    assert key.hash == hash_api_key(key.raw)
    assert len(key.hash) == 64
    assert generate_api_key().raw != key.raw


def test_missing_key_returns_401(db_client: TestClient) -> None:
    response = db_client.get(KEYS_URL)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "missing_api_key"
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_non_bearer_scheme_returns_401(db_client: TestClient) -> None:
    response = db_client.get(KEYS_URL, headers={"Authorization": "Basic dXNlcjpwYXNz"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "missing_api_key"


def test_unknown_key_returns_401(db_client: TestClient) -> None:
    response = db_client.get(KEYS_URL, headers=bearer(generate_api_key().raw))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_inactive_key_returns_401(
    db_client: TestClient, db_session: Session, tenant_a: Tenant, make_key: MakeKey
) -> None:
    raw = make_key(tenant_a, Role.admin)
    api_key = db_session.scalars(select(ApiKey).where(ApiKey.key_hash == hash_api_key(raw))).one()
    api_key.is_active = False
    db_session.flush()

    response = db_client.get(KEYS_URL, headers=bearer(raw))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


@pytest.mark.parametrize("role", [Role.viewer, Role.operator, Role.agent])
def test_non_admin_cannot_manage_keys(
    db_client: TestClient, tenant_a: Tenant, make_key: MakeKey, role: Role
) -> None:
    headers = bearer(make_key(tenant_a, role))

    create = db_client.post(KEYS_URL, json={"name": "x", "role": "viewer"}, headers=headers)
    listing = db_client.get(KEYS_URL, headers=headers)

    for response in (create, listing):
        assert response.status_code == 403
        error = response.json()["error"]
        assert error["code"] == "insufficient_role"
        assert role.value in error["message"]


def test_viewer_write_returns_403(
    db_client: TestClient, tenant_a: Tenant, make_key: MakeKey
) -> None:
    response = db_client.post(
        KEYS_URL,
        json={"name": "sneaky", "role": "admin"},
        headers=bearer(make_key(tenant_a, Role.viewer)),
    )

    assert response.status_code == 403


def test_successful_auth_updates_last_used_at(
    db_client: TestClient, db_session: Session, tenant_a: Tenant, make_key: MakeKey
) -> None:
    raw = make_key(tenant_a, Role.admin)
    api_key = db_session.scalars(select(ApiKey).where(ApiKey.key_hash == hash_api_key(raw))).one()
    assert api_key.last_used_at is None

    assert db_client.get(KEYS_URL, headers=bearer(raw)).status_code == 200

    db_session.refresh(api_key)
    assert api_key.last_used_at is not None
    assert api_key.last_used_at.tzinfo is not None


def test_request_log_includes_tenant_and_key(
    db_client: TestClient, db_session: Session, tenant_a: Tenant, make_key: MakeKey
) -> None:
    raw = make_key(tenant_a, Role.admin)
    api_key = db_session.scalars(select(ApiKey).where(ApiKey.key_hash == hash_api_key(raw))).one()

    with capture_logs() as stream:
        db_client.get(KEYS_URL, headers=bearer(raw))

    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    request_line = next(line for line in lines if line["message"] == "request")
    assert request_line["tenant_id"] == str(tenant_a.id)
    assert request_line["key_id"] == str(api_key.id)
