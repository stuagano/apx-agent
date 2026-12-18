# Tenant SQL Agent

One Databricks App serves many tenants; a trusted caller naming a tenant runs queries as **the app service principal's token carrying the tenant's custom identity claim** on a pinned warehouse, and row filtering lives in Unity Catalog — not in app code. Built on **`sql_tool(tenant=True)` + one identity setting** (`query_identity=QueryIdentityConfig`) with the **built-in custom-claim minter** ([OAuth custom identity claims](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-custom-identity-claims)). Deploys to Databricks Apps via `apx-agent agents deploy --target apps`.

## What it does

A chat agent answers questions about orders. Two synthetic tenants — `acme` and `globex` — share one base table, but each request's token reads through a dynamic view that keeps only its tenant's rows. The agent has **no tenant logic**: it declares `query_identity=` with the gateway in `trusted_callers`, and apx-agent resolves the query identity per request — a tenant named by the trusted caller becomes the app service principal's token with `custom_claim=<tenant_id>`; a request naming no tenant runs as the calling user or the app service principal; an untrusted caller naming a tenant is refused before any SQL runs. One service principal serves every tenant — no per-tenant principals, no app-written token code. The full concept guide is [docs/safety/identity-passthrough.md](../../../docs/safety/identity-passthrough.md#one-identity-setting-query_identity).

```
trusted caller ──tenant_id=acme──▶ apx-agent app ──▶ mint SP token, custom_claim=acme
                                        │
                                        ▼
                              pinned warehouse ──▶ UC dynamic view
                                        │   (tenant_id = current_oauth_custom_identity_claim())
                                        ▼
                                   only acme rows
```

## Prerequisites

