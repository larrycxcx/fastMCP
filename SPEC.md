# Order Ops — Project Specification

A multi-tenant order service built with **FastAPI + PostgreSQL**, exposed to AI agents through an **MCP server** that calls the REST API (Architecture "A").
The goal is a small but production-shaped portfolio project that demonstrates: API design, data modeling, tenant isolation and access control, idempotent integrations, reconciliation, testing, and safe tool design for coding agents.

This file is the single source of truth. Implement it phase by phase. Do not start a phase until the previous phase's acceptance criteria pass.

---

## 1. Architecture

```
Claude Code ──MCP (stdio)──▶ mcp_server ──HTTP + API key──▶ FastAPI app ──▶ PostgreSQL
                             (tool layer)                    (business logic,
                                                              validation, auth)
```

Principles:
- **All business rules and access control live in the FastAPI app.** The MCP server is a thin client. It never talks to the database directly, so an agent can never bypass authorization.
- The MCP server authenticates with a dedicated **agent API key** that has a limited role.
- Every write is **idempotent** where it can be retried (upsert by external ID).
- Every write is recorded in an **audit log**.
- Every MCP tool call is recorded in a **usage log** (§7.1), so the team can see what agents try, what fails and why.
- The API ships as one container image and runs on Kubernetes (§14); the MCP server stays on the user's machine.

---

## 2. Tech stack

| Area | Choice |
|---|---|
| Language | Python 3.12 |
| API | FastAPI, Pydantic v2, Uvicorn |
| DB | PostgreSQL 16 (Docker Compose). SQLAlchemy 2.0 (typed ORM, sync engine is fine), Alembic migrations |
| HTTP client (MCP → API) | httpx |
| MCP | `fastmcp` package (stdio transport) |
| Tests | pytest, pytest-cov, FastAPI TestClient; tests use a separate Postgres database (or a test container) |
| Quality | ruff (lint + format), mypy (strict on `app/` and `mcp_server/`) |
| Packaging | `pyproject.toml` with uv or pip; a `Makefile` for common commands |

---

## 3. Repository layout

```
order-ops/
├── SPEC.md                 # this file
├── CLAUDE.md               # conventions for the coding agent
├── README.md
├── pyproject.toml
├── Makefile
├── docker-compose.yml      # postgres (+ optional api service)
├── Dockerfile              # API image, multi-stage, non-root (§14.1)
├── .dockerignore
├── deploy/                 # kind cluster config and Kustomize manifests (§14.3)
├── .env.example
├── alembic.ini
├── migrations/
├── app/
│   ├── main.py             # FastAPI app factory, routers, middleware
│   ├── config.py           # settings via pydantic-settings
│   ├── db.py               # engine, session dependency
│   ├── models.py           # SQLAlchemy models
│   ├── schemas.py          # Pydantic request/response models
│   ├── auth.py             # API key auth, current principal, role checks
│   ├── audit.py            # audit log helper
│   ├── logging.py          # structured JSON logging + request id
│   ├── routers/
│   │   ├── tenants.py
│   │   ├── customers.py
│   │   ├── orders.py
│   │   ├── reconciliation.py
│   │   └── mcp_usage.py    # tool-call usage log (§7.1)
│   └── services/
│       ├── orders.py       # business logic (upsert, status transitions)
│       ├── reconciliation.py
│       └── mcp_usage.py
├── mcp_server/
│   ├── server.py           # FastMCP tools/resources
│   └── api_client.py       # typed httpx wrapper around the REST API
├── scripts/
│   └── seed.py             # demo tenants, users, API keys, data
└── tests/
    ├── conftest.py
    ├── test_auth.py
    ├── test_orders.py
    ├── test_tenancy.py
    ├── test_reconciliation.py
    └── test_mcp_tools.py
```

---

## 4. Domain model

All tables have `id` (UUID, server-generated), `created_at`, `updated_at` (timezone-aware UTC).

**Tenant** — a company using the service.
- `name` (unique), `slug` (unique)

**ApiKey** — authentication for humans, services and agents.
- `tenant_id` (FK), `name`, `key_prefix` (first 8 chars, shown in UI), `key_hash` (SHA-256 of the full key; never store the raw key), `role` (enum: `admin`, `operator`, `viewer`, `agent`), `is_active`, `last_used_at`
- The raw key is shown only once, at creation. Format: `oo_<prefix>_<random>`.

**Customer**
- `tenant_id` (FK), `external_id` (string, from the source system such as a store platform), `name`, `email` (optional)
- Unique: (`tenant_id`, `external_id`)

