"""MCP usage log API (SPEC §7.1): recording, access control, tenancy, limits, filters, summary."""

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ApiKey, AuditLog, McpToolCall, Role, Tenant
from app.services.mcp_usage import MAX_ARGUMENTS_BYTES, summary_window
from tests.helpers import bearer, capture_logs, put_customer

pytestmark = pytest.mark.postgres

URL = "/api/v1/mcp/tool-calls"
MakeKey = Callable[[Tenant, Role], str]


def record_body(**overrides: Any) -> dict[str, Any]:
    """A tool-call record as the MCP server sends it."""
    body: dict[str, Any] = {
        "call_id": uuid.uuid4().hex,
        "request_ids": ["req-1"],
        "tool": "get_order",
        "arguments": {"external_id": "SHOP-1001"},
        "reason": "User asked about SHOP-1001",
        "outcome": "ok",
        "duration_ms": 12,
        "client_name": "claude-code",
        "client_version": "2.1.0",
    }
    return body | overrides


def post(client: TestClient, key: str, **overrides: Any) -> dict[str, Any]:
    response = client.post(URL, json=record_body(**overrides), headers=bearer(key))
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def set_created_at(db: Session, row_id: str, when: datetime) -> None:
    """Move a row in time (inside one test transaction, now() is the same for every row)."""
    row = db.get(McpToolCall, uuid.UUID(row_id))
    assert row is not None
    row.created_at = when
    db.flush()


def key_id(db: Session, raw_key: str) -> uuid.UUID:
    from app.auth import hash_api_key

    return db.scalars(select(ApiKey.id).where(ApiKey.key_hash == hash_api_key(raw_key))).one()


@pytest.fixture
def agent_key(tenant_a: Tenant, make_key: MakeKey) -> str:
    return make_key(tenant_a, Role.agent)


@pytest.fixture
def admin_key(tenant_a: Tenant, make_key: MakeKey) -> str:
    return make_key(tenant_a, Role.admin)


# --- Recording -----------------------------------------------------------------------------


def test_agent_records_a_call_once(
    db_client: TestClient, db_session: Session, tenant_a: Tenant, agent_key: str
) -> None:
    body = record_body(request_ids=["req-1", "req-2"], tenant_id=str(uuid.uuid4()))

    first = db_client.post(URL, json=body, headers=bearer(agent_key))
    second = db_client.post(URL, json=body | {"tool": "other"}, headers=bearer(agent_key))

    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json() == first.json()
    rows = db_session.scalars(select(McpToolCall)).all()
    assert len(rows) == 1
    row = rows[0]
    # Tenant and key come from the principal, never from the body.
    assert (row.tenant_id, row.key_id) == (tenant_a.id, key_id(db_session, agent_key))
    assert row.request_ids == ["req-1", "req-2"]
    assert (row.tool, row.reason, row.client_name) == (
        "get_order",
        "User asked about SHOP-1001",
        "claude-code",
    )
    # The usage log is not audited.
    assert db_session.scalars(select(AuditLog).where(AuditLog.entity_type == "mcp")).all() == []


@pytest.mark.parametrize("role", [Role.admin, Role.operator, Role.viewer])
def test_only_the_agent_role_can_record(
    db_client: TestClient, tenant_a: Tenant, make_key: MakeKey, role: Role
) -> None:
    response = db_client.post(URL, json=record_body(), headers=bearer(make_key(tenant_a, role)))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "insufficient_role"


@pytest.mark.parametrize("role", [Role.agent, Role.operator, Role.viewer])
def test_only_admins_can_read(
    db_client: TestClient, tenant_a: Tenant, make_key: MakeKey, role: Role
) -> None:
    headers = bearer(make_key(tenant_a, role))

    assert db_client.get(URL, headers=headers).status_code == 403
    assert db_client.get(f"{URL}/summary", headers=headers).status_code == 403


def test_recording_needs_a_key(db_client: TestClient) -> None:
    assert db_client.post(URL, json=record_body()).status_code == 401


def test_oversized_arguments_and_reason_are_truncated(
    db_client: TestClient, db_session: Session, agent_key: str
) -> None:
    big = {"items": ["x" * 100] * 100}
    size = len(json.dumps(big).encode())
    assert size > MAX_ARGUMENTS_BYTES

    out = post(db_client, agent_key, arguments=big, reason="r" * 600)

    assert out["arguments"] == {"_truncated": True, "_size": size}
    assert out["reason"] == "r" * 500


