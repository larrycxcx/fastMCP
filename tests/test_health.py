import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.db import get_db


def test_health_returns_ok(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_also_served_under_api_prefix(client: TestClient) -> None:
    response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_openapi_docs_available(client: TestClient) -> None:
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert schema["paths"]["/health"]["get"]["summary"] == "Liveness check"


def test_ready_when_database_answers(db_client: TestClient) -> None:
    response = db_client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}
    assert db_client.get("/api/v1/health/ready").status_code == 200


class _UnreachableDb:
    """A session stand-in whose queries fail like a lost database connection."""

    def execute(self, *_args: object, **_kwargs: object) -> None:
        raise OperationalError("SELECT 1", {}, Exception("could not connect to db-secret-host"))


def test_not_ready_without_database(app: FastAPI, caplog: pytest.LogCaptureFixture) -> None:
    app.dependency_overrides[get_db] = lambda: _UnreachableDb()
    app_logger = logging.getLogger("order_ops")  # does not propagate, so attach caplog to it
    app_logger.addHandler(caplog.handler)
    try:
        with TestClient(app) as client:
            ready = client.get("/health/ready")
            live = client.get("/health")
    finally:
        app_logger.removeHandler(caplog.handler)

    assert ready.status_code == 503
    assert ready.json()["error"]["code"] == "database_unavailable"
    assert "db-secret-host" not in ready.text
    failures = [r for r in caplog.records if r.getMessage() == "readiness_failed"]
    assert [r.fields for r in failures] == [{"error_type": "OperationalError"}]  # type: ignore[attr-defined]
    assert "db-secret-host" not in caplog.text  # the driver message is not logged
    assert live.status_code == 200  # liveness does not depend on the database


def test_readiness_is_documented(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    operation = schema["paths"]["/health/ready"]["get"]
    assert operation["summary"] == "Readiness check"
    assert "503" in operation["responses"]