**Order**
- `tenant_id` (FK), `customer_id` (FK), `external_id` (e.g. Shopify order number), `currency` (ISO 4217, 3 letters), `total_amount` (Numeric(12,2), ≥ 0), `status` (enum: `pending`, `paid`, `fulfilled`, `cancelled`, `refunded`), `source` (e.g. `shopify`, `manual`), `erp_sync_status` (enum: `not_synced`, `synced`, `failed`), `erp_reference` (nullable), `version` (int, for optimistic locking)
- Unique: (`tenant_id`, `external_id`)

**OrderItem**
- `order_id` (FK, cascade delete), `sku`, `description`, `quantity` (>0), `unit_price` (Numeric(12,2), ≥ 0)
- Invariant: `order.total_amount == sum(quantity * unit_price)` (validated in the service layer)

**AuditLog**
- `tenant_id`, `actor_key_id`, `actor_role`, `action` (e.g. `order.upsert`, `order.status_change`), `entity_type`, `entity_id`, `request_id`, `mcp_call_id` (nullable; set when the write came from an MCP tool call, §7.1), `before` (JSONB, nullable), `after` (JSONB, nullable), `created_at`

**ErpRecord** (simulated ERP side, used for reconciliation)
- `tenant_id`, `order_external_id`, `erp_reference`, `amount`, `currency`, `status`
- Seeded with mostly matching data plus a few deliberate mismatches.

**McpToolCall** (usage log, §7.1) — one row per MCP tool call. Append-only.
- `tenant_id`, `key_id` (both taken from the caller's principal, never from the request body), `call_id` (string, unique per tenant; identifies one tool call), `request_ids` (array of strings: the `X-Request-ID` of each API request the call made, in order; empty if it failed before reaching the API), `tool`, `arguments` (JSONB, secrets redacted, at most 8 KB), `reason` (nullable, at most 500 chars), `outcome` (enum: `ok`, `rejected`, `error`), `http_status` (nullable int), `error_code` (nullable), `duration_ms` (int), `client_name` and `client_version` (nullable, from the MCP client's handshake), `created_at`
- Index: (`tenant_id`, `created_at`), (`tenant_id`, `tool`, `created_at`)
- Not itself audited: it is a log, and auditing it would double every tool call.

---

## 5. Authentication and authorization

- Clients send `Authorization: Bearer <api_key>`.
- `auth.py` hashes the key, looks it up, rejects inactive keys (401), updates `last_used_at`, and returns a `Principal(tenant_id, key_id, role)`.
- **Tenant isolation:** every query is filtered by `principal.tenant_id`. A resource from another tenant returns **404** (not 403), so its existence is not leaked.
- Role permissions:

| Action | admin | operator | viewer | agent |
|---|---|---|---|---|
| Read customers/orders | ✅ | ✅ | ✅ | ✅ |
| Upsert customers/orders | ✅ | ✅ | ❌ | ✅ |
| Change order status | ✅ | ✅ | ❌ | ✅ (except `refunded`) |
| Cancel / refund order | ✅ | ✅ | ❌ | ❌ |
| Run reconciliation report | ✅ | ✅ | ✅ | ✅ |
| Manage API keys | ✅ | ❌ | ❌ | ❌ |
| Record MCP tool calls | ❌ | ❌ | ❌ | ✅ |
| Read MCP usage log | ✅ | ❌ | ❌ | ❌ |

- Implement role checks as a FastAPI dependency, e.g. `require_roles("admin", "operator")`.
- Forbidden actions return **403** with a clear error code.

---

## 6. REST API

Base path `/api/v1`. JSON only. Errors use one shape:

```json
{ "error": { "code": "order_not_found", "message": "Order not found", "request_id": "..." } }
```

Status codes: 200, 201 (created), 204, 400/422 (validation), 401, 403, 404, 409 (conflict / version mismatch), 429 is not required.

Every response includes an `X-Request-ID` header (accept one from the client or generate it). A request ID identifies exactly one HTTP request.

An optional `X-MCP-Call-ID` request header names the MCP tool call a request belongs to (§7.1). It is accepted only if it matches the same pattern as request IDs, otherwise ignored. It is a correlation label, not a credential: it is added to the request log line and to any audit rows the request writes (`mcp_call_id`), and changes nothing else.

### Health
- `GET /health` → `{ "status": "ok" }` (no auth). Liveness: does not touch the database.
- `GET /health/ready` → `{ "status": "ready" }`, or 503 `database_unavailable` (no auth). Readiness: runs `SELECT 1` (§14.2).

### API keys (admin only)
- `POST /api-keys` → create key; returns the raw key once
- `GET /api-keys` → list keys (prefix, role, active, last used; never the hash)
- `DELETE /api-keys/{id}` → deactivate

