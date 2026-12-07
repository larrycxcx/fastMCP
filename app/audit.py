"""Audit log helper: one row per write, with JSON before/after snapshots."""

import json
import uuid
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy.orm import Session

from app.auth import Principal
from app.logging import get_request_context
from app.models import AuditLog

SYSTEM_ACTOR_ROLE = "system"


def _json_default(value: object) -> object:
    if isinstance(value, Decimal | uuid.UUID):
        return str(value)  # money stays exact: Decimal -> "12.50", never float
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"Cannot serialize {type(value).__name__} for the audit log")


def to_json_snapshot(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Convert a snapshot dict into JSON-safe values (Decimal and UUID become strings)."""
    if data is None:
        return None
    result: dict[str, Any] = json.loads(json.dumps(data, default=_json_default))
    return result


def record_audit(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    actor: Principal | None,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> AuditLog:
    """Add an audit row to the session. The caller commits it with the write it describes.

    ``actor=None`` marks a system action (for example the seed script).
    """
    entry = AuditLog(
        tenant_id=tenant_id,
        actor_key_id=actor.key_id if actor else None,
        actor_role=str(actor.role) if actor else SYSTEM_ACTOR_ROLE,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        request_id=get_request_context().request_id,
        mcp_call_id=get_request_context().mcp_call_id,
        before=to_json_snapshot(before),
        after=to_json_snapshot(after),
    )
    db.add(entry)
    return entry
