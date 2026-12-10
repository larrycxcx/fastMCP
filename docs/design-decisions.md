# Design decisions

The main choices behind Order Ops, each with the alternative that was considered and what the
choice costs. The diagrams are in [architecture.md](architecture.md); the full specification is
[SPEC.md](../SPEC.md).

Contents:

- **Agents and MCP:** [1](#1-the-mcp-server-calls-the-rest-api-never-the-database) ·
  [2](#2-least-privilege-agent-key-and-defense-in-depth) ·
  [3](#3-two-step-confirmation-for-status-changes) ·
  [4](#4-tool-output-is-compact-capped-and-treated-as-data) ·
  [5](#5-retry-network-errors-and-5xx-never-4xx)
- **Usage log:** [6](#6-a-reason-parameter-instead-of-capturing-prompts) ·
  [7](#7-call-id-and-request-id-are-separate) ·
  [8](#8-recording-never-affects-the-tool-call) ·
  [9](#9-a-separate-debug-key-not-the-client-name)
- **API and data:** [10](#10-cross-tenant-access-returns-404) ·
  [11](#11-api-keys-hashed-with-sha-256) ·
  [12](#12-idempotent-upserts-by-external-id) ·
  [13](#13-optimistic-locking-for-status-changes) ·
  [14](#14-money-is-decimal-and-totals-are-computed-by-the-server) ·
  [15](#15-enums-as-strings-with-check-constraints) ·
  [16](#16-cursor-pagination)
- **Engineering:** [17](#17-tests-run-against-real-postgresql) ·
  [18](#18-the-mcp-tool-list-is-a-checked-contract) ·
  [19](#19-synchronous-sqlalchemy)
- **Deployment:** [20](#20-migrations-run-as-a-job-not-an-initcontainer) ·
  [21](#21-separate-liveness-and-readiness-probes) ·
  [22](#22-secrets-stay-out-of-the-image-and-the-repository) ·
  [23](#23-gateway-api-with-envoy-gateway-not-ingress-nginx) ·
  [24](#24-one-shared-cluster-the-project-owns-only-its-namespace)
- [What would change at larger scale](#what-would-change-at-larger-scale)

---

## Agents and MCP

### 1. The MCP server calls the REST API, never the database

**Decision.** `mcp_server/` is an HTTP client of the API. It never imports `app.models` or opens a
database session.

**Why.** Authorization, validation, tenant filtering and auditing then exist in exactly one
place. An agent cannot do anything a normal API client with the same key could not do, and a bug
in a tool cannot skip a business rule.

**Alternative.** Tools that query the database directly are faster to write and save a network
hop, but every rule would have to be repeated (or forgotten) in the tool layer.

**Cost.** One extra hop, and the API must be running for the tools to work.

### 2. Least-privilege agent key and defense in depth

**Decision.** The MCP server uses a key with the `agent` role. It can read, upsert orders, change
status and mark orders synced. It cannot cancel, refund, manage keys or read the usage log.
Refunds and cancellations are also not offered as tools.

**Why.** Two independent layers: the tool list decides what the model is *offered*, the API role
decides what is *allowed*. If a client is misconfigured, or the model is tricked by text inside
the data, the API still returns 403.

**Cost.** Some legitimate requests ("refund this order") need a human with an operator key. That
is intended.

### 3. Two-step confirmation for status changes

**Decision.** `change_order_status` with `confirm=false` returns a preview
("paid → fulfilled for SHOP-1001, total 120.00 CAD") and writes nothing. Only a second call with
`confirm=true` writes.

**Why.** Status changes have real effects (fulfilment, ERP sync) and are hard to undo. The preview
makes the model show the user exactly what will happen first. It does not depend on the client
having its own approval prompt.

**Alternative.** Rely on the MCP client's tool approval dialog. That differs between clients, can
be turned off, and shows raw arguments instead of a readable summary.

**Cost.** One more round trip per status change. Upserts and `mark_erp_synced` have no preview
because they are idempotent and low risk.

### 4. Tool output is compact, capped and treated as data

**Decision.** Tools return small JSON objects, not full API responses. Lists default to 20 items,
are capped at 100, and say when they were truncated. Free-text fields are returned as data and
never interpreted.

**Why.** Everything a tool returns goes into the model's context window. Large outputs cost
tokens and attention, and silently truncated lists lead to wrong answers. Text such as item
descriptions comes from outside systems and may contain instructions (prompt injection), so the
server documents it as data.

### 5. Retry network errors and 5xx, never 4xx

**Decision.** The API client retries network errors and 5xx up to 3 times with exponential
backoff (0.5 s, 1 s, 2 s). A 4xx is never retried; it becomes a short message with the error code
and request ID so the model can explain it.

**Why.** A 4xx means the request itself is wrong and will fail the same way again. A 5xx or a
network error may be temporary.

**Is a retried write safe?** Upserts and `mark_erp_synced` are idempotent. A status change carries
`expected_version`, so if the first attempt was committed but its response was lost, the retry
gets 409 `version_conflict` instead of applying the change twice. The model then sees an error
for a change that did happen; re-reading the order shows the true state.

---

## Usage log

### 6. A `reason` parameter instead of capturing prompts

**Context.** The team wants to know what users try to do through agents: popular requests,
missing features, failed and forbidden attempts.

**Decision.** The MCP server never sees the user's prompt or the conversation, and does not try to
obtain them. Every tool instead takes an optional `reason`: one sentence, written by the model,
restating what the user asked for.

**Why.** MCP only delivers tool calls to the server. Capturing prompts would need client-side
collection, raises privacy questions, and is out of the server's control. `reason` gives most of
the value: intent in the user's terms, next to the exact tool call.

**Rules.** `reason` is model-written, so it is untrusted: stored and shown as text, never
interpreted. It is optional and never rejected for being long; the API cuts it to 500
characters.

### 7. Call ID and request ID are separate

**Decision.** A `call_id` identifies one tool call and carries its `reason`. Each HTTP request
keeps its own `request_id`. The usage row lists all request IDs of the call (retries included);
audit rows and request logs carry the call ID.

**Why.** One tool call can make several requests: `change_order_status` reads the order and then
posts the change, and retries add more. A single shared ID would make request logs ambiguous;
separate IDs link both ways without losing detail.

### 8. Recording never affects the tool call

**Decision.** The usage record is sent after the tool result is produced, as a background task:
2 s timeout, no retries, failures only logged to stderr (`usage_log_failed`). On shutdown, pending
records get up to 3 s to finish. Recording is idempotent on `call_id`.

**Why.** Observability must not reduce availability. If the usage endpoint is slow or down,
agents keep working and only the log has a gap.

**Cost.** Records can be lost, for example when the process is killed. For usage statistics that
is acceptable; for compliance the audit log, written in the same transaction as the change, is the
source of truth.

### 9. A separate debug key, not the client name

**Decision.** Debugging (MCP Inspector, manual tests) uses a second agent key, `agent-debug`, per
tenant. Statistics leave it out with `exclude_key_id`.

**Why.** It has the same role, so debugging sees exactly what a real agent sees. Its key ID is
authenticated, so debug traffic can be separated reliably. The `client_name` from the MCP
handshake is self-reported by the client, so it is only a secondary hint and is never used for
security decisions.

---

## API and data

### 10. Cross-tenant access returns 404

**Decision.** Every query is filtered by the caller's tenant. An order that belongs to another
tenant returns 404, exactly like one that does not exist.

**Why.** A 403 would confirm that the ID exists elsewhere, so a key could probe other tenants'
data. Filtering in the query (rather than checking after loading) also means a forgotten check
cannot leak data.

### 11. API keys hashed with SHA-256

**Decision.** Keys look like `oo_<prefix>_<random>`. Only the SHA-256 hash and an 8-character
prefix are stored; the raw key is shown once at creation.

**Why SHA-256 and not bcrypt or argon2.** Slow hashes protect low-entropy secrets such as
passwords from brute force. API keys are long random strings, so a fast hash is enough. It also
lets the server find a key by its hash in one indexed lookup on every request.

### 12. Idempotent upserts by external ID

**Decision.** `PUT /orders/by-external-id/{id}` creates (201) or updates (200). A repeat with the
same body writes nothing: no version bump, no audit row. Two concurrent creates of the same ID
cannot both succeed; the loser gets 409 `concurrent_write` and can retry.

**Why.** Source systems such as store webhooks deliver the same event more than once. Clients
should be able to retry blindly without creating duplicates or noise in the audit log.

**Rule.** Items, currency and customer can change only while the order is `pending`; later edits
return 409 `order_not_editable`.

### 13. Optimistic locking for status changes

**Decision.** Orders have a `version`. A status change must send `expected_version`; if it no
longer matches, the API returns 409 `version_conflict`.

**Why.** Two writers (a person and an agent, or two agents) may act on the same order. Without a
version, the second write would silently overwrite the first. Optimistic locking needs no
database locks held across requests, which suits a stateless HTTP API.

### 14. Money is Decimal and totals are computed by the server

**Decision.** Amounts are `Numeric(12,2)` in the database and `Decimal` in Python, never float. A
client cannot send a total; the server computes it from the items.

**Why.** Floats cannot represent most cent values exactly. A client-supplied total can disagree
with its items, which is exactly the kind of mismatch reconciliation exists to catch.

### 15. Enums as strings with CHECK constraints

**Decision.** Status columns are strings with named CHECK constraints, not native PostgreSQL
enum types.

**Why.** Adding a value is a simple constraint change in a migration, instead of `ALTER TYPE`,
which has restrictions inside transactions.

### 16. Cursor pagination

**Decision.** Lists page by an opaque cursor on `(created_at, id)`, not by offset.

**Why.** Offsets skip or repeat rows when new rows arrive between pages, and get slower as the
offset grows. A keyset cursor is stable and uses the index.

---

## Engineering

### 17. Tests run against real PostgreSQL

**Decision.** Tests use a separate PostgreSQL database, not SQLite or mocks. Each test runs inside
a transaction that is rolled back at the end. CI starts PostgreSQL 16 as a service container.

**Why.** Constraints, JSONB, arrays, timezone handling and unique-violation behaviour under
concurrent writes are PostgreSQL-specific; SQLite would pass tests that fail in production. The rollback keeps tests
isolated and fast.

**Lesson learned.** One test reached the development database through the default settings
instead of the test session. It passed locally, where both databases share a container, and
failed in CI, where only the test database exists. CI caught a hidden dependency that local runs
could not.

### 18. The MCP tool list is a checked contract

**Decision.** [mcp-tools.md](mcp-tools.md) is generated (`make mcp-docs`) from what the server
advertises: tool descriptions, parameters, resources and prompts. A test fails when the committed
file is out of date.

**Why.** Tool descriptions are what the model reads to choose tools; changing one changes agent
behaviour as much as changing code does. Making the change visible in review treats prompts as
part of the interface.

### 19. Synchronous SQLAlchemy

**Decision.** The API uses SQLAlchemy 2.0 with a synchronous engine. FastAPI runs sync endpoints
in a thread pool.

**Why.** It is simpler to write, test and debug, and at this scale the thread pool is not a
bottleneck. The MCP server, which waits on HTTP, is fully async.

---

## Deployment

### 20. Migrations run as a Job, not an initContainer

**Decision.** `alembic upgrade head` runs once per release as a Kubernetes Job. `make deploy`
applies everything except the API Deployment, waits for the Job to complete, and only then
applies the Deployment; a failed migration stops the deploy and the old pods keep serving.

**Alternative.** An initContainer in the API Deployment is simpler to wire up, but it runs in
every pod: with two replicas, two migrations start at once, and every restart or scale-up runs
the migration again.

**Cost.** Two apply steps instead of one (the Deployment carries a label that the first step
leaves out). Migrations must stay backward-compatible (add first, remove later), because the old
pods keep running on the new schema until the rollout replaces them.

**Also.** Phase 8 applied everything at once, so the Job ran during the rollout. On the shared
cluster that hit the namespace quota: an old pod still counts while it terminates, and with the
Job running the next surge pod was refused for a moment. Running the Job first removes that
overlap as well.

### 21. Separate liveness and readiness probes

**Decision.** `/health` (liveness) only says the process answers. `/health/ready` (readiness) also
runs `SELECT 1` and returns 503 when the database is unreachable. The database driver has a
5-second connect timeout.

**Why.** If liveness checked the database, a database outage would make Kubernetes restart every
API pod over and over, which fixes nothing. With the split, pods stay up and simply stop receiving
traffic until the database is back. The connect timeout keeps a silent database host from tying up
worker threads in requests and probes.

**Detail.** The readiness response and log carry only the error type, never the driver message,
which can contain host and user names.

### 22. Secrets stay out of the image and the repository

**Decision.** The image contains no configuration or secrets (`.dockerignore` denies everything
by default). The database URL and password come from a Kubernetes Secret. Locally, `make
deploy-secret` writes a random password to a git-ignored file that Kustomize turns into the
Secret; a cloud environment creates its Secret out of band.

**Why.** One image can then be promoted from local to cloud unchanged, and nothing secret is
ever committed or baked into a layer that anyone pulling the image could read.

**Also.** Pods run as a fixed non-root user with a read-only filesystem, no Linux capabilities and
no service account token, because the API never talks to the Kubernetes API.

### 23. Gateway API with Envoy Gateway, not ingress-nginx

**Decision.** Traffic enters through a Gateway API `Gateway` and `HTTPRoute`, implemented by Envoy
Gateway. Since Phase 9 the Gateway belongs to the platform repository and is shared by all
projects; this repository only has its `HTTPRoute`, with its own host name.

**Why.** The Kubernetes project retired ingress-nginx in March 2026 (no more releases or security
fixes) and recommends Gateway API. Gateway API also separates roles: the platform owns the
`Gateway`, each app owns its `HTTPRoute`s, which is how a second app could share the cluster.

**Cost.** More moving parts than a single Ingress object, and a newer API with fewer examples.
On Windows, `*.localhost` host names need a hosts-file line for clients that use the system
resolver (Python), although browsers and curl resolve them on their own.

### 24. One shared cluster, the project owns only its namespace

**Decision.** All projects deploy to one k3d cluster locally (and one k3s cluster in the cloud).
The platform repository owns the cluster, the registry and the Gateway; this repository owns the
`order-ops` namespace: its workloads, Secret, quota and HTTPRoute. Tests check that the rendered
manifests stay in that layer (no Gateway, no NodePort or LoadBalancer Service, no cluster-scoped
object).

**Alternative.** One cluster per project, as in Phase 8 (kind with its own Envoy Gateway). Simple
to reason about, but every project repeats the gateway setup and takes its own host port, and the
cloud, where there will be one small node, would look different from local.

**Why.** Local, CI and cloud now have the same shape and the same k3s version, so moving to the
cloud only changes the overlay. Removing a project is deleting its namespace.

**Cost.** Projects share one node's CPU and memory, so each namespace needs a ResourceQuota sized
for its busiest moment, and a broken platform affects every project. Pod Security `restricted`
on the namespace makes the API server reject any pod that would weaken that fence.

## What would change at larger scale

These are deliberately out of scope now (see SPEC §13), with the next step for each:

| Need | Next step |
|---|---|
| Human users, SSO | OAuth 2.1 / OIDC. For remote MCP, the MCP authorization flow instead of a shared agent key, so each call acts as a specific user |
| Remote agents | Streamable HTTP transport for the MCP server instead of stdio, behind the same API gateway |
| Higher write volume | Async engine or more workers, connection pooling (PgBouncer), rate limits per key |
| Real integrations | Store webhooks and ERP sync through a queue with an outbox table, so retries survive restarts |
| Large usage log | Partition `mcp_tool_calls` by month, add a retention policy, export to a warehouse for analysis |
| Agent quality | Evals that replay recorded `reason` + tool calls to check that tool descriptions lead to the right calls |
