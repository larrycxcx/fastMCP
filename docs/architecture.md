# Architecture

Order Ops is a multi-tenant order service (FastAPI + PostgreSQL) that AI agents use through an
MCP server. This page shows how the pieces fit together; [design-decisions.md](design-decisions.md)
explains why they are built this way.

## System overview

```mermaid
flowchart TB
    user(["Operator"])
    subgraph client ["MCP client (Claude Code, Claude Desktop, MCP Inspector)"]
        model["LLM<br/>picks tools"]
    end
    subgraph mcp ["mcp_server (thin tool layer)"]
        tools["7 tools<br/>2 resources, 1 prompt"]
        mw["middleware:<br/>stderr log + usage recorder"]
        apic["api_client<br/>timeouts, retries"]
    end
    subgraph api ["FastAPI app (all rules live here)"]
        auth["auth<br/>API key to Principal"]
        routers["routers<br/>thin HTTP layer"]
        services["services<br/>totals, transitions,<br/>upserts, reconciliation"]
        audit["audit log writer"]
    end
    db[("PostgreSQL 16")]
    sources(["Store platforms<br/>and other services"])

    user -- "natural language" --> model
    model -- "MCP over stdio" --> tools
    tools --> mw --> apic
    apic -- "HTTPS, Bearer agent key,<br/>X-MCP-Call-ID" --> auth
    sources -- "HTTPS, Bearer key" --> auth
    auth --> routers --> services
    services --> audit
    services --> db
    audit --> db
```

Two clients share one API: integrations (for example a store platform pushing orders) and the
MCP server. The MCP server has no special access. It is just another API client holding an
`agent` key, so whatever an agent does passes the same authentication, validation, tenant
filtering and auditing as any other client.

## Layers and their rules

| Layer | Code | Allowed to | Not allowed to |
|---|---|---|---|
| MCP tools | `mcp_server/server.py` | shape tool input and output, ask for confirmation, cap list sizes | import `app.models`, open a DB session, decide permissions |
| API client | `mcp_server/api_client.py` | send requests, retry network errors and 5xx, turn errors into short messages | retry 4xx |
| Routers | `app/routers/` | parse input, call one service, return a schema | hold business rules |
| Services | `app/services/` | totals, status transitions, upserts, reconciliation, audit | skip the tenant filter |
| Database | PostgreSQL | unique keys, CHECK constraints, foreign keys | n/a |

## A write from an agent, end to end

`change_order_status` is the riskiest tool, so it takes two steps: a preview, then a confirmed
write.

```mermaid
sequenceDiagram
    autonumber
    actor U as Operator
    participant M as LLM (MCP client)
    participant S as mcp_server
    participant A as FastAPI app
    participant D as PostgreSQL

    U->>M: "Mark SHOP-1001 as fulfilled"
    M->>S: change_order_status(SHOP-1001, fulfilled, confirm=false, reason)
    S->>A: GET /orders/by-external-id/SHOP-1001
    A->>D: SELECT ... WHERE tenant_id = caller's tenant
    A-->>S: order (status paid, version 3)
    S-->>M: preview "paid -> fulfilled, total 120.00 CAD", nothing written
    M->>U: shows the preview, asks for confirmation
    U->>M: "Yes"
    M->>S: change_order_status(..., confirm=true, reason)
    S->>A: GET order again (fresh version)
    S->>A: POST /orders/{id}/status {fulfilled, expected_version 3}
    A->>A: role check, transition rule, version check
    A->>D: UPDATE order, INSERT audit_logs (mcp_call_id)
    A-->>S: 200 updated order
    S-->>M: result
    S--)A: POST /mcp/tool-calls (background, after the result)
```

What can stop this write, and where:

| Check | Where | Response |
|---|---|---|
| Unknown or inactive key | `auth.py` | 401 |
| Order belongs to another tenant | service query filter | 404 |
| Role not allowed (for example `agent` asking for `refunded`) | `require_roles` / service | 403 `insufficient_role` |
| Transition not allowed (for example `cancelled -> paid`) | `services/orders.py` | 409 `invalid_status_transition` |
| Someone changed the order since it was read | version check | 409 `version_conflict` |
| User did not confirm | the tool itself | no request is sent |

## Usage log: tracing an agent's action

Every tool call becomes one row in `mcp_tool_calls`. IDs link it to the API requests and audit
rows it caused, so you can answer "which tool call, asked for what, wrote this row?"

```mermaid
flowchart LR
    toolcall["mcp_tool_calls<br/>call_id, tool, reason,<br/>outcome, request_ids[]"]
    req1["API request log line<br/>request_id A"]
    req2["API request log line<br/>request_id B"]
    aud["audit_logs<br/>request_id B, mcp_call_id"]

    toolcall -- "request_ids" --> req1
    toolcall -- "request_ids" --> req2
    req1 -- "mcp_call_id" --> toolcall
    req2 -- "mcp_call_id" --> toolcall
    aud -- "mcp_call_id" --> toolcall
    req2 --- aud
```

- One **call ID** per tool call. It carries the model's `reason` and is sent as `X-MCP-Call-ID` on
  every request the call makes.