### Customers
- `PUT /customers/by-external-id/{external_id}` → **upsert** by external ID; 201 if created, 200 if updated
- `GET /customers` → list with pagination (`limit` default 50, max 200; `cursor` or `offset`)
- `GET /customers/{id}`

### Orders
- `PUT /orders/by-external-id/{external_id}` → **idempotent upsert**. Body includes `customer_external_id`, `currency`, `items[]`, optional `status`. The server computes `total_amount` from items. Calling it twice with the same body produces the same single order. Returns 201 on create, 200 on update.
- `GET /orders` → list with filters: `status`, `customer_external_id`, `erp_sync_status`, `created_from`, `created_to`; pagination as above; sorted by `created_at desc`
- `GET /orders/{id}` → order with items
- `GET /orders/by-external-id/{external_id}`
- `POST /orders/{id}/status` → body `{ "status": "...", "expected_version": n }`. Enforces the transition rules below and optimistic locking (409 if `expected_version` does not match).

Allowed status transitions:
```
pending   → paid | cancelled
paid      → fulfilled | refunded | cancelled
fulfilled → refunded
cancelled → (none)
refunded  → (none)
```
Invalid transitions return 409 with code `invalid_status_transition`.

### Reconciliation
- `GET /reconciliation/erp` → compares paid/fulfilled orders with `ErpRecord` rows for the tenant and returns:

```json
{
  "checked": 120,
  "matched": 115,
  "mismatches": [
    { "type": "missing_in_erp", "order_external_id": "SHOP-1042", "app_amount": "80.50" },
    { "type": "amount_mismatch", "order_external_id": "SHOP-1007", "app_amount": "120.00", "erp_amount": "112.00" },
    { "type": "status_mismatch", "order_external_id": "SHOP-1011", "app_status": "refunded", "erp_status": "paid" },
    { "type": "missing_in_app", "erp_reference": "INV-9921", "erp_amount": "45.00" }
  ]
}
```

- Comparison uses `Decimal`, never floats.
- `POST /orders/{id}/mark-erp-synced` (admin/operator/agent) → sets `erp_sync_status=synced` and `erp_reference`; idempotent.

### MCP usage log (§7.1)
- `POST /mcp/tool-calls` (agent only) → record one tool call; 201. Tenant and key come from the principal. Idempotent on `call_id`: a repeat returns 200 and changes nothing. `arguments` larger than 8 KB is replaced by `{"_truncated": true, "_size": n}`; `reason` is cut to 500 chars.
- `GET /mcp/tool-calls` (admin only) → list, newest first, cursor pagination as above. Filters: `tool`, `outcome`, `error_code`, `key_id`, `exclude_key_id`, `client_name`, `call_id`, `request_id` (rows whose `request_ids` contain it), `created_from`, `created_to`. `key_id` and `exclude_key_id` may be repeated.
- `GET /mcp/tool-calls/summary` (admin only) → counts per `tool` and `outcome`, plus the top error codes, for `created_from`/`created_to` (default: last 7 days). Accepts the `key_id`, `exclude_key_id` and `client_name` filters, e.g. to leave debug traffic out (§7.1):

```json
{
  "from": "2026-12-01T00:00:00Z", "to": "2026-12-08T00:00:00Z", "total": 412,
  "by_tool": [ { "tool": "change_order_status", "ok": 51, "rejected": 9, "error": 0 } ],
  "top_errors": [ { "error_code": "insufficient_role", "tool": "change_order_status", "count": 6 } ]
}
```

OpenAPI docs must be available at `/docs` with clear summaries and examples on each endpoint.

---

## 7. MCP server

`mcp_server/server.py` uses `fastmcp` with stdio transport. It reads `ORDER_OPS_API_URL` and `ORDER_OPS_API_KEY` (an **agent** role key) from environment variables. It never reads the database directly.

`mcp_server/api_client.py` is a small typed wrapper around httpx with:
- timeouts (connect 5s, read 15s)
- retries with exponential backoff for network errors and 5xx only (max 3); never retry 4xx
- conversion of API errors into short, readable messages for the agent (include the error code and request ID)

### Tools

Each tool has a clear docstring (it is what the agent reads), typed parameters, and returns compact JSON-serializable data. Lists are capped (default 20, max 100) and say when results were truncated.

