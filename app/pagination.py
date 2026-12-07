"""Keyset (cursor) pagination, newest first.

Rows are ordered by ``(created_at DESC, id DESC)``. The opaque cursor encodes the last row's
``(created_at, id)``, so pages stay stable when new rows are inserted between requests.
"""

import base64
import binascii
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

from fastapi import Query
from sqlalchemy import Select, tuple_
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import TimestampedBase

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

LimitParam = Annotated[int, Query(ge=1, le=MAX_LIMIT, description=f"Page size (max {MAX_LIMIT}).")]
CursorParam = Annotated[
    str | None, Query(description="`next_cursor` from the previous page; omit for the first.")
]


@dataclass(frozen=True)
class Page[T: TimestampedBase]:
    """One page of rows plus the cursor for the next page (``None`` on the last page)."""

    items: list[T]
    next_cursor: str | None


def encode_cursor(created_at: datetime, row_id: uuid.UUID) -> str:
    """Encode a position as an opaque URL-safe string."""
    payload = json.dumps({"c": created_at.isoformat(), "i": str(row_id)})
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    """Decode a cursor from ``encode_cursor``; 400 ``invalid_cursor`` if it is malformed."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
        created_at = datetime.fromisoformat(payload["c"])
        row_id = uuid.UUID(payload["i"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise AppError(400, "invalid_cursor", "Invalid pagination cursor") from exc
    if created_at.tzinfo is None:
        raise AppError(400, "invalid_cursor", "Invalid pagination cursor")
    return created_at, row_id


def paginate[T: TimestampedBase](
    db: Session, query: Select[T], model: type[T], limit: int, cursor: str | None
) -> Page[T]:
    """Apply keyset ordering, the cursor and the limit to ``query`` and run it."""
    if cursor is not None:
        created_at, row_id = decode_cursor(cursor)
        query = query.where(tuple_(model.created_at, model.id) < tuple_(created_at, row_id))
    query = query.order_by(model.created_at.desc(), model.id.desc()).limit(limit + 1)
    rows = list(db.scalars(query))
    if len(rows) <= limit:
        return Page(items=rows, next_cursor=None)
    rows = rows[:limit]
    last = rows[-1]
    return Page(items=rows, next_cursor=encode_cursor(last.created_at, last.id))
