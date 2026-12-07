"""MCP usage log endpoints (SPEC §7.1): the agent records tool calls, admins read them."""

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response, status

from app.auth import AdminPrincipal, AgentPrincipal
from app.models import McpOutcome
from app.pagination import DEFAULT_LIMIT, CursorParam, LimitParam
from app.routers.common import AUTH_ERRORS, DbSession, as_utc, error_example
from app.schemas import McpToolCallCreate, McpToolCallOut, McpToolCallPage, McpUsageSummary
from app.services import mcp_usage as service

router = APIRouter(prefix="/mcp/tool-calls", tags=["mcp-usage"])

_AGENT_ONLY: dict[int | str, dict[str, Any]] = {
    **AUTH_ERRORS,
    403: error_example("insufficient_role", "Role 'admin' is not allowed to do this"),
}
_ADMIN_ONLY: dict[int | str, dict[str, Any]] = {
    **AUTH_ERRORS,
    403: error_example("insufficient_role", "Role 'agent' is not allowed to do this"),
}

KeyIds = Annotated[
    list[uuid.UUID] | None, Query(description="Only these keys. Repeat for several.")
]
ExcludeKeyIds = Annotated[
    list[uuid.UUID] | None,
    Query(description="Leave these keys out, e.g. the `agent-debug` key. Repeat for several."),
]
ClientName = Annotated[
    str | None, Query(max_length=100, description="As reported by the MCP client.")
]
CreatedFrom = Annotated[datetime | None, Query(description="Inclusive. Naive values are UTC.")]
CreatedTo = Annotated[datetime | None, Query(description="Exclusive. Naive values are UTC.")]


@router.post(
    "",
    response_model=McpToolCallOut,
    status_code=status.HTTP_201_CREATED,
    summary="Record an MCP tool call",
    description=(
        "Called by the MCP server after each tool call (agent role only). Tenant and key come "
        "from the API key. Idempotent on `call_id`: a repeat returns 200 and changes nothing. "
        "`arguments` over 8 KB are replaced by a size marker; `reason` is cut to 500 characters."
    ),
    responses={200: {"description": "Already recorded", "model": McpToolCallOut}, **_AGENT_ONLY},
)
def record_tool_call(
    body: McpToolCallCreate, principal: AgentPrincipal, db: DbSession, response: Response
) -> McpToolCallOut:
    """Record one tool call."""
    result = service.record_tool_call(db, principal, body)
    response.status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
    return McpToolCallOut.model_validate(result.tool_call)


@router.get(
    "",
    response_model=McpToolCallPage,
    summary="List MCP tool calls",
    description="Newest first, cursor-paginated (admin only).",
    responses=_ADMIN_ONLY,
)
def list_tool_calls(
    principal: AdminPrincipal,
    db: DbSession,
    tool: Annotated[str | None, Query(max_length=64)] = None,
    outcome: McpOutcome | None = None,
    error_code: Annotated[str | None, Query(max_length=64)] = None,
    key_id: KeyIds = None,
    exclude_key_id: ExcludeKeyIds = None,
    client_name: ClientName = None,
    call_id: Annotated[str | None, Query(max_length=128)] = None,
    request_id: Annotated[
        str | None, Query(max_length=128, description="Calls that made this API request.")
    ] = None,
    created_from: CreatedFrom = None,
    created_to: CreatedTo = None,
    limit: LimitParam = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> McpToolCallPage:
    """List the tenant's recorded tool calls."""
    filters = service.ToolCallFilters(
        tool=tool,
        outcome=outcome,
        error_code=error_code,
        key_ids=key_id or [],
        exclude_key_ids=exclude_key_id or [],
        client_name=client_name,
        call_id=call_id,
        request_id=request_id,
        created_from=as_utc(created_from),
        created_to=as_utc(created_to),
    )
    page = service.list_tool_calls(db, principal.tenant_id, filters, limit, cursor)
    return McpToolCallPage(
        items=[McpToolCallOut.model_validate(row) for row in page.items],
        next_cursor=page.next_cursor,
    )


@router.get(
    "/summary",
    response_model=McpUsageSummary,
    summary="Summarize MCP tool calls",
    description=(
        "Counts per tool and outcome plus the top error codes (admin only). The window "
        "defaults to the 7 days before `created_to` (or now)."
    ),
    responses=_ADMIN_ONLY,
)
def summarize_tool_calls(
    principal: AdminPrincipal,
    db: DbSession,
    key_id: KeyIds = None,
    exclude_key_id: ExcludeKeyIds = None,
    client_name: ClientName = None,
    created_from: CreatedFrom = None,
    created_to: CreatedTo = None,
) -> McpUsageSummary:
    """Count the tenant's tool calls."""
    filters = service.ToolCallFilters(
        key_ids=key_id or [],
        exclude_key_ids=exclude_key_id or [],
        client_name=client_name,
        created_from=as_utc(created_from),
        created_to=as_utc(created_to),
    )
    return service.summarize_tool_calls(db, principal.tenant_id, filters)