| Tool | Calls | Notes |
|---|---|---|
| `list_orders(status=None, customer_external_id=None, erp_sync_status=None, limit=20)` | `GET /orders` | read-only |
| `get_order(external_id)` | `GET /orders/by-external-id/{id}` | read-only; includes items |
| `find_unsynced_orders(limit=20)` | `GET /orders?erp_sync_status=not_synced&status=paid` | read-only |
| `reconcile_with_erp()` | `GET /reconciliation/erp` | read-only; returns summary + first 20 mismatches |
| `upsert_order(external_id, customer_external_id, currency, items)` | `PUT /orders/by-external-id/{id}` | idempotent write |
| `change_order_status(external_id, new_status, confirm=False)` | look up order, then `POST /orders/{id}/status` with its version | **Two-step safety:** with `confirm=False` it only returns a preview ("pending → paid for SHOP-1001, total 120.00 CAD") and does not write. The agent must call again with `confirm=True` after the user agrees. |
| `mark_erp_synced(external_id, erp_reference)` | `POST /orders/{id}/mark-erp-synced` | idempotent write |

Refunds and cancellations are **not exposed** as tools, and the agent API key cannot perform them anyway (defense in depth).

### Resources
- `orderops://schema` → short text description of entities, fields and status transitions
- `orderops://status-rules` → the allowed transitions table

### Prompt (optional)
- `investigate_order(external_id)` → a prompt template that guides the agent: fetch the order, check sync status, run reconciliation for that order, summarize root cause and a proposed fix.

### Security notes (document in README)
- The agent key has the `agent` role: least privilege.
- Tool outputs are data, not instructions. Free-text fields (e.g. item descriptions) are returned as data; the server does not interpret them.
- Secrets come from environment variables and are never returned in tool output or logs.

### 7.1 Usage log

Goal: let the team see how agents use the tools — which operations people try (possible future features), why calls fail, and which forbidden actions are attempted (refunds, cross-tenant IDs, invalid transitions).

**What the MCP server can and cannot see.** The server receives only tool calls (name and arguments) chosen by the model. It never sees the user's prompt or the conversation, and must not try to obtain them. The raw prompts stay in the client (e.g. Claude Code's session transcripts). As the closest substitute, every tool takes an optional `reason` parameter:

> `reason`: one short sentence restating what the user asked for, in their terms. Do not include secrets.

`reason` is written by the model, so it is untrusted data: stored and shown as text, never interpreted. A missing `reason` is fine.

**Recording.**
- A middleware in `mcp_server` (next to the existing stderr logging) records every tool call, including previews (`confirm=false`) and failed calls.
- **Call ID vs request ID.** One tool call can make one or more API requests (e.g. `change_order_status` reads the order, then posts the status change), so the two IDs are kept separate:
  - `call_id` (UUID, generated per tool call) identifies the tool call and carries its `reason`. The API client sends it as `X-MCP-Call-ID` on every request of that call.
  - Each request keeps its own unique `X-Request-ID`. The API client collects the response's `X-Request-ID` of every request (including retries) into the row's `request_ids`.
  - Links both ways: from a usage row to its requests (`request_ids`) and audit rows (`audit_logs.mcp_call_id`); from an audit row or request log line back to the tool call and its `reason` (`mcp_call_id`).
- Outcome: `ok` if the tool returned a result; `rejected` for a 4xx from the API or invalid tool input; `error` for 5xx, network failure or an unexpected exception. `http_status` and `error_code` come from the API error when there is one.
- `arguments` are passed through the same `redact()` used for stderr logs before they leave the process.
- The record is sent with `POST /mcp/tool-calls` **after** the tool result is produced, in the background: it must never change a tool's result, raise into the tool, or delay the response. Timeout 2 s, no retries. A failure to record is logged to stderr (`usage_log_failed`) and otherwise ignored.
- `client_name` / `client_version` come from the MCP `initialize` handshake when available. They are self-reported by the client, so they are fine for statistics but never for security decisions.
- `ORDER_OPS_MCP_USAGE_LOG` (default `true`) turns recording off on the MCP side.

**Retention.** Rows are kept indefinitely; there is no pruning. (Revisit if the table grows large or a privacy policy requires a limit.)

**Debug traffic vs real use.** Debugging sessions (MCP Inspector, manual tests) use a separate agent key, `agent-debug`, created by the seed for each tenant. It has the same `agent` role, so debugging sees exactly what a real agent sees, but its `key_id` is authenticated, so debug calls can be told apart reliably in request logs, audit rows and the usage log, and left out of statistics with `exclude_key_id`. `client_name` is a secondary, unauthenticated hint (e.g. Inspector vs Claude Code).

**Reading.** Admins use `GET /mcp/tool-calls` and `/summary` (§6), including the `call_id`, `request_id`, `client_name` and key filters. Example questions it answers: "what did agents try most last week", "which calls were rejected with `insufficient_role`", "which tool call, and with what reason, wrote this audit row".

---

## 8. Observability

