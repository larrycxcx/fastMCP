"""Structured JSON logging and request-ID handling.

Every HTTP request gets a request ID (taken from a safe ``X-Request-ID`` header or generated),
which is echoed back in the response header and written on every log line. One summary line
is logged per request.

Per-request fields live in a mutable :class:`RequestContext` held by a context variable. It is
mutable on purpose: FastAPI runs sync dependencies in a worker thread with a *copy* of the
context, so re-setting a context variable there would be lost, while mutating the shared object
(e.g. ``bind_principal``) is visible to the middleware's final log line.
"""

import json
import logging
import re
import sys
import time
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "X-Request-ID"
MCP_CALL_ID_HEADER = "X-MCP-Call-ID"
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


@dataclass
class RequestContext:
    """Fields attached to every log line of one request."""

    request_id: str | None = None
    tenant_id: str | None = None
    key_id: str | None = None
    mcp_call_id: str | None = None


_request_context: ContextVar[RequestContext | None] = ContextVar("request_context", default=None)


def get_request_context() -> RequestContext:
    """Return the current request's context (an empty one outside a request)."""
    return _request_context.get() or RequestContext()


def set_request_context(context: RequestContext) -> Token[RequestContext | None]:
    """Install ``context`` for the current task; pass the token to ``reset_request_context``."""
    return _request_context.set(context)


def reset_request_context(token: Token[RequestContext | None]) -> None:
    """Restore the context that was active before ``set_request_context``."""
    _request_context.reset(token)


def bind_principal(tenant_id: str, key_id: str) -> None:
    """Record the authenticated tenant and key on the current request's log context."""
    context = _request_context.get()
    if context is not None:
        context.tenant_id = tenant_id
        context.key_id = key_id


logger = logging.getLogger("order_ops.request")


class JsonFormatter(logging.Formatter):
    """Format log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        context = get_request_context()
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": context.request_id,
            "tenant_id": context.tenant_id,
            "key_id": context.key_id,
        }
        if context.mcp_call_id is not None:
            payload["mcp_call_id"] = context.mcp_call_id
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Send JSON logs for the ``order_ops`` logger tree to stderr."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("order_ops")
    root.handlers = [handler]
    root.setLevel(level.upper())
    root.propagate = False


def resolve_request_id(incoming: str | None) -> str:
    """Return ``incoming`` if it is a safe request ID, otherwise a new random one."""
    if incoming and _SAFE_REQUEST_ID.fullmatch(incoming):
        return incoming
    return uuid.uuid4().hex


def resolve_mcp_call_id(incoming: str | None) -> str | None:
    """Return ``incoming`` if it is a safe ID, otherwise ``None`` (the header is ignored)."""
    if incoming and _SAFE_REQUEST_ID.fullmatch(incoming):
        return incoming
    return None


class RequestContextMiddleware:
    """ASGI middleware: request ID, one access-log line per request, last-resort 500 handler."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        request_id = resolve_request_id(headers.get(REQUEST_ID_HEADER))
        mcp_call_id = resolve_mcp_call_id(headers.get(MCP_CALL_ID_HEADER))
        token = set_request_context(RequestContext(request_id=request_id, mcp_call_id=mcp_call_id))
        status_code = 500
        response_started = False
        start = time.perf_counter()

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception:
            logger.exception("unhandled_exception")
            if not response_started:
                # Imported here to avoid a circular import (errors uses this module).
                from app.errors import error_response

                response = error_response(500, "internal_error", "Internal server error")
                await response(scope, receive, send_with_request_id)
        finally:
            logger.info(
                "request",
                extra={
                    "fields": {
                        "method": scope["method"],
                        "path": scope["path"],
                        "status": status_code,
                        "duration_ms": round((time.perf_counter() - start) * 1000, 2),
                    }
                },
            )
            reset_request_context(token)