@pytest.mark.parametrize(
    "overrides",
    [
        {"call_id": "has spaces"},
        {"request_ids": ["bad id!"]},
        {"outcome": "maybe"},
        {"duration_ms": -1},
        {"tool": ""},
    ],
)
def test_invalid_records_are_rejected(
    db_client: TestClient, agent_key: str, overrides: dict[str, Any]
) -> None:
    response = db_client.post(URL, json=record_body(**overrides), headers=bearer(agent_key))

    assert response.status_code == 422


# --- Reading -------------------------------------------------------------------------------


def test_list_is_newest_first_and_tenant_scoped(
    db_client: TestClient,
    db_session: Session,
    tenant_a: Tenant,
    tenant_b: Tenant,
    make_key: MakeKey,
    agent_key: str,
    admin_key: str,
) -> None:
    first = post(db_client, agent_key, tool="get_order")
    second = post(db_client, agent_key, tool="list_orders")
    set_created_at(db_session, first["id"], datetime.now(UTC) - timedelta(minutes=1))
    other_agent = make_key(tenant_b, Role.agent)
    post(db_client, other_agent, tool="reconcile_with_erp")

    page = db_client.get(URL, headers=bearer(admin_key)).json()
    other_admin = bearer(make_key(tenant_b, Role.admin))
    cross = db_client.get(URL, params={"key_id": first["key_id"]}, headers=other_admin).json()

    assert [row["id"] for row in page["items"]] == [second["id"], first["id"]]
    assert cross["items"] == []


def test_list_is_paginated(db_client: TestClient, agent_key: str, admin_key: str) -> None:
    for _ in range(3):
        post(db_client, agent_key)

    first = db_client.get(URL, params={"limit": 2}, headers=bearer(admin_key)).json()
    rest = db_client.get(
        URL, params={"limit": 2, "cursor": first["next_cursor"]}, headers=bearer(admin_key)
    ).json()

    assert (len(first["items"]), len(rest["items"]), rest["next_cursor"]) == (2, 1, None)


def test_list_filters(
    db_client: TestClient,
    db_session: Session,
    tenant_a: Tenant,
    make_key: MakeKey,
    agent_key: str,
    admin_key: str,
) -> None:
    debug_key = make_key(tenant_a, Role.agent)
    ok = post(db_client, agent_key, tool="get_order", request_ids=["r-ok"])
    rejected = post(
        db_client,
        agent_key,
        tool="change_order_status",
        outcome="rejected",
        http_status=403,
        error_code="insufficient_role",
        request_ids=["r-a", "r-b"],
        client_name="inspector",
    )
    debug = post(db_client, debug_key, tool="get_order", client_name="inspector")

    def ids(**params: Any) -> list[str]:
        page = db_client.get(URL, params=params, headers=bearer(admin_key)).json()
        return sorted(row["id"] for row in page["items"])

    agent_id = str(key_id(db_session, agent_key))
    debug_id = str(key_id(db_session, debug_key))
    assert ids(tool="get_order") == sorted([ok["id"], debug["id"]])
    assert ids(outcome="rejected") == [rejected["id"]]
    assert ids(error_code="insufficient_role") == [rejected["id"]]
    assert ids(key_id=agent_id) == sorted([ok["id"], rejected["id"]])
    assert ids(key_id=[agent_id, debug_id]) == sorted([ok["id"], rejected["id"], debug["id"]])
    assert ids(exclude_key_id=debug_id) == sorted([ok["id"], rejected["id"]])
    assert ids(client_name="inspector") == sorted([rejected["id"], debug["id"]])
    assert ids(call_id=rejected["call_id"]) == [rejected["id"]]
    assert ids(request_id="r-b") == [rejected["id"]]
    assert ids(request_id="r-none") == []


def test_list_filters_by_time(
    db_client: TestClient, db_session: Session, agent_key: str, admin_key: str
) -> None:
    old = post(db_client, agent_key)
    new = post(db_client, agent_key)
    set_created_at(db_session, old["id"], datetime(2026, 1, 1, tzinfo=UTC))

    def ids(**params: Any) -> list[str]:
        page = db_client.get(URL, params=params, headers=bearer(admin_key)).json()
        return [r["id"] for r in page["items"]]

    assert ids(created_to="2026-01-02T00:00:00") == [old["id"]]
    assert ids(created_from="2026-01-02T00:00:00Z") == [new["id"]]