- Structured JSON logs (one line per request): timestamp, level, request_id, tenant_id, key_id, method, path, status, duration_ms.
- The MCP server logs each tool call to stderr (stdout is reserved for the MCP protocol): tool name, arguments (with secrets removed), duration, result status.
- Audit log rows for every write (see §4).
- MCP usage log rows for every tool call (see §7.1). Request log lines and audit rows carry `mcp_call_id` when the request came from a tool call.

---

## 9. Seed data

`scripts/seed.py` (idempotent: safe to run repeatedly):
- Tenants: `acme`, `globex`
- API keys per tenant: one admin, one viewer, one agent, and a second agent key named `agent-debug` for debugging (§7.1). Print the raw keys once and write them to `.env.local` (git-ignored) for local use. `ORDER_OPS_API_KEY` is acme's agent key (used by Claude Code); `ORDER_OPS_DEBUG_API_KEY` is acme's `agent-debug` key.
- ~10 customers and ~50 orders per tenant with mixed statuses and sync states
- ERP records that match most orders, plus deliberate mismatches: 2 missing in ERP, 2 amount mismatches, 1 status mismatch, 1 missing in app

---

## 10. Testing requirements

Coverage target: **≥ 85%** on `app/` and `mcp_server/`.

Must-have tests:
- **Auth:** missing/invalid/inactive key → 401; viewer write → 403; agent refund → 403.
- **Tenancy:** a tenant cannot read or modify another tenant's order (returns 404), including via list filters.
- **Idempotency:** calling order upsert twice with the same body yields one order, the same total, and a 201 then 200.
- **Totals:** total is computed from items with `Decimal`; negative or zero quantities are rejected (422).
- **Status rules:** every allowed transition succeeds; every disallowed one returns 409; stale `expected_version` returns 409.
- **Reconciliation:** the seeded mismatch types are all detected exactly.
- **Audit:** writes create audit rows with before/after.
- **MCP tools:** test tools against the real FastAPI app (e.g. httpx `ASGITransport` or a running test server). Cover: list truncation, `change_order_status` preview vs confirm, error messages on 403/404/409, no retry on 4xx, retry on 5xx.
- **Usage log:**
  - a successful call, a preview, a 403, a 404 and a 5xx each produce one row with the right `outcome`, `http_status` and `error_code`;
  - a confirmed `change_order_status` row lists two distinct `request_ids` (read, then write), and its `call_id` equals the `mcp_call_id` of the audit row it wrote; a retried request appears once per attempt;
  - an invalid `X-MCP-Call-ID` is ignored; requests without it leave `mcp_call_id` null;
  - secrets in arguments are redacted; oversized `arguments` and `reason` are truncated;
  - recording failure (API down or 500) does not change the tool result;
  - repeat `POST` with the same `call_id` → one row;
  - only the agent role can record, only admin can read (403 otherwise), and tenants only see their own rows (cross-tenant `key_id` filter returns nothing);
  - the `call_id`, `request_id`, `client_name`, `key_id` and `exclude_key_id` filters find the right rows, in the list and in the summary;
  - the seed creates an `agent-debug` key per tenant with the `agent` role and writes `ORDER_OPS_DEBUG_API_KEY`;
  - the summary counts are exact for seeded rows.
- **Deployment (Phase 8):**
  - `/health/ready` returns 200 with the database up and 503 `database_unavailable` (no details) when the session cannot connect; `/health` stays 200 in both cases;
  - `scripts.seed --no-env-file` prints the keys and writes no file;
  - `kubectl kustomize deploy/k8s/overlays/kind` renders without errors (run in CI, no cluster needed);
  - a CI job creates a kind cluster, builds and loads the image, runs `make kind-deploy` and `make kind-seed`, then checks `/health/ready` and one authenticated request through the Gateway. It runs separately from the unit-test job.

---

## 11. Developer experience

`Makefile` targets:
- `make up` / `make down` — start/stop Postgres via Docker Compose
- `make migrate` — run Alembic migrations
- `make seed` — load demo data
- `make run` — start the API with reload on port 8000
- `make test` — run tests with coverage
- `make lint` — ruff + mypy
- `make mcp-docs` — regenerate `docs/mcp-tools.md` from the server's `tools/list`, `resources/list` and `prompts/list` (committed; a test fails when it is stale, so tool description changes show up in review)
- `make mcp-inspect` — open the MCP Inspector against the server, using `ORDER_OPS_DEBUG_API_KEY` from `.env.local` as the server's `ORDER_OPS_API_KEY` (fails with a clear message if it is missing)
- `make image` — build the API image for the local architecture, tagged with the git SHA
- `make image-multiarch` — build for `linux/amd64` and `linux/arm64` with buildx; push only if `REGISTRY` is set
- `make kind-up` / `make kind-down` — create or delete the kind cluster (with Envoy Gateway)
- `make kind-secret` — create the git-ignored dev Secret file with random passwords if it is missing
- `make kind-deploy` — build the image, load it into kind, apply the kind overlay, run the migrate Job, wait for the rollout
- `make kind-seed` — run the seed Job and print its logs (the raw keys)