- One **request ID** per HTTP request, retries included. The MCP server collects them into
  `request_ids`.
- Recording happens in the background after the tool returns. It can never change a tool's
  result or slow it down.

## Data model

```mermaid
erDiagram
    TENANT ||--o{ API_KEY : has
    TENANT ||--o{ CUSTOMER : has
    TENANT ||--o{ ORDER : has
    CUSTOMER ||--o{ ORDER : places
    ORDER ||--|{ ORDER_ITEM : contains
    TENANT ||--o{ AUDIT_LOG : has
    TENANT ||--o{ ERP_RECORD : "simulated ERP"
    TENANT ||--o{ MCP_TOOL_CALL : has
    API_KEY ||--o{ AUDIT_LOG : "actor"
    API_KEY ||--o{ MCP_TOOL_CALL : "caller"

    ORDER {
        uuid id
        string external_id "unique per tenant"
        string status
        numeric total_amount "computed from items"
        string erp_sync_status
        int version "optimistic lock"
    }
    API_KEY {
        string key_prefix
        string key_hash "SHA-256, raw key never stored"
        string role "admin, operator, viewer, agent"
    }
    MCP_TOOL_CALL {
        string call_id "unique per tenant"
        string_array request_ids
        string tool
        string reason "model-written, untrusted"
        string outcome "ok, rejected, error"
    }
```

## Order status rules

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> paid
    pending --> cancelled
    paid --> fulfilled
    paid --> refunded
    paid --> cancelled
    fulfilled --> refunded
    cancelled --> [*]
    refunded --> [*]
```

The `agent` role can make every transition except into `cancelled` or `refunded`: the API
rejects those with 403, and no tool offers them. Items, currency and customer can change only while an order is
`pending`.

## Roles

| Action | admin | operator | viewer | agent |
|---|---|---|---|---|
| Read customers and orders, run reconciliation | yes | yes | yes | yes |
| Upsert customers and orders | yes | yes | no | yes |
| Change order status | yes | yes | no | yes, except to `cancelled` or `refunded` |
| Cancel or refund | yes | yes | no | no |
| Manage API keys | yes | no | no | no |
| Record MCP tool calls | no | no | no | yes |
| Read the MCP usage log | yes | no | no | no |

## Deployment on Kubernetes

The API and PostgreSQL run in the `order-ops` namespace of a shared k3d cluster; the cluster, the
registry and the Gateway come from the platform repository. The MCP server stays on the user's
machine (see the README and SPEC §14).

```mermaid
flowchart TB
    subgraph host ["Developer machine"]
        claude["Claude Code + mcp_server (stdio)"]
        curl["curl / browser"]
    end
    subgraph cluster ["k3d cluster apps"]
        subgraph gwns ["namespace gateway (platform)"]
            envoy["Envoy, Gateway public<br/>HTTP :80, host port 8088"]
        end
        subgraph ns ["namespace order-ops<br/>gateway-access, Pod Security restricted, ResourceQuota"]
            route["HTTPRoute api<br/>host order-ops.localhost"]
            svc["Service api"]
            api["Deployment api, 2 pods<br/>readiness /health/ready<br/>liveness /health"]
            pgsvc["Service postgres (headless)"]
            pg[("StatefulSet postgres<br/>PVC 1Gi")]
            mig["Job migrate<br/>alembic upgrade head"]
            seed["Job seed (local only)"]
            sec["Secret order-ops-secrets"]
            cm["ConfigMap api-config"]
        end
    end
    claude -- "order-ops.localhost:8088" --> envoy
    curl -- "order-ops.localhost:8088" --> envoy
    route -. "attaches to" .-> envoy
    envoy --> svc --> api --> pgsvc --> pg
    mig --> pgsvc
    seed --> pgsvc
    sec -.-> api
    sec -.-> pg
    sec -.-> mig
    cm -.-> api
```

`make deploy` builds the image, pushes it to the platform's registry and applies the local overlay
in two steps: everything except the API Deployment, then, once the migrate Job has succeeded, the
Deployment with the new image tag. Rolling updates keep both pods serving (`maxUnavailable: 0`, a
short `preStop` pause), and the Postgres data survives pod restarts on its PersistentVolumeClaim.

## Delivery pipeline

```mermaid
flowchart LR
    dev["Local: make lint, make test<br/>Docker Postgres"] --> push["git push"]
    push --> ci["GitHub Actions<br/>ubuntu-latest + postgres:16 service"]
    ci --> lint["ruff check, ruff format --check,<br/>mypy strict"]
    ci --> test["pytest against real PostgreSQL<br/>migrations, coverage,<br/>MCP contract snapshot,<br/>manifest rules"]
    ci --> smoke["deploy-smoke: platform make up,<br/>make deploy / deploy-seed,<br/>requests through the gateway"]
    ci --> arm["arm64: build the image<br/>on an Arm runner, check /health"]
```

The MCP tool reference ([mcp-tools.md](mcp-tools.md)) is generated from what the server
advertises. A test fails when it is out of date, so any change to a tool description or parameter
shows up in review.
