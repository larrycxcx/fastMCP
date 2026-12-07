"""MCP usage log end to end (SPEC §7.1): tool calls through the real app produce usage rows."""

import asyncio
import io
import json
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastmcp import Client
from fastmcp.exceptions import NotFoundError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import hash_api_key
from app.db import get_db
from app.models import ApiKey, AuditLog, McpOutcome, McpToolCall
from mcp_server import server as server_module
from mcp_server.api_client import ApiError, OrderOpsClient
from mcp_server.config import McpSettings
from mcp_server.logs import JsonFormatter
from mcp_server.server import (
    OrderItemInput,
    ToolCallRecorder,
    classify_error,
    create_server,
)
from scripts.seed import seed

pytestmark = [pytest.mark.anyio, pytest.mark.postgres]

BASE_URL = "http://testserver/api/v1"
RAW_KEY_LIKE = "oo_abcdefgh_" + "A" * 32


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def keys(db_session: Session) -> dict[str, str]:
    return {k.env_var: k.raw_key for k in seed(db_session).new_keys}


@pytest.fixture
def asgi_app(app: FastAPI, db_session: Session) -> Iterator[FastAPI]:
    def override_get_db() -> Iterator[Session]:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    yield app
    app.dependency_overrides.clear()


async def _no_sleep(_: float) -> None:
    return None


def api_client(raw_key: str, transport: httpx.AsyncBaseTransport) -> OrderOpsClient:
    return OrderOpsClient(BASE_URL, raw_key, transport=transport, sleep=_no_sleep)


@asynccontextmanager
async def recorded_mcp(
    tools_api: OrderOpsClient, recorder_api: OrderOpsClient | None = None
) -> AsyncIterator[tuple[Client[Any], ToolCallRecorder]]:
    """An MCP client whose server records usage (through ``recorder_api`` if given)."""
    recorder = ToolCallRecorder(recorder_api or tools_api)
    async with Client(create_server(tools_api, recorder)) as client:
        yield client, recorder
    await recorder.drain()
    await tools_api.aclose()
    if recorder_api is not None:
        await recorder_api.aclose()


@pytest.fixture
async def agent(
    asgi_app: FastAPI, keys: dict[str, str]
) -> AsyncIterator[tuple[Client[Any], ToolCallRecorder]]:
    api = api_client(keys["ACME_AGENT_API_KEY"], httpx.ASGITransport(app=asgi_app))
    async with recorded_mcp(api) as pair:
        yield pair


def rows(db: Session) -> list[McpToolCall]:
    return list(db.scalars(select(McpToolCall).order_by(McpToolCall.created_at)))


def only_row(db: Session) -> McpToolCall:
    found = rows(db)
    assert len(found) == 1, found
    return found[0]


def key_id(db: Session, raw_key: str) -> Any:
    return db.scalars(select(ApiKey.id).where(ApiKey.key_hash == hash_api_key(raw_key))).one()


async def call(client: Client[Any], tool: str, **arguments: Any) -> Any:
    return await client.call_tool(tool, arguments, raise_on_error=False)


# --- Outcomes ------------------------------------------------------------------------------


async def test_successful_read_is_recorded(
    agent: tuple[Client[Any], ToolCallRecorder], db_session: Session, keys: dict[str, str]
) -> None:
    client, recorder = agent

    result = await call(client, "get_order", external_id="SHOP-1001", reason="User asked")
    await recorder.drain()

    assert not result.is_error
    row = only_row(db_session)
    assert (row.tool, row.outcome, row.http_status, row.error_code) == (
        "get_order",
        McpOutcome.ok,
        None,
        None,
    )
    assert row.arguments == {"external_id": "SHOP-1001"}  # reason is stored on its own
    assert row.reason == "User asked"
    assert len(row.request_ids) == 1
    assert row.key_id == key_id(db_session, keys["ACME_AGENT_API_KEY"])
    assert row.client_name  # self-reported by the MCP client
    assert row.duration_ms >= 0