README must include: what the project shows, the architecture diagram, setup steps, example `curl` calls, how to connect the MCP server to Claude Code, example prompts, design decisions and trade-offs, security notes, and (from Phase 8) running on kind: requirements, the make targets, where the keys come from, pointing the MCP server at the cluster, and troubleshooting with `kubectl get pods`, `kubectl logs` and `kubectl describe`.

Connecting to Claude Code (document this in README):
```bash
claude mcp add order-ops \
  --env ORDER_OPS_API_URL=http://localhost:8000/api/v1 \
  --env ORDER_OPS_API_KEY=<agent key from .env.local> \
  -- python -m mcp_server.server
```
(Check `claude mcp add --help` for the exact flag syntax of the installed version.)

Example prompts to verify end to end:
- "List paid orders for acme that are not synced to the ERP."
- "Reconcile acme's orders with the ERP and explain each mismatch."
- "Mark order SHOP-1001 as fulfilled." (should preview first and wait for confirmation)
- "Refund SHOP-1001." (should explain it is not permitted for the agent)

---

## 12. Implementation phases

Work in order. After each phase: run `make lint` and `make test`, fix everything, then summarize what changed and what is next. Commit after each phase with a clear message.

**Phase 1 — Skeleton**
pyproject, Makefile, docker-compose, config, DB session, health endpoint, logging with request ID, error format, CI-ready test setup.
*Accept:* `make up && make run` serves `/health`; `make test` passes; `make lint` is clean.

**Phase 2 — Data model + migrations + auth**
Models, Alembic migration, API key hashing, `Principal`, role dependency, API key endpoints, seed script (tenants + keys only).
*Accept:* auth tests pass; raw keys never stored or logged.

**Phase 3 — Customers and orders**
Upsert endpoints, list/get with filters and pagination, totals computation, status transitions with optimistic locking, audit log, full seed data.
*Accept:* idempotency, tenancy, status-rule and audit tests pass; `/docs` shows examples.

**Phase 4 — Reconciliation**
ERP records, reconciliation service and endpoint, mark-synced endpoint.
*Accept:* all seeded mismatch types detected by tests.

**Phase 5 — MCP server**
API client with timeouts/retries, tools, resources, optional prompt, stderr logging.
*Accept:* MCP tool tests pass; MCP Inspector lists all tools; the four example prompts work in Claude Code.

**Phase 6 — Polish**
README with diagram, design decisions, security notes; coverage ≥ 85%; final cleanup.

**Phase 7 — MCP usage log**
`McpToolCall` model, migration (new table plus `audit_logs.mcp_call_id`), `X-MCP-Call-ID` handling in the API, `POST`/`GET`/summary endpoints, optional `reason` on every tool, recording middleware that sends `call_id` and collects `request_ids`, `agent-debug` seed key and `make mcp-inspect` using it, README section (what is recorded, what is not, debug vs real traffic, privacy).
*Accept:* usage-log tests (§10) pass; coverage stays ≥ 85%; with the API running, a preview, a confirmed change and a refund attempt in the MCP Inspector produce three rows visible via `GET /mcp/tool-calls`; the confirmed change's row lists two request IDs and its `call_id` matches its audit row's `mcp_call_id`; those rows carry the `agent-debug` key, while calls from Claude Code carry the regular agent key, and `exclude_key_id` leaves the debug rows out of the summary.

**Phase 8 — Container image and local Kubernetes (kind)**
`/health/ready`, `seed --no-env-file`, `Dockerfile` and `.dockerignore`, `deploy/kind/cluster.yaml`, Kustomize `base` and `overlays/kind`, make targets (§11), CI render check and kind smoke job, README section, and a short addition to `docs/architecture.md` and `docs/design-decisions.md` (Job vs initContainer, probes, secrets). Build in this order, checking each step before the next: image runs with `docker run` against the Compose database → cluster with Envoy Gateway → Postgres → migrate Job → API → seed → MCP server against the cluster.
*Accept:* `make lint` and `make test` pass; the image builds for amd64 and arm64 and runs as non-root; from a clean machine with Docker, kind and kubectl, `make kind-up kind-secret kind-deploy kind-seed` ends with both API pods ready and `curl http://localhost:8088/health/ready` returning 200; an authenticated `curl` lists acme's orders; deleting one API pod causes no failed requests to `/health` during the restart; deleting the Postgres pod keeps the data (PVC); the MCP server pointed at the cluster passes the four example prompts; `make kind-down` removes everything; the CI kind job is green.

