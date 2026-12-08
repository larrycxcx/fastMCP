"""OrderOpsClient: timeouts, retries and error conversion."""

from collections.abc import Callable

import httpx
import pytest
from fastapi import FastAPI
from fastmcp.exceptions import ToolError
from sqlalchemy.orm import Session

from app.db import get_db
from mcp_server.api_client import DEFAULT_TIMEOUT, ApiError, OrderOpsClient

pytestmark = pytest.mark.anyio
BASE = "http://api.test/api/v1"
ERROR_BODY = {
    "error": {"code": "order_not_found", "message": "Order not found", "request_id": "r-1"}
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Recorder:
    """Records backoff sleeps instead of waiting."""

    def __init__(self) -> None:
        self.sleeps: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def make_client(
    handler: Callable[[httpx.Request], httpx.Response], sleeps: Recorder
) -> OrderOpsClient:
    return OrderOpsClient(BASE, "oo_test", transport=httpx.MockTransport(handler), sleep=sleeps)


def scripted(
    *responses: int | Exception,
) -> tuple[Callable[[httpx.Request], httpx.Response], list[httpx.Request]]:
    """A handler that replays status codes / exceptions in order (the last one repeats)."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        step = responses[min(len(calls), len(responses)) - 1]
        if isinstance(step, Exception):
            raise step
        body = {"checked": 0, "matched": 0, "mismatches": []} if step < 400 else ERROR_BODY
        return httpx.Response(step, json=body)

    return handler, calls


def test_timeouts_match_spec() -> None:
    assert (DEFAULT_TIMEOUT.connect, DEFAULT_TIMEOUT.read) == (5.0, 15.0)


async def test_4xx_is_not_retried() -> None:
    handler, calls = scripted(404)
    sleeps = Recorder()

    with pytest.raises(ApiError) as caught:
        await make_client(handler, sleeps).reconcile_erp()

    assert len(calls) == 1
    assert sleeps.sleeps == []
    assert str(caught.value) == "404 order_not_found: Order not found (request_id: r-1)"
    assert isinstance(caught.value, ToolError)


async def test_5xx_is_retried_with_backoff_until_success() -> None:
    handler, calls = scripted(503, 502, 200)
    sleeps = Recorder()

    report = await make_client(handler, sleeps).reconcile_erp()

    assert report["checked"] == 0
    assert len(calls) == 3
    assert sleeps.sleeps == [0.5, 1.0]


async def test_5xx_gives_up_after_three_retries() -> None:
    handler, calls = scripted(500)
    sleeps = Recorder()

    with pytest.raises(ApiError) as caught:
        await make_client(handler, sleeps).reconcile_erp()

    assert len(calls) == 4
    assert sleeps.sleeps == [0.5, 1.0, 2.0]
    assert caught.value.status_code == 500


async def test_network_errors_are_retried() -> None:
    handler, calls = scripted(httpx.ConnectError("refused"), 200)

    await make_client(handler, Recorder()).reconcile_erp()

    assert len(calls) == 2


async def test_network_errors_give_up_with_readable_message() -> None:
    handler, calls = scripted(httpx.ReadTimeout("slow"))

    with pytest.raises(ApiError) as caught:
        await make_client(handler, Recorder()).reconcile_erp()

    assert len(calls) == 4
    assert caught.value.code == "api_unavailable"
    assert "after 4 attempts (ReadTimeout)" in str(caught.value)


async def test_non_json_error_falls_back_to_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(418, text="teapot", headers={"X-Request-ID": "r-9"})

    with pytest.raises(ApiError) as caught:
        await make_client(handler, Recorder()).reconcile_erp()

    assert str(caught.value) == "418 http_418: I'm a teapot (request_id: r-9)"


async def test_requests_carry_auth_and_quote_path_segments() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    client = make_client(handler, Recorder())
    await client.get_order_by_external_id("A/B C")
    await client.list_orders(status="paid", limit=5)
    await client.aclose()

    assert seen[0].headers["Authorization"] == "Bearer oo_test"
    assert seen[0].url.raw_path == b"/api/v1/orders/by-external-id/A%2FB%20C"
    assert dict(seen[1].url.params) == {"status": "paid", "limit": "5"}


async def test_retry_against_the_real_app(app: FastAPI, db_session: Session) -> None:
    """The first two calls fail with 503 before reaching the real FastAPI app."""
    app.dependency_overrides[get_db] = lambda: db_session  # the test database, not the dev one
    inner = httpx.ASGITransport(app=app)
    calls = 0

    class FlakyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls <= 2:
                return httpx.Response(503, json={"error": {"code": "down", "message": "x"}})
            return await inner.handle_async_request(request)

    sleeps = Recorder()
    client = OrderOpsClient(BASE, "oo_unknown", transport=FlakyTransport(), sleep=sleeps)

    with pytest.raises(ApiError) as caught:  # reaches the app, which rejects the fake key
        await client.reconcile_erp()

    assert calls == 3
    assert sleeps.sleeps == [0.5, 1.0]
    assert caught.value.code == "invalid_api_key"