async def test_preview_is_recorded_as_ok(
    agent: tuple[Client[Any], ToolCallRecorder], db_session: Session
) -> None:
    client, recorder = agent

    await call(client, "change_order_status", external_id="SHOP-1001", new_status="fulfilled")
    await recorder.drain()

    row = only_row(db_session)
    assert row.outcome == McpOutcome.ok
    assert row.arguments == {
        "external_id": "SHOP-1001",
        "new_status": "fulfilled",
    }
    assert len(row.request_ids) == 1  # read only


async def test_confirmed_change_links_requests_and_audit_row(
    agent: tuple[Client[Any], ToolCallRecorder], db_session: Session
) -> None:
    client, recorder = agent

    result = await call(
        client, "change_order_status", external_id="SHOP-1001", new_status="fulfilled", confirm=True
    )
    await recorder.drain()

    assert not result.is_error
    row = only_row(db_session)
    assert row.outcome == McpOutcome.ok
    assert len(row.request_ids) == 2 and len(set(row.request_ids)) == 2  # read, then write
    audit = db_session.scalars(
        select(AuditLog).where(AuditLog.action == "order.status_change")
    ).one()
    assert audit.mcp_call_id == row.call_id
    assert audit.request_id == row.request_ids[1]


async def test_refund_attempt_is_recorded_as_rejected(
    agent: tuple[Client[Any], ToolCallRecorder], db_session: Session
) -> None:
    client, recorder = agent

    result = await call(
        client,
        "change_order_status",
        external_id="SHOP-1001",
        new_status="refunded",
        confirm=True,
        reason="Refund SHOP-1001",
    )
    await recorder.drain()

    assert result.is_error
    row = only_row(db_session)
    assert (row.outcome, row.http_status, row.error_code) == (
        McpOutcome.rejected,
        403,
        "insufficient_role",
    )
    assert row.reason == "Refund SHOP-1001"


async def test_not_found_is_recorded_as_rejected(
    agent: tuple[Client[Any], ToolCallRecorder], db_session: Session
) -> None:
    client, recorder = agent

    await call(client, "get_order", external_id="NOPE-1")
    await recorder.drain()

    row = only_row(db_session)
    assert (row.outcome, row.http_status, row.error_code) == (
        McpOutcome.rejected,
        404,
        "order_not_found",
    )


async def test_invalid_arguments_are_rejected_without_requests(
    agent: tuple[Client[Any], ToolCallRecorder], db_session: Session
) -> None:
    client, recorder = agent

    result = await call(client, "list_orders", status="shipped")
    await recorder.drain()

    assert result.is_error
    row = only_row(db_session)
    assert (row.outcome, row.error_code, row.request_ids) == (
        McpOutcome.rejected,
        "invalid_arguments",
        [],
    )


