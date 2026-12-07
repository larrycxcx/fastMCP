"""Typed async client for the Order Ops REST API (the only way the MCP server talks to it).

- Timeouts: 5 s to connect, 15 s to read.
- Retries: network errors and 5xx responses are retried up to 3 times with exponential backoff
  (0.5 s, 1 s, 2 s). 4xx responses are never retried. Retrying writes is safe here: upserts and
  mark-synced are idempotent, and status changes carry ``expected_version``, so a replay can
  only produce a 409, never a second change.
- Errors become :class:`ApiError`, whose message is short and names the error code and request
  ID. It subclasses ``ToolError`` so the message reaches the agent unchanged.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx
from fastmcp.exceptions import ToolError

DEFAULT_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
MAX_RETRIES = 3
BACKOFF_BASE_SECONDS = 0.5

Json = dict[str, Any]


class ApiError(ToolError):
    """An API call failed. ``str()`` is a one-line message for the agent."""

    def __init__(
        self, status_code: int | None, code: str, message: str, request_id: str | None
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.request_id = request_id
        status = f"{status_code} " if status_code is not None else ""
        suffix = f" (request_id: {request_id})" if request_id else ""
        super().__init__(f"{status}{code}: {message}{suffix}")


def _error_from_response(response: httpx.Response) -> ApiError:
    """Build an ApiError from the API's ``{"error": {...}}`` body (or a generic fallback)."""
    request_id = response.headers.get("X-Request-ID")
    try:
        error = response.json()["error"]
        return ApiError(
            response.status_code,
            str(error["code"]),
            str(error["message"]),
            error.get("request_id") or request_id,
        )
    except (ValueError, KeyError, TypeError):
        return ApiError(
            response.status_code,
            f"http_{response.status_code}",
            response.reason_phrase or "Unexpected response",
            request_id,
        )


def _segment(value: str) -> str:
    """Quote a value for use as one URL path segment."""
    return quote(value, safe="")


class OrderOpsClient:
    """Async client for the Order Ops API, authenticated with one API key."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = MAX_RETRIES,
        backoff_base: float = BACKOFF_BASE_SECONDS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {api_key}", "User-Agent": "order-ops-mcp/0.1"},
            timeout=DEFAULT_TIMEOUT,
            transport=transport,
        )
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._sleep = sleep

    async def aclose(self) -> None:
        """Close the underlying HTTP connections."""
        await self._http.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Json | None = None,
    ) -> httpx.Response:
        """Send a request, retrying network errors and 5xx; raise ApiError on failure."""
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        for attempt in range(self._max_retries + 1):
            is_last = attempt == self._max_retries
            try:
                response = await self._http.request(method, path, params=clean_params, json=json)
            except httpx.TransportError as exc:
                if is_last:
                    raise ApiError(
                        None,
                        "api_unavailable",
                        f"Could not reach the Order Ops API after {attempt + 1} attempts "
                        f"({type(exc).__name__})",
                        None,
                    ) from exc
            else:
                if response.status_code < 500 or is_last:
                    if response.is_error:
                        raise _error_from_response(response)
                    return response
            await self._sleep(self._backoff_base * 2**attempt)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _json(self, method: str, path: str, **kwargs: Any) -> Json:
        response = await self._request(method, path, **kwargs)
        body: Json = response.json()
        return body

    # --- Orders ----------------------------------------------------------------------------

    async def list_orders(
        self,
        *,
        status: str | None = None,
        customer_external_id: str | None = None,
        erp_sync_status: str | None = None,
        limit: int = 20,
    ) -> Json:
        """``GET /orders`` (first page): ``{"items": [...], "next_cursor": ...}``."""
        params = {
            "status": status,
            "customer_external_id": customer_external_id,
            "erp_sync_status": erp_sync_status,
            "limit": limit,
        }
        return await self._json("GET", "orders", params=params)

    async def get_order_by_external_id(self, external_id: str) -> Json:
        """``GET /orders/by-external-id/{external_id}``: the order with items."""
        return await self._json("GET", f"orders/by-external-id/{_segment(external_id)}")

    async def upsert_order(self, external_id: str, body: Json) -> tuple[Json, bool]:
        """``PUT /orders/by-external-id/{external_id}``; returns (order, created)."""
        response = await self._request(
            "PUT", f"orders/by-external-id/{_segment(external_id)}", json=body
        )
        order: Json = response.json()
        return order, response.status_code == httpx.codes.CREATED

    async def change_status(self, order_id: str, status: str, expected_version: int) -> Json:
        """``POST /orders/{id}/status`` with optimistic locking."""
        return await self._json(
            "POST",
            f"orders/{_segment(order_id)}/status",
            json={"status": status, "expected_version": expected_version},
        )

    async def mark_erp_synced(self, order_id: str, erp_reference: str) -> Json:
        """``POST /orders/{id}/mark-erp-synced`` (idempotent)."""
        return await self._json(
            "POST",
            f"orders/{_segment(order_id)}/mark-erp-synced",
            json={"erp_reference": erp_reference},
        )

    # --- Reconciliation --------------------------------------------------------------------

    async def reconcile_erp(self) -> Json:
        """``GET /reconciliation/erp``."""
        return await self._json("GET", "reconciliation/erp")
