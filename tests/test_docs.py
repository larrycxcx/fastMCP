"""Phase 3 acceptance: /docs shows summaries and examples for each endpoint."""

from typing import Any

from fastapi.testclient import TestClient


def test_every_operation_has_a_summary(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()

    operations = [op for path in schema["paths"].values() for op in path.values()]
    assert operations
    assert all(op.get("summary") for op in operations)


def test_request_and_response_schemas_have_examples(client: TestClient) -> None:
    components: dict[str, Any] = client.get("/openapi.json").json()["components"]["schemas"]

    for name in (
        "OrderUpsert",
        "StatusChange",
        "CustomerUpsert",
        "ApiKeyCreate",
        "OrderDetail",
        "OrderSummary",
        "CustomerOut",
        "ErpSyncRequest",
        "ReconciliationReport",
    ):
        assert components[name].get("examples"), f"{name} has no example"


def test_error_responses_are_documented(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]

    status_op = paths["/api/v1/orders/{order_id}/status"]["post"]["responses"]
    assert {"401", "403", "404", "409"} <= status_op.keys()
    example = status_op["409"]["content"]["application/json"]["example"]
    assert example["error"]["code"] == "invalid_status_transition"