class FailingOrders(httpx.AsyncBaseTransport):
    """Answer every /orders request with 503; send the rest to the real app."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.count = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if "/orders" not in request.url.path:
            return await self.inner.handle_async_request(request)
        self.count += 1
        rid = f"r-503-{self.count}"
        return httpx.Response(
            503,
            headers={"X-Request-ID": rid},
            json={"error": {"code": "unavailable", "message": "Down", "request_id": rid}},
        )


async def test_server_error_is_recorded_with_every_retry(
    asgi_app: FastAPI, keys: dict[str, str], db_session: Session
) -> None:
    api = api_client(keys["ACME_AGENT_API_KEY"], FailingOrders(httpx.ASGITransport(app=asgi_app)))

    async with recorded_mcp(api) as (client, recorder):
        result = await call(client, "get_order", external_id="SHOP-1001")
        await recorder.drain()

    assert result.is_error
    row = only_row(db_session)
    assert (row.outcome, row.http_status, row.error_code) == (McpOutcome.error, 503, "unavailable")
    assert row.request_ids == ["r-503-1", "r-503-2", "r-503-3", "r-503-4"]  # 1 try + 3 retries


async def test_long_reason_never_fails_the_call(
    agent: tuple[Client[Any], ToolCallRecorder], db_session: Session
) -> None:
    client, recorder = agent

    result = await call(client, "get_order", external_id="SHOP-1001", reason="r" * 5000)
    await recorder.drain()

    assert not result.is_error
    assert only_row(db_session).reason == "r" * 500


async def test_secrets_are_redacted_before_leaving_the_process(
    agent: tuple[Client[Any], ToolCallRecorder], db_session: Session
) -> None:
    client, recorder = agent

    await call(client, "get_order", external_id=RAW_KEY_LIKE, reason=f"key is {RAW_KEY_LIKE}")
    await recorder.drain()

    row = only_row(db_session)
    assert RAW_KEY_LIKE not in json.dumps(row.arguments)
    assert row.reason is not None and RAW_KEY_LIKE not in row.reason


# --- Recording is best effort --------------------------------------------------------------


@pytest.fixture
def mcp_logs() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("order_ops.mcp")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield stream
    logger.removeHandler(handler)


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def _server_error(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, json={"error": {"code": "internal_error", "message": "Boom"}})


@pytest.mark.parametrize("handler", [_unreachable, _server_error])
async def test_recording_failure_does_not_change_the_result(
    asgi_app: FastAPI,
    keys: dict[str, str],
    db_session: Session,
    mcp_logs: io.StringIO,
    handler: Any,
) -> None:
    key = keys["ACME_AGENT_API_KEY"]
    tools_api = api_client(key, httpx.ASGITransport(app=asgi_app))
    broken = api_client(key, httpx.MockTransport(handler))

    async with recorded_mcp(tools_api, broken) as (client, recorder):
        result = await call(client, "get_order", external_id="SHOP-1001")
        await recorder.drain()

    assert not result.is_error
    assert result.data["external_id"] == "SHOP-1001"
    assert rows(db_session) == []
    failures = [
        json.loads(line)
        for line in mcp_logs.getvalue().splitlines()
        if '"usage_log_failed"' in line
    ]
    assert len(failures) == 1 and failures[0]["call_id"]


async def test_debug_key_calls_can_be_told_apart(
    asgi_app: FastAPI, keys: dict[str, str], db_session: Session
) -> None:
    transport = httpx.ASGITransport(app=asgi_app)
    async with recorded_mcp(api_client(keys["ACME_AGENT_API_KEY"], transport)) as (c, r):
        await call(c, "get_order", external_id="SHOP-1001")
        await r.drain()
    async with recorded_mcp(api_client(keys["ACME_AGENT_DEBUG_API_KEY"], transport)) as (c, r):
        await call(c, "get_order", external_id="SHOP-1001")
        await r.drain()

    by_key = {row.key_id for row in rows(db_session)}
    assert by_key == {
        key_id(db_session, keys["ACME_AGENT_API_KEY"]),
        key_id(db_session, keys["ACME_AGENT_DEBUG_API_KEY"]),
    }


async def test_pending_records_are_sent_on_shutdown(
    asgi_app: FastAPI, keys: dict[str, str], db_session: Session
) -> None:
    api = api_client(keys["ACME_AGENT_API_KEY"], httpx.ASGITransport(app=asgi_app))
    recorder = ToolCallRecorder(api)

    async with Client(create_server(api, recorder)) as client:
        await call(client, "get_order", external_id="SHOP-1001")
    # No explicit drain: the server's lifespan waited for the record on shutdown.

    assert len(rows(db_session)) == 1
    await api.aclose()


async def test_shutdown_does_not_wait_forever(
    monkeypatch: pytest.MonkeyPatch, mcp_logs: io.StringIO
) -> None:
    async def hang(_: Any) -> None:
        await asyncio.sleep(60)

    api = OrderOpsClient(BASE_URL, "oo_x")
    monkeypatch.setattr(api, "record_tool_call", hang)
    monkeypatch.setattr(server_module, "DRAIN_TIMEOUT_SECONDS", 0.05)
    recorder = ToolCallRecorder(api)
    recorder._schedule({"call_id": "c-1"})

    async with recorder.lifespan(create_server(api, recorder)):
        pass

    assert '"pending": 1' in mcp_logs.getvalue()
    for task in list(recorder._pending):
        task.cancel()
    await api.aclose()


# --- Classification and configuration ------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ApiError(409, "version_conflict", "m", "r"), ("rejected", 409, "version_conflict")),
        (ApiError(502, "bad_gateway", "m", "r"), ("error", 502, "bad_gateway")),
        (ApiError(None, "api_unavailable", "m", None), ("error", None, "api_unavailable")),
        (RuntimeError("boom"), ("error", None, "internal_error")),
    ],
)
def test_classify_error(exc: Exception, expected: tuple[str, int | None, str]) -> None:
    assert classify_error(exc) == expected


def test_unknown_tool_and_validation_errors_are_rejected() -> None:
    with pytest.raises(ValidationError) as info:
        OrderItemInput.model_validate({})
    assert classify_error(info.value) == ("rejected", None, "invalid_arguments")
    assert classify_error(NotFoundError("x")) == ("rejected", None, "unknown_tool")


class FakeServer:
    def __init__(self, client: OrderOpsClient, recorder: ToolCallRecorder | None) -> None:
        self.client = client
        self.recorder = recorder

    def run(self, **_: Any) -> None:
        return None


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[FakeServer]:
    servers: list[FakeServer] = []

    def fake_create_server(
        client: OrderOpsClient, recorder: ToolCallRecorder | None = None
    ) -> FakeServer:
        servers.append(FakeServer(client, recorder))
        return servers[-1]

    monkeypatch.setattr(server_module, "create_server", fake_create_server)
    return servers


def _settings(monkeypatch: pytest.MonkeyPatch, **values: Any) -> None:
    """Settings from ``values`` only (no environment, no .env.local)."""
    for name in ("ORDER_OPS_API_KEY", "ORDER_OPS_DEBUG_API_KEY", "ORDER_OPS_MCP_USAGE_LOG"):
        monkeypatch.delenv(name, raising=False)
    settings = McpSettings(_env_file=None, api_key="oo_main", **values)  # type: ignore[call-arg]
    monkeypatch.setattr(server_module, "get_settings", lambda: settings)


def _auth(server: FakeServer) -> str:
    return str(server.client._http.headers["Authorization"])


def test_main_uses_the_agent_key_and_records_by_default(
    monkeypatch: pytest.MonkeyPatch, started: list[FakeServer]
) -> None:
    _settings(monkeypatch, debug_api_key="oo_debug")

    assert server_module.main([]) == 0
    assert _auth(started[0]) == "Bearer oo_main"
    assert started[0].recorder is not None


def test_main_debug_key_flag(monkeypatch: pytest.MonkeyPatch, started: list[FakeServer]) -> None:
    _settings(monkeypatch, debug_api_key="oo_debug")

    assert server_module.main(["--debug-key"]) == 0
    assert _auth(started[0]) == "Bearer oo_debug"


def test_main_debug_key_missing(
    monkeypatch: pytest.MonkeyPatch,
    started: list[FakeServer],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _settings(monkeypatch)

    assert server_module.main(["--debug-key"]) == 2
    assert "ORDER_OPS_DEBUG_API_KEY is not set" in capsys.readouterr().err
    assert started == []


def test_usage_log_can_be_turned_off(
    monkeypatch: pytest.MonkeyPatch, started: list[FakeServer]
) -> None:
    _settings(monkeypatch, mcp_usage_log=False)

    assert server_module.main([]) == 0
    assert started[0].recorder is None
