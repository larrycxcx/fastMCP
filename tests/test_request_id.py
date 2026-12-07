from fastapi.testclient import TestClient

from app.logging import resolve_request_id


def test_request_id_generated_when_missing(client: TestClient) -> None:
    response = client.get("/health")

    request_id = response.headers["X-Request-ID"]
    assert len(request_id) == 32


def test_request_id_echoed_when_client_sends_one(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "abc-123.x_y"})

    assert response.headers["X-Request-ID"] == "abc-123.x_y"


def test_unsafe_request_id_is_replaced(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "bad id; drop table"})

    assert response.headers["X-Request-ID"] != "bad id; drop table"
    assert len(response.headers["X-Request-ID"]) == 32


def test_resolve_request_id_rejects_overlong_values() -> None:
    assert resolve_request_id("a" * 128) == "a" * 128
    assert resolve_request_id("a" * 129) != "a" * 129
    assert resolve_request_id(None)
