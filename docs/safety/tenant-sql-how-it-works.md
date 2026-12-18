# Tenant SQL: how it works

End-to-end guide to tenant mode — bring-your-own per-tenant SQL credentials for
row-level filtering. The short reference is [tenant-sql.md](tenant-sql.md); a
runnable example lives at
[`python/examples/tenant-sql-agent/`](../../python/examples/tenant-sql-agent/).

## The problem it solves

One Databricks App serves several external tenants. Every request arrives at
the same app, running as the same app service principal — but each tenant must
only ever see its own rows.

The filtering itself does **not** live in apx-agent. It lives in Unity Catalog:
a row filter on the base table, or a dynamic view over it, keyed on
`current_user()` (or `is_account_group_member()` / `is_member()`). That is
where the isolation decision is made, audited, and governed.

The hard part is getting each query to UC *as the right tenant*. apx-agent's
job in tenant mode is exactly four things:

1. **Run each query with that tenant's own token** on a pinned warehouse —
   never as the app service principal, never as the end user, with no fallback
   credential of any kind.
2. **Accept the tenant id only from trusted callers** — the tenant is named by
   an authenticated upstream caller in `trusted_callers`, never by the model,
   a tool argument, or a prompt.
3. **Keep session and memory state per tenant** — two tenants behind the same
   upstream caller and the same session id never share state.
4. **Catch dangerous grants** — `apx-agent doctor` flags any read grant on a
   base table that would let SQL bypass the row-level filter.

Because the filter is data-side, the app needs **no tenant logic in its code**:
no `if tenant == ...` branches, no per-tenant query rewriting. Change the data
(grants, filters, views), not the app.

### When to use it — and when not to

Use tenant mode when:

- several tenants share one app, and
- the caller that names the tenant is a trusted upstream service (a gateway, a
  BFF, an internal tool), not the end user, and
- you can issue a per-tenant Databricks token from your own token service.

Do not use it when:

- **Every caller is a Databricks identity with their own UC grants.** That is
  [identity passthrough](identity-passthrough.md): the caller's OBO token flows
  through, and UC enforces *their* grants. Simpler, and needs no token
  provider. Tenant mode exists for the case where the caller is *not* one
  Databricks identity per tenant.
