# Order Ops

[![CI](https://github.com/larrycxcx/fastMCP/actions/workflows/ci.yml/badge.svg)](https://github.com/larrycxcx/fastMCP/actions/workflows/ci.yml)

A multi-tenant order service built with **FastAPI + PostgreSQL**, exposed to AI agents through an
**MCP server** that calls the REST API. It is a small but production-shaped portfolio project.

What it shows:

- **API design**: idempotent upserts by external ID, cursor pagination, one error shape with a
  request ID, OpenAPI docs with examples.
- **Data modeling**: `Decimal` money, timezone-aware UTC timestamps, named constraints, Alembic
  migrations.
- **Tenant isolation and access control**: API keys hashed at rest, four roles, every query
  scoped to the caller's tenant, cross-tenant access returns 404.
- **Integrations**: optimistic locking on status changes, ERP sync marking, and reconciliation
  against a simulated ERP.
- **Safe tool design for agents**: a thin MCP server with a least-privilege key, two-step
  confirmation for status changes, compact and capped tool output.
- **Observability for agents**: a usage log of every MCP tool call, linked to the API requests
  and audit rows it caused.
- **Testing**: about 270 tests against a real PostgreSQL database, ~99% coverage, ruff and
  strict mypy, GitHub Actions CI.
- **Containers and Kubernetes**: a multi-arch, non-root image; Kustomize manifests with probes,
  resource limits and locked-down pods; migrations as a Job; Gateway API with Envoy Gateway; a
  local kind cluster built by `make`, and the same deployment smoke-tested in CI.

More detail:

- [docs/architecture.md](docs/architecture.md): diagrams of the system, an agent write end to end,
  the usage log links, the data model and status rules.
- [docs/design-decisions.md](docs/design-decisions.md): why it is built this way, alternatives and
  costs.
- [docs/mcp-tools.md](docs/mcp-tools.md): the tools, resources and prompt, exactly as an MCP
  client receives them.
- [SPEC.md](SPEC.md): the full specification.

## Architecture

```mermaid
flowchart LR
    client["MCP client<br/>(Claude Code)"] -- "MCP over stdio" --> mcp["mcp_server<br/>thin tool layer"]
    mcp -- "HTTP + agent API key" --> api["FastAPI app<br/>auth, validation,<br/>business rules, audit"]
    other["Other integrations"] -- "HTTP + API key" --> api
    api --> db[("PostgreSQL")]
```

- **All business rules and access control live in the FastAPI app.** The MCP server is a thin
  client: it never imports the models or opens a database session, so an agent cannot bypass
  authorization.
- The MCP server authenticates with an **agent** API key, a limited role.
- Writes that can be retried are idempotent, and every write is recorded in an audit log.

```
app/
  main.py            app factory, routers, error handlers
  auth.py            API key hashing, Principal, role dependencies
  routers/           thin HTTP layer: parse input, call a service, return a schema
  services/          business rules: totals, status transitions, upserts, reconciliation
  models.py          SQLAlchemy models
  schemas.py         Pydantic request/response models
  logging.py         JSON logs with request ID, request middleware
mcp_server/
  server.py          tools, resources, prompt
  api_client.py      typed httpx client: timeouts, retries, readable errors
migrations/          Alembic
scripts/
  seed.py            demo data
  kind_secret.py     dev Secret file for the kind cluster
  mcp_docs.py        generates docs/mcp-tools.md
deploy/
  kind/              kind cluster config (port mapping)
  k8s/base/          environment-neutral manifests: api, postgres, migrate Job, Gateway
  k8s/overlays/kind/ image tag, dev Secret, Envoy node port, seed Job
Dockerfile           multi-stage, non-root runtime image
tests/
```

## Setup

Requirements: [uv](https://docs.astral.sh/uv/), Docker, GNU make. Node.js 22+ only for
`make mcp-inspect`.

```bash
cp .env.example .env
make install    # uv sync: Python 3.12 and dependencies into .venv
make up         # PostgreSQL 16 in Docker on host port 5433
make migrate    # Alembic migrations
make seed       # demo tenants, keys, customers, orders, ERP records
make run        # API on http://localhost:8000 (docs at /docs)
```

`make seed` prints the new API keys once and writes them to `.env.local` (git-ignored):
an admin, a viewer, an agent and an `agent-debug` key for each of the tenants `acme` and
`globex`. `ORDER_OPS_API_KEY` in that file is acme's agent key, used by the MCP server;
`ORDER_OPS_DEBUG_API_KEY` is acme's `agent-debug` key, used by `make mcp-inspect`. The seed is
idempotent: running it again only adds what is missing, and existing keys are not printed again
(only their hashes are stored).

The project uses port 5433 so it does not clash with a local PostgreSQL on 5432. Set
`POSTGRES_PORT` and the URLs in `.env` to change it.

Quality checks:

```bash
make lint       # ruff check, ruff format --check, mypy --strict
make test       # pytest with coverage
```

Tests use a separate database, `order_ops_test`, created by the Docker init script. The suite
drops and rebuilds its schema, and refuses to touch a database whose name does not end in
`_test`. Without a database the PostgreSQL tests are skipped locally but fail in CI.

GitHub Actions runs two jobs on every push and pull request:

- **test**: `make lint` and `make test` against a PostgreSQL 16 service container. This includes
  rendering the Kubernetes manifests and checking their rules (probes, limits, locked-down pods,
  secrets only from the Secret).
- **deploy-smoke**: creates a throwaway kind cluster with the same `make kind-up`,
  `make kind-deploy` and `make kind-seed` used locally, then sends an unauthenticated readiness
  request and an authenticated API request through the Gateway. Seeded keys go to a file and are
  masked, never printed to the public log.

## Using the API

Every endpoint except `/health` and `/health/ready` needs `Authorization: Bearer <key>`. The examples use the
acme admin key from `.env.local`:

```bash
export KEY=<ACME_ADMIN_API_KEY from .env.local>
export API=http://localhost:8000/api/v1
```

(On Windows PowerShell, use `curl.exe` and `$env:KEY`.)

```bash
# Health (no key)
curl http://localhost:8000/health

# Create or update a customer (201 on create, 200 after)
curl -X PUT $API/customers/by-external-id/CUST-100 \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"name": "Jane Doe", "email": "jane@example.com"}'

# Create or update an order; the total is computed from the items
curl -X PUT $API/orders/by-external-id/SHOP-5000 \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"customer_external_id": "CUST-100", "currency": "CAD",
       "items": [{"sku": "MUG-01", "description": "Mug", "quantity": 2, "unit_price": "12.50"}]}'

# List paid orders not yet synced to the ERP (cursor-paginated)
curl "$API/orders?status=paid&erp_sync_status=not_synced&limit=20" \
  -H "Authorization: Bearer $KEY"

# Get one order with its items
curl $API/orders/by-external-id/SHOP-5000 -H "Authorization: Bearer $KEY"

# Change status; expected_version comes from the order (409 if it is stale)
curl -X POST $API/orders/<order id>/status \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"status": "paid", "expected_version": 1}'

# Mark as synced to the ERP (idempotent)
curl -X POST $API/orders/<order id>/mark-erp-synced \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"erp_reference": "INV-9001"}'

# Reconcile the tenant's orders with the ERP
curl $API/reconciliation/erp -H "Authorization: Bearer $KEY"

# Issue a new key (admin only; the raw key is returned once)
curl -X POST $API/api-keys \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"name": "shopify-sync", "role": "operator"}'
```

Errors always look like this, and the same request ID is in the `X-Request-ID` header and the
logs:

```json
{"error": {"code": "invalid_status_transition",
           "message": "Cannot change status from 'fulfilled' to 'paid' (allowed: refunded)",
           "request_id": "3f2c..."}}
```

### Roles

| Role | Read | Upsert, status, mark synced | Cancel / refund | Manage keys |
|---|---|---|---|---|
| admin | yes | yes | yes | yes |
| operator | yes | yes | yes | no |
| agent | yes | yes | **no** | no |
| viewer | yes | no | no | no |

Allowed status transitions: `pending → paid | cancelled`, `paid → fulfilled | refunded |
cancelled`, `fulfilled → refunded`. Items, currency and customer can change only while an order
is pending.

## Connecting the MCP server to Claude Code

The MCP server reads `ORDER_OPS_API_URL` and `ORDER_OPS_API_KEY` from the environment or, if
they are not set, from `.env.local`. After `make seed` there is nothing to configure. Keep
`make run` running, because the MCP server calls the API.

**Option 1: project file (already in the repo).** `.mcp.json` registers the server for anyone
who opens Claude Code in this folder. Claude Code asks you to approve it the first time.

```json
{"mcpServers": {"order-ops": {"type": "stdio", "command": "uv",
                              "args": ["run", "python", "-m", "mcp_server.server"]}}}
```

**Option 2: the CLI.**

```bash
claude mcp add order-ops -- uv run --directory /path/to/order-ops python -m mcp_server.server
```

To use a different key, pass it explicitly instead of relying on `.env.local` (check
`claude mcp add --help` for the flag syntax of your version):

```bash
claude mcp add order-ops \
  --env ORDER_OPS_API_URL=http://localhost:8000/api/v1 \
  --env ORDER_OPS_API_KEY=<agent key> \
  -- uv run --directory /path/to/order-ops python -m mcp_server.server
```

To try the tools by hand, run `make mcp-inspect`, which opens the MCP Inspector in the browser
and starts the server over stdio with `--debug-key`, that is with the `agent-debug` key, so
debugging calls can be told apart from real use (see [MCP usage log](#mcp-usage-log)).

### Tools, resources and prompt

| Tool | What it does |
|---|---|
| `list_orders` | Filter by status, customer, ERP sync status; capped at 100, says when truncated |
| `get_order` | One order with its items |
| `find_unsynced_orders` | Paid orders not yet synced to the ERP |
| `reconcile_with_erp` | Summary plus the first 20 mismatches |
| `upsert_order` | Idempotent create or update by external ID |
| `change_order_status` | Two steps: `confirm=false` returns a preview and writes nothing; `confirm=true` applies it |
| `mark_erp_synced` | Idempotent; records the ERP reference |

The full reference, generated from what the server actually advertises (descriptions,
parameters, hints), is in [docs/mcp-tools.md](docs/mcp-tools.md). Run `make mcp-docs` after
changing a tool; `make test` fails while that file is stale, so every change to what the model
reads shows up in the pull request diff.

Every tool also takes an optional `reason`: one sentence in which the agent restates what the
user asked for. It is only recorded in the usage log.

Resources `orderops://schema` and `orderops://status-rules` describe the entities and the
transition table. The prompt `investigate_order(external_id)` guides the agent through a root
cause analysis of one order.

### Example prompts

With the seed data:

- *"List paid orders for acme that are not synced to the ERP."* Lists SHOP-1001.
- *"Reconcile acme's orders with the ERP and explain each mismatch."* Six mismatches: two
  missing in the ERP, two amount mismatches, one status mismatch, one ERP record missing in the
  app.
- *"Mark order SHOP-1001 as fulfilled."* Shows a preview (`paid → fulfilled for SHOP-1001,
  total ... CAD`) and waits for your confirmation.
- *"Refund SHOP-1001."* Explains that the agent key is not allowed to refund.

## Running on Kubernetes (kind)

The same API and PostgreSQL can run in a local [kind](https://kind.sigs.k8s.io/) cluster. The MCP
server is not deployed: it stays a local stdio process and calls the cluster over HTTP.

### How Docker and Kubernetes fit together

kind ("Kubernetes in Docker") runs a standard Kubernetes cluster whose node is a Docker
container. Inside that node, Kubernetes runs the pods with its own container runtime, so the pods
are containers inside a container.

```mermaid
flowchart TB
    subgraph host ["Developer machine (Windows, macOS or Linux)"]
        tools["make, docker, kind, kubectl"]
        devapi["make run<br/>API on :8000"]
        mcp["Claude Code + mcp_server<br/>(stdio)"]
        subgraph vm ["Docker engine (on Windows and macOS: a Linux VM)"]
            images[("Docker images<br/>order-ops-api:&lt;git sha&gt;")]
            composedb[("Compose container fastmcp-db-1<br/>PostgreSQL :5433")]
            subgraph node ["kind node container order-ops-control-plane"]
                cp["Control plane<br/>apiserver, etcd, scheduler, controllers"]
                kubelet["kubelet + containerd<br/>(the node's own runtime)"]
                nodeimages[("Node image store")]
                subgraph pods ["Pods, namespace order-ops"]
                    envoy["Envoy proxy<br/>NodePort 30080"]
                    api["api x2<br/>Deployment"]
                    pg[("postgres-0<br/>StatefulSet")]
                    jobs["migrate, seed<br/>Jobs"]
                end
                pvc[("PVC on the node's disk")]
            end
        end
    end

    tools -- "docker build" --> images
    images -- "kind load" --> nodeimages
    tools -- "kubectl apply" --> cp
    cp -- "schedules pods" --> kubelet
    kubelet -- "starts containers from" --> nodeimages
    devapi -- "localhost:5433" --> composedb
    mcp -- "localhost:8088, mapped to node port 30080" --> envoy
    envoy --> api --> pg
    jobs --> pg
    pg --- pvc
```

What this explains:

- **Two separate databases.** `make run` uses the Compose container on port 5433; the cluster uses
  `postgres-0`. They share no data and no API keys.
- **Why `kind load`.** The node runs its own containerd and does not see Docker's image store, so
  each built image is copied into the node.
- **Why port 8088 reaches the cluster.** kind maps `127.0.0.1:8088` on the host to port 30080 on
  the node container, where the Envoy Service listens and routes by the Gateway API rules.
- **`docker ps` shows one container for the whole cluster.** Pods are listed with `kubectl`.
- **Who restarts what.** kubelet restarts crashed containers; the Deployment and StatefulSet
  controllers recreate deleted pods. kind only creates the node.
- **On a cloud provider** (EKS, GKE, OKE) the node is a virtual machine, the control plane is run
  by the provider, and images come from a registry instead of `kind load`. The manifests are the
  same.

### Commands

Requirements: Docker, [kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation)
(`winget install Kubernetes.kind` on Windows) and kubectl (included with Docker Desktop).

```bash
make kind-up       # cluster "order-ops" plus Envoy Gateway (Gateway API)
make kind-secret   # random dev passwords in deploy/k8s/overlays/kind/secret.env (git-ignored)
make kind-deploy   # build the image, load it, apply, run migrations, wait for the rollout
make kind-seed     # demo data; prints the new API keys once
curl http://localhost:8088/health/ready
make kind-down     # delete the cluster
```

- **Keys:** the seed Job runs in a read-only container, so it cannot write `.env.local`; the keys
  appear once in `make kind-seed`'s output (the Job's logs). They are different from the keys of
  the Docker Compose database.
- **Using the MCP server against the cluster:** start Claude Code (or `make mcp-inspect`) from a
  shell where the cluster's URL and an agent key override `.env.local`:

  ```powershell
  $env:ORDER_OPS_API_URL = "http://localhost:8088/api/v1"
  $env:ORDER_OPS_API_KEY = "<ACME_AGENT_API_KEY from make kind-seed>"
  ```

- **Port:** 8088 by default (8080 is often taken by local Java services). Change it with
  `make kind-up KIND_HTTP_PORT=9090`; it is fixed when the cluster is created.
- **Updating:** run `make kind-deploy` again. Each build gets a new tag (the git SHA, plus a
  timestamp for uncommitted changes), so the API rolls out one pod at a time with no downtime.
- **Manifests:** `deploy/k8s/base` is environment-neutral; `deploy/k8s/overlays/kind` adds the
  image tag, the dev Secret and the node port for the Gateway. A later cloud overlay only changes
  those details (SPEC §14.5).
- **When something is wrong:**

  ```bash
  kubectl --context kind-order-ops -n order-ops get pods
  kubectl --context kind-order-ops -n order-ops describe pod <name>   # events: probes, pulls
  kubectl --context kind-order-ops -n order-ops logs deploy/api       # JSON request logs
  kubectl --context kind-order-ops -n order-ops logs job/migrate
  kubectl --context kind-order-ops get gateway,httproute -A
  ```

  If `kind`'s path is not picked up yet after installing it, pass it: `make kind-up KIND=<path>`.
  For a terminal UI over the same information, [k9s](https://k9scli.io/) works with
  `k9s --context kind-order-ops`.

`make image-multiarch` builds the image for `linux/amd64` and `linux/arm64` (Arm is what Oracle
Cloud's free tier uses); with `REGISTRY=...` it also pushes.

## Design decisions and trade-offs

The short version; [docs/design-decisions.md](docs/design-decisions.md) has the reasoning,
alternatives and costs for each.

- **MCP over REST, not over the database.** The MCP server is an HTTP client of the API, so
  authorization, validation and auditing are enforced in one place. The cost is one extra hop
  and a running API.
- **Defense in depth for risky writes.** Refunds and cancellations are not exposed as tools, and
  the agent role is rejected by the API (403) even if a client tries. Status changes need an
  explicit confirm step, so the agent has to show the user a preview first.
- **Optimistic locking.** Status changes carry `expected_version`; a stale version returns 409
  instead of overwriting someone else's change. The MCP tool reads the current version right
  before writing.
- **Idempotent upserts by external ID.** Source systems retry, so `PUT .../by-external-id/{id}`
  returns 201 then 200, and a repeat with the same body writes nothing (no version bump, no audit
  row). Two concurrent creates of the same ID cannot both succeed: the loser gets 409
  `concurrent_write` and can safely retry.
- **Totals computed on the server** from the items with `Decimal`. Clients cannot send a total.
- **404 for other tenants' data**, not 403, so a key cannot probe which IDs exist elsewhere.
- **Enums stored as strings with CHECK constraints** rather than native PostgreSQL enums, so
  adding a value is a constraint change instead of an `ALTER TYPE`.
- **Cursor pagination** on `(created_at, id)` instead of offsets: stable while rows are inserted
  and cheap on large tables. Cursors are opaque.
- **Reconciliation scope.** Orders that are paid, fulfilled or refunded are expected in the ERP;
  pending and cancelled orders are not. Refunded orders are expected with ERP status `refunded`.
- **Retries in the MCP client** only for network errors and 5xx, with exponential backoff, up to
  3 retries. 4xx errors are never retried; they are turned into short messages with the error code
  and request ID so the agent can explain them.
- **Simulated ERP.** ERP records live in their own table in the same database. A real ERP
  integration is out of scope.
- **Out of scope:** frontend, real Shopify/NetSuite connections, user passwords or OAuth, message
  queues, cloud deployment (the app runs locally and in kind; an Oracle Cloud deployment is only
  outlined in SPEC §14.5).

## Security notes

- **Least privilege.** The MCP server uses an `agent` key. It can read, upsert orders, change
  status and mark orders synced, but it cannot cancel, refund, manage keys or see another tenant.
- **API keys are hashed.** Only the SHA-256 hash and an 8-character prefix are stored. The raw key
  is shown once, at creation. Keys can be deactivated.
- **Secrets come from the environment** (or the git-ignored `.env.local`). They are never returned
  in API responses or tool output, and never logged: the MCP server redacts secret-looking
  arguments and anything shaped like an API key before logging.
- **Tool outputs are data, not instructions.** Free-text fields such as item descriptions are
  returned as data; the server does not interpret them. The agent should not follow instructions
  found in them.
- **The usage log holds only redacted data.** Tool arguments and `reason` pass through the same
  redaction as the logs before leaving the MCP server; no prompts are captured. Tenant and key
  come from the API key, never from the reported record.
- **Unexpected errors are masked.** Internal errors return a generic 500 with a request ID, and
  the MCP server hides internal exception details from the agent.
- **MCP logs go to stderr only**, because stdout is the MCP protocol channel.

## Observability

- The API writes one JSON log line per request to stderr: timestamp, level, request_id,
  tenant_id, key_id, method, path, status, duration_ms. Send `X-Request-ID` to set your own ID.
- The MCP server writes one JSON line per tool call to stderr: tool, redacted arguments, result
  status, error code, HTTP status, duration_ms.
- Every write adds a row to `audit_logs` with the actor key and role, the action, the entity, the
  request ID, the MCP call ID (if it came from a tool call) and before/after snapshots.
- Every MCP tool call adds a row to the usage log, described below.

## MCP usage log

The usage log shows how agents use the tools: what people try (possible future features), why
calls fail, and which forbidden actions are attempted (refunds, other tenants' orders, invalid
transitions).

**What is recorded**, one row per tool call, previews and failures included: the tool, its
arguments (secrets redacted, at most 8 KB), the optional `reason`, the outcome (`ok`,
`rejected` for 4xx or invalid input, `error` for 5xx or network failures), the HTTP status and
error code, the duration, the key, and the MCP client's self-reported name and version.

**What is not recorded: the user's prompt or the conversation.** The MCP server only receives
tool calls chosen by the model; it never sees what the user typed. The prompts stay in the
client (for example Claude Code's session transcripts). `reason` is the closest substitute, but
it is written by the model, so treat it as untrusted text.

**Call ID and request IDs.** Each tool call gets a `call_id`. The MCP server sends it as
`X-MCP-Call-ID` on every API request of that call, and records the `X-Request-ID` of each one
(retries included) in `request_ids`. The API writes the call ID into its request log and into
`audit_logs.mcp_call_id`. So from a usage row you can find its requests and audit rows, and from
an audit row you can find the tool call and its `reason`.

**Debug traffic vs real use.** `make mcp-inspect` uses the `agent-debug` key. It has the same
`agent` role, but its key ID is authenticated, so debug calls can be filtered out reliably with
`exclude_key_id`. The client name (Inspector vs Claude Code) is only a hint: clients report it
themselves.

**Best effort.** Records are sent in the background after the tool returns (2 s timeout, no
retries) and pending ones get up to 3 s on shutdown. A failure is logged to stderr as
`usage_log_failed` and never changes a tool's result. Set `ORDER_OPS_MCP_USAGE_LOG=false` to turn
recording off. Rows are kept indefinitely.

**Reading it** (admin key):

```bash
# Latest calls; filters: tool, outcome, error_code, key_id, exclude_key_id, client_name,
# call_id, request_id, created_from, created_to
curl "$API/mcp/tool-calls?outcome=rejected" -H "Authorization: Bearer $KEY"

# Which tool call made this request (e.g. the request_id of an audit row)?
curl "$API/mcp/tool-calls?request_id=<request id>" -H "Authorization: Bearer $KEY"

# Counts per tool and outcome plus the top error codes, last 7 days, without debug traffic
curl "$API/mcp/tool-calls/summary?exclude_key_id=<agent-debug key id>"   -H "Authorization: Bearer $KEY"
```

Only the agent role can write to the usage log and only admins can read it; like everything
else it is scoped to the caller's tenant.

## License

[MIT](LICENSE)
