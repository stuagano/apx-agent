# Per-tenant SQL credentials for row-level filtering

Some apps serve several external tenants through one app service principal.
Tenant mode lets the app bring its own per-tenant SQL credentials. SQL tools then
run as the tenant, and warehouse views can filter rows for that tenant.

The app registers a **provider**, a callable that takes a tenant id and returns
a token — or selects the built-in provider (`provider="apx:custom_claim"`),
which mints the app service principal's OAuth token with a per-tenant custom
identity claim (see [below](#the-built-in-custom-claim-provider)).

> This is the short reference. For the full picture — the request flow, the
> Unity Catalog setup SQL, provider caching, refusals, and the FAQ — see
> [tenant-sql-how-it-works.md](tenant-sql-how-it-works.md), and for a runnable
> version see
> [`python/examples/tenant-sql-agent/`](../../python/examples/tenant-sql-agent/).

## Declare it

Declare `tenant_sql=` on the root agent in `agent.py`, like any other agent
setting:

```python
# myapp/tokens.py — your code; apx-agent only calls it
import time
from apx_agent import TenantToken

def for_tenant(tenant_id: str) -> TenantToken:
    token, ttl = my_token_service.issue(tenant_id)
    return TenantToken(token, expires_at=time.time() + ttl)
```

```python
# agent.py
from apx_agent import Agent, TenantSqlConfig, sql_tool

agent = Agent(
    tools=[sql_tool(tenant=True)],
    tenant_sql=TenantSqlConfig(
        provider="myapp.tokens:for_tenant",  # tenant_id -> str | TenantToken
        warehouse_id="abc123",               # required: tenant mode never picks a warehouse
        trusted_callers=["gateway-app-sp"],  # upstream callers allowed to name a tenant
    ),
)
```

Optional fields, with their defaults:

| Field | Default | Meaning |
|---|---|---|
| `tenant_field` | `"tenant_id"` | Request field carrying the tenant id |
| `tenant_header` | none | Optional header, honored only from a trusted caller |
| `tenant_pattern` | `[A-Za-z0-9][A-Za-z0-9_.-]{0,127}` | Full-match pattern for tenant ids |
| `refresh_before_s` | `60` | Refresh a cached token with less lifetime left |
| `default_ttl_s` | `300` | Lifetime of a bare-string token |
| `max_tenants` | `1024` | LRU bound on the token cache |
| `views` | `[]` | Tenant-filtered views (`catalog.schema.view`), for doctor's grant check |
| `base_tables` | `[]` | Base tables behind those views (`catalog.schema.table`), for doctor's grant check |
| `tenant_principal` | none | UC principal the tenant credentials act as (user, service principal application id, or group), for doctor's grant check |
| `claim_grant` | `"client_credentials"` | OAuth grant the built-in custom-claim provider uses; `"token_exchange"` is the alternative |

A custom tool opts in with `sql: Dependencies.TenantSql`. That dependency is a
SQL runner bound to the tenant's token on the pinned warehouse.

## The built-in custom-claim provider

The common case needs no provider code at all. With
`provider="apx:custom_claim"`, apx-agent mints the **app service principal's**
OAuth token with `custom_claim=<tenant_id>` ([OAuth custom identity
claims](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-custom-identity-claims)),
so one service principal serves every tenant and Unity Catalog filters rows by
the claim:

```python
tenant_sql=TenantSqlConfig(
    provider="apx:custom_claim",
    warehouse_id="abc123",
    trusted_callers=["gateway-app-sp"],
    # claim_grant="token_exchange",  # optional; client credentials is the default
)
```

- The token is minted at `POST https://<workspace-url>/oidc/v1/token` with the
  client credentials grant (`scope=sql`, `custom_claim=<tenant_id>`), using the
  app service principal's OAuth credentials from the Databricks SDK config
  (`DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET`, injected on Databricks
  Apps). `claim_grant="token_exchange"` instead mints a plain service-principal
  token and exchanges it with the claim.
- The claim value is validated before the token request (printable ASCII, not
  blank, at most 1,000 characters); an invalid tenant id is refused before any
  SQL runs.
- The minted token's claim is read back and must equal the tenant id. A token
  exchange on a token that already carries a claim keeps that claim and cannot
  set a different one — apx-agent refuses rather than run as the wrong tenant.
- Tokens are cached per tenant in the same `refresh_before_s` / `max_tenants`
  cache an app-supplied provider uses. Client secrets and tokens are never
  logged.
- The claim is chosen on the server from the validated tenant id, never from
  model or tool input. Anyone holding the token can read the claim, so **never
  put secrets or sensitive data in it**.

### Filtering rows by the claim

On the warehouse, compare a column to `current_oauth_custom_identity_claim()`
with `=`. A token without a claim reads `NULL`, and `NULL` never equals
anything, so an unclaimed token sees no rows:

```sql
CREATE OR REPLACE VIEW my_catalog.tenant_data.orders_v AS
SELECT order_id, tenant_id, item, amount, ordered_at
FROM my_catalog.tenant_data.orders
WHERE tenant_id = current_oauth_custom_identity_claim();
```

Or an ABAC policy on the schema — the better choice when other principals also
query the tables, and the documented choice for a Genie Agent (an author's own
queries carry no claim and would see no rows through a claim-filtered view):

```sql
ALTER TABLE my_catalog.tenant_data.orders ALTER COLUMN tenant_id SET TAGS ('tenant');

CREATE OR REPLACE FUNCTION my_catalog.tenant_data.claim_filter(tenant STRING)
RETURNS BOOLEAN
RETURN tenant = current_oauth_custom_identity_claim();

CREATE POLICY tenant_claim_filter
ON SCHEMA my_catalog.tenant_data
ROW FILTER my_catalog.tenant_data.claim_filter
TO `<service-principal-application-id>`
FOR TABLES
MATCH COLUMNS has_tag('tenant') AS c
USING COLUMNS (c);

GRANT SELECT ON TABLE my_catalog.tenant_data.orders TO `<service-principal-application-id>`;
```

Patterns that leak rows when the claim is `NULL` — never use them:
`claim IS NULL OR tenant_id = claim`, `tenant_id = coalesce(claim, tenant_id)`,
`(tenant_id = claim) IS NOT FALSE`, `(tenant_id <> claim) IS NOT TRUE`, and the
null-safe equality operator `<=>`. Use the claim only as a value to compare —
never in `RLIKE`, `IDENTIFIER`, or `EXECUTE IMMEDIATE`.

### Where the claim works

`current_oauth_custom_identity_claim()` requires **DBR 19+** on the warehouse.
Custom-claim tokens are honored by the **SQL Statement Execution API** on a SQL
warehouse (what tenant mode uses), **JDBC** to a SQL warehouse, and the **Genie
Agents API**. Surfaces that don't run on a custom-claim OAuth token — for
example the SQL editor in the workspace UI — carry no claim, so a
claim-filtered view shows them no rows. apx-agent runs tenant SQL only through
the Statement Execution API and refuses, at startup, any tool whose data path
the claim cannot govern — a tenant request never silently runs unfiltered.

> **Genie:** apx-agent's Genie tools (`genie_tool`, `genie_query_tool`) run on
> the per-user client and are **refused in tenant mode** — they do not carry
> the claim token. The Genie Agents API does support custom claims, but every
> Genie conversation belongs to the service principal, so the app must track
> which user owns each conversation; that wiring is not built. Use
> `sql_tool(tenant=True)` against claim-filtered views or an ABAC policy
> instead.

## What apx-agent enforces

- **The tenant id comes only from trusted request context.** apx-agent honors
  the tenant id only when the authenticated upstream caller is in
  `trusted_callers`. Where it reads each value depends on the route:

  | Route | Tenant id from | Upstream caller from |
  |---|---|---|
  | Durable agent server | invocation input field (`tenant_field`) | the runtime's verified request user |
  | Responses agent | `custom_inputs` or `tenant_header` | `X-Forwarded-User` / `X-Forwarded-Email` |
  | ChatAgent (`/invocations`) | `custom_inputs` or `tenant_header` | `X-Forwarded-User` / `X-Forwarded-Email` on that route, never `custom_inputs` |
  | `/tools/<name>` and MCP `call_tool` | `tenant_header` only | `X-Forwarded-User` / `X-Forwarded-Email` |

  A direct tool call's body holds the tool's arguments, so it never names the
  tenant. Those routes need `tenant_header` and refuse without it. MCP
  forwards the upstream caller and `tenant_header` to the tool route. A
  ChatAgent turn run outside a served route has no trusted caller and is
  refused. The tenant never comes from the model, a tool argument, or a
  prompt. A tool that exposes a tenant parameter to the model is refused.
- **Refusal, never fallback.** If the request has no tenant id, comes from an
  untrusted caller, or carries a tenant id that does not match
  `tenant_pattern`, it is refused before any SQL runs. A provider failure or an
  expired token is also refused. Tenant SQL never falls back to the app service
  principal or to the per-user client, including when
  `APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK` is set. On `/invocations` and
  `/tools/<name>`, a refusal is an HTTP 403.
- **Tools that cannot use per-tenant credentials fail at compile time, at app
  startup, and in `apx-agent doctor`.** A tool may depend on `Dependencies.TenantSql`,
  `Principal`, `Progress`, or `State`. Tools that use `UserClient`,
  `Workspace`, `Sql`, `Client`, `Headers`, or `Request` are refused, as are
  remote sub-agents and `platform_tools`. To allow a tool you have reviewed,
  wrap it with `apx_agent.tenant_safe(fn)`.
- **Per-tenant state.** Session and thread keys, durable checkpoint threads,
  and the memory principal (including `Dependencies.Principal` on a direct
  tool call) all include the tenant id. Two tenants behind the
  same upstream caller and the same raw session id never share state. The
  durable session-history route is refused in tenant mode, because a history
  read does not name a tenant.
- **Token handling.** Tokens are cached per exact tenant id, behind a lock,
  with an LRU bound. A token is refreshed when less than `refresh_before_s` of
  its lifetime remains. A fresh SQL client is built for every request. Raw
  tokens are never logged; tenant ids appear in logs only as audit hashes.
  Tenant SQL does not start a stopped warehouse.

## Grants

The tenant credentials need `CAN USE` on the pinned warehouse and `SELECT` on
the tenant-filtered views. Do not grant the app service principal `SELECT` on
the base tables behind those views. If you do, SQL that runs as the app (for
example a non-tenant tool you marked `tenant_safe`) could bypass row-level
filtering.

Declare the views and base tables so `apx-agent doctor --online` can check
these grants:

```python
tenant_sql=TenantSqlConfig(
    ...,
    views=["main.tenant.orders_v"],
    base_tables=["main.raw.orders"],
    tenant_principal="tenant-readers",  # optional
)
```

The `Tenant SQL grants` row then reports:

| Finding | Status |
|---|---|
| The app service principal or `tenant_principal` holds `SELECT` or `ALL PRIVILEGES` on a base table, granted on the table, its schema, or its catalog | FAIL |
| `tenant_principal` lacks `SELECT` on a view, or the warehouse ACL gives neither it nor the `users` group `CAN USE` or higher | WARN |
| The identity running doctor cannot list grants on an object (grants unverified), or an object is not found | WARN |
| No `views` or `base_tables` declared, offline, or no auth | SKIP |

Doctor reads grants as the identity running it, not as the app or a tenant,
and never changes them. It reads Unity Catalog effective privileges, which
include grants inherited from the schema and catalog. A permissions error on
that read is a WARN, so run doctor as an owner, or a user with `MANAGE` on
these objects, to verify every grant. Doctor never calls the token provider, so
it checks tenant credentials only through `tenant_principal`. If you leave it
unset, doctor checks only the app service principal. The warehouse check reads
the warehouse ACL directly. It does not expand group membership beyond a
direct entry for `tenant_principal` or the `users` group, so it reports a
missing `CAN USE` as a WARN, not a FAIL.

## Not yet covered

- Deploy-time grants for the warehouse and views. Deploy grants resources to
  the app service principal, and the tenant credentials are what need
  `CAN USE` and `SELECT`, so deploy does not emit them.
- Tenant credentials for UC function tools and other warehouse tools beyond
  `sql_tool`.
- Genie tools carrying the custom-claim token (the Genie Agents API supports
  it, but per-user conversation ownership must be tracked first — see
  [above](#where-the-claim-works)).
- Signed upstream tenant assertions.
- The A2A route (`message/send`). It refuses tenant-mode turns, because its
  task store is owned per upstream caller, not per tenant.