- **The tenant can authenticate to Databricks directly.** One service principal
  per tenant plus token federation (see
  [identity-passthrough.md](identity-passthrough.md#per-tenant-principals-through-token-federation))
  puts the exchange outside your app entirely.
- **A single tenant uses the app.** Plain `sql_tool()` with identity
  passthrough is enough.

## Architecture

```mermaid
sequenceDiagram
    autonumber
    participant GW as Trusted caller<br/>(your gateway)
    participant APP as apx-agent app<br/>(tenant mode)
    participant TS as Your token service<br/>(provider)
    participant WH as Pinned SQL warehouse
    participant UC as Unity Catalog<br/>(row filter / dynamic view)

    GW->>APP: request + tenant id (field or header)<br/>X-Forwarded-User / X-Forwarded-Email
    APP->>APP: resolve tenant id:<br/>caller in trusted_callers?<br/>tenant matches tenant_pattern?
    Note over APP: any failure here refuses the request —<br/>no SQL has run
    APP->>TS: provider(tenant_id)  [cached per tenant]
    TS-->>APP: TenantToken(token, expires_at)
    APP->>WH: SQL as tenant token, pinned warehouse
    WH->>UC: read tenant-filtered view
    UC-->>WH: only rows the tenant identity may see
    WH-->>APP: rows
    APP-->>GW: answer
```

Numbered request flow:

1. The **trusted caller** (your gateway) calls the app. Behind Databricks Apps
   its identity arrives as `X-Forwarded-User` / `X-Forwarded-Email`; it names
   the tenant in the configured request field (`tenant_field`, default
   `tenant_id` in `custom_inputs` or the invocation input) or header
   (`tenant_header`).
2. **Tenant resolution** (`resolve_tenant_id`) refuses the request unless the
   caller is authenticated, is in `trusted_callers`, named exactly one tenant,
   and that tenant id full-matches `tenant_pattern`.
3. The **token provider** — your `"module:function"` callable — turns the
   tenant id into a token. A process-local cache (`TenantTokenCache`) reuses
   tokens per exact tenant id and refreshes before expiry.
4. A fresh SQL client is built from that token for this request
   (`open_tenant_session`). The warehouse is **pinned**
   (`tenant_sql.warehouse_id`); tenant mode never auto-selects one and never
   starts a stopped warehouse.
5. The query runs on that warehouse as the tenant token. Unity Catalog applies
   the row filter / dynamic view: the token's identity sees only its rows.
6. Rows come back through the tool to the agent.

The tenant token never lands on the per-user client (`user_ws`) and never
touches the app service principal's credentials. Raw tokens are never logged;
tenant ids appear in logs only as audit hashes.

## Setting up Unity Catalog

Two equivalent ways to put the filter in UC. Both assume a base table the
tenant credentials must **not** be able to read directly.

### Option A: row filter on the base table

```sql
CREATE SCHEMA IF NOT EXISTS my_catalog.tenant_data;

-- Base table: one row set, tagged per tenant.
CREATE OR REPLACE TABLE my_catalog.tenant_data.orders (
  order_id   STRING,
  tenant_id  STRING,
  item       STRING,
  amount     DECIMAL(10,2),
  ordered_at TIMESTAMP
) USING DELTA;

-- One account group per tenant; the tenant token's principal is a member.
-- (Create groups at the account level, e.g. `tenant-acme-readers`.)
CREATE OR REPLACE FUNCTION my_catalog.tenant_data.tenant_matches(tenant STRING)
RETURN is_account_group_member(concat('tenant-', tenant, '-readers'));

ALTER TABLE my_catalog.tenant_data.orders SET ROW FILTER
  my_catalog.tenant_data.tenant_matches ON (tenant_id);
```

With a row filter, grant `SELECT` on the table itself — the filter applies to
every read:

```sql
GRANT SELECT ON TABLE my_catalog.tenant_data.orders TO `tenant-acme-readers`;
GRANT SELECT ON TABLE my_catalog.tenant_data.orders TO `tenant-globex-readers`;
```

### Option B: dynamic view over the base table

```sql
-- Base table stays private. The view filters by the querying identity's
-- group membership.
CREATE OR REPLACE VIEW my_catalog.tenant_data.orders_v AS
SELECT order_id, tenant_id, item, amount, ordered_at
FROM my_catalog.tenant_data.orders
WHERE is_account_group_member(concat('tenant-', tenant_id, '-readers'));

-- Tenants read the view only, never the base table.
GRANT SELECT ON VIEW my_catalog.tenant_data.orders_v TO `tenant-acme-readers`;
GRANT SELECT ON VIEW my_catalog.tenant_data.orders_v TO `tenant-globex-readers`;
```

`is_account_group_member()` evaluates account-level group membership of
`current_user()`; `is_member()` does the same for workspace-level groups.
Either way, each tenant token's principal resolves to exactly one tenant's
group, so the predicate keeps exactly that tenant's rows.

### Option C: one service principal, custom identity claim

Pairs with the built-in provider (`provider="apx:custom_claim"`, see
[Writing a token provider](#writing-a-token-provider)): every tenant's token
belongs to the same app service principal and carries
`custom_claim=<tenant_id>`; the filter compares a column to
`current_oauth_custom_identity_claim()` with `=`. Requires **DBR 19+** on the
warehouse. A token without a claim reads `NULL`, and `NULL` never equals
anything, so unclaimed tokens see no rows — no per-tenant fallback to design
around.

```sql
-- Dynamic view: the claim decides the rows.
CREATE OR REPLACE VIEW my_catalog.tenant_data.orders_v AS
SELECT order_id, tenant_id, item, amount, ordered_at
FROM my_catalog.tenant_data.orders
WHERE tenant_id = current_oauth_custom_identity_claim();

GRANT SELECT ON VIEW my_catalog.tenant_data.orders_v TO `<service-principal-application-id>`;
```

Or an ABAC policy — the better choice when other principals also query the
tables, and the documented choice for a Genie Agent:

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

Filters must use `=` so a `NULL` claim matches no rows. Patterns that leak
rows on a `NULL` claim — never use them: `claim IS NULL OR ...`,
`coalesce(claim, tenant_id)`, `(tenant_id = claim) IS NOT FALSE`,
`(tenant_id <> claim) IS NOT TRUE`, and `<=>`. Use the claim only as a value
to compare, never in `RLIKE`, `IDENTIFIER`, or `EXECUTE IMMEDIATE`. Supported
surfaces are the SQL Statement Execution API (what tenant mode uses), JDBC,
and the Genie Agents API; surfaces without a custom-claim token (the
workspace SQL editor) carry no claim and see no rows. See
[tenant-sql.md](tenant-sql.md#the-built-in-custom-claim-provider) for the
full surface list and the public doc link.

### The grants that make it safe

| Principal | Warehouse | Views / filtered tables | Base tables |
|---|---|---|---|
| Tenant credentials (user, SP, or via group) | `CAN USE` on the pinned warehouse | `SELECT` | **nothing** |
| App service principal | whatever its other tools need | — | **no `SELECT` / `ALL PRIVILEGES`** |

The second row is the one people get wrong. If the app service principal can
read the base tables, any SQL that runs as the app — a non-tenant tool you
marked `tenant_safe`, a debug query — silently bypasses the row filter. Grant
the app SP nothing on the base tables. Declare `views` and `base_tables` in
`TenantSqlConfig` so `apx-agent doctor --online` checks this for you (see
[Doctor checks](#doctor-checks)).

A complete, runnable version of this setup with two synthetic tenants ships in
the example:
[`python/examples/tenant-sql-agent/fixtures/setup.sql`](../../python/examples/tenant-sql-agent/fixtures/setup.sql).

## Writing a token provider

### The built-in custom-claim provider

For the common case there is no provider to write. `provider="apx:custom_claim"`
selects a built-in provider that mints the **app service principal's** OAuth
token with `custom_claim=<tenant_id>`
([public doc](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-custom-identity-claims)):

- The token comes from `POST https://<workspace-url>/oidc/v1/token` with the
  client credentials grant (`scope=sql`, `custom_claim=<tenant_id>`), using
  the app service principal's OAuth credentials from the Databricks SDK config
  (`DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET`, injected on Databricks
  Apps). With `claim_grant="token_exchange"` it first mints a plain
  service-principal token, then exchanges that token with the claim.
- The claim value is validated before the token request — printable ASCII
  only, not blank, at most 1,000 characters (the endpoint rejects anything
  else with `400 invalid_request`). An invalid tenant id is refused before
  any SQL runs.
- The minted token's claim is read back and must equal the tenant id: an
  exchange on a token that already carries a claim keeps that claim and cannot
  set a different one, so apx-agent verifies instead of trusting — a mismatch
  is refused rather than run as the wrong tenant.
- Caching, refresh, refusal, and logging behavior are exactly the cache
  described below: same `refresh_before_s`, `max_tenants`, and audit-hash
  logging; client secrets and tokens are never logged.
- The claim is decided on the server from the validated tenant id. Anyone
  holding the token can read the claim, so it must never carry secrets.

The rest of this section covers writing your own provider, which keeps
working unchanged.

### Your own provider

The provider is your code; apx-agent only calls it. Declare it as a
`"module:function"` import path:

```python
# myapp/tokens.py
import time
from apx_agent import TenantToken

def for_tenant(tenant_id: str) -> TenantToken:
    """Called by apx-agent with a validated tenant id. Your token service
    decides what this tenant may act as; apx-agent only calls the provider."""
    token, ttl_seconds = my_token_service.issue(tenant_id)
    return TenantToken(token, expires_at=time.time() + ttl_seconds)
```

Contract:

- **Signature**: `(tenant_id: str) -> str | TenantToken`. The tenant id has
  already passed `tenant_pattern` and came from a trusted caller.
- **Return a `TenantToken`** with `expires_at` (epoch seconds) whenever your
  tokens carry a real expiry. A bare `str` is accepted and cached for
  `default_ttl_s` (300s) — fine for a stand-in, wrong for tokens that expire
  on their own schedule.
- **Raise on failure.** Any exception becomes a `TenantRefusedError`
  ("Tenant token provider failed …") and the request is refused before any SQL
  runs. There is no fallback credential to leak into.
- **Never return an empty token or an already-expired `TenantToken`** — both
  are refused.
- **Never log the token.** apx-agent logs the tenant id only as an audit hash;
  keep the same discipline in the provider.

Caching and refresh (all process-local, per app replica):

- The cache is keyed by the **exact** tenant id — `acme` and `acme ` are
  different tenants.
- A cached token is reused while more than `refresh_before_s` (default 60s) of
  its lifetime remains; otherwise the provider is called again.
- The cache holds at most `max_tenants` (default 1024) entries, evicting the
  least recently used.
- The cache is built once per distinct `TenantSqlConfig` and shared by every
  request in the process. It is not shared across replicas; each replica
  warms its own.

## Trusted callers

Tenant mode answers one question before any other: *who is allowed to name a
tenant?*

- The answer is `trusted_callers`: a list of upstream caller identities —
  user id, user name, or email — matched against the authenticated caller of
  the request. Where that identity comes from depends on the route:

| Route | Tenant id read from | Caller identity read from |
|---|---|---|
| Durable agent server (`/api/invocations`) | invocation input field (`tenant_field`) | the runtime's verified request user |
| Responses agent | `custom_inputs` or `tenant_header` | `X-Forwarded-User` / `X-Forwarded-Email` |
| ChatAgent (`/invocations`) | `custom_inputs` or `tenant_header` | `X-Forwarded-User` / `X-Forwarded-Email` on that route — never `custom_inputs` |
| `/tools/<name>` and MCP `call_tool` | `tenant_header` only | `X-Forwarded-User` / `X-Forwarded-Email` |

- If field **and** header are present and disagree, the request is refused.
- An **untrusted caller** gets a refusal, even with a perfectly valid tenant
  id. The tenant id is request data; only the caller identity is trusted.
- Direct tool-call routes (`/tools/<name>`, MCP) carry tool arguments in the
  body, so they read the tenant **only** from `tenant_header`. Configure
  `tenant_header` if you expose them. MCP forwards the upstream caller and the
  tenant header to the tool route.
- A ChatAgent turn run outside a served route (a bare `predict()` in a test or
  notebook) has no trusted caller and is refused.
- The tenant never comes from the model. A tool that exposes a parameter
  matching `tenant_field` — or any parameter with "tenant" in its name — is
  refused at startup, even if marked `tenant_safe`.

## `TenantSqlConfig` reference

Declare it on the root agent: `Agent(tools=[...], tenant_sql=TenantSqlConfig(...))`.
Unknown keys are rejected.

| Field | Type | Default | Required | Meaning |
|---|---|---|---|---|
| `provider` | `str` (`"module:function"` or `"apx:custom_claim"`) | — | yes | Token provider import path, e.g. `"myapp.tokens:for_tenant"`, or the built-in custom-claim provider |
| `warehouse_id` | `str` (non-empty) | — | yes | Pinned SQL warehouse; tenant mode never auto-selects one |
| `trusted_callers` | `list[str]` (non-empty) | — | yes | Upstream callers (user id, user name, or email) allowed to name a tenant |
| `tenant_field` | `str` | `"tenant_id"` | no | Request field (`custom_inputs` or invocation input) carrying the tenant id |
| `tenant_header` | `str \| None` | `None` | no | HTTP header carrying the tenant id; honored only from a trusted caller. Required for `/tools/<name>` and MCP routes |
| `tenant_pattern` | `str` (regex, full-match) | `[A-Za-z0-9][A-Za-z0-9_.-]{0,127}` | no | Every tenant id must satisfy this pattern |
| `refresh_before_s` | `float` (≥ 0) | `60` | no | Refresh a cached token when less than this much lifetime remains |
| `default_ttl_s` | `float` (> 0) | `300` | no | Cache lifetime for a provider that returns a bare token string |
| `max_tenants` | `int` (≥ 1) | `1024` | no | LRU bound on the process-local token cache |
| `views` | `list[str]` | `[]` | no | Tenant-filtered views (`catalog.schema.view`), for doctor's grant check |
| `base_tables` | `list[str]` | `[]` | no | Base tables behind `views`, for doctor's grant check. Must not overlap `views` |
| `tenant_principal` | `str \| None` | `None` | no | UC principal the tenant credentials act as (user, service principal application id, or group); doctor checks its grants too |
| `claim_grant` | `"client_credentials" \| "token_exchange"` | `"client_credentials"` | no | OAuth grant for the built-in custom-claim provider; rejected with any other provider |

## Which tools and agents support it

- **`sql_tool(tenant=True)`** — the general SQL tool, running on the pinned
  `tenant_sql.warehouse_id`. Do not also pass `warehouse_id` (that raises).
- **Custom tools with `sql: Dependencies.TenantSql`** — the dependency is a
  SQL runner bound to the request tenant's token on the pinned warehouse.
- **ChatAgent, the durable agent server, the responses agent, `/tools/<name>`
  routes, and MCP** all resolve the tenant per request as described above.
- Tools may also depend on `Dependencies.Principal`, `Dependencies.Progress`,
  and `Dependencies.State`. `Principal` is tenant-scoped (see below).
- A tool you have reviewed that touches no tenant data can be wrapped in
  `apx_agent.tenant_safe(fn)`.

**Refused at startup** (compile time, app startup, and `apx-agent doctor` —
`require_tenant_safe_tools` runs in all three):

- any tool depending on `Dependencies.UserClient`, `Dependencies.Workspace`,
  `Dependencies.Sql`, `Dependencies.Client`, `Dependencies.Headers`, or
  `Dependencies.Request` — none of those can use per-tenant credentials;
- remote sub-agents (`sub_agents=[url]`) and bound remote leaves — a remote
  hop cannot carry per-tenant credentials;
- `platform_tools` from `agent.toml`;
- any tool exposing a tenant parameter to the model.

The refusal lists every offending tool with its reason, e.g.
`tenant_sql: tools refused in tenant mode:\n  - my_tool: dependency ws cannot
use per-tenant credentials (use Dependencies.TenantSql, or mark the tool
tenant_safe)`.

## What gets refused at request time

Refusal always happens **before any SQL runs**, and never falls back — not to
the app service principal, not to the per-user client, not even when
`APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK=true` is set in the environment. On
served HTTP routes (`/invocations`, `/tools/<name>`) a refusal is an HTTP 403;
the durable runtime raises `TenantRefusedError`.

| Situation | Behavior |
|---|---|
| No authenticated upstream caller on the request | Refused — tenant mode requires one |
| Caller not in `trusted_callers` | Refused |
| Request names no tenant id | Refused (`requires '<tenant_field>'`) |
| Field and header both present, different tenants | Refused |
| Tenant id fails `tenant_pattern` (empty, whitespace, path-like, too long) | Refused |
| Token provider raises | Refused; error names the tenant's audit hash, never the id |
| Provider returns an empty token, a non-token, or an expired `TenantToken` | Refused |
| Workspace host cannot be resolved | Refused |
| `/tools/<name>` call without `tenant_header` configured | HTTP 403 — direct tool calls name the tenant by header only |
| `Dependencies.TenantSql` tool on an agent with no `tenant_sql` | HTTP 403 |
| Durable session-history read (no tenant on a history request) | Refused |
| A2A `message/send` | Refused — its task store is owned per upstream caller, not per tenant |

## Tenant-scoped sessions and memory

Per-tenant isolation extends to everything the runtime keys:

- **Session and thread keys** include the tenant: the same `session_id` from
  the same upstream caller resolves to different sessions for `acme` and
  `globex`.
- **Durable checkpoint threads** are isolated per tenant; replaying one
  tenant's thread never touches another's.
- **The memory principal** — what `Dependencies.Principal` returns, and what
  memory stores key on — is a `(caller, tenant)` pair (a JSON tuple, so no
  choice of caller or tenant string can collide with another pair). Two
  tenants behind one upstream caller can never read each other's memories.
- The **durable session-history route** is refused in tenant mode, because a
  history read does not name a tenant.

## Doctor checks

Two doctor rows cover tenant mode:

**`Tenant SQL`** — the tool check. Runs offline.

| Finding | Status |
|---|---|
| Agent not importable (tools not checked) | SKIP |
| Any tool cannot use per-tenant credentials (see the startup-refusal list) | FAIL |
| All tools can run with per-tenant credentials | OK |

**`Tenant SQL grants`** — the grant check. Needs `doctor --online` and working
auth; declare `views`, `base_tables`, and optionally `tenant_principal` to use
it.

| Finding | Status |
|---|---|
| No `views` or `base_tables` declared; offline; no auth; workspace client unavailable | SKIP |
| The app service principal or `tenant_principal` holds `SELECT` or `ALL PRIVILEGES` on a base table — granted on the table, its schema, or its catalog | FAIL — SQL as that identity bypasses row-level filtering |
| `tenant_principal` lacks `SELECT` on a view, or the warehouse ACL gives neither it nor the `users` group `CAN USE` or higher | WARN |
| Doctor's own identity cannot list grants on an object (grants unverified), or an object is not found | WARN |
| Nothing over-granted; tenant principal can read the views and use the warehouse | OK |

Doctor reads Unity Catalog **effective** privileges, so grants inherited from
the schema or catalog are caught as well as direct table grants. It reads
grants as the identity running doctor and never changes them; a permissions
error on that read is a WARN, so run doctor as an owner or a user with
`MANAGE` on the objects to verify every grant. Doctor never calls the token
provider — it can only check tenant credentials through the declared
`tenant_principal`.

## FAQ and limits

**Where do the per-tenant tokens come from?**
Your provider — your token service — or the built-in custom-claim provider
(`provider="apx:custom_claim"`), which mints the app service principal's token
with `custom_claim=<tenant_id>`. Either way apx-agent validates what it gets,
caches it, and builds a SQL client from it.

**Does tenant mode fall back to the service principal if anything goes wrong?**
No. Every failure mode above is a refusal. `APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK`
does not apply to tenant SQL.

**Will tenant mode start a stopped warehouse?**
No. Tenant SQL runs with warm-up disabled; start the pinned warehouse out of
band.

**Is the token cache shared across replicas?**
No. It is process-local, one per app replica, bounded by `max_tenants`.

**Can the model pick the tenant?**
No. The tenant comes from trusted request context only; a tool that exposes a
tenant parameter to the model is refused at startup.

**What is not covered yet?**

- Deploy-time grants for the warehouse and views. Deploy grants resources to
  the app service principal; the tenant credentials are what need `CAN USE`
  and `SELECT`, so deploy does not emit them. Grant them out of band (the
  example's `fixtures/setup.sql` shows how) and let doctor verify.
- Tenant credentials for UC function tools and other warehouse tools beyond
  `sql_tool` / `Dependencies.TenantSql`.
- Signed upstream tenant assertions — the trusted-caller check authenticates
  the caller, not a signed claim about the tenant.
- The A2A route (`message/send`) refuses tenant-mode turns, because its task
  store is owned per upstream caller, not per tenant.
- Tenant-aware durable history: the durable session-history route is refused,
  since a history read does not name a tenant.

## See also

- [tenant-sql.md](tenant-sql.md) — the short reference
- [identity-passthrough.md](identity-passthrough.md) — per-user OBO, the
  simpler model when callers are Databricks identities
- [`python/examples/tenant-sql-agent/`](../../python/examples/tenant-sql-agent/) —
  runnable end-to-end example
