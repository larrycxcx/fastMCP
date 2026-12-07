import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import Customer, Tenant


@pytest.fixture
def error_app(app: FastAPI) -> FastAPI:
    """The real app plus a few routes that fail on purpose."""

    @app.get("/_test/app-error")
    def raise_app_error() -> None:
        raise AppError(409, "order_conflict", "Order changed")

    @app.get("/_test/boom")
    def raise_unhandled() -> None:
        raise RuntimeError("secret internal detail")

    @app.get("/_test/items/{item_id}")
    def typed_param(item_id: int) -> dict[str, int]:
        return {"item_id": item_id}

    return app


@pytest.fixture
def error_client(error_app: FastAPI) -> TestClient:
    return TestClient(error_app)


def _assert_error_shape(body: dict[str, Any], code: str, request_id: str) -> None:
    error = body["error"]
    assert error["code"] == code
    assert isinstance(error["message"], str) and error["message"]
    assert error["request_id"] == request_id


def test_unknown_route_returns_not_found_shape(client: TestClient) -> None:
    response = client.get("/nope", headers={"X-Request-ID": "req-404"})

    assert response.status_code == 404
    _assert_error_shape(response.json(), "not_found", "req-404")


def test_wrong_method_returns_method_not_allowed(client: TestClient) -> None:
    response = client.post("/health", headers={"X-Request-ID": "req-405"})

    assert response.status_code == 405
    _assert_error_shape(response.json(), "method_not_allowed", "req-405")
    assert "allow" in response.headers


def test_app_error_uses_its_status_and_code(error_client: TestClient) -> None:
    response = error_client.get("/_test/app-error", headers={"X-Request-ID": "req-409"})

    assert response.status_code == 409
    _assert_error_shape(response.json(), "order_conflict", "req-409")
    assert response.json()["error"]["message"] == "Order changed"


def test_validation_error_shape_includes_details(error_client: TestClient) -> None:
    response = error_client.get("/_test/items/abc", headers={"X-Request-ID": "req-422"})

    assert response.status_code == 422
    body = response.json()
    _assert_error_shape(body, "validation_error", "req-422")
    assert body["error"]["details"][0]["loc"] == ["path", "item_id"]


def test_unhandled_exception_returns_generic_500(error_client: TestClient) -> None:
    response = error_client.get("/_test/boom", headers={"X-Request-ID": "req-500"})

    assert response.status_code == 500
    _assert_error_shape(response.json(), "internal_error", "req-500")
    assert "secret" not in response.text
    assert response.headers["X-Request-ID"] == "req-500"


@pytest.mark.postgres
def test_unique_violation_race_returns_409(app: FastAPI, db_session: Session) -> None:
    """A real unique violation from PostgreSQL (e.g. two concurrent creates) maps to 409."""
    db_session.add(Tenant(name="Race Ltd", slug="race"))
    db_session.flush()

    @app.get("/_test/duplicate")
    def insert_duplicate() -> None:
        with db_session.begin_nested():
            db_session.add(Tenant(name="Race Ltd", slug="race"))
            db_session.flush()

    response = TestClient(app).get("/_test/duplicate", headers={"X-Request-ID": "req-race"})

    assert response.status_code == 409
    _assert_error_shape(response.json(), "concurrent_write", "req-race")


@pytest.mark.postgres
def test_other_integrity_errors_stay_500(app: FastAPI, db_session: Session) -> None:
    """Only unique violations are treated as races; other constraint failures are bugs."""

    @app.get("/_test/fk")
    def insert_orphan() -> None:
        with db_session.begin_nested():
            db_session.add(
                Customer(tenant_id=uuid.uuid4(), external_id="C-1", name="Nobody", email=None)
            )
            db_session.flush()

    response = TestClient(app).get("/_test/fk", headers={"X-Request-ID": "req-fk"})

    assert response.status_code == 500
    _assert_error_shape(response.json(), "internal_error", "req-fk")
    assert "foreign key" not in response.text.lower()
