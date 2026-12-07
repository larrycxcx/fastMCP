"""Phase 2 acceptance: raw API keys are never stored or logged."""

from collections.abc import Callable

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth import hash_api_key
from app.models import Role, Tenant
from tests.helpers import bearer, capture_logs

KEYS_URL = "/api/v1/api-keys"


def test_raw_keys_never_stored_or_logged(
    db_client: TestClient,
    db_session: Session,
    tenant_a: Tenant,
    make_key: Callable[[Tenant, Role], str],
) -> None:
    admin_raw = make_key(tenant_a, Role.admin)

    with capture_logs() as stream:
        created = db_client.post(
            KEYS_URL, json={"name": "leak-check", "role": "agent"}, headers=bearer(admin_raw)
        ).json()
        new_raw = created["api_key"]
        db_client.get(KEYS_URL, headers=bearer(new_raw))  # authenticate with the new key
        db_client.delete(f"{KEYS_URL}/{created['id']}", headers=bearer(admin_raw))

    logs = stream.getvalue()
    assert logs  # the requests were logged...
    for raw in (admin_raw, new_raw):
        assert raw not in logs  # ...but never with a raw key

        stored_rows = db_session.execute(
            text(
                "SELECT t::text FROM api_keys t UNION ALL SELECT t::text FROM audit_logs t "
                "UNION ALL SELECT t::text FROM tenants t"
            )
        ).scalars()
        assert all(raw not in row for row in stored_rows)
        assert (
            db_session.execute(
                text("SELECT count(*) FROM api_keys WHERE key_hash = :h"), {"h": hash_api_key(raw)}
            ).scalar_one()
            == 1
        )