**Phase 9 — Oracle Cloud (outline; refine the spec before starting)**
`overlays/oracle` as described in §14.5: registry image, block storage, host name with TLS, rate limits, out-of-band Secrets, `pg_dump` backups, no seed.
*Accept:* to be written when the phase is specified.

---

## 13. Out of scope

No frontend, no real Shopify/NetSuite connection, no user passwords or OAuth, no message queue. No cloud deployment before Phase 9 (Phase 8 is a local kind cluster). No Helm chart, service mesh, PostgreSQL operator or high-availability database, and no deployment of the MCP server itself (it stays a local stdio process; a remote MCP transport is a later extension). No capture of users' prompts or conversations (the MCP server cannot see them; see §7.1), and no analytics dashboard for the usage log.
Possible later extensions: React admin page, an agent endpoint that calls the Claude API, RAG over order notes with pgvector, evals for agent answers.

---

## 14. Container image and Kubernetes deployment

Goal: run the API and PostgreSQL in a local [kind](https://kind.sigs.k8s.io/) cluster (Phase 8), with manifests written so that moving to Oracle Cloud later (Phase 9) only needs a new overlay. The MCP server is **not** deployed: it is a stdio process started by the MCP client on the user's machine, and it reaches the cluster's API over HTTP like any other client.

```
Host (Windows)                          kind cluster, namespace order-ops
──────────────                          ─────────────────────────────────
Claude Code + mcp_server (stdio) ─┐
curl / browser ───────────────────┴─▶ localhost:8088 ─▶ Gateway + HTTPRoute (Envoy Gateway)
                                                          └─▶ Service api ─▶ Deployment api (2 pods)
                                                                                 └─▶ Service postgres ─▶ StatefulSet postgres + PVC
                                        Job migrate (alembic upgrade head) ─▶ postgres
                                        Job seed (kind only)               ─▶ postgres
```

### 14.1 Image

- `Dockerfile` at the repository root, multi-stage:
  - build stage: `python:3.12-slim` with uv; `uv sync --frozen --no-dev` into a virtualenv;
  - runtime stage: `python:3.12-slim`, copies the virtualenv plus `app/`, `migrations/`, `alembic.ini` and `scripts/`. Not included: `tests/`, `mcp_server/`, `docs/`, `.git`, any `.env*` file (enforced by `.dockerignore`).
- Runs as a non-root user (fixed UID, e.g. 10001). No secrets or database URL baked into the image.
- Default command: `uvicorn app.main:app --host 0.0.0.0 --port 8000`, one process per container; scale with replicas, not workers. Uvicorn handles `SIGTERM` for graceful shutdown.
- The same image runs the API, the migrate Job (`alembic upgrade head`) and the seed Job (`python -m scripts.seed --no-env-file`), so a release is one image tag.
- **Multi-architecture:** the image must build for `linux/amd64` and `linux/arm64` (Oracle Cloud's free tier uses Arm). `make image` builds for the local architecture; `make image-multiarch` uses `docker buildx` for both and pushes only when `REGISTRY` is set.
- Tags: the short git SHA (plus `latest` locally only). Manifests never reference `latest`.

### 14.2 Application changes

- **Readiness endpoint:** `GET /health/ready` (also under `/api/v1`, no auth) runs `SELECT 1` through the normal session dependency. 200 `{ "status": "ready" }` when the database answers; 503 with error code `database_unavailable` when it does not, without exception details. `GET /health` stays a liveness check that does not touch the database.
- **Seed without a file:** `scripts.seed` accepts `--no-env-file`, which skips writing `.env.local` (the container filesystem is read-only). Raw keys are still printed once, to stdout, so in kind they appear in the seed Job's logs.
- Nothing else in the app changes: configuration already comes from `ORDER_OPS_*` environment variables, and logs already go to stderr as JSON.

### 14.3 Manifests

Plain YAML with Kustomize (built into `kubectl`, `kubectl apply -k`). No Helm chart.

```
deploy/
├── kind/
│   └── cluster.yaml          # one node, node port 30080 → host 8088
└── k8s/
    ├── base/                 # environment-neutral
    │   ├── kustomization.yaml
    │   ├── namespace.yaml    # order-ops
    │   ├── postgres.yaml     # StatefulSet, headless Service, volumeClaimTemplate
    │   ├── api.yaml          # Deployment, Service (ClusterIP)
    │   ├── gateway.yaml      # GatewayClass, Gateway, HTTPRoute (path-based: / → api)
    │   ├── migrate-job.yaml
    │   └── configmap.yaml    # ORDER_OPS_LOG_LEVEL, ORDER_OPS_API_PREFIX
    └── overlays/
        ├── kind/             # local image tag, seed Job, generated dev Secret, small PVC
        └── oracle/           # Phase 9
```

Rules for `base/` (so overlays only change environment details):
- **No environment-specific values:** no image registry, storage class, host name, TLS or replica count beyond a default.
- **Secrets are not committed.** The kind overlay generates a dev Secret with Kustomize's `secretGenerator` from a git-ignored `deploy/k8s/overlays/kind/secret.env`, created by `make kind-secret` with random passwords if missing. The Secret holds `POSTGRES_PASSWORD` and `ORDER_OPS_DATABASE_URL`.
- **API Deployment:**
  - 2 replicas;
  - `readinessProbe` on `/health/ready`, `livenessProbe` on `/health`;
  - resources: requests 100m CPU / 128Mi, limits 500m CPU / 256Mi;
  - `securityContext`: `runAsNonRoot`, `readOnlyRootFilesystem`, `allowPrivilegeEscalation: false`, all capabilities dropped;
  - rolling update with `maxUnavailable: 0`.
- **PostgreSQL:**
  - `postgres:16` StatefulSet, 1 replica, data on a PVC (1Gi in kind);
  - readiness `pg_isready`;
  - reachable only inside the cluster: no route, no NodePort.
- **Migrations run as a Job, not an initContainer.** One run per release, not one per pod, so replicas never race on the schema. `make kind-deploy` applies the manifests, waits for Postgres, runs the migrate Job to completion, then waits for the API rollout. A failed migration stops the deploy, and the old pods keep serving.
- **Seed Job** exists only in the kind overlay and is started on demand (`make kind-seed`). It must never be part of a cloud overlay.

### 14.4 Local cluster (kind)

- **Requirements:** Docker, `kind`, `kubectl`. On Windows: `winget install Kubernetes.kind`; kubectl ships with Docker Desktop.
- **Traffic entry: Gateway API with Envoy Gateway**, not the Ingress API. ingress-nginx was retired by the Kubernetes project in March 2026 (no more releases or security fixes), and Gateway API is the recommended replacement. `make kind-up` installs a pinned Envoy Gateway release (`install.yaml`, which includes the Gateway API CRDs) with server-side apply.
  - `base/` holds a `GatewayClass` (`controllerName: gateway.envoyproxy.io/gatewayclass-controller`), a `Gateway` with one HTTP listener on port 80, and an `HTTPRoute` sending `/` to the `api` Service.
  - kind has no load balancer, so the kind overlay adds an `EnvoyProxy` resource (referenced from the Gateway's `infrastructure.parametersRef`) that makes the Envoy Service a `NodePort` pinned to 30080 through `envoyService.patch`; `deploy/kind/cluster.yaml` maps node port 30080 to host port `KIND_HTTP_PORT`. Cloud overlays leave the default `LoadBalancer` type.
- **Address:** the API is served at `http://localhost:8088/api/v1`. Port 8088, because 8000 is `make run`, 80 is often taken on Windows, and 8080 is the default of many local Java services (Tomcat, GeoServer). The port is configurable as `KIND_HTTP_PORT`, applied when the cluster is created. The address is path-based on `localhost`, not a `*.localhost` host name, which Windows does not resolve for non-browser clients such as the MCP server.
- **Pointing the MCP server at the cluster:** set `ORDER_OPS_API_URL=http://localhost:8088/api/v1` and an agent key from the seed Job's logs. The README shows how.
- **Room for more apps:** other apps (e.g. a separate static web game) can later be added to the same cluster in their own namespace with their own `HTTPRoute`s on the same Gateway. That work belongs to those projects, not this repository.

### 14.5 Oracle Cloud (Phase 9, outline only)

To be refined before Phase 9 starts, because the free tier has changed recently (see the README notes at that time). Expected differences, all in `overlays/oracle/`:
- **Image:** pulled from a registry (OCIR or GHCR) with an `imagePullSecret`; multi-arch image required.
- **Storage:** the OCI block-volume storage class.
- **Gateway:** a host name and an HTTPS listener with TLS from cert-manager and Let's Encrypt; rate limiting with Envoy Gateway's `BackendTrafficPolicy`; the Envoy Service as a `LoadBalancer` (OCI load balancer). `/docs` is reachable only if explicitly enabled.
- **Secrets:** created out of band (`kubectl create secret` or OCI Vault), never from a file in the repository.
- **Backups:** a `CronJob` running `pg_dump` to object storage.
- **No seed Job.**
- **Cluster:** OKE, or k3s on a single Arm VM if OKE is not available on the free tier. Decide in Phase 9.