- Databricks workspace with a configured CLI profile (`databricks auth login`)
- A running SQL warehouse on **DBR 19+** (`current_oauth_custom_identity_claim()` requires it)
- Permission to create a catalog/schema and a view — or an admin to run `fixtures/setup.sql` for you
- **One** service principal with an OAuth client secret (`DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET`). Locally you create one for development; deployed, Databricks Apps injects the app service principal's credentials automatically. The claim is readable by anyone holding the token — it carries only the tenant id, never a secret.
- Python 3.11+ and [uv](https://docs.astral.sh/uv/)

## Part 1: Workspace setup (one-time)

### Step 1: Create the schema, view, and sample data

```bash
CATALOG=main SCHEMA=tenant_demo SP=<service-principal-application-id> \
  PROFILE=your-profile WAREHOUSE=your-warehouse-id \
  bash fixtures/run_setup.sh
```

This creates `main.tenant_demo.orders` (base table, 6 synthetic rows across `acme` and `globex`) and the `orders_v` dynamic view filtered by `tenant_id = current_oauth_custom_identity_claim()`, and grants your service principal `SELECT` on the view only. The base table gets **no** grants — reading it directly would bypass the filter. The `=` comparison is what makes it safe: a token without a claim reads `NULL`, and `NULL` never equals anything, so unclaimed tokens (for example the workspace SQL editor) see no rows.

### Step 2: Note your warehouse ID and caller identity

- Warehouse: **SQL Warehouses → your warehouse → ID**. The claim path pins this warehouse and never starts a stopped one.
- Caller: the identity that may name a tenant. For this walkthrough that's *you* — `databricks current-user me --profile your-profile` prints your `userName`. In production it's your gateway's identity.

The service principal also needs **CAN USE** on the warehouse (SQL Warehouses → permissions).

## Part 2: Local development

### Step 1: Install

```bash
cd python/examples/tenant-sql-agent
uv sync
```

### Step 2: Create a `.env` file

```env
DATABRICKS_CONFIG_PROFILE=your-profile
DATABRICKS_HOST=https://<workspace-url>
DATABRICKS_CLIENT_ID=<dev service principal application id>
DATABRICKS_CLIENT_SECRET=<dev service principal OAuth secret>
TENANT_SQL_WAREHOUSE_ID=your-warehouse-id
TENANT_SQL_GATEWAY_CALLER=you@example.com      # your userName from Step 2
TENANT_SQL_CATALOG=main
TENANT_SQL_SCHEMA=tenant_demo
```

> `.env` is gitignored. Never commit it. The client credentials are how the
> built-in provider mints per-tenant tokens locally — the same credentials
> Databricks Apps injects for the app service principal when deployed. Use a
> development service principal, granted exactly what `fixtures/setup.sql`
> grants: `SELECT` on the view and CAN USE on the warehouse.

### Step 3: Run the tests

All tests run offline — a fake OIDC token endpoint and a fake SQL executor
stand in for Databricks, and the real apx-agent identity code (claim
resolution, claim validation, token cache, built-in minter, tool) runs around
them:

```bash
uv run pytest tests/ -v
```

Expected: 15 passed — two tenants get different rows through the real identity
code path, the minter runs once per tenant with `custom_claim=<tenant_id>`
(cache), untrusted/malformed claims are refused, an invalid claim is refused
before any HTTP or SQL, and a request naming no tenant runs as the caller on
the pinned warehouse.

### Step 4: Run locally

```bash
DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL=true \
  uv run uvicorn app:app --port 8001 --reload
```

Locally, your CLI profile identity is the caller — so `TENANT_SQL_GATEWAY_CALLER` must be your own user name.

**(1) acme asks, sees only acme rows:**

```bash
curl -X POST http://localhost:8001/api/invocations \
  -H "Content-Type: application/json" \
  -d '{
        "id": "11111111-1111-1111-1111-111111111111",
        "session_id": "demo",
        "input": {
          "messages": [{"role": "user", "content": "List my orders."}],
          "tenant_id": "acme"
        }
      }'
```

The answer lists an anvil, bird seed, and rocket skates — never globex's lazy susan.

**(2) globex asks the same question, sees different rows:**

```bash
curl -X POST http://localhost:8001/api/invocations \
  -H "Content-Type: application/json" \
  -d '{
        "id": "22222222-2222-2222-2222-222222222222",
        "session_id": "demo",
        "input": {
          "messages": [{"role": "user", "content": "List my orders."}],
          "tenant_id": "globex"
        }
      }'
```

Same app, same session id, same question — different rows. Sessions are also keyed per tenant, so the two conversations never share state.

**(3) a request naming no tenant runs as you:**

```bash
curl -X POST http://localhost:8001/api/invocations \
  -H "Content-Type: application/json" \
  -d '{
        "id": "33333333-3333-3333-3333-333333333333",
        "input": {"messages": [{"role": "user", "content": "List my orders."}]}
      }'
```

No refusal — `query_identity=` resolves the caller (you) instead. Your own
token carries no claim, so the claim-filtered view returns no rows. What *is*
refused, before any SQL runs: a tenant named by an **untrusted** caller, and
a tenant id that is not a valid claim (control characters, non-ASCII, blank,
over 1,000 characters).

An **unknown** tenant (`"tenant_id": "initech"`) is not an error with the
built-in minter: any valid tenant id mints a token, and the view simply has
no `initech` rows — the answer comes back empty. Isolation lives in the claim
comparison, not in a per-tenant credential list.

To see the **untrusted-caller** refusal, set `TENANT_SQL_GATEWAY_CALLER` to
someone else and repeat (1): the request is refused because you are no longer
in `trusted_callers`.

**(4) doctor:**

```bash
uv run apx-agent doctor --online
```

Look for the three identity rows:

```
Identity            OK    per request: a trusted caller naming an external user or tenant → app service principal + custom identity claim …
Tenant SQL          OK    all tools run with per-tenant credentials on warehouse <id>
Tenant SQL grants   OK    no read grant on 1 base table(s) for app SP <id>
```

The grants row goes FAIL if the app service principal can read the base table
(the bypass), WARN if grants can't be verified (run doctor as an owner or a
user with MANAGE on the objects), and SKIP when `views`/`base_tables` aren't
declared or doctor runs offline.

## Part 3: Deploy to Databricks Apps

### Step 1: Deploy

```bash
uv run quickstart
apx-agent agents deploy --target apps \
  --var "tenant_sql_warehouse_id=your-warehouse-id" \
  --var "tenant_sql_gateway_caller=your-gateway-identity"
```

### Step 2: Grant the app service principal

