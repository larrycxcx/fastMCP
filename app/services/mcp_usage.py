"""MCP usage log (SPEC §7.1): record tool calls reported by the MCP server, list and count them.

Rows are append-only and not audited (auditing them would double every tool call). Tenant and
key always come from the caller's principal, never from the request body.
"""

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from app.auth import Principal
from app.models import McpOutcome, McpToolCall
from app.pagination import Page, paginate
from app.schemas import ErrorCount, McpToolCallCreate, McpUsageSummary, ToolOutcomeCounts

MAX_ARGUMENTS_BYTES = 8 * 1024
MAX_REASON_CHARS = 500
DEFAULT_SUMMARY_WINDOW = timedelta(days=7)
TOP_ERRORS = 10


@dataclass(frozen=True)
class RecordResult:
    """The stored row and whether this call created it."""

    tool_call: McpToolCall
    created: bool


@dataclass
class ToolCallFilters:
    """Optional filters for listing and summarising tool calls."""

    tool: str | None = None
    outcome: McpOutcome | None = None
    error_code: str | None = None
    key_ids: list[uuid.UUID] = field(default_factory=list)
    exclude_key_ids: list[uuid.UUID] = field(default_factory=list)
    client_name: str | None = None
    call_id: str | None = None
    request_id: str | None = None
    created_from: datetime | None = None  # inclusive
    created_to: datetime | None = None  # exclusive


def limit_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """``arguments`` as is, or a marker with its size if its JSON is larger than 8 KB."""
    size = len(json.dumps(arguments, default=str).encode())
    if size > MAX_ARGUMENTS_BYTES:
        return {"_truncated": True, "_size": size}
    return arguments


def limit_reason(reason: str | None) -> str | None:
    """``reason`` cut to 500 characters."""
    return reason[:MAX_REASON_CHARS] if reason is not None else None


def record_tool_call(db: Session, principal: Principal, data: McpToolCallCreate) -> RecordResult:
    """Store one tool call. Idempotent on ``call_id``: a repeat changes nothing. Commits."""
    existing = db.scalar(
        select(McpToolCall).where(
            McpToolCall.tenant_id == principal.tenant_id, McpToolCall.call_id == data.call_id
        )
    )
    if existing is not None:
        return RecordResult(existing, created=False)
    row = McpToolCall(
        tenant_id=principal.tenant_id,
        key_id=principal.key_id,
        call_id=data.call_id,
        request_ids=list(data.request_ids),
        tool=data.tool,
        arguments=limit_arguments(data.arguments),
        reason=limit_reason(data.reason),
        outcome=data.outcome,
        http_status=data.http_status,
        error_code=data.error_code,
        duration_ms=data.duration_ms,
        client_name=data.client_name,
        client_version=data.client_version,
    )
    db.add(row)
    db.commit()
    return RecordResult(row, created=True)


def _conditions(tenant_id: uuid.UUID, filters: ToolCallFilters) -> list[ColumnElement[bool]]:
    """WHERE clauses for ``filters``, always scoped to the tenant."""
    conditions: list[ColumnElement[bool]] = [McpToolCall.tenant_id == tenant_id]
    if filters.tool is not None:
        conditions.append(McpToolCall.tool == filters.tool)
    if filters.outcome is not None:
        conditions.append(McpToolCall.outcome == filters.outcome)
    if filters.error_code is not None:
        conditions.append(McpToolCall.error_code == filters.error_code)
    if filters.key_ids:
        conditions.append(McpToolCall.key_id.in_(filters.key_ids))
    if filters.exclude_key_ids:
        conditions.append(McpToolCall.key_id.not_in(filters.exclude_key_ids))
    if filters.client_name is not None:
        conditions.append(McpToolCall.client_name == filters.client_name)
    if filters.call_id is not None:
        conditions.append(McpToolCall.call_id == filters.call_id)
    if filters.request_id is not None:
        conditions.append(McpToolCall.request_ids.contains([filters.request_id]))
    if filters.created_from is not None:
        conditions.append(McpToolCall.created_at >= filters.created_from)
    if filters.created_to is not None:
        conditions.append(McpToolCall.created_at < filters.created_to)
    return conditions


def list_tool_calls(
    db: Session, tenant_id: uuid.UUID, filters: ToolCallFilters, limit: int, cursor: str | None
) -> Page[McpToolCall]:
    """A filtered page of the tenant's tool calls, newest first."""
    query = select(McpToolCall).where(*_conditions(tenant_id, filters))
    return paginate(db, query, McpToolCall, limit, cursor)


def summary_window(
    created_from: datetime | None, created_to: datetime | None, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """The summary's ``[from, to)``: defaults to the 7 days before ``to`` (or now)."""
    end = created_to or now or datetime.now(UTC)
    start = created_from or end - DEFAULT_SUMMARY_WINDOW
    return start, end


def summarize_tool_calls(
    db: Session, tenant_id: uuid.UUID, filters: ToolCallFilters
) -> McpUsageSummary:
    """Counts per tool and outcome, and the most frequent error codes, in the window."""
    start, end = summary_window(filters.created_from, filters.created_to)
    windowed = ToolCallFilters(
        key_ids=filters.key_ids,
        exclude_key_ids=filters.exclude_key_ids,
        client_name=filters.client_name,
        created_from=start,
        created_to=end,
    )
    conditions = _conditions(tenant_id, windowed)

    by_tool: dict[str, ToolOutcomeCounts] = {}
    total = 0
    counts = db.execute(
        select(McpToolCall.tool, McpToolCall.outcome, func.count())
        .where(*conditions)
        .group_by(McpToolCall.tool, McpToolCall.outcome)
    )
    for tool, outcome, count in counts:
        entry = by_tool.setdefault(tool, ToolOutcomeCounts(tool=tool))
        setattr(entry, McpOutcome(outcome).value, count)
        total += count

    error_count = func.count().label("count")
    errors = db.execute(
        select(McpToolCall.error_code, McpToolCall.tool, error_count)
        .where(*conditions, McpToolCall.error_code.is_not(None))
        .group_by(McpToolCall.error_code, McpToolCall.tool)
        .order_by(error_count.desc(), McpToolCall.error_code, McpToolCall.tool)
        .limit(TOP_ERRORS)
    )
    return McpUsageSummary(
        from_=start,
        to=end,
        total=total,
        by_tool=sorted(by_tool.values(), key=lambda entry: entry.tool),
        top_errors=[
            ErrorCount(error_code=str(code), tool=tool, count=count) for code, tool, count in errors
        ],
    )