# --- Summary -------------------------------------------------------------------------------


def test_summary_counts_are_exact(
    db_client: TestClient,
    db_session: Session,
    tenant_a: Tenant,
    tenant_b: Tenant,
    make_key: MakeKey,
    agent_key: str,
    admin_key: str,
) -> None:
    debug_key = make_key(tenant_a, Role.agent)
    for _ in range(3):
        post(db_client, agent_key, tool="get_order")
    for _ in range(2):
        post(
            db_client,
            agent_key,
            tool="change_order_status",
            outcome="rejected",
            http_status=403,
            error_code="insufficient_role",
        )
    post(
        db_client,
        agent_key,
        tool="change_order_status",
        outcome="rejected",
        http_status=409,
        error_code="invalid_status_transition",
    )
    post(db_client, agent_key, tool="list_orders", outcome="error", error_code="api_unavailable")
    post(db_client, debug_key, tool="get_order", client_name="inspector")
    post(db_client, make_key(tenant_b, Role.agent), tool="get_order")  # another tenant
    stale = post(db_client, agent_key, tool="get_order")
    # Outside the default 7-day window.
    set_created_at(db_session, stale["id"], datetime.now(UTC) - timedelta(days=8))

    summary = db_client.get(f"{URL}/summary", headers=bearer(admin_key)).json()
    without_debug = db_client.get(
        f"{URL}/summary",
        params={"exclude_key_id": str(key_id(db_session, debug_key))},
        headers=bearer(admin_key),
    ).json()
    inspector_only = db_client.get(
        f"{URL}/summary", params={"client_name": "inspector"}, headers=bearer(admin_key)
    ).json()

    assert summary["total"] == 8
    assert summary["by_tool"] == [
        {"tool": "change_order_status", "ok": 0, "rejected": 3, "error": 0},
        {"tool": "get_order", "ok": 4, "rejected": 0, "error": 0},
        {"tool": "list_orders", "ok": 0, "rejected": 0, "error": 1},
    ]
    assert summary["top_errors"] == [
        {"error_code": "insufficient_role", "tool": "change_order_status", "count": 2},
        {"error_code": "api_unavailable", "tool": "list_orders", "count": 1},
        {"error_code": "invalid_status_transition", "tool": "change_order_status", "count": 1},
    ]
    assert without_debug["total"] == 7
    assert inspector_only["total"] == 1
    window = datetime.fromisoformat(summary["to"]) - datetime.fromisoformat(summary["from"])
    assert window == timedelta(days=7)


def test_summary_window_defaults() -> None:
    now = datetime(2026, 12, 8, tzinfo=UTC)
    start = datetime(2026, 11, 1, tzinfo=UTC)

    assert summary_window(None, None, now) == (now - timedelta(days=7), now)
    assert summary_window(start, None, now) == (start, now)
    assert summary_window(None, now, None) == (now - timedelta(days=7), now)


# --- X-MCP-Call-ID -------------------------------------------------------------------------


def test_call_id_header_reaches_audit_rows_and_logs(
    db_client: TestClient, db_session: Session, agent_key: str
) -> None:
    with capture_logs() as logs:
        response = put_customer(db_client, bearer(agent_key) | {"X-MCP-Call-ID": "call-123"})

    assert response.status_code == 201
    audit = db_session.scalars(select(AuditLog).where(AuditLog.action == "customer.upsert")).one()
    assert audit.mcp_call_id == "call-123"
    assert audit.request_id == response.headers["X-Request-ID"]
    lines = [json.loads(line) for line in logs.getvalue().splitlines()]
    request_line = next(line for line in lines if line["message"] == "request")
    assert request_line["mcp_call_id"] == "call-123"


@pytest.mark.parametrize("header", [None, "bad id with spaces", "x" * 129])
def test_missing_or_invalid_call_id_is_ignored(
    db_client: TestClient, db_session: Session, agent_key: str, header: str | None
) -> None:
    headers = bearer(agent_key) | ({"X-MCP-Call-ID": header} if header else {})

    with capture_logs() as logs:
        response = put_customer(db_client, headers)

    assert response.status_code == 201
    audit = db_session.scalars(select(AuditLog).where(AuditLog.action == "customer.upsert")).one()
    assert audit.mcp_call_id is None
    assert "mcp_call_id" not in logs.getvalue()
