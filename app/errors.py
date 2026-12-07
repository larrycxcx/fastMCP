"""One error shape for every failure: ``{"error": {"code", "message", "request_id"}}``."""

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.logging import get_request_context

logger = logging.getLogger("order_ops.errors")

# PostgreSQL SQLSTATE for unique_violation.
UNIQUE_VIOLATION = "23505"

_HTTP_CODES: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
}


class AppError(Exception):
    """An expected, client-facing error with an HTTP status and a stable error code."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers


def error_response(
    status_code: int,
    code: str,
    message: str,
    details: Any = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Build a JSON error response in the standard shape."""
    body: dict[str, Any] = {
        "code": code,
        "message": message,
        "request_id": get_request_context().request_id,
    }
    if details is not None:
        body["details"] = jsonable_encoder(details)
    return JSONResponse(
        {"error": body}, status_code=status_code, headers=dict(headers) if headers else None
    )


async def _handle_app_error(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, AppError):  # pragma: no cover - registered per type
        raise exc
    return error_response(exc.status_code, exc.code, exc.message, headers=exc.headers)


async def _handle_http_exception(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):  # pragma: no cover - registered per type
        raise exc
    code = _HTTP_CODES.get(exc.status_code, "http_error")
    message = exc.detail if isinstance(exc.detail, str) else code.replace("_", " ").capitalize()
    return error_response(exc.status_code, code, message, headers=exc.headers)


async def _handle_validation_error(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):  # pragma: no cover - registered per type
        raise exc
    details = [
        {"loc": list(err.get("loc", ())), "msg": err.get("msg"), "type": err.get("type")}
        for err in exc.errors()
    ]
    return error_response(422, "validation_error", "Request validation failed", details)


async def _handle_integrity_error(_: Request, exc: Exception) -> JSONResponse:
    """Turn a unique-constraint race into 409; anything else stays a 500.

    Upserts check for an existing row first, so a unique violation means another request
    created the same row in between. Retrying is safe because the writes are idempotent.
    """
    if not isinstance(exc, IntegrityError):  # pragma: no cover - registered per type
        raise exc
    if getattr(exc.orig, "sqlstate", None) != UNIQUE_VIOLATION:
        logger.error("integrity_error", exc_info=exc)
        return error_response(500, "internal_error", "Internal server error")
    logger.warning("concurrent_write")
    return error_response(
        409,
        "concurrent_write",
        "Another request wrote the same record at the same time; retry the request",
    )


def register_error_handlers(app: FastAPI) -> None:
    """Install handlers so all errors use the standard shape."""
    app.add_exception_handler(AppError, _handle_app_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(IntegrityError, _handle_integrity_error)