No token secrets to set — Databricks Apps injects the app service principal's
`DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET`, and the built-in provider
mints per-tenant tokens from them. What the app SP needs is data access: copy
its application id from the Apps Authorization tab (or `apx-agent doctor`),
then give it **CAN USE** on the pinned warehouse and **SELECT** on
`main.tenant_demo.orders_v` — re-running `fixtures/setup.sql` with
`SP=<app-service-principal-id>` does the grant. Never grant it the base table.

### Step 3: Verify

```bash
APP_URL=$(databricks apps get tenant-sql-agent --profile your-profile -o json | jq -r .url)
TOKEN=$(databricks auth token --profile your-profile | jq -r .access_token)

curl -X POST "$APP_URL/api/invocations" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
        "id": "55555555-5555-5555-5555-555555555555",
        "input": {
          "messages": [{"role": "user", "content": "List my orders."}],
          "tenant_id": "acme"
        }
      }'
```

Behind the Apps proxy, your identity arrives as `X-Forwarded-User` /
`X-Forwarded-Email`; the deployed `TENANT_SQL_GATEWAY_CALLER` must match it
(for a demo, your own user name; in production, your gateway calling with its
own OAuth token). The tenant id can also travel in the `X-Tenant-Id` header
(the configured `claim_header`) on the tool routes and MCP.

## Configuration

| Env var | Required | Description |
|---------|----------|-------------|
| `TENANT_SQL_WAREHOUSE_ID` | Yes | Pinned SQL warehouse for all tenant queries |
| `TENANT_SQL_GATEWAY_CALLER` | Yes | The one identity allowed to name a tenant |
| `TENANT_SQL_CATALOG` / `TENANT_SQL_SCHEMA` | Yes | UC location from `fixtures/setup.sql` |
| `DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET` | Local only | Dev service principal OAuth credentials for the built-in provider (injected by Databricks Apps when deployed) |
| `DATABRICKS_HOST` | Local only | Workspace URL the provider mints tokens against |
| `DATABRICKS_CONFIG_PROFILE` | Local only | CLI profile for local dev |

## Tools

| Tool | What it does |
|------|--------------|
| `run_sql` | `sql_tool(tenant=True)` — runs the model's SQL on the pinned warehouse as the request's resolved identity: the app SP's token carrying the tenant's custom identity claim when a trusted caller names one, else the calling user or the app SP; the claim-filtered view decides which rows come back |

## Project structure

```
tenant-sql-agent/
├── agent.py                 # Agent + QueryIdentityConfig declaration
├── app.py                   # Native DurableAgentServer entrypoint
├── agent.toml               # Agent runtime metadata
├── databricks.yml           # Asset Bundle — build, deploy, app resource
├── fixtures/
│   ├── setup.sql            # Schema, base table, claim-filtered view, grants, sample rows
│   └── run_setup.sh         # Applies setup.sql via the SQL statement API
├── scripts/quickstart.py    # Creates the MLflow experiment, writes .env
└── tests/                   # Offline tests — no Databricks access needed
```

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| A request naming a tenant is refused with "authenticated upstream caller" | Local: run via `app.py` so the runtime sees your profile identity. Deployed: call through the Apps URL with an OAuth token, not a PAT |
| Refused with "not in tenant_sql.trusted_callers" | `TENANT_SQL_GATEWAY_CALLER` doesn't match your `userName` — check `databricks current-user me` |
| Refused with "OAuth credentials" | Local: set `DATABRICKS_HOST` / `DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET` for a dev service principal. Deployed: the Apps-injected credentials are missing — redeploy |
| Refused with "HTTP 400" from the token endpoint | The claim was invalid (already validated client-side) or the grant is off — check the tenant id is printable ASCII, ≤ 1,000 chars |
| Refused with "did not mint the requested custom claim" | The token endpoint kept a different claim (token exchange on an already-claimed token) — use the default `client_credentials` grant |
| Empty result set for every tenant | The service principal lacks CAN USE on the warehouse, or the query ran on a surface that carries no claim (the claim-filtered view shows unclaimed tokens nothing) |
| Doctor FAIL on "Tenant SQL grants" | Some principal (app SP or another) can read the base table — revoke it; grant SELECT on the view only |
