# CLAUDE.md — conventions for this repository

Read `SPEC.md` first. It is the source of truth. If something in SPEC.md is unclear or conflicts with itself, stop and ask before guessing.

## How to work
- Implement one phase at a time (SPEC.md §12). Do not jump ahead.
- Before writing code for a phase, give a short plan: files you will create or change, and the tests you will add.
- Write tests together with the code. A phase is done only when `make lint` and `make test` pass.
- After each phase, summarize what changed, any decisions you made, and anything left open. Then commit.
- Keep changes small and focused. Do not rewrite working code without a reason.

## Code style
- Python 3.12, full type hints, mypy strict on `app/` and `mcp_server/`.
- ruff for lint and format.
- Clear names over clever code. Short functions. Docstrings on public functions and every MCP tool.
- Money is always `Decimal` / `Numeric(12,2)`, never float.
- Datetimes are timezone-aware UTC.

## Architecture rules
- Routers stay thin: parse input, call a service, return a schema.
- Business rules (totals, status transitions, upsert, reconciliation) live in `app/services/`.
- Every database query is filtered by the caller's `tenant_id`.
- Cross-tenant access returns 404, not 403.
- The MCP server only talks to the REST API through `mcp_server/api_client.py`. Never import `app.models` or open a DB session from `mcp_server/`.
- Never log or return raw API keys or secrets.
- MCP server logs go to stderr only (stdout is the MCP protocol channel).

## Commands
- `make up`, `make migrate`, `make seed`, `make run`
- `make test`, `make lint`, `make mcp-inspect`
