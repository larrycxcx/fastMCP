"""MCP tools exercised end to end against the real FastAPI app and test database."""

import io
import json
import logging
import os
import sys
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Order, OrderStatus
from app.services.orders import ALLOWED_TRANSITIONS
from mcp_server import server as server_module
from mcp_server.api_client import OrderOpsClient
from mcp_server.config import McpSettings
from mcp_server.logs import JsonFormatter, redact
from mcp_server.server import create_server
from scripts.seed import seed
from tests.conftest import PROJECT_ROOT

pytestmark = pytest.mark.anyio

EXPECTED_TOOLS = {
    "list_orders",
    "get_order",
    "find_unsynced_orders",
    "reconcile_with_erp",
    "upsert_order",
    "change_order_status",
    "mark_erp_synced",
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def keys(db_session: Session) -> dict[str, str]:
    """Seed demo data; return env var name -> raw key."""
    return {k.env_var: k.raw_key for k in seed(db_session).new_keys}


@pytest.fixture
def asgi_app(app: FastAPI, db_session: Session) -> Iterator[FastAPI]:
    def override_get_db() -> Iterator[Session]:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    yield app
    app.dependency_overrides.clear()


async def _mcp(app: FastAPI, raw_key: str) -> AsyncIterator[Client[Any]]:
    async def no_sleep(_: float) -> None:
        return None

    api = OrderOpsClient(
        "http://testserver/api/v1", raw_key, transport=httpx.ASGITransport(app=app), sleep=no_sleep
    )
    async with Client(create_server(api)) as client:
        yield client
    await api.aclose()


@pytest.fixture
async def agent(asgi_app: FastAPI, keys: dict[str, str]) -> AsyncIterator[Client[Any]]:
    """MCP client whose server uses acme's agent key (the production setup)."""
    async for client in _mcp(asgi_app, keys["ACME_AGENT_API_KEY"]):
        yield client


@pytest.fixture
def log_stream() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("order_ops.mcp")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield stream
    logger.removeHandler(handler)


async def call(client: Client[Any], tool: str, **arguments: Any) -> Any:
    return (await client.call_tool(tool, arguments)).data


async def call_error(client: Client[Any], tool: str, **arguments: Any) -> str:
    result = await client.call_tool(tool, arguments, raise_on_error=False)
    assert result.is_error
    text: str = result.content[0].text  # type: ignore[union-attr]
    return text


# --- Discovery -----------------------------------------------------------------------------


async def test_server_lists_all_tools_with_docs(agent: Client[Any]) -> None:
    tools = await agent.list_tools()

    assert {t.name for t in tools} == EXPECTED_TOOLS
    assert all(t.description and len(t.description) > 30 for t in tools)


async def test_resources_and_prompt(agent: Client[Any]) -> None:
    schema = (await agent.read_resource("orderops://schema"))[0].text  # type: ignore[union-attr]
    rules = (await agent.read_resource("orderops://status-rules"))[0].text  # type: ignore[union-attr]
    prompt = await agent.get_prompt("investigate_order", {"external_id": "SHOP-1001"})

    assert "total_amount" in schema and "missing_in_app" in schema
    assert "| paid | fulfilled, refunded, cancelled |" in rules
    assert "| refunded | (none, final) |" in rules
    text = prompt.messages[0].content.text  # type: ignore[union-attr]
    assert "SHOP-1001" in text and "reconcile_with_erp" in text


def test_transition_copy_matches_the_api() -> None:
    api_rules = {s.value: {t.value for t in targets} for s, targets in ALLOWED_TRANSITIONS.items()}
    mcp_rules = {s: set(targets) for s, targets in server_module.ALLOWED_TRANSITIONS.items()}

    assert mcp_rules == api_rules


# --- Read tools ----------------------------------------------------------------------------


async def test_list_orders_is_capped_and_says_so(agent: Client[Any]) -> None:
    default = await call(agent, "list_orders")
    capped = await call(agent, "list_orders", limit=500)

    assert default["returned"] == 20
    assert default["truncated"] is True
    assert "more orders match" in default["note"]
    assert set(default["orders"][0]) >= {"external_id", "status", "total_amount", "version"}
    assert "items" not in default["orders"][0]
    assert capped["returned"] == 50
    assert capped["truncated"] is False
    assert "capped at 100" in capped["note"]


async def test_list_orders_filters(agent: Client[Any]) -> None:
    result = await call(agent, "list_orders", status="refunded", limit=100)

    assert result["orders"]
    assert {o["status"] for o in result["orders"]} == {"refunded"}
    assert "note" not in result


async def test_find_unsynced_orders(agent: Client[Any]) -> None:
    result = await call(agent, "find_unsynced_orders")

    assert [o["external_id"] for o in result["orders"]] == ["SHOP-1001"]
    assert result["truncated"] is False


async def test_get_order_includes_items(agent: Client[Any]) -> None:
    order = await call(agent, "get_order", external_id="SHOP-1001")

    assert order["status"] == "paid"
    assert order["items"] and set(order["items"][0]) == {
        "sku",
        "description",
        "quantity",
        "unit_price",
    }


async def test_reconcile_with_erp_summary(agent: Client[Any]) -> None:
    result = await call(agent, "reconcile_with_erp")

    assert result["mismatch_count"] == 6
    assert result["by_type"] == {
        "missing_in_erp": 2,
        "amount_mismatch": 2,
        "status_mismatch": 1,
        "missing_in_app": 1,
    }
    assert result["truncated"] is False
    assert result["matched"] == result["checked"] - 5


# --- Write tools ---------------------------------------------------------------------------


async def test_change_status_preview_writes_nothing(
    agent: Client[Any], db_session: Session
) -> None:
    preview = await call(
        agent, "change_order_status", external_id="SHOP-1001", new_status="fulfilled"
    )

    order = db_session.scalars(select(Order).where(Order.external_id == "SHOP-1001")).one()
    db_session.refresh(order)
    assert preview["preview"] is True
    assert preview["summary"] == f"paid → fulfilled for SHOP-1001, total {order.total_amount} CAD"
    assert preview["warnings"] == []
    assert "confirm=true" in preview["next_step"]
    assert (order.status, order.version) == (OrderStatus.paid, 1)


async def test_change_status_confirm_applies(agent: Client[Any], db_session: Session) -> None:
    result = await call(
        agent, "change_order_status", external_id="SHOP-1001", new_status="fulfilled", confirm=True
    )

    order = db_session.scalars(select(Order).where(Order.external_id == "SHOP-1001")).one()
    db_session.refresh(order)
    assert result["changed"] is True
    assert result["summary"] == "paid → fulfilled for SHOP-1001"
    assert (order.status, order.version) == (OrderStatus.fulfilled, 2)


async def test_refund_preview_warns_and_confirm_is_forbidden(agent: Client[Any]) -> None:
    preview = await call(
        agent, "change_order_status", external_id="SHOP-1001", new_status="refunded"
    )
    error = await call_error(
        agent, "change_order_status", external_id="SHOP-1001", new_status="refunded", confirm=True
    )

    assert any("not permitted to cancel or refund" in w for w in preview["warnings"])
    assert "Do not confirm" in preview["next_step"]
    assert error.startswith("403 insufficient_role: ")
    assert "(request_id: " in error


async def test_invalid_transition_returns_409_message(agent: Client[Any]) -> None:
    preview = await call(
        agent, "change_order_status", external_id="SHOP-1001", new_status="pending"
    )
    error = await call_error(
        agent, "change_order_status", external_id="SHOP-1001", new_status="pending", confirm=True
    )

    assert "not an allowed transition" in preview["warnings"][0]
    assert error.startswith("409 invalid_status_transition: ")


async def test_unknown_order_returns_404_message(agent: Client[Any]) -> None:
    error = await call_error(agent, "get_order", external_id="NOPE-1")

    assert error.startswith("404 order_not_found: Order 'NOPE-1' not found (request_id: ")


async def test_upsert_order_is_idempotent(agent: Client[Any]) -> None:
    arguments = {
        "external_id": "SHOP-5000",
        "customer_external_id": "CUST-001",
        "currency": "CAD",
        "items": [{"sku": "MUG-01", "quantity": 3, "unit_price": "12.00"}],
    }

    first = await call(agent, "upsert_order", **arguments)
    second = await call(agent, "upsert_order", **arguments)

    assert (first["created"], second["created"]) == (True, False)
    assert first["order"]["total_amount"] == second["order"]["total_amount"] == "36.00"
    assert second["order"]["version"] == 1


async def test_upsert_order_validates_items(agent: Client[Any]) -> None:
    result = await agent.call_tool(
        "upsert_order",
        {
            "external_id": "SHOP-5001",
            "customer_external_id": "CUST-001",
            "currency": "CAD",
            "items": [{"sku": "MUG-01", "quantity": 0, "unit_price": "1.00"}],
        },
        raise_on_error=False,
    )

    assert result.is_error


async def test_upsert_unknown_customer_message(agent: Client[Any]) -> None:
    error = await call_error(
        agent,
        "upsert_order",
        external_id="SHOP-5002",
        customer_external_id="CUST-404",
        currency="CAD",
        items=[{"sku": "A", "quantity": 1, "unit_price": "1.00"}],
    )

    assert error.startswith("422 customer_not_found: ")


async def test_mark_erp_synced_and_conflict(agent: Client[Any]) -> None:
    synced = await call(agent, "mark_erp_synced", external_id="SHOP-1001", erp_reference="INV-9001")
    again = await call(agent, "mark_erp_synced", external_id="SHOP-1001", erp_reference="INV-9001")
    error = await call_error(
        agent, "mark_erp_synced", external_id="SHOP-1001", erp_reference="INV-OTHER"
    )

    assert (synced["erp_sync_status"], synced["erp_reference"]) == ("synced", "INV-9001")
    assert again["version"] == synced["version"]
    assert error.startswith("409 erp_reference_conflict: ")


async def test_viewer_key_cannot_write(asgi_app: FastAPI, keys: dict[str, str]) -> None:
    async for viewer in _mcp(asgi_app, keys["ACME_VIEWER_API_KEY"]):
        error = await call_error(
            viewer, "mark_erp_synced", external_id="SHOP-1001", erp_reference="INV-1"
        )
        assert error.startswith("403 insufficient_role: ")


# --- Logging and secrets -------------------------------------------------------------------


async def test_tool_calls_are_logged_without_secrets(
    agent: Client[Any], keys: dict[str, str], log_stream: io.StringIO
) -> None:
    await call(agent, "get_order", external_id="SHOP-1001")
    await call_error(agent, "get_order", external_id=keys["ACME_ADMIN_API_KEY"])

    lines = [json.loads(line) for line in log_stream.getvalue().splitlines()]
    ok, failed = (line for line in lines if line["message"] == "tool_call")
    assert (ok["tool"], ok["status"], ok["arguments"]) == (
        "get_order",
        "ok",
        {"external_id": "SHOP-1001"},
    )
    assert isinstance(ok["duration_ms"], float)
    assert (failed["status"], failed["error_code"], failed["http_status"]) == (
        "error",
        "order_not_found",
        404,
    )
    assert failed["arguments"] == {"external_id": "[redacted]"}
    assert all(raw not in log_stream.getvalue() for raw in keys.values())


def test_redact() -> None:
    raw = "oo_abcdefgh_" + "A" * 32
    data = {"api_key": "x", "Authorization": "Bearer y", "note": f"key {raw}", "n": [raw, 1]}

    assert redact(data) == {
        "api_key": "[redacted]",
        "Authorization": "[redacted]",
        "note": "key [redacted]",
        "n": ["[redacted]", 1],
    }


# --- Configuration and stdio ---------------------------------------------------------------


def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORDER_OPS_API_URL", "http://example.test/api/v1")
    monkeypatch.setenv("ORDER_OPS_API_KEY", "oo_x")

    settings = McpSettings(_env_file=None)  # type: ignore[call-arg]

    assert settings.api_url == "http://example.test/api/v1"
    assert settings.api_key.get_secret_value() == "oo_x"
    assert "oo_x" not in repr(settings)


def test_main_exits_cleanly_without_a_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ORDER_OPS_API_KEY", raising=False)
    monkeypatch.setattr(server_module, "get_settings", lambda: McpSettings(_env_file=None))  # type: ignore[call-arg]

    assert server_module.main() == 2
    assert "ORDER_OPS_API_KEY is not set" in capsys.readouterr().err


def test_missing_key_is_a_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORDER_OPS_API_KEY", raising=False)

    with pytest.raises(ValidationError):
        McpSettings(_env_file=None)  # type: ignore[call-arg]


async def test_stdio_server_starts_and_lists_tools() -> None:
    """Spawn the real server process: stdout must carry only the MCP protocol."""
    env = {
        **os.environ,
        "ORDER_OPS_API_URL": "http://127.0.0.1:9/api/v1",
        "ORDER_OPS_API_KEY": "oo_smoke",
    }
    transport = StdioTransport(
        command=sys.executable, args=["-m", "mcp_server.server"], env=env, cwd=str(PROJECT_ROOT)
    )

    async with Client(transport) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == EXPECTED_TOOLS
