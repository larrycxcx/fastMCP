"""Shared router pieces: DB dependency, path parameters and error documentation."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, Path
from sqlalchemy.orm import Session

from app.db import get_db

DbSession = Annotated[Session, Depends(get_db)]

ExternalId = Annotated[
    str, Path(min_length=1, max_length=100, description="ID in the source system.")
]


def as_utc(value: datetime | None) -> datetime | None:
    """Treat naive datetimes as UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def error_example(code: str, message: str) -> dict[str, Any]:
    """OpenAPI response entry showing the standard error body."""
    return {
        "description": message,
        "content": {
            "application/json": {
                "example": {"error": {"code": code, "message": message, "request_id": "abc123"}}
            }
        },
    }


AUTH_ERRORS: dict[int | str, dict[str, Any]] = {
    401: error_example("invalid_api_key", "Invalid or inactive API key"),
}
WRITE_ERRORS: dict[int | str, dict[str, Any]] = {
    **AUTH_ERRORS,
    403: error_example("insufficient_role", "Role 'viewer' is not allowed to do this"),
}
