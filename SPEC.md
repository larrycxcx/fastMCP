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
│   │   └── reconciliation.py
│   └── services/
│       ├── orders.py       # business logic (upsert, status transitions)
│       └── reconciliation.py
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
- `tenant_id`, `actor_key_id`, `actor_role`, `action` (e.g. `order.upsert`, `order.status_change`), `entity_type`, `entity_id`, `request_id`, `before` (JSONB, nullable), `after` (JSONB, nullable), `created_at`

**ErpRecord** (simulated ERP side, used for reconciliation)
- `tenant_id`, `order_external_id`, `erp_reference`, `amount`, `currency`, `status`
- Seeded with mostly matching data plus a few deliberate mismatches.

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

- Implement role checks as a FastAPI dependency, e.g. `require_roles("admin", "operator")`.
- Forbidden actions return **403** with a clear error code.

---

## 6. REST API

Base path `/api/v1`. JSON only. Errors use one shape:

```json
{ "error": { "code": "order_not_found", "message": "Order not found", "request_id": "..." } }
```

Status codes: 200, 201 (created), 204, 400/422 (validation), 401, 403, 404, 409 (conflict / version mismatch), 429 is not required.

Every response includes an `X-Request-ID` header (accept one from the client or generate it).

### Health
- `GET /health` → `{ "status": "ok" }` (no auth)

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

---

## 8. Observability

- Structured JSON logs (one line per request): timestamp, level, request_id, tenant_id, key_id, method, path, status, duration_ms.
- The MCP server logs each tool call to stderr (stdout is reserved for the MCP protocol): tool name, arguments (with secrets removed), duration, result status.
- Audit log rows for every write (see §4).

---

## 9. Seed data

`scripts/seed.py` (idempotent: safe to run repeatedly):
- Tenants: `acme`, `globex`
- API keys per tenant: one admin, one viewer, one agent. Print the raw keys once and write them to `.env.local` (git-ignored) for local use.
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

---

## 11. Developer experience

`Makefile` targets:
- `make up` / `make down` — start/stop Postgres via Docker Compose
- `make migrate` — run Alembic migrations
- `make seed` — load demo data
- `make run` — start the API with reload on port 8000
- `make test` — run tests with coverage
- `make lint` — ruff + mypy
- `make mcp-inspect` — open the MCP Inspector against the server

README must include: what the project shows, the architecture diagram, setup steps, example `curl` calls, how to connect the MCP server to Claude Code, example prompts, design decisions and trade-offs, and security notes.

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

---

## 13. Out of scope

No frontend, no real Shopify/NetSuite connection, no user passwords or OAuth, no message queue, no deployment to cloud (Docker Compose locally is enough).
Possible later extensions: React admin page, an agent endpoint that calls the Claude API, RAG over order notes with pgvector, evals for agent answers.
